"""`GET /v1/knowledge/graph` (lens plan section 4; L1).

Nodes are knowledge and lens notes; edges are parsed by links.py from
those notes only. A link to a note that exists but is not visible is
`{src, outside: true}` and nothing else: no name, no target text, for
every hidden class (personal, never, unclassified, unreadable,
Anchor's own).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from vaultd.config import NOTE_MAX_BYTES, TREE_MAX_NOTES
from vaultd.log import JsonFormatter
from tests.conftest import AUTH, write

SETTINGS = (
    "---\nanchor: settings\n"
    "knowledge_folders: [Library]\npersonal_folders: [Life]\nnever_folders: [Life/Diary]\n"
    "lens_folders: [Lens]\nlens_person_folders: [Lens/People]\n---\n"
)


def note(mark: str | None = None, body: str = "Body.\n", props: str = "") -> str:
    if mark is None and not props:
        return body
    head = f"anchor: {mark}\n" if mark else ""
    return f"---\n{head}{props}---\n{body}"


@pytest.fixture(autouse=True)
def _base_settings(vault: Path):
    write(vault, "Anchor/settings.md", SETTINGS)


async def _graph(client) -> dict:
    resp = await client.get("/v1/knowledge/graph", headers=AUTH)
    assert resp.status == 200
    return await resp.json()


def _edges_of(graph: dict, src: str) -> list[dict]:
    return [e for e in graph["edges"] if e["src"] == src]


# -- nodes --------------------------------------------------------------------------


async def test_nodes_are_knowledge_and_lens_notes_only(client, vault: Path):
    write(vault, "Library/CCRU.md", note())
    write(vault, "Lens/Cybernetics.md", note())
    write(vault, "Lens/People/Fisher.md", note())
    write(vault, "Lens/Excluded.md", note("knowledge"))
    write(vault, "Life/Партнёр.md", note())
    write(vault, "Life/Diary/day.md", note("lens"))
    write(vault, "Lens/Private.md", note("personal"))
    write(vault, "Elsewhere/plain.md", note())
    write(vault, "Elsewhere/typo.md", note("lense"))
    write(vault, "Anchor/Memory/0001-a.md", note("knowledge"))
    write(vault, "Anchor/Stray.md", note("lens"))

    graph = await _graph(client)
    assert [(n["path"], n["class"], n["lens_kind"]) for n in graph["nodes"]] == [
        ("Lens/Cybernetics.md", "lens", "concept"),
        ("Lens/Excluded.md", "knowledge", None),
        ("Lens/People/Fisher.md", "lens", "person"),
        ("Library/CCRU.md", "knowledge", None),
    ]
    assert graph["truncated"] is False


async def test_a_node_carries_title_chars_and_its_properties(client, vault: Path):
    long = "я" * 400
    text = note(
        "lens",
        "Текст о разнообразии.\n",
        props=f"aliases: [Эшби, Ross Ashby]\ntags: [cybernetics, '#variety']\nsummary: {long}\n",
    )
    write(vault, "Lens/People/Ashby.md", text)
    write(vault, "Library/Bare.md", note(None, "Just text.\n"))
    write(vault, "Library/Odd.md", note("knowledge", props="aliases: 3\ntags: one two\nsummary: [x]\n"))

    nodes = {n["path"]: n for n in (await _graph(client))["nodes"]}
    assert nodes["Lens/People/Ashby.md"] == {
        "path": "Lens/People/Ashby.md",
        "title": "Ashby",
        "class": "lens",
        "lens_kind": "person",
        "aliases": ["Эшби", "Ross Ashby"],
        "tags": ["cybernetics", "variety"],
        "summary": "я" * 300,
        "domain": None,
        "domain2": None,
        "chars": len(text),
    }
    assert nodes["Library/Bare.md"]["aliases"] == []
    assert nodes["Library/Bare.md"]["tags"] == []
    assert nodes["Library/Bare.md"]["summary"] is None
    assert nodes["Library/Bare.md"]["chars"] == len("Just text.\n")
    assert nodes["Library/Odd.md"]["aliases"] == []
    assert nodes["Library/Odd.md"]["tags"] == ["one", "two"]
    assert nodes["Library/Odd.md"]["summary"] is None


async def test_a_personal_notes_properties_never_reach_the_graph(client, vault: Path):
    props = "aliases: [Тайное имя]\nsummary: Секретно\n"
    write(vault, "Life/Партнёр.md", note("personal", props=props))
    write(vault, "Library/CCRU.md", note())
    raw = await (await client.get("/v1/knowledge/graph", headers=AUTH)).text()
    for secret in ("Тайное имя", "Секретно", "Партнёр"):
        assert secret not in raw
        assert json.dumps(secret)[1:-1] not in raw


async def test_no_body_text_in_the_response(client, vault: Path):
    secret = "совершенно секретный текст"
    write(vault, "Lens/Cybernetics.md", note(None, secret + "\n"))
    raw = await (await client.get("/v1/knowledge/graph", headers=AUTH)).text()
    assert secret not in raw
    assert json.dumps(secret)[1:-1] not in raw


# -- edges ----------------------------------------------------------------------------


async def test_resolved_and_unresolved_edges(client, vault: Path):
    write(
        vault,
        "Lens/Cybernetics.md",
        note(
            None,
            "Ashby: [[Ashby]], again [[Ashby|Эшби]] and [[Ashby#Variety]], embed ![[Ashby]].\n"
            "Library: [[CCRU]]. Wanted: [[Viable system model]], [[Viable system model]].\n"
            "Heading only [[#Top]], self [[Cybernetics]], picture ![[diagram.png]], paper [[beer.PDF]].\n",
        ),
    )
    write(vault, "Lens/People/Ashby.md", note())
    write(vault, "Library/CCRU.md", note(None, "Back to [[Cybernetics]].\n"))

    graph = await _graph(client)
    assert _edges_of(graph, "Lens/Cybernetics.md") == [
        {"src": "Lens/Cybernetics.md", "dst": "Lens/People/Ashby.md", "type": "link"},
        {"src": "Lens/Cybernetics.md", "dst": "Library/CCRU.md", "type": "link"},
        {"src": "Lens/Cybernetics.md", "unresolved": "Viable system model", "type": "link"},
    ]
    assert _edges_of(graph, "Library/CCRU.md") == [{"src": "Library/CCRU.md", "dst": "Lens/Cybernetics.md", "type": "link"}]
    assert _edges_of(graph, "Lens/People/Ashby.md") == []


async def test_resolution_ignores_case_and_honours_a_path_form(client, vault: Path):
    links = "[[ashby]] [[Lens/People/Fisher]] [[Library/Fisher]] [[Nowhere/Fisher]]\n"
    write(vault, "Lens/Cybernetics.md", note(None, links))
    write(vault, "Lens/People/Ashby.md", note())
    write(vault, "Lens/People/Fisher.md", note())
    write(vault, "Library/Fisher.md", note())

    edges = _edges_of(await _graph(client), "Lens/Cybernetics.md")
    assert edges == [
        {"src": "Lens/Cybernetics.md", "dst": "Lens/People/Ashby.md", "type": "link"},
        {"src": "Lens/Cybernetics.md", "dst": "Lens/People/Fisher.md", "type": "link"},
        {"src": "Lens/Cybernetics.md", "dst": "Library/Fisher.md", "type": "link"},
    ]


async def test_a_shared_name_resolves_to_the_same_folder_first(client, vault: Path):
    write(vault, "Library/Topic.md", note())
    write(vault, "Library/Deep/Topic.md", note())
    write(vault, "Library/Deep/Source.md", note(None, "[[Topic]]\n"))
    write(vault, "Library/Other.md", note(None, "[[Topic]]\n"))
    graph = await _graph(client)
    assert _edges_of(graph, "Library/Deep/Source.md") == [
        {"src": "Library/Deep/Source.md", "dst": "Library/Deep/Topic.md", "type": "link"}
    ]
    assert _edges_of(graph, "Library/Other.md") == [{"src": "Library/Other.md", "dst": "Library/Topic.md", "type": "link"}]


HIDDEN = {
    # name: (path, content) -- each one exists, and is not visible.
    "personal": ("Life/Скрытый партнёр.md", note()),
    "personal-marked": ("Library/Личное Имя.md", note("personal")),
    "never": ("Life/Diary/Тайный дневник.md", note("knowledge")),
    "never-marked": ("Lens/Запретное.md", note("never")),
    "unclassified": ("Elsewhere/Неразмеченная.md", note()),
    "unknown-mark": ("Library/Опечатка метки.md", note("knowlege")),
    "anchor-owned": ("Anchor/Memory/0042-факт.md", "fact\n"),
    "anchor-stray": ("Anchor/Отчёт.md", note("knowledge")),
    "over-the-cap": ("Library/Огромная.md", note(None, "x" * (NOTE_MAX_BYTES + 1))),
}


@pytest.mark.parametrize("name", sorted(HIDDEN))
async def test_a_link_to_a_hidden_note_is_outside_and_names_nothing(client, vault: Path, name: str):
    hidden_rel, content = HIDDEN[name]
    hidden_title = hidden_rel.rsplit("/", 1)[-1][: -len(".md")]
    write(vault, hidden_rel, content)
    write(vault, "Lens/Cybernetics.md", note(None, f"See [[{hidden_title}]] and [[{hidden_title}|ярлык]].\n"))

    resp = await client.get("/v1/knowledge/graph", headers=AUTH)
    raw = await resp.text()
    graph = json.loads(raw)
    assert _edges_of(graph, "Lens/Cybernetics.md") == [{"src": "Lens/Cybernetics.md", "outside": True, "type": "link"}]
    assert [n["path"] for n in graph["nodes"]] == ["Lens/Cybernetics.md"]
    for secret in (hidden_title, hidden_rel, "ярлык"):
        assert secret not in raw
        assert json.dumps(secret)[1:-1] not in raw


async def test_the_settings_file_is_outside_too(client, vault: Path):
    write(vault, "Library/Note.md", note(None, "[[settings]]\n"))
    graph = await _graph(client)
    assert _edges_of(graph, "Library/Note.md") == [{"src": "Library/Note.md", "outside": True, "type": "link"}]


async def test_outside_links_are_counted_once_per_hidden_note(client, vault: Path):
    write(vault, "Life/Один.md", note())
    write(vault, "Life/Два.md", note())
    write(vault, "Lens/Cybernetics.md", note(None, "[[Один]] [[Один]] [[Два]] [[один]]\n"))
    edges = _edges_of(await _graph(client), "Lens/Cybernetics.md")
    assert edges == [{"src": "Lens/Cybernetics.md", "outside": True, "type": "link"}] * 2


async def test_hidden_notes_are_never_a_source(client, vault: Path):
    write(vault, "Library/CCRU.md", note())
    write(vault, "Life/Партнёр.md", note(None, "[[CCRU]] [[Wanted from personal]]\n"))
    write(vault, "Elsewhere/plain.md", note(None, "[[CCRU]]\n"))
    write(vault, "Anchor/Memory/0001-a.md", "[[CCRU]] [[Wanted from anchor]]\n")
    raw = await (await client.get("/v1/knowledge/graph", headers=AUTH)).text()
    graph = json.loads(raw)
    assert graph["edges"] == []
    assert "Wanted from" not in raw


async def test_links_inside_an_aside_are_not_edges(client, vault: Path):
    """An aside is private (8e plan section 3); the bot never stores it,
    so none of its links -- to nothing, to a lens note, to a personal
    note -- may become an edge."""
    write(vault, "Lens/People/Maria.md", note())
    write(vault, "Life/Diary/Приём.md", note())
    write(
        vault,
        "Lens/Cybernetics.md",
        note(
            None,
            "Open [[CCRU]].\n"
            "%% private [[Maria diagnosis]] %%\n"
            "%%\nmulti-line [[Maria]] and [[Приём]]\n%%\n",
        ),
    )
    write(vault, "Library/CCRU.md", note())
    raw = await (await client.get("/v1/knowledge/graph", headers=AUTH)).text()
    graph = json.loads(raw)
    assert _edges_of(graph, "Lens/Cybernetics.md") == [{"src": "Lens/Cybernetics.md", "dst": "Library/CCRU.md", "type": "link"}]
    assert "Maria diagnosis" not in raw


async def test_links_inside_code_and_frontmatter_are_not_edges(client, vault: Path):
    write(
        vault,
        "Library/Script.md",
        note(
            "knowledge",
            "Run it:\n```bash\nif [[ -f x ]]; then echo [[Nope]]; fi\n```\nThen [[Wanted]].\n",
            props='related: "[[From properties]]"\n',
        ),
    )
    graph = await _graph(client)
    assert _edges_of(graph, "Library/Script.md") == [{"src": "Library/Script.md", "unresolved": "Wanted", "type": "link"}]


async def test_an_escaped_pipe_link_to_a_hidden_note_is_outside(client, vault: Path):
    """Obsidian's table form `[[Name\\|label]]`: the backslash is the
    separator's, so the link still finds the personal note, and names it not."""
    write(vault, "Life/Diary.md", note("personal"))
    write(vault, "Lens/Table.md", note(None, "| a | [[Diary\\|d]] |\n| b | [[Wanted\\|w]] |\n"))
    raw = await (await client.get("/v1/knowledge/graph", headers=AUTH)).text()
    assert _edges_of(json.loads(raw), "Lens/Table.md") == [
        {"src": "Lens/Table.md", "outside": True, "type": "link"},
        {"src": "Lens/Table.md", "unresolved": "Wanted", "type": "link"},
    ]
    assert "Diary" not in raw


