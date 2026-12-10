"""Claude models straight through Anthropic's Messages API.

A model id `anthropic-api/<claude id>` (e.g. `anthropic-api/claude-sonnet-5-5`)
is not sent to OpenRouter: `OpenRouterProvider.complete` hands the call to
the `AnthropicBackend` app/main.py installed here, with the role's own
output cap and its JSON schema, and gets an `LLMResponse` back. Everything
above the provider seam stays as it is -- a role is pointed at such an id
the same way as at any other (⚙️ Настройки › 🧠 Модели, or the Mini App),
and the resolver, the ledger and the audit never learn the difference.

**Only the models in `MODELS`.** Each needs its own request shape: the
current Claude models reject `temperature`, Opus 5.5 cannot turn thinking
off, Sonnet 5.5 turns it off with `between_tools`, Haiku 5.5 with
`disabled`. A custom id would mean guessing that shape, so
`app/llm/catalog.py` refuses any `anthropic-api/` id not listed here.

**Why a registry, not a constructor argument.** The providers are built in
six places (app/main.py, the judge, the garden, the suggester), each with
its own `(settings, client)` signature that eval/run.py also calls. The
backend is installed once, like the model resolver (app/llm/models.py),
and read at request time; with nothing installed (no ANTHROPIC_API_KEY,
the offline eval, a test) an `anthropic-api/` model is refused with
`LLMError`, never sent anywhere else.

**What is sent.** The conversation exactly as `prompt.py` built it, in
Anthropic's shape (`to_anthropic`): the leading system messages become the
top-level `system` (with automatic prompt caching, so the persona prefix
is read from cache on the next turn), and a later system message (the
"## Сейчас" block, which comes just before the user's text) is moved to
right after that text, the one place a mid-conversation system message may
stand. No tools, no web search (a searched call goes to OpenRouter on the
role's env model instead: OpenRouterProvider.complete), no metadata, no
user id.

**Privacy.** OpenRouter's `data_collection=deny` does not apply here:
Anthropic keeps API inputs and outputs under the retention of the account
the key belongs to (docs/privacy.md). The route is used only when the
user sets ANTHROPIC_API_KEY *and* points a role at an `anthropic-api/`
model.

Retries live in core/turn.py, as for OpenRouter: the client is built with
`max_retries=0`, and errors map to `LLMRetryableError` / `LLMError`
carrying only the exception's class name.
"""

from __future__ import annotations

import decimal
import logging
import re
from typing import NamedTuple

import anthropic
from anthropic import AsyncAnthropic

from app.llm.provider import (
    JSONSchema,
    LLMError,
    LLMMessage,
    LLMResponse,
    LLMRetryableError,
    LLMUsage,
)

logger = logging.getLogger(__name__)

PREFIX = "anthropic-api/"
REQUEST_TIMEOUT_SECONDS = 90.0
# Server-side refusal fallback (Opus 5.5 and Sonnet 5.5): a request a
# safety classifier declines is re-run by Anthropic on the model it
# recommends for that refusal category, inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Opus 5.5 always thinks, and thinking counts against max_tokens. Its
# effort is pinned low and this much room is added on top of the role's
# own cap, so a 400-token classifier reply is not eaten by its thinking.
THINKING_HEADROOM = 4000
# A conversation that opens with an assistant turn (a transcript window
# cut after a user message) gets this neutral marker before it: the
# Messages API wants the first message to be the user's.
OPENING_MARKER = "[начало фрагмента переписки]"

_PER_MILLION = decimal.Decimal(1_000_000)
# JSON-schema keywords Anthropic's structured outputs do not accept. The
# reply is validated in code after parsing whatever the schema says
# (app/core/extract.py and friends), so dropping them loses nothing.
_UNSUPPORTED_SCHEMA_KEYS = frozenset({
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "pattern",
    "minItems", "maxItems", "uniqueItems",
})
_REASON_RE = re.compile(r"^[a-z_]{1,40}$")


class ClaudeModel(NamedTuple):
    """One model this route serves, with its request shape and prices
    (USD per million tokens, Anthropic's list prices of 2026-11)."""

    api_id: str
    label: str
    price_in: decimal.Decimal
    price_cached: decimal.Decimal
    price_out: decimal.Decimal
    # The `thinking` field to send, or None to leave it out (thinking on).
    thinking: dict | None
    # `output_config.effort`, or None for the model's default.
    effort: str | None
    # Ask for the server-side refusal fallback (not offered on Haiku 5.5).
    fallbacks: bool

    @property
    def id(self) -> str:
        """The id a role is pointed at."""
        return PREFIX + self.api_id


