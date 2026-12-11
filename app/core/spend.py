"""Spend queries and cost computation against `spend_ledger` (plan section 10).

1b added only the read path, for /state. 1c adds the write side: cost
computation (compute_cost) and the cap check (check_cap) that
core/turn.py calls before every LLM call, per the user's decision to
ship the daily cap in 1c rather than 1d (plan section 0: the wallet
guard must exist the moment the API key goes live).

3a moves "today" onto the injected clock (phase-3 plan section 3).
`local_date_for(timezone)` is gone; every caller now passes a Clock and
goes through `app.core.clock.local_date`, so there is one definition of
the local calendar day for the whole application and a frozen clock can
drive the budget across a simulated midnight. The DST property it
carried -- that the cap rolls over on the user's calendar day, not
UTC's -- is unchanged and still tested here and in tests/test_clock.py.

Runtime model choice (docs/decisions.md) adds one rule to the price
lookup: a model the owner picked in ⚙️ Настройки › 🧠 Модели bills at
the prices stored on its override row (OpenRouter's catalog, when it
was picked) -- see `price_triple_for`. The vendor-reported cost still
wins over both, exactly as before.
"""

from __future__ import annotations

import datetime
import decimal
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core import clock as clock_module
from app.core.clock import Clock
from app.db.models import IdleRun, SpendLedger
from app.llm import models as llm_models
from app.llm.provider import LLMUsage

_CENTS_EXPONENT = decimal.Decimal("0.000001")  # Numeric(10, 6): quantize to 6dp


async def today_usd(
    session: AsyncSession, clock: Clock, timezone: str
) -> decimal.Decimal:
    """Sum usd_cost in spend_ledger for "today" in `timezone` (an IANA name)."""
    local_today = clock_module.local_date(clock, timezone)
    result = await session.execute(
        select(func.coalesce(func.sum(SpendLedger.usd_cost), 0)).where(
            SpendLedger.local_date == local_today
        )
    )
    return decimal.Decimal(result.scalar_one())


async def today_by_category(
    session: AsyncSession, clock: Clock, timezone: str
) -> dict[str, decimal.Decimal]:
    """Today's spend per ledger category, largest first (plan section 11).

    Categories are not enumerated here: the ledger takes whatever
    category the writer used (chat, ooc, summary, extractor, and later
    welfare and checkin), and /state should show a new one the day it
    first appears rather than the day someone remembers to add it to a
    list.
    """
    local_today = clock_module.local_date(clock, timezone)
    result = await session.execute(
        select(SpendLedger.category, func.sum(SpendLedger.usd_cost))
        .where(SpendLedger.local_date == local_today)
        .group_by(SpendLedger.category)
        .order_by(func.sum(SpendLedger.usd_cost).desc())
    )
    return {category: decimal.Decimal(total) for category, total in result.all()}


async def today_idle_usd(
    session: AsyncSession, clock: Clock, timezone: str
) -> decimal.Decimal:
    """Sum today's spend_ledger rows whose category starts with 'idle:'
    (Phase 6 plan section 2; milestone 6a).

    Idle jobs ledger under `idle:<kind>` (e.g. `idle:backfill`), never a
    bare `idle` -- see app/core/idle/backfill.py -- so `LIKE 'idle:%'`
    is the whole match and needs no escaping: neither `_` nor `%`
    appears in any kind constant in app/core/idle/__init__.py.

    6d adds one exception: idle `research` runs the unchanged Phase 4
    /study pipeline, which ledgers under its own `research` category,
    so those rows cannot match `idle:%`. Their cost is taken from
    `idle_run.usd_cost` instead (app/core/idle/research.py reads it back
    from study_job), which keeps IDLE_USD_CAP honest without touching
    the pipeline and without counting anything twice. L4's idle
    `lens_research` does the same, and so does the weekly
    `interest_suggest` batch (anchor-interest-suggestions-plan.md
    section 5a), whose call ledgers under `interest_suggest`, the
    category it shares with `/interests suggest`.
    """
    local_today = clock_module.local_date(clock, timezone)
    result = await session.execute(
        select(func.coalesce(func.sum(SpendLedger.usd_cost), 0))
        .where(SpendLedger.local_date == local_today)
        .where(SpendLedger.category.like("idle:%"))
    )
    research = await session.execute(
        select(func.coalesce(func.sum(IdleRun.usd_cost), 0))
        .where(IdleRun.local_date == local_today)
        # L4: idle `lens_research` ledgers the same way (app/core/idle/
        # lens_research.py), its query call included; and the weekly
        # suggestion batch (app/core/idle/interest_suggest.py).
        .where(IdleRun.kind.in_(("research", "lens_research", "interest_suggest")))
    )
    return decimal.Decimal(result.scalar_one()) + decimal.Decimal(research.scalar_one())


