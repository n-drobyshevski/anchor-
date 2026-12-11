"""The Claude subscription route above the backend: who may use it, how a
call reaches it, and what a job does when it is busy or refuses.

- `OpenRouterProvider` hands a `claude-sub/` model to the installed
  backend (web search included), refuses it with nothing installed, and
  never sends it to OpenRouter; the Decisions provider refuses it.
- The catalog: only research, deep, garden and suggest may pick it, priced
  at zero; the config check refuses env defaults that break the same
  rules.
- The `research` role: its own env setting and menu entry, following
  the safety model by default.
- The worker's research job: busy defers the queue row (no failed
  attempt) up to MAX_DEFER, then drops the job as `sub_busy`; a lasting
  refusal fails it with its code and one «Подписка недоступна» line;
  any other failed call ends it with its code, and a packet search that
  came back empty says which sites it searched.
- The idle gate holds a kind whose role runs on the subscription while
  it is busy, and the runner records such a run as skipped:sub_busy.

The CLI is never started: tests/fake_claude_sdk.py stands in for it.
"""

from __future__ import annotations

import datetime
import decimal
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.config import Settings, check_runtime_settings
from app.core.clock import FrozenClock
from app.core.idle import LENS_GARDEN, LENS_RESEARCH, REFLECT, RESEARCH
from app.core.idle import gate as gate_module
from app.db.models import IdleRun, Job, StudyJob, UserState
from app.llm import catalog, claude_sub
from app.llm import models as llm_models
from app.llm.openrouter import OpenRouterDecisionProvider, OpenRouterProvider
from app.llm.provider import (
    JSONSchema,
    LLMError,
    LLMMessage,
    LLMResponse,
    LLMUsage,
    SubscriptionBusy,
    WebSearch,
    for_role,
)
from app.research import jobs as research_jobs
from app.research import search
from app.tg import menu
from app.tg import research as research_ui
from app.worker import process_one_job
from conftest import make_bot
from fake_claude_sdk import (
    HANG, FakeLimits, FakeQuery, init, plain, result, search_result, search_use,
)

