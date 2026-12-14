"""Claude models on the owner's Claude subscription, through the Claude Code CLI.

A model id `claude-sub/<claude id>` (one of the MODELS table below)
is not sent to OpenRouter: `OpenRouterProvider.complete` hands the call to
the `ClaudeSubBackend` app/main.py installed here, and gets an
`LLMResponse` back. The backend runs one `claude_agent_sdk.query()` per
call -- one short-lived CLI process, signed in with the owner's
`CLAUDE_CODE_OAUTH_TOKEN` -- so the call is paid for by the subscription
that Relay already runs on, not per token.

**Only work that can wait.** `ALLOWED_ROLES` (research, the deep idle
and weekly work, the lens garden, interest suggestions) may be pointed
here; app/llm/catalog.py refuses the
pick for any other role and app/config.py refuses such an env default.
The chat, the safety classifier, the judge and the welfare shadow stay
where they are: a subscription that is busy for hours must never leave
the chat or a welfare check without a model.

**No fallback.** When the subscription is busy (`SubscriptionBusy`) or
refuses (`sub_auth`, `sub_model`, `billing_source`), the call fails and
nothing is sent anywhere else: the caller waits, defers or reports.

**Isolation of the CLI.** The SDK starts the CLI with this process's
whole environment merged in, which holds the database URL, the bot token
and every API key. So:

- `cli_path` is app/llm/claude_sub_cli.sh, which execs the bundled CLI
  under `env -i` with only PATH, a throwaway HOME and config dir, the
  token and the SDK's own protocol variables;
- every secret this app knows of is also blanked in `options.env`, in
  case the wrapper is ever bypassed;
- each call runs in its own temp directory (cwd, HOME, config), removed
  in `finally`, with `--no-session-persistence`, so no transcript is
  written;
- no settings, no MCP servers, no skills; every file, shell and fetch
  tool disallowed, and a deny-by-default `can_use_tool` on top;
- `verbatim_prompts`: the prompt is delivered as written, with no
  `@path` file-mention expansion and no slash commands. Without it an
  `@/absolute/path` in a fetched page (the distill and cross-check
  prompts quote pages) or in a chat message (the auto web search
  detector) makes the CLI read that local file into the context, which
  no disallowed tool prevents;
- the init message must report `apiKeySource == "none"` (the OAuth
  token, nothing billed per token): anything else fails the call with
  `billing_source` before an answer is read.

**Plain calls** (`web_search is None`): no tools, one turn (two with a
JSON schema, whose answer the CLI collects through its own structured
output tool). **Searched calls** (`web_search` set, only from
app/research/search.py's `find_urls`): the CLI's WebSearch tool, once,
restricted to `include_domains` when there are any, in at most
CLAUDE_SUB_SEARCH_TURNS turns. As on the OpenRouter route only the
result URLs are kept (`citations`, from the tool's own result blocks);
the model's prose is dropped, so `text` is "". A searched call with a
JSON schema (search.py's `find_sites`, «Подобрать сайты») keeps the
structured answer as `text` beside the citations, one turn more; its
every field is re-checked by app/research/site_suggest.py.

**Limits.** Every `rate_limit_event` the CLI reports is stored in
`subscription_rate_limit` (`LimitStore.record`), and `LimitStore.check`
reads it before each call (`busy_until`, Relay's `rate_limit_reason`
with Echo's own threshold) together with today's subscription calls
from `spend_ledger`. A 429 rests the route for COOLDOWN.

**Usage.** `cost_usd` 0 and `billing="subscription"`: app/core/spend.py
ledgers the row as $0, cost_source 'subscription'.

Logs carry codes only (`event`, `error_code`): never a prompt, a query,
a page or what the model wrote. The SDK's own logger is silenced.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import decimal
import json
import logging
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import clock as clock_module
from app.core.clock import Clock
from app.db.models import SpendLedger, SubscriptionRateLimit, UserState
from app.llm.anthropic_api import THINKING_HEADROOM, clean_schema
from app.llm.provider import (
    Citation,
    JSONSchema,
    LLMError,
    LLMMessage,
    LLMResponse,
    LLMRetryableError,
    LLMUsage,
    SubscriptionBusy,
    WebSearch,
)

logger = logging.getLogger(__name__)

# The SDK logs at debug what the CLI says, which can include the prompt
# and the answer. Nothing of it may reach this app's log handlers.
_sdk_logger = logging.getLogger("claude_agent_sdk")
_sdk_logger.propagate = False
_sdk_logger.addHandler(logging.NullHandler())

PREFIX = "claude-sub/"
WRAPPER = Path(__file__).with_name("claude_sub_cli.sh")

# The roles that may run here: unattended work, which can wait.
ALLOWED_ROLES = frozenset({"research", "deep", "garden", "suggest"})

# Failures that do not pass by waiting: the token, the plan or the
# billing source is wrong. The job fails with the code and the owner
# hears once (app/tg/research.py's UNAVAILABLE_TEXT).
UNAVAILABLE = frozenset({"sub_auth", "sub_model", "billing_source"})

# Result subtypes that are safe to pass on as a code.
_SUBTYPES = frozenset({"error_max_turns", "error_during_execution", "error_max_budget_usd"})

# Every other code an `LLMError` from this module carries: a closed set,
# so a research job can keep the code it failed with
# (app/research/jobs.py's PROVIDER_CODES) and the owner can read it.
CALL_CODES = frozenset({
    "sub_timeout", "sub_cli", "sub_error", "refusal", "empty_completion",
    "no_messages", "unknown_claude_sub_model",
}) | _SUBTYPES

# The CLI's own web search tool, the only tool a call may use. Named
# once: tests/test_web_search_isolation.py checks that every use of it
# sits behind `web_search is not None`.
SEARCH_TOOL = "WebSearch"
# Searches per searched call. find_urls asks once per call, and the
# research job counts its calls against RESEARCH_MAX_SEARCHES.
SEARCHES_PER_CALL = 1
# Turns of a plain call: one, or two with a schema (the answer, then the
# CLI's structured-output tool call that carries it).
PLAIN_TURNS = 1
SCHEMA_TURNS = 2
# The CLI's own structured-output tool: allowed only on a schema call.
STRUCTURED_TOOL = "StructuredOutput"

# Every built-in tool that touches files, a shell, the network or other
# agents. Off by name, on top of `tools` and `can_use_tool`.
DISALLOWED_TOOLS = (
    "Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "Read", "Glob", "Grep",
    "WebFetch", "Task", "Skill",
)

# The environment the SDK merges in, blanked by name (the wrapper drops
# them anyway; this is the second lock). The token itself is set below.
SCRUBBED_ENV = (
    "DATABASE_URL",
    "ANCHOR_ADMIN_DATABASE_URL",
    "ANCHOR_DEBUG_DATABASE_URL",
    "ANCHOR_LENS_DATABASE_URL",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_SECRET_TOKEN",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "VAULT_API_TOKEN",
    "OBSIDIAN_AUTH_TOKEN",
    "OBSIDIAN_E2EE_PASSWORD",
    "BACKUP_S3_ACCESS_KEY_ID",
    "BACKUP_S3_SECRET_ACCESS_KEY",
    "PLANNER_SUPABASE_ANON_KEY",
    "WEB_PASSPHRASE_HASH",
    "CODE_ACCESS_TOKEN_SHA256",
)

# How long a bare 429 (no rate_limit_event saying until when) rests the route.
COOLDOWN = datetime.timedelta(minutes=15)
# A reading older than this no longer says overage is in use (Relay's rule).
FRESH = datetime.timedelta(hours=6)
# A full window with no reset time in the event waits this long after
# the reading (then the next call reads the window afresh).
UNKNOWN_RESET = datetime.timedelta(hours=1)

class SubModel(NamedTuple):
    """One model this route serves. The prices are the API's list prices
    (USD per million tokens), for display only: a call here costs $0."""

    api_id: str
    label: str
    price_in: decimal.Decimal
    price_cached: decimal.Decimal
    price_out: decimal.Decimal
    # The CLI's `--effort`, or None for the model's default.
    effort: str | None

    @property
    def id(self) -> str:
        """The id a role is pointed at."""
        return PREFIX + self.api_id


def _d(value: str) -> decimal.Decimal:
    return decimal.Decimal(value)


MODELS: dict[str, SubModel] = {
    model.id: model
    for model in (
        SubModel(
            "claude-opus-5-5", "Claude Opus 5.5 (подписка)",
            _d("4"), _d("0.20"), _d("20"), effort="low",
        ),
        SubModel(
            "claude-sonnet-5-5", "Claude Sonnet 5.5 (подписка)",
            _d("2"), _d("0.10"), _d("10"), effort=None,
        ),
        SubModel(
            "claude-haiku-5-5", "Claude Haiku 5.5 (подписка)",
            _d("0.10"), _d("0.01"), _d("0.50"), effort=None,
        ),
    )
}


def is_claude_sub(model_id: str) -> bool:
    """True for an id this route (and only this route) serves."""
    return model_id.startswith(PREFIX)


def known(model_id: str) -> SubModel | None:
    return MODELS.get(model_id)


def bundled_cli() -> Path:
    """The CLI the SDK's wheel ships (no Node needed)."""
    import claude_agent_sdk

    return Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"


