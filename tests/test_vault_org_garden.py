"""V2 of anchor-vault-org-plan.md: the lens garden follows the vault's
rules (section 4; the tests section 10 asks for, plus the rest of V2).

- Lens graph: typed edges count everywhere, and a concept whose only
  edge is `author` is not an orphan and its person is not «без понятий».
- Garden input: every note carries `domain` and `domain2`, its
  cross-domain link count and its `opposes` partners; every cluster its
  dominant domain (majority, a tie to the lowest member id, None when no
  member has one).
- `validate`: a `missing_note` with one source is dropped and counted,
  and the run still records the rest; a cross-domain `link` onto a full
  «Мостики» is dropped; a `tension` on an `opposes` pair is dropped.
- The lens version changes when a lens note's domain does.

All titles are synthetic or public-knowledge names; domains are the six
of the plan's section 1.2.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging

from conftest import FakeLLMProvider
from sqlalchemy import select

from app.core import lens_graph as g
from app.core.idle import lens_garden
from app.db.models import LensNote, NoteLink, VaultFile
from app.vault import lens
from tests.test_lens_garden_idle import KNOWLEDGE_TITLE, _reply, _run, _seed

NOW = datetime.datetime(2026, 9, 30, 12, 0, tzinfo=datetime.timezone.utc)


@dataclasses.dataclass(frozen=True)
class Note:
    id: int
    file_id: int
    kind: str
    title: str
    aliases: tuple[str, ...] = ()
    summary: str | None = None
    body: str = ""
    updated_at: datetime.datetime = NOW
    domain: str | None = None
    domain2: str | None = None


@dataclasses.dataclass(frozen=True)
class View:
    notes: tuple[Note, ...]
    edges: tuple[tuple[int, int], ...] = ()
    outside: dict = dataclasses.field(default_factory=dict)
    unresolved: tuple[tuple[int, str], ...] = ()
    knowledge_titles: dict = dataclasses.field(default_factory=dict)
    version_id: int | None = None
    edge_types: dict = dataclasses.field(default_factory=dict)
    knowledge_domains: dict = dataclasses.field(default_factory=dict)


def note(i: int, title: str, **kwargs) -> Note:
    """Lens note `i` lives in vault file `100 + i`."""
    kwargs.setdefault("kind", "concept")
    return Note(id=i, file_id=100 + i, title=title, **kwargs)


def f(i: int) -> int:
    return 100 + i


def view(notes, typed=(), **kwargs) -> View:
    """`typed`: (a, b, type) between lens notes a -> b."""
    edges = list(kwargs.pop("edges", ()))
    types: dict[tuple[int, int], set[str]] = {}
    for a, b, kind in typed:
        edges.append((f(a), f(b)))
        types.setdefault((f(a), f(b)), set()).add(kind)
    for pair in edges:
        if pair not in types:
            types[pair] = {"link"}
    return View(
        notes=tuple(notes),
        edges=tuple(sorted(set(edges))),
        edge_types={pair: tuple(sorted(kinds)) for pair, kinds in types.items()},
        **kwargs,
    )


# --- the lens graph (section 10: "Lens graph") -------------------------------------


def test_a_concept_whose_only_edge_is_author_is_not_an_orphan_and_its_person_has_a_concept():
    v = view(
        [note(1, "Free Energy Principle"), note(2, "Karl Friston", kind="person"), note(3, "Lonely")],
        typed=[(1, 2, "author")],
    )
    graph = g.build_graph(v)
    assert g.orphans(graph) == (3,)
    people, concepts = g.people_without_concepts(graph)
    assert people == ()
    assert concepts == (3,)
    # Not a dead end either: the author edge is a resolved out-edge.
    assert 1 not in g.dead_ends(graph)


def test_every_edge_type_counts_for_orphans_dead_ends_and_people():
    for kind in ("link", "author", "extends", "opposes", "answers"):
        v = view(
            [note(1, "A"), note(2, "B", kind="person"), note(3, "C")],
            typed=[(1, 2, kind), (2, 3, kind)],
        )
        graph = g.build_graph(v)
        assert g.orphans(graph) == (), kind
        assert g.dead_ends(graph) == (3,), kind
        assert g.people_without_concepts(graph) == ((), ()), kind


def test_a_view_without_types_reads_every_edge_as_a_link():
    @dataclasses.dataclass(frozen=True)
    class Old:
        notes: tuple
        edges: tuple
        outside: dict = dataclasses.field(default_factory=dict)
        unresolved: tuple = ()
        knowledge_titles: dict = dataclasses.field(default_factory=dict)

    graph = g.build_graph(Old(notes=(note(1, "A"), note(2, "B")), edges=((f(1), f(2)),)))
    assert graph.types == {(f(1), f(2)): frozenset({"link"})}
    assert graph.domains == {}
    assert g.opposed(graph, 1, 2) is False


def test_dominant_domain_by_majority_tie_to_the_lowest_member_and_none_without_any():
    notes = [
        note(1, "A", domain="mind"),
        note(2, "B", domain="philosophy"),
        note(3, "C", domain="philosophy"),
        note(4, "D"),
        note(5, "E", domain="art"),
        note(6, "F", domain="politics"),
    ]
    graph = g.build_graph(view(notes))
    assert g.dominant_domain(graph, (1, 2, 3, 4)) == "philosophy"
    # A tie: the tied domain of the lowest id wins, whatever the order given.
    assert g.dominant_domain(graph, (6, 5)) == "art"
    assert g.dominant_domain(graph, (1, 2)) == "mind"
    assert g.dominant_domain(graph, (3, 1, 2)) == "philosophy"
    # domain2 never votes; no member with a domain: None.
    only_second = g.build_graph(view([note(1, "A", domain2="art"), note(2, "B")]))
    assert g.dominant_domain(only_second, (1, 2)) is None


def test_cross_domain_links_count_text_links_into_another_domain_knowledge_included():
    v = view(
        [
            note(1, "A", domain="mind"),
            note(2, "B", domain="philosophy"),
            note(3, "C", domain="mind"),
            note(4, "D"),
            note(5, "E", domain="art"),
            note(6, "F"),
        ],
        typed=[(1, 2, "link"), (1, 3, "link"), (1, 4, "link"), (1, 5, "extends"), (6, 2, "link")],
        edges=[(f(1), 900), (f(1), 901), (902, f(1))],
        knowledge_domains={900: "religion", 901: "mind", 902: "art"},
    )
    graph = g.build_graph(v)
    # 2 (philosophy) and the knowledge note 900 (religion): a same-domain
    # note, a note without a domain, a typed property and an incoming
    # link do not count.
    assert g.cross_domain_links(graph, 1) == 2
    assert g.cross_domain_links(graph, 6) == 0  # no domain of its own
    assert g.cross_domain(graph, 1, 2) is True
    assert g.cross_domain(graph, 1, 3) is False
    assert g.cross_domain(graph, 1, 4) is False


def test_opposed_reads_either_direction():
    graph = g.build_graph(view([note(1, "A"), note(2, "B"), note(3, "C")], typed=[(2, 1, "opposes"), (1, 3, "link")]))
    assert g.opposed(graph, 1, 2) and g.opposed(graph, 2, 1)
    assert not g.opposed(graph, 1, 3)


# --- the garden's input (section 10: "domains present in the input") ---------------


def _prepared(**kwargs) -> lens_garden.Prepared:
    """Clusters {1, 2} (philosophy) and {3, 4} (mind, one note without a
    domain), an orphan 5 (art), and 6 (mind) opposing 1. Note 1 already
    links two notes of other domains (a knowledge note among them)."""
    shared = "гомеостат регулятор разнообразие ультрастабильность"
    notes = (
        note(1, "Кибернетика", body=shared, domain="philosophy", domain2="technics"),
        note(2, "Росс Эшби", kind="person", body=shared, domain="philosophy"),
        note(3, "Стаффорд Бир", kind="person", body=shared, domain="mind"),
        note(4, "Жизнеспособная система", body=shared),
        note(5, "Норберт Винер", kind="person", body="Он писал о кибернетике.", domain="art"),
        note(6, "Энактивизм", body="Другой взгляд.", domain="mind"),
    )
    v = view(
        notes,
        typed=[(2, 1, "link"), (4, 3, "link"), (6, 1, "opposes"), (1, 6, "link")],
        edges=[(f(1), 900)],
        knowledge_titles={900: KNOWLEDGE_TITLE},
        knowledge_domains={900: "religion"},
        **kwargs,
    )
    return lens_garden.prepare(v, (), now=NOW)


def test_every_note_and_cluster_in_the_input_carries_its_domain():
    prepared = _prepared()
    document = json.loads(prepared.input_json)
    by_id = {entry["id"]: entry for entry in document["notes"]}
    assert (by_id[1]["domain"], by_id[1]["domain2"]) == ("philosophy", "technics")
    assert (by_id[4]["domain"], by_id[4]["domain2"]) == (None, None)
    assert by_id[1]["cross_domain_links"] == 2  # 6 (mind) and the knowledge note
    assert by_id[2]["cross_domain_links"] == 0
    assert by_id[1]["opposes"] == [6] and by_id[6]["opposes"] == [1]
    assert by_id[2]["opposes"] == []
    clusters = {tuple(c["members"]): c["domain"] for c in document["clusters"]}
    assert clusters[(3, 4)] == "mind"
    assert all("domain" in c for c in document["clusters"])
    # Still lens-only: the knowledge note's title and domain never go.
    assert KNOWLEDGE_TITLE not in prepared.input_json
    assert "religion" not in prepared.input_json


def test_the_prompt_states_the_vault_rules():
    text = lens_garden.prompt()
    assert "от 2 до 5" in text
    assert "«Мостики»" in text
    assert "moc" in text and "часть курса" in text
    assert "cross_domain_links" in text and "меньше 2" in text
    assert "`opposes`" in text
    assert "разными преобладающими доменами" in text
    assert "{" not in text.replace("{id, name}", "")


# --- validate (section 10: "Garden") ------------------------------------------------


def _gap(kind="link", note_ids=(5, 1), cluster_ids=(), title=None, detail="Одно предложение.") -> dict:
    return {
        "kind": kind, "note_ids": list(note_ids), "cluster_ids": list(cluster_ids),
        "title": title, "detail": detail,
    }


def test_a_missing_note_with_one_source_is_dropped_and_counted_and_the_rest_kept():
    plan = lens_garden.validate(
        {
            "clusters": [],
            "gaps": [
                _gap(kind="missing_note", note_ids=(5,), title="Обратная связь"),
                _gap(kind="missing_note", note_ids=(5, 2), title="Гомеостаз"),
                _gap(kind="link", note_ids=(5, 2)),
            ],
        },
        _prepared(),
    )
    assert [gap.kind for gap in plan.gaps] == ["missing_note", "link"]
    assert plan.gaps[0].note_ids == (5, 2)
    assert plan.proposed == 3 and plan.invalid == 1
    assert plan.dropped == {lens_garden.DROP_FEW_SOURCES: 1}


def test_a_cross_domain_link_onto_a_full_side_is_dropped():
    prepared = _prepared()
    # 1 (philosophy) already has two cross-domain links; 3 is mind.
    plan = lens_garden.validate({"clusters": [], "gaps": [_gap(note_ids=(3, 1))]}, prepared)
    assert plan.gaps == () and plan.dropped == {lens_garden.DROP_BRIDGES_FULL: 1}
    # The other way round too.
    plan = lens_garden.validate({"clusters": [], "gaps": [_gap(note_ids=(1, 3))]}, prepared)
    assert plan.gaps == () and plan.dropped == {lens_garden.DROP_BRIDGES_FULL: 1}


def test_a_cross_domain_link_with_room_and_a_same_domain_link_are_kept():
    prepared = _prepared()
    # 5 (art) and 3 (mind): neither has a cross-domain link yet.
    # 2 and 1 are both philosophy, and 1's full «Мостики» does not matter.
    # 4 has no domain: never cross-domain.
    payload = {
        "clusters": [],
        "gaps": [_gap(note_ids=(5, 3)), _gap(note_ids=(4, 1)), _gap(note_ids=(5, 4))],
    }
    plan = lens_garden.validate(payload, prepared)
    assert [gap.note_ids for gap in plan.gaps] == [(5, 3), (4, 1), (5, 4)]
    assert plan.invalid == 0 and plan.dropped == {}


def test_a_tension_on_an_opposes_pair_is_dropped_either_way():
    prepared = _prepared()
    for pair in ((1, 6), (6, 1)):
        plan = lens_garden.validate({"clusters": [], "gaps": [_gap(kind="tension", note_ids=pair)]}, prepared)
        assert plan.gaps == () and plan.dropped == {lens_garden.DROP_OPPOSED: 1}
    plan = lens_garden.validate({"clusters": [], "gaps": [_gap(kind="tension", note_ids=(2, 6))]}, prepared)
    assert len(plan.gaps) == 1 and plan.dropped == {}


# --- the database side ------------------------------------------------------------


async def _set_domains(sessionmaker, files: dict[int, tuple[str | None, str | None]]) -> None:
    async with sessionmaker() as session:
        for file_id, (domain, domain2) in files.items():
            row = await session.get(VaultFile, file_id)
            row.domain, row.domain2 = domain, domain2
        await session.commit()


async def test_garden_view_carries_domains_edge_types_and_knowledge_domains(sessionmaker):
    seeded = await _seed(sessionmaker)
    fs = seeded.files
    await _set_domains(
        sessionmaker,
        {
            fs["Кибернетика"]: ("philosophy", "technics"),
            fs["Росс Эшби"]: ("mind", None),
            seeded.knowledge_file: ("religion", None),
        },
    )
    async with sessionmaker() as session:
        session.add(NoteLink(src_file_id=fs["Кибернетика"], dst_file_id=fs["Росс Эшби"], type="author"))
        session.add(NoteLink(src_file_id=fs["Росс Эшби"], dst_file_id=fs["Кибернетика"], type="opposes"))
        await session.commit()
        v = await lens.garden_view(session)
    by_title = {n.title: n for n in v.notes}
    assert (by_title["Кибернетика"].domain, by_title["Кибернетика"].domain2) == ("philosophy", "technics")
    assert (by_title["Гомеостат"].domain, by_title["Гомеостат"].domain2) == (None, None)
    assert v.edge_types[(fs["Росс Эшби"], fs["Кибернетика"])] == ("link", "opposes")
    assert v.edge_types[(fs["Кибернетика"], fs["Росс Эшби"])] == ("author",)
    assert set(v.edge_types) == set(v.edges)
    assert v.knowledge_domains == {seeded.knowledge_file: "religion"}


async def test_a_domain_change_is_a_new_lens_version(sessionmaker):
    seeded = await _seed(sessionmaker)
    async with sessionmaker() as session:
        before = (await lens._current_version(session))[0]
    await _set_domains(sessionmaker, {seeded.files["Кибернетика"]: ("philosophy", None)})
    async with sessionmaker() as session:
        with_domain = (await lens._current_version(session))[0]
    await _set_domains(sessionmaker, {seeded.files["Кибернетика"]: ("philosophy", "mind")})
    async with sessionmaker() as session:
        with_second = (await lens._current_version(session))[0]
    assert len({before, with_domain, with_second}) == 3
    await _set_domains(sessionmaker, {seeded.files["Кибернетика"]: (None, None)})
    async with sessionmaker() as session:
        assert (await lens._current_version(session))[0] == before


def test_version_hash_without_domains_is_unchanged():
    assert lens.version_hash(["h1"], [("A", "B")]) == lens.version_hash(["h1"], [("A", "B")], [])
    assert lens.version_hash(["h1"], [], [("A", None, None)]) == lens.version_hash(["h1"], [])
    assert lens.version_hash(["h1"], [], [("A", "art", None)]) != lens.version_hash(["h1"], [])


async def test_a_run_drops_a_one_source_missing_note_logs_a_count_and_records_the_rest(
    sessionmaker, caplog, monkeypatch
):
    # Alembic's in-process run disables existing loggers: re-enable.
    monkeypatch.setattr(logging.getLogger(lens_garden.__name__), "disabled", False)
    seeded = await _seed(sessionmaker)
    ids = seeded.ids
    await _set_domains(sessionmaker, {seeded.files["Кибернетика"]: ("philosophy", None)})
    provider = FakeLLMProvider(
        text=_reply(
            [
                _gap(kind="missing_note", note_ids=(ids["Кибернетика"],), title="Обратная связь одна"),
                _gap(note_ids=(ids["Норберт Винер"], ids["Кибернетика"])),
            ]
        )
    )
    with caplog.at_level(logging.INFO, logger="app.core.idle.lens_garden"):
        result = await _run(sessionmaker, provider)
    assert result.proposed == 2 and result.invalid == 1 and result.new == 1
    async with sessionmaker() as session:
        (gap,) = await lens.known_gaps(session)
        assert gap.kind == "link"
    (sent,) = provider.received_messages
    document = json.loads(sent[1].content)
    by_title = {entry["title"]: entry for entry in document["notes"]}
    assert by_title["Кибернетика"]["domain"] == "philosophy"
    assert all({"domain", "domain2", "cross_domain_links", "opposes"} <= set(e) for e in document["notes"])
    (record,) = [r for r in caplog.records if r.getMessage() == "lens garden dropped proposals"]
    assert record.event == lens_garden.DROP_FEW_SOURCES and record.dropped == 1
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "Обратная связь одна" not in logged and "Кибернетика" not in logged


async def test_lens_notes_rows_are_untouched_by_the_domain_join(sessionmaker):
    """The view's outer join never drops or doubles a lens note."""
    await _seed(sessionmaker)
    async with sessionmaker() as session:
        count = len((await session.execute(select(LensNote.id))).all())
        assert len((await lens.garden_view(session)).notes) == count == 4
