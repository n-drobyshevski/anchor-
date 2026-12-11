"""A gap's notes after the garden raised it (app/core/lens_graph.py's
`match_gap_notes` / `recheck_gap`, app/vault/lens.py's `create_draft`,
app/core/lens_assist.py's `check_gap`, app/core/idle/lens_garden.py's
`recheck_known`), against the throwaway database.

A `lens_note` id is made anew whenever its note's file is (moved or
renamed, out of the lens and back, missing from one vault pass), while
the gap keeps the ids and titles it was raised with. So:

- a note found under a new id -- by its title, or by an alias holding
  its old name -- is the gap's note: «набросать» and «применить» go
  ahead and the gap's `note_ids` are updated in place; «проверить» and
  the weekly garden do not close the gap as gone, and store the new ids;
- a title two lens notes now share is not guessed;
- notes that are truly gone: «набросать» refuses with what to do
  next, logging counts only, and «проверить» closes the gap as gone;
- a note the vault pass has not hashed is counted on the refusal.

All notes are synthetic.
"""

from __future__ import annotations

import datetime
import logging

import pytest
from sqlalchemy import delete, update

from app.core import lens_assist, lens_graph
from app.core.idle import lens_garden
from app.db.models import LensGap, LensNote, VaultFile
from app.tg import garden as garden_ui
from app.vault import lens
from tests.test_lens_assist import (
    EPOCH,
    MESSAGE,
    NOW,
    _lens_note,
    draft,
    seed,
)
from tests.test_lens_check_draft import ask, check, gap_row

pytestmark = pytest.mark.asyncio


@pytest.fixture
def live_loggers(monkeypatch):
    for name in ("app.vault.lens", "app.core.lens_assist"):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)


async def rekey(
    sessionmaker, note_id: int, *, path: str, title: str | None = None, aliases=()
) -> int:
    """The note's file moved (or was renamed): its `vault_file` row and
    `lens_note` row are gone, and the vault pass made new ones -- a new
    id, the same body, the title its new file name gives."""
    async with sessionmaker() as session:
        old = await session.get(LensNote, note_id)
        body, file_id, title = old.body, old.vault_file_id, title or old.title
        await session.execute(delete(VaultFile).where(VaultFile.id == file_id))
        session.expunge_all()
        new = await _lens_note(session, path, title, body)
        new.aliases = list(aliases)
        await session.commit()
        return new.id


async def remove(sessionmaker, note_id: int) -> None:
    async with sessionmaker() as session:
        await session.execute(delete(LensNote).where(LensNote.id == note_id))
        await session.commit()


def _lines(caplog) -> str:
    return "\n".join(
        f"{r.getMessage()} {sorted((k, str(v)) for k, v in r.__dict__.items())}" for r in caplog.records
    )


def _gone_record(caplog):
    return next(
        r for r in caplog.records if r.name == "app.core.lens_assist" and getattr(r, "event", None) == "gone"
    )


# --- match_gap_notes, recheck_gap: pure ----------------------------------------------------


def test_a_stored_id_still_there_is_kept():
    match = lens_graph.match_gap_notes([1, 2], ["A", "B"], {1: ("A", ()), 2: ("Другое", ())})
    assert match.ids == (1, 2) and (match.found, match.remapped) == (2, 0)


def test_a_moved_note_is_found_by_its_title():
    match = lens_graph.match_gap_notes([1, 2], ["Ashby", "Beer"], {1: ("Ashby", ()), 9: ("beer ", ())})
    assert match.ids == (1, 9) and (match.stored, match.found, match.remapped) == (2, 1, 1)
    assert match.note_ids([1, 2]) == [1, 9] and match.current == (1, 9)


def test_a_renamed_note_is_found_by_an_alias_holding_its_old_name():
    match = lens_graph.match_gap_notes([2], ["Ashby"], {7: ("W. Ross Ashby", ("Ashby",))})
    assert match.ids == (7,) and match.remapped == 1


