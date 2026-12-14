"""The Mini App's Знания tab (docs/miniapp/README.md): the lens garden and
research. Mini App sessions only, like app/web/miniapp_api.py and for its
reason: Telegram itself signed the session in, so whoever holds it is
already inside the user's Telegram. A browser session gets 403
`miniapp_only`, so the garden's `lg:` buttons, the suggested topics' `is:`
and `/lens` stay as closed to the browser as before (app/web/ingress.py).

**Сад** (`/api/miniapp/garden...`, gated like /menu's «🌱 Сад сейчас»):
the garden's gaps and their research, through app/core/garden_panel.py
(the web layer's one door to the lens module). The taps are the garden
message's own: сделал, не нужно, исследовать (spends /study's quota at
the tap), and on a finished research «в Inbox» (a note written into the
vault's inbox) or «не нужно». After each one the garden's Telegram
message is re-rendered best-effort, so its buttons never contradict the
screen. L6a: «Проверить» under an open or done gap rechecks it now, in
code (nothing is sent anywhere). «Применить» under a link gap asks for
its line; the line then shows here with «Записать», which asks «Точно?»
on the screen before anything is written into the two lens notes, and
«Не нужно». «Набросать» under a missing note asks for a drafted note;
its text then shows here with «В Inbox» and «Не нужно». A decision here
also drops the keyboard of the draft's Telegram card. «Сад сейчас» is
`/lens garden now`.

**Исследования** (`/api/miniapp/research...`, RESEARCH_ENABLED): topics
(add, retire, search one or the next), «Предложить темы», /study by
packet, /read a page, and the pending cards (adopt as a technique,
reject). Each paid action is the chat command's own function with its
quota and budget checks, and answers with the chat's own reply text.
Results still arrive in Telegram, as they do for the chat commands; the
screen lists the latest runs and the cards they left. Deciding a batch
of suggested topics stays in the chat: each batch is bound to its
Telegram message.

**Сайты пакетов** (`/api/miniapp/research/sites...`, RESEARCH_ENABLED and
RESEARCH_SOURCES_ENABLED, app/core/packets.py): per packet its effective
sites, each marked env or added, with «убрать» (an env site is recorded
as removed); a field to add one; its open candidates with «добавить» and
«не предлагать»; and «Подобрать сайты». Every write is app/core/packets.py's
own, with its checks (a proxy or archive site is refused, every packet
has its cap).

Logs carry event names and ids only: never a gap's titles or detail, a
card, a topic or a URL.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from aiohttp import web
from sqlalchemy import func, select

from app.core import cards as cards_core
from app.core import clock as clock_module
from app.core import checkin as checkin_core
from app.core import garden_panel
from app.core import interests as interests_core
from app.core import packets as packet_sites
from app.core.state import get_state
from app.db.models import StudyCard, StudyJob
from app.research import jobs as research_jobs
from app.research import site_suggest
from app.tg import garden as garden_ui
from app.tg import interests as interests_ui
from app.tg import lens as lens_ui
from app.tg import packet_sites as packet_sites_ui
from app.tg import research as research_ui
from app.tg.menu import _lens_garden
from app.web.http import _cookie_settings, _json, _read_body
from app.web.miniapp_api import _guard, _hub, _iso, _write_guard
from app.web.panels._common import path_id

logger = logging.getLogger(__name__)

RECENT_JOBS = 8
TOPIC_MAX = 100
QUERY_MAX = 200
URL_MAX = 2000
DOMAIN_MAX = 300


def _garden_off(request: web.Request) -> web.Response | None:
    if not _lens_garden(request.app["settings"]):
        return _json(404, {"error": "off"})
    return None


def _domain(url: str | None) -> str:
    try:
        host = urlsplit(url or "").hostname or ""
    except ValueError:
        return ""
    return host.removeprefix("www.")


# --- Сад -------------------------------------------------------------------


def _gap_dto(
    gap, panel, research_on: bool, apply_on: bool = False, draft_on: bool = False
) -> dict:
    outcome = panel.research.get(gap.id)
    live_draft = gap.assist_status in ("queued", "ready", "writing")
    can_assist = gap.status == "open" and gap.sent and not live_draft
    return {
        "id": gap.id,
        "week": gap.iso_week,
        "kind": gap.kind,
        "kind_label": garden_ui.KIND_LABELS.get(gap.kind, gap.kind),
        "titles": list(gap.titles),
        "title": gap.title,
        "detail": gap.detail,
        "status": gap.status,
        "again": gap.reopened > 0,
        "can_decide": gap.status == "open" and gap.sent,
        "can_research": (
            research_on
            and gap.status == "open"
            and gap.sent
            and gap.kind in garden_panel.RESEARCHABLE_KINDS
            and not gap.research_requested
            and not live_draft
        ),
        "research": outcome,
        # «в Inbox» / «не нужно» need the result's Telegram message
        # (garden_panel's docstring), so they wait until it went out.
        "can_settle": gap.status == "researched" and outcome == research_jobs.READY and gap.research_message_id is not None,
        "cards": [
            {"id": c.id, "text": c.text, "domain": c.domain or _domain(c.source_url), "url": c.source_url}
            for c in panel.cards.get(gap.id, ())
        ],
        "hidden": panel.hidden.get(gap.id, 0),
        # L6a: «проверить» on an open or done gap that went out;
        # «применить» on a link gap and «набросать» on a missing note,
        # and the line or the note once made.
        "can_check": gap.sent and gap.status in ("open", "done"),
        "can_apply": apply_on and can_assist and gap.kind == "link",
        "can_draft": draft_on and can_assist and gap.kind == "missing_note",
        "assist": None if gap.assist_status is None else {
            "kind": gap.assist_kind,
            "status": gap.assist_status,
            "text": gap.assist_text if gap.assist_status in ("ready", "writing") else None,
            "error": garden_ui.assist_error(gap.assist_error) if gap.assist_status == "failed" else None,
            # Its kind's switch too: a confirm while it is off writes
            # nothing (echo_write.OFF).
            "can_write": (
                gap.status == "open"
                and gap.assist_status in ("ready", "writing")
                and (apply_on if gap.assist_kind == "link" else draft_on)
            ),
        },
    }


async def get_garden(request: web.Request) -> web.Response:
    error = await _guard(request) or _garden_off(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    research_on = garden_panel.research_enabled(settings)
    apply_on = garden_panel.apply_enabled(settings)
    draft_on = garden_panel.draft_enabled(settings)
    async with sessionmaker() as session:
        panel = await garden_panel.panel(session)
        timezone = (await get_state(session)).timezone
        # «Исследовать» spends /study's quota at the tap: the screen says
        # how much is left instead of letting a tap find out.
        used = await research_jobs.used_today(session, clock_module.local_date(clock, timezone))
        apply_left = (
            await garden_panel.assist_left(session, settings, clock, garden_panel.LINK) if apply_on else 0
        )
        draft_left = (
            await garden_panel.assist_left(session, settings, clock, garden_panel.NOTE) if draft_on else 0
        )
    return _json(
        200,
        {
            "week": panel.iso_week,
            "last_run_at": _iso(panel.last_run_at),
            "open": panel.open,
            "timezone": timezone,
            "research_on": research_on,
            "research_left": max(0, settings.RESEARCH_JOBS_PER_DAY - used[research_jobs.STUDY]),
            "apply_on": apply_on,
            "apply_left": apply_left,
            "draft_on": draft_on,
            "draft_left": draft_left,
            "gaps": [_gap_dto(gap, panel, research_on, apply_on, draft_on) for gap in panel.gaps],
        },
    )


async def post_garden_now(request: web.Request) -> web.Response:
    error = await _write_guard(request) or _garden_off(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    message = await lens_ui.garden_now(sessionmaker, settings, clock)
    logger.info("garden asked from the mini app", extra={"event": "miniapp_garden_now"})
    return _json(200, {"message": message})


GAP_ACTIONS = (
    "done", "dismiss", "research", "adopt", "reject", "check", "apply", "draft", "write", "discard",
)

# «Проверить»: lens_assist.check_gap's outcome -> the Telegram answer.
_CHECK_MESSAGES = garden_ui.CHECK_ANSWERS

# «Записать» / «Не нужно» on a line: echo_write's outcome -> (status, message).
_LINK_MESSAGES = {
    "ok": (200, garden_ui.WRITTEN_ANSWER),
    "adopted_before": (200, garden_ui.WRITTEN_ANSWER),
    "exists": (200, garden_ui.EXISTS_ANSWER),
    "declined": (200, garden_ui.DISMISSED_ANSWER),
    "changed_since": (409, garden_ui.CHANGED_ANSWER + " Нажми «Применить» снова."),
    "refused": (409, garden_ui.LINK_REFUSED_ANSWER),
    # vaultd's rule refusal: «Мостики» already holds two links. No path,
    # no note content: the rule and what to do.
    "bridges_full": (409, garden_ui.BRIDGES_FULL_ANSWER + " Освободи место и нажми «Применить» снова."),
    "unavailable": (409, garden_ui.UNAVAILABLE_ANSWER),
    "off": (409, garden_ui.OFF_ANSWER),
}
# «В Inbox» / «Не нужно» on a drafted note.
_NOTE_MESSAGES = {
    "ok": (200, garden_ui.ADOPTED_ANSWER),
    "adopted_before": (200, garden_ui.ADOPTED_ANSWER),
    "declined": (200, garden_ui.DISMISSED_ANSWER),
    "changed_since": (409, "Заметки линзы меняли после чтения. Нажми «Набросать» снова."),
    "refused": (409, garden_ui.REFUSED_ANSWER),
    "unavailable": (409, garden_ui.UNAVAILABLE_ANSWER),
    "off": (409, garden_ui.OFF_ANSWER),
}

_SETTLE_MESSAGES = {
    "ok": garden_ui.ADOPTED_ANSWER,
    "adopted_before": garden_ui.ADOPTED_ANSWER,
    "declined": garden_ui.DISMISSED_ANSWER,
    "empty": garden_ui.EMPTY_ANSWER,
    "refused": garden_ui.REFUSED_ANSWER,
    "unavailable": garden_ui.UNAVAILABLE_ANSWER,
}


async def post_gap(request: web.Request) -> web.Response:
    action = request.match_info["action"]
    gap_id = path_id(request)
    if action not in GAP_ACTIONS or gap_id is None:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request) or _garden_off(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, bot = _cookie_settings(request)
    status, body = 200, {}
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        if action in ("done", "dismiss"):
            outcome = await garden_panel.decide(
                session, clock, gap_id, garden_ui.DONE if action == "done" else garden_ui.DISMISSED
            )
            if outcome == garden_panel.OK:
                body = {"message": garden_ui.DONE_ANSWER if action == "done" else garden_ui.DISMISSED_ANSWER}
            else:
                status, body = 409, {"error": "stale"}
        elif action == "research":
            if not garden_panel.research_enabled(settings):
                return _json(404, {"error": "off"})
            outcome, code = await garden_panel.research(session, settings, clock, gap_id)
            if outcome != garden_panel.OK:
                status, body = 409, {"error": "stale"}
            elif code is not None:
                status, body = 409, {
                    "error": "refused",
                    "message": research_ui.STUDY_REFUSALS.get(code, research_ui.DISABLED),
                }
            else:
                body = {"message": garden_ui.RESEARCH_ANSWER}
        elif action == "check":
            outcome = await garden_panel.check(session, clock, gap_id)
            if outcome in _CHECK_MESSAGES:
                body = {"message": _CHECK_MESSAGES[outcome]}
            else:
                status, body = 409, {"error": "stale"}
            if outcome in ("resolved", "gone"):
                # A live draft of a closed gap is stale: its card's
                # buttons go, best effort.
                await garden_ui.close_assist_card(sessionmaker, bot, gap_id)
        elif action in ("apply", "draft"):
            kind = garden_panel.LINK if action == "apply" else garden_panel.NOTE
            enabled = garden_panel.apply_enabled if action == "apply" else garden_panel.draft_enabled
            if not enabled(settings):
                return _json(404, {"error": "off"})
            code = await garden_panel.request_assist(session, settings, clock, gap_id, kind)
            refusals = garden_ui.APPLY_REFUSALS if action == "apply" else garden_ui.DRAFT_REFUSALS
            if code == "ok":
                body = {
                    "message": garden_ui.APPLY_ANSWER if action == "apply" else garden_ui.DRAFT_ANSWER
                }
            elif code in refusals:
                per_day = settings.LENS_APPLY_PER_DAY if action == "apply" else settings.LENS_DRAFT_PER_DAY
                status, body = 409, {"error": "refused", "message": refusals[code].format(n=per_day)}
            else:
                status, body = 409, {"error": "stale"}
        elif action in ("write", "discard"):
            decide = garden_panel.write_assist if action == "write" else garden_panel.discard_assist
            outcome, kind = await decide(session, settings, clock, gap_id)
            messages = _NOTE_MESSAGES if kind == garden_panel.NOTE else _LINK_MESSAGES
            if outcome not in messages:
                status, body = 409, {"error": "stale"}
            else:
                status, message = messages[outcome]
                body = {"message": message} if status == 200 else {"error": "refused", "message": message}
            if outcome not in ("unavailable", "off"):
                # The draft's Telegram card is decided (or dead): its
                # buttons go, best effort. Off keeps the draft, and so
                # its card.
                await garden_ui.close_assist_card(sessionmaker, bot, gap_id)
        else:
            settle = garden_panel.adopt if action == "adopt" else garden_panel.decline
            outcome = await settle(session, settings, clock, gap_id)
            if outcome == garden_panel.STALE:
                status, body = 409, {"error": "stale"}
            elif outcome in ("refused", "unavailable"):
                status, body = 409, {"error": "refused", "message": _SETTLE_MESSAGES[outcome]}
            else:
                body = {"message": _SETTLE_MESSAGES.get(outcome, garden_ui.DONE_ANSWER)}
    if status == 200 or action in ("write", "discard"):
        # The Telegram message carrying the gap, re-rendered so its
        # buttons match (best effort; a failure is logged inside). A
        # line's 409 changed it too: its draft went stale.
        await garden_ui.refresh_garden(sessionmaker, bot, settings, gap_id)
        _hub(request).publish_invalidate("settings")
    return _json(status, body)


# --- Исследования -----------------------------------------------------------


async def _jobs_dto(session) -> list[dict]:
    rows = (
        await session.execute(
            select(StudyJob)
            .where(StudyJob.lens_gap_id.is_(None))
            .order_by(StudyJob.id.desc())
            .limit(RECENT_JOBS)
        )
    ).scalars().all()
    ids = [row.id for row in rows]
    counts = dict(
        (
            await session.execute(
                select(StudyCard.job_id, func.count())
                .where(StudyCard.job_id.in_(ids), StudyCard.status != "hidden")
                .group_by(StudyCard.job_id)
            )
        ).all()
    ) if ids else {}
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "manual": row.manual,
            "packet": row.packet,
            "query": row.query,
            "status": row.status,
            "error": row.error_code,
            "cards": int(counts.get(row.id, 0)),
            "created_at": _iso(row.created_at),
            "finished_at": _iso(row.finished_at),
        }
        for row in rows
    ]


async def get_research(request: web.Request) -> web.Response:
    error = await _guard(request, "RESEARCH_ENABLED")
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        state = await get_state(session)
        used = await research_jobs.used_today(session, clock_module.local_date(clock, state.timezone))
        topics = await interests_core.active_topics(session)
        cards, total = await cards_core.pending_page(session, page=0)
        recent = await _jobs_dto(session)
        # The packets as a job would search them now (app/core/packets.py).
        lists = await packet_sites.effective(session, settings)
    packets = [p for p in research_jobs.PACKETS if lists[p]]
    return _json(
        200,
        {
            "timezone": state.timezone,
            "quotas": {
                "study": {"used": used[research_jobs.STUDY], "limit": settings.RESEARCH_JOBS_PER_DAY},
                "manual": {"used": used[research_jobs.MANUAL], "limit": settings.RESEARCH_MANUAL_PER_DAY},
                "read": {"used": used[research_jobs.READ], "limit": settings.RESEARCH_READS_PER_DAY},
            },
            "packets": packets,
            "topics": [
                {"id": t.id, "text": t.text, "packet": t.packet, "last_run_at": _iso(t.last_run_at)} for t in topics
            ],
            "topics_max": interests_core.MAX_ACTIVE_TOPICS,
            "cards": [
                {
                    "id": c.id,
                    "kind": c.kind,
                    "text": c.text,
                    "quote": c.quote,
                    "domain": _domain(c.source_url),
                    "url": c.source_url,
                }
                for c in cards
            ],
            "cards_total": total,
            "jobs": recent,
            "sites": packet_sites.writable(settings),
        },
    )


def _text(body: dict, key: str, limit: int) -> str | None:
    value = body.get(key)
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and len(value) <= limit else None


async def _research_write(request: web.Request):
    error = await _write_guard(request, "RESEARCH_ENABLED")
    if error is not None:
        return None, error
    body, error = await _read_body(request)
    if error is not None:
        return None, error
    return body, None


async def post_topic(request: web.Request) -> web.Response:
    body, error = await _research_write(request)
    if error is not None:
        return error
    packet, text = body.get("packet"), _text(body, "text", TOPIC_MAX)
    if not isinstance(packet, str) or text is None:
        return _json(400, {"error": "bad_request"})
    settings, sessionmaker, _clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
    message = await interests_ui.run_add(sessionmaker, settings, packet=packet, topic=text)
    logger.info("interest topic added from the mini app", extra={"event": "miniapp_topic_add"})
    return _json(200, {"message": message})


async def post_topic_retire(request: web.Request) -> web.Response:
    error = await _write_guard(request, "RESEARCH_ENABLED")
    if error is not None:
        return error
    topic_id = path_id(request)
    if topic_id is None:
        return _json(404, {"error": "not_found"})
    _settings, sessionmaker, _clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        outcome = await interests_core.retire(session, topic_id)
    if outcome != "ok":
        return _json(409, {"error": "stale"})
    return _json(200, {"message": "Тема убрана"})


async def post_run(request: web.Request) -> web.Response:
    body, error = await _research_write(request)
    if error is not None:
        return error
    topic_id = body.get("topic_id")
    if topic_id is not None and (isinstance(topic_id, bool) or not isinstance(topic_id, int) or topic_id <= 0):
        return _json(400, {"error": "bad_request"})
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        timezone = (await get_state(session)).timezone
    message = await interests_ui.run_now(sessionmaker, settings, clock, timezone=timezone, topic_id=topic_id)
    logger.info("interest run from the mini app", extra={"event": "miniapp_interest_run"})
    return _json(200, {"message": message})


async def post_suggest(request: web.Request) -> web.Response:
    _body, error = await _research_write(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        state = await get_state(session)
    message = await interests_ui.run_suggest(
        sessionmaker, bot, settings, clock, chat_id=state.chat_id, timezone=state.timezone
    )
    logger.info("interest suggest from the mini app", extra={"event": "miniapp_interest_suggest"})
    return _json(200, {"message": message or "Темы в чате"})


async def post_study(request: web.Request) -> web.Response:
    body, error = await _research_write(request)
    if error is not None:
        return error
    packet, topic = body.get("packet"), _text(body, "topic", QUERY_MAX)
    if not isinstance(packet, str) or topic is None:
        return _json(400, {"error": "bad_request"})
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        timezone = (await get_state(session)).timezone
    message = await research_ui.run_study(
        sessionmaker, settings, clock, timezone=timezone, packet=packet, topic=topic
    )
    logger.info("study from the mini app", extra={"event": "miniapp_study"})
    return _json(200, {"message": message})


async def post_read(request: web.Request) -> web.Response:
    body, error = await _research_write(request)
    if error is not None:
        return error
    url = _text(body, "url", URL_MAX)
    if url is None:
        return _json(400, {"error": "bad_request"})
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        timezone = (await get_state(session)).timezone
    message = await research_ui.run_read(sessionmaker, settings, clock, timezone=timezone, url=url)
    logger.info("read from the mini app", extra={"event": "miniapp_read"})
    return _json(200, {"message": message})


_CARD_MESSAGES = {
    cards_core.ADOPTED: "В приёмах",
    cards_core.REJECTED: "Убрано",
    cards_core.ALREADY: "Уже решено",
}


async def post_card(request: web.Request) -> web.Response:
    action = request.match_info["action"]
    card_id = path_id(request)
    if action not in ("adopt", "reject") or card_id is None:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request, "RESEARCH_ENABLED")
    if error is not None:
        return error
    _settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        decide = cards_core.adopt if action == "adopt" else cards_core.reject
        outcome = await decide(session, card_id, clock=clock)
    if outcome not in _CARD_MESSAGES:
        return _json(409, {"error": "stale"})
    if outcome == cards_core.ADOPTED:
        _hub(request).publish_invalidate("memory")
    return _json(200, {"message": _CARD_MESSAGES[outcome]})


# --- packet sites ------------------------------------------------------------------


def _sites_off(request: web.Request) -> web.Response | None:
    """404 while the owner's packet sites are off (the switch), like
    research's own routes while research is off."""
    if not request.app["settings"].RESEARCH_SOURCES_ENABLED:
        return _json(404, {"error": "off"})
    return None


