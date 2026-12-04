"""`/find <запрос>`: the Telegram side of recall (R1).

app/core/recall.py searches; this module words the answer. Plain text,
like everything the bot sends. One block per conversation: its local
date, then up to two matching lines, each marked with who said it.

Telegram only (app/web/ingress.py's BLOCKED_COMMANDS, menu TELEGRAM_ONLY):
the reply quotes old messages, and the web chat is a second surface the
plan keeps it off. The router sends the reply directly rather than
through `send_command_reply`, so the quoted text is not stored again as
a new message (that row would be found by the next search, and read
back into the dialog history).
"""

from __future__ import annotations

import logging
import time

from app.config import Settings
from app.core import clock as clock_module
from app.core import recall
from app.core.clock import Clock
from app.core.state import get_state

logger = logging.getLogger(__name__)

USAGE = "Что найти? Например: /find отпуск в Грузии — ищу по нашим прошлым разговорам."
DISABLED = "Поиск по прошлым разговорам выключен."
NOTHING_TO_SEARCH = "Нечего искать: напиши слово или несколько."
NOT_FOUND = "Не нашёл ничего про «{query}». Попробуй другие слова или синонимы."
FOUND = "Нашёл в разговорах: {count}."

_WHO = {"user": "ты", "assistant": "Echo", "summary": "итог"}
QUERY_ECHO_MAX = 60


def available(settings: Settings) -> str | None:
    return None if settings.RECALL_ENABLED else DISABLED


def _echo(query: str) -> str:
    query = " ".join(query.split())
    return query if len(query) <= QUERY_ECHO_MAX else query[: QUERY_ECHO_MAX - 1] + "…"


def render(hits: list[recall.SceneHit], timezone: str) -> str:
    blocks = [FOUND.format(count=len(hits))]
    for hit in hits:
        lines = [f"{clock_module.to_local(hit.started_at, timezone):%d.%m.%Y}"]
        lines += [f"— {_WHO[snippet.role]}: «{snippet.text}»" for snippet in hit.snippets]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


async def answer(sessionmaker, settings: Settings, clock: Clock, query: str | None) -> str:
    """The reply to `/find <query>`. Logs counts and time, never the query."""
    del clock  # dates are rendered from stored instants, in the user's zone
    query = (query or "").strip()
    if not query:
        return USAGE
    started = time.monotonic()
    async with sessionmaker() as session:
        hits = await recall.search(session, query, limit=settings.RECALL_MAX_SCENES)
        timezone = (await get_state(session)).timezone
    logger.info(
        "recall",
        extra={
            "event": "recall",
            "count": -1 if hits is None else len(hits),
            "latency_ms": round((time.monotonic() - started) * 1000),
        },
    )
    if hits is None:
        return NOTHING_TO_SEARCH
    if not hits:
        return NOT_FOUND.format(query=_echo(query))
    return render(hits, timezone)
