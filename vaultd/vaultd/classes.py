"""A note's effective class: personal, knowledge, lens, or invisible (8e plan sections 3-4; lens plan section 3).

Two sources can set a class: the note's own property (frontmatter.py's
mark) and a folder rule in `Anchor/settings.md`, a file the user writes
and vaultd only reads. **When they disagree, the stricter class wins:**
`never` > `personal` > `knowledge` > `lens`. Anything that ends up
unclassified or `never` is invisible to the bot, exactly as an
un-opted-in note was in 8a: not listed, and the same 404 as a missing
file.

**One exception: the code routes** (`POST /v1/code/tree` and
`/v1/code/file`, code.py; anchor-code-window-plan.md section 3), dark
unless `VAULT_CODE_ACCESS` is on. They also serve unclassified notes,
as class `none`, through `code_class` below. `never`, `Anchor/` and an
unreadable `anchor:` value stay closed there too.

**Lens is a kind of knowledge, and the least strict class** (lens plan
section 3). Stricter wins applies to it like to any other class, so:

- `anchor: knowledge` on a note inside a lens folder keeps it out of
  the lens -- the way to exclude one note;
- `anchor: lens` inside a personal or never folder is not lens;
- a lens folder *nested inside* a knowledge, personal or never folder
  makes the whole file invalid. Stricter wins would turn every note in
  it into the outer class, leaving a lens that is silently empty (and,
  under a knowledge folder, writable by Claude). Failing closed makes
  `/vault` say so instead. A single note can still opt out with its
  own property.

A lens note is about a **person** when a `lens_person_folders` rule
covers it, else it is a **concept** (lens plan section 14.3). Every
`lens_person_folders` entry must lie inside (or equal) some
`lens_folders` entry; one that does not makes the whole file invalid,
because a person rule that covers nothing in the lens is a typo the
user would never see otherwise.

**This module is the one place the rule lives.** The manifest,
`GET /v1/file`, the knowledge routes, the graph and the code routes
(through `code_class`) all call `effective_class`, never a copy of it, and
only after paths.py has already refused dot-folders and symlinks.

**`Anchor/settings.md` fails closed.** If it exists but cannot be used
-- invalid YAML, an alias, a duplicate key, an unknown key, a wrong
type, a bad folder entry, or no `anchor: settings` -- every note is
invisible until it is fixed. Dropping only the folder rules would also
drop `never_folders`, and a diary note carrying `anchor: knowledge`
would appear. An unknown key is fatal for the same reason: a typo like
`never_folder:` must not silently drop the never-rules
(docs/decisions.md, "8e -- the settings file"). A missing file is fine:
no folder rules.

**A case-mismatched name (`Anchor/Settings.md` on a case-sensitive
disk) is also fine, and just as invisible as a missing file** --
`wrong_case_settings_present` only reports the mismatch for the
manifest's diagnostic `settings` field (manifest.py); it is never read
as rules. Reading it would mean guessing the user meant this file,
which the fail-closed rule above exists to avoid.

**Folder names are compared segment by segment after NFC on both
sides**, because macOS can write a Cyrillic folder name in NFD. `Life`
covers `Life/Diary/x.md` and not `Lifestyle/x.md`. A `never` rule also
matches case-insensitively, so a never-rule typed in the wrong case
still hides; the two readable classes match exactly.

**`echo_inbox`** (lens L4, anchor-lens-plan.md sections 9 and 14.5;
the L4 spec section 5) is a scalar key: the one folder Echo's own
writer (`PUT /v1/echo/inbox`, echo.py) may create notes in. It is a
knowledge folder like any other -- adopted research is ordinary
knowledge until the user promotes it -- so it joins the knowledge
rules everywhere a class is resolved (`knowledge_rules`).

- **An explicit value** joins the knowledge rules *before* the nesting
  checks, so a lens folder inside it invalidates the file exactly as a
  lens folder inside `knowledge_folders` does. The file is also invalid
  when the value sits under a lens, personal or never rule, or under
  `Anchor/`: Echo's notes would be the lens, personal, invisible or the
  bot's own, and each is a mistake the user would never see.
- **The default, `Echo/Inbox`**, applies only in a valid file, and only
  when it conflicts with no rule (the same tests as an explicit value);
  otherwise there is no inbox and Echo's writes are refused. A default
  must never invalidate the user's file.
- **With no settings file** there is no inbox at all.

**`search_exclude`** (anchor-vault-org-plan.md section 8, V4) is an
optional folder list, parsed like the others: folders whose notes stay
knowledge -- listed, indexed, readable by path -- but are left out of
`search_library` (the raw `Videos` transcripts, which would otherwise
compete with the notes made from them). It changes no class. Every entry
must lie inside (or equal) some `knowledge_folders` entry, matched
exactly like the readable classes; one that does not makes the whole
file invalid, the same rule `lens_person_folders` follows for the lens:
an exclusion that covers no knowledge is a typo the user would never
see otherwise. Only the user's own `knowledge_folders` count, not
`echo_inbox`. The manifest marks a note under one `searchable: false`
(`searchable`, manifest.py).
"""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from vaultd import frontmatter, paths
from vaultd.config import (
    CODE_FILE_MAX_BYTES,
    ECHO_INBOX_DEFAULT,
    NOTE_MAX_BYTES,
    TASK_BOARDS_MAX,
)
from vaultd.frontmatter import NoteMark

