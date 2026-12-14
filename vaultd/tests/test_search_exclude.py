"""`search_exclude` in `Anchor/settings.md` and the manifest's
`searchable` flag (anchor-vault-org-plan.md section 8, milestone V4).

- an entry must lie inside (or equal) a `knowledge_folders` entry; one
  that does not makes the file invalid (tests/test_classes.py lists the
  invalid shapes, and an invalid file lists no note);
- a valid entry changes no class: the notes under it are listed,
  served by `GET /v1/file` and by the knowledge routes as before;
- the manifest marks each note under it `searchable: false`, and leaves
  the key out for every other entry, so an absent key means searchable
  and an old bot reads the manifest unchanged;
- the flag follows the settings file on the next scan, without
  re-reading a note.

Every note here is synthetic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vaultd import classes
from vaultd.manifest import Manifest
from tests.conftest import AUTH, write

SETTINGS = classes.SETTINGS_PATH


def settings(extra: str = "search_exclude: [Videos]\n") -> str:
    return f"---\nanchor: settings\nknowledge_folders: [Library, Videos]\n{extra}---\n"


def _seed(vault: Path, extra: str = "search_exclude: [Videos]\n") -> None:
    write(vault, SETTINGS, settings(extra))
    write(vault, "Library/Concept.md", "Понятие.\n")
    write(vault, "Videos/Talk.md", "Расшифровка.\n")
    write(vault, "Videos/2026/Lecture.md", "Лекция.\n")
    write(vault, "VideosOther/x.md", "---\nanchor: knowledge\n---\nНе видео.\n")


@pytest.mark.parametrize(
    ("knowledge", "excluded"),
    [
        ("[Videos]", "[Videos]"),
        ("[Library]", "[Library/Raw]"),
        ("[Library, Videos]", "[Videos, Library/Raw/Deep]"),
        ("[Library]", "[]"),
    ],
)
def test_an_entry_inside_knowledge_is_valid(knowledge: str, excluded: str) -> None:
    rules = classes.parse_settings(
        f"---\nanchor: settings\nknowledge_folders: {knowledge}\nsearch_exclude: {excluded}\n---\n".encode()
    )
    assert rules.state == "ok"


def test_an_entry_outside_knowledge_is_invalid() -> None:
    data = b"---\nanchor: settings\nknowledge_folders: [Library]\nsearch_exclude: [Videos]\n---\n"
    assert classes.parse_settings(data) is classes.SETTINGS_INVALID


_PLAN_LENS = "lens_folders: [Library/Concepts, Library/People]\nlens_person_folders: [Library/People]\n"


def test_the_plan_layout_takes_search_exclude_without_widening_knowledge() -> None:
    """The owner's manual step (plan section 1.1's layout: lens folders
    under `Library/`, `Videos` its own knowledge entry) is to add only
    `search_exclude: [Videos]`. Widening `knowledge_folders` to
    `Library` instead would cover the lens folders and invalidate the
    file, which hides every note; the docs say to leave it as it is."""
    base = f"---\nanchor: settings\nknowledge_folders: [Library/Resources, Videos]\n{_PLAN_LENS}"
    rules = classes.parse_settings(f"{base}search_exclude: [Videos]\n---\n".encode())
    assert rules.state == "ok"
    assert not classes.searchable("Videos/Talk.md", rules)
    assert classes.searchable("Library/Resources/Hub.md", rules)
    assert classes._folder_class("Library/Concepts/Idea.md", rules) == "lens"
    assert classes._folder_class("Videos/Talk.md", rules) == "knowledge"
    widened = f"---\nanchor: settings\nknowledge_folders: [Library, Videos]\n{_PLAN_LENS}search_exclude: [Videos]\n---\n"
    assert classes.parse_settings(widened.encode()) is classes.SETTINGS_INVALID
    # Without `Videos` among the knowledge entries the key alone is invalid too.
    narrow = f"---\nanchor: settings\nknowledge_folders: [Library/Resources]\n{_PLAN_LENS}search_exclude: [Videos]\n---\n"
    assert classes.parse_settings(narrow.encode()) is classes.SETTINGS_INVALID


def test_searchable_matches_folders_exactly() -> None:
    rules = classes.parse_settings(settings().encode())
    assert not classes.searchable("Videos/Talk.md", rules)
    assert not classes.searchable("Videos/2026/Lecture.md", rules)
    assert classes.searchable("Library/Concept.md", rules)
    assert classes.searchable("VideosOther/x.md", rules)
    assert classes.searchable("Videos.md", rules)
    assert classes.searchable("Videos/Talk.md", classes.SETTINGS_ABSENT)


def test_the_manifest_marks_excluded_notes_and_nothing_else(vault: Path) -> None:
    _seed(vault)
    entries = [e.as_json() for e in Manifest(vault).scan().entries]
    assert [(e["path"], e["class"], e.get("searchable")) for e in entries] == [
        ("Library/Concept.md", "knowledge", None),
        ("Videos/2026/Lecture.md", "knowledge", False),
        ("Videos/Talk.md", "knowledge", False),
        ("VideosOther/x.md", "knowledge", None),
    ]
    # The key is absent, never `true`, where a note is searchable.
    assert all("searchable" not in e for e in entries if e["path"].startswith(("Library", "VideosOther")))


def test_no_key_means_every_note_is_searchable(vault: Path) -> None:
    _seed(vault, extra="")
    entries = [e.as_json() for e in Manifest(vault).scan().entries]
    assert len(entries) == 4 and all("searchable" not in e for e in entries)


def test_the_flag_follows_the_settings_without_rereading_notes(vault: Path) -> None:
    _seed(vault, extra="")
    manifest = Manifest(vault)
    manifest.scan()
    write(vault, SETTINGS, settings())
    scan = manifest.scan()
    assert manifest.last_reads == 0
    assert {e.path: e.searchable for e in scan.entries}["Videos/Talk.md"] is False
    write(vault, SETTINGS, settings(extra=""))
    assert all(e.searchable for e in manifest.scan().entries)


async def test_the_route_carries_the_flag_and_the_file_still_reads(client, vault: Path) -> None:
    _seed(vault)
    resp = await client.get("/v1/manifest", headers=AUTH)
    assert resp.status == 200
    files = {f["path"]: f for f in (await resp.json())["files"]}
    assert files["Videos/Talk.md"]["searchable"] is False
    assert "searchable" not in files["Library/Concept.md"]
    # Excluded from search only: the note is still served by path.
    got = await client.get("/v1/file", params={"path": "Videos/Talk.md"}, headers=AUTH)
    assert got.status == 200
    assert (await got.json())["class"] == "knowledge"
