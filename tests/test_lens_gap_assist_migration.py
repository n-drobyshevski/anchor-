"""c8f2a6d4e1b9 adds `lens_gap_draft` (L6a) and what an Echo write was for.

The upgrade creates the draft table with its checks and its one live
draft per gap, and gives `echo_changeset` a `purpose` (every existing
row reads `research`) and a draft id. The downgrade deletes the link
rows and the drafts and drops both. Runs on its own throwaway database,
like the other migration tests.
"""

from __future__ import annotations

import pytest

from tests.test_vault_notes_migration import (  # noqa: F401
    _alembic,
    _run,
    scratch_database,
)

BEFORE = "d6a1f4c8b2e7"
AFTER = "c8f2a6d4e1b9"
GAP = (
    "INSERT INTO lens_garden_run (id, iso_week, findings) VALUES (1, '2026-W40', '{}')",
    (
        "INSERT INTO lens_gap (id, garden_run_id, kind, note_ids, titles, detail, signature, recheck) "
        "VALUES (1, 1, 'link', '{1,2}', '{A,B}', '', repeat('0', 64), '{}')"
    ),
)


def test_the_draft_table_and_the_purpose_round_trip(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", BEFORE)
    _run(scratch_database, *GAP)
    _run(
        scratch_database,
        "INSERT INTO echo_changeset (id, vault_ref, lens_gap_id, created_at) VALUES (1, 'echo_a', 1, now())",
    )

    _alembic(scratch_database, "upgrade", AFTER)
    assert _run(scratch_database, "SELECT purpose FROM echo_changeset")[0]["purpose"] == "research"
    _run(
        scratch_database,
        "INSERT INTO lens_gap_draft (id, gap_id, kind, status, text, note_ids, note_shas, created_at) "
        "VALUES (1, 1, 'link', 'ready', 'строка', '{1,2}', '{a,b}', now())",
        "UPDATE echo_changeset SET confirmed_at = now()",
        "INSERT INTO echo_changeset (id, vault_ref, lens_gap_id, purpose, lens_gap_draft_id, created_at) "
        "VALUES (2, 'echo_b', 1, 'link', 1, now())",
    )
    with pytest.raises(Exception, match="ux_lens_gap_draft_live"):
        _run(
            scratch_database,
            "INSERT INTO lens_gap_draft (id, gap_id, kind, status, note_ids, note_shas, created_at) "
            "VALUES (2, 1, 'link', 'queued', '{1,2}', '{a,b}', now())",
        )
    with pytest.raises(Exception, match="ck_echo_changeset_purpose"):
        _run(
            scratch_database,
            "INSERT INTO echo_changeset (id, vault_ref, purpose, created_at) VALUES (3, 'echo_c', 'other', now())",
        )
    with pytest.raises(Exception, match="ck_lens_gap_draft_text"):
        _run(scratch_database, "UPDATE lens_gap_draft SET status = 'written'")

    _alembic(scratch_database, "downgrade", BEFORE)
    assert [r["vault_ref"] for r in _run(scratch_database, "SELECT vault_ref FROM echo_changeset")] == ["echo_a"]
    assert not _run(scratch_database, "SELECT 1 FROM information_schema.tables WHERE table_name = 'lens_gap_draft'")
    _alembic(scratch_database, "upgrade", "head")
