"""Where the owner sees the Claude subscription route (docs/decisions.md S1).

- `claude_sub.summary`: None while CLAUDE_SUB_ENABLED is off; the windows
  in WINDOW_LABELS order; today's subscription calls only (not other
  days, not other cost sources); the API-equivalent dollars at MODELS'
  list prices (display only); the guard's `busy_until`.
- /state: `state_view.subscription_value`, the «Подписка» line in the
  plain text and the row in the rich view, and the router gathering it.
- GET /api/usage's `subscription`.
- The Mini App's Модели: route "claude-sub", no per-token price, the
  `claude_sub` flag, and a switch that goes through.

No CLI is started anywhere here: the route counts as connected when
something is installed (`claude_sub._installed`).
"""

from __future__ import annotations

import datetime
import decimal
import json
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Update
from aiohttp.test_utils import TestClient, TestServer

import test_miniapp as miniapp
import test_web_panel_settings as panel
from app.config import Settings
from app.core.clock import FrozenClock
from app.db.models import SpendLedger, SubscriptionRateLimit, TelegramUpdate, UserState
from app.llm import claude_sub
from app.llm import models as llm_models
from app.llm.claude_sub import Limit, Summary
from app.tg import state_view
from app.tg.router import _format_state, build_router
from conftest import FakeLLMProvider, FakeSession, flatten_rich_message

pytestmark = pytest.mark.asyncio

D = decimal.Decimal
PARIS = ZoneInfo("Europe/Paris")
# 12:00 UTC is 13:00 in Paris; the local date is 2026-12-10.
NOW = datetime.datetime(2026, 12, 10, 12, 0, tzinfo=datetime.UTC)
TODAY = datetime.date(2026, 12, 10)
SONNET = "claude-sub/claude-sonnet-5-5"
OPUS = "claude-sub/claude-opus-5-5"


def _settings(**overrides) -> Settings:
    base = {"CLAUDE_SUB_ENABLED": True, "CLAUDE_CODE_OAUTH_TOKEN": "test-token"}
    base.update(overrides)
    return Settings(_env_file=None, **base)


def _limit(kind, utilization=None, *, status="allowed", resets_in=None, observed_ago=datetime.timedelta(minutes=30)):
    return Limit(
        kind,
        status,
        None if utilization is None else D(utilization),
        None if resets_in is None else NOW + resets_in,
        None,
        NOW - observed_ago,
    )


def _summary(**overrides) -> Summary:
    base = dict(
        connected=True,
        limits=[_limit("five_hour", "34"), _limit("seven_day", "12.5")],
        calls_today=14,
        max_calls=60,
        api_usd_today=D("0.4210"),
        busy_until=None,
    )
    base.update(overrides)
    return Summary(**base)


@pytest.fixture()
def connected(monkeypatch):
    monkeypatch.setattr(claude_sub, "_installed", object())


async def _seed_state(sessionmaker) -> None:
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=555, timezone="Europe/Paris"))
        await session.commit()


async def _ledger(sessionmaker, rows) -> None:
    async with sessionmaker() as session:
        for local_date, model, source, tokens_in, cached, out in rows:
            session.add(
                SpendLedger(
                    local_date=local_date,
                    category="research",
                    model=model,
                    tokens_in=tokens_in,
                    tokens_cached=cached,
                    tokens_out=out,
                    usd_cost=D(0) if source == "subscription" else D("0.01"),
                    cost_source=source,
                )
            )
        await session.commit()


async def _windows(sessionmaker, rows) -> None:
    async with sessionmaker() as session:
        for kind, status, utilization, resets_at in rows:
            session.add(
                SubscriptionRateLimit(
                    rate_limit_type=kind,
                    status=status,
                    utilization=utilization,
                    resets_at=resets_at,
                    overage_status=None,
                    observed_at=NOW - datetime.timedelta(minutes=10),
                )
            )
        await session.commit()


# --- api_equivalent -------------------------------------------------------------


def test_api_equivalent_uses_list_prices_with_cached_tokens_apart():
    # Sonnet: $2 in, $0.10 cached, $10 out per million; tokens_in counts the cached.
    assert claude_sub.api_equivalent(SONNET, 1_000_000, 200_000, 100_000) == D("2.62")
    assert claude_sub.api_equivalent(OPUS, 10_000, 0, 1_000) == D("0.06")


