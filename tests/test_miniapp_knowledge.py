"""The Mini App's Знания tab (app/web/miniapp_knowledge.py): the lens
garden and research, for a Mini App session only.

- Сад: the list (only a sent run's gaps can be decided), «сделал» and
  «не нужно» with a stale second tap, «исследовать» enqueuing a lens
  study and spending the day's quota, the switches (404 `off`), and a
  browser session's 403;
- Исследования: the overview's shape, adding and retiring a topic, a
  bad body, /read refusing a bad URL in the chat's own words, deciding
  a pending card, and a browser session's 403.

All notes, topics and cards are synthetic.
"""

from __future__ import annotations

import datetime
import hashlib
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from app.core.clock import FrozenClock
from app.db.models import InterestTopic, LensGap, StudyCard, StudyClip, StudyJob, UserState
from app.vault import lens
from app.web import auth
from test_miniapp import CHAT_ID, JSON, ORIGIN, START, _app, _browser_token, _settings, _sign_in

pytestmark = pytest.mark.asyncio

EPOCH = "k3f7qa"
GARDEN = dict(
    VAULT_MODE="sync",
    VAULT_KNOWLEDGE_ENABLED=True,
    LENS_ENABLED=True,
    LENS_GARDEN_ENABLED=True,
)
RESEARCH = dict(RESEARCH_ENABLED=True, IDLE_ENABLED=True)


def _sig(*parts: str) -> str:
    return hashlib.sha256("|".join(("v1",) + parts).encode("utf-8")).hexdigest()


def _gap(titles, *, kind="link", title=None) -> lens.NewGap:
    return lens.NewGap(
        kind=kind,
        note_ids=tuple(range(1, len(titles) + 1)),
        titles=tuple(titles),
        title=title,
        detail="Синтетическая деталь.",
        signature=_sig(kind, *(titles if title is None else (title,))),
        recheck={"titles": list(titles)},
    )


async def _seed(sessionmaker, *, sent=True) -> list[int]:
    """A user, and a garden run with a `link` and a `missing_note` gap;
    marked sent unless `sent` is False."""
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=CHAT_ID, timezone="Europe/Moscow", vault_epoch=EPOCH))
        await session.flush()
        record = await lens.record_garden(
            session,
            idle_run_id=None,
            iso_week="2026-W50",
            version_id=None,
            findings={},
            resolved_ids=(),
            reopened_ids=(),
            new=[_gap(("Альфа", "Бета")), _gap(("Гамма",), kind="missing_note", title="Дельта")],
            now=START,
        )
        if sent:
            await lens.mark_run_sent(session, record.run_id, 777, now=START)
        await session.commit()
    async with sessionmaker() as session:
        return list((await session.execute(select(LensGap.id).order_by(LensGap.id))).scalars())


async def _status(sessionmaker, gap_id: int) -> str:
    async with sessionmaker() as session:
        return (await session.get(LensGap, gap_id)).status


def _browser(token: str) -> dict:
    return {
        "Cookie": f"{auth.SESSION_COOKIE}={token}",
        "Sec-Fetch-Site": "same-origin",
        "Origin": ORIGIN,
        **JSON,
    }


# --- Сад ---------------------------------------------------------------------


