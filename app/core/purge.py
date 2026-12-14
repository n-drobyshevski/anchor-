"""Deleting everything (plan section 11, build rule 7: "/delete must really delete").

One transaction: cancel research work in flight, one TRUNCATE, then a
reset of the singleton state row. 4a adds the TRUNCATE targets research
data landed in; 4d adds the cancel step -- see `cancel_research_jobs`.

**Why TRUNCATE without CASCADE.** Nothing outside PURGED_TABLES points
into it: every foreign key in the schema either stays inside that list
(message -> telegram_update, message -> scene, memory -> memory,
study_card -> study_clip -> study_job, study_card -> memory,
note_chunk_personal / note_chunk_knowledge / lens_note / note_link ->
vault_file -> memory, lens_round -> weekly_review / lens_version / idle_run,
review_proposal -> lens_round, notebook_entry -> lens_round,
lens_gap -> lens_garden_run -> idle_run / lens_version,
interest_suggestion -> interest_suggest_batch / interest_topic,
packet_candidate -> site_suggest,
study_job -> lens_gap, study_card -> echo_changeset -> lens_gap / study_job /
lens_gap_draft, lens_gap_draft -> lens_gap,
vault_file -> vault_hold) or belongs
to a table that is itself listed. So one TRUNCATE over the whole list succeeds. Leaving CASCADE
off is deliberate: if a future table ever references a purged one and is
not itself listed here, the statement fails loudly instead of silently
skipping it -- which is the direction rule 7 wants. A delete that
quietly misses a table is the worst outcome available.

RESTART IDENTITY is not only tidiness. After "delete everything",
/memories showing `#47` would be a lie about what is in there.

**The two invariants below are the real safety property**, and they are
asserted in tests/test_delete.py rather than here: every table is either
purged or explicitly kept, and every user_state column is either
preserved or explicitly reset. Both fail the moment somebody adds a
table or a column and forgets about this file, which is the only moment
anyone would notice.
"""

from __future__ import annotations

import logging

from sqlalchemy import delete as sql_delete
from sqlalchemy import text as sql_text
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.clock import Clock
from app.core.state import STATE_ID, record_change
from app.db.jobs import enqueue_job
from app.db.models import Job, StudyJob, UserState
from app.vault.epoch import new_epoch
from app.vault.kinds import VAULT_PURGE, VAULT_PURGE_DEDUP_KEY

logger = logging.getLogger(__name__)

# job.kind for research background jobs -- app/research/jobs.py's own
# RESEARCH constant, spelled out here rather than imported. purge.py is
# on the hot path of every /delete regardless of whether the research
# feature has ever been used, and app/research/jobs.py's import chain
# pulls in the fetcher and its httpx/trafilatura dependencies for one
# string; a literal is cheaper and the two are pinned together by
# test_delete.py asserting this matches app.research.jobs.RESEARCH.
_RESEARCH_JOB_KIND = "research"

# study_job.status values that are not yet a final outcome
# (ck_study_job_status: queued|searching|fetching|distilling|done|
# failed|cancelled -- the first four are what cancel_research_jobs
# below flips to 'cancelled').
_STUDY_JOB_NON_TERMINAL = ("queued", "searching", "fetching", "distilling")

