"""R2, memory confirmation: «Спрашивать перед записью».

anchor-recall-skills-plan.md section 4. Pinned here:

- with the switch on, the extractor writes no memory row: it holds the
  fact; rules still become proposals; /remember is never held;
- a fact already in memory, or already waiting, is not asked about;
- one card a day, once the dialog has gone quiet, held by pause, /quiet
  and quiet hours, never dropped;
- ✓ writes through write_memory (supersede included), ✖ rejects, «Все»
  and «Ничего» decide the whole card, a replayed or foreign tap is stale;
- expiry, the pending cap, and deletion 30 days after a decision;
- off by default, and /delete resets it.
"""

from __future__ import annotations

import datetime

import pytest
from sqlalchemy import select, update
from test_menu import _build, _callback_update, _feed, _seed

from app.config import Settings
from app.core import extract, memory_confirm, proposal, purge
from app.core.clock import FrozenClock
from app.core.scene import Deferred
from app.db.models import Job, Memory, MemoryCandidate, Message, Proposal, UserState
from app.tg import memory_confirm as ui
from app.tg import menu

START = datetime.datetime(2026, 12, 4, 10, 0, tzinfo=datetime.UTC)  # 11:00 Paris
HOUR = datetime.timedelta(hours=1)
DAY = datetime.timedelta(days=1)

ON = Settings(_env_file=None, MEMORY_CONFIRM_ENABLED=True, TZ_DEFAULT="Europe/Paris")


class Clock(FrozenClock):
    def advance(self, delta: datetime.timedelta) -> None:
        self._now = self._now + delta


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []
        self.edits: list[tuple[int, str, object]] = []
        self.answers: list[str | None] = []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((text, reply_markup))

        class _M:
            message_id = 40 + len(self.sent)

        return _M()

    async def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        self.edits.append((message_id, text, reply_markup))

    async def answer_callback_query(self, callback_id, text=None):
        self.answers.append(text)


@pytest.fixture
def clock():
    return Clock(START)


async def _on(sessionmaker, on: bool = True) -> None:
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=7, timezone="Europe/Paris"))
        await session.commit()
        if on:
            await memory_confirm.set_confirm(session, True)


def _fact(text: str, kind: str = "preference", confidence: float = 0.9, supersedes_id=None) -> dict:
    return {"kind": kind, "text": text, "confidence": confidence, "supersedes_id": supersedes_id}


async def _extract(sessionmaker, clock, *facts: dict, settings: Settings = ON) -> None:
    result = {"journal": None, "memories": list(facts), "proposals": []}
    async with sessionmaker() as session:
        await extract._apply(session, settings, clock, result, local_date=START.date())


async def _memories(sessionmaker) -> list[Memory]:
    async with sessionmaker() as session:
        return list((await session.execute(select(Memory).order_by(Memory.id))).scalars())


async def _candidates(sessionmaker) -> list[MemoryCandidate]:
    async with sessionmaker() as session:
        result = await session.execute(select(MemoryCandidate).order_by(MemoryCandidate.id))
        return list(result.scalars())


async def _send_card(sessionmaker, clock, bot, settings: Settings = ON) -> None:
    async with sessionmaker() as session:
        await ui.run_job(session, settings, clock, bot, {})


async def _tap(sessionmaker, clock, bot, data: str, message_id: int, settings: Settings = ON) -> None:
    await ui.handle_callback(
        sessionmaker, settings, clock, bot,
        callback_id="c", chat_id=7, message_id=message_id, data=data,
    )


# --- holding ------------------------------------------------------------------


async def test_off_by_default_the_extractor_writes_as_before(sessionmaker, clock):
    assert Settings(_env_file=None).MEMORY_CONFIRM_ENABLED is False
    await _on(sessionmaker, on=False)
    await _extract(sessionmaker, clock, _fact("Не пьёт кофе"))
    assert [m.text for m in await _memories(sessionmaker)] == ["Не пьёт кофе"]
    assert await _candidates(sessionmaker) == []


async def test_the_switch_needs_the_feature_flag(sessionmaker, clock):
    await _on(sessionmaker)
    await _extract(sessionmaker, clock, _fact("Не пьёт кофе"), settings=Settings(_env_file=None))
    assert [m.text for m in await _memories(sessionmaker)] == ["Не пьёт кофе"]


