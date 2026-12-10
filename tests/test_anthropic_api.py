"""The Anthropic route (app/llm/anthropic_api.py): the conversation in the
Messages API's shape, the request each Claude model gets, the response
normalized back, the error mapping, the routing in OpenRouterProvider,
the catalog's checks and the boot check. No network: the SDK client is a
fake that records what it was asked."""

from __future__ import annotations

import decimal
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from app.config import Settings, check_runtime_settings
from app.llm import anthropic_api, catalog
from app.llm import models as llm_models
from app.llm.openrouter import OpenRouterProvider
from app.llm.provider import (
    JSONSchema,
    LLMError,
    LLMMessage,
    LLMRetryableError,
    WebSearch,
)

OPUS = "anthropic-api/claude-opus-5-5"
SONNET = "anthropic-api/claude-sonnet-5-5"
HAIKU = "anthropic-api/claude-haiku-5-5"


def _m(role, content):
    return LLMMessage(role=role, content=content)


@pytest.fixture(autouse=True)
def _no_backend():
    yield
    anthropic_api.install(None)
    llm_models.install(None)


# --- the conversation's shape --------------------------------------------------


def test_leading_system_goes_top_level_and_the_now_block_after_the_user():
    system, turns = anthropic_api.to_anthropic(
        [
            _m("system", "persona"),
            _m("system", "pinned"),
            _m("user", "u1"),
            _m("assistant", "a1"),
            _m("system", "now"),
            _m("user", "u2"),
        ]
    )
    assert system == [{"type": "text", "text": "persona"}, {"type": "text", "text": "pinned"}]
    assert turns == [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "system", "content": "now"},
    ]


def test_a_held_system_lands_between_a_user_and_an_assistant_turn():
    _system, turns = anthropic_api.to_anthropic(
        [_m("user", "u1"), _m("system", "s"), _m("user", "u2"), _m("assistant", "a"), _m("user", "u3")]
    )
    assert [t["role"] for t in turns] == ["user", "user", "system", "assistant", "user"]


def test_an_opening_assistant_turn_gets_the_marker_and_empties_are_dropped():
    _system, turns = anthropic_api.to_anthropic(
        [_m("system", "p"), _m("assistant", "a"), _m("user", "  "), _m("user", "u")]
    )
    assert turns[0] == {"role": "user", "content": anthropic_api.OPENING_MARKER}
    assert [t["content"] for t in turns] == [anthropic_api.OPENING_MARKER, "a", "u"]


@pytest.mark.parametrize(
    "messages",
    [
        [_m("system", "only")],
        [_m("user", "u"), _m("assistant", "prefill")],
    ],
)
def test_nothing_to_send_or_a_prefill_is_refused(messages):
    with pytest.raises(LLMError):
        anthropic_api.to_anthropic(messages)


