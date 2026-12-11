"""Chat that starts a web search on its own (app/core/web_auto.py, docs/decisions.md S2).

Driven through app/core/turn.py's `run()` against the throwaway database
and scripted providers -- no network, no real CLI. What is pinned:

- the detector sees the user's latest message and nothing else: no
  transcript, no memory, no state;
- it runs only behind its switches, the prefilter, persona mode, an
  ordinary chat message, no pause word, and room left in its own daily
  quota, which /web's does not share;
- its search waits for the reply, starts only on a clear welfare
  verdict and a query free of welfare terms, and waits for a busy
  subscription with one line;
- nothing it finds reaches the persona: not the query, not the answer,
  in this turn or the next; the persona's provider is never asked for
  a web search, and neither is the detector;
- a turn that ends early drops the detector: cancelled while running,
  ledgered once it came back.
"""

from __future__ import annotations

import ast
import asyncio
import datetime
import decimal
import json
import pathlib

import pytest
from conftest import FakeLLMProvider, make_bot
from sqlalchemy import func, select
from test_web_command import (
    PAGE1,
    PAGE2,
    QUOTE1,
    QUOTE2,
    URL1,
    URL2,
    WebProvider,
    _fetcher,
)

from app.config import Settings, check_vault_settings
from app.core import clock as clock_module
from app.core import turn, web_auto
from app.core.clock import FrozenClock
from app.db.models import (
    Job,
    Memory,
    Message,
    SpendLedger,
    StudyJob,
    TelegramUpdate,
    UserState,
)
from app.llm.provider import LLMResponse, LLMUsage
from app.research import jobs
from app.tg import web_search as web_ui

CHAT_ID = 4242
TIMEZONE = "Europe/Paris"
NOW = datetime.datetime(2026, 10, 25, 10, 0, tzinfo=datetime.timezone.utc)
SONNET = "claude-sub/claude-sonnet-5-5"

ASK = "слушай, а сколько вообще заваривать улун?"
QUERY = "время заваривания улуна"
EARLIER = "Вчера я рассказывал тебе про КОНФИДЕНЦИАЛЬНЫЙ проект Альбатрос."
MEMORY = "Пользователь живёт на улице ПРИВАТНАЯ 7."
PERSONA_REPLY = "Хороший вопрос. Сейчас подумаем."

USAGE = LLMUsage(input_tokens=40, cached_tokens=0, output_tokens=10, cost_usd=None)


def _clock() -> FrozenClock:
    return FrozenClock(NOW)


def _settings(**extra) -> Settings:
    values = dict(
        _env_file=None,
        TZ_DEFAULT=TIMEZONE,
        DAILY_USD_CAP=10.0,
        RESEARCH_ENABLED=True,
        WEB_SEARCH_ENABLED=True,
        WEB_AUTO_ENABLED=True,
        WEB_AUTO_PER_DAY=3,
        RESEARCH_JOB_USD_CAP=1.0,
    )
    values.update(extra)
    return Settings(**values)


def _detected(query: str = QUERY, search: bool = True) -> str:
    return json.dumps({"search": search, "query": query}, ensure_ascii=False)


class Safety(FakeLLMProvider):
    """The safety provider, which the research role falls back to (a
    test fake is used as it is: `for_role`), so it answers both the
    welfare classifier and the detector, dispatching on the system
    prompt. `detector_wait` holds the detector's call until it is set."""

    def __init__(
        self,
        *,
        verdict='{"level": "none", "confidence": 0.9}',
        detected=None,
        detector_wait: asyncio.Event | None = None,
        detector_raises: Exception | None = None,
        welfare_reply="Я рядом. Всё на паузе.",
    ):
        super().__init__()
        self.verdict = verdict
        self.detected = _detected() if detected is None else detected
        self.detector_wait = detector_wait
        self.detector_raises = detector_raises
        self.welfare_reply = welfare_reply
        self.detector_calls: list[dict] = []
        self.detector_cancelled = False

    async def complete(self, messages, *, conversation_id, json_schema=None):
        await super().complete(messages, conversation_id=conversation_id, json_schema=json_schema)
        system = messages[0].content
        if system == web_auto.DETECT_PROMPT:
            self.detector_calls.append(
                dict(messages=messages, conversation_id=conversation_id, json_schema=json_schema)
            )
            if self.detector_wait is not None:
                try:
                    await self.detector_wait.wait()
                except asyncio.CancelledError:
                    self.detector_cancelled = True
                    raise
            if self.detector_raises is not None:
                raise self.detector_raises
            text = self.detected
        elif system.startswith("Определи"):
            text = self.verdict
        else:
            text = self.welfare_reply
        return LLMResponse(text=text, usage=USAGE, model="safety-fake")


