"""Packet sites in Telegram (app/tg/packet_sites.py, app/worker.py,
app/tg/research.py): the buttons under a `no_results_filtered` line, the
list a packet's menu button sends, and every tap -- add, dismiss, a
stale or forged one, and the switch off. Synthetic domains only.
"""

from __future__ import annotations

import datetime
import decimal

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from app.config import Settings
from app.core import packets
from app.core.clock import FrozenClock
from app.db.models import PacketCandidate, SiteSuggest, UserState
from app.llm.provider import Citation, LLMResponse, LLMUsage
from app.research import jobs, search
from app.tg import packet_sites as ui
from app.tg import research as research_ui
from app.web import ingress
from app.worker import process_one_job
from conftest import FakeLLMProvider, make_bot

pytestmark = pytest.mark.asyncio

PARIS = "Europe/Paris"
CHAT_ID = 555
NOW = datetime.datetime(2026, 12, 11, 11, 0, tzinfo=datetime.UTC)


def _settings(**kw) -> Settings:
    base = dict(
        RESEARCH_ENABLED=True, RESEARCH_SOURCES_ENABLED=True, RESEARCH_JOBS_PER_DAY=3,
        RESEARCH_MAX_SEARCHES=4, RESEARCH_MAX_PINS=1, RESEARCH_JOB_USD_CAP=1.0, DAILY_USD_CAP=10.0,
        PACKET_FORUMS="reddit.com", PACKET_REF="en.wikipedia.org", PACKET_GUIDES="",
    )
    base.update(kw)
    return Settings(**base)


async def _user(sessionmaker):
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=CHAT_ID, timezone=PARIS))
        await session.commit()


async def _candidates(sessionmaker, settings, *domains, packet="forums"):
    async with sessionmaker() as session:
        await packets.record_candidates(
            session, settings, packet=packet, hosts=domains, allowed=("reddit.com",), now=NOW
        )
        await session.commit()
        return await packets.open_candidates(session, packet)


async def _tap(sessionmaker, bot, settings, data, markup=None):
    await ui.handle_callback(
        sessionmaker, bot, settings, FrozenClock(NOW), callback_id="cb", chat_id=CHAT_ID,
        message_id=7, data=data, markup=markup,
    )


# --- texts ---------------------------------------------------------------------------------


def test_the_no_results_texts_are_todays_with_the_switch_off_and_point_at_the_buttons_on():
    for code in (search.NO_RESULTS_FILTERED, search.NO_RESULTS_PROVIDER):
        off = research_ui.completion_text(
            status="failed", error_code=code, visible_cards=0, packet="forums", domains=("reddit.com",)
        )
        assert off == research_ui.FAILED_TEXT.format(
            error=research_ui.PACKET_ERROR_RU[code].format(
                where=research_ui.where("forums", ("reddit.com",)), setting="PACKET_FORUMS"
            )
        )
        on = research_ui.completion_text(
            status="failed", error_code=code, visible_cards=0, packet="forums",
            domains=("reddit.com",), sources=True,
        )
        assert "Сайты пакетов" in on and "PACKET_FORUMS" not in on
    offered = research_ui.completion_text(
        status="failed", error_code=search.NO_RESULTS_FILTERED, visible_cards=0, packet="forums",
        domains=("reddit.com",), sources=True, offer=True,
    )
    assert "кнопками ниже" in offered


def test_callback_data_stays_under_telegrams_64_bytes():
    big = packets.Candidate(
        id=2**31 - 1, packet="forums", domain="a" * 60 + ".example", origin="filtered",
        why=None, seen_count=1, status="open", epoch="abcdef",
    )
    markup = ui.failure_keyboard("forums", [big, big, big, big])
    data = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert len(data) == 4 and data[-1] == "ps:l:forums"
    _text, listed = ui.render_list("forums", ("reddit.com",), [big])
    data += [b.callback_data for row in listed.inline_keyboard for b in row]
    assert all(len(d.encode()) <= 64 for d in data)
    assert ui.failure_keyboard("forums", []) is None


def test_the_prefix_is_telegram_only():
    assert "ps:a:1:abcdef".startswith(ingress.BLOCKED_CALLBACK_PREFIX)


# --- the failure line's buttons -------------------------------------------------------------


