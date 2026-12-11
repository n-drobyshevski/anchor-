"""/web: a question answered from the open web (docs/decisions.md S2).

Everything Telegram-shaped about /web lives here: the command's gates
and replies, the answer message, and «Сохранить карточкой» under it.
The job itself is app/research/jobs.py's (`enqueue_web`, `_run_web`):
one search on the research role, up to two pages of any public site
read by our own fetcher, and an answer of two to four sentences, each
quoting its page verbatim (app/research/distill.py's answer mode).

**Out of character, like /read and /study.** Not a persona turn: the
question is never stored as a chat message, the persona never sees it
or the answer, and nothing here reaches the model that talks. Only the
question leaves, for the search provider; never a transcript, a
memory, a note or state.

**The gates, in order** (`run_web`), before anything is queued:

1. A pause word in the question wins, as it wins everywhere: a hard one
   is a hard pause (turn.run_hard_pause, the same reply), a soft one
   lowers the intensity as a chat message would, and neither searches.
2. A hard pause (the persona off: /out, a pause word, a welfare turn)
   refuses: the answer could not be delivered anyway (`may_report_now`).
3. The cheap refusals (`research_jobs.web_refusal`): the switches, an
   empty or over-long question, the day's quota, the money cap -- so a
   question refused anyway costs no classifier call.
4. Welfare, on the question alone: the classifier on the safety
   provider (it runs beside every chat turn already), and the fixed
   term list as its backstop when it gives nothing usable -- the rule
   app/core/turn.py applies. A `real` verdict is a welfare turn
   (turn.run_welfare_turn), and nothing is searched.
5. `enqueue_web`, which asks the subscription's guard: a busy Claude
   subscription queues the job for its reset («поищу тогда»).

**The answer is a message of its own** (`send_web_answers`), sent from
app/worker.py once the job is done and from the heartbeat while one is
held: quiet hours, /quiet and a pause hold it (`may_report_now`), and
an answer older than `WEB_ANSWER_TTL` by then is not sent at all. It is
stored as an out-of-character canned row, so it stays out of the
persona transcript, the extractor and the summaries, and goes in
/export. The job's `offered_at` says it went out.

A web job chat started on its own (app/core/web_auto.py, behind
WEB_AUTO_ENABLED) is answered the same way, from the same place; its
message opens with the query it searched.

**«Сохранить карточкой»** (`ws:s:<job_id>`) adopts the answer's
sentences through the ordinary adopt path (app/core/cards.py): one
`technique` memory each, deduplicated, audited, a hidden one never.
"""

from __future__ import annotations

import decimal
import logging

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Settings
from app.core import cards, pause, safety_events, turn, welfare, welfare_terms
from app.core import clock as clock_module
from app.core.clock import Clock
from app.core.report import may_report_now
from app.core.spend import priced
from app.core.state import get_state, update_state
from app.db.models import Message, SpendLedger
from app.llm import claude_sub
from app.llm.provider import LLMProvider
from app.research import jobs as research_jobs
from app.tg import research as research_ui
from app.tg.send import MESSAGE_LIMIT, answer_callback, send_keyboard, send_reply

logger = logging.getLogger(__name__)

SAVE_PREFIX = "ws:s:"

DISABLED = "Поиск в сети выключен."
USAGE = "Что найти в сети? Напиши так: /web как заваривать улун."
ACCEPTED = "Ищу в сети. Ответ пришлю отдельным сообщением."
# The plan's words for a busy subscription (the job waits for the reset).
SUB_WAIT = "Подписка на лимите до {time} — поищу тогда."
SUB_TOO_LONG = "Подписка Claude на лимите до {time} — так долго ждать не буду, поиск не запускаю."
PAUSED = "Сейчас пауза — в сеть не хожу. Вернуться: /in."
SOFT_PAUSE = "Сбавляю. Поиск не запускаю."
QUOTA = "На сегодня лимит поиска в сети исчерпан."
TOO_LONG = f"Слишком длинный вопрос — уложись в {research_jobs.QUERY_MAX} символов."