SONNET = "claude-sub/claude-sonnet-5-5"
PARIS = "Europe/Paris"
_BASE = dict(
    _env_file=None, MODE="polling", TELEGRAM_BOT_TOKEN="1:x", ALLOWED_CHAT_ID=1,
    DATABASE_URL="postgresql+asyncpg://x/y", OPENROUTER_API_KEY="k",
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


class _FakeBackend:
    def __init__(self) -> None:
        self.calls = []

    async def complete(self, model_id, messages, *, max_tokens, json_schema=None, web_search=None):
        self.calls.append((model_id, max_tokens, json_schema, web_search))
        return LLMResponse(text="ok", usage=LLMUsage(1, 0, 1, decimal.Decimal(0), "subscription"), model=model_id)

    async def close(self) -> None:
        pass


def _provider(model: str = SONNET) -> OpenRouterProvider:
    return OpenRouterProvider(
        api_key="k", model=model, max_tokens=400, temperature=0.0,
        data_collection="deny", client=_NoOpenRouter(),
    )


# --- the provider seam -----------------------------------------------------------


async def test_a_claude_sub_model_goes_to_the_backend_with_its_search_and_schema():
    backend = _FakeBackend()
    claude_sub.install(backend)
    schema = JSONSchema(name="x", schema={"type": "object"})
    search = WebSearch(include_domains=("reddit.com",))
    provider = _provider()
    await provider.complete([LLMMessage("user", "u")], conversation_id="c", json_schema=schema)
    await provider.complete([LLMMessage("user", "u")], conversation_id="c", web_search=search)
    assert backend.calls == [(SONNET, 400, schema, None), (SONNET, 400, None, search)]


async def test_without_a_backend_a_claude_sub_model_is_refused_never_rerouted():
    with pytest.raises(LLMError, match="claude_sub_off"):
        await _provider().complete([LLMMessage("user", "u")], conversation_id="c")
    with pytest.raises(LLMError, match="claude_sub_off"):
        await _provider().complete(
            [LLMMessage("user", "u")], conversation_id="c", web_search=WebSearch()
        )


async def test_the_decision_provider_refuses_a_claude_sub_model():
    decider = OpenRouterDecisionProvider(SONNET, "deny", _NoOpenRouter())
    with pytest.raises(LLMError, match="claude_sub_role"):
        await decider.decide("state", {})


def test_for_role_rebinds_a_provider_and_leaves_a_fake_alone():
    provider = _provider("vendor/safety")
    research = for_role(provider, "research", SONNET)
    assert research.model == SONNET
    assert research._max_tokens == 400
    assert for_role(provider, "research").model == "vendor/safety"
    fake = object()
    assert for_role(fake, "research") is fake


def test_the_research_provider_follows_research_model_else_the_safety_provider():
    provider = _provider("vendor/safety")
    assert research_jobs.build_research_provider(_settings(), provider).model == "vendor/safety"
    assert research_jobs.build_research_provider(
        _settings(RESEARCH_MODEL=SONNET), provider
    ).model == SONNET


# --- the research role --------------------------------------------------------------


def test_research_is_a_role_that_follows_the_safety_model():
    assert "research" in llm_models.ROLES
    assert llm_models.ROLE_SETTINGS["research"] == "RESEARCH_MODEL"
    assert "research" in llm_models.SAFETY_FOLLOWERS
    settings = _settings(LLM_MODEL_SAFETY="vendor/safety")
    assert llm_models.env_model(settings, "research") == "vendor/safety"
    assert llm_models.env_model(_settings(RESEARCH_MODEL=SONNET), "research") == SONNET
    assert catalog.ROLE_NEEDS["research"] == "json"
    assert menu.MODEL_ROLE_LABELS["research"] == "Исследования"
    assert menu.MODEL_TITLES["research"].startswith("🔎")


# --- the catalog -----------------------------------------------------------------------


class _Unreachable:
    async def fetch_model(self, model_id):
        raise AssertionError("OpenRouter must not be asked")


async def test_validate_choice_on_the_subscription_route():
    settings = _settings()
    resolver = llm_models.ModelResolver(settings, sessionmaker=None)
    off = await catalog.validate_choice("research", SONNET, resolver, settings, _Unreachable())
    assert off.code == "claude_sub_off"

    claude_sub.install(_FakeBackend())
    for role in ("research", "deep", "garden", "suggest"):
        ok = await catalog.validate_choice(role, SONNET, resolver, settings, _Unreachable())
        assert ok.ok, role
        assert ok.prices == catalog.SUBSCRIPTION_PRICES
    for role in ("persona", "cheap", "safety", "judge", "welfare_shadow"):
        refused = await catalog.validate_choice(role, SONNET, resolver, settings, _Unreachable())
        assert refused.code == "claude_sub_role", role
    unknown = await catalog.validate_choice(
        "research", "claude-sub/claude-x", resolver, settings, _Unreachable()
    )
    assert unknown.code == "claude_sub_unknown"
    for code in ("claude_sub_off", "claude_sub_role", "claude_sub_unknown"):
        assert catalog.REFUSALS[code]


async def test_the_subscription_is_offered_only_to_its_roles_and_priced_at_zero():
    settings = _settings()
    assert not any(claude_sub.is_claude_sub(c.id) for c in catalog.choices_for("research", settings))
    claude_sub.install(_FakeBackend())
    for role in ("research", "deep", "garden", "suggest"):
        offered = {c.id for c in catalog.choices_for(role, settings)}
        assert set(claude_sub.MODELS) <= offered, role
    for role in ("persona", "cheap", "safety", "judge", "welfare_shadow"):
        assert not any(claude_sub.is_claude_sub(c.id) for c in catalog.choices_for(role, settings))
    prices = await catalog.ModelCatalog(_NoOpenRouter(), settings).prices(SONNET)
    assert prices == (0, 0, 0)


# --- the boot check --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (dict(CLAUDE_SUB_ENABLED=True), "CLAUDE_CODE_OAUTH_TOKEN"),
        (dict(RESEARCH_MODEL=SONNET), "CLAUDE_SUB_ENABLED"),
        (dict(DEEP_MODEL=SONNET), "CLAUDE_SUB_ENABLED"),
        (dict(LLM_MODEL_SAFETY=SONNET, CLAUDE_SUB_ENABLED=True, CLAUDE_CODE_OAUTH_TOKEN="t"),
         "can wait"),
        (dict(RESEARCH_MODEL="claude-sub/claude-x", CLAUDE_SUB_ENABLED=True,
              CLAUDE_CODE_OAUTH_TOKEN="t"), "served by the subscription route"),
        (dict(CLAUDE_SUB_SKIP_PERCENT=0), "CLAUDE_SUB_SKIP_PERCENT"),
        (dict(CLAUDE_SUB_MAX_CALLS_PER_DAY=0), "CLAUDE_SUB_MAX_CALLS_PER_DAY"),
    ],
)
def test_the_boot_check_refuses_a_broken_subscription_setup(overrides, message):
    with pytest.raises(SystemExit, match=message):
        check_runtime_settings(_settings(**overrides))


