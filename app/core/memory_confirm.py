"""Memory confirmation: «Спрашивать перед записью» (R2).

anchor-recall-skills-plan.md section 4; docs/decisions.md, "Memory
confirmation is one card a day". The extractor (app/core/extract.py)
decides what is worth remembering; with this switch on, the user decides
whether it is remembered.

- **Held, not written.** While `confirming()` is true, a fact the
  extractor would have written (identity, preference or event, at or
  above MEMORY_AUTOWRITE_MIN_CONF, past the secret check) becomes a
  pending `memory_candidate` (`hold`). A fact already in memory is not
  asked about again; neither is one already waiting. Rules are untouched:
  they were never auto-written and stay proposals. `/remember` is the
  user's own write and is never held.
- **One card a day.** The heartbeat (app/worker.py) calls `maybe_enqueue`
  each minute. A card is due when something is pending, no card has gone
  out today (local date), and the conversation has gone quiet: no chat or
  check-in message for SCENE_IDLE_HOURS, the rule that closes a scene,
  read without waiting for the next message to close it. The job
  (app/tg/memory_confirm.py) waits for an allowed moment (pause, /quiet,
  quiet hours) rather than being dropped.
- **Decided on the card.** ✓ writes through app/core/memory.write_memory,
  so dedupe and supersede work as they always did; ✖ rejects; «Все» and
  «Ничего» decide every pending item on that card. A tap on an item that
  is no longer pending, or that a later card took over, is stale.
- **Short-lived.** Pending items expire after MEMORY_CANDIDATE_TTL_DAYS,
  and at most MEMORY_CANDIDATE_MAX wait at once (the oldest expires).
  Decided rows are deleted DECIDED_KEEP_DAYS after their decision.

No text in any log line: ids, kinds and counts.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core import clock as clock_module
from app.core import memory
from app.core.clock import Clock
from app.db.jobs import enqueue_job
from app.db.models import MemoryCandidate, Message, StateChange, UserState

logger = logging.getLogger(__name__)

MEMORY_CONFIRM = "memory_confirm"

PENDING = "pending"
ACCEPTED = "accepted"
REJECTED = "rejected"
EXPIRED = "expired"

KINDS = ("identity", "preference", "event")
DECIDED_KEEP_DAYS = 30
# The messages whose silence means the conversation is over: the ones a
# scene is made of (app/core/scene.py's summary reads the same two).
_DIALOG_KINDS = ("chat", "checkin")


async def _state(session: AsyncSession) -> UserState:
    result = await session.execute(
        select(UserState).where(UserState.id == 1).execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def confirming(session: AsyncSession, settings: Settings) -> bool:
    """Is the switch on (and the feature deployed)?"""
    if not settings.MEMORY_CONFIRM_ENABLED:
        return False
    return bool((await _state(session)).memory_confirm)


async def set_confirm(session: AsyncSession, on: bool) -> None:
    """The menu toggle. Turning it off holds nothing new; what is already
    waiting stays on its card until decided or expired."""
    await session.execute(update(UserState).where(UserState.id == 1).values(memory_confirm=on))
    session.add(
        StateChange(
            field="memory_confirm", old_value=None, new_value="on" if on else "off", source="user"
        )
    )
    await session.commit()


async def pending(session: AsyncSession, *, limit: int | None = None) -> list[MemoryCandidate]:
    query = (
        select(MemoryCandidate)
        .where(MemoryCandidate.state == PENDING)
        .order_by(MemoryCandidate.created_at, MemoryCandidate.id)
        .execution_options(populate_existing=True)
    )
    if limit is not None:
        query = query.limit(limit)
    return list((await session.execute(query)).scalars())


async def hold(
    session: AsyncSession,
    settings: Settings,
    clock: Clock,
    *,
    kind: str,
    text: str,
    confidence: float,
    supersedes_id: int | None,
) -> MemoryCandidate | None:
    """Park a fact for the card. None when there is nothing to ask: the
    fact is already in memory, or already waiting. Commits."""
    if kind not in KINDS:
        raise ValueError(f"not a held kind: {kind!r}")
    duplicate = await memory.near_duplicate(session, text, ignore_id=supersedes_id)
    if duplicate is not None:
        logger.info("memory candidate skipped, already known", extra={"memory_id": duplicate.id})
        return None
    waiting = await session.execute(
        select(MemoryCandidate.id).where(
            MemoryCandidate.state == PENDING,
            func.lower(MemoryCandidate.text) == text.lower(),
        )
    )
    if waiting.first() is not None:
        return None
    row = MemoryCandidate(
        kind=kind,
        text=text,
        confidence=confidence,
        supersedes_id=supersedes_id,
        created_at=clock.now_utc(),
    )
    session.add(row)
    await session.flush()
    overflow = await pending(session)
    expired = overflow[: max(0, len(overflow) - settings.MEMORY_CANDIDATE_MAX)]
    now = clock.now_utc()
    for old in expired:
        old.state, old.decided_at = EXPIRED, now
    await session.commit()
    logger.info(
        "memory candidate held",
        extra={"event": MEMORY_CONFIRM, "kind": kind, "count": len(overflow) - len(expired)},
    )
    return row


@dataclasses.dataclass(frozen=True)
class Decision:
    outcome: str  # accepted | rejected | stale
    memory_id: int | None = None


def _stale(row: MemoryCandidate | None, message_id: int | None) -> bool:
    """`message_id=None` is the Mini App (app/web/miniapp_api.py): it
    lists every pending item, on a card or not, so any pending one is
    fair game; a Telegram tap must match the card it was on."""
    if row is None or row.state != PENDING:
        return True
    return message_id is not None and row.card_message_id != message_id


async def _decide_row(
    session: AsyncSession, clock: Clock, row: MemoryCandidate, accept: bool
) -> Decision:
    now = clock.now_utc()
    if not accept:
        row.state, row.decided_at = REJECTED, now
        return Decision(REJECTED)
    written = await memory.write_memory(
        session,
        kind=row.kind,
        text=row.text,
        source="extractor",
        supersedes_id=row.supersedes_id,
        commit=False,
    )
    row.state, row.decided_at = ACCEPTED, now
    if written is None:
        # Already known by now (the user /remember-ed it, or a near twin
        # was accepted first): accepted all the same, nothing new written.
        return Decision(ACCEPTED)
    row.memory_id = written.id
    session.add(
        StateChange(field="memory", old_value=None, new_value=str(written.id), source="extractor")
    )
    return Decision(ACCEPTED, written.id)


async def decide(
    session: AsyncSession, clock: Clock, candidate_id: int, *, accept: bool, message_id: int | None
) -> Decision:
    """✓ or ✖ on one item of the card `message_id`. Commits."""
    row = await session.get(MemoryCandidate, candidate_id, populate_existing=True)
    if _stale(row, message_id):
        return Decision("stale")
    decision = await _decide_row(session, clock, row, accept)
    await session.commit()
    logger.info(
        "memory candidate decided",
        extra={"event": decision.outcome, "kind": row.kind, "memory_id": decision.memory_id},
    )
    return decision


async def decide_all(
    session: AsyncSession, clock: Clock, *, accept: bool, message_id: int | None
) -> int:
    """«Все» / «Ничего»: every pending item on the card (`message_id`),
    or every pending item at all (None, the Mini App). Returns how many
    were decided (0: the tap is stale). Commits."""
    rows = [
        row
        for row in await pending(session)
        if message_id is None or row.card_message_id == message_id
    ]
    for row in rows:
        await _decide_row(session, clock, row, accept)
    await session.commit()
    logger.info(
        "memory candidates decided",
        extra={"event": ACCEPTED if accept else REJECTED, "count": len(rows)},
    )
    return len(rows)


async def on_card(session: AsyncSession, message_id: int) -> list[MemoryCandidate]:
    """Every item a card lists, decided or not, in card order."""
    result = await session.execute(
        select(MemoryCandidate)
        .where(MemoryCandidate.card_message_id == message_id)
        .order_by(MemoryCandidate.created_at, MemoryCandidate.id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def mark_card(
    session: AsyncSession, rows: list[MemoryCandidate], message_id: int, on: datetime.date
) -> None:
    """The card is out: its items point at it, and today has had its card."""
    for row in rows:
        row.card_message_id = message_id
    await session.execute(update(UserState).where(UserState.id == 1).values(memory_card_on=on))
    await session.commit()


async def sweep(session: AsyncSession, settings: Settings, clock: Clock) -> tuple[int, int]:
    """Expire pending items past their TTL; delete decided ones past
    DECIDED_KEEP_DAYS. Returns (expired, deleted). Commits only when it
    changed something."""
    now = clock.now_utc()
    expired = await session.execute(
        update(MemoryCandidate)
        .where(
            MemoryCandidate.state == PENDING,
            MemoryCandidate.created_at
            <= now - datetime.timedelta(days=settings.MEMORY_CANDIDATE_TTL_DAYS),
        )
        .values(state=EXPIRED, decided_at=now)
    )
    deleted = await session.execute(
        delete(MemoryCandidate).where(
            MemoryCandidate.state != PENDING,
            MemoryCandidate.decided_at <= now - datetime.timedelta(days=DECIDED_KEEP_DAYS),
        )
    )
    counts = (expired.rowcount or 0, deleted.rowcount or 0)
    if any(counts):
        await session.commit()
        logger.info(
            "memory candidates swept",
            extra={"event": MEMORY_CONFIRM, "closed": counts[0], "dropped": counts[1]},
        )
    return counts


async def _quiet_since(session: AsyncSession) -> datetime.datetime | None:
    """When the dialog last spoke: the newest chat or check-in message."""
    result = await session.execute(
        select(func.max(Message.created_at)).where(Message.kind.in_(_DIALOG_KINDS))
    )
    return result.scalar_one()


async def card_due(session: AsyncSession, settings: Settings, clock: Clock) -> bool:
    """Is a card due right now? (Not whether it may be *sent* now: the
    job waits for an allowed moment itself.)"""
    if not settings.MEMORY_CONFIRM_ENABLED:
        return False
    state = await _state(session)
    if state.memory_card_on == clock_module.local_date(clock, state.timezone):
        return False
    if not await pending(session, limit=1):
        return False
    last = await _quiet_since(session)
    idle = datetime.timedelta(hours=settings.SCENE_IDLE_HOURS)
    return last is None or clock.now_utc() - last >= idle


async def maybe_enqueue(session: AsyncSession, settings: Settings, clock: Clock) -> int:
    """The heartbeat's step: sweep, then queue today's card if it is due.
    Deduplicated per local date, so a minute's repeat queues nothing."""
    await sweep(session, settings, clock)
    if not await card_due(session, settings, clock):
        return 0
    state = await _state(session)
    today = clock_module.local_date(clock, state.timezone).isoformat()
    queued = await enqueue_job(
        session, MEMORY_CONFIRM, {"on": today}, dedup_key=f"{MEMORY_CONFIRM}:{today}"
    )
    if queued:
        logger.info("memory card queued", extra={"event": MEMORY_CONFIRM})
    return int(queued)
