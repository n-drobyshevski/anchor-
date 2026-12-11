"""The `deep` role on the Claude subscription route: the heavy work that
reads a week at a time, and what it does when the subscription is busy.

- The role: its own env setting and menu entry, following the safety
  model by default; the subscription may serve it.
- `build_deep_provider`: the safety provider's settings, DEEP_MODEL's
  model, and a `claude-sub/` model goes to the subscription backend.
- The idle runner hands the deep provider to reflect (whose lens round
  takes the same one) and to skill drafting, and a busy subscription
  in the middle of a reflect is a skipped:sub_busy run.
- The idle gate holds a deep kind on a busy subscription only when it
  would otherwise run; the planner records that as skipped:sub_busy
  under the kind, once per busy spell, goes on to the kinds below it,
  and /digest shows it.
- The scheduled weekly review waits for the subscription while its
  evening is still open, and is skipped `sub_busy` past it, or with the
  code of a lasting refusal; /review says until when.

The CLI is never started: a fake backend stands in for it.
"""

from __future__ import annotations

import datetime
import decimal
from types import SimpleNamespace

import pytest
from aiogram import Bot
from conftest import FakeLLMProvider, FakeSession
from sqlalchemy import select

from app.config import Settings, check_runtime_settings
from app.core.clock import FrozenClock, combine_local
from app.core.idle import (
    BACKFILL,
    CRITIQUE,
    LENS_GARDEN,
    REFLECT,
    RESEARCH,
    SKILL_DRAFT,
    runner,
)
from app.core.idle import digest as digest_module
from app.core.idle import gate as gate_module
from app.core.idle import planner as planner_module
from app.core.outbound_gate import WEEKLY_REVIEW
from app.core.outbound_send import run_send_outbound
from app.core.scene import Deferred
from app.db.models import IdleRun, Job, Outbound, UserState, WeeklyReview
from app.llm import catalog, claude_sub
from app.llm import models as llm_models
from app.llm.openrouter import OpenRouterProvider
from app.llm.provider import (
    LLMError,
    LLMMessage,
    LLMResponse,
    LLMUsage,
    SubscriptionBusy,
)
from app.tg import menu
from app.tg import research as research_ui
from app.tg import review as review_ui

SONNET = "claude-sub/claude-sonnet-5-5"
SAFETY = "vendor/safety"
PARIS = "Europe/Paris"
_BASE = dict(
    _env_file=None, MODE="polling", TELEGRAM_BOT_TOKEN="1:x", ALLOWED_CHAT_ID=1,
    DATABASE_URL="postgresql+asyncpg://x/y", OPENROUTER_API_KEY="k",
    LLM_MODEL_SAFETY=SAFETY,
)

# A REVIEW_SCHEMA-shaped reply (tests/test_outbound_send.py's own).
REVIEW_JSON = (
    '{"wins": ["сдал отчёт"], "misses": [], "patterns": [], "intentions": [], "proposals": []}'
)


def _settings(**overrides) -> Settings:
    return Settings(**{**_BASE, **overrides})


@pytest.fixture(autouse=True)
def _nothing_installed():
    yield
    claude_sub.install(None)
    llm_models.install(None)


class _NoOpenRouter:
    """An OpenRouter client that must never be used."""

    def __getattr__(self, name):
        raise AssertionError("a claude-sub call reached OpenRouter")


class _Backend:
    """The subscription backend, scripted: a reply, or an exception."""

    def __init__(self, text: str = "ok", raises: Exception | None = None) -> None:
        self.text = text
        self.raises = raises
        self.calls: list[str] = []

    async def complete(self, model_id, messages, *, max_tokens, json_schema=None, web_search=None):
        self.calls.append(model_id)
        if self.raises is not None:
            raise self.raises
        usage = LLMUsage(10, 0, 10, decimal.Decimal(0), "subscription")
        return LLMResponse(text=self.text, usage=usage, model=model_id)

    async def close(self) -> None:
        pass


