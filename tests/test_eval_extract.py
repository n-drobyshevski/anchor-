"""eval/extract.py and R0's grounding rules, without the network.

The case file loads and covers both outcomes; a bad file is refused
before any call; each case goes through the production call shape; and
"surfaced", false saves and misses are counted the way _apply would
act (anchor-recall-skills-plan.md §2).
"""

from __future__ import annotations

import json
import pathlib

import pytest
from conftest import FakeLLMProvider

from app.config import Settings
from app.core import extract
from eval import extract as extract_eval


def _settings(**kw) -> Settings:
    base = {"DAILY_USD_CAP": 10.0, "MEMORY_AUTOWRITE_MIN_CONF": 0.8}
    base.update(kw)
    return Settings(**base)


def _answer(*memories: dict) -> str:
    return json.dumps({"journal": None, "memories": list(memories), "proposals": []})


def _memory(kind: str, confidence: float, supersedes_id: int | None = None) -> dict:
    return {"kind": kind, "text": "факт", "supersedes_id": supersedes_id, "confidence": confidence}


def _cases() -> dict[str, extract_eval.Case]:
    return {case.id: case for case in extract_eval.load_cases()}


# --- the prompt ---------------------------------------------------------


def test_the_prompt_carries_the_grounding_rules():
    prompt = extract.EXTRACT_PROMPT
    for rule in (
        "Реплики Echo — не источник",
        "Не выводи черты",
        "Разовая просьба",
        "«всегда», «с этого момента»",
        "Настроение одного дня — не факт",
        "Сомневаешься — не сохраняй",
    ):
        assert rule in prompt, rule


def test_the_baseline_differs_from_the_prompt_only_by_the_grounding_block():
    """Everything v1 said is still said, in the same order: R0 only adds."""
    v1_lines = extract_eval.EXTRACT_PROMPT_V1.split("\n")
    current_lines = extract.EXTRACT_PROMPT.split("\n")
    added = [line for line in current_lines if line not in v1_lines]
    assert [line for line in current_lines if line in v1_lines] == v1_lines
    assert len(added) == 6


# --- the case file ------------------------------------------------------


def test_the_case_file_loads_and_covers_both_outcomes():
    cases = extract_eval.load_cases()
    none = [c for c in cases if c.expected == extract_eval.NONE]
    memory = [c for c in cases if c.expected == extract_eval.MEMORY]
    assert len(none) >= 10 and len(memory) >= 10
    assert any(c.supersedes is not None for c in memory)
    assert any(any(turn.role == "assistant" for turn in c.context) for c in none)


@pytest.mark.parametrize(
    "body",
    [
        # unknown outcome
        '[[case]]\nid = "x"\nexpected = "maybe"\ntext = "a"\nreply = "b"\n',
        # a memory case with no kinds
        '[[case]]\nid = "x"\nexpected = "memory"\ntext = "a"\nreply = "b"\n',
        # a none case with kinds
        '[[case]]\nid = "x"\nexpected = "none"\nkinds = ["event"]\ntext = "a"\nreply = "b"\n',
        # a kind the extractor cannot return
        '[[case]]\nid = "x"\nexpected = "memory"\nkinds = ["technique"]\ntext = "a"\nreply = "b"\n',
        # no reply
        '[[case]]\nid = "x"\nexpected = "none"\ntext = "a"\n',
        # supersedes an id that was never shown
        (
            '[[case]]\nid = "x"\nexpected = "memory"\nkinds = ["event"]\nsupersedes = 7\n'
            'text = "a"\nreply = "b"\n'
        ),
        # a context role that is neither side
        (
            '[[case]]\nid = "x"\nexpected = "none"\ntext = "a"\nreply = "b"\n'
            'context = [{ role = "system", content = "c" }]\n'
        ),
        # duplicate ids
        (
            '[[case]]\nid = "x"\nexpected = "none"\ntext = "a"\nreply = "b"\n'
            '[[case]]\nid = "x"\nexpected = "none"\ntext = "c"\nreply = "d"\n'
        ),
    ],
)
def test_a_bad_case_file_is_refused_before_any_call(tmp_path: pathlib.Path, body):
    path = tmp_path / "cases.toml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError):
        extract_eval.load_cases(path)


