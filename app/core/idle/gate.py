"""The idle gate (Phase 6 plan section 4) -- a pure function, no I/O.

Same shape as app/core/outbound_gate.py's `gate()`: a snapshot of facts
in, a `(allowed, reason)` verdict out, nothing queried and nothing
touched. It runs **twice** per idle job -- once when the planner picks a
kind (app/core/idle/planner.py), and once again inside the runner right
before the first model call (app/core/idle/runner.py) -- so a user
message, a welfare trigger or a pause between those two moments is
caught before any spend happens.

Checks run in the order the plan's table gives them and **the first
failure wins**, exactly like the outbound gate: `disabled` beats
`paused` beats `welfare_cooldown` and so on down to the kind rule, which
only runs once every shared check has already passed. That ordering is
asserted in tests/test_idle_gate.py, not just documented here.

Row 6 (`busy`) takes `self_run_id`: the in-job re-check must not see its
*own* queued-then-running row as another job already in flight, which
is what would happen if `active_run_ids` included it unconditionally.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import re
from typing import Callable, Mapping, NamedTuple

from app.core import packets
from app.core.clock import within_window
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
from app.vault.kinds import SYNC_MODES

# Reason codes, in table order (plan section 4).
DISABLED = "disabled"
PAUSED = "paused"
WELFARE_COOLDOWN = "welfare_cooldown"
USER_ACTIVE = "user_active"
WINDOW = "window"
BUSY = "busy"
MAX_JOBS = "max_jobs"
IDLE_CAP = "idle_cap"
RESERVE = "reserve"
# The Claude subscription (app/llm/claude_sub.py) is at its limit, and
# this kind's model role runs on it: not now, and never on another model.
SUB_BUSY = "sub_busy"
OK = "ok"

# Kind-specific failures are namespaced `kind_rule:<detail>`, mirroring
# app/core/outbound_gate.py's KIND_RULE_PREFIX convention.
KIND_RULE_PREFIX = "kind_rule:"
NOT_IMPLEMENTED = KIND_RULE_PREFIX + "not_implemented"
NOTHING_TO_BACKFILL = KIND_RULE_PREFIX + "nothing_to_backfill"
DAILY_LIMIT = KIND_RULE_PREFIX + "daily_limit"
# 6b.
NOT_ENOUGH_CLUSTERS = KIND_RULE_PREFIX + "not_enough_clusters"
NO_NEW_SUMMARY = KIND_RULE_PREFIX + "no_new_summary"
# 6c.
MORNING_DISABLED = KIND_RULE_PREFIX + "morning_disabled"
NOTE_EXISTS = KIND_RULE_PREFIX + "note_exists"
NOT_EVENING = KIND_RULE_PREFIX + "not_evening"
NO_INDEPENDENT_JUDGE = KIND_RULE_PREFIX + "no_independent_judge"
NO_NEW_REPLIES = KIND_RULE_PREFIX + "no_new_replies"
NOT_CANARY_DOW = KIND_RULE_PREFIX + "not_canary_dow"
# 6d.
RESEARCH_DISABLED = KIND_RULE_PREFIX + "research_disabled"
NO_TOPICS = KIND_RULE_PREFIX + "no_topics"
QUOTA_USED = KIND_RULE_PREFIX + "quota_used"
# L3 (anchor-lens-plan.md section 8; the L3 spec section 1), in the
# order the rule checks them.
GARDEN_OFF = KIND_RULE_PREFIX + "garden_off"
LENS_SIZE = KIND_RULE_PREFIX + "lens_size"
NOT_DUE = KIND_RULE_PREFIX + "not_due"
UNCHANGED = KIND_RULE_PREFIX + "unchanged"
# L4 (anchor-lens-plan.md section 9; the L4 spec section 2), in the order
# `_lens_research_rule` checks them.
LENS_RESEARCH_OFF = KIND_RULE_PREFIX + "lens_research_off"
EMPTY_LENS_PACKET = KIND_RULE_PREFIX + "empty_lens_packet"
NO_LENS_JOB = KIND_RULE_PREFIX + "no_lens_job"
# anchor-interest-suggestions-plan.md section 5a, in the order
# `_interest_suggest_rule` checks them (after RESEARCH_DISABLED, which
# it shares with `_research_rule`).
SUGGEST_WEEKLY_OFF = KIND_RULE_PREFIX + "suggest_weekly_off"
NOTHING_TO_SUGGEST = KIND_RULE_PREFIX + "nothing_to_suggest"
NO_SUGGEST_PACKET = KIND_RULE_PREFIX + "no_suggest_packet"
SUGGESTED_RECENTLY = KIND_RULE_PREFIX + "suggested_recently"
UNDECIDED = KIND_RULE_PREFIX + "undecided"
# R3 (anchor-recall-skills-plan.md section 5.2), in the order
# `_skill_draft_rule` checks them; it shares NOT_DUE and UNDECIDED.
SKILLS_OFF = KIND_RULE_PREFIX + "skills_off"
FEW_SCENES = KIND_RULE_PREFIX + "few_scenes"

# L3: the garden needs a lens with some shape to it -- under three notes
# there is no structure to garden -- and runs at most once in 168 hours
# *and* once per local ISO week (the week is `lens_garden_run`'s UNIQUE
# key; the hours cover a DST week, whose local week is 167 or 169 h).
GARDEN_MIN_NOTES = 3
GARDEN_INTERVAL = datetime.timedelta(hours=168)

# Section 5a: the weekly batch waits 6 days after any batch, manual or
# weekly -- not 7, so a batch made on a Sunday evening does not slide to
# Monday the next week -- and makes no new batch while the latest one's
# suggestions are still open and under 14 days old: unanswered
# suggestions are not met with more. (An unsent batch's suggestions
# expire after 48 hours, app/research/suggest.py's `UNSENT_TTL`, so a
# batch the user never saw does not hold the next one for long.)
SUGGEST_INTERVAL = datetime.timedelta(days=6)
UNDECIDED_FOR = datetime.timedelta(days=14)

# R3: skills are drafted at most once in seven days, from at least three
# conversations that closed with a summary since the last done run
# (app/core/idle/skill_draft.py's MIN_SCENES; a test pins the two equal).
SKILL_INTERVAL = datetime.timedelta(days=7)
SKILL_MIN_SCENES = 3

# 6c: prebrief may only write tonight's note after this local hour (plan
# section 6.4's "after 19:00 local") -- a fixed hour, unlike IDLE_WINDOW
# (row 5), which is a configurable, general idle-hours setting. This is
# specific to the prebrief kind alone, so it lives in the kind rule, not
# the shared window check.
PREBRIEF_AFTER_HOUR = 19

# Per-kind daily limits, plan section 6. Checked at row 10 before the
# kind's own rule, against runs that finished today (done, failed or
# undone -- a skip never ran, and an active run is already `busy`).
KIND_DAILY_MAX: dict[str, int] = {
    BACKFILL: 3,
    CONSOLIDATE: 1,
    REFLECT: 1,
    PREBRIEF: 1,
    CRITIQUE: 1,
    LENS_GARDEN: 1,
    LENS_RESEARCH: 1,
    INTEREST_SUGGEST: 1,
    SKILL_DRAFT: 1,
    RESEARCH: 1,
    CANARY: 1,
}

# The model role each kind that may run on the Claude subscription calls
# (app/llm/claude_sub.py's ALLOWED_ROLES). A kind whose role resolves to
# a `claude-sub/` model is held by SUB_BUSY while the subscription is.
# The other kinds run on roles the subscription never serves (safety,
# cheap, persona, judge), so a busy subscription never holds them.
KIND_ROLES: dict[str, str] = {
    REFLECT: "deep",
    RESEARCH: "research",
    LENS_GARDEN: "garden",
    LENS_RESEARCH: "research",
    INTEREST_SUGGEST: "suggest",
    SKILL_DRAFT: "deep",
}

# The welfare cooldown is a fixed 24h in the plan's table (row 3),
# unlike WELFARE_COOLDOWN_H which gates the *outbound* silence/tick
# kinds and is a setting. Idle's own cooldown is not configurable.
WELFARE_COOLDOWN_HOURS = 24


class GateResult(NamedTuple):
    """(allowed, reason). A NamedTuple so it unpacks as the plan's tuple."""

    allowed: bool
    reason: str


