"""`PATCH /v1/knowledge/note/properties`: Claude's property patch
(anchor-vault-org-plan.md sections 5 and 10).

Only the frontmatter block changes; the body bytes after the closing
fence stay identical, key order is kept, forbidden keys and bad values
are refused with the one bare 403, CAS and undo work as for `PUT
/v1/knowledge`, and the byte count returned is the new block's size.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path

import pytest
import yaml

from vaultd import frontmatter, properties
from vaultd.api import LOCK_KEY
from vaultd.knowledge import Refused

from tests.conftest import AUTH, write

SETTINGS = (
    "---\nanchor: settings\n"
    "knowledge_folders: [Library]\nlens_folders: [Lens]\npersonal_folders: [Life]\n---\n"
)
PATH = "Library/Note.md"


def sha(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


async def _patch(client, path: str, values, base_hash: str, changeset: str = "cs"):
    return await client.patch(
        "/v1/knowledge/note/properties",
        json={"path": path, "base_hash": base_hash, "set": values, "changeset": changeset},
        headers=AUTH,
    )


def _body_after_fence(data: bytes) -> bytes:
    return frontmatter.body(data)


def _strip_stamp(data: bytes) -> bytes:
    return b"".join(
        line for line in data.splitlines(keepends=True) if not line.startswith(b"anchor_edited_")
    )


@pytest.fixture(autouse=True)
def _base_settings(vault: Path):
    write(vault, "Anchor/settings.md", SETTINGS)
    (vault / "Lens").mkdir(parents=True, exist_ok=True)
    (vault / "Life").mkdir(exist_ok=True)


# -- the body is untouched, byte for byte ------------------------------------------


@pytest.mark.parametrize(
    "original",
    [
        b"---\ntitle: X\n---\nBody line.\n\n## H\ntext\n",
        b"---\r\ntitle: X\r\ntags: [a]\r\n---\r\nBody\r\nline two\r\n",
        b"---\ntitle: X\n---\nno trailing newline",
        b"---\ntitle: X\n---\n",
        b"---\ntitle: X\n---",
        b"Just a body, no frontmatter.\n---\nnot a fence\n",
        b"Body\r\nwith CRLF and no frontmatter",
        "---\ntitle: X\n---\nКириллица — и «кавычки»   странный разрыв\n".encode(),
    ],
)
async def test_body_bytes_are_identical(client, vault: Path, original: bytes):
    write(vault, PATH, original)
    resp = await _patch(client, PATH, {"domain": "philosophy"}, sha(original))
    assert resp.status == 200, await resp.text()
    after = (vault / PATH).read_bytes()
    if frontmatter.split(original) is None:
        assert after.endswith(original)
        assert _body_after_fence(after) == original
    else:
        assert _body_after_fence(after) == _body_after_fence(original)
    assert frontmatter.load(after)["domain"] == "philosophy"


async def test_crlf_block_stays_crlf(client, vault: Path):
    original = b"---\r\ntitle: X\r\n---\r\nBody\r\n"
    write(vault, PATH, original)
    assert (await _patch(client, PATH, {"domain": "art"}, sha(original))).status == 200
    after = (vault / PATH).read_bytes()
    assert b"title: X\r\ndomain: art\r\n" in after


# -- key order, placement and emitted YAML ------------------------------------------


async def test_key_order_is_kept_and_a_changed_key_stays_in_place(client, vault: Path):
    original = "---\ntitle: X\ndomain: art\n# a comment\nsummary: old\nzeta: 1\n---\nBody.\n"
    write(vault, PATH, original)
    resp = await _patch(client, PATH, {"domain": "mind", "summary": "new one"}, sha(original))
    assert resp.status == 200
    after = _strip_stamp((vault / PATH).read_bytes()).decode()
    assert after == "---\ntitle: X\ndomain: mind\n# a comment\nsummary: new one\nzeta: 1\n---\nBody.\n"


async def test_new_keys_go_after_tags_and_its_continuation_lines(client, vault: Path):
    original = "---\ntitle: X\ntags:\n  - concept\n  - mind\naliases: [Y]\n---\nBody.\n"
    write(vault, PATH, original)
    resp = await _patch(client, PATH, {"domain": "mind", "domain2": "philosophy"}, sha(original))
    assert resp.status == 200
    after = _strip_stamp((vault / PATH).read_bytes()).decode()
    assert after == (
        "---\ntitle: X\ntags:\n  - concept\n  - mind\ndomain: mind\ndomain2: philosophy\n"
        "aliases: [Y]\n---\nBody.\n"
    )


async def test_new_keys_go_at_the_end_without_tags(client, vault: Path):
    original = "---\ntitle: X\nsummary: s\n---\nBody.\n"
    write(vault, PATH, original)
    assert (await _patch(client, PATH, {"domain": "art"}, sha(original))).status == 200
    after = _strip_stamp((vault / PATH).read_bytes()).decode()
    assert after == "---\ntitle: X\nsummary: s\ndomain: art\n---\nBody.\n"


async def test_a_note_without_frontmatter_gets_a_new_block(client, vault: Path):
    original = "Body.\n"
    write(vault, PATH, original)
    assert (await _patch(client, PATH, {"domain": "art", "tags": ["concept"]}, sha(original))).status == 200
    after = (vault / PATH).read_bytes().decode()
    assert after.startswith("---\ndomain: art\ntags: [concept]\nanchor_edited_by: claude\n")
    assert after.endswith("---\nBody.\n")


async def test_null_removes_a_key_and_its_continuation_lines(client, vault: Path):
    original = "---\ntitle: X\nopposes:\n  - \"[[A]]\"\n  - \"[[B]]\"\nsummary: s\n---\nBody.\n"
    write(vault, PATH, original)
    assert (await _patch(client, PATH, {"opposes": None, "domain2": None}, sha(original))).status == 200
    after = _strip_stamp((vault / PATH).read_bytes()).decode()
    assert after == "---\ntitle: X\nsummary: s\n---\nBody.\n"


async def test_wikilinks_are_double_quoted_and_lists_follow_the_existing_style(client, vault: Path):
    original = "---\ntags:\n  - concept\nopposes: [\"[[Old]]\"]\n---\nBody.\n"
    write(vault, PATH, original)
    values = {
        "author": "[[Peter Wolfendale]]",
        "opposes": ["[[Enactivism]]", "[[Other]]"],
        "extends": ["[[Free Energy Principle]]"],
        "tags": ["concept", "mind"],
    }
    assert (await _patch(client, PATH, values, sha(original))).status == 200
    after = _strip_stamp((vault / PATH).read_bytes()).decode()
    assert after == (
        "---\ntags:\n  - concept\n  - mind\n"
        'author: "[[Peter Wolfendale]]"\nextends:\n  - "[[Free Energy Principle]]"\n'
        'opposes: ["[[Enactivism]]", "[[Other]]"]\n---\nBody.\n'
    )
    loaded = frontmatter.load((vault / PATH).read_bytes())
    for key, value in values.items():
        assert loaded[key] == value


@pytest.mark.parametrize(
    "value",
    ["yes", "null", "1.0", "2026-01-01", "a: b", "#tag", "- dash", "it's", "  padded ", "[x]", "", "~", "@me", "%x"],
)
def test_awkward_strings_read_back_exactly(value):
    text = properties.rewrite_block("title: X\n", {"summary": value, "aliases": [value]}, "\n")
    loaded = yaml.safe_load(text)
    assert loaded["summary"] == value
    assert loaded["aliases"] == [value]


def test_plain_words_stay_plain():
    assert properties.emit_scalar("philosophy") == "philosophy"
    assert properties.emit_scalar("Peter Wolfendale") == "Peter Wolfendale"
    assert properties.emit_scalar("[[X]]") == '"[[X]]"'


# -- refusals: forbidden keys, bad values -------------------------------------------


@pytest.mark.parametrize("key", ["anchor", "anchor_edited_by", "anchor_edited_at", "title", "cssclasses", "Domain"])
async def test_forbidden_keys_are_refused(client, vault: Path, key: str):
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, PATH, original)
    resp = await _patch(client, PATH, {key: "lens"}, sha(original))
    assert resp.status == 403
    assert await resp.read() == b""
    assert (vault / PATH).read_text() == original


@pytest.mark.parametrize(
    "values",
    [
        {"domain": 1},
        {"domain": True},
        {"domain": {"a": "b"}},
        {"tags": [["nested"]]},
        {"tags": [1]},
        {"summary": "x" * 301},
        {"aliases": ["x"] * 21},
        {"summary": "two\nlines"},
        {"summary": "tab\there"},
        {},
    ],
)
async def test_bad_values_are_refused(client, vault: Path, values):
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, PATH, original)
    resp = await _patch(client, PATH, values, sha(original))
    assert resp.status == 403
    assert (vault / PATH).read_text() == original


async def test_values_at_the_limits_are_accepted(client, vault: Path):
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, PATH, original)
    values = {"summary": "y" * 300, "aliases": [f"a{i}" for i in range(20)]}
    assert (await _patch(client, PATH, values, sha(original))).status == 200
    loaded = frontmatter.load((vault / PATH).read_bytes())
    assert loaded["summary"] == "y" * 300 and len(loaded["aliases"]) == 20


@pytest.mark.parametrize(
    "body",
    [
        {"path": PATH, "base_hash": "a" * 64, "set": {"domain": "art"}},
        {"path": PATH, "base_hash": "a" * 64, "set": {"domain": "art"}, "changeset": "cs", "x": 1},
        {"path": PATH, "base_hash": None, "set": {"domain": "art"}, "changeset": "cs"},
        {"path": 5, "base_hash": "a" * 64, "set": {"domain": "art"}, "changeset": "cs"},
    ],
)
async def test_a_malformed_body_is_400(client, vault: Path, body):
    write(vault, PATH, "Body.\n")
    resp = await client.patch("/v1/knowledge/note/properties", json=body, headers=AUTH)
    assert resp.status == 400


async def test_a_block_that_will_not_parse_is_refused(client, vault: Path):
    original = "---\n{title: X}\n---\nBody.\n"
    write(vault, PATH, original)
    resp = await _patch(client, PATH, {"domain": "art"}, sha(original))
    assert resp.status == 403
    assert (vault / PATH).read_text() == original


async def test_a_block_over_the_cap_is_refused(client, vault: Path):
    original = "---\n" + "".join(f"k{i}: {'v' * 60}\n" for i in range(60)) + "---\nBody.\n"
    assert len(original) < 4096
    write(vault, PATH, original)
    resp = await _patch(client, PATH, {"summary": "s" * 300}, sha(original))
    assert resp.status == 403
    assert (vault / PATH).read_text() == original


# -- class boundary, CAS, missing -----------------------------------------------------


async def test_a_personal_note_is_refused(client, vault: Path):
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, "Life/X.md", original)
    resp = await _patch(client, "Life/X.md", {"domain": "art"}, sha(original))
    assert resp.status == 403
    assert (vault / "Life" / "X.md").read_text() == original


async def test_anchor_folder_is_refused(client, vault: Path):
    resp = await _patch(client, "Anchor/settings.md", {"domain": "art"}, sha((vault / "Anchor/settings.md").read_bytes()))
    assert resp.status == 403


async def test_a_lens_note_may_be_patched_and_stays_lens(client, vault: Path):
    original = "---\nanchor: lens\ntags: [concept]\n---\nBody.\n"
    write(vault, "Lens/C.md", original)
    resp = await _patch(client, "Lens/C.md", {"domain": "mind"}, sha(original))
    assert resp.status == 200
    after = (vault / "Lens/C.md").read_bytes()
    assert frontmatter.note_mark(after) == "lens"
    assert frontmatter.load(after)["domain"] == "mind"


async def test_cas_mismatch_is_412(client, vault: Path):
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, PATH, original)
    resp = await _patch(client, PATH, {"domain": "art"}, "0" * 64)
    assert resp.status == 412
    assert (vault / PATH).read_text() == original


async def test_missing_note_is_404(client, vault: Path):
    resp = await _patch(client, "Library/Nope.md", {"domain": "art"}, "0" * 64)
    assert resp.status == 404


# -- provenance, undo, the changeset, the byte count ---------------------------------


async def test_provenance_is_stamped(client, vault: Path):
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, PATH, original)
    assert (await _patch(client, PATH, {"domain": "art"}, sha(original))).status == 200
    after = (vault / PATH).read_text()
    assert after.count("anchor_edited_by: claude\n") == 1


async def test_undo_restores_the_exact_pre_image(client, vault: Path):
    original = b"---\r\ntitle: X\r\ntags:\r\n  - a\r\n---\r\nBody\r\nno newline at end"
    write(vault, PATH, original)
    assert (await _patch(client, PATH, {"domain": "art", "tags": None}, sha(original))).status == 200
    assert (vault / PATH).read_bytes() != original
    undo = await client.post("/v1/undo", params={"changeset": "cs"}, headers=AUTH)
    assert undo.status == 200
    assert (await undo.json())["restored"] == 1
    assert (vault / PATH).read_bytes() == original


async def test_counts_as_one_file_in_the_changeset(client, vault: Path):
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, PATH, original)
    resp = await _patch(client, PATH, {"domain": "art"}, sha(original))
    new_sha = (await resp.json())["sha256"]
    changes = await (await client.get("/v1/changes", headers=AUTH)).json()
    entry = next(c for c in changes["changes"] if c["id"] == "cs")
    assert entry["kind"] == "write"
    assert entry["files"] == [{"path": PATH, "sha256": new_sha}]


async def test_frontmatter_bytes_is_the_new_block_not_the_note(client, vault: Path):
    original = "---\ntitle: X\n---\n" + "Long body line.\n" * 500
    write(vault, PATH, original)
    resp = await _patch(client, PATH, {"domain": "art"}, sha(original))
    payload = await resp.json()
    after = (vault / PATH).read_bytes()
    assert payload["sha256"] == sha(after)
    block_size = len(after) - len(frontmatter.body(after))
    assert payload["frontmatter_bytes"] == block_size
    assert payload["frontmatter_bytes"] < 200 < len(after)


async def test_the_files_per_changeset_cap_applies(client, vault: Path):
    put = await client.put("/v1/limits", json={"files_per_changeset": 1}, headers=AUTH)
    assert put.status == 200
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, PATH, original)
    write(vault, "Library/Other.md", original)
    assert (await _patch(client, PATH, {"domain": "art"}, sha(original))).status == 200
    resp = await _patch(client, "Library/Other.md", {"domain": "art"}, sha(original))
    assert resp.status == 403
    assert (vault / "Library" / "Other.md").read_text() == original


async def test_refusals_log_a_reason_and_no_path_or_value(client, vault: Path, caplog):
    original = "---\ntitle: Secretish\n---\nBody.\n"
    write(vault, "Library/Very Private Title.md", original)
    with caplog.at_level(logging.INFO):
        resp = await _patch(client, "Library/Very Private Title.md", {"anchor": "lens-value-xyz"}, sha(original))
    assert resp.status == 403
    reasons = [r.__dict__.get("reason") for r in caplog.records if r.__dict__.get("event") == "knowledge_refused"]
    assert reasons == ["property_key"]
    text = " ".join(r.getMessage() + str(r.__dict__) for r in caplog.records)
    assert "Very Private Title" not in text
    assert "lens-value-xyz" not in text


def test_validate_set_refuses_with_a_closed_reason():
    with pytest.raises(Refused) as exc:
        properties.validate_set({"anchor": "x"})
    assert exc.value.reason == "property_key"
    with pytest.raises(Refused) as exc:
        properties.validate_set({"domain": 3})
    assert exc.value.reason == "property_value"


async def test_a_bad_set_is_refused_before_the_lock_and_the_files_cap(client, vault: Path, caplog):
    """The shape of `set` is a body check, made before the write lock and
    the files-per-changeset precheck: with the changeset's one file
    already spent, a forbidden key still logs `property_key`, not the
    cap, and the note is untouched."""
    put = await client.put("/v1/limits", json={"files_per_changeset": 1}, headers=AUTH)
    assert put.status == 200
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, PATH, original)
    write(vault, "Library/Other.md", original)
    assert (await _patch(client, PATH, {"domain": "art"}, sha(original))).status == 200
    with caplog.at_level(logging.INFO):
        resp = await _patch(client, "Library/Other.md", {"anchor": "lens"}, sha(original))
    assert resp.status == 403
    assert await resp.read() == b""
    reasons = [r.__dict__.get("reason") for r in caplog.records if r.__dict__.get("event") == "knowledge_refused"]
    assert reasons == ["property_key"]
    assert (vault / "Library" / "Other.md").read_text() == original


async def test_a_bad_set_never_waits_for_the_write_lock(client, vault: Path):
    """Refused without touching the lock: a held lock does not delay it."""
    original = "---\ntitle: X\n---\nBody.\n"
    write(vault, PATH, original)
    lock = client.server.app[LOCK_KEY]
    async with lock:
        resp = await asyncio.wait_for(_patch(client, PATH, {"domain": 3}, sha(original)), timeout=5)
    assert resp.status == 403
    assert (vault / PATH).read_text() == original