def test_the_boot_check_accepts_a_whole_subscription_setup():
    check_runtime_settings(_settings(
        CLAUDE_SUB_ENABLED=True, CLAUDE_CODE_OAUTH_TOKEN="t",
        RESEARCH_MODEL=SONNET, GARDEN_MODEL=SONNET, INTEREST_SUGGEST_MODEL=SONNET,
        DEEP_MODEL=SONNET,
    ))


def test_the_token_arrives_stripped_and_everything_is_off_by_default():
    settings = _settings(CLAUDE_CODE_OAUTH_TOKEN="  t \n")
    assert settings.CLAUDE_CODE_OAUTH_TOKEN == "t"
    plain_settings = _settings()
    assert plain_settings.CLAUDE_SUB_ENABLED is False
    assert plain_settings.RESEARCH_MODEL == ""
    assert (plain_settings.CLAUDE_SUB_TIMEOUT_S, plain_settings.CLAUDE_SUB_SEARCH_TURNS) == (90, 3)
    assert (plain_settings.CLAUDE_SUB_SKIP_PERCENT, plain_settings.CLAUDE_SUB_MAX_CALLS_PER_DAY) == (70, 60)


# --- the worker's research job -----------------------------------------------------------


def _study_settings(**overrides) -> Settings:
    return Settings(
        RESEARCH_ENABLED=True, RESEARCH_JOBS_PER_DAY=3, RESEARCH_MAX_SEARCHES=4,
        RESEARCH_MAX_PINS=2, RESEARCH_JOB_USD_CAP=1.0, DAILY_USD_CAP=10.0,
        PACKET_FORUMS="reddit.com", **overrides,
    )


def _noon() -> FrozenClock:
    # Midday in Paris: past quiet hours, so a report line may go out.
    return FrozenClock(datetime.datetime(2026, 12, 11, 11, 0, tzinfo=datetime.UTC))


async def _seed(sessionmaker, settings, clock) -> int:
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=555, timezone=PARIS))
        await session.commit()
    async with sessionmaker() as session:
        job_id, code = await research_jobs.enqueue_study(
            session, settings, clock, timezone=PARIS, packet="forums", topic="sleep"
        )
        await session.commit()
    assert code is None
    return job_id


def _sub_provider(query: FakeQuery, limits=None) -> OpenRouterProvider:
    claude_sub.install(claude_sub.ClaudeSubBackend(
        "t", limits=limits, query_fn=query, bundled=claude_sub.WRAPPER,
    ))
    return _provider()


async def test_a_busy_subscription_defers_the_research_job_without_a_failed_attempt(sessionmaker):
    settings, clock = _study_settings(), _noon()
    job_id = await _seed(sessionmaker, settings, clock)
    resets = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=2)
    query = FakeQuery()
    safety = _sub_provider(query, FakeLimits(busy_until=resets))
    bot, fake = make_bot()

    assert await process_one_job(sessionmaker, settings, safety, clock, bot, None, safety)

    assert query.calls == []  # the guard said no before the CLI
    async with sessionmaker() as session:
        study = await session.get(StudyJob, job_id)
        queued = (await session.execute(select(Job).where(Job.kind == research_jobs.RESEARCH))).scalar_one()
    assert (study.status, study.searches_used, study.pins_used) == ("queued", 0, 0)
    assert queued.status == "pending"
    assert queued.attempts == 0
    assert queued.run_after == resets
    assert fake.sent == []


async def test_a_job_that_would_wait_past_a_day_is_dropped_as_sub_busy(sessionmaker):
    settings, clock = _study_settings(), _noon()
    job_id = await _seed(sessionmaker, settings, clock)
    resets = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=30)
    safety = _sub_provider(FakeQuery(), FakeLimits(busy_until=resets))
    bot, fake = make_bot()

    assert await process_one_job(sessionmaker, settings, safety, clock, bot, None, safety)

    async with sessionmaker() as session:
        study = await session.get(StudyJob, job_id)
        queued = (await session.execute(select(Job).where(Job.kind == research_jobs.RESEARCH))).scalar_one()
    assert (study.status, study.error_code) == ("failed", research_jobs.SUB_BUSY)
    assert queued.status == "done"
    assert [m.text for m in fake.sent] == ["Не получилось: подписка Claude на лимите."]


