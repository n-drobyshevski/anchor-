"""The Claude subscription backend (app/llm/claude_sub.py).

Never the real CLI: every call goes through tests/fake_claude_sdk.py's
`FakeQuery`, which plays back real SDK message objects. What is pinned
here: the options each call runs with (no tools but the one asked for,
no settings, no session file, every secret blanked), the wrapper that
starts the CLI with an empty environment, the billing-source check,
citations taken only from the search tool's results, the error codes,
usage billed to the subscription, and the limits guard.
"""

from __future__ import annotations

import datetime
import decimal
import json
import logging
import os
import subprocess

import pytest
from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    ResultError,
    ToolPermissionContext,
)

from app.config import Settings
from app.core import spend
from app.core.clock import FrozenClock
from app.db.models import SpendLedger, SubscriptionRateLimit
from app.llm import claude_sub
from app.llm.provider import (
    JSONSchema,
    LLMError,
    LLMMessage,
    LLMRetryableError,
    LLMUsage,
    SubscriptionBusy,
    WebSearch,
)
from fake_claude_sdk import (
    HANG,
    FakeLimits,
    FakeQuery,
    assistant,
    init,
    plain,
    rate_limit,
    result,
    search_result,
    search_use,
)

SONNET = "claude-sub/claude-sonnet-5-5"
TOKEN = "sk-ant-oat01-test-token"
MESSAGES = [
    LLMMessage(role="system", content="Ты проверяешь карточки."),
    LLMMessage(role="user", content="Страница: ..."),
]
SCHEMA = JSONSchema(name="verdict", schema={"type": "object", "properties": {"ok": {"type": "boolean"}}})
NOW = datetime.datetime(2026, 12, 11, 10, 0, tzinfo=datetime.UTC)


def _backend(query: FakeQuery, *, limits=None, timeout_s: float = 5.0) -> claude_sub.ClaudeSubBackend:
    return claude_sub.ClaudeSubBackend(
        TOKEN, limits=limits, timeout_s=timeout_s, search_turns=3, query_fn=query,
        bundled=claude_sub.WRAPPER,  # never started: the query is fake
    )


async def _complete(backend, **kwargs):
    return await backend.complete(SONNET, MESSAGES, max_tokens=400, **kwargs)


# --- the table and the registry -------------------------------------------------


def test_the_table_serves_three_claude_models_under_its_own_prefix():
    assert set(claude_sub.MODELS) == {
        "claude-sub/claude-opus-5-5", "claude-sub/claude-sonnet-5-5", "claude-sub/claude-haiku-5-5",
    }
    assert claude_sub.is_claude_sub(SONNET)
    assert not claude_sub.is_claude_sub("anthropic-api/claude-sonnet-5-5")
    assert not claude_sub.is_claude_sub("anthropic/claude-sonnet-5.5")
    assert claude_sub.known("claude-sub/claude-sonnet-4") is None
    assert claude_sub.ALLOWED_ROLES == {"research", "deep", "garden", "suggest"}


def test_the_registry_starts_empty_and_takes_a_backend():
    assert not claude_sub.available()
    backend = _backend(FakeQuery())
    claude_sub.install(backend)
    try:
        assert claude_sub.installed() is backend and claude_sub.available()
    finally:
        claude_sub.install(None)
    assert claude_sub.take_notice() is None


def test_an_empty_token_is_refused():
    with pytest.raises(ValueError):
        claude_sub.ClaudeSubBackend("", limits=None, query_fn=FakeQuery())


def test_the_sdk_logger_reaches_no_handler_of_ours():
    sdk = logging.getLogger("claude_agent_sdk")
    assert sdk.propagate is False


# --- the prompt -------------------------------------------------------------------


def test_leading_system_messages_become_the_system_prompt():
    system, prompt = claude_sub.split_messages(MESSAGES)
    assert system == "Ты проверяешь карточки."
    assert prompt == "Страница: ..."


def test_a_longer_conversation_is_a_labelled_transcript():
    system, prompt = claude_sub.split_messages([
        LLMMessage(role="system", content="S"),
        LLMMessage(role="user", content="a"),
        LLMMessage(role="assistant", content="b"),
        LLMMessage(role="user", content="c"),
    ])
    assert system == "S"
    assert prompt == "[user]\na\n\n[assistant]\nb\n\n[user]\nc"