class Persona:
    """The persona's provider, recording every call with all its
    keyword arguments -- `**kwargs`, so a `web_search=` or any tool key
    would be accepted here and seen by the test, not turned into a
    TypeError."""

    def __init__(self, text: str = PERSONA_REPLY) -> None:
        self.text = text
        self.calls: list[dict] = []

    async def complete(self, messages, **kwargs):
        self.calls.append(dict(messages=messages, **kwargs))
        return LLMResponse(text=self.text, usage=USAGE, model="persona-fake")

    def contents(self) -> str:
        return "\n".join(m.content for call in self.calls for m in call["messages"])


async def _seed(sessionmaker, *update_ids: int, **state):
    async with sessionmaker() as session:
        session.add(
            UserState(
                id=1, chat_id=CHAT_ID, timezone=TIMEZONE, persona_active=state.pop("persona_active", True),
                **state,
            )
        )
        for update_id in update_ids:
            session.add(TelegramUpdate(update_id=update_id, payload={}))
        await session.commit()
    return make_bot()


async def _turn(
    sessionmaker, bot, safety, *, text=ASK, update_id=1, persona=None, settings=None,
    kind=turn.CHAT_KIND,
):
    persona = persona or Persona()
    await turn.run(
        sessionmaker,
        bot,
        settings or _settings(),
        persona,
        clock=_clock(),
        chat_id=CHAT_ID,
        update_id=update_id,
        user_text=text,
        kind=kind,
        safety_provider=safety,
    )
    return persona


async def _web_jobs(sessionmaker) -> list[StudyJob]:
    async with sessionmaker() as session:
        return list(
            (await session.execute(select(StudyJob).order_by(StudyJob.id))).scalars().all()
        )


async def _ledger_rows(sessionmaker, category: str) -> int:
    async with sessionmaker() as session:
        return await session.scalar(
            select(func.count()).select_from(SpendLedger).where(SpendLedger.category == category)
        )


def _today():
    return clock_module.local_date(_clock(), TIMEZONE)


# --- the detector's input -----------------------------------------------------------


async def test_the_detector_sees_the_latest_message_and_nothing_else(sessionmaker):
    bot, _fake = await _seed(sessionmaker, 1)
    async with sessionmaker() as session:
        session.add(Message(role="user", content=EARLIER, ooc=False))
        session.add(Message(role="assistant", content="Помню, Альбатрос.", ooc=False))
        session.add(Memory(kind="identity", text=MEMORY, pinned=True, source="user"))
        await session.commit()
    safety = Safety()

    persona = await _turn(sessionmaker, bot, safety)

    [call] = safety.detector_calls
    assert [(m.role, m.content) for m in call["messages"]] == [
        ("system", web_auto.DETECT_PROMPT),
        ("user", ASK),
    ]
    assert call["json_schema"] is web_auto.DETECT_SCHEMA
    assert call["conversation_id"] == web_auto.CONVERSATION_ID
    # The persona's prompt did carry the transcript and the memory --
    # which is what makes their absence above mean something.
    assert EARLIER in persona.contents() and MEMORY in persona.contents()


def test_the_detector_prompt_names_no_date_and_carries_no_slot():
    """A constant: nothing about the user, the day or the state can be
    formatted into it."""
    assert "{" not in web_auto.DETECT_PROMPT


# --- it fires: the search waits for the reply, then queues /web's job ----------------


async def test_a_search_is_queued_after_the_reply_as_an_auto_web_job(sessionmaker):
    bot, fake = await _seed(sessionmaker, 1)
    safety = Safety()

    await _turn(sessionmaker, bot, safety)

    # The reply alone goes out now; the answer comes later, from the job.
    assert [m.text for m in fake.sent] == [PERSONA_REPLY]
    [job] = await _web_jobs(sessionmaker)
    assert (job.kind, job.status, job.query, job.auto, job.packet) == ("web", "queued", QUERY, True, None)
    async with sessionmaker() as session:
        queue = (await session.execute(select(Job).where(Job.kind == jobs.RESEARCH))).scalar_one()
    assert queue.payload == {"job_id": job.id, "web": True}
    # The detector's call is ledgered under its own category.
    assert await _ledger_rows(sessionmaker, web_auto.WEB_AUTO_CATEGORY) == 1


