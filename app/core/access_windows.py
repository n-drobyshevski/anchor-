"""Access windows: `/vault notes on` and `/claude library on` last two weeks.

docs/decisions.md, "Access windows for notes and the library". Both
switches used to stay on until the user turned them off. Now each opens
for a fixed number of days (NOTES_WINDOW_DAYS, CLAUDE_LIBRARY_WINDOW_DAYS,
14 each), and:

- ACCESS_WINDOW_REMIND_H (24) hours before it lapses, one Telegram
  message says so, with «Продлить на 2 недели» (app/tg/access_windows.py);
- when it lapses it is turned off exactly as the user's own `off` turns it
  off. For notes that means app/vault/consent.py's deletion of everything
  derived from notes, the lens and the garden included; for the library,
  reading and writing both.

Turning a switch on while it is on extends it from now: that is the
button, and typing the command again works the same way.

This module decides; app/tg/access_windows.py sends. The heartbeat
(app/worker.py) calls `maybe_enqueue` once a minute, and every job it
queues names the window's `until`, so a window that was extended or
turned off in the meantime makes the job a no-op rather than closing
the new one.

**Enforcement.** The library is checked at read time as well
(`library_open`, used by app/web/mcp_claude.py), so it closes on the
minute whatever the queue is doing. Notes are closed by the job, a
minute or two after `until` at most: the notes gate is a SQL join on
`user_state.notes_consent` in a dozen queries, and the consent flag
stays the one switch they read.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.clock import Clock
from app.db.jobs import enqueue_job
from app.db.models import UserState
from app.web import oauth_store

logger = logging.getLogger(__name__)

ACCESS_WINDOW = "access_window"

NOTES = "notes"
LIBRARY = "library"
KINDS = (NOTES, LIBRARY)

REMIND = "remind"
EXPIRE = "expire"
ACTIONS = (REMIND, EXPIRE)


async def _state(session: AsyncSession) -> UserState:
    """user_state, read fresh: consent changes by a targeted UPDATE
    (app/vault/consent.py), which an already-loaded row does not see
    under expire_on_commit=False."""
    result = await session.execute(
        select(UserState).where(UserState.id == 1).execution_options(populate_existing=True)
    )
    return result.scalar_one()


def notes_until(settings: Settings, clock: Clock) -> datetime.datetime:
    return clock.now_utc() + datetime.timedelta(days=settings.NOTES_WINDOW_DAYS)


def library_until(settings: Settings, clock: Clock) -> datetime.datetime:
    return clock.now_utc() + datetime.timedelta(days=settings.CLAUDE_LIBRARY_WINDOW_DAYS)


def library_open(connection, clock: Clock) -> bool:
    """Is the library readable right now? Its switch, and its window.

    A null `library_until` with the switch on cannot be written any more
    (set_library refuses it), and the migration gave every open library
    a window; it reads as open so that a row from before the migration
    is never closed early by a missing value.
    """
    if connection is None or not connection.library_read:
        return False
    return connection.library_until is None or connection.library_until > clock.now_utc()


@dataclasses.dataclass(frozen=True)
class Due:
    action: str  # remind | expire
    kind: str  # notes | library
    until: datetime.datetime
    connection_id: int | None = None

    def payload(self) -> dict:
        return {
            "action": self.action,
            "kind": self.kind,
            "until": self.until.isoformat(),
            "connection_id": self.connection_id,
        }

    def dedup_key(self) -> str:
        return f"{ACCESS_WINDOW}:{self.action}:{self.kind}:{self.until.isoformat()}"


def _due_for(
    kind: str,
    until: datetime.datetime | None,
    warned: datetime.datetime | None,
    now: datetime.datetime,
    remind: datetime.timedelta,
    connection_id: int | None = None,
) -> Due | None:
    if until is None:
        return None
    if until <= now:
        return Due(EXPIRE, kind, until, connection_id)
    if until - remind <= now and warned != until:
        return Due(REMIND, kind, until, connection_id)
    return None


async def due(session: AsyncSession, settings: Settings, clock: Clock) -> list[Due]:
    """What the windows need right now: a reminder, a lapse, or nothing."""
    now = clock.now_utc()
    remind = datetime.timedelta(hours=settings.ACCESS_WINDOW_REMIND_H)
    found = []
    state = await _state(session)
    if state.notes_consent:
        item = _due_for(NOTES, state.notes_consent_until, state.notes_warned_until, now, remind)
        if item is not None:
            found.append(item)
    connection = await oauth_store.current_connection(session, clock)
    if connection is not None and connection.library_read:
        item = _due_for(
            LIBRARY,
            connection.library_until,
            connection.library_warned_until,
            now,
            remind,
            connection.id,
        )
        if item is not None:
            found.append(item)
    return found


async def maybe_enqueue(session: AsyncSession, settings: Settings, clock: Clock) -> int:
    """The heartbeat's step: queue a job per window that needs one.

    Deduplicated on (action, kind, until), so a minute's repeat queues
    nothing and an extended window gets fresh jobs of its own.
    """
    queued = 0
    for item in await due(session, settings, clock):
        if await enqueue_job(session, ACCESS_WINDOW, item.payload(), dedup_key=item.dedup_key()):
            queued += 1
            logger.info(
                "access window job queued",
                extra={"event": ACCESS_WINDOW, "kind": item.kind, "action": item.action},
            )
    return queued


def parse(payload: dict) -> Due:
    action, kind = payload.get("action"), payload.get("kind")
    if action not in ACTIONS or kind not in KINDS:
        raise ValueError(f"bad access window payload: {action!r}, {kind!r}")
    return Due(
        action,
        kind,
        datetime.datetime.fromisoformat(payload["until"]),
        payload.get("connection_id"),
    )


async def is_current(session: AsyncSession, clock: Clock, item: Due) -> bool:
    """Is the window this job was queued for still the one that is open?"""
    if item.kind == NOTES:
        state = await _state(session)
        return bool(state.notes_consent) and state.notes_consent_until == item.until
    connection = await oauth_store.current_connection(session, clock)
    return (
        connection is not None
        and connection.id == item.connection_id
        and connection.library_read
        and connection.library_until == item.until
    )


async def is_closed(session: AsyncSession, clock: Clock, kind: str) -> bool:
    """Is the switch off now? (A lapse notice is sent only then: a window
    the user reopened in the meantime needs no "closed" message.)"""
    if kind == NOTES:
        return not (await _state(session)).notes_consent
    connection = await oauth_store.current_connection(session, clock)
    return connection is None or not connection.library_read


async def expire(session: AsyncSession, clock: Clock, item: Due) -> bool:
    """Lapse the window if it is still the one the job was queued for.
    True when this call closed it. The same path as the user's `off`."""
    if not await is_current(session, clock, item) or item.until > clock.now_utc():
        return False
    if item.kind == NOTES:
        # Imported here: app/vault/consent.py is the vault package's one
        # user_state writer, and this module is not part of that package.
        from app.vault import consent as vault_consent

        deleted = await vault_consent.set_notes_consent(session, False)
        logger.info(
            "access window lapsed", extra={"event": ACCESS_WINDOW, "kind": NOTES, "count": deleted}
        )
    else:
        await oauth_store.set_library(session, clock, False)
        logger.info("access window lapsed", extra={"event": ACCESS_WINDOW, "kind": LIBRARY})
    return True


async def mark_warned(session: AsyncSession, item: Due) -> None:
    if item.kind == NOTES:
        from app.vault import consent as vault_consent

        await vault_consent.mark_notes_warned(session, item.until)
    else:
        await oauth_store.mark_library_warned(session, item.connection_id, item.until)


async def extend(
    session: AsyncSession, settings: Settings, clock: Clock, kind: str
) -> datetime.datetime | None:
    """«Продлить»: open the window again from now. None when there is
    nothing to extend: the library with no live Claude connection."""
    if kind == NOTES:
        from app.vault import consent as vault_consent

        until = notes_until(settings, clock)
        await vault_consent.set_notes_consent(session, True, until=until)
        return until
    until = library_until(settings, clock)
    connection = await oauth_store.set_library(session, clock, True, until=until)
    return until if connection is not None else None