# --- the installed backend ----------------------------------------------------

_installed: ClaudeSubBackend | None = None


def install(backend: ClaudeSubBackend | None) -> None:
    """Register (or, with None, remove) the process's backend. Only
    app/main.py calls this, and only when CLAUDE_SUB_ENABLED and the
    token are set and the CLI answered `probe()`."""
    global _installed
    _installed = backend


def installed() -> ClaudeSubBackend | None:
    return _installed


def available() -> bool:
    """A `claude-sub/` model can be called right now."""
    return _installed is not None


def take_notice() -> str | None:
    """The code of an outage the owner has not been told about yet, once
    (app/worker.py sends it); None when there is nothing to say."""
    if _installed is None:
        return None
    return _installed.take_notice()


def probe(*, timeout_s: float = 30.0) -> bool:
    """Does the CLI start at all, through the wrapper? `claude --version`,
    once, at boot. False (and a logged code) when it does not, and the
    route then stays uninstalled."""
    home = tempfile.mkdtemp(prefix="echo-claude-")
    try:
        result = subprocess.run(  # fixed argv, no shell, an empty environment
            [str(WRAPPER), "--version"],
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "ECHO_CLAUDE_BIN": str(bundled_cli()),
                "ECHO_CLAUDE_HOME": home,
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "claude_sub probe failed",
            extra={"event": "claude_sub_probe", "error_code": type(exc).__name__},
        )
        return False
    finally:
        shutil.rmtree(home, ignore_errors=True)
    if result.returncode != 0:
        logger.warning(
            "claude_sub probe failed",
            extra={"event": "claude_sub_probe", "error_code": f"exit_{result.returncode}"},
        )
        return False
    return True


