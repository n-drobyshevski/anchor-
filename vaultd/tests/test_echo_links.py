"""Echo's link sentence in two lens notes (lens_links.py, `POST /v1/echo/links`).

Pinned here: the route exists only with VAULT_LENS_LINKS on; both notes
get the sentence `[[Other]] — reason`, placed by the vault's link
grammar (anchor-vault-org-plan.md section 1.4, the owner's decision):
a paragraph at the end of the note's text when the two notes share a
domain or either has none (before a trailing «## Мостики» or old
«## Связи» section), an item `- [[Other]] — reason` under «## Мостики»
when their domains differ (the heading created when missing), never a
«## Связи» line; the file's own line ending kept, stamped `echo` with
the lens mark untouched; a note that already links the other (in its
text, its «Мостики» or an old «Связи» footer) is skipped, both linked
writes nothing; a «Мостики» that already holds two links refuses the
whole request with 409 `bridges_full` and nothing written; compare-and-
swap on both, and a failed second write puts the first back; every
other refusal (not a lens note, `Anchor/`, a symlink, the same note, a
bad reason, an unlinkable name) is the bare 403; the changeset is
Echo's own (`purpose: lens_link`), replays, has its own daily cap and
comes back whole through `/v1/undo?writer=echo`; `Anchor/graph.md` is
read only to find prune.py's footer: a paragraph never goes into it, the
line is never something footer pruning removes (else 403), and a
config that does not parse is the bare 403; a `#` line inside fenced
code is no heading; the log carries no path, title or reason.

Every note here is synthetic.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

import aiohttp
import pytest

from tests.conftest import AUTH, TOKEN, StaticStatus, write
from vaultd import lens_links, prune
from vaultd.api import make_app
from vaultd.config import (
    ECHO_CHANGESETS_PER_DAY,
    LENS_LINK_CHANGESETS_PER_DAY,
    LINK_REASON_MAX_CHARS,
    from_env,
)
from vaultd.log import JsonFormatter
from vaultd.store import Conflict

SETTINGS = (
    "---\nanchor: settings\nknowledge_folders: [Library]\nlens_folders: [Lens]\n"
    "personal_folders: [Diary]\nnever_folders: [Secret]\n---\n"
)
REASON = "обе о регуляции через обратную связь"
LINE_TO_B = f"[[Гомеостат]] — {REASON}"
LINE_TO_A = f"[[Кибернетика]] — {REASON}"
ITEM_TO_B = f"- {LINE_TO_B}"
ITEM_TO_A = f"- {LINE_TO_A}"
PATHS = ("Lens/Кибернетика.md", "Lens/Гомеостат.md")


def sha(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
async def links_client(aiohttp_client, store, manifest, undo_store, clock):
    app = make_app(
        token=TOKEN,
        store=store,
        manifest_=manifest,
        status_source=StaticStatus(),
        undo_store=undo_store,
        clock=clock,
        lens_links=True,
    )
    return await aiohttp_client(app)


@pytest.fixture
def base(vault: Path):
    write(vault, "Anchor/settings.md", SETTINGS)
    write(vault, "Lens/Кибернетика.md", "---\ntags: [x]\n---\nНаука об управлении.\n")
    write(vault, "Lens/Гомеостат.md", "---\naliases: [G]\n---\nПрибор Эшби.\n\n## Связи\n\n- [[Эшби]]\n")


def _body(vault: Path, a: str = "Lens/Кибернетика.md", b: str = "Lens/Гомеостат.md", **kw) -> dict:
    body = {
        "notes": [
            {"path": a, "if_sha256": sha((vault / a).read_bytes()) if (vault / a).exists() else "0" * 64},
            {"path": b, "if_sha256": sha((vault / b).read_bytes()) if (vault / b).exists() else "0" * 64},
        ],
        "reason": REASON,
        "changeset": "lens_link_a",
    }
    body.update(kw)
    return body


async def _post(client, body: dict):
    return await client.post("/v1/echo/links", json=body, headers=AUTH)


async def _undo(client, changeset: str):
    return await client.post("/v1/undo", params={"changeset": changeset, "writer": "echo"}, headers=AUTH)


async def _changes(client) -> list[dict]:
    return (await (await client.get("/v1/changes", headers=AUTH)).json())["changes"]


# -- the switch -------------------------------------------------------------------


def test_the_switch_is_read_from_the_environment_and_defaults_off(boot_env) -> None:
    assert from_env(boot_env).lens_links is False
    assert from_env({**boot_env, "VAULT_LENS_LINKS": "on"}).lens_links is True
    assert from_env({**boot_env, "VAULT_LENS_LINKS": "nope"}).lens_links is False


async def test_off_the_route_is_the_404_of_a_route_that_does_not_exist(client, vault: Path, base):
    unknown = await client.post("/v1/nowhere", json={}, headers=AUTH)
    resp = await _post(client, _body(vault))
    assert (resp.status, await resp.text()) == (unknown.status, await unknown.text())
    assert "Гомеостат" not in (vault / "Lens/Кибернетика.md").read_text()


async def test_status_reports_the_switch(client, links_client):
    off = await (await client.get("/v1/status", headers=AUTH)).json()
    on = await (await links_client.get("/v1/status", headers=AUTH)).json()
    assert (off["lens_links"], on["lens_links"]) == (False, True)


async def test_on_the_route_still_needs_the_token(links_client, vault: Path, base):
    resp = await links_client.post("/v1/echo/links", json=_body(vault))
    assert resp.status == 401


# -- the edit ---------------------------------------------------------------------


async def test_both_notes_get_the_line_stamped_echo(links_client, vault: Path, base):
    resp = await _post(links_client, _body(vault))
    assert resp.status == 200
    body = await resp.json()
    a = (vault / "Lens/Кибернетика.md").read_text()
    b = (vault / "Lens/Гомеостат.md").read_text()
    # No domains: a paragraph of its own at the end of the text.
    assert a.endswith(f"Наука об управлении.\n\n{LINE_TO_B}\n")
    # An old «Связи» footer at the end: the paragraph goes before it,
    # and nothing is written into it.
    assert b.endswith(f"Прибор Эшби.\n\n{LINE_TO_A}\n\n## Связи\n\n- [[Эшби]]\n")
    assert a.count("## Связи") == 0 and b.count("## Связи") == 1
    for text in (a, b):
        assert "anchor_edited_by: echo\n" in text
        assert 'anchor_edited_at: "2026-09-26T12:00:00Z"' in text
    assert "tags: [x]\n" in a and "aliases: [G]\n" in b
    assert body["files"] == 2 and body["replayed"] is False
    assert {w["path"]: w["sha256"] for w in body["written"]} == {
        "Lens/Кибернетика.md": sha(a),
        "Lens/Гомеостат.md": sha(b),
    }
    (change,) = await _changes(links_client)
    assert (change["writer"], change["purpose"], change["kind"]) == ("echo", "lens_link", "write")
    assert len(change["files"]) == 2


async def test_the_files_own_line_ending_is_kept(links_client, vault: Path, base):
    write(vault, "Lens/Кибернетика.md", "---\r\ntags: [x]\r\n---\r\nТекст.\r\n\r\n## Связи\r\n- [[Эшби]]\r\n\r\n")
    assert (await _post(links_client, _body(vault))).status == 200
    data = (vault / "Lens/Кибернетика.md").read_bytes()
    assert data.endswith(f"Текст.\r\n\r\n{LINE_TO_B}\r\n\r\n## Связи\r\n- [[Эшби]]\r\n\r\n".encode())


async def test_the_files_own_line_ending_is_kept_under_bridges(links_client, vault: Path, base):
    write(vault, "Lens/Кибернетика.md", "---\r\ndomain: technics\r\n---\r\nТекст.\r\n\r\n## Мостики\r\n- [[Эшби]] — тоже\r\n")
    write(vault, "Lens/Гомеостат.md", "---\ndomain: mind\n---\nПрибор.\n")
    assert (await _post(links_client, _body(vault))).status == 200
    data = (vault / "Lens/Кибернетика.md").read_bytes()
    assert data.endswith(f"## Мостики\r\n- [[Эшби]] — тоже\r\n{ITEM_TO_B}\r\n".encode())


async def test_a_file_without_a_final_newline_and_without_frontmatter(links_client, vault: Path, base):
    write(vault, "Lens/Кибернетика.md", "Без фронтматтера")
    assert (await _post(links_client, _body(vault))).status == 200
    text = (vault / "Lens/Кибернетика.md").read_text()
    assert text.startswith("---\nanchor_edited_by: echo\n")
    assert text.endswith(f"Без фронтматтера\n\n{LINE_TO_B}\n")


async def test_an_old_footer_that_is_not_last_is_just_text(links_client, vault: Path, base):
    write(vault, "Lens/Кибернетика.md", "Текст.\n\n## Связи\n\n- [[Эшби]]\n\n## Источники\n\nкнига\n")
    assert (await _post(links_client, _body(vault))).status == 200
    text = (vault / "Lens/Кибернетика.md").read_text()
    assert text.endswith(f"## Связи\n\n- [[Эшби]]\n\n## Источники\n\nкнига\n\n{LINE_TO_B}\n")


# -- prune.py's footer (Anchor/graph.md): pruning never removes the line ------------


def _simple_items(data: bytes, heading: str, separator: str) -> list[str]:
    """What prune.py could remove from a note: its footer's one-link items."""
    note = prune.parse_note("", data, heading, separator)
    return [item.simple_target for item in note.items if item.simple_target is not None]


