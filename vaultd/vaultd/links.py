"""Obsidian-style wikilinks, resolved by basename (write-plan section 4, "Rename and backlinks").

Obsidian links a note by its **basename**, not its full path: `[[Old]]`
finds `Old.md` wherever it lives, and links break silently if two notes
share a basename -- which is exactly why an ambiguous basename refuses
a rename rather than guessing. The four forms this module knows:
`[[old]]`, `[[old|label]]`, `[[old#heading]]` and `![[old]]` (an
embed). A `[[folder/old]]` path form is also recognised, by resolving
its own basename the same way a plain `[[old]]` resolves to `old.md`;
this is "resolve reasonably" from the plan, not full Obsidian path
resolution (a relative link from a different subtree, or a link that
already carries an unambiguous path, is matched on basename alone, and
the folder prefix is dropped when the link is rewritten).

**Markdown links, for a rename only.** Obsidian also writes internal
links as `[label](Old.md)`, spaces as `%20` or the whole destination in
`<...>`, when the vault's "Use [[Wikilinks]]" is off or a note was
pasted in. `rewrite` retargets those too; `targets`, and so the graph,
still reads wikilinks only. Only a destination ending in `.md` counts
(what Obsidian itself writes), and one with a URL scheme never does. A
destination that named a folder gets the note's new path from the
vault's root, a bare one the new bare name.

**Canvas and Base files** are never written. `stale_references` counts
those that a rename leaves naming the old note, so whoever asked for it
can be told to fix them by hand.

This module never returns a personal note's content to a caller; it is
used inside vaultd's rename planning (knowledge.py), which reads every
note's bytes solely to search for links and to compute its class, and
by the graph (graph.py, lens plan section 4), which parses links only
out of knowledge and lens notes. Both stay in process.
"""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Collection, Iterator
from urllib.parse import unquote

from vaultd import classes

_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK

# ![[target]] | [[target#heading|label]], heading and label both optional,
# label (if any) always last. The interior is parsed by hand below so that
# a `#` or `|` inside a heading/label round-trips untouched.
_LINK_RE = re.compile(r"(?P<bang>!)?\[\[(?P<inner>[^\[\]]+)\]\]")

# The `](destination "title")` half of a Markdown link or embed; the label
# before it is never touched, so it is not parsed. A bare destination may
# hold balanced parentheses, one level deep.
_MD_LINK_RE = re.compile(
    r"(?P<open>\]\([ \t]*)"
    r"(?P<dest><[^<>\n]*>|[^\s<>()]+(?:\([^\s<>()]*\)[^\s<>()]*)*)"
    r"(?P<close>(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'))?[ \t]*\))"
)
_URL_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:|//")
# What would end or change a destination if written raw. Everything else,
# Cyrillic included, stays readable, the way Obsidian writes it.
_MD_ESCAPE_RE = re.compile(r"[\s%()<>#?\\]")
_MD_ANGLE_ESCAPE_RE = re.compile(r"[%<>#?\\\n]")


def basename(rel: str) -> str:
    """The note's link-target name: the last path segment, minus `.md`, NFC."""
    nfc = unicodedata.normalize("NFC", rel)
    tail = nfc.rsplit("/", 1)[-1]
    if tail.endswith(".md"):
        tail = tail[:-3]
    return tail


def _target_basename(target: str) -> str:
    t = target.strip()
    if t.endswith(".md"):
        t = t[:-3]
    if "/" in t:
        t = t.rsplit("/", 1)[-1]
    return unicodedata.normalize("NFC", t)


def _parse_inner(inner: str) -> tuple[str, str | None, str | None, str]:
    """(target, heading, label, separator), each exactly as written between the brackets.

    Inside a Markdown table Obsidian writes the label separator as `\\|`
    (`[[Name\\|label]]`), so the pipe does not end the cell. The
    backslash belongs to the separator, not to the target: `Name\\`
    would resolve to no note, and the graph would report an existing
    hidden note as `unresolved`, by name. `rewrite` puts the separator
    back as it was written.
    """
    if "|" in inner:
        head, label = inner.split("|", 1)
        separator = "|"
        if head.endswith("\\"):
            head, separator = head[:-1], "\\|"
    else:
        head, label, separator = inner, None, "|"
    if "#" in head:
        target, heading = head.split("#", 1)
    else:
        target, heading = head, None
    return target, heading, label, separator


