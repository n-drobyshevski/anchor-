"""e1a7c3f9b2d4: vault_status.claude_unlimited_until (a lift of Claude's
write caps). Same round trip as test_claude_counters_reset_migration.py.
"""

from __future__ import annotations

from tests.test_claude_write_folders_migration import _columns
from tests.test_vault_notes_migration import _alembic, _run, scratch_database  # noqa: F401

BEFORE = "c8f2a6d4e1b9"
AFTER = "e1a7c3f9b2d4"


def test_column_round_trip(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", AFTER)
    _run(scratch_database, "INSERT INTO vault_status (id) VALUES (1)")
    rows = _run(scratch_database, "SELECT claude_unlimited_until FROM vault_status")
    assert [dict(r) for r in rows] == [{"claude_unlimited_until": None}]

    _alembic(scratch_database, "downgrade", BEFORE)
    assert "claude_unlimited_until" not in _columns(scratch_database, "public", "vault_status")
    _alembic(scratch_database, "upgrade", "head")
