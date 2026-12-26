"""Claude writes knowledge notes: the bot's side (W2b,
anchor-claude-write-plan.md sections 3, 4, 6).

Everything a write MCP tool needs before/around a call to vaultd's
knowledge routes (app/vault/client.py): title sanitising, the
instruction/secret content checks, the bot's own caps (mirroring
vaultd's, app/core/claude_write_limits.py) and the changeset ledger
(`claude_changeset`, app/db/models.py) that the digest and `/claude
undo` both read.

**One refusal text for the tool surface.** Every function here returns
either a success payload or raises `Refused(code)`; `code` is a short
reason for the log line only (`app/web/mcp_core.py` turns every
`Refused` into the fixed `WRITE_REFUSED_TEXT`, never this code, never a
path). The one carve-out is the vault's own rules
(anchor-vault-org-plan.md section 6.2, app/core/note_checks.py's
RULE_CODES: `no_domain`, `domain_list`, `raw_folder`), whose codes are
not secret: `mcp_core.RULE_REFUSAL_TEXTS` names the rule, still with no
path and no content. The two exceptions that are *not* `WRITE_REFUSED_TEXT` -- the
write switch being off, and no connection at all -- are handled by the
caller before these functions are ever reached (they need their own,
different, non-secret text per plan section 3).

**Caps are ledger-backed, not in-memory.** `claude_changeset` already
carries every column a cap needs (`files`, `bytes`, `created`,
`created_at`), so every cap is a `SELECT`/`SUM` over that table for the
current connection, computed and checked in the same transaction as
the write's own bookkeeping -- a worker restart cannot loosen any of
them, unlike an in-memory sliding window (the MCP rate limiter, the C2
connect lockout).

**Nothing here imports `notes_personal`** (app/vault isolation,
plan section 9). Only `app/web/mcp_core.py` calls into this module.
"""

from __future__ import annotations

import datetime
import json
import logging
import secrets

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import claude_write_limits as limits
from app.core import clock as clock_module
from app.core.clock import Clock
from app.core import note_checks
from app.db.models import ClaudeChangeset, UserState
from app.vault import frontmatter
from app.vault.client import ChangeEntry, PropertiesResult, PutResult, VaultClient
from app.vault.errors import VaultError

logger = logging.getLogger(__name__)

# Title sanitising and the content checks are shared with Echo's inbox
# writer (lens L4) and live in app/core/note_checks.py; re-exported here
# under their old names, `Refused` included, so every caller and test
# that knew them here still does.
REFUSE_INJECTION_IDS = note_checks.REFUSE_INJECTION_IDS
MAX_TITLE_CHARS = note_checks.MAX_TITLE_CHARS
Refused = note_checks.Refused
sanitize_title = note_checks.sanitize_title
_check_content = note_checks.check_content


def sanitize_folder(folder: str) -> str:
    """A nested folder path for `create_note` (rev. 3, plan section 14,
    BUILD item 7): each segment checked the way a title is -- no empty
    segment, no `..`, no leading `.`. vaultd decides the rest (segment
    length, control characters, `Anchor`, NFC, symlinks, and whether the
    path may actually be built -- the knowledge-root/depth rules)."""
    cleaned = []
    for segment in folder.strip("/").split("/"):
        segment = segment.strip()
        if not segment or segment == ".." or segment.startswith("."):
            raise Refused("bad_folder")
        cleaned.append(segment)
    if not cleaned:
        raise Refused("bad_folder")
    return "/".join(cleaned)


async def _local_day_start(session: AsyncSession, clock: Clock) -> datetime.datetime:
    state = await session.get(UserState, 1)
    timezone = state.timezone if state is not None else "UTC"
    today = clock_module.local_date(clock, timezone)
    return clock_module.combine_local(today, datetime.time(0, 0), timezone)


async def _counting_day_start(session: AsyncSession, clock: Clock) -> datetime.datetime:
    """Local midnight, or the user's last counter reset if later."""
    return limits.since(await _local_day_start(session, clock), await limits.counters_reset_at(session))


_UNSET = object()


