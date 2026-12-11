"""Packet sites the owner approves: app/core/packets.py and where research
reads it (docs/decisions.md, "Packet sites the owner approves").

- what a domain may be: the env lists' normaliser plus no IP, no
  wildcard, and never a proxy or archive site -- nor a parent of one,
  since `domain_matches` admits subdomains;
- the effective list: env minus removed plus added, env order first,
  capped (guides 5, the rest 30), and exactly the env lists while
  RESEARCH_SOURCES_ENABLED is off;
- the owner's writes and taps, and the per-process snapshot the
  synchronous gates read, which sees another process's write once it is
  refreshed;
- candidates from a search's dropped pages: domains only, deduplicated,
  capped, never a listed, refused or decided domain, only for the three
  packets;
- a study job searches and fetches within the list it read at its start;
- logs carry codes and counts, never a domain.

Every domain is synthetic.
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import logging

import pytest
from sqlalchemy import func, select, text

from app.config import Settings
from app.core import packets
from app.core.idle import gate
from app.db.models import PacketCandidate, PacketSite
from app.llm.provider import Citation, LLMResponse, LLMUsage
from app.research import jobs, search
from app.research.fetch import Clip
from app.tg import menu
from conftest import FakeLLMProvider

pytestmark = pytest.mark.asyncio

TIMEZONE = "Europe/Paris"
NOW = datetime.datetime(2026, 12, 11, 12, 0, tzinfo=datetime.timezone.utc)
SENTENCE = "Sleep experts often recommend starting a wind-down routine an hour before bedtime."


def _settings(**kw) -> Settings:
    base = dict(
        RESEARCH_ENABLED=True,
        RESEARCH_SOURCES_ENABLED=True,
        RESEARCH_JOBS_PER_DAY=3,
        RESEARCH_MAX_SEARCHES=4,
        RESEARCH_MAX_PINS=1,
        RESEARCH_CARDS_MIN=1,
        RESEARCH_CARDS_MAX=6,
        RESEARCH_JOB_USD_CAP=1.0,
        DAILY_USD_CAP=10.0,
        PACKET_FORUMS="reddit.com",
        PACKET_REF="ru.wikipedia.org,en.wikipedia.org",
        PACKET_GUIDES="",
    )
    base.update(kw)
    return Settings(**base)


async def _add(sessionmaker, settings, domain, packet="forums"):
    async with sessionmaker() as session:
        return await packets.add_domain(session, settings, packet=packet, raw=domain, now=NOW)


async def _remove(sessionmaker, settings, domain, packet="forums"):
    async with sessionmaker() as session:
        return await packets.remove_domain(session, settings, packet=packet, raw=domain, now=NOW)


async def _effective(sessionmaker, settings):
    async with sessionmaker() as session:
        return await packets.effective(session, settings)


async def _record(sessionmaker, settings, hosts, *, packet="forums", allowed=("reddit.com",)):
    async with sessionmaker() as session:
        count = await packets.record_candidates(
            session, settings, packet=packet, hosts=hosts, allowed=allowed, now=NOW
        )
        await session.commit()
        return count


async def _candidates(sessionmaker, packet="forums"):
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                select(PacketCandidate).where(PacketCandidate.packet == packet).order_by(PacketCandidate.id)
            )
        ).scalars().all()
        return [(r.domain, r.origin, r.status, r.seen_count) for r in rows]


# --- what a domain may be -------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("board.example", "board.example"),
        (" Board.EXAMPLE. ", "board.example"),
        ("forum.co.uk", "forum.co.uk"),
        ("форум.рф", "форум.рф".encode("idna").decode("ascii")),
    ],
)
def test_a_bare_public_domain_is_normalised(raw, expected):
    assert packets.check_domain(raw) == (expected, packets.OK)


@pytest.mark.parametrize(
    "raw",
    [
        "", "   ", "localhost", "https://board.example", "board.example/path",
        "board.example:8080", "*.board.example", "board..example", "-board.example",
        "board.123", "1.2.3.4", "user@board.example", "board.example?x=1", "board example",
        "a" * 300 + ".example", None, 42, "::1",
    ],
)
def test_anything_else_is_invalid(raw):
    assert packets.check_domain(raw) == (None, packets.INVALID)


@pytest.mark.parametrize(
    "raw",
    [
        "web.archive.org", "archive.org", "wayback.archive.org", "archive.ph", "archive.today",
        "archive.is", "webcache.googleusercontent.com", "googleusercontent.com",
        "board-example.translate.goog", "translate.goog", "translate.google.com",
        "translate.google.co.uk", "google.com", "google.fr", "webcache.google.de",
        "translate.yandex.ru", "yandex.ru", "r.jina.ai", "jina.ai", "12ft.io", "ghostarchive.org",
        "WEB.ARCHIVE.ORG", "ampproject.org", "cdn.ampproject.org", "board-example.cdn.ampproject.org",
        "ampproject.net", "yandexwebcache.net", "1ft.io",
    ],
)
def test_a_site_that_serves_copies_of_others_or_its_parent_is_refused(raw):
    assert packets.check_domain(raw) == (None, packets.PROXY)
    assert packets.is_proxy(raw.lower())


@pytest.mark.parametrize(
    "raw", ["reddit.com", "scholar.google.com", "archive.board.example", "en.wikipedia.org", "googleblog.example"]
)
def test_ordinary_sites_are_not_proxies(raw):
    assert not packets.is_proxy(raw)
    assert packets.check_domain(raw)[1] == packets.OK


@pytest.mark.parametrize(
    "raw", ["co.uk", "com.au", "org.ru", "github.io", "GitHub.IO.", "blogspot.com", "netlify.app",
            "pages.dev", "spb.ru", "narod.ru"],
)
def test_a_public_suffix_is_not_a_site(raw):
    """Admitting one would admit every site under it (`domain_matches`
    takes subdomains), attacker pages included."""
    assert packets.check_domain(raw) == (None, packets.INVALID)


@pytest.mark.parametrize(
    "raw", ["forum.co.uk", "board.github.io", "forum.spb.ru", "web.de", "board.com.au"]
)
def test_a_site_under_a_public_suffix_is_one_site(raw):
    assert packets.check_domain(raw) == (raw, packets.OK)


def test_a_candidate_never_becomes_a_public_suffix():
    assert packets.candidate_domain("www.co.uk") is None
    assert packets.candidate_domain("www.board.github.io") == "board.github.io"


async def test_a_stored_addition_a_later_rule_refuses_stops_counting(sessionmaker):
    """`load_words` re-checks every stored `add` row: a proxy or public
    suffix stored before its rule existed is not in any list, the job's
    own included."""
    settings = _settings()
    async with sessionmaker() as session:
        for domain in ("board.example", "cdn.ampproject.org", "github.io"):
            session.add(PacketSite(packet="forums", domain=domain, action="add"))
        await session.commit()
    lists = await _effective(sessionmaker, settings)
    assert lists["forums"] == ("reddit.com", "board.example")
    assert packets.current(settings)["forums"] == ("reddit.com", "board.example")


def test_a_candidate_is_the_site_behind_its_www_or_mobile_door():
    assert packets.candidate_domain("www.board.example") == "board.example"
    assert packets.candidate_domain("m.board.example") == "board.example"
    assert packets.candidate_domain("forum.board.example") == "forum.board.example"
    assert packets.candidate_domain("www.example") == "www.example"
    assert packets.candidate_domain("www.archive.org") is None
    assert packets.candidate_domain("10.0.0.1") is None


# --- the effective list -------------------------------------------------------------


def test_merge_puts_env_first_drops_removed_and_duplicates_and_caps():
    merged = packets.merge(
        ("a.example", "b.example"), ("c.example", "a.example", "d.example"), {"b.example"}, 3
    )
    assert merged == ("a.example", "c.example", "d.example")
    assert packets.merge(("a.example",), (), (), 30) == ("a.example",)


def test_guides_is_capped_at_five_and_the_others_at_thirty():
    assert packets.cap("guides") == 5 and packets.cap("forums") == packets.cap("ref") == 30
    words = packets.Words(
        added={"guides": tuple(f"g{n}.example" for n in range(9)), "forums": tuple(f"f{n}.example" for n in range(40))}
    )
    lists = words.effective(_settings(PACKET_GUIDES="env.example"))
    assert lists["guides"] == ("env.example", "g0.example", "g1.example", "g2.example", "g3.example")
    assert len(lists["forums"]) == 30 and lists["forums"][0] == "reddit.com"


def test_before_any_load_and_with_the_switch_off_the_lists_are_the_env_lists():
    settings = _settings()
    assert packets.current(settings)["forums"] == ("reddit.com",)
    packets._snapshot = packets.Words(added={"forums": ("board.example",)})
    assert packets.current(settings)["forums"] == ("reddit.com", "board.example")
    assert packets.current(_settings(RESEARCH_SOURCES_ENABLED=False))["forums"] == ("reddit.com",)


async def test_turning_the_switch_off_is_a_clean_rollback(sessionmaker):
    settings = _settings()
    assert (await _add(sessionmaker, settings, "board.example")).code == packets.OK
    assert (await _remove(sessionmaker, settings, "en.wikipedia.org", packet="ref")).code == packets.OK
    lists = await _effective(sessionmaker, settings)
    assert lists["forums"] == ("reddit.com", "board.example")
    assert lists["ref"] == ("ru.wikipedia.org",)

    off = _settings(RESEARCH_SOURCES_ENABLED=False)
    assert await _effective(sessionmaker, off) == packets.env_lists(off)
    assert jobs.packet_domains(off, "forums") == ("reddit.com",)
    assert menu.packet_domains(off, "ref") == ("ru.wikipedia.org", "en.wikipedia.org")
    async with sessionmaker() as session:
        assert await jobs.effective_packet_domains(session, off, "forums") == ("reddit.com",)
    # And the writes themselves are refused.
    assert (await _add(sessionmaker, off, "other.example")).code == packets.OFF
    assert (await _add(sessionmaker, _settings(RESEARCH_ENABLED=False), "other.example")).code == packets.OFF


# --- the owner's writes ----------------------------------------------------------------


async def test_add_checks_the_domain_the_packet_and_the_cap(sessionmaker):
    settings = _settings(PACKET_GUIDES="g1.example,g2.example,g3.example,g4.example")
    assert (await _add(sessionmaker, settings, "https://x.example")).code == packets.INVALID
    assert (await _add(sessionmaker, settings, "web.archive.org")).code == packets.PROXY
    assert (await _add(sessionmaker, settings, "board.example", packet="lens")).code == packets.UNKNOWN_PACKET
    # Already admitted: itself, or under a listed parent.
    assert (await _add(sessionmaker, settings, "old.reddit.com")).code == packets.ALREADY
    assert (await _add(sessionmaker, settings, "g5.example", packet="guides")).code == packets.OK
    assert (await _add(sessionmaker, settings, "g6.example", packet="guides")).code == packets.FULL
    async with sessionmaker() as session:
        assert await session.scalar(select(func.count()).select_from(PacketSite)) == 1


async def test_removing_an_env_site_records_it_and_adding_it_back_restores_it(sessionmaker):
    settings = _settings()
    assert (await _remove(sessionmaker, settings, "reddit.com")).code == packets.OK
    assert (await _effective(sessionmaker, settings))["forums"] == ()
    assert (await _remove(sessionmaker, settings, "reddit.com")).code == packets.NOT_LISTED
    assert (await _add(sessionmaker, settings, "reddit.com")).code == packets.OK
    assert (await _effective(sessionmaker, settings))["forums"] == ("reddit.com",)
    async with sessionmaker() as session:
        assert await session.scalar(select(func.count()).select_from(PacketSite)) == 0


async def test_an_added_site_taken_out_is_not_offered_again(sessionmaker):
    settings = _settings()
    await _add(sessionmaker, settings, "board.example")
    assert (await _remove(sessionmaker, settings, "board.example")).code == packets.OK
    assert (await _effective(sessionmaker, settings))["forums"] == ("reddit.com",)
    assert await _record(sessionmaker, settings, ["board.example"]) == 0


async def test_the_sync_gates_see_another_processs_write_after_a_refresh(sessionmaker):
    """The bot and the worker may be two processes: a write the other one
    made (a row this process did not write) reaches /menu, the idle gate
    and the completion message after this process's next refresh -- the
    heartbeat's, every minute."""
    settings = _settings(PACKET_GUIDES="")
    async with sessionmaker() as session:
        await packets.refresh(session, settings)
    assert menu.packet_domains(settings, "guides") == ()
    assert not menu._packet("guides")(settings)

    # "The other process": a plain insert, no snapshot of ours touched.
    async with sessionmaker() as session:
        session.add(PacketSite(packet="guides", domain="howto.example", action="add"))
        await session.commit()
    assert menu.packet_domains(settings, "guides") == (), "stale until a refresh"

    async with sessionmaker() as session:
        await packets.refresh(session, settings)
    assert menu.packet_domains(settings, "guides") == ("howto.example",)
    assert jobs.packet_domains(settings, "guides") == ("howto.example",)
    assert menu._packet("guides")(settings)