# --- limits ---------------------------------------------------------------------


class Limit(NamedTuple):
    """One window as last reported (a `subscription_rate_limit` row)."""

    rate_limit_type: str
    status: str
    utilization: decimal.Decimal | None
    resets_at: datetime.datetime | None
    overage_status: str | None
    observed_at: datetime.datetime


def normalize_utilization(value: Any) -> decimal.Decimal | None:
    """Percent used, 0..100 to one place. The CLI reports a fraction
    (0..1); a value above 1 is taken as already a percent."""
    if value is None:
        return None
    try:
        number = decimal.Decimal(str(value))
    except decimal.InvalidOperation:
        return None
    if not number.is_finite():
        return None
    if number <= 1:
        number *= 100
    number = min(max(number, decimal.Decimal(0)), decimal.Decimal(100))
    return number.quantize(decimal.Decimal("0.1"), rounding=decimal.ROUND_HALF_UP)


def epoch_to_utc(value: Any) -> datetime.datetime | None:
    """A reset time as the CLI sends it (Unix seconds; milliseconds tolerated)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    if value > 10_000_000_000:
        value = value / 1000
    try:
        return datetime.datetime.fromtimestamp(value, datetime.UTC)
    except (OverflowError, OSError, ValueError):
        return None


def busy_until(
    limits: Iterable[Limit],
    now: datetime.datetime,
    *,
    skip_percent: int,
    calls_today: int,
    max_calls: int,
    next_midnight: datetime.datetime,
) -> datetime.datetime | None:
    """When the route may be used again, or None if it may now.

    Relay's `rate_limit_reason`, with an answer to "until when":

    - the five-hour window, not yet reset, at or past `skip_percent` →
      its reset, or UNKNOWN_RESET after the reading when the event gave
      none (never open-ended: every call waits on this guard, so no
      later event could ever clear it);
    - overage in use (an `overage` reading that allows traffic, or a
      rejected window whose overage allows it) while the reading is
      fresh → until it goes stale;
    - any window rejected and not yet reset (our `cooldown` among them)
      → its reset;
    - today's subscription calls at `max_calls` → the next local midnight.

    The latest of those that hold, so a deferred job wakes once.
    """
    until: list[datetime.datetime] = []
    for limit in limits:
        live = limit.resets_at is None or limit.resets_at > now
        fresh = now - limit.observed_at < FRESH
        stale_at = limit.observed_at + FRESH
        window_ends = limit.resets_at or limit.observed_at + UNKNOWN_RESET
        if (
            limit.rate_limit_type == "five_hour"
            and window_ends > now
            and limit.utilization is not None
            and limit.utilization >= skip_percent
        ):
            until.append(window_ends)
        if fresh and limit.rate_limit_type == "overage" and limit.status in (
            "allowed", "allowed_warning"
        ):
            until.append(stale_at)
        if fresh and limit.status == "rejected" and limit.overage_status in (
            "allowed", "allowed_warning"
        ):
            until.append(stale_at)
        if limit.status == "rejected" and live and (limit.resets_at is not None or fresh):
            until.append(limit.resets_at or stale_at)
    if calls_today >= max_calls:
        until.append(next_midnight)
    return max(until) if until else None


class LimitStore:
    """`subscription_rate_limit` and today's call count, read and written
    in sessions of its own (a limit learned mid-job must survive the
    job's rollback)."""

    def __init__(self, sessionmaker: async_sessionmaker, settings, clock: Clock) -> None:
        self._sessionmaker = sessionmaker
        self._settings = settings
        self._clock = clock

    async def check(self) -> None:
        """Raise SubscriptionBusy when the route should not be used now."""
        async with self._sessionmaker() as session:
            until = await busy_now(session, self._settings, self._clock)
        if until is not None:
            raise SubscriptionBusy(until)

    async def record(self, info: Any) -> None:
        """Store one `RateLimitInfo` (upsert by window type)."""
        status = getattr(info, "status", None)
        if status not in ("allowed", "allowed_warning", "rejected"):
            return
        overage = getattr(info, "overage_status", None)
        await self._upsert(
            str(getattr(info, "rate_limit_type", None) or "unknown")[:40],
            status,
            normalize_utilization(getattr(info, "utilization", None)),
            epoch_to_utc(getattr(info, "resets_at", None)),
            overage if overage in ("allowed", "allowed_warning", "rejected") else None,
        )

    async def cool_down(self) -> datetime.datetime:
        """A 429 with nothing to say until when: rest for COOLDOWN."""
        until = self._clock.now_utc() + COOLDOWN
        await self._upsert("cooldown", "rejected", None, until, None)
        return until

    async def _upsert(self, key, status, utilization, resets_at, overage) -> None:
        values = {
            "rate_limit_type": key,
            "status": status,
            "utilization": utilization,
            "resets_at": resets_at,
            "overage_status": overage,
            "observed_at": self._clock.now_utc(),
        }
        statement = pg_insert(SubscriptionRateLimit).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[SubscriptionRateLimit.rate_limit_type],
            set_={k: statement.excluded[k] for k in values if k != "rate_limit_type"},
        )
        async with self._sessionmaker() as session:
            await session.execute(statement)
            await session.commit()


