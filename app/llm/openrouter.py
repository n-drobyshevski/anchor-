"""OpenRouter implementation of `LLMProvider`, via the `openai` SDK's Chat
Completions API.

All vendor-specific knowledge (field names, error types, request shape)
lives here; app/llm/provider.py and everything above it never imports
`openai`.

Retries live in core/turn.py, not here or in the SDK — build the client
with `max_retries=0` explicitly. The SDK's own default (max_retries=2)
would otherwise stack with turn.py's loop: turn.py retries up to 2
times, and if each of those 3 attempts silently retried twice more
inside the SDK, one turn could cost up to 9 HTTP attempts. Explicit
max_retries=0 makes the intent visible instead of inherited from a
default, and it is also the only way `FakeLLMProvider` can exercise
turn.py's retry behavior in tests without a real network: if the SDK
retried internally, a "raise twice then succeed" fake would never be
reachable from turn.py's own loop.

timeout=90.0 overrides the SDK's 10-minute default, which is far too
long to hold a Telegram chat turn open.

2c adds structured outputs. OpenRouter reports that Cydonia's only
provider (Parasail) supports `structured_outputs`, but a *declared*
capability is not a verified one, which is why `structured_outputs`
is a constructor flag fed from LLM_STRUCTURED_OUTPUTS: if a live call
turns out to reject `response_format`, one env var turns it off
without a code change, and app/core/extract.py still parses and
validates the reply exactly as it did before. Strict schema is a
reliability feature here, never a correctness one.

Runtime model choice (docs/decisions.md) adds `resolver=` and `role=`
to both providers: given them, the model is asked of
app/llm/models.py's `ModelResolver` on every request instead of being
the one the constructor was handed, so a switch made in ⚙️ Настройки ›
🧠 Модели reaches the very next call. Without them nothing changes --
the constructor's `model` is used as before, and it stays in `_model`
either way, the role's env default, which is what the tests and the
offline eval (eval/run.py, eval/welfare.py, scripts/smoke.py, which
stay on env) read.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import TYPE_CHECKING

import openai
from openai import AsyncOpenAI

from app.llm import anthropic_api, claude_sub
from app.llm.provider import (
    Choice,
    ChoiceAnswer,
    Citation,
    DecisionResponse,
    JSONSchema,
    LLMError,
    LLMMessage,
    LLMResponse,
    LLMRetryableError,
    LLMUsage,
    WebSearch,
)

if TYPE_CHECKING:
    from app.llm.models import ModelResolver

logger = logging.getLogger(__name__)

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
REQUEST_TIMEOUT_SECONDS = 90.0

# Retained for the Phase 4 research search module (app/research/search.py,
# milestone 4c); unused since milestone 4a removed /search. Kept as a
# constant rather than a setting: Exa is the only search engine that
# module will use, and a knob for it would only grow the config surface
# without a second value ever exercising it.
WEB_SEARCH_ENGINE = "exa"

# Overrides OpenRouter's default search_prompt, which tells the model to
# cite its sources as markdown links in the reply. We are not reading
# the reply: app/research/search.py keeps the `url_citation`
# annotations and throws the prose away (plan section 6). So the prompt
# asks for the shortest possible completion instead -- the annotations
# are attached by OpenRouter from the search itself, not written by the
# model, so nothing is lost by the model saying almost nothing.
#
# This does not make the completion free: the plugin injects the search
# excerpts into the prompt as input tokens either way. It only stops us
# paying for output we discard.
RESEARCH_SEARCH_PROMPT = (
    "Ниже результаты поиска. Ответь одним словом: готово."
)

# A searched call with a JSON schema (app/research/search.py's
# `find_sites`, «Подобрать сайты») is the other case: its answer *is*
# read, so RESEARCH_SEARCH_PROMPT's «one word» would talk the model out
# of the very thing asked for -- with LLM_STRUCTURED_OUTPUTS off it
# answers «готово» and the run fails to parse; with the schema on it
# leans to an empty list. This one sends the model back to the request
# above and its format instead.
SCHEMA_SEARCH_PROMPT = (
    "Ниже результаты поиска. Используй их, чтобы выполнить запрос выше, и "
    "ответь только JSON в заданном там формате, без пояснений."
)


def build_client(api_key: str) -> AsyncOpenAI:
    """Construct the AsyncOpenAI client pointed at OpenRouter.

    max_retries=0: see module docstring — retries belong to turn.py only.
    """
    return AsyncOpenAI(
        api_key=api_key,
        base_url=OPENROUTER_BASE_URL,
        max_retries=0,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )


def _check_resolver(resolver, role: str | None) -> None:
    """`resolver` and `role` come as a pair: a resolver with no role has
    nothing to resolve, and a role with no resolver would silently run
    on the constructor's model while looking switchable."""
    if (resolver is None) != (role is None):
        raise ValueError("resolver= and role= must be given together")
    if resolver is not None:
        from app.llm.models import ROLES

        if role not in ROLES:
            raise ValueError(f"unknown model role {role!r}")