async def test_a_filtered_search_sends_its_line_with_the_top_three_candidates(sessionmaker, monkeypatch):
    await _user(sessionmaker)
    settings = _settings()
    citations = tuple(
        Citation(url=f"https://{host}/t/1")
        for host in ("one.example", "two.example", "three.example", "four.example", "www.one.example")
    )

    async def fake_find_urls(provider, **kwargs):
        usage = LLMUsage(input_tokens=1, cached_tokens=0, output_tokens=1, cost_usd=decimal.Decimal("0.001"))
        response = LLMResponse(text="", usage=usage, model="fake", citations=citations)
        return search.SearchOutcome(urls=(), error_code=search.NO_RESULTS_FILTERED, responses=(response,))

    monkeypatch.setattr(search, "find_urls", fake_find_urls)
    clock = FrozenClock(NOW)
    async with sessionmaker() as session:
        _job, refusal = await jobs.enqueue_study(
            session, settings, clock, timezone=PARIS, packet="forums", topic="сон"
        )
        await session.commit()
    assert refusal is None
    bot, fake = make_bot()
    provider = FakeLLMProvider()
    assert await process_one_job(sessionmaker, settings, provider, clock, bot, provider, provider)

    (message,) = fake.sent
    assert "кнопками ниже" in message.text
    rows = message.reply_markup.inline_keyboard
    assert [r[0].text for r in rows[:-1]] == ["➕ one.example", "➕ two.example", "➕ three.example"]
    assert rows[-1][0].callback_data == "ps:l:forums"


@pytest.mark.parametrize("code", [search.NO_RESULTS_PROVIDER, search.NO_RESULTS_RECENT])
async def test_only_a_filtered_search_carries_the_buttons(sessionmaker, monkeypatch, code):
    """Another empty search may have kept candidates too; its line does not
    point at buttons, so it gets none (they wait in the lists)."""
    await _user(sessionmaker)
    settings = _settings()

    async def fake_find_urls(provider, **kwargs):
        usage = LLMUsage(input_tokens=1, cached_tokens=0, output_tokens=1, cost_usd=decimal.Decimal("0.001"))
        response = LLMResponse(text="", usage=usage, model="fake", citations=(Citation(url="https://one.example/"),))
        return search.SearchOutcome(urls=(), error_code=code, responses=(response,))

    monkeypatch.setattr(search, "find_urls", fake_find_urls)
    clock = FrozenClock(NOW)
    async with sessionmaker() as session:
        await jobs.enqueue_study(session, settings, clock, timezone=PARIS, packet="forums", topic="сон")
        await session.commit()
    bot, fake = make_bot()
    provider = FakeLLMProvider()
    assert await process_one_job(sessionmaker, settings, provider, clock, bot, provider, provider)
    (message,) = fake.sent
    assert message.reply_markup is None
    assert "кнопками ниже" not in message.text
    async with sessionmaker() as session:
        assert [c.domain for c in await packets.open_candidates(session, "forums")] == ["one.example"]


async def test_with_the_switch_off_the_line_is_todays_and_has_no_buttons(sessionmaker, monkeypatch):
    await _user(sessionmaker)
    settings = _settings(RESEARCH_SOURCES_ENABLED=False)

    async def fake_find_urls(provider, **kwargs):
        usage = LLMUsage(input_tokens=1, cached_tokens=0, output_tokens=1, cost_usd=decimal.Decimal("0.001"))
        response = LLMResponse(text="", usage=usage, model="fake", citations=(Citation(url="https://one.example/"),))
        return search.SearchOutcome(urls=(), error_code=search.NO_RESULTS_FILTERED, responses=(response,))

    monkeypatch.setattr(search, "find_urls", fake_find_urls)
    clock = FrozenClock(NOW)
    async with sessionmaker() as session:
        await jobs.enqueue_study(session, settings, clock, timezone=PARIS, packet="forums", topic="сон")
        await session.commit()
    bot, fake = make_bot()
    provider = FakeLLMProvider()
    assert await process_one_job(sessionmaker, settings, provider, clock, bot, provider, provider)
    (message,) = fake.sent
    assert message.reply_markup is None
    assert message.text == research_ui.completion_text(
        status="failed", error_code=search.NO_RESULTS_FILTERED, visible_cards=0,
        packet="forums", domains=("reddit.com",),
    )
    assert "Сайты пакетов" not in message.text and "кнопк" not in message.text


# --- taps --------------------------------------------------------------------------------------


async def test_add_and_dismiss_answer_and_drop_only_that_candidates_buttons(sessionmaker):
    settings = _settings()
    first, second = await _candidates(sessionmaker, settings, "one.example", "two.example")
    _text, markup = ui.render_list("forums", ("reddit.com",), [first, second])
    bot, fake = make_bot()

    await _tap(sessionmaker, bot, settings, f"ps:a:{first.id}:{first.epoch}", markup)
    assert fake.answered[-1].text == ui.ADDED_TEXT.format(domain="one.example", packet="forums")
    left = fake.markup_edits[-1].reply_markup.inline_keyboard
    assert all(str(first.id) not in (b.callback_data or "") for row in left for b in row)
    assert any(str(second.id) in (b.callback_data or "") for row in left for b in row)

    await _tap(sessionmaker, bot, settings, f"ps:x:{second.id}:{second.epoch}")
    assert fake.answered[-1].text == ui.DISMISSED_TEXT.format(domain="two.example")
    async with sessionmaker() as session:
        statuses = dict((await session.execute(select(PacketCandidate.domain, PacketCandidate.status))).all())
        lists = await packets.effective(session, settings)
    assert statuses == {"one.example": "added", "two.example": "dismissed"}
    assert lists["forums"] == ("reddit.com", "one.example")


