"""Skill cards and /skills (R3).

app/core/skills.py decides; this module sends the card (the `skill_card`
job), handles its buttons, the ✏️ edit and the /skills list. Not in
character, like a proposal: the bot asking permission, not Echo talking.

Callback data, all under `sk:`:

- `sk:a:<draft>` [Запомнить], `sk:e:<draft>` [✏️ Править], `sk:d:<draft>`
  [Нет], on the card;
- `sk:f:<memory>` ✖ and `sk:r:<draft>` ↩️ (bring a retired skill back),
  on the /skills list.

✏️ opens a /menu-style text prompt (app/core/menu_prompt.py) under the key
`skill_edit:<draft>`: the next message is the new line, screened again,
then adopted. The router hands that reply to `answer_edit`.
"""

from __future__ import annotations

import datetime
import logging

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Settings
from app.core import menu_prompt, skills
from app.core.clock import Clock
from app.core.report import may_report_now
from app.core.scene import Deferred
from app.core.state import get_state
from app.db.models import Memory, SkillDraft
from app.tg import menu
from app.tg.send import answer_callback, edit_keyboard, send_keyboard

logger = logging.getLogger(__name__)

RETRY = datetime.timedelta(minutes=15)
CALLBACK_PREFIX = "sk:"
EDIT_KEY = "skill_edit"

NEW_CARD = "Похоже, тебе помогает:\n«{text}»\n\nЗапомнить как приём?"
PATCH_CARD = "Уточнить приём?\nбыло: «{old}»\nстало: «{text}»"
CAP_NOTE = "\n\nПриёмов уже {count} из {cap}: чтобы освободить место, отложу «{victim}». Вернуть его можно в /skills."
FULL_NOTE = "\n\nПриёмов уже {count} из {cap}, и все закреплены: сначала открепи или убери один в /skills."
ADOPT = "Запомнить"
EDIT = "✏️ Править"
DECLINE = "Нет"

ADOPTED_CARD = "Запомнил приём:\n«{text}»"
ADOPTED_RETIRED = "\nОтложил «{victim}» — вернуть можно в /skills."
KNOWN_CARD = "Этот приём у меня уже есть."
DECLINED_CARD = "Не буду. Больше не предложу."
STALE = "Устарело."
FULL = "Сначала освободи место в /skills."
ADOPTED_ANSWER = "Запомнил."
DECLINED_ANSWER = "Не буду."

EDIT_PROMPT = (
    "Напиши приём одной строкой, до {limit} знаков, например: "
    "«Когда <ситуация>: <что делать> — <почему>».\n\nСейчас:\n«{text}»"
)
EDIT_REFUSED = "Так не сохраню: {why}. Нажми ✏️ на карточке ещё раз."
_REFUSALS = {
    "empty": "пустая строка",
    "too_long": "длиннее {limit} знаков",
}
_REFUSED_OTHER = "в тексте похоже на личные данные или опасный совет"

DISABLED = "Приёмы выключены."
LIST_EMPTY = (
    "Приёмов пока нет. Раз в неделю я смотрю, что тебе помогало, и могу предложить "
    "приём карточкой — запишу, только если согласишься."
)
LIST_HEADER = "Приёмы, которые ты одобрил ({count} из {cap}):"
LIST_PENDING = "Ждут ответа на карточке:"
LIST_RETIRED = "Отложены (↩️ — вернуть):"
LIST_FOOTER = "✖ — забыть приём."
FORGOTTEN = "Забыл."
RESTORED = "Вернул."


def edit_key(draft_id: int) -> str:
    return f"{EDIT_KEY}:{draft_id}"


def edit_draft_id(key: str | None) -> int | None:
    """The draft a pending prompt key edits, or None for any other key."""
    if not key or not key.startswith(EDIT_KEY + ":"):
        return None
    raw = key[len(EDIT_KEY) + 1:]
    return int(raw) if raw.isdigit() else None


def _short(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def render_card(session, settings: Settings, row: SkillDraft) -> tuple[str, InlineKeyboardMarkup]:
    old = None
    if row.supersedes_memory_id is not None:
        old = await skills.active_skill(session, row.supersedes_memory_id)
    if old is not None:
        text = PATCH_CARD.format(old=old.text, text=row.text)
    else:
        text = NEW_CARD.format(text=row.text)
        at_cap, victim = await skills.retire_choice(session, settings)
        if at_cap:
            count = len(await skills.active_skills(session))
            note = FULL_NOTE if victim is None else CAP_NOTE
            text += note.format(
                count=count, cap=settings.SKILLS_MAX_ACTIVE,
                victim=_short(victim.text) if victim is not None else "",
            )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=ADOPT, callback_data=f"{CALLBACK_PREFIX}a:{row.id}"),
                InlineKeyboardButton(text=EDIT, callback_data=f"{CALLBACK_PREFIX}e:{row.id}"),
                InlineKeyboardButton(text=DECLINE, callback_data=f"{CALLBACK_PREFIX}d:{row.id}"),
            ]
        ]
    )
    return text, markup