def _resolved(resolver, role: str | None, model: str) -> str:
    """The resolver's effective model for `role`, else the fixed one."""
    if resolver is None:
        return model
    return resolver.effective(role)


def _extract_text(response) -> str:
    """response.choices[0].message.content, guarded against an empty
    choices list and a falsy (None or empty-string) content.

    Raising here on an unexpected shape is deliberate: a silently empty
    reply would be indistinguishable from the model actually having
    nothing to say, and that must never happen unnoticed (hard
    requirement: never return an empty reply silently).
    """
    choices = getattr(response, "choices", None) or []
    if choices:
        content = choices[0].message.content
        if content:
            return content
    raise LLMError("no message content in OpenRouter response")


def _extract_citations(response) -> tuple[Citation, ...]:
    """The `url_citation` annotations on the assistant message.

    OpenRouter standardises these across every search engine into the
    OpenAI Chat Completion annotation shape (verified against
    https://openrouter.ai/docs/features/web-search on 2026-09-22):

        {"type": "url_citation",
         "url_citation": {"url": ..., "title": ..., "content": ...}}

    Read defensively through both attribute and mapping access: the
    openai SDK models what it knows and leaves the rest in
    `model_extra`, and `annotations` is an OpenRouter addition the SDK
    may or may not have a field for on any given version.

    **`content` is deliberately not read.** It is a two-to-four-thousand
    character excerpt of the page, chosen by a search engine, and plan
    section 2 says the provider's snippets are never distill input --
    we fetch the page ourselves. Not carrying it past this function is
    what makes that structural rather than a promise.

    A malformed annotation is skipped rather than raising: this list is
    a hint about where to look next, and one bad entry is not a reason
    to fail a job that has other candidates.
    """
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ()
    message = choices[0].message
    raw = getattr(message, "annotations", None)
    if raw is None:
        extra = getattr(message, "model_extra", None) or {}
        raw = extra.get("annotations")
    if not isinstance(raw, (list, tuple)):
        return ()

    citations: list[Citation] = []
    for item in raw:
        payload = _field(item, "url_citation")
        if payload is None:
            continue
        url = _field(payload, "url")
        if not isinstance(url, str) or not url:
            continue
        title = _field(payload, "title")
        citations.append(Citation(url=url, title=title if isinstance(title, str) else None))
    return tuple(citations)


def _field(obj, name: str):
    """One field of a value the SDK may have modelled or may have left raw."""
    if isinstance(obj, dict):
        return obj.get(name)
    value = getattr(obj, name, None)
    if value is not None:
        return value
    extra = getattr(obj, "model_extra", None) or {}
    return extra.get(name) if isinstance(extra, dict) else None


def _raise_for_body_error(response) -> None:
    """Classify an `error` object carried in an otherwise-successful body.

    OpenRouter commits the 200 before the upstream provider runs, so a
    provider failure arrives as an `error` object in the response body
    with an empty `choices` list, not as an HTTP status. Without this,
    every such failure falls through to _extract_text and becomes a
    non-retryable LLMError -- and the commonest cause by far is
    transient upstream capacity (code 429/5xx), which is exactly what
    turn.py's retry loop exists for. That matters more here than it
    would for most vendors: Cydonia has exactly one provider
    (Parasail), so there is no second endpoint to fall back to and a
    retry is the only recovery available.

    The error's `message` is deliberately never included: an upstream
    body can echo prompt content back (privacy rule, see app/log.py).
    """
    error = getattr(response, "error", None)
    if error:
        _raise_for_error(error)