def _safety_provider() -> OpenRouterProvider:
    """The safety provider as app/main.py builds it, pinned to SAFETY and
    with a client that fails the test if anything reaches OpenRouter."""
    return OpenRouterProvider(
        api_key="k", model=SAFETY, max_tokens=400, temperature=0.0,
        data_collection="deny", client=_NoOpenRouter(),
    )


# --- the role ----------------------------------------------------------------------------


def test_deep_is_a_role_that_follows_the_safety_model():
    assert "deep" in llm_models.ROLES
    assert llm_models.ROLE_SETTINGS["deep"] == "DEEP_MODEL"
    assert "deep" in llm_models.SAFETY_FOLLOWERS
    assert llm_models.env_model(_settings(), "deep") == SAFETY
    assert llm_models.env_model(_settings(DEEP_MODEL=SONNET), "deep") == SONNET
    assert catalog.ROLE_NEEDS["deep"] == "json"
    assert "deep" in claude_sub.ALLOWED_ROLES
    assert menu.MODEL_ROLE_LABELS["deep"] == "Глубокие"
    assert menu.MODEL_TITLES["deep"].startswith("🌀")
    assert _settings().DEEP_MODEL == ""


def test_the_boot_check_takes_a_deep_model_on_the_subscription_only_when_connected():
    check_runtime_settings(
        _settings(CLAUDE_SUB_ENABLED=True, CLAUDE_CODE_OAUTH_TOKEN="t", DEEP_MODEL=SONNET)
    )
    with pytest.raises(SystemExit, match="CLAUDE_SUB_ENABLED"):
        check_runtime_settings(_settings(DEEP_MODEL=SONNET))
    with pytest.raises(SystemExit, match="served by the subscription route"):
        check_runtime_settings(_settings(
            CLAUDE_SUB_ENABLED=True, CLAUDE_CODE_OAUTH_TOKEN="t", DEEP_MODEL="claude-sub/claude-x",
        ))


# --- the provider ------------------------------------------------------------------------


async def test_the_deep_provider_sends_a_subscription_model_to_the_backend():
    backend = _Backend()
    claude_sub.install(backend)
    deep = llm_models.build_deep_provider(_settings(DEEP_MODEL=SONNET), _safety_provider())
    response = await deep.complete([LLMMessage("user", "u")], conversation_id="c")
    assert backend.calls == [SONNET]
    assert response.usage.billing == "subscription"


def test_the_deep_provider_keeps_the_safety_model_until_one_is_named():
    safety = _safety_provider()
    deep = llm_models.build_deep_provider(_settings(), safety)
    assert deep is not safety
    assert deep._model == SAFETY
    assert deep._max_tokens == safety._max_tokens
    # A provider with no role to change (a test fake) is used as it is.
    fake = FakeLLMProvider()
    assert llm_models.build_deep_provider(_settings(DEEP_MODEL=SONNET), fake) is fake


# --- the idle runner ---------------------------------------------------------------------


def _noon() -> FrozenClock:
    return FrozenClock(datetime.datetime(2026, 12, 11, 11, 0, tzinfo=datetime.UTC))


async def _queued_run(sessionmaker, kind: str) -> int:
    async with sessionmaker() as session:
        if await session.get(UserState, 1) is None:
            session.add(UserState(id=1, chat_id=1, timezone=PARIS))
        run = IdleRun(kind=kind, status="queued", local_date=datetime.date(2026, 12, 11))
        session.add(run)
        await session.commit()
        return run.id


def _let_it_run(monkeypatch) -> None:
    monkeypatch.setattr(
        runner, "idle_gate", lambda *a, **k: gate_module.GateResult(True, gate_module.OK)
    )

    async def not_preempted(*args, **kwargs):
        return False

    monkeypatch.setattr(runner, "is_preempted", not_preempted)