async def test_a_lasting_refusal_fails_the_job_with_its_code_and_says_so_once(sessionmaker):
    settings, clock = _study_settings(), _noon()
    job_id = await _seed(sessionmaker, settings, clock)
    query = FakeQuery([init("ANTHROPIC_API_KEY"), result("x")])
    safety = _sub_provider(query)
    bot, fake = make_bot()

    assert await process_one_job(sessionmaker, settings, safety, clock, bot, None, safety)

    async with sessionmaker() as session:
        study = await session.get(StudyJob, job_id)
    assert (study.status, study.error_code) == ("failed", "billing_source")
    assert [m.text for m in fake.sent] == [research_ui.subscription_notice("billing_source")]
    assert fake.sent[0].text.startswith("Подписка недоступна: ")
    # The job's own line was the notice: nothing is left to say.
    assert claude_sub.take_notice() is None


async def test_a_packet_the_subscriptions_search_has_nothing_on_says_so(
    sessionmaker, caplog, monkeypatch
):
    """The production case: a forums (reddit.com) job on the subscription,
    whose web search returns no reddit.com page -- nothing on the
    site-restricted attempt, only other sites on the topic-only one. The
    job fails `no_results_provider`, the line says which sites, and the
    log carries counts and codes only."""
    settings, clock = _study_settings(), _noon()
    job_id = await _seed(sessionmaker, settings, clock)
    query = FakeQuery(
        [init(), search_use(), search_result(hits=[]), result("prose")],
        [
            init(), search_use(),
            search_result(hits=[{"title": "T", "url": "https://elsewhere.example.com/sleep"}]),
            result("prose"),
        ],
    )
    safety = _sub_provider(query)
    bot, fake = make_bot()
    # Alembic's fileConfig disables loggers that exist before it runs.
    monkeypatch.setattr(logging.getLogger("app.research.jobs"), "disabled", False)
    caplog.set_level(logging.INFO, logger="app.research.jobs")

    assert await process_one_job(sessionmaker, settings, safety, clock, bot, None, safety)

    async with sessionmaker() as session:
        study = await session.get(StudyJob, job_id)
    assert (study.status, study.error_code, study.searches_used) == (
        "failed", search.NO_RESULTS_PROVIDER, 2,
    )
    assert [m.text for m in fake.sent] == [
        "Не получилось: поиск не вернул ни одной страницы с сайтов набора "
        "(forums: reddit.com); можно добавить другие сайты в PACKET_FORUMS."
    ]
    (line,) = [r for r in caplog.records if r.getMessage() == "research search found nothing"]
    assert (line.attempts, line.count, line.domain, line.error_code) == (
        2, 1, "reddit.com", search.NO_RESULTS_PROVIDER,
    )
    assert "elsewhere" not in caplog.text and "sleep" not in caplog.text


async def test_a_subscription_call_that_fails_ends_the_job_with_its_code(sessionmaker):
    """Not left `searching` for a redelivery to call `interrupted`: the
    job fails with the subscription's own code, and the line says it."""
    settings, clock = _study_settings(), _noon()
    job_id = await _seed(sessionmaker, settings, clock)
    claude_sub.install(claude_sub.ClaudeSubBackend(
        "t", limits=None, query_fn=FakeQuery([init(), HANG]), bundled=claude_sub.WRAPPER,
        timeout_s=0.05,
    ))
    safety = _provider()
    bot, fake = make_bot()

    assert await process_one_job(sessionmaker, settings, safety, clock, bot, None, safety)

    async with sessionmaker() as session:
        study = await session.get(StudyJob, job_id)
        queued = (await session.execute(select(Job).where(Job.kind == research_jobs.RESEARCH))).scalar_one()
    assert (study.status, study.error_code) == ("failed", "sub_timeout")
    assert queued.status == "done"
    assert [m.text for m in fake.sent] == ["Не получилось: подписка Claude не ответила вовремя."]


async def test_the_notice_after_an_idle_failure_goes_out_once():
    from app import worker

    sent = []

    class _Bot:
        async def send_message(self, chat_id, text):
            sent.append(text)

    backend = claude_sub.ClaudeSubBackend("t", limits=None, query_fn=FakeQuery(
        [init("x"), result("x")], [init("x"), result("x")],
    ), bundled=claude_sub.WRAPPER)
    claude_sub.install(backend)
    for _ in range(2):
        with pytest.raises(LLMError):
            await backend.complete(SONNET, [LLMMessage("user", "u")], max_tokens=10)

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, statement):
            return SimpleNamespace(scalar_one=lambda: SimpleNamespace(
                persona_active=True, quiet_until=None, timezone=PARIS, chat_id=7,
            ))

    for _ in range(2):
        await worker._send_subscription_notice(lambda: _Session(), _Bot(), _settings(), _noon())
    assert sent == [research_ui.subscription_notice("billing_source")]