async def test_the_idle_gate_counts_owner_added_sites(sessionmaker):
    settings = _settings(PACKET_FORUMS="", PACKET_REF="", PACKET_GUIDES="")
    assert not gate.config_from_settings(settings).suggest_packets
    await _add(sessionmaker, settings, "board.example")
    assert gate.config_from_settings(settings).suggest_packets
    assert not gate.config_from_settings(
        _settings(PACKET_FORUMS="", PACKET_REF="", PACKET_GUIDES="", RESEARCH_SOURCES_ENABLED=False)
    ).suggest_packets


# --- candidates from a search's dropped pages ------------------------------------------


async def test_dropped_hosts_become_domain_candidates_and_nothing_else(sessionmaker):
    settings = _settings()
    hosts = [
        "www.board.example", "board.example", "old.reddit.com", "web.archive.org",
        "translate.google.com", "1.2.3.4", "bad host", "forum.other.example",
    ]
    assert await _record(sessionmaker, settings, hosts) == 2
    assert await _candidates(sessionmaker) == [
        ("board.example", "filtered", "open", 1),
        ("forum.other.example", "filtered", "open", 1),
    ]
    # Seen again: counted, not duplicated.
    assert await _record(sessionmaker, settings, ["board.example"]) == 1
    assert (await _candidates(sessionmaker))[0] == ("board.example", "filtered", "open", 2)