SETTINGS_PATH = "Anchor/settings.md"
SETTINGS_MARK = "settings"
_SETTINGS_NAME = SETTINGS_PATH.rsplit("/", 1)[1]  # "settings.md"

NoteClass = Literal["personal", "knowledge", "lens"]
LensKind = Literal["person", "concept"]
SettingsState = Literal["ok", "absent", "invalid"]
# The code routes' vocabulary: a class, or `none` for an unclassified note.
CodeClass = Literal["personal", "knowledge", "lens", "none"]
CODE_UNCLASSIFIED = "none"

# The classes the knowledge routes read (GET /v1/knowledge, the tree, the
# graph). Only `knowledge` is ever writable: the lens is the user's alone.
READABLE_KNOWLEDGE: frozenset[str] = frozenset({"knowledge", "lens"})

_LIST_KEYS = (
    "knowledge_folders",
    "personal_folders",
    "never_folders",
    "lens_folders",
    "lens_person_folders",
    "search_exclude",
)
# Lens L4: the one scalar folder key (module docstring).
ECHO_INBOX_KEY = "echo_inbox"
# boards.py: a list of file names, not folders, so it is not one of _LIST_KEYS.
TASK_BOARDS_KEY = "task_boards"
_ALLOWED_KEYS = frozenset({frontmatter.MARK_KEY, ECHO_INBOX_KEY, TASK_BOARDS_KEY, *_LIST_KEYS})
_ANCHOR_TOP = "Anchor"

# never > personal > knowledge > lens.
_RANK = {"lens": 0, "knowledge": 1, "personal": 2, "never": 3}

# What a note's own mark asks for, before folder rules. `unknown` is
# handled before this table is consulted: it hides the note outright.
_PROPERTY_CLASS: dict[str, str | None] = {
    "never": "never",
    "personal": "personal",
    "knowledge": "knowledge",
    "lens": "lens",
    "legacy_read": "personal",
    "none": None,
}

Segments = tuple[str, ...]


@dataclass(frozen=True)
class FolderRules:
    state: SettingsState
    knowledge: tuple[Segments, ...] = ()
    personal: tuple[Segments, ...] = ()
    # Casefolded, see the module docstring.
    never: tuple[Segments, ...] = ()
    lens: tuple[Segments, ...] = ()
    # Each one inside some `lens` entry (parse_settings checks).
    lens_person: tuple[Segments, ...] = ()
    # Lens L4: Echo's inbox (explicit or the default), or None when
    # there is none. A knowledge folder too: see `knowledge_rules`.
    echo_inbox: Segments | None = None
    # boards.py: bare `.md` file names at the vault's root the user opened
    # to the bot as task boards. Empty: none.
    task_boards: tuple[str, ...] = ()
    # V4: folders left out of search_library, each inside some
    # `knowledge` entry (parse_settings checks). Empty: none.
    search_exclude: tuple[Segments, ...] = ()


