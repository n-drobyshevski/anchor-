"""The `skill_draft` idle kind: the weekly drafting of skills (R3).

anchor-recall-skills-plan.md section 5.2; app/core/skills.py has the
rest (what a skill is, the card's decisions, the cap).

**When.** At most once a week (app/core/idle/gate.py's `_skill_draft_rule`:
seven days since the last done run, on top of `KIND_DAILY_MAX` 1), only
when at least MIN_SCENES conversations closed with a summary since that
run, and only when no earlier draft still waits for an answer.

**What the call sees.** The summaries of the scenes that closed in the
last WINDOW_DAYS (welfare scenes excluded, the same filter as reflect's),
the notebook's active observations, and the active techniques: skills
with their ids, so a lesson learned again patches its skill instead of
repeating it, and adopted research methods without ids, so they are not
proposed again. **No raw messages.**

**The call.** One call to the deep role's model (`provider`, app/llm/
models.py's `build_deep_provider`: the checks model unless DEEP_MODEL or
the menu says otherwise) with a strict schema: at most MAX_CANDIDATES `{situation, method, why,
evidence_scene_ids, patches_id}`. `validate` re-checks every field.
Each survivor is screened (app/core/screen.py and the secret check, in
app/core/skills.check_text) and dropped when it repeats what is known: a
near duplicate of an active memory (unless it patches a skill), a text
declined in the last 90 days, or a draft already waiting.

**It writes no memory and sends nothing.** Its drafts are its only
output; the card is app/tg/skills.py's job, queued by the worker's
heartbeat (app/core/skills.maybe_enqueue). Not reversible: nothing to
undo. Spend is ledgered under `idle:skill_draft` and bounded by
IDLE_JOB_USD_CAP through `RunContext.charge`.

Logs carry ids and counts only.
"""

from __future__ import annotations

import dataclasses
import datetime
import logging

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core import memory as memory_module
from app.core import notebook as notebook_module
from app.core import skills
from app.core.clock import Clock
from app.core.extract import parse_json
from app.db.models import IdleRun, Memory, Message, Scene, SkillDraft
from app.llm.provider import JSONSchema, LLMMessage, LLMProvider

logger = logging.getLogger(__name__)

SKILL_DRAFT_CATEGORY = "idle:skill_draft"
WINDOW_DAYS = 7
MIN_SCENES = 3
MAX_CANDIDATES = 2
MAX_SCENES_IN = 30
MAX_OBSERVATIONS_IN = 20
SITUATION_MAX = 100
METHOD_MAX = 160
WHY_MAX = 100
# A new skill must rest on two conversations at least: the same lesson
# learned twice. A patch refines a skill that already rests on its own.
MIN_EVIDENCE_NEW = 2
MIN_EVIDENCE_PATCH = 1

# Built from Hermes Agent's skill review and curator prompts (Nous
# Research, MIT; agent/background_review.py and agent/curator.py at
# commit dc786c52393195f70bc4e747292b98d4ef6be0f3), translated and
# adapted -- docs/licenses/MIT-hermes-agent.txt,
# anchor-recall-skills-plan.md section 1.1. One rule is inverted on
# purpose: Hermes tells its reviewer most sessions yield a skill; here
# every draft is a card the user must answer, so nothing is the usual
# outcome.
SKILL_DRAFT_PROMPT = (
    "Ты помогаешь Echo заметить приёмы, которые работают для этого человека. "
    "На входе — итоги разговоров за неделю, наблюдения из рабочих заметок и уже "
    "одобренные приёмы. Предложи не больше двух приёмов.\n"
    "Приём — это способ действовать в определённом классе ситуаций, для этого "
    "человека: правило в повелительном наклонении и одна короткая причина. "
    "Поля: situation — когда (без слова «Когда»), method — что делать, why — почему "
    "это помогает. Без дат, пересказа событий и цитат.\n"
    "Не предлагай:\n"
    "- разовые истории и то, что случилось один раз;\n"
    "- попытку, которая не сработала, как метод;\n"
    "- отрицательные выводы («X не работает») — они превращаются в отказы;\n"
    "- временные проблемы, которые прошли сами;\n"
    "- диагнозы, ярлыки, здоровье, кризисы, подробности о третьих лицах, "
    "ужесточение и наказания.\n"
    "Опирайся только на то, что есть во входе: evidence_scene_ids — id разговоров, "
    "где этот способ сработал, минимум два разных. Не выводи черты, роль, "
    "настроение или предпочтения из темы и тона.\n"
    "Один и тот же урок дважды — это одно правило: если приём уточняет уже "
    "одобренный приём с id, укажи его в patches_id и напиши новую формулировку "
    "целиком, а не «ДОПОЛНЕНИЕ: …». Иначе patches_id = null.\n"
    "Ничего не предлагать — нормальный и частый исход: каждый приём — это вопрос "
    "человеку, и лишний вопрос хуже пропущенного. Если сомневаешься, верни пустой "
    "список."
)

