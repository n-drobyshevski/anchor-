"""Endpoints only the Telegram Mini App may call (docs/miniapp/README.md).

These cover what the browser web UI is refused (app/web/ingress.py's
BLOCKED_COMMANDS / BLOCKED_CALLBACK_PREFIX): `/find`, the «Я бы
запомнил» card, `/skills`, «Продлить» on an access window, and starting
a check-in. The Mini App may have them because its session was signed in
by Telegram itself (initData, app/web/miniapp.py): whoever holds it is
already inside the user's Telegram. A browser session -- passphrase plus
a code, possibly a stolen cookie -- still gets 403 `miniapp_only`, so
these stay exactly as closed to the browser as before.

It also switches models (Настройки › Модели): the chat menu's curated
picks, checked and stored exactly as there.

Still chat-only everywhere: /export, /delete, /weblogout, linking
accounts, and opening an access window that is closed (only *extending*
an open one is here, the same as the reminder's «Продлить», and
*closing* one early: it only takes access away, like `/vault notes off`
and `/claude library off`).

A feature whose flag is off (RECALL_ENABLED, MEMORY_CONFIRM_ENABLED,
SKILLS_ENABLED) answers 404 `off`. Every write: the shared panel-write
bucket, `checkin_core.clear_awaiting`, the core call, an invalidate.
Silent in Telegram, except check-in start, which *is* the Telegram
check-in: it asks the first question in the chat (the web check-in's
replies go to the web sink, app/web/sink.py, which the Mini App does not
show), and the Mini App then closes itself.

Logs carry event names and ids only, never a fact, a skill or a query.
"""

from __future__ import annotations

import asyncio
import logging

from aiohttp import web

from app.config import Settings
from app.core import access_windows, memory_confirm, recall, skills, turn
from app.core import claude_write_limits as write_limits
from app.core import checkin as checkin_core
from app.core.state import get_state
from app.llm import anthropic_api, claude_sub
from app.llm import catalog as model_catalog
from app.llm import models as llm_models
from app.tg import checkin as checkin_ui
from app.tg.menu import MODEL_ROLE_LABELS, _lens_garden
from app.vault import consent as vault_consent
from app.web import auth, oauth_store
from app.web.hub import WebHub
from app.web.http import _cookie_settings, _json, _rate_limited, _read_body, _session_via
from app.web.panels._common import path_id, valid_text

logger = logging.getLogger(__name__)

RECALL_QUERY_MAX = 200


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


async def _guard(request: web.Request, flag: str | None = None) -> web.Response | None:
    """401 with no session, 403 for a browser session, 404 when `flag`
    (a Settings attribute) is off. None: go on."""
    via = await _session_via(request)
    if via is None:
        return _json(401, {"error": "unauthenticated"})
    if via != auth.VIA_MINIAPP:
        return _json(403, {"error": "miniapp_only"})
    if flag is not None and not getattr(request.app["settings"], flag):
        return _json(404, {"error": "off"})
    return None


async def _write_guard(request: web.Request, flag: str | None = None) -> web.Response | None:
    error = await _guard(request, flag)
    if error is not None:
        return error
    retry = request.app["web_rate_limiter"].check_panel_write()
    if retry is not None:
        return _rate_limited(retry)
    return None


def _hub(request: web.Request) -> WebHub:
    return request.app["web_hub"]


# --- overview ------------------------------------------------------------


async def _access_dto(session, settings: Settings, clock) -> dict:
    state = await get_state(session)
    notes = None
    if settings.VAULT_MODE != "off":
        notes = {"on": bool(state.notes_consent), "until": _iso(state.notes_consent_until)}
    library = None
    if settings.CLAUDE_ACCESS_ENABLED:
        connection = await oauth_store.current_connection(session, clock)
        library = {
            "connected": connection is not None,
            "on": bool(connection and connection.library_read),
            "until": _iso(connection.library_until) if connection else None,
        }
    return {"notes": notes, "library": library}


