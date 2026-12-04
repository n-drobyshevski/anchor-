"""R1, recall: `/find` over the user's own past dialogs.

anchor-recall-skills-plan.md section 3. Pinned here:

- Russian stemming: an inflected word finds its other forms;
- `chat` and `checkin` only, never `ooc`, system, canned or outbound rows;
- grouped by conversation, best first, at most RECALL_MAX_SCENES;
- a deleted message is not found;
- the query reaches no log line and no stored row, and the quoted text is
  not stored again as a new message;
- Telegram only, and off by default.
"""

from __future__ import annotations

import datetime
import logging

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Update
from conftest import FakeLLMProvider, FakeSession
from sqlalchemy import delete, select

from app.config import Settings
from app.core import recall
from app.core.clock import FrozenClock
from app.db.models import Message, Scene, TelegramUpdate, UserState
from app.tg import menu
from app.tg import recall as recall_ui
from app.tg.router import BOT_COMMANDS, build_router
from app.web import ingress

CHAT_ID = 555
TIMEZONE = "Europe/Paris"
NOW = datetime.datetime(2026, 12, 4, 12, 0, tzinfo=datetime.UTC)
DAY = datetime.timedelta(days=1)

ON = Settings(_env_file=None, RECALL_ENABLED=True)


async def _scene(session, days_ago: int, summary: str | None = None) -> Scene:
    started = NOW - days_ago * DAY
    scene = Scene(started_at=started, ended_at=started + datetime.timedelta(hours=1), summary=summary)
    session.add(scene)
    await session.flush()
    return scene


def _message(scene: Scene | None, content: str, *, role="user", kind="chat", ooc=False, minutes=0):
    at = (scene.started_at if scene else NOW - 400 * DAY) + datetime.timedelta(minutes=minutes)
    return Message(
        scene_id=scene.id if scene else None,
        role=role,
        content=content,
        kind=kind,
        ooc=ooc,
        created_at=at,
    )


async def _seed(sessionmaker) -> None:
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=CHAT_ID, timezone=TIMEZONE))
        await session.flush()
        georgia = await _scene(session, 30, summary="Обсуждали отпуск и билеты.")
        session.add_all(
            [
                _message(georgia, "Думаю поехать в отпуск в Грузию в мае"),
                _message(georgia, "Грузия в мае — хорошая идея, там тепло.", role="assistant", minutes=1),
                _message(georgia, "Ещё нужно купить билеты", minutes=2),
            ]
        )
        work = await _scene(session, 3)
        session.add_all(
            [
                _message(work, "Опять отложил отчёт по работе"),
                _message(work, "Что мешает начать отчёт?", role="assistant", minutes=1),
            ]
        )
        await session.commit()


async def _search(sessionmaker, query: str, limit: int = 5):
    async with sessionmaker() as session:
        return await recall.search(session, query, limit=limit)


def _texts(hits) -> list[str]:
    return [snippet.text for hit in hits for snippet in hit.snippets]


# --- the search ---------------------------------------------------------------


async def test_an_inflected_word_finds_its_other_forms(sessionmaker):
    await _seed(sessionmaker)
    (hit,) = await _search(sessionmaker, "грузии")
    assert hit.started_at == NOW - 30 * DAY
    texts = _texts([hit])
    assert any("Грузию" in t for t in texts) and any("Грузия" in t for t in texts)
    assert {s.role for s in hit.snippets} == {"user", "assistant"}


async def test_all_words_are_required(sessionmaker):
    await _seed(sessionmaker)
    assert await _search(sessionmaker, "отчёт работа") != []
    assert await _search(sessionmaker, "отчёт грузия") == []


