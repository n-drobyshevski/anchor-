"""Access windows: `/vault notes on` and `/claude library on` last 14 days.

docs/decisions.md, "Access windows for notes and the library". Each
opens a window; the day before it lapses one reminder with «Продлить»
goes out; at the end it is turned off exactly as the user's own `off`
does (for notes: everything derived from them is deleted), and a notice
says so once a message is allowed.
"""

from __future__ import annotations

import datetime

import pytest
from aiohttp.test_utils import TestClient, TestServer
from claude_helpers import START
from sqlalchemy import select, update
from test_claude_library import CLOSED_TEXT, _search, _world

from app.core import access_windows
from app.core.scene import Deferred
from app.db.models import Job, OauthConnection, UserState, VaultFile
from app.tg import access_windows as access_windows_ui
from app.web import ingress

pytestmark = pytest.mark.asyncio

DAY = datetime.timedelta(days=1)
HOUR = datetime.timedelta(hours=1)


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[tuple[str, object]] = []
        self.edits: list[str] = []
        self.answers: list[str | None] = []

    async def send_message(self, chat_id: int, text: str, reply_markup=None):
        self.messages.append((text, reply_markup))

        class _M:
            message_id = 7

        return _M()

    async def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        self.edits.append(text)

    async def answer_callback_query(self, callback_id, text=None):
        self.answers.append(text)


async def _connected(sessionmaker):
    world = await _world(sessionmaker)
    async with TestClient(TestServer(world.app)) as client:
        token = await world.connect(client)
    return world, token


async def _connection(sessionmaker) -> OauthConnection:
    async with sessionmaker() as session:
        return (await session.execute(select(OauthConnection))).scalar_one()


async def _state(sessionmaker) -> UserState:
    async with sessionmaker() as session:
        return (await session.execute(select(UserState))).scalar_one()


async def _due(world) -> list[access_windows.Due]:
    async with world.sessionmaker() as session:
        return await access_windows.due(session, world.settings, world.clock)


async def _run(world, bot, item: access_windows.Due) -> None:
    async with world.sessionmaker() as session:
        await access_windows_ui.run_job(session, world.settings, world.clock, bot, item.payload())


# --- the library ------------------------------------------------------------


async def test_library_on_opens_a_14_day_window(sessionmaker):
    world, _token = await _connected(sessionmaker)
    reply = await world.command("/claude library on")
    assert "Открыто на 14 дн., до 09.10." in reply
    assert (await _connection(sessionmaker)).library_until == START + 14 * DAY


async def test_library_reads_close_on_the_minute_the_window_ends(sessionmaker):
    world, tokens = await _connected(sessionmaker)
    await world.command("/claude library on")
    # Checked at read time, before any lapse job has run.
    world.clock.advance(14 * DAY + datetime.timedelta(minutes=1))
    async with TestClient(TestServer(world.app)) as client:
        fresh = await (await world.refresh(client, tokens["refresh_token"])).json()
        result = await _search(world, client, fresh["access_token"])
    assert result["content"][0]["text"] == CLOSED_TEXT
    assert (await _connection(sessionmaker)).library_read is True  # the switch itself untouched


async def test_library_reminder_then_lapse(sessionmaker):
    world, _token = await _connected(sessionmaker)
    await world.command("/claude library on")
    await world.command("/claude library write on")
    assert await _due(world) == []

    # A day before: one reminder with «Продлить».
    world.clock.advance(13 * DAY + HOUR)
    (item,) = await _due(world)
    assert (item.action, item.kind) == (access_windows.REMIND, access_windows.LIBRARY)
    bot = FakeBot()
    await _run(world, bot, item)
    (text, markup), = bot.messages
    assert "Доступ Claude к библиотеке закроется 09.10 в 14:00" in text
    assert markup.inline_keyboard[0][0].callback_data == "aw:e:l"
    assert await _due(world) == []  # one reminder per window

    # At the end: off, write too, and a notice.
    world.clock.advance(DAY)
    (item,) = await _due(world)
    assert item.action == access_windows.EXPIRE
    await _run(world, bot, item)
    connection = await _connection(sessionmaker)
    assert (connection.library_read, connection.library_write) == (False, False)
    assert connection.library_until is None
    assert bot.messages[-1][0] == access_windows_ui.LAPSED_TEXT[access_windows.LIBRARY]
    assert "Библиотека: выключена." in await world.command("/claude")


async def test_extend_button_reopens_from_now_and_keeps_write(sessionmaker):
    world, _token = await _connected(sessionmaker)
    await world.command("/claude library on")
    await world.command("/claude library write on")
    world.clock.advance(13 * DAY + HOUR)
    bot = FakeBot()
    await access_windows_ui.handle_callback(
        sessionmaker, world.settings, world.clock, bot,
        callback_id="c", chat_id=1, message_id=7, data="aw:e:l",
    )
    connection = await _connection(sessionmaker)
    assert connection.library_until == world.clock.now_utc() + 14 * DAY
    assert connection.library_write is True
    assert bot.edits == ["Продлено до 22.10."]