async def busy_now(session: AsyncSession, settings, clock: Clock) -> datetime.datetime | None:
    """`busy_until` over what the database holds now: the guard's answer,
    also read by the idle gate's facts (app/core/idle/facts.py)."""
    rows = (await session.execute(select(SubscriptionRateLimit))).scalars().all()
    timezone = await _timezone(session, settings)
    calls = await calls_today(session, clock, timezone)
    return busy_until(
        [_limit_of(row) for row in rows],
        clock.now_utc(),
        skip_percent=settings.CLAUDE_SUB_SKIP_PERCENT,
        calls_today=calls,
        max_calls=settings.CLAUDE_SUB_MAX_CALLS_PER_DAY,
        next_midnight=clock_module.next_local_midnight(clock, timezone),
    )


def _limit_of(row: SubscriptionRateLimit) -> Limit:
    return Limit(
        row.rate_limit_type, row.status, row.utilization, row.resets_at,
        row.overage_status, row.observed_at,
    )


async def _timezone(session: AsyncSession, settings) -> str:
    value = await session.scalar(select(UserState.timezone).limit(1))
    return value or settings.TZ_DEFAULT


async def calls_today(session: AsyncSession, clock: Clock, timezone: str) -> int:
    """Subscription calls ledgered today (local date): the daily cap's count."""
    today = clock_module.local_date(clock, timezone)
    count = await session.scalar(
        select(func.count())
        .select_from(SpendLedger)
        .where(SpendLedger.local_date == today, SpendLedger.cost_source == "subscription")
    )
    return int(count or 0)


# --- what the owner sees (/state, the Mini App's Лимиты) -------------------

# The windows in the order they are shown, with their Russian names
# (Relay's own, so the two apps name the same window the same way).
# A type the CLI adds later is shown after these, under its raw name.
WINDOW_LABELS = {
    "five_hour": "Текущая сессия (5 ч)",
    "seven_day": "Неделя, все модели",
    "seven_day_opus": "Неделя, Opus",
    "seven_day_sonnet": "Неделя, Sonnet",
    "overage": "Сверх лимита",
    "cooldown": "Пауза после отказа (429)",
}


