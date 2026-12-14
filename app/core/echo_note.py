"""The note Echo writes into the inbox when research is adopted (lens L4).

anchor-lens-plan.md sections 9 and 14.5, the L4 spec section 5. «в Inbox»
on a research's result message makes **one** knowledge note holding every
visible pending card of the gap, one section per distilled point:

    ---
    anchor: knowledge
    domain: mind
    tags: [resource]
    source_urls:
      - "https://plato.stanford.edu/entries/..."
    gap: 12
    ---
    Исследование Echo; это не линза.

    Линза: [[Ashby]] · [[Beer]]

    ## <the card's text>

    > <its verbatim quote>

    Источник: <https://plato.stanford.edu/entries/...> · рецензируемая энциклопедия

    Подтверждает: <https://en.wikipedia.org/wiki/...>

    > <the other page's verbatim quote>

- **The frontmatter keys are exactly** `anchor`, `source_urls` and
  `gap`, plus `domain`, `domain2` and `tags` (anchor-vault-org-plan.md
  section 7): vaultd refuses any other set or value (`frontmatter_keys`)
  and stamps `anchor_edited_by: echo` itself.
- **Domain and type** (`pick_domains`, section 7). `domain` is the most
  common `domain` among the lens notes the note is about, ties to the
  first in `titles` order, and no key when none has one. `domain2` is
  the most common other domain held by **at least 2** of those notes,
  where a note holds a domain as its `domain` or its `domain2` (a
  note's own `domain2` is evidence the second domain is present; a note
  counts once per domain), ties again to the first note in `titles`
  order holding it (within one note, its `domain` before its
  `domain2`); no key when no other domain reaches 2, and never
  without a `domain`. Only the six words of section 1.2 count (the bot
  stores nothing else, and anything else is dropped here again). Both
  are plain strings, never lists. `tags: [resource]` always: the note
  is a resource the user may file into the library. The «Линза:» line
  stays: `Echo/Inbox` is outside the user's graph filter. `anchor: knowledge`, never `lens`:
  the note is material to read, and only the user promotes it (move it
  into a lens folder *and* mark it `anchor: lens`).
- **The first line says so**: research by Echo, not the lens.
- **`[[links]]` only to lens notes** the gap names, by their current
  titles (W2 cannot rename a lens note, so a link never blocks a rename
  it should not); a title Obsidian could not link to is escaped text.
- **Web text is inert.** Every card text and quote passes through
  `render.report_escape` (one line, no wikilink, link, tag, heading,
  table cell, HTML or comment), as the garden report's model text does.
  A source URL -- copied by code from the fetched page, never from the
  model -- is shown only when it is a plain http(s) URL with nothing
  Markdown could read as structure; the frontmatter keeps it JSON-quoted.
- **Sources are weighed, not ranked away.** A source line carries its
  kind (app/research/sources.py's tier label, when it has one), and a
  card another publisher's page supported or contradicted
  (app/research/crosscheck.py) says so, with that page's URL and its
  verbatim quote, under the same rules as the card's own.
- **The name** is the gap's proposed title for a missing note, so the
  garden's recheck finds the note by that title and resolves the gap;
  otherwise the two notes' titles, `A — B`. vaultd adds ` 2`..` 9` when
  the name is taken. Sanitised by app/core/note_checks.py's
  `sanitize_title`, the same as a Claude-made note's, and NFC, at most
  NAME_MAX_CHARS, so the suffix still fits vaultd's 120.

**L6a: «набросать»** (docs/decisions.md, L6a) writes a note of the same
shape through the same route (`render_draft`): `source_urls: []` (the
draft cites no page: it was written from lens notes only), the gap, the
notice `DRAFT_NOTICE` -- a draft by Echo from the lens notes, not the
lens -- the lens notes it was made from as links, then the model's
paragraphs, every line through `report_escape`, blank lines kept. Its
name is the missing title, so the recheck resolves the gap once the
vault pass has seen it.

Pure: no database, no client, no settings, no logging.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Sequence
from typing import Protocol

from app.core import note_checks
from app.vault.render import report_escape

INBOX_NOTICE = "Исследование Echo; это не линза."
DRAFT_NOTICE = "Набросок Echo по заметкам линзы; это не линза."
# vaultd's segment limit is 120 characters, and it may add " 9".
NAME_MAX_CHARS = 100
# app/vault/render.py's `_LINK_UNSAFE`: a title holding any of these
# cannot be a wikilink target as is.
_LINK_UNSAFE = ("[", "]", "|", "#", "^", "\n", "\r")
_SAFE_URL = re.compile(r"https?://[^\s<>\[\]|`\"\\]+")
# Section 1.2's six domains (app/core/note_checks.py's DOMAINS).
DOMAINS = note_checks.DOMAINS
# A second domain is "clearly present" when at least this many notes hold it.
DOMAIN2_MIN_NOTES = 2
# Every Echo note's type (section 1.3).
TAGS_LINE = "tags: [resource]"
# One lens note's (domain, domain2), each a word of DOMAINS or None.
Domains = tuple[str | None, str | None]


class Card(Protocol):
    """What a card must carry (app/research/jobs.py's `LensCard`)."""

    text: str
    quote: str
    source_url: str
    tier: str
    corroboration: str | None
    corroborating_url: str | None
    corroborating_quote: str | None


# A cross-checked card's line, by verdict (app/research/crosscheck.py).
CORROBORATION_LINES = {
    "supported": "Подтверждает: <{url}>",
    "contradicted": "Противоречит: <{url}>",
}


def note_name(*, gap_id: int, kind: str, title: str | None, titles: Sequence[str]) -> str:
    """The note's basename, `.md` included (module docstring)."""
    if kind == "missing_note" and title and title.strip():
        stem = title
    elif [t for t in titles if t.strip()]:
        stem = " — ".join(t.strip() for t in titles if t.strip())
    else:
        stem = title or ""
    stem = unicodedata.normalize("NFC", stem).replace("\x7f", "_").strip()[:NAME_MAX_CHARS]
    try:
        return note_checks.sanitize_title(stem)
    except note_checks.Refused:
        return f"Исследование {gap_id}.md"


def _clean(value: str | None) -> str | None:
    return value if isinstance(value, str) and value in DOMAINS else None


def _most_common(counts: dict[str, int], first: dict[str, int]) -> str | None:
    if not counts:
        return None
    return min(counts, key=lambda d: (-counts[d], first[d]))


def pick_domains(domains: Sequence[Domains]) -> Domains:
    """The note's (`domain`, `domain2`) from its lens notes' domains, in
    `titles` order (module docstring, «Domain and type»)."""
    primary: dict[str, int] = {}
    held: dict[str, int] = {}
    first_primary: dict[str, int] = {}
    first_held: dict[str, int] = {}
    for index, (domain, domain2) in enumerate(domains):
        domain, domain2 = _clean(domain), _clean(domain2)
        if domain is not None:
            primary[domain] = primary.get(domain, 0) + 1
            first_primary.setdefault(domain, index)
        for value in dict.fromkeys(v for v in (domain, domain2) if v is not None):
            held[value] = held.get(value, 0) + 1
            first_held.setdefault(value, index)
    chosen = _most_common(primary, first_primary)
    if chosen is None:
        return None, None
    others = {d: n for d, n in held.items() if d != chosen and n >= DOMAIN2_MIN_NOTES}
    return chosen, _most_common(others, first_held)


def _org_lines(domains: Sequence[Domains]) -> list[str]:
    """`domain`, `domain2` (when picked) and the tags line."""
    domain, domain2 = pick_domains(domains)
    lines = []
    if domain is not None:
        lines.append(f"domain: {domain}")
    if domain2 is not None:
        lines.append(f"domain2: {domain2}")
    return lines + [TAGS_LINE]


def _link(title: str) -> str | None:
    if not title.strip():
        return None
    if any(ch in title for ch in _LINK_UNSAFE):
        return report_escape(title)
    return f"[[{title}]]"


def _urls(cards: Sequence[Card]) -> list[str]:
    return list(dict.fromkeys(card.source_url for card in cards))


def _corroboration(card: Card) -> list[str]:
    """A cross-checked card's other source and its quote, or nothing
    (no verdict worth a line, or a URL Markdown could read as structure)."""
    line = CORROBORATION_LINES.get(card.corroboration or "")
    url = card.corroborating_url or ""
    if line is None or not _SAFE_URL.fullmatch(url):
        return []
    lines = [line.format(url=url), ""]
    quote = report_escape(card.corroborating_quote or "")
    if quote:
        lines += [f"> {quote}", ""]
    return lines


def render(
    *,
    gap_id: int,
    titles: Sequence[str],
    cards: Sequence[Card],
    domains: Sequence[Domains] = (),
) -> str:
    """The whole note (module docstring). `titles` are the lens notes'
    current titles and `domains` their (domain, domain2), in the same
    order (app/vault/lens.py's `research_target`), `cards` the
    research's visible pending cards in order."""
    if gap_id <= 0:
        raise ValueError("gap_id must be positive")
    lines = ["---", "anchor: knowledge", *_org_lines(domains)]
    urls = _urls(cards)
    if urls:
        lines.append("source_urls:")
        lines.extend(f"  - {json.dumps(url)}" for url in urls)
    else:
        lines.append("source_urls: []")
    lines += [f"gap: {int(gap_id)}", "---", INBOX_NOTICE, ""]
    links = [shown for shown in (_link(title) for title in titles) if shown]
    if links:
        lines += ["Линза: " + " · ".join(links), ""]
    for card in cards:
        heading = report_escape(card.text) or "—"
        lines += [f"## {heading}", ""]
        quote = report_escape(card.quote)
        if quote:
            lines += [f"> {quote}", ""]
        if _SAFE_URL.fullmatch(card.source_url):
            kind = f" · {card.tier}" if card.tier else ""
            lines += [f"Источник: <{card.source_url}>{kind}", ""]
        lines += _corroboration(card)
    return "\n".join(lines).rstrip("\n") + "\n"


def render_draft(
    *, gap_id: int, titles: Sequence[str], body: str, domains: Sequence[Domains] = ()
) -> str:
    """A «набросать» note (module docstring, L6a). `titles` are the lens
    notes' current titles and `domains` their (domain, domain2), in the
    same order (app/vault/lens.py's `draft_target`), `body` the stored
    draft (app/core/lens_assist.py's `clean_draft`)."""
    if gap_id <= 0:
        raise ValueError("gap_id must be positive")
    lines = ["---", "anchor: knowledge", *_org_lines(domains), "source_urls: []"]
    lines += [f"gap: {int(gap_id)}", "---"]
    lines += [DRAFT_NOTICE, ""]
    links = [shown for shown in (_link(title) for title in titles) if shown]
    if links:
        lines += ["Линза: " + " · ".join(links), ""]
    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        lines.append(report_escape(line) if line.strip() else "")
    text = "\n".join(lines).rstrip("\n") + "\n"
    # Runs of blank lines collapse to one, as the draft's own paragraphs.
    return re.sub(r"\n{3,}", "\n\n", text)