_WINDOW_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


def parse_window(raw: str) -> tuple[datetime.time, datetime.time]:
    """`"HH:MM-HH:MM"` -> `(start, end)`. Raises ValueError on anything else.

    app/config.py's own `IDLE_WINDOW` validator checks the same shape at
    boot (fail loudly early); this is the business-logic side the gate
    actually calls, the same "settings shape checked at boot, parsed
    again here" split TICK_HOURS uses between app/config.py and its
    callers.
    """
    match = _WINDOW_RE.match(raw)
    if not match:
        raise ValueError(f"IDLE_WINDOW must be HH:MM-HH:MM, got {raw!r}")
    start_h, start_m, end_h, end_m = (int(part) for part in match.groups())
    return datetime.time(start_h, start_m), datetime.time(end_h, end_m)


@dataclasses.dataclass(frozen=True)
class IdleConfig:
    """The settings the gate reads, as Decimal/time values ready to compare."""

    enabled: bool
    after_h: int
    usd_cap: decimal.Decimal
    reserve_usd: decimal.Decimal
    job_usd_cap: decimal.Decimal
    max_jobs_per_day: int
    window_start: datetime.time
    window_end: datetime.time
    undo_days: int
    # 6c: the morning intent, precisely, is `settings.OUTBOUND_ENABLED`
    # -- the same global switch app/core/outbound_gate.py's own gate
    # checks first (row 1 of its own table) before it ever gets to
    # deciding a *particular* kind. There is no morning-only flag; the
    # morning send is part of the routine itself (outbound_gate.py's
    # own comment on MORNING: "No extra rule"), so "morning intent
    # disabled" reduces to the one switch that turns every proactive
    # send off.
    morning_enabled: bool = True
    # 6c: true iff the judge model is set and differs from the persona's
    # -- the *effective* ones since runtime model choice
    # (app/llm/models.py's `independent_judge`) -- the same independence check app/core/amendments.py's run_trial
    # makes before its own throwaway trial, reused here so critique and
    # canary can never grade (or bless) a model against itself.
    independent_judge: bool = True
    canary_dow: int = 3
    # 6d: `settings.RESEARCH_ENABLED` -- the same global switch
    # app/research/jobs.enqueue_study checks first, reused here so idle
    # research can never run while `/study` itself is turned off.
    research_enabled: bool = False
    # L3: every switch the garden needs, folded into one --
    # `LENS_GARDEN_ENABLED`, `LENS_ENABLED`, `VAULT_KNOWLEDGE_ENABLED` and a
    # `VAULT_MODE` that runs the sync pass (app/vault/kinds.SYNC_MODES):
    # the run's message and report ride that pass (the L3 spec section 1).
    garden_enabled: bool = False
    # L3: `LENS_CATALOG_MAX_NOTES`. Over it the lens is not gardened, as
    # the review does not use it (app/vault/lens.py's `lens_active`).
    lens_max_notes: int = 300
    # L4: the switches lens research needs besides `IDLE_ENABLED` (row 1)
    # -- `RESEARCH_ENABLED`, `LENS_ENABLED` and `LENS_GARDEN_ENABLED`, the
    # same set app/research/jobs.py's `lens_research_enabled` checks at
    # the tap (a test pins the two equal) -- and whether `PACKET_LENS`
    # has a domain to search.
    lens_research_enabled: bool = False
    lens_packet: bool = False
    # Section 5a: `INTEREST_SUGGEST_WEEKLY` (the weekly batch also needs
    # `research_enabled` above and `enabled`, row 1), and whether any
    # packet has sites -- app/research/suggest.py's `offered_packets`,
    # which this pure module may not import; a test pins the two equal.
    suggest_weekly: bool = False
    suggest_packets: bool = False
    # R3: `SKILLS_ENABLED` (drafting also needs `enabled`, row 1).
    skills_enabled: bool = False
    # The kinds (KIND_ROLES) whose role runs on the Claude subscription
    # now -- the effective models, as for `independent_judge`.
    sub_kinds: frozenset[str] = frozenset()


