"""The lens garden for the Telegram Mini App (docs/miniapp/README.md, Знания
› Сад): what the screen lists and what its buttons do, with no Telegram
message involved.

The web layer may not import `app.vault.lens` (tests/test_vault_notes_
isolation.py); this module is its one door to the garden, named on that
test's allowlist. It shows the user the same lines the garden's Telegram
message already shows them -- a gap's kind, its notes' titles, the
proposed title and the detail -- and the visible cards of a finished
research, never a lens note's body.

Every action is the Telegram button's own core call, with its own checks:

- «сделал» / «не нужно»: `lens.decide_gap` with no message id, so a gap
  is decided whichever garden message carries it (a gap never sent has
  no buttons anywhere and stays stale).
- «исследовать»: `lens.request_research` and `jobs.enqueue_lens_study`
  in one transaction, rolled back on any refusal; /study's quota is
  spent here, at the tap, as in Telegram.
- «в Inbox» / «не нужно» on a research result: `echo_write.adopt_research`
  and the decline sequence of app/tg/garden.py's `_handle_result`. Both
  need the result message's id (the core checks the tap came from it),
  so they are offered only once the result went out to Telegram.
- «проверить» (L6a, docs/decisions.md): app/core/lens_assist.py's
  `check_gap` with no message id -- the gap's recheck in code, on an
  open or done gap that went out to Telegram; nothing is sent anywhere.
- «применить» on a link gap and «набросать» on a missing note (L6a):
  app/core/lens_assist.py's `request` with no message id; the line or
  the drafted note then shows here (and as its Telegram card).
  «Записать» on a line -- after the screen's own «Точно?» -- and «В
  Inbox» on a note are `echo_write.write_gap_draft`, «Нет» / «Не нужно»
  `echo_write.decline_gap_draft`, all with no message id: the draft's
  one-shot claim (ready -> writing) is what keeps a second tap, here or
  in Telegram, from writing twice.

The vault epoch is always the server's (`UserState.vault_epoch`), never
the client's. Logs carry an event name only: no gap id on research lines
(lens.request_research says why), no title, detail or card text.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from app.config import Settings
from app.core import clock as clock_module
from app.core import echo_write, lens_assist
from app.core.clock import Clock
from app.core.state import get_state
from app.research import jobs
from app.vault import lens
from app.vault.client import VaultClient

logger = logging.getLogger(__name__)

OK = "ok"
STALE = "stale"

RESEARCHABLE_KINDS = lens.RESEARCHABLE_KINDS


def research_enabled(settings: Settings) -> bool:
    """Whether «исследовать» can do anything: app/tg/garden.py's
    `research_on`, restated here so the web layer needs no Telegram
    module for it."""
    return jobs.lens_research_enabled(settings) and bool(settings.PACKET_LENS)


def apply_enabled(settings: Settings) -> bool:
    """Whether «применить» can do anything: app/core/lens_assist.py's
    `apply_on`, restated so the web layer reads the switch here."""
    return lens_assist.apply_on(settings)


def draft_enabled(settings: Settings) -> bool:
    """Whether «набросать» can do anything: lens_assist's `draft_on`."""
    return lens_assist.draft_on(settings)


# The draft kinds, for the web layer.
LINK = lens_assist.LINK
NOTE = lens_assist.NOTE


@dataclass(frozen=True)
class PanelCard:
    id: int
    text: str
    domain: str
    source_url: str


@dataclass(frozen=True)
class Panel:
    iso_week: str | None
    last_run_at: object
    open: int
    gaps: tuple[lens.PanelGap, ...]
    research: dict[int, str]
    cards: dict[int, tuple[PanelCard, ...]]
    hidden: dict[int, int]


async def panel(session) -> Panel:
    status = await lens.garden_status(session)
    gaps = tuple(await lens.panel_gaps(session))
    research = await jobs.lens_job_outcomes(session)
    ready = [gap.id for gap in gaps if research.get(gap.id) == jobs.READY]
    views = await jobs.lens_card_views(session, ready)
    cards = {
        gap_id: tuple(PanelCard(id=c.id, text=c.text, domain=c.domain, source_url=c.source_url) for c in view.cards)
        for gap_id, view in views.items()
    }
    hidden = {gap_id: view.hidden for gap_id, view in views.items()}
    return Panel(
        iso_week=status.iso_week if status else None,
        last_run_at=status.last_run_at if status else None,
        open=status.open if status else 0,
        gaps=gaps,
        research=research,
        cards=cards,
        hidden=hidden,
    )


async def decide(session, clock: Clock, gap_id: int, action: str) -> str:
    """`action` is `done` or `dismissed`. OK or STALE. Commits."""
    epoch = (await get_state(session)).vault_epoch
    outcome = await lens.decide_gap(session, gap_id, epoch, action, clock.now_utc())
    await session.commit()
    return OK if outcome == "ok" else STALE


async def research(session, settings: Settings, clock: Clock, gap_id: int) -> tuple[str, str | None]:
    """(OK, None) when queued; (STALE, None) when the gap could not be
    sent to research; (OK, code) when `enqueue_lens_study` refused with
    `code` (DISABLED, EMPTY_PACKET, QUOTA, CAP) and both steps were
    rolled back. Commits only when both succeed."""
    state = await get_state(session)
    outcome = await lens.request_research(session, gap_id, state.vault_epoch, clock.now_utc())
    code = None
    if outcome == "ok":
        _job_id, code = await jobs.enqueue_lens_study(
            session, settings, clock, gap_id=gap_id, timezone=state.timezone
        )
    if outcome == "ok" and code is None:
        await session.commit()
    else:
        await session.rollback()
    logger.info("lens garden press from the mini app", extra={"event": code or ("researched" if outcome == "ok" else "stale")})
    return (OK if outcome == "ok" else STALE), code


