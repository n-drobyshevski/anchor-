"""L6a, «Да, записать»: app/core/echo_write.py's `write_gap_link` and
`decline_gap_draft`, and `/lens undo` of a link line, against the throwaway
database and tests/vault_fake.py.

- the row is committed before the write, confirmed after; the draft is
  `written` with its text cleared, the gap `done`;
- a lost answer keeps the row and the claim, and the next tap replays
  the same changeset (vaultd answers `replayed`, nothing twice);
- a note changed since Echo read it (412): CHANGED_SINCE, nothing
  written, the draft stale; a refusal: REFUSED; both notes already
  linked: EXISTS, the gap done, no row;
- a double confirm writes once (the claim);
- «Нет» after a lost answer settles first: the line was written, so it
  is `adopted_before`, and `/lens undo` can take it back;
- `orphan_rows` by purpose;
- `/lens undo`: the link line out of both notes, PARTIAL when one was
  edited since, CHANGED when both were, and the replies that say so.

All notes are synthetic.
"""

from __future__ import annotations

import datetime

import pytest
from sqlalchemy import func, select, update

from app.core import echo_write
from app.db.models import EchoChangeset, LensGap, LensGapDraft
from app.tg import lens as lens_ui
from app.vault import errors
from app.vault.errors import VaultError
from tests.test_lens_assist import CLOCK, EPOCH, LINE, MESSAGE, NOW, draft, ready, settings
from tests.vault_fake import FakeVault

pytestmark = pytest.mark.asyncio


async def write(sessionmaker, vault, gap_id, **kw) -> str:
    async with sessionmaker() as session:
        return await echo_write.write_gap_link(
            session, vault, CLOCK, settings=kw.get("s") or settings(), gap_id=gap_id, epoch=EPOCH,
            message_id=kw.get("message_id"),
        )


async def decline(sessionmaker, vault, gap_id) -> str:
    async with sessionmaker() as session:
        return await echo_write.decline_gap_draft(session, vault, CLOCK, gap_id=gap_id, epoch=EPOCH)


async def rows(sessionmaker) -> list[EchoChangeset]:
    async with sessionmaker() as session:
        return list((await session.execute(select(EchoChangeset).order_by(EchoChangeset.id))).scalars())


async def gap_status(sessionmaker, gap_id) -> str:
    async with sessionmaker() as session:
        return (await session.get(LensGap, gap_id)).status


