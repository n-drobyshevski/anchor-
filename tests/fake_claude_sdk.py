"""A stand-in for `claude_agent_sdk.query` (app/llm/claude_sub.py).

No test ever starts the real Claude Code CLI: `ClaudeSubBackend` takes a
`query_fn`, and `FakeQuery` is one. It records what each call was asked
(the prompt and the `ClaudeAgentOptions`) and plays back a script of
real SDK message objects, so the backend reads exactly the types it
reads in production. A script item may also be:

- an exception, raised at that point of the stream;
- an async callable taking the options, awaited at that point (how a
  test plays the CLI asking `can_use_tool` mid-call);
- `HANG`, which sleeps until the backend's timeout cancels the call.
"""

from __future__ import annotations

import asyncio
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

HANG = object()


def init(api_key_source: str = "none") -> SystemMessage:
    """The CLI's first message: how it is signed in."""
    return SystemMessage(subtype="init", data={"apiKeySource": api_key_source, "tools": []})


def assistant(text: str = "", *, error: str | None = None, stop_reason: str | None = None,
              blocks: list | None = None) -> AssistantMessage:
    content = list(blocks or [])
    if text:
        content.append(TextBlock(text=text))
    return AssistantMessage(
        content=content, model="claude-sonnet-5-5", error=error, stop_reason=stop_reason
    )


def search_use(tool_id: str = "toolu_1", query: str = "q") -> AssistantMessage:
    """The model asking for the CLI's WebSearch tool."""
    return assistant(blocks=[ToolUseBlock(id=tool_id, name="WebSearch", input={"query": query})])


def search_result(
    tool_id: str = "toolu_1", *, hits: list[dict] | None = None, text: str | None = None
) -> UserMessage:
    """The search tool's result, in its structured form (`hits`) and/or
    its text form (`text`, the "Links: [...]" line)."""
    structured = None
    if hits is not None:
        structured = {
            "query": "q",
            "results": [{"tool_use_id": "srvtoolu_1", "content": hits}],
            "durationSeconds": 1.0,
        }
    return UserMessage(
        content=[ToolResultBlock(tool_use_id=tool_id, content=text or "")],
        tool_use_result=structured,
    )


def rate_limit(
    *, status: str = "allowed", kind: str = "five_hour", utilization: float | None = 0.1,
    resets_at: int | None = None, overage_status: str | None = None,
) -> RateLimitEvent:
    return RateLimitEvent(
        rate_limit_info=RateLimitInfo(
            status=status, resets_at=resets_at, rate_limit_type=kind,
            utilization=utilization, overage_status=overage_status,
        ),
        uuid="u",
        session_id="s",
    )


def result(
    text: str | None = "ok", *, structured: Any = None, is_error: bool = False,
    subtype: str = "success", status: int | None = None, stop_reason: str | None = "end_turn",
    errors: list[str] | None = None, usage: dict | None = None,
) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=10,
        duration_api_ms=8,
        is_error=is_error,
        num_turns=1,
        session_id="s",
        stop_reason=stop_reason,
        total_cost_usd=0.01,
        usage=usage if usage is not None else {
            "input_tokens": 100,
            "cache_read_input_tokens": 20,
            "cache_creation_input_tokens": 5,
            "output_tokens": 30,
        },
        result=text,
        structured_output=structured,
        errors=errors,
        api_error_status=status,
    )


def plain(text: str = "ok", **kwargs) -> list:
    """A whole successful plain call."""
    return [init(), assistant(text), result(text, **kwargs)]


class FakeQuery:
    """`query_fn` for `ClaudeSubBackend`: one script per call, in order."""

    def __init__(self, *scripts: list) -> None:
        self._scripts = list(scripts)
        self.calls: list[tuple[str, Any]] = []
        self.closed = 0

    @property
    def options(self):
        return self.calls[-1][1]

    @property
    def prompt(self) -> str:
        return self.calls[-1][0]

    def __call__(self, *, prompt: str, options):
        self.calls.append((prompt, options))
        script = self._scripts.pop(0) if self._scripts else plain()
        return self._stream(script, options)

    async def _stream(self, script: list, options):
        try:
            for item in script:
                if item is HANG:
                    await asyncio.sleep(3600)
                elif isinstance(item, BaseException):
                    raise item
                elif callable(item) and not isinstance(item, type):
                    await item(options)
                else:
                    yield item
        finally:
            self.closed += 1


class FakeLimits:
    """`LimitStore` without a database: what was recorded, and a switch
    for "busy"."""

    def __init__(self, busy_until=None) -> None:
        self.busy_until = busy_until
        self.recorded: list = []
        self.cooldowns = 0
        self.checks = 0

    async def check(self) -> None:
        from app.llm.provider import SubscriptionBusy

        self.checks += 1
        if self.busy_until is not None:
            raise SubscriptionBusy(self.busy_until)

    async def record(self, info) -> None:
        self.recorded.append(info)

    async def cool_down(self):
        import datetime

        self.cooldowns += 1
        return datetime.datetime(2026, 12, 11, 12, 15, tzinfo=datetime.UTC)