async def _hour_count(
    session: AsyncSession, clock: Clock, connection_id: int, kind: str, *, reset_at=_UNSET
) -> int:
    """Changesets of `kind` ("write" or "undo") this connection opened in
    the last hour (or since the last counter reset): CHANGESETS_PER_HOUR
    and UNDOS_PER_HOUR count this, and so does the web's Лимиты screen."""
    if reset_at is _UNSET:
        reset_at = await limits.counters_reset_at(session)
    return await session.scalar(
        select(func.count())
        .select_from(ClaudeChangeset)
        .where(
            ClaudeChangeset.connection_id == connection_id,
            ClaudeChangeset.kind == kind,
            ClaudeChangeset.created_at >= limits.since(clock.now_utc() - datetime.timedelta(hours=1), reset_at),
        )
    )


async def _day_totals(session: AsyncSession, clock: Clock, connection_id: int) -> dict[str, int]:
    """This connection's write totals since local midnight (or the last
    counter reset), keyed like the day caps they are checked against."""
    day_start = await _counting_day_start(session, clock)
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(ClaudeChangeset.bytes), 0),
                func.coalesce(func.sum(ClaudeChangeset.created), 0),
                func.coalesce(func.sum(ClaudeChangeset.folders), 0),
                func.coalesce(func.sum(ClaudeChangeset.moves), 0),
            ).where(
                ClaudeChangeset.connection_id == connection_id,
                ClaudeChangeset.kind == "write",
                ClaudeChangeset.created_at >= day_start,
            )
        )
    ).one()
    return {
        "bytes_per_day": int(row[0]),
        "creates_per_day": int(row[1]),
        "folders_per_day": int(row[2]),
        "moves_per_day": int(row[3]),
    }


USAGE_KEYS = (
    "changesets_per_hour",
    "undos_per_hour",
    "bytes_per_day",
    "creates_per_day",
    "folders_per_day",
    "moves_per_day",
)


async def usage(session: AsyncSession, clock: Clock, connection_id: int) -> dict[str, int]:
    """How much of each hourly/daily cap this connection has used, from
    the same queries the caps themselves run. The per-changeset caps
    (files, folders, moves in one changeset) have no running total and
    are left out."""
    return {
        "changesets_per_hour": await _hour_count(session, clock, connection_id, "write"),
        "undos_per_hour": await _hour_count(session, clock, connection_id, "undo"),
        **await _day_totals(session, clock, connection_id),
    }


async def _open_changeset(
    session: AsyncSession, clock: Clock, connection_id: int, caps: limits.Limits
) -> ClaudeChangeset:
    """The connection's current open write changeset: reused if the
    last write was under CHANGESET_IDLE ago, else freshly minted.
    Raises `Refused("cap_changesets")` if minting a new one would
    exceed CHANGESETS_PER_HOUR. No commit -- the caller's own
    transaction covers this row and whatever it does next."""
    now = clock.now_utc()
    row = await session.scalar(
        select(ClaudeChangeset)
        .where(
            ClaudeChangeset.connection_id == connection_id,
            ClaudeChangeset.kind == "write",
            ClaudeChangeset.undone_at.is_(None),
        )
        .order_by(ClaudeChangeset.id.desc())
        .limit(1)
    )
    reset_at = await limits.counters_reset_at(session)
    if (
        row is not None
        and now - row.last_write_at < limits.CHANGESET_IDLE
        and (reset_at is None or row.created_at >= reset_at)
    ):
        return row

    count = await _hour_count(session, clock, connection_id, "write", reset_at=reset_at)
    if count >= caps.changesets_per_hour:
        raise Refused("cap_changesets")

    new_row = ClaudeChangeset(
        connection_id=connection_id,
        vault_ref=secrets.token_urlsafe(24),
        kind="write",
        files=0,
        bytes=0,
        refused=0,
        created=0,
        renamed=0,
        folders=0,
        moves=0,
        created_at=now,
        last_write_at=now,
    )
    session.add(new_row)
    await session.flush()
    return new_row