# Plan section 11's delete list, plus pending_memory. Section 11 omits
# that one, and it belongs: it holds text the user typed at /remember
# and never classified. Leaving it behind after "delete all my data" is
# exactly the bug rule 7 names.
PURGED_TABLES = (
    "message",
    "memory",
    # 5b: Anchor's own working notes plus the user's own `/mind add`
    # intentions (phase-5 plan section 3). Listed ahead of `scene`,
    # child-first, though `scene_id` is `ON DELETE SET NULL` rather than
    # CASCADE -- the same "TRUNCATE the whole list in one statement"
    # reasoning as `study_card`/`study_clip`/`study_job` below applies
    # regardless of which FK action a column carries.
    "notebook_entry",
    "scene",
    # 5c: standing orders and their check-in results (phase-5 plan
    # section 3). checkin_order_result is listed ahead of checkin and
    # standing_order, child-first -- same "TRUNCATE the whole list in
    # one statement" reasoning as study_card/study_clip/study_job below,
    # even though both its FKs are ON DELETE CASCADE.
    "checkin_order_result",
    "checkin",
    # 5d: the weekly review and persona amendments (phase-5 plan sections
    # 3, 8 and 9). Listed child-first -- persona_amendment.proposal_id
    # references review_proposal, and standing_order.review_proposal_id
    # (already listed above, ON DELETE SET NULL) references it too --
    # same "TRUNCATE the whole list in one statement" reasoning as
    # study_card/study_clip/study_job below: every table any of these
    # three FKs into is itself in this list, so ordering is for
    # readability, not correctness.
    "persona_amendment",
    "review_proposal",
    "weekly_review",
    "standing_order",
    # Phase 5 (spec 2026-09-25): the debt queue.
    "obligation",
    "proposal",
    "journal",
    "state_change",
    "spend_ledger",
    "job",
    "telegram_update",
    "pending_memory",
    # R2: facts held for the daily confirmation card.
    "memory_candidate",
    # R3: drafted skills, waiting, decided or retired.
    "skill_draft",
    # 3a: every proactive message ever planned, sent, skipped or
    # cancelled. Purged, not kept: it is a record of what the bot said
    # to this user and when, which is exactly what "delete all my data"
    # means. It also FKs to `message`, so leaving it out made Postgres
    # refuse the whole TRUNCATE -- /delete failed outright rather than
    # partially succeeding.
    "outbound",
    # H2: one row per safety-model call outcome. No content, but it is a
    # record of when this user was talked to and how the checks behaved
    # while they were -- which "delete all my data" covers.
    "safety_event",
    # The welfare shadow's comparison rows: no content, but a record of
    # how this user's turns were judged, like `safety_event` above.
    "welfare_shadow",
    # 4a: the research loop's three tables (phase-4 plan section 4).
    # study_clip holds text fetched from the web and study_card holds
    # quotes from it, so this is the most content-bearing addition since
    # `message`. Listed child-first, which TRUNCATE does not require but
    # which keeps the order readable against the foreign keys.
    #
    # Their FKs do carry ondelete=CASCADE, unlike the three the docstring
    # above describes -- that cascade is for deleting one job, not for
    # this statement, which names all three tables anyway.
    "study_card",
    "study_clip",
    "study_job",
    # Grok access: "delete all my data" also closes every door that was
    # opened onto it. Truncating revokes all grants at once.
    "access_grant",
    # Claude access (connector plan section 7): the connection, its
    # approved requests and every token hash. access_grant's Claude
    # windows reference oauth_connection, so all go in the same
    # statement; the in-memory pending requests are cleared by the
    # /delete handler (app/tg/data.py).
    "oauth_token",
    "oauth_request",
    "oauth_connection",
    # C3 (connector plan section 9): the library's daily read counter.
    # Content-free (a date and a count), but it is still a record tied
    # to this user's Claude reads, and oauth_connection above -- the
    # standing switch it counts -- is purged the same way.
    "claude_library_read",
    # W2b (anchor-claude-write-plan.md section 7): Claude's write/undo
    # changeset ledger. No paths, no text -- ids, counts and times --
    # but it is still a record of what Claude changed on this user's
    # behalf, and oauth_connection above (its FK, ON DELETE CASCADE) is
    # purged the same way regardless. vaultd's own undo store (the
    # pre-images themselves) is wiped by the vault_purge job's
    # POST /v1/purge, not by this TRUNCATE.
    "claude_changeset",
    # User-set overrides of Claude's write caps (a name and a number).
    # A setting, not content, but "delete all my data" puts every
    # setting back to its default; vaultd's own copy is reset by the
    # same POST /v1/purge that wipes its undo store.
    "claude_write_limit",
    # Runtime model choice (docs/decisions.md): the model picked for each
    # LLM role. A setting, not content -- a role, a model id and prices
    # -- and "delete all my data" puts every setting back to its default,
    # so every role goes back to its env model. No FK in or out. The
    # resolver's in-process cache (app/llm/models.py) is dropped by the
    # /delete handler (app/tg/data.py) after the commit, or the old
    # choice would keep answering until the next restart.
    "llm_model_override",
    # Web-chat plan track 1 (app/db/models.py's WebSession). A live
    # session cookie is a credential, and "delete all my data" has to
    # revoke every way back in along with the data itself -- leaving a
    # `web_session` row behind after a wipe would mean the browser that
    # ran /delete could still read the (now-empty) conversation through
    # a cookie /delete never touched. tests/test_delete.py's coverage
    # test is what forces this: `web_session` has to be listed here or
    # in KEPT_TABLES, or that test fails.
    "web_session",
    # Web-chat plan track 2 (app/db/models.py's WebUpdate, added when the
    # migration was reworked to avoid an ALTER on telegram_update). It
    # holds no content -- only the client_key idempotency marker for a
    # browser-originated update -- but it is still a record tied to this
    # user's browser sessions, and tests/test_delete.py's coverage test
    # forces every table to be listed here or in KEPT_TABLES.
    "web_update",
    # 6a: the idle framework's own tables (Phase 6 plan section 3).
    # idle_change is listed child-first, though its FK is ON DELETE
    # CASCADE -- same "TRUNCATE the whole list in one statement"
    # reasoning as study_card/study_clip/study_job above. All five are
    # user data by the same reasoning purge.py already applies
    # elsewhere: idle_run/idle_change are a record of background work
    # done on this user's behalf and its undo trail; brief_note and
    # interest_topic are content the user will see or chose themselves;
    # backup_log names only ciphertext object keys and sizes, but a
    # backup taken *of* this user's data is still about them.
    "idle_change",
    "idle_run",
    "brief_note",
    "interest_topic",
    # `/interests suggest` (anchor-interest-suggestions-plan.md section
    # 4): the model's proposed topics and the batches they came in,
    # child-first (interest_suggestion's FKs point at the batch, CASCADE,
    # and at interest_topic, SET NULL). The text is what this user was
    # shown, and a tap on it is their decision, so both go with
    # interest_topic in the same statement.
    "interest_suggestion",
    "interest_suggest_batch",
    # Packet sites (app/core/packets.py): the owner's additions to and
    # removals from research's packets, the candidate domains drawn from
    # their searches, and the «Подобрать сайты» runs, child-first
    # (packet_candidate -> site_suggest, SET NULL). Domains hint at the
    # owner's interests, so they go too: after /delete the packets are
    # the env lists again.
    "packet_site",
    "packet_candidate",
    "site_suggest",
    "backup_log",
    # P2: the planner link. planner_credential holds live OAuth tokens --
    # "delete all my data" purging them is the same call plan section
    # 3.1 makes for a revoked grant: the credential is gone, and
    # /planner_link must be run again to relink. planner_snapshot and
    # planner_action are the cached agenda and (from P3) pending writes,
    # both plainly user data.
    "planner_credential",
    "planner_snapshot",
    "planner_action",
    # 8a: the vault's four tables (phase-8 plan section 6), child-first.
    # The note chunks (8e: split by class, below) are derived copies of
    # the user's own notes, vault_file names their files, vault_hold carries fact text waiting
    # for a yes, and vault_status is only timestamps -- but it records
    # when this user's vault was reachable, which is theirs too. The
    # files in the vault itself are 8b's vault_purge job; this empties
    # the database's record of them.
    # 8e (8e plan section 5): vault_chunk is split by class. Both chunk
    # tables are derived copies of the user's own classified notes --
    # personal ones are about the user by definition, and knowledge ones
    # are still the user's own library -- so both go, before vault_file
    # which their composite keys point at. /delete also resets
    # notes_consent (reset_values), or the next pass would rebuild them.
    "note_chunk_personal",
    "note_chunk_knowledge",
    # L1 (anchor-lens-plan.md section 5): the lens tables. lens_note and
    # note_link are derived copies of the user's own notes and their
    # links (both reference vault_file, so they go in this statement);
    # lens_version and lens_read are content-free (hashes, counts,
    # times), but still a record of this user's lens and of Claude
    # Code's reads of it.
    "lens_note",
    "note_link",
    "lens_version",
    "lens_read",
    # L2 (plan section 7): the review's lens rounds. `rationale` is the
    # selector's own words about this user's week and notes; the ids
    # point at lens_note, lens_version and weekly_review, all purged in
    # this statement, and review_proposal.lens_round_id points here.
    # L5 adds the idle reflect's rounds: lens_round.idle_run_id points at
    # idle_run and notebook_entry.lens_round_id points here, both SET
    # NULL and both tables purged in this same statement.
    "lens_round",
    # L3 (plan section 8): the garden's runs and gaps. A gap's titles and
    # detail are about this user's lens notes, and a run's findings
    # carry lens link text; both point only at tables purged here.
    "lens_garden_run",
    "lens_gap",
    # CW1 (anchor-code-window-plan.md section 4.2): the code window and
    # its read ledger. Counts and times, and the folders the user typed
    # into Telegram -- still a record of Claude Code's reads of this
    # user's vault. Child first.
    "code_read",
    "code_window",
    # L4 (plan sections 9 and 14.5): Echo's inbox writes. Ids and times
    # only, like claude_changeset, but still a record of what Echo wrote
    # into this user's vault. The notes themselves stay in the vault:
    # they are ordinary knowledge notes the user may have kept, edited
    # or promoted, and vaultd's undo store (which could take them back)
    # is wiped by the vault_purge job's POST /v1/purge.
    "echo_changeset",
    # L6a: the garden's drafts behind «применить», with the line the
    # model wrote. The lines Echo wrote stay in the two lens notes, as
    # the inbox notes above do; vaultd's undo store goes with POST
    # /v1/purge.
    "lens_gap_draft",
    # Board sync: the card <-> task pairs (titles from both sides) and
    # the passes' outcomes per board. The boards and the planner keep
    # what the passes wrote: those are the user's own files and tasks,
    # and vaultd's undo store is wiped by POST /v1/purge as for every
    # other Echo write.
    "board_pair",
    "board_sub_pair",
    "board_sync_run",
    "vault_file",
    "vault_hold",
    "vault_status",
)

