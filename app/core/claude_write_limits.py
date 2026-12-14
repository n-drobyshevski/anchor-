"""Bot-side caps on Claude's writes, mirroring vaultd's own copy
(anchor-claude-write-plan.md section 6.4, section 14 (rev. 3);
vaultd/vaultd/config.py, limits.py and undo.py hold vaultd's copy).

**Two kinds of cap.** The rate/volume caps in `SPECS` (files and
changesets, creates and bytes per day, undos, folders, moves) are
settings: the user tunes them by hand from Telegram (`/claude limits`)
or the web app's state screen, within each spec's bounds
(docs/decisions.md, "Claude write caps become settings"). The module
constants below are their defaults. An override is one
`claude_write_limit` row; `effective` overlays them. Never from the
environment -- a deploy still cannot widen them by pasting a variable.
`BYTES_PER_FILE`, `MAX_FOLDER_DEPTH` and `CHANGESET_IDLE` stay
constants: the first two touch vaultd's own body and path limits.

**vaultd's copy.** vaultd enforces seven of the nine caps itself
(`VAULT_KEYS`; creates and bytes per day are the bot's alone).
`set_limit` marks `vault_status.limits_push_pending`, and `push`
sends the full effective set to `PUT /v1/limits`. `reconcile` compares
vaultd's copy (`GET /v1/limits`) with the bot's on every vault sync
pass and pushes when they differ, so any drift heals itself. Until
then the two copies can disagree -- whichever is stricter wins, which
is the safe direction.

**Counter reset.** `reset_counters` stamps
`vault_status.claude_counters_reset_at`: every hourly and daily cap
(creates, bytes, changesets, undos, folders, moves) then counts only
changesets started at or after it, and the next write opens a fresh
changeset, so the per-changeset caps start over too. The ledger itself
is untouched -- undo still needs it. vaultd gets the same moment as
`counters_reset_at` (unix seconds) alongside its seven caps, through
the same push/reconcile path; the key is sent only once a reset has
happened, so a vaultd that predates it keeps working until then.

All caps except `CREATES_PER_DAY`/`BYTES_PER_CONNECTION_PER_DAY`/
`CHANGESETS_PER_HOUR`/`UNDOS_PER_HOUR`/`FOLDERS_PER_DAY`/`MOVES_PER_DAY`
are checked directly against an argument or a `claude_changeset` row
already in hand; those are enforced by summing `claude_changeset`
(app/web/claude_write.py) -- ledger-backed, not an in-memory tracker,
so a worker restart cannot loosen them.

**FILES_PER_CHANGESET covers content writes only** (`update_note`,
`create_note`, and the vault-org plan's `set_properties`, one file each;
a property patch's bytes are its new frontmatter block's) -- rev. 3 splits a rename's own files off into
`MOVE_FILES_PER_CHANGESET`/`MOVES_PER_DAY`, entirely separate. The bot
cannot know in advance how many folders a nested `create_note`/
`rename_note` will need (vaultd resolves the tree), so
`FOLDERS_PER_CHANGESET`/`FOLDERS_PER_DAY` and the move caps are
enforced authoritatively by vaultd itself (app/vault/client.py's
`folders_created`/`files_moved`); the bot's own check against its
ledger, before ever calling vaultd, is a fast local rejection once a
budget is already exhausted -- the same belt-and-suspenders shape as
every other mirrored cap here.
"""

from __future__ import annotations

import datetime
import logging
from dataclasses import asdict, dataclass

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.clock import Clock
from app.db.models import ClaudeWriteLimit, VaultStatus
from app.vault.client import VaultClient
from app.vault.errors import VaultError

logger = logging.getLogger(__name__)

FILES_PER_CHANGESET = 20
CHANGESETS_PER_HOUR = 4
CREATES_PER_DAY = 40
BYTES_PER_FILE = 64 * 1024
BYTES_PER_CONNECTION_PER_DAY = 512 * 1024
UNDOS_PER_HOUR = 4

