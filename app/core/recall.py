"""Recall: full-text search over the user's own past dialogs (R1).

anchor-recall-skills-plan.md section 3. `/find <запрос>` (app/tg/recall.py)
asks; this module answers with the conversations that match, best first.

- Messages of kind `chat` and `checkin`, `ooc` excluded, both sides of
  the dialog; and closed scenes' summaries.
- `websearch_to_tsquery('russian', ...)`: the user's words, stemmed, all
  of them required ("отпуск грузия" finds «в отпуске в Грузии»), with
  "quotes" and `-слово` as the user would expect from a search box.
- Ranked by `ts_rank_cd`, ties to the newest; grouped by scene, one entry
  per conversation with up to two snippets: the whole message when it is
  short (SNIPPET_MAX_CHARS), its matching `ts_headline` fragment when not.

**The results go to the user only.** Nothing here is called while a
prompt is built, and nothing is stored about a search: not the query,
not the hits (docs/decisions.md, "Recall: /find stays out of the
prompt"). The router sends the reply directly and records the turn as
`[/find]`, so found text never becomes a new message row either.

The queries repeat the exact expressions of the GIN indexes made by
migration c4e8a2f61d39 (`to_tsvector('russian', content)` and
`to_tsvector('russian', coalesce(summary, ''))`), which is what lets
Postgres use them.
"""

from __future__ import annotations

import dataclasses
import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MIN_QUERY_CHARS = 2
SNIPPETS_PER_SCENE = 2
SNIPPET_MAX_CHARS = 200
# Hits read before grouping: enough to fill RECALL_MAX_SCENES (at most
# 10) conversations even when the best ones are long.
_ROWS = 100

KINDS = ("chat", "checkin")

_HEADLINE = (
    'MaxWords=30, MinWords=12, ShortWord=2, MaxFragments=1, StartSel="", StopSel=""'
)

_EMPTY = text("SELECT numnode(websearch_to_tsquery('russian', :query))")

_MESSAGES = text(
    """
    WITH q AS (SELECT websearch_to_tsquery('russian', :query) AS query)
    SELECT m.id, m.scene_id, m.role, m.created_at,
           CASE WHEN length(m.content) <= :whole THEN m.content END AS whole,
           ts_rank_cd(to_tsvector('russian', m.content), q.query) AS rank,
           ts_headline('russian', m.content, q.query, :headline) AS snippet
    FROM message AS m, q
    WHERE to_tsvector('russian', m.content) @@ q.query
      AND m.kind IN ('chat', 'checkin')
      AND NOT m.ooc
      AND m.role IN ('user', 'assistant')
    ORDER BY rank DESC, m.created_at DESC, m.id DESC
    LIMIT :rows
    """
)

_SCENES = text(
    """
    WITH q AS (SELECT websearch_to_tsquery('russian', :query) AS query)
    SELECT s.id, s.started_at,
           CASE WHEN length(s.summary) <= :whole THEN s.summary END AS whole,
           ts_rank_cd(to_tsvector('russian', coalesce(s.summary, '')), q.query) AS rank,
           ts_headline('russian', s.summary, q.query, :headline) AS snippet
    FROM scene AS s, q
    WHERE to_tsvector('russian', coalesce(s.summary, '')) @@ q.query
      AND s.ended_at IS NOT NULL
    ORDER BY rank DESC, s.started_at DESC, s.id DESC
    LIMIT :rows
    """
)

_SCENE_STARTS = text("SELECT id, started_at FROM scene WHERE id = ANY(:ids)")


@dataclasses.dataclass(frozen=True)
class Snippet:
    role: str  # user | assistant | summary
    text: str
    at: datetime.datetime


@dataclasses.dataclass(frozen=True)
class SceneHit:
    """One conversation that matched: when it began, and what matched."""

    scene_id: int | None
    started_at: datetime.datetime
    snippets: tuple[Snippet, ...]


@dataclasses.dataclass
class _Group:
    scene_id: int | None
    rank: float = 0.0
    newest: datetime.datetime | None = None
    started_at: datetime.datetime | None = None
    messages: list[tuple[float, Snippet]] = dataclasses.field(default_factory=list)
    summary: Snippet | None = None

    def add_rank(self, rank: float, at: datetime.datetime) -> None:
        self.rank = max(self.rank, rank)
        self.newest = at if self.newest is None else max(self.newest, at)

    def hit(self) -> SceneHit:
        best = sorted(self.messages, key=lambda item: (-item[0], -item[1].at.timestamp()))
        chosen = sorted((snippet for _, snippet in best[:SNIPPETS_PER_SCENE]), key=lambda s: s.at)
        if not chosen and self.summary is not None:
            chosen = [self.summary]
        started = self.started_at or min(snippet.at for snippet in chosen)
        return SceneHit(self.scene_id, started, tuple(chosen))


def _clip(snippet: str) -> str:
    snippet = " ".join(snippet.split())
    if len(snippet) <= SNIPPET_MAX_CHARS:
        return snippet
    return snippet[: SNIPPET_MAX_CHARS - 1].rstrip() + "…"


def searchable(query: str) -> bool:
    """Worth a query at all: two characters or more, after trimming."""
    return len(query.strip()) >= MIN_QUERY_CHARS


async def search(session: AsyncSession, query: str, *, limit: int) -> list[SceneHit] | None:
    """The conversations matching `query`, best first, at most `limit`.

    None when there is nothing to search for: under two characters, or
    words that are all stopwords (an empty tsquery). An empty list when
    the search ran and found nothing.
    """
    if not searchable(query) or limit <= 0:
        return None
    query = query.strip()
    if not (await session.execute(_EMPTY, {"query": query})).scalar_one():
        return None
    params = {"query": query, "headline": _HEADLINE, "rows": _ROWS, "whole": SNIPPET_MAX_CHARS}

    groups: dict[object, _Group] = {}

    def group(scene_id: int | None, message_id: int | None = None) -> _Group:
        # Messages from before scenes existed (Phase 1) have no scene:
        # each is a conversation of its own.
        key = scene_id if scene_id is not None else ("message", message_id)
        if key not in groups:
            groups[key] = _Group(scene_id)
        return groups[key]

    for row in (await session.execute(_MESSAGES, params)).all():
        entry = group(row.scene_id, row.id)
        entry.add_rank(row.rank, row.created_at)
        entry.messages.append((row.rank, Snippet(row.role, _clip(row.whole or row.snippet), row.created_at)))

    for row in (await session.execute(_SCENES, params)).all():
        entry = group(row.id)
        entry.add_rank(row.rank, row.started_at)
        entry.started_at = row.started_at
        entry.summary = Snippet("summary", _clip(row.whole or row.snippet), row.started_at)

    missing = [g.scene_id for g in groups.values() if g.scene_id is not None and g.started_at is None]
    if missing:
        rows = (await session.execute(_SCENE_STARTS, {"ids": missing})).all()
        starts = dict(rows)
        for entry in groups.values():
            if entry.started_at is None and entry.scene_id in starts:
                entry.started_at = starts[entry.scene_id]

    ranked = sorted(
        groups.values(), key=lambda g: (-g.rank, -(g.newest or g.started_at).timestamp())
    )
    return [entry.hit() for entry in ranked[:limit]]
