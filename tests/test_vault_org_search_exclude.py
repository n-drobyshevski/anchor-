"""V4: raw transcripts leave `search_library` (anchor-vault-org-plan.md section 8).

`search_exclude` in `Anchor/settings.md` names folders (inside
`knowledge_folders`; vaultd's own tests pin that rule) whose notes
vaultd's manifest marks `searchable: false`. Pinned here, on the bot:

- the client reads the flag, and an entry without it -- every entry
  from a vaultd that predates the key -- is searchable; anything but a
  boolean on a note entry is refused;
- the sync pass stores it on `vault_file.searchable`, with the chunks
  when a note is indexed and for unchanged notes when the settings move;
  the chunks are still stored (consent and /delete as before);
- `search_library`, `search_library_rows` and `search` never return an
  excluded chunk, even when it ranks first, and the exclusion sits before
  LIMIT, so it never costs a searchable chunk its slot; the lexeme floor
  still applies;
- the connector's `search_library` skips them and `get_note` still reads
  them by path;
- migration d7b3e1f9a4c2 round-trips, and `debug.vault_file` gains the
  boolean and nothing else.

Every note here is synthetic.
"""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select, text, update

from app.db.models import NoteChunkKnowledge, UserState, VaultFile
from app.vault import errors, notes_knowledge
from app.vault._chunks import Chunk
from app.vault.client import VaultClient
from app.vault.errors import VaultError
from claude_helpers import World, settings
from tests.claude_write_fake import FakeKnowledgeVault
from tests.test_claude_write_folders_migration import _columns
from tests.test_lens_sync import _pass
from tests.test_lens_sync import _seed as _seed_user
from tests.test_vault_notes_migration import (  # noqa: F401
    _alembic,
    _run,
    scratch_database,
)
from tests.vault_fake import FakeVault
from vault_stub import TOKEN, start_stub

BEFORE = "a6c1e9d4b7f2"
AFTER = "d7b3e1f9a4c2"

QUERY = "гиперстишн ускорение"
LIBRARY = "Library/CCRU.md"
VIDEO = "Videos/Talk.md"


async def _seed(sessionmaker, chunks: dict[str, list[Chunk]], *, excluded=(VIDEO,)) -> dict[str, int]:
    """Notes consent on, one knowledge `vault_file` per path with its
    chunks; the paths in `excluded` are not searchable."""
    async with sessionmaker() as session:
        if (await session.get(UserState, 1)) is None:
            session.add(UserState(id=1, chat_id=555, notes_consent=True))
        else:
            await session.execute(update(UserState).values(notes_consent=True))
        ids = {}
        for path, file_chunks in chunks.items():
            row = VaultFile(
                path=path, role="note", note_class="knowledge", disk_sha256="f" * 64,
                searchable=path not in excluded,
            )
            session.add(row)
            await session.flush()
            await notes_knowledge.replace_chunks(session, row.id, file_chunks)
            ids[path] = row.id
        await session.commit()
    return ids


# --- the access module ---------------------------------------------------------------


async def test_excluded_chunks_are_never_returned_even_when_they_rank_first(sessionmaker):
    await _seed(
        sessionmaker,
        {
            # Ranks far above the library chunk: every query word, many times.
            VIDEO: [Chunk("Talk", "Гиперстишн ускорение " * 10)],
            LIBRARY: [Chunk("CCRU", "Гиперстишн и ускорение.")],
        },
    )
    async with sessionmaker() as session:
        assert await notes_knowledge.search_library(session, QUERY) == ["«CCRU»: Гиперстишн и ускорение."]
        rows = await notes_knowledge.search_library_rows(session, QUERY)
        assert [(r.path, r.heading) for r in rows] == [(LIBRARY, "CCRU")]
        assert await notes_knowledge.search(session, QUERY, 5) == ["«CCRU»: Гиперстишн и ускорение."]
        # Still chunked and indexed: nothing about consent or deletion changed.
        stored = (await session.execute(select(func.count()).select_from(NoteChunkKnowledge))).scalar_one()
        assert stored == 2


async def test_the_exclusion_is_before_the_limit(sessionmaker):
    """More excluded chunks than LIBRARY_MAX_CHUNKS outrank every
    searchable one: if the exclusion ran after the limit (a pool, then a
    filter), nothing would come back."""
    decoys = [Chunk(f"D{i}", "гиперстишн ускорение " * 20 + str(i)) for i in range(60)]
    valid = [Chunk(f"V{i}", f"гиперстишн и ускорение {i}") for i in range(3)]
    await _seed(sessionmaker, {VIDEO: decoys, LIBRARY: valid})
    async with sessionmaker() as session:
        found = await notes_knowledge.search_library(session, QUERY)
        rows = await notes_knowledge.search_library_rows(session, QUERY)
    assert sorted(found) == sorted(f"«V{i}»: гиперстишн и ускорение {i}" for i in range(3))
    assert {r.path for r in rows} == {LIBRARY} and len(rows) == 3


