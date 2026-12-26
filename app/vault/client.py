"""The bot's HTTP client for vaultd (phase-8 plan section 5.4).

One method per route, each returning plain data or raising VaultError
with a code from app/vault/errors.py. 8a calls only `status()`; the
rest exist because the API they mirror ships in 8a, and 8b-8d use them.

**8e: the bot trusts the class vaultd reports, and nothing looser.** A
note entry must carry `class` `personal`, `knowledge` or (L1,
anchor-lens-plan.md section 3) `lens`; a missing or foreign class is a
protocol error, exactly like a bad scope, and an Anchor-scope entry
must carry none. A lens entry must also say its `lens_kind` (`person`
or `concept`), and no other entry may carry one. V4: a note entry may
carry `searchable` (a boolean; vaultd sends only `false`), and an entry
without it -- every entry from a vaultd that predates the key -- is
searchable.

**L1: the graph** (`GET /v1/knowledge/graph`, plan section 4) is parsed
as strictly. An edge has exactly one target, and an `outside` edge --
a link to a note that exists but is not the bot's to see -- must carry
nothing but its source: an answer that names it is refused whole,
never stored. Each edge's `type` and each node's `domain`/`domain2`
are closed vocabularies (anchor-vault-org-plan.md section 3): a word
outside them refuses the graph whole too. The manifest's `summary` holds
counts and the settings file's state, never a path: the bot cannot know
the names of notes it may not see. **8f's `knowledge_roots` is the one
exception** -- the user's own `knowledge_folders` values from
`Anchor/settings.md`, not a note's path.

**L4: Echo's inbox writer** (`PUT /v1/echo/inbox`, anchor-lens-plan.md
section 14.5). `put_echo_note` sends a bare basename and the note;
vaultd builds the path inside its `echo_inbox`, may add a ` 2`..` 9`
suffix, and answers the name it chose. A replayed changeset (the same
id after a lost answer) comes back `replayed`. `undo_changeset` names
the writer, `claude` or `echo`, and vaultd refuses the other's
changesets; `list_changes` reports each changeset's writer.

**Task boards** (`GET`/`POST /v1/boards`, vaultd/vaultd/boards.py):
`get_boards` returns the boards the user named, each card with its
index, block id, lane, first line, checked state and date, parsed as
strictly as the rest (a missing key, an extra one, a card out of order
is BAD_RESPONSE). `get_boards(subs=True)` asks `?subs=1&titles=1` and
each card then also carries its subtasks and the cards its `after:` line
names, by link and by plain title (`after_titles`, optional: a vaultd
that predates titles answers without it);
an older vaultd answers without those keys, and the card says so
(`subs_known=False`) instead of reading as a card with no subtasks.
`post_board` sends card, subtask and `after:` operations; its 409 (the
board changed since it was read) is an outcome, `BoardPost(conflict=True)`,
not an error.

**CW1: the code window** (`POST /v1/code/tree`, `POST /v1/code/file`,
anchor-code-window-plan.md section 3). Inside a window the user opened
from Telegram, the bot relays any note vaultd may serve -- unclassified
ones included (`class: none`) -- to Claude Code. This supersedes "the
bot cannot know the names of notes it may not see" for that one relay:
it sees them in memory for one request, and stores and logs neither.
`never` and `Anchor/` stay vaultd's to refuse. Only
app/web/code_access.py calls these two methods. `status()` reads
vaultd's switch as `code_access`, false when an older vaultd omits it.

**What the client refuses to do.** No redirects (a 3xx is a bad
response, not a hop). No proxy or `.netrc` from the environment
(`trust_env=False`), so the bearer token only ever goes to VAULT_URL,
which check_runtime_settings has already pinned to the private network.
No cookies. A response larger than MAX_RESPONSE_BYTES is refused
rather than buffered. The timeout is a constant: a hung vault service
must cost a /vault command seconds, not a worker slot.

**Nothing here is logged** -- not the URL, not a path, not a body. The
callers log codes.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

import aiohttp

from app.config import Settings
from app.vault import errors
from app.vault.errors import VaultError

TIMEOUT_S = 5.0
# The manifest of a vault with a few thousand notes is well under 1 MB;
# a file body is capped at 64 KB by vaultd. Eight megabytes is slack,
# not a target.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

SessionOpener = Callable[[], aiohttp.ClientSession]


def open_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
        cookie_jar=aiohttp.DummyCookieJar(),
        headers={"User-Agent": "AnchorBot/1.0 (vault client)"},
        trust_env=False,
    )


@dataclass(frozen=True)
class ServiceStatus:
    sync_running: bool
    restarts: int
    last_exit_code: int | None
    running_since: datetime.datetime | None
    # CW1: vaultd's VAULT_CODE_ACCESS switch. A vaultd from before CW1
    # sends no key: off.
    code_access: bool = False
    # L6a: vaultd's VAULT_LENS_LINKS switch (`POST /v1/echo/links`). An
    # older vaultd sends no key: off.
    lens_links: bool = False


NOTE_CLASSES = ("personal", "knowledge", "lens")
# The classes the knowledge routes and the graph may report: lens is a
# kind of knowledge for every existing consumer (lens plan section 3).
KNOWLEDGE_CLASSES = ("knowledge", "lens")
LENS_KINDS = ("person", "concept")
# vaultd truncates a note's frontmatter `summary` to this many
# characters; the bot cuts again rather than trusting it did.
GRAPH_SUMMARY_MAX_CHARS = 300
# anchor-vault-org-plan.md section 3: the vault's six domains, and the
# edge types (a body link, or one of the four typed properties). Closed
# vocabularies, checked here and again by the database's CHECKs; the
# bot keeps its own copy of vaultd's (independence rule). An older
# vaultd sends neither: no domain, every edge a `link`.
DOMAINS = ("philosophy", "mind", "technics", "politics", "art", "religion")
EDGE_TYPES = ("link", "author", "extends", "opposes", "answers")
# 8f: "valid"/"missing"/"invalid"/"wrong_case" -- vaultd's own
# vocabulary (vaultd/vaultd/manifest.py's `_STATE_LABELS`), not the
# folder-rules module's internal "ok"/"absent"/"invalid". An old vaultd
# still sending "ok"/"absent" fails this same `_require` -- the manifest
# becomes a protocol error and the notes line drops until it redeploys,
# exactly the "old vaultd behind a new bot" pattern (docs/decisions.md),
# just with the two swapped.
SETTINGS_STATES = ("valid", "missing", "invalid", "wrong_case")


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    sha256: str
    size: int
    scope: str
    # `personal`, `knowledge` or `lens` for a note; None for Anchor's own files.
    note_class: str | None = None
    # L1: `person` or `concept` for a lens note; None for every other entry.
    lens_kind: str | None = None
    # V4 (anchor-vault-org-plan.md section 8): False for a note under a
    # `search_exclude` folder. vaultd leaves the key out otherwise, and
    # an old vaultd never sends it: absent means searchable.
    searchable: bool = True


@dataclass(frozen=True)
class NotesSummary:
    """What vaultd says about notes it does not list. Counts only.

    `knowledge_roots` (8f) is the one exception to "no path": it carries
    the user's own `knowledge_folders` values from `Anchor/settings.md`,
    never a note's path (vaultd/vaultd/manifest.py's own docstring)."""

    conflict: int
    legacy_read: int
    unknown_value: int
    settings: str
    knowledge_roots: tuple[str, ...] = ()


@dataclass(frozen=True)
class Manifest:
    entries: list[ManifestEntry]
    summary: NotesSummary


@dataclass(frozen=True)
class FileContent:
    path: str
    sha256: str
    content: str
    note_class: str | None = None


@dataclass(frozen=True)
class KnowledgeContent:
    path: str
    sha256: str
    content: str


@dataclass(frozen=True)
class ChangeFile:
    path: str
    sha256: str | None


@dataclass(frozen=True)
class ChangeEntry:
    """One row of vaultd's `GET /v1/changes` index (W2b). No pre-image
    bytes ever reach the bot -- vaultd's own index route never returns
    them (vaultd/vaultd/undo.py's `list_changes`). `writer` (L4) is
    `claude` or `echo`; a vaultd from before L4 sends none: `claude`."""

    id: str
    kind: str
    time: datetime.datetime
    undone: bool
    files: list[ChangeFile]
    writer: str = "claude"
    # An Echo changeset's purpose: None (the inbox), "prune" (graph
    # pruning), "streams" (stream notes) or "boards" (task boards).
    purpose: str | None = None


@dataclass(frozen=True)
class PutResult:
    """`PUT /v1/knowledge`'s body (rev. 3 adds `folders_created`): the
    new hash, and how many folders vaultd created on the way there
    (`app/web/claude_write.py` sums this into `claude_changeset.folders`).
    `unresolved_links` are the links this write added that lead to no
    knowledge or lens note, or None from a vaultd that does not check."""

    sha256: str
    folders_created: int
    unresolved_links: tuple[str, ...] | None = None


@dataclass(frozen=True)
class PropertiesResult:
    """`PATCH /v1/knowledge/note/properties`'s body (vault-org plan
    section 5): the new hash, and the size in bytes of the note's new
    frontmatter block -- what a property patch counts against the
    bot's byte cap, never the whole note. `unresolved_links` as in
    `PutResult`."""

    sha256: str
    frontmatter_bytes: int
    unresolved_links: tuple[str, ...] | None = None


@dataclass(frozen=True)
class RenameResult:
    path: str
    sha256: str
    relinked: int
    # Rev. 3: folders vaultd created for the destination, and the total
    # files this rename counts against the move budget (the moved note
    # plus its rewritten backlinks -- `1 + relinked`, but read from
    # vaultd's own response rather than recomputed here).
    folders_created: int
    files_moved: int
    # Canvas and Base files still naming the old note, which vaultd
    # counts but never rewrites. None from a vaultd that does not count.
    stale_references: int | None = None


@dataclass(frozen=True)
class UndoResult:
    restored: int
    refused: int


# L4: vaultd's two writers (vaultd/vaultd/undo.py's `WRITERS`).
WRITERS = ("claude", "echo")


@dataclass(frozen=True)
class PrunePlan:
    """`GET /v1/graph/prune`'s body: a dry run of footer link pruning.
    `report` is Markdown with note titles: it goes to the user only (a
    Telegram document), never to a log line."""

    plan_hash: str
    config_error: str | None
    notes: int
    edges_before: int
    edges_after: int
    removals: int
    files: int
    unresolved: int
    orphans: int
    report: str


@dataclass(frozen=True)
class PruneApplied:
    """`POST /v1/graph/prune`'s body."""

    files: int
    removed: int
    replayed: bool