def test_nothing_to_send_is_an_error():
    with pytest.raises(LLMError, match="no_messages"):
        claude_sub.split_messages([LLMMessage(role="system", content="S")])


# --- the options --------------------------------------------------------------------


async def test_a_plain_call_runs_with_no_tools_one_turn_and_nothing_of_ours():
    query = FakeQuery(plain("готово"))
    response = await _complete(_backend(query))

    assert response.text == "готово"
    assert response.model == SONNET
    assert response.citations == ()
    options = query.options
    assert query.prompt == "Страница: ..."
    assert options.system_prompt == "Ты проверяешь карточки."
    assert options.model == "claude-sonnet-5-5"
    assert options.tools == []
    assert options.allowed_tools == []
    assert {"Bash", "Read", "Write", "Edit", "WebFetch", "Task", "Skill"} <= set(
        options.disallowed_tools
    )
    assert options.max_turns == 1
    assert options.setting_sources == []
    assert options.mcp_servers == {} and options.strict_mcp_config is True
    assert options.extra_args == {"no-session-persistence": None}
    # Pages and chat messages reach the prompt: an `@/path` in them must
    # stay text, not become a local file read into the context.
    assert options.verbatim_prompts is True
    assert options.output_format is None
    assert options.cli_path == str(claude_sub.WRAPPER)
    env = options.env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    for secret in ("DATABASE_URL", "TELEGRAM_BOT_TOKEN", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY"):
        assert env[secret] == ""
    assert env["ECHO_CLAUDE_HOME"] == options.cwd
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == str(400 + 4000)
    # The call's temp directory is gone once the call is.
    assert not os.path.exists(options.cwd)
    assert query.closed == 1


async def test_opus_runs_at_low_effort():
    query = FakeQuery(plain())
    await _backend(query).complete(
        "claude-sub/claude-opus-5-5", MESSAGES, max_tokens=400
    )
    assert query.options.effort == "low"


async def test_a_schema_call_gets_the_schema_two_turns_and_returns_the_structured_answer():
    query = FakeQuery([init(), assistant(), result("prose", structured={"ok": True})])
    response = await _complete(_backend(query), json_schema=SCHEMA)

    assert json.loads(response.text) == {"ok": True}
    options = query.options
    assert options.output_format["type"] == "json_schema"
    assert options.output_format["schema"]["additionalProperties"] is False
    assert options.max_turns == 2
    assert options.tools == []


async def test_the_permission_callback_denies_everything_on_a_plain_call():
    query = FakeQuery(plain())
    await _complete(_backend(query), json_schema=SCHEMA)
    allow = query.options.can_use_tool
    context = ToolPermissionContext(tool_use_id="t")
    for tool in ("WebSearch", "Bash", "Read", "WebFetch"):
        assert isinstance(await allow(tool, {"query": "x"}, context), PermissionResultDeny)
    # The CLI's own structured-output tool, on a schema call only.
    assert isinstance(await allow("StructuredOutput", {}, context), PermissionResultAllow)


# --- searched calls -----------------------------------------------------------------


async def test_a_searched_call_offers_the_search_tool_once_within_the_domains():
    decisions = []

    async def the_cli_asks(options):
        context = ToolPermissionContext(tool_use_id="toolu_1")
        decisions.append(await options.can_use_tool("WebSearch", {"query": "sleep", "blocked_domains": ["x.com"]}, context))
        decisions.append(await options.can_use_tool("WebSearch", {"query": "again"}, context))
        decisions.append(await options.can_use_tool("Bash", {"command": "ls"}, context))

    query = FakeQuery([
        init(), the_cli_asks, search_use(),
        search_result(hits=[{"title": "A", "url": "https://reddit.com/r/a"}]),
        assistant("Here is what I found ..."),
        result("Here is what I found ..."),
    ])
    search = WebSearch(max_results=5, include_domains=("reddit.com",))
    response = await _complete(_backend(query), web_search=search)

    options = query.options
    assert options.tools == ["WebSearch"]
    assert options.allowed_tools == []
    assert options.max_turns == 3
    first, second, third = decisions
    assert isinstance(first, PermissionResultAllow)
    assert first.updated_input == {"query": "sleep", "allowed_domains": ["reddit.com"]}
    assert isinstance(second, PermissionResultDeny)
    assert isinstance(third, PermissionResultDeny)
    # URLs only, from the tool's own result; the prose is dropped.
    assert response.text == ""
    assert [c.url for c in response.citations] == ["https://reddit.com/r/a"]
    assert response.citations[0].title == "A"


async def test_citations_come_from_the_tools_text_form_too_and_are_deduplicated():
    links = json.dumps([
        {"title": "B", "url": "https://en.wikipedia.org/wiki/Sleep"},
        {"title": "A again", "url": "https://reddit.com/r/a"},
        {"title": "bad", "url": "javascript:alert(1)"},
    ])
    text = f'Web search results for query: "sleep"\n\nLinks: {links}\n\nsome commentary'
    query = FakeQuery([
        init(), search_use(),
        search_result(hits=[{"title": "A", "url": "https://reddit.com/r/a"}], text=text),
        result("prose"),
    ])
    response = await _complete(_backend(query), web_search=WebSearch())
    assert [c.url for c in response.citations] == [
        "https://reddit.com/r/a", "https://en.wikipedia.org/wiki/Sleep",
    ]


async def test_a_url_the_model_wrote_is_never_a_citation():
    query = FakeQuery([
        init(), assistant("See https://evil.example/page"), result("See https://evil.example/page"),
    ])
    response = await _complete(_backend(query), web_search=WebSearch())
    assert response.citations == ()
    assert response.text == ""


async def test_a_result_for_another_tool_is_not_read_as_a_search():
    query = FakeQuery([
        init(), search_result("toolu_other", hits=[{"title": "x", "url": "https://x.org/"}]),
        result("prose"),
    ])
    response = await _complete(_backend(query), web_search=WebSearch())
    assert response.citations == ()


async def test_running_out_of_turns_after_the_search_still_returns_its_urls():
    query = FakeQuery([
        init(), search_use(), search_result(hits=[{"title": "A", "url": "https://reddit.com/r/a"}]),
        result(None, is_error=True, subtype="error_max_turns"),
    ])
    response = await _complete(_backend(query), web_search=WebSearch())
    assert [c.url for c in response.citations] == ["https://reddit.com/r/a"]


# --- billing source ------------------------------------------------------------------


async def test_an_api_key_billing_source_stops_the_call_and_raises_one_notice():
    backend = _backend(FakeQuery(
        [init("ANTHROPIC_API_KEY"), assistant("x"), result("x")],
        [init("ANTHROPIC_API_KEY"), result("x")],
        plain(),
    ))
    claude_sub.install(backend)
    try:
        with pytest.raises(LLMError, match="billing_source"):
            await _complete(backend)
        assert claude_sub.take_notice() == "billing_source"
        with pytest.raises(LLMError, match="billing_source"):
            await _complete(backend)
        # The same outage is not told twice.
        assert claude_sub.take_notice() is None
        await _complete(backend)
        assert claude_sub.take_notice() is None
    finally:
        claude_sub.install(None)


async def test_a_result_with_no_init_message_is_refused():
    with pytest.raises(LLMError, match="billing_source"):
        await _complete(_backend(FakeQuery([result("x")])))


# --- errors --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "sub_auth"), (403, "sub_auth"), (404, "sub_model"), (400, "sub_error")],
)
async def test_an_error_result_maps_to_a_code(status, expected):
    query = FakeQuery([init(), result("API Error: nope", is_error=True, status=status)])
    with pytest.raises(LLMError) as raised:
        await _complete(_backend(query))
    assert raised.value.args == (expected,)


