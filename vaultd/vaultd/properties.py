"""A property patch for Claude: `PATCH /v1/knowledge/note/properties`
(anchor-vault-org-plan.md section 5).

One property change should not cost a whole-body rewrite, so this
rewrites only the frontmatter block of one knowledge or lens note and
leaves every byte after its closing `---` exactly as it was.

**What may be set.** Exactly `ALLOWED_KEYS`; never `anchor` (the class
stays the user's) nor `anchor_edited_by`/`anchor_edited_at` (vaultd's
own stamp, provenance.py). A value is a string or a list of strings,
each at most VALUE_MAX_CHARS and on one line, at most ITEMS_MAX items;
`None` removes the key. Anything else is `Refused` before the note is
even read.

**Line-level, never a re-dump.** Like provenance.py, this never loads
the YAML into a dict and dumps it back, which would re-quote, reorder
and drop comments the user did not touch. The block is composed once,
only to find where each top-level key's lines start and end:

- a changed key's lines are replaced in place, so it keeps its position;
- a removed key's lines are dropped;
- a new key goes right after the `tags:` entry (and its continuation
  lines) when there is one, else at the end of the block, in the
  request's order;
- a note with no frontmatter gets a fresh block ahead of its body.

Values are emitted as safe YAML: a plain scalar only when it is a
simple word or phrase that YAML reads back as the same string, else
double-quoted (a wikilink `"[[X]]"` always is). A list follows the
style of the key it replaces, else of another block list in the block,
else flow (`[a, "[[B]]"]`). The newline style is the opening fence's.

**Checked after, too.** The new block must parse with the strict
loader to exactly the requested values, with every other key unchanged
and in the same order; the stamped note must keep its mark and class.
A failure refuses the write (`bad_frontmatter` or `reclassify`).

The caller (api.py) holds the write lock and records the pre-image for
undo, exactly as for `PUT /v1/knowledge`. The byte count returned for
the bot's caps is the size of the new frontmatter block as written,
fences and provenance included, not the whole note.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Callable

import yaml

from vaultd import classes, frontmatter, graph, provenance
from vaultd.knowledge import Refused, _editable, _now_iso, _read_at, candidate_path_reason, check_new_content
from vaultd.store import Conflict, Missing, Store, sha256

ALLOWED_KEYS = ("domain", "domain2", "tags", "aliases", "summary", "author", "extends", "opposes", "answers")
VALUE_MAX_CHARS = 300
ITEMS_MAX = 20

Value = str | list[str] | None

# A plain scalar we are willing to emit unquoted: a letter or digit
# first, then letters, digits, spaces, `.`, `-`, `_`, `/`. Nothing YAML
# treats as an indicator in block or flow context. `_reads_back` still
# has the last word (`yes`, `null`, `1.0`, `2026-01-01` all stay quoted).
_PLAIN_RE = re.compile(r"[^\W_][\w .\-/]*")
# Line breaks the YAML reader knows besides `\n`; a block holding one
# would number its lines differently from this module.
_OTHER_BREAKS = ("\r", "\x85", " ", " ")


def validate_set(raw: object) -> dict[str, Value]:
    """The request's `set`, checked: a non-empty mapping of allowed keys
    to a string, a list of strings, or None. `Refused` otherwise."""
    if not isinstance(raw, dict) or not raw:
        raise Refused("property_value")
    out: dict[str, Value] = {}
    for key, value in raw.items():
        if key not in ALLOWED_KEYS:
            raise Refused("property_key")
        if value is None:
            out[key] = None
        elif isinstance(value, str):
            _check_item(value)
            out[key] = value
        elif isinstance(value, list):
            if len(value) > ITEMS_MAX:
                raise Refused("property_value")
            for item in value:
                if not isinstance(item, str):
                    raise Refused("property_value")
                _check_item(item)
            out[key] = list(value)
        else:
            raise Refused("property_value")
    return out


def _check_item(item: str) -> None:
    if len(item) > VALUE_MAX_CHARS:
        raise Refused("property_value")
    if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in item):
        raise Refused("property_value")  # a property value is one line of text


def _reads_back(text: str) -> bool:
    try:
        return yaml.safe_load(text) == text
    except yaml.YAMLError:
        return False


def emit_scalar(value: str) -> str:
    """`value` as a YAML scalar that reads back as exactly `value`."""
    if value == value.strip() and _PLAIN_RE.fullmatch(value) and _reads_back(value):
        return value
    # JSON's double-quoted string is a YAML double-quoted scalar; the
    # value holds no control or line-break character (`_check_item`).
    return json.dumps(value, ensure_ascii=False)


def _emit(key: str, value: str | list[str], block_indent: str | None, nl: str) -> list[str]:
    if isinstance(value, str):
        return [f"{key}: {emit_scalar(value)}{nl}"]
    if block_indent is None or not value:
        return [f"{key}: [{', '.join(emit_scalar(v) for v in value)}]{nl}"]
    return [f"{key}:{nl}"] + [f"{block_indent}- {emit_scalar(v)}{nl}" for v in value]


def _last_line(node: yaml.Node) -> int:
    """The (0-based) last line a value node's own text sits on."""
    if isinstance(node, (yaml.SequenceNode, yaml.MappingNode)) and not node.flow_style and node.value:
        last = node.value[-1]
        return _last_line(last[1] if isinstance(last, tuple) else last)
    mark = node.end_mark
    return mark.line if mark.column > 0 else max(mark.line - 1, node.start_mark.line)