# user_state is reset in place, never dropped. persona_version is a
# hash of a file in this repo, not user data, and startup rebuilds it
# anyway (plan section 11: "Keep persona_version"). heartbeat_state
# (6a) is the same kind of operational marker -- when the heartbeat
# loop last ran, not anything about the user -- and the heartbeat loop
# keeps stamping it right through a /delete. subscription_rate_limit is
# another: the Claude subscription's limits as the CLI last reported
# them (app/llm/claude_sub.py), numbers and times about the plan, not
# the user. Wiping it would only let the next call walk into a limit
# the guard already knew about.
KEPT_TABLES = ("user_state", "persona_version", "heartbeat_state", "subscription_rate_limit")

# Columns that survive a wipe. Everything else on user_state must appear
# in reset_values() below.
PRESERVED_STATE_COLUMNS = ("id", "chat_id")


def reset_values(settings: Settings, clock: Clock) -> dict:
    """Every user_state column except the preserved two, at its default.

    Reset explicitly rather than left to the next boot: startup's
    upsert_user_state only refreshes chat_id and timezone on conflict,
    by explicit design, so nothing else would ever come back to its
    default on its own.

    `updated_at` is in here because the column has a server_default but
    no onupdate -- without it an in-place reset would leave the row
    claiming it was last touched when the bot first booted.
    """
    return {
        "persona_active": True,
        "intensity": 3,
        "timezone": settings.TZ_DEFAULT,
        "focus_on": False,
        "focus_since": None,
        "due_action": None,
        "due_set_at": None,
        "streak": 0,
        "last_checkin_at": None,
        "awaiting": None,
        "awaiting_ref": None,
        "awaiting_at": None,
        # 3a: the outbound counters (phase-3 plan section 4). A
        # /delete that left ignored_in_row at 3 would leave the bot
        # silent after a wipe that is meant to return it to factory
        # state, and a stale quiet_until would keep it muted.
        "quiet_until": None,
        "last_user_msg_at": None,
        "last_outbound_at": None,
        "ignored_in_row": 0,
        "welfare_at": None,
        # 5a: the nickname rotation resets like everything else here --
        # a wipe returns the bot to a state where no nickname has been
        # used yet, exactly as a fresh deploy would see it.
        "nickname_last": None,
        # 5e: the callback tracker resets too -- `scene` is purged along
        # with everything else, so a stale callback_scene would point at
        # a row that no longer exists, and the first persona turn after
        # a wipe should get to offer a callback again regardless.
        "callback_scene": None,
        # Phase 5: back to full attention, as on a fresh deploy.
        "attention": "present",
        "attention_until": None,
        # 8a (phase-8 plan section 4): a fresh epoch, so a file
        # re-uploaded from before this delete can never share a path
        # with a file rendered after it, and is deleted as an orphan
        # rather than imported (8b).
        "vault_epoch": new_epoch(),
        # 8e (8e plan section 5): notes are read again only after a new
        # `/vault notes on`. Without this, the next pass would rebuild
        # the index /delete just wiped from the same classified notes.
        "notes_consent": False,
        "notes_consent_until": None,
        "notes_warned_until": None,
        # R2: «Спрашивать перед записью» back to off, today's card unsent.
        "memory_confirm": False,
        "memory_card_on": None,
        "updated_at": clock.now_utc(),
    }