async def run_job(session, settings: Settings, clock: Clock, bot: Bot, payload: dict) -> None:
    """The `skill_card` job: one draft's card, once an allowed moment comes."""
    if not settings.SKILLS_ENABLED:
        return
    draft_id = payload.get("draft_id")
    if not isinstance(draft_id, int):
        return
    row = await session.get(SkillDraft, draft_id, populate_existing=True)
    if row is None or row.state != skills.PROPOSED or row.card_message_id is not None:
        return
    state = await get_state(session)
    if state.chat_id is None:
        return
    if not may_report_now(settings, clock, state):
        raise Deferred(clock.now_utc() + RETRY)
    text, markup = await render_card(session, settings, row)
    message_id = await send_keyboard(bot, state.chat_id, text, markup)
    await skills.mark_card(session, row.id, message_id)
    logger.info("skill card sent", extra={"event": skills.SKILL_CARD})


def _adopted_text(text: str, outcome: skills.Outcome, victim: str | None) -> str:
    if outcome.outcome == skills.KNOWN:
        return KNOWN_CARD
    reply = ADOPTED_CARD.format(text=text)
    if victim is not None:
        reply += ADOPTED_RETIRED.format(victim=_short(victim))
    return reply


async def _victim_text(session, memory_id: int | None) -> str | None:
    if memory_id is None:
        return None
    result = await session.get(Memory, memory_id)
    return result.text if result is not None else None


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
    verb, _, raw_id = data.removeprefix(CALLBACK_PREFIX).partition(":")
    if verb not in ("a", "e", "d", "f", "r") or not raw_id.isdigit() or not settings.SKILLS_ENABLED:
        await answer_callback(bot, callback_id, STALE)
        return
    target = int(raw_id)
    if verb == "a":
        async with sessionmaker() as session:
            _, victim = await skills.retire_choice(session, settings)
            victim_text = victim.text if victim is not None else None
            outcome = await skills.adopt_draft(session, settings, clock, target, message_id=message_id)
            row = await session.get(SkillDraft, target)
        if outcome.outcome == skills.STALE:
            await answer_callback(bot, callback_id, STALE)
            return
        if outcome.outcome == skills.FULL:
            await answer_callback(bot, callback_id, FULL)
            return
        await answer_callback(bot, callback_id, ADOPTED_ANSWER)
        await edit_keyboard(
            bot, chat_id, message_id,
            _adopted_text(row.text, outcome, victim_text if outcome.retired_id else None),
        )
    elif verb == "d":
        async with sessionmaker() as session:
            outcome = await skills.decline_draft(session, clock, target, message_id=message_id)
        if outcome.outcome == skills.STALE:
            await answer_callback(bot, callback_id, STALE)
            return
        await answer_callback(bot, callback_id, DECLINED_ANSWER)
        await edit_keyboard(bot, chat_id, message_id, DECLINED_CARD)
    elif verb == "e":
        async with sessionmaker() as session:
            row = await session.get(SkillDraft, target, populate_existing=True)
            if row is None or row.state != skills.PROPOSED or row.card_message_id != message_id:
                await answer_callback(bot, callback_id, STALE)
                return
            text = EDIT_PROMPT.format(limit=skills.TEXT_MAX, text=row.text)
        await answer_callback(bot, callback_id)
        prompt_id = await send_keyboard(bot, chat_id, text, menu.prompt_markup())
        async with sessionmaker() as session:
            await menu_prompt.open_prompt(session, clock, edit_key(target), prompt_id)
            await session.commit()
    elif verb == "f":
        async with sessionmaker() as session:
            done = await skills.forget_skill(session, target)
        await answer_callback(bot, callback_id, FORGOTTEN if done else STALE)
        if done:
            await _refresh_list(sessionmaker, settings, bot, chat_id, message_id)
    else:  # "r"
        async with sessionmaker() as session:
            outcome = await skills.restore(session, settings, clock, target)
        answer = {skills.ADOPTED: RESTORED, skills.KNOWN: RESTORED, skills.FULL: FULL}
        await answer_callback(bot, callback_id, answer.get(outcome.outcome, STALE))
        if outcome.outcome in (skills.ADOPTED, skills.KNOWN):
            await _refresh_list(sessionmaker, settings, bot, chat_id, message_id)


