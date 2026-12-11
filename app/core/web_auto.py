"""Chat that starts a web search on its own (docs/decisions.md S2), behind `WEB_AUTO_ENABLED`.

/web (app/tg/web_search.py) is the explicit way to ask the open web.
This module is the other way in: a chat message that asks for something
worth looking up starts the same job by itself, and its answer arrives
after the reply as a message of its own, marked «🔎».

**Two single-shot calls, never one with a tool.** The persona's call is
untouched: it gets no tool, no query and no answer, now or later. Beside
it, app/core/turn.py starts `detect()` -- one strict-JSON call on the
research role (`research_provider`) that sees the user's latest message
alone: no transcript, no memory, no notes, no state, not even the date.
It answers `{search, query}`, so the query can only be built from that
one message. Safety invariant 4 (no tools, no agent loop on a persona
turn) and phase-4 invariant 1 (fetched web text never reaches the
persona) both stand: the job is /web's own (`research_jobs.enqueue_web`,
`auto=True`), and its answer is stored out of character like /web's,
which keeps it out of the persona transcript, the extractor and the
summaries.

**When the detector runs** (app/core/turn.py): a turn in persona mode
that the welfare classifier runs beside, with no pause word of either
level, on an ordinary chat message (never a check-in's synthetic line),
with WEB_AUTO_ENABLED and /web's own two switches on, a message the
prefilter lets through (`prefilter_hit`), and room left (`has_room`):
in today's WEB_AUTO_PER_DAY, so a day whose searches are spent costs no
detector call at all; in today's WEB_AUTO_DETECT_PER_DAY, the detector's
own calls, since a call that decides "no search" spends no search; and,
when the research role runs on the Claude subscription, in the first
half of today's CLAUDE_SUB_MAX_CALLS_PER_DAY, so that classifying chat
never spends the calls research, the deep role and the garden wait for.

**It runs beside the reply, not in front of it.** turn.py starts it as
a task when the persona's call starts and reads it only after the reply
is delivered (`Detection`), so a slow detector -- the Claude
subscription starts a process per call -- never delays the reply. A
turn that ends early (a welfare turn, a failed or refused reply) drops
it: a call still running is cancelled, one that finished is ledgered.

**When it searches** (`after_reply`): the turn's welfare check gave a
clear verdict that is not `real` (a welfare turn never gets here, and
neither does a search when the classifier gave nothing usable), the
term list does not fire on the query and it carries no pause word, and
`enqueue_web` takes it: the quota and the money cap again, then the
Claude subscription's guard. A busy subscription queues it for the
reset and says so in one line; anything else refused is logged as a
code and dropped silently -- the user asked the bot for nothing, so
there is nothing to refuse.

Fails open like app/planner/intent.py: a timeout, a provider error (a
busy subscription included) or a reply that does not parse means no
search, never a failed turn.

**What leaves:** the user's latest message, to the research role's
model, for the detector -- as the welfare classifier's model reads it
already -- and the query, for the search. Never a transcript, a memory,
a note or state. Logs carry codes and ids only (app/log.py).
"""

from __future__ import annotations

import asyncio
import datetime
import decimal
import json
import logging
import re

from aiogram import Bot
from sqlalchemy import func, select

from app.config import Settings
from app.core import clock as clock_module
from app.core import pause, welfare, welfare_terms
from app.core.clock import Clock
from app.core.spend import priced
from app.db.models import Message, SpendLedger
from app.llm import claude_sub
from app.llm import models as llm_models
from app.llm.provider import JSONSchema, LLMMessage, LLMProvider
from app.research import jobs as research_jobs
from app.tg.send import send_reply

logger = logging.getLogger(__name__)

__all__ = [
    "Detection",
    "after_reply",
    "detect",
    "detector_calls_today",
    "has_room",
    "prefilter_hit",
    "research_provider",
    "wanted",
]

# spend_ledger.category of the detector's call.
WEB_AUTO_CATEGORY = "web_auto"
CONVERSATION_ID = "anchor-web-auto"
# The detector's own limit. Generous on purpose: it runs beside the
# reply, not in front of it (module docstring), and the subscription
# starts a process per call.
DETECT_TIMEOUT_SECONDS = 60

# The prefilter. Most chat is not a question for the web, and a miss
# costs nothing: a question mark, or a word that asks to look something
# up. A long message is a story, not a question to search.
PREFILTER_MAX_CHARS = 1000
_TRIGGERS = (
    "найди", "найти", "поищи", "поискать", "погугли", "загугли", "гугл",
    "в интернете", "в сети", "look up", "search", "google",
)
PREFILTER_RE = re.compile("|".join(re.escape(word) for word in _TRIGGERS), re.IGNORECASE)

