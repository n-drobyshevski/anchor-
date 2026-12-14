"""Echo's writes into the user's vault: adopting lens research, the garden's link line and drafted note, and `/lens undo` (lens L4, L6a).

anchor-lens-plan.md sections 9, 13 and 14.5, the L4 spec section 5. The
only module that writes or undoes anything in the vault on Echo's own
behalf (a test pins it): «в Inbox» on a research's result message
becomes one knowledge note in vaultd's `echo_inbox`, and `/lens undo`
takes the newest one back. «Да, записать» on the garden's link card
(L6a, docs/decisions.md) writes one sentence linking each of two lens
notes to the other -- placed by vaultd by the vault's link grammar: a
paragraph at the end of the text, or an item under «## Мостики» when
their domains differ -- and «в Inbox» on its drafted note writes one knowledge
note into the inbox, as research adoption does. It never writes a memory: a lens card is material to
read, not something Echo knows about the user.

**`adopt_research`**, one tap:

1. `lens.research_target` checks the tap -- the vault epoch, a gap still
   `researched`, and the result message that carries it -- and gives the
   gap's kind, proposed title and its lens notes' current titles.
2. An `echo_changeset` row not yet confirmed for this gap (an earlier
   tap whose answer from vaultd was lost) is replayed with the same
   `vault_ref`, before anything else: vaultd answers `replayed` if it
   had written the note, and writes it now if not. The note is rendered
   from the row's own `card_ids`, whatever their status now (the sweep
   may have expired them meanwhile). Never two notes for one tap.
3. Otherwise app/core/echo_note.py renders the note from the gap's
   visible pending cards, `note_checks.check_content` screens it (an
   instruction or a secret refuses it), and the row -- ids and times
   only -- is inserted and **committed before the write**, so a crash
   after it can only lead to a replay.
4. `put_echo_note`. On success one commit confirms the row, adopts the
   cards (they point at the row, never at a memory) and moves the gap
   to `done`, which the next garden run rechecks. A refusal (403 and
   the like) deletes the row: nothing was written. A transport failure
   keeps it, and the next tap replays it.

**`write_gap_link`**, the confirm tap on the garden's link card (L6a;
app/core/lens_assist.py made the line, and never writes):

1. `lens.draft_target` checks the tap -- the vault epoch, an open gap,
   a ready (or claimed) draft, the card that carries it -- and that
   both notes are still at the version Echo read; otherwise the draft
   goes stale and so does the tap.
2. An unconfirmed `link` row for the gap is replayed first, with the
   same `vault_ref`, line and hashes: vaultd answers `replayed` if it
   had written both lines.
3. Otherwise the line is screened again (`note_checks.check_content`),
   the draft is claimed (ready -> writing: two taps, in Telegram and the
   Mini App, cannot both write), and the row -- `purpose` `link`, ids
   and times only -- is committed before the write.
4. `post_lens_link` with the two notes' paths and the hashes Echo read
   (vaultd's compare-and-swap). Written: the row is confirmed, the draft
   `written` (its text cleared), the gap `done`. Both notes already
   link each other: no changeset, the row is deleted, the gap `done`
   (EXISTS). A note changed since (412): the row is deleted, the draft
   stale (CHANGED_SINCE). «Мостики» already full (vaultd's rule
   refusal, 409 `bridges_full`): the row is deleted, the draft failed,
   the gap stays open (BRIDGES_FULL). Any other refusal: the row is
   deleted, the draft failed (REFUSED). No answer: everything stays,
   and the next tap replays (UNAVAILABLE).

**`write_gap_note`**, «в Inbox» on the garden's drafted note (L6a,
«набросать»): the same steps through `write_gap_draft`, with the note
app/core/echo_note.py's `render_draft` makes from the stored draft
(screened again whole), `purpose` `note`, and `put_echo_note` into the
inbox as for research. Written: the row is confirmed, the draft
`written`, the gap `done` (the next recheck finds the note by its
title). A refusal: the row is deleted, the draft failed. No answer:
everything stays, and the next tap replays the same changeset.
`write_gap_draft` is the one door for both: Telegram and the Mini App
call it without knowing which kind of draft the gap has. It is also
where the switches hold: a card can wait up to seven days for its tap,
and while its kind is off (app/core/lens_assist.py's `kind_on`:
LENS_APPLY_ENABLED or LENS_DRAFT_ENABLED, the garden, the lens, a
syncing vault) the tap writes nothing and leaves the draft as it is
(OFF), whatever surface it came from.

**`decline_gap_draft`** («Нет» on a link card, «не нужно» on a drafted
note) settles an unconfirmed row first -- the line or note may have been
written by a tap whose answer was lost -- and declines the draft only
if it was not.

**`settle_open` / `settle_orphans`**: an unconfirmed row that no tap
will replay -- «не нужно» on its result message, its cards all expired,
its gap resolved by a recheck or gone -- is settled by asking vaultd,
never by writing: `GET /v1/changes` lists the row's `vault_ref` if the
note was written (the row is confirmed, so `/lens undo` can take it
back), and does not if it was not (the row is deleted). A vault that
does not answer leaves the row for the next try. So a row is never
dropped while its note may exist.

**`undo_last`**: the newest confirmed, not yet undone write under
`UNDO_WINDOW_DAYS` old -- an inbox note or a link line -- undone through
vaultd's writer-scoped undo (`writer="echo"`: it can never take back a
Claude write). The outcome is one of five the reply names -- undone,
partly undone (a link line: one of its two notes was edited since, and
keeps its line), nothing to undo, expired (vaultd no longer has it) or
changed (every note was edited since, and compare-and-swap refused) --
or a refusal/unavailable vault, with the row's purpose. An undo
whose answer was lost is not "changed" on the retry: vaultd's index
marks the changeset undone, and the row is marked too.

**`write_stream_notes` / `undo_stream_notes`** (`/flows notes`, `/flows
notes undo`): the user's own command writes one note per tag stream of
the cached planner flows through vaultd's `PUT /v1/echo/streams`, all
under one fresh changeset. There is no ledger row: the note's text is
not web text, a rerun is harmless (vaultd writes nothing for a body it
already holds), and vaultd's own index says which changeset to undo
(the newest `echo` one whose purpose is `streams`). vaultd marks these
notes `anchor: never`, so nothing here can read one back.

**`write_board` / `undo_boards`** (board sync, `/boards undo`): one
board's card operations through vaultd's `POST /v1/boards`, and the
newest such changeset's undo. `write_board` is the one write here with
no tap behind it: the board-sync job (app/planner/board_job.py) calls it
from its own job kind, never from idle, because the user chose a
background sync of their boards over an on-command one
(docs/decisions.md, "Board sync"). tests/test_echo_isolation.py names
that job as the exception; every other writer here still runs only on
the user's tap. No ledger row either: vaultd's index names the changeset
(`writer: echo`, `purpose: boards`), and the pairs are the job's.

All commit. Logs carry the row's id and an outcome code, never the
gap's id (with it, the logs would tell a researched gap from a resolved
one, the L4 spec section 6), the note's name, a card's text, a quote, a
URL or a path.
"""