def _block_list_indent(lines: list[str], node: yaml.Node) -> str | None:
    """The `- ` item indent of a block sequence value, or None."""
    if not isinstance(node, yaml.SequenceNode) or node.flow_style or not node.value:
        return None
    line = lines[node.value[0].start_mark.line]
    stripped = line.lstrip(" ")
    if not stripped.startswith("-"):
        return None
    return line[: len(line) - len(stripped)]


def rewrite_block(block_text: str, values: dict[str, Value], nl: str) -> str:
    """The new YAML text between the fences (see the module docstring).

    Raises `Refused("bad_frontmatter")` for a block this cannot edit
    line by line (not a block mapping, odd line breaks, a key sharing
    a line with another) or whose result does not read back right.
    """
    text = block_text.replace("\r\n", "\n") if nl == "\r\n" else block_text
    if any(b in text for b in _OTHER_BREAKS):
        raise Refused("bad_frontmatter")
    try:
        before = yaml.load(text, Loader=frontmatter.StrictLoader) if text.strip() else {}  # noqa: S506
        node = yaml.compose(text, Loader=frontmatter.StrictLoader) if text.strip() else None  # noqa: S506
    except (yaml.YAMLError, frontmatter.FrontmatterError, RecursionError, ValueError):
        raise Refused("bad_frontmatter") from None
    if before is None:
        before = {}
    if not isinstance(before, dict):
        raise Refused("bad_frontmatter")
    if node is not None and (not isinstance(node, yaml.MappingNode) or node.flow_style):
        raise Refused("bad_frontmatter")

    # Split on `\n` only, the one break left (str.splitlines knows more).
    lines = [line + "\n" for line in text.split("\n")]
    if text.endswith("\n") or not text:
        lines.pop()
    spans: dict[str, tuple[int, int, yaml.Node]] = {}
    prev_end = -1
    key_indent = ""
    for key_node, value_node in node.value if node is not None else []:
        start, end = key_node.start_mark.line, _last_line(value_node)
        if start <= prev_end or end < start:
            raise Refused("bad_frontmatter")
        prev_end = end
        key_indent = " " * key_node.start_mark.column
        if isinstance(key_node.value, str):
            spans[key_node.value] = (start, end, value_node)

    # A list style to copy when a new list has no key of its own to follow.
    any_block_indent = next(
        (i for _s, _e, n in spans.values() if (i := _block_list_indent(lines, n)) is not None), None
    )

    def emitted(key: str, value: str | list[str]) -> list[str]:
        own = spans.get(key)
        if own is not None and isinstance(own[2], yaml.SequenceNode):
            indent = _block_list_indent(lines, own[2]) if not own[2].flow_style else None
        else:
            indent = any_block_indent
        return [key_indent + line if i == 0 else line for i, line in enumerate(_emit(key, value, indent, "\n"))]

    replaced: dict[int, list[str]] = {}
    dropped: set[int] = set()
    new_keys: list[str] = []
    for key, value in values.items():
        span = spans.get(key)
        if span is None:
            if value is not None:
                new_keys.extend(emitted(key, value))
            continue
        start, end, _node = span
        dropped.update(range(start + 1, end + 1))
        replaced[start] = [] if value is None else emitted(key, value)

    insert_after = spans["tags"][1] if "tags" in spans else None
    out: list[str] = []
    for index, line in enumerate(lines):
        if index in replaced:
            out.extend(replaced[index])
        elif index not in dropped:
            out.append(line)
        if index == insert_after:
            out.extend(new_keys)
            new_keys = []
    out.extend(new_keys)
    result = "".join(out)

    try:
        after = yaml.load(result, Loader=frontmatter.StrictLoader) if result.strip() else {}  # noqa: S506
    except (yaml.YAMLError, frontmatter.FrontmatterError, RecursionError, ValueError):
        raise Refused("bad_frontmatter") from None
    if after is None:
        after = {}
    expected = {k: v for k, v in before.items() if not (k in values and values[k] is None)}
    for key, value in values.items():
        if value is not None:
            expected[key] = value
    if not isinstance(after, dict) or after != expected:
        raise Refused("bad_frontmatter")
    kept = [k for k in before if k in after]
    if [k for k in after if k in before] != kept:
        raise Refused("bad_frontmatter")  # an untouched key moved
    return result.replace("\n", "\r\n") if nl == "\r\n" else result