def test_an_ambiguous_title_is_not_guessed():
    two_titles = {7: ("Ashby", ()), 8: ("Ashby", ())}
    assert lens_graph.match_gap_notes([2], ["Ashby"], two_titles).ids == (None,)
    title_and_alias = {7: ("Ashby", ()), 8: ("Эшби", ("ashby",))}
    assert lens_graph.match_gap_notes([2], ["Ashby"], title_and_alias).ids == (None,)


def test_a_note_the_gap_already_names_is_not_taken_twice():
    match = lens_graph.match_gap_notes([1, 2], ["Ashby", "Эшби"], {1: ("Ashby", ("Эшби",))})
    assert match.ids == (1, None) and match.note_ids([1, 2]) == [1, 2]


def test_ids_and_titles_of_different_lengths_match_by_id_only():
    assert lens_graph.match_gap_notes([1, 2], ["Ashby"], {5: ("Ashby", ())}).ids == (None, None)


@pytest.mark.parametrize(
    ("notes", "verdict", "ids"),
    [
        # Both notes there under new ids: still not linked.
        ({5: "Ashby", 6: "Beer"}, lens_graph.FAIL, (5, 6)),
        # One of them truly gone.
        ({5: "Ashby"}, lens_graph.GONE, (5, None)),
        # Two notes now share one of the titles: not guessed.
        ({5: "Ashby", 6: "Beer", 7: "Beer"}, lens_graph.GONE, (5, None)),
    ],
)
def test_recheck_gap_finds_a_links_notes_now(notes, verdict, ids):
    view = _View(tuple(_Note(i, i * 10, title) for i, title in notes.items()))
    analysis = lens_graph.recheck_analysis(view)
    payload = lens_graph.recheck_payload("link", titles=("Ashby", "Beer"))
    got, match = lens_graph.recheck_gap("link", payload, (1, 2), ("Ashby", "Beer"), analysis)
    assert (got, match.ids) == (verdict, ids)


def test_recheck_gap_on_a_missing_note():
    payload = lens_graph.recheck_payload("missing_note", titles=("Ashby",), title="Разнообразие")
    renamed = _View((_Note(5, 50, "W. Ross Ashby", ("Ashby",)),))
    verdict, match = lens_graph.recheck_gap(
        "missing_note", payload, (1,), ("Ashby",), lens_graph.recheck_analysis(renamed)
    )
    assert (verdict, match.ids) == (lens_graph.FAIL, (5,))
    # By title alone (the old recheck) the renamed note is gone.
    assert lens_graph.recheck("missing_note", payload, lens_graph.recheck_analysis(renamed)) == lens_graph.GONE
    gone = _View((_Note(5, 50, "Другое"),))
    assert lens_graph.recheck_gap(
        "missing_note", payload, (1,), ("Ashby",), lens_graph.recheck_analysis(gone)
    )[0] == lens_graph.GONE
    exists = _View((_Note(5, 50, "Другое", ("Разнообразие",)),))
    assert lens_graph.recheck_gap(
        "missing_note", payload, (1,), ("Ashby",), lens_graph.recheck_analysis(exists)
    )[0] == lens_graph.PASS


class _Note:
    def __init__(self, note_id, file_id, title, aliases=()):
        self.id, self.file_id, self.title, self.aliases = note_id, file_id, title, aliases
        self.kind, self.summary, self.body = "concept", None, ""
        self.updated_at = NOW


class _View:
    def __init__(self, notes):
        self.notes, self.edges, self.outside, self.unresolved, self.knowledge_titles = notes, (), {}, (), {}


# --- «набросать» / «применить» --------------------------------------------------------------