async def test_an_unusable_graph_config_refuses(links_client, vault: Path, base):
    """Where prune.py's footer is cannot be known: nothing is written."""
    for config in ("---\nfooter_heading: [1]\n---\n", "---\nunknown_key: 1\n---\n"):
        write(vault, "Anchor/graph.md", config)
        before = {p: (vault / p).read_bytes() for p in PATHS}
        resp = await _post(links_client, _body(vault))
        assert resp.status == 403 and await resp.read() == b""
        assert {p: (vault / p).read_bytes() for p in PATHS} == before
    assert await _changes(links_client) == []


async def test_a_custom_heading_from_graph_md(links_client, vault: Path, base):
    """A note ending with graph.md's own footer: the paragraph goes before
    it, never into it, and the footer prunes nothing of Echo's."""
    write(vault, "Anchor/graph.md", "---\nfooter_heading: '## Ссылки'\nseparator: ' — '\n---\n")
    write(vault, "Lens/Кибернетика.md", "Текст.\n\n## Ссылки\n- [[Эшби]] · [[Бир]]\n")
    assert (await _post(links_client, _body(vault))).status == 200
    data = (vault / "Lens/Кибернетика.md").read_bytes()
    assert data.decode().endswith(f"Текст.\n\n{LINE_TO_B}\n\n## Ссылки\n- [[Эшби]] · [[Бир]]\n")
    assert _simple_items(data, "## Ссылки", " — ") == []
    # Its «## Связи» is not prune.py's footer any more, but the paragraph
    # still goes before a trailing one.
    assert (vault / "Lens/Гомеостат.md").read_text().endswith(f"{LINE_TO_A}\n\n## Связи\n\n- [[Эшби]]\n")