async def _check_day_caps(
    session: AsyncSession,
    clock: Clock,
    connection_id: int,
    caps: limits.Limits,
    *,
    new_bytes: int,
    is_create: bool,
) -> None:
    totals = await _day_totals(session, clock, connection_id)
    bytes_so_far, creates_so_far = totals["bytes_per_day"], totals["creates_per_day"]
    if bytes_so_far + new_bytes > caps.bytes_per_day:
        raise Refused("cap_bytes_day")
    if is_create and creates_so_far >= caps.creates_per_day:
        raise Refused("cap_creates")


async def _check_day_folder_cap(
    session: AsyncSession, clock: Clock, connection_id: int, caps: limits.Limits
) -> None:
    """Rev. 3's FOLDERS_PER_DAY, fast-rejected the same way
    `_check_day_caps` rejects CREATES_PER_DAY -- a local check against
    the ledger's sum so far, before ever calling vaultd. vaultd enforces
    the authoritative copy of this same cap on its own changeset."""
    folders_so_far = (await _day_totals(session, clock, connection_id))["folders_per_day"]
    if folders_so_far >= caps.folders_per_day:
        raise Refused("cap_folders_day")


async def _check_day_move_cap(
    session: AsyncSession, clock: Clock, connection_id: int, caps: limits.Limits
) -> None:
    """Rev. 3's MOVES_PER_DAY, same shape as `_check_day_folder_cap`."""
    moves_so_far = (await _day_totals(session, clock, connection_id))["moves_per_day"]
    if moves_so_far >= caps.moves_per_day:
        raise Refused("cap_moves_day")


async def _bump_refused(session: AsyncSession, row: ClaudeChangeset | None) -> None:
    if row is not None:
        row.refused += 1
        await session.commit()


def _log(tool: str, connection_id: int, *, outcome: str, reason: str | None = None, bytes_: int | None = None) -> None:
    logger.info(
        "claude_write",
        extra={
            "event": "claude_write",
            "tool": tool,
            "connection_id": connection_id,
            "outcome": outcome,
            "reason": reason,
            "bytes": bytes_,
        },
    )


def _map_vault_error(exc: VaultError) -> str:
    return {"refused": "vaultd_refused", "not_found": "vaultd_missing", "conflict": "vaultd_conflict"}.get(
        exc.code, "vaultd_error"
    )


# --- the content-touching tools --------------------------------------------


def _written(path: str, row: ClaudeChangeset, result: PutResult | PropertiesResult) -> dict:
    """What a content write answers. The links are the ones Claude just
    sent, so listing them tells it nothing about the vault but that no
    note it may see has that name; an older vaultd sends none, and then
    the key is left out rather than claiming every link was found."""
    payload = {"path": path, "hash": result.sha256, "changeset_id": row.id}
    if result.unresolved_links is not None:
        payload["unresolved_links"] = list(result.unresolved_links)
    return payload


async def update_note(
    session: AsyncSession,
    clock: Clock,
    client: VaultClient,
    connection_id: int,
    path: str,
    new_body: str,
    base_hash: str,
) -> dict:
    body_bytes = new_body.encode("utf-8")
    caps = await limits.effective(session, clock)
    row = await _open_changeset(session, clock, connection_id, caps)
    try:
        if len(body_bytes) > limits.BYTES_PER_FILE:
            raise Refused("cap_bytes_file")
        _check_content(new_body)
        await _check_day_caps(session, clock, connection_id, caps, new_bytes=len(body_bytes), is_create=False)
        if row.files >= caps.files_per_changeset:
            raise Refused("cap_files")
        # The vault's rules come after the bot's own safety checks, so a
        # rule text never stands in for a safety refusal (note_checks.py).
        note_checks.check_note_rules(path, new_body)
        try:
            result = await client.put_knowledge(path, new_body, base_hash, row.vault_ref)
        except VaultError as exc:
            raise Refused(_map_vault_error(exc)) from exc
    except Refused as exc:
        await _bump_refused(session, row)
        _log("update_note", connection_id, outcome="refused", reason=exc.code)
        raise
    row.files += 1
    row.bytes += len(body_bytes)
    row.last_write_at = clock.now_utc()
    await session.commit()
    _log("update_note", connection_id, outcome="ok", bytes_=len(body_bytes))
    return _written(path, row, result)