async def get_overview(request: web.Request) -> web.Response:
    """What the Mini App's Настройки and Память screens need beyond the
    existing /api/state and /api/settings: which Mini-App-only features
    are on, the confirm switch, counts, the access windows' deadlines,
    the models (read-only) and the quiet hours."""
    error = await _guard(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        confirm = None
        if settings.MEMORY_CONFIRM_ENABLED:
            confirm = {
                "on": await memory_confirm.confirming(session, settings),
                "pending": len(await memory_confirm.pending(session)),
            }
        skill_counts = None
        if settings.SKILLS_ENABLED:
            skill_counts = {
                "active": len(await skills.active_skills(session)),
                "drafts": len(await skills.drafts(session, skills.PROPOSED)),
                "max": settings.SKILLS_MAX_ACTIVE,
            }
        access = await _access_dto(session, settings, clock)
    return _json(
        200,
        {
            "features": {
                "recall": settings.RECALL_ENABLED,
                "memory_confirm": settings.MEMORY_CONFIRM_ENABLED,
                "skills": settings.SKILLS_ENABLED,
                "garden": _lens_garden(settings),
                "research": settings.RESEARCH_ENABLED,
            },
            "confirm": confirm,
            "skills": skill_counts,
            "access": access,
            "models": [
                {"role": role, "label": MODEL_ROLE_LABELS[role], "model": llm_models.effective_model(settings, role)}
                for role in llm_models.ROLES
            ],
            "quiet": {
                "start": settings.QUIET_START.strftime("%H:%M"),
                "end": settings.QUIET_END.strftime("%H:%M"),
            },
            "checkins": {
                "morning": settings.MORNING_TIME.strftime("%H:%M"),
                "evening": settings.EVENING_TIME.strftime("%H:%M"),
            },
        },
    )


# --- «Я бы запомнил» (memory confirmation) ------------------------------

CONFIRM = "MEMORY_CONFIRM_ENABLED"


def _candidate_dto(row) -> dict:
    return {
        "id": row.id,
        "kind": row.kind,
        "text": row.text,
        "updates": row.supersedes_id,
        "created_at": _iso(row.created_at),
    }


async def get_candidates(request: web.Request) -> web.Response:
    error = await _guard(request, CONFIRM)
    if error is not None:
        return error
    _settings, sessionmaker, _clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        rows = await memory_confirm.pending(session)
    return _json(200, {"candidates": [_candidate_dto(row) for row in rows]})


async def _decide_one(request: web.Request, accept: bool) -> web.Response:
    candidate_id = path_id(request)
    if candidate_id is None:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request, CONFIRM)
    if error is not None:
        return error
    _settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        decision = await memory_confirm.decide(
            session, clock, candidate_id, accept=accept, message_id=None
        )
    if decision.outcome == "stale":
        return _json(409, {"error": "stale"})
    _hub(request).publish_invalidate("memory")
    return _json(200, {"outcome": decision.outcome, "memory_id": decision.memory_id})


async def post_accept(request: web.Request) -> web.Response:
    return await _decide_one(request, True)


async def post_reject(request: web.Request) -> web.Response:
    return await _decide_one(request, False)


async def _decide_every(request: web.Request, accept: bool) -> web.Response:
    error = await _write_guard(request, CONFIRM)
    if error is not None:
        return error
    _settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        count = await memory_confirm.decide_all(session, clock, accept=accept, message_id=None)
    _hub(request).publish_invalidate("memory")
    return _json(200, {"decided": count})


async def post_accept_all(request: web.Request) -> web.Response:
    return await _decide_every(request, True)


async def post_reject_all(request: web.Request) -> web.Response:
    return await _decide_every(request, False)


async def post_confirm(request: web.Request) -> web.Response:
    """«Спрашивать перед записью»: the same switch as /menu → Память."""
    error = await _guard(request, CONFIRM)
    if error is not None:
        return error
    body, error = await _read_body(request)
    if error is not None:
        return error
    on = body.get("on")
    if not isinstance(on, bool):
        return _json(400, {"error": "bad_request"})
    retry = request.app["web_rate_limiter"].check_panel_write()
    if retry is not None:
        return _rate_limited(retry)
    _settings, sessionmaker, _clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        await memory_confirm.set_confirm(session, on)
    logger.info("memory confirm set from the mini app", extra={"event": "miniapp_confirm_on" if on else "miniapp_confirm_off"})
    _hub(request).publish_invalidate("settings")
    return _json(200, {"on": on})


# --- Приёмы (/skills) ------------------------------------------------------