class Summary(NamedTuple):
    """The route as /state and the Лимиты screen show it. Numbers, codes
    and times only."""

    # The backend is installed in this process (the CLI answered at boot).
    connected: bool
    # The windows as last reported, in WINDOW_LABELS order. A reading is
    # as old as its `observed_at`: the CLI reports limits only when a
    # call runs.
    limits: list[Limit]
    calls_today: int
    max_calls: int
    # What today's calls would have cost on the API at MODELS' list
    # prices. For display only: nothing is charged per call.
    api_usd_today: decimal.Decimal
    # The guard's answer (`busy_until`): when the route may be used
    # again, or None if it may now.
    busy_until: datetime.datetime | None


def api_equivalent(model_id: str | None, tokens_in: int, tokens_cached: int, tokens_out: int) -> decimal.Decimal:
    """One model's tokens at the API's list prices (spend.priced's
    formula: `tokens_in` includes the cached ones). An id not in MODELS
    counts $0."""
    model = known(model_id or "")
    if model is None:
        return decimal.Decimal(0)
    uncached = max(tokens_in - tokens_cached, 0)
    return (
        uncached * model.price_in + tokens_cached * model.price_cached + tokens_out * model.price_out
    ) / decimal.Decimal(1_000_000)


def _window_key(limit: Limit) -> tuple[int, str]:
    order = list(WINDOW_LABELS)
    kind = limit.rate_limit_type
    return (order.index(kind) if kind in order else len(order), kind)


async def summary(session: AsyncSession, settings, clock: Clock, timezone: str) -> Summary | None:
    """The route's state for the owner, or None while CLAUDE_SUB_ENABLED
    is off (the line and the card are then left out)."""
    if not settings.CLAUDE_SUB_ENABLED:
        return None
    today = clock_module.local_date(clock, timezone)
    rows = (await session.execute(select(SubscriptionRateLimit))).scalars().all()
    limits = sorted((_limit_of(row) for row in rows), key=_window_key)
    usage = (
        await session.execute(
            select(
                SpendLedger.model,
                func.count(),
                func.coalesce(func.sum(SpendLedger.tokens_in), 0),
                func.coalesce(func.sum(SpendLedger.tokens_cached), 0),
                func.coalesce(func.sum(SpendLedger.tokens_out), 0),
            )
            .where(SpendLedger.local_date == today, SpendLedger.cost_source == "subscription")
            .group_by(SpendLedger.model)
        )
    ).all()
    calls = sum(int(count) for _model, count, *_tokens in usage)
    api_usd = sum(
        (
            api_equivalent(model, int(tokens_in), int(tokens_cached), int(tokens_out))
            for model, _count, tokens_in, tokens_cached, tokens_out in usage
        ),
        decimal.Decimal(0),
    )
    return Summary(
        connected=available(),
        limits=limits,
        calls_today=calls,
        max_calls=settings.CLAUDE_SUB_MAX_CALLS_PER_DAY,
        api_usd_today=api_usd.quantize(decimal.Decimal("0.000001")),
        busy_until=busy_until(
            limits,
            clock.now_utc(),
            skip_percent=settings.CLAUDE_SUB_SKIP_PERCENT,
            calls_today=calls,
            max_calls=settings.CLAUDE_SUB_MAX_CALLS_PER_DAY,
            next_midnight=clock_module.next_local_midnight(clock, timezone),
        ),
    )


# --- request shaping ------------------------------------------------------------


def split_messages(messages: list[LLMMessage]) -> tuple[str, str]:
    """`(system_prompt, prompt)` for one CLI call.

    The leading system messages become the system prompt. What follows
    is the prompt: a lone user message as it is, anything longer as a
    labelled transcript (these calls are single-shot verdicts and
    drafts; none of them is a dialogue the CLI should continue).
    """
    index = 0
    system: list[str] = []
    while index < len(messages) and messages[index].role == "system":
        if messages[index].content.strip():
            system.append(messages[index].content)
        index += 1
    rest = [m for m in messages[index:] if m.content.strip()]
    if not rest:
        raise LLMError("no_messages")
    if all(m.role == "user" for m in rest):
        prompt = "\n\n".join(m.content for m in rest)
    else:
        prompt = "\n\n".join(f"[{m.role}]\n{m.content}" for m in rest)
    return "\n\n".join(system), prompt


def _permissions(json_schema: JSONSchema | None = None, web_search: WebSearch | None = None):
    """The `can_use_tool` callback: deny everything, except the search
    tool on a searched call (once, within `include_domains`) and the
    structured-output tool on a schema call."""
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    searches = 0

    async def can_use_tool(tool_name: str, tool_input: dict, context: Any):
        nonlocal searches
        if web_search is not None and tool_name == SEARCH_TOOL:
            if searches >= SEARCHES_PER_CALL:
                return PermissionResultDeny(message="search limit reached")
            searches += 1
            query = tool_input.get("query") if isinstance(tool_input, dict) else None
            if not isinstance(query, str) or not query.strip():
                return PermissionResultDeny(message="no query")
            updated: dict[str, Any] = {"query": query}
            if web_search.include_domains:
                updated["allowed_domains"] = list(web_search.include_domains)
            return PermissionResultAllow(updated_input=updated)
        if json_schema is not None and tool_name == STRUCTURED_TOOL:
            return PermissionResultAllow()
        return PermissionResultDeny(message="not allowed", interrupt=True)

    return can_use_tool