async def test_a_custom_footer_further_up_is_never_written_into(links_client, vault: Path, base):
    """The paragraph would go before a «Мостики» that directly follows
    prune.py's footer, which is the footer's end: it goes before the
    footer's heading instead."""
    write(vault, "Anchor/graph.md", "---\nfooter_heading: '## Ссылки'\nseparator: ' — '\n---\n")
    _pair(
        vault,
        "domain: mind\n",
        "Текст.\n\n## Ссылки\n- [[Эшби]]\n\n## Мостики\n- [[Бир]] — х\n\n## Источники\nкнига\n",
        "domain: mind\n",
    )
    assert (await _post(links_client, _body(vault))).status == 200
    data = (vault / "Lens/Кибернетика.md").read_bytes()
    assert data.decode().endswith(
        f"Текст.\n\n{LINE_TO_B}\n\n## Ссылки\n- [[Эшби]]\n\n## Мостики\n- [[Бир]] — х\n\n## Источники\nкнига\n"
    )
    assert _simple_items(data, "## Ссылки", " — ") == ["Эшби"]


async def test_a_separator_that_would_make_the_line_prunable_refuses(links_client, vault: Path, base):
    """graph.md makes «Мостики» prune.py's footer with ` — ` between items:
    a «Мостики» item would be exactly one link, so nothing is written."""
    write(vault, "Anchor/graph.md", "---\nfooter_heading: '## Мостики'\nseparator: ' — '\n---\n")
    for a_text in ("Текст.\n", "Текст.\n\n## Мостики\n- [[Эшби]], см. выше\n"):
        _pair(vault, "domain: technics\n", a_text, "domain: mind\n")
        before = {p: (vault / p).read_bytes() for p in PATHS}
        resp = await _post(links_client, _body(vault))
        assert resp.status == 403 and await resp.read() == b""
        assert {p: (vault / p).read_bytes() for p in PATHS} == before
    assert await _changes(links_client) == []


async def test_that_separator_leaves_a_paragraph_alone(links_client, vault: Path, base):
    """The same separator with the default footer: the paragraph is never
    in the footer, so it is written, and prunes nothing."""
    write(vault, "Anchor/graph.md", "---\nseparator: ' — '\n---\n")
    assert (await _post(links_client, _body(vault))).status == 200
    data = (vault / "Lens/Гомеостат.md").read_bytes()
    assert data.decode().endswith(f"Прибор Эшби.\n\n{LINE_TO_A}\n\n## Связи\n\n- [[Эшби]]\n")
    # The user's own one-link item, and nothing of Echo's.
    assert _simple_items(data, "## Связи", " — ") == ["Эшби"]


async def test_a_custom_footer_heading_leaves_bridges_alone(links_client, vault: Path, base):
    write(vault, "Anchor/graph.md", "---\nfooter_heading: '## See also'\nseparator: ' — '\n---\n")
    _pair(vault, "domain: technics\n", "Текст.\n", "domain: mind\n")
    assert (await _post(links_client, _body(vault))).status == 200
    assert (vault / PATHS[0]).read_text().endswith(f"Текст.\n\n## Мостики\n{ITEM_TO_B}\n")


def test_prunable_compares_with_what_the_note_held() -> None:
    cfg = prune.Config(heading="## Мостики", separator=" — ")
    old = "Текст.\n\n## Мостики\n- [[Эшби]]\n".encode()
    # A one-link item the note already held is not Echo's doing.
    assert not lens_links.prunable(old, old, cfg)
    assert lens_links.prunable(old, old + "- [[Бир]] — х\n".encode(), cfg)
    assert not lens_links.prunable(old, old + "- [[Бир]], х\n".encode(), cfg)


# -- fenced code: a `#` line inside it is not a heading -------------------------------

FENCE = "```\n# c\n```\n"


async def test_a_bridges_item_never_goes_into_a_code_block(links_client, vault: Path, base):
    _pair(vault, "domain: technics\n", f"Текст.\n\n## Мостики\n- [[Эшби]] — у\n\n{FENCE}", "domain: mind\n")
    assert (await _post(links_client, _body(vault))).status == 200
    text = (vault / PATHS[0]).read_text()
    assert text.endswith(f"## Мостики\n- [[Эшби]] — у\n\n{FENCE}{ITEM_TO_B}\n")
    # prune.py reads the link: the note now links the other.
    assert "Гомеостат" in prune._targets(text)  # noqa: SLF001


async def test_a_paragraph_never_goes_into_a_code_block(links_client, vault: Path, base):
    """A «## Мостики» line inside code is no section to go before."""
    _pair(vault, "", "Текст.\n\n```\n## Мостики\n```\n")
    assert (await _post(links_client, _body(vault))).status == 200
    assert (vault / PATHS[0]).read_text().endswith(f"Текст.\n\n```\n## Мостики\n```\n\n{LINE_TO_B}\n")


async def test_bridges_after_a_code_block_still_count(links_client, vault: Path, base):
    _pair(
        vault,
        "domain: technics\n",
        f"Текст.\n\n## Мостики\n- [[Эшби]] — у\n{FENCE}- [[Бир]] — х\n",
        "domain: mind\n",
    )
    assert lens_links.bridges_count((vault / PATHS[0]).read_bytes()) == 2
    resp = await _post(links_client, _body(vault))
    assert (resp.status, await resp.json()) == (409, {"error": "bridges_full"})


# -- placement: the link grammar ----------------------------------------------------


def _pair(vault: Path, a_fm: str, a_text: str, b_fm: str = "", b_text: str = "Прибор Эшби.\n") -> None:
    write(vault, "Lens/Кибернетика.md", (f"---\n{a_fm}---\n" if a_fm else "") + a_text)
    write(vault, "Lens/Гомеостат.md", (f"---\n{b_fm}---\n" if b_fm else "") + b_text)