async def test_a_slow_detector_does_not_hold_the_reply(sessionmaker):
    bot, fake = await _seed(sessionmaker, 1)
    release = asyncio.Event()
    safety = Safety(detector_wait=release)
    sent_when_released: list[int] = []

    async def release_after_the_reply():
        while not fake.sent:
            await asyncio.sleep(0.01)
        sent_when_released.append(len(fake.sent))
        release.set()

    helper = asyncio.create_task(release_after_the_reply())
    await asyncio.wait_for(_turn(sessionmaker, bot, safety), timeout=5)
    await helper

    assert sent_when_released == [1]
    assert fake.sent[0].text == PERSONA_REPLY
    assert len(await _web_jobs(sessionmaker)) == 1


async def test_the_answer_names_the_query_it_searched(sessionmaker):
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        run = await jobs.enqueue_web(
            session, _settings(), _clock(), timezone=TIMEZONE, query=QUERY, auto=True
        )
    async with sessionmaker() as session:
        await jobs.run_research_job(
            session, _settings(), WebProvider(), job_id=run.job_id, clock=_clock(),
            timezone=TIMEZONE, fetch_fn=_fetcher({URL1: PAGE1, URL2: PAGE2}),
        )
    bot, fake = make_bot()

    assert await web_ui.send_web_answers(sessionmaker, bot, _settings(), _clock()) == 1

    [sent] = fake.sent
    assert sent.text.startswith(f"🔎 Поиск в сети по твоему сообщению: «{QUERY}».\n\nУлун заваривают")
    assert f"Источники:\n1. {URL1}\n2. {URL2}" in sent.text


# --- nothing reaches the persona ----------------------------------------------------


async def test_nothing_the_search_finds_reaches_the_persona_prompt(sessionmaker):
    bot, fake = await _seed(sessionmaker, 1, 2)
    first = await _turn(sessionmaker, bot, Safety())
    [job] = await _web_jobs(sessionmaker)
    async with sessionmaker() as session:
        await jobs.run_research_job(
            session, _settings(), WebProvider(), job_id=job.id, clock=_clock(),
            timezone=TIMEZONE, fetch_fn=_fetcher({URL1: PAGE1, URL2: PAGE2}),
        )
    assert await web_ui.send_web_answers(sessionmaker, bot, _settings(), _clock()) == 1
    answer = fake.sent[-1].text
    assert answer.startswith("🔎")

    second = await _turn(
        sessionmaker, bot, Safety(detected=_detected(search=False)),
        text="ну и как тебе такой ответ", update_id=2,
    )

    for persona in (first, second):
        text = persona.contents()
        for leaked in (QUERY, URL1, URL2, QUOTE1, QUOTE2, "Улун заваривают", answer):
            assert leaked not in text
    # The answer is an out-of-character canned row, the way /web's is.
    async with sessionmaker() as session:
        row = (
            await session.execute(select(Message).where(Message.content == answer))
        ).scalar_one()
    assert (row.role, row.kind, row.ooc) == ("assistant", turn.CANNED_KIND, True)


async def test_the_persona_provider_is_never_asked_for_a_web_search(sessionmaker):
    bot, _fake = await _seed(sessionmaker, 1)
    safety = Safety()

    persona = await _turn(sessionmaker, bot, safety)

    assert len(await _web_jobs(sessionmaker)) == 1, "the detector did fire"
    assert persona.calls
    for call in persona.calls:
        assert set(call) <= {"messages", "conversation_id", "json_schema"}
        assert call.get("json_schema") is None
    # The detector is a plain single-shot call too: Safety.complete has
    # no web_search parameter, so passing one would have raised.
    assert safety.detector_calls


@pytest.mark.parametrize("rel", ["app/core/turn.py", "app/core/web_auto.py"])
def test_the_turn_and_the_detector_never_name_a_search_or_a_tool(rel):
    tree = ast.parse(pathlib.Path(rel).read_text(encoding="utf-8"))
    keywords = {
        keyword.arg
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
    }
    assert not keywords & {"web_search", "tools", "plugins", "tool_choice", "functions"}