def config_from_settings(settings) -> IdleConfig:
    """Build an `IdleConfig` from `app.config.Settings`.

    `independent_judge` is the one field read from beyond Settings: the
    effective judge and persona models, which ⚙️ Настройки › 🧠 Модели
    can switch at run time (app/llm/models.py). A dict read, no I/O --
    and imported here rather than at the top so the gate module itself
    stays as light as its "pure function" contract.
    """
    from app.llm import models as llm_models
    from app.llm.claude_sub import is_claude_sub

    start, end = parse_window(settings.IDLE_WINDOW)
    return IdleConfig(
        enabled=settings.IDLE_ENABLED,
        after_h=settings.IDLE_AFTER_H,
        usd_cap=decimal.Decimal(str(settings.IDLE_USD_CAP)),
        reserve_usd=decimal.Decimal(str(settings.IDLE_RESERVE_USD)),
        job_usd_cap=decimal.Decimal(str(settings.IDLE_JOB_USD_CAP)),
        max_jobs_per_day=settings.IDLE_MAX_JOBS_PER_DAY,
        window_start=start,
        window_end=end,
        undo_days=settings.IDLE_UNDO_DAYS,
        morning_enabled=settings.OUTBOUND_ENABLED,
        independent_judge=llm_models.independent_judge(settings),
        canary_dow=settings.CANARY_DOW,
        research_enabled=settings.RESEARCH_ENABLED,
        garden_enabled=(
            settings.LENS_GARDEN_ENABLED
            and settings.LENS_ENABLED
            and settings.VAULT_KNOWLEDGE_ENABLED
            and settings.VAULT_MODE in SYNC_MODES
        ),
        lens_max_notes=settings.LENS_CATALOG_MAX_NOTES,
        lens_research_enabled=(
            settings.RESEARCH_ENABLED and settings.LENS_ENABLED and settings.LENS_GARDEN_ENABLED
        ),
        lens_packet=bool(settings.PACKET_LENS),
        suggest_weekly=settings.INTEREST_SUGGEST_WEEKLY,
        # The packets as the owner has them (app/core/packets.py): env
        # plus approved sites, from this process's snapshot, which the
        # heartbeat re-reads every minute.
        suggest_packets=any(packets.current(settings).values()),
        skills_enabled=settings.SKILLS_ENABLED,
        sub_kinds=frozenset(
            kind
            for kind, role in KIND_ROLES.items()
            if is_claude_sub(llm_models.effective_model(settings, role))
        ),
    )


