"""The checks every note the bot asks vaultd to create passes first.

Two writers put new notes into the user's vault through vaultd: Claude's
knowledge tools (app/web/claude_write.py, W2b; anchor-claude-write-plan.md
sections 3 and 6.5) and, from lens L4, Echo's inbox writer
(app/core/echo_write.py; anchor-lens-plan.md sections 9 and 14.5, the
L4 spec section 5). Both need the same two things before a byte leaves:

- **`sanitize_title`**: a title made into a safe file name -- no `/`,
  `\\` or control character, no leading `.`, at most MAX_TITLE_CHARS,
  `.md` appended. vaultd checks the name again; this keeps the obvious
  refusals on the bot's side.
- **`check_content`**: the text refused if it carries an instruction
  (the injection rules in REFUSE_INJECTION_IDS) or a secret (the
  redactor's and the vault's own patterns). A knowledge note may hold
  links, handles and code, so those rules are left out.

Moved here from claude_write.py (the L4 spec section 5) so the two
writers share one copy; `Refused` is the same class claude_write.py
re-exports, and its `code` is for a log line only. Pure: no database,
no settings, no logging.

**The vault's own rules** (anchor-vault-org-plan.md sections 1 and
6.2), for Claude's `create_note`, `update_note`, `set_properties` and
`rename_note`:

- **`check_raw_folder`**: nothing is written under `Videos/`, the raw
  layer of saved transcripts (`raw_folder`).
- **`check_library_domain`**: a note under `Library/` must end up with
  exactly one `domain`, one of DOMAINS after strip and lowercase
  (`no_domain`), and neither `domain` nor `domain2` may be a list
  (`domain_list`). Hubs and catalogs (tagged `moc` or `catalog`) and
  the note titled Vault Policy are exempt.

`rename_note` keeps them too: nothing moves into or out of `Videos/`
(`raw_folder`), and a note moved to a path under `Library/` must
already keep the domain rule there (Claude fixes it with
`set_properties` first). Backlinks vaultd rewrites inside `Videos/`
during a rename are left alone: they keep the transcripts' links
working.

These three are **rule refusals**: their codes are not secret and carry
no path and no content, so app/web/mcp_core.py's `RULE_REFUSAL_TEXTS`
lets Claude see which rule it broke. Every other code here stays a
safety refusal, shown only as the one generic text. They run on the
bot's side, like `check_content`, before anything reaches vaultd, and
after every safety check the bot makes itself (content, caps, and,
where the bot reads the note first -- `set_properties`, and a rename
to a path under `Library/` -- compare-and-swap and the knowledge
boundary through that read), so a rule text never stands in for a
safety refusal the bot can see. Checks only vaultd makes (for
`create_note` and `update_note`: compare-and-swap, the knowledge
boundary, a taken name) come after the rule: a note that breaks a rule
and is also stale gets the rule text. That says nothing new, since the
rule depends only on the path and text Claude sent. vaultd itself does
not know these rules (its own tests write to any knowledge folder).
"""

from __future__ import annotations

import re
import unicodedata

from app.core import redact
from app.research import injection
from app.vault import frontmatter
from app.vault import secrets as vault_secrets

# plan section 6.5: the instruction ids that refuse a write. `url`,
# `handle` and `code_fence` are deliberately excluded -- a knowledge
# note legitimately holds links and code -- and there is no rule
# exemption for the rest, unlike app/vault's own memory-write path.
# Spelled out literally, not derived from injection.RULE_IDS, so a
# future addition to that list does not silently start refusing
# knowledge writes.
REFUSE_INJECTION_IDS = frozenset(
    {
        "override_previous",
        "override_previous_en",
        "override_previous_fr",
        "system_prompt",
        "developer_mode",
        "role_tag",
        "exfiltrate",
        "role_reassign",
        "speak_as_assistant",
    }
)