SKILLS = "SKILLS_ENABLED"


async def get_skills(request: web.Request) -> web.Response:
    error = await _guard(request, SKILLS)
    if error is not None:
        return error
    settings, sessionmaker, _clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        active = await skills.active_skills(session)
        proposed = await skills.drafts(session, skills.PROPOSED)
        retired = await skills.drafts(session, skills.RETIRED)
    return _json(
        200,
        {
            "max": settings.SKILLS_MAX_ACTIVE,
            "active": [{"id": row.id, "text": row.text, "pinned": row.pinned} for row in active],
            "drafts": [
                {"id": row.id, "text": row.text, "updates": row.supersedes_memory_id}
                for row in proposed
            ],
            "retired": [{"id": row.id, "text": row.text} for row in retired],
        },
    )


def _outcome_response(outcome: skills.Outcome) -> web.Response:
    if outcome.outcome == skills.STALE:
        return _json(409, {"error": "stale"})
    if outcome.outcome == skills.FULL:
        return _json(409, {"error": "full"})
    if outcome.outcome == skills.REFUSED:
        return _json(400, {"error": "refused", "reason": outcome.reason})
    return _json(
        200,
        {"outcome": outcome.outcome, "memory_id": outcome.memory_id, "retired_id": outcome.retired_id},
    )


async def post_adopt(request: web.Request) -> web.Response:
    draft_id = path_id(request)
    if draft_id is None:
        return _json(404, {"error": "not_found"})
    error = await _guard(request, SKILLS)
    if error is not None:
        return error
    body, error = await _read_body(request)
    if error is not None:
        return error
    text = body.get("text")
    if text is not None and (not valid_text(text) or len(text) > skills.TEXT_MAX * 2):
        return _json(400, {"error": "bad_request"})
    retry = request.app["web_rate_limiter"].check_panel_write()
    if retry is not None:
        return _rate_limited(retry)
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        outcome = await skills.adopt_draft(
            session, settings, clock, draft_id, message_id=None, text=text
        )
    if outcome.outcome in (skills.ADOPTED, skills.KNOWN):
        _hub(request).publish_invalidate("memory")
    return _outcome_response(outcome)


async def post_decline(request: web.Request) -> web.Response:
    draft_id = path_id(request)
    if draft_id is None:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request, SKILLS)
    if error is not None:
        return error
    _settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        outcome = await skills.decline_draft(session, clock, draft_id, message_id=None)
    return _outcome_response(outcome)


async def post_forget_skill(request: web.Request) -> web.Response:
    memory_id = path_id(request)
    if memory_id is None:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request, SKILLS)
    if error is not None:
        return error
    _settings, sessionmaker, _clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        forgotten = await skills.forget_skill(session, memory_id)
    if not forgotten:
        return _json(409, {"error": "stale"})
    _hub(request).publish_invalidate("memory")
    return _json(200, {"ok": True})


async def post_restore(request: web.Request) -> web.Response:
    draft_id = path_id(request)
    if draft_id is None:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request, SKILLS)
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        outcome = await skills.restore(session, settings, clock, draft_id)
    if outcome.outcome in (skills.ADOPTED, skills.KNOWN):
        _hub(request).publish_invalidate("memory")
    return _outcome_response(outcome)


# --- Найти в прошлом (/find) -----------------------------------------------


async def get_recall(request: web.Request) -> web.Response:
    error = await _guard(request, "RECALL_ENABLED")
    if error is not None:
        return error
    query = request.query.get("q", "")
    if not valid_text(query) or len(query) > RECALL_QUERY_MAX:
        return _json(400, {"error": "bad_request"})
    settings, sessionmaker, _clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        hits = await recall.search(session, query, limit=settings.RECALL_MAX_SCENES)
    logger.info(
        "recall from the mini app",
        extra={"event": "miniapp_recall", "count": -1 if hits is None else len(hits)},
    )
    if hits is None:
        return _json(200, {"searchable": False, "scenes": []})
    return _json(
        200,
        {
            "searchable": True,
            "scenes": [
                {
                    "scene_id": hit.scene_id,
                    "started_at": _iso(hit.started_at),
                    "snippets": [
                        {"role": s.role, "text": s.text, "at": _iso(s.at)} for s in hit.snippets
                    ],
                }
                for hit in hits
            ],
        },
    )