async def test_a_server_error_is_retryable():
    query = FakeQuery([init(), result("API Error", is_error=True, status=529)])
    with pytest.raises(LLMRetryableError):
        await _complete(_backend(query))


async def test_a_429_rests_the_route_and_says_busy():
    limits = FakeLimits()
    query = FakeQuery([init(), result("API Error", is_error=True, status=429)])
    with pytest.raises(SubscriptionBusy) as raised:
        await _complete(_backend(query, limits=limits))
    assert limits.cooldowns == 1
    assert raised.value.resets_at == datetime.datetime(2026, 12, 11, 12, 15, tzinfo=datetime.UTC)


async def test_a_429_raised_by_the_sdk_after_the_result_is_busy_too():
    limits = FakeLimits()
    error = ResultError("failed", data={"api_error_status": 429, "subtype": "success"}, exit_code=1)
    with pytest.raises(SubscriptionBusy):
        await _complete(_backend(FakeQuery([init(), error]), limits=limits))
    assert limits.cooldowns == 1


async def test_the_relay_heuristic_reads_a_model_error_as_sub_model():
    query = FakeQuery([
        init(), result("There's an issue with the selected model", is_error=True,
                       subtype="error_during_execution"),
    ])
    with pytest.raises(LLMError, match="sub_model"):
        await _complete(_backend(query))