REFUSALS = {
    research_jobs.DISABLED: DISABLED,
    research_jobs.EMPTY_TOPIC: USAGE,
    research_jobs.TOPIC_TOO_LONG: TOO_LONG,
    research_jobs.QUOTA: QUOTA,
    research_jobs.CAP: research_ui.READ_REFUSALS[research_jobs.CAP],
}

# The answer message.
ANSWER_MARK = "🔎"
SOURCES = "Источники:"
NOTHING = f"{ANSWER_MARK} Ничего надёжного не нашлось."
HIDDEN_NOTE = "Часть ответа скрыта: она касается здоровья или рисков."
HIDDEN_ALL = f"{ANSWER_MARK} Ответ касается здоровья или рисков — не показываю его."
# A search chat started on its own (app/core/web_auto.py): the message
# names the query, since the user did not type it as one.
AUTO_HEAD = "Поиск в сети по твоему сообщению: «{query}»."
FAILED = f"{ANSWER_MARK} " + research_ui.FAILED_TEXT

SAVE_LABEL = "💾 Сохранить карточкой"
SAVED = "Сохранено в приёмы."
ALREADY_SAVED = "Уже сохранено."
STALE = research_ui.STALE


def _stamp(clock: Clock, timezone: str, moment) -> str:
    """HH:MM in the user's time, with the date when it is not today."""
    local = clock_module.to_local(moment, timezone)
    today = clock_module.local_date(clock, timezone)
    return local.strftime("%H:%M" if local.date() == today else "%d.%m %H:%M")


async def _ledger_welfare(sessionmaker, settings: Settings, clock: Clock, timezone: str, response) -> None:
    """The classifier's call, ledgered whatever it concluded (it was
    billed), as app/core/turn.py ledgers a chat turn's."""
    if response is None:
        return
    cost = priced(response.usage, settings, model=response.model)
    async with sessionmaker() as session:
        session.add(
            SpendLedger(
                local_date=clock_module.local_date(clock, timezone),
                category=welfare.WELFARE_CATEGORY,
                model=response.model,
                tokens_in=response.usage.input_tokens,
                tokens_cached=response.usage.cached_tokens,
                tokens_out=response.usage.output_tokens,
                usd_cost=cost.usd,
                cost_source=cost.source,
            )
        )
        await session.commit()


async def welfare_real(
    sessionmaker,
    settings: Settings,
    clock: Clock,
    safety_provider: LLMProvider | None,
    *,
    query: str,
    timezone: str,
) -> bool:
    """Is the question a welfare signal (module docstring, gate 4)?

    The classifier sees the question alone, as one line, like the last
    line of a chat turn's input; its call is ledgered and its outcome
    recorded (safety_events), as for a chat turn. When it gives nothing
    usable -- or there is no safety provider -- the fixed term list
    decides. Never raises (welfare.classify does not)."""
    if safety_provider is None:
        return welfare_terms.hit(query)
    verdict, response, outcome = await welfare.classify(safety_provider, settings, [], query)
    await _ledger_welfare(sessionmaker, settings, clock, timezone, response)
    fallback = outcome != welfare.OK and welfare_terms.hit(query)
    await safety_events.record(
        sessionmaker,
        clock=clock,
        timezone=timezone,
        kind=safety_events.WELFARE,
        outcome=welfare.FALLBACK_HIT if fallback else outcome,
        model=response.model if response is not None else None,
    )
    return fallback or verdict.is_real(settings)


