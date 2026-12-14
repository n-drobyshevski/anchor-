"""Packet sites that grow, the owner approving every one (docs/decisions.md,
"Packet sites the owner approves").

`/study`'s three packets -- forums, guides, ref -- are allowlists of
domains, and until now only the env lists PACKET_FORUMS / PACKET_GUIDES
/ PACKET_REF could change them. With RESEARCH_SOURCES_ENABLED:

- **The owner's word, stored.** `packet_site` holds one `add` or
  `remove` per (packet, domain), written only by a tap in /menu or the
  Mini App (or «➕» on a candidate). A packet's *effective* list is its
  env list minus the removed plus the added, env order first, without
  duplicates, at most `cap(packet)` long (5 for guides, as PACKET_GUIDES
  has always been, 30 for the others). PACKET_LENS is env-only and never
  here. Off, every packet is exactly its env list, whatever is stored:
  turning the switch off is a clean rollback.
- **Candidates, never additions.** A domain a search returned for one of
  this packet's jobs and the allowlist dropped (`record_candidates`, no
  model call: the host only, never a URL), or one «Подобрать сайты»
  suggested (app/research/site_suggest.py), waits as a `packet_candidate`
  for «➕» or «✖». Nothing is added without the owner. A dismissed
  candidate is never offered again for that packet, nor is any domain
  the owner has a word on.
- **What a domain may be** (`check_domain`): app/config.py's
  `normalize_packet_domain` (lowercase, no scheme, port or path, a dot),
  then no IP, no wildcard, proper labels, and never a site that serves
  copies of other sites (`is_proxy`): web archives, Google's cache and
  translate proxies, and the like. `domain_matches` admits subdomains,
  so a parent of such a site (archive.org for web.archive.org,
  google.com for translate.google.com) is refused just the same --
  adding one would make the allowlist the whole web. So is a public
  suffix (`is_public_suffix`: co.uk, github.io), whose subdomains are
  anyone's sites. A stored addition is re-checked on every load, so a
  rule added later drops a domain already stored.

**One list, two ways to read it.** The allowlist a job enforces is read
from the database when the job starts (`effective`, async, always
fresh), and stays the one it read for the rest of the run. The gates
that only get `Settings` -- /menu's packet buttons, the idle gate's
config, the completion message's sites -- read `current`, a snapshot of
the stored words this process last loaded. The snapshot is replaced by
every write here, by every `effective` read, by the menu's own view
(app/tg/router.py) and by each heartbeat tick (app/worker.py), so a
write made in another process (the bot and the worker may be two) is
seen within a tick, about a minute at worst. The snapshot holds the
owner's words, not merged lists: `current` merges them with the
`Settings` it is given, so a changed env list is never hidden by it.

Logs carry event codes and counts only -- never a domain (which sites the
owner reads says what they care about) and never a packet name next to
one.
"""

from __future__ import annotations

import dataclasses
import datetime
import ipaddress
import logging
import re
from collections.abc import Iterable, Mapping

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, normalize_packet_domain
from app.db.models import PacketCandidate, PacketSite
from app.research.addresses import domain_matches

logger = logging.getLogger(__name__)

# The three /study packets (app/research/jobs.py's PACKETS, spelled here
# too so app/tg/menu.py can read a packet without the research package).
PACKETS = ("forums", "guides", "ref")

# The most domains a packet's effective list holds. Guides keeps
# PACKET_GUIDES' five: it is the open slot the owner fills, and an open
# slot with no ceiling is how a packet becomes "the web".
PACKET_MAX = 30
GUIDES_MAX = 5
# Open candidates kept per packet; past it, the least seen (then oldest)
# go.
CANDIDATES_MAX = 50
# A suggested candidate's one line, cut to this (ck_packet_candidate_why_length).
WHY_MAX = 120

