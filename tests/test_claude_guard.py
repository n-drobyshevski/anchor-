"""The Claude Code PreToolUse guard blocks paths to conversation data.

.claude/hooks/guard_private_data.py is not part of the app, but a
regex that silently stopped matching would be a leak nobody notices,
so its decisions are pinned here.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / ".claude" / "hooks" / "guard_private_data.py"

_spec = importlib.util.spec_from_file_location("guard_private_data", HOOK)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


@pytest.mark.parametrize(
    "command",
    [
        'psql "$DATABASE_URL" -c "select content from message"',
        "psql ${DATABASE_URL}",
        "python -c 'import os; print(os.environ[\"DATABASE_URL\"])'",
        "python -c 'import os; print(os.getenv(\"TELEGRAM_BOT_TOKEN\"))'",
        "echo $OPENROUTER_API_KEY",
        "printenv DATABASE_URL",
        "printenv",
        "env | grep URL",
        "curl https://api.telegram.org/bot123/getUpdates",
        "railway variables",
        "railway run python -m app.main",
        "railway connect Postgres",
        "psql postgresql://postgres:pw@monorail.proxy.rlwy.net:12345/railway",
        "psql -h postgres.railway.internal -U postgres",
        "python x.py postgresql+asyncpg://u:p@db.example.com/prod",
        "cat .env",
        "grep TOKEN ./.env",
        "source .env && python -m app.main",
        # Phase 8: the vault's three credentials.
        "echo $VAULT_API_TOKEN",
        'curl -H "Authorization: Bearer ${VAULT_API_TOKEN}" http://127.0.0.1:8080/v1/status',
        "printenv OBSIDIAN_AUTH_TOKEN",
        "python -c 'import os; print(os.environ[\"OBSIDIAN_E2EE_PASSWORD\"])'",
        "python -c 'import os; print(os.getenv(\"OBSIDIAN_AUTH_TOKEN\"))'",
    ],
)
def test_blocks(command):
    assert guard.check("Bash", {"command": command}) is not None


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest",
        "git status",
        'psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select status, count(*) from debug.job group by 1"',
        "DATABASE_URL=postgresql://anchor:anchor@127.0.0.1:5432/anchor_x uv run alembic upgrade head",
        "cat .env.example",
        "ls .venv/bin",
        "grep -rn DATABASE_URL app/config.py",
        "set -euo pipefail; echo ok",
        "env FOO=1 python -V",
        "grep -rn VAULT_API_TOKEN app/config.py",
        "uv run --directory vaultd pytest",
    ],
)
def test_allows(command):
    assert guard.check("Bash", {"command": command}) is None


def test_blocks_railway_tools_but_not_logs():
    assert guard.check("mcp__Railway__list-variables", {}) is not None
    assert guard.check("mcp__Railway__railway-agent", {"prompt": "x"}) is not None
    assert guard.check("mcp__Railway__get-logs", {"serviceId": "x"}) is None


def test_file_tools_and_webfetch():
    assert guard.check("Read", {"file_path": "/home/user/anchor-/.env"}) is not None
    assert guard.check("Read", {"file_path": "/home/user/anchor-/.env.example"}) is None
    assert guard.check("Read", {"file_path": "/home/user/anchor-/app/config.py"}) is None
    assert guard.check("WebFetch", {"url": "https://api.telegram.org/bot1/getMe"}) is not None
    assert guard.check("WebFetch", {"url": "https://docs.railway.com"}) is None


def test_hook_protocol_exit_code():
    def run(event: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HOOK)], input=json.dumps(event), capture_output=True, text=True
        )

    blocked = run({"tool_name": "Bash", "tool_input": {"command": "railway variables"}})
    assert blocked.returncode == 2
    assert "ANCHOR_DEBUG_DATABASE_URL" in blocked.stderr
    # L1: the hint names the lens door too, so a blocked read is pointed
    # at the one role that may return note text, and at what it may call.
    assert "ANCHOR_LENS_DATABASE_URL" in blocked.stderr
    assert "lens.notes()" in blocked.stderr and "lens.graph()" in blocked.stderr
    # L2: and the review's lens rounds, the third function on that role,
    # which names the picked notes but never the selector's rationale.
    assert "lens.rounds(n)" in blocked.stderr
    assert "never its rationale" in blocked.stderr
    assert "rationale for picking" not in blocked.stderr
    # L3: and the lens garden's proposals, the fourth function.
    assert "lens.gaps(n)" in blocked.stderr

    allowed = run({"tool_name": "Bash", "tool_input": {"command": "uv run pytest"}})
    assert allowed.returncode == 0


# --- Anchor's connector and Railway's edge log (connector plan 6.3, 11.7) ---


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__Anchor__get_journal",
        "mcp__claude_ai_Anchor__get_journal",
        "mcp__anchor_2__get_memory",
        "mcp__Anchor__initialize_anything",
        # The renamed connector (Echo) is the same connector.
        "mcp__Echo__get_journal",
        "mcp__claude_ai_Echo__search_library",
        "mcp__echo_2__anything",
        "mcp__ANCHOR__get_state",
        # A connector renamed to something else is caught by its tools.
        "mcp__Renamed__get_dialogs",
        "mcp__claude_ai_My_Notes__search_library",
        # W2b/rev. 3's seven write tools, under a renamed server -- the
        # same "caught by tool name regardless of server name" property.
        "mcp__claude_ai_My_Notes__update_note",
        "mcp__claude_ai_My_Notes__create_note",
        "mcp__claude_ai_My_Notes__rename_note",
        "mcp__claude_ai_My_Notes__get_note",
        "mcp__claude_ai_My_Notes__list_changes",
        "mcp__claude_ai_My_Notes__undo_changeset",
        "mcp__claude_ai_My_Notes__list_tree",
        # V3 of the vault-org plan: the property patch, same rule.
        "mcp__claude_ai_My_Notes__set_properties",
        "mcp__anc__set_properties",
        # The name the connector was actually given in claude.ai (C2's
        # first contact): caught by tool name, and denied by name too.
        "mcp__anc__get_journal",
        "mcp__claude_ai_anc__get_memory",
        "mcp__anc__get_state",
        # Any server whose name starts with "anchor": over-blocking an
        # unrelated one costs little, missing a renamed Anchor costs all.
        "mcp__anchorage__list",
    ],
)
def test_blocks_anchor_connector_tools(tool):
    assert guard.check(tool, {}) is not None


@pytest.mark.parametrize(
    "tool_input",
    [
        {"serviceId": "x", "types": ["http"]},
        {"serviceId": "x", "types": ["deploy", "http"]},
        {"serviceId": "x", "types": ["HTTP"]},
        {"serviceId": "x", "types": "http"},
    ],
)
def test_blocks_the_http_log_stream(tool_input):
    assert guard.check("mcp__Railway__get-logs", tool_input) is not None


@pytest.mark.parametrize(
    "tool, tool_input",
    [
        ("mcp__Railway__get-logs", {"serviceId": "x"}),
        ("mcp__Railway__get-logs", {"serviceId": "x", "types": ["deploy", "build"]}),
        ("mcp__Railway__get-logs", {"serviceId": "x", "types": ["network-flow", "dns"]}),
        ("mcp__Railway__http-requests", {"serviceId": "x"}),
        ("mcp__github__get_me", {}),
        ("mcp__Supabase__list_tables", {}),
    ],
)
def test_allows_other_mcp_tools(tool, tool_input):
    assert guard.check(tool, tool_input) is None


def test_malformed_mcp_input_is_blocked():
    assert guard.check("mcp__Railway__get-logs", ["types", "http"]) is not None
    assert guard.check("mcp__github__get_me", "x") is not None

    def run(raw: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(HOOK)], input=raw, capture_output=True, text=True)

    assert run('{"tool_name": "mcp__Anchor__get_journal", "tool_input": ').returncode == 2
    assert run('["mcp__Railway__get-logs"]').returncode == 2
    assert run('{"tool_name": "mcp__Anchor__get_memory", "tool_input": []}').returncode == 2
    assert run('{"tool_name": "mcp__github__get_me"}').returncode == 0
    # Malformed input that is not an MCP call keeps the old behaviour.
    assert run("not json").returncode == 0
    assert run('{"tool_name": "Bash", "tool_input": []}').returncode == 0


def test_settings_deny_the_connector_and_route_every_mcp_tool_through_the_hook():
    settings = json.loads((HOOK.parent.parent / "settings.json").read_text())
    deny = settings["permissions"]["deny"]
    assert "mcp__Anchor" in deny and "mcp__claude_ai_Anchor" in deny
    assert "mcp__Echo" in deny and "mcp__claude_ai_Echo" in deny
    assert "mcp__anc" in deny and "mcp__claude_ai_anc" in deny
    matchers = [entry["matcher"] for entry in settings["hooks"]["PreToolUse"]]
    assert any("mcp__.*" in matcher.split("|") for matcher in matchers)


# --- L1: the lens, through the anchor_lens role (anchor-lens-plan.md section 11) ---


@pytest.mark.parametrize(
    "command",
    [
        'psql "$ANCHOR_LENS_DATABASE_URL" -c "select title from lens.notes()"',
        'psql "$ANCHOR_LENS_DATABASE_URL" -c "select id, kind, chars from lens.notes()"',
        "psql ${ANCHOR_LENS_DATABASE_URL} -c 'select * from lens.graph()'",
        'psql "$ANCHOR_LENS_DATABASE_URL" -c "select id, outcome, titles from lens.rounds(10)"',
        'psql "$ANCHOR_LENS_DATABASE_URL" -c "select id, week, kind, status, detail from lens.gaps(20)"',
    ],
)
def test_allows_the_lens_role(command):
    assert guard.check("Bash", {"command": command}) is None


@pytest.mark.parametrize(
    "command",
    [
        # The lens door opens nothing else: the production URL, the
        # admin URL, the vault's credentials and a literal Railway URL
        # stay blocked, in the same command as a lens read too.
        'psql "$DATABASE_URL" -c "select title from lens.notes()"',
        'psql "$ANCHOR_ADMIN_DATABASE_URL" -c "select body from lens_note"',
        'psql "$ANCHOR_LENS_DATABASE_URL" -c "select 1"; echo $DATABASE_URL',
        'psql "$ANCHOR_LENS_DATABASE_URL" && echo $VAULT_API_TOKEN',
        "psql postgresql://anchor_lens:pw@monorail.proxy.rlwy.net:12345/railway",
    ],
)
def test_the_lens_role_loosens_nothing_else(command):
    assert guard.check("Bash", {"command": command}) is not None


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__Echo__search_library",
        "mcp__claude_ai_Echo__list_tree",
        "mcp__anc__get_memory",
        "mcp__claude_ai_anc__search_library",
        "mcp__Anchor__get_note",
    ],
)
def test_the_lens_role_leaves_the_connector_blocked(tool):
    assert guard.check(tool, {}) is not None
