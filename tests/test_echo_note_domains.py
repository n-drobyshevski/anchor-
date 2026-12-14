"""Echo's own notes carry the vault's organisation (anchor-vault-org-plan.md
section 7, milestone V4).

Pinned here, for both `render` (research adopted «в Inbox») and
`render_draft` («набросать»):

- `domain` is the most common `domain` among the lens notes, ties to the
  first in `titles` order, and the key is left out when none has one;
- `domain2` only when another domain is held by at least 2 of the notes
  (as their `domain` or `domain2`, a note counting once), the most common
  such, ties again by `titles` order; never without `domain`, never equal
  to it, never a list;
- `tags: [resource]` always, and the «Линза:» line stays;
- only the six domains count;
- the frontmatter is exactly the keys vaultd's inbox route takes.

Pure: every title is synthetic.
"""

from __future__ import annotations

import pytest
import yaml

from app.core import echo_note


class _Card:
    text = "Синтетический тезис."
    quote = "Синтетическая цитата."
    source_url = "https://example.org/a"
    tier = ""
    corroboration = None
    corroborating_url = None
    corroborating_quote = None


TITLES = ("A", "B", "C", "D")


def _research(domains, titles=TITLES) -> str:
    return echo_note.render(gap_id=5, titles=titles[: len(domains)], cards=[_Card()], domains=domains)


def _draft(domains, titles=TITLES) -> str:
    return echo_note.render_draft(gap_id=5, titles=titles[: len(domains)], body="Текст.", domains=domains)


RENDERERS = pytest.mark.parametrize("render", [_research, _draft], ids=["render", "render_draft"])


def _front(content: str) -> dict:
    head, _sep, _body = content.partition("\n---\n")
    return yaml.safe_load(head.removeprefix("---\n"))


@pytest.mark.parametrize(
    ("domains", "expected"),
    [
        # Majority.
        ([("mind", None), ("art", None), ("mind", None)], ("mind", None)),
        ([("art", None), ("mind", None), ("mind", None)], ("mind", None)),
        # Tie: the first in titles order.
        ([("art", None), ("mind", None)], ("art", None)),
        ([("mind", None), ("art", None), ("art", None), ("mind", None)], ("mind", "art")),
        # A note without one does not count; none at all, no key.
        ([(None, None), ("politics", None)], ("politics", None)),
        ([(None, None), (None, None)], (None, None)),
        ([], (None, None)),
        # Only the six count.
        ([("cooking", None), ("Mind", None), ("art", None)], ("art", None)),
        # domain2 never stands in for a missing domain.
        ([(None, "mind"), (None, "mind")], (None, None)),
        # domain2: another domain held by at least 2 notes.
        ([("mind", None), ("art", None), ("art", None), ("mind", None), ("mind", None)], ("mind", "art")),
        ([("mind", None), ("art", None)], ("mind", None)),
        ([("mind", "philosophy"), ("mind", "philosophy")], ("mind", "philosophy")),
        ([("mind", "philosophy"), ("philosophy", None), ("mind", None)], ("mind", "philosophy")),
        # One note holding it is not "clearly present".
        ([("mind", "philosophy"), ("mind", None)], ("mind", None)),
        # A note counts once: its domain2 equal to its domain is one holding.
        ([("mind", "art"), ("art", "art"), ("mind", None)], ("mind", "art")),
        ([("mind", None), ("religion", "religion"), ("mind", None)], ("mind", None)),
        # domain2 ties go to the first note (in titles order) holding it,
        # and within one note its domain before its domain2.
        ([("mind", "politics"), ("mind", "art"), ("art", None), ("politics", None)], ("mind", "politics")),
        ([("mind", None), ("art", "politics"), ("politics", "art")], ("mind", "art")),
        # The chosen domain is never also domain2.
        ([("mind", "mind"), ("mind", "mind")], ("mind", None)),
    ],
)
def test_pick_domains(domains, expected):
    assert echo_note.pick_domains(domains) == expected


@RENDERERS
def test_domain_by_majority(render):
    front = _front(render([("art", None), ("mind", None), ("mind", None)]))
    assert front["domain"] == "mind" and "domain2" not in front


@RENDERERS
def test_tie_goes_to_the_first_in_titles_order(render):
    assert _front(render([("politics", None), ("art", None)]))["domain"] == "politics"
    assert _front(render([("art", None), ("politics", None)]))["domain"] == "art"


@RENDERERS
def test_no_domain_key_when_no_note_has_one(render):
    for domains in ([], [(None, None)], [(None, None), (None, "mind")], [("unknown", None)]):
        front = _front(render(domains))
        assert "domain" not in front and "domain2" not in front
        assert front["tags"] == ["resource"]


@RENDERERS
def test_domain2_only_when_held_by_two_notes(render):
    front = _front(render([("mind", "philosophy"), ("philosophy", None), ("mind", None)]))
    assert (front["domain"], front["domain2"]) == ("mind", "philosophy")
    assert isinstance(front["domain2"], str)
    assert "domain2" not in _front(render([("mind", "philosophy"), ("mind", None)]))


@RENDERERS
def test_tags_resource_and_the_lens_line(render):
    content = render([("mind", None), ("art", None)])
    assert "\ntags: [resource]\n" in content
    assert _front(content)["tags"] == ["resource"]
    assert "Линза: [[A]] · [[B]]" in content


@RENDERERS
def test_the_keys_are_exactly_what_vaultd_takes(render):
    """vaultd/vaultd/echo.py: `anchor`, `source_urls`, `gap`, plus
    `domain`, `domain2` (one of the six, plain strings, domain2 only
    beside a different domain) and `tags` exactly `[resource]`."""
    for domains in ([], [("mind", None)], [("mind", "art"), ("art", None), ("mind", None)]):
        front = _front(render(domains))
        assert {"anchor", "source_urls", "gap"} <= set(front) <= {
            "anchor", "source_urls", "gap", "domain", "domain2", "tags"
        }
        assert front["anchor"] == "knowledge" and front["tags"] == ["resource"]
        assert front.get("domain") in echo_note.DOMAINS | {None}
        assert front.get("domain2") in echo_note.DOMAINS | {None}
        if "domain2" in front:
            assert front["domain2"] != front["domain"]


def test_without_domains_the_note_is_unchanged_but_for_the_tag():
    """Callers that pass no domains (old tests, a gap whose notes left)
    still get a valid note: no domain key, the resource tag."""
    content = echo_note.render_draft(gap_id=1, titles=["A"], body="Текст.")
    assert content.startswith("---\nanchor: knowledge\ntags: [resource]\nsource_urls: []\ngap: 1\n---\n")


def test_the_targets_carry_titles_and_domains_and_nothing_else_about_notes():
    """app/vault/lens.py: `research_target` and `draft_target` gained the
    lens notes' domains, and no other field about any note (DraftTarget's
    paths and hashes were already there, for the link line's CAS)."""
    import dataclasses

    from app.vault import lens

    assert [f.name for f in dataclasses.fields(lens.ResearchTarget)] == [
        "gap_id", "kind", "title", "titles", "domains"
    ]
    assert [f.name for f in dataclasses.fields(lens.DraftTarget)] == [
        "draft_id", "gap_id", "kind", "status", "text", "paths", "titles", "shas",
        "gap_kind", "gap_title", "domains",
    ]
