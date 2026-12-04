"""Idle: background work the bot does on the user's spare quiet hours
(Phase 6 plan; approved plan §5's file-by-file for milestone 6a).

Kind constants and the job kind live here so every other module in this
package (and app/worker.py, which dispatches the `idle_run` job kind)
imports them from one place, the same convention app/core/scene.py's
`SUMMARIZE_SCENE` and app/core/notebook.py's `NOTEBOOK_REFLECT` set.

Only `BACKFILL` is implemented in 6a. The other six exist as constants
because `IdleRun.kind`'s CHECK constraint and the planner's PRIORITY
tuple both need the full Phase 6 vocabulary now -- app/core/idle/
gate.py's KIND_RULES returns `kind_rule:not_implemented` for all of
them until their own milestone (6b-6e) gives them a real rule and a
handler in app/core/idle/runner.py.

L3 (anchor-lens-plan.md section 8) adds `LENS_GARDEN`, the weekly lens
garden (app/core/idle/lens_garden.py); migration b3e9f5a1c7d2 adds it to
`ck_idle_run_kind`, which still equals `KINDS`. L4 (section 9) adds
`LENS_RESEARCH`, the research a garden tap asked for
(app/core/idle/lens_research.py); migration e9a4c2f7b1d8 adds it to the
constraint. `INTEREST_SUGGEST` is the weekly batch of suggested interest
topics (app/core/idle/interest_suggest.py,
anchor-interest-suggestions-plan.md section 5a); migration a5d1c8e3f702
adds it. The same word is app/research/suggest.py's job kind for a
`/interests suggest`, in the `job.kind` namespace, not this one. R3
(anchor-recall-skills-plan.md section 5) adds `SKILL_DRAFT`, the weekly
drafting of skills (app/core/idle/skill_draft.py); migration
e5a9c3d7f1b4 adds it.
"""

from __future__ import annotations

BACKFILL = "backfill"
CONSOLIDATE = "consolidate"
REFLECT = "reflect"
PREBRIEF = "prebrief"
CRITIQUE = "critique"
LENS_GARDEN = "lens_garden"
LENS_RESEARCH = "lens_research"
INTEREST_SUGGEST = "interest_suggest"
SKILL_DRAFT = "skill_draft"
RESEARCH = "research"
CANARY = "canary"

KINDS = (
    BACKFILL,
    CONSOLIDATE,
    REFLECT,
    PREBRIEF,
    CRITIQUE,
    LENS_GARDEN,
    LENS_RESEARCH,
    INTEREST_SUGGEST,
    SKILL_DRAFT,
    RESEARCH,
    CANARY,
)

# The job kind app/db/jobs.py's `job.kind` carries and app/worker.py's
# `_run_job` dispatches on -- one job kind for every idle kind, since
# the idle_run row (not the job payload) is what says which work it is.
IDLE_RUN = "idle_run"

__all__ = [
    "BACKFILL",
    "CONSOLIDATE",
    "REFLECT",
    "PREBRIEF",
    "CRITIQUE",
    "LENS_GARDEN",
    "LENS_RESEARCH",
    "INTEREST_SUGGEST",
    "SKILL_DRAFT",
    "RESEARCH",
    "CANARY",
    "KINDS",
    "IDLE_RUN",
]