async def test_a_moved_note_still_drafts_and_the_gap_keeps_its_new_id(sessionmaker):
    ids = await seed(sessionmaker)
    new_a = await rekey(sessionmaker, ids["a"], path="Lens/Кибернетика/Ashby.md")
    assert await ask(sessionmaker, ids["missing"]) == lens_assist.OK
    row = await draft(sessionmaker, ids["missing"])
    assert row.note_ids == [new_a]
    gap = await gap_row(sessionmaker, ids["missing"])
    # The ids move on; the titles stay as the gap was raised.
    assert gap.note_ids == [new_a] and gap.titles == ["Ashby"]


async def test_a_link_whose_notes_were_renamed_with_their_old_names_as_aliases(sessionmaker):
    ids = await seed(sessionmaker)
    new_a = await rekey(sessionmaker, ids["a"], path="Lens/W. Ross Ashby.md", title="W. Ross Ashby", aliases=("Ashby",))
    new_b = await rekey(sessionmaker, ids["b"], path="Lens/Stafford Beer.md", title="Stafford Beer", aliases=("Beer",))
    assert await ask(sessionmaker, ids["link"], kind=lens_assist.LINK) == lens_assist.OK
    assert (await draft(sessionmaker, ids["link"])).note_ids == [new_a, new_b]
    assert (await gap_row(sessionmaker, ids["link"])).note_ids == [new_a, new_b]


async def test_an_ambiguous_title_is_not_remapped(sessionmaker, caplog, live_loggers):
    caplog.set_level(logging.INFO)
    ids = await seed(sessionmaker)
    await rekey(sessionmaker, ids["a"], path="Lens/Люди/Ashby.md")
    async with sessionmaker() as session:
        await _lens_note(session, "Lens/Понятия/Ashby.md", "Ashby", "Другой текст.")
        await session.commit()
    assert await ask(sessionmaker, ids["missing"]) == "gone"
    assert (await gap_row(sessionmaker, ids["missing"])).note_ids == [ids["a"]]
    record = _gone_record(caplog)
    assert (record.ids_stored, record.ids_found, record.ids_without_sha, record.remapped) == (1, 0, 0, 0)


async def test_notes_truly_gone_refuse_with_what_to_do_and_check_closes_the_gap(
    sessionmaker, caplog, live_loggers
):
    caplog.set_level(logging.INFO)
    ids = await seed(sessionmaker)
    await remove(sessionmaker, ids["a"])
    assert await ask(sessionmaker, ids["missing"]) == "gone"
    assert await ask(sessionmaker, ids["link"], kind=lens_assist.LINK) == "gone"
    assert await draft(sessionmaker, ids["missing"]) is None
    record = _gone_record(caplog)
    assert (record.ids_stored, record.ids_found, record.ids_without_sha, record.remapped) == (1, 0, 0, 0)
    text = _lines(caplog)
    for secret in ("Ashby", "Beer", "Разнообразие", "Lens/"):
        assert secret not in text
    # «Проверить» closes it as gone, through the recheck's GONE path.
    assert await check(sessionmaker, ids["missing"]) == "gone"
    row = await gap_row(sessionmaker, ids["missing"])
    assert row.status == "resolved" and row.resolved_at == NOW
    assert await check(sessionmaker, ids["link"]) == "gone"


async def test_a_note_without_a_hash_is_counted(sessionmaker, caplog, live_loggers):
    caplog.set_level(logging.INFO)
    ids = await seed(sessionmaker)
    async with sessionmaker() as session:
        await session.execute(update(VaultFile).values(disk_sha256=None))
        await session.commit()
    assert await ask(sessionmaker, ids["link"], kind=lens_assist.LINK) == "gone"
    record = _gone_record(caplog)
    assert (record.ids_stored, record.ids_found, record.ids_without_sha, record.remapped) == (2, 2, 2, 0)


def test_the_gone_answer_says_what_to_do_in_telegram_and_the_mini_app():
    for refusals in (garden_ui.APPLY_REFUSALS, garden_ui.DRAFT_REFUSALS):
        assert refusals["gone"] == garden_ui.GONE_REFUSAL
    assert "«Проверить»" in garden_ui.GONE_REFUSAL
    # A callback answer holds 200 characters.
    assert len(garden_ui.GONE_REFUSAL) <= 200