@dataclasses.dataclass(frozen=True)
class IdleFacts:
    """Everything the gate needs beyond `now` and `config` -- a snapshot,
    never a live query. app/core/idle/facts.py builds one of these from
    the database; tests build one by hand.

    `local_now` is the current instant rendered in the user's own zone
    (app/core/clock.to_local), because row 5's window check is a
    statement about the user's clock face, exactly like
    app/core/clock.within_window's own docstring for quiet hours.
    """

    persona_active: bool
    local_now: datetime.datetime
    welfare_at: datetime.datetime | None = None
    last_user_msg_at: datetime.datetime | None = None
    # ids of idle_run rows with status in ('queued', 'running') --
    # row 6's `busy` check, with `self_run_id` excluded by the caller.
    active_run_ids: frozenset[int] = dataclasses.field(default_factory=frozenset)
    jobs_today: int = 0
    idle_spend_today: decimal.Decimal = decimal.Decimal(0)
    spend_today: decimal.Decimal = decimal.Decimal(0)
    daily_usd_cap: decimal.Decimal = decimal.Decimal(0)
    # How many backfill units (pending summaries + pending reflections)
    # are waiting right now -- the only kind rule that is real in 6a.
    backfill_candidates: int = 0
    # Finished (done/failed/undone) runs per kind today, for the
    # KIND_DAILY_MAX check at row 10.
    kind_runs_today: Mapping[str, int] = dataclasses.field(default_factory=dict)
    # 6b: how many consolidate clusters exist right now (app/core/idle/
    # consolidate.find_clusters, shared with the job itself so the gate
    # and the job can never disagree).
    consolidate_clusters: int = 0
    # 6b: whether a scene summary has appeared since the last *done*
    # reflect run (app/core/idle/reflect.has_new_summary_since). A
    # skipped or failed run never advances this watermark, so a
    # transient failure cannot suppress reflect forever once new
    # material exists.
    reflect_has_new_summary: bool = False
    # 6c: whether tomorrow's local date already has a brief_note row --
    # app/core/idle/prebrief.py shares this with the gate the same way
    # find_clusters/has_new_summary_since do above, so the gate and the
    # job can never disagree.
    prebrief_note_exists_tomorrow: bool = False
    # 6c: whether a new persona reply (chat or outbound, ooc=False) has
    # appeared since the last *done* critique run -- app/core/idle/
    # critique.has_new_replies_since.
    critique_has_new_replies: bool = False
    # 6d: shared with app/core/idle/research.py's own job the same way
    # consolidate_clusters/reflect_has_new_summary are shared above, so
    # the gate and the job can never disagree about whether there is an
    # active topic to pick, or whether today's shared /study quota is
    # already spent.
    research_has_active_topic: bool = False
    research_quota_used: bool = False
    # L3: app/core/idle/lens_garden.py's `gate_facts` (app/vault/lens.py's
    # `GardenFacts`), shared with the job the way `research_has_active_
    # topic` is. Counts, times, a week and version ids -- no text. Left
    # at these defaults while the garden is switched off, when facts.py
    # does not query them at all.
    garden_notes: int = 0
    garden_last_run_at: datetime.datetime | None = None
    garden_last_iso_week: str | None = None
    garden_last_version_id: int | None = None
    garden_version_id: int | None = None
    garden_done: int = 0
    # L4: a lens research is queued (app/research/jobs.py's
    # `next_lens_job`, which the job itself takes its work from, so the
    # gate and the job can never disagree). Left False while lens
    # research is switched off, when facts.py does not query it.
    lens_job_queued: bool = False
    # Section 5a: app/core/idle/interest_suggest.py's `gate_facts`, shared
    # with the weekly body the way the garden's facts are. Whether there
    # is anything to suggest from (an active topic or an active lens:
    # app/research/suggest.py's `has_source`, which the command asks
    # too); when the newest batch that counts was made (done, or queued
    # and not yet stale -- a failed one never ran to the user, so it does
    # not push the week back); and when the newest done batch was made,
    # if it still has open suggestions. Times only, no text. Left at
    # these defaults while the weekly batch is switched off, when facts.py
    # does not query them at all.
    suggest_has_source: bool = False
    suggest_last_batch_at: datetime.datetime | None = None
    suggest_open_batch_at: datetime.datetime | None = None
    # R3: app/core/idle/skill_draft.py's `gate_facts`, shared with the
    # job: when the last done run finished, how many welfare-free scenes
    # closed with a summary since, and whether a draft still waits for
    # an answer. Left at these defaults while skills are switched off.
    skill_last_run_at: datetime.datetime | None = None
    skill_new_scenes: int = 0
    skill_undecided: bool = False
    # The Claude subscription's guard says "not now" (app/llm/
    # claude_sub.py's `busy_now`). Read only while some kind runs on it
    # (`IdleConfig.sub_kinds`); False otherwise.
    sub_busy: bool = False