@pytest.mark.parametrize(
    "data",
    ["ps:a:{id}:zzzzzz", "ps:a:{id}", "ps:a:abc:{epoch}", "ps:q:{id}:{epoch}", "ps:", "ps:l:lens",
     "ps:a:99999999999999999999:{epoch}", "ps:s:forums:extra"],
)
async def test_stale_and_forged_taps_change_nothing(sessionmaker, data):
    settings = _settings()
    (candidate,) = await _candidates(sessionmaker, settings, "one.example")
    bot, fake = make_bot()
    await _tap(sessionmaker, bot, settings, data.format(id=candidate.id, epoch=candidate.epoch))
    assert fake.answered[-1].text == ui.STALE
    async with sessionmaker() as session:
        row = await session.get(PacketCandidate, candidate.id)
    assert row.status == "open"


async def test_a_replayed_tap_is_stale(sessionmaker):
    settings = _settings()
    (candidate,) = await _candidates(sessionmaker, settings, "one.example")
    bot, fake = make_bot()
    data = f"ps:a:{candidate.id}:{candidate.epoch}"
    await _tap(sessionmaker, bot, settings, data)
    await _tap(sessionmaker, bot, settings, data)
    assert fake.answered[-1].text == ui.STALE


async def test_with_the_switch_off_a_tap_says_so_and_changes_nothing(sessionmaker):
    (candidate,) = await _candidates(sessionmaker, _settings(), "one.example")
    bot, fake = make_bot()
    await _tap(sessionmaker, bot, _settings(RESEARCH_SOURCES_ENABLED=False),
               f"ps:a:{candidate.id}:{candidate.epoch}")
    assert fake.answered[-1].text == ui.OFF
    async with sessionmaker() as session:
        assert (await session.get(PacketCandidate, candidate.id)).status == "open"


async def test_all_candidates_sends_the_list_and_suggest_queues_a_run(sessionmaker):
    await _user(sessionmaker)
    settings = _settings()
    await _candidates(sessionmaker, settings, "one.example")
    bot, fake = make_bot()
    await _tap(sessionmaker, bot, settings, "ps:l:forums")
    (listed,) = fake.sent
    assert "one.example" in listed.text and "reddit.com" in listed.text
    assert listed.reply_markup.inline_keyboard[-1][0].callback_data == "ps:s:forums"

    await _tap(sessionmaker, bot, settings, "ps:s:forums")
    assert fake.answered[-1].text == ui.SUGGEST_QUEUED.format(packet="forums")
    async with sessionmaker() as session:
        assert (await session.execute(select(SiteSuggest.status))).scalars().all() == ["queued"]
    await _tap(sessionmaker, bot, settings, "ps:s:forums")
    assert fake.answered[-1].text == ui.SUGGEST_REFUSALS["busy"]


def test_without_keeps_the_other_buttons():
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="a", callback_data="ps:a:1:abcdef"),
         InlineKeyboardButton(text="x", callback_data="ps:x:1:abcdef")],
        [InlineKeyboardButton(text="a", callback_data="ps:a:12:abcdef")],
        [InlineKeyboardButton(text="all", callback_data="ps:l:forums")],
    ])
    left = ui._without(markup, 1)
    assert [[b.callback_data for b in row] for row in left.inline_keyboard] == [
        ["ps:a:12:abcdef"], ["ps:l:forums"],
    ]


async def test_a_very_long_domain_still_fits_the_toast(sessionmaker):
    """Telegram refuses a toast over 200 characters; a domain may be 253."""
    settings = _settings()
    long_domain = ".".join(["a" * 60, "b" * 60, "c" * 60, "d" * 40, "example"])
    assert packets.check_domain(long_domain) == (long_domain, packets.OK)
    first, second = await _candidates(sessionmaker, settings, long_domain, "two." + long_domain[:-12] + ".example")
    bot, fake = make_bot()
    await _tap(sessionmaker, bot, settings, f"ps:a:{first.id}:{first.epoch}")
    await _tap(sessionmaker, bot, settings, f"ps:x:{second.id}:{second.epoch}")
    assert [len(a.text) <= 200 for a in fake.answered[-2:]] == [True, True]
    assert fake.answered[-2].text.startswith("Добавил " + "a" * 39 + "…")
    async with sessionmaker() as session:
        assert long_domain in (await packets.effective(session, settings))["forums"]