async def test_one_entry_per_conversation_at_most_two_snippets_in_order(sessionmaker):
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        scene = (await session.execute(select(Scene).where(Scene.summary.is_(None)))).scalar_one()
        session.add_all(_message(scene, f"Отчёт, попытка {n}", minutes=10 + n) for n in range(5))
        await session.commit()
    (hit,) = await _search(sessionmaker, "отчёт")
    assert len(hit.snippets) == recall.SNIPPETS_PER_SCENE
    assert [s.at for s in hit.snippets] == sorted(s.at for s in hit.snippets)


async def test_a_summary_alone_is_enough(sessionmaker):
    await _seed(sessionmaker)
    (hit,) = await _search(sessionmaker, "билеты")
    # The message matches too, so it is the one shown...
    assert [s.role for s in hit.snippets] == ["user"]
    async with sessionmaker() as session:
        await session.execute(delete(Message).where(Message.content.like("%билеты%")))
        await session.commit()
    # ...and once it is gone, the summary still finds the conversation.
    (hit,) = await _search(sessionmaker, "билеты")
    assert [s.role for s in hit.snippets] == ["summary"]


async def test_only_chat_and_checkin_and_never_ooc(sessionmaker):
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        scene = await _scene(session, 1)
        session.add_all(
            [
                _message(scene, "кенгуру в чек-ине", kind="checkin"),
                _message(scene, "кенгуру вне роли", ooc=True),
                _message(scene, "кенгуру системное", kind="system"),
                _message(scene, "кенгуру заготовка", role="assistant", kind="canned"),
                _message(scene, "кенгуру проактивное", role="assistant", kind="outbound"),
            ]
        )
        await session.commit()
    assert _texts(await _search(sessionmaker, "кенгуру")) == ["кенгуру в чек-ине"]


async def test_best_first_capped_and_messages_without_a_scene(sessionmaker):
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        for days in range(2, 9):
            scene = await _scene(session, days + 40)
            session.add(_message(scene, "Про сон" if days % 2 else "Сон, сон и опять сон"))
        session.add(_message(None, "Сон из первой фазы"))
        await session.commit()
    hits = await _search(sessionmaker, "сон", limit=3)
    assert len(hits) == 3
    assert all("опять" in hit.snippets[0].text for hit in hits)  # the denser match ranks first
    every = await _search(sessionmaker, "сон", limit=10)
    assert len(every) == 8
    assert any(hit.scene_id is None for hit in every)


async def test_a_deleted_message_is_not_found(sessionmaker):
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        await session.execute(delete(Message).where(Message.content.like("Опять отложил%")))
        await session.commit()
    assert _texts(await _search(sessionmaker, "отчёт")) == ["Что мешает начать отчёт?"]


@pytest.mark.parametrize("query", ["", " ", "а", "и в на", "   не   "])
async def test_nothing_to_search(sessionmaker, query):
    await _seed(sessionmaker)
    assert await _search(sessionmaker, query) is None


async def test_a_long_message_is_clipped(sessionmaker):
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        scene = await _scene(session, 1)
        session.add(_message(scene, "зебра " + "слово " * 200))
        await session.commit()
    (hit,) = await _search(sessionmaker, "зебра")
    assert len(hit.snippets[0].text) <= recall.SNIPPET_MAX_CHARS


async def test_the_query_uses_the_index(sessionmaker):
    """The query's expression must match the index's, or Postgres falls
    back to a full scan; with seq scans off, a scan here means it did."""
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        from sqlalchemy import text

        await session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            row[0]
            for row in await session.execute(
                text(
                    "EXPLAIN SELECT id FROM message WHERE to_tsvector('russian', content) "
                    "@@ websearch_to_tsquery('russian', 'отпуск')"
                )
            )
        )
        assert "ix_message_content_fts" in plan
        plan = "\n".join(
            row[0]
            for row in await session.execute(
                text(
                    "EXPLAIN SELECT id FROM scene WHERE to_tsvector('russian', coalesce(summary, '')) "
                    "@@ websearch_to_tsquery('russian', 'отпуск')"
                )
            )
        )
        assert "ix_scene_summary_fts" in plan


# --- /find --------------------------------------------------------------------