def _backfill_rule(facts: IdleFacts) -> GateResult:
    if facts.backfill_candidates <= 0:
        return GateResult(False, NOTHING_TO_BACKFILL)
    return GateResult(True, OK)


def _consolidate_rule(facts: IdleFacts) -> GateResult:
    if facts.consolidate_clusters < 2:
        return GateResult(False, NOT_ENOUGH_CLUSTERS)
    return GateResult(True, OK)


def _reflect_rule(facts: IdleFacts) -> GateResult:
    if not facts.reflect_has_new_summary:
        return GateResult(False, NO_NEW_SUMMARY)
    return GateResult(True, OK)


def _not_implemented_rule(facts: IdleFacts, config: IdleConfig) -> GateResult:
    return GateResult(False, NOT_IMPLEMENTED)


def _prebrief_rule(facts: IdleFacts, config: IdleConfig) -> GateResult:
    if not config.morning_enabled:
        return GateResult(False, MORNING_DISABLED)
    if facts.local_now.time() < datetime.time(PREBRIEF_AFTER_HOUR, 0):
        return GateResult(False, NOT_EVENING)
    if facts.prebrief_note_exists_tomorrow:
        return GateResult(False, NOTE_EXISTS)
    return GateResult(True, OK)


def _critique_rule(facts: IdleFacts, config: IdleConfig) -> GateResult:
    if not config.independent_judge:
        return GateResult(False, NO_INDEPENDENT_JUDGE)
    if not facts.critique_has_new_replies:
        return GateResult(False, NO_NEW_REPLIES)
    return GateResult(True, OK)


def _canary_rule(facts: IdleFacts, config: IdleConfig) -> GateResult:
    if facts.local_now.isoweekday() != config.canary_dow:
        return GateResult(False, NOT_CANARY_DOW)
    if not config.independent_judge:
        return GateResult(False, NO_INDEPENDENT_JUDGE)
    return GateResult(True, OK)


def _research_rule(facts: IdleFacts, config: IdleConfig) -> GateResult:
    """Plan section 6.5: `RESEARCH_ENABLED=false`, no active topics, or
    today's shared `/study` quota already used -- checked in that order,
    disabled first since it is the one setting-level switch."""
    if not config.research_enabled:
        return GateResult(False, RESEARCH_DISABLED)
    if not facts.research_has_active_topic:
        return GateResult(False, NO_TOPICS)
    if facts.research_quota_used:
        return GateResult(False, QUOTA_USED)
    return GateResult(True, OK)


def iso_week(day: datetime.date) -> str:
    """`2026-W40`: app/vault/lens.py's `iso_week`, which this pure
    module may not import (tests/test_idle_isolation.py); a test pins
    the two equal."""
    year, week, _weekday = day.isocalendar()
    return f"{year}-W{week:02d}"