from __future__ import annotations

import datetime
import logging
import secrets
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core import echo_note, lens_assist, note_checks, stream_note
from app.core.clock import Clock
from app.db.models import EchoChangeset
from app.research import jobs
from app.vault import errors, lens
from app.vault.client import VaultClient
from app.vault.errors import VaultError

logger = logging.getLogger(__name__)

# adopt_research's outcomes.
OK = "ok"
STALE = "stale"
EMPTY = "empty"
REFUSED = "refused"
UNAVAILABLE = "unavailable"
# undo_last's outcomes (and REFUSED, UNAVAILABLE).
UNDONE = "undone"
NOTHING = "nothing"
EXPIRED = "expired"
CHANGED = "changed"
PARTIAL = "partial"
# write_gap_draft's outcomes besides OK, STALE, REFUSED and UNAVAILABLE:
# a note changed after Echo read it (vaultd's 412), and the two notes
# already link each other (vaultd wrote nothing).
CHANGED_SINCE = "changed_since"
EXISTS = "exists"
# A link whose notes' domains differ goes under «Мостики», and one of
# them already holds two links there (vaultd's 409 `bridges_full`,
# anchor-vault-org-plan.md section 1.4): nothing written, the gap open.
BRIDGES_FULL = "bridges_full"
# The draft's kind is switched off: nothing written, the draft kept.
OFF = "off"
# decline_gap_draft's outcomes besides STALE and UNAVAILABLE.
DECLINED = "declined"
ADOPTED_BEFORE = "adopted_before"