async def cancel_research_jobs(session: AsyncSession) -> None:
    """Cancel research work in flight (plan section 9: "/delete cancels
    queued and running jobs, then purges").

    Two writes, both scoped to research work only:

    - every non-terminal `study_job` becomes `'cancelled'`;
    - every still-`'pending'` (unclaimed) `job` row of kind `'research'`
      is deleted outright, so it can never be claimed at all.

    **Why this matters even though the TRUNCATE right after it would
    remove these same rows anyway.** By the time `delete_everything`
    returns, every row this function touched is gone regardless -- both
    `study_job` and `job` are in `PURGED_TABLES`. What this step
    actually defends against is not what `/export` or `/notes` would
    show afterwards, but a **second, concurrent** worker process (the
    scheduler module's own docstring notes two can be briefly live
    during a Railway rollout) that has already claimed a research job
    and started running it. app/db/queue.py's `claim()` commits and
    releases its row lock before the caller does anything slow, so a
    job in flight holds **no lock** the TRUNCATE below would ever wait
    on -- it can be mid-fetch or mid-distill, writing `study_clip` and
    `study_card` rows, at the exact instant this transaction wipes the
    tables it is writing to.

    app/research/jobs.py's `run_research_job` reads `study_job.status`
    exactly once, at the very top, and treats anything other than
    `'queued'` as already finished (the idempotent-rerun branch, added
    so a redelivered "already done" job is a no-op). So flipping every
    non-terminal `study_job` to `'cancelled'` here means: a job that has
    been claimed by the queue but has not yet reached that first read
    becomes a no-op the moment it does reach it, and a job that has not
    even been claimed yet -- still sitting in `job` with `status =
    'pending'` -- is deleted before anything can claim it and never
    starts. Research jobs are short (one or two provider calls plus a
    handful of fetches), so the window in which one is claimed but has
    not yet done that first read is narrow; the far more common case by
    volume is a job still waiting in the queue, which this closes
    completely.

    **What this does NOT close, honestly.** A job already past that
    first read -- already fetching or distilling when `/delete` runs --
    keeps running regardless of this UPDATE: `_run_study`'s loop never
    rechecks `study_job.status` between iterations, only the spend cap,
    and changing that is app/research/jobs.py's call, not this file's
    (it is outside this milestone's file list). Its writes can land
    *after* `RESTART IDENTITY` has reset the id sequences, which means a
    `StudyClip`/`StudyCard` insert still carrying the old `job_id` could
    attach stray rows to a **different, brand-new** `study_job` the user
    starts moments later and that happens to be issued the same,
    now-reused id. Cancelling first does not close that window -- it
    only shrinks it from "every research job in flight" down to "the
    rare one already past its first status read when the wipe lands".
    A complete fix needs the job's own loop to recheck its status, which
    is why this comment says "shrinks", not "eliminates".
    """
    await session.execute(
        sql_update(StudyJob)
        .where(StudyJob.status.in_(_STUDY_JOB_NON_TERMINAL))
        .values(status="cancelled")
    )
    await session.execute(
        sql_delete(Job)
        .where(Job.kind == _RESEARCH_JOB_KIND)
        .where(Job.status == "pending")
    )


