"""Echo's one edit of a lens note: a sentence that links it to another.

`POST /v1/echo/links` (api.py), dark unless `VAULT_LENS_LINKS` is on.
When the user taps «применить» under a garden `link` gap and then
«Да, записать», the bot asks for one sentence in each of the two lens
notes -- `[[Other]] — reason` -- so the two notes link each other. Where
it goes follows the vault's link grammar (anchor-vault-org-plan.md
section 1.4, the owner's decision in docs/decisions.md, «Применить»
follows the link grammar): a link inside a sentence that says why, at
most two links out of the note's domain under `## Мостики`, and no
«Связи» footer listing links without context. This is the only route
that changes a lens note for Echo: it cannot replace a body, add a
heading but `## Мостики`, or touch any other note. Every check below
runs inside the store's single lock and before a byte is written:

1. **The body's shape** (api.py): exactly two notes, each `{path,
   if_sha256}`, two different paths, a reason and a changeset id.
2. **Each path is a lens note that exists.** `.md`, no dot segment,
   nothing under `Anchor/` in any case, no symlink on the way, at most
   NOTE_MAX_BYTES, UTF-8, and its effective class (classes.py, stricter
   wins) is `lens`: a knowledge, personal, unclassified or `never` note
   is `not_lens`. A settings file that does not parse is
   `settings_invalid`. A missing file is `Missing` (404).
3. **Compare-and-swap on both.** Each file's bytes still hash to the
   `if_sha256` the bot read when it made the line (`vault_file`'s
   `disk_sha256`); otherwise `Conflict` (412) for the whole request.
4. **The reason is one plain line.** Stripped, 1 to
   LINK_REASON_MAX_CHARS characters, no control character, none of
   `[ ] | # ^ < > \\``, no `%%`, and not starting with `-`, `>` or
   `*`: it can never open a link, an embed, a tag, a block id, HTML,
   code, a comment or a list of its own. Anything else is `reason_bad`.
5. **A note that already links the other is left alone.** Links are
   read from the whole body, as prune.py reads them (asides, code and
   embeds are not links): the text, `## Мостики`, and an old «Связи»
   footer alike, so a line Echo wrote there before still counts. They
   are resolved as graph.py resolves them. Both already linked: nothing
   to write, and no changeset is spent.
6. **The link resolves to the other note.** `[[Stem]]` when the bare
   name resolves there from this note, else `[[folder/Stem]]`, else
   `link_unresolvable`. A name holding `[ ] | # ^` cannot be written
   as a link (`title_unlinkable`).
7. **Placement** (`placement`), from each note's own frontmatter
   (`frontmatter.note_meta`'s `domain`): when both notes have a domain
   and the two differ, the link leaves the domain and goes under
   `## Мостики` (BRIDGES); otherwise -- the same domain, or either
   without one -- it stays in the text (BODY). `domain2` never makes two
   notes "the same".
8. **«Мостики» holds two at most.** With BRIDGES, a note that would get
   the line and already holds `BRIDGES_MAX` or more links under its
   `## Мостики` is `bridges_full`, for the whole request: nothing is
   written and no changeset is spent. This one refusal is a rule, not
   a safety check: api.py answers it with its code (409
   `{"error": "bridges_full"}`, no path, no content) so the bot can say
   why; every other refusal stays the bare 403.
9. **The edit** (`add_to_body`, `add_to_bridges`). BODY: `[[Other]] —
   reason` as a paragraph of its own -- a blank line before it -- at the
   end of the note's text: before its trailing `## Мостики` / old
   «Связи» sections when it ends with them, else before a `## Мостики`
   section further up, else at the very end. BRIDGES: `- [[Other]] —
   reason` after the last non-blank line of the note's `## Мостики`
   section; a note without one gets a blank line, the heading and the
   item at its end. Headings inside fenced code (prune.py's fences)
   are not headings here, so nothing is written into a code block. The
   file's own line ending is kept, every other byte is unchanged, and
   `## Связи` is never written.
10. **Pruning never removes it.** prune.py's footer is the last line
   equal to `Anchor/graph.md`'s `footer_heading` (default `## Связи`)
   up to the next heading, its items split by `separator`. That file is
   read here, read-only; one that does not parse (or a symlink) is
   `graph_config_invalid`, since where the footer is cannot be known. A
   BODY paragraph treats that heading like the old «Связи»: it goes
   before a trailing one, and never inside the footer's span (before
   its heading when it would land there), so the text never grows a
   link-list footer. Then, under that heading and separator, the
   edited note may hold no footer item that is "exactly one link"
   (prune.py's only removable kind) beyond the ones it held before;
   otherwise `reason_bad` -- for example a «Мостики» item when
   `footer_heading` is `## Мостики` and `separator` is ` — `.
11. **Provenance.** `anchor_edited_by: echo` (provenance.py), then the
   result is checked again: the frontmatter still parses to the same
   mark, the class is still `lens`, the size is still within
   NOTE_MAX_BYTES (`bad_frontmatter` / `too_large` otherwise).

`perform` writes both files with compare-and-swap; if the second write
fails, the first is put back and the request is a `Conflict`: either
both notes change or neither. The bot records nothing as written
unless vaultd answered.

**The record comes first.** Before either write, api.py records the
changeset as `pending` (undo.py's `begin_lens_link`): both pre-images
and the hashes the notes will have. Only after both writes does it
commit the record. A pending record is a journal: if the process dies
between the two writes, or between the writes and the commit, or the
commit itself fails, `recover` puts back every note that still holds
what was written (compare-and-swap on that hash) and drops the record,
so the bot's retry with the same changeset and the same hashes plans
and writes both again, and nothing of Echo's is ever in a lens note
without a record. Boot runs it for every pending record (`recover_all`),
and the route runs it on a retry that finds one. A note the user
changed since (neither the written hash nor the pre-image's) cannot be
put back: the record keeps that note alone and is committed, so
`/lens undo` still sees it and refuses it by compare-and-swap. The changeset is Echo's (`writer: echo`,
`purpose: lens_link`, undo.py), with its own daily cap, so
`/v1/undo?writer=echo` takes both lines back, each file under its own
compare-and-swap.

Nothing here logs a path, a title or the reason; api.py logs counts.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from vaultd import classes, frontmatter, graph, links, paths, provenance, prune
from vaultd.config import LINK_REASON_MAX_CHARS, NOTE_MAX_BYTES
from vaultd.knowledge import Refused
from vaultd.store import Conflict, Missing, Store, sha256
from vaultd.undo import UndoStore

# What a reason may not hold (module docstring, item 4).
_REASON_FORBIDDEN = re.compile(r"[\[\]|#^<>`\x00-\x1f\x7f]|%%")
_REASON_LEADING = ("-", ">", "*")
# What a note's name may not hold to be written as a wikilink.
_UNLINKABLE = re.compile(r"[\[\]|#^]")
DASH = " — "

# Placement (module docstring, item 7).
BODY = "body"
BRIDGES = "bridges"
BRIDGES_HEADING = "## Мостики"
# The section the old footer line went to: never written any more, but
# a body paragraph goes before it when a note still ends with one.
OLD_FOOTER_HEADING = "## Связи"
# anchor-vault-org-plan.md section 1.4: at most two links leave a note's
# domain, under «Мостики».
BRIDGES_MAX = 2
# The one refusal api.py answers with its code (module docstring, item 8).
BRIDGES_FULL = "bridges_full"
_HEADING = re.compile(r"^#{1,6}\s")


@dataclass(frozen=True)
class NoteEdit:
    """One note to write: its path, the bytes read (the pre-image), the
    hash the caller expected, and the stamped bytes to write."""

    rel: str
    pre_image: bytes
    if_sha256: str
    data: bytes


def check_reason(raw: str) -> str:
    """The reason, stripped, or Refused("reason_bad")."""
    reason = raw.strip()
    if not 1 <= len(reason) <= LINK_REASON_MAX_CHARS:
        raise Refused("reason_bad")
    if _REASON_FORBIDDEN.search(reason) or reason.startswith(_REASON_LEADING):
        raise Refused("reason_bad")
    return reason


def _check_path(rel: str) -> None:
    if not rel.endswith(".md"):
        raise Refused("not_md")
    if paths.has_dot_segment(rel):
        raise Refused("dot_segment")
    if classes.is_anchor_path(rel):
        raise Refused("anchor_path")


def _read_lens(root: Path, rel: str, rules: classes.FolderRules) -> bytes:
    _check_path(rel)
    try:
        data = paths.read_file(root, rel)
    except paths.Refused:
        raise Refused("symlink") from None
    if data is None:
        raise Missing
    if len(data) > NOTE_MAX_BYTES:
        raise Refused("too_large")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("bad_utf8") from None
    if classes.effective_class(rel, frontmatter.note_mark(data), rules).note_class != "lens":
        raise Refused("not_lens")
    return data


def _index(root: Path, rules: classes.FolderRules) -> graph._Index:
    """Every note by basename, visible or not, as graph.py and prune.py
    build it, so a link resolves here exactly as it does there."""
    index = graph._Index()  # noqa: SLF001 - same package
    for rel, _data in links.iter_notes(root):
        index.add(rel)
    if rules.state == "ok":
        index.add(classes.SETTINGS_PATH)
    return index


def _resolves(src: str, target: str, index: graph._Index) -> str | None:
    found = graph._candidates(target, index)  # noqa: SLF001
    return graph._pick(src, found) if found else None  # noqa: SLF001


def _links_to(src: str, data: bytes, dst: str, index: graph._Index) -> bool:
    """Whether `src` already links `dst` from anywhere in its body: the
    text, `## Мостики`, or an old «Связи» footer."""
    text = frontmatter.body(data).decode("utf-8")
    return any(_resolves(src, t, index) == dst for t in prune._targets(text))  # noqa: SLF001


def link_text(src: str, dst: str, index: graph._Index) -> str:
    """`[[Stem]]` or `[[folder/Stem]]` that resolves from `src` to `dst`."""
    stem = links.basename(dst)
    if _UNLINKABLE.search(stem):
        raise Refused("title_unlinkable")
    if _resolves(src, stem, index) == dst:
        return f"[[{stem}]]"
    nfc = unicodedata.normalize("NFC", dst)
    by_path = nfc[: -len(".md")]
    if _UNLINKABLE.search(by_path):
        raise Refused("title_unlinkable")
    if _resolves(src, by_path, index) == dst:
        return f"[[{by_path}]]"
    raise Refused("link_unresolvable")


def _line_ending(text: str) -> str:
    first = text.find("\n")
    if first > 0 and text[first - 1] == "\r":
        return "\r\n"
    return "\n"


def placement(a: bytes, b: bytes) -> str:
    """BRIDGES when both notes have a `domain` and the two differ, else
    BODY (module docstring, item 7). Only `domain` is compared."""
    left, right = frontmatter.note_meta(a).domain, frontmatter.note_meta(b).domain
    return BRIDGES if left is not None and right is not None and left != right else BODY


def _same_heading(line: str, heading: str) -> bool:
    return line.rstrip("\r\n").strip().casefold() == heading.casefold()


def _sections(text: str) -> list[tuple[str, int, int]]:
    """Every heading of `text`: (the heading line, stripped; where it
    starts; where its section ends -- the next heading, or the end). A
    `#` line inside fenced code is not a heading: the fences are the
    ones prune.py strips before it reads links (module docstring,
    item 9)."""
    fenced = [(m.start(), m.end()) for m in prune._FENCE.finditer(text)]  # noqa: SLF001
    lines = text.splitlines(keepends=True)
    starts, pos = [], 0
    for line in lines:
        in_code = any(start <= pos < end for start, end in fenced)
        if not in_code and _HEADING.match(line):
            starts.append((line.rstrip("\r\n").strip(), pos))
        pos += len(line)
    out = []
    for i, (heading, start) in enumerate(starts):
        end = starts[i + 1][1] if i + 1 < len(starts) else len(text)
        out.append((heading, start, end))
    return out


def _bridges(text: str) -> list[tuple[int, int]]:
    """The `## Мостики` sections of `text`, as (start, end)."""
    return [(start, end) for heading, start, end in _sections(text) if _same_heading(heading, BRIDGES_HEADING)]


def bridges_count(data: bytes) -> int:
    """How many links a note holds under `## Мостики` (every such
    section; asides, code and embeds are not links)."""
    text = frontmatter.body(data).decode("utf-8")
    return sum(len(prune._targets(text[start:end])) for start, end in _bridges(text))  # noqa: SLF001


def _split(data: bytes) -> tuple[bytes, str, str]:
    """(the frontmatter's bytes, the body as text, the file's line ending)."""
    body = frontmatter.body(data)
    return data[: len(data) - len(body)], body.decode("utf-8"), _line_ending(data.decode("utf-8"))


def _ends_blank(text: str) -> bool:
    """Whether `text` (which ends with a newline) ends with a blank line."""
    lines = text.splitlines()
    return not lines or not lines[-1].strip()


def add_to_body(data: bytes, sentence: str, footer_heading: str = prune.DEFAULT_HEADING) -> bytes:
    """`data` with `sentence` as its own paragraph at the end of the
    note's text (module docstring, items 9 and 10): never inside the
    footer prune.py reads under `footer_heading`. Bytes outside the
    inserted text are unchanged; the frontmatter is not touched here."""
    head, text, eol = _split(data)
    sections = _sections(text)
    at = len(text)
    # The note's trailing link sections: `## Мостики`, an old footer
    # and prune.py's footer, whatever graph.md calls it.
    trailing = (BRIDGES_HEADING, OLD_FOOTER_HEADING, footer_heading)
    for heading, start, _end in reversed(sections):
        if not any(_same_heading(heading, name) for name in trailing):
            break
        at = start
    if at == len(text):
        bridges = _bridges(text)
        if bridges:
            at = bridges[0][0]
    # Never inside prune.py's footer, as prune.py finds it: before its
    # heading instead.
    span = prune._footer_span(text, footer_heading)  # noqa: SLF001
    if span is not None and span[0] < at <= span[1]:
        at = span[0]
    before, after = text[:at], text[at:]
    if before and not before.endswith("\n"):
        before += eol
    if before and not _ends_blank(before):
        before += eol
    new_text = before + sentence + eol + (eol if after else "") + after
    return head + new_text.encode("utf-8")


def add_to_bridges(data: bytes, item: str) -> bytes:
    """`data` with `item` added to its `## Мостики` section, created at
    the end when missing (module docstring, item 9). Bytes outside the
    inserted text are unchanged; the frontmatter is not touched here."""
    head, text, eol = _split(data)
    bridges = _bridges(text)
    if not bridges:
        new_text = text
        if new_text and not new_text.endswith("\n"):
            new_text += eol
        if new_text:
            new_text += eol
        new_text += BRIDGES_HEADING + eol + item + eol
        return head + new_text.encode("utf-8")
    start, end = bridges[0]
    section = text[start:end].splitlines(keepends=True)
    # The last non-blank line of the section; the heading itself at least.
    last = max(i for i, line in enumerate(section) if i == 0 or line.strip())
    insert_at = start + sum(len(line) for line in section[: last + 1])
    before = text[:insert_at]
    if not before.endswith("\n"):
        before += eol
    new_text = before + item + eol + text[insert_at:]
    return head + new_text.encode("utf-8")


def _graph_config(root: Path) -> prune.Config:
    """prune.py's footer config (`Anchor/graph.md`), read-only, or
    Refused("graph_config_invalid") (module docstring, item 10)."""
    try:
        return prune.parse_config(paths.read_file(root, prune.CONFIG_PATH))
    except (paths.Refused, prune.ConfigError):
        raise Refused("graph_config_invalid") from None


def prunable(old: bytes, new: bytes, cfg: prune.Config) -> bool:
    """Whether `new` holds a footer item prune.py could remove ("exactly
    one link", under `cfg`'s heading and separator) that `old` did not:
    the edit would make Echo's line, or one it moved, prunable."""

    def simple(data: bytes) -> Counter:
        note = prune.parse_note("", data, cfg.heading, cfg.separator)
        return Counter(item.text.strip() for item in note.items if item.simple_target is not None)

    return bool(simple(new) - simple(old))


def plan(
    store: Store,
    notes: list[tuple[str, str]],
    reason: str,
    *,
    now: Callable[[], str],
) -> list[NoteEdit]:
    """Every check, in order, with nothing written (module docstring).
    `notes` is `[(path, if_sha256), (path, if_sha256)]`. Returns the
    edits, empty when both notes already link each other. Raises
    Refused (`bridges_full` among them), Missing or Conflict."""
    root = store.vault_path
    (a, a_sha), (b, b_sha) = notes
    if unicodedata.normalize("NFC", a).casefold() == unicodedata.normalize("NFC", b).casefold():
        raise Refused("same_note")
    rules = classes.load_rules(root)
    if rules.state == "invalid":
        raise Refused("settings_invalid")
    data = {a: _read_lens(root, a, rules), b: _read_lens(root, b, rules)}
    for rel, expected in ((a, a_sha), (b, b_sha)):
        if sha256(data[rel]) != expected:
            raise Conflict
    reason = check_reason(reason)
    cfg = _graph_config(root)
    index = _index(root, rules)
    where = placement(data[a], data[b])
    todo = [
        (src, dst, expected)
        for src, dst, expected in ((a, b, a_sha), (b, a, b_sha))
        if not _links_to(src, data[src], dst, index)
    ]
    if where == BRIDGES and any(bridges_count(data[src]) >= BRIDGES_MAX for src, _d, _e in todo):
        raise Refused("bridges_full")
    edits: list[NoteEdit] = []
    for src, dst, expected in todo:
        sentence = f"{link_text(src, dst, index)}{DASH}{reason}"
        if where == BRIDGES:
            new = add_to_bridges(data[src], f"- {sentence}")
        else:
            new = add_to_body(data[src], sentence, cfg.heading)
        # Never prune.py's "exactly one link", whatever graph.md says.
        if prunable(data[src], new, cfg):
            raise Refused("reason_bad")
        stamped = provenance.apply(new, now(), by="echo")
        if len(stamped) > NOTE_MAX_BYTES:
            raise Refused("too_large")
        mark = frontmatter.note_mark(stamped)
        if mark == "unknown" or mark != frontmatter.note_mark(data[src]):
            raise Refused("bad_frontmatter")
        if classes.effective_class(src, mark, rules).note_class != "lens":
            raise Refused("bad_frontmatter")
        edits.append(NoteEdit(src, data[src], expected, stamped))
    return edits


def perform(store: Store, edits: list[NoteEdit]) -> list[tuple[str, bytes, str]]:
    """Write every edit with compare-and-swap. Returns, per file, (rel,
    pre-image, written sha256). If a write fails, the files already
    written are put back and the request is a Conflict: both or
    neither."""
    written: list[tuple[str, bytes, str]] = []
    for edit in edits:
        try:
            sha = store.put_unchecked(edit.rel, edit.data, edit.if_sha256)
        except (Conflict, Missing, paths.Refused):
            prune._rollback(store, written)  # noqa: SLF001
            raise Conflict from None
        except OSError:
            prune._rollback(store, written)  # noqa: SLF001
            raise
        written.append((edit.rel, edit.pre_image, sha))
    return written


def recover(store: Store, undo_store: UndoStore, changeset_id: str) -> bool:
    """Settle one pending link-sentence record (module docstring). Puts
    back, newest first, every note that still holds what was written;
    a note still at its pre-image was never written. True when nothing
    is left (the record is dropped), False when a note changed since
    could be neither confirmed nor put back (the record keeps it, and
    is committed). Raises OSError, leaving the record pending."""
    unresolved: list[str] = []
    for entry in reversed(undo_store.files_of(changeset_id)):
        try:
            current = paths.read_file(store.vault_path, entry.path)
        except paths.Refused:
            current = None
        if current is None:
            continue  # gone, and the line with it
        now = sha256(current)
        if entry.pre_image is not None and now == sha256(entry.pre_image):
            continue
        if now == entry.written_sha256 and entry.pre_image is not None:
            try:
                store.put_unchecked(entry.path, entry.pre_image, entry.written_sha256)
                continue
            except (Conflict, Missing, paths.Refused):
                pass
        unresolved.append(entry.path)
    if not unresolved:
        undo_store.drop(changeset_id)
        return True
    undo_store.commit_lens_link(changeset_id, keep=unresolved)
    return False


def recover_all(store: Store, undo_store: UndoStore) -> int:
    """Boot: `recover` every record still pending. Returns how many were
    settled; one that fails with OSError stays pending, for the route's
    retry to settle."""
    settled = 0
    for changeset_id in undo_store.pending_ids():
        try:
            recover(store, undo_store, changeset_id)
        except OSError:
            continue
        settled += 1
    return settled