@dataclass(frozen=True)
class EchoPut:
    """`PUT /v1/echo/inbox`'s body (L4): the basename vaultd gave the
    note inside the inbox (the one sent, or it with ` 2`..` 9`), the
    note's hash as written, and whether this was a replay of a
    changeset vaultd had already written."""

    name: str
    sha256: str
    replayed: bool


@dataclass(frozen=True)
class LensLinkPut:
    """`POST /v1/echo/links`'s body (L6a): how many of the two lens notes
    got the link sentence (0 when both already linked each other, and
    nothing was written), and whether this was a replay of a changeset
    vaultd had already written. `refused` is the one rule refusal vaultd
    names (`LENS_LINK_RULE_REFUSALS`: «Мостики» already holds two links),
    with nothing written; None otherwise."""

    files: int
    replayed: bool
    refused: str | None = None


# The rule refusals `POST /v1/echo/links` answers with their code (409
# `{"error": code}`), unlike its safety refusals (the bare 403):
# anchor-vault-org-plan.md section 1.4's two links under «Мостики».
LENS_LINK_BRIDGES_FULL = "bridges_full"
LENS_LINK_RULE_REFUSALS = frozenset({LENS_LINK_BRIDGES_FULL})


@dataclass(frozen=True)
class StreamPut:
    """`PUT /v1/echo/streams`'s body: the note's hash, and whether
    anything was written (`changed` is false when the note already held
    this body)."""

    sha256: str
    changed: bool


BOARD_STATES = ("ok", "missing", "not_board")
_BOARD_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHA256_RE_CHARS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class BoardSub:
    """One subtask inside a card (vaultd/vaultd/board_subs.py): its index
    within the card (pre-order), block id, depth (1..3), first line,
    checked state and date."""

    n: int
    id: str | None
    depth: int
    text: str
    checked: bool
    date: str | None