SETTINGS_ABSENT = FolderRules("absent")
SETTINGS_INVALID = FolderRules("invalid")


@dataclass(frozen=True)
class Resolution:
    """The effective class, and the flags `/vault` counts (never a path)."""

    note_class: NoteClass | None
    conflict: bool = False
    legacy_read: bool = False
    unknown_value: bool = False
    # Set exactly when note_class is "lens".
    lens_kind: LensKind | None = None
    # The stricter-wins result was `never` (property or folder rule).
    # Every reader but `code_class` treats it like unclassified.
    never: bool = False


def _segments(rel: str) -> Segments:
    return tuple(unicodedata.normalize("NFC", rel).split("/"))


def _folder_entry(raw: object) -> Segments | None:
    """A valid folder entry as NFC segments, or None if it is not one."""
    if not isinstance(raw, str) or not raw:
        return None
    if raw.startswith("/") or raw.endswith("/") or "\\" in raw or "\x00" in raw:
        return None
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        return None
    parts = _segments(raw)
    if any(not part or part.startswith(".") for part in parts):
        return None
    return parts


def parse_settings(data: bytes) -> FolderRules:
    """The folder rules in a settings file's bytes, or SETTINGS_INVALID."""
    if len(data) > NOTE_MAX_BYTES:
        return SETTINGS_INVALID
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return SETTINGS_INVALID
    block = frontmatter.split(data)
    if block is None:
        return SETTINGS_INVALID
    try:
        loaded = yaml.load(block.decode("utf-8"), Loader=frontmatter.StrictLoader)  # noqa: S506 - StrictLoader is a SafeLoader
    except (UnicodeDecodeError, yaml.YAMLError, frontmatter.FrontmatterError, RecursionError, ValueError):
        return SETTINGS_INVALID
    if not isinstance(loaded, dict) or not set(loaded) <= _ALLOWED_KEYS:
        return SETTINGS_INVALID
    mark = loaded.get(frontmatter.MARK_KEY)
    if not isinstance(mark, str) or mark != SETTINGS_MARK:
        return SETTINGS_INVALID
    lists: dict[str, tuple[Segments, ...]] = {}
    for key in _LIST_KEYS:
        raw = loaded.get(key, [])
        if not isinstance(raw, list):
            return SETTINGS_INVALID
        entries = []
        for item in raw:
            parts = _folder_entry(item)
            if parts is None:
                return SETTINGS_INVALID
            entries.append(parts)
        lists[key] = tuple(entries)
    boards = _task_boards(loaded.get(TASK_BOARDS_KEY, []))
    if boards is None:
        return SETTINGS_INVALID
    explicit: Segments | None = None
    if ECHO_INBOX_KEY in loaded:
        explicit = _folder_entry(loaded[ECHO_INBOX_KEY])
        if explicit is None or _inbox_conflicts(explicit, lists):
            return SETTINGS_INVALID
    # An explicit inbox is a knowledge rule for the nesting checks below.
    knowledge_rules_ = lists["knowledge_folders"] + ((explicit,) if explicit else ())
    for person in lists["lens_person_folders"]:
        if not any(_covers(lens, person) for lens in lists["lens_folders"]):
            return SETTINGS_INVALID
    for excluded in lists["search_exclude"]:
        if not any(_covers(knowledge, excluded) for knowledge in lists["knowledge_folders"]):
            return SETTINGS_INVALID
    for lens in lists["lens_folders"]:
        folded = tuple(p.casefold() for p in lens)
        if any(_covers(rule, lens) for rule in knowledge_rules_ + lists["personal_folders"]):
            return SETTINGS_INVALID
        if any(_covers(tuple(p.casefold() for p in rule), folded) for rule in lists["never_folders"]):
            return SETTINGS_INVALID
    inbox = explicit
    if inbox is None:
        default = _segments(ECHO_INBOX_DEFAULT)
        # The default never invalidates the file: a conflict only means
        # there is no inbox (module docstring).
        conflict = _inbox_conflicts(default, lists) or any(
            _covers(default, lens) for lens in lists["lens_folders"]
        )
        inbox = None if conflict else default
    return FolderRules(
        "ok",
        knowledge=lists["knowledge_folders"],
        personal=lists["personal_folders"],
        never=tuple(tuple(p.casefold() for p in parts) for parts in lists["never_folders"]),
        lens=lists["lens_folders"],
        lens_person=lists["lens_person_folders"],
        echo_inbox=inbox,
        task_boards=boards,
        search_exclude=lists["search_exclude"],
    )