async def test_candidates_skip_listed_and_dismissed_and_only_packets_record(sessionmaker):
    settings = _settings()
    await _add(sessionmaker, settings, "listed.example")
    assert await _record(sessionmaker, settings, ["listed.example", "sub.listed.example"],
                         allowed=("reddit.com", "listed.example")) == 0
    await _record(sessionmaker, settings, ["gone.example"])
    async with sessionmaker() as session:
        row = (await packets.open_candidates(session, "forums"))[0]
        await packets.decide(session, settings, candidate_id=row.id, epoch=row.epoch,
                             action=packets.TAP_DISMISS, now=NOW)
    assert await _record(sessionmaker, settings, ["gone.example"]) == 0
    assert await _record(sessionmaker, settings, ["new.example"], packet="lens") == 0
    assert await _record(sessionmaker, settings, ["new.example"], packet=None) == 0
    assert await _record(sessionmaker, _settings(RESEARCH_SOURCES_ENABLED=False), ["new.example"]) == 0
    assert [c[0] for c in await _candidates(sessionmaker)] == ["gone.example"]


async def test_open_candidates_are_capped_dropping_the_least_seen(sessionmaker):
    settings = _settings()
    await _record(sessionmaker, settings, ["keep.example"])
    await _record(sessionmaker, settings, ["keep.example"])
    hosts = [f"site{n}.example" for n in range(packets.CANDIDATES_MAX + 5)]
    await _record(sessionmaker, settings, hosts)
    rows = await _candidates(sessionmaker)
    assert len(rows) == packets.CANDIDATES_MAX
    assert ("keep.example", "filtered", "open", 2) in rows