@dataclass(frozen=True)
class BoardCard:
    """One active card of a task board (vaultd/vaultd/boards.py): its
    index in the board, block id (None when it has none), lane title,
    first line, checked state and date (`yyyy-MM-dd`, or None). Read with
    subtasks, also its subtasks, the (board file name, block id) pairs its
    `after:` line names, the plain titles on that line (in order) and
    whether it holds anything else; `subs_known` is False when vaultd
    sent none of that (an older one)."""

    n: int
    id: str | None
    lane: str
    text: str
    checked: bool
    date: str | None
    subs: tuple[BoardSub, ...] = ()
    after: tuple[tuple[str, str], ...] = ()
    after_raw_extra: bool = False
    subs_known: bool = False
    after_titles: tuple[str, ...] = ()


@dataclass(frozen=True)
class TaskBoard:
    """One board the user named under `task_boards` in
    `Anchor/settings.md`. `state` is `ok`, `missing` (no such file) or
    `not_board` (not a Kanban Starlane board); only an `ok` board has a
    hash, lanes and cards. `dates` is false when the board's own settings
    change the date syntax: its dates then stay in the card's text.
    `done_lane_title` is the done lane's title (the first complete lane;
    None: no done lane), `lane_complete` whether each lane is complete
    (parallel to `lanes`: a board may have several, a "Cancelled" beside
    "Done"); `lanes_known` is False when vaultd sent neither (an older one,
    which also has no `move` op)."""

    name: str
    state: str
    sha256: str | None = None
    lanes: tuple[str, ...] = ()
    done_lane: bool = False
    dates: bool = False
    cards: tuple[BoardCard, ...] = ()
    # When the file last changed (epoch seconds), from a vaultd that
    # reports it; None when unknown.
    modified: int | None = None
    done_lane_title: str | None = None
    lane_complete: tuple[bool, ...] = ()
    lanes_known: bool = False


@dataclass(frozen=True)
class BoardPost:
    """`POST /v1/boards`'s outcome. `conflict` is the 409: the board
    changed since the hash the write named, and nothing was written
    (`sha256` is then None)."""

    sha256: str | None
    changed: bool
    conflict: bool = False


# CW1 (anchor-code-window-plan.md section 3): the classes a code route may
# report -- `none` is an unclassified note. `never` and `Anchor/` are
# refused by vaultd itself and never listed.
CODE_CLASSES = ("personal", "knowledge", "lens", "none")
_CODE_TREE_ENTRY_KEYS = frozenset({"path", "class", "bytes", "mtime"})
_CODE_FILE_KEYS = frozenset({"path", "class", "sha256", "text"})


@dataclass(frozen=True)
class CodeTreeEntry:
    """One `.md` file `POST /v1/code/tree` lists: its vault-relative
    path, class, size and modification time (`mtime` as vaultd sent it,
    UTC ISO-8601, checked to parse)."""

    path: str
    note_class: str
    bytes: int
    mtime: str


@dataclass(frozen=True)
class CodeTree:
    files: list[CodeTreeEntry]
    truncated: bool


@dataclass(frozen=True)
class CodeFile:
    """`POST /v1/code/file`'s body: one note, whole."""

    path: str
    note_class: str
    sha256: str
    text: str


def _code_path(value: Any) -> str:
    _require(isinstance(value, str) and value != "" and "\x00" not in value)
    return value


def _code_tree_entry(item: Any) -> CodeTreeEntry:
    _require(isinstance(item, dict) and set(item) == _CODE_TREE_ENTRY_KEYS)
    note_class, mtime = item["class"], item["mtime"]
    _require(isinstance(note_class, str) and note_class in CODE_CLASSES)
    _require(isinstance(mtime, str) and _parse_time(mtime) is not None)
    return CodeTreeEntry(
        path=_code_path(item["path"]), note_class=note_class, bytes=_count(item["bytes"]), mtime=mtime
    )


def _sha256(value: Any) -> str:
    _require(isinstance(value, str) and len(value) == 64 and set(value) <= _SHA256_RE_CHARS)
    return value


_CARD_KEYS = frozenset({"n", "id", "lane", "text", "checked", "date"})
_CARD_SUB_KEYS = _CARD_KEYS | {"subs", "after", "after_raw_extra"}
# `after_titles` is optional: a vaultd from before titles answers without it.
_CARD_TITLES_KEYS = _CARD_SUB_KEYS | {"after_titles"}
_SUB_DEPTH_MAX = 3


def _board_sub(item: Any, index: int, prev_depth: int) -> BoardSub:
    _require(isinstance(item, dict) and set(item) == {"n", "id", "depth", "text", "checked", "date"})
    _require(_count(item["n"]) == index)
    block_id, depth, text, checked, date = (item[k] for k in ("id", "depth", "text", "checked", "date"))
    _require(block_id is None or (isinstance(block_id, str) and block_id != ""))
    # Pre-order: the first subtask is at depth 1, each at most one deeper
    # than the one before it.
    _require(isinstance(depth, int) and not isinstance(depth, bool) and 1 <= depth <= min(_SUB_DEPTH_MAX, prev_depth + 1))
    _require(isinstance(text, str) and isinstance(checked, bool))
    _require(date is None or (isinstance(date, str) and _BOARD_DATE_RE.match(date) is not None))
    return BoardSub(n=index, id=block_id, depth=depth, text=text, checked=checked, date=date)


def _board_after(item: Any) -> tuple[str, str]:
    _require(isinstance(item, dict) and set(item) == {"board", "id"})
    board, block_id = item["board"], item["id"]
    _require(isinstance(board, str) and board != "" and isinstance(block_id, str) and block_id != "")
    return board, block_id