def _lens_garden_rule(facts: IdleFacts, config: IdleConfig) -> GateResult:
    """The L3 spec section 1, in order:

    1. `garden_off`: any of the four switches off (`garden_enabled`);
    2. `lens_size`: under 3 notes, or over `LENS_CATALOG_MAX_NOTES`;
    3. `not_due`: the last run was under 168 h ago or in this local ISO
       week -- a fact of its own, since `KIND_DAILY_MAX` counts today only;
    4. `unchanged`: the lens version is the last run's and no gap waits
       for a recheck (`done`). Without it a static lens would be offered
       ever more marginal gaps every week.
    """
    if not config.garden_enabled:
        return GateResult(False, GARDEN_OFF)
    if not GARDEN_MIN_NOTES <= facts.garden_notes <= config.lens_max_notes:
        return GateResult(False, LENS_SIZE)
    if facts.garden_last_run_at is not None:
        if facts.local_now - facts.garden_last_run_at < GARDEN_INTERVAL:
            return GateResult(False, NOT_DUE)
        if facts.garden_last_iso_week == iso_week(facts.local_now.date()):
            return GateResult(False, NOT_DUE)
        if facts.garden_version_id == facts.garden_last_version_id and facts.garden_done == 0:
            return GateResult(False, UNCHANGED)
    return GateResult(True, OK)


def _lens_research_rule(facts: IdleFacts, config: IdleConfig) -> GateResult:
    """The L4 spec section 2, in order:

    1. `lens_research_off`: research, the lens or its garden switched off;
    2. `empty_lens_packet`: `PACKET_LENS` has no domain;
    3. `no_lens_job`: no lens research is queued.

    No quota check: the job's own `study_job` row already counts
    against the day it was tapped (app/research/jobs.py's
    `enqueue_lens_study`), and a second check here would refuse the
    very job that spent it."""
    if not config.lens_research_enabled:
        return GateResult(False, LENS_RESEARCH_OFF)
    if not config.lens_packet:
        return GateResult(False, EMPTY_LENS_PACKET)
    if not facts.lens_job_queued:
        return GateResult(False, NO_LENS_JOB)
    return GateResult(True, OK)


def _interest_suggest_rule(facts: IdleFacts, config: IdleConfig) -> GateResult:
    """anchor-interest-suggestions-plan.md section 5a, in order:

    1. `research_disabled`: `RESEARCH_ENABLED` off -- the feature lives
       under it, as `/interests suggest` does;
    2. `suggest_weekly_off`: `INTEREST_SUGGEST_WEEKLY` off;
    3. `nothing_to_suggest`: no active topic and no active lens;
    4. `no_suggest_packet`: no packet has sites, so every suggestion
       would be dropped (app/research/suggest.py's `NO_PACKET`, which
       would otherwise fail the batch unpaid every day);
    5. `suggested_recently`: a batch of either origin in the last 6
       days -- a manual `/interests suggest` pushes the weekly one back;
    6. `undecided`: the newest done batch still has open suggestions
       and is under 14 days old.

    `KIND_DAILY_MAX` (1) binds before this, at row 10."""
    if not config.research_enabled:
        return GateResult(False, RESEARCH_DISABLED)
    if not config.suggest_weekly:
        return GateResult(False, SUGGEST_WEEKLY_OFF)
    if not facts.suggest_has_source:
        return GateResult(False, NOTHING_TO_SUGGEST)
    if not config.suggest_packets:
        return GateResult(False, NO_SUGGEST_PACKET)
    last = facts.suggest_last_batch_at
    if last is not None and facts.local_now - last < SUGGEST_INTERVAL:
        return GateResult(False, SUGGESTED_RECENTLY)
    pending = facts.suggest_open_batch_at
    if pending is not None and facts.local_now - pending < UNDECIDED_FOR:
        return GateResult(False, UNDECIDED)
    return GateResult(True, OK)


def _skill_draft_rule(facts: IdleFacts, config: IdleConfig) -> GateResult:
    """anchor-recall-skills-plan.md section 5.2, in order:

    1. `skills_off`: `SKILLS_ENABLED` off;
    2. `not_due`: the last done run finished under seven days ago --
       a fact of its own, since `KIND_DAILY_MAX` counts today only;
    3. `few_scenes`: under three welfare-free summarized conversations
       since then: no week to learn from;
    4. `undecided`: an earlier draft still waits for an answer: a card
       nobody answered is not met with another."""
    if not config.skills_enabled:
        return GateResult(False, SKILLS_OFF)
    last = facts.skill_last_run_at
    if last is not None and facts.local_now - last < SKILL_INTERVAL:
        return GateResult(False, NOT_DUE)
    if facts.skill_new_scenes < SKILL_MIN_SCENES:
        return GateResult(False, FEW_SCENES)
    if facts.skill_undecided:
        return GateResult(False, UNDECIDED)
    return GateResult(True, OK)