async def test_a_visible_note_that_shares_a_hidden_notes_name(client, vault: Path):
    """The visible one in the source's folder wins; the hidden one is not mentioned."""
    write(vault, "Library/Topic.md", note())
    write(vault, "Life/Topic.md", note())
    write(vault, "Library/Source.md", note(None, "[[Topic]]\n"))
    graph = await _graph(client)
    assert _edges_of(graph, "Library/Source.md") == [{"src": "Library/Source.md", "dst": "Library/Topic.md", "type": "link"}]


# -- shape, cap, settings, auth, logs ----------------------------------------------------


async def test_empty_on_invalid_settings(client, vault: Path):
    write(vault, "Anchor/settings.md", SETTINGS.replace("[Lens/People]", "[People]"))
    write(vault, "Library/CCRU.md", note())
    write(vault, "Lens/Cybernetics.md", note(None, "[[CCRU]]\n"))
    assert await _graph(client) == {"nodes": [], "edges": [], "truncated": False}


async def test_without_a_settings_file_only_marked_notes_are_nodes(client, vault: Path):
    (vault / "Anchor" / "settings.md").unlink()
    write(vault, "A/Ashby.md", note("lens", "[[CCRU]]\n"))
    write(vault, "B/CCRU.md", note("knowledge"))
    write(vault, "C/plain.md", note())
    graph = await _graph(client)
    assert [(n["path"], n["class"], n["lens_kind"]) for n in graph["nodes"]] == [
        ("A/Ashby.md", "lens", "concept"),
        ("B/CCRU.md", "knowledge", None),
    ]
    assert graph["edges"] == [{"src": "A/Ashby.md", "dst": "B/CCRU.md", "type": "link"}]