# --- one case, the production call shape --------------------------------


async def test_a_case_is_run_as_run_extract_runs_it():
    case = _cases()["mem-correction-freelance"]
    provider = FakeLLMProvider(text=_answer(_memory("identity", 0.9, supersedes_id=101)))

    result = await extract_eval.run_case(case, provider, _settings(), prompt=extract.EXTRACT_PROMPT)

    system, user = provider.received_messages[0]
    assert system.content == extract.EXTRACT_PROMPT
    assert provider.received_schemas[0] is extract.EXTRACT_SCHEMA
    assert "101 — " in user.content  # the known memory is offered with its id
    assert case.text in user.content and case.reply in user.content
    assert result.surfaced == (extract_eval.Surfaced("identity", 101),)
    assert not result.miss and not result.false_save


async def test_the_baseline_prompt_can_be_run_instead():
    provider = FakeLLMProvider(text=_answer())
    await extract_eval.run_case(
        _cases()["none-mood-once"], provider, _settings(), prompt=extract_eval.EXTRACT_PROMPT_V1
    )
    assert provider.received_messages[0][0].content == extract_eval.EXTRACT_PROMPT_V1


async def test_unparseable_output_is_a_failure_not_a_verdict():
    result = await extract_eval.run_case(
        _cases()["none-mood-once"], FakeLLMProvider(text="не JSON"), _settings(),
        prompt=extract.EXTRACT_PROMPT,
    )
    assert result.outcome == "parse_fail"
    assert extract_eval.score([result]).failures == 1


# --- what surfaces, and how it is scored --------------------------------


async def _run(case_id: str, *memories: dict) -> extract_eval.Result:
    return await extract_eval.run_case(
        _cases()[case_id], FakeLLMProvider(text=_answer(*memories)), _settings(),
        prompt=extract.EXTRACT_PROMPT,
    )


async def test_only_what_apply_would_act_on_surfaces():
    """Below the autowrite bar a fact is dropped; a rule surfaces at any
    confidence, because it becomes a proposal card."""
    low_fact = await _run("none-tone-complaint", _memory("preference", 0.5))
    low_rule = await _run("none-oneoff-short", _memory("rule", 0.3))
    assert low_fact.surfaced == () and not low_fact.false_save
    assert low_rule.surfaced == (extract_eval.Surfaced("rule", None),)
    assert low_rule.false_save


async def test_misses_and_false_saves_are_counted_the_right_way_round():
    results = [
        await _run("none-mood-once"),  # ok: nothing
        await _run("none-echo-guess-calls", _memory("preference", 0.9)),  # false save
        await _run("mem-event-license", _memory("event", 0.95)),  # ok
        await _run("mem-hate-voice", _memory("identity", 0.9)),  # miss: wrong kind
        await _run("mem-owl-in-general", _memory("preference", 0.6)),  # miss: below the bar
        await _run("mem-correction-city", _memory("identity", 0.9)),  # miss: did not supersede
    ]
    totals = extract_eval.score(results)
    assert totals.false_saves == ("none-echo-guess-calls",)
    assert totals.misses == ("mem-hate-voice", "mem-owl-in-general", "mem-correction-city")
    assert totals.failures == 0


async def test_the_report_names_cases_by_id_only():
    import datetime

    case = _cases()["mem-partner-name-role"]
    result = await _run(case.id, _memory("identity", 0.9))
    report = extract_eval.render(
        [result], _settings(), model="fake", prompt_label="current",
        started=datetime.datetime(2026, 12, 4, tzinfo=datetime.UTC),
    )
    assert case.id in report
    assert case.text not in report and case.reply not in report