async def _result_message(session, gap_id: int) -> int | None:
    gap = (await lens.research_gaps(session, [gap_id])).get(gap_id)
    return gap.research_message_id if gap is not None else None


async def adopt(
    session,
    settings: Settings,
    clock: Clock,
    gap_id: int,
    client_factory: Callable[[Settings], VaultClient] = VaultClient.from_settings,
) -> str:
    """«в Inbox»: echo_write's outcome (OK, EMPTY, REFUSED, UNAVAILABLE)
    or STALE. EMPTY reopens the gap, as in Telegram."""
    message_id = await _result_message(session, gap_id)
    if message_id is None:
        return STALE
    epoch = (await get_state(session)).vault_epoch
    outcome = await echo_write.adopt_research(
        session, client_factory(settings), clock, gap_id=gap_id, epoch=epoch, message_id=message_id
    )
    if outcome == echo_write.EMPTY:
        await lens.reopen_researched(session, gap_id)
        await session.commit()
    logger.info("lens research press from the mini app", extra={"event": outcome})
    return outcome if outcome != echo_write.STALE else STALE


async def decline(
    session,
    settings: Settings,
    clock: Clock,
    gap_id: int,
    client_factory: Callable[[Settings], VaultClient] = VaultClient.from_settings,
) -> str:
    """«не нужно» on a result: `declined`, `adopted_before` (an earlier
    lost «в Inbox» did write the note), UNAVAILABLE, or STALE."""
    message_id = await _result_message(session, gap_id)
    if message_id is None:
        return STALE
    epoch = (await get_state(session)).vault_epoch
    target = await lens.research_target(session, gap_id, epoch, message_id=message_id)
    if target is None:
        return STALE
    settled = None
    row = await echo_write.open_row(session, gap_id)
    if row is not None:
        settled = await echo_write.settle_open(session, client_factory(settings), clock, row)
    if settled in (None, echo_write.NOTHING):
        await jobs.reject_lens_cards(session, gap_id, clock.now_utc())
        await lens.reopen_researched(session, gap_id)
        await session.commit()
        outcome = "declined"
    elif settled == echo_write.OK:
        outcome = "adopted_before"
    else:
        outcome = echo_write.UNAVAILABLE
    logger.info("lens research press from the mini app", extra={"event": outcome})
    return outcome


# --- L6a: «проверить», «применить», «набросать» -----------------------------------------


def _client(settings: Settings, client_factory) -> VaultClient:
    # Looked up per call, not bound at import (tests swap the factory).
    return (client_factory or VaultClient.from_settings)(settings)


async def check(session, clock: Clock, gap_id: int) -> str:
    """«Проверить»: lens_assist.check_gap's outcome (`stale`, or
    lens.apply_recheck's). Commits."""
    epoch = (await get_state(session)).vault_epoch
    outcome = await lens_assist.check_gap(session, clock, gap_id, epoch=epoch)
    logger.info("lens garden press from the mini app", extra={"event": "check_" + outcome})
    return outcome


async def assist_left(session, settings: Settings, clock: Clock, kind: str) -> int:
    """How many «применить» (`kind` LINK) or «набросать» (NOTE) today's
    quota still allows."""
    timezone = (await get_state(session)).timezone
    used = await lens.drafts_made_today(
        session, kind, clock_module.local_date(clock, timezone), timezone
    )
    return max(0, lens_assist.per_day(settings, kind) - used)


async def request_assist(
    session,
    settings: Settings,
    clock: Clock,
    gap_id: int,
    kind: str,
    client_factory: Callable[[Settings], VaultClient] | None = None,
) -> str:
    """«применить» (LINK) or «набросать» (NOTE): lens_assist.request's
    code (`ok`, or why not). Commits only when the draft and its job were
    both made."""
    state = await get_state(session)
    code = await lens_assist.request(
        session, settings, clock, gap_id, epoch=state.vault_epoch, timezone=state.timezone,
        kind=kind, client=_client(settings, client_factory),
    )
    logger.info("lens garden press from the mini app", extra={"event": f"{kind}_{code}"})
    return code


async def write_assist(
    session,
    settings: Settings,
    clock: Clock,
    gap_id: int,
    client_factory: Callable[[Settings], VaultClient] | None = None,
) -> tuple[str, str | None]:
    """«Да, записать» on a line, «В Inbox» on a note:
    `(echo_write.write_gap_draft's outcome, the draft's kind)`."""
    kind = (await lens.assist_states(session)).get(gap_id, (None, None))[0]
    epoch = (await get_state(session)).vault_epoch
    outcome = await echo_write.write_gap_draft(
        session, _client(settings, client_factory), clock, settings=settings, gap_id=gap_id, epoch=epoch
    )
    logger.info("lens garden press from the mini app", extra={"event": f"write_{kind}_{outcome}"})
    return outcome, kind


async def discard_assist(
    session,
    settings: Settings,
    clock: Clock,
    gap_id: int,
    client_factory: Callable[[Settings], VaultClient] | None = None,
) -> tuple[str, str | None]:
    """«Нет» on a ready line, «Не нужно» on a note:
    `(echo_write.decline_gap_draft's outcome, the draft's kind)`."""
    kind = (await lens.assist_states(session)).get(gap_id, (None, None))[0]
    epoch = (await get_state(session)).vault_epoch
    outcome = await echo_write.decline_gap_draft(
        session, _client(settings, client_factory), clock, gap_id=gap_id, epoch=epoch
    )
    logger.info("lens garden press from the mini app", extra={"event": f"discard_{kind}_{outcome}"})
    return outcome, kind