# `echo_changeset.purpose`.
PURPOSE_RESEARCH = "research"
PURPOSE_LINK = "link"
PURPOSE_NOTE = "note"
# A garden draft's row (a link line, a drafted note) whose draft is
# still being written becomes an orphan once its gap is no longer open
# and it is at least this old.
LINK_ORPHAN_AGE = datetime.timedelta(minutes=15)

# vaultd keeps pre-images this long (vaultd/vaultd/config.py's
# UNDO_TTL_DAYS); an older write cannot be undone.
UNDO_WINDOW_DAYS = 14
# vaultd's changeset ids are `[A-Za-z0-9_-]{1,64}`; Echo's say whose.
VAULT_REF_PREFIX = "echo_"

# A definite "no" from vaultd: nothing was written, the row can go.
_DEFINITE_REFUSALS = (errors.REFUSED, errors.NOT_FOUND, errors.CONFLICT)


def _new_vault_ref() -> str:
    return VAULT_REF_PREFIX + secrets.token_hex(12)


def _log(event: str, *, changeset_id: int | None = None) -> None:
    logger.info("echo inbox", extra={"event": event, "echo_changeset_id": changeset_id})


async def open_row(session: AsyncSession, gap_id: int) -> EchoChangeset | None:
    """The gap's unconfirmed write, if any (at most one per gap)."""
    return (
        await session.execute(
            select(EchoChangeset).where(
                EchoChangeset.lens_gap_id == gap_id, EchoChangeset.confirmed_at.is_(None)
            )
        )
    ).scalar_one_or_none()


async def adopt_research(
    session: AsyncSession,
    client: VaultClient,
    clock: Clock,
    *,
    gap_id: int,
    epoch: str,
    message_id: int,
) -> str:
    """«в Inbox» (module docstring). Returns `OK`, `STALE` (the tap no
    longer applies), `EMPTY` (no visible pending card is left to write),
    `REFUSED` (vaultd, or the content check, said no: nothing was
    written) or `UNAVAILABLE` (the vault did not answer; the next tap
    replays). Commits."""
    target = await lens.research_target(session, gap_id, epoch, message_id=message_id)
    if target is None:
        return STALE
    name = echo_note.note_name(
        gap_id=gap_id, kind=target.kind, title=target.title, titles=target.titles
    )
    row = await open_row(session, gap_id)
    if row is not None:
        # The replay comes first, from the row's own cards, whatever
        # their status: vaultd may already hold the note.
        cards = await jobs.lens_cards_by_id(session, row.card_ids or ())
        content = echo_note.render(
            gap_id=gap_id, titles=target.titles, cards=cards, domains=target.domains
        )
        return await _put(session, client, clock, row, name, content)

    now = clock.now_utc()
    views = (await jobs.lens_card_views(session, [gap_id])).get(gap_id)
    cards = list(views.cards) if views is not None else []
    if not cards:
        _log(EMPTY)
        return EMPTY
    content = echo_note.render(
        gap_id=gap_id, titles=target.titles, cards=cards, domains=target.domains
    )
    try:
        note_checks.check_content(content)
    except note_checks.Refused:
        _log("content_refused")
        return REFUSED
    row = EchoChangeset(
        vault_ref=_new_vault_ref(),
        lens_gap_id=gap_id,
        study_job_id=views.job_id if views is not None else None,
        card_ids=[card.id for card in cards],
        created_at=now,
    )
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        # Another tap on the same gap got its row in first.
        await session.rollback()
        return STALE
    return await _put(session, client, clock, row, name, content)


async def _put(
    session: AsyncSession,
    client: VaultClient,
    clock: Clock,
    row: EchoChangeset,
    name: str,
    content: str,
) -> str:
    """`put_echo_note` under the row's `vault_ref` (a first write or its
    replay), then confirm the row -- or delete it on a definite refusal,
    or keep it for a replay when the vault did not answer."""
    row_id = row.id
    try:
        await client.put_echo_note(name, content, row.vault_ref)
    except VaultError as exc:
        if exc.code in _DEFINITE_REFUSALS:
            await session.delete(row)
            await session.commit()
            _log(REFUSED, changeset_id=row_id)
            return REFUSED
        _log(UNAVAILABLE, changeset_id=row_id)
        return UNAVAILABLE
    await _confirm(session, row, clock.now_utc())
    await session.commit()
    _log(OK, changeset_id=row_id)
    return OK