async def test_the_same_domain_goes_into_the_text_before_bridges(links_client, vault: Path, base):
    _pair(
        vault,
        "domain: mind\n",
        "Текст.\n\n## Мостики\n\n- [[Эшби]] — другой домен\n",
        "domain: mind\ndomain2: art\n",
    )
    assert (await _post(links_client, _body(vault))).status == 200
    a = (vault / "Lens/Кибернетика.md").read_text()
    b = (vault / "Lens/Гомеостат.md").read_text()
    assert a.endswith(f"Текст.\n\n{LINE_TO_B}\n\n## Мостики\n\n- [[Эшби]] — другой домен\n")
    assert b.endswith(f"Прибор Эшби.\n\n{LINE_TO_A}\n")
    assert "## Мостики" not in b and "## Связи" not in a + b


async def test_bridges_further_up_still_come_after_the_paragraph(links_client, vault: Path, base):
    _pair(vault, "domain: mind\n", "Текст.\n## Мостики\n- [[Эшби]] — х\n## Источники\nкнига\n", "domain: mind\n")
    assert (await _post(links_client, _body(vault))).status == 200
    a = (vault / "Lens/Кибернетика.md").read_text()
    assert a.endswith(f"Текст.\n\n{LINE_TO_B}\n\n## Мостики\n- [[Эшби]] — х\n## Источники\nкнига\n")


async def test_trailing_bridges_and_an_old_footer_both_stay_after_the_paragraph(links_client, vault: Path, base):
    _pair(vault, "", "Текст.\n\n## Связи\n- [[Эшби]]\n\n## Мостики\n- [[Бир]] — х\n")
    assert (await _post(links_client, _body(vault))).status == 200
    a = (vault / "Lens/Кибернетика.md").read_text()
    assert a.endswith(f"Текст.\n\n{LINE_TO_B}\n\n## Связи\n- [[Эшби]]\n\n## Мостики\n- [[Бир]] — х\n")


@pytest.mark.parametrize(
    "a_fm, b_fm",
    [
        ("domain: mind\n", ""),  # one note without a domain
        ("", "domain: art\n"),
        ("domain: mind\ndomain2: art\n", "domain: mind\ndomain2: religion\n"),  # domain2 never counts
        ("domain: nonsense\n", "domain: art\n"),  # not one of the six: no domain
    ],
)
async def test_a_missing_domain_stays_in_the_text(links_client, vault: Path, base, a_fm, b_fm):
    _pair(vault, a_fm, "Текст.\n", b_fm)
    assert (await _post(links_client, _body(vault))).status == 200
    a = (vault / "Lens/Кибернетика.md").read_text()
    b = (vault / "Lens/Гомеостат.md").read_text()
    assert a.endswith(f"Текст.\n\n{LINE_TO_B}\n") and b.endswith(f"Прибор Эшби.\n\n{LINE_TO_A}\n")
    assert "## Мостики" not in a + b


async def test_different_domains_go_under_bridges_created_when_missing(links_client, vault: Path, base):
    _pair(
        vault,
        "domain: technics\ndomain2: mind\n",
        "Текст.\n\n## Мостики\n\n- [[Эшби]] — тоже о регуляции\n\n## Источники\n\nкнига\n",
        "domain: mind\n",
        "Прибор Эшби.",
    )
    assert (await _post(links_client, _body(vault))).status == 200
    a = (vault / "Lens/Кибернетика.md").read_text()
    b = (vault / "Lens/Гомеостат.md").read_text()
    # A «Мостики» section: after its last item, before the next heading.
    assert a.endswith(
        f"## Мостики\n\n- [[Эшби]] — тоже о регуляции\n{ITEM_TO_B}\n\n## Источники\n\nкнига\n"
    )
    # None yet: a blank line, the heading and the item at the end.
    assert b.endswith(f"Прибор Эшби.\n\n## Мостики\n{ITEM_TO_A}\n")
    assert "## Связи" not in a + b


async def test_a_full_bridges_section_refuses_the_whole_request(links_client, vault: Path, base, caplog):
    _pair(
        vault,
        "domain: technics\n",
        "Текст.\n\n## Мостики\n\n- [[Эшби]] — х\n- [[Бир]] — у\n",
        "domain: mind\n",
    )
    before = {p: (vault / p).read_bytes() for p in PATHS}
    with caplog.at_level(logging.INFO):
        resp = await _post(links_client, _body(vault))
    assert (resp.status, await resp.json()) == (409, {"error": "bridges_full"})
    assert {p: (vault / p).read_bytes() for p in PATHS} == before
    assert await _changes(links_client) == []
    dumped = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    assert "bridges_full" in dumped
    for secret in ("Кибернетика", "Гомеостат", "Lens/", "регуляции"):
        assert secret not in dumped
    # No changeset was spent: the same id writes once there is room.
    write(vault, PATHS[0], "---\ndomain: technics\n---\nТекст.\n\n## Мостики\n\n- [[Эшби]] — х\n")
    resp = await _post(links_client, _body(vault))
    assert resp.status == 200 and (await resp.json())["files"] == 2


async def test_the_other_note_full_refuses_too(links_client, vault: Path, base):
    _pair(vault, "domain: technics\n", "Текст.\n", "domain: mind\n", "Прибор.\n\n## Мостики\n[[А]] и [[Б]]\n")
    resp = await _post(links_client, _body(vault))
    assert resp.status == 409
    assert "Гомеостат" not in (vault / PATHS[0]).read_text()


async def test_full_bridges_on_a_note_that_already_links_the_other_do_not_count(links_client, vault: Path, base):
    """Only a note that would get the line can overflow its «Мостики»."""
    _pair(
        vault,
        "domain: technics\n",
        "Текст.\n\n## Мостики\n\n- [[Гомеостат]] — х\n- [[Бир]] — у\n",
        "domain: mind\n",
    )
    resp = await _post(links_client, _body(vault))
    assert resp.status == 200 and (await resp.json())["files"] == 1
    assert (vault / PATHS[1]).read_text().endswith(f"## Мостики\n{ITEM_TO_A}\n")


