"""R3: active skills as Agent Skills SKILL.md files (section 5.6).

The frontmatter is valid for the format: `name` lowercase letters,
digits and hyphens, at most 64 characters, unique per skill;
`description` non-empty, the «Когда …» clause. The path is under
`Anchor/`. /export carries one file per active skill and none for a
superseded one or a research technique.
"""

from __future__ import annotations

import datetime
import json

import pytest

from app.core import export, skill_md
from app.core.clock import FrozenClock
from app.db.models import Memory, UserState

SKILL = "Когда трудно начать дело: начни с пяти минут — маленький старт снимает напряжение."


def _frontmatter(content: str) -> dict[str, str]:
    assert content.startswith("---\n")
    head, _, _ = content[4:].partition("\n---\n")
    fields = {}
    for line in head.splitlines():
        key, _, value = line.partition(": ")
        fields[key] = json.loads(value) if value.startswith('"') else value
    return fields


def test_a_skill_renders_as_a_valid_skill_md():
    file = skill_md.render(12, SKILL)
    fields = _frontmatter(file.content)
    assert set(fields) == {"name", "description"}
    assert skill_md.NAME_RE.match(fields["name"]) and len(fields["name"]) <= skill_md.NAME_MAX
    assert fields["name"] == "trudno-nachat-delo-12"
    assert fields["description"] == "Когда трудно начать дело"
    assert file.path == f"Anchor/Skills/{fields['name']}/SKILL.md"
    assert file.path.startswith("Anchor/")
    assert "начни с пяти минут — маленький старт снимает напряжение." in file.content


@pytest.mark.parametrize(
    "text",
    [
        "Когда " + "очень длинная ситуация " * 10 + ": делай так — потому что.",
        "Без двоеточия, просто строка от пользователя",
        "Когда 🙂: улыбнись — помогает.",
        'Когда "кавычки" и: двоеточия: внутри — тоже.',
        "Когда " + "х" * 120 + ": да — да.",
    ],
)
def test_any_text_gives_a_valid_name_and_description(text):
    file = skill_md.render(7, text)
    fields = _frontmatter(file.content)
    assert skill_md.NAME_RE.match(fields["name"]), fields["name"]
    assert len(fields["name"]) <= skill_md.NAME_MAX
    assert fields["name"].endswith("-7")
    assert fields["description"]


def test_names_are_unique_by_id():
    assert skill_md.render(1, SKILL).name != skill_md.render(2, SKILL).name


async def test_export_carries_one_file_per_active_skill(sessionmaker):
    clock = FrozenClock(datetime.datetime(2026, 12, 4, 10, 0, tzinfo=datetime.UTC))
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=7, timezone="Europe/Paris"))
        new = Memory(kind="technique", text=SKILL, source="skill")
        session.add(new)
        await session.flush()
        session.add(
            Memory(kind="technique", text="Когда трудно: начни — так.", source="skill", superseded_by=new.id)
        )
        session.add(Memory(kind="technique", text="Когда не спится: проветри — прохлада.", source="adopt"))
        await session.commit()
        payload = await export.build_export(session, clock)
    files = payload["skill_files"]
    assert list(files) == [skill_md.render(new.id, SKILL).path]
    assert "skill_draft" in payload["tables"]
    json.loads(export.to_bytes(payload))
