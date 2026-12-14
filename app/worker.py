"""Single-concurrency worker: claim -> feed_update -> complete/fail.

Concurrency is 1, which preserves message order for a single user
(plan section 6.3). recover_stuck runs in its own task every 60s —
folding it into the claim loop would starve it whenever the queue stays
busy.

Transaction boundary: claim() commits (releasing the FOR UPDATE row
lock) before feed_update runs. A Postgres lock is never held across a
Telegram API call.

Privacy: on failure only type(exc).__name__ and update_id are logged or
stored as the queue row's error — never exception args, which could
carry payload content.

2a adds background jobs (phase-2 plan section 3) to the same loop.
Inbound updates are claimed **first**: a job is only looked for when
the update queue is empty, so background work can never delay a reply
the user is waiting on. Concurrency stays 1 across both queues, which
keeps ordering total -- a job and an update never run at once.

3a stamps the inbound counters here rather than in a router
middleware (phase-3 plan section 4). This function is the only caller
of dp.feed_update in the repo, so it is the one place every inbound
update must pass: plain text, a slash command, a button press, and
even an update no handler matches. A middleware on the message
observer would miss callback queries, and "the user tapped a button"
is the user being present just as much as a sentence is.

3b adds the heartbeat as a third background task, modelled on the
recovery sweep rather than on anything new. It **plans, it never
does**: a few indexed SELECTs and at most one insert per minute, no
model call and no Telegram call. Everything slow goes into the job
table instead, where the priority rule above -- updates first, jobs
only when the update queue is empty -- already makes an inbound
message outrank a proactive one. That is why the heartbeat cannot
starve inbound handling: there is nothing in it long enough to.

The job path also gains the **main** provider in 3b. Until now only
background work ran as a job, so `cheap_provider` was enough;
`send_outbound` generates an in-character message and needs the same
model a reply would use.

It is recorded **before** feed_update, not after. The counters say
"the user was here", which is already true by the time the row is
claimed, and stamping first means a handler that raises still clears
the back-off -- a crash on the user's message must not leave Anchor
counting them as ignoring it.

4d adds `RESEARCH_SWEEP`, the daily card-expiry and clip-text-retention
job (app/research/sweeps.py, phase-4 plan sections 9 and 4), at most
once per local day. Unlike `TICK_DECIDE` it is *not* queued from inside
`heartbeat()` -- `_heartbeat_loop` below queues it as a sibling step
right after `heartbeat()` returns, so as not to perturb what
`heartbeat()` itself inserts (see that function's call site for why).
Like every other job kind above except `SEND_OUTBOUND`, it needs
neither `provider` nor a bot; unlike all of them, it needs neither
`safety_provider` either -- it is two SQL UPDATEs and a pair of log
lines, no model call at all.

8b adds `VAULT_SYNC` (queued every minute by `_heartbeat_loop` in mirror
and sync modes, pruned after an hour) and `VAULT_PURGE` (queued by
/delete inside its own transaction). Neither calls a model or needs the
bot; a purge that cannot reach the vault service is deferred, never
failed.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import os
import time

from aiogram import Bot, Dispatcher
from aiogram.types import Update
from sqlalchemy import select as sql_select, update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.clock import Clock, to_local, within_window
from app.core import amendments as amendments_module
from app.core.amendments import AMENDMENT_TRIAL
from app.core.extract import EXTRACT, ExtractOutcome, run_extract
from app.core.idle import IDLE_RUN
from app.core.idle.planner import plan_idle
from app.core.idle.runner import run_idle
from app.core import lens_assist
from app.core import packets as packet_sites
from app.core.notebook import (
    NOTEBOOK_EXPIRY,
    NOTEBOOK_REFLECT,
    run_notebook_expiry,
    run_notebook_reflect,
)
from app.core import orders as orders_module
from app.core.obligations import OBLIGATION_SWEEP, sweep_missed_checkin
from app.core.orders import ORDERS_EXPIRY
from app.core.outbound import record_inbound
from app.core.outbound_send import SEND_OUTBOUND, run_send_outbound
from app.core import access_windows
from app.core import memory_confirm
from app.core import skills as skills_module
from app.core.report import may_report_now
from app.core import review as review_module
from app.core.review import REVIEW_EXPIRY
from app.core.scheduler import (
    CLAUDE_LIBRARY_DIGEST,
    GRAPH_PRUNE,
    TICK_DECIDE,
    heartbeat,
    maybe_enqueue_backup,
    maybe_enqueue_graph_prune,
    maybe_enqueue_library_digest,
    maybe_enqueue_notebook_expiry,
    maybe_enqueue_obligation_sweep,
    maybe_enqueue_orders_expiry,
    maybe_enqueue_planner_sync,
    maybe_enqueue_research_sweep,
    maybe_enqueue_retention_sweep,
    maybe_enqueue_review_expiry,
)
from app.core.tick import run_tick_decide
from app.core.retention import RETENTION_SWEEP, run_retention_sweep
from app.core.scene import SUMMARIZE_SCENE, Deferred, run_summarize_scene
from app.core.state import get_state
from app.db.models import HeartbeatState, SiteSuggest, StudyJob
from app.db.jobs import (
    claim_job,
    complete_job,
    defer_job,
    fail_job,
    recover_stuck_jobs,
    touch_job_lock,
)
from app.db.queue import claim, complete, fail, recover_stuck
from app.llm.provider import LLMProvider
from app.ops.backup import BACKUP, run_backup
from app.planner import actions as planner_actions
from app.planner import board_job
from app.planner.client import PlannerClient
from app.planner.jobs import (
    PLANNER_SYNC,
    PLANNER_WRITE,
    WRITE_ABANDONED_NOTICE,
    run_planner_sync,
    run_planner_write,
)
from app.llm import claude_sub
from app.llm.provider import SubscriptionBusy
from app.research import jobs as research_jobs
from app.research.jobs import RESEARCH, build_research_provider, run_research_job
from app.research.sweeps import RESEARCH_SWEEP, run_daily_sweep
from app.research.suggest import INTEREST_SUGGEST, run_batch as run_suggest_batch
from app.research import search as research_search
from app.research import site_suggest
from app.tg import packet_sites as packet_sites_ui
from app.tg import interests as interests_ui
from app.tg import research as research_ui
from app.tg import web_search as web_search_ui
from app.tg import vault as vault_ui
from app.tg import garden as garden_ui
from app.tg import access_windows as access_windows_ui
from app.tg import memory_confirm as memory_confirm_ui
from app.tg import skills as skills_ui
from app.tg import claude as claude_ui
from app.tg import graph as graph_ui
from app.tg import boards as boards_ui
from app.tg.orders import send_order_proposal
from app.tg.proposals import send_proposal
from app.vault.client import VaultClient
from app.vault.kinds import VAULT_PURGE, VAULT_SYNC
from app.vault.sync import maybe_enqueue_vault_sync, run_vault_purge, run_vault_sync

logger = logging.getLogger(__name__)

# How long a failed vault purge waits before the next try (plan 10).
VAULT_PURGE_RETRY = datetime.timedelta(minutes=5)

IDLE_SLEEP_SECONDS = 0.5
RECOVER_INTERVAL_SECONDS = 60


class WebDisabled(Exception):
    """Raised by process_one_update for a web-origin row (update_id < 0)
    when no `web_bot` was supplied (web-chat plan track 1). Caught by
    the same broad except every other row failure goes through, so it
    fails the row through the ordinary retry/MAX_ATTEMPTS path rather
    than a special one -- a worker that is ever started without
    WEB_UI_ENABLED while a stray web row exists (a redeploy mid-rollout,
    a config change) should retry and eventually fail it visibly, not
    crash the claim loop over one row.
    """
# Plan section 6: "A heartbeat task runs in the worker process every
# 60 s." Fine-grained enough for a 3-hour grace window, coarse enough
# that a minute of planning work per day is a rounding error.
HEARTBEAT_INTERVAL_SECONDS = 60


async def process_one_update(
    sessionmaker: async_sessionmaker[AsyncSession],
    dp: Dispatcher,
    bot: Bot,
    clock: Clock,
    web_bot: Bot | None = None,
) -> bool:
    """Claim and process a single update. Returns True iff a row was claimed.

    Extracted from the claim loop so tests can drive exactly one cycle
    without running an infinite loop.

    Web-chat plan track 1: `web_bot` defaults to `None` so every existing
    caller and test keeps working unchanged (the module docstring's
    "Phase 1 signatures unchanged" discipline, extended to this
    signature too). A row's origin -- the *sign* of its `update_id`
    (app/db/models.py's `TelegramUpdate` docstring: negative means web,
    minted by `web_update_seq`; Telegram's own ids are always
    non-negative) -- picks which `Bot` it is fed to: the real one for a
    Telegram row, `web_bot`'s WebSinkSession for a web one. That is the
    only functional change the whole synthetic-update design makes to
    this function: everything upstream (claim, record_inbound) and
    downstream (feed_update, complete/fail) is identical regardless of
    origin, because `dp.feed_update` reads `message.bot`/`callback.bot`
    for every send it makes and neither app/core/* nor app/tg/router.py
    otherwise cares which Bot subclass they were handed.

    A web-origin row (update_id < 0) claimed while `web_bot` is `None`
    (the web UI disabled or not wired into this worker) fails
    immediately, before `feed_update` ever runs -- there is no Bot to
    feed it to, and pretending the real one will do would silently leak
    a synthetic, negative-id update into Telegram-facing code that has
    never seen one.
    """
    async with sessionmaker() as session:
        row = await claim(session)

    if row is None:
        return False

    async with sessionmaker() as session:
        await record_inbound(session, clock)

    started_at = time.monotonic()
    try:
        if row.update_id < 0:
            if web_bot is None:
                raise WebDisabled("web UI is not enabled on this worker")
            bot_for_row = web_bot
        else:
            bot_for_row = bot
        update = Update.model_validate(row.payload, context={"bot": bot_for_row})
        await dp.feed_update(bot_for_row, update)
    except Exception as exc:  # noqa: BLE001 - deliberately broad, see module docstring
        async with sessionmaker() as session:
            await fail(session, row.update_id, type(exc).__name__)
        logger.warning(
            "update processing failed",
            extra={
                "update_id": row.update_id,
                "event": type(exc).__name__,
                "latency_ms": int((time.monotonic() - started_at) * 1000),
            },
        )
    else:
        async with sessionmaker() as session:
            await complete(session, row.update_id)
        logger.info(
            "update processed",
            extra={
                "update_id": row.update_id,
                "latency_ms": int((time.monotonic() - started_at) * 1000),
            },
        )

    return True


async def _run_job(
    session: AsyncSession,
    settings: Settings,
    provider: LLMProvider | None,
    cheap_provider: LLMProvider,
    bot: Bot,
    clock: Clock,
    kind: str,
    payload: dict,
    safety_provider: LLMProvider | None = None,
    job_id: int | None = None,
    sessionmaker: async_sessionmaker[AsyncSession] | None = None,
    planner_client: PlannerClient | None = None,
) -> ExtractOutcome:
    """Dispatch one claimed job to its handler.

    Returns what the job changed, for the caller to act on.
    A dict lookup would be tidier, but the handlers do not share a
    signature, so this stays an explicit branch and an unknown kind
    raises rather than being silently dropped.
    """
    user_state = await get_state(session)

    if kind == SUMMARIZE_SCENE:
        await run_summarize_scene(
            session,
            settings,
            cheap_provider,
            scene_id=payload["scene_id"],
            clock=clock,
            timezone=user_state.timezone,
        )
        return ExtractOutcome()

    if kind == EXTRACT:
        # H2: the extractor emits a strict JSON schema that decides what
        # gets written to memory. It runs on the safety model, not the
        # prose one.
        return await run_extract(
            session,
            settings,
            safety_provider or cheap_provider,
            update_id=payload["update_id"],
            memory_ids=payload.get("memory_ids") or [],
            clock=clock,
            timezone=user_state.timezone,
            intensity=user_state.intensity,
            focus_on=user_state.focus_on,
            due_action=user_state.due_action,
        )

    if kind == SEND_OUTBOUND:
        # The only job kind that uses the main model and the bot: it
        # generates an in-character message and delivers it.
        if provider is None or bot is None:
            raise ValueError("send_outbound needs the main provider and a bot")
        await run_send_outbound(
            session,
            settings,
            provider,
            bot,
            clock=clock,
            outbound_id=payload["outbound_id"],
            # 5d: threaded through so a weekly_review row's analysis step
            # (app/core/review.py's analyze_week) has a safety-model
            # provider to run on. Falls back like every other H2 job
            # kind above, which is what the tests predating 5d rely on.
            safety_provider=safety_provider or cheap_provider,
        )
        return ExtractOutcome()

    if kind == RESEARCH:
        # 4b: a /read job's fetch-then-distill run. Distill is a strict-
        # schema call over a stranger's page text, so it runs on a
        # strict-JSON provider like every other H2 job here -- never the
        # main model, which is reserved for in-character generation.
        # Its own role, `research`, on the safety provider's settings:
        # the safety model unless RESEARCH_MODEL or 🔎 Исследования says
        # otherwise (the Claude subscription, say).
        try:
            outcome = await run_research_job(
                session,
                settings,
                build_research_provider(settings, safety_provider or cheap_provider),
                job_id=payload["job_id"],
                # A /read job carries its URL here; a /study job carries
                # its topic and packet on the study_job row instead.
                url=payload.get("url"),
                clock=clock,
                timezone=user_state.timezone,
            )
        except SubscriptionBusy as busy:
            # The subscription is at its limit: the job (back to
            # `queued` by run_research_job) waits for it, not a failed
            # attempt -- unless that is past MAX_DEFER from when it was
            # asked for, which drops it as `failed:sub_busy`.
            await session.rollback()
            job = await session.get(StudyJob, payload["job_id"])
            if job is not None and busy.resets_at <= job.created_at + research_jobs.MAX_DEFER:
                raise Deferred(busy.resets_at) from None
            outcome = await research_jobs.drop_busy_job(session, clock, payload["job_id"])
        if bot is not None and not payload.get("web"):
            # Reloaded: a rollback on the way (busy, or an unavailable
            # subscription) expired the row read above.
            user_state = await get_state(session)
            # Packet sites (app/core/packets.py): a search whose pages
            # were all off the list kept their sites as candidates; the
            # three most seen ride on the failure line as «➕» buttons --
            # on that failure only, the one whose text points at them
            # (a search that found nothing new, or nothing at all, keeps
            # its candidates in the lists without saying so).
            offer = None
            if (
                outcome.error_code == research_search.NO_RESULTS_FILTERED
                and outcome.candidates > 0
                and outcome.packet in packet_sites.PACKETS
                and packet_sites.writable(settings)
            ):
                offer = packet_sites_ui.failure_keyboard(
                    outcome.packet,
                    await packet_sites.open_candidates(
                        session, outcome.packet, limit=packet_sites_ui.FAILURE_MAX
                    ),
                )
            await _send_research_done(bot, settings, clock, user_state, outcome, offer)
        # A /web job's answer is a message of its own, sent once the job
        # is marked done (process_one_job's _send_web_answers), not this
        # completion line.
        return ExtractOutcome()

    if kind == site_suggest.SITE_SUGGEST:
        # «Подобрать сайты» (app/research/site_suggest.py): one searched
        # strict-schema call on the research role, its sites stored as
        # candidates for the owner to approve -- never added by itself.
        # The result's message goes out once the job is marked done
        # (process_one_job's packet_sites_ui.send_suggest_results).
        try:
            await site_suggest.run_site_suggest(
                session,
                settings,
                build_research_provider(settings, safety_provider or cheap_provider),
                clock,
                suggest_id=payload["suggest_id"],
                timezone=user_state.timezone,
            )
        except SubscriptionBusy as busy:
            # Waits for the subscription like a research job does, up to
            # MAX_DEFER from when it was asked for.
            await session.rollback()
            run = await session.get(SiteSuggest, payload["suggest_id"])
            if run is not None and busy.resets_at <= run.created_at + research_jobs.MAX_DEFER:
                raise Deferred(busy.resets_at) from None
            await site_suggest.drop_busy(session, clock, payload["suggest_id"])
        return ExtractOutcome()

    if kind == INTEREST_SUGGEST:
        # `/interests suggest` (anchor-interest-suggestions-plan.md
        # section 5): one strict-schema call on its own provider
        # (app/research/suggest.py builds it, the lens garden's shape),
        # validated and stored. The batch's message goes out from
        # process_one_job once the job is marked done, through the same
        # send hook the weekly batch uses -- "send after, not inside",
        # as for every other message a job produces.
        await run_suggest_batch(
            session,
            settings,
            clock,
            batch_id=payload["batch_id"],
            timezone=user_state.timezone,
        )
        return ExtractOutcome()

    if kind == lens_assist.LENS_ASSIST:
        # L6a: «применить»'s line or «набросать»'s note
        # (app/core/lens_assist.py), one call on the garden's provider,
        # stored as a ready (or failed) draft. It writes nothing to the
        # vault: the card goes out from process_one_job once the job is
        # marked done, and only its «Да, записать» / «в Inbox» tap writes.
        await lens_assist.run_job(
            session,
            settings,
            clock,
            draft_id=payload["draft_id"],
            timezone=user_state.timezone,
        )
        return ExtractOutcome()

    if kind == RESEARCH_SWEEP:
        # 4d: card expiry + clip-text retention (plan sections 9 and 4).
        # No provider call and no bot, unlike every other kind above --
        # both sweeps are plain SQL housekeeping, so this needs neither
        # `provider` nor `safety_provider` and reports nothing back to
        # the user (there is no command this is a reply to).
        await run_daily_sweep(session, settings, clock)
        return ExtractOutcome()

    if kind == BACKUP:
        # 6e: the nightly encrypted backup (app/ops/backup.py). No
        # provider and no bot, same as RESEARCH_SWEEP above -- it is a
        # subprocess, an age-encrypt stream and an S3 upload, never a
        # model call, and never reports back to the user (the /state
        # "Бэкап: ..." line is how they find out, not a chat message).
        await run_backup(session, settings, clock)
        return ExtractOutcome()

    if kind == RETENTION_SWEEP:
        # 6e: the daily retention sweeps (app/core/retention.py) --
        # plain SQL housekeeping like RESEARCH_SWEEP/NOTEBOOK_EXPIRY
        # above, needing neither `provider` nor `safety_provider`.
        await run_retention_sweep(session, settings, clock)
        return ExtractOutcome()

    if kind == NOTEBOOK_REFLECT:
        # 5b: the same H2 shape as EXTRACT -- strict JSON on the safety
        # model, never the persona one, with the same cheap-provider
        # fallback the tests predating H2 rely on.
        await run_notebook_reflect(
            session,
            settings,
            safety_provider or cheap_provider,
            clock=clock,
            timezone=user_state.timezone,
            scene_id=payload["scene_id"],
        )
        return ExtractOutcome()

    if kind == NOTEBOOK_EXPIRY:
        # 5b: a bulk UPDATE closing stale open_thread entries -- plain
        # SQL housekeeping like RESEARCH_SWEEP above, so it needs
        # neither `provider` nor `safety_provider` and reports nothing
        # back to the user.
        await run_notebook_expiry(session, settings, clock=clock)
        return ExtractOutcome()

    if kind == ORDERS_EXPIRY:
        # 5c: moves stale proposed/awaiting_counter/countered rows to
        # expired (plan section 7's "Expiry") -- plain SQL housekeeping
        # like NOTEBOOK_EXPIRY above, needing neither provider nor a bot.
        await orders_module.expire_stale(session, clock=clock)
        return ExtractOutcome()

    if kind == OBLIGATION_SWEEP:
        # Phase 5: opens yesterday's missed check-in as a debt -- plain
        # SQL like ORDERS_EXPIRY above, idempotent by its unique index.
        state = await get_state(session)
        await sweep_missed_checkin(session, clock, state.timezone)
        return ExtractOutcome()

    if kind == REVIEW_EXPIRY:
        # 5d: moves stale pending review_proposal rows to expired (plan
        # section 8's "A daily sweep (review_expiry)") -- plain SQL
        # housekeeping like NOTEBOOK_EXPIRY/ORDERS_EXPIRY above.
        await review_module.run_review_expiry(session, settings, clock=clock)
        return ExtractOutcome()

    if kind == AMENDMENT_TRIAL:
        # 5d: the blocking eval subset, against a throwaway database
        # only (app/core/amendments.py's own docstring). `job_id` lets
        # the trial extend its own lease across a run of ~13 cases --
        # see app/db/jobs.touch_job_lock's docstring for why that
        # matters here specifically.
        outcome = ExtractOutcome()

        async def _on_case_done() -> None:
            if job_id is not None:
                await touch_job_lock(session, job_id)

        result = await amendments_module.run_trial(
            session,
            settings,
            clock=clock,
            amendment_id=payload["amendment_id"],
            on_case_done=_on_case_done,
        )
        if result is not None:
            outcome.amendment_trial_id = result.amendment_id
        return outcome

    if kind == IDLE_RUN:
        # 6a: the idle framework's own job kind. Unlike every other
        # branch above, this one needs `sessionmaker` rather than the
        # single `session` process_one_job already opened -- run_idle
        # claims, re-checks the gate and finishes the run in separate
        # transactions of its own (its own module docstring says why:
        # a preemption check must see rows another session commits
        # between steps). `provider` runs backfill's summary calls
        # (prose, same as SUMMARIZE_SCENE above); `safety_provider` runs
        # its reflect calls (strict JSON, same as NOTEBOOK_REFLECT
        # above). Never sends anything and never touches `bot` -- see
        # app/core/idle/'s own isolation test.
        if sessionmaker is None:
            raise ValueError("idle_run needs sessionmaker")
        await run_idle(
            sessionmaker,
            settings,
            provider or cheap_provider,
            safety_provider or cheap_provider,
            clock,
            run_id=payload["run_id"],
            job_id=job_id,
            manual=bool(payload.get("manual", False)),
        )
        return ExtractOutcome()

    if kind == PLANNER_SYNC:
        # P2: no LLM call, no bot needed to do the work -- a bot is only
        # used, best-effort, for the once-only "reconnect the planner"
        # notice on a revoked grant (see app/planner/jobs.py).
        if planner_client is None:
            raise ValueError("planner_sync needs a PlannerClient")
        synced = await run_planner_sync(
            session,
            settings,
            planner_client,
            clock,
            timezone=user_state.timezone,
            bot=bot,
            chat_id=user_state.chat_id,
        )
        # Board sync: one pass after a sync that worked, never inside
        # it -- its own job kind, gated and bucketed by maybe_enqueue.
        if synced:
            await board_job.maybe_enqueue(session, settings, clock)
        return ExtractOutcome()

    if kind == board_job.BOARD_SYNC:
        # Board sync (app/planner/board_job.py): no LLM call. Never
        # raises for a planner or vault failure -- the pass records its
        # outcome and the next one is 15 minutes away. `/boards now` and
        # `/boards preview` queue it with a trigger, and get its result
        # as a reply; so does the planner's "Sync with Obsidian" button
        # (trigger `planner`), whose reply is its record in Telegram. An
        # automatic pass sends nothing.
        if planner_client is None:
            raise ValueError("board_sync needs a PlannerClient")
        trigger = payload.get("trigger", board_job.TRIGGER_AUTO)
        result = await board_job.run_pass(
            session, settings, planner_client, VaultClient.from_settings(settings), clock, trigger=trigger
        )
        if trigger != board_job.TRIGGER_AUTO and bot is not None:
            await bot.send_message(chat_id=user_state.chat_id, text=boards_ui.result_text(result))
        return ExtractOutcome()

    if kind == PLANNER_WRITE:
        # P3: same shape as PLANNER_SYNC above -- no LLM call, bot used
        # only for the canned confirmation / revoked-grant notice.
        if planner_client is None:
            raise ValueError("planner_write needs a PlannerClient")
        await run_planner_write(
            session,
            settings,
            planner_client,
            clock,
            planner_action_id=payload["planner_action_id"],
            timezone=user_state.timezone,
            bot=bot,
            chat_id=user_state.chat_id,
        )
        return ExtractOutcome()

    if kind == TICK_DECIDE:
        # H2: the safety model decides whether there is a natural reason
        # to write first -- another strict-schema verdict. It plans an
        # outbound row at most; the send-time gate still has the last
        # word (plan section 8).
        await run_tick_decide(
            session,
            settings,
            safety_provider or cheap_provider,
            clock=clock,
            local_date=datetime.date.fromisoformat(payload["local_date"]),
            hour=payload["hour"],
        )
        return ExtractOutcome()

    if kind == VAULT_SYNC:
        # 8b: one sync pass (phase-8 plan section 7). No model call, no
        # bot: an unreachable vault completes the job normally, and the
        # next minute's pass tries again. 8c hands the PassResult back
        # on `outcome.vault_pass_result` -- process_one_job sends the
        # notice and any newly-sendable hold messages through
        # app/tg/vault.py *after* the job is marked done, the same
        # "send after, not inside" rule outcome.order_proposed and
        # outcome.amendment_trial_id already follow.
        result = await run_vault_sync(session, settings, clock)
        outcome = ExtractOutcome()
        outcome.vault_pass_result = result
        return outcome

    if kind == VAULT_PURGE:
        # 8b: /delete's reach into the vault (phase-8 plan section 10).
        # Any failure defers by five minutes -- Deferred keeps attempts
        # at 0, so "/delete must really delete" never gives up.
        if not await run_vault_purge(settings):
            raise Deferred(clock.now_utc() + VAULT_PURGE_RETRY)
        return ExtractOutcome()

    if kind == CLAUDE_LIBRARY_DIGEST:
        # C3: the library's once-a-day digest (connector plan section
        # 9). No provider, like RESEARCH_SWEEP/BACKUP above -- plain SQL
        # plus one Telegram send, gated by may_report_now inside
        # run_library_digest itself (which raises Deferred, not an
        # exception, when it is not allowed to send right now).
        if bot is not None:
            await claude_ui.run_library_digest(session, settings, clock, bot, payload)
        return ExtractOutcome()

    if kind == access_windows.ACCESS_WINDOW:
        # Access windows (app/core/access_windows.py): a reminder before
        # /vault notes or /claude library lapses, or the lapse itself.
        # The lapse needs no bot -- the switch is turned off first, and
        # only its notice waits for one (and for may_report_now).
        if bot is not None:
            await access_windows_ui.run_job(session, settings, clock, bot, payload)
        else:
            item = access_windows.parse(payload)
            if item.action == access_windows.EXPIRE:
                await access_windows.expire(session, clock, item)
        return ExtractOutcome()

    if kind == memory_confirm.MEMORY_CONFIRM:
        # R2: the day's «Я бы запомнил:» card (app/tg/memory_confirm.py),
        # held by may_report_now inside run_job, which raises Deferred.
        # Without a bot there is nothing to do: the items wait, or expire.
        if bot is not None:
            await memory_confirm_ui.run_job(session, settings, clock, bot, payload)
        return ExtractOutcome()

    if kind == skills_module.SKILL_CARD:
        # R3: one drafted skill's card (app/tg/skills.py), held by
        # may_report_now inside run_job, which raises Deferred. Without a
        # bot the draft waits, or expires.
        if bot is not None:
            await skills_ui.run_job(session, settings, clock, bot, payload)
        return ExtractOutcome()

    if kind == GRAPH_PRUNE:
        # Footer link pruning's weekly dry run (app/tg/graph.py). One
        # vaultd read and one Telegram send; held by may_report_now
        # inside run_weekly, which raises Deferred, as the digest does.
        if bot is not None:
            await graph_ui.run_weekly(session, settings, clock, bot)
        return ExtractOutcome()

    raise ValueError(f"unknown job kind: {kind}")


async def process_one_job(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    cheap_provider: LLMProvider,
    clock: Clock,
    bot: Bot | None = None,
    provider: LLMProvider | None = None,
    safety_provider: LLMProvider | None = None,
    planner_client: PlannerClient | None = None,
) -> bool:
    """Claim and run a single due job. Returns True iff a job was claimed.

    Mirrors process_one_update: claim (which commits and releases the
    lock), run outside the lock, then complete or fail. Deferred is not
    a failure -- see app/core/scene.Deferred.
    """
    async with sessionmaker() as session:
        job = await claim_job(session)

    if job is None:
        return False

    job_id, kind, payload = job.id, job.kind, job.payload
    started_at = time.monotonic()
    outcome = ExtractOutcome()
    try:
        async with _keep_lease(sessionmaker, job_id, kind), sessionmaker() as session:
            outcome = await _run_job(
                session, settings, provider, cheap_provider, bot, clock, kind, payload,
                safety_provider, job_id, sessionmaker, planner_client,
            )
    except Deferred as deferred:
        async with sessionmaker() as session:
            await defer_job(session, job_id, deferred.run_after)
        logger.info("job deferred", extra={"job_id": job_id, "kind": kind})
    except Exception as exc:  # noqa: BLE001 - deliberately broad, see module docstring
        async with sessionmaker() as session:
            terminal = await fail_job(session, job_id, type(exc).__name__)
            # A PLANNER_WRITE job that exhausts its retries without ever
            # raising PlannerAuthError (e.g. the planner stayed
            # unreachable the whole time) would otherwise leave the
            # planner_action stuck `accepted` with the user never told
            # the write did not happen -- see design review finding 6.
            if terminal and kind == PLANNER_WRITE:
                await planner_actions.mark_failed(session, payload["planner_action_id"])
                if bot is not None:
                    user_state = await get_state(session)
                    await bot.send_message(chat_id=user_state.chat_id, text=WRITE_ABANDONED_NOTICE)
            # A «Подобрать сайты» run whose job is gone for good: failed
            # now, so the button works again at once (not «Уже подбираю»
            # until site_suggest.QUEUED_STALE); its one message goes out
            # with the next heartbeat's send.
            if terminal and kind == site_suggest.SITE_SUGGEST:
                await site_suggest.fail_interrupted(session, clock, payload["suggest_id"])
        logger.warning(
            "job failed",
            extra={
                "job_id": job_id,
                "kind": kind,
                "event": type(exc).__name__,
                "latency_ms": int((time.monotonic() - started_at) * 1000),
            },
        )
    else:
        async with sessionmaker() as session:
            await complete_job(session, job_id)
        logger.info(
            "job processed",
            extra={
                "job_id": job_id,
                "kind": kind,
                "latency_ms": int((time.monotonic() - started_at) * 1000),
            },
        )
        # Sent after the job is marked done, not inside it: a send that
        # fails must not roll the job back and re-run the model call.
        # A proposal with no message is recoverable (the next one
        # expires it); a double-charged extraction is not.
        if outcome.created and bot is not None:
            await _send_proposals(sessionmaker, bot, outcome)
        # 5c: a standing-order proposal from this turn's extraction,
        # sent through app/tg/orders.py -- never through
        # app/tg/proposals.py, because it is not a Proposal row (see
        # ExtractOutcome.order_proposed's own docstring).
        if outcome.order_proposed is not None and bot is not None:
            await _send_order_proposal(sessionmaker, bot, outcome.order_proposed)
        # 5d: the amendment_trial result message ("Поправка принята."/
        # "не прошла проверку и не применена."), sent through
        # app/tg/amendments.py -- never through app/tg/proposals.py, for
        # the same reason ExtractOutcome.order_proposed's own docstring
        # gives: this is not a Proposal row either.
        if outcome.amendment_trial_id is not None and bot is not None:
            await _send_amendment_result(sessionmaker, bot, outcome.amendment_trial_id)
        # 8c: the vault notice and any pending hold messages (plan
        # section 8), through app/tg/vault.py.
        if outcome.vault_pass_result is not None and bot is not None:
            await _send_vault_pass_updates(sessionmaker, bot, settings, clock, outcome.vault_pass_result)
            # L3 (spec section 2): the lens garden's one message per run,
            # after the pass that wrote its report note -- a sibling of
            # the hook above, not part of it, so neither can stop the
            # other. It retries an unsent run on every pass.
            await _send_garden_cards(sessionmaker, bot, settings, clock)
            # L4 (the owner's amendment (b)): each finished lens
            # research's own result message, as soon as the job is done
            # -- another sibling with its own try/except, so a failed
            # result send never holds the garden message back, nor the
            # other way round.
            await _send_research_results(sessionmaker, bot, settings, clock)
            # L6a: a «применить» / «набросать» card held by quiet hours
            # goes out on a later pass; a sibling again.
            await _send_assist_results(sessionmaker, bot, settings, clock)
        if kind == lens_assist.LENS_ASSIST and bot is not None:
            # L6a: the line's (or the note's) card, right after its job.
            await _send_assist_results(sessionmaker, bot, settings, clock)
        # `/interests suggest` (anchor-interest-suggestions-plan.md
        # section 5, step 4): a manual batch's message, or the one line
        # a failed one sends instead, right after its job; and after
        # every idle run, which is where the weekly batch is made. The
        # hook is gated inside (`may_report_now`): a held batch waits
        # for the heartbeat's next tick.
        if kind == INTEREST_SUGGEST and bot is not None:
            await _send_interest_suggestions(
                sessionmaker, bot, settings, clock, failed_batch_id=payload.get("batch_id")
            )
        if kind == IDLE_RUN and bot is not None:
            await _send_interest_suggestions(sessionmaker, bot, settings, clock)
        # /web: the answer, right after its job (app/tg/web_search.py),
        # held by quiet hours and a pause like any report.
        if kind == RESEARCH and payload.get("web") and bot is not None:
            await _send_web_answers(sessionmaker, bot, settings, clock)
        # «Подобрать сайты»: the run's one message, right after its job,
        # held like any report (the heartbeat sends it later).
        if kind == site_suggest.SITE_SUGGEST and bot is not None:
            await _send_site_suggestions(sessionmaker, bot, settings, clock)
    if (kind in LEASED_KINDS or kind == SEND_OUTBOUND) and bot is not None:
        # The subscription refused for a reason waiting will not mend:
        # one message per outage, whichever job ran into it (a weekly
        # review's analysis included, app/core/outbound_send.py).
        await _send_subscription_notice(sessionmaker, bot, settings, clock)

    return True


async def _send_subscription_notice(
    sessionmaker: async_sessionmaker[AsyncSession], bot: Bot, settings: Settings, clock: Clock
) -> None:
    """«Подписка недоступна: …», once per outage of the Claude
    subscription route (app/llm/claude_sub.py's notice latch), when a
    report may go out now; held for the next job otherwise."""
    if claude_sub.installed() is None:
        return
    try:
        async with sessionmaker() as session:
            user_state = await get_state(session)
        if not may_report_now(settings, clock, user_state):
            return
        code = claude_sub.take_notice()
        if code is None:
            return
        await bot.send_message(
            chat_id=user_state.chat_id, text=research_ui.subscription_notice(code)
        )
        logger.info(
            "subscription notice sent", extra={"event": "claude_sub_notice", "error_code": code}
        )
    except Exception as exc:  # noqa: BLE001 - a notice must never fail the job loop
        logger.warning(
            "subscription notice failed",
            extra={"event": "claude_sub_notice", "error_code": type(exc).__name__},
        )


# Job kinds that may run for minutes on end (a research job's searches,
# fetches and distills; an idle run's research; a «применить» line on
# the subscription's CLI): their queue lease is
# kept fresh while they run, so `recover_stuck_jobs` does not hand them
# to a second run at STUCK_AFTER (app/db/jobs.py's `touch_job_lock`).
LEASED_KINDS = frozenset(
    {RESEARCH, IDLE_RUN, lens_assist.LENS_ASSIST, site_suggest.SITE_SUGGEST}
)
LEASE_TOUCH_S = 60.0


@contextlib.asynccontextmanager
async def _keep_lease(sessionmaker: async_sessionmaker[AsyncSession], job_id: int, kind: str):
    """Touch the job's lock every LEASE_TOUCH_S while the body runs."""
    if kind not in LEASED_KINDS:
        yield
        return

    async def touch() -> None:
        while True:
            await asyncio.sleep(LEASE_TOUCH_S)
            try:
                async with sessionmaker() as session:
                    await touch_job_lock(session, job_id)
            except Exception as exc:  # noqa: BLE001 - the next touch may succeed
                logger.warning(
                    "job lease not touched",
                    extra={"job_id": job_id, "error_code": type(exc).__name__},
                )

    task = asyncio.create_task(touch())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _send_site_suggestions(
    sessionmaker: async_sessionmaker[AsyncSession], bot: Bot, settings: Settings, clock: Clock
) -> None:
    """«Подобрать сайты» results not yet sent (app/tg/packet_sites.py).
    A failed send must not fail the job loop or the heartbeat tick: the
    run stays unsent and the next tick tries again."""
    try:
        await packet_sites_ui.send_suggest_results(sessionmaker, bot, settings, clock)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        logger.warning(
            "site suggest send failed",
            extra={"event": "site_suggest_send", "error_code": type(exc).__name__},
        )


async def _send_research_done(
    bot: Bot, settings: Settings, clock: Clock, user_state, outcome, offer=None
) -> None:
    """One short line when a /read job finishes, if it may be sent.

    Out of character on purpose, like every other system reply: the
    bot reporting on a task, not Anchor talking. `offer` is the packet
    sites' «➕» keyboard for a search whose pages were all off the list
    (None otherwise); the line then points at it.
    """
    if not may_report_now(settings, clock, user_state):
        logger.info(
            "research completion not sent", extra={"job_id": outcome.job_id, "event": "quiet"}
        )
        return
    text = research_ui.completion_text(
        status=outcome.status,
        error_code=outcome.error_code,
        visible_cards=outcome.visible_cards,
        # Which sites a search that found nothing looked at (config).
        packet=outcome.packet,
        domains=research_jobs.packet_domains(settings, outcome.packet) or (),
        sources=packet_sites.writable(settings),
        offer=offer is not None,
    )
    if outcome.error_code in claude_sub.UNAVAILABLE:
        # This line already says the subscription is unavailable: the
        # separate notice (_send_subscription_notice) would repeat it.
        claude_sub.take_notice()
    if offer is not None:
        await bot.send_message(chat_id=user_state.chat_id, text=text, reply_markup=offer)
    else:
        await bot.send_message(chat_id=user_state.chat_id, text=text)
    logger.info(
        "research completion sent",
        extra={"job_id": outcome.job_id, "cards": outcome.visible_cards},
    )


async def _send_proposals(
    sessionmaker: async_sessionmaker[AsyncSession], bot: Bot, outcome: ExtractOutcome
) -> None:
    """Send confirmation messages for proposals a job created.

    Only the newest can still be pending -- proposal.create() expires
    any outstanding one -- so send_proposal() is a no-op for the rest,
    by its own pending check. The first expired id is handed along so
    its now-stale buttons get edited away (plan section 8).
    """
    async with sessionmaker() as session:
        user_state = await get_state(session)
    expired_id = outcome.expired[0] if outcome.expired else None
    for proposal_id in outcome.created:
        try:
            await send_proposal(
                sessionmaker,
                bot,
                chat_id=user_state.chat_id,
                proposal_id=proposal_id,
                expired_id=expired_id,
            )
        except Exception as exc:  # noqa: BLE001 - a failed send must not fail the job
            logger.warning(
                "proposal send failed",
                extra={"proposal_id": proposal_id, "event": type(exc).__name__},
            )


async def _send_order_proposal(
    sessionmaker: async_sessionmaker[AsyncSession], bot: Bot, order_id: int
) -> None:
    """The extractor's own standing-order proposal card (5c)."""
    async with sessionmaker() as session:
        user_state = await get_state(session)
    try:
        await send_order_proposal(sessionmaker, bot, chat_id=user_state.chat_id, order_id=order_id)
    except Exception as exc:  # noqa: BLE001 - a failed send must not fail the job
        logger.warning(
            "order proposal send failed",
            extra={"order_id": order_id, "event": type(exc).__name__},
        )


async def _send_vault_pass_updates(
    sessionmaker: async_sessionmaker[AsyncSession],
    bot: Bot,
    settings: Settings,
    clock: Clock,
    result,
) -> None:
    """The vault notice and any newly-sendable hold messages (8c)."""
    try:
        await vault_ui.send_pass_updates(sessionmaker, bot, settings, clock, result)
    except Exception as exc:  # noqa: BLE001 - a failed send must not fail the job
        logger.warning("vault pass send failed", extra={"event": type(exc).__name__})


async def _send_garden_cards(
    sessionmaker: async_sessionmaker[AsyncSession],
    bot: Bot,
    settings: Settings,
    clock: Clock,
) -> None:
    """The lens garden's message, if a run is waiting and nothing holds it
    (L3, app/tg/garden.py). A failure is logged by type only and never
    fails the pass: the job is already done, and the run stays unsent
    for the next minute's pass."""
    try:
        await garden_ui.send_pending(sessionmaker, bot, settings, clock)
    except Exception as exc:  # noqa: BLE001 - a failed send must not fail the job
        logger.warning("lens garden send failed", extra={"event": type(exc).__name__})


async def _send_interest_suggestions(
    sessionmaker: async_sessionmaker[AsyncSession],
    bot: Bot,
    settings: Settings,
    clock: Clock,
    *,
    failed_batch_id: int | None = None,
) -> None:
    """The newest finished, unsent suggestion batch's message, manual or
    weekly (app/tg/interests.py's `send_suggestions`, which holds it
    while `may_report_now` says no). With `failed_batch_id` -- an
    INTEREST_SUGGEST job's own batch -- first the one line that batch
    sends if it failed (`send_batch_failed`; a batch that did not fail
    sends nothing there). A failure is logged by type only and never
    fails the job or the heartbeat tick: the batch is already stored and
    paid for, and stays unsent for the next pass."""
    try:
        if failed_batch_id is not None:
            await interests_ui.send_batch_failed(
                sessionmaker, bot, settings, clock, batch_id=failed_batch_id
            )
        await interests_ui.send_suggestions(sessionmaker, bot, settings, clock)
    except Exception as exc:  # noqa: BLE001 - a failed send must not fail the job
        logger.warning("interest suggestions send failed", extra={"event": type(exc).__name__})


async def _send_research_results(
    sessionmaker: async_sessionmaker[AsyncSession],
    bot: Bot,
    settings: Settings,
    clock: Clock,
) -> None:
    """Lens research results (L4, app/tg/garden.py's
    `send_research_results`): a finished job's «в Inbox» / «не нужно»
    message, or «ничего не нашлось», under the garden message's holds.
    A failure is logged by type only and never fails the pass; an unsent
    result stays unsent (its job's `offered_at` null) for the next
    minute's pass."""
    try:
        await garden_ui.send_research_results(sessionmaker, bot, settings, clock)
    except Exception as exc:  # noqa: BLE001 - a failed send must not fail the job
        logger.warning("lens research send failed", extra={"event": type(exc).__name__})


async def _send_assist_results(
    sessionmaker: async_sessionmaker[AsyncSession],
    bot: Bot,
    settings: Settings,
    clock: Clock,
) -> None:
    """«Применить» / «набросать» cards (L6a, app/tg/garden.py's
    `send_assist_results`): a ready line with «Да, записать» / «Нет», a
    drafted note with «в Inbox» / «не нужно», or why it failed, under the
    garden message's holds. A failure is logged by type only and never
    fails the job; an unsent card stays unsent for the next pass."""
    try:
        await garden_ui.send_assist_results(sessionmaker, bot, settings, clock)
    except Exception as exc:  # noqa: BLE001 - a failed send must not fail the job
        logger.warning("lens assist send failed", extra={"event": type(exc).__name__})


async def _send_web_answers(
    sessionmaker: async_sessionmaker[AsyncSession],
    bot: Bot,
    settings: Settings,
    clock: Clock,
) -> None:
    """Every finished /web answer not yet sent (app/tg/web_search.py's
    `send_web_answers`, which holds them while `may_report_now` says
    no). A failure is logged by type only and never fails the job or the
    heartbeat tick: the answer is stored on its job and stays unsent
    (`offered_at` null) for the next pass."""
    try:
        await web_search_ui.send_web_answers(sessionmaker, bot, settings, clock)
    except Exception as exc:  # noqa: BLE001 - a failed send must not fail the job
        logger.warning("web answer send failed", extra={"event": type(exc).__name__})


async def _send_amendment_result(
    sessionmaker: async_sessionmaker[AsyncSession], bot: Bot, amendment_id: int
) -> None:
    """The amendment_trial result message (5d)."""
    from app.tg.amendments import send_trial_result

    async with sessionmaker() as session:
        user_state = await get_state(session)
    try:
        await send_trial_result(sessionmaker, bot, chat_id=user_state.chat_id, amendment_id=amendment_id)
    except Exception as exc:  # noqa: BLE001 - a failed send must not fail the job
        logger.warning(
            "amendment trial result send failed",
            extra={"amendment_id": amendment_id, "event": type(exc).__name__},
        )


async def _claim_loop(
    sessionmaker: async_sessionmaker[AsyncSession],
    dp: Dispatcher,
    bot: Bot,
    settings: Settings,
    cheap_provider: LLMProvider,
    clock: Clock,
    provider: LLMProvider | None = None,
    safety_provider: LLMProvider | None = None,
    web_bot: Bot | None = None,
    planner_client: PlannerClient | None = None,
) -> None:
    """Updates first, then due jobs, then idle (phase-2 plan section 3)."""
    while True:
        if await process_one_update(sessionmaker, dp, bot, clock, web_bot):
            continue
        if await process_one_job(
            sessionmaker, settings, cheap_provider, clock, bot, provider, safety_provider,
            planner_client,
        ):
            continue
        await asyncio.sleep(IDLE_SLEEP_SECONDS)


async def _heartbeat_loop(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    clock: Clock,
    bot: Bot | None = None,
) -> None:
    """Plan due intents once a minute (phase-3 plan section 6).

    Broad except, like the loops above: a heartbeat that died on one
    bad tick would silently stop every proactive message for the rest
    of the process's life, and the first sign would be a morning that
    never arrived.

    4d adds the research sweep enqueue as a second step in the same
    tick, right after `heartbeat()` -- deliberately not *inside*
    `heartbeat()`. app/core/scheduler.py's module docstring has the
    full reasoning; short version: several existing tests call
    `heartbeat()` directly and assert an exact `job` table state
    afterwards (e.g. "a failed planning gate inserts no row" means zero
    job rows, not just zero outbound rows), and those tests predate 4d.
    Running it as a sibling call here gets the same once-a-minute
    cadence -- which is all `maybe_enqueue_research_sweep`'s dedup key
    needs to become "once a local day" -- without touching what
    `heartbeat()` itself does or does not insert. Both calls share the
    broad except below for the same reason they are both here: a sweep
    that silently stopped enqueueing would be no louder a failure than a
    heartbeat that did, and neither deserves to take the other down with
    it, but a single try/except is simpler than two and the failure mode
    (log and retry next minute) is identical either way.

    `bot` (anchor-interest-suggestions-plan.md section 5, step 4) is for
    the one step here that sends: a suggestion batch held by quiet hours,
    a pause or /quiet goes out on the first tick after the hold ends.
    It runs after the try/except, with its own (`_send_interest_
    suggestions`), so a failed planning step never holds a batch back
    and a failed send never stops the planning. None (the tests that
    drive this loop without one) skips it.
    """
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        try:
            async with sessionmaker() as session:
                await heartbeat(session, settings, clock)
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_research_sweep(session, clock, state.timezone)
            # P2: same shape and the same reason as the research sweep
            # right above -- see app/core/scheduler.py's module docstring
            # for why this is a sibling step and not inside heartbeat().
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_planner_sync(session, settings, clock, state.timezone)
            # 5b: the notebook's own daily sweep, same cadence and same
            # "not inside heartbeat()" reasoning as the research sweep
            # right above it -- see app/core/scheduler.py's module
            # docstring.
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_notebook_expiry(session, clock, state.timezone)
            # 5c: standing orders' own daily sweep, same cadence and same
            # "not inside heartbeat()" reasoning as the two sweeps above.
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_orders_expiry(session, clock, state.timezone)
            # Phase 5: the debt queue's missed-check-in sweep, same
            # cadence and reasoning.
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_obligation_sweep(session, clock, state.timezone)
            # 5d: the weekly review's own daily sweep, same cadence and
            # same "not inside heartbeat()" reasoning as the three above.
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_review_expiry(session, clock, state.timezone)
            # 6e: the nightly backup, same cadence and same "not inside
            # heartbeat()" reasoning as the sweeps above -- see
            # app/core/scheduler.py's maybe_enqueue_backup for the extra
            # gates (BACKUP_ENABLED, BACKUP_TIME) this one alone checks.
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_backup(session, settings, clock, state.timezone)
            # 6e: the daily retention sweeps, same cadence and same
            # "not inside heartbeat()" reasoning as every sweep above.
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_retention_sweep(session, clock, state.timezone)
            # C3: the library's once-a-day digest, same cadence and same
            # "not inside heartbeat()" reasoning as every sweep above --
            # see app/core/scheduler.py's maybe_enqueue_library_digest
            # for the extra gate (CLAUDE_ACCESS_ENABLED, LENS_ENABLED or
            # the lens door, CLAUDE_LIBRARY_DIGEST_TIME) this one alone checks.
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_library_digest(session, settings, clock, state.timezone)
            # Access windows: a reminder the day before /vault notes or
            # /claude library lapses, and the lapse. Every minute, not
            # once a day: a window lapses at its own minute. Same "not
            # inside heartbeat()" reasoning as the sweeps above.
            async with sessionmaker() as session:
                await access_windows.maybe_enqueue(session, settings, clock)
            # R2: memory confirmation's sweep and its daily card, every
            # minute for the same reason: the card is due when the dialog
            # has gone quiet, which is no fixed time of day.
            async with sessionmaker() as session:
                await memory_confirm.maybe_enqueue(session, settings, clock)
            # R3: skill drafts' sweep and a card for each new draft, every
            # minute: a draft appears when an idle run ends, at no fixed
            # time.
            async with sessionmaker() as session:
                await skills_module.maybe_enqueue(session, settings, clock)
            # Footer link pruning's weekly dry run, same cadence and same
            # "not inside heartbeat()" reasoning as the digest above.
            async with sessionmaker() as session:
                state = await get_state(session)
                await maybe_enqueue_graph_prune(session, settings, clock, state.timezone)
            # 6a: idle planning, same cadence and same "not inside
            # heartbeat()" reasoning as the four sweeps above -- see
            # app/core/scheduler.py's module docstring. plan_idle opens
            # its own session (app/core/idle/planner.py) rather than
            # reusing one from here, matching every other sibling step.
            async with sessionmaker() as session:
                await plan_idle(session, settings, clock)
            # 6a: the heartbeat's own liveness stamp (6e's /readyz reads
            # this). A bare targeted UPDATE, not through app/core/state.py
            # -- heartbeat_state is not user_state, and this loop is not
            # under app/core/idle/'s isolation rules anyway.
            async with sessionmaker() as session:
                await session.execute(
                    sql_update(HeartbeatState)
                    .where(HeartbeatState.id == 1)
                    .values(heartbeat_at=clock.now_utc())
                )
                await session.commit()
            # 8b: this minute's vault pass, in mirror/sync only -- a
            # sibling step for the same reason as the research sweep.
            async with sessionmaker() as session:
                await maybe_enqueue_vault_sync(session, settings, clock)
            # Packet sites: this process's snapshot of the owner's
            # stored sites (app/core/packets.py), re-read every minute so
            # a change made by another process reaches the synchronous
            # gates (the menu, the idle planner) within a tick.
            async with sessionmaker() as session:
                await packet_sites.refresh(session, settings)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            logger.warning("heartbeat failed", extra={"event": type(exc).__name__})
        if bot is not None:
            await _send_interest_suggestions(sessionmaker, bot, settings, clock)
            # /web: an answer held by quiet hours or a pause goes out on
            # the first tick after the hold ends, like a suggestion batch.
            await _send_web_answers(sessionmaker, bot, settings, clock)
            # «Подобрать сайты»: a result held the same way.
            await _send_site_suggestions(sessionmaker, bot, settings, clock)


WATCHDOG_INTERVAL_SECONDS = 60


def watchdog_is_stale(
    heartbeat_at: datetime.datetime | None,
    now: datetime.datetime,
    started_at: datetime.datetime,
    stale_after: datetime.timedelta,
) -> bool:
    """Pure predicate behind the liveness watchdog (Phase 6 plan section
    9.6; milestone 6e). Separated from `_watchdog_loop` so a test can
    drive it with an injected clock and no database at all.

    Railway's own healthcheck (`/readyz`, app/tg/webhook.py) is only
    consulted at deploy time -- it does not restart a service that goes
    unhealthy later in its life. This predicate is what backs the
    in-process fallback: the process kills *itself* when the heartbeat
    has gone stale, so Railway's restart policy (which does apply to a
    crashed process) brings it back.

    **The startup grace.** Before `started_at + stale_after` has
    elapsed, a `heartbeat_at` of `None` -- the heartbeat loop has not
    stamped it even once yet -- is never stale. Without this, the
    watchdog would kill a freshly-deployed process during the first
    `HEARTBEAT_INTERVAL_SECONDS` or so of its life, before the
    heartbeat loop's very first tick has had a chance to run at all.
    Once that grace has passed, a still-`None` heartbeat_at *is* stale
    -- the heartbeat loop genuinely never ran, which is exactly the
    failure this watchdog exists to catch.
    """
    if heartbeat_at is None:
        return now - started_at > stale_after
    return now - heartbeat_at > stale_after


async def _watchdog_loop(
    sessionmaker: async_sessionmaker[AsyncSession],
    settings: Settings,
    clock: Clock,
    *,
    exit_fn=None,
    started_at: datetime.datetime | None = None,
) -> None:
    """Checks heartbeat staleness once a minute; exits the process if stale.

    `exit_fn` defaults to `os._exit` (not `sys.exit`, which only raises
    SystemExit and would be caught by this loop's own broad except, or
    by aiohttp/asyncio machinery above it -- the point is an immediate,
    unrecoverable process exit for Railway's restart policy to act on).
    Overridable so a test can assert it was *called* with the right
    code rather than actually terminating the test process.
    """
    exit_fn = exit_fn if exit_fn is not None else (lambda code: os._exit(code))
    started_at = started_at if started_at is not None else clock.now_utc()
    stale_after = datetime.timedelta(minutes=settings.LIVENESS_STALE_MIN)
    while True:
        await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)
        try:
            async with sessionmaker() as session:
                result = await session.execute(
                    sql_select(HeartbeatState.heartbeat_at).where(HeartbeatState.id == 1)
                )
                heartbeat_at = result.scalar_one_or_none()
        except Exception as exc:  # noqa: BLE001 - a check failure is not itself staleness
            logger.warning("watchdog check failed", extra={"event": type(exc).__name__})
            continue
        if watchdog_is_stale(heartbeat_at, clock.now_utc(), started_at, stale_after):
            logger.error("heartbeat stale, exiting", extra={"event": "heartbeat_stale"})
            exit_fn(1)
            return


async def _recover_loop(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    while True:
        await asyncio.sleep(RECOVER_INTERVAL_SECONDS)
        async with sessionmaker() as session:
            recovered = await recover_stuck(session)
            recovered_jobs = await recover_stuck_jobs(session)
        if recovered:
            logger.info("recovered stuck rows", extra={"count": recovered})
        if recovered_jobs:
            logger.info("recovered stuck jobs", extra={"count": recovered_jobs})


async def run_worker(
    sessionmaker: async_sessionmaker[AsyncSession],
    dp: Dispatcher,
    bot: Bot,
    settings: Settings,
    cheap_provider: LLMProvider,
    clock: Clock,
    provider: LLMProvider | None = None,
    safety_provider: LLMProvider | None = None,
    web_bot: Bot | None = None,
    planner_client: PlannerClient | None = None,
) -> list[asyncio.Task]:
    """Start the claim loop, the recovery sweep and the heartbeat.

    `safety_provider` (H2) defaults to None, and every job that needs it
    falls back to `cheap_provider` -- which is what the tests predating
    H2 rely on. app/main.py always supplies it. `web_bot` (web-chat plan
    track 1) similarly defaults to None; track 2's app/main.py supplies
    it only when WEB_UI_ENABLED. `planner_client` (P2) likewise defaults
    to None; it is only required when a PLANNER_SYNC job is actually
    claimed, which cannot happen with PLANNER_ENABLED off (app/core/
    scheduler.py's maybe_enqueue_planner_sync never enqueues one), so
    tests that do not touch the planner pass no client.
    """
    claim_task = asyncio.create_task(
        _claim_loop(
            sessionmaker,
            dp,
            bot,
            settings,
            cheap_provider,
            clock,
            provider,
            safety_provider,
            web_bot,
            planner_client,
        ),
        name="anchor-claim-loop",
    )
    recover_task = asyncio.create_task(_recover_loop(sessionmaker), name="anchor-recover-loop")
    heartbeat_task = asyncio.create_task(
        _heartbeat_loop(sessionmaker, settings, clock, bot), name="anchor-heartbeat-loop"
    )
    # 6e: the liveness watchdog (plan section 9.6). Started alongside
    # the heartbeat loop, not folded into it -- a heartbeat tick that
    # raises is caught by that loop's own broad except and retried next
    # minute, which is the right behaviour for planning but the wrong
    # one for a watchdog: this loop must keep checking and, when the
    # heartbeat genuinely never recovers, actually exit the process.
    watchdog_task = asyncio.create_task(
        _watchdog_loop(sessionmaker, settings, clock), name="anchor-watchdog-loop"
    )
    return [claim_task, recover_task, heartbeat_task, watchdog_task]


async def stop_worker(tasks: list[asyncio.Task]) -> None:
    """Cancel and await the worker's background tasks (shutdown path)."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