DETECT_SCHEMA = JSONSchema(
    name="anchor_web_auto",
    strict=True,
    schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["search", "query"],
        "properties": {
            "search": {
                "type": "boolean",
                "description": "true only if answering needs a look at the web",
            },
            "query": {
                "type": "string",
                "description": "a short search query from this message alone; empty if search is false",
            },
        },
    },
)

DETECT_PROMPT = (
    "Ниже одно сообщение пользователя из личного чата. Реши, нужен ли, "
    "чтобы на него ответить, поиск в интернете: проверяемые факты, "
    "сведения о мире, цены, расписания, новости, инструкции -- то, что "
    "надёжнее найти, чем вспомнить. Для разговора, чувств, мнений, "
    "советов о жизни, планов и всего о самом пользователе поиск не нужен.\n"
    "Если нужен -- search: true, query: короткий поисковый запрос (до "
    f"{research_jobs.QUERY_MAX} символов), составленный только из этого "
    "сообщения, без имён, мест и других личных подробностей.\n"
    "Если не нужен -- search: false, query: пустая строка."
)

# The line for a search that waits for the Claude subscription.
WAIT = "🔎 Поищу в сети «{query}» после {time}: подписка Claude пока на лимите."


def prefilter_hit(text: str) -> bool:
    text = text or ""
    return len(text) <= PREFILTER_MAX_CHARS and ("?" in text or bool(PREFILTER_RE.search(text)))


def wanted(settings: Settings, text: str) -> bool:
    """The switches and the prefilter: the free half of the module
    docstring's "when the detector runs". turn.py checks the rest."""
    return research_jobs.web_auto_enabled(settings) and prefilter_hit(text)


async def has_room(session, settings: Settings, clock: Clock, *, timezone: str) -> bool:
    """A detector call may run now (module docstring): today's
    WEB_AUTO_PER_DAY and WEB_AUTO_DETECT_PER_DAY are not spent, and on
    the subscription, today's calls are under half its daily cap."""
    today = clock_module.local_date(clock, timezone)
    used = await research_jobs.web_used_today(session, today, auto=True)
    if used >= settings.WEB_AUTO_PER_DAY:
        return False
    if await detector_calls_today(session, today) >= settings.WEB_AUTO_DETECT_PER_DAY:
        return False
    if claude_sub.is_claude_sub(llm_models.effective_model(settings, "research")):
        calls = await claude_sub.calls_today(session, clock, timezone)
        if calls >= settings.CLAUDE_SUB_MAX_CALLS_PER_DAY // 2:
            return False
    return True


async def detector_calls_today(session, local_date: datetime.date) -> int:
    """The detector's calls ledgered on `local_date` (`_ledger`), against
    WEB_AUTO_DETECT_PER_DAY."""
    count = await session.scalar(
        select(func.count())
        .select_from(SpendLedger)
        .where(SpendLedger.local_date == local_date, SpendLedger.category == WEB_AUTO_CATEGORY)
    )
    return int(count or 0)


def research_provider(settings: Settings, safety_provider: LLMProvider) -> LLMProvider:
    """The research role (RESEARCH_MODEL, else the safety model), which
    the detector runs on, as the search it may start does."""
    return research_jobs.build_research_provider(settings, safety_provider)


def _query(raw_text: str) -> str | None:
    """The query from a detector reply, or None: not JSON, not asking for
    a search, or a query empty or over the job's own cap."""
    try:
        payload = json.loads(raw_text)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("search") is not True:
        return None
    query = payload.get("query")
    if not isinstance(query, str):
        return None
    query = " ".join(query.split())
    if not query or len(query) > research_jobs.QUERY_MAX:
        return None
    return query


