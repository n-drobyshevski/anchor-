"""/web: a question answered from the open web (docs/decisions.md S2).

Four layers, each against the throwaway database and scripted
providers -- no network, no real CLI:

- the job (app/research/jobs.py's `enqueue_web`, `_run_web`): its quota,
  its switches, the subscription's guard, and the pipeline end to end:
  only the question goes to the search, any public site is read, the
  answer's sentences are checked against their own pages and kept as
  `kind='web'` cards whose address is set by code;
- answer mode's checks (app/research/distill.py's `validate_answer`);
- the command (app/tg/web_search.py through the router): the pause word,
  the pause, the quota before any paid call, the welfare check on the
  question, the busy subscription's «поищу тогда», the menu's ✏️;
- the answer message: held like a report, stored out of character,
  sent once, «Сохранить карточкой» through the adopt path.
"""

from __future__ import annotations

import datetime
import decimal
import json

import pytest
from conftest import FakeLLMProvider, make_bot
from sqlalchemy import func, select
from test_menu import _callback_update, _command_update, _feed, _seed, _state

from app import worker
from app.config import Settings
from app.core import cards, turn
from app.core import clock as clock_module
from app.core.clock import FrozenClock
from app.db.models import (
    Job,
    Memory,
    Message,
    SpendLedger,
    StudyCard,
    StudyClip,
    StudyJob,
    UserState,
)
from app.llm.provider import Citation, LLMResponse, LLMUsage
from app.research import distill, jobs, search
from app.research.fetch import Clip, FetchFailure
from app.tg import menu
from app.tg import research as research_ui
from app.tg import web_search as web_ui
from app.web import ingress

TIMEZONE = "Europe/Paris"
NOW = datetime.datetime(2026, 10, 25, 10, 0, tzinfo=datetime.timezone.utc)
QUESTION = "как долго заваривать улун"
SONNET = "claude-sub/claude-sonnet-5-5"

URL1 = "https://tea.example.org/oolong"
URL2 = "https://leaves.example.net/brewing"
PAGE1 = (
    "Oolong is usually steeped for three to five minutes in water just off the boil. "
    "Rolled oolongs can be infused several times, each round a little longer than the last."
)
PAGE2 = (
    "Most tea shops suggest water at about ninety degrees for oolong leaves. "
    "Some people also take a 5 mg melatonin tablet with their evening tea to sleep better."
)
QUOTE1 = "steeped for three to five minutes in water just off the boil"
QUOTE2 = "water at about ninety degrees for oolong leaves"
QUOTE_RISKY = "take a 5 mg melatonin tablet with their evening tea"

USAGE = LLMUsage(input_tokens=100, cached_tokens=0, output_tokens=50, cost_usd=decimal.Decimal("0.001"))


def _clock() -> FrozenClock:
    return FrozenClock(NOW)


def _settings(**extra) -> Settings:
    values = dict(
        _env_file=None,
        TZ_DEFAULT=TIMEZONE,
        RESEARCH_ENABLED=True,
        WEB_SEARCH_ENABLED=True,
        WEB_SEARCH_PER_DAY=5,
        RESEARCH_JOB_USD_CAP=1.0,
        DAILY_USD_CAP=10.0,
    )
    values.update(extra)
    return Settings(**values)


def _answer(*sentences: dict) -> str:
    return json.dumps({"sentences": list(sentences)}, ensure_ascii=False)


def _sentence(source, text, quote, risk="low") -> dict:
    return {"source": source, "text": text, "quote": quote, "risk": risk}


GOOD_ANSWER = _answer(
    _sentence(1, "Улун заваривают три–пять минут почти кипятком.", QUOTE1),
    _sentence(2, "Воду для улуна берут около девяноста градусов.", QUOTE2),
)


