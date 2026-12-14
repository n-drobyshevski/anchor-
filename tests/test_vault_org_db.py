"""a6c1e9d4b7f2: typed links and domains in the database (anchor-vault-org-plan.md section 3).

- `note_link.type` defaults to `link` and takes only the five words;
  `vault_file.domain`/`domain2` take only the six domains, or nothing.
- `lens.graph()` returns each edge's `type` and `lens.notes()` each
  note's `domain` and `domain2`, after every column they had before, in
  the same order, and each call still leaves its `lens_read` row --
  run as `anchor_lens` itself, as tests/test_lens_db.py does.
- `debug.note_link` gains `type`; `debug.vault_file` does not gain the
  domains (a note's own label, tests/test_debug_views.py). `anchor_lens`
  still sees nothing outside its functions.
- The migration round-trips: the downgrade restores e4c7a2d9b1f3's
  functions, their grants and the views as they were.

All notes are synthetic.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db.models import LensNote, NoteLink, VaultFile
from tests.test_claude_write_folders_migration import _columns
from tests.test_vault_notes_migration import (  # noqa: F401
    _alembic,
    _run,
    scratch_database,
)

BEFORE = "f3a8c1d6b2e4"
AFTER = "a6c1e9d4b7f2"

NOTES_COLUMNS_BEFORE = ["id", "kind", "title", "summary", "body", "chars", "updated_at"]
GRAPH_COLUMNS_BEFORE = ["src_title", "dst_title", "unresolved"]


async def _seed(sessionmaker) -> dict[str, int]:
    async with sessionmaker() as session:
        files = {
            "Variety": VaultFile(
                path="Lens/Variety.md", role="note", note_class="knowledge", domain="technics", domain2="mind"
            ),
            "Beer": VaultFile(path="Lens/Beer.md", role="note", note_class="knowledge", domain="politics"),
            "CCRU": VaultFile(path="Library/CCRU.md", role="note", note_class="knowledge", domain="art"),
        }
        session.add_all(files.values())
        await session.flush()
        ids = {name: row.id for name, row in files.items()}
        session.add_all(
            [
                LensNote(
                    vault_file_id=ids["Variety"], kind="concept", title="Variety", summary=None,
                    body="Variety.", body_hash="a" * 64, chars=8,
                ),
                LensNote(
                    vault_file_id=ids["Beer"], kind="person", title="Beer", summary=None,
                    body="Beer.", body_hash="b" * 64, chars=5,
                ),
                NoteLink(src_file_id=ids["Variety"], dst_file_id=ids["Beer"]),
                NoteLink(src_file_id=ids["Variety"], dst_file_id=ids["Beer"], type="author"),
                NoteLink(src_file_id=ids["Variety"], unresolved_text="Dark room problem", type="answers"),
                NoteLink(src_file_id=ids["Beer"], outside=True, type="opposes"),
                NoteLink(src_file_id=ids["Beer"], dst_file_id=ids["CCRU"], type="extends"),
            ]
        )
        await session.commit()
    return ids


async def _as(sessionmaker, role: str, sql: str):
    async with sessionmaker() as session:
        await session.execute(text(f"set local role {role}"))
        result = await session.execute(text(sql))
        keys, rows = list(result.keys()), result.all()
        await session.commit()
        return keys, rows


async def test_graph_returns_each_edges_type_and_still_logs_the_read(sessionmaker):
    await _seed(sessionmaker)
    keys, rows = await _as(sessionmaker, "anchor_lens", "select * from lens.graph()")
    assert keys == [*GRAPH_COLUMNS_BEFORE, "type"]
    assert [tuple(r) for r in rows] == [
        ("Variety", "Beer", None, "author"),
        ("Variety", "Beer", None, "link"),
        ("Variety", None, "Dark room problem", "answers"),
    ]
    async with sessionmaker() as session:
        reads = (await session.execute(text("select fn, rows from lens_read order by id"))).all()
    assert [tuple(r) for r in reads] == [("graph", 3)]


async def test_notes_return_domains_after_the_old_columns_and_still_log_the_read(sessionmaker):
    await _seed(sessionmaker)
    keys, rows = await _as(sessionmaker, "anchor_lens", "select * from lens.notes()")
    assert keys == [*NOTES_COLUMNS_BEFORE, "domain", "domain2"]
    assert [(r.title, r.domain, r.domain2) for r in rows] == [("Beer", "politics", None), ("Variety", "technics", "mind")]
    async with sessionmaker() as session:
        reads = (await session.execute(text("select fn, rows from lens_read order by id"))).all()
    assert [tuple(r) for r in reads] == [("notes", 2)]


async def test_the_new_functions_keep_their_grants(sessionmaker):
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                text(
                    "select p.proname, p.prosecdef, has_function_privilege('anchor_lens', p.oid, 'EXECUTE'), "
                    "has_function_privilege('anchor_debug', p.oid, 'EXECUTE'), "
                    "has_function_privilege('public', p.oid, 'EXECUTE') "
                    "from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
                    "where n.nspname = 'lens' and p.proname in ('notes', 'graph') order by p.proname"
                )
            )
        ).all()
    assert [tuple(r) for r in rows] == [("graph", True, True, False, False), ("notes", True, True, False, False)]


async def test_note_link_type_defaults_to_link_and_is_closed(sessionmaker):
    ids = await _seed(sessionmaker)
    async with sessionmaker() as session:
        await session.execute(
            text("insert into note_link (src_file_id, unresolved_text) values (:id, 'x')"), {"id": ids["CCRU"]}
        )
        await session.commit()
        kinds = (await session.execute(text("select type from note_link where unresolved_text = 'x'"))).scalars().all()
    assert kinds == ["link"]
    for bad in ("related", "Author", ""):
        async with sessionmaker() as session:
            session.add(NoteLink(src_file_id=ids["CCRU"], unresolved_text="y", type=bad))
            with pytest.raises(IntegrityError, match="ck_note_link_type"):
                await session.commit()


@pytest.mark.parametrize("column", ["domain", "domain2"])
async def test_vault_file_domains_are_closed(sessionmaker, column):
    for bad in ("physics", "Mind", " art"):
        async with sessionmaker() as session:
            session.add(VaultFile(path=f"Library/{bad}.md", role="note", note_class="knowledge", **{column: bad}))
            with pytest.raises(IntegrityError, match=f"ck_vault_file_{column}"):
                await session.commit()


async def test_debug_link_view_carries_the_type_and_not_the_domains(sessionmaker):
    await _seed(sessionmaker)
    _keys, rows = await _as(sessionmaker, "anchor_debug", "select type from debug.note_link order by id")
    assert [r.type for r in rows] == ["link", "author", "answers", "opposes", "extends"]
    _keys, dumped = await _as(sessionmaker, "anchor_debug", "select * from debug.note_link")
    assert "Dark room problem" not in repr(dumped)
    keys, dumped = await _as(sessionmaker, "anchor_debug", "select * from debug.vault_file")
    assert len(dumped) == 3
    assert not {"domain", "domain2"} & set(keys)
    for domain in ("technics", "mind", "politics", "art"):
        assert f"'{domain}'" not in repr(dumped)


@pytest.mark.parametrize("table", ["public.note_link", "public.vault_file", "debug.note_link", "debug.vault_file"])
async def test_lens_role_still_selects_nothing_else(sessionmaker, table):
    from sqlalchemy.exc import ProgrammingError

    async with sessionmaker() as session:
        await session.execute(text("set local role anchor_lens"))
        with pytest.raises(ProgrammingError, match="permission denied"):
            await session.execute(text(f"select * from {table}"))


# --- the migration itself ------------------------------------------------------------


def _function_result(url: str, name: str) -> str:
    rows = _run(
        url,
        "SELECT pg_get_function_result(p.oid) AS result FROM pg_proc p "
        f"JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'lens' AND p.proname = '{name}'",
    )
    return rows[0]["result"]


def _grants(url: str) -> list[tuple]:
    rows = _run(
        url,
        "SELECT p.proname, p.prosecdef, array_to_string(p.proconfig, ',') AS config, "
        "has_function_privilege('anchor_lens', p.oid, 'EXECUTE') AS lens, "
        "has_function_privilege('public', p.oid, 'EXECUTE') AS public "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'lens' AND p.proname IN ('notes', 'graph') ORDER BY p.proname",
    )
    return [tuple(r.values()) for r in rows]


def _debug_select(url: str, view: str) -> bool:
    rows = _run(url, f"SELECT has_table_privilege('anchor_debug', 'debug.{view}', 'SELECT') AS ok")
    return rows[0]["ok"]


def test_migration_round_trip(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", BEFORE)
    notes_before = _function_result(scratch_database, "notes")
    graph_before = _function_result(scratch_database, "graph")
    grants_before = _grants(scratch_database)
    views_before = {v: _columns(scratch_database, "debug", v) for v in ("note_link", "vault_file")}

    _alembic(scratch_database, "upgrade", AFTER)
    assert _columns(scratch_database, "public", "note_link")[-1] == "type"
    assert _columns(scratch_database, "public", "vault_file")[-2:] == ["domain", "domain2"]
    assert _columns(scratch_database, "debug", "note_link") == views_before["note_link"] + ["type"]
    assert _columns(scratch_database, "debug", "vault_file") == views_before["vault_file"]
    assert _function_result(scratch_database, "notes") == notes_before[: -1] + ", domain text, domain2 text)"
    assert _function_result(scratch_database, "graph") == graph_before[: -1] + ", type text)"
    assert _grants(scratch_database) == grants_before
    # A link stored before the upgrade reads as a body link.
    _run(
        scratch_database,
        "INSERT INTO vault_file (path, role, note_class) VALUES ('Library/A.md', 'note', 'knowledge')",
        "INSERT INTO note_link (src_file_id, unresolved_text) SELECT id, 'x' FROM vault_file",
    )
    assert [r["type"] for r in _run(scratch_database, "SELECT type FROM note_link")] == ["link"]
    _run(scratch_database, "UPDATE vault_file SET domain = 'mind', domain2 = 'art'")
    _run(scratch_database, "INSERT INTO note_link (src_file_id, unresolved_text, type) SELECT id, 'x', 'author' FROM vault_file")

    _alembic(scratch_database, "downgrade", BEFORE)
    assert "type" not in _columns(scratch_database, "public", "note_link")
    assert not {"domain", "domain2"} & set(_columns(scratch_database, "public", "vault_file"))
    assert {v: _columns(scratch_database, "debug", v) for v in views_before} == views_before
    assert all(_debug_select(scratch_database, v) for v in views_before)
    assert _function_result(scratch_database, "notes") == notes_before
    assert _function_result(scratch_database, "graph") == graph_before
    assert _grants(scratch_database) == grants_before
    assert len(_run(scratch_database, "SELECT id FROM note_link")) == 2

    _alembic(scratch_database, "upgrade", "head")