async def test_on_the_extractor_holds_instead_of_writing(sessionmaker, clock):
    await _on(sessionmaker)
    await _extract(
        sessionmaker,
        clock,
        _fact("Не пьёт кофе"),
        _fact("Живёт в Лилле", kind="identity"),
        _fact("Может, любит джаз", confidence=0.5),  # below the bar: dropped, as before
        _fact("Всегда начинай с главного", kind=proposal.RULE),  # rules: proposals, as before
    )
    assert await _memories(sessionmaker) == []
    held = await _candidates(sessionmaker)
    assert [(c.kind, c.text, c.state) for c in held] == [
        ("preference", "Не пьёт кофе", "pending"),
        ("identity", "Живёт в Лилле", "pending"),
    ]
    async with sessionmaker() as session:
        assert len((await session.execute(select(Proposal))).scalars().all()) == 1


async def test_known_and_waiting_facts_are_not_asked_twice(sessionmaker, clock):
    await _on(sessionmaker)
    async with sessionmaker() as session:
        session.add(Memory(kind="preference", text="Не пьёт кофе", source="user"))
        await session.commit()
    await _extract(sessionmaker, clock, _fact("Не пьёт кофе"), _fact("Любит джаз"))
    await _extract(sessionmaker, clock, _fact("любит джаз"))
    assert [c.text for c in await _candidates(sessionmaker)] == ["Любит джаз"]


async def test_the_pending_cap_expires_the_oldest(sessionmaker, clock):
    await _on(sessionmaker)
    settings = Settings(_env_file=None, MEMORY_CONFIRM_ENABLED=True, MEMORY_CANDIDATE_MAX=2)
    for n, text in enumerate(("Кошка Муся", "Пёс Бобик", "Попугай Кеша")):
        clock.advance(datetime.timedelta(minutes=n))
        await _extract(sessionmaker, clock, _fact(text), settings=settings)
    assert [(c.text, c.state) for c in await _candidates(sessionmaker)] == [
        ("Кошка Муся", "expired"),
        ("Пёс Бобик", "pending"),
        ("Попугай Кеша", "pending"),
    ]


async def test_remember_is_never_held(sessionmaker, clock):
    await _on(sessionmaker, on=False)
    dp, bot, _fake = _build(sessionmaker, settings=ON)
    async with sessionmaker() as session:
        await memory_confirm.set_confirm(session, True)
    from test_menu import _command_update

    from app.db.models import TelegramUpdate

    async with sessionmaker() as session:
        session.add(TelegramUpdate(update_id=1, payload={}))
        await session.commit()
    await _feed(dp, bot, _command_update(1, "/remember не ем мясо"))
    # /remember asks for a kind first (its own keyboard), never the card.
    assert await _candidates(sessionmaker) == []


# --- the card -----------------------------------------------------------------


async def _quiet(sessionmaker, clock, hours: float) -> None:
    async with sessionmaker() as session:
        session.add(
            Message(role="user", content="пока", kind="chat", created_at=clock.now_utc() - hours * HOUR)
        )
        await session.commit()


async def test_a_card_is_due_once_the_dialog_is_quiet_and_once_a_day(sessionmaker, clock):
    await _on(sessionmaker)
    await _extract(sessionmaker, clock, _fact("Не пьёт кофе"))
    await _quiet(sessionmaker, clock, 1)
    async with sessionmaker() as session:
        assert await memory_confirm.maybe_enqueue(session, ON, clock) == 0  # still talking
    clock.advance(ON.SCENE_IDLE_HOURS * HOUR)
    async with sessionmaker() as session:
        assert await memory_confirm.maybe_enqueue(session, ON, clock) == 1
        assert await memory_confirm.maybe_enqueue(session, ON, clock) == 0  # deduplicated
        jobs = (await session.execute(select(Job).where(Job.kind == "memory_confirm"))).scalars().all()
    assert len(jobs) == 1

    bot = FakeBot()
    await _send_card(sessionmaker, clock, bot)
    (text, markup), = bot.sent
    assert text.startswith("Я бы запомнил:\n1. Не пьёт кофе")
    assert [[b.callback_data for b in row] for row in markup.inline_keyboard] == [
        [f"mc:a:{(await _candidates(sessionmaker))[0].id}", f"mc:r:{(await _candidates(sessionmaker))[0].id}"],
        ["mc:A", "mc:R"],
    ]
    # A second job the same day sends nothing, even with new facts.
    await _extract(sessionmaker, clock, _fact("Любит джаз"))
    await _send_card(sessionmaker, clock, bot)
    assert len(bot.sent) == 1
    async with sessionmaker() as session:
        assert await memory_confirm.card_due(session, ON, clock) is False
    # Tomorrow, the one still waiting.
    clock.advance(DAY)
    async with sessionmaker() as session:
        assert await memory_confirm.card_due(session, ON, clock) is True