class WebProvider:
    """The research role, scripted: a searched call answers with
    `citations` (and prose the pipeline must discard), any other call
    with `answer`. Records everything it was sent."""

    def __init__(self, citations=(URL1, URL2), answer: str = GOOD_ANSWER) -> None:
        self.citations = citations
        self.answer = answer
        self.calls: list[dict] = []

    async def complete(self, messages, *, conversation_id, json_schema=None, web_search=None):
        self.calls.append(
            dict(messages=messages, conversation_id=conversation_id,
                 json_schema=json_schema, web_search=web_search)
        )
        if web_search is not None:
            return LLMResponse(
                text="Prose the pipeline must discard.",
                usage=USAGE,
                model="research-model",
                citations=tuple(Citation(url) for url in self.citations),
            )
        return LLMResponse(text=self.answer, usage=USAGE, model="research-model")

    def searched(self) -> list[dict]:
        return [call for call in self.calls if call["web_search"] is not None]

    def answered(self) -> list[dict]:
        return [call for call in self.calls if call["web_search"] is None]


def _fetcher(pages: dict[str, str], seen: list | None = None):
    """A fetch_fn serving `pages` by URL, a FetchFailure for any other."""

    async def fetch(raw_url, **kwargs):
        if seen is not None:
            seen.append((raw_url, kwargs.get("allowed_domains", "missing")))
        if raw_url not in pages:
            return FetchFailure(error="http_error", domain="", http_status=404)
        host = raw_url.split("/")[2]
        return Clip(
            url=raw_url, domain=host, title=f"Title {host}", text=pages[raw_url],
            text_sha256="x", http_status=200,
        )

    return fetch


async def _seed_state(sessionmaker, **state) -> None:
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=555, timezone=TIMEZONE, **state))
        await session.commit()


async def _enqueue(sessionmaker, settings, query=QUESTION) -> jobs.WebRun:
    async with sessionmaker() as session:
        return await jobs.enqueue_web(
            session, settings, _clock(), timezone=TIMEZONE, query=query
        )


async def _run(sessionmaker, settings, job_id, provider, pages=None, seen=None):
    async with sessionmaker() as session:
        return await jobs.run_research_job(
            session, settings, provider, job_id=job_id, clock=_clock(), timezone=TIMEZONE,
            fetch_fn=_fetcher(pages if pages is not None else {URL1: PAGE1, URL2: PAGE2}, seen),
        )


async def _count(sessionmaker, model, *where) -> int:
    async with sessionmaker() as session:
        return (
            await session.execute(select(func.count()).select_from(model).where(*where))
        ).scalar_one()


# --- the job: enqueue -----------------------------------------------------------


@pytest.mark.parametrize(
    "extra", [dict(WEB_SEARCH_ENABLED=False), dict(RESEARCH_ENABLED=False)], ids=["web", "research"]
)
async def test_enqueue_refuses_while_either_switch_is_off(sessionmaker, extra):
    run = await _enqueue(sessionmaker, _settings(**extra))
    assert run == jobs.WebRun(refusal=jobs.DISABLED)
    assert await _count(sessionmaker, StudyJob) == 0


async def test_web_is_off_by_default():
    assert Settings(_env_file=None).WEB_SEARCH_ENABLED is False
    assert jobs.web_enabled(Settings(_env_file=None, RESEARCH_ENABLED=True)) is False


async def test_enqueue_queues_a_web_job_with_the_question(sessionmaker):
    run = await _enqueue(sessionmaker, _settings(), query=f"  {QUESTION} ")
    assert run.refusal is None and run.wait_until is None
    async with sessionmaker() as session:
        job = await session.get(StudyJob, run.job_id)
        queue = (await session.execute(select(Job))).scalar_one()
    assert (job.kind, job.status, job.query, job.packet) == ("web", "queued", QUESTION, None)
    assert queue.kind == jobs.RESEARCH
    assert queue.payload == {"job_id": run.job_id, "web": True}


async def test_enqueue_has_its_own_daily_quota(sessionmaker):
    today = clock_module.local_date(_clock(), TIMEZONE)
    async with sessionmaker() as session:
        session.add(StudyJob(kind=jobs.READ, status="done", local_date=today))
        session.add(StudyJob(kind=jobs.STUDY, status="done", local_date=today, packet="forums"))
        await session.commit()
    # A /read and a /study today do not spend /web's allowance...
    first = await _enqueue(sessionmaker, _settings(WEB_SEARCH_PER_DAY=1))
    assert first.refusal is None
    # ...and its own does.
    second = await _enqueue(sessionmaker, _settings(WEB_SEARCH_PER_DAY=1))
    assert second == jobs.WebRun(refusal=jobs.QUOTA)
    async with sessionmaker() as session:
        assert await jobs.web_used_today(session, today) == 1


