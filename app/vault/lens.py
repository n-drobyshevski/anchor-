"""The only code that touches the lens tables (anchor-lens-plan.md sections 5 and 11).

The lens is the set of knowledge notes the user chose as the frame for
Echo's self-improvement: `anchor: lens` on the note, or a
`lens_folders` rule in `Anchor/settings.md`. Membership is always the
user's -- vaultd reports it in the manifest, and nothing here decides
it. From L2 the weekly review reads it (app/core/lens_review.py, through
this module), and Claude Code does, through the `anchor_lens` role and
the `lens` schema's functions -- `notes()` and `graph()` (migration
e4c7a2d9b1f3), `rounds(n)` (c6d2e8a4f917) -- which record each call in
`lens_read`. A
caller that rolls its transaction back takes that row with it, but not
the id the call took first from the table's sequence: the gap it leaves
is what `unrecorded_reads` and `unrecorded_between` count.

This module owns seven tables: `lens_note` (each lens note, whole),
`note_link` (the wikilinks out of knowledge and lens notes, from
vaultd's graph), `lens_version` (one row per distinct state of the
lens), `lens_read` (the functions' own log), from L2 `lens_round`
(one row per round of self-selection, plan section 7), and from L3
`lens_garden_run` and `lens_gap` (the weekly garden, plan section 8).
It also flips the role's LOGIN for `/lens code on|off`.

**L2: what the weekly review reads.** The selector and the grounding
call live in app/core/lens_review.py; everything they need from the
tables is here, so that module names none of them:
`lens_active` (is there a lens to use this round), `catalog` (one
entry per note: title, kind, summary or the start of the body, its
lens-to-lens links both ways, and how many rounds since it was last
picked), `bodies` (the picked notes, whole), `record_round` and
`attach_round_to_review` (the `lens_round` row), and, for the card and
/lens, `titles_for`, `round_rationale` and `last_round`. The catalog
and the bodies are lens notes only: a knowledge-only note never
reaches the review, not even as a linked title (plan section 10).

**L3: the garden** (plan section 8; the L3 spec, with the owner's
amendments). A weekly idle job (app/core/idle/lens_garden.py) reads the
lens as a graph (`garden_facts` for its gate, `garden_view` for the
deterministic step, `known_gaps` for dedup and recheck) and writes one
run and its gaps in one transaction (`record_garden`). The Telegram
side (app/tg/garden.py) sends ONE message per run -- `unsent_run`, then
`mark_run_sent` -- and a tap on its keyboard goes through `decide_gap`,
after which `run_message_state` re-renders the same message. The sync
pass renders the run as a note in `Anchor/Reports` (`report_data`,
`report_path`), /lens shows `garden_status`, and the garden dies with
the lens (`delete_garden`, wherever `lens_note` is emptied). What the
garden reads is lens-only, plus knowledge notes as anonymous file ids
and, for local checks only, their titles (`GardenView`'s docstring):
no knowledge title may reach a model or Claude Code.

**L4: lens research** (plan section 9; the L4 spec with the owner's
amendments -- a research's result is its own Telegram message, sent as
soon as the job finishes). A tap on «исследовать» under an open gap
goes through `request_research` (open -> `researched`, once per gap:
`research_requested_at` is never cleared). The idle kind
`lens_research` asks `gap_seed` for the only input its query call may
see -- the gap's kind, detail and proposed title, and the titles and
catalog summaries of the lens notes it names (a `GapSeed`, app/research/
lens_query.py's dataclass). When the job has finished, the result
message shows `research_gaps`' line for the gap and is recorded with
`mark_research_sent`; «в Inbox» checks the tap with `research_target`
and, once the note is written, `mark_research_adopted` moves the gap to
`done`, which the next garden rechecks. A research that found nothing,
or results the user declined, send the gap back to `open`
(`reopen_researched`). A `researched` gap is also rechecked by the
garden like an open one: PASS or GONE resolves it.

**L5: the idle reflect** (plan sections 7 and 10; the L5 spec with the
owner's decisions). app/core/idle/reflect_lens.py, reflect's one door to
the lens, reads the same `lens_active`, `catalog` and `bodies`, and
writes a `reflect` round with `record_round(..., consumer="reflect",
idle_run_id=...)`. Rotation is per consumer: `catalog(consumer=...)`
counts `rounds_since_used` over that consumer's rounds only, so daily
reflect rounds never age the weekly review's counts, nor the reverse.
/lens shows each consumer's newest round (`last_round(consumer=...)`).

**L6a: the garden's «проверить», «применить» and «набросать»**
(docs/decisions.md, L6a). «Проверить» is `check_target` (an open or
done gap this message carries) and `apply_recheck` (one gap's recheck
verdict, from code). A tap on «применить» under an open `link` gap, or
on «набросать» under an open `missing_note` gap, makes a queued
`lens_gap_draft` (`create_draft`, which captures the notes'
`disk_sha256`); the job app/core/lens_assist.py reads only
`assist_sources` (those lens notes' title, kind and body), and stores
the line or the note it gets back (`store_draft`). Its card goes out
(`unsent_drafts`, `mark_draft_sent`); «Да, записать» / «в Inbox» goes
through `draft_target` (fresh or stale), `claim_draft` (the one-shot),
and once vaultd answers `finish_draft` and `mark_gap_written` (open ->
done). `expire_drafts` ends drafts left untapped. `lens_gap_draft`
dies with its gap (CASCADE).

**Who may import this module** is pinned by
tests/test_vault_notes_isolation.py: the sync pass (app/vault/sync.py)
writes, /lens (app/tg/lens.py) reads counts and flips the switch, and
the scheduler (app/core/scheduler.py) asks whether the door is open or
was read through, to queue the daily digest. Nothing else, and in particular no idle kind, research job, web route
or grant -- L2 onwards each adds itself there by one line, justified
against the plan's section 10.

**Consent is checked here too**, as app/vault/_chunks.py does for the
chunk tables: `store` refuses to write while `user_state.notes_consent`
is off. The sync pass checks consent and both flags first; this is the
floor under it.

Nothing here commits except `set_code_access`, whose ALTER ROLE is its
own transaction. Logs carry codes only -- never a title, a path or text.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from sqlalchemy import delete, func, insert, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import Settings
from app.core import lens_graph
from app.db.models import (
    LensGap,
    LensGapDraft,
    LensGardenRun,
    LensNote,
    LensRead,
    LensRound,
    LensVersion,
    NoteLink,
    UserState,
    VaultFile,
)
from app.research.lens_query import GapSeed, NoteSummary
from app.vault._chunks import NotesConsentOff

__all__ = [
    "DRAFT_KINDS",
    "DRAFT_LIVE",
    "DRAFT_STATUSES",
    "GAP_DECISIONS",
    "GAP_DETAIL_MAX",
    "GAP_KINDS",
    "GAP_STATUSES",
    "GAP_TITLE_MAX",
    "LENS_ROLE",
    "RECHECKED_STATUSES",
    "RECHECK_GRACE",
    "REPORT_DIR",
    "RESEARCHABLE_KINDS",
    "ROUND_CONSUMERS",
    "ROUND_OUTCOMES",
    "SUMMARY_FALLBACK_CHARS",
    "AssistSource",
    "AssistSources",
    "Body",
    "CatalogEntry",
    "CodeAccess",
    "DraftCard",
    "DraftNotes",
    "DraftTarget",
    "GardenFacts",
    "GardenMessage",
    "GardenNote",
    "GardenRecord",
    "GardenStatus",
    "GardenView",
    "KnownGap",
    "LastRound",
    "Link",
    "MessageGap",
    "NewGap",
    "NotesConsentOff",
    "Remap",
    "ReportData",
    "ReportGap",
    "ResearchGap",
    "ResearchTarget",
    "Stored",
    "apply_recheck",
    "assist_sources",
    "assist_states",
    "attach_round_to_review",
    "bodies",
    "catalog",
    "check_target",
    "claim_draft",
    "code_access",
    "counts",
    "create_draft",
    "decide_gap",
    "delete_all",
    "delete_for_file",
    "delete_garden",
    "delete_links",
    "draft_card_message",
    "draft_status",
    "draft_target",
    "drafts_made_today",
    "expire_drafts",
    "finish_draft",
    "gap_seed",
    "garden_facts",
    "garden_status",
    "garden_view",
    "iso_week",
    "known_gaps",
    "last_round",
    "lens_active",
    "mark_draft_sent",
    "mark_gap_written",
    "mark_research_adopted",
    "mark_research_sent",
    "mark_run_sent",
    "message_run_id",
    "note_count",
    "reads_between",
    "record_garden",
    "record_round",
    "record_version",
    "remap_gap_notes",
    "reopen_researched",
    "replace_links",
    "report_data",
    "report_path",
    "request_research",
    "research_gaps",
    "research_target",
    "round_rationale",
    "run_message_state",
    "set_code_access",
    "store",
    "store_draft",
    "stored",
    "titles_for",
    "unrecorded_between",
    "unrecorded_reads",
    "unsent_drafts",
    "unsent_run",
    "update_meta",
    "version_hash",
]

logger = logging.getLogger(__name__)

# Created NOLOGIN by migration e4c7a2d9b1f3, exactly as anchor_debug is.
LENS_ROLE = "anchor_lens"


@dataclass(frozen=True)
class Stored:
    """What the sync pass needs to know about a stored lens note to
    decide whether to fetch it again. No body."""

    kind: str
    title: str
    summary: str | None
    body_hash: str
    # L3: the frontmatter aliases, as last stored.
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Link:
    """One `note_link` row, by vault_file id. Exactly one target, and a
    type: `link` for a body link, else the typed property it came from
    (anchor-vault-org-plan.md section 3.1)."""

    src_file_id: int
    dst_file_id: int | None = None
    unresolved_text: str | None = None
    outside: bool = False
    type: str = "link"


async def _consented(session: AsyncSession) -> bool:
    return bool(
        (
            await session.execute(select(UserState.notes_consent).where(UserState.id == 1))
        ).scalar_one_or_none()
    )


# --- lens notes ----------------------------------------------------------------


async def stored(session: AsyncSession) -> dict[int, Stored]:
    """Every stored lens note, by its vault_file id."""
    rows = await session.execute(
        select(
            LensNote.vault_file_id,
            LensNote.kind,
            LensNote.title,
            LensNote.summary,
            LensNote.body_hash,
            LensNote.aliases,
        )
    )
    return {
        file_id: Stored(
            kind=kind, title=title, summary=summary, body_hash=body_hash, aliases=tuple(aliases or ())
        )
        for file_id, kind, title, summary, body_hash, aliases in rows
    }


def _hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _aliases(values: Iterable[str]) -> list[str]:
    """Stripped, non-empty, each kept once, in the order given. Which
    aliases may be stored at all (`would_mask`) is the sync pass's call."""
    return list(dict.fromkeys(v.strip() for v in values if isinstance(v, str) and v.strip()))


async def store(
    session: AsyncSession,
    file_id: int,
    *,
    kind: str,
    title: str,
    summary: str | None,
    body: str,
    now: datetime.datetime,
    aliases: Iterable[str] | None = None,
) -> bool:
    """Insert or replace one lens note, whole. True if anything changed.
    Refuses without notes consent.

    `aliases` (L3) are the note's frontmatter aliases; None keeps the
    stored ones (a pass whose graph is missing or truncated says nothing
    about them), and a new note starts with none. An alias change alone
    counts as a change -- `updated_at` moves -- but is not part of the
    lens's version hash (`version_hash`)."""
    if not await _consented(session):
        raise NotesConsentOff
    body_hash = _hash(body)
    current = (
        await session.execute(select(LensNote).where(LensNote.vault_file_id == file_id))
    ).scalar_one_or_none()
    if current is None:
        session.add(
            LensNote(
                vault_file_id=file_id,
                kind=kind,
                title=title,
                summary=summary,
                aliases=_aliases(aliases or ()),
                body=body,
                body_hash=body_hash,
                chars=len(body),
                updated_at=now,
                created_at=now,
            )
        )
        await session.flush()
        return True
    wanted = list(current.aliases or ()) if aliases is None else _aliases(aliases)
    if (current.kind, current.title, current.summary, current.body_hash, list(current.aliases or ())) == (
        kind,
        title,
        summary,
        body_hash,
        wanted,
    ):
        return False
    current.kind, current.title, current.summary = kind, title, summary
    current.body, current.body_hash, current.chars = body, body_hash, len(body)
    current.aliases = wanted
    current.updated_at = now
    await session.flush()
    return True