def test_api_equivalent_of_an_unknown_model_is_zero():
    assert claude_sub.api_equivalent("claude-sub/unknown", 1_000, 0, 1_000) == 0
    assert claude_sub.api_equivalent(None, 1_000, 0, 1_000) == 0


# --- summary (DB) -----------------------------------------------------------------


async def test_summary_is_none_while_the_route_is_off(sessionmaker):
    async with sessionmaker() as session:
        result = await claude_sub.summary(
            session, Settings(_env_file=None), FrozenClock(NOW), "Europe/Paris"
        )
    assert result is None


async def test_summary_counts_todays_subscription_calls_and_orders_the_windows(sessionmaker):
    await _seed_state(sessionmaker)
    await _ledger(
        sessionmaker,
        [
            (TODAY, SONNET, "subscription", 1_000_000, 200_000, 100_000),
            (TODAY, OPUS, "subscription", 10_000, 0, 1_000),
            (TODAY, OPUS, "subscription", 0, 0, 0),
            # Not counted: another day, and calls paid per token.
            (TODAY - datetime.timedelta(days=1), SONNET, "subscription", 1_000_000, 0, 0),
            (TODAY, "main/model", "vendor", 1_000_000, 0, 1_000_000),
        ],
    )
    await _windows(
        sessionmaker,
        [
            ("seven_day", "allowed", D("12.0"), NOW + datetime.timedelta(days=3)),
            ("some_new_window", "allowed", D("5.0"), None),
            ("five_hour", "allowed", D("34.0"), NOW + datetime.timedelta(hours=2)),
        ],
    )
    async with sessionmaker() as session:
        result = await claude_sub.summary(session, _settings(), FrozenClock(NOW), "Europe/Paris")
    assert result.connected is False  # nothing installed in this process
    assert [limit.rate_limit_type for limit in result.limits] == ["five_hour", "seven_day", "some_new_window"]
    assert result.limits[0].utilization == D("34.0")
    assert result.calls_today == 3
    assert result.max_calls == 60
    assert result.api_usd_today == D("2.68")
    assert result.busy_until is None


async def test_summary_reports_until_when_the_guard_holds_the_route(sessionmaker, connected):
    await _seed_state(sessionmaker)
    reset = NOW + datetime.timedelta(hours=2)
    await _windows(sessionmaker, [("five_hour", "allowed", D("80.0"), reset)])
    async with sessionmaker() as session:
        result = await claude_sub.summary(session, _settings(), FrozenClock(NOW), "Europe/Paris")
    assert result.connected is True
    assert result.busy_until == reset

    # The daily cap: the next local midnight (Paris), the later of the two.
    await _ledger(sessionmaker, [(TODAY, SONNET, "subscription", 10, 0, 10)] * 2)
    async with sessionmaker() as session:
        result = await claude_sub.summary(
            session, _settings(CLAUDE_SUB_MAX_CALLS_PER_DAY=2), FrozenClock(NOW), "Europe/Paris"
        )
    assert result.busy_until == datetime.datetime(2026, 12, 10, 23, 0, tzinfo=datetime.UTC)


# --- /state -----------------------------------------------------------------------


def test_subscription_value_is_none_while_the_route_is_off():
    assert state_view.subscription_value(None, PARIS, NOW) is None


def test_subscription_value_names_the_windows_calls_and_api_price():
    value = state_view.subscription_value(_summary(), PARIS, NOW)
    assert value == "5 ч 34% · неделя 12.5% · сегодня вызовов 14 / 60 (≈$0.42 по API, не списывается)"


def test_subscription_value_before_any_reading_and_when_not_connected():
    value = state_view.subscription_value(
        _summary(connected=False, limits=[], calls_today=0, api_usd_today=D(0)), PARIS, NOW
    )
    assert value == "не подключена · сегодня вызовов 0 / 60 (≈$0.00 по API, не списывается)"