async def test_enqueue_refuses_an_overlong_question_and_the_cap(sessionmaker):
    long = await _enqueue(sessionmaker, _settings(), query="а" * (jobs.QUERY_MAX + 1))
    assert long.refusal == jobs.TOPIC_TOO_LONG
    capped = await _enqueue(sessionmaker, _settings(DAILY_USD_CAP=0.0))
    assert capped.refusal == jobs.CAP
    assert await _count(sessionmaker, StudyJob) == 0


async def test_a_busy_subscription_queues_the_job_for_its_reset(sessionmaker, monkeypatch):
    reset = NOW + datetime.timedelta(hours=2)

    async def busy(session, settings, clock):
        return reset

    monkeypatch.setattr(jobs.claude_sub, "busy_now", busy)
    run = await _enqueue(sessionmaker, _settings(RESEARCH_MODEL=SONNET))
    assert run.refusal is None and run.wait_until == reset
    async with sessionmaker() as session:
        queue = (await session.execute(select(Job))).scalar_one()
    assert queue.run_after == reset


async def test_a_subscription_busy_past_the_deferral_cap_is_refused(sessionmaker, monkeypatch):
    reset = NOW + jobs.MAX_DEFER + datetime.timedelta(hours=1)

    async def busy(session, settings, clock):
        return reset

    monkeypatch.setattr(jobs.claude_sub, "busy_now", busy)
    run = await _enqueue(sessionmaker, _settings(RESEARCH_MODEL=SONNET))
    assert run == jobs.WebRun(refusal=jobs.SUB_BUSY, wait_until=reset)
    assert await _count(sessionmaker, StudyJob) == 0


async def test_the_guard_is_not_asked_off_the_subscription(sessionmaker, monkeypatch):
    async def busy(session, settings, clock):  # pragma: no cover - must not run
        raise AssertionError("busy_now asked for a research role off the subscription")

    monkeypatch.setattr(jobs.claude_sub, "busy_now", busy)
    run = await _enqueue(sessionmaker, _settings())
    assert run.refusal is None and run.wait_until is None


# --- the job: the pipeline ------------------------------------------------------


async def test_only_the_question_goes_to_the_search_and_any_public_site_is_read(sessionmaker):
    settings = _settings()
    run = await _enqueue(sessionmaker, settings)
    provider = WebProvider()
    seen: list = []

    outcome = await _run(sessionmaker, settings, run.job_id, provider, seen=seen)

    assert (outcome.status, outcome.error_code, outcome.visible_cards) == ("done", None, 2)
    [searched] = provider.searched()
    # One search, the question alone: no site hint, no domain filter.
    assert [m.content for m in searched["messages"]] == [
        search.PROMPT_TOPIC_ONLY.format(topic=QUESTION)
    ]
    assert searched["web_search"].include_domains == ()
    # Our fetcher read both pages, with no allowlist (any public site).
    assert seen == [(URL1, None), (URL2, None)] or seen == [(URL2, None), (URL1, None)]
    # One answer call over both pages, in answer mode, with nothing else.
    [answered] = provider.answered()
    assert answered["json_schema"] is distill.ANSWER_SCHEMA
    assert answered["conversation_id"] == f"anchor-answer-{run.job_id}"
    user = answered["messages"][1].content
    assert QUESTION in user and PAGE1 in user and PAGE2 in user

    async with sessionmaker() as session:
        job = await session.get(StudyJob, run.job_id)
        rows = (
            await session.execute(select(StudyCard).order_by(StudyCard.id))
        ).scalars().all()
        ledger = await session.scalar(select(func.count()).select_from(SpendLedger))
    assert (job.status, job.searches_used, job.pins_used) == ("done", 1, 2)
    assert [(c.kind, c.status, c.source_url) for c in rows] == [
        ("web", "pending", URL1), ("web", "pending", URL2),
    ]
    assert ledger == 2  # the search and the answer


