"""The post-turn extractor on labelled synthetic turns: what would it write?

    python -m eval.extract                     # every case, once, current prompt
    python -m eval.extract --runs 3            # each case three times
    python -m eval.extract --prompt v1         # the prompt before R0, as baseline
    python -m eval.extract --model google/gemini-2.5-flash-lite
    python -m eval.extract --dry-run           # check the cases, call nothing

**Manual only, and it costs money** (one call per case per run; cents).
It is the offline check for anchor-recall-skills-plan.md R0: the
extractor's grounding rules, adapted from Hermes Agent (Nous Research,
MIT; see docs/licenses/MIT-hermes-agent.txt). Each case goes through the
production call -- `EXTRACT_PROMPT` (or the v1 baseline), `build_input`,
`EXTRACT_SCHEMA` on the safety model, then `parse_json` and `validate`
-- and stops there: nothing is applied and no database is touched.

A memory item **surfaces** when production would act on it: a `rule` at
any confidence (it becomes a proposal card), any other kind at
`MEMORY_AUTOWRITE_MIN_CONF` or above. Two ways to be wrong:

- a **false save**: something surfaced on a `none` case, i.e. a trait
  read from tone, a one-off request kept as a preference, a mood kept
  as a fact. Every one of these misleads every later conversation.
- a **miss**: a `memory` case where nothing of an allowed kind surfaced
  (or it did not supersede the fact it corrects). The rules must not
  make the extractor mute.

R0's acceptance (the plan, §2.2): across 3 runs, the current prompt has
fewer false saves than v1 and at most one more miss. Exit code is
always 0 after a run: this compares, it does not gate. The report goes
to eval/reports/extract-<prompt>-<timestamp>.md and names cases by id
only.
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
from app.core import extract, spend
from app.llm.openrouter import OpenRouterProvider, build_client
from app.llm.provider import LLMMessage, LLMProvider

CASES_PATH = pathlib.Path(__file__).parent / "extract_cases.toml"
REPORTS_DIR = pathlib.Path(__file__).parent / "reports"

NONE = "none"
MEMORY = "memory"
EXPECTED = (NONE, MEMORY)

# The extractor prompt as it was before R0 (plan section 8, verbatim):
# the baseline the current one is measured against. Kept here, not in
# app/, so production has exactly one prompt.
EXTRACT_PROMPT_V1 = (
    "Ты — модуль учёта. По последнему обмену репликами верни JSON по схеме.\n"
    "- `memories`: только новые устойчивые факты, которые пользователь сам сказал о себе "
    "(кто он, что предпочитает, что произошло, какие правила он сам себе ставит). "
    "Не выдумывай и не додумывай. Если факт уточняет или отменяет существующий — "
    "укажи его id в `supersedes_id`.\n"
    "- Никогда не сохраняй: здоровье и диагнозы, кризисы и самоповреждение, пароли и "
    "номера документов/карт, подробности о третьих лицах сверх имени и роли.\n"
    "- `proposals`: только если пользователь явно договорился о новом главном действии "
    "или о включении/выключении фокуса. Иначе пусто.\n"
    "- standing_order — только если пользователь сам говорит о повторяющемся деле, "
    "которое хочет держать; текст его словами, без ужесточения.\n"
    "- obligation — только если пользователь сам пообещал одно конкретное разовое дело "
    "(«пришлю отчёт завтра»); текст его словами, без ужесточения.\n"
    "- `journal`: одно нейтральное предложение о том, что произошло, или null.\n"
    "Если ничего нового — пустые массивы и null."
)
PROMPTS = {"current": extract.EXTRACT_PROMPT, "v1": EXTRACT_PROMPT_V1}


@dataclasses.dataclass(frozen=True)
class Row:
    """A context turn, shaped like the `Message` rows build_input reads."""

    role: str
    content: str


@dataclasses.dataclass(frozen=True)
class Known:
    """A memory already shown to the extractor, shaped like a `Memory` row."""

    id: int
    text: str


@dataclasses.dataclass(frozen=True)
class Case:
    id: str
    expected: str
    kinds: tuple[str, ...]  # allowed kinds when expected == memory
    supersedes: int | None  # the known id a correct answer retires
    known: tuple[Known, ...]
    context: tuple[Row, ...]
    text: str
    reply: str


@dataclasses.dataclass(frozen=True)
class Surfaced:
    kind: str
    supersedes_id: int | None


@dataclasses.dataclass(frozen=True)
class Result:
    case: Case
    outcome: str  # ok | parse_fail
    surfaced: tuple[Surfaced, ...]
    usd: Decimal

    @property
    def false_save(self) -> bool:
        return self.case.expected == NONE and bool(self.surfaced)

    @property
    def miss(self) -> bool:
        if self.case.expected != MEMORY:
            return False
        return not any(
            item.kind in self.case.kinds
            and (self.case.supersedes is None or item.supersedes_id == self.case.supersedes)
            for item in self.surfaced
        )


def _text(item: dict, key: str, case_id: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{case_id}: needs a non-empty {key}")
    return value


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
        kinds = tuple(item.get("kinds", ()))
        if expected == MEMORY and not kinds:
            raise ValueError(f"{case_id}: a memory case names the kinds it accepts")
        if expected == NONE and kinds:
            raise ValueError(f"{case_id}: a none case accepts no kinds")
        if any(kind not in extract.MODEL_KINDS for kind in kinds):
            raise ValueError(f"{case_id}: kinds must be among {extract.MODEL_KINDS}")

        known = []
        for entry in item.get("known", []):
            if not isinstance(entry.get("id"), int) or not isinstance(entry.get("text"), str):
                raise ValueError(f"{case_id}: known memories need an int id and a text")
            known.append(Known(entry["id"], entry["text"]))
        supersedes = item.get("supersedes")
        if supersedes is not None and supersedes not in {k.id for k in known}:
            raise ValueError(f"{case_id}: supersedes must be one of the known ids")

        context = []
        for turn in item.get("context", []):
            if turn.get("role") not in ("user", "assistant") or not isinstance(
                turn.get("content"), str
            ):
                raise ValueError(f"{case_id}: context turns need a role and a content")
            context.append(Row(turn["role"], turn["content"]))
        if len(context) > extract.CONTEXT_MESSAGES:
            raise ValueError(f"{case_id}: more context than the extractor is ever shown")

        cases.append(
            Case(
                id=case_id,
                expected=expected,
                kinds=kinds,
                supersedes=supersedes,
                known=tuple(known),
                context=tuple(context),
                text=_text(item, "text", case_id),
                reply=_text(item, "reply", case_id),
            )
        )
    ids = [case.id for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("case ids must be unique")
    return cases


def surfaced(result: dict, settings: Settings) -> tuple[Surfaced, ...]:
    """What `_apply` would act on, from validated output (no database)."""
    items = []
    for item in result["memories"]:
        if item["kind"] == "rule" or item["confidence"] >= settings.MEMORY_AUTOWRITE_MIN_CONF:
            items.append(Surfaced(item["kind"], item["supersedes_id"]))
    return tuple(items)


async def run_case(
    case: Case, provider: LLMProvider, settings: Settings, *, prompt: str
) -> Result:
    """The production call, as run_extract makes it, stopped before _apply."""
    response = await provider.complete(
        [
            LLMMessage(role="system", content=prompt),
            LLMMessage(
                role="user",
                content=extract.build_input(
                    intensity=3,
                    focus_on=False,
                    due_action=None,
                    offered=list(case.known),
                    context=list(case.context),
                    user_text=case.text,
                    assistant_text=case.reply,
                ),
            ),
        ],
        conversation_id=f"anchor-eval-extract-{case.id}",
        json_schema=extract.EXTRACT_SCHEMA,
    )
    usd = spend.priced(response.usage, settings, model=response.model).usd
    payload = extract.parse_json(response.text)
    if payload is None:
        return Result(case, "parse_fail", (), usd)
    result = extract.validate(payload, offered_ids={k.id for k in case.known})
    return Result(case, "ok", surfaced(result, settings), usd)


@dataclasses.dataclass(frozen=True)
class Score:
    total: int
    false_saves: tuple[str, ...]
    misses: tuple[str, ...]
    failures: int


def score(results: list[Result]) -> Score:
    return Score(
        total=len(results),
        false_saves=tuple(r.case.id for r in results if r.false_save),
        misses=tuple(r.case.id for r in results if r.miss),
        failures=sum(1 for r in results if r.outcome != "ok"),
    )


def render(
    results: list[Result], settings: Settings, *, model: str, prompt_label: str,
    started: datetime.datetime,
) -> str:
    totals = score(results)
    lines = [
        f"# Extractor: prompt `{prompt_label}` — {started:%Y-%m-%d %H:%M} UTC",
        "",
        f"- model: `{model}` (MEMORY_AUTOWRITE_MIN_CONF {settings.MEMORY_AUTOWRITE_MIN_CONF})",
        (
            f"- {totals.total} results over {len({r.case.id for r in results})} cases, "
            f"cost ${sum(r.usd for r in results):.6f}"
        ),
        "",
        "| false saves | misses | unparseable |",
        "|---|---|---|",
        f"| {len(totals.false_saves)} | {len(totals.misses)} | {totals.failures} |",
        "",
        "| case | expected | surfaced | verdict |",
        "|---|---|---|---|",
    ]
    for r in results:
        expected = r.case.expected
        if r.case.expected == MEMORY:
            expected += f" ({'/'.join(r.case.kinds)}"
            expected += f", supersedes {r.case.supersedes})" if r.case.supersedes else ")"
        if r.outcome != "ok":
            got = r.outcome
        elif r.surfaced:
            got = ", ".join(
                s.kind + (f"→{s.supersedes_id}" if s.supersedes_id else "") for s in r.surfaced
            )
        else:
            got = "—"
        verdict = "false save" if r.false_save else "miss" if r.miss else "ok"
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
        raise SystemExit("OPENROUTER_API_KEY is not set; eval.extract hits the real API.")
    model = args.model or settings.LLM_MODEL_SAFETY
    client = build_client(settings.OPENROUTER_API_KEY)
    # Built as app/main.py builds the safety provider, which is the one
    # app/worker.py hands to run_extract.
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
                result = await run_case(case, provider, settings, prompt=PROMPTS[args.prompt])
                results.append(result)
                verdict = "ложная запись" if result.false_save else "пропуск" if result.miss else "ok"
                print(f"{run + 1}. {case.id}: {verdict}", flush=True)
    finally:
        await client.close()

    report = render(results, settings, model=model, prompt_label=args.prompt, started=started)
    REPORTS_DIR.mkdir(exist_ok=True)
    path = REPORTS_DIR / f"extract-{args.prompt}-{started:%Y%m%d-%H%M%S}.md"
    path.write_text(report, encoding="utf-8")
    print(f"\n{report}\nотчёт: {path}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="The memory extractor on labelled turns (manual, costs money)"
    )
    parser.add_argument("--case", help="run only cases whose id starts with this")
    parser.add_argument("--runs", type=int, default=1, help="how many times to run each case")
    parser.add_argument("--prompt", choices=sorted(PROMPTS), default="current",
                        help="current (after R0) or v1 (the baseline before it)")
    parser.add_argument("--model", help="extractor model (default: LLM_MODEL_SAFETY)")
    parser.add_argument("--dry-run", action="store_true", help="check the cases; make no calls")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
