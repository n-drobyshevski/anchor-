"""The Telegram Mini App (app/web/miniapp.py, app/web/miniapp_api.py):
initData sign-in, bearer sessions, the CSRF exemption that only bearer
requests get, /app's frame headers, the Mini-App-only endpoints and the
403 a browser session gets from them, and the menu button.

Synthetic data only; the bot token is a test value.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from aiogram.types import MenuButtonCommands, MenuButtonWebApp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from app.config import Settings
from app.core import memory as memory_core
from app.core import memory_confirm, skills
from app.core.clock import FrozenClock
from app.db.models import Memory, MemoryCandidate, SkillDraft, UserState, WebSession
from app.tg.router import register_commands
from app.web import auth, miniapp, security
from app.web.hub import WebHub
from app.web.routes import setup_web
from app.web.sink import make_web_bot
from conftest import make_bot

pytestmark = pytest.mark.asyncio

TOKEN = "123456:MINIAPPTEST"
CHAT_ID = 4242
ORIGIN = "https://anchor.example.test"
START = datetime.datetime(2026, 12, 10, 12, 0, tzinfo=datetime.timezone.utc)
JSON = {"Content-Type": "application/json"}


def _settings(**overrides) -> Settings:
    base = dict(
        TELEGRAM_BOT_TOKEN=TOKEN,
        ALLOWED_CHAT_ID=CHAT_ID,
        PUBLIC_URL=ORIGIN,
        WEB_UI_ENABLED=True,
        MINIAPP_ENABLED=True,
        MEMORY_CONFIRM_ENABLED=True,
        SKILLS_ENABLED=True,
        RECALL_ENABLED=True,
    )
    base.update(overrides)
    return Settings(**base)


def _init_data(*, user_id=CHAT_ID, auth_date=START, token=TOKEN, extra=None) -> str:
    fields = {
        "auth_date": str(int(auth_date.timestamp())),
        "query_id": "AAHtest",
        "user": json.dumps({"id": user_id, "first_name": "T"}, separators=(",", ":")),
        **(extra or {}),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def _app(settings, sessionmaker, clock, bot=None):
    app = web.Application()
    app["settings"] = settings
    app["sessionmaker"] = sessionmaker
    app["clock"] = clock
    app["bot"] = bot or make_bot(TOKEN)[0]
    hub = WebHub()
    setup_web(app, hub=hub, web_bot=make_web_bot(TOKEN, hub))
    return app


async def _seed(sessionmaker):
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=CHAT_ID, timezone="Europe/Moscow"))
        await session.commit()


async def _sign_in(client) -> dict:
    resp = await client.post("/api/miniapp/session", headers=JSON, data=json.dumps({"init_data": _init_data()}))
    assert resp.status == 200
    body = await resp.json()
    return {"Authorization": f"Bearer {body['token']}"}


async def _browser_token(sessionmaker, clock, settings) -> str:
    async with sessionmaker() as session:
        token, _ = await auth.create_session(session, clock, settings)
    return token


# --- initData ------------------------------------------------------------


def test_verify_init_data_accepts_a_fresh_signed_one():
    settings, clock = _settings(), FrozenClock(START)
    assert miniapp.verify_init_data(_init_data(), settings=settings, clock=clock) == CHAT_ID


@pytest.mark.parametrize(
    ("init_data", "reason"),
    [
        (_init_data(token="999:OTHER"), "signature"),
        (_init_data().replace("first_name", "first_nane"), "signature"),
        (_init_data(user_id=7), "user"),
        (_init_data(auth_date=START - datetime.timedelta(hours=2)), "stale"),
        (_init_data(auth_date=START + datetime.timedelta(minutes=10)), "stale"),
        ("", "malformed"),
        ("auth_date=1&user=x", "signature"),
        (_init_data(extra={"auth_date": "soon"}), "malformed"),
        (_init_data(extra={"user": "not json"}), "malformed"),
        ("x" * 5000, "malformed"),
    ],
)
def test_verify_init_data_refuses(init_data, reason):
    with pytest.raises(miniapp.InitDataError) as exc:
        miniapp.verify_init_data(init_data, settings=_settings(), clock=FrozenClock(START))
    assert exc.value.reason == reason


async def test_session_exchanges_init_data_for_a_short_bearer_session(sessionmaker):
    clock = FrozenClock(START)
    app = _app(_settings(), sessionmaker, clock)
    async with TestClient(TestServer(app)) as client:
        # No Origin / Sec-Fetch-Site: initData is the credential.
        resp = await client.post("/api/miniapp/session", headers=JSON, data=json.dumps({"init_data": _init_data()}))
        assert resp.status == 200
        body = await resp.json()
        assert "Set-Cookie" not in resp.headers
    async with sessionmaker() as session:
        row = (await session.execute(select(WebSession))).scalar_one()
    assert row.via == auth.VIA_MINIAPP
    assert row.expires_at == START + miniapp.MINIAPP_SESSION_LIFETIME
    assert body["expires_at"] == row.expires_at.isoformat()


async def test_session_refuses_a_forged_init_data(sessionmaker, caplog):
    app = _app(_settings(), sessionmaker, FrozenClock(START))
    forged = _init_data(token="999:OTHER")
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/miniapp/session", headers=JSON, data=json.dumps({"init_data": forged}))
        assert resp.status == 401
    async with sessionmaker() as session:
        assert (await session.execute(select(WebSession))).first() is None
    assert forged not in caplog.text


async def test_session_is_rate_limited(sessionmaker):
    app = _app(_settings(), sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        for _ in range(20):
            await client.post("/api/miniapp/session", headers=JSON, data=json.dumps({"init_data": "x"}))
        resp = await client.post("/api/miniapp/session", headers=JSON, data=json.dumps({"init_data": _init_data()}))
        assert resp.status == 429


async def test_signing_in_prunes_expired_miniapp_sessions(sessionmaker):
    settings = _settings()
    async with sessionmaker() as session:
        await auth.create_session(
            session, FrozenClock(START - datetime.timedelta(days=1)), settings,
            via=auth.VIA_MINIAPP, lifetime=miniapp.MINIAPP_SESSION_LIFETIME,
        )
        await auth.create_session(session, FrozenClock(START - datetime.timedelta(days=1)), settings)
    app = _app(settings, sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        await _sign_in(client)
    async with sessionmaker() as session:
        rows = list((await session.execute(select(WebSession))).scalars())
    assert sorted(row.via for row in rows) == ["browser", "miniapp"]


async def test_miniapp_routes_absent_when_off(sessionmaker):
    app = _app(_settings(MINIAPP_ENABLED=False), sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/app")).status == 404
        resp = await client.post("/api/miniapp/session", headers=JSON, data=json.dumps({"init_data": _init_data()}))
        assert resp.status == 404


# --- bearer + CSRF ---------------------------------------------------------


async def test_bearer_reaches_existing_panels_without_fetch_metadata(sessionmaker):
    await _seed(sessionmaker)
    app = _app(_settings(), sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = await _sign_in(client)
        assert (await client.get("/api/state", headers=bearer)).status == 200
        resp = await client.post("/api/state/intensity", headers={**bearer, **JSON}, data=json.dumps({"value": 4}))
        assert resp.status == 200


async def test_a_bad_bearer_never_falls_back_to_the_cookie(sessionmaker):
    await _seed(sessionmaker)
    settings, clock = _settings(), FrozenClock(START)
    token = await _browser_token(sessionmaker, clock, settings)
    app = _app(settings, sessionmaker, clock)
    async with TestClient(TestServer(app)) as client:
        headers = {"Authorization": "Basic nope", "Cookie": f"{auth.SESSION_COOKIE}={token}", **JSON}
        resp = await client.post("/api/state/intensity", headers=headers, data=json.dumps({"value": 4}))
        assert resp.status == 401


async def test_a_cookie_write_still_needs_fetch_metadata(sessionmaker):
    await _seed(sessionmaker)
    settings, clock = _settings(), FrozenClock(START)
    token = await _browser_token(sessionmaker, clock, settings)
    app = _app(settings, sessionmaker, clock)
    async with TestClient(TestServer(app)) as client:
        headers = {"Cookie": f"{auth.SESSION_COOKIE}={token}", **JSON}
        resp = await client.post("/api/state/intensity", headers=headers, data=json.dumps({"value": 4}))
        assert resp.status == 403


async def test_bearer_post_still_needs_json(sessionmaker):
    await _seed(sessionmaker)
    app = _app(_settings(), sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = await _sign_in(client)
        resp = await client.post(
            "/api/state/intensity", headers={**bearer, "Content-Type": "text/plain"}, data="value=4"
        )
        assert resp.status in (400, 415)


# --- /app headers ----------------------------------------------------------


async def test_app_page_may_be_framed_by_telegram_web_only(sessionmaker):
    app = _app(_settings(), sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/app")
        assert resp.status == 200
        csp = resp.headers["Content-Security-Policy"]
        assert "frame-ancestors https://web.telegram.org" in csp
        assert "script-src 'self'" in csp
        assert "X-Frame-Options" not in resp.headers
        assert resp.headers["Cache-Control"] == "no-store"

        index = await client.get("/")
        assert "frame-ancestors 'none'" in index.headers["Content-Security-Policy"]
        assert index.headers["X-Frame-Options"] == "DENY"


def test_miniapp_csp_only_changes_frame_ancestors():
    assert security.MINIAPP_CONTENT_SECURITY_POLICY != security.CONTENT_SECURITY_POLICY
    assert security.MINIAPP_CONTENT_SECURITY_POLICY.replace(
        "frame-ancestors https://web.telegram.org", "frame-ancestors 'none'"
    ) == security.CONTENT_SECURITY_POLICY


# --- Mini-App-only endpoints ---------------------------------------------


async def test_a_browser_session_gets_miniapp_only(sessionmaker):
    await _seed(sessionmaker)
    settings, clock = _settings(), FrozenClock(START)
    token = await _browser_token(sessionmaker, clock, settings)
    app = _app(settings, sessionmaker, clock)
    headers = {"Cookie": f"{auth.SESSION_COOKIE}={token}", "Sec-Fetch-Site": "same-origin", "Origin": ORIGIN}
    async with TestClient(TestServer(app)) as client:
        for path in ("/api/miniapp/overview", "/api/miniapp/skills", "/api/miniapp/recall?q=test"):
            resp = await client.get(path, headers=headers)
            assert resp.status == 403, path
            assert (await resp.json()) == {"error": "miniapp_only"}
        resp = await client.post("/api/miniapp/checkin/start", headers={**headers, **JSON}, data="{}")
        assert resp.status == 403
        no_session = {"Sec-Fetch-Site": "same-origin", "Origin": ORIGIN}
        assert (await client.get("/api/miniapp/overview", headers=no_session)).status == 401


async def test_flags_off_answer_off(sessionmaker):
    await _seed(sessionmaker)
    settings = _settings(MEMORY_CONFIRM_ENABLED=False, SKILLS_ENABLED=False, RECALL_ENABLED=False)
    app = _app(settings, sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = await _sign_in(client)
        for path in ("/api/miniapp/candidates", "/api/miniapp/skills", "/api/miniapp/recall?q=test"):
            resp = await client.get(path, headers=bearer)
            assert resp.status == 404, path
        overview = await (await client.get("/api/miniapp/overview", headers=bearer)).json()
        assert overview["features"] == {"recall": False, "memory_confirm": False, "skills": False, "garden": False, "research": False}
        assert overview["confirm"] is None and overview["skills"] is None


async def test_overview_shape(sessionmaker):
    await _seed(sessionmaker)
    app = _app(_settings(), sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = await _sign_in(client)
        body = await (await client.get("/api/miniapp/overview", headers=bearer)).json()
    assert body["features"] == {"recall": True, "memory_confirm": True, "skills": True, "garden": False, "research": False}
    assert body["confirm"] == {"on": False, "pending": 0}
    assert body["skills"]["max"] == 12
    assert body["access"] == {"notes": None, "library": None}
    assert [m["role"] for m in body["models"]][0] == "persona"
    assert body["quiet"] == {"start": "22:30", "end": "08:00"}
    assert set(body["checkins"]) == {"morning", "evening"}
    assert all(len(value) == 5 and value[2] == ":" for value in body["checkins"].values())


async def _hold(sessionmaker, settings, clock, text):
    async with sessionmaker() as session:
        return await memory_confirm.hold(
            session, settings, clock, kind="preference", text=text, confidence=0.9, supersedes_id=None
        )


async def test_candidates_decided_from_the_miniapp(sessionmaker):
    await _seed(sessionmaker)
    settings, clock = _settings(), FrozenClock(START)
    first = await _hold(sessionmaker, settings, clock, "Пьёт кофе без сахара")
    second = await _hold(sessionmaker, settings, clock, "Бегает по субботам")
    third = await _hold(sessionmaker, settings, clock, "Читает перед сном")
    app = _app(settings, sessionmaker, clock)
    async with TestClient(TestServer(app)) as client:
        bearer = {**(await _sign_in(client)), **JSON}
        listed = await (await client.get("/api/miniapp/candidates", headers=bearer)).json()
        assert [c["id"] for c in listed["candidates"]] == [first.id, second.id, third.id]

        resp = await client.post(f"/api/miniapp/candidates/{first.id}/accept", headers=bearer, data="{}")
        assert (await resp.json())["outcome"] == "accepted"
        again = await client.post(f"/api/miniapp/candidates/{first.id}/reject", headers=bearer, data="{}")
        assert again.status == 409

        resp = await client.post(f"/api/miniapp/candidates/{second.id}/reject", headers=bearer, data="{}")
        assert (await resp.json())["outcome"] == "rejected"
        resp = await client.post("/api/miniapp/candidates/all/accept", headers=bearer, data="{}")
        assert (await resp.json()) == {"decided": 1}
    async with sessionmaker() as session:
        texts = {m.text for m in (await session.execute(select(Memory))).scalars()}
        states = {c.id: c.state for c in (await session.execute(select(MemoryCandidate))).scalars()}
    assert texts == {"Пьёт кофе без сахара", "Читает перед сном"}
    assert states == {first.id: "accepted", second.id: "rejected", third.id: "accepted"}


async def test_confirm_switch(sessionmaker):
    await _seed(sessionmaker)
    settings = _settings()
    app = _app(settings, sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = {**(await _sign_in(client)), **JSON}
        resp = await client.post("/api/miniapp/confirm", headers=bearer, data=json.dumps({"on": True}))
        assert (await resp.json()) == {"on": True}
        assert (await client.post("/api/miniapp/confirm", headers=bearer, data=json.dumps({"on": 1}))).status == 400
    async with sessionmaker() as session:
        assert await memory_confirm.confirming(session, settings)


async def _draft(sessionmaker, text, state=skills.PROPOSED):
    async with sessionmaker() as session:
        decided = None if state == skills.PROPOSED else START
        row = SkillDraft(text=text, state=state, created_at=START, decided_at=decided, evidence_scene_ids=[])
        session.add(row)
        await session.commit()
        return row.id


SKILL_TEXT = "Когда не могу начать — ставлю таймер на 10 минут: начать легче, чем закончить."


async def test_skills_adopt_decline_forget_restore(sessionmaker):
    await _seed(sessionmaker)
    settings, clock = _settings(), FrozenClock(START)
    adopt_id = await _draft(sessionmaker, SKILL_TEXT)
    decline_id = await _draft(sessionmaker, "Когда устал — гуляю 15 минут: голова проясняется после.")
    app = _app(settings, sessionmaker, clock)
    async with TestClient(TestServer(app)) as client:
        bearer = {**(await _sign_in(client)), **JSON}
        listed = await (await client.get("/api/miniapp/skills", headers=bearer)).json()
        assert [d["id"] for d in listed["drafts"]] == [adopt_id, decline_id]

        resp = await client.post(f"/api/miniapp/skills/drafts/{adopt_id}/adopt", headers=bearer, data="{}")
        adopted = await resp.json()
        assert adopted["outcome"] == "adopted"
        resp = await client.post(f"/api/miniapp/skills/drafts/{adopt_id}/adopt", headers=bearer, data="{}")
        assert resp.status == 409

        resp = await client.post(f"/api/miniapp/skills/drafts/{decline_id}/decline", headers=bearer, data="{}")
        assert (await resp.json())["outcome"] == "declined"

        resp = await client.post(f"/api/miniapp/skills/{adopted['memory_id']}/forget", headers=bearer, data="{}")
        assert resp.status == 200
        resp = await client.post(f"/api/miniapp/skills/{adopted['memory_id']}/forget", headers=bearer, data="{}")
        assert resp.status == 409

        retired_id = await _draft(sessionmaker, SKILL_TEXT, state=skills.RETIRED)
        resp = await client.post(f"/api/miniapp/skills/retired/{retired_id}/restore", headers=bearer, data="{}")
        assert (await resp.json())["outcome"] == "adopted"
    async with sessionmaker() as session:
        active = await skills.active_skills(session)
    assert [row.text for row in active] == [SKILL_TEXT]


async def test_skill_adopt_with_an_edit_that_fails_the_check(sessionmaker):
    await _seed(sessionmaker)
    draft_id = await _draft(sessionmaker, SKILL_TEXT)
    app = _app(_settings(), sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = {**(await _sign_in(client)), **JSON}
        resp = await client.post(
            f"/api/miniapp/skills/drafts/{draft_id}/adopt", headers=bearer, data=json.dumps({"text": "x" * (skills.TEXT_MAX + 1)})
        )
        assert resp.status == 400
        assert (await resp.json())["error"] == "refused"


async def test_recall(sessionmaker):
    await _seed(sessionmaker)
    app = _app(_settings(), sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = await _sign_in(client)
        body = await (await client.get("/api/miniapp/recall?q=a", headers=bearer)).json()
        assert body == {"searchable": False, "scenes": []}
        body = await (await client.get("/api/miniapp/recall?q=отпуск", headers=bearer)).json()
        assert body == {"searchable": True, "scenes": []}
        assert (await client.get("/api/miniapp/recall?q=" + "x" * 201, headers=bearer)).status == 400


async def test_extend_only_an_open_window(sessionmaker):
    await _seed(sessionmaker)
    settings = _settings(VAULT_MODE="status", VAULT_API_TOKEN="t" * 32)
    clock = FrozenClock(START)
    app = _app(settings, sessionmaker, clock)
    async with TestClient(TestServer(app)) as client:
        bearer = {**(await _sign_in(client)), **JSON}
        resp = await client.post("/api/miniapp/access/notes/extend", headers=bearer, data="{}")
        assert resp.status == 409
        assert (await resp.json()) == {"error": "closed"}
        async with sessionmaker() as session:
            state = await session.get(UserState, 1)
            state.notes_consent = True
            state.notes_consent_until = START + datetime.timedelta(days=1)
            await session.commit()
        resp = await client.post("/api/miniapp/access/notes/extend", headers=bearer, data="{}")
        assert resp.status == 200
        body = await resp.json()
        assert body["access"]["notes"]["on"] is True
        assert datetime.datetime.fromisoformat(body["until"]) > START + datetime.timedelta(days=1)
        assert (await client.post("/api/miniapp/access/library/extend", headers=bearer, data="{}")).status == 404
        assert (await client.post("/api/miniapp/access/other/extend", headers=bearer, data="{}")).status == 404


async def test_close_a_window_from_the_miniapp(sessionmaker):
    await _seed(sessionmaker)
    settings = _settings(VAULT_MODE="status", VAULT_API_TOKEN="t" * 32)
    clock = FrozenClock(START)
    async with sessionmaker() as session:
        state = await session.get(UserState, 1)
        state.notes_consent = True
        state.notes_consent_until = START + datetime.timedelta(days=5)
        await session.commit()
    app = _app(settings, sessionmaker, clock)
    async with TestClient(TestServer(app)) as client:
        bearer = {**(await _sign_in(client)), **JSON}
        resp = await client.post("/api/miniapp/access/notes/close", headers=bearer, data="{}")
        assert resp.status == 200
        assert (await resp.json())["access"]["notes"] == {"on": False, "until": None}
        # Closing again is harmless; extending a closed one is still refused.
        assert (await client.post("/api/miniapp/access/notes/close", headers=bearer, data="{}")).status == 200
        assert (await client.post("/api/miniapp/access/notes/extend", headers=bearer, data="{}")).status == 409
        assert (await client.post("/api/miniapp/access/library/close", headers=bearer, data="{}")).status == 404
        assert (await client.post("/api/miniapp/access/other/close", headers=bearer, data="{}")).status == 404
    async with sessionmaker() as session:
        state = await session.get(UserState, 1)
        assert state.notes_consent is False and state.notes_consent_until is None


async def test_close_is_miniapp_only(sessionmaker):
    await _seed(sessionmaker)
    settings, clock = _settings(VAULT_MODE="status", VAULT_API_TOKEN="t" * 32), FrozenClock(START)
    token = await _browser_token(sessionmaker, clock, settings)
    app = _app(settings, sessionmaker, clock)
    headers = {"Cookie": f"{auth.SESSION_COOKIE}={token}", "Sec-Fetch-Site": "same-origin", "Origin": ORIGIN, **JSON}
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/miniapp/access/notes/close", headers=headers, data="{}")
        assert resp.status == 403


async def test_checkin_start_asks_in_telegram(sessionmaker):
    await _seed(sessionmaker)
    bot, fake = make_bot(TOKEN)
    app = _app(_settings(), sessionmaker, FrozenClock(START), bot)
    async with TestClient(TestServer(app)) as client:
        bearer = {**(await _sign_in(client)), **JSON}
        resp = await client.post("/api/miniapp/checkin/start", headers=bearer, data="{}")
        assert resp.status == 200
    assert len(fake.sent) == 1
    assert fake.sent[0].chat_id == CHAT_ID


# --- menu button -----------------------------------------------------------


async def test_register_commands_sets_the_miniapp_button():
    bot = AsyncMock()
    await register_commands(bot, web_ui_enabled=True, miniapp_url=ORIGIN + "/app")
    button = bot.set_chat_menu_button.await_args.kwargs["menu_button"]
    assert isinstance(button, MenuButtonWebApp)
    assert button.web_app.url == ORIGIN + "/app"


async def test_register_commands_resets_the_button_when_off():
    bot = AsyncMock()
    await register_commands(bot, web_ui_enabled=True)
    assert isinstance(bot.set_chat_menu_button.await_args.kwargs["menu_button"], MenuButtonCommands)


async def test_a_menu_button_failure_does_not_stop_startup():
    bot = AsyncMock()
    bot.set_chat_menu_button.side_effect = RuntimeError("telegram down")
    await register_commands(bot, miniapp_url=ORIGIN + "/app")
    bot.set_my_commands.assert_awaited_once()


def test_miniapp_needs_the_web_ui():
    from app.config import check_runtime_settings

    with pytest.raises(SystemExit):
        check_runtime_settings(_settings(WEB_UI_ENABLED=False))


async def test_memory_rows_untouched_by_a_browser_list(sessionmaker):
    """The existing GET /api/memories works with a bearer as well."""
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        await memory_core.write_memory(session, kind="identity", text="Живёт в Казани", source="user")
    app = _app(_settings(), sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = await _sign_in(client)
        body = await (await client.get("/api/memories", headers=bearer)).json()
    assert [item["text"] for item in body["items"]] == ["Живёт в Казани"]


# --- models ----------------------------------------------------------------


@pytest.fixture()
def installed_resolver(sessionmaker):
    from app.llm import anthropic_api
    from app.llm import models as llm_models

    settings = _settings()
    resolver = llm_models.ModelResolver(settings, sessionmaker)
    llm_models.install(resolver)
    yield settings, resolver
    llm_models.install(None)
    anthropic_api.install(None)


async def test_models_list_switch_and_reset(sessionmaker, installed_resolver):
    from app.llm import catalog

    settings, resolver = installed_resolver
    await _seed(sessionmaker)
    # The default list has one prose pick, which cheap already runs on;
    # a second one makes the switch a real change.
    settings = settings.model_copy(
        update={"MODEL_CHOICES": (*settings.MODEL_CHOICES, "vendor/other-prose|Other|prose")}
    )
    pick = "vendor/other-prose"
    assert pick in [c.id for c in catalog.choices_for("cheap", settings)]
    app = _app(settings, sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = await _sign_in(client)
        body = await (await client.get("/api/miniapp/models", headers=bearer)).json()
        assert body["editable"] is True and body["anthropic"] is False
        cheap = next(r for r in body["roles"] if r["role"] == "cheap")
        assert pick in [c["id"] for c in cheap["choices"]]
        assert cheap["overridden"] is False
        assert not any(c["route"] == "anthropic" for r in body["roles"] for c in r["choices"])

        resp = await client.post("/api/miniapp/models/cheap", headers={**bearer, **JSON}, data=json.dumps({"model": pick}))
        assert resp.status == 200
        assert (await resp.json()) == {"model": pick, "changed": True}
        assert resolver.effective("cheap") == pick and resolver.overridden("cheap")

        resp = await client.post("/api/miniapp/models/cheap/reset", headers={**bearer, **JSON}, data="{}")
        assert resp.status == 200
        assert resolver.overridden("cheap") is False

        # Only the offered list: a custom id stays a chat prompt.
        resp = await client.post(
            "/api/miniapp/models/cheap", headers={**bearer, **JSON}, data=json.dumps({"model": "vendor/custom"})
        )
        assert (resp.status, (await resp.json())["error"]) == (400, "not_offered")
        assert (await client.post("/api/miniapp/models/nobody", headers={**bearer, **JSON}, data="{}")).status == 404


async def test_models_refusal_comes_back_with_its_text(sessionmaker, installed_resolver):
    from app.llm import catalog

    settings, resolver = installed_resolver
    await _seed(sessionmaker)
    judge_pick = catalog.choices_for("judge", settings)[0].id
    await resolver.set("persona", judge_pick)
    app = _app(settings, sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = await _sign_in(client)
        resp = await client.post(
            "/api/miniapp/models/judge", headers={**bearer, **JSON}, data=json.dumps({"model": judge_pick})
        )
        body = await resp.json()
    assert resp.status == 409
    assert body == {
        "error": "judge_equals_persona",
        "message": catalog.REFUSALS["judge_equals_persona"],
    }


async def test_models_offer_claude_once_the_anthropic_route_is_connected(sessionmaker, installed_resolver):
    from app.llm import anthropic_api

    settings, resolver = installed_resolver
    await _seed(sessionmaker)
    anthropic_api.install(anthropic_api.AnthropicBackend("test-key"))
    app = _app(settings, sessionmaker, FrozenClock(START))
    async with TestClient(TestServer(app)) as client:
        bearer = await _sign_in(client)
        body = await (await client.get("/api/miniapp/models", headers=bearer)).json()
        assert body["anthropic"] is True
        persona = next(r for r in body["roles"] if r["role"] == "persona")
        claude = [c for c in persona["choices"] if c["route"] == "anthropic"]
        assert [c["id"] for c in claude] == list(anthropic_api.MODELS)
        assert claude[0]["price_in"] == "4" and claude[0]["price_out"] == "20"
        shadow = next(r for r in body["roles"] if r["role"] == "welfare_shadow")
        assert not any(c["route"] == "anthropic" for c in shadow["choices"])

        sonnet = "anthropic-api/claude-sonnet-5-5"
        resp = await client.post("/api/miniapp/models/cheap", headers={**bearer, **JSON}, data=json.dumps({"model": sonnet}))
        assert resp.status == 200, await resp.text()
    assert resolver.effective("cheap") == sonnet
    assert str(resolver.override("cheap").prices.price_in) == "2.000000"


async def test_models_are_miniapp_only(sessionmaker, installed_resolver):
    settings, _resolver = installed_resolver
    await _seed(sessionmaker)
    clock = FrozenClock(START)
    token = await _browser_token(sessionmaker, clock, settings)
    app = _app(settings, sessionmaker, clock)
    headers = {"Cookie": f"{auth.SESSION_COOKIE}={token}", "Sec-Fetch-Site": "same-origin", "Origin": ORIGIN}
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/api/miniapp/models", headers=headers)).status == 403
        resp = await client.post("/api/miniapp/models/cheap", headers={**headers, **JSON}, data=json.dumps({"model": "x/y"}))
        assert resp.status == 403
