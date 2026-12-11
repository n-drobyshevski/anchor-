"""Lifting Claude's write caps for a few hours: the core, `/claude limits
off|on` and its buttons, and the Mini App's lift/restore routes.

These tests run the app clock at the real time, and end a lift by
moving its end into the past.
"""

from __future__ import annotations

import datetime
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select, update

from app.core import claude_write_limits as limits
from app.core.clock import FrozenClock
from app.db.models import VaultStatus
from claude_helpers import World, settings
from tests.test_claude_write_limits import _LimitsVault, _buttons
from tests.test_miniapp import JSON, _app, _init_data, _seed
from tests.test_miniapp import _settings as _miniapp_settings

pytestmark = pytest.mark.asyncio


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def _clock() -> FrozenClock:
    return FrozenClock(_now())


async def _expire(sessionmaker) -> None:
    async with sessionmaker() as session:
        await session.execute(
            update(VaultStatus).values(claude_unlimited_until=_now() - datetime.timedelta(minutes=1))
        )
        await session.commit()


# --- the core ----------------------------------------------------------------


async def test_a_lift_raises_every_cap_to_its_maximum(sessionmaker):
    clock = FrozenClock(_now())
    async with sessionmaker() as session:
        await limits.set_limit(session, clock, "creates_per_day", 10)
        until = await limits.lift(session, clock, 3)
        assert until == clock.now_utc().replace(microsecond=0) + datetime.timedelta(hours=3)
        assert await limits.effective(session, _clock()) == limits.MAXIMUMS
        assert await limits.lifted_until(session, _clock()) == until
        assert await limits.counters_reset_at(session) is not None
        assert await limits.push_pending(session)
        left = await limits.lift_left(session, _clock())
        assert datetime.timedelta(hours=2, minutes=58) < left <= datetime.timedelta(hours=3)


async def test_a_lift_ends_by_itself_and_restore_ends_it_early(sessionmaker):
    clock = FrozenClock(_now())
    async with sessionmaker() as session:
        await limits.set_limit(session, clock, "creates_per_day", 10)
        await limits.lift(session, clock, 1)
    await _expire(sessionmaker)
    async with sessionmaker() as session:
        assert await limits.lifted_until(session, _clock()) is None
        assert (await limits.effective(session, _clock())).creates_per_day == 10
        await limits.lift(session, clock, 2)
        await limits.restore(session)
        assert await limits.lifted_until(session, _clock()) is None
        assert (await limits.effective(session, _clock())).creates_per_day == 10


@pytest.mark.parametrize("hours", [0, 25, -1, True, "3"])
async def test_a_lift_out_of_range_is_refused(sessionmaker, hours):
    async with sessionmaker() as session:
        with pytest.raises(limits.LimitError):
            await limits.lift(session, FrozenClock(_now()), hours)
        assert await limits.lifted_until(session, _clock()) is None


async def test_a_lift_pushes_the_maximums_and_an_expiry_pushes_the_caps_back(sessionmaker):
    vault = _LimitsVault()
    cfg = settings(VAULT_MODE="git")
    clock = FrozenClock(_now())
    async with sessionmaker() as session:
        _until, pushed = await limits.lift_and_push(session, cfg, clock, 3, vault)
    assert pushed is True
    assert vault.sent[-1]["files_per_changeset"] == limits.SPECS["files_per_changeset"].max
    await _expire(sessionmaker)
    async with sessionmaker() as session:
        await limits.reconcile(session, vault, _clock())
    assert vault.sent[-1]["files_per_changeset"] == limits.DEFAULTS.files_per_changeset


def test_format_left():
    assert limits.format_left(datetime.timedelta(minutes=40)) == "40 мин"
    assert limits.format_left(datetime.timedelta(hours=2, minutes=15)) == "2 ч 15 мин"
    assert limits.format_left(datetime.timedelta(hours=3)) == "3 ч"
    assert limits.format_left(datetime.timedelta(seconds=5)) == "1 мин"


# --- Telegram ------------------------------------------------------------------


async def _world(sessionmaker) -> World:
    world = World(sessionmaker, settings())
    world.clock.set(_now())
    await world.seed()
    return world


async def test_claude_limits_off_and_on(sessionmaker):
    world = await _world(sessionmaker)
    assert "сняты" in await world.command("/claude limits off 6")
    async with sessionmaker() as session:
        assert await limits.effective(session, _clock()) == limits.MAXIMUMS
    assert "сняты" in await world.command("/claude limits")
    assert "снова твои" in await world.command("/claude limits on")
    async with sessionmaker() as session:
        assert await limits.lifted_until(session, _clock()) is None
        assert await limits.effective(session, _clock()) == limits.DEFAULTS


