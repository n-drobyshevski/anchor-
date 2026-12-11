"""b8e3d5a1c7f9 lets `study_job` and `study_card` carry the kind 'web'.

The upgrade widens both kind checks, so a /web job and its answer's
sentences can be stored; the kinds that existed keep working. The
downgrade deletes the web rows (the clip goes with its job) and narrows
both checks back. Runs on its own throwaway database, like the other
migration tests.
"""

from __future__ import annotations

import pytest

from tests.test_vault_notes_migration import (  # noqa: F401
    _alembic,
    _run,
    scratch_database,
)

BEFORE = "f2c6a8e1d4b7"
AFTER = "b8e3d5a1c7f9"
WEB_ROWS = (
    (
        "INSERT INTO study_job (id, kind, status, local_date, query) "
        "VALUES (2, 'web', 'done', '2026-10-18', 'вопрос')"
    ),
    "INSERT INTO study_clip (id, job_id, url, domain) VALUES (2, 2, 'https://example.org/b', 'example.org')",
    (
        "INSERT INTO study_card (id, job_id, clip_id, kind, text, quote, source_url, risk_model, "
        "risk_rules, risk_final) VALUES (2, 2, 2, 'web', 'Ответ.', 'a quote of the page', "
        "'https://example.org/b', 'low', 'low', 'low')"
    ),
)


def _count(url: str, table: str) -> int:
    return _run(url, f"SELECT count(*) AS n FROM {table}")[0]["n"]


def test_web_jobs_and_cards_are_stored_and_the_downgrade_removes_them(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", BEFORE)
    _run(
        scratch_database,
        "INSERT INTO study_job (id, kind, status, local_date) VALUES (1, 'read', 'done', '2026-10-18')",
    )
    with pytest.raises(Exception, match="ck_study_job_kind"):
        _run(scratch_database, WEB_ROWS[0])

    _alembic(scratch_database, "upgrade", AFTER)
    _run(scratch_database, *WEB_ROWS)
    assert _count(scratch_database, "study_job") == 2
    with pytest.raises(Exception, match="ck_study_job_kind"):
        _run(
            scratch_database,
            "INSERT INTO study_job (kind, status, local_date) VALUES ('other', 'queued', '2026-10-18')",
        )

    _alembic(scratch_database, "downgrade", BEFORE)
    assert [r["id"] for r in _run(scratch_database, "SELECT id FROM study_job")] == [1]
    assert _count(scratch_database, "study_clip") == 0
    assert _count(scratch_database, "study_card") == 0
    _run(
        scratch_database,
        "INSERT INTO study_clip (id, job_id, url, domain) VALUES (3, 1, 'https://example.org/c', 'example.org')",
    )
    with pytest.raises(Exception, match="ck_study_card_kind"):
        _run(
            scratch_database,
            "INSERT INTO study_card (job_id, clip_id, kind, text, quote, source_url, risk_model, "
            "risk_rules, risk_final) VALUES (1, 3, 'web', 'Ответ.', 'q', 'https://example.org/c', "
            "'low', 'low', 'low')",
        )
    _alembic(scratch_database, "upgrade", "head")