async def test_the_lexeme_floor_still_applies(sessionmaker):
    await _seed(
        sessionmaker,
        {
            VIDEO: [Chunk("Talk", "гиперстишн ускорение данные")],
            LIBRARY: [
                # One query lexeme only: below LIBRARY_MIN_MATCHED.
                Chunk("One", "гиперстишн " * 10),
                Chunk("Two", "гиперстишн и ускорение"),
            ],
        },
    )
    async with sessionmaker() as session:
        assert await notes_knowledge.search_library(session, QUERY) == ["«Two»: гиперстишн и ускорение"]
        assert [r.heading for r in await notes_knowledge.search_library_rows(session, QUERY)] == ["Two"]


async def test_a_note_back_in_search_is_found_again(sessionmaker):
    ids = await _seed(sessionmaker, {VIDEO: [Chunk("Talk", "Гиперстишн и ускорение.")]})
    async with sessionmaker() as session:
        assert await notes_knowledge.search_library(session, QUERY) == []
        await session.execute(update(VaultFile).where(VaultFile.id == ids[VIDEO]).values(searchable=True))
        await session.commit()
        assert await notes_knowledge.search_library(session, QUERY) == ["«Talk»: Гиперстишн и ускорение."]


# --- the client ----------------------------------------------------------------------

SUMMARY = {"conflict": 0, "legacy_read": 0, "unknown_value": 0, "settings": "valid"}
NOTE = {"path": VIDEO, "sha256": "a" * 64, "size": 10, "scope": "note", "class": "knowledge"}
FACT = {"path": "Anchor/Memory/0001-abcdef.md", "sha256": "a" * 64, "size": 10, "scope": "anchor"}


@pytest.fixture
async def stub():
    stub, server = await start_stub()
    yield stub
    await server.close()


async def test_the_client_reads_the_flag_and_an_old_vaultd_reads_as_searchable(stub):
    stub.respond(
        "GET", "/v1/manifest", 200,
        {"files": [{**NOTE, "searchable": False}, {**NOTE, "path": LIBRARY}, FACT], "summary": SUMMARY},
    )
    manifest = await VaultClient(stub.url, TOKEN).manifest()
    assert [(e.path, e.searchable) for e in manifest.entries] == [
        (VIDEO, False), (LIBRARY, True), (FACT["path"], True)
    ]
    stub.respond("GET", "/v1/manifest", 200, {"files": [{**NOTE, "searchable": True}], "summary": SUMMARY})
    assert (await VaultClient(stub.url, TOKEN).manifest()).entries[0].searchable is True


@pytest.mark.parametrize(
    "entry",
    [
        {**NOTE, "searchable": "false"},
        {**NOTE, "searchable": 0},
        {**NOTE, "searchable": None},
        {**FACT, "searchable": False},
    ],
)
async def test_a_bad_flag_is_refused(stub, entry):
    stub.respond("GET", "/v1/manifest", 200, {"files": [entry], "summary": SUMMARY})
    with pytest.raises(VaultError) as exc:
        await VaultClient(stub.url, TOKEN).manifest()
    assert exc.value.code == errors.BAD_RESPONSE


# --- the sync pass -------------------------------------------------------------------


async def _flags(sessionmaker) -> dict[str, bool]:
    async with sessionmaker() as session:
        rows = await session.execute(select(VaultFile.path, VaultFile.searchable).where(VaultFile.role == "note"))
        return dict(rows.all())


async def test_the_sync_pass_stores_the_manifest_flag(sessionmaker):
    await _seed_user(sessionmaker)
    vault = FakeVault()
    vault.notes[LIBRARY] = ("knowledge", "# CCRU\n\nГиперстишн и ускорение.\n")
    vault.notes[VIDEO] = ("knowledge", "# Talk\n\nГиперстишн и ускорение, расшифровка.\n")
    vault.unsearchable.add(VIDEO)
    result = await _pass(sessionmaker, vault)
    assert result.indexed == 2
    assert await _flags(sessionmaker) == {LIBRARY: True, VIDEO: False}
    async with sessionmaker() as session:
        # Indexed all the same; only the search leaves it out.
        stored = (await session.execute(select(func.count()).select_from(NoteChunkKnowledge))).scalar_one()
        assert stored >= 2
        assert [r.path for r in await notes_knowledge.search_library_rows(session, QUERY)] == [LIBRARY]

    # The settings move (no note changes): the flag follows, nothing is re-fetched.
    vault.unsearchable = {LIBRARY}
    result = await _pass(sessionmaker, vault)
    assert (result.indexed, result.searchable_set) == (0, 2)
    assert await _flags(sessionmaker) == {LIBRARY: False, VIDEO: True}
    # Unchanged: nothing written.
    assert (await _pass(sessionmaker, vault)).searchable_set == 0