def test_clean_schema_drops_what_structured_outputs_refuses():
    schema = {
        "type": "object",
        "properties": {
            "n": {"type": "integer", "minimum": 0, "maximum": 5},
            "s": {"type": "string", "maxLength": 10, "pattern": "x"},
            "a": {"type": "array", "items": {"type": "object", "properties": {}}, "maxItems": 3},
        },
        "required": ["n", "s", "a"],
    }
    cleaned = anthropic_api.clean_schema(schema)
    assert cleaned["additionalProperties"] is False
    assert cleaned["properties"]["n"] == {"type": "integer"}
    assert cleaned["properties"]["s"] == {"type": "string"}
    assert cleaned["properties"]["a"] == {
        "type": "array",
        "items": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    assert cleaned["required"] == ["n", "s", "a"]


# --- the request per model -------------------------------------------------------


def test_opus_thinks_at_low_effort_with_headroom_and_a_fallback():
    request = anthropic_api.build_request(
        anthropic_api.MODELS[OPUS], [_m("user", "u")], max_tokens=400, json_schema=None
    )
    assert request["model"] == "claude-opus-5-5"
    assert request["max_tokens"] == 400 + anthropic_api.THINKING_HEADROOM
    assert "thinking" not in request
    assert request["output_config"] == {"effort": "low"}
    assert request["betas"] == [anthropic_api.FALLBACK_BETA]
    assert request["fallbacks"] == "default"
    assert request["cache_control"] == {"type": "ephemeral"}
    for absent in ("temperature", "top_p", "top_k", "tools", "tool_choice", "metadata"):
        assert absent not in request


def test_sonnet_and_haiku_turn_thinking_off_their_own_way():
    sonnet = anthropic_api.build_request(
        anthropic_api.MODELS[SONNET], [_m("user", "u")], max_tokens=700, json_schema=None
    )
    haiku = anthropic_api.build_request(
        anthropic_api.MODELS[HAIKU], [_m("user", "u")], max_tokens=700, json_schema=None
    )
    assert sonnet["thinking"] == {"type": "between_tools"}
    assert sonnet["max_tokens"] == 700
    assert sonnet["fallbacks"] == "default"
    assert haiku["thinking"] == {"type": "disabled"}
    assert "fallbacks" not in haiku and "betas" not in haiku


def test_a_json_role_sends_its_schema_as_output_format():
    schema = JSONSchema(name="x", schema={"type": "object", "properties": {"k": {"type": "string"}}})
    request = anthropic_api.build_request(
        anthropic_api.MODELS[HAIKU], [_m("system", "s"), _m("user", "u")], max_tokens=400, json_schema=schema
    )
    assert request["output_config"]["format"] == {
        "type": "json_schema",
        "schema": {"type": "object", "properties": {"k": {"type": "string"}}, "additionalProperties": False},
    }
    assert request["system"] == [{"type": "text", "text": "s"}]


# --- the call --------------------------------------------------------------------


class _Messages:
    def __init__(self, result):
        self.result = result
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class _Client:
    def __init__(self, result):
        self.messages = _Messages(result)
        self.beta = SimpleNamespace(messages=self.messages)
        self.closed = False

    async def close(self):
        self.closed = True


def _response(text="привет", stop="end_turn", **usage):
    content = [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)]
    numbers = {"input_tokens": 100, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 50, "output_tokens": 20}
    numbers.update(usage)
    return SimpleNamespace(content=content, stop_reason=stop, usage=SimpleNamespace(**numbers), model="claude-x")


async def test_complete_returns_the_text_and_normalized_usage():
    client = _Client(_response())
    backend = anthropic_api.AnthropicBackend("", client=client)
    response = await backend.complete(SONNET, [_m("user", "u")], max_tokens=700)
    assert response.text == "привет"
    assert response.model == SONNET
    assert (response.usage.input_tokens, response.usage.cached_tokens, response.usage.output_tokens) == (1050, 900, 20)
    assert response.usage.cost_usd is None
    assert response.finish_reason == "stop"
    assert client.messages.kwargs["model"] == "claude-sonnet-5-5"
    await backend.close()
    assert client.closed is False  # injected: not ours to close


@pytest.mark.parametrize("result", [_response(stop="refusal"), _response(text="  ")])
async def test_a_refusal_or_an_empty_reply_is_an_error(result):
    backend = anthropic_api.AnthropicBackend("", client=_Client(result))
    with pytest.raises(LLMError):
        await backend.complete(HAIKU, [_m("user", "u")], max_tokens=100)


def _status_error(cls, status, headers=None):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(status, headers=headers or {}, request=request)
    return cls("echoed prompt text", response=response, body=None)


async def test_errors_map_to_retryable_or_not_and_carry_no_text():
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    cases = [
        (anthropic.APIConnectionError(request=request), LLMRetryableError),
        (_status_error(anthropic.RateLimitError, 429, {"retry-after": "7"}), LLMRetryableError),
        (_status_error(anthropic.InternalServerError, 529), LLMRetryableError),
        (_status_error(anthropic.BadRequestError, 400), LLMError),
    ]
    for exc, expected in cases:
        backend = anthropic_api.AnthropicBackend("", client=_Client(exc))
        with pytest.raises(expected) as raised:
            await backend.complete(HAIKU, [_m("user", "u")], max_tokens=100)
        assert "echoed" not in str(raised.value)
    backend = anthropic_api.AnthropicBackend(
        "", client=_Client(_status_error(anthropic.RateLimitError, 429, {"retry-after": "7"}))
    )
    with pytest.raises(LLMRetryableError) as raised:
        await backend.complete(HAIKU, [_m("user", "u")], max_tokens=100)
    assert raised.value.retry_after == 7.0


async def test_an_unknown_model_is_never_sent():
    client = _Client(_response())
    backend = anthropic_api.AnthropicBackend("", client=client)
    with pytest.raises(LLMError):
        await backend.complete("anthropic-api/claude-something", [_m("user", "u")], max_tokens=100)
    assert client.messages.kwargs is None


# --- routing in OpenRouterProvider -----------------------------------------------


class _FakeBackend:
    def __init__(self):
        self.calls = []

    async def complete(self, model_id, messages, *, max_tokens, json_schema=None):
        self.calls.append((model_id, max_tokens, json_schema))
        return SimpleNamespace(text="ok", model=model_id)