async def _confirm(session: AsyncSession, row: EchoChangeset, now: datetime.datetime) -> None:
    """vaultd holds the row's write: the row is confirmed. For an inbox
    note, the cards it holds that are still pending are adopted, and the
    gap, if still `researched`, moves to `done`; for a link line, the
    draft is `written` and the gap, if still open, `done`. Flushes, never
    commits."""
    row.confirmed_at = now
    if row.purpose != PURPOSE_RESEARCH:
        # A link line: the draft is written (its text cleared), the gap done.
        if row.lens_gap_draft_id is not None:
            await lens.finish_draft(session, row.lens_gap_draft_id, "written", now)
        if row.lens_gap_id is not None:
            await lens.mark_gap_written(session, row.lens_gap_id, now)
        await session.flush()
        return
    await jobs.adopt_lens_cards(session, list(row.card_ids or ()), row.id, now)
    if row.lens_gap_id is not None:
        await lens.mark_research_adopted(session, row.lens_gap_id, now)
    await session.flush()


async def write_gap_draft(
    session: AsyncSession,
    client: VaultClient,
    clock: Clock,
    *,
    settings: Settings,
    gap_id: int,
    epoch: str,
    message_id: int | None = None,
    kind: str | None = None,
) -> str:
    """The confirm tap on a garden draft's card, in Telegram (`message_id`:
    the card) or the Mini App (None): «Да, записать» on a link line
    (`write_gap_link`'s steps), «в Inbox» on a drafted note
    (`write_gap_note`'s) -- module docstring. `kind` (`link` or `note`)
    restricts it to one; None takes the gap's draft as it is. Returns
    `OK`, `EXISTS` and `BRIDGES_FULL` (a link only), `STALE`, `OFF` (the draft's kind is
    switched off: nothing written, the draft kept), `CHANGED_SINCE`, `REFUSED`
    (vaultd, or the content check, said no: nothing was written) or
    `UNAVAILABLE` (the vault did not answer; the next tap replays).
    Commits."""
    target = await lens.draft_target(session, gap_id, epoch, message_id=message_id)
    if (
        target is None
        or (kind is not None and target.kind != kind)
        or (target.kind == PURPOSE_LINK and len(target.paths) != 2)
        or target.kind not in (PURPOSE_LINK, PURPOSE_NOTE)
    ):
        await session.commit()  # draft_target may have made the draft stale
        return STALE
    if not lens_assist.kind_on(settings, target.kind):
        await session.commit()
        _log(f"{target.kind}_{OFF}")
        return OFF
    if target.kind == PURPOSE_NOTE:
        name = echo_note.note_name(
            gap_id=gap_id, kind=target.gap_kind, title=target.gap_title, titles=target.titles
        )
        content = echo_note.render_draft(
            gap_id=gap_id, titles=target.titles, body=target.text, domains=target.domains
        )
        checked = content
    else:
        name = content = None
        checked = target.text
    row = await open_row(session, gap_id)
    if row is not None and row.purpose != target.kind:
        return STALE
    if row is None:
        try:
            note_checks.check_content(checked)
        except note_checks.Refused:
            await lens.finish_draft(session, target.draft_id, "failed", clock.now_utc())
            await session.commit()
            _log(f"{target.kind}_content_refused")
            return REFUSED
        if not await lens.claim_draft(session, target.draft_id):
            # Another tap claimed it; its own row carries the write.
            await session.rollback()
            return STALE
        row = EchoChangeset(
            vault_ref=_new_vault_ref(),
            lens_gap_id=gap_id,
            lens_gap_draft_id=target.draft_id,
            purpose=target.kind,
            created_at=clock.now_utc(),
        )
        session.add(row)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return STALE
    if target.kind == PURPOSE_NOTE:
        return await _put_draft(session, client, clock, row, target, name, content)
    return await _post_link(session, client, clock, row, target)