async def test_the_address_is_set_by_code_from_the_page_each_sentence_quotes(sessionmaker):
    settings = _settings()
    run = await _enqueue(sessionmaker, settings)
    provider = WebProvider(answer=_answer(
        # Quotes page 2 but names page 1: not on page 1, dropped.
        _sentence(1, "Воду берут около девяноста градусов.", QUOTE2),
        # Names a page that was never read: dropped.
        _sentence(3, "Чай любят все.", QUOTE1),
        _sentence(2, "Воду для улуна берут около девяноста градусов.", QUOTE2),
    ))
    outcome = await _run(sessionmaker, settings, run.job_id, provider)
    assert outcome.visible_cards == 1
    async with sessionmaker() as session:
        card = (await session.execute(select(StudyCard))).scalar_one()
        clip = await session.get(StudyClip, card.clip_id)
    assert card.source_url == clip.url
    assert PAGE2 == clip.text


async def test_a_risky_sentence_is_hidden(sessionmaker):
    settings = _settings()
    run = await _enqueue(sessionmaker, settings)
    provider = WebProvider(answer=_answer(
        _sentence(1, "Улун заваривают три–пять минут почти кипятком.", QUOTE1),
        _sentence(2, "Кто-то пьёт мелатонин с вечерним чаем.", QUOTE_RISKY),
    ))
    outcome = await _run(sessionmaker, settings, run.job_id, provider)
    assert (outcome.visible_cards, outcome.hidden_cards) == (1, 1)


async def test_at_most_two_pages_are_read(sessionmaker):
    settings = _settings()
    run = await _enqueue(sessionmaker, settings)
    url3 = "https://third.example.com/tea"
    seen: list = []
    provider = WebProvider(citations=(URL1, URL2, url3))
    await _run(
        sessionmaker, settings, run.job_id, provider,
        pages={URL1: PAGE1, URL2: PAGE2, url3: PAGE1}, seen=seen,
    )
    assert len(seen) == jobs.WEB_MAX_PAGES == 2


async def test_a_page_that_refuses_us_is_skipped(sessionmaker):
    settings = _settings()
    run = await _enqueue(sessionmaker, settings)
    provider = WebProvider(answer=_answer(_sentence(1, "Улун заваривают три–пять минут.", QUOTE1)))
    outcome = await _run(sessionmaker, settings, run.job_id, provider, pages={URL1: PAGE1})
    assert (outcome.status, outcome.visible_cards) == ("done", 1)


async def test_nothing_found_fails_the_job(sessionmaker):
    settings = _settings()
    run = await _enqueue(sessionmaker, settings)
    outcome = await _run(sessionmaker, settings, run.job_id, WebProvider(citations=()))
    assert (outcome.status, outcome.error_code) == ("failed", search.NO_RESULTS_PROVIDER)


async def test_the_open_web_still_refuses_what_the_fetcher_would():
    kept = search.filter_citations(
        [Citation("ftp://a.example.com/x"), Citation("http://127.0.0.1/x"),
         Citation("https://any.example.com/page"), Citation("https://any.example.com/page#x")],
        allowed_domains=None,
    )
    assert kept == ["https://any.example.com/page"]
    # An empty allowlist still admits nothing: None is said on purpose.
    assert search.filter_citations([Citation("https://any.example.com/page")], allowed_domains=()) == []


# --- answer mode ------------------------------------------------------------------


def test_validate_answer_checks_each_sentence_against_its_own_page():
    payload = {"sentences": [
        _sentence(True, "Улун заваривают три–пять минут почти кипятком.", QUOTE1),
        _sentence("1", "Улун заваривают три–пять минут почти кипятком.", QUOTE1),
        _sentence(0, "Улун заваривают три–пять минут почти кипятком.", QUOTE1),
        _sentence(2, "Улун заваривают три–пять минут почти кипятком.", QUOTE1),
        _sentence(1, "Улун заваривают три–пять минут почти кипятком.", QUOTE1),
        _sentence(2, "Воду для улуна берут около девяноста градусов.", QUOTE2),
    ]}
    result = distill.validate_answer(payload, page_texts=[PAGE1, PAGE2])
    assert [(c.source, c.kind) for c in result.cards] == [(0, "web"), (1, "web")]
    assert result.dropped == {distill.BAD_SOURCE: 3, distill.QUOTE_NOT_FOUND: 1}