async def test_truncates_at_the_cap(client, vault: Path):
    assert TREE_MAX_NOTES == 2000
    for i in range(TREE_MAX_NOTES + 2):
        write(vault, f"Library/N{i:04d}.md", note(None, f"[[N{(i + 1) % (TREE_MAX_NOTES + 2):04d}]]\n"))
    graph = await _graph(client)
    assert len(graph["nodes"]) == TREE_MAX_NOTES
    assert graph["truncated"] is True
    kept = {n["path"] for n in graph["nodes"]}
    # Edges into a note past the cap go with it; nothing points outside the node set.
    assert all(e["src"] in kept for e in graph["edges"])
    assert all(e["dst"] in kept for e in graph["edges"] if "dst" in e)
    assert len(graph["edges"]) == TREE_MAX_NOTES - 1


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong-token-" + "y" * 32}, {"Authorization": AUTH["Authorization"][7:]}],
)
async def test_the_graph_needs_the_token(client, vault: Path, headers):
    write(vault, "Library/CCRU.md", note())
    resp = await client.get("/v1/knowledge/graph", headers=headers)
    assert resp.status == 401
    assert "CCRU" not in await resp.text()


async def test_logs_carry_no_path_title_or_link_text(client, vault: Path, caplog):
    title = "Секретный узел линзы"
    wanted = "Желанная заметка"
    hidden = "Скрытая личная"
    write(vault, f"Lens/{title}.md", note(None, f"[[{wanted}]] [[{hidden}]]\n", props=f"summary: {title}\n"))
    write(vault, f"Life/{hidden}.md", note())
    with caplog.at_level(logging.DEBUG):
        resp = await client.get("/v1/knowledge/graph", headers=AUTH)
    assert resp.status == 200
    formatter = JsonFormatter()
    logged = "\n".join(
        part
        for record in caplog.records
        if record.name.startswith("vaultd")
        for part in (record.getMessage(), str(record.__dict__), formatter.format(record))
    )
    for secret in (title, wanted, hidden, "Lens/"):
        assert secret not in logged
    events = [r for r in caplog.records if r.__dict__.get("event") == "knowledge_graph"]
    assert len(events) == 1
    assert events[0].__dict__["count"] == 1
    routes = {r.__dict__.get("route") for r in caplog.records if r.getMessage() == "request"}
    assert "/v1/knowledge/graph" in routes