def _raise_for_error(error) -> None:
    """Retryable for a 429 or a 5xx code, non-retryable otherwise.
    Shared by the chat body above and the Decisions API's."""
    raw_code = error.get("code") if isinstance(error, dict) else getattr(error, "code", None)
    try:
        code = int(raw_code)
    except (TypeError, ValueError):
        code = None
    if code is not None and (code == 429 or code >= 500):
        raise LLMRetryableError(retry_after=None)
    raise LLMError(f"openrouter body error code={code}")


_FINISH_REASON = re.compile(r"[a-z_]{1,24}")
_NATIVE_FINISH_REASON = re.compile(r"[A-Za-z_]{1,32}")


def _extract_finish_reason(response) -> str | None:
    """choices[0].finish_reason when it is a short enum-like word, else
    None: it is logged, so nothing free-form gets through."""
    choices = getattr(response, "choices", None) or []
    reason = getattr(choices[0], "finish_reason", None) if choices else None
    if isinstance(reason, str) and _FINISH_REASON.fullmatch(reason):
        return reason
    return None


def _extract_native_finish_reason(response) -> str | None:
    """OpenRouter's `native_finish_reason` (not an openai SDK field, so
    it survives only as an extra attribute), when it is a short word."""
    choices = getattr(response, "choices", None) or []
    reason = getattr(choices[0], "native_finish_reason", None) if choices else None
    if isinstance(reason, str) and _NATIVE_FINISH_REASON.fullmatch(reason):
        return reason
    return None


def _extract_usage(response) -> LLMUsage:
    usage = getattr(response, "usage", None)
    if usage is None:
        return LLMUsage(
            input_tokens=0,
            cached_tokens=0,
            output_tokens=0,
            cost_usd=None,
        )
    # prompt_tokens_details is itself optional on some responses/models.
    details = getattr(usage, "prompt_tokens_details", None)
    cached_tokens = getattr(details, "cached_tokens", 0) or 0
    # `cost` is a non-standard field OpenRouter adds to the response;
    # the openai SDK's pydantic models use extra="allow" so it survives
    # onto the object without being a declared field, hence getattr.
    cost = getattr(usage, "cost", None)
    cost_usd = Decimal(str(cost)) if cost is not None else None
    return LLMUsage(
        input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        cached_tokens=cached_tokens,
        output_tokens=getattr(usage, "completion_tokens", 0) or 0,
        cost_usd=cost_usd,
    )