# --- the connector -------------------------------------------------------------------


async def _connector(sessionmaker):
    world = World(sessionmaker, settings(VAULT_KNOWLEDGE_ENABLED=True))
    await world.seed()
    vault = FakeKnowledgeVault()
    world.app["vault_client_factory"] = lambda _settings, _v=vault: _v
    return world, vault


async def _call(world, client, token, name, arguments) -> dict:
    resp = await world.mcp(client, token, "tools/call", {"name": name, "arguments": arguments})
    assert resp.status == 200, await resp.text()
    return (await resp.json())["result"]


async def test_the_connector_skips_them_and_get_note_still_reads_them(sessionmaker):
    world, vault = await _connector(sessionmaker)
    await _seed(
        sessionmaker,
        {
            VIDEO: [Chunk("Talk", "Гиперстишн ускорение " * 10)],
            LIBRARY: [Chunk("CCRU", "Гиперстишн и ускорение.")],
        },
    )
    vault.files[VIDEO] = "Расшифровка."
    async with TestClient(TestServer(world.app)) as client:
        tokens = await world.connect(client)
        await world.command("/claude library on")
        plain = await _call(world, client, tokens["access_token"], "search_library", {"query": QUERY})
        assert plain["content"][0]["text"] == "«CCRU»: Гиперстишн и ускорение."

        await world.command("/claude library write on")
        with_write = await _call(world, client, tokens["access_token"], "search_library", {"query": QUERY})
        assert VIDEO not in json.dumps(with_write)
        assert json.loads(with_write["content"][0]["text"])["path"] == LIBRARY

        note = await _call(world, client, tokens["access_token"], "get_note", {"path": VIDEO})
        assert note["isError"] is False
        assert json.loads(note["content"][0]["text"])["body"] == "Расшифровка."


# --- the schema ----------------------------------------------------------------------


async def test_the_column_defaults_to_searchable(sessionmaker):
    async with sessionmaker() as session:
        await session.execute(
            text("insert into vault_file (path, role, note_class) values ('Library/A.md', 'note', 'knowledge')")
        )
        await session.commit()
        assert (await session.execute(text("select searchable from vault_file"))).scalar_one() is True


async def test_the_debug_view_carries_the_boolean_only(sessionmaker):
    await _seed(sessionmaker, {VIDEO: [Chunk("Talk", "x")], LIBRARY: [Chunk("CCRU", "y")]})
    async with sessionmaker() as session:
        await session.execute(text("set local role anchor_debug"))
        result = await session.execute(text("select * from debug.vault_file order by id"))
        keys, rows = list(result.keys()), result.all()
        await session.commit()
    assert "searchable" in keys and not {"path", "domain", "domain2"} & set(keys)
    assert [row.searchable for row in rows] == [False, True]
    assert "Videos" not in repr(rows)


def test_migration_round_trip(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", BEFORE)
    view_before = _columns(scratch_database, "debug", "vault_file")
    _run(
        scratch_database,
        "INSERT INTO vault_file (path, role, note_class) VALUES ('Videos/A.md', 'note', 'knowledge')",
    )

    _alembic(scratch_database, "upgrade", AFTER)
    assert _columns(scratch_database, "public", "vault_file")[-1] == "searchable"
    assert _columns(scratch_database, "debug", "vault_file") == view_before + ["searchable"]
    # A row from before the upgrade is searchable.
    assert [r["searchable"] for r in _run(scratch_database, "SELECT searchable FROM vault_file")] == [True]
    _run(scratch_database, "UPDATE vault_file SET searchable = false")
    assert _run(
        scratch_database, "SELECT has_table_privilege('anchor_debug', 'debug.vault_file', 'SELECT') AS ok"
    )[0]["ok"]

    _alembic(scratch_database, "downgrade", BEFORE)
    assert "searchable" not in _columns(scratch_database, "public", "vault_file")
    assert _columns(scratch_database, "debug", "vault_file") == view_before
    assert _run(
        scratch_database, "SELECT has_table_privilege('anchor_debug', 'debug.vault_file', 'SELECT') AS ok"
    )[0]["ok"]
    assert len(_run(scratch_database, "SELECT id FROM vault_file")) == 1

    _alembic(scratch_database, "upgrade", "head")


def test_the_tool_description_says_raw_material_is_left_out():
    from app.core import grants
    from app.web import mcp_core

    (tool,) = mcp_core.tools_for([grants.LIBRARY_SCOPE])
    assert "keeps out of search" in tool["description"]
