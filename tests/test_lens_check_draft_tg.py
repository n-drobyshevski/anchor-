"""L6a, part 2, in Telegram: «N · проверить» and «N · набросать» on the
garden message, the drafted note's card and its «в Inbox» / «не нужно»
(app/tg/garden.py), end to end through the router, the job
(app/core/lens_assist.py with a fake provider) and tests/vault_fake.py.

- the keyboard: «проверить» beside every live gap and under a done gap
  this message carries; «набросать» beside it under a live missing note
  only, with the switch on and no live draft; the grammar's new letters;
- «проверить»: its answer per outcome, the item and its rows
  re-rendered (a closed gap loses them, a reopened one gets them back);
- «набросать»: its answer and mark, its refusals in words;
- the card: the draft and the name it will have, «в Inbox» / «не
  нужно», a failed draft's reason with its code, Telegram's 4096;
- «в Inbox»: the note in the inbox, the card's outcome line, the garden
  item re-rendered; «не нужно».

All notes are synthetic.
"""

from __future__ import annotations

import datetime
import json

import pytest
from conftest import FakeLLMProvider
from sqlalchemy import select

from app.core.clock import FrozenClock
from app.db.models import LensGap, LensGapDraft, LensNote, NoteLink
from app.tg import garden
from app.vault import lens
from app.vault.client import VaultClient
from tests.test_lens_apply_tg import CARD_MESSAGE, GARDEN_MESSAGE, _bot, _rows, _tap
from tests.test_lens_assist import EPOCH, NOW, seed
from tests.test_lens_check_draft import BODY, dsettings, job
from tests.vault_fake import FakeVault

pytestmark = pytest.mark.asyncio


@pytest.fixture
def vault(monkeypatch) -> FakeVault:
    fake = FakeVault()
    monkeypatch.setattr(VaultClient, "from_settings", classmethod(lambda cls, settings: fake))
    return fake


async def _sent(sessionmaker, vault, s=None) -> dict:
    ids = await seed(sessionmaker, vault, sent=False)
    bot, fake = _bot()
    assert await garden.send_pending(sessionmaker, bot, s or dsettings(), FrozenClock(NOW))
    ids["markup"] = fake.sent[0].reply_markup
    return ids


async def _draft(sessionmaker, gap_id: int) -> LensGapDraft:
    async with sessionmaker() as session:
        return (
            await session.execute(
                select(LensGapDraft).where(LensGapDraft.gap_id == gap_id).order_by(LensGapDraft.id.desc())
            )
        ).scalars().first()


async def _card(sessionmaker, vault, p=None):
    """Garden sent, «набросать» tapped, the job run, the card sent (id 2)."""
    ids = await _sent(sessionmaker, vault)
    fake = await _tap(sessionmaker, f"lg:s:{ids['missing']}:{EPOCH}", GARDEN_MESSAGE, dsettings())
    assert fake.answered[0].text == garden.DRAFT_ANSWER
    row = await _draft(sessionmaker, ids["missing"])
    await job(sessionmaker, row.id, p)
    bot, fake = _bot()
    fake._next_message_id = CARD_MESSAGE
    assert await garden.send_assist_results(sessionmaker, bot, dsettings(), FrozenClock(NOW)) == 1
    ids["draft"] = row.id
    return ids, fake


# --- the keyboard and the grammar ---------------------------------------------------


def test_the_grammar_takes_check_and_draft():
    assert garden.parse_callback("lg:k:12:k3f7qa") == (garden.CHECK, 12, "k3f7qa")
    assert garden.parse_callback("lg:s:12:k3f7qa") == (garden.DRAFT, 12, "k3f7qa")
    assert garden.parse_callback("lg:z:12:k3f7qa") is None
    assert len(garden.callback_data("k", 2**31 - 1, "abcdef").encode()) <= 22


async def test_check_and_draft_sit_beside_their_gaps(sessionmaker, vault):
    ids = await _sent(sessionmaker, vault)
    rows = _rows(ids["markup"])
    assert [("2 · проверить", f"lg:k:{ids['missing']}:{EPOCH}"), ("2 · набросать", f"lg:s:{ids['missing']}:{EPOCH}")] in rows
    assert not any(data.startswith(f"lg:s:{ids['link']}:") for row in rows for _, data in row)


async def test_no_draft_with_the_switch_off(sessionmaker, vault):
    ids = await _sent(sessionmaker, vault, dsettings(LENS_DRAFT_ENABLED=False))
    rows = _rows(ids["markup"])
    assert not any(data.startswith("lg:s:") for row in rows for _, data in row)
    assert [("2 · проверить", f"lg:k:{ids['missing']}:{EPOCH}")] in rows


# --- «проверить» ----------------------------------------------------------------------