# Rev. 3 (anchor-claude-write-plan.md section 14): folder auto-creation
# and the move budget, mirroring vaultd's own copy exactly.
FOLDERS_PER_CHANGESET = 3
FOLDERS_PER_DAY = 10
MAX_FOLDER_DEPTH = 4
MOVE_FILES_PER_CHANGESET = 20
MOVES_PER_DAY = 60

# A changeset is all writes by one connection within this idle window
# (plan section 6.3): reuse the open one if the last write was under
# this long ago, else mint a new one.
CHANGESET_IDLE = datetime.timedelta(minutes=10)


@dataclass(frozen=True)
class Spec:
    default: int
    min: int
    max: int
    label: str


# Order is display order (Telegram and the web app). Keys match
# vaultd's limits.py; bounds must match too for the seven it shares.
SPECS: dict[str, Spec] = {
    "files_per_changeset": Spec(FILES_PER_CHANGESET, 1, 200, "Файлов в одном пакете"),
    "changesets_per_hour": Spec(CHANGESETS_PER_HOUR, 0, 60, "Пакетов в час"),
    "creates_per_day": Spec(CREATES_PER_DAY, 0, 500, "Новых заметок в день"),
    "bytes_per_day": Spec(BYTES_PER_CONNECTION_PER_DAY, 0, 8 * 1024 * 1024, "Объём текста в день"),
    "undos_per_hour": Spec(UNDOS_PER_HOUR, 0, 60, "Откатов в час"),
    "folders_per_changeset": Spec(FOLDERS_PER_CHANGESET, 0, 20, "Новых папок в пакете"),
    "folders_per_day": Spec(FOLDERS_PER_DAY, 0, 100, "Новых папок в день"),
    "move_files_per_changeset": Spec(MOVE_FILES_PER_CHANGESET, 1, 200, "Файлов при переносе в пакете"),
    "moves_per_day": Spec(MOVES_PER_DAY, 0, 600, "Файлов при переносах в день"),
}

# The caps vaultd enforces too (and so receives on a push).
VAULT_KEYS = (
    "files_per_changeset",
    "changesets_per_hour",
    "undos_per_hour",
    "folders_per_changeset",
    "folders_per_day",
    "move_files_per_changeset",
    "moves_per_day",
)


@dataclass(frozen=True)
class Limits:
    files_per_changeset: int = FILES_PER_CHANGESET
    changesets_per_hour: int = CHANGESETS_PER_HOUR
    creates_per_day: int = CREATES_PER_DAY
    bytes_per_day: int = BYTES_PER_CONNECTION_PER_DAY
    undos_per_hour: int = UNDOS_PER_HOUR
    folders_per_changeset: int = FOLDERS_PER_CHANGESET
    folders_per_day: int = FOLDERS_PER_DAY
    move_files_per_changeset: int = MOVE_FILES_PER_CHANGESET
    moves_per_day: int = MOVES_PER_DAY

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


DEFAULTS = Limits()


class LimitError(ValueError):
    """An unknown cap name, or a value outside its spec's bounds."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code  # "unknown_key" | "out_of_range"


async def overrides(session: AsyncSession) -> dict[str, int]:
    """The user's overrides, name -> value; unknown names are ignored."""
    rows = (await session.execute(select(ClaudeWriteLimit))).scalars().all()
    return {row.name: row.value for row in rows if row.name in SPECS}


# Every cap at its spec's maximum: what `effective` answers while the
# caps are lifted (`lift`).
MAXIMUMS = Limits(**{key: spec.max for key, spec in SPECS.items()})

# `/claude limits off [часы]`: how long by default, and at most.
LIFT_DEFAULT_HOURS = 3
LIFT_MAX_HOURS = 24


async def lifted_until(session: AsyncSession, clock: Clock) -> datetime.datetime | None:
    """While the caps are lifted, until when; else None."""
    until = (
        await session.execute(select(VaultStatus.claude_unlimited_until).where(VaultStatus.id == 1))
    ).scalar_one_or_none()
    if until is None or until <= clock.now_utc():
        return None
    return until