async def run_web(
    sessionmaker,
    bot: Bot,
    settings: Settings,
    clock: Clock,
    *,
    safety_provider: LLMProvider | None,
    chat_id: int,
    update_id: int,
    query: str,
    scene_id: int | None = None,
) -> None:
    """/web <вопрос>: the gates (module docstring), then the job, and
    the one reply that says which. Every reply goes out through the
    update's own canned row (or the pause and welfare paths, which key
    on it too), so a replay sends nothing twice. The caller has already
    checked the update is new (`_once`)."""
    query = query.strip()

    async def reply(text: str) -> None:
        await turn.send_command_reply(
            sessionmaker, bot, clock=clock, chat_id=chat_id, update_id=update_id,
            text=text, scene_id=scene_id,
        )

    level = pause.match(query)
    if level == "hard":
        await turn.run_hard_pause(
            sessionmaker, bot, clock=clock, chat_id=chat_id, update_id=update_id,
            scene_id=scene_id,
        )
        return
    async with sessionmaker() as session:
        user_state = await get_state(session)
        if level == "soft":
            await update_state(session, "intensity", max(1, user_state.intensity - 1), "pause")
    if level == "soft":
        await reply(SOFT_PAUSE)
        return
    if not user_state.persona_active:
        await reply(PAUSED)
        return
    timezone = user_state.timezone

    async with sessionmaker() as session:
        refusal = await research_jobs.web_refusal(
            session, settings, clock, timezone=timezone, query=query
        )
    if refusal is not None:
        await reply(REFUSALS.get(refusal, DISABLED))
        return

    if await welfare_real(
        sessionmaker, settings, clock, safety_provider, query=query, timezone=timezone
    ):
        logger.info("web question went to welfare", extra={"update_id": update_id})
        await turn.run_welfare_turn(
            sessionmaker, bot, settings, safety_provider, clock=clock, chat_id=chat_id,
            update_id=update_id, user_text=query, scene_id=scene_id, discarded=None,
            timezone=timezone,
        )
        return

    async with sessionmaker() as session:
        run = await research_jobs.enqueue_web(
            session, settings, clock, timezone=timezone, query=query
        )
    if run.refusal == research_jobs.SUB_BUSY:
        await reply(SUB_TOO_LONG.format(time=_stamp(clock, timezone, run.wait_until)))
    elif run.refusal is not None:
        await reply(REFUSALS.get(run.refusal, DISABLED))
    elif run.wait_until is not None:
        await reply(SUB_WAIT.format(time=_stamp(clock, timezone, run.wait_until)))
    else:
        await reply(ACCEPTED)


# --- the answer ------------------------------------------------------------------


def answer_text(answer: research_jobs.WebAnswer) -> str:
    """The answer message: the sentences, each marked with its source's
    number, then the sources -- the addresses our fetcher read, set by
    code, never by the model. Only the pages a shown sentence quotes are
    listed, numbered in the order they are first cited.

    A job that failed says why, in research's words (never the raw
    code); one that found nothing, or nothing safe to show, says that.
    A search chat started on its own opens with the query it searched
    (`AUTO_HEAD`)."""
    text = _answer_body(answer)
    if answer.auto and answer.query:
        head = f"{ANSWER_MARK} " + AUTO_HEAD.format(query=answer.query)
        text = head + "\n\n" + text.removeprefix(f"{ANSWER_MARK} ")
    return text


def _answer_body(answer: research_jobs.WebAnswer) -> str:
    if answer.status != "done":
        if answer.error_code in research_ui.SUBSCRIPTION_RU:
            return f"{ANSWER_MARK} " + research_ui.subscription_notice(answer.error_code)
        return FAILED.format(
            error=research_ui.ERROR_RU.get(answer.error_code, research_ui.ERROR_RU_FALLBACK)
        )
    if not answer.sentences:
        return HIDDEN_ALL if answer.hidden else NOTHING
    numbers: dict[str, int] = {}
    parts = []
    for sentence in answer.sentences:
        number = numbers.setdefault(sentence.source_url, len(numbers) + 1)
        parts.append(f"{sentence.text} [{number}]")
    lines = [f"{ANSWER_MARK} " + " ".join(parts)]
    if answer.hidden:
        lines.append(HIDDEN_NOTE)
    lines.append(SOURCES + "\n" + "\n".join(f"{n}. {url}" for url, n in numbers.items()))
    return "\n\n".join(lines)