async def test_links_in_code_or_asides_under_bridges_do_not_fill_it(links_client, vault: Path, base):
    _pair(
        vault,
        "domain: technics\n",
        "Текст.\n\n## Мостики\n\n- [[Эшби]] — х\n`[[Бир]]` %% [[Винер]] %% ![[Схема]]\n",
        "domain: mind\n",
    )
    assert (await _post(links_client, _body(vault))).status == 200


async def test_bridges_undo_restores_both_exact_pre_images(links_client, vault: Path, base):
    _pair(vault, "domain: technics\n", "Текст.\n\n## Мостики\n- [[Эшби]] — х\n", "domain: mind\n", "Прибор.")
    before = {p: (vault / p).read_bytes() for p in PATHS}
    assert (await _post(links_client, _body(vault))).status == 200
    assert all("## Мостики" in (vault / p).read_text() for p in PATHS)
    assert await (await _undo(links_client, "lens_link_a")).json() == {"restored": 2, "refused": 0}
    assert {p: (vault / p).read_bytes() for p in PATHS} == before


async def test_a_note_that_already_links_the_other_is_skipped(links_client, vault: Path, base):
    write(vault, "Lens/Кибернетика.md", "См. [[Гомеостат|прибор]].\n")
    resp = await _post(links_client, _body(vault))
    body = await resp.json()
    assert body["files"] == 1
    assert (vault / "Lens/Кибернетика.md").read_text() == "См. [[Гомеостат|прибор]].\n"
    assert f"Прибор Эшби.\n\n{LINE_TO_A}\n\n## Связи" in (vault / "Lens/Гомеостат.md").read_text()


async def test_a_link_inside_code_or_an_aside_does_not_count(links_client, vault: Path, base):
    write(vault, "Lens/Кибернетика.md", "`[[Гомеостат]]` %% [[Гомеостат]] %% ![[Гомеостат]]\n")
    body = await (await _post(links_client, _body(vault))).json()
    assert body["files"] == 2


async def test_both_already_linked_writes_nothing_and_records_no_changeset(links_client, vault: Path, base):
    write(vault, "Lens/Кибернетика.md", "См. [[Гомеостат]].\n")
    write(vault, "Lens/Гомеостат.md", "## Связи\n\n- [[Кибернетика]]\n")
    resp = await _post(links_client, _body(vault))
    assert await resp.json() == {"files": 0, "written": [], "replayed": False}
    assert await _changes(links_client) == []


async def test_an_old_footer_line_of_echos_counts_as_linked(links_client, vault: Path, base):
    """A line written by the old «Связи» footer is still a link: the note
    is left alone, under either placement, with nothing written."""
    old_line = f"\n## Связи\n- [[Гомеостат]] — {REASON}\n"
    for a_fm, b_fm in (("", ""), ("domain: technics\n", "domain: mind\n")):
        _pair(vault, a_fm, "Текст.\n" + old_line, b_fm, "Прибор, см. [[Кибернетика]].\n")
        before = {p: (vault / p).read_bytes() for p in PATHS}
        resp = await _post(links_client, _body(vault, changeset=f"old{len(a_fm)}"))
        assert await resp.json() == {"files": 0, "written": [], "replayed": False}
        assert {p: (vault / p).read_bytes() for p in PATHS} == before
    assert await _changes(links_client) == []


# -- compare-and-swap -------------------------------------------------------------


@pytest.mark.parametrize("which", [0, 1])
async def test_a_stale_hash_on_either_note_is_a_412_and_nothing_is_written(links_client, vault: Path, base, which):
    body = _body(vault)
    body["notes"][which]["if_sha256"] = "a" * 64
    before = {p: (vault / p).read_bytes() for p in ("Lens/Кибернетика.md", "Lens/Гомеостат.md")}
    resp = await _post(links_client, body)
    assert resp.status == 412
    assert {p: (vault / p).read_bytes() for p in before} == before
    assert await _changes(links_client) == []


async def test_a_failed_second_write_puts_the_first_back(links_client, vault: Path, base, store, monkeypatch):
    before = {p: (vault / p).read_bytes() for p in ("Lens/Кибернетика.md", "Lens/Гомеостат.md")}
    real = store.put_unchecked
    calls = []

    def flaky(rel, data, if_sha):
        calls.append(rel)
        if len(calls) == 2:
            raise Conflict
        return real(rel, data, if_sha)

    monkeypatch.setattr(store, "put_unchecked", flaky)
    resp = await _post(links_client, _body(vault))
    assert resp.status == 412
    assert {p: (vault / p).read_bytes() for p in before} == before
    assert await _changes(links_client) == []


# -- the record comes first: a write that died midway ---------------------------


def _die_after(store, monkeypatch, n: int, exc: BaseException) -> None:
    """The process dies (`exc`) on the write after the `n`-th one."""
    real = store.put_unchecked
    calls = []

    def dying(rel, data, if_sha):
        calls.append(rel)
        if len(calls) > n:
            raise exc
        return real(rel, data, if_sha)

    monkeypatch.setattr(store, "put_unchecked", dying)


class _Died(BaseException):
    """Not an Exception: nothing in the route catches it, like a kill.
    The client sees the connection drop."""