def _d(value: str) -> decimal.Decimal:
    return decimal.Decimal(value)


MODELS: dict[str, ClaudeModel] = {
    model.id: model
    for model in (
        ClaudeModel(
            "claude-opus-5-5", "Claude Opus 5.5",
            _d("4"), _d("0.20"), _d("20"),
            thinking=None, effort="low", fallbacks=True,
        ),
        ClaudeModel(
            "claude-sonnet-5-5", "Claude Sonnet 5.5",
            _d("2"), _d("0.10"), _d("10"),
            thinking={"type": "between_tools"}, effort=None, fallbacks=True,
        ),
        ClaudeModel(
            "claude-haiku-5-5", "Claude Haiku 5.5",
            _d("0.10"), _d("0.01"), _d("0.50"),
            thinking={"type": "disabled"}, effort=None, fallbacks=False,
        ),
    )
}


def is_anthropic(model_id: str) -> bool:
    """True for an id this route (and only this route) serves."""
    return model_id.startswith(PREFIX)


def known(model_id: str) -> ClaudeModel | None:
    return MODELS.get(model_id)


# --- the installed backend ----------------------------------------------------

_installed: AnthropicBackend | None = None


def install(backend: AnthropicBackend | None) -> None:
    """Register (or, with None, remove) the process's backend. Only
    app/main.py calls this, and only when ANTHROPIC_API_KEY is set."""
    global _installed
    _installed = backend


def installed() -> AnthropicBackend | None:
    return _installed


def available() -> bool:
    """An `anthropic-api/` model can be called right now."""
    return _installed is not None


# --- request shaping ------------------------------------------------------------