async def test_check_a_gap_still_not_done(sessionmaker, vault):
    ids = await _sent(sessionmaker, vault)
    fake = await _tap(sessionmaker, f"lg:k:{ids['link']}:{EPOCH}", GARDEN_MESSAGE, dsettings())
    assert fake.answered[0].text == garden.CHECK_ANSWERS["still_open"]
    (edit,) = fake.edits
    assert edit.message_id == GARDEN_MESSAGE
    assert any(data == f"lg:d:{ids['link']}:{EPOCH}" for row in _rows(edit.reply_markup) for _, data in row)


async def test_check_a_link_that_is_now_there(sessionmaker, vault):
    ids = await _sent(sessionmaker, vault)
    async with sessionmaker() as session:
        a, b = (await session.get(LensNote, ids["a"])), (await session.get(LensNote, ids["b"]))
        session.add(NoteLink(src_file_id=a.vault_file_id, dst_file_id=b.vault_file_id, outside=False))
        await session.commit()
    fake = await _tap(sessionmaker, f"lg:k:{ids['link']}:{EPOCH}", GARDEN_MESSAGE, dsettings())
    assert fake.answered[0].text == "Проверил: сделано — пункт закрыт."
    (edit,) = fake.edits
    lines = edit.text.splitlines()
    first = lines.index("1. Связь: «Ashby» — «Beer»")
    assert garden.MARK_CLOSED in lines[first : first + 3]
    assert not any(f":{ids['link']}:" in data for row in _rows(edit.reply_markup) for _, data in row)


async def test_check_a_done_gap_inside_and_after_the_grace(sessionmaker, vault):
    ids = await _sent(sessionmaker, vault)
    fake = await _tap(sessionmaker, f"lg:d:{ids['link']}:{EPOCH}", GARDEN_MESSAGE, dsettings())
    (edit,) = fake.edits
    assert garden.MARK_DONE in edit.text
    # The done gap keeps one row: its «проверить».
    assert [("1 · проверить", f"lg:k:{ids['link']}:{EPOCH}")] in _rows(edit.reply_markup)
    fake = await _tap(sessionmaker, f"lg:k:{ids['link']}:{EPOCH}", GARDEN_MESSAGE, dsettings())
    assert fake.answered[0].text == garden.CHECK_ANSWERS["pending"]
    async with sessionmaker() as session:
        row = await session.get(LensGap, ids["link"])
        row.decided_at = NOW - datetime.timedelta(hours=1)
        await session.commit()
    fake = await _tap(sessionmaker, f"lg:k:{ids['link']}:{EPOCH}", GARDEN_MESSAGE, dsettings())
    assert fake.answered[0].text == "Проверил: ещё не сделано — пункт снова открыт."
    (edit,) = fake.edits
    # Back in the same message, with its rows.
    assert any(data == f"lg:d:{ids['link']}:{EPOCH}" for row in _rows(edit.reply_markup) for _, data in row)
    assert garden.MARK_DONE not in edit.text


async def test_a_stale_check(sessionmaker, vault):
    ids = await _sent(sessionmaker, vault)
    fake = await _tap(sessionmaker, f"lg:k:{ids['link']}:abcdef", GARDEN_MESSAGE, dsettings())
    assert fake.answered[0].text == garden.STALE_ANSWER


# --- «набросать» ----------------------------------------------------------------------


async def test_the_draft_tap_queues_and_marks_the_item(sessionmaker, vault):
    ids = await _sent(sessionmaker, vault)
    fake = await _tap(sessionmaker, f"lg:s:{ids['missing']}:{EPOCH}", GARDEN_MESSAGE, dsettings())
    assert fake.answered[0].text == garden.DRAFT_ANSWER
    (edit,) = fake.edits
    assert garden.MARK_DRAFTING in edit.text
    rows = _rows(edit.reply_markup)
    assert not any(data.startswith("lg:s:") for row in rows for _, data in row)
    # Research waits while a draft is live.
    assert not any(data.startswith(f"lg:r:{ids['missing']}:") for row in rows for _, data in row)
    fake = await _tap(sessionmaker, f"lg:s:{ids['missing']}:{EPOCH}", GARDEN_MESSAGE, dsettings())
    assert fake.answered[0].text == garden.DRAFT_REFUSALS["busy"]


async def test_the_draft_quota_refusal_names_its_number(sessionmaker, vault):
    s = dsettings(LENS_DRAFT_PER_DAY=1)
    ids = await _sent(sessionmaker, vault, s)
    await _tap(sessionmaker, f"lg:s:{ids['missing']}:{EPOCH}", GARDEN_MESSAGE, s)
    async with sessionmaker() as session:
        await session.execute(LensGapDraft.__table__.update().values(status="declined", text=None))
        await session.commit()
    fake = await _tap(sessionmaker, f"lg:s:{ids['missing']}:{EPOCH}", GARDEN_MESSAGE, s)
    assert fake.answered[0].text == "На сегодня всё: 1 в день."


