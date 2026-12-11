"""d6a1f4c8b2e7 adds `study_job.auto`, the flag a web search chat started sets.

The upgrade adds a not-null boolean that defaults to false (every /web
job that exists reads as typed, so /web's quota counts them as before),
a CHECK tying the flag to `kind = 'web'`, and appends the flag to
`debug.study_job`; the view still hides `packet` and `query`. The
downgrade puts the view and the table back. Runs on its own throwaway
database, like the other migration tests.
"""

from __future__ import annotations

import pytest

from tests.test_vault_notes_migration import (  # noqa: F401
    _alembic,
    _run,
    scratch_database,
)

BEFORE = "b8e3d5a1c7f9"
AFTER = "d6a1f4c8b2e7"
SEED = (
    (
        "INSERT INTO study_job (id, kind, status, local_date, query) "
        "VALUES (1, 'web', 'done', '2026-10-18', 'вопрос')"
    ),
    "INSERT INTO study_job (id, kind, status, local_date) VALUES (2, 'read', 'done', '2026-10-18')",
)


def _columns(url: str, schema: str) -> list[str]:
    rows = _run(
        url,
        "SELECT column_name FROM information_schema.columns "
        f"WHERE table_schema = '{schema}' AND table_name = 'study_job' ORDER BY ordinal_position",
    )
    return [r["column_name"] for r in rows]


def test_jobs_read_as_typed_the_view_gains_the_flag_and_it_downgrades(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", BEFORE)
    _run(scratch_database, *SEED)
    _alembic(scratch_database, "upgrade", AFTER)
    rows = _run(scratch_database, "SELECT id, auto FROM study_job ORDER BY id")
    assert [(r["id"], r["auto"]) for r in rows] == [(1, False), (2, False)]
    assert _columns(scratch_database, "debug")[-2:] == ["manual", "auto"]
    assert not {"packet", "query"} & set(_columns(scratch_database, "debug"))

    # A web job can be auto; a read job cannot.
    _run(scratch_database, "UPDATE study_job SET auto = true WHERE id = 1")
    with pytest.raises(Exception, match="ck_study_job_auto"):
        _run(scratch_database, "UPDATE study_job SET auto = true WHERE id = 2")
    with pytest.raises(Exception, match="ck_study_job_auto"):
        _run(
            scratch_database,
            "INSERT INTO study_job (kind, status, local_date, packet, query, auto) "
            "VALUES ('study', 'queued', '2026-10-18', 'forums', 'тема', true)",
        )

    _alembic(scratch_database, "downgrade", BEFORE)
    assert "auto" not in _columns(scratch_database, "public")
    assert "auto" not in _columns(scratch_database, "debug")
    assert _columns(scratch_database, "debug")[-1] == "manual"
    assert _run(scratch_database, "SELECT count(*) AS n FROM study_job")[0]["n"] == 2
    _alembic(scratch_database, "upgrade", "head")