# packet_site.action
ADD = "add"
REMOVE = "remove"
# packet_candidate.status
OPEN = "open"
ADDED = "added"
DISMISSED = "dismissed"
# packet_candidate.origin
FILTERED = "filtered"
SUGGESTED = "suggested"

# Where an effective domain comes from, for the Mini App.
ENV = "env"

# Outcome codes, a closed set: the callers word them (app/tg/packet_sites.py).
OK = "ok"
OFF = "off"
UNKNOWN_PACKET = "unknown_packet"
INVALID = "invalid"
PROXY = "proxy"
FULL = "full"
ALREADY = "already"
NOT_LISTED = "not_listed"
STALE = "stale"

# A tap's action as callback data spells it (`ps:<a|x>:<id>:<epoch>`).
TAP_ADD = "a"
TAP_DISMISS = "x"

# packet_candidate.id is an INTEGER: a forged larger number would make
# asyncpg raise rather than match nothing.
_INTEGER_MAX = 2**31 - 1

# --- what a domain may be ------------------------------------------------------

# Sites that serve a copy of any other site: a web archive, a search
# engine's cache, a translation or reading proxy. Any one of them, or
# anything under it, or any parent of it, in an allowlist would admit
# the whole web through it (`domain_matches` takes subdomains).
PROXY_ROOTS: tuple[str, ...] = (
    "archive.org",
    "archive.ph",
    "archive.today",
    "archive.is",
    "archive.li",
    "archive.vn",
    "archive.md",
    "archive.fo",
    "archive.ec",
    "ghostarchive.org",
    "cachedview.nl",
    "webcitation.org",
    "perma.cc",
    "megalodon.jp",
    "arquivo.pt",
    "webarchive.org.uk",
    "wikiwix.com",
    "timetravel.mementoweb.org",
    "webcache.googleusercontent.com",
    "googleusercontent.com",
    "googleweblight.com",
    "translate.goog",
    "translatetheweb.com",
    "bingj.com",
    "translated.turbopages.org",
    "turbopages.org",
    "startpage.com",
    "r.jina.ai",
    "12ft.io",
    "1ft.io",
    # Google's AMP cache: <site>.cdn.ampproject.org/c/s/<site>/... is a
    # copy of any AMP page on the web.
    "ampproject.org",
    "ampproject.net",
    "yandexwebcache.net",
    "removepaywall.com",
    "smry.ai",
    "proxysite.com",
    "croxyproxy.com",
    "hidester.com",
)
# translate.google.<tld>, translate.yandex.<tld> and their parents
# (google.<tld>, yandex.<tld>), for every country domain at once.
_PROXY_FAMILIES = ("google", "yandex")
_PROXY_FAMILY_HEADS = ("translate", "webcache")

# Public suffixes: names under which anyone may register or host a site
# of their own, so that admitting one (`domain_matches` takes
# subdomains) would admit every site under it, attacker pages included
# -- the "allowlist becomes the web" case above, by another door. Not
# the whole Public Suffix List, which the tree does not carry: the
# second-level registries of country domains (`_SLD_LABELS` under any
# two-letter top-level label: co.uk, com.au, org.ru) and the hosting
# platforms below, which is where a suggestion or a candidate would
# plausibly come from.
_SLD_LABELS = frozenset({
    "ac", "biz", "co", "com", "edu", "gen", "go", "gob", "gouv", "gov", "govt", "info",
    "int", "ltd", "me", "mil", "ne", "net", "nhs", "nom", "or", "org", "plc", "sch",
})
PUBLIC_SUFFIXES: tuple[str, ...] = (
    # Russian regional and open second-level names.
    "msk.ru", "spb.ru", "msk.su", "spb.su", "pp.ru", "narod.ru", "ucoz.ru", "ucoz.net",
    # Hosting and page platforms: every subdomain is someone's own site.
    "github.io", "gitlab.io", "githubusercontent.com", "blogspot.com", "netlify.app",
    "vercel.app", "pages.dev", "workers.dev", "web.app", "firebaseapp.com",
    "appspot.com", "herokuapp.com", "azurewebsites.net", "cloudfront.net",
    "amazonaws.com", "glitch.me", "onrender.com", "fly.dev", "neocities.org",
    "ngrok.io", "ngrok-free.app", "surge.sh", "repl.co", "replit.app", "up.railway.app",
    "deno.dev", "codeberg.page", "readthedocs.io", "gitbook.io",
)