@pytest.mark.parametrize("kind", [REFLECT, SKILL_DRAFT])
async def test_reflect_and_skill_drafting_run_on_the_deep_provider(sessionmaker, monkeypatch, kind):
    from app.core.idle import reflect, skill_draft
    from app.core.idle.reflect import ReflectResult

    handed = []

    async def fake_reflect(session_factory, settings, provider, clock, **kwargs):
        handed.append(provider)
        return ReflectResult(added=0, closed=0, updated=0, dropped=0)

    async def fake_skill_draft(session_factory, settings, provider, clock, **kwargs):
        handed.append(provider)
        return SimpleNamespace(preempted=False, summary=dict)

    monkeypatch.setattr(reflect, "run_reflect", fake_reflect)
    monkeypatch.setattr(skill_draft, "run_skill_draft", fake_skill_draft)
    _let_it_run(monkeypatch)
    backend = _Backend()
    claude_sub.install(backend)
    run_id = await _queued_run(sessionmaker, kind)

    await runner.run_idle(
        sessionmaker, _settings(DEEP_MODEL=SONNET), object(), _safety_provider(), _noon(),
        run_id=run_id,
    )

    [provider] = handed
    await provider.complete([LLMMessage("user", "u")], conversation_id="c")
    assert backend.calls == [SONNET]
    async with sessionmaker() as session:
        assert (await session.get(IdleRun, run_id)).status == "done"


async def test_a_busy_subscription_mid_reflect_is_a_skipped_run(sessionmaker, monkeypatch):
    clock = _noon()
    _let_it_run(monkeypatch)
    backend = _Backend(raises=SubscriptionBusy(clock.now_utc() + datetime.timedelta(hours=1)))
    claude_sub.install(backend)
    run_id = await _queued_run(sessionmaker, REFLECT)

    await runner.run_idle(
        sessionmaker, _settings(DEEP_MODEL=SONNET), object(), _safety_provider(), clock,
        run_id=run_id,
    )

    assert backend.calls == [SONNET], "the real reflect reached the subscription, and only it"
    async with sessionmaker() as session:
        row = await session.get(IdleRun, run_id)
    assert (row.status, row.skip_reason) == ("skipped", "sub_busy")


# --- the idle gate -----------------------------------------------------------------------


def _facts(**overrides) -> gate_module.IdleFacts:
    local_now = datetime.datetime(2026, 12, 11, 3, 0, tzinfo=datetime.UTC)
    base = dict(
        persona_active=True, local_now=local_now, daily_usd_cap=decimal.Decimal(10),
        reflect_has_new_summary=True, research_has_active_topic=True,
    )
    base.update(overrides)
    return gate_module.IdleFacts(**base)


def _config(**overrides) -> gate_module.IdleConfig:
    base = dict(
        enabled=True, after_h=0, usd_cap=decimal.Decimal(5), reserve_usd=decimal.Decimal(0),
        job_usd_cap=decimal.Decimal("0.1"), max_jobs_per_day=10,
        window_start=datetime.time(0, 0), window_end=datetime.time(23, 59), undo_days=7,
        research_enabled=True,
    )
    base.update(overrides)
    return gate_module.IdleConfig(**base)


def test_the_deep_kinds_are_held_when_deep_runs_on_the_subscription():
    deep = _settings(DEEP_MODEL=SONNET, IDLE_WINDOW="00:00-23:59")
    assert gate_module.config_from_settings(deep).sub_kinds == {REFLECT, SKILL_DRAFT}
    every = _settings(
        DEEP_MODEL=SONNET, RESEARCH_MODEL=SONNET, GARDEN_MODEL=SONNET,
        INTEREST_SUGGEST_MODEL=SONNET, IDLE_WINDOW="00:00-23:59",
    )
    assert gate_module.config_from_settings(every).sub_kinds == set(gate_module.KIND_ROLES)
    # Every kind it names runs on a role the subscription may serve.
    assert set(gate_module.KIND_ROLES.values()) <= claude_sub.ALLOWED_ROLES