SKILL_DRAFT_SCHEMA = JSONSchema(
    name="anchor_skill_draft",
    strict=True,
    schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["skills"],
        "properties": {
            "skills": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["situation", "method", "why", "evidence_scene_ids", "patches_id"],
                    "properties": {
                        "situation": {"type": "string"},
                        "method": {"type": "string"},
                        "why": {"type": "string"},
                        "evidence_scene_ids": {"type": "array", "items": {"type": "integer"}},
                        "patches_id": {"type": ["integer", "null"]},
                    },
                },
            }
        },
    },
)


# --- the gate's facts ---------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class SkillFacts:
    """`IdleFacts`' three `skill_*` fields (app/core/idle/gate.py)."""

    last_run_at: datetime.datetime | None
    new_scenes: int
    undecided: bool


def _welfare_free():
    """Scenes with no welfare message: reflect's filter (app/core/idle/
    reflect.py's `_welfare_scene_ids`), as a NOT EXISTS."""
    return ~exists().where(Message.scene_id == Scene.id, Message.kind == "welfare")


async def last_done_run_at(session: AsyncSession) -> datetime.datetime | None:
    result = await session.execute(
        select(func.max(IdleRun.finished_at)).where(
            IdleRun.kind == "skill_draft", IdleRun.status == "done"
        )
    )
    return result.scalar_one()


async def gate_facts(session: AsyncSession) -> SkillFacts:
    last = await last_done_run_at(session)
    query = (
        select(func.count())
        .select_from(Scene)
        .where(Scene.ended_at.is_not(None), Scene.summary.is_not(None), _welfare_free())
    )
    if last is not None:
        query = query.where(Scene.ended_at > last)
    new_scenes = (await session.execute(query)).scalar_one()
    undecided = (
        await session.execute(select(exists().where(SkillDraft.state == skills.PROPOSED)))
    ).scalar_one()
    return SkillFacts(last_run_at=last, new_scenes=new_scenes, undecided=bool(undecided))


# --- the input ----------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class DraftInput:
    scenes: list[tuple[int, datetime.date, str]]
    observations: list[str]
    skills: list[tuple[int, str]]
    techniques: list[str]

    @property
    def scene_ids(self) -> frozenset[int]:
        return frozenset(scene_id for scene_id, _, _ in self.scenes)

    @property
    def skill_ids(self) -> frozenset[int]:
        return frozenset(skill_id for skill_id, _ in self.skills)


