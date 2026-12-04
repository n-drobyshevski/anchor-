"""Skills as SKILL.md files, the Agent Skills format (R3).

anchor-recall-skills-plan.md section 5.6. Each active skill
(app/core/skills.py) renders as `Anchor/Skills/<name>/SKILL.md`: YAML
frontmatter with `name` (lowercase letters, digits and hyphens, at most
64 characters) and `description` (the «Когда …» clause), then the
method and its why as the body. Claude Code, Hermes or any agent that
reads the format can use the file as it is.

One-way: Echo's skills live in Postgres, and an edit to a file never
comes back. /export carries the files (app/core/export.py's
`skill_files`). Pure: no I/O.
"""

from __future__ import annotations

import dataclasses
import json
import re

NAME_MAX = 64
NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
DIR = "Anchor/Skills"

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
    "я": "ya",
}


@dataclasses.dataclass(frozen=True)
class SkillFile:
    path: str
    name: str
    description: str
    content: str


def split(text: str) -> tuple[str, str]:
    """(the «Когда …» clause, the method and why). A line the user wrote
    without a colon is its own description and body."""
    head, sep, rest = text.partition(":")
    if not sep or not rest.strip():
        return text.strip(), text.strip()
    return head.strip(), rest.strip()


def name_for(description: str, memory_id: int) -> str:
    """A slug of the clause, transliterated, with the memory id last so
    two skills never share a name. Always matches NAME_RE."""
    clause = description.lower()
    if clause.startswith("когда "):
        clause = clause[len("когда "):]
    latin = "".join(_TRANSLIT.get(ch, ch) for ch in clause)
    words = re.findall(r"[a-z0-9]+", latin)
    suffix = str(memory_id)
    room = NAME_MAX - len(suffix) - 1
    slug = ""
    for word in words:
        candidate = f"{slug}-{word}" if slug else word
        if len(candidate) > room:
            break
        slug = candidate
    if not slug and words:
        slug = words[0][:room]
    return f"{slug}-{suffix}" if slug else f"skill-{suffix}"


def render(memory_id: int, text: str) -> SkillFile:
    description, body = split(text)
    name = name_for(description, memory_id)
    # JSON's double-quoted strings are valid YAML scalars: no quoting
    # rule of YAML's own can be tripped by the user's text.
    content = (
        "---\n"
        f"name: {name}\n"
        f"description: {json.dumps(description, ensure_ascii=False)}\n"
        "---\n\n"
        f"# {description}\n\n"
        f"{body}\n"
    )
    return SkillFile(f"{DIR}/{name}/SKILL.md", name, description, content)


def render_all(skills: list[tuple[int, str]]) -> dict[str, str]:
    """`{path: content}` for (memory id, text) pairs."""
    return {f.path: f.content for f in (render(memory_id, text) for memory_id, text in skills)}


__all__ = ["DIR", "NAME_MAX", "NAME_RE", "SkillFile", "name_for", "render", "render_all", "split"]