async def update_meta(
    session: AsyncSession,
    file_id: int,
    *,
    kind: str,
    title: str,
    summary: str | None,
    now: datetime.datetime,
    aliases: Iterable[str] | None = None,
) -> bool:
    """Kind, title, summary and (L3) aliases change without the file
    changing (a `lens_person_folders` edit, frontmatter the graph
    reports): no fetch needed. `aliases=None` keeps the stored ones, as
    in `store`. True if anything changed."""
    current = (
        await session.execute(select(LensNote).where(LensNote.vault_file_id == file_id))
    ).scalar_one_or_none()
    if current is None:
        return False
    wanted = list(current.aliases or ()) if aliases is None else _aliases(aliases)
    if (current.kind, current.title, current.summary, list(current.aliases or ())) == (
        kind,
        title,
        summary,
        wanted,
    ):
        return False
    current.kind, current.title, current.summary = kind, title, summary
    current.aliases = wanted
    current.updated_at = now
    await session.flush()
    return True


async def delete_for_file(session: AsyncSession, file_id: int) -> int:
    result = await session.execute(delete(LensNote).where(LensNote.vault_file_id == file_id))
    return result.rowcount or 0


async def delete_all(session: AsyncSession) -> int:
    result = await session.execute(delete(LensNote))
    return result.rowcount or 0


async def counts(session: AsyncSession) -> dict[str, int]:
    """Stored lens notes per kind: {"person": n, "concept": m}."""
    rows = await session.execute(select(LensNote.kind, func.count()).group_by(LensNote.kind))
    out = {"person": 0, "concept": 0}
    out.update({kind: n for kind, n in rows})
    return out


# --- links ---------------------------------------------------------------------


def _key(link: Link) -> tuple:
    return (link.src_file_id, link.dst_file_id or 0, link.unresolved_text or "", link.outside, link.type)


async def replace_links(
    session: AsyncSession, links: Iterable[Link], *, keep: Collection[int] = ()
) -> bool:
    """Make `note_link` exactly `links` (as a multiset keyed on source,
    target and type), plus every existing row that starts or ends at a
    file in `keep` (notes a truncated graph did not report). Rewrites
    only when something differs, so an unchanged vault costs one SELECT
    a pass. True if it rewrote."""
    current = sorted(
        (src, dst or 0, unresolved or "", outside, kind)
        for src, dst, unresolved, outside, kind in await session.execute(
            select(
                NoteLink.src_file_id,
                NoteLink.dst_file_id,
                NoteLink.unresolved_text,
                NoteLink.outside,
                NoteLink.type,
            )
        )
    )
    kept = [row for row in current if row[0] in keep or (row[1] and row[1] in keep)]
    wanted = sorted([_key(link) for link in links] + kept)
    if wanted == current:
        return False
    await session.execute(delete(NoteLink))
    if wanted:
        await session.execute(
            insert(NoteLink),
            [
                {
                    "src_file_id": src,
                    "dst_file_id": dst or None,
                    "unresolved_text": unresolved or None,
                    "outside": outside,
                    "type": kind,
                }
                for src, dst, unresolved, outside, kind in wanted
            ],
        )
    await session.flush()
    return True


async def delete_links(session: AsyncSession) -> int:
    result = await session.execute(delete(NoteLink))
    return result.rowcount or 0


# --- versions --------------------------------------------------------------------


