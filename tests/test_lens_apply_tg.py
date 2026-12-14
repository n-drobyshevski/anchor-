"""L6a in Telegram: «N · применить» on the garden message, the link card,
and its «Да, записать» / «Нет» (app/tg/garden.py), end to end through
the router, the job (app/core/lens_assist.py with a fake provider) and
tests/vault_fake.py.

- the keyboard: «применить» under a live link gap only, with the switch
  on and no live draft; the callback grammar's new letters;
- the tap: its answer, the item's mark, the refusals in words;
- `send_assist_results`: the card (both lines, «Точно?», two buttons)
  under the garden's holds, a failed line's reason with its code, a
  card for a gap no longer open dropped, an expired card's keyboard
  removed;
- the confirm: both notes written, the card's outcome line, the garden
  item re-rendered; «Нет»; a note changed since; a stale press;
- logs carry no title, line or path.

All notes are synthetic.
"""

from __future__ import annotations

import datetime
import json
import logging

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Update
from conftest import FakeLLMProvider, FakeSession
from sqlalchemy import select

from app.core import lens_assist
from app.core.clock import FrozenClock
from app.db.models import LensGap, LensGapDraft
from app.tg import garden
from app.tg.router import build_router
from app.vault.client import VaultClient
from tests.test_lens_assist import EPOCH, LINE, NOW, TZ, run, seed, settings
from tests.vault_fake import FakeVault

pytestmark = pytest.mark.asyncio

CHAT_ID = 555
GARDEN_MESSAGE = 1  # FakeSession's first message id
CARD_MESSAGE = 2


@pytest.fixture
def vault(monkeypatch) -> FakeVault:
    fake = FakeVault()
    monkeypatch.setattr(VaultClient, "from_settings", classmethod(lambda cls, settings: fake))
    return fake


def _bot() -> tuple[Bot, FakeSession]:
    fake = FakeSession()
    return Bot(token="123456:TESTTOKEN", session=fake), fake


def _press(update_id: int, data: str, message_id: int, text: str = "…") -> Update:
    return Update.model_validate(
        {
            "update_id": update_id,
            "callback_query": {
                "id": f"cb{update_id}",
                "from": {"id": CHAT_ID, "is_bot": False, "first_name": "Test"},
                "chat_instance": "ci",
                "data": data,
                "message": {
                    "message_id": message_id,
                    "date": 0,
                    "chat": {"id": CHAT_ID, "type": "private"},
                    "text": text,
                },
            },
        }
    )


async def _tap(sessionmaker, data: str, message_id: int, s=None, text: str = "…") -> FakeSession:
    bot, fake = _bot()
    dp = Dispatcher()
    dp.include_router(build_router(sessionmaker, s or settings(), FakeLLMProvider(), clock=FrozenClock(NOW)))
    await dp.feed_update(bot, _press(1, data, message_id, text))
    return fake


def _rows(markup) -> list[list[tuple[str, str]]]:
    if markup is None:
        return []
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


async def _sent_garden(sessionmaker, vault, s=None) -> dict:
    """The seeded garden, sent as message 1 by `send_pending`."""
    ids = await seed(sessionmaker, vault, sent=False)
    bot, fake = _bot()
    assert await garden.send_pending(sessionmaker, bot, s or settings(), FrozenClock(NOW))
    ids["markup"] = fake.sent[0].reply_markup
    return ids


async def _draft(sessionmaker, gap_id: int) -> LensGapDraft:
    async with sessionmaker() as session:
        return (
            await session.execute(
                select(LensGapDraft).where(LensGapDraft.gap_id == gap_id).order_by(LensGapDraft.id.desc())
            )
        ).scalars().first()