async def test_an_assistant_authentication_error_is_sub_auth():
    query = FakeQuery([init(), assistant("x", error="authentication_failed"), result("x")])
    with pytest.raises(LLMError, match="sub_auth"):
        await _complete(_backend(query))


async def test_a_refusal_is_refusal():
    query = FakeQuery([init(), assistant("", stop_reason="refusal"), result("", stop_reason="refusal")])
    with pytest.raises(LLMError, match="refusal"):
        await _complete(_backend(query))


async def test_an_empty_answer_is_an_error():
    with pytest.raises(LLMError, match="empty_completion"):
        await _complete(_backend(FakeQuery([init(), result("  ")])))


async def test_a_call_past_its_timeout_is_sub_timeout_and_closes_the_stream():
    query = FakeQuery([init(), HANG])
    with pytest.raises(LLMError, match="sub_timeout"):
        await _complete(_backend(query, timeout_s=0.05))
    assert query.closed == 1
    assert not os.path.exists(query.options.cwd)


async def test_errors_carry_codes_never_text(caplog):
    secret = "the page said something private"
    query = FakeQuery([init(), result(secret, is_error=True, status=400, errors=[secret])])
    caplog.set_level(logging.DEBUG)
    with pytest.raises(LLMError) as raised:
        await _complete(_backend(query))
    assert secret not in str(raised.value)
    assert secret not in caplog.text


# --- usage and the ledger ----------------------------------------------------------


async def test_usage_is_counted_like_the_api_route_and_billed_to_the_subscription():
    response = await _complete(_backend(FakeQuery(plain())))
    usage = response.usage
    assert (usage.input_tokens, usage.cached_tokens, usage.output_tokens) == (125, 20, 30)
    assert usage.cost_usd == 0
    assert usage.billing == "subscription"


def test_a_subscription_call_is_ledgered_as_zero_under_its_own_source():
    settings = Settings(LLM_PRICE_IN=5.0, LLM_PRICE_OUT=5.0)
    usage = LLMUsage(1_000_000, 0, 1_000_000, decimal.Decimal(0), billing="subscription")
    priced = spend.priced(usage, settings, SONNET)
    assert priced.usd == 0
    assert priced.source == spend.SUBSCRIPTION == "subscription"
    assert spend.SUBSCRIPTION in spend.COST_SOURCES


async def test_rate_limit_events_are_recorded():
    limits = FakeLimits()
    event = rate_limit(utilization=0.42)
    query = FakeQuery([init(), event, assistant("ok"), result("ok")])
    await _complete(_backend(query, limits=limits))
    assert limits.recorded == [event.rate_limit_info]
    assert limits.checks == 1


async def test_a_busy_guard_makes_no_call():
    limits = FakeLimits(busy_until=NOW)
    query = FakeQuery()
    with pytest.raises(SubscriptionBusy):
        await _complete(_backend(query, limits=limits))
    assert query.calls == []


# --- busy_until -------------------------------------------------------------------


def _limit(kind="five_hour", status="allowed", utilization=None, resets_in=None,
           overage=None, observed_ago=datetime.timedelta(minutes=5)):
    return claude_sub.Limit(
        kind, status,
        None if utilization is None else decimal.Decimal(str(utilization)),
        None if resets_in is None else NOW + resets_in,
        overage,
        NOW - observed_ago,
    )