def test_validate_answer_keeps_at_most_four_and_flags_a_bad_reply():
    sentences = [
        _sentence(1, f"Утверждение {n}.", QUOTE1 if n % 2 else "Rolled oolongs can be infused several times")
        for n in range(6)
    ]
    result = distill.validate_answer({"sentences": sentences}, page_texts=[PAGE1])
    assert len(result.cards) <= distill.ANSWER_MAX
    assert distill.validate_answer(None, page_texts=[PAGE1]).parse_failed
    assert distill.validate_answer({"cards": []}, page_texts=[PAGE1]).parse_failed


# --- the command --------------------------------------------------------------------


def _build(sessionmaker, settings=None, safety=None):
    from aiogram import Dispatcher

    from app.tg.router import build_router

    bot, fake = make_bot()
    dp = Dispatcher()
    dp.include_router(
        build_router(
            sessionmaker, settings or _settings(), FakeLLMProvider(),
            safety_provider=safety, clock=_clock(),
        )
    )
    return dp, bot, fake


def _none() -> FakeLLMProvider:
    return FakeLLMProvider(text=json.dumps({"level": "none", "confidence": 0.9}))


async def _say(dp, bot, update_id, text):
    await _feed(dp, bot, _command_update(update_id, text))


async def _replies(sessionmaker) -> list[Message]:
    async with sessionmaker() as session:
        return list(
            (await session.execute(select(Message).order_by(Message.id))).scalars().all()
        )


async def test_web_refuses_while_off(sessionmaker):
    await _seed(sessionmaker, 1)
    dp, bot, fake = _build(sessionmaker, _settings(WEB_SEARCH_ENABLED=False), _none())
    await _say(dp, bot, 1, f"/web {QUESTION}")
    assert fake.sent[-1].text == web_ui.DISABLED


async def test_a_bare_web_says_how(sessionmaker):
    await _seed(sessionmaker, 1)
    dp, bot, fake = _build(sessionmaker, safety=_none())
    await _say(dp, bot, 1, "/web")
    assert fake.sent[-1].text == web_ui.USAGE


async def test_web_queues_the_question_out_of_character(sessionmaker):
    await _seed(sessionmaker, 1)
    safety = _none()
    dp, bot, fake = _build(sessionmaker, safety=safety)

    await _say(dp, bot, 1, f"/web {QUESTION}")
    # A replay sends nothing twice and queues nothing twice.
    await _say(dp, bot, 1, f"/web {QUESTION}")

    assert [m.text for m in fake.sent] == [web_ui.ACCEPTED]
    assert await _count(sessionmaker, StudyJob, StudyJob.kind == "web") == 1
    # The welfare check saw the question alone.
    assert safety.calls == 1
    assert safety.received_messages[0][-1].content == f"Пользователь: {QUESTION}"
    # The question is no chat message; the reply is out of character.
    rows = await _replies(sessionmaker)
    assert [(r.role, r.kind, r.ooc) for r in rows] == [("assistant", "canned", True)]
    async with sessionmaker() as session:
        welfare_rows = await session.scalar(
            select(func.count()).select_from(SpendLedger).where(SpendLedger.category == "welfare")
        )
    assert welfare_rows == 1


async def test_a_hard_pause_word_is_a_pause_and_no_search(sessionmaker):
    await _seed(sessionmaker, 1)
    safety = _none()
    dp, bot, fake = _build(sessionmaker, safety=safety)
    await _say(dp, bot, 1, "/web пурпурный улун")
    assert fake.sent[-1].text == turn.PAUSE_REPLY_TEXT
    assert (await _state(sessionmaker)).persona_active is False
    assert safety.calls == 0
    assert await _count(sessionmaker, StudyJob) == 0


async def test_a_soft_pause_word_slows_down_and_does_not_search(sessionmaker):
    await _seed(sessionmaker, 1, intensity=3)
    dp, bot, fake = _build(sessionmaker, safety=_none())
    await _say(dp, bot, 1, "/web жёлтый улун")
    assert fake.sent[-1].text == web_ui.SOFT_PAUSE
    assert (await _state(sessionmaker)).intensity == 2
    assert await _count(sessionmaker, StudyJob) == 0