def version_hash(
    body_hashes: Iterable[str],
    edges: Iterable[tuple[str, ...]],
    domains: Iterable[tuple[str, str | None, str | None]] = (),
) -> str:
    """sha256 over the sorted body hashes and the sorted lens-to-lens
    edges (src title, dst title): the same lens in any order hashes the
    same (plan section 5).

    A typed edge (anchor-vault-org-plan.md section 3.1) is (src title,
    dst title, type), so changing a property's type (`extends` to
    `opposes`) is a new version. A body link stays a pair, so a lens
    with no typed edges hashes exactly as it did before V1.

    `domains` (V2, the plan's section 4: the garden's input carries
    them) are (title, domain, domain2) of the lens notes that have
    either, so setting or changing a note's domain -- a property, which
    is not in the body hash -- is a new version, and the garden's gate
    sees a changed lens. A lens with no domains hashes as before V2."""
    document: dict = {"notes": sorted(body_hashes), "edges": sorted([list(edge) for edge in edges])}
    rows = sorted(
        [title, domain or "", domain2 or ""] for title, domain, domain2 in domains if domain or domain2
    )
    if rows:
        document["domains"] = rows
    payload = json.dumps(document, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _current_version(session: AsyncSession) -> tuple[str, int]:
    """The lens as it is now: its `version_hash` and its note count."""
    body_hashes = list((await session.execute(select(LensNote.body_hash))).scalars())
    domains = list(
        await session.execute(
            select(LensNote.title, VaultFile.domain, VaultFile.domain2)
            .join(VaultFile, VaultFile.id == LensNote.vault_file_id)
            .where(or_(VaultFile.domain.is_not(None), VaultFile.domain2.is_not(None)))
        )
    )
    src, dst = aliased(LensNote), aliased(LensNote)
    edges = [
        (s, d) if kind == "link" else (s, d, kind)
        for s, d, kind in await session.execute(
            select(src.title, dst.title, NoteLink.type)
            .select_from(NoteLink)
            .join(src, src.vault_file_id == NoteLink.src_file_id)
            .join(dst, dst.vault_file_id == NoteLink.dst_file_id)
        )
    ]
    return version_hash(body_hashes, edges, [tuple(row) for row in domains]), len(body_hashes)


async def record_version(session: AsyncSession) -> bool:
    """A `lens_version` row for the lens as it is now, unless one with
    the same hash already exists. True if a row was added."""
    current, note_count = await _current_version(session)
    stmt = (
        pg_insert(LensVersion)
        .values(hash=current, note_count=note_count)
        .on_conflict_do_nothing(index_elements=[LensVersion.hash])
        .returning(LensVersion.id)
    )
    return (await session.execute(stmt)).first() is not None


# --- L2: the weekly review's round (plan section 7); L5: reflect's -----------------

# ck_lens_round_consumer and ck_lens_round_outcome (migrations c6d2e8a4f917
# and, for `reflect`, 3d3efa0cbc9a).
ROUND_CONSUMERS = ("review", "reflect")
ROUND_OUTCOMES = ("grounded", "empty", "fallback")

# Plan section 7: a note without a frontmatter `summary` is described
# in the catalog by the start of its body, this long.
SUMMARY_FALLBACK_CHARS = 300


@dataclass(frozen=True)
class CatalogEntry:
    """One line of the selector's catalog (plan section 7).

    `summary` is the note's frontmatter summary, or else the first
    `SUMMARY_FALLBACK_CHARS` characters of its body, whitespace
    collapsed either way. `links` are the titles of the other lens notes
    this one links to or is linked from, sorted, never a knowledge-only
    note's. `rounds_since_used` counts the rounds of the catalog's own
    consumer (`review` or, from L5, `reflect`) recorded since that
    consumer last selected the note (0: picked in its latest round);
    None when it never did -- the prompt says «никогда».
    """

    id: int
    kind: str
    title: str
    summary: str
    links: tuple[str, ...]
    rounds_since_used: int | None


@dataclass(frozen=True)
class Body:
    """One selected note, whole, for the grounding call's lens block."""

    id: int
    title: str
    body: str
    chars: int


@dataclass(frozen=True)
class LastRound:
    """The newest round (of one consumer, or of any), for /lens: when and
    how it ended. No text."""

    id: int
    consumer: str
    outcome: str
    created_at: datetime.datetime


def _collapse(value: str) -> str:
    return " ".join(value.split())


async def note_count(session: AsyncSession) -> int:
    """How many lens notes are stored."""
    return (await session.execute(select(func.count()).select_from(LensNote))).scalar_one()


async def lens_active(session: AsyncSession, settings: Settings) -> bool:
    """Whether this round uses the lens at all: LENS_ENABLED, and between
    1 and LENS_CATALOG_MAX_NOTES notes stored (plan section 7: over the
    cap the lens is not used rather than silently cut). False means the
    review runs exactly as it did before L2. The sync pass keeps rows
    only under notes consent and VAULT_KNOWLEDGE_ENABLED too, and
    deletes them when either goes off."""
    if not settings.LENS_ENABLED:
        return False
    return 1 <= await note_count(session) <= settings.LENS_CATALOG_MAX_NOTES


def _check_consumer(consumer: str) -> None:
    if consumer not in ROUND_CONSUMERS:
        raise ValueError(f"unknown lens round consumer: {consumer!r}")


async def _rounds_since_used(session: AsyncSession, consumer: str) -> dict[int, int]:
    """note id -> `consumer`'s rounds recorded after the latest of its
    rounds that selected it.

    Per consumer (the L5 spec section 2): reflect runs daily and the
    review weekly, so counting both together would let a week of
    reflect rounds age every note the review picked, and its rotation
    rule («не выбирали 4 раунда») would stop meaning four weeks. Each
    consumer's rotation counts its own rounds only, both ways."""
    rows = await session.execute(
        text(
            "with picked as ("
            "  select u.note_id, max(r.id) as last_id"
            "  from lens_round as r, unnest(r.selected_note_ids) as u(note_id)"
            "  where r.consumer = :consumer"
            "  group by u.note_id"
            ")"
            " select p.note_id,"
            "        (select count(*) from lens_round as later"
            "         where later.consumer = :consumer and later.id > p.last_id)"
            " from picked as p"
        ),
        {"consumer": consumer},
    )
    return {int(note_id): int(since) for note_id, since in rows}


async def catalog(session: AsyncSession, consumer: str = "review") -> list[CatalogEntry]:
    """Every lens note as a catalog entry, ordered by title (then id),
    with `rounds_since_used` counted over `consumer`'s rounds only
    (`review`, L2's default, or `reflect`). An unknown consumer raises
    ValueError."""
    _check_consumer(consumer)
    notes = (
        await session.execute(
            select(
                LensNote.id,
                LensNote.vault_file_id,
                LensNote.kind,
                LensNote.title,
                LensNote.summary,
                func.left(LensNote.body, SUMMARY_FALLBACK_CHARS * 4),
            ).order_by(LensNote.title, LensNote.id)
        )
    ).all()
    by_file = {file_id: title for _id, file_id, _kind, title, _summary, _head in notes}
    links: dict[int, set[str]] = {file_id: set() for file_id in by_file}
    for src, dst in await session.execute(
        select(NoteLink.src_file_id, NoteLink.dst_file_id).where(
            NoteLink.src_file_id.in_(by_file), NoteLink.dst_file_id.in_(by_file)
        )
    ):
        if src == dst:
            continue
        links[src].add(by_file[dst])
        links[dst].add(by_file[src])
    since = await _rounds_since_used(session, consumer)
    entries = []
    for note_id, file_id, kind, title, summary, head in notes:
        described = _collapse(summary or "") or _collapse(head)[:SUMMARY_FALLBACK_CHARS]
        entries.append(
            CatalogEntry(
                id=note_id,
                kind=kind,
                title=title,
                summary=described,
                links=tuple(sorted(links[file_id])),
                rounds_since_used=since.get(note_id),
            )
        )
    return entries


async def bodies(session: AsyncSession, ids: Iterable[int]) -> list[Body]:
    """The notes with these ids, whole, in the order given; an id that is
    not (or no longer) a lens note is skipped, a repeated one kept once.
    The character budget is the caller's (LENS_ROUND_MAX_CHARS)."""
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return []
    rows = {
        note_id: Body(id=note_id, title=title, body=body, chars=chars)
        for note_id, title, body, chars in await session.execute(
            select(LensNote.id, LensNote.title, LensNote.body, LensNote.chars).where(
                LensNote.id.in_(wanted)
            )
        )
    }
    return [rows[note_id] for note_id in wanted if note_id in rows]


async def titles_for(session: AsyncSession, ids: Iterable[int] | None) -> list[str]:
    """The current titles of these lens notes, in the order given; ids
    no longer in the lens are skipped, a repeated one kept once (the
    card's «основание»)."""
    wanted = list(dict.fromkeys(ids or ()))
    if not wanted:
        return []
    rows = dict(
        (
            await session.execute(
                select(LensNote.id, LensNote.title).where(LensNote.id.in_(wanted))
            )
        ).all()
    )
    return [rows[note_id] for note_id in wanted if note_id in rows]


async def record_round(
    session: AsyncSession,
    *,
    selected_note_ids: Iterable[int],
    rationale: str | None,
    outcome: str,
    consumer: str = "review",
    weekly_review_id: int | None = None,
    idle_run_id: int | None = None,
) -> int:
    """Insert one `lens_round` row against the `lens_version` of the lens
    as it is now -- looked up by its hash, not by recency, since a lens
    that returns to an earlier state reuses that state's row (plan
    section 7: the round records the version it ran against; no such
    row yet: null) -- and return its id. `selected_note_ids` are stored as
    given (the caller has validated them against the catalog); an empty
    selection is a round too. Flushes, never commits.

    The link rule (`ck_lens_round_link`, L5) is checked here first, as a
    ValueError rather than a failed flush: a `review` round never takes
    an `idle_run_id`, a `reflect` round never a `weekly_review_id`. A
    `reflect` round takes no rationale either (the L5 spec's deviation
    3, owner-approved: the selector's `why` would be written from the
    week, and no screen shows it)."""
    _check_consumer(consumer)
    if consumer == "review" and idle_run_id is not None:
        raise ValueError("a review lens round has no idle run")
    if consumer == "reflect" and weekly_review_id is not None:
        raise ValueError("a reflect lens round has no weekly review")
    if consumer == "reflect" and rationale is not None:
        raise ValueError("a reflect lens round stores no rationale")
    if outcome not in ROUND_OUTCOMES:
        raise ValueError(f"unknown lens round outcome: {outcome!r}")
    current, _count = await _current_version(session)
    version_id = (
        await session.execute(select(LensVersion.id).where(LensVersion.hash == current))
    ).scalar_one_or_none()
    row = LensRound(
        consumer=consumer,
        weekly_review_id=weekly_review_id,
        idle_run_id=idle_run_id,
        lens_version_id=version_id,
        selected_note_ids=[int(i) for i in selected_note_ids],
        rationale=rationale,
        outcome=outcome,
    )
    session.add(row)
    await session.flush()
    logger.info(
        "lens round recorded",
        extra={"lens_round_id": row.id, "event": outcome, "count": len(row.selected_note_ids)},
    )
    return row.id


async def attach_round_to_review(session: AsyncSession, round_id: int, review_id: int) -> None:
    """Point a round at the `weekly_review` row it served, once that row
    exists (the round runs inside the analysis, before the review is
    stored). Flushes, never commits."""
    await session.execute(
        update(LensRound).where(LensRound.id == round_id).values(weekly_review_id=review_id)
    )
    await session.flush()


async def round_rationale(session: AsyncSession, round_id: int) -> str | None:
    """The selector's `why` for one round («почему эти заметки?»); None
    when the round is gone or had none."""
    return (
        await session.execute(select(LensRound.rationale).where(LensRound.id == round_id))
    ).scalar_one_or_none()


async def last_round(session: AsyncSession, consumer: str | None = None) -> LastRound | None:
    """The newest round of `consumer` (`review` or `reflect`), or of any
    consumer when it is None; None before the first. /lens asks per
    consumer (L5), so a daily reflect round never hides the review's
    line."""
    stmt = select(LensRound.id, LensRound.consumer, LensRound.outcome, LensRound.created_at)
    if consumer is not None:
        _check_consumer(consumer)
        stmt = stmt.where(LensRound.consumer == consumer)
    row = (
        await session.execute(
            stmt.order_by(LensRound.created_at.desc(), LensRound.id.desc()).limit(1)
        )
    ).first()
    return None if row is None else LastRound(*row)


# --- L3: the garden (plan section 8; the L3 spec) ------------------------------------

# ck_lens_gap_kind and ck_lens_gap_status (migration b3e9f5a1c7d2).
# `researched` is L4's; nothing in L3 sets it.
GAP_KINDS = ("link", "missing_note", "tension", "bridge")
GAP_STATUSES = ("open", "done", "dismissed", "resolved", "researched")
# What a tap may make of an open gap: «Сделал» and «Не нужно».
GAP_DECISIONS = ("done", "dismissed")
# The statuses every garden run rechecks (and may resolve). L4 adds
# `researched`: a research in flight does not keep a gap alive once the
# lens itself has closed it.
RECHECKED_STATUSES = ("open", "done", "researched")
# L4 (the L4 spec section 1): the gaps a web search can help with. Not
# `link`: its fix is an edge between two notes that already exist.
RESEARCHABLE_KINDS = ("missing_note", "tension", "bridge")
# ck_lens_gap_title_len and ck_lens_gap_detail_len.
GAP_TITLE_MAX = 80
GAP_DETAIL_MAX = 300
# vaultd's writable `Anchor/Reports` (L3 spec section 3).
REPORT_DIR = "Anchor/Reports"

_SIGNATURE_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_WEEK_RE = re.compile(r"^[0-9]{4}-W[0-9]{2}$")


def iso_week(day: datetime.date) -> str:
    """The ISO week `day` falls in, as `lens_garden_run.iso_week` stores
    it: `2026-W40`. The caller passes the user's local date."""
    year, week, _weekday = day.isocalendar()
    return f"{year}-W{week:02d}"


def report_path(week: str, epoch: str) -> str:
    """The run's note: `Anchor/Reports/Lens garden 2026-W40-k3f7qa.md`.
    The vault epoch is in the name for the reason it is in every file
    Echo creates (app/vault/epoch.py): a pre-/delete copy re-uploaded by
    an offline device must never take the new file's path."""
    return f"{REPORT_DIR}/Lens garden {week}-{epoch}.md"


@dataclass(frozen=True)
class GardenFacts:
    """What the garden's gate needs (app/core/idle/lens_garden.py's
    `gate_facts`). No text.

    `version_id` is the `lens_version` row of the lens as it is now,
    found by its hash as `record_round` does (a lens back at an earlier
    state reuses that state's row, so "the newest row" would miss the
    change); None before the sync pass has recorded one. `done` counts
    the gaps the user marked done, which the next run must recheck."""

    notes: int
    last_run_at: datetime.datetime | None
    last_iso_week: str | None
    last_version_id: int | None
    version_id: int | None
    done: int


@dataclass(frozen=True)
class GardenNote:
    """One lens note as the garden's deterministic step sees it. The body
    is for mention matching and terms, in code only: it never reaches the
    model (L3 spec section 6)."""

    id: int
    file_id: int
    kind: str
    title: str
    aliases: tuple[str, ...]
    summary: str | None
    body: str
    updated_at: datetime.datetime
    # When the row (and its id) was made: a gap takes only a note made
    # after it as its note under a new id (`lens_graph.match_gap_notes`).
    created_at: datetime.datetime | None = None
    # V2 (anchor-vault-org-plan.md section 4): the note's `domain` and
    # `domain2` (`vault_file`), None when it has none.
    domain: str | None = None
    domain2: str | None = None


@dataclass(frozen=True)
class GardenView:
    """The lens as a graph, for step 1 (L3 spec section 5).

    - `notes`: every lens note, by title then id.
    - `edges`: every resolved link with at least one lens end, as
      (src file id, dst file id), each pair once, no self-links. A
      knowledge note appears here only as its file id: anonymous.
    - `outside`: lens file id -> links out of it to notes the bot may
      not see (counted, never named).
    - `unresolved`: (lens file id, target text) for links out of lens
      notes to no note at all, each pair once.
    - `knowledge_titles`: file id -> title (the file name) of every
      knowledge note that is not in the lens. For local checks only --
      a missing_note that already exists, a recheck -- and never for a
      prompt, a log, a gap's text or anything Claude Code can read.
    - `version_id`: as in `GardenFacts`.
    - `edge_types` (V2): (src file id, dst file id) -> the sorted types
      of the edges between them that way (`link`, `author`, `extends`,
      `opposes`, `answers`), for every pair in `edges`.
    - `knowledge_domains` (V2): file id -> `domain` of every knowledge
      note in `edges` that has one. Counted by the garden (cross-domain
      links), never named, never in a prompt.
    """

    notes: tuple[GardenNote, ...]
    edges: tuple[tuple[int, int], ...]
    outside: dict[int, int]
    unresolved: tuple[tuple[int, str], ...]
    knowledge_titles: dict[int, str]
    version_id: int | None
    edge_types: dict[tuple[int, int], tuple[str, ...]] = field(default_factory=dict)
    knowledge_domains: dict[int, str] = field(default_factory=dict)


@dataclass(frozen=True)
class KnownGap:
    """A gap that is not resolved (open, done, dismissed or researched):
    what the next run dedups against, marks «уже предложено», and --
    open and done ones -- rechecks."""

    id: int
    garden_run_id: int
    kind: str
    note_ids: tuple[int, ...]
    titles: tuple[str, ...]
    title: str | None
    detail: str
    status: str
    signature: str
    recheck: dict
    reopened: int
    # When the garden raised it (its run's clock before reading the
    # lens): a note made at or before it cannot be its note under a new
    # id (`lens_graph.match_gap_notes`).
    created_at: datetime.datetime | None = None


class Remap(NamedTuple):
    """A live gap's `note_ids` as read (`before`) and as its notes were
    found under new ids (`after`, `lens_graph.match_gap_notes`). Stored
    only while the row still holds `before`: a tap may have moved them
    on since they were read."""

    before: tuple[int, ...]
    after: tuple[int, ...]


@dataclass(frozen=True)
class NewGap:
    """One validated gap to insert. `signature` and `recheck` are
    app/core/lens_graph.py's (the L3 spec's section 7); `titles` are the
    notes' titles now, `title` the proposed note's (missing_note only)."""

    kind: str
    note_ids: tuple[int, ...]
    titles: tuple[str, ...]
    title: str | None
    detail: str
    signature: str
    recheck: dict


@dataclass(frozen=True)
class GardenRecord:
    """What `record_garden` did: the run's id, the ids of the gaps it
    inserted, how many proposed gaps an existing live signature
    swallowed, how many gaps it resolved and reopened, and how many
    never-sent open gaps it carried over from an earlier unsent run."""

    run_id: int
    new_ids: tuple[int, ...]
    deduped: int
    resolved: int
    reopened: int
    carried: int = 0


@dataclass(frozen=True)
class MessageGap:
    """One numbered item of a run's Telegram message.

    `status` is the gap's status now. `actionable` is whether this
    message's keyboard still has its row: it is open and its buttons are
    this message's (a gap a later run reopened has moved on to that
    run's message). `checkable` (L6a) is whether its «проверить» is
    this message's: open or done, and carried by this message."""

    id: int
    kind: str
    titles: tuple[str, ...]
    title: str | None
    detail: str
    reopened: int
    status: str
    actionable: bool
    checkable: bool = False


@dataclass(frozen=True)
class GardenMessage:
    """A run's one Telegram message (owner amendment (b)), before it is
    sent (`unsent_run`) or to re-render it after a tap
    (`run_message_state`).

    `new` and `reopened` count this message's gaps never reopened (raised
    by this run, or carried over from an unsent one) and reopened
    (`MessageGap.reopened > 0`); `older_open`
    counts the open gaps of earlier runs, whose buttons are in earlier
    messages. `report_path` is the run's note once the vault pass has
    written it, else None. `tg_message_id` is None until sent."""

    run_id: int
    iso_week: str
    new: int
    reopened: int
    older_open: int
    report_path: str | None
    gaps: tuple[MessageGap, ...]
    tg_message_id: int | None


@dataclass(frozen=True)
class ReportGap:
    """One gap in the Obsidian report, with its status now."""

    id: int
    kind: str
    note_ids: tuple[int, ...]
    titles: tuple[str, ...]
    title: str | None
    detail: str
    status: str
    reopened: int


@dataclass(frozen=True)
class ReportData:
    """Everything `render_report` needs for the latest run with gaps
    (L3 spec section 3): the run, its gaps, «Ещё открыто» (open gaps of
    earlier runs), its findings for «Структура», and the current lens
    titles by `lens_note` id -- the only notes the report may link to."""

    run_id: int
    iso_week: str
    created_at: datetime.datetime
    findings: dict
    gaps: tuple[ReportGap, ...]
    still_open: tuple[ReportGap, ...]
    lens_titles: dict[int, str]


@dataclass(frozen=True)
class GardenStatus:
    """/lens's «Сад: <дата>, открыто N»: the latest run and the open
    gaps across all runs."""

    last_run_at: datetime.datetime
    iso_week: str
    open: int


async def _current_version_id(session: AsyncSession) -> int | None:
    current, _count = await _current_version(session)
    return (
        await session.execute(select(LensVersion.id).where(LensVersion.hash == current))
    ).scalar_one_or_none()


async def garden_facts(session: AsyncSession) -> GardenFacts:
    """The gate's facts: how many lens notes, the last run (when, which
    week, which lens version), the lens version now, and the done gaps
    waiting for a recheck."""
    last = (
        await session.execute(
            select(LensGardenRun.created_at, LensGardenRun.iso_week, LensGardenRun.lens_version_id)
            .order_by(LensGardenRun.id.desc())
            .limit(1)
        )
    ).first()
    done = (
        await session.execute(
            select(func.count()).select_from(LensGap).where(LensGap.status == "done")
        )
    ).scalar_one()
    return GardenFacts(
        notes=await note_count(session),
        last_run_at=last[0] if last else None,
        last_iso_week=last[1] if last else None,
        last_version_id=last[2] if last else None,
        version_id=await _current_version_id(session),
        done=int(done),
    )


async def garden_view(session: AsyncSession) -> GardenView:
    """The lens as a graph (see `GardenView`). Reads every lens note
    whole, so call it once a run."""
    notes = tuple(
        GardenNote(
            id=note_id,
            file_id=file_id,
            kind=kind,
            title=title,
            aliases=tuple(aliases or ()),
            summary=summary,
            body=body,
            updated_at=updated_at,
            created_at=created_at,
            domain=domain,
            domain2=domain2,
        )
        for (
            note_id, file_id, kind, title, aliases, summary, body, updated_at, created_at,
            domain, domain2,
        ) in await session.execute(
            select(
                LensNote.id,
                LensNote.vault_file_id,
                LensNote.kind,
                LensNote.title,
                LensNote.aliases,
                LensNote.summary,
                LensNote.body,
                LensNote.updated_at,
                LensNote.created_at,
                VaultFile.domain,
                VaultFile.domain2,
            )
            .outerjoin(VaultFile, VaultFile.id == LensNote.vault_file_id)
            .order_by(LensNote.title, LensNote.id)
        )
    )
    lens_files = {note.file_id for note in notes}
    edges: set[tuple[int, int]] = set()
    edge_types: dict[tuple[int, int], set[str]] = {}
    outside: dict[int, int] = {}
    unresolved: set[tuple[int, str]] = set()
    if lens_files:
        rows = await session.execute(
            select(
                NoteLink.src_file_id,
                NoteLink.dst_file_id,
                NoteLink.unresolved_text,
                NoteLink.outside,
                NoteLink.type,
            ).where(or_(NoteLink.src_file_id.in_(lens_files), NoteLink.dst_file_id.in_(lens_files)))
        )
        for src, dst, target, is_outside, kind in rows:
            if dst is not None:
                if src != dst:
                    edges.add((src, dst))
                    edge_types.setdefault((src, dst), set()).add(kind or "link")
            elif src in lens_files and is_outside:
                outside[src] = outside.get(src, 0) + 1
            elif src in lens_files and target is not None:
                unresolved.add((src, target))
    knowledge_titles = {
        file_id: _file_title(path)
        for file_id, path in await session.execute(
            select(VaultFile.id, VaultFile.path).where(
                VaultFile.role == "note",
                VaultFile.note_class == "knowledge",
                VaultFile.id.not_in(select(LensNote.vault_file_id)),
            )
        )
    }
    linked = {file_id for pair in edges for file_id in pair} - lens_files
    knowledge_domains: dict[int, str] = {}
    if linked:
        knowledge_domains = {
            file_id: domain
            for file_id, domain in await session.execute(
                select(VaultFile.id, VaultFile.domain).where(
                    VaultFile.id.in_(linked), VaultFile.domain.is_not(None)
                )
            )
        }
    return GardenView(
        notes=notes,
        edges=tuple(sorted(edges)),
        outside=outside,
        unresolved=tuple(sorted(unresolved)),
        knowledge_titles=knowledge_titles,
        version_id=await _current_version_id(session),
        edge_types={pair: tuple(sorted(kinds)) for pair, kinds in edge_types.items()},
        knowledge_domains=knowledge_domains,
    )


def _file_title(path: str) -> str:
    """A note's title is its file name without `.md` (app/vault/sync.py's
    `_note_title`, the plan's own rule)."""
    name = path.rsplit("/", 1)[-1]
    return name[: -len(".md")] if name.endswith(".md") else name


def _known(row: LensGap) -> KnownGap:
    return KnownGap(
        id=row.id,
        garden_run_id=row.garden_run_id,
        kind=row.kind,
        note_ids=tuple(row.note_ids or ()),
        titles=tuple(row.titles or ()),
        title=row.title,
        detail=row.detail,
        status=row.status,
        signature=row.signature,
        recheck=dict(row.recheck or {}),
        reopened=row.reopened,
        created_at=row.created_at,
    )


async def known_gaps(session: AsyncSession) -> list[KnownGap]:
    """Every gap that is not resolved, by id."""
    rows = (
        await session.execute(
            select(LensGap).where(LensGap.status != "resolved").order_by(LensGap.id)
        )
    ).scalars()
    return [_known(row) for row in rows]


def _check_new_gap(gap: NewGap) -> None:
    if gap.kind not in GAP_KINDS:
        raise ValueError(f"unknown lens gap kind: {gap.kind!r}")
    if not _SIGNATURE_RE.match(gap.signature):
        raise ValueError("lens gap signature must be 64 lowercase hex characters")
    if gap.title is not None and len(gap.title) > GAP_TITLE_MAX:
        raise ValueError(f"lens gap title over {GAP_TITLE_MAX} characters")
    if len(gap.detail) > GAP_DETAIL_MAX:
        raise ValueError(f"lens gap detail over {GAP_DETAIL_MAX} characters")


async def record_garden(
    session: AsyncSession,
    *,
    idle_run_id: int | None,
    iso_week: str,
    version_id: int | None,
    findings: dict,
    resolved_ids: Iterable[int],
    reopened_ids: Iterable[int],
    new: Iterable[NewGap],
    now: datetime.datetime | None = None,
    remapped: Mapping[int, Remap] | None = None,
) -> GardenRecord:
    """Write one garden run, all of it or nothing (the caller's one
    transaction; flushes, never commits):

    1. the `lens_garden_run` row (UNIQUE on `iso_week`: a second run in
       the same week fails with IntegrityError -- the gate prevents it);
    2. `resolved_ids`: open, done or (L4) researched gaps whose recheck
       passed or whose note is gone become `resolved` (any other status
       is left alone);
    3. `reopened_ids`: done gaps whose recheck failed become open again,
       `reopened` + 1, their decision and message cleared, and move to
       this run -- so this run's message carries them, marked «снова»;
    4. open gaps of an earlier run whose message never went out (held
       by a long /quiet, a pause, failed sends) move to this run too, and
       that run is marked sent with no message: only the latest run's
       message is ever sent (`unsent_run`), and without the move those
       gaps would never get a keyboard row, while their live signatures
       kept them from being raised again (owner amendment (b): earlier
       gaps ride the new run's message);
    5. `new`: inserted with ON CONFLICT DO NOTHING on the partial unique
       index, so a signature that is open, done, dismissed or researched
       -- including one earlier in `new` -- is dropped and counted as
       deduped. Only a resolved signature may recur;
    6. `remapped`: gap id -> `Remap`, for live gaps whose notes the
       recheck found by title under new `lens_note` ids
       (`lens_graph.recheck_gap`): a note moved, renamed with its old
       name as an alias, or out of the lens and back. Stored only where
       the gap still holds the ids the run read: the run read them
       before its model call, and a tap («набросать», «проверить») may
       have stored newer ones since.

    Raises ValueError on an unknown kind, a malformed signature or week,
    or text over the columns' limits: step 2's validation should already
    have caught them. `now` stamps `resolved_at` and the new gaps'
    `created_at` -- the run's clock from before it read the lens, which
    `match_gap_notes` compares notes' birth with (the database's clock
    when None)."""
    if not _ISO_WEEK_RE.match(iso_week):
        raise ValueError("iso_week must look like 2026-W40")
    if not isinstance(findings, dict):
        raise ValueError("findings must be a JSON object")
    gaps = list(new)
    for gap in gaps:
        _check_new_gap(gap)
    stamp = now if now is not None else func.now()

    run = LensGardenRun(
        idle_run_id=idle_run_id, iso_week=iso_week, lens_version_id=version_id, findings=findings
    )
    session.add(run)
    await session.flush()

    resolved = 0
    resolve = sorted({int(i) for i in resolved_ids})
    if resolve:
        result = await session.execute(
            update(LensGap)
            .where(LensGap.id.in_(resolve), LensGap.status.in_(RECHECKED_STATUSES))
            .values(status="resolved", resolved_at=stamp)
        )
        resolved = result.rowcount or 0

    reopened = 0
    reopen = sorted({int(i) for i in reopened_ids})
    if reopen:
        result = await session.execute(
            update(LensGap)
            .where(LensGap.id.in_(reopen), LensGap.status == "done")
            .values(
                status="open",
                reopened=LensGap.reopened + 1,
                decided_at=None,
                tg_message_id=None,
                garden_run_id=run.id,
            )
        )
        reopened = result.rowcount or 0

    unsent = (
        select(LensGardenRun.id)
        .where(LensGardenRun.id < run.id, LensGardenRun.sent_at.is_(None))
        .scalar_subquery()
    )
    carried = (
        await session.execute(
            update(LensGap)
            .where(
                LensGap.garden_run_id.in_(unsent),
                LensGap.status == "open",
                LensGap.tg_message_id.is_(None),
            )
            .values(garden_run_id=run.id)
        )
    ).rowcount or 0
    await session.execute(
        update(LensGardenRun)
        .where(LensGardenRun.id < run.id, LensGardenRun.sent_at.is_(None))
        .values(sent_at=stamp)
    )

    stored_remaps = 0
    for gap_id, remap in sorted((remapped or {}).items()):
        stored_remaps += (
            await session.execute(
                update(LensGap)
                .where(
                    LensGap.id == int(gap_id),
                    LensGap.status != "resolved",
                    LensGap.note_ids == [int(i) for i in remap.before],
                )
                .values(note_ids=[int(i) for i in remap.after])
            )
        ).rowcount or 0

    new_ids: list[int] = []
    for gap in gaps:
        stmt = (
            pg_insert(LensGap)
            .values(
                garden_run_id=run.id,
                kind=gap.kind,
                note_ids=[int(i) for i in gap.note_ids],
                titles=list(gap.titles),
                title=gap.title,
                detail=gap.detail,
                signature=gap.signature,
                recheck=dict(gap.recheck),
                created_at=stamp,
            )
            .on_conflict_do_nothing(
                # A literal, not a bound parameter: Postgres infers the
                # partial index only from a predicate it can match.
                index_elements=[LensGap.signature], index_where=text("status <> 'resolved'")
            )
            .returning(LensGap.id)
        )
        inserted = (await session.execute(stmt)).scalar_one_or_none()
        if inserted is not None:
            new_ids.append(inserted)
    await session.flush()
    record = GardenRecord(
        run_id=run.id,
        new_ids=tuple(new_ids),
        deduped=len(gaps) - len(new_ids),
        resolved=resolved,
        reopened=reopened,
        carried=carried,
    )
    logger.info(
        "lens garden recorded",
        extra={
            "garden_run_id": run.id,
            "count": len(new_ids),
            "dropped": record.deduped,
            "closed": resolved,
            "updated": reopened,
            "remapped": stored_remaps,
        },
    )
    return record


async def _epoch(session: AsyncSession) -> str | None:
    return (
        await session.execute(select(UserState.vault_epoch).where(UserState.id == 1))
    ).scalar_one_or_none()


async def _report_written(session: AsyncSession, week: str) -> str | None:
    """The run's note path, once vaultd has confirmed the note: a
    `report` row alone is not enough, since `_render_reports` commits it
    before the create, and a create that fails with anything but
    REFUSED or CONFLICT leaves it behind with no file. `disk_sha256` is
    set only by a confirmed write (or the manifest finding one)."""
    epoch = await _epoch(session)
    if not epoch:
        return None
    path = report_path(week, epoch)
    found = (
        await session.execute(
            select(VaultFile.id).where(
                VaultFile.path == path,
                VaultFile.role == "report",
                VaultFile.state == "ok",
                VaultFile.disk_sha256.is_not(None),
            )
        )
    ).scalar_one_or_none()
    return path if found is not None else None


async def _older_open(session: AsyncSession, run_id: int) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(LensGap)
                .where(LensGap.status == "open", LensGap.garden_run_id < run_id)
            )
        ).scalar_one()
    )