class SpendHistory(NamedTuple):
    """The last `days` local dates of spend (oldest first, every date
    present, 0 on a quiet day), each with its per-category split, and the
    same window's total per model."""

    days: list[tuple[datetime.date, decimal.Decimal, dict[str, decimal.Decimal]]]
    by_model: dict[str, decimal.Decimal]


async def history(
    session: AsyncSession, clock: Clock, timezone: str, days: int
) -> SpendHistory:
    """Spend per local date over the last `days` days, today included
    (the web's Лимиты screen). Same ledger, same local dates as
    `today_usd`, so today's bar always equals the cap check's figure."""
    today = clock_module.local_date(clock, timezone)
    first = today - datetime.timedelta(days=days - 1)
    rows = await session.execute(
        select(SpendLedger.local_date, SpendLedger.category, func.sum(SpendLedger.usd_cost))
        .where(SpendLedger.local_date >= first, SpendLedger.local_date <= today)
        .group_by(SpendLedger.local_date, SpendLedger.category)
    )
    per_day: dict[datetime.date, dict[str, decimal.Decimal]] = {}
    for local_date, category, total in rows.all():
        per_day.setdefault(local_date, {})[category] = decimal.Decimal(total)
    series = []
    for offset in range(days):
        date = first + datetime.timedelta(days=offset)
        categories = dict(sorted(per_day.get(date, {}).items(), key=lambda item: item[1], reverse=True))
        series.append((date, sum(categories.values(), decimal.Decimal(0)), categories))

    models = await session.execute(
        select(SpendLedger.model, func.sum(SpendLedger.usd_cost))
        .where(SpendLedger.local_date >= first, SpendLedger.local_date <= today)
        .group_by(SpendLedger.model)
        .order_by(func.sum(SpendLedger.usd_cost).desc())
    )
    by_model = {(model or "—"): decimal.Decimal(total) for model, total in models.all()}
    return SpendHistory(series, by_model)


async def check_cap(
    session: AsyncSession, settings: Settings, clock: Clock, timezone: str
) -> bool:
    """True iff today's spend has already reached DAILY_USD_CAP.

    Called *before* the LLM call (plan section 8 step 3): the check can
    let one call overshoot the cap slightly, which plan section 8
    explicitly accepts, in exchange for never blocking a call that is
    already in flight.
    """
    spent = await today_usd(session, clock, timezone)
    return spent >= decimal.Decimal(str(settings.DAILY_USD_CAP))