# --- idle ---------------------------------------------------------------------------------


def _facts(**overrides) -> gate_module.IdleFacts:
    local_now = datetime.datetime(2026, 12, 11, 3, 0, tzinfo=datetime.timezone.utc)
    base = dict(
        persona_active=True, local_now=local_now, daily_usd_cap=decimal.Decimal(10),
        research_has_active_topic=True, lens_job_queued=True,
    )
    base.update(overrides)
    return gate_module.IdleFacts(**base)


def _config(**overrides) -> gate_module.IdleConfig:
    base = dict(
        enabled=True, after_h=0, usd_cap=decimal.Decimal(5), reserve_usd=decimal.Decimal(0),
        job_usd_cap=decimal.Decimal("0.1"), max_jobs_per_day=10,
        window_start=datetime.time(0, 0), window_end=datetime.time(23, 59), undo_days=7,
        research_enabled=True, lens_research_enabled=True, lens_packet=True,
    )
    base.update(overrides)
    return gate_module.IdleConfig(**base)


def test_the_gate_holds_a_kind_on_a_busy_subscription_and_no_other():
    now = datetime.datetime(2026, 12, 11, 3, 0, tzinfo=datetime.UTC)
    config = _config(sub_kinds=frozenset({RESEARCH, LENS_RESEARCH}))
    busy = _facts(sub_busy=True)
    assert gate_module.idle_gate(RESEARCH, busy, now, config) == (False, gate_module.SUB_BUSY)
    assert gate_module.idle_gate(RESEARCH, _facts(), now, config).allowed
    # A kind that does not run on the subscription is not held by it.
    assert gate_module.idle_gate(REFLECT, busy, now, config).reason != gate_module.SUB_BUSY
    assert gate_module.manual_lens_research_gate(busy, now, config) == (False, gate_module.SUB_BUSY)
    # Nothing on the subscription: a busy reading holds nothing.
    assert gate_module.idle_gate(RESEARCH, busy, now, _config()).allowed


def test_the_config_names_the_kinds_whose_role_runs_on_the_subscription():
    settings = _settings(RESEARCH_MODEL=SONNET, IDLE_WINDOW="00:00-23:59")
    assert gate_module.config_from_settings(settings).sub_kinds == {RESEARCH, LENS_RESEARCH}
    garden = _settings(GARDEN_MODEL=SONNET, IDLE_WINDOW="00:00-23:59")
    assert gate_module.config_from_settings(garden).sub_kinds == {LENS_GARDEN}
    assert gate_module.config_from_settings(_settings(IDLE_WINDOW="00:00-23:59")).sub_kinds == set()


async def test_the_runner_records_a_busy_subscription_as_a_skip(sessionmaker, monkeypatch):
    from app.core.idle import research as idle_research
    from app.core.idle import runner

    clock = _noon()
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=1, timezone=PARIS))
        run = IdleRun(kind=RESEARCH, status="queued", local_date=datetime.date(2026, 12, 11))
        session.add(run)
        await session.commit()
        run_id = run.id

    async def busy(*args, **kwargs):
        raise SubscriptionBusy(clock.now_utc() + datetime.timedelta(hours=1))

    monkeypatch.setattr(idle_research, "run_research", busy)
    monkeypatch.setattr(
        runner, "idle_gate", lambda *a, **k: gate_module.GateResult(True, gate_module.OK)
    )

    async def not_preempted(*args, **kwargs):
        return False

    monkeypatch.setattr(runner, "is_preempted", not_preempted)
    await runner.run_idle(sessionmaker, _settings(), object(), object(), clock, run_id=run_id)

    async with sessionmaker() as session:
        row = await session.get(IdleRun, run_id)
    assert (row.status, row.skip_reason) == ("skipped", "sub_busy")


async def test_idle_research_gives_its_job_back_when_the_subscription_is_busy(sessionmaker):
    from app.core.idle.research import run_research
    from app.db.models import InterestTopic

    settings, clock = _study_settings(), _noon()
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=1, timezone=PARIS))
        session.add(InterestTopic(text="sleep", packet="forums"))
        await session.commit()
    provider = _sub_provider(FakeQuery(), FakeLimits(busy_until=clock.now_utc()))

    with pytest.raises(SubscriptionBusy):
        await run_research(
            sessionmaker, settings, provider, clock,
            run_id=1, started_at=clock.now_utc() + datetime.timedelta(days=365), timezone=PARIS,
        )
    async with sessionmaker() as session:
        assert (await session.execute(select(StudyJob))).scalars().all() == []
