"""b7e3d9a2c5f1 creates `packet_site`, `site_suggest` and `packet_candidate`
(app/core/packets.py, docs/decisions.md "Packet sites the owner approves").

The upgrade makes the three tables with their CHECKs, the SET NULL from
a run to its candidates, and three debug views that show ids, statuses,
counts and times only -- never a domain, a packet or a why. The
downgrade drops views and tables. Runs on its own throwaway database,
like the other migration tests; every domain is synthetic.
"""

from __future__ import annotations

import pytest

from tests.test_vault_notes_migration import _alembic, _run, scratch_database  # noqa: F401

BEFORE = "f3a8c1d6b2e4"
AFTER = "b7e3d9a2c5f1"
TABLES = ("packet_site", "site_suggest", "packet_candidate")


def _columns(url: str, schema: str, table: str) -> list[str]:
    rows = _run(
        url,
        "SELECT column_name FROM information_schema.columns "
        f"WHERE table_schema = '{schema}' AND table_name = '{table}' ORDER BY ordinal_position",
    )
    return [r["column_name"] for r in rows]


def test_the_tables_their_constraints_and_the_views_round_trip(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", BEFORE)
    assert all(_columns(scratch_database, "public", t) == [] for t in TABLES)
    _alembic(scratch_database, "upgrade", AFTER)

    _run(scratch_database, "INSERT INTO packet_site (packet, domain, action) VALUES ('forums', 'board.example', 'add')")
    for bad in (
        "('lens', 'a.example', 'add')",
        "('forums', 'b.example', 'keep')",
        "('forums', 'x', 'add')",
    ):
        with pytest.raises(Exception, match="ck_packet_site"):
            _run(scratch_database, f"INSERT INTO packet_site (packet, domain, action) VALUES {bad}")
    with pytest.raises(Exception, match="uq_packet_site_packet_domain"):
        _run(scratch_database, "INSERT INTO packet_site (packet, domain, action) VALUES ('forums', 'board.example', 'remove')")

    run_id = _run(
        scratch_database,
        "INSERT INTO site_suggest (packet, local_date) VALUES ('ref', '2026-12-11') RETURNING id",
    )[0]["id"]
    row = _run(scratch_database, f"SELECT status, usd_cost FROM site_suggest WHERE id = {run_id}")[0]
    assert (row["status"], float(row["usd_cost"])) == ("queued", 0.0)
    with pytest.raises(Exception, match="ck_site_suggest"):
        _run(scratch_database, f"UPDATE site_suggest SET status = 'sent' WHERE id = {run_id}")
    with pytest.raises(Exception, match="ck_site_suggest_sent"):
        _run(scratch_database, f"UPDATE site_suggest SET message_id = 5 WHERE id = {run_id}")

    _run(
        scratch_database,
        "INSERT INTO packet_candidate (packet, domain, origin, why, epoch, suggest_id) "
        f"VALUES ('ref', 'wiki.example', 'suggested', 'справочник', 'abcdef', {run_id})",
    )
    candidate = _run(scratch_database, "SELECT status, seen_count, first_seen_at FROM packet_candidate")[0]
    assert candidate["status"] == "open" and candidate["seen_count"] == 1
    assert candidate["first_seen_at"] is not None
    for bad in ("origin = 'auto'", "status = 'gone'", "epoch = 'ABCDEF'", "seen_count = 0",
                "why = repeat('x', 121)", "status = 'added'"):
        with pytest.raises(Exception, match="ck_packet_candidate"):
            _run(scratch_database, f"UPDATE packet_candidate SET {bad}")
    # A run that goes leaves its candidates, unlinked.
    _run(scratch_database, f"DELETE FROM site_suggest WHERE id = {run_id}")
    assert _run(scratch_database, "SELECT suggest_id FROM packet_candidate")[0]["suggest_id"] is None

    # The debug views: no domain, no packet, no why, no epoch.
    views = {t: _columns(scratch_database, "debug", t) for t in TABLES}
    assert views["packet_site"] == ["id", "action", "created_at"]
    assert "packet" not in views["site_suggest"] and "message_id" not in views["site_suggest"]
    assert not {"packet", "domain", "why", "epoch"} & set(views["packet_candidate"])
    assert {"origin", "status", "seen_count"} <= set(views["packet_candidate"])

    _alembic(scratch_database, "downgrade", BEFORE)
    assert all(_columns(scratch_database, "public", t) == [] for t in TABLES)
    assert all(_columns(scratch_database, "debug", t) == [] for t in TABLES)
    _alembic(scratch_database, "upgrade", "head")