# --- gates: when the detector never runs --------------------------------------------


async def test_off_by_default_and_no_detector_call():
    assert Settings(_env_file=None).WEB_AUTO_ENABLED is False
    assert Settings(_env_file=None).WEB_AUTO_PER_DAY == 3
    assert jobs.web_auto_enabled(
        Settings(_env_file=None, RESEARCH_ENABLED=True, WEB_SEARCH_ENABLED=True)
    ) is False


@pytest.mark.parametrize(
    "extra",
    [dict(WEB_AUTO_ENABLED=False), dict(WEB_SEARCH_ENABLED=False), dict(RESEARCH_ENABLED=False)],
    ids=["auto", "web", "research"],
)
async def test_each_switch_off_means_no_detector_call(sessionmaker, extra):
    bot, _fake = await _seed(sessionmaker, 1)
    safety = Safety()
    await _turn(sessionmaker, bot, safety, settings=_settings(**extra))
    assert safety.detector_calls == []
    assert await _web_jobs(sessionmaker) == []


async def test_a_prefilter_miss_costs_no_detector_call(sessionmaker):
    bot, _fake = await _seed(sessionmaker, 1)
    safety = Safety()
    await _turn(sessionmaker, bot, safety, text="день был длинный, устал")
    assert safety.detector_calls == []
    assert safety.calls == 1  # welfare's own


def test_the_prefilter():
    assert web_auto.prefilter_hit("а сколько это стоит?")
    assert web_auto.prefilter_hit("Найди рецепт рататуя")
    assert web_auto.prefilter_hit("can you look up the opening hours")
    assert not web_auto.prefilter_hit("просто хотел поболтать")
    assert not web_auto.prefilter_hit("?" + "а" * web_auto.PREFILTER_MAX_CHARS)


async def test_a_spent_quota_costs_no_detector_call(sessionmaker):
    bot, _fake = await _seed(sessionmaker, 1)
    async with sessionmaker() as session:
        for _ in range(2):
            session.add(StudyJob(kind="web", status="done", local_date=_today(), auto=True))
        await session.commit()
    safety = Safety()

    await _turn(sessionmaker, bot, safety, settings=_settings(WEB_AUTO_PER_DAY=2))

    assert safety.detector_calls == []
    assert len(await _web_jobs(sessionmaker)) == 2


async def test_the_two_quotas_are_apart(sessionmaker):
    """/web's questions today do not spend chat's allowance, and chat's
    searches do not spend /web's."""
    bot, _fake = await _seed(sessionmaker, 1)
    async with sessionmaker() as session:
        for _ in range(5):
            session.add(StudyJob(kind="web", status="done", local_date=_today()))
        await session.commit()

    await _turn(sessionmaker, bot, Safety(), settings=_settings(WEB_AUTO_PER_DAY=1, WEB_SEARCH_PER_DAY=5))

    async with sessionmaker() as session:
        assert await jobs.web_used_today(session, _today()) == 5
        assert await jobs.web_used_today(session, _today(), auto=True) == 1
        refusal = await jobs.web_refusal(
            session, _settings(WEB_AUTO_PER_DAY=1), _clock(), timezone=TIMEZONE, query="x", auto=True
        )
    assert refusal == jobs.QUOTA


async def _ledger_today(sessionmaker, n: int, *, category: str, source: str) -> None:
    async with sessionmaker() as session:
        for _ in range(n):
            session.add(SpendLedger(
                local_date=_today(), category=category, model=SONNET,
                usd_cost=decimal.Decimal(0), cost_source=source,
            ))
        await session.commit()


async def test_the_detectors_own_calls_have_a_daily_cap(sessionmaker):
    """A call that decides "no search" spends no WEB_AUTO_PER_DAY, so the
    detector's own calls are what WEB_AUTO_DETECT_PER_DAY counts."""
    bot, _fake = await _seed(sessionmaker, 1, 2)
    await _ledger_today(sessionmaker, 2, category=web_auto.WEB_AUTO_CATEGORY, source="vendor")
    safety = Safety()

    await _turn(sessionmaker, bot, safety, settings=_settings(WEB_AUTO_DETECT_PER_DAY=2))
    assert safety.detector_calls == []

    await _turn(sessionmaker, bot, safety, update_id=2, settings=_settings(WEB_AUTO_DETECT_PER_DAY=3))
    assert len(safety.detector_calls) == 1