async def test_a_crash_between_the_two_writes_is_put_back_on_the_retry(
    links_client, vault: Path, base, store, monkeypatch
):
    before = {p: (vault / p).read_bytes() for p in PATHS}
    body = _body(vault)
    _die_after(store, monkeypatch, 1, _Died())
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await _post(links_client, body)
    # Note A holds Echo's line; the record is there, pending, unseen.
    assert LINE_TO_B in (vault / PATHS[0]).read_text()
    assert await _changes(links_client) == []
    monkeypatch.undo()
    # The bot's retry: the same body, the hashes it read at first.
    resp = await _post(links_client, body)
    assert resp.status == 200
    assert (await resp.json())["files"] == 2
    [change] = await _changes(links_client)
    assert change["id"] == "lens_link_a" and len(change["files"]) == 2
    assert (vault / PATHS[0]).read_text().count(LINE_TO_B) == 1
    # And it all comes back.
    assert await (await _undo(links_client, "lens_link_a")).json() == {"restored": 2, "refused": 0}
    assert {p: (vault / p).read_bytes() for p in PATHS} == before


async def test_a_crash_between_the_two_bridges_writes_is_put_back_on_the_retry(
    links_client, vault: Path, base, store, monkeypatch
):
    _pair(vault, "domain: technics\n", "Текст.\n", "domain: mind\n", "Прибор.\n\n## Мостики\n- [[Эшби]] — х\n")
    before = {p: (vault / p).read_bytes() for p in PATHS}
    body = _body(vault)
    _die_after(store, monkeypatch, 1, _Died())
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await _post(links_client, body)
    assert ITEM_TO_B in (vault / PATHS[0]).read_text()
    monkeypatch.undo()
    resp = await _post(links_client, body)
    assert resp.status == 200 and (await resp.json())["files"] == 2
    assert (vault / PATHS[0]).read_text().count(ITEM_TO_B) == 1
    assert (vault / PATHS[0]).read_text().count("## Мостики") == 1
    assert await (await _undo(links_client, "lens_link_a")).json() == {"restored": 2, "refused": 0}
    assert {p: (vault / p).read_bytes() for p in PATHS} == before


async def test_a_crash_before_the_commit_is_put_back_at_boot(
    links_client, vault: Path, base, store, undo_store, monkeypatch
):
    before = {p: (vault / p).read_bytes() for p in PATHS}
    monkeypatch.setattr(undo_store, "commit_lens_link", lambda *a, **k: (_ for _ in ()).throw(_Died()))
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await _post(links_client, _body(vault))
    assert all("— " + REASON in (vault / p).read_text() for p in PATHS)
    monkeypatch.undo()
    assert lens_links.recover_all(store, undo_store) == 1
    assert {p: (vault / p).read_bytes() for p in PATHS} == before
    assert undo_store.pending_ids() == [] and await _changes(links_client) == []
    # The retry writes both, as new.
    resp = await _post(links_client, _body(vault))
    assert (resp.status, (await resp.json())["replayed"]) == (200, False)


async def test_a_failed_commit_is_a_500_with_nothing_left_and_the_retry_writes(
    links_client, vault: Path, base, undo_store, monkeypatch, caplog
):
    before = {p: (vault / p).read_bytes() for p in PATHS}
    body = _body(vault)

    def full(*a, **k):
        raise OSError(28, "No space left on device", "/undo/lens_link_a/meta.json")

    monkeypatch.setattr(undo_store, "commit_lens_link", full)
    with caplog.at_level(logging.INFO):
        resp = await _post(links_client, body)
    assert (resp.status, await resp.json()) == (500, {"error": "io_error"})
    assert {p: (vault / p).read_bytes() for p in PATHS} == before
    assert undo_store.pending_ids() == []
    # The log says where and why, never the path the OSError carried.
    dumped = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    assert "lens_link_commit:ENOSPC" in dumped and "meta.json" not in dumped
    monkeypatch.undo()
    assert (await _post(links_client, body)).status == 200
    assert len(await _changes(links_client)) == 1


async def test_a_failed_record_writes_nothing(links_client, vault: Path, base, undo_store, monkeypatch):
    before = {p: (vault / p).read_bytes() for p in PATHS}

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(undo_store, "begin_lens_link", full)
    resp = await _post(links_client, _body(vault))
    assert resp.status == 500
    assert {p: (vault / p).read_bytes() for p in PATHS} == before


async def test_a_pending_record_cannot_be_undone_by_hand(
    links_client, vault: Path, base, store, monkeypatch
):
    _die_after(store, monkeypatch, 1, _Died())
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await _post(links_client, _body(vault))
    monkeypatch.undo()
    assert (await _undo(links_client, "lens_link_a")).status == 404


async def test_recovery_keeps_a_note_the_user_changed_since(
    links_client, vault: Path, base, store, undo_store, monkeypatch
):
    before_b = (vault / PATHS[1]).read_bytes()
    _die_after(store, monkeypatch, 1, _Died())
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await _post(links_client, _body(vault))
    monkeypatch.undo()
    a = vault / PATHS[0]
    a.write_text(a.read_text() + "моя правка\n")
    assert lens_links.recover(store, undo_store, "lens_link_a") is False
    # Note A is the user's now: left alone, and the record keeps it alone.
    assert a.read_text().endswith("моя правка\n")
    assert (vault / PATHS[1]).read_bytes() == before_b
    [change] = await _changes(links_client)
    assert [f["path"] for f in change["files"]] == [PATHS[0]]
    assert await (await _undo(links_client, "lens_link_a")).json() == {"restored": 0, "refused": 1}