_BAD_TITLE_CHARS = re.compile(r"[/\\\x00-\x1f]")
MAX_TITLE_CHARS = 120


class Refused(Exception):
    """Every refusal on the write/undo tool surface. `code` is a reason
    for the log line only -- never shown to Claude, never a path."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def sanitize_title(title: str) -> str:
    """A safe file name: no `/`, no leading `.`, at most
    MAX_TITLE_CHARS, `.md` appended. Raises `Refused("bad_title")` for
    a title that sanitises to nothing."""
    cleaned = _BAD_TITLE_CHARS.sub("_", title.strip())
    while cleaned.startswith("."):
        cleaned = cleaned[1:]
    cleaned = cleaned.strip()[:MAX_TITLE_CHARS].strip()
    if not cleaned:
        raise Refused("bad_title")
    return cleaned + ".md"


def check_content(new_body: str) -> None:
    """Raise `Refused("instruction")` or `Refused("secret")` (module docstring)."""
    if set(injection.hits(new_body)) & REFUSE_INJECTION_IDS:
        raise Refused("instruction")
    if redact.secret_spans(new_body) or vault_secrets.spans(new_body):
        raise Refused("secret")


# --- the vault's own rules (anchor-vault-org-plan.md section 6.2) ------------

# Codes a rule check raises: not secret, no path, no content (module
# docstring). app/web/mcp_core.py's RULE_REFUSAL_TEXTS gives each a text.
RULE_CODES = frozenset({"no_domain", "domain_list", "raw_folder"})
# The six domains (section 1.2). app/vault/client.py keeps the same
# tuple for the graph; this is the write rule's own copy.
DOMAINS = frozenset({"philosophy", "mind", "technics", "politics", "art", "religion"})
LIBRARY_FOLDER = "library"
RAW_FOLDER = "videos"
EXEMPT_TAGS = frozenset({"moc", "catalog"})
EXEMPT_TITLE = "vault policy"
_TAG_SPLIT_RE = re.compile(r"[,\s]+")


def _top_folder(path: str) -> str:
    """The first path segment, NFC and casefolded: `Videos/x.md` and
    `videos/x.md` are the same folder on a case-insensitive disk."""
    first = unicodedata.normalize("NFC", path.strip().lstrip("/")).split("/", 1)[0]
    return first.strip().casefold()


def _title(path: str) -> str:
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if name.casefold().endswith(".md"):
        name = name[: -len(".md")]
    return unicodedata.normalize("NFC", name).strip().casefold()


def _tags(value: object) -> set[str]:
    """Tags the way Obsidian (and vaultd's note_meta) read them: a list,
    or one string holding several; `#` and case ignored."""
    if isinstance(value, str):
        items = _TAG_SPLIT_RE.split(value)
    elif isinstance(value, list):
        items = [item for item in value if isinstance(item, str)]
    else:
        return set()
    return {item.strip().lstrip("#").casefold() for item in items if item.strip()}


def is_library_path(path: str) -> bool:
    return _top_folder(path) == LIBRARY_FOLDER


def check_raw_folder(path: str) -> None:
    """Raise `Refused("raw_folder")` for any path under `Videos/`."""
    if _top_folder(path) == RAW_FOLDER:
        raise Refused("raw_folder")


def check_library_domain(path: str, properties: dict | None) -> None:
    """The domain rule for the note `path` will hold, given its
    resulting properties (None: no frontmatter). A path outside
    `Library/` passes. Raises `Refused("domain_list")` or
    `Refused("no_domain")` (module docstring)."""
    if not is_library_path(path):
        return
    props = properties or {}
    if _title(path) == EXEMPT_TITLE or _tags(props.get("tags")) & EXEMPT_TAGS:
        return
    if isinstance(props.get("domain"), list) or isinstance(props.get("domain2"), list):
        raise Refused("domain_list")
    domain = props.get("domain")
    if not isinstance(domain, str) or domain.strip().lower() not in DOMAINS:
        raise Refused("no_domain")


_BOM = "\ufeff"


def note_properties(text: str) -> dict | None:
    """A whole note's properties for the rules above: its frontmatter
    mapping, None when it has none, `Refused("bad_frontmatter")` (a
    safety refusal) when it opens a fence the strict loader cannot
    read -- vaultd would refuse that note anyway. A fence after a
    byte-order mark is such a fence: vaultd reads that note's
    properties as unreadable and refuses it (`bad_frontmatter`), so the
    bot gives the generic text, never a `no_domain` that would point at
    a domain the note may well have."""
    parts = frontmatter.split(text)
    if parts is None:
        if text.removeprefix(_BOM).splitlines()[:1] == [frontmatter.FENCE]:
            raise Refused("bad_frontmatter")
        return None
    if not parts.yaml_text.strip():
        return {}
    loaded = frontmatter.load(text)
    if loaded is None:
        raise Refused("bad_frontmatter")
    return loaded


def check_rename_rules(path: str, new_path: str) -> None:
    """`rename_note`, before the note is read: neither end under
    `Videos/` (`raw_folder`). The domain rule for a destination under
    `Library/` needs the note's properties; the caller checks it with
    `check_library_domain(new_path, ...)` once it has read them."""
    check_raw_folder(path)
    check_raw_folder(new_path)


def check_note_rules(path: str, text: str) -> None:
    """`create_note`/`update_note`: the raw folder, then, under
    `Library/`, the domain rule on the note as it will be written."""
    check_raw_folder(path)
    if is_library_path(path):
        check_library_domain(path, note_properties(text))


# --- set_properties (anchor-vault-org-plan.md section 5) ----------------------

# The keys Claude may set; never `anchor` (the class is the user's) nor
# `anchor_edited_by`/`anchor_edited_at` (vaultd's own stamp). vaultd
# keeps its own copy of this list and these limits (properties.py) and
# checks them again.
PROPERTY_KEYS = ("domain", "domain2", "tags", "aliases", "summary", "author", "extends", "opposes", "answers")
PROPERTY_VALUE_MAX_CHARS = 300
PROPERTY_ITEMS_MAX = 20


def _check_property_item(item: object) -> str:
    if not isinstance(item, str) or len(item) > PROPERTY_VALUE_MAX_CHARS:
        raise Refused("bad_property_value")
    if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in item):
        raise Refused("bad_property_value")  # one line of text
    return item


def check_properties(values: object) -> dict[str, str | list[str] | None]:
    """`set_properties`' `set`, checked: a non-empty mapping of
    PROPERTY_KEYS to a string, a list of at most PROPERTY_ITEMS_MAX
    strings, or None (remove the key). Safety refusals
    (`bad_property_key`, `bad_property_value`), never a rule text."""
    if not isinstance(values, dict) or not values:
        raise Refused("bad_property_value")
    out: dict[str, str | list[str] | None] = {}
    for key, value in values.items():
        if key not in PROPERTY_KEYS:
            raise Refused("bad_property_key")
        if value is None:
            out[key] = None
        elif isinstance(value, list):
            if len(value) > PROPERTY_ITEMS_MAX:
                raise Refused("bad_property_value")
            out[key] = [_check_property_item(item) for item in value]
        else:
            out[key] = _check_property_item(value)
    return out


def property_text(values: dict[str, str | list[str] | None]) -> str:
    """Every string in a checked `set`, one per line, for `check_content`."""
    lines: list[str] = []
    for value in values.values():
        if isinstance(value, str):
            lines.append(value)
        elif isinstance(value, list):
            lines.extend(value)
    return "\n".join(lines)


def merged_properties(current: dict | None, values: dict[str, str | list[str] | None]) -> dict:
    """The note's properties once `values` is applied (None removes)."""
    out = dict(current or {})
    for key, value in values.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out
