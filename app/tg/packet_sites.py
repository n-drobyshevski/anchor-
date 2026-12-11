"""Packet sites in Telegram: lists, candidates and «Подобрать сайты»
(app/core/packets.py, app/research/site_suggest.py; docs/decisions.md,
"Packet sites the owner approves").

Three places a candidate reaches the owner here, all with the same two
buttons -- «➕ domain» puts it into its packet, «✖ domain» drops it for
good:

- a /study or `/interests run` job that ended `no_results_filtered`
  having kept candidates: its failure line carries «➕» for the three
  most seen and «Все кандидаты» (`failure_keyboard`, from app/worker.py);
- /menu → Исследования → 🌐 Сайты пакетов → a packet: its sites and its
  open candidates as one message (`send_list`);
- a «Подобрать сайты» run's result (`send_suggest_results`), one message
  listing what it found, «domain — why».

**Callback data** is short, under Telegram's 64 bytes: `ps:a:<id>:<epoch>`
and `ps:x:<id>:<epoch>` (a candidate's row id and its six-character
epoch, so a button from before /delete -- which restarts the ids -- is
stale, not a tap on whichever domain took the id), `ps:l:<packet>` (the
list) and `ps:s:<packet>` (a run). A tap answers with a toast and drops
that candidate's buttons from the message, keeping the rest. The prefix
is Telegram only (app/web/ingress.py's BLOCKED_CALLBACK_PREFIX): what
research may read is not decided from the web chat.

A `why` is web-derived text, already screened (site_suggest.validate);
it is shown here and goes nowhere else. Logs: codes and counts only,
never a domain.
"""

from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Settings
from app.core import clock as clock_module
from app.core import packets
from app.core.clock import Clock
from app.core.report import may_report_now
from app.core.state import get_state
from app.research import site_suggest
from app.tg import research as research_ui
from app.tg.send import answer_callback, send_keyboard

logger = logging.getLogger(__name__)

PREFIX = "ps:"

OFF = "Сайты пакетов выключены."
STALE = research_ui.STALE

LIST_HEAD = "🌐 Сайты {packet}: {domains}."
LIST_EMPTY = "🌐 В {packet} пока нет сайтов."
CANDIDATES_HEAD = "Кандидаты — ➕ добавить, ✖ больше не предлагать:"
NO_CANDIDATES = "Кандидатов нет. «Подобрать сайты» поищет новые по твоим темам."
MORE_CANDIDATES = "И ещё {n} — в Mini App: Знания → Исследования."
# Candidates one message shows with buttons.
LIST_MAX = 8
# The failure line's «➕» buttons.
FAILURE_MAX = 3

ADD_LABEL = "➕ {domain}"
DISMISS_LABEL = "✖ {domain}"
ALL_LABEL = "Все кандидаты"
SUGGEST_LABEL = "💡 Подобрать сайты"

# A tap's toast, by app/core/packets.py's outcome codes.
ADDED_TEXT = "Добавил {domain} в {packet}."
DISMISSED_TEXT = "Больше не предложу {domain}."
DECIDE_TEXTS = {
    packets.OFF: OFF,
    packets.STALE: STALE,
    packets.FULL: "В пакете уже максимум сайтов — сначала убери лишний.",
    packets.PROXY: "Не подойдёт: такой сайт показывает копии чужих страниц.",
    packets.INVALID: "Это не похоже на домен сайта.",
}

# «Подобрать сайты»: the reply to the tap, by site_suggest's codes.
SUGGEST_QUEUED = "Подбираю сайты для {packet}. Пришлю, когда будут."
SUGGEST_WAIT = "Подписка на лимите до {time} — подберу тогда."
SUGGEST_REFUSALS = {
    site_suggest.DISABLED: OFF,
    site_suggest.UNKNOWN_PACKET: research_ui.UNKNOWN_PACKET_REPLY,
    site_suggest.BUSY: "Уже подбираю — дождись предыдущего подбора.",
    site_suggest.QUOTA: "На сегодня подбор сайтов исчерпан.",
    site_suggest.CAP: research_ui.READ_REFUSALS[research_ui.research_jobs.CAP],
    site_suggest.SUB_BUSY: "Подписка Claude на лимите надолго — подбор не запускаю.",
}

# The run's result.
RESULT_HEAD = "💡 Сайты для {packet}:"
RESULT_LINE = "{n}. {domain} — {why}"
RESULT_EMPTY = "💡 Новых сайтов для {packet} не нашлось."
RESULT_FAILED = "💡 Не получилось подобрать сайты: {error}."
RESULT_ERRORS = {
    site_suggest.PARSE_FAIL: "модель ответила не по форме",
    site_suggest.INTERRUPTED: "задание прервалось",
    site_suggest.DISABLED: "сайты пакетов выключены",
}


