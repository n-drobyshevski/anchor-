"""The access windows' Telegram side: the reminder, the lapse notice, «Продлить».

app/core/access_windows.py decides what is due; this module runs the
`access_window` job it queues and handles the button. Plain text only,
no note text, no titles: a window is a date and a switch.

- A reminder goes out ACCESS_WINDOW_REMIND_H hours before a window
  lapses, once per window, with «Продлить на N дн.» (`aw:e:n` for notes,
  `aw:e:l` for the library). Held by `may_report_now` (pause, /quiet,
  quiet hours) and retried, never dropped, until the window has lapsed.
- At the lapse the switch is turned off first, whatever the hour; the
  notice that says so is what waits for an allowed moment, and is
  skipped if the user has turned the switch on again in the meantime.
- The button reopens the window from now. It is an access decision, so
  it is refused from the web chat, like `/claude` and `/vault code`.
"""

from __future__ import annotations

import datetime
import logging

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Settings
from app.core import access_windows
from app.core import clock as clock_module
from app.core.clock import Clock
from app.core.report import may_report_now
from app.core.scene import Deferred
from app.core.state import get_state
from app.tg.send import answer_callback, edit_keyboard, send_keyboard, send_reply

logger = logging.getLogger(__name__)

RETRY = datetime.timedelta(minutes=15)

CALLBACK_PREFIX = "aw:"
_CALLBACK_KIND = {"n": access_windows.NOTES, "l": access_windows.LIBRARY}
_KIND_CALLBACK = {kind: code for code, kind in _CALLBACK_KIND.items()}

REMIND_TEXT = {
    access_windows.NOTES: (
        "Окно заметок закроется {when}. Если не продлить, заметки выключатся и всё, что Echo "
        "прочитал из них, удалится: индекс, lens и предложения сада. Продлить можно кнопкой "
        "или командой /vault notes on."
    ),
    access_windows.LIBRARY: (
        "Доступ Claude к библиотеке закроется {when}: и чтение, и запись. Продлить можно "
        "кнопкой или командой /claude library on."
    ),
}
LAPSED_TEXT = {
    access_windows.NOTES: (
        "Окно заметок закрылось: заметки выключены, всё прочитанное из них удалено. "
        "Включить снова: /vault notes on"
    ),
    access_windows.LIBRARY: (
        "Доступ Claude к библиотеке закрылся: чтение и запись выключены. "
        "Включить снова: /claude library on"
    ),
}
EXTEND_BUTTON = "Продлить на {days} дн."
EXTENDED_TEXT = "Продлено до {until}."
NO_CONNECTION_TEXT = "Нет подключения Claude — продлевать нечего. Подключить: /claude"


def _days(settings: Settings, kind: str) -> int:
    if kind == access_windows.NOTES:
        return settings.NOTES_WINDOW_DAYS
    return settings.CLAUDE_LIBRARY_WINDOW_DAYS


def extend_keyboard(settings: Settings, kind: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=EXTEND_BUTTON.format(days=_days(settings, kind)),
                    callback_data=f"{CALLBACK_PREFIX}e:{_KIND_CALLBACK[kind]}",
                )
            ]
        ]
    )


def _when(moment: datetime.datetime, timezone: str) -> str:
    return f"{clock_module.to_local(moment, timezone):%d.%m в %H:%M}"


async def run_job(session, settings: Settings, clock: Clock, bot: Bot, payload: dict) -> None:
    """The `access_window` job: a reminder, or a lapse and its notice."""
    item = access_windows.parse(payload)
    if item.action == access_windows.EXPIRE:
        await access_windows.expire(session, clock, item)
        if not await access_windows.is_closed(session, clock, item.kind):
            return  # reopened in the meantime: nothing closed, nothing to say
        state = await get_state(session)
        if state.chat_id is None:
            return
        if not may_report_now(settings, clock, state):
            raise Deferred(clock.now_utc() + RETRY)
        await send_reply(bot, state.chat_id, LAPSED_TEXT[item.kind])
        return

    if not await access_windows.is_current(session, clock, item):
        return  # extended or turned off since it was queued
    if clock.now_utc() >= item.until:
        return  # too late to remind: the lapse job says the rest
    state = await get_state(session)
    if state.chat_id is None:
        return
    if not may_report_now(settings, clock, state):
        raise Deferred(clock.now_utc() + RETRY)
    await send_keyboard(
        bot,
        state.chat_id,
        REMIND_TEXT[item.kind].format(when=_when(item.until, state.timezone)),
        extend_keyboard(settings, item.kind),
    )
    await access_windows.mark_warned(session, item)
    logger.info("access window reminder sent", extra={"event": "access_window", "kind": item.kind})


async def handle_callback(
    sessionmaker,
    settings: Settings,
    clock: Clock,
    bot: Bot,
    *,
    callback_id: str,
    chat_id: int,
    message_id: int,
    data: str,
) -> None:
    """`aw:e:n` / `aw:e:l`: «Продлить». Reopens the window from now, so
    a second tap only moves the end by the time between the taps."""
    kind = _CALLBACK_KIND.get(data.removeprefix(f"{CALLBACK_PREFIX}e:"))
    if not data.startswith(f"{CALLBACK_PREFIX}e:") or kind is None:
        await answer_callback(bot, callback_id)
        return
    async with sessionmaker() as session:
        until = await access_windows.extend(session, settings, clock, kind)
        timezone = (await get_state(session)).timezone
    if until is None:
        await answer_callback(bot, callback_id, NO_CONNECTION_TEXT)
        await edit_keyboard(bot, chat_id, message_id, NO_CONNECTION_TEXT)
        return
    text = EXTENDED_TEXT.format(until=f"{clock_module.to_local(until, timezone):%d.%m}")
    await answer_callback(bot, callback_id, text)
    await edit_keyboard(bot, chat_id, message_id, text)
    logger.info("access window extended", extra={"event": "access_window", "kind": kind})
