"""V1 in the sync pass: typed edges and domains (anchor-vault-org-plan.md section 3).

The real pass against the throwaway database and tests/vault_fake.py's
in-memory vault, as in tests/test_lens_sync.py. Every note is
synthetic. What is pinned:

- each edge's type reaches `note_link.type`; a body link and a typed
  property to the same note are two rows, and the multiset key
  includes the type (a type change rewrites, an unchanged graph does
  not);
- the masking floor on unresolved text holds for typed edges too;
- `vault_file.domain`/`domain2` follow the graph's nodes, only changed
  rows are written, and a note a truncated graph did not report keeps
  its pair.
"""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import select

from app.db.models import NoteLink, VaultFile
from app.vault import lens
from app.vault.client import Graph, GraphEdge, GraphNode
from tests.test_lens_sync import ASHBY, BEER, _lens_vault, _link_key, _pass, _seed, _versions

VARIETY = "Lens/Concepts/Requisite variety.md"
BEER_PATH = "Lens/People/Beer.md"


async def _typed_links(sessionmaker) -> list[tuple]:
    async with sessionmaker() as session:
        src = select(VaultFile.path).where(VaultFile.id == NoteLink.src_file_id).scalar_subquery()
        dst = select(VaultFile.path).where(VaultFile.id == NoteLink.dst_file_id).scalar_subquery()
        rows = await session.execute(
            select(src, dst, NoteLink.unresolved_text, NoteLink.outside, NoteLink.type)
        )
        return sorted((tuple(row) for row in rows), key=_link_key)


async def _domains(sessionmaker) -> dict[str, tuple]:
    async with sessionmaker() as session:
        rows = await session.execute(
            select(VaultFile.path, VaultFile.domain, VaultFile.domain2).where(VaultFile.role == "note")
        )
        return {path: (domain, domain2) for path, domain, domain2 in rows}


# --- typed edges -------------------------------------------------------------------


async def test_typed_edges_are_stored_with_their_type(sessionmaker):
    await _seed(sessionmaker)
    vault = _lens_vault()
    vault.notes["Life/Private person.md"] = ("personal", "# Private\n")
    vault.typed_links[VARIETY] = [
        ("author", "Beer"),
        ("extends", "Cybernetics"),
        ("opposes", "Private person"),
    ]
    vault.typed_links[BEER_PATH] = [("answers", "Requisite variety")]
    result = await _pass(sessionmaker, vault)
    assert result.links_rewritten is True
    assert await _typed_links(sessionmaker) == sorted(
        [
            # The body link and the `author` property to Beer: two rows.
            (VARIETY, BEER_PATH, None, False, "link"),
            (VARIETY, BEER_PATH, None, False, "author"),
            (VARIETY, None, "Viable system model", False, "link"),
            (VARIETY, None, "Cybernetics", False, "extends"),
            (VARIETY, None, None, True, "opposes"),
            (BEER_PATH, VARIETY, None, False, "link"),
            (BEER_PATH, VARIETY, None, False, "answers"),
        ],
        key=_link_key,
    )
    # An unchanged graph rewrites nothing.
    assert (await _pass(sessionmaker, vault)).links_rewritten is False

    # The same pair under another type is a change.
    vault.typed_links[BEER_PATH] = [("extends", "Requisite variety")]
    assert (await _pass(sessionmaker, vault)).links_rewritten is True
    links = await _typed_links(sessionmaker)
    assert (BEER_PATH, VARIETY, None, False, "extends") in links
    assert (BEER_PATH, VARIETY, None, False, "answers") not in links


async def test_replace_links_keys_on_the_type(sessionmaker):
    await _seed(sessionmaker)
    vault = _lens_vault()
    await _pass(sessionmaker, vault)
    async with sessionmaker() as session:
        ids = dict((await session.execute(select(VaultFile.path, VaultFile.id))).all())
        a, b = ids[VARIETY], ids[BEER_PATH]
        same = [lens.Link(src_file_id=a, dst_file_id=b), lens.Link(src_file_id=a, dst_file_id=b, type="author")]
        assert await lens.replace_links(session, same) is True
        await session.commit()
        assert await lens.replace_links(session, list(reversed(same))) is False
        retyped = [lens.Link(src_file_id=a, dst_file_id=b), lens.Link(src_file_id=a, dst_file_id=b, type="opposes")]
        assert await lens.replace_links(session, retyped) is True
        await session.commit()
        rows = (await session.execute(select(NoteLink.type).order_by(NoteLink.type))).scalars().all()
    assert rows == ["link", "opposes"]


async def test_a_secret_shaped_typed_target_is_not_stored(sessionmaker):
    """The masking floor is the same for every edge type: frontmatter
    text never passed vaultd's aside and code stripping at all."""
    await _seed(sessionmaker)
    vault = _lens_vault()
    vault.typed_links[VARIETY] = [("author", "maria@example.org"), ("answers", "Dark room problem")]
    await _pass(sessionmaker, vault)
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                select(NoteLink.unresolved_text, NoteLink.type).where(NoteLink.unresolved_text.is_not(None))
            )
        ).all()
    assert sorted(tuple(r) for r in rows) == [("Dark room problem", "answers"), ("Viable system model", "link")]