def test_sub_busy_is_said_only_of_a_run_that_would_otherwise_go_ahead():
    now = datetime.datetime(2026, 12, 11, 3, 0, tzinfo=datetime.UTC)
    config = _config(sub_kinds=frozenset({REFLECT, SKILL_DRAFT}))
    busy = _facts(sub_busy=True)
    assert gate_module.idle_gate(REFLECT, busy, now, config) == (False, gate_module.SUB_BUSY)
    assert gate_module.idle_gate(REFLECT, _facts(), now, config).allowed
    # Nothing to reflect on: that is the answer, busy or not.
    idle = _facts(sub_busy=True, reflect_has_new_summary=False)
    assert gate_module.idle_gate(REFLECT, idle, now, config) == (False, gate_module.NO_NEW_SUMMARY)
    # Skills off: the same.
    assert gate_module.idle_gate(SKILL_DRAFT, busy, now, config).reason == gate_module.SKILLS_OFF
    # A kind on another role is not held.
    assert gate_module.idle_gate(RESEARCH, busy, now, config).allowed
    # The garden the user asked for: its own refusal first, then busy.
    garden = _config(sub_kinds=frozenset({LENS_GARDEN}))
    assert gate_module.manual_garden_gate(busy, now, garden).reason == gate_module.GARDEN_OFF


# --- the planner and /digest -------------------------------------------------------------


async def test_the_planner_records_a_held_kind_once_and_plans_the_next(sessionmaker, monkeypatch):
    clock = FrozenClock(datetime.datetime.now(datetime.UTC))
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=1, timezone=PARIS))
        await session.commit()

    verdicts = {
        REFLECT: gate_module.GateResult(False, gate_module.SUB_BUSY),
        CRITIQUE: gate_module.GateResult(True, gate_module.OK),
        SKILL_DRAFT: gate_module.GateResult(False, gate_module.SUB_BUSY),
    }

    def gate(kind, facts, now, config, **kwargs):
        return verdicts.get(kind, gate_module.GateResult(False, gate_module.NOTHING_TO_BACKFILL))

    monkeypatch.setattr(planner_module, "idle_gate", gate)
    settings = _settings(IDLE_ENABLED=True)

    async with sessionmaker() as session:
        planned = await planner_module.plan_idle(session, settings, clock)
    assert planned is not None, "a held reflect does not hold the critique below it"

    # Next ticks: the critique is done, nothing else may run.
    verdicts[CRITIQUE] = gate_module.GateResult(False, "kind_rule:no_new_replies")
    for _ in range(3):
        async with sessionmaker() as session:
            assert await planner_module.plan_idle(session, settings, clock) is None

    async with sessionmaker() as session:
        rows = (await session.execute(select(IdleRun).order_by(IdleRun.id))).scalars().all()
        jobs = (await session.execute(select(Job))).scalars().all()
    held = [(r.kind, r.status, r.skip_reason) for r in rows if r.skip_reason == "sub_busy"]
    assert held == [(REFLECT, "skipped", "sub_busy"), (SKILL_DRAFT, "skipped", "sub_busy")]
    assert [r.kind for r in rows if r.status == "queued"] == [CRITIQUE]
    assert len(jobs) == 1, "a held kind queues no job: the next tick asks again"
    # The global skip line still names the first kind's own reason.
    assert any(
        r.kind == BACKFILL and r.skip_reason == gate_module.NOTHING_TO_BACKFILL for r in rows
    )

    async with sessionmaker() as session:
        text = (await digest_module.build_digest(session, clock, undo_days=7)).text
    assert "sub_busy ×2" in text