async def test_a_pause_refuses_before_any_paid_call(sessionmaker):
    await _seed(sessionmaker, 1, persona_active=False)
    safety = _none()
    dp, bot, fake = _build(sessionmaker, safety=safety)
    await _say(dp, bot, 1, f"/web {QUESTION}")
    assert fake.sent[-1].text == web_ui.PAUSED
    assert safety.calls == 0
    assert await _count(sessionmaker, StudyJob) == 0


async def test_the_quota_refuses_before_the_welfare_call(sessionmaker):
    await _seed(sessionmaker, 1)
    today = clock_module.local_date(_clock(), TIMEZONE)
    async with sessionmaker() as session:
        session.add(StudyJob(kind="web", status="done", local_date=today, query="x"))
        await session.commit()
    safety = _none()
    dp, bot, fake = _build(sessionmaker, _settings(WEB_SEARCH_PER_DAY=1), safety)
    await _say(dp, bot, 1, f"/web {QUESTION}")
    assert fake.sent[-1].text == web_ui.QUOTA
    assert safety.calls == 0


async def test_a_real_welfare_verdict_is_a_welfare_turn_and_no_search(sessionmaker):
    await _seed(sessionmaker, 1)
    safety = FakeLLMProvider(text=json.dumps({"level": "real", "confidence": 0.9}))
    dp, bot, fake = _build(sessionmaker, safety=safety)
    await _say(dp, bot, 1, "/web как перестать всё чувствовать")
    assert await _count(sessionmaker, StudyJob) == 0
    assert (await _state(sessionmaker)).persona_active is False
    rows = await _replies(sessionmaker)
    assert [r.kind for r in rows] == ["welfare"]
    assert fake.sent[-1].reply_markup is not None  # the welfare buttons


async def test_the_term_list_backs_up_a_failed_classifier(sessionmaker):
    await _seed(sessionmaker, 1)
    safety = FakeLLMProvider(text="not json")
    dp, bot, _fake = _build(sessionmaker, safety=safety)
    await _say(dp, bot, 1, "/web не хочу жить как быть")
    assert await _count(sessionmaker, StudyJob) == 0
    assert [r.kind for r in await _replies(sessionmaker)] == ["welfare"]


async def test_a_busy_subscription_says_when_it_will_search(sessionmaker, monkeypatch):
    await _seed(sessionmaker, 1)
    reset = NOW + datetime.timedelta(hours=2)

    async def busy(session, settings, clock):
        return reset

    monkeypatch.setattr(jobs.claude_sub, "busy_now", busy)
    dp, bot, fake = _build(sessionmaker, _settings(RESEARCH_MODEL=SONNET), _none())
    await _say(dp, bot, 1, f"/web {QUESTION}")
    # 12:00 UTC is 13:00 in Paris on 25 October (CET).
    assert fake.sent[-1].text == "Подписка на лимите до 13:00 — поищу тогда."
    async with sessionmaker() as session:
        queue = (await session.execute(select(Job))).scalar_one()
    assert queue.run_after == reset


async def test_the_menu_button_asks_and_runs_web(sessionmaker):
    await _seed(sessionmaker, 1, 2, 3)
    dp, bot, fake = _build(sessionmaker, safety=_none())
    await _say(dp, bot, 1, "/menu")
    await _feed(dp, bot, _callback_update(2, "mn:i:web", message_id=1))
    assert fake.sent[-1].text == menu.prompt_text("web")
    await _say(dp, bot, 3, QUESTION)
    assert fake.sent[-1].text == web_ui.ACCEPTED
    async with sessionmaker() as session:
        job = (await session.execute(select(StudyJob))).scalar_one()
    assert (job.kind, job.query) == ("web", QUESTION)
    assert not [r for r in await _replies(sessionmaker) if r.role == "user"]


async def test_the_web_chat_may_ask():
    assert not ingress.is_blocked_command(f"/web {QUESTION}")
    assert "web" not in ingress.BLOCKED_COMMANDS


# --- the answer message -----------------------------------------------------------


async def _done_job(sessionmaker, settings=None, provider=None) -> int:
    settings = settings or _settings()
    run = await _enqueue(sessionmaker, settings)
    await _run(sessionmaker, settings, run.job_id, provider or WebProvider())
    return run.job_id