def test_off_list_hosts_are_hosts_only_and_none_for_the_open_web():
    usage = LLMUsage(input_tokens=1, cached_tokens=0, output_tokens=1, cost_usd=decimal.Decimal(0))
    response = LLMResponse(
        text="", usage=usage, model="m",
        citations=(
            Citation(url="https://www.board.example/t/123?user=secret#top"),
            Citation(url="https://reddit.com/r/a"),
            Citation(url="https://www.board.example/other"),
            Citation(url="http://10.0.0.1/x"),
            Citation(url="javascript:alert(1)"),
        ),
    )
    assert search.off_list_hosts([response], ("reddit.com",)) == ["www.board.example"]
    assert search.off_list_hosts([response], None) == []


# --- taps ---------------------------------------------------------------------------------


async def test_a_tap_adds_once_and_every_other_tap_is_stale(sessionmaker):
    settings = _settings()
    await _record(sessionmaker, settings, ["board.example", "other.example"])
    async with sessionmaker() as session:
        first, second = await packets.open_candidates(session, "forums")

    async def tap(candidate_id, epoch, action=packets.TAP_ADD):
        async with sessionmaker() as session:
            return await packets.decide(session, settings, candidate_id=candidate_id, epoch=epoch,
                                        action=action, now=NOW)

    assert (await tap(first.id, "aaaaaa")).code == packets.STALE  # wrong epoch
    assert (await tap(10**12, first.epoch)).code == packets.STALE  # forged id
    assert (await tap(first.id, first.epoch, "z")).code == packets.STALE
    outcome = await tap(first.id, first.epoch)
    assert (outcome.code, outcome.domain, outcome.packet) == (packets.OK, first.domain, "forums")
    assert (await tap(first.id, first.epoch)).code == packets.STALE  # replay
    assert first.domain in (await _effective(sessionmaker, settings))["forums"]
    assert (await tap(second.id, second.epoch, packets.TAP_DISMISS)).code == packets.OK
    assert second.domain not in (await _effective(sessionmaker, settings))["forums"]
    statuses = {c[0]: c[2] for c in await _candidates(sessionmaker)}
    assert statuses == {first.domain: "added", second.domain: "dismissed"}
    assert (await tap(second.id, second.epoch)).code == packets.STALE


