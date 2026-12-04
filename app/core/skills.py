"""Skills: methods Echo drafts from your week, that you adopt (R3).

anchor-recall-skills-plan.md section 5; docs/decisions.md, "Skills are
technique rows". The weekly `skill_draft` idle kind (app/core/idle/
skill_draft.py) drafts at most two lines, «Когда <ситуация>: <что делать>
— <почему>», into `skill_draft`. Each goes out as a card (app/tg/
skills.py); this module is everything the card and /skills decide.

- **A skill is a technique.** Adopting writes `Memory(kind='technique',
  source='skill')` through app/core/memory.write_memory, so dedupe,
  supersede, /forget and the vault work as they do for an adopted
  research card. Retrieval and the prompt block «Приёмы (одобрены тобой)»
  (`retrieve_techniques`, RESEARCH_TECHNIQUES_IN_PROMPT) are unchanged:
  **nothing reaches a prompt until the user adopts it.**
- **Refinement.** A draft with `supersedes_memory_id` refines an active
  skill; adopting it supersedes that row, so the old text stays readable
  in the chain until /forget removes the whole lineage.
- **Never again.** «Нет» declines; a text similar to one declined in the
  last DECLINED_KEEP_DAYS is never drafted again (`declined_recently`).
- **The cap.** At most SKILLS_MAX_ACTIVE skills are active. Adopting
  one more retires the least recently used one that is not pinned
  (Hermes's curation rule: something you pinned is never touched).
  Retiring is reversible: the retired text is kept as a `retired` draft,
  and /skills brings it back. When every skill is pinned, nothing is
  retired and the adoption waits (`FULL`).
- **Edits.** ✏️ replaces the text with the user's own line, which must
  pass `check_text` (the shared screen and the secret check) before it
  is adopted.
- **Lifetime.** A card nobody answers expires after SKILL_DRAFT_TTL_DAYS;
  decided drafts are deleted DECIDED_KEEP_DAYS after their decision,
  retired ones only when brought back or by /delete.

No text in any log line: ids, states and counts.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core import memory, redact
from app.core.clock import Clock
from app.core.screen import screen
from app.db.jobs import enqueue_job
from app.db.models import Memory, SkillDraft, StateChange

logger = logging.getLogger(__name__)

SKILL = "skill"  # memory.source of an adopted skill
SKILL_CARD = "skill_card"  # the job kind that sends one draft's card

PROPOSED = "proposed"
ADOPTED = "adopted"
DECLINED = "declined"
EXPIRED = "expired"
RETIRED = "retired"

# Outcomes of a tap, besides the states above.
STALE = "stale"
KNOWN = "known"  # already in memory: adopted, nothing new written
FULL = "full"  # at the cap, and every skill is pinned
REFUSED = "refused"  # an edit that failed `check_text`

TEXT_MAX = memory.MEMORY_TEXT_MAX
SIMILAR = memory.DEDUPE_MAX_SIMILARITY  # 0.6: "the same lesson"
DECLINED_KEEP_DAYS = 90


def compose(situation: str, method: str, why: str) -> str:
    """«Когда <ситуация>: <что делать> — <почему>». Tolerates a model
    that already wrote «Когда» or end punctuation."""
    situation = " ".join(situation.split()).rstrip(" .:;—-")
    if situation[:6].lower() == "когда ":
        situation = situation[6:]
    method = " ".join(method.split()).rstrip(" .;—-")
    why = " ".join(why.split()).rstrip(" .;")
    if why[:2] == "— ":
        why = why[2:]
    return f"Когда {situation}: {method} — {why}."


def check_text(text: str) -> str | None:
    """Why `text` may not become a skill, or None when it may: empty, too
    long, or refused by the shared screen (app/core/screen.py:
    injection, secrets, high risk) or the secret check. Returns a code,
    never the text."""
    text = text.strip()
    if not text:
        return "empty"
    if len(text) > TEXT_MAX:
        return "too_long"
    result = screen(text)
    if not result.ok:
        return result.reason
    if redact.find_secret(text) is not None:
        return "secret"
    return None


# --- reads --------------------------------------------------------------------------


def _active_skill_query():
    return (
        select(Memory)
        .where(Memory.superseded_by.is_(None))
        .where(Memory.kind == memory.TECHNIQUE)
        .where(Memory.source == SKILL)
    )


async def active_skills(session: AsyncSession) -> list[Memory]:
    result = await session.execute(
        _active_skill_query().order_by(Memory.id).execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def active_skill(session: AsyncSession, memory_id: int) -> Memory | None:
    result = await session.execute(_active_skill_query().where(Memory.id == memory_id))
    return result.scalars().first()


async def drafts(session: AsyncSession, state: str) -> list[SkillDraft]:
    result = await session.execute(
        select(SkillDraft)
        .where(SkillDraft.state == state)
        .order_by(SkillDraft.created_at, SkillDraft.id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def declined_recently(session: AsyncSession, clock: Clock, text: str) -> bool:
    """Declined in the last DECLINED_KEEP_DAYS, in other words."""
    since = clock.now_utc() - datetime.timedelta(days=DECLINED_KEEP_DAYS)
    result = await session.execute(
        select(SkillDraft.id)
        .where(SkillDraft.state == DECLINED)
        .where(SkillDraft.decided_at >= since)
        .where(func.similarity(SkillDraft.text, text) > SIMILAR)
        .limit(1)
    )
    return result.first() is not None


async def waiting_twin(session: AsyncSession, text: str) -> bool:
    """A proposed or retired draft already says this."""
    result = await session.execute(
        select(SkillDraft.id)
        .where(SkillDraft.state.in_((PROPOSED, RETIRED)))
        .where(func.similarity(SkillDraft.text, text) > SIMILAR)
        .limit(1)
    )
    return result.first() is not None


async def retire_choice(session: AsyncSession, settings: Settings) -> tuple[bool, Memory | None]:
    """(at the cap, the skill a new adoption would retire). The least
    recently used active skill that is not pinned, never-used first;
    None at the cap when every one is pinned."""
    skills = await active_skills(session)
    if len(skills) < settings.SKILLS_MAX_ACTIVE:
        return False, None
    unpinned = [row for row in skills if not row.pinned]
    if not unpinned:
        return True, None
    never = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    unpinned.sort(key=lambda row: (row.last_used_at or never, row.id))
    return True, unpinned[0]


# --- decisions ----------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Outcome:
    outcome: str  # adopted | known | declined | stale | full | refused
    memory_id: int | None = None
    retired_id: int | None = None
    reason: str | None = None  # check_text's code, for `refused`


def _stale(row: SkillDraft | None, state: str, message_id: int | None) -> bool:
    if row is None or row.state != state:
        return True
    return message_id is not None and row.card_message_id != message_id


async def _write(
    session: AsyncSession, settings: Settings, clock: Clock, row: SkillDraft, text: str
) -> Outcome:
    """Adopt `row` as `text`: retire at the cap, write the technique,
    point the draft at it. Does not commit."""
    old = None
    if row.supersedes_memory_id is not None:
        old = await active_skill(session, row.supersedes_memory_id)
    victim = None
    if old is None:
        at_cap, victim = await retire_choice(session, settings)
        if at_cap and victim is None:
            return Outcome(FULL)
    written = await memory.write_memory(
        session,
        kind=memory.TECHNIQUE,
        text=text,
        source=SKILL,
        supersedes_id=old.id if old is not None else None,
        commit=False,
    )
    now = clock.now_utc()
    row.text, row.state, row.decided_at = text, ADOPTED, now
    if written is None:
        return Outcome(KNOWN)
    row.memory_id = written.id
    session.add(StateChange(field="memory", old_value=None, new_value=str(written.id), source="button"))
    retired_id = None
    if victim is not None:
        retired_id = victim.id
        session.add(SkillDraft(text=victim.text, state=RETIRED, created_at=now, decided_at=now))
        await memory.forget_lineage(session, victim.id, source="button", commit=False)
    return Outcome(ADOPTED, written.id, retired_id)


async def adopt_draft(
    session: AsyncSession,
    settings: Settings,
    clock: Clock,
    draft_id: int,
    *,
    message_id: int | None,
    text: str | None = None,
) -> Outcome:
    """[Запомнить] on the card `message_id`, or the user's ✏️ line
    (`text`, which must pass `check_text`). Commits."""
    row = await session.get(SkillDraft, draft_id, populate_existing=True)
    if _stale(row, PROPOSED, message_id):
        return Outcome(STALE)
    if text is not None:
        text = " ".join(text.split())
        reason = check_text(text)
        if reason is not None:
            logger.info("skill edit refused", extra={"event": REFUSED, "error_code": reason})
            return Outcome(REFUSED, reason=reason)
    outcome = await _write(session, settings, clock, row, text or row.text)
    if outcome.outcome == FULL:
        return outcome
    await session.commit()
    logger.info(
        "skill draft adopted",
        extra={"event": outcome.outcome, "memory_id": outcome.memory_id, "count": 1},
    )
    return outcome


async def decline_draft(
    session: AsyncSession, clock: Clock, draft_id: int, *, message_id: int | None
) -> Outcome:
    """«Нет»: never drafted again (`declined_recently`). Commits."""
    row = await session.get(SkillDraft, draft_id, populate_existing=True)
    if _stale(row, PROPOSED, message_id):
        return Outcome(STALE)
    row.state, row.decided_at = DECLINED, clock.now_utc()
    await session.commit()
    logger.info("skill draft declined", extra={"event": DECLINED})
    return Outcome(DECLINED)


async def restore(session: AsyncSession, settings: Settings, clock: Clock, draft_id: int) -> Outcome:
    """↩️ in /skills: bring a retired skill back (the cap applies). Commits."""
    row = await session.get(SkillDraft, draft_id, populate_existing=True)
    if _stale(row, RETIRED, None):
        return Outcome(STALE)
    row.supersedes_memory_id = None
    outcome = await _write(session, settings, clock, row, row.text)
    if outcome.outcome == FULL:
        await session.rollback()
        return outcome
    await session.commit()
    logger.info("skill restored", extra={"event": outcome.outcome, "memory_id": outcome.memory_id})
    return outcome


async def forget_skill(session: AsyncSession, memory_id: int) -> bool:
    """✖ in /skills: the existing /forget path, for a skill only."""
    if await active_skill(session, memory_id) is None:
        return False
    return await memory.forget_lineage(session, memory_id, source="button") == memory.FORGET_OK


async def mark_card(session: AsyncSession, draft_id: int, message_id: int) -> None:
    await session.execute(
        update(SkillDraft).where(SkillDraft.id == draft_id).values(card_message_id=message_id)
    )
    await session.commit()


# --- the heartbeat ------------------------------------------------------------------


async def sweep(session: AsyncSession, settings: Settings, clock: Clock) -> tuple[int, int]:
    """Expire proposed drafts past SKILL_DRAFT_TTL_DAYS; delete decided
    ones (never `retired`) past DECIDED_KEEP_DAYS. Returns (expired,
    deleted). Commits only when it changed something."""
    now = clock.now_utc()
    expired = await session.execute(
        update(SkillDraft)
        .where(
            SkillDraft.state == PROPOSED,
            SkillDraft.created_at <= now - datetime.timedelta(days=settings.SKILL_DRAFT_TTL_DAYS),
        )
        .values(state=EXPIRED, decided_at=now)
    )
    deleted = await session.execute(
        delete(SkillDraft).where(
            SkillDraft.state.in_((ADOPTED, DECLINED, EXPIRED)),
            SkillDraft.decided_at <= now - datetime.timedelta(days=DECLINED_KEEP_DAYS),
        )
    )
    counts = (expired.rowcount or 0, deleted.rowcount or 0)
    if any(counts):
        await session.commit()
        logger.info(
            "skill drafts swept", extra={"event": SKILL, "closed": counts[0], "dropped": counts[1]}
        )
    return counts


async def maybe_enqueue(session: AsyncSession, settings: Settings, clock: Clock) -> int:
    """The heartbeat's step: sweep, then queue a card for every proposed
    draft that has none yet, one job per draft (deduplicated on its id,
    so a minute's repeat queues nothing). The job waits for an allowed
    moment itself (app/tg/skills.py)."""
    if not settings.SKILLS_ENABLED:
        return 0
    await sweep(session, settings, clock)
    result = await session.execute(
        select(SkillDraft.id)
        .where(SkillDraft.state == PROPOSED, SkillDraft.card_message_id.is_(None))
        .order_by(SkillDraft.id)
    )
    queued = 0
    for draft_id in result.scalars().all():
        queued += int(
            await enqueue_job(
                session, SKILL_CARD, {"draft_id": draft_id}, dedup_key=f"{SKILL_CARD}:{draft_id}"
            )
        )
    if queued:
        logger.info("skill cards queued", extra={"event": SKILL_CARD, "count": queued})
    return queued