def is_public_suffix(domain: str) -> bool:
    """Whether `domain` is itself a public suffix (`PUBLIC_SUFFIXES`, or a
    country registry's second level such as co.uk). A site *under* one
    (forum.co.uk, someone.github.io) is not."""
    domain = domain.strip().lower().rstrip(".")
    if domain in PUBLIC_SUFFIXES:
        return True
    labels = domain.split(".")
    return (
        len(labels) == 2
        and len(labels[1]) == 2
        and labels[1].isalpha()
        and labels[0] in _SLD_LABELS
    )


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# The prefixes a page's host often carries in front of a site's own
# domain; a candidate is the site, not its mobile or www door.
_HOST_PREFIXES = ("www.", "m.", "mobile.", "amp.")


def is_proxy(domain: str) -> bool:
    """Whether `domain` serves (or is a parent of a site that serves)
    copies of arbitrary sites (`PROXY_ROOTS`, and the translate and cache
    doors of Google and Yandex in every country)."""
    domain = domain.strip().lower().rstrip(".")
    if domain_matches(domain, PROXY_ROOTS):
        return True
    if any(root.endswith("." + domain) for root in PROXY_ROOTS):
        return True
    labels = domain.split(".")
    for family in _PROXY_FAMILIES:
        if family not in labels:
            continue
        at = labels.index(family)
        tail = labels[at + 1:]
        if not 1 <= len(tail) <= 2 or not all(t.isalpha() and len(t) <= 3 for t in tail):
            continue
        head = labels[:at]
        if not head or head[-1] in _PROXY_FAMILY_HEADS:
            return True
    return False


def check_domain(raw) -> tuple[str | None, str]:
    """`(domain, OK)` for a domain a packet may hold, else `(None, code)`:
    `INVALID` (not a bare public domain: app/config.py's
    `normalize_packet_domain`, then no IP, no wildcard, no whitespace,
    proper labels, a top-level label that starts with a letter, and not
    a public suffix such as co.uk or github.io: `is_public_suffix`) or
    `PROXY` (`is_proxy`). Non-ASCII names are punycoded."""
    if not isinstance(raw, str):
        return None, INVALID
    value = raw.strip()
    if not value or len(value) > 253 or any(c.isspace() for c in value):
        return None, INVALID
    if "*" in value or "@" in value or "?" in value or "#" in value:
        return None, INVALID
    try:
        domain = normalize_packet_domain(value)
    except ValueError:
        return None, INVALID
    if not domain.isascii():
        try:
            domain = domain.encode("idna").decode("ascii")
        except (UnicodeError, ValueError):
            return None, INVALID
    if not 3 <= len(domain) <= 253:
        return None, INVALID
    try:
        ipaddress.ip_address(domain)
        return None, INVALID
    except ValueError:
        pass
    labels = domain.split(".")
    if any(not _LABEL.fullmatch(label) for label in labels):
        return None, INVALID
    if not labels[-1][0].isalpha():
        return None, INVALID
    if is_proxy(domain):
        return None, PROXY
    if is_public_suffix(domain):
        return None, INVALID
    return domain, OK


def candidate_domain(host: str) -> str | None:
    """The domain a page's host stands for, or None when it is not one a
    packet may hold: `www.`, `m.`, `mobile.` or `amp.` dropped (when a
    domain is left behind them), then `check_domain`."""
    host = (host or "").strip().lower().rstrip(".")
    for prefix in _HOST_PREFIXES:
        if host.startswith(prefix) and host.count(".") >= 2:
            host = host[len(prefix):]
            break
    domain, code = check_domain(host)
    return domain if code == OK else None


