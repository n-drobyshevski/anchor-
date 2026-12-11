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
- only a note made after the gap was raised can be its note under a new
  id: an older namesake (or a note holding the name as an alias) is a
  different note, so it neither takes the gap over when the gap's note
  is gone nor makes the moved note's title ambiguous;
- a title two newer notes share is not guessed: the gap stays open,
  checked by title, and «набросать» says why;
- notes that are truly gone: «набросать» refuses with what to do
  next, logging counts only, and «проверить» closes the gap as gone;
- a note the vault pass has not hashed is counted on the refusal;
- new ids are stored only over the ids that were read: a tap's newer
  ones are not overwritten by the garden's older look.

All notes are synthetic.
"""

from __future__ import annotations

import datetime
import logging

import pytest
from sqlalchemy import delete, select, update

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


LATER = NOW + datetime.timedelta(hours=1)


async def rekey(
    sessionmaker, note_id: int, *, path: str, title: str | None = None, aliases=()
) -> int:
    """The note's file moved (or was renamed) after the garden raised its
    gaps: its `vault_file` row and `lens_note` row are gone, and the
    vault pass made new ones -- a new id, the same body, the title its
    new file name gives."""
    async with sessionmaker() as session:
        old = await session.get(LensNote, note_id)
        body, file_id, title = old.body, old.vault_file_id, title or old.title
        await session.execute(delete(VaultFile).where(VaultFile.id == file_id))
        session.expunge_all()
        new = await _lens_note(session, path, title, body, created_at=LATER)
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


def _gone_record(caplog, event: str = "gone"):
    return next(
        r for r in caplog.records if r.name == "app.core.lens_assist" and getattr(r, "event", None) == event
    )


async def add_note(sessionmaker, path: str, title: str, *, created_at=None, aliases=()) -> int:
    async with sessionmaker() as session:
        note = await _lens_note(session, path, title, "Другой синтетический текст.", created_at=created_at)
        note.aliases = list(aliases)
        await session.commit()
        return note.id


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
    match = lens_graph.match_gap_notes([2], ["Ashby"], two_titles)
    assert (match.ids, match.unsure, match.remapped) == ((None,), (0,), 0)
    title_and_alias = {7: ("Ashby", ()), 8: ("Эшби", ("ashby",))}
    assert lens_graph.match_gap_notes([2], ["Ashby"], title_and_alias).unsure == (0,)


RAISED = NOW
BEFORE, AFTER = NOW - datetime.timedelta(days=3), NOW + datetime.timedelta(days=3)


def test_an_older_namesake_is_not_the_gaps_note_so_the_moved_one_is():
    # A/Feedback.md moved to C/ (a new row, after the gap); B/Feedback.md
    # was there all along under its id, so the gap would have stored it.
    notes = {7: ("Feedback", (), AFTER), 8: ("Feedback", (), BEFORE)}
    match = lens_graph.match_gap_notes([2], ["Feedback"], notes, raised_at=RAISED)
    assert (match.ids, match.unsure, match.remapped) == ((7,), (), 1)
    # The same when the older note only holds the name as an alias.
    notes = {7: ("Feedback", (), AFTER), 8: ("Отзывы", ("Feedback",), BEFORE)}
    assert lens_graph.match_gap_notes([2], ["Feedback"], notes, raised_at=RAISED).ids == (7,)


def test_a_deleted_note_is_not_handed_to_an_older_note():
    # A/Index.md deleted: B/Index.md is the only "Index" now, but an older one.
    notes = {8: ("Index", (), BEFORE)}
    match = lens_graph.match_gap_notes([2], ["Index"], notes, raised_at=RAISED)
    assert (match.ids, match.unsure, match.remapped) == ((None,), (), 0)
    # Nor to an unrelated older note holding the name as an alias.
    notes = {9: ("Thermodynamics", ("Entropy",), BEFORE)}
    assert lens_graph.match_gap_notes([2], ["Entropy"], notes, raised_at=RAISED).ids == (None,)
    # A row made exactly when the gap was raised was in its view too.
    assert lens_graph.match_gap_notes([2], ["Index"], {8: ("Index", (), RAISED)}, raised_at=RAISED).ids == (None,)


def test_two_newer_namesakes_are_unsure_and_an_older_one_does_not_count():
    notes = {7: ("Ashby", (), AFTER), 8: ("Ashby", (), AFTER), 9: ("Ashby", (), BEFORE)}
    match = lens_graph.match_gap_notes([2], ["Ashby"], notes, raised_at=RAISED)
    assert (match.ids, match.unsure) == ((None,), (0,))


def test_without_times_a_unique_name_is_still_taken():
    # A gap or a note with no time (hand-built) leaves no note out for its age.
    assert lens_graph.match_gap_notes([2], ["Index"], {8: ("Index", (), BEFORE)}).ids == (8,)
    assert lens_graph.match_gap_notes([2], ["Index"], {8: ("Index", ())}, raised_at=RAISED).ids == (8,)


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
        # Two notes now share one of the titles: not guessed, and not
        # gone -- checked by title, as the recheck always did.
        ({5: "Ashby", 6: "Beer", 7: "Beer"}, lens_graph.FAIL, (5, None)),
    ],
)
def test_recheck_gap_finds_a_links_notes_now(notes, verdict, ids):
    view = _View(tuple(_Note(i, i * 10, title) for i, title in notes.items()))
    analysis = lens_graph.recheck_analysis(view)
    payload = lens_graph.recheck_payload("link", titles=("Ashby", "Beer"))
    got, match = lens_graph.recheck_gap("link", payload, (1, 2), ("Ashby", "Beer"), analysis)
    assert (got, match.ids) == (verdict, ids)


def test_recheck_gap_on_an_unsure_title_goes_by_title():
    payload = lens_graph.recheck_payload("link", titles=("Ashby", "Beer"))
    notes = (_Note(5, 50, "Ashby", born=AFTER), _Note(6, 60, "Beer", born=AFTER), _Note(7, 70, "Beer", born=AFTER))
    analysis = lens_graph.recheck_analysis(_View(notes, edges=((50, 70),)))
    verdict, match = lens_graph.recheck_gap("link", payload, (1, 2), ("Ashby", "Beer"), analysis, raised_at=RAISED)
    # Ashby links one of the two Beers: done, by title.
    assert (verdict, match.ids, match.unsure) == (lens_graph.PASS, (5, None), (1,))
    missing = lens_graph.recheck_payload("missing_note", titles=("Beer",), title="Разнообразие")
    verdict, match = lens_graph.recheck_gap("missing_note", missing, (2,), ("Beer",), analysis, raised_at=RAISED)
    assert (verdict, match.unsure) == (lens_graph.FAIL, (0,))


def test_recheck_gap_on_an_unsure_alias_is_not_gone():
    # Two newer notes both hold the gap's old name, as an alias only.
    notes = (
        _Note(5, 50, "W. Ross Ashby", ("Ashby",), born=AFTER),
        _Note(7, 70, "Эшби", ("Ashby",), born=AFTER),
        _Note(6, 60, "Beer", born=BEFORE),
    )
    analysis = lens_graph.recheck_analysis(_View(notes))
    payload = lens_graph.recheck_payload("link", titles=("Ashby", "Beer"))
    verdict, match = lens_graph.recheck_gap("link", payload, (1, 6), ("Ashby", "Beer"), analysis, raised_at=RAISED)
    assert (verdict, match.unsure) == (lens_graph.FAIL, (0,))
    missing = lens_graph.recheck_payload("missing_note", titles=("Ashby",), title="Разнообразие")
    verdict, _ = lens_graph.recheck_gap("missing_note", missing, (1,), ("Ashby",), analysis, raised_at=RAISED)
    assert verdict == lens_graph.FAIL


def test_recheck_gap_does_not_take_over_an_older_namesake():
    payload = lens_graph.recheck_payload("link", titles=("Index", "Beer"))
    notes = (_Note(5, 50, "Index", born=BEFORE), _Note(6, 60, "Beer", born=BEFORE))
    analysis = lens_graph.recheck_analysis(_View(notes, edges=((50, 60),)))
    # The gap's own Index (id 1) is gone; the other Index already links Beer.
    verdict, match = lens_graph.recheck_gap("link", payload, (1, 6), ("Index", "Beer"), analysis, raised_at=RAISED)
    assert (verdict, match.ids, match.remapped) == (lens_graph.GONE, (None, 6), 0)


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
    def __init__(self, note_id, file_id, title, aliases=(), born=None):
        self.id, self.file_id, self.title, self.aliases = note_id, file_id, title, aliases
        self.kind, self.summary, self.body = "concept", None, ""
        self.updated_at = NOW
        self.created_at = born


class _View:
    def __init__(self, notes, edges=()):
        self.notes, self.edges, self.outside, self.unresolved, self.knowledge_titles = notes, edges, {}, (), {}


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
    await add_note(sessionmaker, "Lens/Понятия/Ashby.md", "Ashby", created_at=LATER)
    assert await ask(sessionmaker, ids["missing"]) == lens_assist.AMBIGUOUS
    assert await ask(sessionmaker, ids["link"], kind=lens_assist.LINK) == lens_assist.AMBIGUOUS
    assert (await gap_row(sessionmaker, ids["missing"])).note_ids == [ids["a"]]
    record = _gone_record(caplog, lens_assist.AMBIGUOUS)
    assert (record.ids_stored, record.ids_found, record.remapped, record.ids_unsure) == (1, 0, 0, 1)
    assert "Ashby" not in _lines(caplog)
    # Not gone: «проверить» keeps it open, by title, and stores nothing.
    assert await check(sessionmaker, ids["missing"]) == "still_open"
    assert await check(sessionmaker, ids["link"]) == "still_open"
    assert (await gap_row(sessionmaker, ids["link"])).note_ids == [ids["a"], ids["b"]]


async def test_a_moved_note_with_an_older_namesake_is_still_found(sessionmaker):
    ids = await seed(sessionmaker)
    # Another "Ashby" was in the lens when the gap was raised (made with
    # the seeded notes, a day before NOW), and one holds it as an alias.
    other = await add_note(sessionmaker, "Lens/Понятия/Ashby.md", "Ashby")
    await add_note(sessionmaker, "Lens/Эшби.md", "Эшби", aliases=("Ashby",))
    new_a = await rekey(sessionmaker, ids["a"], path="Lens/Люди/Ashby.md")
    assert await check(sessionmaker, ids["link"]) == "still_open"
    assert (await gap_row(sessionmaker, ids["link"])).note_ids == [new_a, ids["b"]]
    assert await ask(sessionmaker, ids["missing"]) == lens_assist.OK
    assert (await draft(sessionmaker, ids["missing"])).note_ids == [new_a]
    assert other != new_a


async def test_a_deleted_note_is_not_handed_to_an_older_namesake(sessionmaker):
    ids = await seed(sessionmaker)
    await add_note(sessionmaker, "Lens/Архив/Ashby.md", "Ashby")
    await remove(sessionmaker, ids["a"])
    assert await ask(sessionmaker, ids["link"], kind=lens_assist.LINK) == "gone"
    assert await ask(sessionmaker, ids["missing"]) == "gone"
    assert (await gap_row(sessionmaker, ids["link"])).note_ids == [ids["a"], ids["b"]]
    assert await check(sessionmaker, ids["link"]) == "gone"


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
        assert refusals[lens_assist.AMBIGUOUS] == garden_ui.AMBIGUOUS_REFUSAL
    # A note may be back after the next vault pass: wait first, and
    # «Проверить» only for notes gone for good, since it closes the gap.
    assert "позже" in garden_ui.GONE_REFUSAL
    assert "насовсем, «Проверить» закроет" in garden_ui.GONE_REFUSAL
    for text in (garden_ui.GONE_REFUSAL, garden_ui.AMBIGUOUS_REFUSAL):
        # A callback answer holds 200 characters; `.format(n=...)` is applied.
        assert len(text) <= 200 and "{" not in text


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
    assert prepared.remapped == {ids["missing"]: lens.Remap((ids["a"],), (new_a,))}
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
            resolved_ids=(), reopened_ids=(), new=(), now=NOW,
            remapped={ids["link"]: lens.Remap((ids["a"], ids["b"]), (999, 998))},
        )
        await session.commit()
    assert (await gap_row(sessionmaker, ids["link"])).note_ids == [ids["a"], ids["b"]]


async def test_epoch_and_message_checks_come_first(sessionmaker):
    ids = await seed(sessionmaker)
    await remove(sessionmaker, ids["a"])
    assert await ask(sessionmaker, ids["missing"], epoch="zzzzzz") == "stale"
    assert await ask(sessionmaker, ids["missing"], message_id=MESSAGE + 1) == "stale"
    assert await ask(sessionmaker, ids["missing"], epoch=EPOCH) == "gone"


async def test_the_garden_does_not_overwrite_ids_a_tap_stored_meanwhile(sessionmaker):
    ids = await seed(sessionmaker)
    first = await rekey(sessionmaker, ids["a"], path="Lens/Люди/Ashby.md")
    # The garden reads the lens and finds Ashby under `first` ...
    async with sessionmaker() as session:
        view = await lens.garden_view(session)
        known = await lens.known_gaps(session)
    prepared = lens_garden.prepare(view, known, now=NOW + datetime.timedelta(days=7))
    assert prepared.remapped[ids["missing"]] == lens.Remap((ids["a"],), (first,))
    # ... then, during its model call, a vault pass re-keys it again and
    # a «набросать» tap stores the newer id.
    second = await rekey(sessionmaker, first, path="Lens/Кибернетика/Ashby.md")
    assert await ask(sessionmaker, ids["missing"]) == lens_assist.OK
    async with sessionmaker() as session:
        await lens.record_garden(
            session, idle_run_id=None, iso_week="2026-W41", version_id=None, findings={},
            resolved_ids=(), reopened_ids=(), new=(), now=NOW, remapped=prepared.remapped,
        )
        await session.commit()
    assert (await gap_row(sessionmaker, ids["missing"])).note_ids == [second]


async def test_check_does_not_overwrite_ids_stored_since_it_read_the_gap(sessionmaker):
    ids = await seed(sessionmaker)
    async with sessionmaker() as session:
        stale = lens.Remap((ids["a"], ids["b"]), (ids["a"], 999))
        await session.execute(update(LensGap).where(LensGap.id == ids["link"]).values(note_ids=[ids["a"], 998]))
        assert await lens.remap_gap_notes(session, ids["link"], stale) is False
        await session.commit()
    assert (await gap_row(sessionmaker, ids["link"])).note_ids == [ids["a"], 998]


async def test_a_gap_is_stamped_with_its_runs_clock_and_a_note_with_its_birth(sessionmaker):
    ids = await seed(sessionmaker)
    gap = await gap_row(sessionmaker, ids["link"])
    assert gap.created_at == NOW
    async with sessionmaker() as session:
        assert next(g for g in await lens.known_gaps(session) if g.id == ids["link"]).created_at == NOW
        file = VaultFile(path="Lens/Новая.md", role="note", note_class="knowledge")
        session.add(file)
        await session.flush()
        assert await lens.store(session, file.id, kind="concept", title="Новая", summary=None, body="Текст.", now=LATER)
        await session.commit()
        note = (await session.execute(select(LensNote).where(LensNote.vault_file_id == file.id))).scalar_one()
        assert note.created_at == LATER
        # An edit moves `updated_at`, never the birth.
        assert await lens.store(
            session, file.id, kind="concept", title="Новая", summary=None, body="Другой.", now=LATER + datetime.timedelta(days=1)
        )
        await session.commit()
        await session.refresh(note)
        assert note.created_at == LATER and note.updated_at > LATER