async def detect(
    provider: LLMProvider, settings: Settings, *, user_text: str
) -> tuple[str | None, object | None]:
    """`(query, response)`: the query to search for, or None, and the
    call's response for the ledger (None when no call came back).

    The call sees `DETECT_PROMPT` and `user_text`, nothing else. Never
    raises (module docstring); a cancelled task is cancelled."""
    try:
        response = await asyncio.wait_for(
            provider.complete(
                [
                    LLMMessage(role="system", content=DETECT_PROMPT),
                    LLMMessage(role="user", content=user_text),
                ],
                conversation_id=CONVERSATION_ID,
                json_schema=DETECT_SCHEMA,
            ),
            timeout=DETECT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning("web auto detector timed out", extra={"event": "TimeoutError"})
        return None, None
    except Exception as exc:  # noqa: BLE001 - fails open, module docstring
        # app/log.py: the exception's type name only, never its message.
        logger.warning("web auto detector failed", extra={"event": type(exc).__name__})
        return None, None
    return _query(response.text), response


async def _ledger(sessionmaker, settings: Settings, clock: Clock, timezone: str, response) -> None:
    """The detector's call, ledgered whatever it concluded: a call that
    ran was billed (or, on the subscription, counted)."""
    if response is None:
        return
    cost = priced(response.usage, settings, model=response.model)
    async with sessionmaker() as session:
        session.add(
            SpendLedger(
                local_date=clock_module.local_date(clock, timezone),
                category=WEB_AUTO_CATEGORY,
                model=response.model,
                tokens_in=response.usage.input_tokens,
                tokens_cached=response.usage.cached_tokens,
                tokens_out=response.usage.output_tokens,
                usd_cost=cost.usd,
                cost_source=cost.source,
            )
        )
        await session.commit()


class Detection:
    """One turn's detector call: started beside the persona's call, read
    after the reply is delivered (`result`), or dropped when the turn
    ends without reading it (`drop`). Exactly one of the two settles it."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._timezone = ""
        self._settled = False

    @property
    def started(self) -> bool:
        return self._task is not None

    def start(
        self,
        provider: LLMProvider,
        settings: Settings,
        *,
        user_text: str,
        timezone: str,
    ) -> None:
        self._timezone = timezone
        self._task = asyncio.create_task(detect(provider, settings, user_text=user_text))

    async def result(self, sessionmaker, settings: Settings, clock: Clock) -> str | None:
        """Wait for the call (its own timeout bounds the wait), ledger it,
        and return its query, if any."""
        if self._task is None or self._settled:
            return None
        self._settled = True
        query, response = await self._task
        await _ledger(sessionmaker, settings, clock, self._timezone, response)
        return query

    async def drop(self, sessionmaker, settings: Settings, clock: Clock) -> None:
        """The turn ended without reading the call: cancel it if it is
        still running; ledger it if it already came back."""
        if self._task is None or self._settled:
            return
        self._settled = True
        if not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            return
        _query_unused, response = self._task.result()
        await _ledger(sessionmaker, settings, clock, self._timezone, response)


def _stamp(clock: Clock, timezone: str, moment: datetime.datetime) -> str:
    """HH:MM in the user's time, with the date when it is not today."""
    local = clock_module.to_local(moment, timezone)
    today = clock_module.local_date(clock, timezone)
    return local.strftime("%H:%M" if local.date() == today else "%d.%m %H:%M")


async def _notify(sessionmaker, bot: Bot, clock: Clock, *, chat_id: int, text: str) -> None:
    """Send `text` and store it as an out-of-character canned row, as
    /web's answer is stored (app/tg/web_search.py)."""
    # Local import: app/core/turn.py imports this module.
    from app.core.turn import CANNED_KIND

    await send_reply(bot, chat_id, text)
    async with sessionmaker() as session:
        session.add(
            Message(
                role="assistant",
                content=text,
                ooc=True,
                kind=CANNED_KIND,
                sent_at=clock.now_utc(),
                usd_cost=decimal.Decimal(0),
            )
        )
        await session.commit()


async def after_reply(
    sessionmaker,
    bot: Bot,
    settings: Settings,
    clock: Clock,
    *,
    detection: Detection,
    chat_id: int,
    timezone: str,
    update_id: int,
    welfare_outcome: str | None,
) -> int | None:
    """Read the detector, and start its search when every gate in the
    module docstring's "when it searches" lets it through. Called by
    turn.py once the persona's reply is delivered. Returns the queued
    job's id, or None."""
    query = await detection.result(sessionmaker, settings, clock)
    if query is None:
        return None
    if welfare_outcome != welfare.OK:
        logger.info("web auto search withheld", extra={"update_id": update_id, "event": "welfare_unclear"})
        return None
    if pause.match(query) is not None or welfare_terms.hit(query):
        logger.info("web auto search withheld", extra={"update_id": update_id, "event": "query_terms"})
        return None

    async with sessionmaker() as session:
        run = await research_jobs.enqueue_web(
            session, settings, clock, timezone=timezone, query=query, auto=True
        )
    if run.refusal is not None:
        logger.info(
            "web auto search refused", extra={"update_id": update_id, "error_code": run.refusal}
        )
        return None
    logger.info("web auto search queued", extra={"update_id": update_id, "job_id": run.job_id})
    if run.wait_until is not None:
        await _notify(
            sessionmaker, bot, clock, chat_id=chat_id,
            text=WAIT.format(query=query, time=_stamp(clock, timezone, run.wait_until)),
        )
    return run.job_id