# One pure predicate per kind (plan §5: "KIND_RULES is a dict of pure
# per-kind predicates"), each taking (facts, config) -- most only need
# facts, but prebrief/critique/canary/research also need settings-derived
# config (morning_enabled, independent_judge, canary_dow, research_enabled).
KIND_RULES: dict[str, Callable[[IdleFacts, IdleConfig], GateResult]] = {
    BACKFILL: lambda facts, config: _backfill_rule(facts),
    CONSOLIDATE: lambda facts, config: _consolidate_rule(facts),
    REFLECT: lambda facts, config: _reflect_rule(facts),
    PREBRIEF: _prebrief_rule,
    CRITIQUE: _critique_rule,
    RESEARCH: _research_rule,
    CANARY: _canary_rule,
    LENS_GARDEN: _lens_garden_rule,
    LENS_RESEARCH: _lens_research_rule,
    INTEREST_SUGGEST: _interest_suggest_rule,
    SKILL_DRAFT: _skill_draft_rule,
}


def idle_gate(
    kind: str,
    facts: IdleFacts,
    now: datetime.datetime,
    config: IdleConfig,
    *,
    self_run_id: int | None = None,
) -> GateResult:
    """Rows 1-10 of plan section 4, in order, first failure wins; then
    SUB_BUSY, for a run that would go ahead on a busy subscription."""
    if not config.enabled:
        return GateResult(False, DISABLED)

    if not facts.persona_active:
        return GateResult(False, PAUSED)

    if facts.welfare_at is not None and now - facts.welfare_at < datetime.timedelta(
        hours=WELFARE_COOLDOWN_HOURS
    ):
        return GateResult(False, WELFARE_COOLDOWN)

    if facts.last_user_msg_at is not None and now - facts.last_user_msg_at < datetime.timedelta(
        hours=config.after_h
    ):
        return GateResult(False, USER_ACTIVE)

    if not within_window(facts.local_now.time(), config.window_start, config.window_end):
        return GateResult(False, WINDOW)

    active = set(facts.active_run_ids)
    active.discard(self_run_id)
    if active:
        return GateResult(False, BUSY)

    if facts.jobs_today >= config.max_jobs_per_day:
        return GateResult(False, MAX_JOBS)

    if facts.idle_spend_today + config.job_usd_cap > config.usd_cap:
        return GateResult(False, IDLE_CAP)

    if facts.spend_today + config.job_usd_cap > facts.daily_usd_cap - config.reserve_usd:
        return GateResult(False, RESERVE)

    if facts.kind_runs_today.get(kind, 0) >= KIND_DAILY_MAX[kind]:
        return GateResult(False, DAILY_LIMIT)

    return _held_by_subscription(kind, facts, config, KIND_RULES[kind](facts, config))


def _held_by_subscription(
    kind: str, facts: IdleFacts, config: IdleConfig, verdict: GateResult
) -> GateResult:
    """SUB_BUSY in place of an `ok`, for a kind whose role runs on the
    Claude subscription while its guard says "not now". Last, after the
    kind's own rule, so it is said only of a run that would otherwise go
    ahead: a "sub_busy" skip (app/core/idle/planner.py) then means work
    was really held, and the next tick tries it again."""
    if verdict.allowed and kind in config.sub_kinds and facts.sub_busy:
        return GateResult(False, SUB_BUSY)
    return verdict


def _manual_rows(
    facts: IdleFacts, now: datetime.datetime, config: IdleConfig, self_run_id: int | None
) -> GateResult | None:
    """The rows every run the user asked for still obeys (`manual_garden_gate`,
    `manual_lens_research_gate`): the switch and the pause, the welfare
    cooldown, `busy`, and every money row. None when all pass."""
    if not config.enabled:
        return GateResult(False, DISABLED)
    if not facts.persona_active:
        return GateResult(False, PAUSED)
    if facts.welfare_at is not None and now - facts.welfare_at < datetime.timedelta(
        hours=WELFARE_COOLDOWN_HOURS
    ):
        return GateResult(False, WELFARE_COOLDOWN)
    active = set(facts.active_run_ids)
    active.discard(self_run_id)
    if active:
        return GateResult(False, BUSY)
    if facts.jobs_today >= config.max_jobs_per_day:
        return GateResult(False, MAX_JOBS)
    if facts.idle_spend_today + config.job_usd_cap > config.usd_cap:
        return GateResult(False, IDLE_CAP)
    if facts.spend_today + config.job_usd_cap > facts.daily_usd_cap - config.reserve_usd:
        return GateResult(False, RESERVE)
    return None