async def test_a_held_kind_is_recorded_again_after_it_ran(sessionmaker, monkeypatch):
    clock = FrozenClock(datetime.datetime.now(datetime.UTC))
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=1, timezone=PARIS))
        session.add(IdleRun(
            kind=REFLECT, status="skipped", skip_reason="sub_busy",
            local_date=datetime.date(2026, 12, 11),
        ))
        session.add(IdleRun(kind=REFLECT, status="done", local_date=datetime.date(2026, 12, 11)))
        await session.commit()

    def gate(kind, facts, now, config, **kwargs):
        if kind == REFLECT:
            return gate_module.GateResult(False, gate_module.SUB_BUSY)
        return gate_module.GateResult(False, gate_module.NOTHING_TO_BACKFILL)

    monkeypatch.setattr(planner_module, "idle_gate", gate)
    async with sessionmaker() as session:
        await planner_module.plan_idle(session, _settings(IDLE_ENABLED=True), clock)
        rows = (
            await session.execute(
                select(IdleRun.status).where(IdleRun.kind == REFLECT).order_by(IdleRun.id)
            )
        ).scalars().all()
    assert rows == ["skipped", "done", "skipped"]


# --- the weekly review ---------------------------------------------------------------------

DAY = datetime.date(2026, 9, 23)  # a Wednesday


def _at(hour: int, minute: int = 0) -> FrozenClock:
    return FrozenClock(combine_local(DAY, datetime.time(hour, minute), PARIS))


def _review_settings(**overrides) -> Settings:
    base = dict(
        _env_file=None, TZ_DEFAULT=PARIS, JITTER_MAX_MIN=0, DAILY_USD_CAP=1.00,
        REVIEW_DOW=3, LLM_MODEL_SAFETY=SAFETY,
    )
    base.update(overrides)
    return Settings(**base)


def _bot() -> tuple[Bot, FakeSession]:
    fake = FakeSession()
    return Bot(token="123456:TESTTOKEN", session=fake), fake


async def _review_row(sessionmaker) -> int:
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=4242, timezone=PARIS))
        row = Outbound(
            kind=WEEKLY_REVIEW, local_date=DAY, bucket=0,
            planned_for=combine_local(DAY, datetime.time(19, 0), PARIS), status="planned",
        )
        session.add(row)
        await session.commit()
        return row.id


async def _send(sessionmaker, outbound_id, clock, safety, *, persona=None, settings=None):
    bot, fake = _bot()
    persona = persona or FakeLLMProvider(text="Итог недели.")
    async with sessionmaker() as session:
        await run_send_outbound(
            session, settings or _review_settings(), persona, bot,
            clock=clock, outbound_id=outbound_id, safety_provider=safety,
        )
    return persona, fake


async def _outbound(sessionmaker, outbound_id) -> Outbound:
    async with sessionmaker() as session:
        return await session.get(Outbound, outbound_id)


async def test_the_weekly_review_analysis_runs_on_the_deep_model(sessionmaker):
    backend = _Backend(text=REVIEW_JSON)
    claude_sub.install(backend)
    outbound_id = await _review_row(sessionmaker)

    persona, _ = await _send(
        sessionmaker, outbound_id, _at(19), _safety_provider(),
        settings=_review_settings(DEEP_MODEL=SONNET),
    )

    assert backend.calls == [SONNET]
    assert persona.calls == 1
    assert (await _outbound(sessionmaker, outbound_id)).status == "sent"


async def test_a_busy_subscription_defers_the_weekly_review_within_its_evening(sessionmaker):
    clock = _at(19)
    resets = clock.now_utc() + datetime.timedelta(hours=1)
    safety = FakeLLMProvider(raises=[SubscriptionBusy(resets)])
    outbound_id = await _review_row(sessionmaker)

    with pytest.raises(Deferred) as deferred:
        await _send(sessionmaker, outbound_id, clock, safety)

    assert deferred.value.run_after == resets
    row = await _outbound(sessionmaker, outbound_id)
    assert (row.status, row.skip_reason) == ("planned", None)
    async with sessionmaker() as session:
        assert (await session.execute(select(WeeklyReview))).scalars().all() == []