# --- the effective list --------------------------------------------------------


def cap(packet: str) -> int:
    return GUIDES_MAX if packet == "guides" else PACKET_MAX


def env_lists(settings: Settings) -> dict[str, tuple[str, ...]]:
    return {
        "forums": tuple(settings.PACKET_FORUMS),
        "guides": tuple(settings.PACKET_GUIDES),
        "ref": tuple(settings.PACKET_REF),
    }


def merge(
    env: Iterable[str], added: Iterable[str], removed: Iterable[str], limit: int
) -> tuple[str, ...]:
    """Env minus removed plus added: env order first, then the additions
    in the order they were made, no duplicates, at most `limit`."""
    gone = set(removed)
    out: list[str] = []
    for domain in (*env, *added):
        if domain in gone or domain in out:
            continue
        out.append(domain)
    return tuple(out[:limit])


@dataclasses.dataclass(frozen=True)
class Words:
    """The owner's stored words: per packet, the added domains (in the
    order they were added) and the removed ones."""

    added: Mapping[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)
    removed: Mapping[str, frozenset[str]] = dataclasses.field(default_factory=dict)

    def effective(self, settings: Settings) -> dict[str, tuple[str, ...]]:
        env = env_lists(settings)
        return {
            packet: merge(
                env[packet],
                self.added.get(packet, ()),
                self.removed.get(packet, frozenset()),
                cap(packet),
            )
            for packet in PACKETS
        }


# This process's snapshot of the stored words (module docstring). None
# until the first load: `current` then answers with the env lists.
_snapshot: Words | None = None


def reset_cache() -> None:
    """Forget the snapshot (tests; a fresh process starts without one)."""
    global _snapshot
    _snapshot = None


def current(settings: Settings) -> dict[str, tuple[str, ...]]:
    """Every packet's effective list, from this process's snapshot: for
    the synchronous gates (module docstring). The env lists exactly while
    RESEARCH_SOURCES_ENABLED is off, or before anything was loaded."""
    if not settings.RESEARCH_SOURCES_ENABLED or _snapshot is None:
        return env_lists(settings)
    return _snapshot.effective(settings)


def domains(settings: Settings, packet: str | None) -> tuple[str, ...] | None:
    """`current`'s list for one packet, or None for a name that is not a
    packet."""
    if packet not in PACKETS:
        return None
    return current(settings)[packet]


async def load_words(session: AsyncSession) -> Words:
    rows = (
        await session.execute(
            select(PacketSite.packet, PacketSite.domain, PacketSite.action).order_by(
                PacketSite.created_at, PacketSite.id
            )
        )
    ).all()
    added: dict[str, list[str]] = {}
    removed: dict[str, set[str]] = {}
    for packet, domain, action in rows:
        if action == ADD:
            # Re-checked on every load: a domain stored before a rule
            # refused it (a proxy or public suffix added to the lists
            # above later) stops counting at once, not when the owner
            # notices and removes it.
            if check_domain(domain) != (domain, OK):
                continue
            added.setdefault(packet, []).append(domain)
        else:
            removed.setdefault(packet, set()).add(domain)
    return Words(
        added={p: tuple(v) for p, v in added.items()},
        removed={p: frozenset(v) for p, v in removed.items()},
    )


async def refresh(session: AsyncSession, settings: Settings) -> None:
    """Reload this process's snapshot (a no-op while the switch is off)."""
    global _snapshot
    if not settings.RESEARCH_SOURCES_ENABLED:
        return
    _snapshot = await load_words(session)


async def effective(session: AsyncSession, settings: Settings) -> dict[str, tuple[str, ...]]:
    """Every packet's effective list, read from the database now (and
    the snapshot replaced with what was read). The env lists, with no
    query, while the switch is off."""
    if not settings.RESEARCH_SOURCES_ENABLED:
        return env_lists(settings)
    await refresh(session, settings)
    assert _snapshot is not None
    return _snapshot.effective(settings)