# --- «Продлить» an access window ------------------------------------------


async def post_extend(request: web.Request) -> web.Response:
    kind = request.match_info["kind"]
    if kind not in access_windows.KINDS:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    if kind == access_windows.NOTES and settings.VAULT_MODE == "off":
        return _json(404, {"error": "off"})
    if kind == access_windows.LIBRARY and not settings.CLAUDE_ACCESS_ENABLED:
        return _json(404, {"error": "off"})
    async with sessionmaker() as session:
        # Only an open window: opening a closed one stays a chat command
        # (/vault notes on, /claude library on), as the module says.
        if await access_windows.is_closed(session, clock, kind):
            return _json(409, {"error": "closed"})
        await checkin_core.clear_awaiting(session)
        until = await access_windows.extend(session, settings, clock, kind)
        access = await _access_dto(session, settings, clock)
    if until is None:
        return _json(409, {"error": "closed"})
    logger.info("access window extended from the mini app", extra={"event": "miniapp_extend", "kind": kind})
    _hub(request).publish_invalidate("settings")
    return _json(200, {"until": _iso(until), "access": access})


async def post_close(request: web.Request) -> web.Response:
    """Close an open access window now: `/vault notes off` (which also
    drops what was read from notes, rebuilt when reopened) or `/claude
    library off` (which also turns writing off). Reopening stays a chat
    command. Closing one already closed is a no-op 200."""
    kind = request.match_info["kind"]
    if kind not in access_windows.KINDS:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    if kind == access_windows.NOTES and settings.VAULT_MODE == "off":
        return _json(404, {"error": "off"})
    if kind == access_windows.LIBRARY and not settings.CLAUDE_ACCESS_ENABLED:
        return _json(404, {"error": "off"})
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        if kind == access_windows.NOTES:
            await vault_consent.set_notes_consent(session, False, until=None)
        else:
            await oauth_store.set_library(session, clock, False)
        access = await _access_dto(session, settings, clock)
    logger.info("access window closed from the mini app", extra={"event": "miniapp_close", "kind": kind})
    _hub(request).publish_invalidate("settings")
    return _json(200, {"access": access})


# --- models ---------------------------------------------------------------
#
# The curated picks of ⚙️ Настройки › 🧠 Модели (MODEL_CHOICES, plus the
# Anthropic route's Claude models while ANTHROPIC_API_KEY connects it,
# and, for the roles allowed on it, the subscription's Claude models
# while CLAUDE_SUB_ENABLED connects that route), checked by the same
# `validate_choice` and stored by the same resolver,
# so a switch here is the switch the chat menu makes. A custom id
# (✏️ «Своя модель») stays a chat prompt: the Mini App offers only the
# list. Audited with source "web".


class _NoCatalog:
    """A web app built without main()'s catalog (a test): no prices, and
    `validate_choice` sees OpenRouter as unreachable, which still lets a
    curated pick through, exactly like the chat menu's outage."""

    async def prices(self, model_id: str):
        if anthropic_api.is_anthropic(model_id):
            return model_catalog.anthropic_prices(model_id)
        return llm_models.NO_PRICES

    async def fetch_model(self, model_id: str):
        raise model_catalog.CatalogUnreachable("no catalog")

    async def probe_decisions(self, model_id: str):
        raise model_catalog.CatalogUnreachable("no catalog")


def _catalog(request: web.Request):
    return request.app.get("model_catalog") or _NoCatalog()


def _price(value) -> str | None:
    return None if value is None else format(value.normalize(), "f")


def _route(model_id: str) -> str:
    """Where a model is served from: "anthropic" (the API key),
    "claude-sub" (the owner's Claude subscription, app/llm/claude_sub.py)
    or "openrouter"."""
    if anthropic_api.is_anthropic(model_id):
        return "anthropic"
    if claude_sub.is_claude_sub(model_id):
        return "claude-sub"
    return "openrouter"