async def test_a_busy_subscription_past_the_evening_skips_the_weekly_review(sessionmaker):
    clock = _at(19)
    # Past 22:00 (REVIEW_TIME plus SEND_GRACE_MIN, before quiet hours).
    resets = clock.now_utc() + datetime.timedelta(hours=4)
    safety = FakeLLMProvider(raises=[SubscriptionBusy(resets)])
    outbound_id = await _review_row(sessionmaker)

    persona, fake = await _send(sessionmaker, outbound_id, clock, safety)

    row = await _outbound(sessionmaker, outbound_id)
    assert (row.status, row.skip_reason) == ("skipped", "sub_busy")
    assert persona.calls == 0 and fake.sent == []


async def test_a_lasting_refusal_skips_the_weekly_review_with_its_code(sessionmaker):
    outbound_id = await _review_row(sessionmaker)
    safety = FakeLLMProvider(raises=[LLMError("sub_auth")])

    persona, fake = await _send(sessionmaker, outbound_id, _at(19), safety)

    row = await _outbound(sessionmaker, outbound_id)
    assert (row.status, row.skip_reason) == ("skipped", "sub_auth")
    assert persona.calls == 0 and fake.sent == []


async def test_any_other_model_error_still_fails_the_weekly_review_job(sessionmaker):
    outbound_id = await _review_row(sessionmaker)
    safety = FakeLLMProvider(raises=[LLMError("refusal")])

    with pytest.raises(LLMError):
        await _send(sessionmaker, outbound_id, _at(19), safety)
    assert (await _outbound(sessionmaker, outbound_id)).status == "planned"


# --- /review ---------------------------------------------------------------------------------


async def _review_command(sessionmaker, safety, clock, settings=None):
    bot, fake = _bot()
    persona = FakeLLMProvider(text="Итог недели.")
    await review_ui.run_review_command(
        sessionmaker, settings or _review_settings(), persona, safety, bot, clock, chat_id=4242,
    )
    return persona, fake


async def test_review_on_a_busy_subscription_says_until_when(sessionmaker):
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=4242, timezone=PARIS))
        await session.commit()
    clock = _at(15)
    safety = FakeLLMProvider(raises=[SubscriptionBusy(clock.now_utc() + datetime.timedelta(hours=2))])

    persona, fake = await _review_command(sessionmaker, safety, clock)

    assert [m.text for m in fake.sent] == [review_ui.SUB_BUSY_TEXT.format(time="17:00")]
    assert persona.calls == 0


async def test_review_on_a_busy_subscription_names_the_day_when_it_is_not_today(sessionmaker):
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=4242, timezone=PARIS))
        await session.commit()
    clock = _at(23)
    safety = FakeLLMProvider(raises=[SubscriptionBusy(clock.now_utc() + datetime.timedelta(hours=2))])

    _, fake = await _review_command(sessionmaker, safety, clock)

    assert [m.text for m in fake.sent] == [review_ui.SUB_BUSY_TEXT.format(time="24.09 01:00")]


async def test_review_on_a_refusing_subscription_says_why(sessionmaker):
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=4242, timezone=PARIS))
        await session.commit()

    _, fake = await _review_command(
        sessionmaker, FakeLLMProvider(raises=[LLMError("billing_source")]), _at(15)
    )

    assert [m.text for m in fake.sent] == [research_ui.subscription_notice("billing_source")]


async def test_review_runs_its_analysis_on_the_deep_model(sessionmaker):
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=4242, timezone=PARIS))
        await session.commit()
    backend = _Backend(text=REVIEW_JSON)
    claude_sub.install(backend)

    persona, fake = await _review_command(
        sessionmaker, _safety_provider(), _at(15), settings=_review_settings(DEEP_MODEL=SONNET)
    )

    assert backend.calls == [SONNET]
    assert persona.calls == 1
    assert fake.sent[0].text == "Итог недели."