async def test_the_card_waits_for_quiet_hours_and_pause(sessionmaker, clock):
    await _on(sessionmaker)
    await _extract(sessionmaker, clock, _fact("Не пьёт кофе"))
    async with sessionmaker() as session:
        await session.execute(update(UserState).values(quiet_until=START + DAY))
        await session.commit()
    bot = FakeBot()
    with pytest.raises(Deferred):
        await _send_card(sessionmaker, clock, bot)
    assert bot.sent == []
    async with sessionmaker() as session:
        await session.execute(update(UserState).values(quiet_until=None, persona_active=False))
        await session.commit()
    with pytest.raises(Deferred):
        await _send_card(sessionmaker, clock, bot)
    assert bot.sent == []


async def test_nothing_pending_no_card(sessionmaker, clock):
    await _on(sessionmaker)
    bot = FakeBot()
    await _send_card(sessionmaker, clock, bot)
    assert bot.sent == []
    async with sessionmaker() as session:
        assert await memory_confirm.card_due(session, ON, clock) is False


# --- deciding -----------------------------------------------------------------


async def _card(sessionmaker, clock, *texts: str) -> tuple[FakeBot, int, list[MemoryCandidate]]:
    await _on(sessionmaker)
    await _extract(sessionmaker, clock, *(_fact(t) for t in texts))
    bot = FakeBot()
    await _send_card(sessionmaker, clock, bot)
    return bot, 41, await _candidates(sessionmaker)


async def test_tick_writes_cross_rejects_and_the_card_rerenders(sessionmaker, clock):
    bot, card, (coffee, jazz) = await _card(sessionmaker, clock, "Не пьёт кофе", "Любит джаз")

    await _tap(sessionmaker, clock, bot, f"mc:a:{coffee.id}", card)
    memories = await _memories(sessionmaker)
    assert [(m.text, m.source) for m in memories] == [("Не пьёт кофе", "extractor")]
    assert bot.answers[-1] == ui.ACCEPTED_ANSWER
    message_id, text, markup = bot.edits[-1]
    assert message_id == card and "1. ✓ Не пьёт кофе" in text and "2. Любит джаз" in text
    assert [[b.callback_data for b in row] for row in markup.inline_keyboard] == [
        [f"mc:a:{jazz.id}", f"mc:r:{jazz.id}"],
        ["mc:A", "mc:R"],
    ]

    await _tap(sessionmaker, clock, bot, f"mc:r:{jazz.id}", card)
    assert len(await _memories(sessionmaker)) == 1
    _, text, markup = bot.edits[-1]
    assert "2. ✖ Любит джаз" in text and text.endswith(ui.FOOTER_DONE) and markup is None
    states = {c.text: (c.state, c.decided_at is not None) for c in await _candidates(sessionmaker)}
    assert states == {"Не пьёт кофе": ("accepted", True), "Любит джаз": ("rejected", True)}


async def test_a_replayed_or_foreign_tap_is_stale(sessionmaker, clock):
    bot, card, (coffee,) = await _card(sessionmaker, clock, "Не пьёт кофе")
    await _tap(sessionmaker, clock, bot, f"mc:a:{coffee.id}", card)
    await _tap(sessionmaker, clock, bot, f"mc:a:{coffee.id}", card)
    assert bot.answers[-1] == ui.STALE
    assert len(await _memories(sessionmaker)) == 1
    await _tap(sessionmaker, clock, bot, "mc:A", card)
    assert bot.answers[-1] == ui.STALE
    for data in ("mc:a:999", "mc:x", "mc:a:", "mc:"):
        await _tap(sessionmaker, clock, bot, data, card)
        assert bot.answers[-1] == ui.STALE


async def test_all_and_none(sessionmaker, clock):
    bot, card, _rows = await _card(sessionmaker, clock, "Кошка Муся", "Пёс Бобик")
    await _tap(sessionmaker, clock, bot, "mc:A", card)
    assert sorted(m.text for m in await _memories(sessionmaker)) == ["Кошка Муся", "Пёс Бобик"]
    assert {c.state for c in await _candidates(sessionmaker)} == {"accepted"}

    async with sessionmaker() as session:
        await session.execute(update(UserState).values(memory_card_on=None))
        await session.commit()
    await _extract(sessionmaker, clock, _fact("Попугай Кеша"))
    await _send_card(sessionmaker, clock, bot)
    await _tap(sessionmaker, clock, bot, "mc:R", 42)
    assert len(await _memories(sessionmaker)) == 2
    assert (await _candidates(sessionmaker))[-1].state == "rejected"