async def test_garden_lists_a_sent_run_and_decides_its_gaps(sessionmaker):
    link, missing = await _seed(sessionmaker)
    settings, clock = _settings(**GARDEN), FrozenClock(START)
    app = _app(settings, sessionmaker, clock)
    async with TestClient(TestServer(app)) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await client.get("/api/miniapp/garden", headers=bearer)
        assert resp.status == 200
        body = await resp.json()
        assert body["week"] == "2026-W50" and body["open"] == 2
        assert body["research_on"] is False
        gaps = {g["id"]: g for g in body["gaps"]}
        assert gaps[link]["titles"] == ["Альфа", "Бета"]
        assert gaps[link]["can_decide"] is True and gaps[link]["can_research"] is False
        assert gaps[missing]["title"] == "Дельта"
        assert gaps[missing]["kind_label"]

        resp = await client.post(f"/api/miniapp/garden/gaps/{link}/done", headers=bearer, data="{}")
        assert resp.status == 200 and (await resp.json())["message"]
        assert await _status(sessionmaker, link) == "done"
        # The same tap again is stale, like a second press in Telegram.
        resp = await client.post(f"/api/miniapp/garden/gaps/{link}/dismiss", headers=bearer, data="{}")
        assert resp.status == 409 and (await resp.json()) == {"error": "stale"}

        resp = await client.post(f"/api/miniapp/garden/gaps/{missing}/dismiss", headers=bearer, data="{}")
        assert resp.status == 200
        assert await _status(sessionmaker, missing) == "dismissed"

        # Research is off here: the action is 404 `off`, not a quota spent.
        resp = await client.post(f"/api/miniapp/garden/gaps/{missing}/research", headers=bearer, data="{}")
        assert resp.status == 404
        assert (await client.post(f"/api/miniapp/garden/gaps/{link}/other", headers=bearer, data="{}")).status == 404


async def test_an_unsent_run_cannot_be_decided(sessionmaker):
    link, _missing = await _seed(sessionmaker, sent=False)
    settings, clock = _settings(**GARDEN), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        body = await (await client.get("/api/miniapp/garden", headers=bearer)).json()
        assert all(g["can_decide"] is False for g in body["gaps"])
        resp = await client.post(f"/api/miniapp/garden/gaps/{link}/done", headers=bearer, data="{}")
        assert resp.status == 409
    assert await _status(sessionmaker, link) == "open"


async def test_research_enqueues_a_lens_study_once(sessionmaker):
    link, missing = await _seed(sessionmaker)
    settings, clock = _settings(**GARDEN, **RESEARCH), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        body = await (await client.get("/api/miniapp/garden", headers=bearer)).json()
        gaps = {g["id"]: g for g in body["gaps"]}
        assert body["research_on"] is True
        assert body["research_left"] == settings.RESEARCH_JOBS_PER_DAY
        assert gaps[missing]["can_research"] is True
        assert gaps[link]["can_research"] is False  # a link is not researchable

        resp = await client.post(f"/api/miniapp/garden/gaps/{missing}/research", headers=bearer, data="{}")
        assert resp.status == 200, await resp.text()
        gaps = {g["id"]: g for g in (await (await client.get("/api/miniapp/garden", headers=bearer)).json())["gaps"]}
        assert gaps[missing]["can_research"] is False
        assert gaps[missing]["research"] == "running"
        # A second tap does not enqueue a second job.
        resp = await client.post(f"/api/miniapp/garden/gaps/{missing}/research", headers=bearer, data="{}")
        assert resp.status == 409
    async with sessionmaker() as session:
        jobs = (await session.execute(select(StudyJob).where(StudyJob.lens_gap_id == missing))).scalars().all()
    assert len(jobs) == 1


async def test_research_refuses_past_the_days_quota(sessionmaker):
    _link, missing = await _seed(sessionmaker)
    settings = _settings(**GARDEN, **RESEARCH, RESEARCH_JOBS_PER_DAY=0)
    clock = FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await client.post(f"/api/miniapp/garden/gaps/{missing}/research", headers=bearer, data="{}")
        assert resp.status == 409
        body = await resp.json()
        assert body["error"] == "refused" and body["message"]
    assert await _status(sessionmaker, missing) == "open"
    async with sessionmaker() as session:
        assert (await session.execute(select(StudyJob))).first() is None


async def test_garden_is_off_without_its_switches(sessionmaker):
    await _seed(sessionmaker)
    settings, clock = _settings(), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await client.get("/api/miniapp/garden", headers=bearer)
        assert resp.status == 404 and (await resp.json()) == {"error": "off"}
        assert (await client.post("/api/miniapp/garden/now", headers=bearer, data="{}")).status == 404
        overview = await (await client.get("/api/miniapp/overview", headers=bearer)).json()
        assert overview["features"]["garden"] is False