def _board_card(item: Any, index: int) -> BoardCard:
    _require(isinstance(item, dict) and set(item) in (_CARD_KEYS, _CARD_SUB_KEYS, _CARD_TITLES_KEYS))
    _require(_count(item["n"]) == index)
    block_id, lane, text, checked, date = (item[k] for k in ("id", "lane", "text", "checked", "date"))
    _require(block_id is None or (isinstance(block_id, str) and block_id != ""))
    _require(isinstance(lane, str) and isinstance(text, str) and isinstance(checked, bool))
    # The shape only: a user can type `@{2026-02-30}`, and vaultd reports
    # what is there. Whether it is a real day is the merge's to decide.
    _require(date is None or (isinstance(date, str) and _BOARD_DATE_RE.match(date) is not None))
    if set(item) == _CARD_KEYS:
        return BoardCard(n=index, id=block_id, lane=lane, text=text, checked=checked, date=date)
    raw_subs, raw_after, extra = item["subs"], item["after"], item["after_raw_extra"]
    _require(isinstance(raw_subs, list) and isinstance(raw_after, list) and isinstance(extra, bool))
    subs: list[BoardSub] = []
    for k, raw in enumerate(raw_subs):
        subs.append(_board_sub(raw, k, subs[-1].depth if subs else 0))
    titles = item.get("after_titles", [])
    _require(isinstance(titles, list) and all(isinstance(t, str) and t.strip() != "" for t in titles))
    return BoardCard(
        n=index,
        id=block_id,
        lane=lane,
        text=text,
        checked=checked,
        date=date,
        subs=tuple(subs),
        after=tuple(_board_after(raw) for raw in raw_after),
        after_raw_extra=extra,
        subs_known=True,
        after_titles=tuple(titles),
    )


_BOARD_KEYS = frozenset({"name", "state", "sha256", "lanes", "done_lane", "dates", "cards"})


def _task_board(item: Any) -> TaskBoard:
    _require(isinstance(item, dict))
    name, state = item.get("name"), item.get("state")
    _require(isinstance(name, str) and name != "" and state in BOARD_STATES)
    if state != "ok":
        _require(set(item) == {"name", "state"})
        return TaskBoard(name=name, state=state)
    # `done_lane_title` with `lane_complete` (a vaultd that knows `move`;
    # both or neither) and `modified` (one that reports the file time) are
    # optional.
    _require(set(item) - {"done_lane_title", "lane_complete", "modified"} == _BOARD_KEYS)
    _require(("done_lane_title" in item) == ("lane_complete" in item))
    done_lane, dates, cards = item["done_lane"], item["dates"], item["cards"]
    _require(isinstance(done_lane, bool) and isinstance(dates, bool) and isinstance(cards, list))
    modified = item.get("modified")
    _require(modified is None or (isinstance(modified, int) and not isinstance(modified, bool) and modified >= 0))
    lanes = _strings(item["lanes"])
    lanes_known = "done_lane_title" in item
    done_title = item.get("done_lane_title")
    complete: tuple[bool, ...] = ()
    if lanes_known:
        raw = item["lane_complete"]
        _require(isinstance(raw, list) and len(raw) == len(lanes) and all(isinstance(c, bool) for c in raw))
        complete = tuple(raw)
        # Named exactly when there is one: the first complete lane.
        _require(done_lane == any(complete))
        first = next((title for title, c in zip(lanes, complete) if c), None)
        _require(done_title == first)
    return TaskBoard(
        name=name,
        state=state,
        sha256=_sha256(item["sha256"]),
        lanes=lanes,
        done_lane=done_lane,
        dates=dates,
        cards=tuple(_board_card(card, i) for i, card in enumerate(cards)),
        modified=modified,
        done_lane_title=done_title,
        lane_complete=complete,
        lanes_known=lanes_known,
    )


@dataclass(frozen=True)
class TreeNote:
    path: str
    title: str
    # L1: `knowledge` or `lens` (lens plan section 3: "list_tree marks
    # lens notes as lens"). An older vaultd sends none: knowledge.
    note_class: str = "knowledge"


@dataclass(frozen=True)
class Tree:
    """`GET /v1/knowledge/tree`'s body (rev. 3, BUILD item 4): the
    knowledge folders and note titles `list_tree` hands to Claude. No
    body text ever reaches this far."""

    folders: list[str]
    notes: list[TreeNote]
    truncated: bool


@dataclass(frozen=True)
class GraphNode:
    """A knowledge or lens note in vaultd's graph (lens plan section 4).
    Metadata only: the body never travels this route."""

    path: str
    title: str
    note_class: str
    lens_kind: str | None
    aliases: tuple[str, ...]
    tags: tuple[str, ...]
    summary: str | None
    chars: int
    # anchor-vault-org-plan.md section 3.2: one of DOMAINS, or None.
    domain: str | None = None
    domain2: str | None = None


@dataclass(frozen=True)
class GraphEdge:
    """A wikilink out of a knowledge or lens note. Exactly one of `dst`
    (a visible knowledge/lens note's path), `unresolved` (the target
    text of a link to no note) or `outside` (a link to a note the bot
    may not see, which is counted and never named). `type` is `link`
    for a body link, else the typed property it came from
    (anchor-vault-org-plan.md section 3.1)."""

    src: str
    dst: str | None = None
    unresolved: str | None = None
    outside: bool = False
    type: str = "link"


@dataclass(frozen=True)
class Graph:
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    truncated: bool


def _count(value: Any) -> int:
    _require(isinstance(value, int) and not isinstance(value, bool) and value >= 0)
    return value


def _note_class(scope: str, item: dict) -> str | None:
    """A note must say which class it is; Anchor's own files must not."""
    if scope == "anchor":
        _require("class" not in item)
        return None
    note_class = item.get("class")
    _require(isinstance(note_class, str) and note_class in NOTE_CLASSES)
    return note_class


def _knowledge_roots(raw: Any) -> tuple[str, ...]:
    # Defaulted rather than required: an old vaultd predating 8f simply
    # omits the field, and `settings` above already fails the whole
    # manifest closed for that build (it does not yet send "valid"
    # either) -- this default only matters once both sides agree on the
    # rest of the shape.
    roots = raw.get("knowledge_roots", [])
    _require(isinstance(roots, list) and all(isinstance(r, str) for r in roots))
    return tuple(roots)


def _lens_kind(note_class: str | None, item: dict) -> str | None:
    """A lens note must say whether it is a person or a concept; nothing
    else may carry a kind at all (a null is tolerated)."""
    kind = item.get("lens_kind")
    if note_class != "lens":
        _require(kind is None)
        return None
    _require(isinstance(kind, str) and kind in LENS_KINDS)
    return kind


def _searchable(scope: str, item: dict) -> bool:
    """The manifest's optional `searchable` flag: a boolean on a note
    entry, absent (searchable) everywhere else."""
    if "searchable" not in item:
        return True
    value = item["searchable"]
    _require(scope == "note" and isinstance(value, bool))
    return value


