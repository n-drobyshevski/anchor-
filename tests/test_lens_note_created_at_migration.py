"""f3a8c1d6b2e4 adds `lens_note.created_at`, when a lens note's row (and
its id) was made.

The upgrade gives every existing row its `updated_at` (the latest it can
have been made) and `debug.lens_note` the column; a new row defaults to
now. The downgrade drops both and keeps the view's grant. Runs on its
own throwaway database, like the other migration tests. Synthetic rows.
"""

from __future__ import annotations

from tests.test_vault_notes_migration import (  # noqa: F401
    _alembic,
    _run,
    scratch_database,
)

BEFORE = "e1a7c3f9b2d4"
AFTER = "f3a8c1d6b2e4"
NOTE = (
    "INSERT INTO vault_file (id, path, role, note_class) VALUES (1, 'Lens/A.md', 'note', 'knowledge')",
    (
        "INSERT INTO lens_note (id, vault_file_id, kind, title, body, body_hash, chars, updated_at) "
        "VALUES (1, 1, 'concept', 'A', '', 'h', 0, '2026-10-01T12:00:00Z')"
    ),
)


def _view_columns(db) -> set[str]:
    return {
        r["column_name"]
        for r in _run(
            db,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'debug' AND table_name = 'lens_note'",
        )
    }


def test_created_at_round_trips(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", BEFORE)
    _run(scratch_database, *NOTE)

    _alembic(scratch_database, "upgrade", AFTER)
    row = _run(scratch_database, "SELECT created_at = updated_at AS same FROM lens_note")[0]
    assert row["same"] is True
    assert "created_at" in _view_columns(scratch_database)
    _run(
        scratch_database,
        "INSERT INTO vault_file (id, path, role, note_class) VALUES (2, 'Lens/B.md', 'note', 'knowledge')",
        "INSERT INTO lens_note (id, vault_file_id, kind, title, body, body_hash, chars) "
        "VALUES (2, 2, 'concept', 'B', '', 'h', 0)",
    )
    fresh = _run(scratch_database, "SELECT created_at > updated_at - interval '1 minute' AS ok FROM lens_note WHERE id = 2")
    assert fresh[0]["ok"] is True

    _alembic(scratch_database, "downgrade", BEFORE)
    assert "created_at" not in _view_columns(scratch_database)
    assert "alias_count" in _view_columns(scratch_database)
    assert not _run(
        scratch_database,
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'lens_note' AND column_name = 'created_at'",
    )
    grants = _run(
        scratch_database,
        "SELECT has_table_privilege('anchor_debug', 'debug.lens_note', 'select') AS ok",
    )
    assert grants[0]["ok"] is True
    _alembic(scratch_database, "upgrade", "head")