async def _card(sessionmaker, vault, s=None, p=None) -> tuple[dict, FakeSession]:
    """Garden sent, «применить» tapped, the job run, the card sent (id 2)."""
    ids = await _sent_garden(sessionmaker, vault, s)
    fake = await _tap(sessionmaker, f"lg:p:{ids['link']}:{EPOCH}", GARDEN_MESSAGE, s)
    assert fake.answered[0].text == garden.APPLY_ANSWER
    row = await _draft(sessionmaker, ids["link"])
    await run(sessionmaker, row.id, p)
    bot, fake = _bot()
    fake._next_message_id = CARD_MESSAGE
    assert await garden.send_assist_results(sessionmaker, bot, s or settings(), FrozenClock(NOW)) == 1
    ids["draft"] = row.id
    return ids, fake


# --- the keyboard and the grammar ---------------------------------------------------


def test_the_grammar_takes_the_new_letters():
    assert garden.parse_callback("lg:p:12:k3f7qa") == (garden.APPLY, 12, "k3f7qa")
    assert garden.parse_callback("lg:w:12:k3f7qa") == (garden.WRITE, 12, "k3f7qa")
    assert garden.parse_callback("lg:q:12:k3f7qa") == (garden.DISCARD, 12, "k3f7qa")
    assert len(garden.callback_data("p", 2**31 - 1, "abcdef").encode()) <= 22


async def test_apply_is_offered_under_a_live_link_gap_only(sessionmaker, vault):
    ids = await _sent_garden(sessionmaker, vault)
    rows = _rows(ids["markup"])
    apply_rows = [row for row in rows if any(data.startswith("lg:p:") for _, data in row)]
    # Beside its «проверить» (L6a).
    assert apply_rows == [[
        ("1 · проверить", f"lg:k:{ids['link']}:{EPOCH}"),
        ("1 · применить", f"lg:p:{ids['link']}:{EPOCH}"),
    ]]


async def test_no_apply_with_the_switch_off(sessionmaker, vault):
    ids = await _sent_garden(sessionmaker, vault, settings(LENS_APPLY_ENABLED=False))
    assert not any(data.startswith("lg:p:") for row in _rows(ids["markup"]) for _, data in row)


# --- the tap ------------------------------------------------------------------------


async def test_the_tap_queues_and_marks_the_item(sessionmaker, vault):
    ids = await _sent_garden(sessionmaker, vault)
    fake = await _tap(sessionmaker, f"lg:p:{ids['link']}:{EPOCH}", GARDEN_MESSAGE)
    assert fake.answered[0].text == garden.APPLY_ANSWER
    (edit,) = fake.edits
    assert garden.MARK_APPLYING in edit.text
    # Its «применить» is gone while the line is being written.
    assert not any(data.startswith("lg:p:") for row in _rows(edit.reply_markup) for _, data in row)
    # A second tap (an old copy of the keyboard) says so.
    fake = await _tap(sessionmaker, f"lg:p:{ids['link']}:{EPOCH}", GARDEN_MESSAGE)
    assert fake.answered[0].text == garden.APPLY_REFUSALS["busy"]


async def test_the_quota_refusal_names_the_number(sessionmaker, vault):
    s = settings(LENS_APPLY_PER_DAY=1)
    ids = await _sent_garden(sessionmaker, vault, s)
    await _tap(sessionmaker, f"lg:p:{ids['link']}:{EPOCH}", GARDEN_MESSAGE, s)
    row = await _draft(sessionmaker, ids["link"])
    await run(sessionmaker, row.id)
    async with sessionmaker() as session:
        await session.execute(
            LensGapDraft.__table__.update().values(status="declined", text=None)
        )
        await session.commit()
    fake = await _tap(sessionmaker, f"lg:p:{ids['link']}:{EPOCH}", GARDEN_MESSAGE, s)
    assert fake.answered[0].text == "На сегодня всё: 1 в день."


async def test_vaultd_with_the_route_off(sessionmaker, vault):
    ids = await _sent_garden(sessionmaker, vault)
    vault.lens_links = False
    fake = await _tap(sessionmaker, f"lg:p:{ids['link']}:{EPOCH}", GARDEN_MESSAGE)
    assert fake.answered[0].text == "В хранилище это выключено (VAULT_LENS_LINKS)."