def _strings(value: Any) -> tuple[str, ...]:
    _require(isinstance(value, list) and all(isinstance(v, str) for v in value))
    return tuple(value)


def _unresolved_links(data: dict) -> tuple[str, ...] | None:
    value = data.get("unresolved_links")
    return None if value is None else _strings(value)


def _domain(item: dict, key: str) -> str | None:
    value = item.get(key)
    _require(value is None or (isinstance(value, str) and value in DOMAINS))
    return value


def _edge_type(item: dict) -> str:
    kind = item.get("type", "link")
    _require(isinstance(kind, str) and kind in EDGE_TYPES)
    return kind


def _graph_node(item: Any) -> GraphNode:
    _require(isinstance(item, dict))
    path, title, note_class = item.get("path"), item.get("title"), item.get("class")
    _require(isinstance(path, str) and isinstance(title, str))
    _require(isinstance(note_class, str) and note_class in KNOWLEDGE_CLASSES)
    summary = item.get("summary")
    _require(summary is None or isinstance(summary, str))
    return GraphNode(
        path=path,
        title=title,
        note_class=note_class,
        lens_kind=_lens_kind(note_class, item),
        aliases=_strings(item.get("aliases", [])),
        tags=_strings(item.get("tags", [])),
        summary=None if summary is None else summary[:GRAPH_SUMMARY_MAX_CHARS],
        chars=_count(item.get("chars")),
        domain=_domain(item, "domain"),
        domain2=_domain(item, "domain2"),
    )


def _graph_edge(item: Any) -> GraphEdge:
    _require(isinstance(item, dict))
    src = item.get("src")
    _require(isinstance(src, str))
    kind = _edge_type(item)
    if "outside" in item:
        # Counted, never named: a source, the flag and a type word, and
        # nothing else.
        _require(item.get("outside") is True and set(item) <= {"src", "outside", "type"})
        return GraphEdge(src=src, outside=True, type=kind)
    dst, unresolved = item.get("dst"), item.get("unresolved")
    _require((dst is None) != (unresolved is None))
    _require(dst is None or isinstance(dst, str))
    _require(unresolved is None or isinstance(unresolved, str))
    return GraphEdge(src=src, dst=dst, unresolved=unresolved, type=kind)


def _summary(raw: Any) -> NotesSummary:
    _require(isinstance(raw, dict))
    settings = raw.get("settings")
    _require(isinstance(settings, str) and settings in SETTINGS_STATES)
    return NotesSummary(
        conflict=_count(raw.get("conflict")),
        legacy_read=_count(raw.get("legacy_read")),
        unknown_value=_count(raw.get("unknown_value")),
        settings=settings,
        knowledge_roots=_knowledge_roots(raw),
    )


def _purpose(value: Any) -> str | None:
    _require(value is None or value in ("prune", "streams", "boards", "lens_link"))
    return value


def _count(value: Any) -> int:
    _require(isinstance(value, int) and not isinstance(value, bool) and value >= 0)
    return value


def _rule_code(raw: bytes, codes: frozenset[str]) -> str | None:
    """The rule code of a 409 body `{"error": code}`, when it is exactly
    that and `code` is one of `codes`; else None."""
    if len(raw) > 256:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or set(parsed) != {"error"}:
        return None
    code = parsed["error"]
    return code if isinstance(code, str) and code in codes else None


def _status_error(status: int) -> str:
    if status == 401:
        return errors.UNAUTHORIZED
    if status == 404:
        return errors.NOT_FOUND
    if status in (409, 412):
        # 409 is only `POST /v1/graph/prune`'s `plan_changed`.
        return errors.CONFLICT
    if status in (400, 403, 413, 422):
        return errors.REFUSED
    return errors.UNAVAILABLE if status >= 500 else errors.BAD_RESPONSE


async def _read_body(stream: aiohttp.StreamReader) -> bytes:
    """The whole body, or MAX_RESPONSE_BYTES + 1 bytes of it.

    `StreamReader.read(n)` returns whatever is buffered, not n bytes: a
    manifest longer than one network chunk came back cut short and
    failed to parse as `bad_response` on every sync pass.
    """
    chunks: list[bytes] = []
    size = 0
    while size <= MAX_RESPONSE_BYTES:
        chunk = await stream.read(MAX_RESPONSE_BYTES + 1 - size)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def _require(condition: bool) -> None:
    if not condition:
        raise VaultError(errors.BAD_RESPONSE)


def _parse_time(value: Any) -> datetime.datetime | None:
    if value is None:
        return None
    _require(isinstance(value, str))
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        raise VaultError(errors.BAD_RESPONSE) from None
    _require(parsed.tzinfo is not None)
    return parsed


def _limit_values(data: dict) -> dict[str, int]:
    values = data.get("values")
    _require(isinstance(values, dict))
    _require(all(isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) for k, v in values.items()))
    return values