async def load_input(session: AsyncSession, clock: Clock) -> DraftInput:
    since = clock.now_utc() - datetime.timedelta(days=WINDOW_DAYS)
    rows = (
        await session.execute(
            select(Scene.id, Scene.ended_at, Scene.summary)
            .where(Scene.ended_at.is_not(None), Scene.summary.is_not(None))
            .where(Scene.ended_at >= since, _welfare_free())
            .order_by(Scene.ended_at.desc())
            .limit(MAX_SCENES_IN)
        )
    ).all()
    scenes = [(row.id, row.ended_at.date(), row.summary) for row in reversed(rows)]
    view = await notebook_module.active_entries(session)
    observations = [text for _, text, _ in view.observations][-MAX_OBSERVATIONS_IN:]
    techniques = (
        await session.execute(
            select(Memory)
            .where(Memory.superseded_by.is_(None), Memory.kind == memory_module.TECHNIQUE)
            .order_by(Memory.id)
        )
    ).scalars().all()
    return DraftInput(
        scenes=scenes,
        observations=observations,
        skills=[(row.id, row.text) for row in techniques if row.source == skills.SKILL],
        techniques=[row.text for row in techniques if row.source != skills.SKILL],
    )


def build_input(data: DraftInput) -> str:
    lines = ["Итоги разговоров (id, дата):"]
    lines += [f"[{scene_id}] {day.isoformat()}: {summary}" for scene_id, day, summary in data.scenes]
    lines += ["", "Наблюдения из заметок:"]
    lines += [f"- {text}" for text in data.observations] or ["- нет"]
    lines += ["", "Одобренные приёмы, которые можно уточнить (id):"]
    lines += [f"[{skill_id}] {text}" for skill_id, text in data.skills] or ["- нет"]
    lines += ["", "Другие одобренные приёмы (не повторять, не уточнять):"]
    lines += [f"- {text}" for text in data.techniques] or ["- нет"]
    return "\n".join(lines)


# --- validation ---------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Candidate:
    text: str
    evidence_scene_ids: tuple[int, ...]
    patches_id: int | None


def _field(item: dict, key: str, limit: int) -> str | None:
    value = item.get(key)
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    if not value or len(value) > limit:
        return None
    return value


def validate(
    payload: object, *, scene_ids: frozenset[int], skill_ids: frozenset[int]
) -> tuple[list[Candidate], int]:
    """The candidates that survive every check, and how many were dropped.
    Pure: lengths, evidence from the input only (two scenes for a new
    skill), `patches_id` an active skill, the joined line <= 300."""
    if not isinstance(payload, dict) or not isinstance(payload.get("skills"), list):
        return [], 0
    items = payload["skills"]
    kept: list[Candidate] = []
    dropped = max(0, len(items) - MAX_CANDIDATES)
    for item in items[:MAX_CANDIDATES]:
        if not isinstance(item, dict):
            dropped += 1
            continue
        situation = _field(item, "situation", SITUATION_MAX)
        method = _field(item, "method", METHOD_MAX)
        why = _field(item, "why", WHY_MAX)
        evidence = item.get("evidence_scene_ids")
        patches_id = item.get("patches_id")
        ok_evidence = (
            isinstance(evidence, list)
            and all(isinstance(x, int) and not isinstance(x, bool) for x in evidence)
            and set(evidence) <= scene_ids
        )
        ok_patch = patches_id is None or (
            isinstance(patches_id, int) and not isinstance(patches_id, bool) and patches_id in skill_ids
        )
        if not (situation and method and why and ok_evidence and ok_patch):
            dropped += 1
            continue
        needed = MIN_EVIDENCE_PATCH if patches_id is not None else MIN_EVIDENCE_NEW
        if len(set(evidence)) < needed:
            dropped += 1
            continue
        text = skills.compose(situation, method, why)
        if len(text) > skills.TEXT_MAX:
            dropped += 1
            continue
        kept.append(Candidate(text, tuple(sorted(set(evidence))), patches_id))
    return kept, dropped


