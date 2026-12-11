"""`run_idle` -- the `idle_run` job body (approved plan §2, §5).

**Preemption.** `is_preempted()` checks two things: whether any
`telegram_update` row was received after `run.started_at` (it uses
`created_at`, the only "when did this arrive" timestamp that table
has), or whether `user_state.last_user_msg_at > started_at` -- pressing
a button counts as presence too, exactly as app/core/state.py's own
`last_user_msg_at` docstring says. The check runs before the first
model call (right after the in-job gate re-check, below) and, for
`backfill`, between every unit (app/core/idle/backfill.py). A future
single-transaction kind (6b's consolidate/reflect) would additionally
check after every model call and immediately before its final commit --
`RunContext.check_preempted()` below is what those kinds will call.

**Crash handling.** A redelivered job whose run is already anything but
`queued` becomes `failed`/`interrupted` and is never resumed -- the
same "failed rather than resumed" decision docs/decisions.md records for
research jobs, for the same reason: a resume point does not exist for
several of these kinds, and the money may already be spent either way.

**Idle jobs are never retried through fail_job.** Every exception is
caught here, turned into `failed:<code>` (via `skip_reason`, which
doubles as the failure code -- see `IdleRun`'s own docstring), and the
queue job still completes normally, so app/worker.py's ordinary
`fail_job` retry path never sees it and never pays for the same
work twice.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core import clock as clock_module
from app.core.clock import Clock
from app.core.idle import (
    BACKFILL,
    CANARY,
    CONSOLIDATE,
    CRITIQUE,
    INTEREST_SUGGEST,
    LENS_GARDEN,
    LENS_RESEARCH,
    PREBRIEF,
    REFLECT,
    RESEARCH,
    SKILL_DRAFT,
)
from app.core.idle.candidates import REFLECTED_SCENE_IDS
from app.core.idle.facts import load_idle_facts
from app.core.idle.gate import (
    config_from_settings,
    idle_gate,
    manual_garden_gate,
    manual_lens_research_gate,
)
from app.db.models import IdleChange, IdleRun, SpendLedger, TelegramUpdate, UserState
from app.llm import claude_sub
from app.llm.provider import LLMError, LLMProvider, LLMUsage, SubscriptionBusy

logger = logging.getLogger(__name__)


def failure_site(exc: BaseException) -> str:
    """`module:function:line` of the innermost frame in this repo's code.

    Code location only -- never `str(exc)`, which can carry model output
    or user text (app/log.py: logs never carry message text). A bare
    exception type (09-23's canary `AttributeError`) was not enough to
    find the bug from logs alone. Frames in site-packages are skipped,
    so the site is where our code called into the library.
    """
    import pathlib
    import traceback

    root = pathlib.Path(__file__).resolve().parents[3]
    site = "unknown"
    for frame in traceback.extract_tb(exc.__traceback__):
        path = pathlib.Path(frame.filename).resolve()
        if "site-packages" in path.parts or not path.is_relative_to(root):
            continue
        module = ".".join(path.relative_to(root).with_suffix("").parts)
        site = f"{module}:{frame.name}:{frame.lineno}"
    return site


async def is_preempted(session: AsyncSession, clock: Clock, started_at: datetime.datetime) -> bool:
    """A user update since `started_at` -- see the module docstring."""
    result = await session.execute(
        select(TelegramUpdate.update_id)
        .where(TelegramUpdate.created_at > started_at)
        .limit(1)
    )
    if result.first() is not None:
        return True
    state = (await session.execute(select(UserState).where(UserState.id == 1))).scalar_one()
    return state.last_user_msg_at is not None and state.last_user_msg_at > started_at


class JobCapHit(Exception):
    """Raised by `RunContext.charge()` above `IDLE_JOB_USD_CAP`."""


@dataclasses.dataclass
class RunContext:
    """Per-run helpers for the single-transaction kind handlers 6b+ add
    (consolidate, reflect, ...). `app/core/idle/backfill.py` does not use
    this in 6a -- it reuses `run_summarize_scene`/`run_notebook_reflect`
    verbatim, which already manage their own commits and their own
    spend_ledger rows.
    """

    session: AsyncSession
    settings: Settings
    clock: Clock
    run_id: int
    kind: str
    started_at: datetime.datetime
    timezone: str
    _spent: decimal.Decimal = dataclasses.field(default=decimal.Decimal(0), init=False)

    async def check_preempted(self) -> bool:
        return await is_preempted(self.session, self.clock, self.started_at)

    async def charge(self, usage: LLMUsage, model: str | None) -> decimal.Decimal:
        """Ledger one model call under `idle:<kind>`; raise `JobCapHit`
        above `IDLE_JOB_USD_CAP`."""
        from app.core.spend import priced

        cost = priced(usage, self.settings, model=model)
        self._spent += cost.usd
        self.session.add(
            SpendLedger(
                local_date=clock_module.local_date(self.clock, self.timezone),
                category=f"idle:{self.kind}",
                model=model,
                tokens_in=usage.input_tokens,
                tokens_cached=usage.cached_tokens,
                tokens_out=usage.output_tokens,
                usd_cost=cost.usd,
                cost_source=cost.source,
            )
        )
        if self._spent > decimal.Decimal(str(self.settings.IDLE_JOB_USD_CAP)):
            raise JobCapHit(self.kind)
        return cost.usd

    async def record_change(
        self, table: str, row_id: int, op: str, before: dict | None, after: dict | None
    ) -> None:
        self.session.add(
            IdleChange(
                run_id=self.run_id, table_name=table, row_id=row_id, op=op, before=before, after=after
            )
        )


async def _finish(
    session_factory: async_sessionmaker[AsyncSession],
    clock: Clock,
    run_id: int,
    *,
    status: str,
    skip_reason: str | None = None,
    summary: dict | None = None,
    usd_cost: decimal.Decimal | None = None,
    reversible: bool | None = None,
) -> None:
    async with session_factory() as session:
        run = await session.get(IdleRun, run_id)
        if run is None:
            return
        run.status = status
        run.finished_at = clock.now_utc()
        if skip_reason is not None:
            run.skip_reason = skip_reason
        if summary is not None:
            run.summary = summary
        if usd_cost is not None:
            run.usd_cost = usd_cost
        if reversible is not None:
            run.reversible = reversible
        await session.commit()


async def spend_since(
    session_factory: async_sessionmaker[AsyncSession], started_at: datetime.datetime
) -> decimal.Decimal:
    """Sum spend_ledger rows written by this run -- ts >= started_at,
    category LIKE 'idle:%'. Recorded on the idle_run row regardless of
    how the run ends: money already spent is real even on a skipped or
    failed run (plan section 2: "The money was really spent, so the cap
    has to see it. That is accounting, not content.")."""
    from sqlalchemy import func

    async with session_factory() as session:
        result = await session.execute(
            select(func.coalesce(func.sum(SpendLedger.usd_cost), 0))
            .where(SpendLedger.ts >= started_at)
            .where(SpendLedger.category.like("idle:%"))
        )
        return decimal.Decimal(result.scalar_one())


# The kinds a user can start by hand, and the gate each one's run is
# re-checked against (app/core/idle/gate.py).
_MANUAL_GATES = {
    LENS_GARDEN: manual_garden_gate,
    LENS_RESEARCH: manual_lens_research_gate,
}


async def run_idle(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    provider: LLMProvider,
    safety_provider: LLMProvider,
    clock: Clock,
    *,
    run_id: int,
    job_id: int | None = None,
    manual: bool = False,
) -> None:
    """Claim `run_id`, re-check the gate, run its kind, record the outcome.

    `manual` (a lens garden or lens research the user asked for with
    `/lens garden now` or `/lens research now`, app/core/idle/
    planner.py's `plan_manual_*`) re-checks against the kind's manual
    gate and is never preempted: the user's own messages are what
    preemption guards against, and they asked for it.

    `job_id` (6c) is threaded through to the `canary` kind only, for its
    own job-lease refresh across a ~13-case blocking trial -- see
    app/core/idle/canary.py's own docstring, and app/worker.py's
    `AMENDMENT_TRIAL` branch for the pattern this copies.
    """
    async with session_factory() as session:
        run = await session.get(IdleRun, run_id)
        if run is None:
            logger.warning("idle run not found", extra={"run_id": run_id})
            return
        if run.status != "queued":
            # A redelivered job whose run is already running/done/etc --
            # see the module docstring. Never resumed.
            run.status = "failed"
            run.skip_reason = "interrupted"
            run.finished_at = clock.now_utc()
            await session.commit()
            logger.warning("idle run redelivered while not queued", extra={"run_id": run_id})
            return
        kind = run.kind
        started_at = clock.now_utc()
        run.status = "running"
        run.started_at = started_at
        await session.commit()

    async with session_factory() as session:
        state = (await session.execute(select(UserState).where(UserState.id == 1))).scalar_one()
        timezone = state.timezone
        facts = await load_idle_facts(session, settings, clock, timezone)
        config = config_from_settings(settings)
        manual = manual and kind in _MANUAL_GATES
        if manual:
            verdict = _MANUAL_GATES[kind](facts, clock.now_utc(), config, self_run_id=run_id)
        else:
            verdict = idle_gate(kind, facts, clock.now_utc(), config, self_run_id=run_id)
        already_preempted = (
            await is_preempted(session, clock, started_at)
            if verdict.allowed and not manual
            else False
        )

    if not verdict.allowed:
        await _finish(session_factory, clock, run_id, status="skipped", skip_reason=verdict.reason)
        return
    if already_preempted:
        await _finish(session_factory, clock, run_id, status="skipped", skip_reason="preempted")
        return

    # A kind body that reports a failure as a code rather than raising
    # (the weekly suggestion batch) sets this: the run is then
    # failed/skipped with that code, its spend still recorded.
    failed_code: str | None = None
    skip_code: str | None = None
    try:
        if kind == BACKFILL:
            from app.core.idle.backfill import run_backfill

            result = await run_backfill(
                session_factory,
                settings,
                provider,
                safety_provider,
                clock,
                started_at=started_at,
                timezone=timezone,
            )
            # backfill is not single-transaction (each unit commits on
            # its own -- see its module docstring), so a preempted run
            # can legitimately have done some whole units already; only
            # "preempted and did nothing at all" counts as a pure skip.
            preempted_and_empty = (
                result.preempted and result.summarized == 0 and result.reflected == 0
            )
            summary = {
                "summarized": result.summarized,
                "reflected": result.reflected,
                REFLECTED_SCENE_IDS: list(result.reflected_scene_ids),
            }
            if result.job_cap:
                summary["job_cap"] = True
            reversible = False
        elif kind == CONSOLIDATE:
            from app.core.idle.consolidate import run_consolidate

            result = await run_consolidate(
                session_factory, settings, safety_provider, clock,
                run_id=run_id, started_at=started_at, timezone=timezone,
            )
            # consolidate is single-transaction (§4/§8: "apply happens
            # in one transaction only after the model call and after
            # the preemption check") -- preempted always means nothing
            # was written.
            preempted_and_empty = result.preempted
            summary = {
                "merged": result.merged,
                "contradicted": result.contradicted,
                "dropped": result.dropped,
            }
            reversible = True
        elif kind == REFLECT:
            from app.core.idle.reflect import run_reflect

            result = await run_reflect(
                session_factory, settings, _deep(settings, safety_provider), clock,
                run_id=run_id, started_at=started_at, timezone=timezone,
            )
            preempted_and_empty = result.preempted
            summary = {
                "added": result.added,
                "closed": result.closed,
                "updated": result.updated,
                "dropped": result.dropped,
                # L5: `lens_round_id` and `lens_outcome` when the run
                # recorded a lens round, nothing otherwise. The log below
                # keeps only SAFE_EXTRA_KEYS: the id, not the outcome.
                **result.summary_extra(),
            }
            reversible = True
        elif kind == PREBRIEF:
            from app.core.idle.prebrief import run_prebrief

            result = await run_prebrief(
                session_factory, settings, safety_provider, clock,
                run_id=run_id, started_at=started_at, timezone=timezone,
            )
            preempted_and_empty = result.preempted
            summary = {"notes": len(result.notes)}
            reversible = False
        elif kind == CRITIQUE:
            from app.core.idle.critique import run_critique

            result = await run_critique(
                session_factory, settings, clock,
                run_id=run_id, started_at=started_at, timezone=timezone,
            )
            preempted_and_empty = result.preempted
            summary = {
                "count": result.count,
                "below_norm": result.below_norm,
                "mean": result.mean,
                "low_ids": list(result.low_ids),
                # L5: `lens_note_ids`/`lens_grounded`, or nothing with the
                # lens off or no reply grounded (app/core/idle/critique.py,
                # "Lens attribution"). Neither is in SAFE_EXTRA_KEYS, so
                # the "idle run done" line below never logs them.
                **result.summary_extra(),
            }
            reversible = False
        elif kind == CANARY:
            from app.core.idle.canary import run_canary

            result = await run_canary(
                session_factory, settings, clock,
                run_id=run_id, started_at=started_at, timezone=timezone, job_id=job_id,
            )
            preempted_and_empty = result.preempted
            summary = {"cases": result.cases, "passed": result.passed}
            reversible = False
        elif kind == RESEARCH:
            from app.core.idle.research import run_research

            result = await run_research(
                session_factory, settings, _research(settings, safety_provider), clock,
                run_id=run_id, started_at=started_at, timezone=timezone,
            )
            # Only the pre-run check (module docstring) can mean nothing
            # was queued at all; a preemption noticed only after the
            # /study run finished still has its topic_id/cards, so it is
            # never "preempted and empty".
            preempted_and_empty = result.preempted and result.topic_id is None
            summary = {"topic_id": result.topic_id, "cards": result.cards}
            reversible = False
        elif kind == LENS_GARDEN:
            from app.core.idle.lens_garden import run_lens_garden

            result = await run_lens_garden(
                session_factory, settings, clock,
                run_id=run_id, started_at=started_at, timezone=timezone,
                manual=manual,
            )
            # Single-transaction (app/core/idle/lens_garden.py): a
            # preempted run wrote nothing. Not reversible: it changes no
            # memory, only proposes -- the user decides every gap.
            preempted_and_empty = result.preempted
            # Ints only, and no key a LogRecord attribute: it is spread
            # into the "idle run done" log call's `extra` below.
            summary = result.summary()
            reversible = False
        elif kind == LENS_RESEARCH:
            from app.core.idle.lens_research import run_lens_research

            result = await run_lens_research(
                session_factory, settings, _research(settings, safety_provider), clock,
                run_id=run_id, started_at=started_at, timezone=timezone,
                manual=manual,
            )
            # Preempted before it built a query, searched or ended a job:
            # nothing was written. A query stored before a later
            # preemption stays for the next run (app/core/idle/
            # lens_research.py). Not reversible: it proposes, and the
            # user decides every card on the result message.
            preempted_and_empty = result.preempted and not result.acted
            summary = result.summary()
            reversible = False
        elif kind == INTEREST_SUGGEST:
            from app.core.idle.interest_suggest import SKIP_CODES, run_interest_suggest

            result = await run_interest_suggest(
                session_factory, settings, clock,
                run_id=run_id, started_at=started_at, timezone=timezone,
            )
            # Single call, checked for preemption before it and never
            # after the batch is stored (app/core/idle/interest_suggest.py):
            # a preempted run made no call and stored no suggestion. Not
            # reversible: it proposes, and the user decides every topic.
            preempted_and_empty = result.preempted
            if result.error_code is not None and not result.preempted:
                if result.error_code in SKIP_CODES:
                    skip_code = result.error_code
                else:
                    failed_code = result.error_code
            summary = result.summary()
            reversible = False
        elif kind == SKILL_DRAFT:
            from app.core.idle.skill_draft import run_skill_draft

            result = await run_skill_draft(
                session_factory, settings, _deep(settings, safety_provider), clock,
                run_id=run_id, started_at=started_at, timezone=timezone,
            )
            # Preemption is checked after the call and before any draft
            # is stored (app/core/idle/skill_draft.py): a preempted run
            # stored nothing. Not reversible: it writes no memory, only
            # drafts the user decides one card at a time.
            preempted_and_empty = result.preempted
            summary = result.summary()
            reversible = False
        else:
            raise ValueError(f"idle kind not implemented: {kind}")
    except SubscriptionBusy:
        # The Claude subscription is at its limit (app/llm/claude_sub.py):
        # not a failure, and nothing falls back to a paid model. The run
        # is skipped like a gate refusal, and the next tick tries again
        # (the gate itself says sub_busy until the limit resets).
        usd_cost = await spend_since(session_factory, started_at)
        await _finish(
            session_factory, clock, run_id, status="skipped",
            skip_reason=SubscriptionBusy.CODE, usd_cost=usd_cost,
        )
        logger.info(
            "idle run skipped",
            extra={"run_id": run_id, "event": kind, "error_code": SubscriptionBusy.CODE},
        )
        return
    except Exception as exc:  # noqa: BLE001 - never retried, see module docstring
        usd_cost = await spend_since(session_factory, started_at)
        reason = type(exc).__name__
        if isinstance(exc, LLMError) and exc.args and exc.args[0] in claude_sub.UNAVAILABLE:
            # The subscription refused for good (its code, from a closed set).
            reason = exc.args[0]
        await _finish(
            session_factory, clock, run_id, status="failed",
            skip_reason=reason, usd_cost=usd_cost,
        )
        logger.warning(
            "idle run failed",
            extra={"run_id": run_id, "event": reason, "where": failure_site(exc)},
        )
        return

    usd_cost = await spend_since(session_factory, started_at)
    if kind in (RESEARCH, LENS_RESEARCH, INTEREST_SUGGEST):
        # research's spend is ledgered under "research" (distill.
        # RESEARCH_CATEGORY), unchanged, never "idle:research" -- see
        # app/core/idle/research.py's own docstring on why -- so
        # spend_since's `LIKE 'idle:%'` match above never sees it.
        # Folded in explicitly here so idle_run.usd_cost still reflects
        # what this run actually spent. L4's lens research ledgers the
        # same way, its query call included (app/core/idle/
        # lens_research.py), and returns only what this run added. The
        # weekly suggestion batch ledgers under "interest_suggest"
        # (app/research/suggest.py's SUGGEST_CATEGORY), shared with the
        # command, and returns its batch's cost.
        usd_cost += result.usd_cost

    if failed_code is not None or skip_code is not None:
        # A batch that failed (a provider error, a reply that did not
        # parse) fails the run with the batch's code; one the world
        # refused between the gate and the call (a switch, the sources,
        # the cap) is a skip with it. Either way the cost stays on the run.
        await _finish(
            session_factory, clock, run_id,
            status="failed" if failed_code is not None else "skipped",
            skip_reason=failed_code or skip_code, summary=summary, usd_cost=usd_cost,
        )
        logger.warning(
            "idle run failed" if failed_code is not None else "idle run skipped",
            extra={"run_id": run_id, "event": kind, "error_code": failed_code or skip_code},
        )
        return

    if preempted_and_empty:
        await _finish(
            session_factory, clock, run_id, status="skipped", skip_reason="preempted", usd_cost=usd_cost,
        )
        return

    if getattr(result, "preempted", False):
        summary["preempted"] = True
    await _finish(
        session_factory, clock, run_id, status="done", summary=summary, usd_cost=usd_cost,
        reversible=reversible,
    )
    logger.info("idle run done", extra={"run_id": run_id, "event": kind, **summary})


def _research(settings: Settings, safety_provider: LLMProvider) -> LLMProvider:
    """The research role's provider, on the safety provider's settings."""
    from app.research.jobs import build_research_provider

    return build_research_provider(settings, safety_provider)


def _deep(settings: Settings, safety_provider: LLMProvider) -> LLMProvider:
    """The deep role's provider (reflect and its lens round, skill
    drafting), on the safety provider's settings."""
    from app.llm.models import build_deep_provider

    return build_deep_provider(settings, safety_provider)


__all__ = ["JobCapHit", "RunContext", "is_preempted", "run_idle", "spend_since"]