# -- typed edges from properties (anchor-vault-org-plan.md section 3.1) --------------

TYPED_KEYS = ("author", "extends", "opposes", "answers")


def _typed(key: str, value: str) -> str:
    return note(None, "Body without links.\n", props=f"{key}: {value}\n")


@pytest.mark.parametrize("key", TYPED_KEYS)
@pytest.mark.parametrize(
    "value",
    ['"[[Ashby]]"', '["[[Ashby]]"]', '\n  - "[[Ashby|W. R. Ashby]]"\n  - "[[Beer#Viable]]"'],
    ids=["string", "list", "block-list"],
)
async def test_each_typed_key_gives_an_edge_of_its_type(client, vault: Path, key: str, value: str):
    write(vault, "Lens/Cybernetics.md", _typed(key, value))
    write(vault, "Lens/People/Ashby.md", note())
    write(vault, "Lens/People/Beer.md", note())
    expected = [{"src": "Lens/Cybernetics.md", "dst": "Lens/People/Ashby.md", "type": key}]
    if "Beer" in value:
        expected.append({"src": "Lens/Cybernetics.md", "dst": "Lens/People/Beer.md", "type": key})
    assert _edges_of(await _graph(client), "Lens/Cybernetics.md") == expected


async def test_typed_edges_follow_the_body_and_the_key_order(client, vault: Path):
    props = (
        'answers: "[[Problem]]"\nopposes: ["[[Rival]]", "[[Other rival]]"]\n'
        'extends: "[[Parent]]"\nauthor: "[[Ashby]]"\n'
    )
    write(vault, "Lens/Cybernetics.md", note(None, "Body [[Parent]].\n", props=props))
    for name in ("Problem", "Rival", "Other rival", "Parent"):
        write(vault, f"Lens/{name}.md", note())
    write(vault, "Lens/People/Ashby.md", note())
    edges = _edges_of(await _graph(client), "Lens/Cybernetics.md")
    assert [(e["dst"].rsplit("/", 1)[-1], e["type"]) for e in edges] == [
        ("Parent.md", "link"),
        ("Ashby.md", "author"),
        ("Parent.md", "extends"),
        ("Rival.md", "opposes"),
        ("Other rival.md", "opposes"),
        ("Problem.md", "answers"),
    ]