# --- the card -----------------------------------------------------------------------


async def test_the_card_shows_both_lines_and_asks(sessionmaker, vault):
    ids, fake = await _card(sessionmaker, vault)
    card = fake.sent[0]
    assert card.text.splitlines() == [
        garden.LINK_HEADER,
        "Связь: «Ashby» — «Beer»",
        garden.LINK_INTRO,
        f"[[Beer]] — {LINE} (в «Ashby»)",
        f"[[Ashby]] — {LINE} (в «Beer»)",
        garden.LINK_CONFIRM,
    ]
    assert _rows(card.reply_markup) == [[
        (garden.WRITE_BUTTON, f"lg:w:{ids['link']}:{EPOCH}"),
        (garden.DISCARD_BUTTON, f"lg:q:{ids['link']}:{EPOCH}"),
    ]]
    row = await _draft(sessionmaker, ids["link"])
    assert row.message_id == CARD_MESSAGE and row.offered_at == NOW
    # The garden item says the line is ready.
    assert garden.MARK_APPLY_READY in fake.edits[-1].text


async def test_a_failed_line_says_why_with_its_code(sessionmaker, vault):
    _ids, fake = await _card(sessionmaker, vault, p=FakeLLMProvider(text="не JSON"))
    card = fake.sent[0]
    assert card.reply_markup is None
    assert "модель ответила не по формату (код: parse_fail)" in card.text
    # Every code is named, for matching with the logs.
    assert "provider_error" in garden.assist_error("provider_error")
    assert "mystery_code" in garden.assist_error("mystery_code")


async def test_the_card_waits_for_quiet_hours(sessionmaker, vault):
    ids = await _sent_garden(sessionmaker, vault)
    await _tap(sessionmaker, f"lg:p:{ids['link']}:{EPOCH}", GARDEN_MESSAGE)
    row = await _draft(sessionmaker, ids["link"])
    await run(sessionmaker, row.id)
    night = FrozenClock(datetime.datetime(2026, 9, 30, 22, 0, tzinfo=datetime.timezone.utc))
    bot, fake = _bot()
    assert await garden.send_assist_results(sessionmaker, bot, settings(), night) == 0
    assert fake.sent == []
    assert await garden.send_assist_results(sessionmaker, bot, settings(), FrozenClock(NOW)) == 1


async def test_a_card_for_a_gap_no_longer_open_is_dropped(sessionmaker, vault):
    ids = await _sent_garden(sessionmaker, vault)
    await _tap(sessionmaker, f"lg:p:{ids['link']}:{EPOCH}", GARDEN_MESSAGE)
    row = await _draft(sessionmaker, ids["link"])
    await run(sessionmaker, row.id)
    await _tap(sessionmaker, f"lg:n:{ids['link']}:{EPOCH}", GARDEN_MESSAGE)
    bot, fake = _bot()
    assert await garden.send_assist_results(sessionmaker, bot, settings(), FrozenClock(NOW)) == 0
    assert fake.sent == []
    assert (await _draft(sessionmaker, ids["link"])).status == "stale"


async def test_an_expired_card_loses_its_keyboard(sessionmaker, vault):
    ids, _fake = await _card(sessionmaker, vault)
    bot, fake = _bot()
    later = FrozenClock(NOW + datetime.timedelta(days=8))
    await garden.send_assist_results(sessionmaker, bot, settings(), later)
    assert [m.message_id for m in fake.markup_edits] == [CARD_MESSAGE]
    assert (await _draft(sessionmaker, ids["link"])).status == "expired"


# --- the confirm --------------------------------------------------------------------


