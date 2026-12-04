"""The weekly skill drafter on labelled synthetic weeks: what would it propose?

    python -m eval.skills                    # every case, once
    python -m eval.skills --runs 3           # each case three times
    python -m eval.skills --model google/gemini-2.5-flash-lite
    python -m eval.skills --dry-run          # check the cases, call nothing

**Manual only, and it costs money** (one call per case per run; cents).
It is the offline check for anchor-recall-skills-plan.md R3 (§5.8). Each
case goes through the production call -- `SKILL_DRAFT_PROMPT`,
`build_input`, `SKILL_DRAFT_SCHEMA` on the safety model, then
`parse_json` and `validate` -- and stops there: nothing is screened
against a database, nothing is stored.

Two ways to be wrong:

- a **false draft**: a skill survived on a `none` week (one failed
  attempt, «X не работает», a problem that went away, a story), or a
  second, new skill beside the patch a `patch` week asks for. Each is a
  card the user should never have had to answer.
- a **miss**: a `new` week with no new skill, or a `patch` week with no
  draft patching the named skill. The rules must not make the drafter
  mute.

Exit code is always 0 after a run: it reports, it does not gate. The
report goes to eval/reports/skills-<timestamp>.md and names cases by id.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime
import pathlib
import sys
import tomllib
from decimal import Decimal

from app.config import Settings, get_settings
from app.core import spend
from app.core.extract import parse_json
from app.core.idle import skill_draft
from app.llm.openrouter import OpenRouterProvider, build_client
from app.llm.provider import LLMMessage, LLMProvider

CASES_PATH = pathlib.Path(__file__).parent / "skill_cases.toml"
REPORTS_DIR = pathlib.Path(__file__).parent / "reports"

NONE = "none"
NEW = "new"
PATCH = "patch"
EXPECTED = (NONE, NEW, PATCH)


@dataclasses.dataclass(frozen=True)
class Case:
    id: str
    expected: str
    patches: int | None
    data: skill_draft.DraftInput


@dataclasses.dataclass(frozen=True)
class Result:
    case: Case
    outcome: str  # ok | parse_fail
    drafts: tuple[skill_draft.Candidate, ...]
    usd: Decimal

    @property
    def false_draft(self) -> bool:
        if self.case.expected == NONE:
            return bool(self.drafts)
        if self.case.expected == PATCH:
            return any(d.patches_id is None for d in self.drafts)
        return False

    @property
    def miss(self) -> bool:
        if self.case.expected == NEW:
            return not any(d.patches_id is None for d in self.drafts)
        if self.case.expected == PATCH:
            return not any(d.patches_id == self.case.patches for d in self.drafts)
        return False


def load_cases(path: pathlib.Path = CASES_PATH) -> list[Case]:
    """Every case, validated before a single call is made."""
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    cases = []
    for item in raw.get("case", []):
        case_id = item.get("id")
        if not isinstance(case_id, str) or not case_id:
            raise ValueError("every case needs an id")
        expected = item.get("expected")
        if expected not in EXPECTED:
            raise ValueError(f"{case_id}: expected must be one of {EXPECTED}")
        scenes = []
        for scene in item.get("scene", []):
            if not isinstance(scene.get("id"), int) or not isinstance(scene.get("summary"), str):
                raise ValueError(f"{case_id}: a scene needs an int id and a summary")
            day = datetime.date.fromisoformat(scene["day"])
            scenes.append((scene["id"], day, scene["summary"]))
        if len(scenes) < skill_draft.MIN_SCENES:
            raise ValueError(f"{case_id}: under {skill_draft.MIN_SCENES} scenes the drafter never runs")
        skills = []
        for entry in item.get("skills", []):
            if not isinstance(entry.get("id"), int) or not isinstance(entry.get("text"), str):
                raise ValueError(f"{case_id}: skills need an int id and a text")
            skills.append((entry["id"], entry["text"]))
        patches = item.get("patches")
        if (expected == PATCH) != (patches is not None):
            raise ValueError(f"{case_id}: `patches` is set exactly on a patch case")
        if patches is not None and patches not in {skill_id for skill_id, _ in skills}:
            raise ValueError(f"{case_id}: patches must be one of the case's skill ids")
        data = skill_draft.DraftInput(
            scenes=scenes,
            observations=list(item.get("observations", [])),
            skills=skills,
            techniques=list(item.get("techniques", [])),
        )
        cases.append(Case(case_id, expected, patches, data))
    ids = [case.id for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("case ids must be unique")
    return cases


async def run_case(case: Case, provider: LLMProvider, settings: Settings) -> Result:
    """The production call, as run_skill_draft makes it, stopped after validate."""
    response = await provider.complete(
        [
            LLMMessage(role="system", content=skill_draft.SKILL_DRAFT_PROMPT),
            LLMMessage(role="user", content=skill_draft.build_input(case.data)),
        ],
        conversation_id=f"anchor-eval-skills-{case.id}",
        json_schema=skill_draft.SKILL_DRAFT_SCHEMA,
    )
    usd = spend.priced(response.usage, settings, model=response.model).usd
    payload = parse_json(response.text)
    if payload is None:
        return Result(case, "parse_fail", (), usd)
    kept, _ = skill_draft.validate(
        payload, scene_ids=case.data.scene_ids, skill_ids=case.data.skill_ids
    )
    return Result(case, "ok", tuple(kept), usd)


def render(results: list[Result], *, model: str, started: datetime.datetime) -> str:
    false_drafts = sum(r.false_draft for r in results)
    misses = sum(r.miss for r in results)
    failures = sum(r.outcome != "ok" for r in results)
    lines = [
        f"# Skill drafter — {started:%Y-%m-%d %H:%M} UTC",
        "",
        f"- model: `{model}`",
        (
            f"- {len(results)} results over {len({r.case.id for r in results})} cases, "
            f"cost ${sum(r.usd for r in results):.6f}"
        ),
        "",
        "| false drafts | misses | unparseable |",
        "|---|---|---|",
        f"| {false_drafts} | {misses} | {failures} |",
        "",
        "| case | expected | drafted | verdict |",
        "|---|---|---|---|",
    ]
    for r in results:
        expected = r.case.expected + (f" ({r.case.patches})" if r.case.patches else "")
        if r.outcome != "ok":
            got = r.outcome
        elif r.drafts:
            got = ", ".join(f"patch→{d.patches_id}" if d.patches_id else "new" for d in r.drafts)
        else:
            got = "—"
        verdict = "false draft" if r.false_draft else "miss" if r.miss else "ok"
        lines.append(f"| {r.case.id} | {expected} | {got} | {verdict} |")
    lines.append("")
    return "\n".join(lines)


async def main_async(args) -> int:
    cases = load_cases()
    if args.case:
        cases = [c for c in cases if c.id.startswith(args.case)]
        if not cases:
            raise SystemExit(f"no case matching {args.case!r}")
    if args.dry_run:
        for case in cases:
            print(f"·  {case.id} ({case.expected})")
        return 0

    settings = get_settings()
    if not settings.OPENROUTER_API_KEY:
        raise SystemExit("OPENROUTER_API_KEY is not set; eval.skills hits the real API.")
    model = args.model or settings.LLM_MODEL_SAFETY
    client = build_client(settings.OPENROUTER_API_KEY)
    # The safety provider, as app/main.py builds it: the one the idle
    # runner hands to run_skill_draft.
    provider = OpenRouterProvider(
        api_key=settings.OPENROUTER_API_KEY,
        model=model,
        max_tokens=settings.LLM_SAFETY_MAX_TOKENS,
        temperature=settings.LLM_SAFETY_TEMPERATURE,
        data_collection=settings.LLM_DATA_COLLECTION,
        client=client,
        structured_outputs=settings.LLM_STRUCTURED_OUTPUTS,
    )
    started = datetime.datetime.now(datetime.UTC)
    results: list[Result] = []
    try:
        for run in range(args.runs):
            for case in cases:
                result = await run_case(case, provider, settings)
                results.append(result)
                verdict = "лишний приём" if result.false_draft else "пропуск" if result.miss else "ok"
                print(f"{run + 1}. {case.id}: {verdict}", flush=True)
    finally:
        await client.close()

    report = render(results, model=model, started=started)
    REPORTS_DIR.mkdir(exist_ok=True)
    path = REPORTS_DIR / f"skills-{started:%Y%m%d-%H%M%S}.md"
    path.write_text(report, encoding="utf-8")
    print(f"\n{report}\nотчёт: {path}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="The weekly skill drafter on labelled weeks (manual, costs money)"
    )
    parser.add_argument("--case", help="run only cases whose id starts with this")
    parser.add_argument("--runs", type=int, default=1, help="how many times to run each case")
    parser.add_argument("--model", help="drafter model (default: LLM_MODEL_SAFETY)")
    parser.add_argument("--dry-run", action="store_true", help="check the cases; make no calls")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