async def test_a_body_link_and_a_property_to_the_same_note_are_two_edges(client, vault: Path):
    write(vault, "Lens/Cybernetics.md", note(None, "By [[Ashby]].\n", props='author: "[[Ashby]]"\n'))
    write(vault, "Lens/People/Ashby.md", note())
    assert _edges_of(await _graph(client), "Lens/Cybernetics.md") == [
        {"src": "Lens/Cybernetics.md", "dst": "Lens/People/Ashby.md", "type": "link"},
        {"src": "Lens/Cybernetics.md", "dst": "Lens/People/Ashby.md", "type": "author"},
    ]


async def test_typed_edges_dedup_on_src_dst_and_type(client, vault: Path):
    props = (
        'author: ["[[Ashby]]", "[[ashby]]", "[[Lens/People/Ashby|Эшби]]"]\n'
        'opposes: ["[[Wanted]]", "[[Wanted]]"]\n'
        'extends: ["[[Тайный]]", "[[Тайный]]"]\n'
        'answers: ["[[Тайный]]"]\n'
    )
    write(vault, "Lens/Cybernetics.md", note(None, "[[Wanted]] [[Тайный]]\n", props=props))
    write(vault, "Lens/People/Ashby.md", note())
    write(vault, "Life/Тайный.md", note())
    raw = await (await client.get("/v1/knowledge/graph", headers=AUTH)).text()
    assert _edges_of(json.loads(raw), "Lens/Cybernetics.md") == [
        {"src": "Lens/Cybernetics.md", "unresolved": "Wanted", "type": "link"},
        {"src": "Lens/Cybernetics.md", "outside": True, "type": "link"},
        {"src": "Lens/Cybernetics.md", "dst": "Lens/People/Ashby.md", "type": "author"},
        {"src": "Lens/Cybernetics.md", "outside": True, "type": "extends"},
        {"src": "Lens/Cybernetics.md", "unresolved": "Wanted", "type": "opposes"},
        {"src": "Lens/Cybernetics.md", "outside": True, "type": "answers"},
    ]
    assert "Тайный" not in raw
    assert json.dumps("Тайный")[1:-1] not in raw