async def test_garden_and_research_refuse_a_browser_session(sessionmaker):
    link, _missing = await _seed(sessionmaker)
    settings, clock = _settings(**GARDEN, **RESEARCH), FrozenClock(START)
    token = await _browser_token(sessionmaker, clock, settings)
    headers = _browser(token)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        for method, path in (
            ("GET", "/api/miniapp/garden"),
            ("POST", "/api/miniapp/garden/now"),
            ("POST", f"/api/miniapp/garden/gaps/{link}/done"),
            ("GET", "/api/miniapp/research"),
            ("POST", "/api/miniapp/research/topics"),
            ("POST", "/api/miniapp/research/run"),
            ("POST", "/api/miniapp/research/read"),
        ):
            resp = await client.request(method, path, headers=headers, data="{}")
            assert resp.status == 403, path
            assert (await resp.json()) == {"error": "miniapp_only"}
    assert await _status(sessionmaker, link) == "open"


# --- Исследования ------------------------------------------------------------


async def _seed_user(sessionmaker):
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=CHAT_ID, timezone="Europe/Moscow", vault_epoch=EPOCH))
        await session.commit()


async def _seed_card(sessionmaker) -> int:
    async with sessionmaker() as session:
        job = StudyJob(kind="read", local_date=datetime.date(2026, 12, 9), status="done")
        session.add(job)
        await session.flush()
        clip = StudyClip(job_id=job.id, url="https://example.com/a", domain="example.com", text="текст")
        session.add(clip)
        await session.flush()
        card = StudyCard(
            job_id=job.id,
            clip_id=clip.id,
            kind="technique",
            text="Синтетический приём.",
            quote="Синтетическая цитата.",
            source_url=clip.url,
            risk_model="low",
            risk_rules="low",
            risk_final="low",
            status="pending",
        )
        session.add(card)
        await session.commit()
        return card.id


async def test_research_overview_topics_and_cards(sessionmaker):
    await _seed_user(sessionmaker)
    card_id = await _seed_card(sessionmaker)
    settings, clock = _settings(RESEARCH_ENABLED=True), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await client.get("/api/miniapp/research", headers=bearer)
        assert resp.status == 200
        body = await resp.json()
        # The seeded read ran yesterday, so today's quota is untouched.
        assert body["quotas"]["read"] == {"used": 0, "limit": settings.RESEARCH_READS_PER_DAY}
        assert "forums" in body["packets"] and "guides" not in body["packets"]
        assert body["topics"] == [] and body["topics_max"] >= 1
        assert [c["id"] for c in body["cards"]] == [card_id]
        assert body["cards"][0]["domain"] == "example.com"
        assert body["jobs"][0]["kind"] == "read" and body["jobs"][0]["cards"] == 1

        resp = await client.post(
            "/api/miniapp/research/topics", headers=bearer, data=json.dumps({"packet": "forums", "text": "сон"})
        )
        assert resp.status == 200 and (await resp.json())["message"]
        topics = (await (await client.get("/api/miniapp/research", headers=bearer)).json())["topics"]
        assert [t["text"] for t in topics] == ["сон"]
        topic_id = topics[0]["id"]

        # A body without text, and an unknown action, change nothing.
        resp = await client.post("/api/miniapp/research/topics", headers=bearer, data=json.dumps({"packet": "forums"}))
        assert resp.status == 400
        assert (await client.post(f"/api/miniapp/research/cards/{card_id}/other", headers=bearer, data="{}")).status == 404

        resp = await client.post(f"/api/miniapp/research/topics/{topic_id}/retire", headers=bearer, data="{}")
        assert resp.status == 200
        resp = await client.post(f"/api/miniapp/research/topics/{topic_id}/retire", headers=bearer, data="{}")
        assert resp.status == 409

        resp = await client.post(f"/api/miniapp/research/cards/{card_id}/reject", headers=bearer, data="{}")
        assert resp.status == 200
        body = await (await client.get("/api/miniapp/research", headers=bearer)).json()
        assert body["cards"] == [] and body["cards_total"] == 0
    async with sessionmaker() as session:
        assert (await session.get(StudyCard, card_id)).status == "rejected"
        topic = await session.get(InterestTopic, topic_id)
        assert topic.active is False