def _message_gap(row: LensGap, message_id: int | None, reopened: int | None = None) -> MessageGap:
    return MessageGap(
        id=row.id,
        kind=row.kind,
        titles=tuple(row.titles or ()),
        title=row.title,
        detail=row.detail,
        reopened=row.reopened if reopened is None else reopened,
        status=row.status,
        actionable=row.status == "open"
        and message_id is not None
        and row.tg_message_id == message_id,
        checkable=row.status in ("open", "done")
        and message_id is not None
        and row.tg_message_id == message_id,
    )


async def _unsent_gaps(session: AsyncSession, run_id: int) -> list[LensGap]:
    return list(
        (
            await session.execute(
                select(LensGap)
                .where(
                    LensGap.garden_run_id == run_id,
                    LensGap.status == "open",
                    LensGap.tg_message_id.is_(None),
                )
                .order_by(LensGap.id)
            )
        ).scalars()
    )


async def unsent_run(session: AsyncSession) -> GardenMessage | None:
    """The latest run, if its message has not been sent (None otherwise,
    or before the first run). There is no earlier unsent run:
    `record_garden` moves an unsent run's open gaps into the next run
    and marks it sent with no message, so the latest message carries
    them.

    Its gaps are the run's open gaps without a message -- the new ones,
    the ones it reopened and the ones it carried over -- by id. A run with none still returns
    (`gaps` empty): the caller decides whether a message with nothing to
    tap is worth sending, and marks the run sent either way
    (`mark_run_sent` with `message_id=None`)."""
    run = (
        await session.execute(select(LensGardenRun).order_by(LensGardenRun.id.desc()).limit(1))
    ).scalar_one_or_none()
    if run is None or run.sent_at is not None:
        return None
    rows = await _unsent_gaps(session, run.id)
    return GardenMessage(
        run_id=run.id,
        iso_week=run.iso_week,
        new=sum(1 for row in rows if row.reopened == 0),
        reopened=sum(1 for row in rows if row.reopened > 0),
        older_open=await _older_open(session, run.id),
        report_path=await _report_written(session, run.iso_week),
        gaps=tuple(_message_gap(row, None) for row in rows),
        tg_message_id=None,
    )