def test_subscription_value_says_until_when_work_waits():
    today = state_view.subscription_value(
        _summary(busy_until=NOW + datetime.timedelta(hours=2)), PARIS, NOW
    )
    assert today.endswith(" · на лимите до 15:00")
    other_day = state_view.subscription_value(
        _summary(busy_until=NOW + datetime.timedelta(days=1)), PARIS, NOW
    )
    assert other_day.endswith(" · на лимите до 11.12 13:00")
    # A reset already past says nothing.
    past = state_view.subscription_value(_summary(busy_until=NOW - datetime.timedelta(minutes=1)), PARIS, NOW)
    assert "на лимите" not in past


def _state_kw(**overrides) -> dict:
    base = dict(
        user_state=UserState(
            id=1, chat_id=555, timezone="Europe/Paris", persona_active=True, intensity=3,
            focus_on=False, streak=0, attention="present",
        ),
        spend=D("0.00"),
        settings=Settings(_env_file=None),
        clock=FrozenClock(NOW),
        mood="ровный",
    )
    base.update(overrides)
    return base


def test_state_line_and_rich_row_carry_the_same_value():
    summary = _summary(busy_until=NOW + datetime.timedelta(hours=2))
    expected = state_view.subscription_value(summary, PARIS, NOW)
    plain = _format_state(**_state_kw(subscription=summary))
    assert f"Подписка: {expected}\n" in plain
    rich = flatten_rich_message(state_view.render(**_state_kw(subscription=summary)))
    assert "Подписка" in rich and expected in rich


def test_state_has_no_subscription_line_while_the_route_is_off():
    assert "Подписка" not in _format_state(**_state_kw())
    assert "Подписка" not in flatten_rich_message(state_view.render(**_state_kw()))


async def test_the_router_gathers_the_subscription_for_state(sessionmaker):
    await _seed_state(sessionmaker)
    async with sessionmaker() as session:
        session.add(TelegramUpdate(update_id=1, payload={}))
        await session.commit()
    await _windows(sessionmaker, [("five_hour", "allowed", D("34.0"), NOW + datetime.timedelta(hours=2))])
    await _ledger(sessionmaker, [(TODAY, SONNET, "subscription", 1_000_000, 200_000, 100_000)])

    fake = FakeSession()
    bot = Bot(token="123456:TESTTOKEN", session=fake)
    dp = Dispatcher()
    dp.include_router(build_router(sessionmaker, _settings(), FakeLLMProvider(), clock=FrozenClock(NOW)))
    update = {
        "update_id": 1,
        "message": {
            "message_id": 1,
            "date": 0,
            "chat": {"id": 555, "type": "private"},
            "from": {"id": 555, "is_bot": False, "first_name": "Test"},
            "text": "/state",
            "entities": [{"type": "bot_command", "offset": 0, "length": 6}],
        },
    }
    await dp.feed_update(bot, Update.model_validate(update, context={"bot": bot}))
    text = flatten_rich_message(fake.rich[-1].rich_message)
    assert "не подключена · 5 ч 34% · сегодня вызовов 1 / 60 (≈$2.62 по API, не списывается)" in text


# --- GET /api/usage -------------------------------------------------------------------