async def lift_left(session: AsyncSession, clock: Clock) -> datetime.timedelta | None:
    """While the caps are lifted, how long is left; else None."""
    until = await lifted_until(session, clock)
    return None if until is None else until - clock.now_utc()


def format_left(left: datetime.timedelta) -> str:
    """«2 ч 15 мин», «40 мин»: what is left of a lift, rounded up to a minute."""
    minutes = max(1, -(-int(left.total_seconds()) // 60))
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} ч {minutes} мин"
    return f"{hours} ч" if hours else f"{minutes} мин"


async def lift(session: AsyncSession, clock: Clock, hours: int) -> datetime.datetime:
    """Lift every cap to its maximum for `hours` (1..LIFT_MAX_HOURS), and
    start the counters over, so the open changeset closes and the next
    write starts a fresh one. Commits and marks vaultd's copy as needing
    a push. Returns the end. The caps come back by themselves: once the
    moment passes `effective` answers the user's own caps again, and the
    vault sync pass's `reconcile` pushes them to vaultd."""
    if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= LIFT_MAX_HOURS:
        raise LimitError("out_of_range")
    now = clock.now_utc().replace(microsecond=0)
    until = now + datetime.timedelta(hours=hours)
    stmt = (
        pg_insert(VaultStatus)
        .values(id=1, claude_unlimited_until=until, claude_counters_reset_at=now, limits_push_pending=True)
        .on_conflict_do_update(
            index_elements=[VaultStatus.id],
            set_={
                "claude_unlimited_until": until,
                "claude_counters_reset_at": now,
                "limits_push_pending": True,
            },
        )
    )
    await session.execute(stmt)
    await session.commit()
    logger.info("claude write limits lifted", extra={"event": "claude_limits_lifted", "count": hours})
    return until


async def restore(session: AsyncSession) -> None:
    """End a lift now: the user's own caps are in force again."""
    stmt = (
        pg_insert(VaultStatus)
        .values(id=1, claude_unlimited_until=None, limits_push_pending=True)
        .on_conflict_do_update(
            index_elements=[VaultStatus.id],
            set_={"claude_unlimited_until": None, "limits_push_pending": True},
        )
    )
    await session.execute(stmt)
    await session.commit()
    logger.info("claude write limits restored", extra={"event": "claude_limits_restored"})


async def effective(session: AsyncSession, clock: Clock) -> Limits:
    """The caps in force right now: every cap at its maximum while they
    are lifted (`lift`); otherwise the defaults with the overrides on
    top. An override outside its current bounds (bounds narrowed in a
    later release) is clamped, never trusted as-is."""
    if await lifted_until(session, clock) is not None:
        return MAXIMUMS
    values = DEFAULTS.as_dict()
    for name, value in (await overrides(session)).items():
        spec = SPECS[name]
        values[name] = min(max(value, spec.min), spec.max)
    return Limits(**values)


def check_value(key: str, value: int) -> None:
    spec = SPECS.get(key)
    if spec is None:
        raise LimitError("unknown_key")
    if isinstance(value, bool) or not isinstance(value, int) or not spec.min <= value <= spec.max:
        raise LimitError("out_of_range")
    # Shown and edited in whole KB everywhere (Telegram and the web), so
    # a byte count between two KB could neither be displayed nor typed.
    if key == "bytes_per_day" and value % 1024:
        raise LimitError("out_of_range")


async def _mark_push_pending(session: AsyncSession, pending: bool) -> None:
    stmt = (
        pg_insert(VaultStatus)
        .values(id=1, limits_push_pending=pending)
        .on_conflict_do_update(index_elements=[VaultStatus.id], set_={"limits_push_pending": pending})
    )
    await session.execute(stmt)


async def set_limit(session: AsyncSession, clock: Clock, key: str, value: int | None) -> Limits:
    """Set one cap (`value`), or put it back to its default (`None`).
    Commits, marks vaultd's copy as needing a push, and returns the new
    effective caps. Raises LimitError without touching the DB."""
    if value is None:
        if key not in SPECS:
            raise LimitError("unknown_key")
        await session.execute(delete(ClaudeWriteLimit).where(ClaudeWriteLimit.name == key))
    else:
        check_value(key, value)
        stmt = pg_insert(ClaudeWriteLimit).values(name=key, value=value, updated_at=clock.now_utc())
        stmt = stmt.on_conflict_do_update(
            index_elements=[ClaudeWriteLimit.name],
            set_={"value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at},
        )
        await session.execute(stmt)
    if key in VAULT_KEYS:
        await _mark_push_pending(session, True)
    await session.commit()
    logger.info("claude write limit set", extra={"event": "claude_limit_set", "fields": key})
    return await effective(session, clock)


async def reset_all(session: AsyncSession) -> Limits:
    """Every cap back to its default."""
    await session.execute(delete(ClaudeWriteLimit))
    await _mark_push_pending(session, True)
    await session.commit()
    logger.info("claude write limits reset", extra={"event": "claude_limit_reset"})
    return DEFAULTS


RESET_KEY = "counters_reset_at"


async def counters_reset_at(session: AsyncSession) -> datetime.datetime | None:
    """The user's last counter reset, or None if never."""
    row = await session.get(VaultStatus, 1)
    return row.claude_counters_reset_at if row is not None else None


def since(window_start: datetime.datetime, reset_at: datetime.datetime | None) -> datetime.datetime:
    """Where a cap's counting window starts: its own start, or the last
    counter reset if that is later."""
    return window_start if reset_at is None else max(window_start, reset_at)


async def reset_counters(session: AsyncSession, clock: Clock) -> datetime.datetime:
    """Start every hourly and daily count over from now. Whole seconds,
    so the bot's moment and vaultd's (unix seconds) are the same one.
    Commits and marks vaultd's copy as needing a push."""
    now = clock.now_utc().replace(microsecond=0)
    stmt = (
        pg_insert(VaultStatus)
        .values(id=1, claude_counters_reset_at=now, limits_push_pending=True)
        .on_conflict_do_update(
            index_elements=[VaultStatus.id],
            set_={"claude_counters_reset_at": now, "limits_push_pending": True},
        )
    )
    await session.execute(stmt)
    await session.commit()
    logger.info("claude write counters reset", extra={"event": "claude_counters_reset"})
    return now


async def push_pending(session: AsyncSession) -> bool:
    row = await session.get(VaultStatus, 1)
    return bool(row is not None and row.limits_push_pending)


def _vault_subset(limits: Limits, reset_at: datetime.datetime | None) -> dict[str, int]:
    values = limits.as_dict()
    subset = {key: values[key] for key in VAULT_KEYS}
    if reset_at is not None:
        subset[RESET_KEY] = int(reset_at.timestamp())
    return subset


async def _wanted(session: AsyncSession, clock: Clock) -> dict[str, int]:
    return _vault_subset(await effective(session, clock), await counters_reset_at(session))


def _held(values: dict[str, int]) -> dict[str, int]:
    """vaultd's copy as comparable with `_wanted`: a vaultd that knows
    the reset key reports 0 for "never", which the bot leaves out."""
    return {k: v for k, v in values.items() if not (k == RESET_KEY and v == 0)}


async def _settle(session: AsyncSession, landed: dict, clock: Clock) -> None:
    """Clear the pending mark only if what vaultd now holds is what the
    bot wants *now*, read after the request: a cap changed while the
    PUT was in flight (another tab, Telegram) leaves it pending, and the
    next reconcile sends the newer values."""
    await session.commit()  # a fresh transaction, so `effective` sees the latest
    if _held(landed) == await _wanted(session, clock):
        await _mark_push_pending(session, False)
        await session.commit()


async def push(session: AsyncSession, client, clock: Clock) -> bool:
    """Send vaultd the full effective set of its seven caps. True if the
    PUT landed; False leaves the change pending, and the next
    `reconcile` retries it."""
    want = await _wanted(session, clock)
    try:
        landed = await client.put_limits(want)
    except VaultError as exc:
        logger.warning("claude write limits push deferred", extra={"error_code": exc.code})
        return False
    await _settle(session, landed, clock)
    return True


async def reconcile(session: AsyncSession, client, clock: Clock) -> bool:
    """Make vaultd's copy match the bot's: read `GET /v1/limits` and
    push only when it differs. Self-healing, so it covers every way the
    two can drift -- a failed push, two pushes landing out of order, a
    lost or unreadable `limits.json`, a `/v1/purge` that reset vaultd's
    copy after a cap was set. Called by every vault sync pass, and by
    `/state`'s and `/vault`'s probe while a change is pending (the sync
    pass does not run in `status` mode). True when the copies match."""
    try:
        held = await client.get_limits()
    except VaultError as exc:
        logger.warning("claude write limits check deferred", extra={"error_code": exc.code})
        return False
    if _held(held) == await _wanted(session, clock):
        if await push_pending(session):
            await _settle(session, held, clock)
        return True
    return await push(session, client, clock)


async def set_and_push(
    session: AsyncSession,
    settings: Settings,
    clock: Clock,
    key: str,
    value: int | None,
    client_factory=VaultClient.from_settings,
) -> tuple[Limits, bool | None]:
    """`set_limit` (or `reset_all` for `key == "*"`), then push vaultd's
    copy straight away -- what Telegram and the web app both call.
    Returns the new caps and whether the push landed: True, False
    (saved; the vault sync pass will retry), or None (nothing to push:
    a bot-only cap, or the vault is off)."""
    if key == "*":
        new = await reset_all(session)
    else:
        new = await set_limit(session, clock, key, value)
    if (key != "*" and key not in VAULT_KEYS) or settings.VAULT_MODE == "off":
        return new, None
    return new, await push(session, client_factory(settings), clock)


async def reset_counters_and_push(
    session: AsyncSession, settings: Settings, clock: Clock, client_factory=VaultClient.from_settings
) -> bool | None:
    """`reset_counters`, then push vaultd's copy straight away, like
    `set_and_push`. True, False (saved; the sync pass retries) or None
    (the vault is off)."""
    await reset_counters(session, clock)
    if settings.VAULT_MODE == "off":
        return None
    return await push(session, client_factory(settings), clock)


async def lift_and_push(
    session: AsyncSession,
    settings: Settings,
    clock: Clock,
    hours: int | None,
    client_factory=VaultClient.from_settings,
) -> tuple[datetime.datetime | None, bool | None]:
    """`lift` for `hours`, or `restore` for None, then push vaultd's copy
    straight away, like `set_and_push`. Returns the lift's end (None
    after a restore) and whether the push landed: True, False (saved;
    the sync pass retries) or None (the vault is off)."""
    until = None
    if hours is None:
        await restore(session)
    else:
        until = await lift(session, clock, hours)
    if settings.VAULT_MODE == "off":
        return until, None
    return until, await push(session, client_factory(settings), clock)


def format_value(key: str, value: int) -> str:
    if key == "bytes_per_day":
        return f"{value // 1024} КБ"
    return str(value)


def parse_value(key: str, raw: str) -> int | None:
    """A typed value: a plain integer. `bytes_per_day` is typed in KB,
    like it is shown (`512`), or with a unit (`512k`, `2m`). None if it
    is not a number at all -- ASCII digits only: `str.isdigit` also
    accepts `²`, which `int` then refuses."""
    raw = raw.strip().lower()
    factor = 1024 if key == "bytes_per_day" else 1
    if key == "bytes_per_day" and raw[-1:] in ("k", "m", "к", "м"):
        factor = 1024 if raw[-1] in ("k", "к") else 1024 * 1024
        raw = raw[:-1]
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 9:
        return None
    return int(raw) * factor