async def mark_run_sent(
    session: AsyncSession,
    run_id: int,
    message_id: int | None,
    *,
    gap_ids: Iterable[int] | None = None,
    now: datetime.datetime | None = None,
) -> bool:
    """Record that the run's message went out: `sent_at`, the message's
    id, and the gaps it lists in order (`gap_ids`, by default exactly
    the ones `unsent_run` listed) on the run; the message's id on each
    of those gaps, which is what makes their buttons live. Only the
    run's open gaps without a message are stamped. `message_id=None`
    marks the run sent with nothing sent. False (and nothing written)
    when the run is gone or already marked. Flushes, never commits."""
    run = await session.get(LensGardenRun, run_id)
    if run is None or run.sent_at is not None:
        return False
    if gap_ids is None:
        listed = [row.id for row in await _unsent_gaps(session, run_id)]
    else:
        listed = list(dict.fromkeys(int(i) for i in gap_ids))
    if message_id is None:
        listed = []
    counts = dict(
        (
            await session.execute(select(LensGap.id, LensGap.reopened).where(LensGap.id.in_(listed)))
        ).all()
    ) if listed else {}
    run.sent_at = now if now is not None else func.now()
    run.tg_message_id = message_id
    run.sent_gap_ids = listed
    # Each gap's `reopened` as this message shows it, for re-renders.
    run.sent_reopened = [int(counts.get(gap_id, 0)) for gap_id in listed]
    if message_id is not None and listed:
        await session.execute(
            update(LensGap)
            .where(
                LensGap.id.in_(listed),
                LensGap.garden_run_id == run_id,
                LensGap.status == "open",
                LensGap.tg_message_id.is_(None),
            )
            .values(tg_message_id=message_id)
        )
    await session.flush()
    logger.info(
        "lens garden message sent",
        extra={"garden_run_id": run_id, "count": len(run.sent_gap_ids)},
    )
    return True


async def message_run_id(session: AsyncSession, message_id: int) -> int | None:
    """The run whose message this is, for a tap's re-render."""
    return (
        await session.execute(
            select(LensGardenRun.id).where(LensGardenRun.tg_message_id == message_id)
        )
    ).scalar_one_or_none()


async def run_message_state(session: AsyncSession, run_id: int) -> GardenMessage | None:
    """The run's sent message as it should read now: the same gaps in the
    same order (`sent_gap_ids`, so the numbering never shifts), each with
    its status now and whether its row is still on the keyboard. The
    header's counts and each item's «снова» are as sent
    (`sent_reopened`): a gap a later run reopened has moved on to that
    run's message, and this one still says what it delivered. None
    when the run is gone or was never sent with a message."""
    run = await session.get(LensGardenRun, run_id)
    if run is None or run.tg_message_id is None:
        return None
    listed = list(run.sent_gap_ids or ())
    rows = {
        row.id: row
        for row in (
            await session.execute(select(LensGap).where(LensGap.id.in_(listed)))
        ).scalars()
    } if listed else {}
    sent = dict(zip(listed, run.sent_reopened or ()))
    gaps = [
        _message_gap(rows[gap_id], run.tg_message_id, sent.get(gap_id))
        for gap_id in listed
        if gap_id in rows
    ]
    return GardenMessage(
        run_id=run.id,
        iso_week=run.iso_week,
        new=sum(1 for gap in gaps if gap.reopened == 0),
        reopened=sum(1 for gap in gaps if gap.reopened > 0),
        older_open=await _older_open(session, run.id),
        report_path=await _report_written(session, run.iso_week),
        gaps=tuple(gaps),
        tg_message_id=run.tg_message_id,
    )