async def test_usage_subscription_card(sessionmaker, connected):
    await panel._seed_state(sessionmaker)
    app, _hub, fake = await panel._app(sessionmaker)
    async with TestClient(TestServer(app)) as client:
        cookies = await panel._log_in(client, fake)
        body = await (await panel._get(client, "/api/usage", cookies=cookies)).json()
    assert body["subscription"] is None  # CLAUDE_SUB_ENABLED off

    local_today = datetime.date(2026, 1, 1)  # test_web_panel_settings.START in Europe/Paris
    await _ledger(sessionmaker, [(local_today, SONNET, "subscription", 1_000_000, 200_000, 100_000)])
    async with sessionmaker() as session:
        session.add(
            SubscriptionRateLimit(
                rate_limit_type="cooldown", status="rejected", utilization=None,
                resets_at=datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC), overage_status=None,
                observed_at=datetime.datetime(2025, 12, 31, 23, 0, tzinfo=datetime.UTC),
            )
        )
        session.add(
            SubscriptionRateLimit(
                rate_limit_type="five_hour", status="allowed_warning", utilization=D("64.5"),
                resets_at=datetime.datetime(2030, 1, 1, 2, 0, tzinfo=datetime.UTC), overage_status=None,
                observed_at=datetime.datetime(2025, 12, 31, 23, 0, tzinfo=datetime.UTC),
            )
        )
        await session.commit()

    app, _hub, fake = await panel._app(sessionmaker, CLAUDE_SUB_ENABLED=True, CLAUDE_CODE_OAUTH_TOKEN="t")
    async with TestClient(TestServer(app)) as client:
        cookies = await panel._log_in(client, fake)
        body = await (await panel._get(client, "/api/usage", cookies=cookies)).json()
    sub = body["subscription"]
    assert sub["connected"] is True
    assert [w["type"] for w in sub["windows"]] == ["five_hour", "cooldown"]
    five = sub["windows"][0]
    assert five == {
        "type": "five_hour",
        "label": "Текущая сессия (5 ч)",
        "status": "allowed_warning",
        "utilization": 64.5,
        "overage_status": None,
        "resets_at": "2030-01-01T02:00:00+00:00",
        "observed_at": "2025-12-31T23:00:00+00:00",
    }
    assert sub["windows"][1]["utilization"] is None
    assert sub["windows"][1]["label"] == "Пауза после отказа (429)"
    assert sub["calls_today"] == 1 and sub["max_calls"] == 60
    assert sub["api_usd_today"] == pytest.approx(2.62)
    assert sub["skip_percent"] == 70
    # The five-hour window is under CLAUDE_SUB_SKIP_PERCENT; the cooldown
    # holds the route until its reset.
    assert sub["busy_until"] == "2030-01-01T00:00:00+00:00"
    # Subscription rows cost $0 in the spend Echo shows against its caps.
    assert body["spend"]["today_usd"] == 0


# --- the Mini App's Модели ------------------------------------------------------------


async def test_models_mark_subscription_picks_and_switch_to_one(sessionmaker, connected):
    settings = miniapp._settings()
    resolver = llm_models.ModelResolver(settings, sessionmaker)
    llm_models.install(resolver)
    try:
        await miniapp._seed(sessionmaker)
        app = miniapp._app(settings, sessionmaker, FrozenClock(miniapp.START))
        async with TestClient(TestServer(app)) as client:
            bearer = await miniapp._sign_in(client)
            body = await (await client.get("/api/miniapp/models", headers=bearer)).json()
            assert body["claude_sub"] is True
            roles = {r["role"]: r for r in body["roles"]}
            sub_choices = [c for c in roles["research"]["choices"] if c["route"] == "claude-sub"]
            assert [c["id"] for c in sub_choices] == list(claude_sub.MODELS)
            # No per-token price: the «подписка» badge says what it costs.
            assert all(c["price_in"] is None and c["price_out"] is None for c in sub_choices)
            for role in ("deep", "garden", "suggest"):
                assert any(c["route"] == "claude-sub" for c in roles[role]["choices"]), role
            for role in ("persona", "cheap", "safety", "judge", "welfare_shadow"):
                assert not any(c["route"] == "claude-sub" for c in roles[role]["choices"]), role

            resp = await client.post(
                "/api/miniapp/models/research", headers={**bearer, **miniapp.JSON}, data=json.dumps({"model": SONNET})
            )
            assert resp.status == 200, await resp.text()
            body = await (await client.get("/api/miniapp/models", headers=bearer)).json()
        research = next(r for r in body["roles"] if r["role"] == "research")
        assert research["model"] == SONNET
        assert research["route"] == "claude-sub"
        assert research["price_in"] is None
    finally:
        llm_models.install(None)


async def test_models_offer_no_subscription_pick_while_the_route_is_off(sessionmaker):
    settings = miniapp._settings()
    llm_models.install(llm_models.ModelResolver(settings, sessionmaker))
    try:
        await miniapp._seed(sessionmaker)
        app = miniapp._app(settings, sessionmaker, FrozenClock(miniapp.START))
        async with TestClient(TestServer(app)) as client:
            bearer = await miniapp._sign_in(client)
            body = await (await client.get("/api/miniapp/models", headers=bearer)).json()
    finally:
        llm_models.install(None)
    assert body["claude_sub"] is False
    assert not any(c["route"] == "claude-sub" for r in body["roles"] for c in r["choices"])