async def test_yes_writes_both_notes_and_closes_the_card(sessionmaker, vault):
    ids, card = await _card(sessionmaker, vault)
    text = card.sent[0].text
    fake = await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", CARD_MESSAGE, text=text)
    assert fake.answered[0].text == garden.WRITTEN_ANSWER
    a, b = ids["paths"]
    assert f"\n\n[[Beer]] — {LINE}\n" in vault.notes[a][1]
    assert f"\n\n[[Ashby]] — {LINE}\n" in vault.notes[b][1]
    card_edit, garden_edit = fake.edits
    assert card_edit.message_id == CARD_MESSAGE and card_edit.reply_markup is None
    assert card_edit.text == text + "\n" + garden.LINK_WRITTEN
    assert garden_edit.message_id == GARDEN_MESSAGE and garden.MARK_APPLIED in garden_edit.text
    async with sessionmaker() as session:
        assert (await session.get(LensGap, ids["link"])).status == "done"
    # The same press again: stale, the dead keyboard goes.
    fake = await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", CARD_MESSAGE, text=text)
    assert fake.answered[0].text == garden.STALE_ANSWER
    assert len(vault.link_posts) == 1


async def test_yes_while_the_switch_is_off_writes_nothing_and_keeps_the_card(sessionmaker, vault):
    ids, card = await _card(sessionmaker, vault)
    text = card.sent[0].text
    for off in (settings(LENS_APPLY_ENABLED=False), settings(LENS_ENABLED=False)):
        fake = await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", CARD_MESSAGE, s=off, text=text)
        assert fake.answered[0].text == garden.OFF_ANSWER
        assert fake.edits == [] and fake.markup_edits == []
    assert vault.link_posts == []
    assert (await _draft(sessionmaker, ids["link"])).status == "ready"
    # Back on, the same card writes.
    fake = await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", CARD_MESSAGE, text=text)
    assert fake.answered[0].text == garden.WRITTEN_ANSWER
    assert len(vault.link_posts) == 1


async def test_a_ready_card_waits_while_its_switch_is_off(sessionmaker, vault):
    ids = await _sent_garden(sessionmaker, vault)
    await _tap(sessionmaker, f"lg:p:{ids['link']}:{EPOCH}", GARDEN_MESSAGE)
    row = await _draft(sessionmaker, ids["link"])
    await run(sessionmaker, row.id)
    bot, fake = _bot()
    off = settings(LENS_APPLY_ENABLED=False)
    assert await garden.send_assist_results(sessionmaker, bot, off, FrozenClock(NOW)) == 0
    assert fake.sent == []
    assert (await _draft(sessionmaker, ids["link"])).status == "ready"
    assert await garden.send_assist_results(sessionmaker, bot, settings(), FrozenClock(NOW)) == 1


async def test_yes_from_another_message_is_stale(sessionmaker, vault):
    ids, _card_fake = await _card(sessionmaker, vault)
    fake = await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", GARDEN_MESSAGE)
    assert fake.answered[0].text == garden.STALE_ANSWER
    assert vault.link_posts == []


async def test_no_declines_and_closes_the_card(sessionmaker, vault):
    ids, card = await _card(sessionmaker, vault)
    text = card.sent[0].text
    fake = await _tap(sessionmaker, f"lg:q:{ids['link']}:{EPOCH}", CARD_MESSAGE, text=text)
    assert fake.answered[0].text == garden.DISMISSED_ANSWER
    assert fake.edits[0].text == text + "\n" + garden.LINK_DECLINED
    assert (await _draft(sessionmaker, ids["link"])).status == "declined"
    assert vault.link_posts == []
    # The gap is open again with its «применить».
    garden_edit = fake.edits[-1]
    assert any(data.startswith("lg:p:") for row in _rows(garden_edit.reply_markup) for _, data in row)