def build_options(
    model: SubModel,
    system_prompt: str,
    *,
    token: str,
    home: str,
    max_tokens: int,
    search_turns: int,
    cli_path: Path,
    bundled: Path,
    json_schema: JSONSchema | None = None,
    web_search: WebSearch | None = None,
):
    """The `ClaudeAgentOptions` for one call (see the module docstring)."""
    from claude_agent_sdk import ClaudeAgentOptions

    env = {name: "" for name in SCRUBBED_ENV}
    env.update({
        "CLAUDE_CODE_OAUTH_TOKEN": token,
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_tokens + THINKING_HEADROOM),
        # Read by the wrapper only.
        "ECHO_CLAUDE_BIN": str(bundled),
        "ECHO_CLAUDE_HOME": home,
    })
    if web_search is not None:
        tools = [SEARCH_TOOL]
        # A searched call with a schema (app/research/search.py's
        # `find_sites`) also needs the structured-output tool's turn.
        max_turns = search_turns + (1 if json_schema is not None else 0)
    else:
        tools = []
        max_turns = SCHEMA_TURNS if json_schema is not None else PLAIN_TURNS
    options = ClaudeAgentOptions(
        tools=tools,
        allowed_tools=[],
        disallowed_tools=list(DISALLOWED_TOOLS),
        system_prompt=system_prompt,
        mcp_servers={},
        strict_mcp_config=True,
        setting_sources=[],
        skills=[],
        plugins=[],
        permission_mode="default",
        max_turns=max_turns,
        model=model.api_id,
        effort=model.effort,
        cwd=home,
        cli_path=str(cli_path),
        env=env,
        extra_args={"no-session-persistence": None},
        verbatim_prompts=True,
        stderr=_drop,
        can_use_tool=_permissions(json_schema, web_search=web_search),
    )
    if json_schema is not None:
        options.output_format = {
            "type": "json_schema",
            "schema": clean_schema(json_schema.schema),
        }
    return options


def _drop(_line: str) -> None:
    """The CLI's stderr, which may quote the prompt: read and dropped."""


# --- the response ---------------------------------------------------------------


def usage_of(usage: dict | None) -> LLMUsage:
    """Normalized usage, as anthropic_api.usage_of counts it; $0 and
    billed to the subscription."""
    usage = usage or {}

    def number(key: str) -> int:
        value = usage.get(key)
        return int(value) if isinstance(value, (int, float)) and value > 0 else 0

    read = number("cache_read_input_tokens")
    return LLMUsage(
        input_tokens=number("input_tokens") + read + number("cache_creation_input_tokens"),
        cached_tokens=read,
        output_tokens=number("output_tokens"),
        cost_usd=decimal.Decimal(0),
        billing="subscription",
    )


def _links_in_text(text: str) -> list[dict]:
    """The `Links: [...]` array of the search tool's text result."""
    found: list[dict] = []
    decoder = json.JSONDecoder()
    start = 0
    while True:
        at = text.find("Links:", start)
        if at < 0:
            return found
        bracket = text.find("[", at)
        if bracket < 0:
            return found
        try:
            value, end = decoder.raw_decode(text, bracket)
        except ValueError:
            start = bracket + 1
            continue
        if isinstance(value, list):
            found.extend(item for item in value if isinstance(item, dict))
        start = end


def _hits(items: Any) -> list[dict]:
    """`{url, title}` dicts out of a search result's `content`/`results`."""
    out: list[dict] = []
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("url"), str):
            out.append(item)
        elif isinstance(item.get("content"), list):
            out.extend(hit for hit in item["content"] if isinstance(hit, dict))
    return out


