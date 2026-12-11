"""Packet sites in the Mini App (app/web/miniapp_knowledge.py, Знания →
Исследования): the overview, add, remove, «Подобрать сайты» and the
candidates' add / dismiss; a Mini App session only, 404 while research
or the switch is off, 400 on a bad body. Synthetic domains only.
"""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from app.core import packets
from app.core.clock import FrozenClock
from app.db.models import PacketCandidate, SiteSuggest, UserState
from test_miniapp import CHAT_ID, JSON, ORIGIN, START, _app, _browser_token, _settings, _sign_in
from test_miniapp_knowledge import _browser

pytestmark = pytest.mark.asyncio

ON = dict(
    RESEARCH_ENABLED=True,
    RESEARCH_SOURCES_ENABLED=True,
    PACKET_FORUMS="reddit.com",
    PACKET_REF="en.wikipedia.org",
    PACKET_GUIDES="",
)


async def _seed(sessionmaker, settings):
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=CHAT_ID, timezone="Europe/Moscow"))
        await session.commit()
    async with sessionmaker() as session:
        await packets.record_candidates(
            session, settings, packet="forums", hosts=["one.example", "two.example"],
            allowed=("reddit.com",), now=START,
        )
        await session.commit()


async def _post(client, headers, path, body=None):
    return await client.post(path, headers=headers, data=json.dumps(body or {}))


async def test_the_overview_marks_env_and_added_sites_and_lists_candidates(sessionmaker):
    settings, clock = _settings(**ON), FrozenClock(START)
    await _seed(sessionmaker, settings)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await _post(client, bearer, "/api/miniapp/research/sites/forums/add", {"domain": "Board.Example"})
        assert resp.status == 200 and (await resp.json())["domain"] == "board.example"

        body = await (await client.get("/api/miniapp/research/sites", headers=bearer)).json()
        forums = next(p for p in body["packets"] if p["name"] == "forums")
        assert forums["domains"] == [
            {"domain": "reddit.com", "origin": "env"}, {"domain": "board.example", "origin": "add"},
        ]
        assert forums["cap"] == 30
        assert [c["domain"] for c in forums["candidates"]] == ["one.example", "two.example"]
        assert {"id", "epoch", "origin", "why", "seen"} <= set(forums["candidates"][0])
        assert next(p for p in body["packets"] if p["name"] == "guides")["cap"] == 5
        assert body["suggest"] == {"used": 0, "limit": 3}

        research = await (await client.get("/api/miniapp/research", headers=bearer)).json()
        assert research["sites"] is True


async def test_remove_add_back_and_bad_input(sessionmaker):
    settings, clock = _settings(**ON), FrozenClock(START)
    await _seed(sessionmaker, settings)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await _post(client, bearer, "/api/miniapp/research/sites/forums/remove", {"domain": "reddit.com"})
        assert resp.status == 200
        body = await (await client.get("/api/miniapp/research/sites", headers=bearer)).json()
        forums = next(p for p in body["packets"] if p["name"] == "forums")
        assert forums["domains"] == [] and forums["removed"] == ["reddit.com"]
        # The research screen no longer offers an empty packet.
        research = await (await client.get("/api/miniapp/research", headers=bearer)).json()
        assert "forums" not in research["packets"]

        resp = await _post(client, bearer, "/api/miniapp/research/sites/forums/remove", {"domain": "reddit.com"})
        assert resp.status == 409
        for bad in ({}, {"domain": 5}, {"domain": ""}, {"domain": "x" * 400}):
            assert (await _post(client, bearer, "/api/miniapp/research/sites/forums/add", bad)).status == 400
        resp = await _post(client, bearer, "/api/miniapp/research/sites/forums/add", {"domain": "web.archive.org"})
        assert resp.status == 400 and (await resp.json())["error"] == "proxy"
        resp = await _post(client, bearer, "/api/miniapp/research/sites/forums/add", {"domain": "https://a.example/x"})
        assert resp.status == 400 and (await resp.json())["error"] == "invalid"
        resp = await _post(client, bearer, "/api/miniapp/research/sites/lens/add", {"domain": "a.example"})
        assert resp.status == 404
        resp = await client.post(
            "/api/miniapp/research/sites/forums/add", headers=bearer, data="not json"
        )
        assert resp.status == 400