# -- refusals ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "path, content",
    [
        ("Library/Знание.md", "Знание.\n"),
        ("Diary/Личное.md", "Личное.\n"),
        ("Secret/Тайна.md", "Тайна.\n"),
        ("Lens/Запрет.md", "---\nanchor: never\n---\nНет.\n"),
        ("Notes/Без класса.md", "Ничей.\n"),
        ("Anchor/Memory/факт.md", "Факт.\n"),
        ("anchor/x.md", "Факт.\n"),
    ],
)
async def test_anything_but_a_lens_note_is_refused(links_client, vault: Path, base, path, content):
    write(vault, path, content)
    resp = await _post(links_client, _body(vault, b=path))
    assert resp.status == 403 and await resp.read() == b""
    assert (vault / path).read_text() == content
    assert "Гомеостат" not in (vault / "Lens/Кибернетика.md").read_text()


async def test_the_same_note_twice_is_refused(links_client, vault: Path, base):
    resp = await _post(links_client, _body(vault, b="Lens/Кибернетика.md"))
    assert resp.status == 403


async def test_a_symlinked_note_is_refused(links_client, vault: Path, base, tmp_path: Path):
    outside = tmp_path / "outside.md"
    outside.write_text("---\nanchor: lens\n---\nx\n")
    os.symlink(outside, vault / "Lens" / "Ссылка.md")
    body = _body(vault, b="Lens/Ссылка.md")
    body["notes"][1]["if_sha256"] = sha(outside.read_bytes())
    resp = await _post(links_client, body)
    assert resp.status == 403
    assert outside.read_text() == "---\nanchor: lens\n---\nx\n"


async def test_a_missing_note_is_a_404(links_client, vault: Path, base):
    resp = await _post(links_client, _body(vault, b="Lens/Нет такой.md"))
    assert resp.status == 404


@pytest.mark.parametrize(
    "reason",
    ["см. [[X]]", "строка\nвторая", "#тег", "a | b", "x" * (LINK_REASON_MAX_CHARS + 1), "", "   ",
     "- список", "> цитата", "*курсив*", "<b>", "`код`", "%% тайно %%", "блок ^abc", "тут]"],
)
async def test_a_reason_that_is_not_one_plain_line_is_refused(links_client, vault: Path, base, reason):
    resp = await _post(links_client, _body(vault, reason=reason))
    assert resp.status == 403
    assert "Гомеостат" not in (vault / "Lens/Кибернетика.md").read_text()


def test_a_reason_at_the_cap_is_fine():
    assert lens_links.check_reason(" " + "я" * LINK_REASON_MAX_CHARS + " ") == "я" * LINK_REASON_MAX_CHARS


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"notes": [], "reason": REASON, "changeset": "c"},
        {"notes": [{"path": "Lens/a.md"}], "reason": REASON, "changeset": "c"},
        {"notes": [{"path": "Lens/a.md", "if_sha256": "x"}] * 2, "reason": REASON, "changeset": "c"},
        {"notes": [{"path": "Lens/a.md", "if_sha256": "0" * 64}] * 2, "reason": 1, "changeset": "c"},
        {"notes": [{"path": "Lens/a.md", "if_sha256": "0" * 64}] * 2, "reason": REASON, "changeset": "a b"},
        {"notes": [{"path": "Lens/a.md", "if_sha256": "0" * 64, "x": 1}] * 2, "reason": REASON, "changeset": "c"},
    ],
)
async def test_a_malformed_body_is_a_400(links_client, body):
    resp = await _post(links_client, body)
    assert resp.status == 400
    assert await resp.json() == {"error": "bad_body"}


async def test_a_malformed_path_is_a_400(links_client):
    body = {"notes": [{"path": "../a.md", "if_sha256": "0" * 64}] * 2, "reason": REASON, "changeset": "c"}
    resp = await _post(links_client, body)
    assert await resp.json() == {"error": "malformed_path"}


# -- the link's text --------------------------------------------------------------


async def test_an_ambiguous_name_is_written_with_its_path(links_client, vault: Path, base):
    write(vault, "Library/Гомеостат.md", "Другой гомеостат.\n")
    assert (await _post(links_client, _body(vault))).status == 200
    a = (vault / "Lens/Кибернетика.md").read_text()
    # From Lens/, the bare name picks the note in the same folder anyway.
    assert a.endswith(f"{LINE_TO_B}\n")
    write(vault, "Lens/Sub/Кибернетика.md", "---\nanchor: lens\n---\nтёзка\n")
    write(vault, "Lens/Sub/Гомеостат.md", "---\nanchor: lens\n---\nтёзка\n")
    body = _body(vault, a="Lens/Sub/Кибернетика.md", changeset="lens_link_b")
    assert (await _post(links_client, body)).status == 200
    text = (vault / "Lens/Sub/Кибернетика.md").read_text()
    assert text.endswith(f"\n\n[[Lens/Гомеостат]] — {REASON}\n")


async def test_a_name_that_cannot_be_a_link_is_refused(links_client, vault: Path, base):
    write(vault, "Lens/Цикл #1.md", "Номер.\n")
    resp = await _post(links_client, _body(vault, b="Lens/Цикл #1.md"))
    assert resp.status == 403


# -- provenance and the frontmatter -----------------------------------------------


async def test_the_lens_mark_is_kept(links_client, vault: Path, base):
    write(vault, "Notes/Отмеченная.md", "---\nanchor: lens\n---\nТекст.\n")
    resp = await _post(links_client, _body(vault, b="Notes/Отмеченная.md"))
    assert resp.status == 200
    text = (vault / "Notes/Отмеченная.md").read_text()
    assert text.startswith("---\nanchor: lens\nanchor_edited_by: echo\n")


async def test_a_stamp_that_would_overflow_the_frontmatter_is_refused(links_client, vault: Path, base):
    from vaultd.config import FRONTMATTER_MAX_BYTES

    filler = "x" * (FRONTMATTER_MAX_BYTES - 40)
    write(vault, "Lens/Кибернетика.md", f"---\nnote: {filler}\n---\nТекст.\n")
    before = (vault / "Lens/Кибернетика.md").read_bytes()
    resp = await _post(links_client, _body(vault))
    assert resp.status == 403
    assert (vault / "Lens/Кибернетика.md").read_bytes() == before