async def effective_domains(
    session: AsyncSession, settings: Settings, packet: str | None
) -> tuple[str, ...] | None:
    """`effective`'s list for one packet; None for a name that is not one."""
    if packet not in PACKETS:
        return None
    return (await effective(session, settings))[packet]


# --- the owner's writes ----------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Outcome:
    """What a write did: `code` (OK or a refusal), and the domain and
    packet it was about, for the caller's reply (never for a log)."""

    code: str
    packet: str | None = None
    domain: str | None = None


def writable(settings: Settings) -> bool:
    """The owner's packet sites exist: research and the switch both on."""
    return settings.RESEARCH_ENABLED and settings.RESEARCH_SOURCES_ENABLED


async def _add(
    session: AsyncSession, settings: Settings, packet: str, domain: str, now: datetime.datetime
) -> str:
    """Put `domain` into `packet`, uncommitted: ALREADY when the list
    already admits it (itself or a parent), FULL at the cap, else OK. An
    env domain the owner had removed is restored (its `remove` row goes);
    any other is an `add` row. A candidate for it becomes `added`."""
    words = await load_words(session)
    listed = words.effective(settings)[packet]
    if domain_matches(domain, listed):
        code = ALREADY
    elif len(listed) >= cap(packet):
        return FULL
    else:
        code = OK
        if domain in env_lists(settings)[packet]:
            await session.execute(
                delete(PacketSite).where(PacketSite.packet == packet, PacketSite.domain == domain)
            )
        else:
            await session.execute(
                pg_insert(PacketSite)
                .values(packet=packet, domain=domain, action=ADD, created_at=now)
                .on_conflict_do_update(
                    constraint="uq_packet_site_packet_domain",
                    set_={"action": ADD, "created_at": now},
                )
            )
    await session.execute(
        update(PacketCandidate)
        .where(
            PacketCandidate.packet == packet,
            PacketCandidate.domain == domain,
            PacketCandidate.status != ADDED,
        )
        .values(status=ADDED, decided_at=now)
    )
    return code


async def add_domain(
    session: AsyncSession, settings: Settings, *, packet: str, raw: str, now: datetime.datetime
) -> Outcome:
    """The owner adds a domain to a packet: OFF, UNKNOWN_PACKET, INVALID,
    PROXY, ALREADY, FULL or OK. Committed, and the snapshot refreshed."""
    if not writable(settings):
        return Outcome(OFF)
    if packet not in PACKETS:
        return Outcome(UNKNOWN_PACKET)
    domain, code = check_domain(raw)
    if domain is None:
        _log_refused(code)
        return Outcome(code, packet=packet)
    code = await _add(session, settings, packet, domain, now)
    if code not in (OK, ALREADY):
        await session.rollback()
        _log_refused(code)
        return Outcome(code, packet=packet, domain=domain)
    await session.commit()
    await refresh(session, settings)
    logger.info("packet site added", extra={"event": "packet_site_add", "error_code": code})
    return Outcome(code, packet=packet, domain=domain)


async def remove_domain(
    session: AsyncSession, settings: Settings, *, packet: str, raw: str, now: datetime.datetime
) -> Outcome:
    """The owner takes a domain out of a packet: an env domain is
    recorded as removed, an added one turns into a removal (so it is not
    offered again either). OFF, UNKNOWN_PACKET, INVALID, NOT_LISTED or
    OK. Committed, and the snapshot refreshed."""
    if not writable(settings):
        return Outcome(OFF)
    if packet not in PACKETS:
        return Outcome(UNKNOWN_PACKET)
    if not isinstance(raw, str):
        return Outcome(INVALID, packet=packet)
    try:
        domain = normalize_packet_domain(raw)
    except ValueError:
        return Outcome(INVALID, packet=packet)
    words = await load_words(session)
    if domain not in words.effective(settings)[packet]:
        return Outcome(NOT_LISTED, packet=packet, domain=domain)
    await session.execute(
        pg_insert(PacketSite)
        .values(packet=packet, domain=domain, action=REMOVE, created_at=now)
        .on_conflict_do_update(
            constraint="uq_packet_site_packet_domain",
            set_={"action": REMOVE, "created_at": now},
        )
    )
    await session.commit()
    await refresh(session, settings)
    logger.info("packet site removed", extra={"event": "packet_site_remove"})
    return Outcome(OK, packet=packet, domain=domain)