def _sites_text(outcome: packet_sites.Outcome, ok: str) -> str:
    if outcome.code == packet_sites.OK:
        return ok
    if outcome.code == packet_sites.ALREADY:
        return "Уже в пакете"
    if outcome.code == packet_sites.NOT_LISTED:
        return "Такого сайта в пакете нет"
    return packet_sites_ui.DECIDE_TEXTS.get(outcome.code, packet_sites_ui.STALE)


async def get_sites(request: web.Request) -> web.Response:
    error = await _guard(request, "RESEARCH_ENABLED") or _sites_off(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        state = await get_state(session)
        views = await packet_sites.overview(session, settings)
        used = await site_suggest.used_today(session, clock_module.local_date(clock, state.timezone))
    return _json(
        200,
        {
            "packets": [
                {
                    "name": view.name,
                    "cap": view.cap,
                    "domains": [{"domain": d, "origin": origin} for d, origin in view.domains],
                    "removed": list(view.removed),
                    "candidates": [
                        {
                            "id": c.id,
                            "epoch": c.epoch,
                            "domain": c.domain,
                            "origin": c.origin,
                            "why": c.why,
                            "seen": c.seen_count,
                        }
                        for c in view.candidates
                    ],
                }
                for view in views
            ],
            "suggest": {"used": used, "limit": site_suggest.SUGGEST_PER_DAY},
        },
    )


async def _sites_write(request: web.Request):
    """The packet from the path and the JSON body, after the guards."""
    error = await _write_guard(request, "RESEARCH_ENABLED") or _sites_off(request)
    if error is not None:
        return None, None, error
    packet = request.match_info["packet"]
    if packet not in packet_sites.PACKETS:
        return None, None, _json(404, {"error": "not_found"})
    body, error = await _read_body(request)
    if error is not None:
        return None, None, error
    return packet, body, None


async def post_site_add(request: web.Request) -> web.Response:
    packet, body, error = await _sites_write(request)
    if error is not None:
        return error
    raw = _text(body, "domain", DOMAIN_MAX)
    if raw is None:
        return _json(400, {"error": "bad_request"})
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        outcome = await packet_sites.add_domain(
            session, settings, packet=packet, raw=raw, now=clock.now_utc()
        )
    logger.info("packet site add from the mini app", extra={"event": "miniapp_site_add", "error_code": outcome.code})
    if outcome.code in (packet_sites.INVALID, packet_sites.PROXY):
        return _json(400, {"error": outcome.code, "message": _sites_text(outcome, "")})
    if outcome.code not in (packet_sites.OK, packet_sites.ALREADY):
        return _json(409, {"error": outcome.code, "message": _sites_text(outcome, "")})
    return _json(200, {"message": _sites_text(outcome, "Добавлено"), "domain": outcome.domain})


async def post_site_remove(request: web.Request) -> web.Response:
    packet, body, error = await _sites_write(request)
    if error is not None:
        return error
    raw = _text(body, "domain", DOMAIN_MAX)
    if raw is None:
        return _json(400, {"error": "bad_request"})
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        outcome = await packet_sites.remove_domain(
            session, settings, packet=packet, raw=raw, now=clock.now_utc()
        )
    logger.info("packet site remove from the mini app", extra={"event": "miniapp_site_remove", "error_code": outcome.code})
    if outcome.code == packet_sites.INVALID:
        return _json(400, {"error": outcome.code})
    if outcome.code != packet_sites.OK:
        return _json(409, {"error": outcome.code, "message": _sites_text(outcome, "")})
    return _json(200, {"message": "Убрано"})


async def post_site_suggest(request: web.Request) -> web.Response:
    packet, _body, error = await _sites_write(request)
    if error is not None:
        return error
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        await checkin_core.clear_awaiting(session)
        timezone = (await get_state(session)).timezone
    message = await packet_sites_ui.run_suggest(
        sessionmaker, settings, clock, timezone=timezone, packet=packet
    )
    logger.info("site suggest from the mini app", extra={"event": "miniapp_site_suggest"})
    return _json(200, {"message": message})


async def post_candidate(request: web.Request) -> web.Response:
    action = request.match_info["action"]
    candidate_id = path_id(request)
    if action not in ("add", "dismiss") or candidate_id is None:
        return _json(404, {"error": "not_found"})
    error = await _write_guard(request, "RESEARCH_ENABLED") or _sites_off(request)
    if error is not None:
        return error
    body, error = await _read_body(request)
    if error is not None:
        return error
    epoch = body.get("epoch")
    if not isinstance(epoch, str) or not 0 < len(epoch) <= 16:
        return _json(400, {"error": "bad_request"})
    settings, sessionmaker, clock, _bot = _cookie_settings(request)
    async with sessionmaker() as session:
        outcome = await packet_sites.decide(
            session,
            settings,
            candidate_id=candidate_id,
            epoch=epoch,
            action=packet_sites.TAP_ADD if action == "add" else packet_sites.TAP_DISMISS,
            now=clock.now_utc(),
        )
    if outcome.code == packet_sites.STALE:
        return _json(409, {"error": "stale"})
    if outcome.code != packet_sites.OK:
        return _json(409, {"error": outcome.code, "message": _sites_text(outcome, "")})
    return _json(200, {"message": "Добавлено" if action == "add" else "Больше не предложу"})


def register(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/miniapp/garden", get_garden)
    r.add_post("/api/miniapp/garden/now", post_garden_now)
    r.add_post("/api/miniapp/garden/gaps/{id}/{action}", post_gap)
    r.add_get("/api/miniapp/research", get_research)
    r.add_post("/api/miniapp/research/topics", post_topic)
    r.add_post("/api/miniapp/research/topics/{id}/retire", post_topic_retire)
    r.add_post("/api/miniapp/research/run", post_run)
    r.add_post("/api/miniapp/research/suggest", post_suggest)
    r.add_post("/api/miniapp/research/study", post_study)
    r.add_post("/api/miniapp/research/read", post_read)
    r.add_post("/api/miniapp/research/cards/{id}/{action}", post_card)
    r.add_get("/api/miniapp/research/sites", get_sites)
    r.add_post("/api/miniapp/research/sites/{packet}/add", post_site_add)
    r.add_post("/api/miniapp/research/sites/{packet}/remove", post_site_remove)
    r.add_post("/api/miniapp/research/sites/{packet}/suggest", post_site_suggest)
    r.add_post("/api/miniapp/research/candidates/{id}/{action}", post_candidate)
