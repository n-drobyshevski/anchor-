"""The memory confirmation card (R2): «Я бы запомнил:», ✓ / ✖, «Все» / «Ничего».

app/core/memory_confirm.py decides what is pending and whether a card is
due; this module sends the card (the `memory_confirm` job) and handles
its buttons. Not in character, like a proposal: this is the bot asking
permission to remember, not Echo talking.

Callback data: `mc:a:<id>` (✓), `mc:r:<id>` (✖), `mc:A` (Все), `mc:R`
(Ничего). Every tap re-renders the card in place from the rows it lists,
so a decided item shows ✓ or ✖ and the keyboard shrinks to what is left.
"""

from __future__ import annotations

import datetime
import logging

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Settings
from app.core import clock as clock_module
from app.core import memory_confirm
from app.core.clock import Clock
from app.core.report import may_report_now
from app.core.scene import Deferred
from app.core.state import get_state
from app.db.models import MemoryCandidate
from app.tg.send import answer_callback, edit_keyboard, send_keyboard

logger = logging.getLogger(__name__)

RETRY = datetime.timedelta(minutes=15)
CALLBACK_PREFIX = "mc:"

HEADER = "Я бы запомнил:"
FOOTER_OPEN = "Отметь, что оставить. Что не отметишь, забудется через {days} дн."
FOOTER_DONE = "Готово."
ALL = "Все"
NONE = "Ничего"
STALE = "Устарело."
ACCEPTED_ANSWER = "Запомнил."
REJECTED_ANSWER = "Не буду."
DISABLED = "Подтверждение памяти выключено."
SWITCHED_ON = (
    "Буду спрашивать: что я решу запомнить из разговора, раз в день пришлю списком, "
    "а запишу только то, что отметишь. То, что ты сам говоришь через /remember, "
    "записываю сразу."
)
SWITCHED_OFF = "Снова запоминаю сам, без вопросов. Уже ждущие ответа факты остаются в карточке."

_MARK = {
    memory_confirm.PENDING: "",
    memory_confirm.ACCEPTED: "✓ ",
    memory_confirm.REJECTED: "✖ ",
    memory_confirm.EXPIRED: "⌛ ",
}


def render(rows: list[MemoryCandidate], settings: Settings) -> tuple[str, InlineKeyboardMarkup | None]:
    lines = [HEADER]
    lines += [f"{n}. {_MARK[row.state]}{row.text}" for n, row in enumerate(rows, start=1)]
    open_rows = [(n, row) for n, row in enumerate(rows, start=1) if row.state == memory_confirm.PENDING]
    if not open_rows:
        return "\n".join([*lines, "", FOOTER_DONE]), None
    lines += ["", FOOTER_OPEN.format(days=settings.MEMORY_CANDIDATE_TTL_DAYS)]
    keyboard = [
        [
            InlineKeyboardButton(text=f"{n} · ✓", callback_data=f"{CALLBACK_PREFIX}a:{row.id}"),
            InlineKeyboardButton(text=f"{n} · ✖", callback_data=f"{CALLBACK_PREFIX}r:{row.id}"),
        ]
        for n, row in open_rows
    ]
    keyboard.append(
        [
            InlineKeyboardButton(text=ALL, callback_data=f"{CALLBACK_PREFIX}A"),
            InlineKeyboardButton(text=NONE, callback_data=f"{CALLBACK_PREFIX}R"),
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard)


async def run_job(session, settings: Settings, clock: Clock, bot: Bot, payload: dict) -> None:
    """The `memory_confirm` job: today's card, once an allowed moment comes."""
    del payload  # the date it was queued for; what counts is today's
    if not settings.MEMORY_CONFIRM_ENABLED:
        return
    state = await get_state(session)
    today = clock_module.local_date(clock, state.timezone)
    if state.memory_card_on == today or state.chat_id is None:
        return
    rows = await memory_confirm.pending(session, limit=settings.MEMORY_CANDIDATE_MAX)
    if not rows:
        return
    if not may_report_now(settings, clock, state):
        raise Deferred(clock.now_utc() + RETRY)
    text, markup = render(rows, settings)
    message_id = await send_keyboard(bot, state.chat_id, text, markup)
    await memory_confirm.mark_card(session, rows, message_id, today)
    logger.info(
        "memory card sent", extra={"event": memory_confirm.MEMORY_CONFIRM, "count": len(rows)}
    )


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
    action = data.removeprefix(CALLBACK_PREFIX)
    async with sessionmaker() as session:
        if action in ("A", "R"):
            decided = await memory_confirm.decide_all(
                session, clock, accept=action == "A", message_id=message_id
            )
            answer = STALE if not decided else (ACCEPTED_ANSWER if action == "A" else REJECTED_ANSWER)
        else:
            verb, _, raw_id = action.partition(":")
            if verb not in ("a", "r") or not raw_id.isdigit():
                await answer_callback(bot, callback_id, STALE)
                return
            decision = await memory_confirm.decide(
                session, clock, int(raw_id), accept=verb == "a", message_id=message_id
            )
            answer = {
                memory_confirm.ACCEPTED: ACCEPTED_ANSWER,
                memory_confirm.REJECTED: REJECTED_ANSWER,
            }.get(decision.outcome, STALE)
        rows = await memory_confirm.on_card(session, message_id)
    await answer_callback(bot, callback_id, answer)
    if rows:
        text, markup = render(rows, settings)
        await edit_keyboard(bot, chat_id, message_id, text, markup)