def _log_refused(code: str) -> None:
    logger.info("packet site refused", extra={"event": "packet_site_refused", "error_code": code})


# --- candidates ------------------------------------------------------------------


async def _spoken_for(session: AsyncSession, packet: str) -> set[str]:
    """Every domain of `packet` the owner has a word on, or a candidate
    that is no longer open (added or dismissed): none is offered again."""
    sites = (
        await session.execute(select(PacketSite.domain).where(PacketSite.packet == packet))
    ).scalars().all()
    decided = (
        await session.execute(
            select(PacketCandidate.domain).where(
                PacketCandidate.packet == packet, PacketCandidate.status != OPEN
            )
        )
    ).scalars().all()
    return set(sites) | set(decided)


async def _trim(session: AsyncSession, packet: str) -> int:
    """Drop the open candidates of `packet` past CANDIDATES_MAX, the least
    seen and then the oldest first. Flushes."""
    keep = (
        select(PacketCandidate.id)
        .where(PacketCandidate.packet == packet, PacketCandidate.status == OPEN)
        .order_by(
            PacketCandidate.seen_count.desc(),
            PacketCandidate.last_seen_at.desc(),
            PacketCandidate.id.desc(),
        )
        .limit(CANDIDATES_MAX)
        .scalar_subquery()
    )
    dropped = (
        await session.execute(
            delete(PacketCandidate).where(
                PacketCandidate.packet == packet,
                PacketCandidate.status == OPEN,
                PacketCandidate.id.not_in(keep),
            )
        )
    ).rowcount or 0
    await session.flush()
    return dropped


async def record_candidates(
    session: AsyncSession,
    settings: Settings,
    *,
    packet: str | None,
    hosts: Iterable[str],
    allowed: Iterable[str],
    now: datetime.datetime,
) -> int:
    """Keep the domains a search returned off `packet`'s allowlist as
    candidates (no model call). Only for the three packets and only while
    the owner's packet sites exist (`writable`). Each host becomes its
    domain (`candidate_domain`); an invalid or proxy one, one the list
    (`allowed`, the job's own) already admits, and one the owner has a
    word on or decided are skipped. A domain is counted once per call: a
    new one is an open `filtered` candidate, an open one is seen once
    more. Then the packet is trimmed to CANDIDATES_MAX open ones.
    Flushes, never commits. Returns how many domains were recorded."""
    if packet not in PACKETS or not writable(settings):
        return 0
    allowed = tuple(allowed)
    wanted: list[str] = []
    for host in hosts:
        domain = candidate_domain(host)
        if domain is None or domain in wanted or domain_matches(domain, allowed):
            continue
        wanted.append(domain)
    if not wanted:
        return 0
    spoken = await _spoken_for(session, packet)
    wanted = [domain for domain in wanted if domain not in spoken]
    for domain in wanted:
        statement = pg_insert(PacketCandidate).values(
            packet=packet,
            domain=domain,
            origin=FILTERED,
            seen_count=1,
            status=OPEN,
            first_seen_at=now,
            last_seen_at=now,
        )
        await session.execute(
            statement.on_conflict_do_update(
                constraint="uq_packet_candidate_packet_domain",
                set_={
                    "seen_count": PacketCandidate.seen_count + 1,
                    "last_seen_at": now,
                },
                where=PacketCandidate.status == OPEN,
            )
        )
    await session.flush()
    if wanted:
        await _trim(session, packet)
        logger.info(
            "packet candidates recorded",
            extra={"event": "packet_candidates", "count": len(wanted)},
        )
    return len(wanted)