async def test_a_full_packet_leaves_the_candidate_open(sessionmaker):
    settings = _settings(PACKET_GUIDES="g1.example,g2.example,g3.example,g4.example,g5.example")
    await _record(sessionmaker, settings, ["g6.example"], packet="guides", allowed=())
    async with sessionmaker() as session:
        (row,) = await packets.open_candidates(session, "guides")
        outcome = await packets.decide(session, settings, candidate_id=row.id, epoch=row.epoch,
                                       action=packets.TAP_ADD, now=NOW)
    assert outcome.code == packets.FULL
    assert (await _candidates(sessionmaker, "guides"))[0][2] == "open"


async def test_a_stored_candidate_that_became_refused_is_not_added(sessionmaker):
    settings = _settings()
    async with sessionmaker() as session:
        session.add(PacketCandidate(packet="forums", domain="archive.org", origin="filtered",
                                    epoch="abcdef", first_seen_at=NOW, last_seen_at=NOW))
        await session.commit()
        row_id = await session.scalar(select(PacketCandidate.id))
    async with sessionmaker() as session:
        outcome = await packets.decide(session, settings, candidate_id=row_id, epoch="abcdef",
                                       action=packets.TAP_ADD, now=NOW)
    assert outcome.code == packets.PROXY
    assert (await _effective(sessionmaker, settings))["forums"] == ("reddit.com",)