def target_basename(target: str) -> str:
    """The basename a link target resolves by: folder prefix and `.md` dropped, NFC."""
    return _target_basename(target)


def targets(text: str) -> Iterator[str]:
    """Every wikilink's target in `text`, as written (heading and label dropped).

    The same regex and interior parse `rewrite` uses, so the graph and a
    rename always agree on what counts as a link. Embeds are included;
    a same-note `[[#heading]]` has an empty target and is skipped.
    """
    for match in _LINK_RE.finditer(text):
        target, _heading, _label, _separator = _parse_inner(match.group("inner"))
        if target.strip():
            yield target


def same_basename(a: str, b: str) -> bool:
    """Whether two basenames name the same note, ignoring case as Obsidian
    (and graph.py's resolution) does."""
    return unicodedata.normalize("NFC", a).casefold() == unicodedata.normalize("NFC", b).casefold()


def _percent(match: re.Match) -> str:
    return "".join(f"%{byte:02X}" for byte in match.group(0).encode("utf-8"))


def _rewrite_md_dest(dest: str, old_basename: str, new_rel: str) -> str | None:
    """A Markdown link's destination, retargeted to `new_rel`; None if it
    does not name `old_basename`."""
    angle = dest.startswith("<")
    inner = dest[1:-1] if angle else dest
    path, hash_, heading = inner.partition("#")
    if _URL_SCHEME_RE.match(path):
        return None
    decoded = unquote(path).strip()
    if not decoded.casefold().endswith(".md") or not same_basename(basename(decoded[:-3]), old_basename):
        return None
    target = new_rel if "/" in decoded else new_rel.rsplit("/", 1)[-1]
    escaped = (_MD_ANGLE_ESCAPE_RE if angle else _MD_ESCAPE_RE).sub(_percent, target)
    out = escaped + hash_ + heading
    return f"<{out}>" if angle else out


def rewrite(data: bytes, old_basename: str, new_rel: str) -> tuple[str, int]:
    """Retarget every link to `old_basename` at the note `new_rel`.

    A wikilink keeps its `|label` and `#heading`, a Markdown link its
    label, heading and title (module docstring).

    A link matches ignoring case (`[[foo]]` finds `Foo.md`), the way
    Obsidian and the graph resolve it; rename planning refuses when two
    notes share a basename up to case, so this never retargets a link
    that meant another note. Returns the rewritten text (decoded;
    callers re-encode) and how many links were changed. Raises UnicodeDecodeError if `data` is not UTF-8 --
    callers treat that as "does not link here", since a non-UTF-8 note
    cannot hold a wikilink vaultd can read.
    """
    text = data.decode("utf-8")
    new_basename = basename(new_rel)
    count = 0

    def repl(match: re.Match) -> str:
        nonlocal count
        target, heading, label, separator = _parse_inner(match.group("inner"))
        if not same_basename(_target_basename(target), old_basename):
            return match.group(0)
        count += 1
        inner = new_basename
        if heading is not None:
            inner += "#" + heading
        if label is not None:
            inner += separator + label
        bang = match.group("bang") or ""
        return f"{bang}[[{inner}]]"

    def repl_md(match: re.Match) -> str:
        nonlocal count
        dest = _rewrite_md_dest(match.group("dest"), old_basename, new_rel)
        if dest is None:
            return match.group(0)
        count += 1
        return match.group("open") + dest + match.group("close")

    text = _LINK_RE.sub(repl, text)
    return _MD_LINK_RE.sub(repl_md, text), count


# -- Canvas and Base files: counted, never written ---------------------------


def _same_path(a: str, b: str) -> bool:
    return unicodedata.normalize("NFC", a).casefold() == unicodedata.normalize("NFC", b).casefold()


def _text_goes_stale(text: str, old_rel: str, new_rel: str) -> bool:
    """Whether a rename would have had to change a link in `text`. A move
    that keeps the name leaves a bare `[[Old]]` working, so it is not one."""
    try:
        return rewrite(text.encode("utf-8"), basename(old_rel), new_rel)[0] != text
    except UnicodeEncodeError:  # a lone surrogate out of a JSON escape
        return False