async def answer_edit(
    sessionmaker, settings: Settings, clock: Clock, bot: Bot, *, chat_id: int, draft_id: int, text: str
) -> str:
    """The ✏️ prompt's reply: adopt the draft as the user's own line.
    Returns the reply to send; edits the card in place when adopted."""
    if not settings.SKILLS_ENABLED:
        return DISABLED
    async with sessionmaker() as session:
        _, victim = await skills.retire_choice(session, settings)
        victim_text = victim.text if victim is not None else None
        outcome = await skills.adopt_draft(
            session, settings, clock, draft_id, message_id=None, text=text
        )
        row = await session.get(SkillDraft, draft_id)
    if outcome.outcome == skills.STALE:
        return STALE
    if outcome.outcome == skills.FULL:
        return FULL
    if outcome.outcome == skills.REFUSED:
        why = _REFUSALS.get(outcome.reason or "", _REFUSED_OTHER).format(limit=skills.TEXT_MAX)
        return EDIT_REFUSED.format(why=why)
    reply = _adopted_text(row.text, outcome, victim_text if outcome.retired_id else None)
    if row.card_message_id is not None:
        await edit_keyboard(bot, chat_id, row.card_message_id, reply)
    return reply


# --- /skills ------------------------------------------------------------------------


def render_list(
    settings: Settings,
    active: list[Memory],
    pending: list[SkillDraft],
    retired: list[SkillDraft],
) -> tuple[str, InlineKeyboardMarkup | None]:
    if not (active or pending or retired):
        return LIST_EMPTY, None
    lines: list[str] = []
    rows: list[list[InlineKeyboardButton]] = []
    if active:
        lines.append(LIST_HEADER.format(count=len(active), cap=settings.SKILLS_MAX_ACTIVE))
        for n, row in enumerate(active, start=1):
            pin = "📌 " if row.pinned else ""
            lines.append(f"{n}. {pin}{row.text}")
        rows += [
            [
                InlineKeyboardButton(text=f"{n} · ✖", callback_data=f"{CALLBACK_PREFIX}f:{row.id}")
                for n, row in chunk
            ]
            for chunk in _chunks(list(enumerate(active, start=1)), 4)
        ]
    if pending:
        lines += ["", LIST_PENDING] if lines else [LIST_PENDING]
        lines += [f"• {row.text}" for row in pending]
    if retired:
        lines += ["", LIST_RETIRED] if lines else [LIST_RETIRED]
        start = len(active) + 1
        numbered = list(enumerate(retired, start=start))
        lines += [f"{n}. {row.text}" for n, row in numbered]
        rows += [
            [
                InlineKeyboardButton(text=f"{n} · ↩️", callback_data=f"{CALLBACK_PREFIX}r:{row.id}")
                for n, row in chunk
            ]
            for chunk in _chunks(numbered, 4)
        ]
    if active:
        lines += ["", LIST_FOOTER]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _chunks(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]


async def _list(sessionmaker, settings: Settings) -> tuple[str, InlineKeyboardMarkup | None]:
    async with sessionmaker() as session:
        active = await skills.active_skills(session)
        pending = [
            row for row in await skills.drafts(session, skills.PROPOSED)
            if row.card_message_id is not None
        ]
        retired = await skills.drafts(session, skills.RETIRED)
    return render_list(settings, active, pending, retired)


async def run_skills(sessionmaker, settings: Settings, bot: Bot, *, chat_id: int) -> None:
    """/skills: the active skills with ✖, the drafts waiting, the retired."""
    if not settings.SKILLS_ENABLED:
        await send_keyboard(bot, chat_id, DISABLED)
        return
    text, markup = await _list(sessionmaker, settings)
    await send_keyboard(bot, chat_id, text, markup)


async def _refresh_list(sessionmaker, settings: Settings, bot: Bot, chat_id: int, message_id: int) -> None:
    text, markup = await _list(sessionmaker, settings)
    await edit_keyboard(bot, chat_id, message_id, text, markup)


__all__ = [
    "CALLBACK_PREFIX",
    "EDIT_KEY",
    "answer_edit",
    "edit_draft_id",
    "edit_key",
    "handle_callback",
    "render_card",
    "render_list",
    "run_job",
    "run_skills",
]