async def test_tick_supersedes_as_the_extractor_would_have(sessionmaker, clock):
    await _on(sessionmaker)
    async with sessionmaker() as session:
        old = Memory(kind="identity", text="Живёт в Лилле", source="extractor")
        session.add(old)
        await session.commit()
        old_id = old.id
    await _extract(sessionmaker, clock, _fact("Живёт в Руане", kind="identity", supersedes_id=old_id))
    bot = FakeBot()
    await _send_card(sessionmaker, clock, bot)
    (candidate,) = await _candidates(sessionmaker)
    await _tap(sessionmaker, clock, bot, f"mc:a:{candidate.id}", 41)
    old_row, new_row = await _memories(sessionmaker)
    assert old_row.superseded_by == new_row.id and new_row.text == "Живёт в Руане"
    assert (await _candidates(sessionmaker))[0].memory_id == new_row.id


async def test_the_card_button_goes_through_the_router(sessionmaker, clock):
    _bot, card, (coffee,) = await _card(sessionmaker, clock, "Не пьёт кофе")
    dp, bot, _fake = _build(sessionmaker, settings=ON, clock=clock)
    await _feed(dp, bot, _callback_update(5, f"mc:a:{coffee.id}", message_id=card))
    assert [m.text for m in await _memories(sessionmaker)] == ["Не пьёт кофе"]


# --- expiry and cleanup ---------------------------------------------------------


async def test_pending_expires_and_decided_is_deleted_after_30_days(sessionmaker, clock):
    bot, card, (coffee, jazz) = await _card(sessionmaker, clock, "Не пьёт кофе", "Любит джаз")
    await _tap(sessionmaker, clock, bot, f"mc:a:{coffee.id}", card)
    clock.advance(ON.MEMORY_CANDIDATE_TTL_DAYS * DAY)
    async with sessionmaker() as session:
        assert await memory_confirm.sweep(session, ON, clock) == (1, 0)
    assert {c.text: c.state for c in await _candidates(sessionmaker)}["Любит джаз"] == "expired"
    await _tap(sessionmaker, clock, bot, f"mc:a:{jazz.id}", card)
    assert bot.answers[-1] == ui.STALE
    clock.advance(memory_confirm.DECIDED_KEEP_DAYS * DAY)
    async with sessionmaker() as session:
        assert await memory_confirm.sweep(session, ON, clock) == (0, 2)
    assert await _candidates(sessionmaker) == []
    assert [m.text for m in await _memories(sessionmaker)] == ["Не пьёт кофе"]  # the memory stays


# --- the switch -----------------------------------------------------------------


async def test_the_menu_switch(sessionmaker, clock):
    await _seed(sessionmaker, 1, 2, 3)
    dp, bot, fake = _build(sessionmaker, settings=ON, clock=clock)
    await _feed(dp, bot, _callback_update(1, "mn:a:mem_confirm_on", message_id=1))
    async with sessionmaker() as session:
        assert (await session.get(UserState, 1)).memory_confirm is True
    assert ui.SWITCHED_ON in [m.text for m in fake.sent]
    await _feed(dp, bot, _callback_update(2, "mn:a:mem_confirm_off", message_id=1))
    async with sessionmaker() as session:
        assert (await session.get(UserState, 1, populate_existing=True)).memory_confirm is False


def test_the_switch_shows_only_with_the_feature():
    view_off, view_on = menu.MenuView(memory_confirm=False), menu.MenuView(memory_confirm=True)

    def offered(settings, view):
        _, markup = menu.render("mem", settings, web=False, view=view, origin=None)
        return {b.callback_data for row in markup.inline_keyboard for b in row}

    assert "mn:a:mem_confirm_on" in offered(ON, view_off)
    assert "mn:a:mem_confirm_off" in offered(ON, view_on)
    plain = Settings(_env_file=None)
    assert not {"mn:a:mem_confirm_on", "mn:a:mem_confirm_off"} & offered(plain, view_on)


def test_delete_resets_the_switch():
    values = purge.reset_values(Settings(_env_file=None), FrozenClock(START))
    assert values["memory_confirm"] is False and values["memory_card_on"] is None
    assert "memory_candidate" in purge.PURGED_TABLES


def test_settings_are_bounded():
    for name, bad in (("MEMORY_CANDIDATE_TTL_DAYS", 0), ("MEMORY_CANDIDATE_TTL_DAYS", 15),
                      ("MEMORY_CANDIDATE_MAX", 0), ("MEMORY_CANDIDATE_MAX", 11)):
        with pytest.raises(ValueError):
            Settings(_env_file=None, **{name: bad})