# -- the changeset: replay, caps, undo ------------------------------------------


async def test_a_replay_answers_what_it_wrote_and_writes_nothing(links_client, vault: Path, base):
    body = _body(vault)
    first = await (await _post(links_client, body)).json()
    after = (vault / "Lens/Кибернетика.md").read_bytes()
    again = await (await _post(links_client, body)).json()
    assert again == {**first, "replayed": True}
    assert (vault / "Lens/Кибернетика.md").read_bytes() == after


async def test_another_writers_changeset_id_is_refused(links_client, vault: Path, base):
    resp = await links_client.put(
        "/v1/echo/inbox",
        json={"name": "n.md", "content": "---\nanchor: knowledge\nsource_urls: []\ngap: 1\n---\nx\n", "changeset": "same"},
        headers=AUTH,
    )
    assert resp.status == 200
    assert (await _post(links_client, _body(vault, changeset="same"))).status == 403
    # Nor can the inbox route reuse a lens-link changeset.
    assert (await _post(links_client, _body(vault, changeset="link_1"))).status == 200
    resp = await links_client.put(
        "/v1/echo/inbox",
        json={"name": "m.md", "content": "---\nanchor: knowledge\nsource_urls: []\ngap: 1\n---\nx\n", "changeset": "link_1"},
        headers=AUTH,
    )
    assert resp.status == 403


async def test_its_own_daily_cap_never_touches_the_inboxs(links_client, vault: Path, base, clock):
    for i in range(LENS_LINK_CHANGESETS_PER_DAY):
        write(vault, "Lens/Кибернетика.md", "Текст.\n")
        write(vault, "Lens/Гомеостат.md", "Текст.\n")
        assert (await _post(links_client, _body(vault, changeset=f"l_{i}"))).status == 200
    write(vault, "Lens/Кибернетика.md", "Текст.\n")
    write(vault, "Lens/Гомеостат.md", "Текст.\n")
    assert (await _post(links_client, _body(vault, changeset="l_late"))).status == 403
    # The inbox still has its whole budget.
    for i in range(ECHO_CHANGESETS_PER_DAY):
        resp = await links_client.put(
            "/v1/echo/inbox",
            json={"name": f"n{i}.md", "content": "---\nanchor: knowledge\nsource_urls: []\ngap: 1\n---\nx\n", "changeset": f"e_{i}"},
            headers=AUTH,
        )
        assert resp.status == 200
    clock.advance(hours=24, seconds=1)
    assert (await _post(links_client, _body(vault, changeset="l_late"))).status == 200


async def test_a_full_inbox_budget_does_not_block_a_link(links_client, vault: Path, base):
    for i in range(ECHO_CHANGESETS_PER_DAY):
        resp = await links_client.put(
            "/v1/echo/inbox",
            json={"name": f"n{i}.md", "content": "---\nanchor: knowledge\nsource_urls: []\ngap: 1\n---\nx\n", "changeset": f"e_{i}"},
            headers=AUTH,
        )
        assert resp.status == 200
    assert (await _post(links_client, _body(vault))).status == 200


async def test_undo_takes_both_lines_back(links_client, vault: Path, base):
    before = {p: (vault / p).read_bytes() for p in ("Lens/Кибернетика.md", "Lens/Гомеостат.md")}
    assert (await _post(links_client, _body(vault))).status == 200
    resp = await _undo(links_client, "lens_link_a")
    assert await resp.json() == {"restored": 2, "refused": 0}
    assert {p: (vault / p).read_bytes() for p in before} == before


async def test_undo_after_the_user_edited_one_note_restores_the_other(links_client, vault: Path, base):
    assert (await _post(links_client, _body(vault))).status == 200
    path = vault / "Lens/Гомеостат.md"
    path.write_text(path.read_text() + "моя правка\n")
    resp = await _undo(links_client, "lens_link_a")
    assert await resp.json() == {"restored": 1, "refused": 1}
    assert "Гомеостат" not in (vault / "Lens/Кибернетика.md").read_text()
    assert path.read_text().endswith("моя правка\n")


# -- footer pruning and logs ------------------------------------------------------


async def test_footer_pruning_never_removes_the_line(links_client, vault: Path, base):
    # A triangle where A-B would be prunable if the line were a bare link.
    write(vault, "Lens/Эшби.md", "## Связи\n\n- [[Кибернетика]]\n- [[Гомеостат]]\n")
    write(vault, "Lens/Кибернетика.md", "## Связи\n\n- [[Эшби]]\n")
    assert (await _post(links_client, _body(vault))).status == 200
    plan = prune.build_plan(vault)
    pairs = {frozenset((prune.title(r.a), prune.title(r.b))) for r in plan.removals}
    assert frozenset(("Кибернетика", "Гомеостат")) not in pairs


async def test_logs_carry_counts_and_reasons_never_paths_titles_or_the_reason(links_client, vault: Path, base, caplog):
    with caplog.at_level(logging.DEBUG):
        await _post(links_client, _body(vault))
        await _post(links_client, _body(vault, b="Library/Нет.md", changeset="x2"))
        write(vault, "Library/Знание.md", "Знание.\n")
        await _post(links_client, _body(vault, b="Library/Знание.md", changeset="x3"))
    formatter = JsonFormatter()
    dumped = "\n".join(
        part for r in caplog.records for part in (r.getMessage(), str(r.__dict__), formatter.format(r))
    )
    assert "lens_link_put" in dumped and "not_lens" in dumped
    for secret in ("Кибернетика", "Гомеостат", "Знание", "Lens/", "Library", "регуляции"):
        assert secret not in dumped