async def test_a_confirm_writes_both_notes_once(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.OK
    a, b = ids["paths"]
    assert vault.notes[a][1].endswith(f"\n\n[[Beer]] — {LINE}\n")
    assert vault.notes[b][1].endswith(f"\n\n[[Ashby]] — {LINE}\n")
    assert "## Связи" not in vault.notes[a][1] + vault.notes[b][1]
    (notes, reason, ref), = vault.link_posts
    assert reason == LINE and ref.startswith("echo_")
    assert [path for path, _ in notes] == list(ids["paths"])
    (row,) = await rows(sessionmaker)
    assert row.purpose == "link" and row.vault_ref == ref and row.confirmed_at == NOW
    assert row.lens_gap_draft_id == ids["draft"]
    after = await draft(sessionmaker, ids["link"])
    assert after.status == "written" and after.text is None
    assert await gap_status(sessionmaker, ids["link"]) == "done"
    # A second tap finds nothing to write.
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.STALE
    assert len(vault.link_posts) == 1


async def test_the_card_is_the_drafts_own(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    async with sessionmaker() as session:
        from app.vault import lens

        await lens.mark_draft_sent(session, ids["draft"], 9001, NOW)
        await session.commit()
    assert await write(sessionmaker, vault, ids["link"], message_id=MESSAGE) == echo_write.STALE
    assert await write(sessionmaker, vault, ids["link"], message_id=9001) == echo_write.OK


async def test_a_lost_answer_is_replayed_with_the_same_changeset(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    vault.link_crash_after = VaultError(errors.UNAVAILABLE)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.UNAVAILABLE
    (row,) = await rows(sessionmaker)
    assert row.confirmed_at is None
    held = await draft(sessionmaker, ids["link"])
    assert held.status == "writing" and held.text == LINE  # kept for the replay
    written = dict(vault.notes)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.OK
    assert [ref for _, _, ref in vault.link_posts] == [row.vault_ref, row.vault_ref]
    assert vault.notes == written  # replayed, not written twice
    (row,) = await rows(sessionmaker)
    assert row.confirmed_at is not None


async def test_an_unanswering_vault_keeps_everything(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    vault.link_error = VaultError(errors.UNAVAILABLE)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.UNAVAILABLE
    assert len(await rows(sessionmaker)) == 1
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.OK


async def test_a_note_changed_since_it_was_read(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    vault.notes[ids["paths"][1]] = ("lens", "Бир, правка с телефона.\n")
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.CHANGED_SINCE
    assert await rows(sessionmaker) == []
    row = await draft(sessionmaker, ids["link"])
    assert row.status == "stale" and row.text is None
    assert await gap_status(sessionmaker, ids["link"]) == "open"
    assert "[[Beer]]" not in vault.notes[ids["paths"][0]][1]


async def test_a_refusal_writes_nothing(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    vault.link_error = VaultError(errors.REFUSED)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.REFUSED
    assert await rows(sessionmaker) == []
    assert (await draft(sessionmaker, ids["link"])).status == "failed"
    assert await gap_status(sessionmaker, ids["link"]) == "open"


async def test_vaultd_with_the_route_off_is_a_refusal(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    vault.lens_links = False
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.REFUSED


async def test_both_notes_already_linked(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    a, b = ids["paths"]
    vault.notes[a] = ("lens", vault.notes[a][1] + "См. [[Beer]].\n")
    vault.notes[b] = ("lens", vault.notes[b][1] + "См. [[Ashby]].\n")
    # The version Echo read is the one vaultd holds.
    from app.db.models import VaultFile
    from tests.vault_fake import sha

    async with sessionmaker() as session:
        for path in (a, b):
            await session.execute(update(VaultFile).where(VaultFile.path == path).values(
                disk_sha256=sha(vault.notes[path][1])))
        await session.execute(update(LensGapDraft).values(
            note_shas=[sha(vault.notes[a][1]), sha(vault.notes[b][1])]))
        await session.commit()
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.EXISTS
    assert await rows(sessionmaker) == []
    assert (await draft(sessionmaker, ids["link"])).status == "written"
    assert await gap_status(sessionmaker, ids["link"]) == "done"


async def test_a_double_confirm_writes_once(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    async with sessionmaker() as first, sessionmaker() as second:
        from app.vault import lens

        assert await lens.claim_draft(first, ids["draft"]) is True
        await first.commit()
        assert await lens.claim_draft(second, ids["draft"]) is False
    # The claim is taken and no row carries it: the tap is stale.
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.STALE
    assert vault.link_posts == []


async def test_no_after_a_lost_answer_settles_first(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    vault.link_crash_after = VaultError(errors.UNAVAILABLE)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.UNAVAILABLE
    assert await decline(sessionmaker, vault, ids["link"]) == echo_write.ADOPTED_BEFORE
    (row,) = await rows(sessionmaker)
    assert row.confirmed_at is not None
    assert (await draft(sessionmaker, ids["link"])).status == "written"
    assert await gap_status(sessionmaker, ids["link"]) == "done"


async def test_no_after_a_lost_refusal_declines(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    vault.link_error = VaultError(errors.UNAVAILABLE)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.UNAVAILABLE
    vault.down = True
    assert await decline(sessionmaker, vault, ids["link"]) == echo_write.UNAVAILABLE
    vault.down = False
    assert await decline(sessionmaker, vault, ids["link"]) == echo_write.DECLINED
    assert await rows(sessionmaker) == []
    assert (await draft(sessionmaker, ids["link"])).status == "declined"
    assert await gap_status(sessionmaker, ids["link"]) == "open"


async def test_no_declines_a_ready_line(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    assert await decline(sessionmaker, vault, ids["link"]) == echo_write.DECLINED
    row = await draft(sessionmaker, ids["link"])
    assert row.status == "declined" and row.text is None
    assert await decline(sessionmaker, vault, ids["link"]) == echo_write.STALE


async def test_orphan_rows_by_purpose(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    vault.link_error = VaultError(errors.UNAVAILABLE)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.UNAVAILABLE
    async with sessionmaker() as session:
        # Its draft is being written and its gap is open: not an orphan.
        assert await echo_write.orphan_rows(session, NOW) == []
        # The gap was marked done meanwhile; the row is old enough.
        await session.execute(update(LensGap).where(LensGap.id == ids["link"]).values(status="dismissed"))
        await session.commit()
    async with sessionmaker() as session:
        assert await echo_write.orphan_rows(session, NOW) == []
        later = NOW + echo_write.LINK_ORPHAN_AGE
        (orphan,) = await echo_write.orphan_rows(session, later)
        # vaultd never wrote it: the row goes and the draft is stale.
        assert await echo_write.settle_open(session, vault, CLOCK, orphan) == echo_write.NOTHING
    assert await rows(sessionmaker) == []
    assert (await draft(sessionmaker, ids["link"])).status == "stale"


async def _undo(sessionmaker, vault):
    async with sessionmaker() as session:
        return await echo_write.undo_last(session, vault, CLOCK)


async def test_undo_takes_the_line_out_of_both_notes(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    before = {path: vault.notes[path][1] for path in ids["paths"]}
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.OK
    assert await _undo(sessionmaker, vault) == (echo_write.UNDONE, "link")
    assert {path: vault.notes[path][1] for path in ids["paths"]} == before
    assert lens_ui.undo_reply(echo_write.UNDONE, "link") == "Отменено: строка связи убрана из обеих заметок."
    assert await _undo(sessionmaker, vault) == (echo_write.NOTHING, None)


async def test_undo_after_one_note_was_edited_is_partial(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.OK
    a, b = ids["paths"]
    vault.notes[b] = ("lens", vault.notes[b][1] + "Правка.\n")
    assert await _undo(sessionmaker, vault) == (echo_write.PARTIAL, "link")
    assert "[[Beer]]" not in vault.notes[a][1]
    assert "[[Ashby]]" in vault.notes[b][1]
    assert "частично" in lens_ui.undo_reply(echo_write.PARTIAL, "link")


async def test_undo_after_both_were_edited(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.OK
    for path in ids["paths"]:
        vault.notes[path] = ("lens", vault.notes[path][1] + "Правка.\n")
    assert await _undo(sessionmaker, vault) == (echo_write.CHANGED, "link")
    assert lens_ui.undo_reply(echo_write.CHANGED, "link") == "Обе заметки меняли после записи — убери строку сам."
    # An inbox note's replies are as before.
    assert lens_ui.undo_reply(echo_write.UNDONE, "research") == lens_ui.UNDO_REPLIES[echo_write.UNDONE]
    assert lens_ui.undo_reply(echo_write.NOTHING, None) == lens_ui.UNDO_REPLIES[echo_write.NOTHING]


async def test_the_ledger_rows_carry_no_text(sessionmaker):
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.OK
    async with sessionmaker() as session:
        count = (await session.execute(select(func.count()).select_from(EchoChangeset))).scalar_one()
    assert count == 1
    (row,) = await rows(sessionmaker)
    assert LINE not in repr(vars(row))
    assert datetime.timedelta(0) <= row.confirmed_at - row.created_at


async def test_a_full_bridges_section_writes_nothing_and_keeps_the_gap_open(sessionmaker):
    """vault-org V2: vaultd's rule refusal `bridges_full` -- no row, the
    draft failed, the gap still open for another «применить»."""
    vault = FakeVault()
    ids = await ready(sessionmaker, vault)
    before = {path: vault.notes[path][1] for path in ids["paths"]}
    vault.link_bridges_full = True
    assert await write(sessionmaker, vault, ids["link"]) == echo_write.BRIDGES_FULL
    assert await rows(sessionmaker) == []
    assert (await draft(sessionmaker, ids["link"])).status == "failed"
    assert await gap_status(sessionmaker, ids["link"]) == "open"
    assert {path: vault.notes[path][1] for path in ids["paths"]} == before
    assert vault.link_changesets == {}