async def write_gap_link(
    session: AsyncSession,
    client: VaultClient,
    clock: Clock,
    *,
    settings: Settings,
    gap_id: int,
    epoch: str,
    message_id: int | None = None,
) -> str:
    """«Да, записать» on the garden's link card: `write_gap_draft` for a
    link line only (module docstring)."""
    return await write_gap_draft(
        session, client, clock, settings=settings, gap_id=gap_id, epoch=epoch,
        message_id=message_id, kind=PURPOSE_LINK,
    )


async def write_gap_note(
    session: AsyncSession,
    client: VaultClient,
    clock: Clock,
    *,
    settings: Settings,
    gap_id: int,
    epoch: str,
    message_id: int | None = None,
) -> str:
    """«в Inbox» on the garden's drafted note: `write_gap_draft` for a
    note only (module docstring)."""
    return await write_gap_draft(
        session, client, clock, settings=settings, gap_id=gap_id, epoch=epoch,
        message_id=message_id, kind=PURPOSE_NOTE,
    )


async def _put_draft(
    session: AsyncSession,
    client: VaultClient,
    clock: Clock,
    row: EchoChangeset,
    target: lens.DraftTarget,
    name: str,
    content: str,
) -> str:
    """`put_echo_note` of a drafted note under the row's `vault_ref` (a
    first write or its replay), then settle the row and the draft by
    vaultd's answer, as `_post_link` does."""
    row_id, draft_id = row.id, target.draft_id
    try:
        await client.put_echo_note(name, content, row.vault_ref)
    except VaultError as exc:
        if exc.code not in _DEFINITE_REFUSALS:
            _log("note_" + UNAVAILABLE, changeset_id=row_id)
            return UNAVAILABLE
        await session.delete(row)
        await lens.finish_draft(session, draft_id, "failed", clock.now_utc())
        await session.commit()
        _log("note_" + REFUSED, changeset_id=row_id)
        return REFUSED
    await _confirm(session, row, clock.now_utc())
    await session.commit()
    _log("note_" + OK, changeset_id=row_id)
    return OK


async def _post_link(
    session: AsyncSession,
    client: VaultClient,
    clock: Clock,
    row: EchoChangeset,
    target: lens.DraftTarget,
) -> str:
    """`post_lens_link` under the row's `vault_ref` (a first write or its
    replay), then settle the row and the draft by vaultd's answer."""
    row_id, draft_id, gap_id = row.id, target.draft_id, target.gap_id
    try:
        put = await client.post_lens_link(
            list(zip(target.paths, target.shas, strict=True)), target.text, row.vault_ref
        )
    except VaultError as exc:
        if exc.code not in _DEFINITE_REFUSALS:
            _log("link_" + UNAVAILABLE, changeset_id=row_id)
            return UNAVAILABLE
        now = clock.now_utc()
        await session.delete(row)
        if exc.code == errors.CONFLICT:
            await lens.finish_draft(session, draft_id, "stale", now)
            outcome = CHANGED_SINCE
        else:
            await lens.finish_draft(session, draft_id, "failed", now)
            outcome = REFUSED
        await session.commit()
        _log("link_" + outcome, changeset_id=row_id)
        return outcome
    now = clock.now_utc()
    if put.refused == BRIDGES_FULL:
        # A rule refusal: nothing written, no changeset. The draft is
        # failed (the next «применить» asks again once there is room).
        await session.delete(row)
        await lens.finish_draft(session, draft_id, "failed", now)
        await session.commit()
        _log("link_" + BRIDGES_FULL, changeset_id=row_id)
        return BRIDGES_FULL
    if put.files == 0 and not put.replayed:
        # Both notes already link each other: vaultd recorded nothing.
        await session.delete(row)
        await lens.finish_draft(session, draft_id, "written", now)
        await lens.mark_gap_written(session, gap_id, now)
        await session.commit()
        _log("link_" + EXISTS, changeset_id=row_id)
        return EXISTS
    await _confirm(session, row, now)
    await session.commit()
    _log("link_" + OK, changeset_id=row_id)
    return OK