async def test_a_note_changed_since_it_was_read(sessionmaker, vault):
    ids, card = await _card(sessionmaker, vault)
    vault.notes[ids["paths"][0]] = ("lens", "Правка с телефона.\n")
    fake = await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", CARD_MESSAGE, text=card.sent[0].text)
    assert fake.answered[0].text == garden.CHANGED_ANSWER
    assert fake.edits[0].text.endswith(garden.LINK_CHANGED)


async def test_an_unanswering_vault_keeps_the_card(sessionmaker, vault):
    from app.vault import errors
    from app.vault.errors import VaultError

    ids, card = await _card(sessionmaker, vault)
    vault.link_error = VaultError(errors.UNAVAILABLE)
    fake = await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", CARD_MESSAGE, text=card.sent[0].text)
    assert fake.answered[0].text == garden.UNAVAILABLE_ANSWER
    assert fake.edits == [] and fake.markup_edits == []
    fake = await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", CARD_MESSAGE, text=card.sent[0].text)
    assert fake.answered[0].text == garden.WRITTEN_ANSWER


def test_the_card_fits_telegram():
    from app.vault import lens

    card = lens.DraftCard(
        draft_id=1, gap_id=1, kind="link", status="ready", text="я" * 200, error_code=None,
        gap_kind="link", gap_titles=("А" * 3000, "Б" * 3000), gap_title=None,
        note_titles=("А" * 3000, "Б" * 3000), gap_open=True,
    )
    assert len(garden.render_link_card(card)) <= 4096


@pytest.fixture
def live_loggers(monkeypatch):
    for name in ("app.tg.garden", "app.tg.router", "app.vault.lens", "app.core.lens_assist", "app.core.echo_write"):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)


async def test_no_log_line_carries_a_title_the_line_or_a_path(sessionmaker, vault, caplog, live_loggers):
    caplog.set_level(logging.DEBUG)
    ids, card = await _card(sessionmaker, vault)
    await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", CARD_MESSAGE, text=card.sent[0].text)
    text = "\n".join(
        f"{r.getMessage()} {json.dumps({k: str(v) for k, v in vars(r).items()}, ensure_ascii=False)}"
        for r in caplog.records
        if r.name.startswith("app.")
    )
    assert "lens draft sent" in text and "link_ok" in text
    for secret in ("Ashby", "Beer", LINE, "Lens/", ".md"):
        assert secret not in text, secret
    assert TZ  # the user's zone is not asserted on: it is not in these lines either
    assert lens_assist.LENS_ASSIST


async def test_a_full_bridges_section_is_said_in_its_own_words(sessionmaker, vault, caplog, live_loggers):
    """vault-org V2: vaultd refuses with `bridges_full` (a note's
    «Мостики» already holds two links): nothing written, the card says
    so in its own short text with no path or note content, the gap
    stays open."""
    ids, card = await _card(sessionmaker, vault)
    text = card.sent[0].text
    before = {path: vault.notes[path][1] for path in ids["paths"]}
    vault.link_bridges_full = True
    with caplog.at_level(logging.INFO):
        fake = await _tap(sessionmaker, f"lg:w:{ids['link']}:{EPOCH}", CARD_MESSAGE, text=text)
    assert fake.answered[0].text == garden.BRIDGES_FULL_ANSWER
    card_edit = fake.edits[0]
    assert card_edit.text == text + "\n" + garden.LINK_BRIDGES_FULL and card_edit.reply_markup is None
    assert {path: vault.notes[path][1] for path in ids["paths"]} == before
    for phrase in (garden.BRIDGES_FULL_ANSWER, garden.LINK_BRIDGES_FULL):
        assert "Мостик" in phrase
        for secret in ("Ashby", "Beer", "Lens/", LINE):
            assert secret not in phrase
    async with sessionmaker() as session:
        assert (await session.get(LensGap, ids["link"])).status == "open"
    assert (await _draft(sessionmaker, ids["link"])).status == "failed"
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "bridges_full" in logged
    for secret in ("Ashby", "Beer", "Lens/", LINE):
        assert secret not in logged