async def test_a_typed_link_to_nothing_is_unresolved(client, vault: Path):
    write(vault, "Library/Book.md", _typed("answers", '"[[Dark room problem]]"'))
    assert _edges_of(await _graph(client), "Library/Book.md") == [
        {"src": "Library/Book.md", "unresolved": "Dark room problem", "type": "answers"}
    ]


@pytest.mark.parametrize("name", sorted(HIDDEN))
async def test_a_typed_link_to_a_hidden_note_is_outside_and_names_nothing(client, vault: Path, name: str):
    hidden_rel, content = HIDDEN[name]
    hidden_title = hidden_rel.rsplit("/", 1)[-1][: -len(".md")]
    write(vault, hidden_rel, content)
    write(vault, "Lens/Cybernetics.md", _typed("opposes", f'["[[{hidden_title}|ярлык]]"]'))
    raw = await (await client.get("/v1/knowledge/graph", headers=AUTH)).text()
    graph = json.loads(raw)
    assert _edges_of(graph, "Lens/Cybernetics.md") == [
        {"src": "Lens/Cybernetics.md", "outside": True, "type": "opposes"}
    ]
    assert set(_edges_of(graph, "Lens/Cybernetics.md")[0]) == {"src", "outside", "type"}
    for secret in (hidden_title, hidden_rel, "ярлык"):
        assert secret not in raw
        assert json.dumps(secret)[1:-1] not in raw


async def test_typed_attachments_self_links_and_heading_links_are_not_edges(client, vault: Path):
    props = (
        'author: ["![[portrait.png]]", "[[paper.PDF]]", "[[Cybernetics]]", "[[#Top]]", "[[Ashby]]"]\n'
    )
    write(vault, "Lens/Cybernetics.md", note(None, "Body.\n", props=props))
    write(vault, "Lens/People/Ashby.md", note())
    assert _edges_of(await _graph(client), "Lens/Cybernetics.md") == [
        {"src": "Lens/Cybernetics.md", "dst": "Lens/People/Ashby.md", "type": "author"}
    ]