def _canvas_goes_stale(data: bytes, old_rel: str, new_rel: str) -> bool:
    """A canvas names a note by its full path in a `file` node, or links
    it from a `text` node. One that is not the JSON Obsidian expects does
    not open there either, and counts as naming nothing."""
    try:
        canvas = json.loads(data)
    except (ValueError, RecursionError):
        return False
    nodes = canvas.get("nodes") if isinstance(canvas, dict) else None
    for node in nodes if isinstance(nodes, list) else []:
        if not isinstance(node, dict):
            continue
        file, text = node.get("file"), node.get("text")
        if isinstance(file, str) and _same_path(file, old_rel):
            return True
        if isinstance(text, str) and _text_goes_stale(text, old_rel, new_rel):
            return True
    return False


def _base_goes_stale(data: bytes, old_rel: str, new_rel: str) -> bool:
    """A Base names a note inside filter and formula strings
    (`file.hasLink("Old")`, `link("Library/Old.md")`) or as a wikilink.
    Read as text, not evaluated: any quoted string that is the old name
    or path counts, so a Base that only shows the name as a heading is
    counted too. One check too many costs the user a look; one missed
    leaves a view quietly empty."""
    try:
        text = unicodedata.normalize("NFC", data.decode("utf-8"))
    except UnicodeDecodeError:
        return False
    if _text_goes_stale(text, old_rel, new_rel):
        return True
    if same_basename(basename(old_rel), basename(new_rel)):  # a move: only the path goes stale
        name = re.escape(unicodedata.normalize("NFC", old_rel)[: -len(".md")])
    else:
        name = r"(?:[^\"'\n]*/)?" + re.escape(basename(old_rel))
    quoted = re.compile(rf"[\"']{name}(?:\.md)?(?:#[^\"'\n]*)?\\?[\"']", re.IGNORECASE)
    return quoted.search(text) is not None


_REFERENCE_CHECKS = {".canvas": _canvas_goes_stale, ".base": _base_goes_stale}


def stale_references(root: Path, old_rel: str, new_rel: str) -> int:
    """How many Canvas and Base files name `old_rel` and will not follow
    it to `new_rel`. The whole vault is read, as for backlinks, and like
    the graph's `outside` edges the answer is a count: never which file,
    where it is, or what it holds."""
    return sum(
        _REFERENCE_CHECKS[os.path.splitext(rel)[1]](data, old_rel, new_rel)
        for rel, data in _walk(root, "", tuple(_REFERENCE_CHECKS))
    )


def iter_notes(root: Path, names: Collection[str] | None = None) -> Iterator[tuple[str, bytes]]:
    """Every `.md` file's (rel path, bytes) in the whole vault, `Anchor/` included.

    With `names` (casefolded basenames), only the notes so named are
    opened and yielded.

    Rename must refuse when ANY non-knowledge file links to the note
    being renamed, and the write-plan is explicit that this covers
    `Anchor/`'s own fact and journal pages, not only ordinary notes: a
    fact file that happens to hold `[[Old]]` is exactly the kind of
    outside link a rename must not silently leave dangling, or rewrite
    without the same scrutiny a personal note gets. `Anchor/settings.md`
    is skipped (it is not a note Obsidian links to), and so are
    dot-folders/files and symlinks, the same set the manifest walks.

    Every file this yields, Anchor's own included, stays in-process:
    `knowledge.plan_rename` reads it only to search for a link and to
    compute its class, and neither its path nor its bytes are ever
    returned from the API.
    """
    yield from _walk(root, "", (".md",), names)


def _walk(
    directory: Path, prefix: str, suffixes: tuple[str, ...], names: Collection[str] | None = None
) -> Iterator[tuple[str, bytes]]:
    try:
        listing = list(os.scandir(directory))
    except OSError:
        return
    for entry in listing:
        if entry.name.startswith("."):
            continue
        rel = prefix + entry.name
        try:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                yield from _walk(Path(entry.path), rel + "/", suffixes, names)
                continue
            if not entry.is_file(follow_symlinks=False) or not entry.name.endswith(suffixes):
                continue
        except OSError:
            continue
        if classes.is_settings_file(rel):
            continue
        if names is not None and basename(rel).casefold() not in names:
            continue
        data = _read_regular(entry.path)
        if data is not None:
            yield rel, data


def _read_regular(full: str) -> bytes | None:
    """Re-checked, O_NOFOLLOW read of a file already found by scandir.

    A defensive re-check against the same TOCTOU the manifest guards
    against: `entry.is_symlink()` in the caller was already false, but
    nothing stops it from becoming one before this open.
    """
    try:
        fd = os.open(full, _FILE_FLAGS)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)