def _command_update(update_id: int, text: str) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 0,
            "chat": {"id": CHAT_ID, "type": "private"},
            "from": {"id": CHAT_ID, "is_bot": False, "first_name": "Test"},
            "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}],
        },
    }


async def _find(sessionmaker, text: str, *, settings: Settings = ON, web: bool = False, update_id: int = 1):
    async with sessionmaker() as session:
        session.add(TelegramUpdate(update_id=update_id, payload={}))
        await session.commit()
    fake = FakeSession()
    bot = Bot(token="123456:TESTTOKEN", session=fake)
    if web:
        bot.is_web_sink = True
    dp = Dispatcher()
    dp.include_router(build_router(sessionmaker, settings, FakeLLMProvider(), clock=FrozenClock(NOW)))
    await dp.feed_update(bot, Update.model_validate(_command_update(update_id, text), context={"bot": bot}))
    return fake.sent[-1].text


async def test_find_answers_by_conversation(sessionmaker):
    await _seed(sessionmaker)
    reply = await _find(sessionmaker, "/find отпуск")
    assert reply.startswith(recall_ui.FOUND.format(count=1))
    assert "04.11.2026" in reply
    assert "— ты: «Думаю поехать в отпуск в Грузию в мае»" in reply


async def test_find_without_words_and_with_nothing_found(sessionmaker):
    await _seed(sessionmaker)
    assert await _find(sessionmaker, "/find") == recall_ui.USAGE
    assert await _find(sessionmaker, "/find и в", update_id=2) == recall_ui.NOTHING_TO_SEARCH
    assert await _find(sessionmaker, "/find носорог", update_id=3) == recall_ui.NOT_FOUND.format(
        query="носорог"
    )


async def test_find_stores_neither_the_query_nor_the_quotes(sessionmaker, caplog, monkeypatch):
    # alembic's fileConfig (run by the session fixture) disables loggers
    # that already exist; this one is the line under test.
    monkeypatch.setattr(recall_ui.logger, "disabled", False)
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        before = {m.id for m in (await session.execute(select(Message))).scalars()}
    with caplog.at_level(logging.DEBUG):
        reply = await _find(sessionmaker, "/find билеты")
    assert "Ещё нужно купить билеты" in reply
    async with sessionmaker() as session:
        new = [m for m in (await session.execute(select(Message))).scalars() if m.id not in before]
    assert [m.content for m in new] == ["[/find]"]
    logged = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "билет" not in logged
    assert "recall" in logged
    # And the next search does not find the reply to the last one.
    assert len(await _search(sessionmaker, "билеты")) == 1


async def test_find_is_off_by_default(sessionmaker):
    await _seed(sessionmaker)
    assert Settings(_env_file=None).RECALL_ENABLED is False
    reply = await _find(sessionmaker, "/find отпуск", settings=Settings(_env_file=None))
    assert reply == recall_ui.DISABLED


async def test_find_is_telegram_only(sessionmaker):
    await _seed(sessionmaker)
    assert "find" in ingress.BLOCKED_COMMANDS
    assert ingress.is_blocked_command("/find отпуск")
    assert "find" in menu.TELEGRAM_ONLY
    # The router's own guard, behind ingress.
    assert await _find(sessionmaker, "/find отпуск", web=True) == "Эта команда доступна только в Telegram."


def test_find_is_in_the_command_list_and_the_memory_menu():
    assert "find" in {c.command for c in BOT_COMMANDS}
    assert menu.ACTIONS["find"].kind == menu.PROMPT
    assert menu.action_available("find", ON, web=False)
    assert not menu.action_available("find", Settings(_env_file=None), web=False)


def test_recall_settings_are_bounded():
    with pytest.raises(ValueError):
        Settings(_env_file=None, RECALL_MAX_SCENES=0)
    with pytest.raises(ValueError):
        Settings(_env_file=None, RECALL_MAX_SCENES=11)