async def test_read_refuses_a_bad_url_in_the_chats_words(sessionmaker):
    await _seed_user(sessionmaker)
    settings, clock = _settings(RESEARCH_ENABLED=True), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await client.post("/api/miniapp/research/read", headers=bearer, data=json.dumps({"url": "не ссылка"}))
        assert resp.status == 200
        assert (await resp.json())["message"]
        assert (await client.post("/api/miniapp/research/read", headers=bearer, data="{}")).status == 400
    async with sessionmaker() as session:
        assert (await session.execute(select(StudyJob))).first() is None


async def test_research_is_off_without_its_flag(sessionmaker):
    await _seed_user(sessionmaker)
    settings, clock = _settings(), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await client.get("/api/miniapp/research", headers=bearer)
        assert resp.status == 404 and (await resp.json()) == {"error": "off"}
        resp = await client.post("/api/miniapp/research/run", headers=bearer, data="{}")
        assert resp.status == 404


# --- L6a: «Применить» -------------------------------------------------------------

APPLY = dict(LENS_APPLY_ENABLED=True, LENS_APPLY_PER_DAY=2)


@pytest.fixture
def fake_vault(monkeypatch):
    from app.vault.client import VaultClient
    from tests.vault_fake import FakeVault

    fake = FakeVault()
    monkeypatch.setattr(VaultClient, "from_settings", classmethod(lambda cls, settings: fake))
    return fake


async def _seed_link(sessionmaker, vault) -> dict:
    """test_lens_assist's garden (two lens notes, a link gap, sent), for
    this file's user."""
    from sqlalchemy import update

    from tests.test_lens_assist import seed

    ids = await seed(sessionmaker, vault)
    async with sessionmaker() as session:
        await session.execute(update(UserState).values(chat_id=CHAT_ID))
        await session.commit()
    return ids


async def _run_job(sessionmaker, settings, clock, gap_id: int) -> None:
    from app.core import lens_assist
    from app.db.models import LensGapDraft
    from tests.test_lens_assist import provider

    async with sessionmaker() as session:
        draft_id = (
            await session.execute(select(LensGapDraft.id).where(LensGapDraft.gap_id == gap_id))
        ).scalar_one()
        await lens_assist.run_job(
            session, settings, clock, draft_id=draft_id, timezone="Europe/Paris", provider=provider()
        )


async def test_apply_asks_writes_and_closes_the_telegram_card(sessionmaker, fake_vault, monkeypatch):
    from app.tg import garden as garden_ui
    from tests.test_lens_assist import EPOCH as SEED_EPOCH, LINE

    assert SEED_EPOCH == EPOCH
    closed: list[int] = []

    async def close(sessionmaker_, bot, gap_id):
        closed.append(gap_id)

    monkeypatch.setattr(garden_ui, "close_assist_card", close)
    ids = await _seed_link(sessionmaker, fake_vault)
    settings, clock = _settings(**GARDEN, **APPLY), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        body = await (await client.get("/api/miniapp/garden", headers=bearer)).json()
        assert body["apply_on"] is True and body["apply_left"] == 2
        gaps = {g["id"]: g for g in body["gaps"]}
        assert gaps[ids["link"]]["can_apply"] is True and gaps[ids["link"]]["assist"] is None
        assert gaps[ids["missing"]]["can_apply"] is False

        resp = await client.post(f"/api/miniapp/garden/gaps/{ids['link']}/apply", headers=bearer, data="{}")
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["message"] == garden_ui.APPLY_ANSWER
        gaps = {g["id"]: g for g in (await (await client.get("/api/miniapp/garden", headers=bearer)).json())["gaps"]}
        gap = gaps[ids["link"]]
        assert gap["can_apply"] is False and gap["assist"]["status"] == "queued"
        resp = await client.post(f"/api/miniapp/garden/gaps/{ids['link']}/apply", headers=bearer, data="{}")
        assert resp.status == 409 and (await resp.json())["message"] == garden_ui.APPLY_REFUSALS["busy"]

        await _run_job(sessionmaker, settings, clock, ids["link"])
        body = await (await client.get("/api/miniapp/garden", headers=bearer)).json()
        assert body["apply_left"] == 1
        gap = {g["id"]: g for g in body["gaps"]}[ids["link"]]
        assert gap["assist"] == {
            "kind": "link", "status": "ready", "text": LINE, "error": None, "can_write": True,
        }

        resp = await client.post(f"/api/miniapp/garden/gaps/{ids['link']}/write", headers=bearer, data="{}")
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["message"] == garden_ui.WRITTEN_ANSWER
        assert f"\n\n[[Beer]] — {LINE}\n" in fake_vault.notes[ids["paths"][0]][1]
        assert closed == [ids["link"]]
        assert await _status(sessionmaker, ids["link"]) == "done"
        resp = await client.post(f"/api/miniapp/garden/gaps/{ids['link']}/write", headers=bearer, data="{}")
        assert resp.status == 409 and (await resp.json()) == {"error": "stale"}