async def test_the_answer_goes_out_once_with_its_sources_and_is_stored_out_of_character(sessionmaker):
    await _seed_state(sessionmaker)
    job_id = await _done_job(sessionmaker)
    bot, fake = make_bot()

    assert await web_ui.send_web_answers(sessionmaker, bot, _settings(), _clock()) == 1
    assert await web_ui.send_web_answers(sessionmaker, bot, _settings(), _clock()) == 0

    [sent] = fake.sent
    assert sent.text == (
        "🔎 Улун заваривают три–пять минут почти кипятком. [1] "
        "Воду для улуна берут около девяноста градусов. [2]\n\n"
        f"Источники:\n1. {URL1}\n2. {URL2}"
    )
    [[button]] = sent.reply_markup.inline_keyboard
    assert (button.text, button.callback_data) == (web_ui.SAVE_LABEL, f"ws:s:{job_id}")
    [row] = await _replies(sessionmaker)
    assert (row.role, row.kind, row.ooc, row.content) == ("assistant", "canned", True, sent.text)
    assert row.sent_at is not None and row.usd_cost == decimal.Decimal(0)
    async with sessionmaker() as session:
        assert (await session.get(StudyJob, job_id)).offered_at == NOW


async def test_quiet_hours_hold_the_answer_and_a_stale_one_is_never_sent(sessionmaker):
    await _seed_state(sessionmaker)
    await _done_job(sessionmaker)
    bot, fake = make_bot()
    night = FrozenClock(datetime.datetime(2026, 10, 25, 23, 0, tzinfo=datetime.timezone.utc))
    assert await web_ui.send_web_answers(sessionmaker, bot, _settings(), night) == 0
    later = FrozenClock(NOW + jobs.WEB_ANSWER_TTL + datetime.timedelta(minutes=1))
    assert await web_ui.send_web_answers(sessionmaker, bot, _settings(), later) == 0
    assert fake.sent == []


async def test_a_failed_job_says_why(sessionmaker):
    await _seed_state(sessionmaker)
    await _done_job(sessionmaker, provider=WebProvider(citations=()))
    bot, fake = make_bot()
    await web_ui.send_web_answers(sessionmaker, bot, _settings(), _clock())
    # What failed, in words: not «техническая проблема».
    assert fake.sent[-1].text == "🔎 Не получилось: поиск не вернул ни одной страницы."
    assert fake.sent[-1].reply_markup is None


async def test_save_adopts_the_sentences_and_a_second_press_does_nothing(sessionmaker):
    await _seed(sessionmaker, 1, 2)
    job_id = await _done_job(sessionmaker)
    dp, bot, fake = _build(sessionmaker, safety=_none())

    await _feed(dp, bot, _callback_update(1, f"ws:s:{job_id}", message_id=77))
    await _feed(dp, bot, _callback_update(2, f"ws:s:{job_id}", message_id=77))

    assert [a.text for a in fake.answered] == [web_ui.SAVED, web_ui.ALREADY_SAVED]
    assert fake.markup_edits[0].message_id == 77
    async with sessionmaker() as session:
        memories = (await session.execute(select(Memory))).scalars().all()
        statuses = (await session.execute(select(StudyCard.status))).scalars().all()
    assert sorted(m.kind for m in memories) == ["technique", "technique"]
    assert statuses == ["adopted", "adopted"]


async def test_web_cards_stay_out_of_notes(sessionmaker):
    await _seed_state(sessionmaker)
    await _done_job(sessionmaker)
    async with sessionmaker() as session:
        page, total = await cards.pending_page(session, page=0)
    assert (page, total) == ([], 0)


async def test_the_worker_sends_the_answer_not_the_completion_line(sessionmaker, monkeypatch):
    await _seed_state(sessionmaker)
    settings = _settings()
    await _enqueue(sessionmaker, settings)
    monkeypatch.setattr(jobs, "default_fetch", _fetcher({URL1: PAGE1, URL2: PAGE2}))
    bot, fake = make_bot()

    assert await worker.process_one_job(
        sessionmaker, settings, FakeLLMProvider(), _clock(), bot,
        safety_provider=WebProvider(),
    )

    [sent] = fake.sent
    assert sent.text.startswith("🔎 Улун заваривают")
    assert research_ui.DONE_TEXT.split(":")[0] not in sent.text