class VaultClient:
    def __init__(self, base_url: str, token: str, *, opener: SessionOpener = open_session) -> None:
        self._base = base_url.strip().rstrip("/")
        self._token = token
        self._opener = opener

    @classmethod
    def from_settings(cls, settings: Settings) -> "VaultClient":
        return cls(settings.VAULT_URL, settings.VAULT_API_TOKEN)

    async def _request(
        self,
        method: str,
        route: str,
        *,
        params: dict[str, str] | None = None,
        body: dict | None = None,
        conflict_ok: bool = False,
        rule_codes: frozenset[str] = frozenset(),
    ) -> dict | None:
        """The answer's JSON object. With `conflict_ok`, a 409 is not an
        error: it returns None, for the one route where a conflict is an
        expected outcome rather than a failure (`post_board`). With
        `rule_codes`, a 409 whose body is exactly `{"error": code}` for
        one of them returns `{"refused": code}` (`post_lens_link`'s rule
        refusal); any other 409 is still CONFLICT."""
        headers = {"Authorization": f"Bearer {self._token}"}
        try:
            async with self._opener() as session:
                async with session.request(
                    method,
                    self._base + route,
                    params=params,
                    json=body,
                    headers=headers,
                    allow_redirects=False,
                ) as resp:
                    raw = await _read_body(resp.content)
                    status = resp.status
        except asyncio.TimeoutError:
            raise VaultError(errors.UNAVAILABLE) from None
        except (aiohttp.ClientError, OSError):
            raise VaultError(errors.UNAVAILABLE) from None
        if status == 409 and conflict_ok:
            return None
        if status == 409 and rule_codes:
            code = _rule_code(raw, rule_codes)
            if code is not None:
                return {"refused": code}
        if status != 200:
            raise VaultError(_status_error(status))
        _require(len(raw) <= MAX_RESPONSE_BYTES)
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise VaultError(errors.BAD_RESPONSE) from None
        _require(isinstance(parsed, dict))
        return parsed

    async def status(self) -> ServiceStatus:
        data = await self._request("GET", "/v1/status")
        running = data.get("sync_running")
        restarts = data.get("restarts")
        exit_code = data.get("last_exit_code")
        _require(isinstance(running, bool))
        _require(isinstance(restarts, int) and not isinstance(restarts, bool) and restarts >= 0)
        _require(exit_code is None or (isinstance(exit_code, int) and not isinstance(exit_code, bool)))
        code_access = data.get("code_access", False)
        _require(isinstance(code_access, bool))
        lens_links = data.get("lens_links", False)
        _require(isinstance(lens_links, bool))
        return ServiceStatus(
            sync_running=running,
            restarts=restarts,
            last_exit_code=exit_code,
            running_since=_parse_time(data.get("running_since")),
            code_access=code_access,
            lens_links=lens_links,
        )

    # -- CW1: the code window (anchor-code-window-plan.md section 3) -----------
    #
    # Called from app/web/code_access.py only. Both are POSTs with a JSON
    # body, so a path or a root never rides in a query string. On these
    # routes NOT_FOUND is every read refusal (and vaultd's switch being
    # off), and CONFLICT is the 409 `settings_unusable`: Anchor/settings.md
    # is invalid or wrongly named, so nothing may be served.

    async def code_tree(self, roots: list[str]) -> CodeTree:
        """`POST /v1/code/tree`: every `.md` vaultd may serve under
        `roots` (empty: the whole vault), sorted by path, capped."""
        data = await self._request("POST", "/v1/code/tree", body={"roots": list(roots)})
        _require(set(data) == {"files", "truncated"})
        files, truncated = data["files"], data["truncated"]
        _require(isinstance(files, list) and isinstance(truncated, bool))
        return CodeTree(files=[_code_tree_entry(item) for item in files], truncated=truncated)

    async def code_file(self, path: str, roots: list[str]) -> CodeFile:
        """`POST /v1/code/file`: one note, whole, if it lies under `roots`
        (empty: anywhere) and vaultd may serve it."""
        data = await self._request(
            "POST", "/v1/code/file", body={"path": path, "roots": list(roots)}
        )
        _require(set(data) == _CODE_FILE_KEYS and data["path"] == path)
        note_class, text = data["class"], data["text"]
        _require(isinstance(note_class, str) and note_class in CODE_CLASSES)
        _require(isinstance(text, str))
        return CodeFile(path=path, note_class=note_class, sha256=_sha256(data["sha256"]), text=text)

    async def manifest(self) -> Manifest:
        data = await self._request("GET", "/v1/manifest")
        files = data.get("files")
        _require(isinstance(files, list))
        out = []
        for item in files:
            _require(isinstance(item, dict))
            path, sha, size, scope = (item.get(k) for k in ("path", "sha256", "size", "scope"))
            _require(isinstance(path, str) and isinstance(sha, str) and isinstance(size, int))
            _require(scope in ("anchor", "note"))
            note_class = _note_class(scope, item)
            out.append(
                ManifestEntry(
                    path=path,
                    sha256=sha,
                    size=size,
                    scope=scope,
                    note_class=note_class,
                    lens_kind=_lens_kind(note_class, item),
                    searchable=_searchable(scope, item),
                )
            )
        return Manifest(entries=out, summary=_summary(data.get("summary")))

    async def get_file(self, path: str) -> FileContent:
        data = await self._request("GET", "/v1/file", params={"path": path})
        content, sha = data.get("content"), data.get("sha256")
        _require(isinstance(content, str) and isinstance(sha, str) and data.get("path") == path)
        note_class = data.get("class")
        _require(note_class is None or note_class in NOTE_CLASSES)
        return FileContent(path=path, sha256=sha, content=content, note_class=note_class)

    async def put_file(self, path: str, content: str, if_sha256: str | None) -> str:
        data = await self._request(
            "PUT", "/v1/file", params={"path": path}, body={"content": content, "if_sha256": if_sha256}
        )
        sha = data.get("sha256")
        _require(isinstance(sha, str))
        return sha

    async def delete_file(self, path: str, if_sha256: str) -> None:
        await self._request("DELETE", "/v1/file", params={"path": path, "if_sha256": if_sha256})

    async def purge(self) -> int:
        data = await self._request("POST", "/v1/purge")
        deleted = data.get("deleted")
        _require(isinstance(deleted, int) and not isinstance(deleted, bool))
        return deleted

    async def get_limits(self) -> dict[str, int]:
        """vaultd's copy of Claude's write caps (`GET /v1/limits`)."""
        return _limit_values(await self._request("GET", "/v1/limits"))

    async def put_limits(self, values: dict[str, int]) -> dict[str, int]:
        """Replace vaultd's copy of Claude's write caps (`PUT /v1/limits`).
        `values` is the full set: a key left out goes back to vaultd's
        default. Returns what vaultd now holds."""
        return _limit_values(await self._request("PUT", "/v1/limits", body=values))

    # -- knowledge: the class boundary Claude cannot cross (W2b) ------------

    async def get_knowledge(self, path: str) -> KnowledgeContent:
        data = await self._request("GET", "/v1/knowledge", params={"path": path})
        content, sha = data.get("content"), data.get("sha256")
        _require(isinstance(content, str) and isinstance(sha, str) and data.get("path") == path)
        return KnowledgeContent(path=path, sha256=sha, content=content)

    async def put_knowledge(
        self, path: str, content: str, if_sha256: str | None, changeset: str
    ) -> PutResult:
        data = await self._request(
            "PUT",
            "/v1/knowledge",
            params={"path": path},
            body={"content": content, "if_sha256": if_sha256, "changeset": changeset},
        )
        sha = data.get("sha256")
        _require(isinstance(sha, str))
        folders_created = data.get("folders_created")
        _require(
            isinstance(folders_created, int)
            and not isinstance(folders_created, bool)
            and folders_created >= 0
        )
        return PutResult(
            sha256=sha, folders_created=folders_created, unresolved_links=_unresolved_links(data)
        )

    async def patch_knowledge_properties(
        self, path: str, base_hash: str, values: dict, changeset: str
    ) -> PropertiesResult:
        """Set (or, with None, remove) a few properties of one knowledge
        or lens note; vaultd rewrites the frontmatter block only. The
        path rides in the JSON body, never the query. CONFLICT (412)
        when the note changed since `base_hash`; NOT_FOUND for a missing
        note; REFUSED for every other refusal."""
        data = await self._request(
            "PATCH",
            "/v1/knowledge/note/properties",
            body={"path": path, "base_hash": base_hash, "set": values, "changeset": changeset},
        )
        sha, size = data.get("sha256"), data.get("frontmatter_bytes")
        _require(isinstance(sha, str))
        return PropertiesResult(
            sha256=sha, frontmatter_bytes=_count(size), unresolved_links=_unresolved_links(data)
        )

    async def rename_knowledge(
        self, path: str, new_path: str, if_sha256: str, changeset: str
    ) -> RenameResult:
        data = await self._request(
            "POST",
            "/v1/knowledge/rename",
            body={"path": path, "new_path": new_path, "if_sha256": if_sha256, "changeset": changeset},
        )
        new_sha, relinked = data.get("sha256"), data.get("relinked")
        _require(isinstance(new_sha, str))
        _require(isinstance(relinked, int) and not isinstance(relinked, bool) and relinked >= 0)
        folders_created, files_moved = data.get("folders_created"), data.get("files_moved")
        _require(
            isinstance(folders_created, int)
            and not isinstance(folders_created, bool)
            and folders_created >= 0
        )
        _require(isinstance(files_moved, int) and not isinstance(files_moved, bool) and files_moved >= 0)
        stale = data.get("stale_references")
        return RenameResult(
            path=data.get("path", new_path),
            sha256=new_sha,
            relinked=relinked,
            folders_created=folders_created,
            files_moved=files_moved,
            stale_references=None if stale is None else _count(stale),
        )

    async def knowledge_tree(self) -> Tree:
        data = await self._request("GET", "/v1/knowledge/tree")
        folders, notes, truncated = data.get("folders"), data.get("notes"), data.get("truncated")
        _require(isinstance(folders, list) and all(isinstance(f, str) for f in folders))
        _require(isinstance(notes, list))
        _require(isinstance(truncated, bool))
        out_notes = []
        for item in notes:
            _require(isinstance(item, dict))
            path, title = item.get("path"), item.get("title")
            _require(isinstance(path, str) and isinstance(title, str))
            note_class = item.get("class", "knowledge")
            _require(isinstance(note_class, str) and note_class in KNOWLEDGE_CLASSES)
            out_notes.append(TreeNote(path=path, title=title, note_class=note_class))
        return Tree(folders=folders, notes=out_notes, truncated=truncated)

    async def knowledge_graph(self) -> Graph:
        """`GET /v1/knowledge/graph` (L1, lens plan section 4): the knowledge
        and lens notes' metadata and the links between them. Read by the
        sync pass only, behind the same gates as the knowledge index."""
        data = await self._request("GET", "/v1/knowledge/graph")
        nodes, edges, truncated = data.get("nodes"), data.get("edges"), data.get("truncated")
        _require(isinstance(nodes, list) and isinstance(edges, list) and isinstance(truncated, bool))
        return Graph(
            nodes=[_graph_node(item) for item in nodes],
            edges=[_graph_edge(item) for item in edges],
            truncated=truncated,
        )

    async def list_changes(self) -> list[ChangeEntry]:
        data = await self._request("GET", "/v1/changes")
        changes = data.get("changes")
        _require(isinstance(changes, list))
        out = []
        for item in changes:
            _require(isinstance(item, dict))
            cid, kind, when, undone, files = (
                item.get(k) for k in ("id", "kind", "time", "undone", "files")
            )
            _require(isinstance(cid, str) and kind in ("write", "undo") and isinstance(undone, bool))
            _require(isinstance(files, list))
            writer = item.get("writer", "claude")
            _require(writer in WRITERS)
            parsed_files = []
            for f in files:
                _require(isinstance(f, dict))
                path, sha = f.get("path"), f.get("sha256")
                _require(isinstance(path, str) and (sha is None or isinstance(sha, str)))
                parsed_files.append(ChangeFile(path=path, sha256=sha))
            out.append(
                ChangeEntry(
                    id=cid,
                    kind=kind,
                    time=_parse_time(when),
                    undone=undone,
                    files=parsed_files,
                    writer=writer,
                    purpose=_purpose(item.get("purpose")),
                )
            )
        return out

    async def undo_changeset(self, vault_ref: str, *, writer: str = "claude") -> UndoResult:
        """`POST /v1/undo`. `writer` must be the changeset's own (L4):
        vaultd refuses Claude's undo of an Echo changeset and the other
        way round (REFUSED), and answers NOT_FOUND for an unknown or
        expired one."""
        if writer not in WRITERS:
            raise ValueError(f"unknown writer: {writer!r}")
        data = await self._request(
            "POST", "/v1/undo", params={"changeset": vault_ref, "writer": writer}
        )
        restored, refused = data.get("restored"), data.get("refused")
        _require(isinstance(restored, int) and not isinstance(restored, bool) and restored >= 0)
        _require(isinstance(refused, int) and not isinstance(refused, bool) and refused >= 0)
        return UndoResult(restored=restored, refused=refused)

    async def put_stream_note(self, name: str, stream: str, body: str, changeset: str) -> StreamPut:
        """Create or refresh Echo's note for one planner stream
        (vaultd/vaultd/streams.py). `name` is a bare `.md` basename,
        `stream` the stream's key, `body` the text; vaultd writes the
        frontmatter (`anchor: never`, so the bot can never read the
        note back) and builds the path. REFUSED when vaultd will not
        write: no inbox, a bad name, a cap, or a file at that name that
        is not Echo's own untouched note for this stream."""
        data = await self._request(
            "PUT",
            "/v1/echo/streams",
            body={"name": name, "stream": stream, "body": body, "changeset": changeset},
        )
        sha, changed = data.get("sha256"), data.get("changed")
        _require(isinstance(sha, str) and isinstance(changed, bool))
        return StreamPut(sha256=sha, changed=changed)

    # -- Task boards (vaultd/vaultd/boards.py) ---------------------------------------

    async def get_boards(self, subs: bool = False) -> list[TaskBoard]:
        """`GET /v1/boards`: the boards named under `task_boards` in
        `Anchor/settings.md`, each with its cards. Parsed strictly: an
        answer of any other shape is BAD_RESPONSE, never a partial list.
        Two boards with one name are BAD_RESPONSE too. With `subs`, asks
        for each card's subtasks and `after:` links and titles, and each
        board's done lane (`?subs=1&titles=1&lanes=1`), and always for the
        file time (`modified=1`); a card in the old shape still parses, with
        `subs_known` false, one without `after_titles` with none, and a
        board without `done_lane_title` with `lanes_known` false."""
        params = {"modified": "1"}
        if subs:
            params |= {"subs": "1", "titles": "1", "lanes": "1"}
        data = await self._request("GET", "/v1/boards", params=params)
        _require(set(data) == {"boards"} and isinstance(data["boards"], list))
        boards = [_task_board(item) for item in data["boards"]]
        _require(len({b.name for b in boards}) == len(boards))
        return boards

    async def post_board(self, name: str, if_sha256: str, ops: list[dict], changeset: str) -> BoardPost:
        """`POST /v1/boards`: apply `ops` to one board, all or nothing, as
        part of Echo changeset `changeset` (`purpose: boards`). A board
        that changed since `if_sha256` is `BoardPost(conflict=True)` and
        nothing was written; any refusal (a bad card text, a missing card,
        a board no longer named, a cap) is the bare 403, REFUSED."""
        data = await self._request(
            "POST",
            "/v1/boards",
            body={"name": name, "if_sha256": if_sha256, "ops": ops, "changeset": changeset},
            conflict_ok=True,
        )
        if data is None:
            return BoardPost(sha256=None, changed=False, conflict=True)
        _require(set(data) == {"sha256", "changed"} and isinstance(data["changed"], bool))
        return BoardPost(sha256=_sha256(data["sha256"]), changed=data["changed"])

    # -- Footer link pruning (vaultd/vaultd/prune.py) --------------------------------

    async def graph_prune_plan(self) -> PrunePlan:
        """The dry run. Writes nothing. REFUSED when the vault holds more
        notes than the graph shows, or the plan more files than one apply
        may touch."""
        data = await self._request("GET", "/v1/graph/prune")
        plan_hash, config_error, report = (data.get(k) for k in ("plan_hash", "config_error", "report"))
        _require(isinstance(plan_hash, str) and len(plan_hash) == 32)
        _require(config_error is None or isinstance(config_error, str))
        _require(isinstance(report, str))
        counts = {
            k: _count(data.get(k))
            for k in ("notes", "edges_before", "edges_after", "removals", "files", "unresolved", "orphans")
        }
        return PrunePlan(plan_hash=plan_hash, config_error=config_error, report=report, **counts)

    async def graph_prune_apply(self, plan_hash: str, changeset: str) -> PruneApplied:
        """Apply the plan with this hash as one Echo changeset. CONFLICT
        when the vault no longer matches it (nothing written); the same
        `changeset` replays safely after a lost answer."""
        data = await self._request(
            "POST", "/v1/graph/prune", body={"plan_hash": plan_hash, "changeset": changeset}
        )
        replayed = data.get("replayed")
        _require(isinstance(replayed, bool))
        return PruneApplied(files=_count(data.get("files")), removed=_count(data.get("removed")), replayed=replayed)

    # -- L6a: Echo's link sentence in two lens notes ---------------------------------

    async def post_lens_link(
        self, notes: list[tuple[str, str]], reason: str, changeset: str
    ) -> LensLinkPut:
        """Write the sentence `[[Other]] — reason` into each of two lens
        notes (`notes`: `(path, if_sha256)` twice, the hashes the bot
        read), as one Echo changeset; vaultd places it by the link
        grammar (a paragraph at the end of the text, or an item under
        «## Мостики» when the notes' domains differ). CONFLICT (412)
        when either note changed since; NOT_FOUND for a missing note, or
        a vaultd whose VAULT_LENS_LINKS is off; `refused` set to
        `bridges_full` (409) when «Мостики» already holds two links,
        nothing written; REFUSED for every other refusal; UNAVAILABLE
        for a transport failure, after which the same `changeset`
        replays safely. Called by app/core/echo_write.py only."""
        data = await self._request(
            "POST",
            "/v1/echo/links",
            body={
                "notes": [{"path": path, "if_sha256": sha} for path, sha in notes],
                "reason": reason,
                "changeset": changeset,
            },
            rule_codes=LENS_LINK_RULE_REFUSALS,
        )
        if set(data) == {"refused"} and data["refused"] in LENS_LINK_RULE_REFUSALS:
            return LensLinkPut(files=0, replayed=False, refused=data["refused"])
        replayed = data.get("replayed")
        _require(isinstance(replayed, bool) and isinstance(data.get("written"), list))
        return LensLinkPut(files=_count(data.get("files")), replayed=replayed)

    # -- L4: Echo's inbox writer ----------------------------------------------------

    async def put_echo_note(self, name: str, content: str, changeset: str) -> EchoPut:
        """Create one knowledge note in vaultd's `echo_inbox` (L4). `name`
        is a bare `.md` basename; vaultd builds the path. REFUSED for
        every acceptance failure (no inbox, a bad name, content that is
        not an Echo note, a cap, another writer's changeset), UNAVAILABLE
        for a transport failure, after which the same `changeset`
        replays safely."""
        data = await self._request(
            "PUT",
            "/v1/echo/inbox",
            body={"name": name, "content": content, "changeset": changeset},
        )
        got_name, sha, replayed = data.get("name"), data.get("sha256"), data.get("replayed")
        _require(isinstance(got_name, str) and got_name.endswith(".md") and "/" not in got_name)
        _require(isinstance(sha, str) and isinstance(replayed, bool))
        return EchoPut(name=got_name, sha256=sha, replayed=replayed)