async def test_candidates_add_and_dismiss_with_their_epoch(sessionmaker):
    settings, clock = _settings(**ON), FrozenClock(START)
    await _seed(sessionmaker, settings)
    async with sessionmaker() as session:
        first, second = await packets.open_candidates(session, "forums")
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        base = "/api/miniapp/research/candidates"
        assert (await _post(client, bearer, f"{base}/{first.id}/add", {"epoch": "zzzzzz"})).status == 409
        assert (await _post(client, bearer, f"{base}/{first.id}/add", {})).status == 400
        assert (await _post(client, bearer, f"{base}/{first.id}/keep", {"epoch": first.epoch})).status == 404
        assert (await _post(client, bearer, f"{base}/abc/add", {"epoch": first.epoch})).status == 404
        assert (await _post(client, bearer, f"{base}/{first.id}/add", {"epoch": first.epoch})).status == 200
        assert (await _post(client, bearer, f"{base}/{first.id}/add", {"epoch": first.epoch})).status == 409
        assert (await _post(client, bearer, f"{base}/{second.id}/dismiss", {"epoch": second.epoch})).status == 200
    async with sessionmaker() as session:
        statuses = dict((await session.execute(select(PacketCandidate.domain, PacketCandidate.status))).all())
        lists = await packets.effective(session, settings)
    assert statuses == {first.domain: "added", second.domain: "dismissed"}
    assert first.domain in lists["forums"] and second.domain not in lists["forums"]


async def test_suggest_queues_a_run_and_answers_in_the_chats_words(sessionmaker):
    settings, clock = _settings(**ON), FrozenClock(START)
    await _seed(sessionmaker, settings)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await _post(client, bearer, "/api/miniapp/research/sites/ref/suggest")
        assert resp.status == 200
        assert (await resp.json())["message"] == "Подбираю сайты для ref. Пришлю, когда будут."
    async with sessionmaker() as session:
        assert (await session.execute(select(SiteSuggest.packet))).scalars().all() == ["ref"]


@pytest.mark.parametrize("off", [dict(RESEARCH_ENABLED=False), dict(RESEARCH_SOURCES_ENABLED=False)])
async def test_every_route_is_404_while_research_or_the_switch_is_off(sessionmaker, off):
    settings, clock = _settings(**{**ON, **off}), FrozenClock(START)
    await _seed(sessionmaker, _settings(**ON))
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        assert (await client.get("/api/miniapp/research/sites", headers=bearer)).status == 404
        for path in ("sites/forums/add", "sites/forums/remove", "sites/forums/suggest", "candidates/1/add"):
            resp = await _post(client, bearer, f"/api/miniapp/research/{path}", {"domain": "a.example", "epoch": "abcdef"})
            assert resp.status == 404, path
        if off.get("RESEARCH_SOURCES_ENABLED") is False:
            research = await (await client.get("/api/miniapp/research", headers=bearer)).json()
            assert research["sites"] is False


async def test_no_session_is_401_and_a_browser_session_is_403(sessionmaker):
    settings, clock = _settings(**ON), FrozenClock(START)
    await _seed(sessionmaker, settings)
    token = await _browser_token(sessionmaker, clock, settings)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        no_session = {"Sec-Fetch-Site": "same-origin", "Origin": ORIGIN}
        assert (await client.get("/api/miniapp/research/sites", headers=no_session)).status == 401
        assert (await client.get("/api/miniapp/research/sites", headers=_browser(token))).status == 403
        resp = await _post(client, _browser(token), "/api/miniapp/research/sites/forums/add", {"domain": "a.example"})
        assert resp.status == 403
    async with sessionmaker() as session:
        assert (await packets.effective(session, settings))["forums"] == ("reddit.com",)