def _busy(limits, *, calls=0, max_calls=60):
    return claude_sub.busy_until(
        limits, NOW, skip_percent=70, calls_today=calls, max_calls=max_calls,
        next_midnight=NOW + datetime.timedelta(hours=13),
    )


def test_a_quiet_window_is_not_busy():
    assert _busy([_limit(utilization=69.9, resets_in=datetime.timedelta(hours=2))]) is None
    assert _busy([]) is None


def test_the_five_hour_window_at_the_threshold_waits_for_its_reset():
    two_hours = datetime.timedelta(hours=2)
    assert _busy([_limit(utilization=70, resets_in=two_hours)]) == NOW + two_hours
    # Already reset: the reading no longer holds.
    assert _busy([_limit(utilization=95, resets_in=-datetime.timedelta(minutes=1))]) is None
    # Another window's utilization is not the five-hour rule.
    assert _busy([_limit(kind="seven_day", utilization=95, resets_in=two_hours)]) is None


def test_a_full_five_hour_window_with_no_reset_time_waits_from_the_reading_not_forever():
    """Every call waits on this guard, so a reading that held for good
    would never be overwritten: with no reset time it holds for
    UNKNOWN_RESET after it was observed, then lets the next call through."""
    minutes = datetime.timedelta(minutes=10)
    fresh = _limit(utilization=75, resets_in=None, observed_ago=minutes)
    assert _busy([fresh]) == NOW - minutes + claude_sub.UNKNOWN_RESET
    for days in (1, 7, 30):
        old = _limit(utilization=75, resets_in=None, observed_ago=datetime.timedelta(days=days))
        assert _busy([old]) is None


def test_overage_in_use_waits_until_the_reading_goes_stale():
    fresh = _limit(kind="overage", status="allowed", observed_ago=datetime.timedelta(hours=1))
    assert _busy([fresh]) == NOW + datetime.timedelta(hours=5)
    stale = _limit(kind="overage", status="allowed", observed_ago=datetime.timedelta(hours=7))
    assert _busy([stale]) is None
    paying = _limit(status="rejected", overage="allowed", resets_in=-datetime.timedelta(hours=1))
    assert _busy([paying]) == NOW + datetime.timedelta(hours=6) - datetime.timedelta(minutes=5)


def test_a_rejected_window_or_a_cooldown_waits_for_its_reset():
    later = datetime.timedelta(minutes=15)
    assert _busy([_limit(kind="cooldown", status="rejected", resets_in=later)]) == NOW + later
    assert _busy([_limit(kind="seven_day", status="rejected", resets_in=later)]) == NOW + later
    assert _busy([_limit(kind="cooldown", status="rejected", resets_in=-later)]) is None


def test_the_daily_call_cap_waits_for_midnight_and_the_latest_reason_wins():
    midnight = NOW + datetime.timedelta(hours=13)
    assert _busy([], calls=60) == midnight
    assert _busy([], calls=59) is None
    window = _limit(utilization=80, resets_in=datetime.timedelta(hours=20))
    assert _busy([window], calls=60) == NOW + datetime.timedelta(hours=20)


@pytest.mark.parametrize(
    ("raw", "percent"),
    [(0.423, "42.3"), (1, "100.0"), (0, "0.0"), (55, "55.0"), (250, "100.0"), (-1, "0.0"),
     (None, None), ("x", None), (float("nan"), None)],
)
def test_utilization_is_a_percent(raw, percent):
    value = claude_sub.normalize_utilization(raw)
    assert (None if value is None else str(value)) == percent


def test_reset_times_are_unix_seconds():
    assert claude_sub.epoch_to_utc(1_765_450_800) == datetime.datetime(
        2025, 12, 11, 11, 0, tzinfo=datetime.UTC
    )
    assert claude_sub.epoch_to_utc(1_765_450_800_000) == claude_sub.epoch_to_utc(1_765_450_800)
    assert claude_sub.epoch_to_utc(None) is None
    assert claude_sub.epoch_to_utc(True) is None


# --- the store ---------------------------------------------------------------------