class OpenRouterProvider:
    """`LLMProvider` backed by OpenRouter (model: thedrummer/cydonia-24b-v4.1)
    via the openai SDK's Chat Completions API.

    2a: `client` lets a second instance (the cheap/background provider)
    share the first one's AsyncOpenAI client, and therefore one
    connection pool, instead of opening a second one for what is the
    same host and the same credential. When a client is injected this
    instance does not own it, and close() is a no-op -- whoever built
    the client closes it (app/main.py). `api_key` is then unused and may
    be empty.

    `resolver` and `role` (runtime model choice) come together or not at
    all: with them, every `complete()` sends `resolver.effective(role)`
    and reports it as `LLMResponse.model`, so the ledger row is priced
    and labelled by the model that actually answered; `model` is then
    only the env default the provider was built from. Only the model is
    resolved -- max_tokens, temperature and structured outputs are the
    role's own, whichever model serves it.
    """

    def __init__(
        self,
        api_key: str,
        model: str,
        max_tokens: int,
        temperature: float,
        data_collection: str,
        client: AsyncOpenAI | None = None,
        structured_outputs: bool = True,
        *,
        resolver: ModelResolver | None = None,
        role: str | None = None,
    ) -> None:
        _check_resolver(resolver, role)
        self._owns_client = client is None
        self._client = build_client(api_key) if client is None else client
        self._model = model
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._data_collection = data_collection
        self._structured_outputs = structured_outputs
        self._resolver = resolver
        self._role = role

    @property
    def model(self) -> str:
        """The model the next request will be sent to."""
        return _resolved(self._resolver, self._role, self._model)

    async def complete(
        self,
        messages: list[LLMMessage],
        *,
        conversation_id: str,
        json_schema: JSONSchema | None = None,
        web_search: WebSearch | None = None,
    ) -> LLMResponse:
        # conversation_id is part of the Protocol's call shape but unused
        # here: OpenRouter has no prompt-cache-key field, and Cydonia
        # reports supports_implicit_caching: false, so there is nothing
        # to key a cache on -- cached_tokens will always come back 0.
        #
        # Resolved once, here: the request and the LLMResponse must name
        # the same model even if a switch lands while the call is out.
        model = self.model
        if not model and self._resolver is not None:
            # Only welfare_shadow may resolve to "" (off), and it never
            # runs on a chat provider; refuse rather than send model="".
            # Without a resolver the constructor's model goes out as it
            # always did.
            raise LLMError("no model for this role")
        if anthropic_api.is_anthropic(model):
            if web_search is None:
                # Not OpenRouter's: Anthropic's Messages API, with this
                # role's own cap and schema (app/llm/anthropic_api.py).
                backend = anthropic_api.installed()
                if backend is None:
                    raise LLMError("anthropic_not_configured")
                return await backend.complete(
                    model,
                    messages,
                    max_tokens=self._max_tokens,
                    json_schema=json_schema if self._structured_outputs else None,
                )
            # A searched call needs OpenRouter's web plugin, and the
            # model's prose is thrown away (app/research/search.py), so
            # it runs on the role's env model instead.
            model = self._model
            if anthropic_api.is_anthropic(model):
                raise LLMError("no_search_model")
        if claude_sub.is_claude_sub(model):
            # The owner's Claude subscription, through the Claude Code
            # CLI (app/llm/claude_sub.py): plain and searched calls both,
            # and nothing here falls back to OpenRouter when it refuses
            # or is busy.
            sub = claude_sub.installed()
            if sub is None:
                raise LLMError("claude_sub_off")
            return await sub.complete(
                model,
                messages,
                max_tokens=self._max_tokens,
                json_schema=json_schema if self._structured_outputs else None,
                web_search=web_search,
            )
        extra_body = {"provider": {"data_collection": self._data_collection}}
        request: dict = {}
        if json_schema is not None and self._structured_outputs:
            # require_parameters refuses a provider that would ignore
            # response_format and hand back prose. Failing loudly beats
            # silently returning something the validator then rejects
            # for reasons that look like the model's fault.
            extra_body["provider"]["require_parameters"] = True
            request["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": json_schema.name,
                    "strict": json_schema.strict,
                    "schema": json_schema.schema,
                },
            }
        if web_search is not None:
            # 4c. The ONE request-shaping branch that hands anything to a
            # third party, and the only place in the tree a `plugins`
            # payload is built. tests/test_web_search_isolation.py pins
            # both halves: that no module outside this file constructs
            # the key, and that exactly one call site above the seam
            # passes a WebSearch at all.
            #
            # `plugins` is not `tools`: OpenRouter runs the search
            # itself and injects the results into the prompt. The model
            # is never given anything it can call (safety invariant 4).
            #
            # engine is pinned to Exa rather than left to default.
            # LLM_MODEL_SAFETY is a Google model, and OpenRouter's docs
            # say Google's native search does not support domain
            # filtering -- with the default engine it silently falls
            # back to Exa when filters are set, and with
            # engine="native" it returns a 400. Naming Exa makes the
            # behaviour, and the $0.007 per-request fee, the same
            # whatever LLM_MODEL_SAFETY is pointed at next.
            plugin: dict = {
                "id": "web",
                "engine": WEB_SEARCH_ENGINE,
                "max_results": web_search.max_results,
                "search_prompt": (
                    RESEARCH_SEARCH_PROMPT if json_schema is None else SCHEMA_SEARCH_PROMPT
                ),
            }
            if web_search.include_domains:
                plugin["include_domains"] = list(web_search.include_domains)
            extra_body["plugins"] = [plugin]

        try:
            response = await self._client.chat.completions.create(
                model=model,
                messages=[{"role": m.role, "content": m.content} for m in messages],
                max_tokens=self._max_tokens,
                temperature=self._temperature,
                extra_body=extra_body,
                **request,
                # No HTTP-Referer / X-Title headers here on purpose: both
                # are optional OpenRouter attribution headers that would
                # list this private bot on OpenRouter's public
                # leaderboard. Never pass `tools` either -- this bot has
                # no tool-calling surface (safety invariant 4).
            )
        except openai.APIConnectionError:
            # Covers both APIConnectionError and its subclass
            # APITimeoutError; neither carries a response to read
            # Retry-After from.
            raise LLMRetryableError(retry_after=None) from None
        except openai.RateLimitError as exc:
            raise LLMRetryableError(retry_after=_retry_after(exc)) from None
        except openai.APIStatusError as exc:
            if exc.status_code >= 500:
                raise LLMRetryableError(retry_after=_retry_after(exc)) from None
            raise LLMError(type(exc).__name__) from None
        except Exception as exc:  # noqa: BLE001 - any other vendor failure is non-retryable
            raise LLMError(type(exc).__name__) from None

        # Outside the try on purpose: `except Exception` above would
        # otherwise flatten a LLMRetryableError raised here into a
        # non-retryable LLMError.
        _raise_for_body_error(response)
        # A searched call is allowed to come back with no prose at all:
        # RESEARCH_SEARCH_PROMPT asks for one word, some models answer
        # with none, and the annotations -- the only part we want -- are
        # attached by OpenRouter regardless. _extract_text raises on an
        # empty completion, which is right for every other caller and
        # wrong for this one.
        # A searched call with a schema (app/research/search.py's
        # `find_sites`) keeps its structured answer: that is the result.
        text = (
            "" if web_search is not None and json_schema is None else _extract_text(response)
        )
        usage = _extract_usage(response)
        return LLMResponse(
            text=text,
            usage=usage,
            model=model,
            citations=_extract_citations(response),
            finish_reason=_extract_finish_reason(response),
            native_finish_reason=_extract_native_finish_reason(response),
        )

    def with_max_tokens(self, max_tokens: int) -> OpenRouterProvider:
        """The same model, temperature and client with another output cap
        (app/llm/provider.py's `with_max_tokens`). The sibling never owns
        the client, so closing it is a no-op and this one keeps it.

        It keeps the resolver and the role too, so a distill's wider cap
        still follows the safety role's switch rather than freezing the
        model it happened to resolve to when it was built."""
        return OpenRouterProvider(
            api_key="",
            model=self._model,
            max_tokens=max_tokens,
            temperature=self._temperature,
            data_collection=self._data_collection,
            client=self._client,
            structured_outputs=self._structured_outputs,
            resolver=self._resolver,
            role=self._role,
        )

    def for_role(self, role: str, model: str | None = None) -> OpenRouterProvider:
        """The same cap, temperature and client, bound to another role
        (app/llm/provider.py's `for_role`): research runs with the safety
        provider's settings but resolves its own model. `model` is the
        new role's env default (None keeps this one's). Without a
        resolver the sibling is pinned to that model, as any provider
        built without one is."""
        return OpenRouterProvider(
            api_key="",
            model=model or self._model,
            max_tokens=self._max_tokens,
            temperature=self._temperature,
            data_collection=self._data_collection,
            client=self._client,
            structured_outputs=self._structured_outputs,
            resolver=self._resolver,
            role=role if self._resolver is not None else None,
        )

    async def close(self) -> None:
        """Close the client, unless it was injected and belongs to someone else."""
        if self._owns_client:
            await self._client.close()