async def decline_gap_draft(
    session: AsyncSession,
    client: VaultClient,
    clock: Clock,
    *,
    gap_id: int,
    epoch: str,
    message_id: int | None = None,
) -> str:
    """«Нет» on the garden's link card, «не нужно» on a drafted note
    (module docstring). Returns `DECLINED`, `ADOPTED_BEFORE` (an earlier
    confirm whose answer was lost had written it after all: the row is
    confirmed, and `/lens undo` can take it back), `STALE` or
    `UNAVAILABLE` (the vault did not say whether it was written; nothing
    changed). Commits."""
    target = await lens.draft_target(session, gap_id, epoch, message_id=message_id)
    if target is None:
        await session.commit()
        return STALE
    row = await open_row(session, gap_id)
    if row is not None and row.purpose in (PURPOSE_LINK, PURPOSE_NOTE):
        settled = await settle_open(session, client, clock, row, draft_end="declined")
        if settled == UNAVAILABLE:
            return UNAVAILABLE
        if settled == OK:
            return ADOPTED_BEFORE
        return DECLINED
    await lens.finish_draft(session, target.draft_id, "declined", clock.now_utc())
    await session.commit()
    _log(f"{target.kind}_{DECLINED}")
    return DECLINED


async def settle_open(
    session: AsyncSession,
    client: VaultClient,
    clock: Clock,
    row: EchoChangeset,
    *,
    draft_end: str = "stale",
) -> str:
    """Settle an unconfirmed row no tap will replay (module docstring)
    by asking vaultd whether it holds the row's changeset, never by
    writing: `OK` when it does (the row is confirmed, its pending cards
    adopted, a still-researched gap moved to `done`), `NOTHING` when it
    does not (the row is deleted: nothing was written), `UNAVAILABLE`
    when the vault did not answer (the row stays). A link row's draft,
    when nothing was written, ends as `draft_end`. Commits."""
    row_id = row.id
    try:
        changes = await client.list_changes()
    except VaultError:
        _log("settle_" + UNAVAILABLE, changeset_id=row_id)
        return UNAVAILABLE
    if any(c.id == row.vault_ref and c.kind == "write" and c.writer == "echo" for c in changes):
        await _confirm(session, row, clock.now_utc())
        await session.commit()
        _log("settle_" + OK, changeset_id=row_id)
        return OK
    draft_id = row.lens_gap_draft_id
    await session.delete(row)
    if draft_id is not None:
        await lens.finish_draft(session, draft_id, draft_end, clock.now_utc())
    await session.commit()
    _log("settle_" + NOTHING, changeset_id=row_id)
    return NOTHING


async def orphan_rows(session: AsyncSession, now: datetime.datetime | None = None) -> list[EchoChangeset]:
    """Unconfirmed rows no tap reaches any more. An inbox row: its gap is
    gone or no longer `researched` (resolved by a recheck, or reopened).
    A garden draft's row (a link line or a drafted note): its draft is
    gone or no longer being written, or the row is LINK_ORPHAN_AGE old
    and its gap is no longer open."""
    rows = list(
        (
            await session.execute(
                select(EchoChangeset)
                .where(EchoChangeset.confirmed_at.is_(None))
                .order_by(EchoChangeset.id)
            )
        ).scalars().all()
    )
    gaps = await lens.research_gaps(
        session, [row.lens_gap_id for row in rows if row.lens_gap_id is not None]
    )
    orphans = []
    for row in rows:
        gap = gaps.get(row.lens_gap_id) if row.lens_gap_id is not None else None
        if row.purpose == PURPOSE_RESEARCH:
            if gap is None or gap.status != "researched":
                orphans.append(row)
            continue
        status = (
            await lens.draft_status(session, row.lens_gap_draft_id)
            if row.lens_gap_draft_id is not None
            else None
        )
        old = now is None or row.created_at <= now - LINK_ORPHAN_AGE
        if status != "writing" or (old and (gap is None or gap.status != "open")):
            orphans.append(row)
    return orphans


