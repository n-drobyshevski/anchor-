"""Echo's one edit of a lens note: a line in its «## Связи» footer.

`POST /v1/echo/links` (api.py), dark unless `VAULT_LENS_LINKS` is on.
When the user taps «применить» under a garden `link` gap and then
«Да, записать», the bot asks for one line in each of the two lens
notes' footers -- `- [[Other]] — reason` -- so the two notes link each
other. This is the only route that changes a lens note for Echo: it
cannot replace a body, add a heading anywhere but the footer, or touch
any other note. Every check below runs inside the store's single lock
and before a byte is written:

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
5. **The footer is the one prune.py owns.** Its heading comes from
   `Anchor/graph.md` (`footer_heading`, default `## Связи`); a config
   that does not parse is `graph_config_invalid`.
6. **A note that already links the other is left alone.** Links are
   read exactly as prune.py reads them (body and footer; asides, code
   and embeds are not links) and resolved as graph.py resolves them.
   Both already linked: nothing to write, and no changeset is spent.
7. **The link resolves to the other note.** `[[Stem]]` when the bare
   name resolves there from this note, else `[[folder/Stem]]`, else
   `link_unresolvable`. A name holding `[ ] | # ^` cannot be written
   as a link (`title_unlinkable`).
8. **The edit.** The line goes after the footer's last non-blank line,
   with the file's own line ending; a note without the heading gets a
   blank line, the heading and the line at its end. Every other byte is
   unchanged, and the line's item is never prune.py's "exactly one
   link" (a check, whatever the configured separator), so pruning never
   removes it.
9. **Provenance.** `anchor_edited_by: echo` (provenance.py), then the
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
    """Whether `src` already links `dst`, from its body or its footer."""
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


def add_footer_line(data: bytes, line: str, heading: str) -> bytes:
    """`data` with `line` added to the footer under `heading` (module
    docstring, item 8). Bytes outside the inserted text are unchanged;
    the frontmatter is not touched here."""
    fm_len = len(data) - len(frontmatter.body(data))
    head, text = data[:fm_len], frontmatter.body(data).decode("utf-8")
    eol = _line_ending(data.decode("utf-8"))
    span = prune._footer_span(text, heading)  # noqa: SLF001
    if span is None:
        new_text = text
        if new_text and not new_text.endswith("\n"):
            new_text += eol
        if new_text:
            new_text += eol
        new_text += heading + eol + line + eol
        return head + new_text.encode("utf-8")
    start, end = span
    footer_lines = text[start:end].splitlines(keepends=True)
    # The last non-blank line of the footer; the heading itself at least.
    last = max(i for i, item in enumerate(footer_lines) if i == 0 or item.strip())
    insert_at = start + sum(len(item) for item in footer_lines[: last + 1])
    before = text[:insert_at]
    if not before.endswith("\n"):
        before += eol
    new_text = before + line + eol + text[insert_at:]
    return head + new_text.encode("utf-8")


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
    Refused, Missing or Conflict."""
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
    try:
        cfg = prune.parse_config(paths.read_file(root, prune.CONFIG_PATH))
    except (paths.Refused, prune.ConfigError):
        raise Refused("graph_config_invalid") from None
    index = _index(root, rules)
    edits: list[NoteEdit] = []
    for src, dst, expected in ((a, b, a_sha), (b, a, b_sha)):
        if _links_to(src, data[src], dst, index):
            continue
        line = f"- {link_text(src, dst, index)}{DASH}{reason}"
        # Never prune.py's "exactly one link", whatever the separator.
        items = prune._parse_items([cfg.heading + "\n", line + "\n"], cfg.separator)  # noqa: SLF001
        if any(item.simple_target is not None for item in items):
            raise Refused("reason_bad")
        new = add_footer_line(data[src], line, cfg.heading)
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
    """Settle one pending footer-line record (module docstring). Puts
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