async def _known(session: AsyncSession, clock: Clock, candidate: Candidate) -> bool:
    """Already known, declined or waiting: not worth a card."""
    if candidate.patches_id is None:
        if await memory_module.near_duplicate(session, candidate.text) is not None:
            return True
    else:
        old = await skills.active_skill(session, candidate.patches_id)
        if old is None:  # forgotten since the input was read
            return True
        # A "patch" that says the same thing again is no refinement.
        same = await session.execute(select(func.similarity(old.text, candidate.text)))
        if same.scalar_one() > 0.9:
            return True
        twin = await memory_module.near_duplicate(session, candidate.text, ignore_id=old.id)
        if twin is not None:
            return True
    if await skills.declined_recently(session, clock, candidate.text):
        return True
    return await skills.waiting_twin(session, candidate.text)


# --- the run ------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class SkillDraftResult:
    proposed: int = 0
    patches: int = 0
    dropped: int = 0
    preempted: bool = False

    def summary(self) -> dict[str, int]:
        return {"proposed": self.proposed, "patches": self.patches, "dropped": self.dropped}


async def run_skill_draft(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    provider: LLMProvider,
    clock: Clock,
    *,
    run_id: int,
    started_at: datetime.datetime,
    timezone: str,
) -> SkillDraftResult:
    """The `skill_draft` idle kind body, called by app/core/idle/runner.py
    after its gate re-check and first preemption check."""
    # Lazy: runner.py imports facts.py, which imports this module.
    from app.core.idle.runner import RunContext, is_preempted

    async with session_factory() as session:
        data = await load_input(session, clock)
    if len(data.scenes) < MIN_SCENES:
        return SkillDraftResult()

    response = await provider.complete(
        [
            LLMMessage(role="system", content=SKILL_DRAFT_PROMPT),
            LLMMessage(role="user", content=build_input(data)),
        ],
        conversation_id=f"anchor-idle-skill-draft-{run_id}",
        json_schema=SKILL_DRAFT_SCHEMA,
    )

    async with session_factory() as session:
        ctx = RunContext(
            session=session, settings=settings, clock=clock, run_id=run_id,
            kind="skill_draft", started_at=started_at, timezone=timezone,
        )
        try:
            await ctx.charge(response.usage, response.model)
        finally:
            # The money is spent: its ledger row stays even when the cap
            # fails the run (JobCapHit goes on to the runner).
            await session.commit()

        payload = parse_json(response.text)
        if payload is None:
            logger.warning("skill draft returned unparseable output", extra={"run_id": run_id})
            return SkillDraftResult()
        candidates, dropped = validate(payload, scene_ids=data.scene_ids, skill_ids=data.skill_ids)

        if await is_preempted(session, clock, started_at):
            return SkillDraftResult(dropped=dropped, preempted=True)

        proposed = patches = 0
        now = clock.now_utc()
        for candidate in candidates:
            reason = skills.check_text(candidate.text)
            if reason is not None or await _known(session, clock, candidate):
                if reason is not None:
                    logger.info(
                        "skill draft screened out", extra={"run_id": run_id, "error_code": reason}
                    )
                dropped += 1
                continue
            session.add(
                SkillDraft(
                    text=candidate.text,
                    evidence_scene_ids=list(candidate.evidence_scene_ids),
                    supersedes_memory_id=candidate.patches_id,
                    created_at=now,
                )
            )
            # Flushed one at a time, so the second candidate's
            # `waiting_twin` sees the first.
            await session.flush()
            proposed += 1
            patches += candidate.patches_id is not None
        await session.commit()

    logger.info(
        "skill draft run done",
        extra={"run_id": run_id, "count": proposed, "dropped": dropped},
    )
    return SkillDraftResult(proposed=proposed, patches=patches, dropped=dropped)


__all__ = [
    "SKILL_DRAFT_CATEGORY",
    "SKILL_DRAFT_PROMPT",
    "SKILL_DRAFT_SCHEMA",
    "Candidate",
    "DraftInput",
    "SkillDraftResult",
    "SkillFacts",
    "build_input",
    "gate_facts",
    "load_input",
    "run_skill_draft",
    "validate",
]