def patch_bytes(data: bytes, values: dict[str, Value]) -> bytes:
    """`data` with its frontmatter block rewritten. Everything from the
    closing fence on is `data`'s own, byte for byte."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("bad_utf8") from None
    located = provenance._locate_fence(data)  # noqa: SLF001 - same package, same fence rule
    if located is None:
        if frontmatter._has_leading_fence(data):  # noqa: SLF001 - an unclosed or oversize fence
            raise Refused("bad_frontmatter")
        nl = "\r\n" if data.split(b"\n", 1)[0].endswith(b"\r") else "\n"
        block = rewrite_block("", values, nl).encode("utf-8")
        opening = ("---" + nl).encode()
        return opening + block + opening + data
    start, yaml_end, _after_fence = located
    nl = "\r\n" if data[:start].endswith(b"\r\n") else "\n"
    block = rewrite_block(data[start:yaml_end].decode("utf-8"), values, nl).encode("utf-8")
    return data[:start] + block + data[yaml_end:]


def perform_set_properties(
    store: Store,
    rel: str,
    raw_values: object,
    if_sha256: str,
    *,
    now: Callable[[], str] = _now_iso,
) -> tuple[str, bytes, int, list[str]]:
    """Validate and write one property patch. Returns (new_sha256,
    pre_image, frontmatter_bytes, the new links that lead to no
    knowledge or lens note). Runs under the caller's lock."""
    values = validate_set(raw_values)
    path_reason = candidate_path_reason(rel)
    if path_reason is not None:
        raise Refused(path_reason)
    root = store.vault_path
    rules = classes.load_rules(root)
    if rules.state == "invalid":
        raise Refused("settings_invalid")
    current, _folder_exists = _read_at(root, rel)
    if current is None:
        raise Missing
    if not _editable(rel, current, rules):
        raise Refused("not_knowledge")
    if sha256(current) != if_sha256:
        raise Conflict

    old_mark = frontmatter.note_mark(current)
    new_data = patch_bytes(current, values)
    check_new_content(rel, new_data, rules, for_create=False, old_mark=old_mark)
    if frontmatter.raw_anchor(new_data) != frontmatter.raw_anchor(current):
        raise Refused("reclassify")

    stamped = provenance.apply(new_data, now(), by="claude")
    if frontmatter.note_mark(stamped) != old_mark:
        raise Refused("bad_frontmatter")  # e.g. the stamp pushed the block past the 4 KB cap
    old_class = classes.effective_class(rel, old_mark, rules).note_class
    if classes.effective_class(rel, frontmatter.note_mark(stamped), rules).note_class != old_class:
        raise Refused("reclassify")
    if frontmatter.body(stamped) != frontmatter.body(current):
        raise Refused("bad_frontmatter")  # never happens: the body is carried over as is
    located = provenance._locate_fence(stamped)  # noqa: SLF001
    fm_bytes = located[2] if located is not None else len(stamped)
    unresolved = graph.unresolved_links(root, rel, new_data, current, rules)
    new_sha = store.put_unchecked(rel, stamped, if_sha256)
    return new_sha, current, fm_bytes, unresolved