async def undo_last(
    session: AsyncSession, client: VaultClient, clock: Clock
) -> tuple[str, str | None]:
    """`/lens undo` (module docstring). Returns `(outcome, purpose)`: the
    outcome is `UNDONE`, `PARTIAL` (a link line taken back from one note
    only: the other was edited since), `NOTHING`, `EXPIRED`, `CHANGED`,
    `REFUSED` (vaultd refused, e.g. Echo's hourly undo cap) or
    `UNAVAILABLE`; the purpose is the row's (`research`, `link` or `note`), None
    when there is no row. Commits."""
    now = clock.now_utc()
    cutoff = now - datetime.timedelta(days=UNDO_WINDOW_DAYS)
    row = (
        await session.execute(
            select(EchoChangeset)
            .where(
                EchoChangeset.confirmed_at.is_not(None),
                EchoChangeset.undone_at.is_(None),
                EchoChangeset.confirmed_at >= cutoff,
            )
            .order_by(EchoChangeset.confirmed_at.desc(), EchoChangeset.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return NOTHING, None
    purpose = row.purpose
    outcome, restored, refused = await _undo_ref(client, row.vault_ref)
    if outcome is not None:
        _log(f"undo_{outcome}", changeset_id=row.id)
        return outcome, purpose
    if restored == 0 and not await _undone_in_vault(client, row.vault_ref):
        _log(f"undo_{CHANGED}", changeset_id=row.id)
        return CHANGED, purpose
    row.undone_at = now
    await session.commit()
    outcome = PARTIAL if restored and refused else UNDONE
    _log(f"undo_{outcome}", changeset_id=row.id)
    return outcome, purpose


async def _undone_in_vault(client: VaultClient, vault_ref: str) -> bool:
    """Whether vaultd's index already marks this changeset undone: an
    earlier `/lens undo` whose answer was lost took the note back, and a
    retry finds nothing left to restore. Without this the retry would
    say «меняли» and stick on the same row for the whole window."""
    try:
        changes = await client.list_changes()
    except VaultError:
        return False
    return any(c.id == vault_ref and c.writer == "echo" and c.undone for c in changes)


async def _undo_ref(client: VaultClient, vault_ref: str) -> tuple[str | None, int, int]:
    """Echo's one undo call: `(failure outcome or None, files restored,
    files refused)`."""
    try:
        result = await client.undo_changeset(vault_ref, writer="echo")
    except VaultError as exc:
        if exc.code == errors.NOT_FOUND:
            return EXPIRED, 0, 0
        if exc.code == errors.REFUSED:
            return REFUSED, 0, 0
        return UNAVAILABLE, 0, 0
    return None, result.restored, result.refused


# -- stream notes (/flows notes) ---------------------------------------------------

STREAMS_REF_PREFIX = "streams_"
STREAMS_PURPOSE = "streams"


@dataclass(frozen=True)
class StreamNotesResult:
    """What `/flows notes` did. `outcome` is OK, EMPTY (no tag stream to
    write), REFUSED (the vault refused every note: no inbox, an older
    vault service) or UNAVAILABLE (the vault stopped answering; the
    counts say how far it got). `skipped` notes the vault refused,
    `screened` ones the content screen refused, `omitted` streams that
    got no note at all (over the cap, or no usable file name)."""

    outcome: str
    written: int = 0
    unchanged: int = 0
    skipped: int = 0
    screened: int = 0
    omitted: int = 0


async def write_stream_notes(client: VaultClient, flows: object) -> StreamNotesResult:
    """Write or refresh one note per tag stream of a cached `get_flows`
    payload (module docstring). A note vaultd refuses -- the user edited
    it, the name is taken, a cap -- or whose text the content screen
    refuses is counted and left alone; the rest still go."""
    notes = stream_note.notes_for(flows)
    if not notes:
        return StreamNotesResult(EMPTY)
    omitted = max(0, stream_note.tag_stream_count(flows) - len(notes))
    vault_ref = STREAMS_REF_PREFIX + secrets.token_hex(12)
    written = unchanged = skipped = screened = 0

    def result(outcome: str) -> StreamNotesResult:
        return StreamNotesResult(outcome, written, unchanged, skipped, screened, omitted)

    for name, key, body in notes:
        try:
            note_checks.check_content(body)
        except note_checks.Refused:
            screened += 1
            continue
        try:
            put = await client.put_stream_note(name, key, body, vault_ref)
        except VaultError as exc:
            if exc.code in _DEFINITE_REFUSALS:
                skipped += 1
                continue
            _log(f"streams_{UNAVAILABLE}")
            return result(UNAVAILABLE)
        if put.changed:
            written += 1
        else:
            unchanged += 1
    # Every note refused and none accepted is not twelve edited notes: the
    # vault has no inbox, or its service does not know the route yet.
    outcome = REFUSED if skipped and not (written or unchanged) else OK
    _log(f"streams_{outcome}")
    return result(outcome)


async def undo_stream_notes(client: VaultClient) -> str:
    """`/flows notes undo`: take back the last stream-note write, and
    only the last. Returns `UNDONE`, `NOTHING` (there is none, or the
    last one is already undone), `EXPIRED`, `CHANGED` (every note in it
    was edited since), `REFUSED` or `UNAVAILABLE`.

    One level on purpose: the target is always the newest stream write,
    undone or not. So a retry after an undo whose answer was lost finds
    it undone and stops, instead of taking back the write before it."""
    outcome, _ = await _undo_newest(client, STREAMS_PURPOSE, "streams")
    return outcome


async def _undo_newest(client: VaultClient, purpose: str, log_prefix: str) -> tuple[str, list[str]]:
    """Undo the newest Echo write of `purpose`, one level only (see
    `undo_stream_notes`): `(outcome, the paths that changeset held)`.
    Both the stream notes' and the boards' undo come through here, and
    so through the one `_undo_ref` call."""
    try:
        changes = await client.list_changes()
    except VaultError:
        _log(f"{log_prefix}_undo_{UNAVAILABLE}")
        return UNAVAILABLE, []
    mine = [c for c in changes if c.writer == "echo" and c.purpose == purpose and c.kind == "write"]
    if not mine:
        return NOTHING, []
    newest = max(mine, key=lambda c: c.time)
    if newest.undone:
        return NOTHING, []
    outcome, restored, _refused = await _undo_ref(client, newest.id)
    if outcome is None:
        outcome = UNDONE if restored else CHANGED
    _log(f"{log_prefix}_undo_{outcome}")
    return outcome, [f.path for f in newest.files]


# -- task boards (app/planner/board_job.py, /boards) -----------------------------------

BOARDS_REF_PREFIX = "boards_"
BOARDS_PURPOSE = "boards"
# write_board's outcomes besides OK, REFUSED and UNAVAILABLE: the board
# changed since it was read (vaultd's 409), and nothing was written.
BOARD_CHANGED = "board_changed"


def new_boards_ref() -> str:
    """One fresh changeset id per board-sync pass: every board it writes
    goes into that one changeset, which `/boards undo` takes back whole."""
    return BOARDS_REF_PREFIX + secrets.token_hex(12)


@dataclass(frozen=True)
class BoardWrite:
    """What `write_board` did: `outcome` is OK (written, or nothing to
    change: `changed` says which), BOARD_CHANGED (the 409: nothing
    written), REFUSED (vaultd refused the batch: nothing written) or
    UNAVAILABLE (no answer: whether it was written is unknown, and the
    next pass reads the board again)."""

    outcome: str
    changed: bool = False


async def write_board(client: VaultClient, name: str, if_sha256: str, ops: list[dict], changeset: str) -> BoardWrite:
    """Apply one board's card operations through vaultd's `POST
    /v1/boards`, as part of `changeset`.

    The one write into the vault Echo makes without a tap: the board-sync
    job (app/planner/board_job.py, its own job kind and never an idle
    job) is its only caller, a documented exception that
    tests/test_echo_isolation.py names. The batch was built by
    app/planner/board_sync.py, which screens every card text the way
    vaultd does, so a refusal here is a surprise, not a routine skip.
    The log carries the outcome only, never the board's name or a card."""
    if not ops:
        return BoardWrite(OK)
    try:
        post = await client.post_board(name, if_sha256, ops, changeset)
    except VaultError as exc:
        outcome = REFUSED if exc.code in _DEFINITE_REFUSALS else UNAVAILABLE
        _log(f"boards_{outcome}")
        return BoardWrite(outcome)
    if post.conflict:
        _log(f"boards_{BOARD_CHANGED}")
        return BoardWrite(BOARD_CHANGED)
    _log(f"boards_{OK}")
    return BoardWrite(OK, changed=post.changed)


async def undo_boards(client: VaultClient) -> tuple[str, list[str]]:
    """`/boards undo`: take back the last board-sync write, one level
    only, exactly as `/flows notes undo` does for stream notes. Returns
    the outcome and the board names that write held. The planner side of
    that pass is not undone: it is the planner's own state."""
    return await _undo_newest(client, BOARDS_PURPOSE, "boards")