def price_triple_for(model: str | None, settings: Settings) -> tuple[
    decimal.Decimal, decimal.Decimal, decimal.Decimal
]:
    """The (input, cached, output) USD-per-million triple for `model`.

    2a makes cost model-aware (phase-2 plan section 2). The main model
    is matched first, so that when LLM_MODEL and LLM_MODEL_CHEAP name
    the same model -- which they do today, by decision -- the main
    triple is the one that applies and the two settings can never
    disagree about the price of one model.

    An unrecognized model (or None, which is what every Phase 1 caller
    passes) falls back to the main triple. That is the conservative
    direction: the main model is the more expensive of the two in every
    configuration where they differ at all, so an unknown model is
    never under-billed against the daily cap.

    Settings prices are floats and usd_cost is Numeric(10,6), so every
    price is converted via Decimal(str(price)) -- Decimal(float) would
    drag in that float's binary representation error (Decimal(0.1) is
    not 0.1), which would show up from the sixth decimal place onward.

    Runtime model choice: an overridden model whose row carries prices
    (app/llm/models.py's `override_prices`, through the resolver
    app/main.py installed) is priced at those first, ahead of the env
    triples. Those are the catalog's own figures for that exact model,
    taken when it was picked, while the env triples are only right for
    the model each env setting names -- a role switched to a model env
    has never heard of would otherwise bill at the main model's prices.
    An overridden model without prices (picked while OpenRouter was
    unreachable) falls through to the rules below unchanged, and with no
    resolver installed (every test that does not install one, and the
    offline eval) nothing here changes at all. Stored prices are already
    Decimals, so no float conversion applies to them.
    """
    stored = llm_models.override_prices(model)
    if stored is not None:
        return stored
    if model is not None and model != settings.LLM_MODEL:
        if model == settings.LLM_MODEL_CHEAP:
            return (
                decimal.Decimal(str(settings.LLM_CHEAP_PRICE_IN)),
                decimal.Decimal(str(settings.LLM_CHEAP_PRICE_CACHED)),
                decimal.Decimal(str(settings.LLM_CHEAP_PRICE_OUT)),
            )
        # H2. Checked after cheap for the same reason cheap is checked
        # after main: whichever setting names the model first wins, so
        # two settings pointing at one model can never disagree about
        # its price.
        if model == settings.LLM_MODEL_SAFETY:
            return (
                decimal.Decimal(str(settings.LLM_SAFETY_PRICE_IN)),
                decimal.Decimal(str(settings.LLM_SAFETY_PRICE_CACHED)),
                decimal.Decimal(str(settings.LLM_SAFETY_PRICE_OUT)),
            )
    return (
        decimal.Decimal(str(settings.LLM_PRICE_IN)),
        decimal.Decimal(str(settings.LLM_PRICE_CACHED)),
        decimal.Decimal(str(settings.LLM_PRICE_OUT)),
    )


# H4: which of the two prices a ledger row carries. Recorded because
# they are not the same kind of number -- VENDOR is what OpenRouter says
# it charged, COMPUTED is our arithmetic over token counts at prices
# from config that could be months stale. A row that does not say which
# one it is cannot be audited, and "our total looks wrong" becomes
# unanswerable.
VENDOR = "vendor"
COMPUTED = "computed"
# A third kind: a call on the Claude subscription (app/llm/claude_sub.py),
# which costs nothing per call. Its row is $0 and says why, so it reads
# as neither a vendor figure nor a stale-price estimate; the route's
# daily call cap counts these rows.
SUBSCRIPTION = "subscription"
COST_SOURCES = (VENDOR, COMPUTED, SUBSCRIPTION)


class Priced(NamedTuple):
    """A cost and where the number came from."""

    usd: decimal.Decimal
    source: str


def priced(usage: LLMUsage, settings: Settings, model: str | None = None) -> Priced:
    """usage.cost_usd (vendor-reported) when present, else the section 10 formula.

    `model` (2a) picks the price triple; it defaults to None, which
    means the main model, so every Phase 1 call site keeps its exact
    previous behaviour without being touched.

    VENDOR vs COMPUTED (H4) records which kind of number a row carries:
    when OpenRouter reports `usage.cost` we use it as-is and mark it
    VENDOR; otherwise we fall back to the section 10 token-price formula
    and mark it COMPUTED. That provenance is what makes "our total looks
    wrong" answerable -- a row states which arithmetic produced it.

    A per-request provider fee (the Exa web-search charge) used to be
    added to the COMPUTED branch here; it will return, priced the same
    way, when the Phase 4 research search path (app/research/) lands.

    A subscription call (`usage.billing == "subscription"`) is $0 and
    SUBSCRIPTION, whatever its tokens: checked first, so no price
    setting can turn it into an estimate.
    """
    if usage.billing == "subscription":
        return Priced(decimal.Decimal(0).quantize(_CENTS_EXPONENT), SUBSCRIPTION)
    if usage.cost_usd is not None:
        return Priced(
            usage.cost_usd.quantize(_CENTS_EXPONENT, rounding=decimal.ROUND_HALF_UP),
            VENDOR,
        )

    uncached = usage.input_tokens - usage.cached_tokens
    price_in, price_cached, price_out = price_triple_for(model, settings)
    million = decimal.Decimal(1_000_000)
    cost = (
        uncached * price_in + usage.cached_tokens * price_cached + usage.output_tokens * price_out
    ) / million
    return Priced(cost.quantize(_CENTS_EXPONENT, rounding=decimal.ROUND_HALF_UP), COMPUTED)


def compute_cost(
    usage: LLMUsage, settings: Settings, model: str | None = None
) -> decimal.Decimal:
    """The cost alone. `priced()` when the source matters too."""
    return priced(usage, settings, model).usd