async def create_note(
    session: AsyncSession,
    clock: Clock,
    client: VaultClient,
    connection_id: int,
    folder: str,
    title: str,
    body: str,
) -> dict:
    caps = await limits.effective(session, clock)
    row = await _open_changeset(session, clock, connection_id, caps)
    try:
        filename = sanitize_title(title)
        path = f"{sanitize_folder(folder)}/{filename}"
        body_bytes = body.encode("utf-8")
        if len(body_bytes) > limits.BYTES_PER_FILE:
            raise Refused("cap_bytes_file")
        _check_content(body)
        await _check_day_caps(session, clock, connection_id, caps, new_bytes=len(body_bytes), is_create=True)
        if row.files >= caps.files_per_changeset:
            raise Refused("cap_files")
        if row.folders >= caps.folders_per_changeset:
            raise Refused("cap_folders")
        await _check_day_folder_cap(session, clock, connection_id, caps)
        note_checks.check_note_rules(path, body)
        try:
            result = await client.put_knowledge(path, body, None, row.vault_ref)
        except VaultError as exc:
            raise Refused(_map_vault_error(exc)) from exc
    except Refused as exc:
        await _bump_refused(session, row)
        _log("create_note", connection_id, outcome="refused", reason=exc.code)
        raise
    row.files += 1
    row.created += 1
    row.folders += result.folders_created
    row.bytes += len(body_bytes)
    row.last_write_at = clock.now_utc()
    await session.commit()
    _log("create_note", connection_id, outcome="ok", bytes_=len(body_bytes))
    return _written(path, row, result)


# vaultd's provenance stamp, `anchor_edited_by: claude` and
# `anchor_edited_at: "<UTC ISO>"`, with room to spare.
_STAMP_BYTES = 80


def _properties_bytes_bound(current: str, values: dict) -> int:
    """An upper bound on the size of the frontmatter block a property
    patch will write, checked against the day's byte cap before the
    write; the ledger then records vaultd's exact count. The current
    block, plus every new value as a quoted YAML line or item, plus the
    stamp, never more than the frontmatter cap (a bigger block would
    not parse, and vaultd refuses it)."""
    parts = frontmatter.split(current)
    size = 2 * len(frontmatter.FENCE + "\r\n")
    if parts is not None:
        size += len(parts.yaml_text.encode("utf-8"))
    for key, value in values.items():
        if value is None:
            continue
        size += len(key) + 5
        items = value if isinstance(value, list) else [value]
        size += sum(len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 6 for item in items)
    return min(size + _STAMP_BYTES, frontmatter.FRONTMATTER_MAX_BYTES)


async def set_properties(
    session: AsyncSession,
    clock: Clock,
    client: VaultClient,
    connection_id: int,
    path: str,
    values: object,
    base_hash: str,
) -> dict:
    """Set or remove a few properties of one note (vault-org plan
    section 5): the same checks, CAS, provenance, undo and caps as
    `update_note`, one file in the changeset, but only the frontmatter
    block is rewritten (by vaultd) and only its new size counts against
    the byte cap. Safety checks (shape, content, caps, CAS) come before
    the vault's rules. The note is read first, so the domain rule
    (note_checks.check_library_domain) is judged on the properties it
    will actually have; CAS on that read and on vaultd's write makes
    the two the same note."""
    caps = await limits.effective(session, clock)
    row = await _open_changeset(session, clock, connection_id, caps)
    try:
        checked = note_checks.check_properties(values)
        _check_content(note_checks.property_text(checked))
        if row.files >= caps.files_per_changeset:
            raise Refused("cap_files")
        try:
            current = await client.get_knowledge(path)
        except VaultError as exc:
            raise Refused(_map_vault_error(exc)) from exc
        if current.sha256 != base_hash:
            raise Refused("vaultd_conflict")
        resulting = note_checks.merged_properties(note_checks.note_properties(current.content), checked)
        bound = _properties_bytes_bound(current.content, checked)
        await _check_day_caps(session, clock, connection_id, caps, new_bytes=bound, is_create=False)
        # The vault's rules last, after every safety check the bot can
        # make itself (note_checks.py).
        note_checks.check_raw_folder(path)
        note_checks.check_library_domain(path, resulting)
        try:
            result = await client.patch_knowledge_properties(path, base_hash, checked, row.vault_ref)
        except VaultError as exc:
            raise Refused(_map_vault_error(exc)) from exc
    except Refused as exc:
        await _bump_refused(session, row)
        _log("set_properties", connection_id, outcome="refused", reason=exc.code)
        raise
    row.files += 1
    row.bytes += result.frontmatter_bytes
    row.last_write_at = clock.now_utc()
    await session.commit()
    _log("set_properties", connection_id, outcome="ok", bytes_=result.frontmatter_bytes)
    return _written(path, row, result)


