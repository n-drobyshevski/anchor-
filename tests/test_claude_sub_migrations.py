"""The Claude subscription route's four revisions:

- c7e2a9d4f1b6: spend_ledger.cost_source gains 'subscription';
- e4b8c1f6a3d9: llm_model_override.role gains 'research';
- a9d3f7c2e5b1: subscription_rate_limit and its debug view;
- f2c6a8e1d4b7: llm_model_override.role gains 'deep'.

Same scratch database fixture and "upgrade, poke it, downgrade, poke it
again" shape as tests/test_llm_model_override_migration.py.
"""

from __future__ import annotations

import pytest

from tests.test_claude_write_folders_migration import _columns
from tests.test_vault_notes_migration import _alembic, _run, scratch_database  # noqa: F401

COST_BEFORE, COST_AFTER = "b3d9f1a7c5e2", "c7e2a9d4f1b6"
ROLE_AFTER = "e4b8c1f6a3d9"
LIMIT_AFTER = "a9d3f7c2e5b1"
DEEP_AFTER = "f2c6a8e1d4b7"

LEDGER = (
    "INSERT INTO spend_ledger (local_date, category, usd_cost, cost_source) "
    "VALUES ('2026-12-11', 'research', 0, '{source}')"
)
LIMIT = (
    "INSERT INTO subscription_rate_limit "
    "(rate_limit_type, status, utilization, observed_at) "
    "VALUES ('five_hour', '{status}', {utilization}, now())"
)


def test_the_ledger_takes_subscription_rows_and_gives_them_back(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", COST_BEFORE)
    with pytest.raises(Exception, match="ck_spend_ledger_cost_source"):
        _run(scratch_database, LEDGER.format(source="subscription"))

    _alembic(scratch_database, "upgrade", COST_AFTER)
    _run(scratch_database, LEDGER.format(source="subscription"))
    with pytest.raises(Exception, match="ck_spend_ledger_cost_source"):
        _run(scratch_database, LEDGER.format(source="nonsense"))

    # Down: the row stays (its zero cost is still true), unlabelled.
    _alembic(scratch_database, "downgrade", COST_BEFORE)
    rows = _run(scratch_database, "SELECT cost_source FROM spend_ledger")
    assert [r["cost_source"] for r in rows] == [None]
    _alembic(scratch_database, "upgrade", "head")


def test_the_research_role_comes_and_goes(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", COST_AFTER)
    insert = "INSERT INTO llm_model_override (role, model) VALUES ('research', 'claude-sub/sonnet')"
    with pytest.raises(Exception, match="ck_llm_model_override_role"):
        _run(scratch_database, insert)

    _alembic(scratch_database, "upgrade", ROLE_AFTER)
    _run(scratch_database, insert)

    # Down: the research row goes, or the narrower CHECK would refuse it.
    _alembic(scratch_database, "downgrade", COST_AFTER)
    rows = _run(scratch_database, "SELECT role FROM llm_model_override")
    assert rows == []
    _alembic(scratch_database, "upgrade", "head")


def test_the_rate_limit_table_and_view_round_trip(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", LIMIT_AFTER)
    columns = ["rate_limit_type", "status", "utilization", "resets_at", "overage_status", "observed_at"]
    assert _columns(scratch_database, "public", "subscription_rate_limit") == columns
    # Numbers and times only, so the debug view shows all of it.
    assert _columns(scratch_database, "debug", "subscription_rate_limit") == columns

    _run(scratch_database, LIMIT.format(status="allowed_warning", utilization=81.5))
    rows = _run(scratch_database, "SELECT status, utilization FROM debug.subscription_rate_limit")
    assert [(r["status"], float(r["utilization"])) for r in rows] == [("allowed_warning", 81.5)]
    with pytest.raises(Exception, match="ck_subscription_rate_limit_status"):
        _run(scratch_database, LIMIT.format(status="maybe", utilization=1).replace("five_hour", "seven_day"))
    with pytest.raises(Exception, match="ck_subscription_rate_limit_utilization"):
        _run(scratch_database, LIMIT.format(status="allowed", utilization=101).replace("five_hour", "seven_day"))

    _alembic(scratch_database, "downgrade", ROLE_AFTER)
    assert _columns(scratch_database, "public", "subscription_rate_limit") == []
    assert _columns(scratch_database, "debug", "subscription_rate_limit") == []
    _alembic(scratch_database, "upgrade", "head")
    assert _columns(scratch_database, "public", "subscription_rate_limit") == columns


def test_the_deep_role_comes_and_goes(scratch_database):  # noqa: F811
    _alembic(scratch_database, "upgrade", LIMIT_AFTER)
    insert = "INSERT INTO llm_model_override (role, model) VALUES ('deep', 'claude-sub/sonnet')"
    with pytest.raises(Exception, match="ck_llm_model_override_role"):
        _run(scratch_database, insert)

    _alembic(scratch_database, "upgrade", DEEP_AFTER)
    _run(scratch_database, insert)
    _run(
        scratch_database,
        "INSERT INTO llm_model_override (role, model) VALUES ('research', 'claude-sub/sonnet')",
    )

    # Down: the deep row goes, or the narrower CHECK would refuse it; the
    # research row stays.
    _alembic(scratch_database, "downgrade", LIMIT_AFTER)
    rows = _run(scratch_database, "SELECT role FROM llm_model_override")
    assert [r["role"] for r in rows] == ["research"]
    _alembic(scratch_database, "upgrade", "head")