class _Collector:
    """Walks the message stream of one call."""

    def __init__(self, searched: bool) -> None:
        self.searched = searched
        self.search_ids: set[str] = set()
        self.urls: dict[str, Citation] = {}
        self.init_ok: bool | None = None
        self.refused = False
        self.assistant_error: str | None = None

    def citation(self, hit: dict) -> None:
        url = hit.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return
        if url in self.urls:
            return
        title = hit.get("title")
        self.urls[url] = Citation(url=url, title=title if isinstance(title, str) else None)

    def assistant(self, message) -> None:
        if getattr(message, "error", None):
            self.assistant_error = message.error
        if getattr(message, "stop_reason", None) == "refusal":
            self.refused = True
        if not self.searched:
            return
        for block in message.content or []:
            name = getattr(block, "name", None)
            block_id = getattr(block, "id", None)
            # The CLI's own tool, or the API's server-side one when the
            # CLI delegates to it.
            if isinstance(block_id, str) and name in (SEARCH_TOOL, "web_search"):
                self.search_ids.add(block_id)
            # A server-side search answers inside the assistant turn.
            if type(block).__name__ == "ServerToolResultBlock" and block.tool_use_id in self.search_ids:
                content = block.content if isinstance(block.content, dict) else {}
                for hit in _hits(content.get("content")):
                    self.citation(hit)

    def user(self, message) -> None:
        if not self.searched or not isinstance(message.content, list):
            return
        ours = [
            block
            for block in message.content
            if getattr(block, "tool_use_id", None) in self.search_ids
        ]
        if not ours:
            return
        result = getattr(message, "tool_use_result", None)
        if isinstance(result, dict):
            for hit in _hits(result.get("results")):
                self.citation(hit)
        for block in ours:
            content = getattr(block, "content", None)
            if isinstance(content, str):
                texts = [content]
            elif isinstance(content, list):
                texts = [
                    part.get("text") for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                ]
            else:
                texts = []
            for text in texts:
                for hit in _links_in_text(text):
                    self.citation(hit)


def _status_error(status: Any, text: str) -> LLMError | LLMRetryableError | None:
    """An API status (the result's `api_error_status`), mapped; None for
    a 429, which the caller turns into a cooldown."""
    if not isinstance(status, int):
        return None
    if status == 429:
        return None
    if status >= 500:
        return LLMRetryableError(retry_after=None)
    if status in (401, 403):
        return LLMError("sub_auth")
    if status == 404 or "model" in text:
        return LLMError("sub_model")
    return LLMError("sub_error")