# OpenRouter's Decisions API, which serves typed-decision models
# (TypeSafe's Jev). Not under /api/v1, so it is named in full: the SDK
# sends an absolute URL as-is, with the same key and connection pool.
# Request and response shapes verified against
# https://openrouter.ai/docs/api/api-reference/alphadecisions on
# 2026-10-18. "alpha" is OpenRouter's own word for it.
DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"


class OpenRouterDecisionProvider:
    """`DecisionProvider` backed by OpenRouter's Decisions API.

    Shares the chat providers' AsyncOpenAI client (and so their key and
    their connection pool), and never owns it: there is no close().

    Every request asks for both `data_collection` (the bot's own
    LLM_DATA_COLLECTION, "deny" by default) and `zdr`: only endpoints
    that keep no prompts may serve it. When no endpoint qualifies,
    OpenRouter refuses the request rather than routing it anywhere
    else, which is the direction this should fail in -- the only caller
    sends the welfare classifier's input.

    `resolver` and `role` work as on `OpenRouterProvider` (role
    `welfare_shadow`). That role alone may resolve to "" -- switched off
    from the menu -- so `enabled` says whether there is anything to ask,
    and app/core/welfare_shadow.py checks it before every turn; `decide`
    refuses rather than send an empty model if a caller does not.
    """

    def __init__(
        self,
        model: str,
        data_collection: str,
        client: AsyncOpenAI,
        *,
        resolver: ModelResolver | None = None,
        role: str | None = None,
    ) -> None:
        _check_resolver(resolver, role)
        self._model = model
        self._data_collection = data_collection
        self._client = client
        self._resolver = resolver
        self._role = role

    @property
    def model(self) -> str:
        """The model the next decision will be asked of; "" when off."""
        return _resolved(self._resolver, self._role, self._model)

    @property
    def enabled(self) -> bool:
        return bool(self.model)

    async def decide(self, state: str, questions: dict[str, Choice]) -> DecisionResponse:
        model = self.model
        if not model and self._resolver is not None:
            raise LLMError("decision model is off")
        if claude_sub.is_claude_sub(model):
            # The Decisions API is OpenRouter's alone; the subscription
            # route has nothing like it (app/llm/catalog.py refuses the
            # pick, this refuses an env value that slipped through).
            raise LLMError("claude_sub_role")
        body = {
            "model": model,
            "state": state,
            "questions": {
                name: {
                    "type": "choice",
                    "instructions": question.instructions,
                    "criteria": dict(question.criteria),
                }
                for name, question in questions.items()
            },
            "provider": {"data_collection": self._data_collection, "zdr": True},
        }
        try:
            # cast_to=object: the SDK hands back the parsed JSON body.
            payload = await self._client.post(DECISIONS_URL, cast_to=object, body=body)
        except openai.APIConnectionError:
            raise LLMRetryableError(retry_after=None) from None
        except openai.RateLimitError as exc:
            raise LLMRetryableError(retry_after=_retry_after(exc)) from None
        except openai.APIStatusError as exc:
            if exc.status_code >= 500:
                raise LLMRetryableError(retry_after=_retry_after(exc)) from None
            raise LLMError(type(exc).__name__) from None
        except Exception as exc:  # noqa: BLE001 - any other vendor failure is non-retryable
            raise LLMError(type(exc).__name__) from None

        if not isinstance(payload, dict):
            raise LLMError("decisions response is not an object")
        if payload.get("error"):
            _raise_for_error(payload["error"])
        answers = payload.get("answers")
        if not isinstance(answers, dict):
            raise LLMError("decisions response has no answers")
        return DecisionResponse(
            answers={
                name: _choice_answer(answers.get(name), question)
                for name, question in questions.items()
            },
            usage=_decision_usage(payload.get("usage")),
            model=model,
        )