async def delete_everything(
    session: AsyncSession, settings: Settings, clock: Clock
) -> None:
    """Wipe every content table and reset user_state, in one transaction.

    user_state is updated, never deleted and reinserted: get_state()
    raises NoResultFound on a missing row, so any window without it
    would crash every message until the next restart.

    One state_change row is written afterwards, outside the wipe. The
    reset changes six state fields, and this would otherwise be the only
    state mutation in the codebase with no audit behind it. It carries
    the fact and the time and no content whatsoever -- so an /export run
    straight after a delete shows exactly one row, which is mildly
    surprising and more honest than a log with a hole in it.
    """
    # 4d: cancel research work in flight before the wipe -- see
    # cancel_research_jobs' own docstring for what this does and does
    # not guarantee against a concurrent worker.
    await cancel_research_jobs(session)
    await session.execute(
        sql_text(f"TRUNCATE TABLE {', '.join(PURGED_TABLES)} RESTART IDENTITY")
    )
    await session.execute(
        sql_update(UserState).where(UserState.id == STATE_ID).values(**reset_values(settings, clock))
    )
    # 8b (phase-8 plan section 10): the vault's copy goes too. Queued
    # here, after the TRUNCATE emptied `job` and inside the same single
    # transaction -- a commit in between would split the wipe in two.
    # Whenever a token is set, in any mode: files from an earlier mode
    # may still be there. The epoch was reset just above.
    if settings.VAULT_API_TOKEN:
        await enqueue_job(
            session, VAULT_PURGE, {}, dedup_key=VAULT_PURGE_DEDUP_KEY, commit=False
        )
    await session.commit()

    await record_change(
        session, field="data", old_value=None, new_value="deleted", source="command"
    )
    logger.info("all user data deleted", extra={"event": "delete"})