class ClaudeSubBackend:
    """The calls. One per process, installed by app/main.py."""

    def __init__(
        self,
        token: str,
        *,
        limits: LimitStore | None,
        timeout_s: float = 90.0,
        search_turns: int = 3,
        query_fn: Callable | None = None,
        cli_path: Path = WRAPPER,
        bundled: Path | None = None,
    ) -> None:
        if not token:
            raise ValueError("CLAUDE_CODE_OAUTH_TOKEN is empty")
        if query_fn is None:
            from claude_agent_sdk import query as query_fn
        self._token = token
        self._limits = limits
        self._timeout_s = timeout_s
        self._search_turns = search_turns
        self._query = query_fn
        self._cli_path = cli_path
        self._bundled = bundled
        # The outage latch: the code of the failure the owner was last
        # told about (None while calls succeed), and one waiting to be told.
        self._outage: str | None = None
        self._pending: str | None = None

    def take_notice(self) -> str | None:
        code, self._pending = self._pending, None
        return code

    def _unavailable(self, code: str) -> LLMError:
        if self._outage != code:
            self._outage = code
            self._pending = code
        return LLMError(code)

    async def complete(
        self,
        model_id: str,
        messages: list[LLMMessage],
        *,
        max_tokens: int,
        json_schema: JSONSchema | None = None,
        web_search: WebSearch | None = None,
    ) -> LLMResponse:
        model = known(model_id)
        if model is None:
            raise LLMError("unknown_claude_sub_model")
        system_prompt, prompt = split_messages(messages)
        if self._limits is not None:
            await self._limits.check()
        home = tempfile.mkdtemp(prefix="echo-claude-")
        try:
            options = build_options(
                model,
                system_prompt,
                token=self._token,
                home=home,
                max_tokens=max_tokens,
                json_schema=json_schema,
                web_search=web_search,
                search_turns=self._search_turns,
                cli_path=self._cli_path,
                bundled=self._bundled or bundled_cli(),
            )
            response = await self._run(model, prompt, options, json_schema, web_search=web_search)
        finally:
            shutil.rmtree(home, ignore_errors=True)
        self._outage = None
        self._pending = None
        return response

    async def _run(self, model, prompt, options, json_schema, web_search=None) -> LLMResponse:
        from claude_agent_sdk import (
            AssistantMessage,
            ClaudeSDKError,
            CLINotFoundError,
            RateLimitEvent,
            ResultMessage,
            SystemMessage,
            UserMessage,
        )

        collector = _Collector(searched=web_search is not None)
        result = None
        try:
            async with asyncio.timeout(self._timeout_s):
                async with contextlib.aclosing(
                    self._query(prompt=prompt, options=options)
                ) as stream:
                    async for message in stream:
                        if isinstance(message, SystemMessage):
                            if message.subtype == "init":
                                source = (message.data or {}).get("apiKeySource")
                                collector.init_ok = source == "none"
                                if not collector.init_ok:
                                    raise self._unavailable("billing_source")
                        elif isinstance(message, RateLimitEvent):
                            if self._limits is not None:
                                await self._limits.record(message.rate_limit_info)
                        elif isinstance(message, AssistantMessage):
                            if collector.init_ok is not True:
                                raise self._unavailable("billing_source")
                            collector.assistant(message)
                        elif isinstance(message, UserMessage):
                            collector.user(message)
                        elif isinstance(message, ResultMessage):
                            result = message
                            break
        except (LLMError, LLMRetryableError):
            raise
        except TimeoutError:
            _log_failure("sub_timeout")
            raise LLMError("sub_timeout") from None
        except CLINotFoundError:
            _log_failure("sub_cli")
            raise LLMError("sub_cli") from None
        except ClaudeSDKError as exc:
            # ResultError (an error result, then a non-zero exit) carries
            # the API status; anything else is the process itself.
            status = getattr(exc, "api_error_status", None)
            if status == 429:
                raise await self._busy() from None
            mapped = _status_error(status, "")
            if isinstance(mapped, LLMError) and mapped.args[0] in UNAVAILABLE:
                raise self._unavailable(mapped.args[0]) from None
            if mapped is not None:
                raise mapped from None
            _log_failure(type(exc).__name__)
            raise LLMRetryableError(retry_after=None) from None

        if result is None or collector.init_ok is not True:
            raise self._unavailable("billing_source")
        return await self._answer(model, result, collector, json_schema, web_search=web_search)

    async def _busy(self) -> SubscriptionBusy:
        until = (
            await self._limits.cool_down()
            if self._limits is not None
            else datetime.datetime.now(datetime.UTC) + COOLDOWN
        )
        return SubscriptionBusy(until)

    async def _answer(
        self, model, result, collector, json_schema, web_search=None
    ) -> LLMResponse:
        if collector.refused or result.stop_reason == "refusal":
            raise LLMError("refusal")
        error = collector.assistant_error
        if error in ("authentication_failed", "billing_error"):
            raise self._unavailable("sub_auth")
        if error == "rate_limit":
            raise await self._busy()
        if error == "server_error":
            raise LLMRetryableError(retry_after=None)
        usage = usage_of(result.usage)
        citations = tuple(collector.urls.values())
        if result.is_error:
            status = result.api_error_status
            if status == 429:
                raise await self._busy()
            # Relay's heuristic for a model the plan does not include:
            # an error that names "model". Only the word is looked for;
            # the text itself is never kept or logged.
            text = f"{result.result or ''} {' '.join(result.errors or [])}".lower()
            mapped = _status_error(status, text)
            if mapped is None:
                if web_search is not None and citations and result.subtype == "error_max_turns":
                    # The search ran and its results are in; the turns
                    # ran out before the model's (discarded) prose.
                    return self._response(model, "", usage, citations, "length")
                if "model" in text and result.subtype != "error_max_turns":
                    mapped = LLMError("sub_model")
                else:
                    mapped = LLMError(result.subtype if result.subtype in _SUBTYPES else "sub_error")
            if isinstance(mapped, LLMError) and mapped.args[0] in UNAVAILABLE:
                raise self._unavailable(mapped.args[0])
            raise mapped
        if web_search is not None and json_schema is None:
            # The OpenRouter route's contract: URLs only, no prose.
            return self._response(model, "", usage, citations, "stop")
        if web_search is not None:
            # `find_sites`: the structured answer is the result, kept with
            # the citations; prose without one is no answer at all.
            if result.structured_output is None:
                raise LLMError("empty_completion")
            text = json.dumps(result.structured_output, ensure_ascii=False)
            return self._response(model, text, usage, citations, "stop")
        if json_schema is not None and result.structured_output is not None:
            text = json.dumps(result.structured_output, ensure_ascii=False)
        else:
            text = result.result or ""
        if not text.strip():
            raise LLMError("empty_completion")
        return self._response(model, text, usage, (), "stop")

    @staticmethod
    def _response(model, text, usage, citations, finish) -> LLMResponse:
        return LLMResponse(
            text=text,
            usage=usage,
            # The id the role names, so the ledger labels the row with it.
            model=model.id,
            citations=citations,
            finish_reason=finish,
        )

    async def close(self) -> None:
        """Nothing is held between calls."""


def _log_failure(code: str) -> None:
    logger.warning(
        "claude_sub call failed", extra={"event": "claude_sub_call", "error_code": code}
    )