def _task_boards(raw: object) -> tuple[str, ...] | None:
    """`task_boards`: a list of bare `.md` file names at the vault's root,
    or None when the value is unusable (which invalidates the file, like
    every other bad entry: a typo must not quietly open or close a board).
    A name is one NFC segment with no `/`, `\\` or leading `.`, and never
    the settings file's own. Repeats are dropped."""
    if not isinstance(raw, list) or len(raw) > TASK_BOARDS_MAX:
        return None
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            return None
        name = unicodedata.normalize("NFC", item)
        if not name.endswith(".md") or len(name) <= 3 or len(name) > 120:
            return None
        if "/" in name or "\\" in name or name.startswith(".") or any(ord(c) < 32 or ord(c) == 127 for c in name):
            return None
        if name not in out:
            out.append(name)
    return tuple(out)


def _inbox_conflicts(inbox: Segments, lists: dict[str, tuple[Segments, ...]]) -> bool:
    """An inbox under `Anchor/`, or under a lens, personal or never rule
    (never matched case-insensitively, as everywhere). A lens folder
    *inside* an explicit inbox is caught by the nesting checks, since the
    inbox joins the knowledge rules first; the default checks it itself."""
    folded = tuple(p.casefold() for p in inbox)
    if folded[0] == _ANCHOR_TOP.casefold():
        return True
    if any(_covers(rule, inbox) for rule in lists["lens_folders"] + lists["personal_folders"]):
        return True
    return any(_covers(tuple(p.casefold() for p in rule), folded) for rule in lists["never_folders"])


def knowledge_rules(rules: FolderRules) -> tuple[Segments, ...]:
    """The knowledge folder rules with Echo's inbox among them (lens L4):
    every place that resolves a folder's class, and rev. 3's folder
    creation, reads this, never `rules.knowledge` alone."""
    if rules.echo_inbox is None:
        return rules.knowledge
    return rules.knowledge + (rules.echo_inbox,)


def load_rules(root: Path) -> FolderRules:
    """Read `Anchor/settings.md` from the vault. Anything odd is invalid."""
    try:
        data = paths.read_file(root, SETTINGS_PATH)
    except (paths.Refused, OSError):
        return SETTINGS_INVALID
    if data is None:
        return SETTINGS_ABSENT
    return parse_settings(data)


def wrong_case_settings_present(root: Path) -> bool:
    """True when `Anchor/settings.md` is absent but `Anchor/` holds a
    regular file whose NFC-normalised name matches it case-insensitively
    (the production bug: `Anchor/Settings.md` on a case-sensitive Linux
    disk, written by a case-insensitive client). Only called once
    `load_rules` has already found the exact path missing.

    **Never reads the file.** Reporting `wrong_case` is diagnostic only
    -- the manifest still carries no folder rules, exactly as if nothing
    were there (module docstring: fail closed)."""
    try:
        with paths.open_root(root) as root_fd:
            dir_fd = paths.open_dir(root_fd, ["Anchor"])
            if dir_fd is None:
                return False
            try:
                for entry in os.scandir(dir_fd):
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    name = unicodedata.normalize("NFC", entry.name)
                    if name == _SETTINGS_NAME:
                        continue  # the exact name -- load_rules would have found it
                    if name.casefold() == _SETTINGS_NAME.casefold():
                        return True
                return False
            finally:
                os.close(dir_fd)
    except paths.Refused:
        return False


def is_settings_file(rel: str) -> bool:
    return unicodedata.normalize("NFC", rel) == SETTINGS_PATH


def _covers(rule: Segments, folders: Segments) -> bool:
    return len(rule) <= len(folders) and folders[: len(rule)] == rule