def _short(domain: str) -> str:
    """A domain for a button label: Telegram cuts long labels anyway, and a
    button that reads as one is easier to tap."""
    return domain if len(domain) <= 40 else domain[:39] + "…"


def _decision_row(candidate: packets.Candidate) -> list[InlineKeyboardButton]:
    tail = f"{candidate.id}:{candidate.epoch}"
    return [
        InlineKeyboardButton(
            text=ADD_LABEL.format(domain=_short(candidate.domain)), callback_data=f"ps:a:{tail}"
        ),
        InlineKeyboardButton(
            text=DISMISS_LABEL.format(domain=_short(candidate.domain)),
            callback_data=f"ps:x:{tail}",
        ),
    ]


def failure_keyboard(
    packet: str, candidates: list[packets.Candidate]
) -> InlineKeyboardMarkup | None:
    """A `no_results_filtered` line's buttons: «➕» for the FAILURE_MAX most
    seen candidates and «Все кандидаты». None with no candidate."""
    if not candidates:
        return None
    rows = [
        [
            InlineKeyboardButton(
                text=ADD_LABEL.format(domain=_short(c.domain)),
                callback_data=f"ps:a:{c.id}:{c.epoch}",
            )
        ]
        for c in candidates[:FAILURE_MAX]
    ]
    rows.append([InlineKeyboardButton(text=ALL_LABEL, callback_data=f"ps:l:{packet}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def render_list(
    packet: str, domains: tuple[str, ...], candidates: list[packets.Candidate]
) -> tuple[str, InlineKeyboardMarkup]:
    """A packet's sites and its open candidates, «➕» / «✖» for the first
    LIST_MAX, and «Подобрать сайты»."""
    lines = [
        LIST_HEAD.format(packet=packet, domains=", ".join(domains))
        if domains
        else LIST_EMPTY.format(packet=packet)
    ]
    shown = candidates[:LIST_MAX]
    if shown:
        lines.append("")
        lines.append(CANDIDATES_HEAD)
        for candidate in shown:
            lines.append(_candidate_line(candidate))
        if len(candidates) > LIST_MAX:
            lines.append(MORE_CANDIDATES.format(n=len(candidates) - LIST_MAX))
    else:
        lines.append(NO_CANDIDATES)
    rows = [_decision_row(candidate) for candidate in shown]
    rows.append([InlineKeyboardButton(text=SUGGEST_LABEL, callback_data=f"ps:s:{packet}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _candidate_line(candidate: packets.Candidate) -> str:
    if candidate.why:
        return f"• {candidate.domain} — {candidate.why}"
    return f"• {candidate.domain} · в поиске {candidate.seen_count}×"


def render_result(
    run: site_suggest.RunView, candidates: list[packets.Candidate]
) -> tuple[str, InlineKeyboardMarkup | None]:
    """A finished run's one message."""
    if run.status == "failed":
        error = RESULT_ERRORS.get(run.error_code or "") or research_ui.error_phrase(run.error_code)
        return RESULT_FAILED.format(error=error), None
    if not candidates:
        return RESULT_EMPTY.format(packet=run.packet), None
    lines = [RESULT_HEAD.format(packet=run.packet)]
    for n, candidate in enumerate(candidates, start=1):
        lines.append(
            RESULT_LINE.format(n=n, domain=candidate.domain, why=candidate.why or "—")
        )
    rows = [_decision_row(candidate) for candidate in candidates]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


# --- sending --------------------------------------------------------------------


async def list_view(sessionmaker, settings: Settings, packet: str):
    async with sessionmaker() as session:
        lists = await packets.effective(session, settings)
        candidates = await packets.open_candidates(session, packet)
    return render_list(packet, lists[packet], candidates)


async def send_list(sessionmaker, bot: Bot, settings: Settings, *, chat_id: int, packet: str) -> None:
    """The list message for one packet (the menu's `sites_<p>`, «Все
    кандидаты»)."""
    if not packets.writable(settings):
        await bot.send_message(chat_id, OFF)
        return
    if packet not in packets.PACKETS:
        await bot.send_message(chat_id, research_ui.UNKNOWN_PACKET_REPLY)
        return
    text, markup = await list_view(sessionmaker, settings, packet)
    await send_keyboard(bot, chat_id, text, markup)


async def run_suggest(
    sessionmaker, settings: Settings, clock: Clock, *, timezone: str, packet: str
) -> str:
    """Queue a «Подобрать сайты» run; the reply text."""
    async with sessionmaker() as session:
        run = await site_suggest.enqueue_site_suggest(
            session, settings, clock, timezone=timezone, packet=packet
        )
    if run.refusal is not None:
        return SUGGEST_REFUSALS.get(run.refusal, OFF)
    if run.wait_until is not None:
        local = clock_module.to_local(run.wait_until, timezone)
        today = clock_module.local_date(clock, timezone)
        stamp = local.strftime("%H:%M" if local.date() == today else "%d.%m %H:%M")
        return SUGGEST_WAIT.format(time=stamp)
    return SUGGEST_QUEUED.format(packet=packet)


async def send_suggest_results(sessionmaker, bot: Bot, settings: Settings, clock: Clock) -> int:
    """Every finished «Подобрать сайты» run not yet sent, when a report may
    go out now (quiet hours, a pause and /quiet hold it). Returns how
    many went out."""
    async with sessionmaker() as session:
        user_state = await get_state(session)
        runs = await site_suggest.unsent(session, clock.now_utc())
    if not runs or not may_report_now(settings, clock, user_state):
        return 0
    sent = 0
    for run in runs:
        async with sessionmaker() as session:
            candidates = await packets.suggested_by(session, run.id)
        text, markup = render_result(run, candidates)
        message_id = await send_keyboard(bot, user_state.chat_id, text, markup)
        async with sessionmaker() as session:
            await site_suggest.mark_sent(session, run.id, message_id, clock.now_utc())
        sent += 1
        logger.info(
            "site suggest result sent",
            extra={"site_suggest_id": run.id, "count": len(candidates)},
        )
    return sent


# --- taps ------------------------------------------------------------------------


def _without(markup: InlineKeyboardMarkup | None, candidate_id: int) -> InlineKeyboardMarkup | None:
    """`markup` with both buttons of one candidate taken out, and rows
    left empty dropped."""
    if markup is None:
        return None
    rows = []
    for row in markup.inline_keyboard:
        kept = []
        for button in row:
            parts = (button.callback_data or "").split(":")
            if len(parts) == 4 and parts[0] == "ps" and parts[1] in ("a", "x") and parts[2] == str(candidate_id):
                continue
            kept.append(button)
        if kept:
            rows.append(kept)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def _drop_buttons(bot: Bot, chat_id: int, message_id: int, markup, candidate_id: int) -> None:
    if markup is None or (message_id < 0 and not getattr(bot, "is_web_sink", False)):
        return
    new = _without(markup, candidate_id)
    try:
        await bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=new
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def handle_callback(
    sessionmaker,
    bot: Bot,
    settings: Settings,
    clock: Clock,
    *,
    callback_id: str,
    chat_id: int,
    message_id: int,
    data: str,
    markup: InlineKeyboardMarkup | None = None,
) -> None:
    """`ps:a|x:<id>:<epoch>`, `ps:l:<packet>`, `ps:s:<packet>`. Always
    answered; anything malformed is stale."""
    parts = data.split(":")
    if not packets.writable(settings):
        await answer_callback(bot, callback_id, OFF)
        return
    if len(parts) == 4 and parts[1] in (packets.TAP_ADD, packets.TAP_DISMISS):
        try:
            candidate_id = int(parts[2])
        except ValueError:
            await answer_callback(bot, callback_id, STALE)
            return
        async with sessionmaker() as session:
            outcome = await packets.decide(
                session,
                settings,
                candidate_id=candidate_id,
                epoch=parts[3],
                action=parts[1],
                now=clock.now_utc(),
            )
        if outcome.code == packets.OK:
            # `_short`: a toast holds 200 characters, a domain up to 253,
            # and a toast Telegram refuses would raise after the change
            # is already committed.
            text = (ADDED_TEXT if parts[1] == packets.TAP_ADD else DISMISSED_TEXT).format(
                domain=_short(outcome.domain or ""), packet=outcome.packet
            )
        else:
            text = DECIDE_TEXTS.get(outcome.code, STALE)
        await answer_callback(bot, callback_id, text)
        if outcome.code in (packets.OK, packets.STALE):
            await _drop_buttons(bot, chat_id, message_id, markup, candidate_id)
        return
    if len(parts) == 3 and parts[1] in ("l", "s") and parts[2] in packets.PACKETS:
        packet = parts[2]
        if parts[1] == "l":
            await answer_callback(bot, callback_id)
            await send_list(sessionmaker, bot, settings, chat_id=chat_id, packet=packet)
            return
        async with sessionmaker() as session:
            timezone = (await get_state(session)).timezone
        reply = await run_suggest(sessionmaker, settings, clock, timezone=timezone, packet=packet)
        await answer_callback(bot, callback_id, reply)
        return
    await answer_callback(bot, callback_id, STALE)


__all__ = [
    "ALL_LABEL",
    "DECIDE_TEXTS",
    "OFF",
    "PREFIX",
    "SUGGEST_REFUSALS",
    "failure_keyboard",
    "handle_callback",
    "list_view",
    "render_list",
    "render_result",
    "run_suggest",
    "send_list",
    "send_suggest_results",
]