async def rename_note(
    session: AsyncSession,
    clock: Clock,
    client: VaultClient,
    connection_id: int,
    path: str,
    new_path: str,
    base_hash: str,
) -> dict:
    caps = await limits.effective(session, clock)
    row = await _open_changeset(session, clock, connection_id, caps)
    try:
        # Rev. 3: a rename spends its own budget (moves), never the
        # content-write one (files) -- the moved note plus its
        # rewritten backlinks count against MOVE_FILES_PER_CHANGESET/
        # MOVES_PER_DAY, enforced authoritatively by vaultd itself
        # (app/core/claude_write_limits.py's own docstring). This is a
        # fast local rejection once the ledger already shows the
        # per-changeset budget spent; it is not an exact precheck of
        # this call's own file count, which the bot cannot know before
        # vaultd resolves the backlinks.
        if row.moves >= caps.move_files_per_changeset:
            raise Refused("cap_moves")
        if row.folders >= caps.folders_per_changeset:
            raise Refused("cap_folders")
        await _check_day_move_cap(session, clock, connection_id, caps)
        await _check_day_folder_cap(session, clock, connection_id, caps)
        # The vault's rules (note_checks.py), after the caps: nothing
        # moves into or out of Videos/, and a note moved under Library/
        # must keep the domain rule there. That needs its properties, so
        # the note is read first, with the same CAS as set_properties:
        # a stale hash or a note vaultd will not serve stays generic.
        note_checks.check_rename_rules(path, new_path)
        if note_checks.is_library_path(new_path):
            try:
                current = await client.get_knowledge(path)
            except VaultError as exc:
                raise Refused(_map_vault_error(exc)) from exc
            if current.sha256 != base_hash:
                raise Refused("vaultd_conflict")
            note_checks.check_library_domain(new_path, note_checks.note_properties(current.content))
        try:
            result = await client.rename_knowledge(path, new_path, base_hash, row.vault_ref)
        except VaultError as exc:
            raise Refused(_map_vault_error(exc)) from exc
    except Refused as exc:
        await _bump_refused(session, row)
        _log("rename_note", connection_id, outcome="refused", reason=exc.code)
        raise
    row.moves += result.files_moved
    row.folders += result.folders_created
    row.renamed += 1
    row.last_write_at = clock.now_utc()
    await session.commit()
    _log("rename_note", connection_id, outcome="ok")
    payload = {"path": result.path, "hash": result.sha256, "changeset_id": row.id, "relinked": result.relinked}
    if result.stale_references is not None:
        payload["stale_references"] = result.stale_references
    return payload


# --- read-only, still behind the write switch -------------------------------


async def get_note(client: VaultClient, path: str) -> dict:
    try:
        content = await client.get_knowledge(path)
    except VaultError as exc:
        raise Refused(_map_vault_error(exc)) from exc
    return {"path": content.path, "hash": content.sha256, "body": content.content}


async def list_tree(client: VaultClient) -> dict:
    """`list_tree()` (rev. 3, plan section 14, BUILD item 6): knowledge
    folders and note titles, no body text -- gated by the write switch,
    like `list_changes`, and Claude-only (never Grok's route). L1
    (anchor-lens-plan.md section 3): each note says its `class`,
    `knowledge` or `lens`, so Claude can see which notes it may edit but
    not move."""
    try:
        tree = await client.knowledge_tree()
    except VaultError as exc:
        raise Refused(_map_vault_error(exc)) from exc
    return {
        "folders": tree.folders,
        "notes": [{"path": n.path, "title": n.title, "class": n.note_class} for n in tree.notes],
        "truncated": tree.truncated,
    }