async def test_a_job_for_a_window_that_was_extended_does_nothing(sessionmaker):
    world, _token = await _connected(sessionmaker)
    await world.command("/claude library on")
    world.clock.advance(14 * DAY)
    (stale,) = await _due(world)
    await world.command("/claude library on")  # extended before the job ran
    bot = FakeBot()
    await _run(world, bot, stale)
    assert (await _connection(sessionmaker)).library_read is True
    assert bot.messages == []


async def test_the_reminder_waits_for_quiet_hours_but_the_lapse_does_not(sessionmaker):
    world, _token = await _connected(sessionmaker)
    await world.command("/claude library on")
    async with sessionmaker() as session:
        await session.execute(update(UserState).values(quiet_until=START + 30 * DAY))
        await session.commit()
    world.clock.advance(13 * DAY + HOUR)
    (remind,) = await _due(world)
    bot = FakeBot()
    with pytest.raises(Deferred):
        await _run(world, bot, remind)
    assert bot.messages == []

    world.clock.advance(DAY)
    (lapse,) = await _due(world)
    with pytest.raises(Deferred):  # the notice waits...
        await _run(world, bot, lapse)
    assert (await _connection(sessionmaker)).library_read is False  # ...the lapse did not


async def test_the_heartbeat_step_queues_each_job_once(sessionmaker):
    world, _token = await _connected(sessionmaker)
    await world.command("/claude library on")
    world.clock.advance(13 * DAY + HOUR)
    async with sessionmaker() as session:
        assert await access_windows.maybe_enqueue(session, world.settings, world.clock) == 1
        assert await access_windows.maybe_enqueue(session, world.settings, world.clock) == 0
        jobs = (await session.execute(select(Job).where(Job.kind == "access_window"))).scalars().all()
    assert [job.payload["action"] for job in jobs] == ["remind"]


# --- notes ------------------------------------------------------------------


async def _seed_note(sessionmaker) -> None:
    async with sessionmaker() as session:
        session.add(VaultFile(path="Library/Ashby.md", role="note", note_class="knowledge"))
        await session.commit()


async def test_notes_window_lapses_as_notes_off_does(sessionmaker):
    world, _token = await _connected(sessionmaker)
    async with sessionmaker() as session:
        until = access_windows.notes_until(world.settings, world.clock)
        from app.vault import consent

        await consent.set_notes_consent(session, True, until=until)
    await _seed_note(sessionmaker)
    assert (await _state(sessionmaker)).notes_consent_until == START + 14 * DAY

    world.clock.advance(13 * DAY + HOUR)
    (remind,) = await _due(world)
    bot = FakeBot()
    await _run(world, bot, remind)
    text, markup = bot.messages[0]
    assert "индекс, lens и предложения сада" in text
    assert markup.inline_keyboard[0][0].callback_data == "aw:e:n"

    world.clock.advance(DAY)
    (lapse,) = await _due(world)
    await _run(world, bot, lapse)
    state = await _state(sessionmaker)
    assert (state.notes_consent, state.notes_consent_until, state.notes_warned_until) == (
        False, None, None,
    )
    async with sessionmaker() as session:
        assert (await session.execute(select(VaultFile))).scalars().all() == []
    assert bot.messages[-1][0] == access_windows_ui.LAPSED_TEXT[access_windows.NOTES]


async def test_notes_extend_button(sessionmaker):
    world, _token = await _connected(sessionmaker)
    bot = FakeBot()
    world.clock.advance(HOUR)
    await access_windows_ui.handle_callback(
        sessionmaker, world.settings, world.clock, bot,
        callback_id="c", chat_id=1, message_id=7, data="aw:e:n",
    )
    state = await _state(sessionmaker)
    assert state.notes_consent is True
    assert state.notes_consent_until == world.clock.now_utc() + 14 * DAY


def test_delete_resets_the_notes_window():
    from app.config import Settings
    from app.core import purge
    from app.core.clock import FrozenClock

    values = purge.reset_values(Settings(), FrozenClock(START))
    assert values["notes_consent"] is False
    assert values["notes_consent_until"] is None and values["notes_warned_until"] is None


# --- the button outside Telegram --------------------------------------------


def test_the_web_chat_cannot_press_extend():
    assert "aw:" in ingress.BLOCKED_CALLBACK_PREFIX


def test_window_settings_are_bounded():
    from app.config import Settings

    with pytest.raises(ValueError):
        Settings(NOTES_WINDOW_DAYS=0)
    with pytest.raises(ValueError):
        Settings(CLAUDE_LIBRARY_WINDOW_DAYS=91)
    with pytest.raises(ValueError):
        Settings(ACCESS_WINDOW_REMIND_H=0)