async def add_suggested(
    session: AsyncSession,
    settings: Settings,
    *,
    packet: str,
    items: Iterable[tuple[str, str | None]],
    suggest_id: int,
    now: datetime.datetime,
) -> int:
    """Store a «Подобрать сайты» run's survivors as `suggested`
    candidates: `(domain, why)` pairs already through `check_domain` and
    the why's screens (app/research/site_suggest.py). One the list admits
    or the owner spoke for is skipped; an open one takes the run's why
    and is seen once more. Flushes, never commits. Returns how many."""
    if packet not in PACKETS:
        return 0
    listed = (await load_words(session)).effective(settings)[packet]
    spoken = await _spoken_for(session, packet)
    stored = 0
    for domain, why in items:
        if domain in spoken or domain_matches(domain, listed):
            continue
        why = (why or None) and why[:WHY_MAX]
        statement = pg_insert(PacketCandidate).values(
            packet=packet,
            domain=domain,
            origin=SUGGESTED,
            why=why,
            seen_count=1,
            status=OPEN,
            suggest_id=suggest_id,
            first_seen_at=now,
            last_seen_at=now,
        )
        await session.execute(
            statement.on_conflict_do_update(
                constraint="uq_packet_candidate_packet_domain",
                set_={
                    "seen_count": PacketCandidate.seen_count + 1,
                    "last_seen_at": now,
                    "why": func.coalesce(statement.excluded.why, PacketCandidate.why),
                    "suggest_id": suggest_id,
                },
                where=PacketCandidate.status == OPEN,
            )
        )
        stored += 1
    await session.flush()
    if stored:
        await _trim(session, packet)
    return stored


@dataclasses.dataclass(frozen=True)
class Candidate:
    """One candidate as a message or the Mini App shows it."""

    id: int
    packet: str
    domain: str
    origin: str
    why: str | None
    seen_count: int
    status: str
    epoch: str


def _view(row: PacketCandidate) -> Candidate:
    return Candidate(
        id=row.id,
        packet=row.packet,
        domain=row.domain,
        origin=row.origin,
        why=row.why,
        seen_count=row.seen_count,
        status=row.status,
        epoch=row.epoch,
    )


async def open_candidates(
    session: AsyncSession, packet: str, *, limit: int | None = None
) -> list[Candidate]:
    """A packet's open candidates: the most seen first, then the most
    recently seen, then in the order they were found."""
    query = (
        select(PacketCandidate)
        .where(PacketCandidate.packet == packet, PacketCandidate.status == OPEN)
        .order_by(
            PacketCandidate.seen_count.desc(),
            PacketCandidate.last_seen_at.desc(),
            PacketCandidate.id,
        )
    )
    if limit is not None:
        query = query.limit(limit)
    return [_view(row) for row in (await session.execute(query)).scalars().all()]


async def suggested_by(session: AsyncSession, suggest_id: int) -> list[Candidate]:
    """The open candidates a «Подобрать сайты» run left, in id order."""
    rows = (
        await session.execute(
            select(PacketCandidate)
            .where(PacketCandidate.suggest_id == suggest_id, PacketCandidate.status == OPEN)
            .order_by(PacketCandidate.id)
        )
    ).scalars().all()
    return [_view(row) for row in rows]