async def _fetch_changes(client: VaultClient) -> list[ChangeEntry]:
    try:
        return await client.list_changes()
    except VaultError as exc:
        raise Refused(_map_vault_error(exc)) from exc


async def list_changes(session: AsyncSession, connection_id: int, client: VaultClient) -> dict:
    rows = (
        await session.execute(
            select(ClaudeChangeset)
            .where(ClaudeChangeset.connection_id == connection_id, ClaudeChangeset.kind == "write")
            .order_by(ClaudeChangeset.created_at.desc())
            .limit(20)
        )
    ).scalars().all()
    if not rows:
        return {"changes": []}
    vault_index = {c.id: c for c in await _fetch_changes(client)}
    out = []
    for row in rows:
        entry = vault_index.get(row.vault_ref)
        titles = [f.path.rsplit("/", 1)[-1].removesuffix(".md") for f in entry.files] if entry else []
        out.append(
            {
                "id": row.id,
                "time": row.created_at.isoformat(),
                "titles": titles,
                "undone": row.undone_at is not None,
            }
        )
    return {"changes": out}


async def changesets_between(
    session: AsyncSession, start: datetime.datetime, end: datetime.datetime
) -> list[ClaudeChangeset]:
    """Every write changeset (any connection) started in `[start, end)`,
    oldest first -- what the daily digest (app/tg/claude.py) sums and
    lists titles for."""
    rows = (
        await session.execute(
            select(ClaudeChangeset)
            .where(
                ClaudeChangeset.kind == "write",
                ClaudeChangeset.created_at >= start,
                ClaudeChangeset.created_at < end,
            )
            .order_by(ClaudeChangeset.created_at, ClaudeChangeset.id)
        )
    ).scalars().all()
    return list(rows)


async def undoable_changesets(
    session: AsyncSession, connection_id: int, *, since: datetime.datetime | None = None, limit: int | None = None
) -> list[ClaudeChangeset]:
    """Write changesets not yet undone, newest first -- what `/claude
    undo`/`undo all` and the digest's callback (app/tg/claude.py) walk."""
    query = select(ClaudeChangeset).where(
        ClaudeChangeset.connection_id == connection_id,
        ClaudeChangeset.kind == "write",
        ClaudeChangeset.undone_at.is_(None),
    )
    if since is not None:
        query = query.where(ClaudeChangeset.created_at >= since)
    query = query.order_by(ClaudeChangeset.created_at.desc(), ClaudeChangeset.id.desc())
    if limit is not None:
        query = query.limit(limit)
    return list((await session.execute(query)).scalars().all())


# --- undo (plan section 6.2; works with the write switch off) --------------


async def undo_changeset(
    session: AsyncSession, clock: Clock, client: VaultClient, connection_id: int, changeset_id: int
) -> dict:
    row = await session.get(ClaudeChangeset, changeset_id)
    if row is None or row.connection_id != connection_id or row.kind != "write" or row.undone_at is not None:
        raise Refused("no_such_changeset")
    count = await _hour_count(session, clock, connection_id, "undo")
    if count >= (await limits.effective(session, clock)).undos_per_hour:
        raise Refused("cap_undos")
    try:
        result = await client.undo_changeset(row.vault_ref)
    except VaultError as exc:
        raise Refused(_map_vault_error(exc)) from exc
    if result.restored > 0:
        now = clock.now_utc()
        row.undone_at = now
        session.add(
            ClaudeChangeset(
                connection_id=connection_id,
                vault_ref=row.vault_ref,
                kind="undo",
                files=result.restored,
                bytes=0,
                refused=result.refused,
                created_at=now,
                last_write_at=now,
            )
        )
    await session.commit()
    _log("undo_changeset", connection_id, outcome="ok")
    return {"restored": result.restored, "refused": result.refused}