# --- a study job and its list -----------------------------------------------------------


class _Search:
    """A scripted find_urls: what it was asked, and a mid-run write by
    "another process" that must not change the running job's list."""

    def __init__(self, sessionmaker, urls=(), *, error_code=None, citations=(), late=None):
        self.sessionmaker = sessionmaker
        self.urls = urls
        self.error_code = error_code
        self.citations = tuple(Citation(url=u) for u in citations)
        self.late = late
        self.seen: list[tuple] = []

    async def __call__(self, provider, **kwargs):
        self.seen.append(tuple(kwargs["allowed_domains"]))
        if self.late is not None:
            async with self.sessionmaker() as session:
                session.add(PacketSite(packet="forums", domain=self.late, action="add"))
                await session.commit()
        usage = LLMUsage(input_tokens=10, cached_tokens=0, output_tokens=3, cost_usd=decimal.Decimal("0.001"))
        response = LLMResponse(text="", usage=usage, model="fake", citations=self.citations)
        return search.SearchOutcome(urls=tuple(self.urls), error_code=self.error_code, responses=(response,))


async def _study(sessionmaker, clock, settings, searcher, fetcher=None, provider=None):
    async with sessionmaker() as session:
        job_id, refusal = await jobs.enqueue_study(
            session, settings, clock, timezone=TIMEZONE, packet="forums", topic="как высыпаться"
        )
        await session.commit()
    assert refusal is None, refusal

    async def no_fetch(raw_url, **kwargs):
        raise AssertionError("nothing to fetch")

    async with sessionmaker() as session:
        return await jobs.run_research_job(
            session, settings, provider or FakeLLMProvider(text='{"cards": []}'), job_id=job_id,
            clock=clock, timezone=TIMEZONE, fetch_fn=fetcher or no_fetch, search_fn=searcher,
        )


async def test_a_job_searches_and_fetches_within_the_list_it_read_at_its_start(sessionmaker, clock):
    settings = _settings()
    await _add(sessionmaker, settings, "board.example")
    url = "https://board.example/t/1"
    fetched = []

    async def fetcher(raw_url, **kwargs):
        fetched.append(tuple(kwargs.get("allowed_domains") or ()))
        return _clip(raw_url)

    searcher = _Search(sessionmaker, urls=(url,), late="late.example")
    payload = '{"cards": [{"kind": "technique", "text": "Совет.", "quote": "%s", "risk": "low"}]}' % SENTENCE
    await _study(sessionmaker, clock, settings, searcher, fetcher, FakeLLMProvider(text=payload))
    start = ("reddit.com", "board.example")
    assert searcher.seen == [start]
    assert fetched == [start], "the write made mid-run does not reach this job"
    # The next one sees it.
    assert "late.example" in (await _effective(sessionmaker, settings))["forums"]


def _clip(url):
    body = " ".join([SENTENCE] * 3)
    return Clip(url=url, domain="board.example", title="t", text=body,
                text_sha256=hashlib.sha256(body.encode()).hexdigest(), http_status=200)


async def test_a_filtered_search_keeps_its_off_list_sites_as_candidates(sessionmaker, clock):
    settings = _settings()
    searcher = _Search(
        sessionmaker,
        error_code=search.NO_RESULTS_FILTERED,
        citations=(
            "https://www.board.example/t/1?q=private", "https://web.archive.org/web/x",
            "https://forum.other.example/a", "https://reddit.com/r/x",
        ),
    )
    outcome = await _study(sessionmaker, clock, settings, searcher)
    assert (outcome.status, outcome.error_code) == ("failed", search.NO_RESULTS_FILTERED)
    assert outcome.candidates == 2
    rows = await _candidates(sessionmaker)
    assert [r[0] for r in rows] == ["board.example", "forum.other.example"]
    async with sessionmaker() as session:
        stored = (await session.execute(text("select domain from packet_candidate"))).scalars().all()
    assert not any("/" in d or "?" in d for d in stored)