async def decide(
    session: AsyncSession,
    settings: Settings,
    *,
    candidate_id: int,
    epoch: str,
    action: str,
    now: datetime.datetime,
) -> Outcome:
    """One tap on a candidate, one transaction. A conditional UPDATE on
    the open row with this epoch -- none is STALE (a replay, a decided
    candidate, a button from before /delete, a forged id), and nothing
    else happens. «✖» dismisses it. «➕» puts its domain into the packet
    through `_add`'s checks: FULL rolls the whole tap back (the candidate
    stays open); ALREADY counts as added. OFF while the switch is off."""
    if not writable(settings):
        return Outcome(OFF)
    if action not in (TAP_ADD, TAP_DISMISS) or not 0 < candidate_id <= _INTEGER_MAX:
        return Outcome(STALE)
    status = ADDED if action == TAP_ADD else DISMISSED
    row = (
        await session.execute(
            update(PacketCandidate)
            .where(
                PacketCandidate.id == candidate_id,
                PacketCandidate.status == OPEN,
                PacketCandidate.epoch == epoch,
            )
            .values(status=status, decided_at=now)
            .returning(PacketCandidate.packet, PacketCandidate.domain)
            .execution_options(synchronize_session=False)
        )
    ).first()
    if row is None:
        await session.rollback()
        return Outcome(STALE)
    packet, domain = row
    code = OK
    if status == ADDED:
        # Stored candidates were checked on the way in; checked again, as
        # the rules may have grown since.
        checked, why_not = check_domain(domain)
        if checked is None:
            await session.rollback()
            _log_refused(why_not)
            return Outcome(why_not, packet=packet, domain=domain)
        code = await _add(session, settings, packet, domain, now)
        if code not in (OK, ALREADY):
            await session.rollback()
            _log_refused(code)
            return Outcome(code, packet=packet, domain=domain)
        code = OK
    await session.commit()
    await refresh(session, settings)
    logger.info("packet candidate decided", extra={"event": f"packet_candidate_{status}"})
    return Outcome(code, packet=packet, domain=domain)


# --- the Mini App's view -----------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class PacketView:
    """One packet as the Mini App shows it: its effective domains, each
    marked `env` or `added`; the domains the owner took out; its open
    candidates; and its cap."""

    name: str
    domains: tuple[tuple[str, str], ...]
    removed: tuple[str, ...]
    candidates: tuple[Candidate, ...]
    cap: int


async def overview(session: AsyncSession, settings: Settings) -> list[PacketView]:
    words = await load_words(session)
    lists = words.effective(settings)
    env = env_lists(settings)
    views: list[PacketView] = []
    for packet in PACKETS:
        removed = tuple(
            sorted(d for d in words.removed.get(packet, frozenset()))
        )
        views.append(
            PacketView(
                name=packet,
                domains=tuple(
                    (domain, ENV if domain in env[packet] else ADD) for domain in lists[packet]
                ),
                removed=removed,
                candidates=tuple(await open_candidates(session, packet)),
                cap=cap(packet),
            )
        )
    return views


__all__ = [
    "ADD",
    "ADDED",
    "ALREADY",
    "CANDIDATES_MAX",
    "DISMISSED",
    "ENV",
    "FILTERED",
    "FULL",
    "GUIDES_MAX",
    "INVALID",
    "NOT_LISTED",
    "OFF",
    "OK",
    "OPEN",
    "PACKETS",
    "PACKET_MAX",
    "PROXY",
    "PROXY_ROOTS",
    "REMOVE",
    "STALE",
    "SUGGESTED",
    "TAP_ADD",
    "TAP_DISMISS",
    "UNKNOWN_PACKET",
    "WHY_MAX",
    "Candidate",
    "Outcome",
    "PacketView",
    "Words",
    "add_domain",
    "add_suggested",
    "candidate_domain",
    "cap",
    "check_domain",
    "current",
    "decide",
    "domains",
    "effective",
    "effective_domains",
    "env_lists",
    "is_proxy",
    "load_words",
    "merge",
    "open_candidates",
    "overview",
    "record_candidates",
    "refresh",
    "remove_domain",
    "reset_cache",
    "suggested_by",
    "writable",
]