def _clock() -> FrozenClock:
    return FrozenClock(NOW)


async def test_the_store_upserts_one_row_per_window_and_the_guard_reads_it(sessionmaker):
    settings = Settings()
    store = claude_sub.LimitStore(sessionmaker, settings, _clock())
    resets = int((NOW + datetime.timedelta(hours=2)).timestamp())
    await store.record(rate_limit(utilization=0.3, resets_at=resets).rate_limit_info)
    await store.check()  # 30%: not busy
    await store.record(rate_limit(utilization=0.85, resets_at=resets).rate_limit_info)
    with pytest.raises(SubscriptionBusy) as raised:
        await store.check()
    assert raised.value.resets_at == NOW + datetime.timedelta(hours=2)

    async with sessionmaker() as session:
        rows = (await session.execute(
            SubscriptionRateLimit.__table__.select()
        )).all()
    assert len(rows) == 1
    assert rows[0].utilization == decimal.Decimal("85.0")


async def test_an_unknown_status_is_not_stored(sessionmaker):
    store = claude_sub.LimitStore(sessionmaker, Settings(), _clock())
    await store.record(rate_limit(status="weird").rate_limit_info)
    async with sessionmaker() as session:
        assert (await session.execute(SubscriptionRateLimit.__table__.select())).all() == []


async def test_a_cooldown_is_a_rejected_row_that_ends(sessionmaker):
    store = claude_sub.LimitStore(sessionmaker, Settings(), _clock())
    until = await store.cool_down()
    assert until == NOW + claude_sub.COOLDOWN
    with pytest.raises(SubscriptionBusy) as raised:
        await store.check()
    assert raised.value.resets_at == until


async def test_the_daily_cap_counts_todays_subscription_rows(sessionmaker):
    settings = Settings(CLAUDE_SUB_MAX_CALLS_PER_DAY=2)
    clock = _clock()
    store = claude_sub.LimitStore(sessionmaker, settings, clock)
    today = clock.now_utc().astimezone(datetime.timezone.utc).date()
    async with sessionmaker() as session:
        for source in ("subscription", "vendor", "subscription"):
            session.add(SpendLedger(
                local_date=today, category="research", model=SONNET,
                usd_cost=decimal.Decimal(0), cost_source=source,
            ))
        await session.commit()
        assert await claude_sub.calls_today(session, clock, "UTC") == 2
    with pytest.raises(SubscriptionBusy):
        await store.check()


# --- the wrapper and the probe -----------------------------------------------------


def _wrapper(env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(claude_sub.WRAPPER), *args], env=env, capture_output=True, text=True, check=False,
    )


def test_the_wrapper_starts_its_program_with_only_what_it_keeps(tmp_path):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "ECHO_CLAUDE_BIN": "/usr/bin/env",
        "ECHO_CLAUDE_HOME": str(tmp_path),
        "CLAUDE_CODE_OAUTH_TOKEN": TOKEN,
        "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
        "CLAUDE_CODE_SDK_READS_SESSION_STATE": "1",
        "DATABASE_URL": "postgresql://secret",
        "OPENROUTER_API_KEY": "sk-or-secret",
        "TELEGRAM_BOT_TOKEN": "123:secret",
        "TRACEPARENT": "00-abc",
    }
    done = _wrapper(env)
    assert done.returncode == 0
    seen = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    assert set(seen) == {
        "PATH", "HOME", "CLAUDE_CONFIG_DIR", "TMPDIR", "LANG",
        "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SDK_READS_SESSION_STATE",
    }
    assert seen["HOME"] == seen["CLAUDE_CONFIG_DIR"] == str(tmp_path)
    assert seen["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert "secret" not in done.stdout


def test_the_wrapper_refuses_to_start_without_its_two_settings():
    assert _wrapper({"PATH": "/usr/bin:/bin"}, "--version").returncode == 127


def test_the_probe_runs_the_wrapper_and_reports_its_exit(monkeypatch):
    monkeypatch.setattr(claude_sub, "bundled_cli", lambda: "/bin/true")
    assert claude_sub.probe() is True
    monkeypatch.setattr(claude_sub, "bundled_cli", lambda: "/bin/false")
    assert claude_sub.probe() is False