async def _models_dto(request: web.Request) -> dict:
    settings: Settings = request.app["settings"]
    resolver = llm_models.installed()
    catalog = _catalog(request)
    roles = []
    ids: set[str] = set()
    for role in llm_models.ROLES:
        effective = (
            resolver.effective(role) if resolver is not None else llm_models.env_model(settings, role)
        )
        choices = model_catalog.choices_for(role, settings)
        ids.update(choice.id for choice in choices)
        if effective:
            ids.add(effective)
        roles.append((role, effective, choices))
    ordered = sorted(ids)
    found = await asyncio.gather(*(catalog.prices(model) for model in ordered))
    prices = dict(zip(ordered, found))

    def priced(model_id: str) -> dict:
        # A subscription model has no per-token price: its badge says so.
        p = None if claude_sub.is_claude_sub(model_id) else prices.get(model_id)
        if p is None or not p.usable():
            return {"price_in": None, "price_out": None}
        return {"price_in": _price(p.price_in), "price_out": _price(p.price_out)}

    return {
        "editable": resolver is not None,
        "anthropic": anthropic_api.available(),
        "claude_sub": claude_sub.available(),
        "roles": [
            {
                "role": role,
                "label": MODEL_ROLE_LABELS[role],
                "model": effective,
                "route": _route(effective) if effective else None,
                **priced(effective),
                "default": resolver.default(role) if resolver is not None else effective,
                "overridden": bool(resolver is not None and resolver.overridden(role)),
                "follows_safety": bool(resolver is not None and resolver.follows_safety(role)),
                "can_off": role == llm_models.OFF_ROLE,
                "choices": [
                    {
                        "id": choice.id,
                        "label": choice.label,
                        "route": _route(choice.id),
                        **priced(choice.id),
                    }
                    for choice in choices
                ],
            }
            for role, effective, choices in roles
        ],
    }


async def get_models(request: web.Request) -> web.Response:
    """Every role: its model, where it is served from, its default, and
    the picks it may switch to, with prices (best effort: an OpenRouter
    outage leaves them null)."""
    error = await _guard(request)
    if error is not None:
        return error
    return _json(200, await _models_dto(request))


def _role_of(request: web.Request) -> str | None:
    role = request.match_info.get("role", "")
    return role if role in llm_models.ROLES else None


async def post_model(request: web.Request) -> web.Response:
    """Switch a role to one of its offered picks ("" switches the welfare
    shadow off). 409 with the refusal's code and text when
    `validate_choice` says no."""
    role = _role_of(request)
    if role is None:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request)
    if error is not None:
        return error
    body, error = await _read_body(request)
    if error is not None:
        return error
    if not isinstance(body.get("model"), str):
        return _json(400, {"error": "invalid"})
    settings: Settings = request.app["settings"]
    model = body["model"].strip()
    offered = {choice.id for choice in model_catalog.choices_for(role, settings)}
    if model not in offered and not (model == "" and role == llm_models.OFF_ROLE):
        return _json(400, {"error": "not_offered"})
    resolver = llm_models.installed()
    if resolver is None:
        return _json(503, {"error": "unavailable"})
    if model == resolver.effective(role) and (
        resolver.overridden(role) or not resolver.follows_safety(role)
    ):
        return _json(200, {"model": model, "changed": False})
    verdict = await model_catalog.validate_choice(
        role, model, resolver, settings, _catalog(request)
    )
    if not verdict.ok:
        logger.info(
            "model choice refused in the mini app",
            extra={"event": "model_choice_refused", "kind": role, "error_code": verdict.code},
        )
        return _json(409, {"error": verdict.code, "message": verdict.message})
    _settings, sessionmaker, _clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        await session.commit()
    new = await resolver.set(role, verdict.model, verdict.prices, source="web")
    logger.info("model switched from the mini app", extra={"event": "miniapp_model_set", "kind": role})
    _hub(request).publish_invalidate("settings")
    return _json(200, {"model": new, "changed": True})


async def post_model_reset(request: web.Request) -> web.Response:
    """↩️ «По умолчанию»: drop the role's own pick."""
    role = _role_of(request)
    if role is None:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request)
    if error is not None:
        return error
    resolver = llm_models.installed()
    if resolver is None:
        return _json(503, {"error": "unavailable"})
    if not resolver.overridden(role):
        return _json(200, {"model": resolver.effective(role), "changed": False})
    if not model_catalog._independence(role, resolver.default(role), resolver):
        code = "judge_equals_persona"
        return _json(409, {"error": code, "message": model_catalog.REFUSALS[code]})
    _settings, sessionmaker, _clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        await session.commit()
    await resolver.reset(role, source="web")
    logger.info("model reset from the mini app", extra={"event": "miniapp_model_reset", "kind": role})
    _hub(request).publish_invalidate("settings")
    return _json(200, {"model": resolver.effective(role), "changed": True})