async def test_on_the_subscription_the_detector_leaves_half_the_daily_cap(sessionmaker):
    """Chat that classifies never spends the subscription calls research,
    the deep role and the garden wait for: on the subscription the
    detector stops once today's calls reach half the cap, whatever spent
    them."""
    await _seed(sessionmaker)
    await _ledger_today(sessionmaker, 29, category="research", source="subscription")
    on_sub = _settings(RESEARCH_MODEL=SONNET, CLAUDE_SUB_MAX_CALLS_PER_DAY=60)
    async with sessionmaker() as session:
        assert await web_auto.has_room(session, on_sub, _clock(), timezone=TIMEZONE)
    await _ledger_today(sessionmaker, 1, category=web_auto.WEB_AUTO_CATEGORY, source="subscription")
    async with sessionmaker() as session:
        assert not await web_auto.has_room(session, on_sub, _clock(), timezone=TIMEZONE)
        # Off the subscription, its calls are not the detector's business.
        assert await web_auto.has_room(session, _settings(), _clock(), timezone=TIMEZONE)


async def test_a_soft_pause_word_means_no_detector(sessionmaker):
    bot, _fake = await _seed(sessionmaker, 1)
    safety = Safety()
    await _turn(sessionmaker, bot, safety, text="жёлтый. а сколько заваривать улун?")
    assert safety.detector_calls == []


async def test_neutral_mode_means_no_detector(sessionmaker):
    bot, _fake = await _seed(sessionmaker, 1, persona_active=False)
    safety = Safety()
    await _turn(sessionmaker, bot, safety)
    assert safety.detector_calls == []
    assert await _web_jobs(sessionmaker) == []


async def test_a_checkin_line_means_no_detector(sessionmaker):
    bot, _fake = await _seed(sessionmaker, 1)
    safety = Safety()
    await _turn(sessionmaker, bot, safety, kind=turn.CHECKIN_KIND)
    assert safety.detector_calls == []


# --- gates: the detector ran, and still nothing is searched ---------------------------


async def test_a_real_welfare_verdict_searches_nothing_and_ledgers_the_detector(sessionmaker):
    bot, fake = await _seed(sessionmaker, 1)
    safety = Safety(verdict='{"level": "real", "confidence": 0.95}')

    await _turn(sessionmaker, bot, safety)

    assert [m.text for m in fake.sent] == ["Я рядом. Всё на паузе."]
    assert await _web_jobs(sessionmaker) == []
    # The detector had come back by then: its call is ledgered all the same.
    assert len(safety.detector_calls) == 1
    assert await _ledger_rows(sessionmaker, web_auto.WEB_AUTO_CATEGORY) == 1


async def test_a_turn_that_ends_early_cancels_a_detector_still_running(sessionmaker):
    bot, _fake = await _seed(sessionmaker, 1)
    safety = Safety(
        verdict='{"level": "real", "confidence": 0.95}', detector_wait=asyncio.Event()
    )

    await asyncio.wait_for(_turn(sessionmaker, bot, safety), timeout=5)

    assert safety.detector_cancelled
    assert await _web_jobs(sessionmaker) == []
    assert await _ledger_rows(sessionmaker, web_auto.WEB_AUTO_CATEGORY) == 0


async def test_an_unclear_welfare_verdict_searches_nothing(sessionmaker):
    """The classifier gave nothing usable (and the term list stayed
    quiet, so the turn goes on): the reply goes out, the search does not."""
    bot, fake = await _seed(sessionmaker, 1)
    safety = Safety(verdict="not json at all")

    await _turn(sessionmaker, bot, safety)

    assert [m.text for m in fake.sent] == [PERSONA_REPLY]
    assert await _web_jobs(sessionmaker) == []


async def test_a_query_with_a_welfare_term_searches_nothing(sessionmaker):
    bot, fake = await _seed(sessionmaker, 1)
    safety = Safety(detected=_detected("передозировка мелатонина сколько таблеток"))

    await _turn(sessionmaker, bot, safety, text="сколько мелатонина можно на ночь?")

    assert [m.text for m in fake.sent] == [PERSONA_REPLY]
    assert await _web_jobs(sessionmaker) == []