class _OpenRouterCompletions:
    def __init__(self):
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        raise RuntimeError("stop here")


def _provider(model, client=None):
    completions = _OpenRouterCompletions()
    provider = OpenRouterProvider(
        api_key="k",
        model=model,
        max_tokens=400,
        temperature=0.0,
        data_collection="deny",
        client=client or SimpleNamespace(chat=SimpleNamespace(completions=completions)),
    )
    return provider, completions


async def test_an_anthropic_model_goes_to_the_backend_with_the_roles_cap_and_schema():
    backend = _FakeBackend()
    anthropic_api.install(backend)
    provider, completions = _provider(HAIKU)
    schema = JSONSchema(name="x", schema={"type": "object"})
    response = await provider.complete([_m("user", "u")], conversation_id="c", json_schema=schema)
    assert response.text == "ok"
    assert backend.calls == [(HAIKU, 400, schema)]
    assert completions.kwargs is None


async def test_without_a_backend_an_anthropic_model_is_refused_not_rerouted():
    provider, completions = _provider(HAIKU)
    with pytest.raises(LLMError):
        await provider.complete([_m("user", "u")], conversation_id="c")
    assert completions.kwargs is None


async def test_a_searched_call_on_an_anthropic_role_uses_the_env_model_on_openrouter():
    backend = _FakeBackend()
    anthropic_api.install(backend)

    class _Resolver:
        def effective(self, role):
            return HAIKU

    provider, completions = _provider("google/gemini-env")
    provider._resolver, provider._role = _Resolver(), "safety"
    with pytest.raises(LLMError):  # the fake OpenRouter client stops the call
        await provider.complete([_m("user", "u")], conversation_id="c", web_search=WebSearch())
    assert completions.kwargs["model"] == "google/gemini-env"
    assert backend.calls == []


# --- the catalog's checks --------------------------------------------------------


def _settings(**overrides):
    return Settings(
        _env_file=None, MODE="polling", TELEGRAM_BOT_TOKEN="1:x", ALLOWED_CHAT_ID=1,
        DATABASE_URL="postgresql+asyncpg://x/y", OPENROUTER_API_KEY="k", **overrides,
    )


class _Unreachable:
    async def fetch_model(self, model_id):
        raise AssertionError("OpenRouter must not be asked")


async def test_validate_choice_on_the_anthropic_route(sessionmaker):
    settings = _settings()
    resolver = llm_models.ModelResolver(settings, sessionmaker)
    off = await catalog.validate_choice("cheap", HAIKU, resolver, settings, _Unreachable())
    assert off.code == "anthropic_off"
    assert catalog.choices_for("cheap", settings) == catalog.choices_for("cheap", settings)
    assert not any(anthropic_api.is_anthropic(c.id) for c in catalog.choices_for("cheap", settings))

    anthropic_api.install(_FakeBackend())
    ok = await catalog.validate_choice("safety", OPUS, resolver, settings, _Unreachable())
    assert ok.ok
    assert ok.prices.price_in == decimal.Decimal(4) and ok.prices.price_out == decimal.Decimal(20)
    unknown = await catalog.validate_choice("cheap", "anthropic-api/claude-x", resolver, settings, _Unreachable())
    assert unknown.code == "anthropic_unknown"
    shadow = await catalog.validate_choice("welfare_shadow", HAIKU, resolver, settings, _Unreachable())
    assert shadow.code == "not_decisions"
    ids = [c.id for c in catalog.choices_for("persona", settings)]
    assert ids[-3:] == [OPUS, SONNET, HAIKU]
    assert not any(anthropic_api.is_anthropic(c.id) for c in catalog.choices_for("welfare_shadow", settings))


async def test_catalog_prices_an_anthropic_model_without_openrouter():
    prices = await catalog.ModelCatalog(None, _settings()).prices(SONNET)
    assert (prices.price_in, prices.price_cached, prices.price_out) == (
        decimal.Decimal(2), decimal.Decimal("0.10"), decimal.Decimal(10),
    )


# --- boot ------------------------------------------------------------------------


def test_an_env_model_on_the_route_needs_the_key_and_a_known_id():
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        check_runtime_settings(_settings(LLM_MODEL_CHEAP=HAIKU))
    with pytest.raises(SystemExit, match="only"):
        check_runtime_settings(_settings(LLM_MODEL_CHEAP="anthropic-api/claude-x", ANTHROPIC_API_KEY="a"))
