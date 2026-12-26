"""`POST /v1/knowledge/rename`: moves and backlinks (write-plan section 4, "Rename and backlinks")."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.conftest import AUTH, write

SETTINGS = (
    "---\nanchor: settings\n"
    "knowledge_folders: [Library]\npersonal_folders: [Life]\nnever_folders: [Life/Diary]\n---\n"
)


def sha(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def note(mark: str | None, body: str = "Body.\n") -> str:
    if mark is None:
        return body
    return f"---\nanchor: {mark}\n---\n{body}"


@pytest.fixture(autouse=True)
def _base_settings(vault: Path):
    write(vault, "Anchor/settings.md", SETTINGS)
    (vault / "Library").mkdir(exist_ok=True)
    (vault / "Life").mkdir(exist_ok=True)
    (vault / "Life" / "Diary").mkdir(exist_ok=True)
    (vault / "Elsewhere").mkdir(exist_ok=True)


async def _rename(client, path: str, new_path: str, if_sha256: str, changeset: str = "cs"):
    return await client.post(
        "/v1/knowledge/rename",
        json={"path": path, "new_path": new_path, "if_sha256": if_sha256, "changeset": changeset},
        headers=AUTH,
    )


async def test_moves_and_rewrites_every_backlink_form(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    linker = "See [[Old]], [[Old|label]], [[Old#heading]] and ![[Old]], also [[Library/Old]].\n"
    write(vault, "Library/Linker.md", note("knowledge", linker))
    old_sha = sha(note("knowledge"))

    resp = await _rename(client, "Library/Old.md", "Library/New.md", old_sha)
    assert resp.status == 200
    body = await resp.json()
    assert body["relinked"] == 1

    assert not (vault / "Library" / "Old.md").exists()
    new_body = (vault / "Library" / "New.md").read_text()
    assert new_body.endswith(note("knowledge"))
    linker_body = (vault / "Library" / "Linker.md").read_text()
    assert "[[New]]" in linker_body
    assert "[[New|label]]" in linker_body
    assert "[[New#heading]]" in linker_body
    assert "![[New]]" in linker_body
    assert "[[Old" not in linker_body
    assert "anchor_edited_by: claude" in linker_body


async def test_rewrites_links_inside_the_four_typed_properties(client, vault: Path):
    """anchor-vault-org-plan.md section 3.1: rename scans the whole file,
    frontmatter included, so typed relations follow the note too."""
    write(vault, "Library/Old.md", note("knowledge"))
    linker = (
        "---\nanchor: knowledge\n"
        'author: "[[Old]]"\n'
        'extends: "[[Old|label]]"\n'
        'opposes: ["[[Other]]", "[[Old#heading]]"]\n'
        "answers:\n  - \"[[Library/Old]]\"\n"
        "---\nBody [[Old]].\n"
    )
    write(vault, "Library/Linker.md", linker)

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 200
    assert (await resp.json())["relinked"] == 1

    text = (vault / "Library" / "Linker.md").read_text()
    assert 'author: "[[New]]"' in text
    assert 'extends: "[[New|label]]"' in text
    assert 'opposes: ["[[Other]]", "[[New#heading]]"]' in text
    assert '  - "[[New]]"' in text
    assert "Body [[New]]." in text
    assert "[[Old" not in text and "Library/Old" not in text


async def test_refused_when_a_personal_note_links_and_it_stays_untouched(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Life/Дневник.md", note("personal", "See [[Old]].\n"))
    before = (vault / "Life" / "Дневник.md").read_bytes()

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert await resp.read() == b""
    assert (vault / "Library" / "Old.md").exists()
    assert not (vault / "Library" / "New.md").exists()
    assert (vault / "Life" / "Дневник.md").read_bytes() == before


async def test_refused_when_a_never_note_links(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Life/Diary/day.md", note("knowledge", "See [[Old]].\n"))  # folder rule -> never
    before = (vault / "Life" / "Diary" / "day.md").read_bytes()

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Library" / "Old.md").exists()
    assert (vault / "Life" / "Diary" / "day.md").read_bytes() == before


async def test_refused_when_an_unclassified_note_links(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Elsewhere/x.md", note(None, "See [[Old]].\n"))
    before = (vault / "Elsewhere" / "x.md").read_bytes()

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Elsewhere" / "x.md").read_bytes() == before


async def test_refused_on_an_ambiguous_basename(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Elsewhere/Old.md", note(None))  # a second file with the same basename, anywhere

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Library" / "Old.md").exists()


def test_plan_rename_itself_refuses_a_taken_destination(vault: Path):
    """`plan_rename` is a pure validator (it touches no disk beyond
    reading) and must refuse a taken destination on its own -- not by
    relying on `perform_rename`'s create-only write to fail later,
    which is what an HTTP-level test alone would actually be proving."""
    from vaultd import knowledge

    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Library/New.md", note("knowledge"))
    with pytest.raises(knowledge.Refused):
        knowledge.plan_rename(vault, "Library/Old.md", "Library/New.md", sha(note("knowledge")))


async def test_refused_when_the_destination_is_taken(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Library/New.md", note("knowledge"))
    before = (vault / "Library" / "New.md").read_bytes()

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Library" / "New.md").read_bytes() == before
    assert (vault / "Library" / "Old.md").exists()


async def test_refused_when_the_destination_folder_is_not_knowledge(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    # Elsewhere carries no folder rule at all, unlike Life (personal):
    # this isolates the "destination folder's OWN rule" check from the
    # separate "destination content's class" check, which a personal
    # folder would also trip on its own.
    resp = await _rename(client, "Library/Old.md", "Elsewhere/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Library" / "Old.md").exists()
    assert not (vault / "Elsewhere" / "New.md").exists()


async def test_refused_when_the_destination_folder_is_personal(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    resp = await _rename(client, "Library/Old.md", "Life/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Library" / "Old.md").exists()
    assert not (vault / "Life" / "New.md").exists()


async def test_destination_folder_is_created_when_it_is_under_a_knowledge_root(client, vault: Path):
    """Rev. 3: a rename's destination folder is auto-created the same
    way a create's is (test_knowledge_folders.py covers the eligibility
    rules in full) -- `Library` is a knowledge root, so `Library/Sub`
    is built on the way."""
    write(vault, "Library/Old.md", note("knowledge"))

    resp = await _rename(client, "Library/Old.md", "Library/Sub/New.md", sha(note("knowledge")))
    assert resp.status == 200
    body = await resp.json()
    assert body["folders_created"] == 1
    assert not (vault / "Library" / "Old.md").exists()
    assert (vault / "Library" / "Sub" / "New.md").exists()


async def test_refused_when_the_destination_folder_does_not_exist_and_has_no_knowledge_ancestor(
    client, vault: Path
):
    write(vault, "Library/Old.md", note("knowledge"))

    resp = await _rename(client, "Library/Old.md", "Elsewhere/Sub/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Library" / "Old.md").exists()
    assert not (vault / "Elsewhere" / "Sub").exists()


async def test_refused_when_touching_more_files_than_the_move_cap(client, vault: Path):
    """Rev. 3: a rename's own budget is MOVE_FILES_PER_CHANGESET (20),
    not the content-write FILES_PER_CHANGESET (20) -- 20 backlinks plus
    the moved file itself is 21, one past the cap."""
    from vaultd.config import MOVE_FILES_PER_CHANGESET

    write(vault, "Library/Old.md", note("knowledge"))
    n = MOVE_FILES_PER_CHANGESET
    for i in range(n):
        write(vault, f"Library/Linker{i}.md", note("knowledge", "See [[Old]].\n"))
    before = [(vault / "Library" / f"Linker{i}.md").read_bytes() for i in range(n)]

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Library" / "Old.md").exists()
    after = [(vault / "Library" / f"Linker{i}.md").read_bytes() for i in range(n)]
    assert before == after


async def test_a_rename_touching_ten_files_passes(client, vault: Path):
    """Well under both the old content cap (5) and the new move cap
    (20) -- proves the move budget, not the content-write one, is what
    now governs a rename."""
    write(vault, "Library/Old.md", note("knowledge"))
    for i in range(9):
        write(vault, f"Library/Linker{i}.md", note("knowledge", "See [[Old]].\n"))

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 200
    body = await resp.json()
    assert body["files_moved"] == 10
    assert body["relinked"] == 9


async def test_source_class_must_be_knowledge(client, vault: Path):
    write(vault, "Life/x.md", note("personal"))
    resp = await _rename(client, "Life/x.md", "Library/New.md", sha(note("personal")))
    assert resp.status == 403


async def test_cas_mismatch_on_the_source_is_412(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    resp = await _rename(client, "Library/Old.md", "Library/New.md", "0" * 64)
    assert resp.status == 412
    assert (vault / "Library" / "Old.md").exists()


async def test_missing_source_is_404(client, vault: Path):
    resp = await _rename(client, "Library/Missing.md", "Library/New.md", "0" * 64)
    assert resp.status == 404


async def test_refused_when_an_anchor_fact_file_links(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Anchor/Memory/0001-abcdef.md", "See [[Old]].\n")
    before = (vault / "Anchor" / "Memory" / "0001-abcdef.md").read_bytes()

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert await resp.read() == b""
    assert (vault / "Library" / "Old.md").exists()
    assert not (vault / "Library" / "New.md").exists()
    assert (vault / "Anchor" / "Memory" / "0001-abcdef.md").read_bytes() == before


async def test_ambiguous_basename_counts_an_anchor_file(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Anchor/Memory/Old.md", "a fact file that happens to share the basename\n")
    before = (vault / "Anchor" / "Memory" / "Old.md").read_bytes()

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Library" / "Old.md").exists()
    assert (vault / "Anchor" / "Memory" / "Old.md").read_bytes() == before


async def test_rename_rolls_back_on_a_mid_rename_backlink_race(client, vault: Path, monkeypatch):
    """`ob` lands a sync on a backlink file between planning and writing it."""
    from vaultd.store import Store

    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Library/Linker.md", note("knowledge", "See [[Old]].\n"))
    old_before = (vault / "Library" / "Old.md").read_bytes()

    real_put_unchecked = Store.put_unchecked

    def racing_put_unchecked(self, rel, data, if_sha256):
        if rel == "Library/Linker.md":
            write(vault, "Library/Linker.md", "edited on the phone\n")
        return real_put_unchecked(self, rel, data, if_sha256)

    monkeypatch.setattr(Store, "put_unchecked", racing_put_unchecked)
    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    monkeypatch.undo()

    assert resp.status == 412
    assert not (vault / "Library" / "New.md").exists()
    assert (vault / "Library" / "Old.md").read_bytes() == old_before
    # The concurrent edit itself is exactly what CAS is supposed to
    # preserve -- rollback restores vaultd's own pre-images, never the
    # phone's edit that raced it.
    assert (vault / "Library" / "Linker.md").read_bytes() == b"edited on the phone\n"


async def test_mid_rename_failure_still_records_the_changeset(client, vault: Path, monkeypatch):
    """The delete of the old path fails after the new one was created.

    Both paths are left in place -- a duplicate -- but the create is
    still recorded, so undoing that changeset removes the duplicate.
    """
    from vaultd.store import Missing, Store

    write(vault, "Library/Old.md", note("knowledge"))

    def failing_delete(self, rel, if_sha256):
        raise Missing

    monkeypatch.setattr(Store, "delete_unchecked", failing_delete)
    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")), changeset="mrf")
    monkeypatch.undo()

    assert resp.status == 500
    assert (vault / "Library" / "Old.md").exists()
    assert (vault / "Library" / "New.md").exists()

    changes = await (await client.get("/v1/changes", headers=AUTH)).json()
    entry = next(c for c in changes["changes"] if c["id"] == "mrf")
    assert entry["files"] == [{"path": "Library/New.md", "sha256": sha(note("knowledge"))}]

    undo = await client.post("/v1/undo", params={"changeset": "mrf"}, headers=AUTH)
    assert (await undo.json()) == {"restored": 1, "refused": 0}
    assert not (vault / "Library" / "New.md").exists()
    assert (vault / "Library" / "Old.md").exists()


async def test_rename_undo_restores_the_file_and_all_backlinks_byte_for_byte(client, vault: Path):
    original = note("knowledge")
    linker_before = note("knowledge", "See [[Old]] and [[Old|l]].\n")
    write(vault, "Library/Old.md", original)
    write(vault, "Library/Linker.md", linker_before)

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(original), changeset="rn")
    assert resp.status == 200

    undo = await client.post("/v1/undo", params={"changeset": "rn"}, headers=AUTH)
    assert undo.status == 200
    assert (await undo.json()) == {"restored": 3, "refused": 0}

    assert not (vault / "Library" / "New.md").exists()
    assert (vault / "Library" / "Old.md").read_bytes() == original.encode()
    assert (vault / "Library" / "Linker.md").read_bytes() == linker_before.encode()


# -- Markdown links, and the Canvas and Base files a rename cannot follow ----


@pytest.mark.parametrize(
    "before, after",
    [
        ("[a](Old.md)", "[a](New%20name.md)"),
        ("[a](old.md)", "[a](New%20name.md)"),
        ("![a](Old.md)", "![a](New%20name.md)"),
        ("[a](Old.md#Heading%20one)", "[a](New%20name.md#Heading%20one)"),
        ('[a](Old.md "title")', '[a](New%20name.md "title")'),
        ("[a](<Old.md>)", "[a](<New name.md>)"),
        ("[a](Library/Old.md)", "[a](Library/Sub/New%20name.md)"),
        ("[a](../Library/Old.md)", "[a](Library/Sub/New%20name.md)"),
        ("[a](Library%2FOld.md)", "[a](Library/Sub/New%20name.md)"),
        ("[[Old]] [a](Old.md)", "[[New name]] [a](New%20name.md)"),
    ],
)
async def test_rewrites_markdown_links(client, vault: Path, before: str, after: str):
    write(vault, "Library/Old.md", note("knowledge"))
    (vault / "Library" / "Sub").mkdir()
    write(vault, "Library/Linker.md", note("knowledge", f"See {before}.\n"))

    resp = await _rename(client, "Library/Old.md", "Library/Sub/New name.md", sha(note("knowledge")))
    assert resp.status == 200
    assert (await resp.json())["relinked"] == 1
    assert f"See {after}.\n" in (vault / "Library" / "Linker.md").read_text()


async def test_rewrites_a_markdown_link_with_spaces_cyrillic_and_parentheses(client, vault: Path):
    write(vault, "Library/Закон (Эшби).md", note("knowledge"))
    write(vault, "Library/A.md", note("knowledge", "[x](Закон%20(Эшби).md) [y](%D0%97акон%20%28Эшби%29.md)\n"))

    resp = await _rename(client, "Library/Закон (Эшби).md", "Library/Эшби (закон).md", sha(note("knowledge")))
    assert resp.status == 200
    body = (vault / "Library" / "A.md").read_text()
    assert "[x](Эшби%20%28закон%29.md) [y](Эшби%20%28закон%29.md)\n" in body


@pytest.mark.parametrize(
    "text",
    [
        "[a](https://example.com/Old.md)",
        "[a](obsidian://open?file=Old.md)",
        "[a](//host/Old.md)",
        "[a](Old.pdf)",
        "[a](Older.md)",
        "[a](Old.md",
        "Old.md (Old.md)",
    ],
)
async def test_leaves_other_destinations_alone(client, vault: Path, text: str):
    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Library/Other.md", note("knowledge", text + "\n"))
    before = (vault / "Library" / "Other.md").read_bytes()

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 200
    assert (await resp.json())["relinked"] == 0
    assert (vault / "Library" / "Other.md").read_bytes() == before


async def test_refused_when_a_personal_note_links_with_a_markdown_link(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    write(vault, "Life/Дневник.md", note("personal", "See [a](Old.md).\n"))
    before = (vault / "Life" / "Дневник.md").read_bytes()

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert resp.status == 403
    assert (vault / "Library" / "Old.md").exists()
    assert (vault / "Life" / "Дневник.md").read_bytes() == before


def canvas(**node) -> str:
    return json.dumps({"nodes": [{"id": "1", "x": 0, "y": 0, "width": 1, "height": 1, **node}], "edges": []})


# (file, content, stale after a rename, stale after a move that keeps the name)
REFERENCES = [
    ("M.canvas", canvas(type="file", file="Library/Old.md"), True, True),
    ("M.canvas", canvas(type="file", file="Library/Older.md"), False, False),
    ("M.canvas", canvas(type="text", text="see [[Old]]"), True, False),
    ("M.canvas", canvas(type="text", text="see [[Library/Old|x]]"), True, True),
    ("M.canvas", canvas(type="text", text="just Old"), False, False),
    ("M.canvas", "not json: Library/Old.md", False, False),
    ("M.canvas", "[1, 2]", False, False),
    ("M.canvas", '{"nodes": [1, {"file": 2, "text": null}, {"text": "\\ud800"}]}', False, False),
    ("V.base", "filters:\n  and:\n    - 'file.hasLink(\"Old\")'\n", True, False),
    ("V.base", 'filters: "file.hasLink(\\"Old\\")"\n', True, False),
    ("V.base", "filters: file.hasLink(\"old.md\")\n", True, False),
    ("V.base", "filters: 'up == link(\"Library/Old\")'\n", True, True),
    ("V.base", "filters: 'up == \"[[Old]]\"'\n", True, False),
    ("V.base", "filters: 'up == \"Older\"'\n", False, False),
    ("V.base", "# Old\nviews: []\n", False, False),
]


@pytest.mark.parametrize("name, content, renamed, moved", REFERENCES)
async def test_counts_canvas_and_base_files_left_behind(client, vault: Path, name, content, renamed, moved):
    write(vault, "Library/Old.md", note("knowledge"))
    (vault / "Library" / "Sub").mkdir()
    write(vault, f"Elsewhere/{name}", content)

    resp = await _rename(client, "Library/Old.md", "Library/Sub/Old.md", sha(note("knowledge")))
    assert resp.status == 200
    assert (await resp.json())["stale_references"] == int(moved)
    undo = await client.post("/v1/undo", params={"changeset": "cs"}, headers=AUTH)
    assert undo.status == 200

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")), changeset="cs2")
    assert resp.status == 200
    body = await resp.json()
    assert body["stale_references"] == int(renamed)
    assert (vault / "Elsewhere" / name).read_text() == content  # counted, never written
    assert name not in json.dumps(body) and "Elsewhere" not in json.dumps(body)


async def test_stale_references_skips_dot_folders_and_counts_each_file_once(client, vault: Path):
    write(vault, "Library/Old.md", note("knowledge"))
    node = {"type": "file", "file": "Library/Old.md"}
    write(vault, "Library/Two.canvas", json.dumps({"nodes": [node, node]}))
    write(vault, "Library/V.base", "a: '[[Old]]'\n")
    write(vault, ".trash/Gone.canvas", json.dumps({"nodes": [node]}))

    resp = await _rename(client, "Library/Old.md", "Library/New.md", sha(note("knowledge")))
    assert (await resp.json())["stale_references"] == 2