async def test_discard_and_a_changed_note(sessionmaker, fake_vault, monkeypatch):
    from app.tg import garden as garden_ui

    async def close(*_args):
        return None

    monkeypatch.setattr(garden_ui, "close_assist_card", close)
    ids = await _seed_link(sessionmaker, fake_vault)
    settings, clock = _settings(**GARDEN, **APPLY), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        url = f"/api/miniapp/garden/gaps/{ids['link']}"
        assert (await client.post(f"{url}/apply", headers=bearer, data="{}")).status == 200
        await _run_job(sessionmaker, settings, clock, ids["link"])
        resp = await client.post(f"{url}/discard", headers=bearer, data="{}")
        assert resp.status == 200 and (await resp.json())["message"] == garden_ui.DISMISSED_ANSWER
        assert fake_vault.link_posts == []

        assert (await client.post(f"{url}/apply", headers=bearer, data="{}")).status == 200
        async with sessionmaker() as session:
            from app.db.models import LensGapDraft

            await session.execute(
                LensGapDraft.__table__.delete().where(LensGapDraft.status == "declined")
            )
            await session.commit()
        await _run_job(sessionmaker, settings, clock, ids["link"])
        fake_vault.notes[ids["paths"][1]] = ("lens", "Правка с телефона.\n")
        resp = await client.post(f"{url}/write", headers=bearer, data="{}")
        assert resp.status == 409
        assert (await resp.json())["message"].startswith(garden_ui.CHANGED_ANSWER)


async def test_apply_is_off_without_its_switch(sessionmaker, fake_vault):
    ids = await _seed_link(sessionmaker, fake_vault)
    settings, clock = _settings(**GARDEN), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        body = await (await client.get("/api/miniapp/garden", headers=bearer)).json()
        assert body["apply_on"] is False
        assert all(g["can_apply"] is False for g in body["gaps"])
        resp = await client.post(f"/api/miniapp/garden/gaps/{ids['link']}/apply", headers=bearer, data="{}")
        assert resp.status == 404