@pytest.mark.parametrize(
    "detected",
    [
        _detected(search=False),
        _detected(query="   "),
        _detected(query="а" * (jobs.QUERY_MAX + 1)),
        json.dumps({"search": "yes", "query": QUERY}),
        "not json",
    ],
    ids=["no", "empty", "long", "not-bool", "garbage"],
)
async def test_a_detector_that_does_not_ask_clearly_searches_nothing(sessionmaker, detected):
    bot, fake = await _seed(sessionmaker, 1)
    await _turn(sessionmaker, bot, Safety(detected=detected))
    assert [m.text for m in fake.sent] == [PERSONA_REPLY]
    assert await _web_jobs(sessionmaker) == []


async def test_a_failing_detector_fails_open(sessionmaker):
    bot, fake = await _seed(sessionmaker, 1)
    safety = Safety(detector_raises=RuntimeError("boom"))
    await _turn(sessionmaker, bot, safety)
    assert [m.text for m in fake.sent] == [PERSONA_REPLY]
    assert await _web_jobs(sessionmaker) == []
    assert await _ledger_rows(sessionmaker, web_auto.WEB_AUTO_CATEGORY) == 0


async def test_the_money_cap_refuses_at_enqueue_silently(sessionmaker, monkeypatch):
    bot, fake = await _seed(sessionmaker, 1)

    async def capped(session, settings, clock, timezone):
        return True

    monkeypatch.setattr(jobs, "check_cap", capped)
    await _turn(sessionmaker, bot, Safety())
    assert [m.text for m in fake.sent] == [PERSONA_REPLY]
    assert await _web_jobs(sessionmaker) == []


# --- the Claude subscription ---------------------------------------------------------


async def test_a_busy_subscription_queues_for_its_reset_and_says_so(sessionmaker, monkeypatch):
    bot, fake = await _seed(sessionmaker, 1)
    reset = NOW + datetime.timedelta(hours=2)

    async def busy(session, settings, clock):
        return reset

    monkeypatch.setattr(jobs.claude_sub, "busy_now", busy)
    await _turn(sessionmaker, bot, Safety(), settings=_settings(RESEARCH_MODEL=SONNET))

    [_job] = await _web_jobs(sessionmaker)
    async with sessionmaker() as session:
        queue = (await session.execute(select(Job).where(Job.kind == jobs.RESEARCH))).scalar_one()
    assert queue.run_after == reset
    wait = web_auto.WAIT.format(query=QUERY, time="13:00")
    assert [m.text for m in fake.sent] == [PERSONA_REPLY, wait]
    async with sessionmaker() as session:
        row = (await session.execute(select(Message).where(Message.content == wait))).scalar_one()
    assert (row.role, row.kind, row.ooc) == ("assistant", turn.CANNED_KIND, True)


async def test_a_subscription_busy_past_the_deferral_cap_searches_nothing(sessionmaker, monkeypatch):
    bot, fake = await _seed(sessionmaker, 1)

    async def busy(session, settings, clock):
        return NOW + jobs.MAX_DEFER + datetime.timedelta(hours=1)

    monkeypatch.setattr(jobs.claude_sub, "busy_now", busy)
    await _turn(sessionmaker, bot, Safety(), settings=_settings(RESEARCH_MODEL=SONNET))

    assert [m.text for m in fake.sent] == [PERSONA_REPLY]
    assert await _web_jobs(sessionmaker) == []


# --- settings -----------------------------------------------------------------------


def test_the_daily_allowance_is_bounded_at_boot():
    check_vault_settings(_settings(WEB_AUTO_PER_DAY=0))
    check_vault_settings(_settings(WEB_AUTO_PER_DAY=20))
    with pytest.raises(SystemExit, match="WEB_AUTO_PER_DAY"):
        check_vault_settings(_settings(WEB_AUTO_PER_DAY=21))
    check_vault_settings(_settings(WEB_AUTO_DETECT_PER_DAY=0))
    check_vault_settings(_settings(WEB_AUTO_DETECT_PER_DAY=200))
    with pytest.raises(SystemExit, match="WEB_AUTO_DETECT_PER_DAY"):
        check_vault_settings(_settings(WEB_AUTO_DETECT_PER_DAY=201))