async def test_claude_limits_off_defaults_and_refuses_out_of_range(sessionmaker):
    world = await _world(sessionmaker)
    assert "1–24 ч" in await world.command("/claude limits off 99")
    async with sessionmaker() as session:
        assert await limits.lifted_until(session, _clock()) is None
    await world.command("/claude limits off")
    async with sessionmaker() as session:
        left = await limits.lift_left(session, _clock())
    assert datetime.timedelta(hours=2, minutes=58) < left <= datetime.timedelta(hours=3)


async def test_the_lift_buttons(sessionmaker):
    world = await _world(sessionmaker)
    await world.command("/claude limits")
    buttons = _buttons(world.tg_fake.sent[-1].reply_markup)
    assert f"cw:u:{limits.LIFT_DEFAULT_HOURS}" in buttons
    await world.press(f"cw:u:{limits.LIFT_DEFAULT_HOURS}")
    async with sessionmaker() as session:
        assert await limits.lifted_until(session, _clock()) is not None
    buttons = _buttons(world.tg_fake.edits[-1].reply_markup)
    assert set(buttons) == {"cw:l"}
    await world.press("cw:l")
    async with sessionmaker() as session:
        assert await limits.lifted_until(session, _clock()) is None


@pytest.mark.parametrize("data", ["cw:u:0", "cw:u:25", "cw:u:x"])
async def test_a_forged_lift_press_changes_nothing(sessionmaker, data):
    world = await _world(sessionmaker)
    await world.press(data)
    async with sessionmaker() as session:
        assert await limits.lifted_until(session, _clock()) is None


# --- the Mini App ------------------------------------------------------------------


async def _miniapp(sessionmaker, **overrides):
    await _seed(sessionmaker)
    clock = FrozenClock(_now())
    cfg = _miniapp_settings(**{"CLAUDE_ACCESS_ENABLED": True, **overrides})
    return _app(cfg, sessionmaker, clock), clock


async def _sign_in(client, clock) -> dict:
    resp = await client.post(
        "/api/miniapp/session", headers=JSON, data=json.dumps({"init_data": _init_data(auth_date=clock.now_utc())})
    )
    assert resp.status == 200
    return {"Authorization": f"Bearer {(await resp.json())['token']}", **JSON}


async def test_miniapp_lift_and_restore(sessionmaker):
    app, clock = await _miniapp(sessionmaker)
    async with TestClient(TestServer(app)) as client:
        headers = await _sign_in(client, clock)
        usage = await (await client.get("/api/usage", headers=headers)).json()
        assert usage["claude_lift"]["until"] is None
        assert usage["claude_lift"]["max_hours"] == limits.LIFT_MAX_HOURS
        resp = await client.post("/api/miniapp/claude-limits/lift", headers=headers, data=json.dumps({"hours": 6}))
        assert resp.status == 200
        assert (await resp.json())["until"] is not None
        usage = await (await client.get("/api/usage", headers=headers)).json()
        assert usage["claude_lift"]["until"] is not None
        by_key = {row["key"]: row for row in usage["claude"]}
        assert by_key["creates_per_day"]["limit"] == limits.SPECS["creates_per_day"].max
        resp = await client.post("/api/miniapp/claude-limits/restore", headers=headers, data="{}")
        assert resp.status == 200
        usage = await (await client.get("/api/usage", headers=headers)).json()
        assert usage["claude_lift"]["until"] is None
    async with sessionmaker() as session:
        assert (await session.execute(select(VaultStatus.claude_unlimited_until))).scalar_one() is None


@pytest.mark.parametrize(
    ("body", "status"),
    [({"hours": 0}, 422), ({"hours": 25}, 422), ({"hours": "3"}, 400), ({"hours": True}, 400)],
)
async def test_miniapp_lift_refuses_bad_hours(sessionmaker, body, status):
    app, clock = await _miniapp(sessionmaker)
    async with TestClient(TestServer(app)) as client:
        headers = await _sign_in(client, clock)
        resp = await client.post("/api/miniapp/claude-limits/lift", headers=headers, data=json.dumps(body))
        assert resp.status == status
    async with sessionmaker() as session:
        assert await limits.lifted_until(session, _clock()) is None


async def test_miniapp_lift_needs_a_session_and_claude(sessionmaker):
    app, clock = await _miniapp(sessionmaker, CLAUDE_ACCESS_ENABLED=False)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/miniapp/claude-limits/lift", headers=JSON, data="{}")
        assert resp.status in (401, 403)
        headers = await _sign_in(client, clock)
        resp = await client.post("/api/miniapp/claude-limits/lift", headers=headers, data="{}")
        assert resp.status == 404
        resp = await client.post("/api/miniapp/claude-limits/restore", headers=headers, data="{}")
        assert resp.status == 404
        usage = await (await client.get("/api/usage", headers=headers)).json()
        assert usage["claude_lift"] is None