def answer_keyboard(answer: research_jobs.WebAnswer) -> InlineKeyboardMarkup | None:
    """«Сохранить карточкой» while any shown sentence is still pending."""
    if not any(sentence.status == "pending" for sentence in answer.sentences):
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=SAVE_LABEL, callback_data=f"{SAVE_PREFIX}{answer.job_id}")]
        ]
    )


async def send_web_answers(sessionmaker, bot: Bot, settings: Settings, clock: Clock) -> int:
    """Every finished /web answer that has not gone out, when a report
    may go out now (module docstring). Each is sent, then stored as an
    out-of-character canned row and its job stamped `offered_at`, in one
    commit -- a crash between the send and the commit sends it again,
    never loses it. Returns how many were sent."""
    async with sessionmaker() as session:
        user_state = await get_state(session)
    if not may_report_now(settings, clock, user_state):
        return 0
    async with sessionmaker() as session:
        job_ids = await research_jobs.unsent_web_answers(session, clock.now_utc())
    sent = 0
    for job_id in job_ids:
        async with sessionmaker() as session:
            answer = await research_jobs.web_answer(session, job_id)
        if answer is None:
            continue
        text = answer_text(answer)
        markup = answer_keyboard(answer)
        if answer.error_code in claude_sub.UNAVAILABLE:
            # This message already says the subscription is unavailable:
            # the worker's separate notice would repeat it.
            claude_sub.take_notice()
        if markup is not None and len(text) <= MESSAGE_LIMIT:
            await send_keyboard(bot, user_state.chat_id, text, markup)
        else:
            await send_reply(bot, user_state.chat_id, text)
        now = clock.now_utc()
        async with sessionmaker() as session:
            if await research_jobs.mark_web_offered(session, job_id, now):
                session.add(
                    Message(
                        role="assistant",
                        content=text,
                        ooc=True,
                        kind=turn.CANNED_KIND,
                        sent_at=now,
                        usd_cost=decimal.Decimal(0),
                    )
                )
            await session.commit()
        sent += 1
        logger.info(
            "web answer sent",
            extra={"job_id": job_id, "cards": len(answer.sentences), "error_code": answer.error_code or ""},
        )
    return sent


async def handle_save_callback(
    sessionmaker,
    bot: Bot,
    clock: Clock,
    *,
    callback_id: str,
    chat_id: int,
    message_id: int,
    data: str,
) -> None:
    """`ws:s:<job_id>`: adopt the answer's pending sentences
    (cards.adopt, one at a time, each idempotent), say so as a toast,
    and take the button away. A second press finds nothing pending and
    says it is already saved; a job with no adopted sentence left to
    find (expired, or not a /web job) is stale."""
    try:
        job_id = int(data[len(SAVE_PREFIX):])
    except ValueError:
        await answer_callback(bot, callback_id, STALE)
        return

    adopted = 0
    async with sessionmaker() as session:
        for card_id in await research_jobs.web_card_ids(session, job_id):
            if await cards.adopt(session, card_id, clock=clock) == cards.ADOPTED:
                adopted += 1
        await session.commit()
        answer = await research_jobs.web_answer(session, job_id)
    if adopted:
        toast = SAVED
    elif answer is not None and any(s.status == "adopted" for s in answer.sentences):
        toast = ALREADY_SAVED
    else:
        toast = STALE
    await answer_callback(bot, callback_id, toast)
    logger.info("web answer saved", extra={"job_id": job_id, "cards": adopted})
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
    except Exception as exc:  # noqa: BLE001 - the cards are adopted; the button is cosmetic
        logger.warning("web answer keyboard not removed", extra={"event": type(exc).__name__})