def clean_schema(schema):
    """`schema` without the keywords structured outputs refuses, and with
    `additionalProperties: false` on every object (which it requires)."""
    if isinstance(schema, list):
        return [clean_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    cleaned = {
        key: clean_schema(value)
        for key, value in schema.items()
        if key not in _UNSUPPORTED_SCHEMA_KEYS
    }
    if cleaned.get("type") == "object" or "properties" in cleaned:
        cleaned["additionalProperties"] = False
    return cleaned


def to_anthropic(messages: list[LLMMessage]) -> tuple[list[dict], list[dict]]:
    """`(system, messages)` in the Messages API's shape.

    - Leading system messages become the top-level `system` blocks.
    - A later system message is held and placed after the next user turn
      that is followed by an assistant turn, else at the very end (after
      the last user turn): a mid-conversation system message must follow
      a user turn and be last or followed by an assistant turn.
    - Empty messages are dropped (an empty text block is a 400).
    - A conversation that opens with the assistant gets OPENING_MARKER
      as its first user message.

    Raises LLMError when nothing is left to send or the conversation ends
    on an assistant turn (a prefill, which these models refuse).
    """
    system: list[dict] = []
    index = 0
    while index < len(messages) and messages[index].role == "system":
        if messages[index].content.strip():
            system.append({"type": "text", "text": messages[index].content})
        index += 1

    out: list[dict] = []
    held: list[str] = []
    for message in messages[index:]:
        if not message.content.strip():
            continue
        if message.role == "system":
            held.append(message.content)
            continue
        if message.role == "assistant":
            if not out:
                out.append({"role": "user", "content": OPENING_MARKER})
            elif held and out[-1]["role"] == "user":
                # After a user turn and followed by this assistant one:
                # a legal place for what was held.
                out.extend({"role": "system", "content": text} for text in held)
                held = []
        out.append({"role": message.role, "content": message.content})
    if held:
        if not out or out[-1]["role"] != "user":
            raise LLMError("misplaced_system")
        # The usual case: prompt.py's "## Сейчас" block, which stood just
        # before the user's text, goes right after it, as the last entry.
        out.extend({"role": "system", "content": text} for text in held)
    if not out:
        raise LLMError("no_messages")
    last_turn = next((m["role"] for m in reversed(out) if m["role"] != "system"), None)
    if last_turn != "user":
        raise LLMError("ends_with_assistant")
    return system, out


def build_request(
    model: ClaudeModel,
    messages: list[LLMMessage],
    *,
    max_tokens: int,
    json_schema: JSONSchema | None,
) -> dict:
    """The keyword arguments for `client.beta.messages.create`."""
    system, turns = to_anthropic(messages)
    request: dict = {
        "model": model.api_id,
        "max_tokens": max_tokens + (THINKING_HEADROOM if model.thinking is None else 0),
        "messages": turns,
        # Automatic caching: the last cacheable block is written to (and
        # next time read from) the prompt cache.
        "cache_control": {"type": "ephemeral"},
    }
    if system:
        request["system"] = system
    if model.thinking is not None:
        request["thinking"] = model.thinking
    output_config: dict = {}
    if model.effort is not None:
        output_config["effort"] = model.effort
    if json_schema is not None:
        output_config["format"] = {
            "type": "json_schema",
            "schema": clean_schema(json_schema.schema),
        }
    if output_config:
        request["output_config"] = output_config
    if model.fallbacks:
        request["betas"] = [FALLBACK_BETA]
        request["fallbacks"] = "default"
    return request


# --- the response ---------------------------------------------------------------

_FINISH = {"end_turn": "stop", "max_tokens": "length", "stop_sequence": "stop", "refusal": "content_filter"}


def _reason(value) -> str | None:
    return value if isinstance(value, str) and _REASON_RE.match(value) else None


def usage_of(response) -> LLMUsage:
    """Normalized usage. `input_tokens` counts every prompt token (Anthropic
    reports cache reads and writes apart from it), `cached_tokens` the
    ones read from cache -- the convention OpenRouter's usage follows."""
    usage = getattr(response, "usage", None)
    plain = int(getattr(usage, "input_tokens", 0) or 0)
    read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
    written = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
    output = int(getattr(usage, "output_tokens", 0) or 0)
    return LLMUsage(
        input_tokens=plain + read + written,
        cached_tokens=read,
        output_tokens=output,
        cost_usd=None,
    )


def text_of(response) -> str:
    return "".join(
        block.text
        for block in getattr(response, "content", None) or []
        if getattr(block, "type", None) == "text" and getattr(block, "text", None)
    )


class AnthropicBackend:
    """The client and the call. One per process, installed by app/main.py."""

    def __init__(self, api_key: str, client: AsyncAnthropic | None = None) -> None:
        if client is None and not api_key:
            raise ValueError("ANTHROPIC_API_KEY is empty")
        self._owns_client = client is None
        self._client = client if client is not None else AsyncAnthropic(
            api_key=api_key,
            max_retries=0,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )

    async def complete(
        self,
        model_id: str,
        messages: list[LLMMessage],
        *,
        max_tokens: int,
        json_schema: JSONSchema | None = None,
    ) -> LLMResponse:
        model = known(model_id)
        if model is None:
            raise LLMError("unknown_anthropic_model")
        request = build_request(model, messages, max_tokens=max_tokens, json_schema=json_schema)
        try:
            response = await self._client.beta.messages.create(**request)
        except anthropic.APIConnectionError:
            raise LLMRetryableError(retry_after=None) from None
        except anthropic.RateLimitError as exc:
            raise LLMRetryableError(retry_after=_retry_after(exc)) from None
        except anthropic.APIStatusError as exc:
            # 529 (overloaded) and every other 5xx are worth another try.
            if exc.status_code >= 500:
                raise LLMRetryableError(retry_after=_retry_after(exc)) from None
            raise LLMError(type(exc).__name__) from None
        except Exception as exc:  # noqa: BLE001 - any other vendor failure is non-retryable
            raise LLMError(type(exc).__name__) from None

        stop = getattr(response, "stop_reason", None)
        if stop == "refusal":
            # The whole chain (the model and its fallback, if any)
            # declined. Never read content past a refusal.
            raise LLMError("refusal")
        text = text_of(response)
        if not text.strip():
            raise LLMError("empty_completion")
        return LLMResponse(
            text=text,
            usage=usage_of(response),
            # The id the role names, so the ledger prices the row at the
            # prices stored with the override (app/llm/models.py).
            model=model.id,
            finish_reason=_FINISH.get(stop) if isinstance(stop, str) else None,
            native_finish_reason=_reason(stop),
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.close()


def _retry_after(exc) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        value = float(headers.get("retry-after"))
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None