async def decide_gap(
    session: AsyncSession,
    gap_id: int,
    epoch: str,
    action: str,
    now: datetime.datetime,
    *,
    message_id: int | None = None,
) -> str:
    """A tap on «Сделал» (`done`) or «Не нужно» (`dismissed`): `ok` when
    it moved an open gap there, `stale` otherwise -- an unknown or
    decided gap, one never sent, the wrong vault epoch (a button from
    before /delete, whose identities restarted), or, when `message_id`
    is given, a button on a message that no longer carries the gap (a
    later run reopened it into its own message). A replayed tap is
    stale: the update only matches an open gap. Raises ValueError on
    any other action (`lg:r:` is the caller's to call stale). Flushes,
    never commits."""
    if action not in GAP_DECISIONS:
        raise ValueError(f"unknown lens gap decision: {action!r}")
    if epoch != await _epoch(session):
        return "stale"
    conditions = [LensGap.id == gap_id, LensGap.status == "open", LensGap.tg_message_id.is_not(None)]
    if message_id is not None:
        conditions.append(LensGap.tg_message_id == message_id)
    decided = (
        await session.execute(
            update(LensGap).where(*conditions).values(status=action, decided_at=now).returning(LensGap.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    outcome = "ok" if decided is not None else "stale"
    logger.info(
        "lens gap decided", extra={"gap_id": gap_id, "event": action if decided else "stale"}
    )
    return outcome


def _report_gap(row: LensGap) -> ReportGap:
    return ReportGap(
        id=row.id,
        kind=row.kind,
        note_ids=tuple(row.note_ids or ()),
        titles=tuple(row.titles or ()),
        title=row.title,
        detail=row.detail,
        status=row.status,
        reopened=row.reopened,
    )


async def report_data(session: AsyncSession) -> ReportData | None:
    """The latest run that has gaps, for the Obsidian report (None before
    one exists): its gaps by id, whatever their status; the open gaps of
    earlier runs; its findings as stored; and the current lens titles."""
    run = (
        await session.execute(
            select(LensGardenRun)
            .where(select(LensGap.id).where(LensGap.garden_run_id == LensGardenRun.id).exists())
            .order_by(LensGardenRun.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if run is None:
        return None
    own = (
        await session.execute(
            select(LensGap).where(LensGap.garden_run_id == run.id).order_by(LensGap.id)
        )
    ).scalars()
    older = (
        await session.execute(
            select(LensGap)
            .where(LensGap.garden_run_id < run.id, LensGap.status == "open")
            .order_by(LensGap.id)
        )
    ).scalars()
    titles = dict((await session.execute(select(LensNote.id, LensNote.title))).all())
    return ReportData(
        run_id=run.id,
        iso_week=run.iso_week,
        created_at=run.created_at,
        findings=dict(run.findings or {}),
        gaps=tuple(_report_gap(row) for row in own),
        still_open=tuple(_report_gap(row) for row in older),
        lens_titles=titles,
    )


async def garden_status(session: AsyncSession) -> GardenStatus | None:
    """The latest run and the open gaps, for /lens; None before the first run."""
    last = (
        await session.execute(
            select(LensGardenRun.created_at, LensGardenRun.iso_week)
            .order_by(LensGardenRun.id.desc())
            .limit(1)
        )
    ).first()
    if last is None:
        return None
    open_count = (
        await session.execute(
            select(func.count()).select_from(LensGap).where(LensGap.status == "open")
        )
    ).scalar_one()
    return GardenStatus(last_run_at=last[0], iso_week=last[1], open=int(open_count))


@dataclass(frozen=True)
class PanelGap:
    """A gap as the Mini App's Сад lists it (app/core/garden_panel.py):
    the same line the garden message shows, plus what the screen needs
    to draw its buttons -- whether the gap went out in a message (only a
    sent gap may be decided), whether it was ever sent to research, and
    the id of its research's result message (None until sent)."""

    id: int
    run_id: int
    iso_week: str
    kind: str
    titles: tuple[str, ...]
    title: str | None
    detail: str
    status: str
    reopened: int
    sent: bool
    research_requested: bool
    research_message_id: int | None
    # L6a: the gap's newest draft, if any -- its kind, status, text
    # (while ready or being written) and error code.
    assist_kind: str | None = None
    assist_status: str | None = None
    assist_text: str | None = None
    assist_error: str | None = None


PANEL_MAX_GAPS = 60


async def panel_gaps(session: AsyncSession) -> list[PanelGap]:
    """The gaps worth a screen: every open or researched gap of any run,
    then the latest run's decided ones (done, dismissed) so a week's
    marks stay visible. Never a resolved gap. Open and researched first,
    newest run first, then by id. Reads only."""
    latest = (
        await session.execute(select(func.max(LensGardenRun.id)))
    ).scalar_one_or_none()
    live = LensGap.status.in_(("open", "researched"))
    condition = live if latest is None else or_(
        live, (LensGap.garden_run_id == latest) & LensGap.status.in_(("done", "dismissed"))
    )
    rows = (
        await session.execute(
            select(LensGap, LensGardenRun.iso_week)
            .join(LensGardenRun, LensGardenRun.id == LensGap.garden_run_id)
            .where(condition)
            .order_by(live.desc(), LensGap.garden_run_id.desc(), LensGap.id)
            .limit(PANEL_MAX_GAPS)
        )
    ).all()
    gap_ids = [row.id for row, _week in rows]
    drafts = {
        gap_id: (kind, status, draft_text, error_code)
        for gap_id, kind, status, draft_text, error_code in await session.execute(
            select(
                LensGapDraft.gap_id,
                LensGapDraft.kind,
                LensGapDraft.status,
                LensGapDraft.text,
                LensGapDraft.error_code,
            )
            .where(LensGapDraft.gap_id.in_(gap_ids))
            .distinct(LensGapDraft.gap_id)
            .order_by(LensGapDraft.gap_id, LensGapDraft.id.desc())
        )
    } if gap_ids else {}
    return [
        PanelGap(
            id=row.id,
            run_id=row.garden_run_id,
            iso_week=iso_week,
            kind=row.kind,
            titles=tuple(row.titles or ()),
            title=row.title,
            detail=row.detail,
            status=row.status,
            reopened=row.reopened,
            sent=row.tg_message_id is not None,
            research_requested=row.research_requested_at is not None,
            research_message_id=row.research_message_id,
            assist_kind=drafts[row.id][0] if row.id in drafts else None,
            assist_status=drafts[row.id][1] if row.id in drafts else None,
            assist_text=drafts[row.id][2] if row.id in drafts else None,
            assist_error=drafts[row.id][3] if row.id in drafts else None,
        )
        for row, iso_week in rows
    ]


async def delete_garden(session: AsyncSession) -> int:
    """Every gap and run: the garden dies with the lens. Called wherever
    `lens_note` is emptied -- a flag or consent going off (consent's own
    cascade deletes the notes without `delete_all`, so that path needs
    this call too) -- and /delete truncates both tables itself. The
    returned count is the gaps'. Flushes, never commits."""
    gaps = (await session.execute(delete(LensGap))).rowcount or 0
    await session.execute(delete(LensGardenRun))
    await session.flush()
    return gaps


# --- L4: lens research (plan section 9) ------------------------------------------------


@dataclass(frozen=True)
class ResearchGap:
    """A researched gap as its result message shows it: the gap line
    (kind, the notes' titles as raised, the proposed title, the detail),
    its status now, and the id of the result message whose buttons act
    on it (None until sent)."""

    id: int
    kind: str
    titles: tuple[str, ...]
    title: str | None
    detail: str
    status: str
    research_message_id: int | None


@dataclass(frozen=True)
class ResearchTarget:
    """What «в Inbox» needs to name and link the note (the L4 spec
    section 5): the gap's id and kind, the proposed title (a missing
    note's, else None), and the current titles of the lens notes it
    names, in the gap's order -- a note that has left the lens is
    skipped, so the note never links (or names) one that is no longer
    the user's lens. `domains` holds each of those notes' (`domain`,
    `domain2`) from `vault_file`, in the same order
    (anchor-vault-org-plan.md section 7): nothing else about any note."""

    gap_id: int
    kind: str
    title: str | None
    titles: tuple[str, ...]
    domains: tuple[tuple[str | None, str | None], ...] = ()


async def request_research(
    session: AsyncSession,
    gap_id: int,
    epoch: str,
    now: datetime.datetime,
    *,
    message_id: int | None = None,
) -> str:
    """A tap on «исследовать»: `ok` when it moved an open gap to
    `researched`, `stale` otherwise. The same conditions as
    `decide_gap` (the vault epoch, an open gap with live buttons, on
    this message when `message_id` is given), plus a researchable kind
    (`RESEARCHABLE_KINDS`) and no earlier request: each gap is researched
    at most once, and `research_requested_at` is never cleared. The
    caller queues the job in the same transaction and rolls both back on
    a refusal. Flushes, never commits."""
    if epoch != await _epoch(session):
        return "stale"
    conditions = [
        LensGap.id == gap_id,
        LensGap.status == "open",
        LensGap.tg_message_id.is_not(None),
        LensGap.kind.in_(RESEARCHABLE_KINDS),
        LensGap.research_requested_at.is_(None),
    ]
    if message_id is not None:
        conditions.append(LensGap.tg_message_id == message_id)
    requested = (
        await session.execute(
            update(LensGap)
            .where(*conditions)
            .values(status="researched", research_requested_at=now)
            .returning(LensGap.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    outcome = "ok" if requested is not None else "stale"
    logger.info(
        "lens research requested",
        # No gap id (the L4 spec section 6): a research log line that
        # named its gap would tell `researched` apart from `resolved` in
        # Railway's logs, which `lens.gaps()` shows alike as `closed`.
        extra={"event": "researched" if requested else "stale"},
    )
    return outcome


async def gap_seed(session: AsyncSession, gap_id: int) -> GapSeed | None:
    """The one input lens research's query call may see (plan sections 9,
    10 and 13; the L4 spec section 2): the gap's kind, detail and
    proposed title, and each lens note it names -- title and catalog
    summary (the frontmatter summary, else the start of the text,
    exactly as `catalog` gives it), in the gap's order.

    None -- the job fails as `gap_gone` -- when the gap is gone, no
    longer `researched` (a recheck resolved it), or names a note that
    has left the lens: its detail may name that note, which may now be
    a knowledge or personal note (L3's rule for `lens.gaps`).

    Nothing else is read. The two SELECTs name their columns one by
    one, and tests pin them: no dialog, memory, journal, personal or
    knowledge note has a way in."""
    row = (
        await session.execute(
            select(LensGap.kind, LensGap.detail, LensGap.title, LensGap.note_ids, LensGap.status)
            .where(LensGap.id == gap_id)
        )
    ).first()
    if row is None:
        return None
    kind, detail, title, note_ids, status = row
    if status != "researched":
        return None
    ids = [int(i) for i in (note_ids or ())]
    found = {
        note_id: (note_title, summary, head)
        for note_id, note_title, summary, head in await session.execute(
            select(
                LensNote.id,
                LensNote.title,
                LensNote.summary,
                func.left(LensNote.body, SUMMARY_FALLBACK_CHARS * 4),
            ).where(LensNote.id.in_(ids))
        )
    } if ids else {}
    if any(note_id not in found for note_id in ids):
        return None
    notes = []
    for note_id in dict.fromkeys(ids):
        note_title, summary, head = found[note_id]
        described = _collapse(summary or "") or _collapse(head)[:SUMMARY_FALLBACK_CHARS]
        notes.append(NoteSummary(title=note_title, summary=described))
    return GapSeed(kind=kind, detail=detail, title=title, notes=tuple(notes))


async def research_gaps(session: AsyncSession, gap_ids: Iterable[int]) -> dict[int, ResearchGap]:
    """The gaps with these ids, whatever their status, for the result
    message and its re-render after a tap (a gap that is gone is simply
    absent)."""
    ids = sorted({int(i) for i in gap_ids})
    if not ids:
        return {}
    rows = (await session.execute(select(LensGap).where(LensGap.id.in_(ids)))).scalars()
    return {
        row.id: ResearchGap(
            id=row.id,
            kind=row.kind,
            titles=tuple(row.titles or ()),
            title=row.title,
            detail=row.detail,
            status=row.status,
            research_message_id=row.research_message_id,
        )
        for row in rows
    }


async def mark_research_sent(session: AsyncSession, gap_id: int, message_id: int) -> bool:
    """Record the result message a researched gap went out in: its
    «в Inbox» and «не нужно» buttons act only while the gap is
    `researched` and the tap comes from this message
    (`research_target`). False when the gap is gone or no longer
    researched. Flushes, never commits."""
    marked = (
        await session.execute(
            update(LensGap)
            .where(LensGap.id == gap_id, LensGap.status == "researched")
            .values(research_message_id=message_id)
            .returning(LensGap.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    return marked is not None


async def research_target(
    session: AsyncSession, gap_id: int, epoch: str, *, message_id: int
) -> ResearchTarget | None:
    """A tap on a result message's «в Inbox» (or «не нужно»): the gap it
    acts on, or None when the tap is stale -- the wrong vault epoch (a
    button from before /delete), a gap that is gone or no longer
    `researched` (adopted, declined, or resolved by a recheck), or a
    message that is not the gap's result message. Reads only."""
    if epoch != await _epoch(session):
        return None
    row = (
        await session.execute(
            select(LensGap.kind, LensGap.title, LensGap.note_ids).where(
                LensGap.id == gap_id,
                LensGap.status == "researched",
                LensGap.research_message_id == message_id,
            )
        )
    ).first()
    if row is None:
        return None
    kind, title, note_ids = row
    ids = [int(i) for i in (note_ids or ())]
    current = {
        note_id: (note_title, (domain, domain2))
        for note_id, note_title, domain, domain2 in await session.execute(
            select(LensNote.id, LensNote.title, VaultFile.domain, VaultFile.domain2)
            .join(VaultFile, VaultFile.id == LensNote.vault_file_id)
            .where(LensNote.id.in_(ids))
        )
    } if ids else {}
    shown = [current[i] for i in dict.fromkeys(ids) if i in current]
    return ResearchTarget(
        gap_id=gap_id,
        kind=kind,
        title=title,
        titles=tuple(t for t, _ in shown),
        domains=tuple(d for _, d in shown),
    )


async def mark_research_adopted(
    session: AsyncSession, gap_id: int, now: datetime.datetime
) -> bool:
    """The research's note is in the inbox: `researched` -> `done`, as if
    the user had tapped «сделал». The next garden run rechecks it and
    resolves it (the note exists, the link is there) or reopens it with
    «снова». Adopting a note closes its gap: that is the user's own act.
    False when the gap is gone or no longer researched. Flushes, never
    commits."""
    adopted = (
        await session.execute(
            update(LensGap)
            .where(LensGap.id == gap_id, LensGap.status == "researched")
            .values(status="done", decided_at=now)
            .returning(LensGap.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    logger.info(
        "lens research adopted", extra={"event": "done" if adopted else "stale"}
    )
    return adopted is not None


async def reopen_researched(session: AsyncSession, gap_id: int) -> bool:
    """A research that found nothing (it failed, found no card, or every
    card was hidden), or results the user declined («не нужно»): the gap
    goes back to `open`, keeping `research_requested_at` -- it is never
    researched again -- and its garden message and buttons. False when
    the gap is gone or no longer researched. Flushes, never commits."""
    reopened = (
        await session.execute(
            update(LensGap)
            .where(LensGap.id == gap_id, LensGap.status == "researched")
            .values(status="open")
            .returning(LensGap.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    logger.info(
        "lens research closed", extra={"event": "open" if reopened else "stale"}
    )
    return reopened is not None


# --- L6a: the garden's «применить» (docs/decisions.md, L6a) ---------------------------

# A gap kind -> the kind of draft the garden can make for it: a `link`
# gap's link sentence for its two notes («применить»),
# a `missing_note` gap's drafted knowledge note for the inbox
# («набросать»).
DRAFT_KINDS = {"link": "link", "missing_note": "note"}
DRAFT_STATUSES = (
    "queued", "ready", "writing", "written", "declined", "failed", "expired", "stale",
)
# The statuses `ux_lens_gap_draft_live` allows once per gap.
DRAFT_LIVE = ("queued", "ready", "writing")
# Draft outcomes reached before any model call: they spend nothing of
# the day's quota (`drafts_made_today`).
DRAFT_UNPAID_CODES = ("off", "cap", "sub_busy", "already_done", "gone")
# A draft waiting for its confirm tap this long expires; a queued one
# whose job never finished fails as `interrupted` after QUEUED_TTL.
DRAFT_TTL_DAYS = 7
DRAFT_QUEUED_TTL = datetime.timedelta(hours=2)
# A done gap whose recheck FAILs this soon after it was marked waits
# rather than reopening: the edit may not have reached Echo yet
# (Obsidian Sync, or the next vault pass after «Да, записать»).
RECHECK_GRACE = datetime.timedelta(minutes=10)
# What a note's name may not hold to be written as a wikilink (vaultd's
# lens_links.py refuses it as `title_unlinkable`).
_UNLINKABLE = re.compile(r"[\[\]|#^]")


@dataclass(frozen=True)
class AssistSource:
    """One lens note as the garden's assist model reads it: its title,
    kind and body (`lens_note.body`: no frontmatter, asides, code or
    secrets)."""

    title: str
    kind: str
    body: str


@dataclass(frozen=True)
class AssistSources:
    """Everything `lens_assist.run_job` may give the model for one draft:
    the draft's kind and the lens notes it was made from, in the gap's
    order. Nothing else is read."""

    draft_id: int
    gap_id: int
    kind: str
    notes: tuple[AssistSource, ...]
    # A note draft's missing title (the gap's proposed title).
    title: str | None = None


@dataclass(frozen=True)
class DraftCard:
    """A finished draft not yet offered, for its Telegram card: the gap
    line (kind, titles as raised, proposed title), the lens notes'
    titles now, the draft's status, text (ready) or error code (failed),
    and whether its gap is still open."""

    draft_id: int
    gap_id: int
    kind: str
    status: str
    text: str | None
    error_code: str | None
    gap_kind: str
    gap_titles: tuple[str, ...]
    gap_title: str | None
    note_titles: tuple[str, ...]
    gap_open: bool


@dataclass(frozen=True)
class DraftTarget:
    """What the confirm tap writes: the draft, its gap, and per lens
    note its path, title and the hash Echo read (`note_shas`). Paths
    stay in this process: never logged, never shown."""

    draft_id: int
    gap_id: int
    kind: str
    status: str
    text: str
    paths: tuple[str, ...]
    titles: tuple[str, ...]
    shas: tuple[str, ...]
    # The gap's kind and proposed title: a drafted note («набросать») is
    # named after the missing note.
    gap_kind: str = "link"
    gap_title: str | None = None
    # Each lens note's (`domain`, `domain2`) from `vault_file`, in the
    # order of `titles` (anchor-vault-org-plan.md section 7).
    domains: tuple[tuple[str | None, str | None], ...] = ()


@dataclass(frozen=True)
class DraftNotes:
    """How `create_draft` found a gap's notes, as counts for the log
    (never which notes): the ids the gap stored, how many of them are
    still lens notes, how many found notes the vault pass has not hashed
    yet, how many were found by title under a new id, and how many
    titles more than one note could be (`lens_graph.match_gap_notes`)."""

    stored: int = 0
    found: int = 0
    without_sha: int = 0
    remapped: int = 0
    unsure: int = 0

    def log_extra(self) -> dict[str, int]:
        return {
            "ids_stored": self.stored,
            "ids_found": self.found,
            "ids_without_sha": self.without_sha,
            "remapped": self.remapped,
            "ids_unsure": self.unsure,
        }


async def _lens_index(
    session: AsyncSession,
) -> dict[int, tuple[str, tuple[str, ...], datetime.datetime]]:
    """Every lens note now: id -> (title, aliases, created_at), for
    `lens_graph.match_gap_notes`."""
    return {
        note_id: (title, tuple(aliases or ()), created_at)
        for note_id, title, aliases, created_at in await session.execute(
            select(LensNote.id, LensNote.title, LensNote.aliases, LensNote.created_at)
        )
    }


async def remap_gap_notes(session: AsyncSession, gap_id: int, remap: Remap) -> bool:
    """Store a live gap's `note_ids` as `lens_graph.recheck_gap` found
    them now (a note found by title under a new id), only while the gap
    still holds the ids that were read (`remap.before`). False when the
    gap is gone or resolved, or its ids moved on meanwhile. Flushes,
    never commits."""
    updated = (
        await session.execute(
            update(LensGap)
            .where(
                LensGap.id == gap_id,
                LensGap.status != "resolved",
                LensGap.note_ids == [int(i) for i in remap.before],
            )
            .values(note_ids=[int(i) for i in remap.after])
            .returning(LensGap.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    return updated is not None


async def check_target(
    session: AsyncSession, gap_id: int, epoch: str, *, message_id: int | None = None
) -> KnownGap | None:
    """The gap a «проверить» tap rechecks, or None when the tap is stale:
    the wrong epoch, a gap that is gone, resolved or dismissed, or never
    sent, or -- when `message_id` is given -- one this message no longer
    carries. Reads only."""
    if epoch != await _epoch(session):
        return None
    row = (await session.execute(select(LensGap).where(LensGap.id == gap_id))).scalar_one_or_none()
    if row is None or row.status not in RECHECKED_STATUSES or row.tg_message_id is None:
        return None
    if message_id is not None and row.tg_message_id != message_id:
        return None
    return _known(row)


async def apply_recheck(
    session: AsyncSession, gap_id: int, verdict: str, now: datetime.datetime
) -> str:
    """Act on one gap's recheck verdict (`pass`, `gone` or `fail`,
    app/core/lens_graph.py's): `resolved` / `gone` -- an open, done or
    researched gap is resolved, and its queued or ready draft goes
    stale; `still_open` -- an open gap that FAILs; `pending` -- a done
    gap that FAILs within RECHECK_GRACE of its decision; `reopened` -- a
    done gap that FAILs later: open again, `reopened` + 1, in place (it
    keeps its message, so its row comes back there); `researching` -- a
    researched gap that FAILs; `stale` -- a gap that is gone or not
    rechecked. Flushes, never commits."""
    row = (
        await session.execute(select(LensGap).where(LensGap.id == gap_id).with_for_update())
    ).scalar_one_or_none()
    if row is None or row.status not in RECHECKED_STATUSES:
        return "stale"
    if verdict in ("pass", "gone"):
        row.status = "resolved"
        row.resolved_at = now
        # A queued draft's job has not stored a result, so (but for a
        # call in flight right now) no model call was paid for it: it
        # ends `already_done`, one of DRAFT_UNPAID_CODES, and does not
        # count against the day's drafts. A ready one was paid for.
        await session.execute(
            update(LensGapDraft)
            .where(LensGapDraft.gap_id == gap_id, LensGapDraft.status == "queued")
            .values(status="stale", text=None, error_code="already_done", decided_at=now)
        )
        await session.execute(
            update(LensGapDraft)
            .where(LensGapDraft.gap_id == gap_id, LensGapDraft.status == "ready")
            .values(status="stale", text=None, decided_at=now)
        )
        await session.flush()
        return "resolved" if verdict == "pass" else "gone"
    if row.status == "open":
        return "still_open"
    if row.status == "researched":
        return "researching"
    if row.decided_at is not None and row.decided_at > now - RECHECK_GRACE:
        return "pending"
    row.status = "open"
    row.reopened += 1
    row.decided_at = None
    await session.flush()
    return "reopened"


async def assist_states(session: AsyncSession) -> dict[int, tuple[str, str]]:
    """Gap id -> (kind, status) of its newest draft, for the garden
    message's marks and keyboard. Reads only."""
    rows = await session.execute(
        select(LensGapDraft.gap_id, LensGapDraft.kind, LensGapDraft.status)
        .distinct(LensGapDraft.gap_id)
        .order_by(LensGapDraft.gap_id, LensGapDraft.id.desc())
    )
    return {gap_id: (kind, status) for gap_id, kind, status in rows}


async def create_draft(
    session: AsyncSession,
    gap_id: int,
    kind: str,
    epoch: str,
    now: datetime.datetime,
    *,
    message_id: int | None = None,
) -> tuple[int | None, str, DraftNotes]:
    """A tap on «применить» (`link`) or «набросать» (`note`): a queued
    draft for an open gap, or why not. `(draft id, "ok", counts)`, or
    `(None, code, counts)`: `stale` (the wrong epoch, a gap that is not
    open or was never sent, a button on a message that no longer carries
    it, a kind this gap has no draft for), `busy` (a draft is already
    queued, ready or being written), `gone` (a link's note is not in the
    lens, or the vault pass has not seen it yet; for a note, none of the
    notes that raised it is), `ambiguous` (not gone, but a note's stored
    title is now more than one note's that may be it, so it is not
    guessed), `unlinkable` (a link note's name cannot be written as a
    link). `counts` (`DraftNotes`) say how the notes were found, for the
    log.

    The gap's notes are found by id, else by the title the gap stored
    (`lens_graph.match_gap_notes`: one note, by title or alias, made
    after the gap was raised), since a `lens_note` id changes whenever
    its file does -- a note moved or renamed, or out of the lens and
    back, after the garden raised the gap. Found that way, the gap's
    `note_ids` are updated in place. A note draft is made from the
    raising notes found. Captures the notes'
    `vault_file.disk_sha256`: the version Echo read. The gap row is
    locked, so two taps cannot both pass the `busy` check. Flushes,
    never commits."""
    if epoch != await _epoch(session):
        return None, "stale", DraftNotes()
    row = (
        await session.execute(select(LensGap).where(LensGap.id == gap_id).with_for_update())
    ).scalar_one_or_none()
    if row is None or row.status != "open" or row.tg_message_id is None:
        return None, "stale", DraftNotes()
    if message_id is not None and row.tg_message_id != message_id:
        return None, "stale", DraftNotes()
    if DRAFT_KINDS.get(row.kind) != kind:
        return None, "stale", DraftNotes()
    live = (
        await session.execute(
            select(LensGapDraft.id).where(
                LensGapDraft.gap_id == gap_id, LensGapDraft.status.in_(DRAFT_LIVE)
            )
        )
    ).first()
    if live is not None:
        return None, "busy", DraftNotes()
    stored_ids = [int(i) for i in (row.note_ids or ())]
    match = lens_graph.match_gap_notes(
        stored_ids, tuple(row.titles or ()), await _lens_index(session), raised_at=row.created_at
    )
    if match.remapped:
        row.note_ids = match.note_ids(stored_ids)
    ids = list(match.current)
    found = {
        note_id: (title, sha)
        for note_id, title, sha in await session.execute(
            select(LensNote.id, LensNote.title, VaultFile.disk_sha256)
            .join(VaultFile, VaultFile.id == LensNote.vault_file_id)
            .where(LensNote.id.in_(ids))
        )
    } if ids else {}
    counts = DraftNotes(
        stored=match.stored,
        found=match.found,
        without_sha=sum(1 for i in ids if i in found and found[i][1] is None),
        remapped=match.remapped,
        unsure=len(match.unsure),
    )
    if kind == "link":
        if (
            len(match.ids) == 2
            and match.unsure
            and all(i is not None or p in match.unsure for p, i in enumerate(match.ids))
        ):
            return None, "ambiguous", counts
        if (
            len(match.ids) != 2
            or len(ids) != 2
            or any(i not in found or found[i][1] is None for i in ids)
        ):
            return None, "gone", counts
        if any(_UNLINKABLE.search(found[i][0]) for i in ids):
            return None, "unlinkable", counts
    else:
        ids = [i for i in ids if i in found and found[i][1] is not None]
        if not ids:
            return None, ("ambiguous" if match.unsure else "gone"), counts
    draft = LensGapDraft(
        gap_id=gap_id,
        kind=kind,
        status="queued",
        note_ids=ids,
        note_shas=[found[i][1] for i in ids],
        created_at=now,
    )
    session.add(draft)
    await session.flush()
    return draft.id, "ok", counts


async def drafts_made_today(
    session: AsyncSession, kind: str, day: datetime.date, timezone: str
) -> int:
    """How many drafts of `kind` were asked for on the user's local `day`,
    leaving out those that ended before any model call
    (DRAFT_UNPAID_CODES)."""
    local_day = func.date(func.timezone(timezone, LensGapDraft.created_at))
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(LensGapDraft)
                .where(
                    LensGapDraft.kind == kind,
                    local_day == day,
                    or_(
                        LensGapDraft.error_code.is_(None),
                        LensGapDraft.error_code.not_in(DRAFT_UNPAID_CODES),
                    ),
                )
            )
        ).scalar_one()
    )


async def assist_sources(session: AsyncSession, draft_id: int) -> AssistSources | None:
    """The only input the garden's assist model may see for this draft:
    each lens note it was made from -- title, kind and body -- in the
    gap's order. None when the draft is gone or no longer queued, or a
    note has left the lens. The SELECTs name their columns one by one:
    no dialog, memory, journal, personal or knowledge note has a way
    in."""
    row = (
        await session.execute(
            select(
                LensGapDraft.gap_id,
                LensGapDraft.kind,
                LensGapDraft.status,
                LensGapDraft.note_ids,
                LensGap.title,
            )
            .join(LensGap, LensGap.id == LensGapDraft.gap_id)
            .where(LensGapDraft.id == draft_id)
        )
    ).first()
    if row is None or row[2] != "queued":
        return None
    gap_id, kind, _status, note_ids, gap_title = row
    ids = [int(i) for i in (note_ids or ())]
    found = {
        note_id: AssistSource(title=title, kind=note_kind, body=body)
        for note_id, title, note_kind, body in await session.execute(
            select(LensNote.id, LensNote.title, LensNote.kind, LensNote.body).where(
                LensNote.id.in_(ids)
            )
        )
    } if ids else {}
    if not ids or any(i not in found for i in ids):
        return None
    return AssistSources(
        draft_id=draft_id,
        gap_id=gap_id,
        kind=kind,
        notes=tuple(found[i] for i in ids),
        title=gap_title if kind == "note" else None,
    )


async def store_draft(
    session: AsyncSession,
    draft_id: int,
    now: datetime.datetime,
    *,
    text: str | None = None,
    code: str | None = None,
    stale: bool = False,
) -> bool:
    """The job's result for a queued draft: `text` makes it `ready`;
    otherwise it ends `failed` (or `stale`, with `stale=True`) with
    `code`. False when the draft is gone or no longer queued. Flushes,
    never commits."""
    if text is not None:
        values = {"status": "ready", "text": text}
    else:
        values = {"status": "stale" if stale else "failed", "error_code": code, "decided_at": now}
    stored = (
        await session.execute(
            update(LensGapDraft)
            .where(LensGapDraft.id == draft_id, LensGapDraft.status == "queued")
            .values(**values)
            .returning(LensGapDraft.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    return stored is not None


async def unsent_drafts(session: AsyncSession) -> list[DraftCard]:
    """Every ready or failed draft whose card has not gone out, oldest
    first, with what the card shows. Reads only."""
    rows = (
        await session.execute(
            select(LensGapDraft, LensGap)
            .join(LensGap, LensGap.id == LensGapDraft.gap_id)
            .where(LensGapDraft.status.in_(("ready", "failed")), LensGapDraft.offered_at.is_(None))
            .order_by(LensGapDraft.id)
        )
    ).all()
    ids = {int(i) for draft, _gap in rows for i in (draft.note_ids or ())}
    titles = dict(
        (await session.execute(select(LensNote.id, LensNote.title).where(LensNote.id.in_(ids)))).all()
    ) if ids else {}
    return [
        DraftCard(
            draft_id=draft.id,
            gap_id=gap.id,
            kind=draft.kind,
            status=draft.status,
            text=draft.text,
            error_code=draft.error_code,
            gap_kind=gap.kind,
            gap_titles=tuple(gap.titles or ()),
            gap_title=gap.title,
            note_titles=tuple(titles[i] for i in (draft.note_ids or ()) if i in titles),
            gap_open=gap.status == "open",
        )
        for draft, gap in rows
    ]


async def mark_draft_sent(
    session: AsyncSession, draft_id: int, message_id: int | None, now: datetime.datetime
) -> None:
    """Record the card a draft went out in (None: nothing was sent).
    Its «Да, записать» acts only from this message in Telegram
    (`draft_target`). Flushes, never commits."""
    await session.execute(
        update(LensGapDraft)
        .where(LensGapDraft.id == draft_id)
        .values(offered_at=now, message_id=message_id)
    )
    await session.flush()


async def draft_target(
    session: AsyncSession, gap_id: int, epoch: str, *, message_id: int | None = None
) -> DraftTarget | None:
    """The draft a confirm (or decline) tap acts on, or None when the tap
    is stale: the wrong epoch, no ready or writing draft for an open
    gap, a card that is not this draft's (when `message_id` is given).

    A ready draft is also checked for freshness: every lens note it was
    made from must still be in the lens, unchanged since the draft was
    asked for (`lens_note.updated_at`) and still at the version Echo
    read (`vault_file.disk_sha256`). Otherwise it goes `stale` here --
    the line was written for text that is no longer there -- and the
    tap is stale. A `writing` draft (claimed, its answer lost) is not:
    vaultd's replay and compare-and-swap decide. Flushes, never
    commits."""
    if epoch != await _epoch(session):
        return None
    found = (
        await session.execute(
            select(LensGapDraft, LensGap.status, LensGap.kind, LensGap.title)
            .join(LensGap, LensGap.id == LensGapDraft.gap_id)
            .where(LensGapDraft.gap_id == gap_id, LensGapDraft.status.in_(("ready", "writing")))
        )
    ).first()
    if found is None:
        return None
    draft, gap_status, gap_kind, gap_title = found
    if gap_status != "open" or (message_id is not None and draft.message_id != message_id):
        return None
    ids = [int(i) for i in (draft.note_ids or ())]
    notes = {
        note_id: (title, updated_at, path, sha, (domain, domain2))
        for note_id, title, updated_at, path, sha, domain, domain2 in await session.execute(
            select(
                LensNote.id,
                LensNote.title,
                LensNote.updated_at,
                VaultFile.path,
                VaultFile.disk_sha256,
                VaultFile.domain,
                VaultFile.domain2,
            )
            .join(VaultFile, VaultFile.id == LensNote.vault_file_id)
            .where(LensNote.id.in_(ids))
        )
    } if ids else {}
    shas = tuple(draft.note_shas or ())
    fresh = bool(ids) and all(
        i in notes and notes[i][1] <= draft.created_at and notes[i][3] == sha
        for i, sha in zip(ids, shas)
    )
    if draft.status == "ready" and not fresh:
        draft.status = "stale"
        draft.text = None
        draft.error_code = "changed"
        draft.decided_at = func.now()
        await session.flush()
        logger.info("lens draft stale", extra={"lens_gap_draft_id": draft.id, "event": "changed"})
        return None
    if any(i not in notes for i in ids):
        return None
    return DraftTarget(
        draft_id=draft.id,
        gap_id=gap_id,
        kind=draft.kind,
        status=draft.status,
        text=draft.text or "",
        paths=tuple(notes[i][2] for i in ids),
        titles=tuple(notes[i][0] for i in ids),
        shas=shas,
        gap_kind=gap_kind,
        gap_title=gap_title,
        domains=tuple(notes[i][4] for i in ids),
    )


async def claim_draft(session: AsyncSession, draft_id: int) -> bool:
    """The one-shot claim of a confirm tap, in Telegram or the Mini App:
    ready -> writing. False when another tap claimed it first. Flushes,
    never commits."""
    claimed = (
        await session.execute(
            update(LensGapDraft)
            .where(LensGapDraft.id == draft_id, LensGapDraft.status == "ready")
            .values(status="writing")
            .returning(LensGapDraft.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    return claimed is not None


async def finish_draft(
    session: AsyncSession, draft_id: int, status: str, now: datetime.datetime
) -> bool:
    """End a live draft: `written`, `declined`, `stale` or `failed`. Its
    text is cleared. False when it is gone or already ended. Flushes,
    never commits."""
    if status not in ("written", "declined", "stale", "failed"):
        raise ValueError(f"not a final draft status: {status!r}")
    ended = (
        await session.execute(
            update(LensGapDraft)
            .where(LensGapDraft.id == draft_id, LensGapDraft.status.in_(DRAFT_LIVE))
            .values(status=status, text=None, decided_at=now)
            .returning(LensGapDraft.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    return ended is not None


async def draft_status(session: AsyncSession, draft_id: int) -> str | None:
    """A draft's status, or None when it is gone. Reads only."""
    return (
        await session.execute(select(LensGapDraft.status).where(LensGapDraft.id == draft_id))
    ).scalar_one_or_none()


async def mark_gap_written(session: AsyncSession, gap_id: int, now: datetime.datetime) -> bool:
    """The draft is in the vault: open -> done, as if the user had tapped
    «сделал» (the link analogue of `mark_research_adopted`). A recheck
    resolves it once the vault pass sees the new links. False when the
    gap is gone or not open. Flushes, never commits."""
    done = (
        await session.execute(
            update(LensGap)
            .where(LensGap.id == gap_id, LensGap.status == "open")
            .values(status="done", decided_at=now)
            .returning(LensGap.id)
        )
    ).scalar_one_or_none()
    await session.flush()
    return done is not None


async def expire_drafts(
    session: AsyncSession, now: datetime.datetime, ttl_days: int = DRAFT_TTL_DAYS
) -> list[tuple[int, int, int | None]]:
    """A ready draft untapped for `ttl_days` expires (its text cleared);
    a queued one whose job never finished within DRAFT_QUEUED_TTL fails
    as `interrupted`, so the gap is not `busy` for good. Returns the
    expired drafts' (id, gap id, card message id), for their keyboards
    and garden items. Flushes, never commits."""
    expired = list(
        (
            await session.execute(
                update(LensGapDraft)
                .where(
                    LensGapDraft.status == "ready",
                    LensGapDraft.created_at < now - datetime.timedelta(days=ttl_days),
                )
                .values(status="expired", text=None, decided_at=now)
                .returning(LensGapDraft.id, LensGapDraft.gap_id, LensGapDraft.message_id)
            )
        ).all()
    )
    await session.execute(
        update(LensGapDraft)
        .where(LensGapDraft.status == "queued", LensGapDraft.created_at < now - DRAFT_QUEUED_TTL)
        .values(status="failed", error_code="interrupted", decided_at=now)
    )
    await session.flush()
    return [(draft_id, gap_id, message_id) for draft_id, gap_id, message_id in expired]


async def draft_card_message(session: AsyncSession, gap_id: int) -> int | None:
    """The Telegram card of the gap's newest draft, if one went out: the
    Mini App drops its keyboard once it has decided the draft. Reads
    only."""
    return (
        await session.execute(
            select(LensGapDraft.message_id)
            .where(LensGapDraft.gap_id == gap_id)
            .order_by(LensGapDraft.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


# --- reads -----------------------------------------------------------------------


async def reads_between(
    session: AsyncSession, start: datetime.datetime, end: datetime.datetime
) -> int:
    """How many times the `lens` functions were called in [start, end)."""
    return (
        await session.execute(
            select(func.count()).select_from(LensRead).where(LensRead.at >= start, LensRead.at < end)
        )
    ).scalar_one()


# A read whose `lens_read` row was rolled back still used its id (the
# functions take it first, from a sequence, which never rolls back), so
# `lens_read.id` has a gap for it. /delete's RESTART IDENTITY keeps the
# ids dense otherwise; a Postgres crash can also make a sequence skip.
_UNRECORDED_ALL = text(
    "select coalesce(pg_sequence_last_value("
    "pg_get_serial_sequence('public.lens_read', 'id')::regclass), 0)"
    " - (select count(*) from lens_read)"
)
_UNRECORDED_BETWEEN = text(
    "select case when w.k = 0 then 0 else greatest(w.m - p.prev - w.k, 0) end"
    " from (select count(*) as k, max(id) as m from lens_read"
    "       where at >= :start and at < :end) as w,"
    "      (select coalesce(max(id), 0) as prev from lens_read where at < :start) as p"
)


async def unrecorded_reads(session: AsyncSession) -> int | None:
    """Calls of the `lens` functions with no `lens_read` row -- rolled
    back by the caller -- since the table was last emptied. None when
    the bot's database user may not read the sequence."""
    try:
        async with session.begin_nested():
            return max(int((await session.execute(_UNRECORDED_ALL)).scalar_one()), 0)
    except DBAPIError as exc:
        logger.warning("lens unrecorded reads unknown", extra={"error_code": _sqlstate(exc)})
        return None


async def unrecorded_between(
    session: AsyncSession, start: datetime.datetime, end: datetime.datetime
) -> int:
    """Gaps in `lens_read.id` that end at a row recorded in [start, end):
    unrecorded calls made before a recorded one. A gap after the last
    recorded call has no row to date it by; `unrecorded_reads` still
    counts it. Each gap is counted in exactly one window."""
    return int(
        (await session.execute(_UNRECORDED_BETWEEN, {"start": start, "end": end})).scalar_one()
    )


# --- /lens code: the role's LOGIN ---------------------------------------------------


@dataclass(frozen=True)
class CodeAccess:
    """The outcome of `/lens code on|off`.

    `state` is `ok`, `missing` (no `anchor_lens` role in this cluster),
    `denied` (the bot's database user may not alter it: sqlstate 42501)
    or `error` (any other database error -- a lock timeout, a dropped
    connection -- where trying again may work).
    `terminate_failed` is set when `off` closed LOGIN but could not end
    the sessions already open.
    """

    state: str
    terminated: int = 0
    terminate_failed: bool = False


_INSUFFICIENT_PRIVILEGE = "42501"


def _sqlstate(exc: DBAPIError) -> str:
    orig = exc.orig
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return str(code) if code else "db_error"


async def code_access(session: AsyncSession) -> bool | None:
    """Whether `anchor_lens` may log in; None when the role does not exist."""
    return (
        await session.execute(
            text("select rolcanlogin from pg_roles where rolname = :role"), {"role": LENS_ROLE}
        )
    ).scalar_one_or_none()


async def set_code_access(session: AsyncSession, on: bool) -> CodeAccess:
    """`ALTER ROLE anchor_lens LOGIN|NOLOGIN`; `off` also ends the role's
    open sessions (plan section 11). Commits. Needs CREATEROLE (and, on
    Postgres 16+, ADMIN on the role -- the role's creator has it); a
    refusal is reported, never raised: the user does it by hand."""
    if await code_access(session) is None:
        return CodeAccess("missing")
    try:
        await session.execute(text(f"ALTER ROLE {LENS_ROLE} {'LOGIN' if on else 'NOLOGIN'}"))
        await session.commit()
    except DBAPIError as exc:
        await session.rollback()
        code = _sqlstate(exc)
        logger.warning("lens code access not changed", extra={"error_code": code})
        return CodeAccess("denied" if code == _INSUFFICIENT_PRIVILEGE else "error")
    if on:
        return CodeAccess("ok")
    try:
        terminated = (
            await session.execute(
                text(
                    "select count(*) filter (where pg_terminate_backend(pid)) "
                    "from pg_stat_activity where usename = :role"
                ),
                {"role": LENS_ROLE},
            )
        ).scalar_one()
        await session.commit()
    except DBAPIError as exc:
        await session.rollback()
        logger.warning("lens sessions not terminated", extra={"error_code": _sqlstate(exc)})
        return CodeAccess("ok", terminate_failed=True)
    return CodeAccess("ok", terminated=terminated)