# --- check-in -------------------------------------------------------------


async def post_checkin_start(request: web.Request) -> web.Response:
    """The Telegram /checkin, started from the Mini App: the first
    question arrives in the chat, where the rest of the check-in runs."""
    error = await _write_guard(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, bot = _cookie_settings(request)
    async with sessionmaker() as session:
        user_state = await get_state(session)
    await turn.ensure_scene(sessionmaker, settings, clock)
    await checkin_ui.start(
        sessionmaker, bot, clock, chat_id=settings.ALLOWED_CHAT_ID, timezone=user_state.timezone
    )
    logger.info("check-in started from the mini app", extra={"event": "miniapp_checkin_start"})
    _hub(request).publish_invalidate("checkin")
    return _json(200, {"ok": True})


async def post_claude_lift(request: web.Request) -> web.Response:
    """Lift Claude's write caps for `hours` (1..24), the same
    `lift_and_push` as `/claude limits off`. 404 while Claude access is
    off."""
    error = await _guard(request, "CLAUDE_ACCESS_ENABLED")
    if error is not None:
        return error
    body, error = await _read_body(request)
    if error is not None:
        return error
    hours = body.get("hours", write_limits.LIFT_DEFAULT_HOURS)
    if isinstance(hours, bool) or not isinstance(hours, int):
        return _json(400, {"error": "bad_request"})
    if not 1 <= hours <= write_limits.LIFT_MAX_HOURS:
        return _json(422, {"error": "invalid", "detail": "out_of_range"})
    retry = request.app["web_rate_limiter"].check_panel_write()
    if retry is not None:
        return _rate_limited(retry)
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        until, pushed = await write_limits.lift_and_push(session, settings, clock, hours)
    _hub(request).publish_invalidate("state")
    return _json(200, {"until": _iso(until), "vault_pending": pushed is False})


async def post_claude_restore(request: web.Request) -> web.Response:
    """Put Claude's write caps back before the lift ends
    (`/claude limits on`)."""
    error = await _write_guard(request, "CLAUDE_ACCESS_ENABLED")
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        _until, pushed = await write_limits.lift_and_push(session, settings, clock, None)
    _hub(request).publish_invalidate("state")
    return _json(200, {"until": None, "vault_pending": pushed is False})


def register(app: web.Application) -> None:
    """Called from app/web/miniapp.py's setup_miniapp."""
    r = app.router
    r.add_get("/api/miniapp/overview", get_overview)
    r.add_get("/api/miniapp/candidates", get_candidates)
    r.add_post("/api/miniapp/candidates/all/accept", post_accept_all)
    r.add_post("/api/miniapp/candidates/all/reject", post_reject_all)
    r.add_post("/api/miniapp/candidates/{id}/accept", post_accept)
    r.add_post("/api/miniapp/candidates/{id}/reject", post_reject)
    r.add_post("/api/miniapp/confirm", post_confirm)
    r.add_get("/api/miniapp/skills", get_skills)
    r.add_post("/api/miniapp/skills/drafts/{id}/adopt", post_adopt)
    r.add_post("/api/miniapp/skills/drafts/{id}/decline", post_decline)
    r.add_post("/api/miniapp/skills/retired/{id}/restore", post_restore)
    r.add_post("/api/miniapp/skills/{id}/forget", post_forget_skill)
    r.add_get("/api/miniapp/recall", get_recall)
    r.add_post("/api/miniapp/access/{kind}/extend", post_extend)
    r.add_post("/api/miniapp/access/{kind}/close", post_close)
    r.add_post("/api/miniapp/checkin/start", post_checkin_start)
    r.add_post("/api/miniapp/claude-limits/lift", post_claude_lift)
    r.add_post("/api/miniapp/claude-limits/restore", post_claude_restore)
    r.add_get("/api/miniapp/models", get_models)
    r.add_post("/api/miniapp/models/{role}/reset", post_model_reset)
    r.add_post("/api/miniapp/models/{role}", post_model)