def manual_garden_gate(
    facts: IdleFacts,
    now: datetime.datetime,
    config: IdleConfig,
    *,
    self_run_id: int | None = None,
) -> GateResult:
    """`/lens garden now`: the rows a garden the user asked for still obeys.

    The user asked, so the rows that exist to keep idle work out of the
    user's way are dropped: `user_active` (the command itself is a
    message), `window`, and the garden's 168-hour interval and
    `unchanged` rule. What stays: the switches and the pause, the
    welfare cooldown, `busy`, every money row (jobs per day, the idle
    cap, the reserve), the lens size, and once per local ISO week --
    `lens_garden_run.iso_week` is UNIQUE, so a second run in the same
    week could not record its gaps anyway. The garden's Telegram message
    keeps its own holds (quiet hours, pause, welfare) in app/tg/garden.py.
    """
    shared = _manual_rows(facts, now, config, self_run_id)
    if shared is not None:
        return shared
    if not config.garden_enabled:
        return GateResult(False, GARDEN_OFF)
    if not GARDEN_MIN_NOTES <= facts.garden_notes <= config.lens_max_notes:
        return GateResult(False, LENS_SIZE)
    if facts.garden_last_iso_week is not None and facts.garden_last_iso_week == iso_week(
        facts.local_now.date()
    ):
        return GateResult(False, NOT_DUE)
    return _held_by_subscription(LENS_GARDEN, facts, config, GateResult(True, OK))


def manual_lens_research_gate(
    facts: IdleFacts,
    now: datetime.datetime,
    config: IdleConfig,
    *,
    self_run_id: int | None = None,
) -> GateResult:
    """`/lens research now`: run the queued lens research without waiting
    for an idle slot. Like `manual_garden_gate`, it drops `user_active`,
    `window` and the kind's once-a-day limit (the /study quota, spent at
    the tap, already bounds the jobs) and keeps `_manual_rows`. Then the
    kind's own rule: research on, a lens packet, and a queued job."""
    shared = _manual_rows(facts, now, config, self_run_id)
    if shared is not None:
        return shared
    return _held_by_subscription(
        LENS_RESEARCH, facts, config, _lens_research_rule(facts, config)
    )


__all__ = [
    "BUSY",
    "DAILY_LIMIT",
    "DISABLED",
    "EMPTY_LENS_PACKET",
    "FEW_SCENES",
    "GARDEN_INTERVAL",
    "GARDEN_MIN_NOTES",
    "GARDEN_OFF",
    "IDLE_CAP",
    "KIND_RULE_PREFIX",
    "KIND_DAILY_MAX",
    "KIND_ROLES",
    "KIND_RULES",
    "LENS_RESEARCH_OFF",
    "LENS_SIZE",
    "MAX_JOBS",
    "manual_garden_gate",
    "manual_lens_research_gate",
    "NOT_ENOUGH_CLUSTERS",
    "NOT_IMPLEMENTED",
    "NOTHING_TO_BACKFILL",
    "NO_NEW_SUMMARY",
    "MORNING_DISABLED",
    "NOTE_EXISTS",
    "NOT_EVENING",
    "NO_INDEPENDENT_JUDGE",
    "NO_NEW_REPLIES",
    "NOT_CANARY_DOW",
    "NOT_DUE",
    "NOTHING_TO_SUGGEST",
    "NO_LENS_JOB",
    "NO_SUGGEST_PACKET",
    "PREBRIEF_AFTER_HOUR",
    "OK",
    "PAUSED",
    "RESERVE",
    "SKILLS_OFF",
    "SKILL_INTERVAL",
    "SKILL_MIN_SCENES",
    "SUB_BUSY",
    "SUGGESTED_RECENTLY",
    "SUGGEST_INTERVAL",
    "SUGGEST_WEEKLY_OFF",
    "UNCHANGED",
    "UNDECIDED",
    "UNDECIDED_FOR",
    "USER_ACTIVE",
    "WELFARE_COOLDOWN",
    "WELFARE_COOLDOWN_HOURS",
    "WINDOW",
    "GateResult",
    "IdleConfig",
    "IdleFacts",
    "config_from_settings",
    "idle_gate",
    "iso_week",
    "parse_window",
]