async def test_other_keys_and_other_shapes_are_ignored(client, vault: Path):
    props = (
        'related: "[[Ashby]]"\n'
        'up: ["[[Ashby]]"]\n'
        'Author: "[[Ashby]]"\n'
        "extends: 3\n"
        "opposes: {a: '[[Ashby]]'}\n"
        "answers: [1, [\"[[Ashby]]\"], \"plain text, no link\"]\n"
        "author: Ashby\n"
    )
    write(vault, "Lens/Cybernetics.md", note(None, "Body.\n", props=props))
    write(vault, "Lens/People/Ashby.md", note())
    assert _edges_of(await _graph(client), "Lens/Cybernetics.md") == []


@pytest.mark.parametrize("value", ["[[Ashby]]", "[[[Ashby]], [[Beer]]]", "\n  - [[Ashby]]"])
async def test_an_unquoted_typed_link_is_ignored(client, vault: Path, value):
    """Unquoted, `[[Ashby]]` is YAML for a nested list, not a string, so
    it gives no edge (plan section 3.1: anything else is ignored
    silently). The README tells the user to quote it."""
    write(vault, "Lens/Cybernetics.md", note(None, "Body.\n", props=f"author: {value}\n"))
    write(vault, "Lens/People/Ashby.md", note())
    write(vault, "Lens/People/Beer.md", note())
    graph = await _graph(client)
    # The note parses and is visible: its empty edge list is a real result.
    assert "Lens/Cybernetics.md" in {node["path"] for node in graph["nodes"]}
    assert _edges_of(graph, "Lens/Cybernetics.md") == []


async def test_a_hidden_notes_typed_properties_are_never_edges(client, vault: Path):
    write(vault, "Library/CCRU.md", note())
    write(vault, "Life/Партнёр.md", note(None, props='author: "[[CCRU]]"\nopposes: "[[Wanted from personal]]"\n'))
    write(vault, "Lens/Private.md", note("personal", props='extends: "[[Wanted from marked]]"\n'))
    raw = await (await client.get("/v1/knowledge/graph", headers=AUTH)).text()
    assert json.loads(raw)["edges"] == []
    assert "Wanted from" not in raw


async def test_typed_edges_into_a_note_past_the_cap_are_dropped(client, vault: Path):
    for i in range(TREE_MAX_NOTES + 1):
        write(vault, f"Library/N{i:04d}.md", note())
    last = f"N{TREE_MAX_NOTES:04d}"
    write(vault, "Library/A0000.md", note(None, "Body.\n", props=f'extends: ["[[{last}]]", "[[N0001]]"]\n'))
    graph = await _graph(client)
    assert graph["truncated"] is True
    assert _edges_of(graph, "Library/A0000.md") == [
        {"src": "Library/A0000.md", "dst": "Library/N0001.md", "type": "extends"}
    ]


# -- domains in node metadata (anchor-vault-org-plan.md section 3.2) ---------------------


async def test_a_node_carries_its_domains(client, vault: Path):
    write(vault, "Lens/Cybernetics.md", note(None, props="domain: ' Technics '\ndomain2: mind\n"))
    write(vault, "Library/Odd.md", note(None, props="domain: [mind]\ndomain2: [art, mind]\n"))
    write(vault, "Library/Bare.md", note())
    nodes = {n["path"]: n for n in (await _graph(client))["nodes"]}
    assert (nodes["Lens/Cybernetics.md"]["domain"], nodes["Lens/Cybernetics.md"]["domain2"]) == ("technics", "mind")
    assert (nodes["Library/Odd.md"]["domain"], nodes["Library/Odd.md"]["domain2"]) == (None, None)
    assert (nodes["Library/Bare.md"]["domain"], nodes["Library/Bare.md"]["domain2"]) == (None, None)