def _number(value) -> float | None:
    """A finite JSON number as a float; None for anything else, bools included."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if value == value and abs(value) != float("inf") else None


def _choice_answer(raw, question: Choice) -> ChoiceAnswer:
    """One answer, checked against the question that was asked.

    The option names are the only strings a decision model can return,
    and each must be one we sent: an answer naming anything else, or
    missing a number, is a malformed response, not a verdict. The
    message never quotes the answer.
    """
    if not isinstance(raw, dict):
        raise LLMError("decisions answer missing")
    choice = raw.get("choice")
    confidence = _number(raw.get("confidence"))
    probabilities = raw.get("probabilities")
    if choice not in question.criteria or confidence is None or not isinstance(probabilities, dict):
        raise LLMError("decisions answer malformed")
    checked: dict[str, float] = {}
    for option, probability in probabilities.items():
        number = _number(probability)
        if option not in question.criteria or number is None:
            raise LLMError("decisions answer malformed")
        checked[option] = number
    return ChoiceAnswer(choice=choice, confidence=confidence, probabilities=checked)


def _decision_usage(raw) -> LLMUsage:
    """The Decisions API's usage block. Output tokens are free and come
    back as zero; `cost` is OpenRouter's own figure, as on a chat call."""
    raw = raw if isinstance(raw, dict) else {}
    input_tokens = _number(raw.get("input_tokens"))
    output_tokens = _number(raw.get("output_tokens"))
    cost = _number(raw.get("cost"))
    return LLMUsage(
        input_tokens=int(input_tokens or 0),
        cached_tokens=0,
        output_tokens=int(output_tokens or 0),
        cost_usd=Decimal(str(cost)) if cost is not None else None,
    )


def _retry_after(exc: openai.APIStatusError) -> float | None:
    """Read Retry-After from the response headers, when present."""
    response = getattr(exc, "response", None)
    if response is None:
        return None
    header = response.headers.get("retry-after")
    if header is None:
        return None
    try:
        return float(header)
    except ValueError:
        return None