# --- «проверить» ---------------------------------------------------------------------------


async def test_check_finds_a_moved_note_and_stores_its_new_id(sessionmaker):
    ids = await seed(sessionmaker)
    new_a = await rekey(sessionmaker, ids["a"], path="Archive/Ashby.md")
    assert await check(sessionmaker, ids["missing"]) == "still_open"
    assert await check(sessionmaker, ids["link"]) == "still_open"
    assert (await gap_row(sessionmaker, ids["missing"])).note_ids == [new_a]
    assert (await gap_row(sessionmaker, ids["link"])).note_ids == [new_a, ids["b"]]


async def test_check_keeps_a_renamed_note_open(sessionmaker):
    ids = await seed(sessionmaker)
    new_a = await rekey(sessionmaker, ids["a"], path="Lens/W. Ross Ashby.md", title="W. Ross Ashby", aliases=("Ashby",))
    assert await check(sessionmaker, ids["missing"]) == "still_open"
    row = await gap_row(sessionmaker, ids["missing"])
    assert row.status == "open" and row.note_ids == [new_a]


# --- the weekly garden ------------------------------------------------------------------------


async def test_the_garden_recheck_remaps_a_renamed_note_and_resolves_a_gone_one(sessionmaker):
    ids = await seed(sessionmaker)
    new_a = await rekey(sessionmaker, ids["a"], path="Lens/W. Ross Ashby.md", title="W. Ross Ashby", aliases=("Ashby",))
    await remove(sessionmaker, ids["b"])
    async with sessionmaker() as session:
        view = await lens.garden_view(session)
        known = await lens.known_gaps(session)
    prepared = lens_garden.prepare(view, known, now=NOW + datetime.timedelta(days=7))
    # The link lost Beer for good: GONE. The missing note's source was renamed: still open.
    assert prepared.resolved_ids == (ids["link"],)
    assert prepared.remapped == {ids["missing"]: (new_a,)}
    async with sessionmaker() as session:
        await lens.record_garden(
            session, idle_run_id=None, iso_week="2026-W41", version_id=None, findings={},
            resolved_ids=prepared.resolved_ids, reopened_ids=prepared.reopened_ids, new=(),
            now=NOW, remapped=prepared.remapped,
        )
        await session.commit()
    missing = await gap_row(sessionmaker, ids["missing"])
    assert missing.status == "open" and missing.note_ids == [new_a]
    assert (await gap_row(sessionmaker, ids["link"])).status == "resolved"
    # And «набросать» on it now finds the note by its stored id.
    assert await ask(sessionmaker, ids["missing"]) == lens_assist.OK


async def test_record_garden_leaves_a_resolved_gap_alone(sessionmaker):
    ids = await seed(sessionmaker)
    async with sessionmaker() as session:
        await session.execute(
            update(LensGap).where(LensGap.id == ids["link"]).values(status="resolved", resolved_at=NOW)
        )
        await lens.record_garden(
            session, idle_run_id=None, iso_week="2026-W41", version_id=None, findings={},
            resolved_ids=(), reopened_ids=(), new=(), now=NOW, remapped={ids["link"]: (999, 998)},
        )
        await session.commit()
    assert (await gap_row(sessionmaker, ids["link"])).note_ids == [ids["a"], ids["b"]]


async def test_epoch_and_message_checks_come_first(sessionmaker):
    ids = await seed(sessionmaker)
    await remove(sessionmaker, ids["a"])
    assert await ask(sessionmaker, ids["missing"], epoch="zzzzzz") == "stale"
    assert await ask(sessionmaker, ids["missing"], message_id=MESSAGE + 1) == "stale"
    assert await ask(sessionmaker, ids["missing"], epoch=EPOCH) == "gone"