async def test_with_the_switch_off_a_filtered_search_keeps_nothing(sessionmaker, clock):
    settings = _settings(RESEARCH_SOURCES_ENABLED=False)
    searcher = _Search(sessionmaker, error_code=search.NO_RESULTS_FILTERED,
                       citations=("https://board.example/t/1",))
    outcome = await _study(sessionmaker, clock, settings, searcher)
    assert outcome.candidates == 0
    assert await _candidates(sessionmaker) == []


# --- logs -----------------------------------------------------------------------------------


async def test_no_log_line_names_a_domain(sessionmaker, clock, caplog, monkeypatch):
    for name in ("app.core.packets", "app.research.jobs"):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)
    caplog.set_level(logging.DEBUG)
    settings = _settings()
    await _add(sessionmaker, settings, "secretsite.example")
    await _add(sessionmaker, settings, "web.archive.org")
    await _remove(sessionmaker, settings, "secretsite.example")
    await _record(sessionmaker, settings, ["hiddenforum.example"])
    async with sessionmaker() as session:
        (row,) = await packets.open_candidates(session, "forums")
        await packets.decide(session, settings, candidate_id=row.id, epoch=row.epoch,
                             action=packets.TAP_ADD, now=NOW)
    searcher = _Search(sessionmaker, error_code=search.NO_RESULTS_FILTERED,
                       citations=("https://quietboard.example/t/1",))
    await _study(sessionmaker, clock, settings, searcher)
    assert any(getattr(r, "event", None) == "packet_candidates" for r in caplog.records)
    rendered = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    for domain in ("secretsite", "hiddenforum", "quietboard", "archive.org"):
        assert domain not in rendered


async def test_a_page_read_from_an_added_site_is_logged_without_its_domain(
    sessionmaker, clock, caplog, monkeypatch
):
    """The fetch-and-distill path, not only a filtered search: «clip
    distilled» names an env site, never one the owner added."""
    monkeypatch.setattr(logging.getLogger("app.research.jobs"), "disabled", False)
    caplog.set_level(logging.DEBUG)
    settings = _settings()
    await _add(sessionmaker, settings, "secretboard.example")
    payload = '{"cards": [{"kind": "technique", "text": "Совет.", "quote": "%s", "risk": "low"}]}' % SENTENCE

    def fetcher_for(domain):
        async def fetcher(raw_url, **kwargs):
            body = " ".join([SENTENCE] * 3)
            return Clip(url=raw_url, domain=domain, title="t", text=body,
                        text_sha256=hashlib.sha256(body.encode()).hexdigest(), http_status=200)
        return fetcher

    for url, domain in (("https://secretboard.example/t/1", "secretboard.example"),
                        ("https://reddit.com/r/sleep/1", "reddit.com")):
        caplog.clear()
        outcome = await _study(sessionmaker, clock, settings, _Search(sessionmaker, urls=(url,)),
                               fetcher_for(domain), FakeLLMProvider(text=payload))
        assert outcome.status == "done", outcome
        (distilled,) = [r for r in caplog.records if r.getMessage() == "clip distilled"]
        rendered = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
        if domain == "reddit.com":
            assert distilled.domain == "reddit.com"
        else:
            assert distilled.domain == ""
            assert "secretboard" not in rendered


def test_a_log_names_only_an_env_domain_of_a_packet_job():
    settings = _settings()
    assert jobs._log_domain(settings, "forums", "old.reddit.com") == "old.reddit.com"
    assert jobs._log_domain(settings, "forums", "board.example") == ""
    assert jobs._log_domain(settings, None, "board.example") == "board.example"