async def test_typed_edges_from_an_untracked_source_are_left_out(sessionmaker):
    await _seed(sessionmaker)
    vault = _lens_vault()
    vault.graph = Graph(
        nodes=[],
        edges=[
            GraphEdge(src=BEER_PATH, dst=VARIETY, type="author"),
            GraphEdge(src="Nowhere/Unknown.md", unresolved="Ghost", type="extends"),
            GraphEdge(src=BEER_PATH, dst="Nowhere/Unknown.md", type="opposes"),
        ],
        truncated=False,
    )
    await _pass(sessionmaker, vault)
    assert await _typed_links(sessionmaker) == [(BEER_PATH, VARIETY, None, False, "author")]


# --- the lens version hash -----------------------------------------------------------


def test_version_hash_keeps_body_link_pairs_as_before_v1():
    """A lens with body links only hashes exactly as before V1, so the
    deploy records no new version for it."""
    edges = [("A", "B"), ("B", "A")]
    before_v1 = hashlib.sha256(
        json.dumps(
            {"notes": ["h1", "h2"], "edges": sorted([list(e) for e in edges])},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert lens.version_hash(["h1", "h2"], edges) == before_v1


def test_version_hash_counts_the_edge_type():
    plain = lens.version_hash(["h1"], [("A", "B")])
    extends = lens.version_hash(["h1"], [("A", "B"), ("A", "B", "extends")])
    opposes = lens.version_hash(["h1"], [("A", "B"), ("A", "B", "opposes")])
    assert len({plain, extends, opposes}) == 3
    # Order still does not matter, typed or not.
    assert extends == lens.version_hash(["h1"], [("A", "B", "extends"), ("A", "B")])


async def test_retyping_a_lens_edge_records_a_new_version(sessionmaker):
    """`extends` to `opposes` between the same two lens notes is a new
    lens version (V2 reads `opposes` pairs as written-down tensions)."""
    await _seed(sessionmaker)
    vault = _lens_vault()
    vault.typed_links[BEER_PATH] = [("extends", "Requisite variety")]
    assert (await _pass(sessionmaker, vault)).lens_changed is True
    assert (await _pass(sessionmaker, vault)).lens_changed is False
    count = len(await _versions(sessionmaker))

    vault.typed_links[BEER_PATH] = [("opposes", "Requisite variety")]
    result = await _pass(sessionmaker, vault)
    assert result.links_rewritten is True and result.lens_changed is True
    assert len(await _versions(sessionmaker)) == count + 1


# --- domains -------------------------------------------------------------------------


async def test_domains_are_stored_on_the_notes_file_row(sessionmaker):
    await _seed(sessionmaker)
    vault = _lens_vault()
    vault.notes["Library/Book.md"] = ("knowledge", "# Book\n\nText.")
    vault.domains[VARIETY] = ("technics", "mind")
    vault.domains["Library/Book.md"] = ("philosophy", None)
    result = await _pass(sessionmaker, vault)
    assert result.domains_set == 2
    assert await _domains(sessionmaker) == {
        VARIETY: ("technics", "mind"),
        BEER_PATH: (None, None),
        "Library/Book.md": ("philosophy", None),
    }

    # Unchanged: nothing written.
    assert (await _pass(sessionmaker, vault)).domains_set == 0

    # A domain removed and one changed, with the files untouched.
    vault.domains[VARIETY] = ("technics", None)
    del vault.domains["Library/Book.md"]
    vault.domains[BEER_PATH] = ("politics", "art")
    result = await _pass(sessionmaker, vault)
    assert result.domains_set == 3
    assert await _domains(sessionmaker) == {
        VARIETY: ("technics", None),
        BEER_PATH: ("politics", "art"),
        "Library/Book.md": (None, None),
    }


async def test_a_note_the_graph_did_not_report_keeps_its_domains(sessionmaker):
    await _seed(sessionmaker)
    vault = _lens_vault()
    vault.domains[BEER_PATH] = ("politics", None)
    vault.domains[VARIETY] = ("mind", None)
    await _pass(sessionmaker, vault)

    vault.graph = Graph(
        nodes=[
            GraphNode(
                path=VARIETY, title="Requisite variety", note_class="lens", lens_kind="concept",
                aliases=(), tags=(), summary=None, chars=len(ASHBY), domain="art",
            )
        ],
        edges=[],
        truncated=True,
    )
    vault.notes[BEER_PATH] = ("lens", BEER + "\nEdited.\n")
    result = await _pass(sessionmaker, vault)
    assert result.domains_set == 1
    assert await _domains(sessionmaker) == {VARIETY: ("art", None), BEER_PATH: ("politics", None)}


async def test_no_graph_leaves_domains_alone(sessionmaker):
    from app.vault import errors
    from app.vault.errors import VaultError

    await _seed(sessionmaker)
    vault = _lens_vault()
    vault.domains[VARIETY] = ("mind", "art")
    await _pass(sessionmaker, vault)
    vault.graph_error = VaultError(errors.NOT_FOUND)
    vault.domains[VARIETY] = ("religion", None)
    result = await _pass(sessionmaker, vault)
    assert result.domains_set == 0
    assert (await _domains(sessionmaker))[VARIETY] == ("mind", "art")