def _folder_class(rel: str, rules: FolderRules) -> str | None:
    folders = _segments(rel)[:-1]
    if any(_covers(rule, tuple(p.casefold() for p in folders)) for rule in rules.never):
        return "never"
    if any(_covers(rule, folders) for rule in rules.personal):
        return "personal"
    if any(_covers(rule, folders) for rule in knowledge_rules(rules)):
        return "knowledge"
    if any(_covers(rule, folders) for rule in rules.lens):
        return "lens"
    return None


def lens_kind(rel: str, rules: FolderRules) -> LensKind:
    """`person` under a `lens_person_folders` rule, else `concept`.

    Only meaningful for a note whose effective class is already lens;
    matched exactly like the readable classes' folder rules.
    """
    folders = _segments(rel)[:-1]
    if any(_covers(rule, folders) for rule in rules.lens_person):
        return "person"
    return "concept"


def searchable(rel: str, rules: FolderRules) -> bool:
    """False for a note under a `search_exclude` folder (module
    docstring), matched exactly like the readable classes' rules."""
    folders = _segments(rel)[:-1]
    return not any(_covers(rule, folders) for rule in rules.search_exclude)


def effective_class(rel: str, mark: NoteMark, rules: FolderRules) -> Resolution:
    """Combine the note's mark and the folder rules; the stricter wins.

    `conflict` counts only a property *looser* than its folder (a
    `knowledge` note in a personal folder, or an `anchor: lens` note in
    a knowledge folder): that is the case where the user's own word was
    not followed. A stricter property, such as
    `anchor: never` inside a knowledge folder, is a deliberate
    tightening and is not counted (docs/decisions.md).
    """
    if rules.state == "invalid":
        return Resolution(None)
    if mark == "unknown":
        return Resolution(None, unknown_value=True)
    legacy = mark == "legacy_read"
    wanted = _PROPERTY_CLASS[mark]
    folder = _folder_class(rel, rules)
    conflict = wanted is not None and folder is not None and _RANK[wanted] < _RANK[folder]
    candidates = [c for c in (wanted, folder) if c is not None]
    if not candidates:
        return Resolution(None, legacy_read=legacy)
    strictest = max(candidates, key=_RANK.__getitem__)
    if strictest == "never":
        return Resolution(None, conflict=conflict, legacy_read=legacy, never=True)
    kind = lens_kind(rel, rules) if strictest == "lens" else None
    return Resolution(strictest, conflict=conflict, legacy_read=legacy, lens_kind=kind)  # type: ignore[arg-type]


def is_anchor_path(rel: str) -> bool:
    """`Anchor` or anything under it, compared case-insensitively after
    NFC: on a case-insensitive disk `anchor/Memory` is the same folder."""
    return _segments(rel)[0].casefold() == _ANCHOR_TOP.casefold()


def code_class(rel: str, data: bytes, rules: FolderRules) -> CodeClass | None:
    """What a code route may serve (anchor-code-window-plan.md section 3.3):
    the note's class, `none` for an unclassified one, or None when the
    note stays closed. The one decision both code routes make.

    Closed: not `.md`; a dot segment; `Anchor/` in any case (the
    settings file with it); larger than CODE_FILE_MAX_BYTES; not UTF-8;
    an `anchor:` value vaultd cannot read (it might be a mistyped
    `never`, so it fails closed, as everywhere); effective class
    `never`, by property or folder rule, stricter wins. An invalid
    settings file closes everything; the routes answer 409 before they
    get here (code.py).

    The caller must have reached `data` through paths.py's O_NOFOLLOW
    walk: no symlink is ever followed to get here.
    """
    if not rel.endswith(".md") or paths.has_dot_segment(rel) or is_anchor_path(rel):
        return None
    if rules.state == "invalid" or len(data) > CODE_FILE_MAX_BYTES:
        return None
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    mark = frontmatter.note_mark(data)
    if mark == "unknown":
        return None
    resolved = effective_class(rel, mark, rules)
    if resolved.never:
        return None
    return resolved.note_class or CODE_UNCLASSIFIED