# --- the card -------------------------------------------------------------------------


async def test_the_card_shows_the_draft_and_its_name(sessionmaker, vault):
    ids, fake = await _card(sessionmaker, vault)
    card = fake.sent[0]
    assert card.text.splitlines() == [
        garden.DRAFT_HEADER,
        "Нет заметки: «Разнообразие» — упоминают «Ashby»",
        "",
        *BODY.splitlines(),
        "",
        "Запишу в Inbox как «Разнообразие». Отменить потом: /lens undo",
    ]
    assert _rows(card.reply_markup) == [[
        ("в Inbox", f"lg:w:{ids['missing']}:{EPOCH}"),
        ("не нужно", f"lg:q:{ids['missing']}:{EPOCH}"),
    ]]
    assert garden.MARK_DRAFT_READY in fake.edits[-1].text


async def test_a_failed_draft_says_why_with_its_code(sessionmaker, vault):
    _ids, fake = await _card(sessionmaker, vault, p=FakeLLMProvider(text=json.dumps({"line": "x"})))
    card = fake.sent[0]
    assert card.reply_markup is None
    assert card.text.startswith(garden.DRAFT_HEADER)
    assert "Не получилось набросать заметку: модель ответила не по формату (код: parse_fail)" in card.text


def test_the_draft_card_fits_telegram():
    card = lens.DraftCard(
        draft_id=1, gap_id=1, kind="note", status="ready", text="я" * 6000, error_code=None,
        gap_kind="missing_note", gap_titles=("А" * 2000,), gap_title="Б" * 100,
        note_titles=("А" * 2000,), gap_open=True,
    )
    text = garden.render_draft_card(card)
    assert len(text) <= 4096 and "Запишу в Inbox" in text


async def test_in_inbox_writes_the_note_and_closes_the_card(sessionmaker, vault):
    ids, card = await _card(sessionmaker, vault)
    text = card.sent[0].text
    fake = await _tap(sessionmaker, f"lg:w:{ids['missing']}:{EPOCH}", CARD_MESSAGE, dsettings(), text=text)
    assert fake.answered[0].text == garden.ADOPTED_ANSWER
    assert "Echo/Inbox/Разнообразие.md" in vault.notes
    card_edit, garden_edit = fake.edits
    assert card_edit.message_id == CARD_MESSAGE and card_edit.reply_markup is None
    assert card_edit.text == text + "\n" + garden.RESULT_ADOPTED
    assert garden_edit.message_id == GARDEN_MESSAGE and garden.MARK_DRAFTED in garden_edit.text
    # The written gap is done, and keeps its «проверить».
    assert [("2 · проверить", f"lg:k:{ids['missing']}:{EPOCH}")] in _rows(garden_edit.reply_markup)
    fake = await _tap(sessionmaker, f"lg:w:{ids['missing']}:{EPOCH}", CARD_MESSAGE, dsettings(), text=text)
    assert fake.answered[0].text == garden.STALE_ANSWER
    assert len(vault.echo_changesets) == 1


async def test_not_needed_declines_the_draft(sessionmaker, vault):
    ids, card = await _card(sessionmaker, vault)
    text = card.sent[0].text
    fake = await _tap(sessionmaker, f"lg:q:{ids['missing']}:{EPOCH}", CARD_MESSAGE, dsettings(), text=text)
    assert fake.answered[0].text == garden.DISMISSED_ANSWER
    assert fake.edits[0].text == text + "\n" + garden.RESULT_DECLINED
    assert (await _draft(sessionmaker, ids["missing"])).status == "declined"
    assert vault.echo_changesets == {}
    # The gap is open again with its «набросать».
    garden_edit = fake.edits[-1]
    assert any(data.startswith("lg:s:") for row in _rows(garden_edit.reply_markup) for _, data in row)


async def test_a_check_that_closes_the_gap_drops_its_cards_keyboard(sessionmaker, vault):
    ids, _card_fake = await _card(sessionmaker, vault)
    async with sessionmaker() as session:
        from app.db.models import VaultFile

        session.add(VaultFile(path="Library/Разнообразие.md", role="note", note_class="knowledge"))
        await session.commit()
    fake = await _tap(sessionmaker, f"lg:k:{ids['missing']}:{EPOCH}", GARDEN_MESSAGE, dsettings())
    assert fake.answered[0].text == garden.CHECK_ANSWERS["resolved"]
    assert [m.message_id for m in fake.markup_edits] == [CARD_MESSAGE]
    assert (await _draft(sessionmaker, ids["missing"])).status == "stale"