async def test_write_while_the_switch_is_off_writes_nothing(sessionmaker, fake_vault, monkeypatch):
    from app.tg import garden as garden_ui

    closed: list[int] = []

    async def close(sessionmaker_, bot, gap_id):
        closed.append(gap_id)

    monkeypatch.setattr(garden_ui, "close_assist_card", close)
    ids = await _seed_link(sessionmaker, fake_vault)
    on, clock = _settings(**GARDEN, **APPLY), FrozenClock(START)
    async with TestClient(TestServer(_app(on, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        assert (await client.post(f"/api/miniapp/garden/gaps/{ids['link']}/apply", headers=bearer, data="{}")).status == 200
    await _run_job(sessionmaker, on, clock, ids["link"])
    # The owner turns «применить» off while the line waits for its confirm.
    off = _settings(**GARDEN)
    async with TestClient(TestServer(_app(off, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        gap = {g["id"]: g for g in (await (await client.get("/api/miniapp/garden", headers=bearer)).json())["gaps"]}[ids["link"]]
        assert gap["assist"]["status"] == "ready" and gap["assist"]["can_write"] is False
        resp = await client.post(f"/api/miniapp/garden/gaps/{ids['link']}/write", headers=bearer, data="{}")
        assert resp.status == 409
        assert (await resp.json())["message"] == garden_ui.OFF_ANSWER
    assert fake_vault.link_posts == [] and closed == []
    assert await _status(sessionmaker, ids["link"]) == "open"
    # Back on: the same draft writes.
    async with TestClient(TestServer(_app(on, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        resp = await client.post(f"/api/miniapp/garden/gaps/{ids['link']}/write", headers=bearer, data="{}")
        assert resp.status == 200, await resp.text()
    assert len(fake_vault.link_posts) == 1


async def test_apply_refuses_a_browser_session(sessionmaker, fake_vault):
    ids = await _seed_link(sessionmaker, fake_vault)
    settings, clock = _settings(**GARDEN, **APPLY), FrozenClock(START)
    token = await _browser_token(sessionmaker, clock, settings)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        for action in ("apply", "write", "discard"):
            resp = await client.post(
                f"/api/miniapp/garden/gaps/{ids['link']}/{action}", headers=_browser(token), data="{}"
            )
            assert resp.status == 403


# --- L6a: «Проверить» and «Набросать» ----------------------------------------------------

DRAFT = {"LENS_DRAFT_ENABLED": True, "LENS_DRAFT_PER_DAY": 2}


async def _run_draft_job(sessionmaker, settings, clock, gap_id: int) -> None:
    from app.core import lens_assist
    from app.db.models import LensGapDraft
    from tests.test_lens_check_draft import note_provider

    async with sessionmaker() as session:
        draft_id = (
            await session.execute(select(LensGapDraft.id).where(LensGapDraft.gap_id == gap_id))
        ).scalar_one()
        await lens_assist.run_job(
            session, settings, clock, draft_id=draft_id, timezone="Europe/Paris", provider=note_provider()
        )


async def test_check_rechecks_in_code_and_closes_a_done_gap(sessionmaker, fake_vault, monkeypatch):
    from app.db.models import LensNote, NoteLink
    from app.tg import garden as garden_ui

    closed: list[int] = []

    async def close(sessionmaker_, bot, gap_id):
        closed.append(gap_id)

    monkeypatch.setattr(garden_ui, "close_assist_card", close)
    ids = await _seed_link(sessionmaker, fake_vault)
    settings, clock = _settings(**GARDEN), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        gaps = {g["id"]: g for g in (await (await client.get("/api/miniapp/garden", headers=bearer)).json())["gaps"]}
        assert gaps[ids["link"]]["can_check"] is True
        url = f"/api/miniapp/garden/gaps/{ids['link']}"
        resp = await client.post(f"{url}/check", headers=bearer, data="{}")
        assert resp.status == 200 and (await resp.json())["message"] == garden_ui.CHECK_ANSWERS["still_open"]
        assert (await client.post(f"{url}/done", headers=bearer, data="{}")).status == 200
        gaps = {g["id"]: g for g in (await (await client.get("/api/miniapp/garden", headers=bearer)).json())["gaps"]}
        assert gaps[ids["link"]]["can_check"] is True and gaps[ids["link"]]["status"] == "done"
        async with sessionmaker() as session:
            a, b = (await session.get(LensNote, ids["a"])), (await session.get(LensNote, ids["b"]))
            session.add(NoteLink(src_file_id=a.vault_file_id, dst_file_id=b.vault_file_id, outside=False))
            await session.commit()
        resp = await client.post(f"{url}/check", headers=bearer, data="{}")
        assert resp.status == 200 and (await resp.json())["message"] == garden_ui.CHECK_ANSWERS["resolved"]
        assert closed == [ids["link"]]
        resp = await client.post(f"{url}/check", headers=bearer, data="{}")
        assert resp.status == 409 and (await resp.json()) == {"error": "stale"}
    # Nothing reached the vault.
    assert fake_vault.link_posts == [] and fake_vault.echo_changesets == {}


async def test_draft_shows_the_note_and_writes_it_to_the_inbox(sessionmaker, fake_vault, monkeypatch):
    from app.tg import garden as garden_ui
    from tests.test_lens_check_draft import BODY

    closed: list[int] = []

    async def close(sessionmaker_, bot, gap_id):
        closed.append(gap_id)

    monkeypatch.setattr(garden_ui, "close_assist_card", close)
    ids = await _seed_link(sessionmaker, fake_vault)
    settings, clock = _settings(**GARDEN, **DRAFT), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        body = await (await client.get("/api/miniapp/garden", headers=bearer)).json()
        assert body["draft_on"] is True and body["draft_left"] == 2 and body["apply_on"] is False
        gaps = {g["id"]: g for g in body["gaps"]}
        assert gaps[ids["missing"]]["can_draft"] is True and gaps[ids["link"]]["can_draft"] is False
        url = f"/api/miniapp/garden/gaps/{ids['missing']}"
        resp = await client.post(f"{url}/draft", headers=bearer, data="{}")
        assert resp.status == 200 and (await resp.json())["message"] == garden_ui.DRAFT_ANSWER
        resp = await client.post(f"{url}/draft", headers=bearer, data="{}")
        assert resp.status == 409 and (await resp.json())["message"] == garden_ui.DRAFT_REFUSALS["busy"]

        await _run_draft_job(sessionmaker, settings, clock, ids["missing"])
        body = await (await client.get("/api/miniapp/garden", headers=bearer)).json()
        assert body["draft_left"] == 1
        gap = {g["id"]: g for g in body["gaps"]}[ids["missing"]]
        assert gap["can_draft"] is False and gap["can_research"] is False
        assert gap["assist"] == {
            "kind": "note", "status": "ready", "text": BODY, "error": None, "can_write": True,
        }
        resp = await client.post(f"{url}/write", headers=bearer, data="{}")
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["message"] == garden_ui.ADOPTED_ANSWER
        assert "Echo/Inbox/Разнообразие.md" in fake_vault.notes
        assert closed == [ids["missing"]]
        assert await _status(sessionmaker, ids["missing"]) == "done"


async def test_draft_is_off_without_its_switch_and_closed_to_a_browser(sessionmaker, fake_vault):
    ids = await _seed_link(sessionmaker, fake_vault)
    settings, clock = _settings(**GARDEN), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        body = await (await client.get("/api/miniapp/garden", headers=bearer)).json()
        assert body["draft_on"] is False and all(g["can_draft"] is False for g in body["gaps"])
        resp = await client.post(f"/api/miniapp/garden/gaps/{ids['missing']}/draft", headers=bearer, data="{}")
        assert resp.status == 404
    settings = _settings(**GARDEN, **DRAFT)
    token = await _browser_token(sessionmaker, clock, settings)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        for action in ("check", "draft"):
            resp = await client.post(
                f"/api/miniapp/garden/gaps/{ids['missing']}/{action}", headers=_browser(token), data="{}"
            )
            assert resp.status == 403


async def test_a_full_bridges_section_is_its_own_refusal(sessionmaker, fake_vault, monkeypatch):
    """vault-org V2: the Mini App says «Мостики» is full in its own words."""
    from app.tg import garden as garden_ui

    async def close(*_args):
        return None

    monkeypatch.setattr(garden_ui, "close_assist_card", close)
    ids = await _seed_link(sessionmaker, fake_vault)
    settings, clock = _settings(**GARDEN, **APPLY), FrozenClock(START)
    async with TestClient(TestServer(_app(settings, sessionmaker, clock))) as client:
        bearer = {**await _sign_in(client), **JSON}
        url = f"/api/miniapp/garden/gaps/{ids['link']}"
        assert (await client.post(f"{url}/apply", headers=bearer, data="{}")).status == 200
        await _run_job(sessionmaker, settings, clock, ids["link"])
        before = {path: fake_vault.notes[path][1] for path in ids["paths"]}
        fake_vault.link_bridges_full = True
        resp = await client.post(f"{url}/write", headers=bearer, data="{}")
        assert resp.status == 409
        body = await resp.json()
        assert body["error"] == "refused" and body["message"].startswith(garden_ui.BRIDGES_FULL_ANSWER)
        assert "Lens/" not in body["message"] and "Beer" not in body["message"]
        assert {path: fake_vault.notes[path][1] for path in ids["paths"]} == before
        assert await _status(sessionmaker, ids["link"]) == "open"
