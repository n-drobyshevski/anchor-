"""`unresolved_links` in the answer to a write: the links it added that
lead to no knowledge or lens note (graph.py)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tests.conftest import AUTH, write

SETTINGS = (
    "---\nanchor: settings\n"
    "knowledge_folders: [Library]\nlens_folders: [Lens]\npersonal_folders: [Life]\n---\n"
)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _vault(vault: Path):
    write(vault, "Anchor/settings.md", SETTINGS)
    write(vault, "Library/Sub/Known.md", "Known.\n")
    write(vault, "Lens/Mine.md", "Mine.\n")
    write(vault, "Life/Дневник.md", "Private.\n")
    write(vault, "Library/Marked.md", "---\nanchor: personal\n---\nPrivate too.\n")
    write(vault, "Anchor/Memory/0001-abcdef.md", "A fact.\n")
    write(vault, "Elsewhere/Loose.md", "Unclassified.\n")


async def _put(client, content: str, if_sha256: str | None = None, path: str = "Library/N.md") -> list[str]:
    resp = await client.put(
        "/v1/knowledge",
        params={"path": path},
        json={"content": content, "if_sha256": if_sha256, "changeset": "cs"},
        headers=AUTH,
    )
    assert resp.status == 200
    return (await resp.json())["unresolved_links"]


@pytest.mark.parametrize(
    "body",
    [
        "no links",
        "[[Known]] [[known|x]] [[Known#Heading]] [[Known#^id]] ![[Known]] [[Library/Sub/Known]]",
        "| a |\n|---|\n| [[Known\\|x]] |",
        "[[Mine]]",
        "[[N]] [[#Heading here]]",
        "![[picture.png]] [[paper.pdf]] [[Map.canvas]]",
        "%% [[Nowhere]] %%\n```\n[[ -f x ]]\n```",
    ],
)
async def test_nothing_to_report(client, body: str):
    assert await _put(client, body) == []


async def test_lists_each_missing_link_once_as_written(client):
    body = "[[Nowhere]] [[Known]] [[Nowhere|again]] [[Sub/Gone#Heading]]\n"
    assert await _put(client, body) == ["Nowhere", "Sub/Gone"]


async def test_an_alias_is_not_a_link_target(client, vault: Path):
    write(vault, "Library/Ashby.md", "---\naliases: [Requisite variety]\n---\nx\n")
    assert await _put(client, "[[Requisite variety]] [[Ashby|Requisite variety]]") == ["Requisite variety"]


async def test_a_hidden_note_reads_exactly_like_a_missing_one(client):
    hidden = ["Дневник", "Marked", "0001-abcdef", "Loose", "settings"]
    body = " ".join(f"[[{name}]]" for name in [*hidden, "Nowhere"])
    assert await _put(client, body) == [*hidden, "Nowhere"]


async def test_an_update_reports_only_the_links_it_adds(client, vault: Path):
    before = "[[Дневник]] [[Old typo]]\n"
    write(vault, "Library/N.md", before)
    after = before + "[[New typo]]\n"
    assert await _put(client, after, sha(before)) == ["New typo"]


async def test_typed_properties_are_checked_too(client, vault: Path):
    content = '---\nauthor: "[[Nobody]]"\nextends: ["[[Known]]", "[[Nothing]]"]\n---\nx\n'
    assert await _put(client, content) == ["Nobody", "Nothing"]

    current = (vault / "Library" / "N.md").read_text()
    resp = await client.patch(
        "/v1/knowledge/note/properties",
        json={
            "path": "Library/N.md",
            "base_hash": sha(current),
            "set": {"author": "[[Known]]", "answers": "[[No question]]"},
            "changeset": "cs",
        },
        headers=AUTH,
    )
    assert resp.status == 200
    assert (await resp.json())["unresolved_links"] == ["No question"]


async def test_a_missing_link_never_stops_the_write(client, vault: Path):
    assert await _put(client, "[[Nowhere]]") == ["Nowhere"]
    assert "[[Nowhere]]" in (vault / "Library" / "N.md").read_text()
