"""SQLAlchemy 2.0 declarative models.

3a adds `outbound` (phase-3 plan section 4), five `user_state`
counters, and `message.outbound_id`. `message.kind` gains 'outbound',
because plan section 7 puts proactive messages *in* the persona
transcript -- Anchor has to remember what it said unprompted, or it
will repeat itself.

1a defined only TelegramUpdate — the inbound queue and dedup table. 1b
adds the rest of the Phase 1 schema (plan section 5): message,
user_state, state_change, persona_version, spend_ledger.

2d adds `checkin` (phase-2 plan sections 4 and 9) and the last four
`user_state` columns.

2c adds `journal` and `proposal` (phase-2 plan sections 4 and 8), and
four `user_state` columns.

Those four -- focus_on/focus_since/due_action/due_set_at -- are listed
under milestone 2d in plan section 15, but section 8's proposal-accept
path writes them, and that path ships in 2c. They arrive here with only
the button as a writer; 2d adds the /due and /focus commands that also
write them, plus the streak/check-in columns 2c has no use for.

2b adds `memory` and `pending_memory` (phase-2 plan sections 4 and 11).

2a adds the phase-2 plan's generic `job` queue (section 3) and `scene`
(section 4), plus two columns on `message`: `scene_id` and `kind`. The
`kind` check constraint is not in the plan's SQL, which leaves it as a
comment -- it is added here because every other enum-shaped column in
that plan (memory.kind, checkin.due_result, proposal.field/status) does
carry one, and because a mistyped kind would silently defeat the
welfare/canned exclusion that scene summaries and the transcript rely
on. That exclusion is a privacy property, so it gets a constraint.

All "text" columns from the plan's SQL use SQLAlchemy's unlimited
String, matching TelegramUpdate.status/error above, rather than Text —
same Postgres column type, kept for style consistency.
"""

from __future__ import annotations

import datetime
import decimal
import uuid

import sqlalchemy as sa
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Float,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.vault.epoch import new_epoch


class Base(DeclarativeBase):
    pass


class TelegramUpdate(Base):
    """The inbound queue (plan section 2 / 6.3), plus the web-chat transport.

    Origin is derived from the *sign* of `update_id`, not a stored
    column: Telegram's own ids are always non-negative, and every
    web-origin row gets a negative id from `web_update_seq`
    (app/db/queue.py's `enqueue_web`), so `update_id < 0` is exactly
    "this came from the browser" with no column that could ever drift
    out of sync with it. This replaces an earlier design (web-chat plan
    track 1) that added `source`/`client_key` columns and two CHECK
    constraints directly on this table via an ALTER; that ALTER takes an
    ACCESS EXCLUSIVE lock and hung a Railway deploy exactly the way
    migration f7da7c8741fd did (see that migration's docstring and
    commits 2cd24c2/068e7e3), so the web-chat plan's own schema was
    reworked the same way: no ALTER on this hot table. The idempotency
    key for a web-origin row lives on `WebUpdate.client_key` instead, in
    a table this one has no foreign key into (an FK would itself take a
    SHARE ROW EXCLUSIVE lock here) -- see `app/db/queue.py`'s
    `enqueue_web` for how the two rows are written together.
    """

    __tablename__ = "telegram_update"

    # Telegram's own update_id, provided explicitly on insert — not a
    # generated identity column. Web rows get a negative id from
    # web_update_seq instead (app/db/queue.py's enqueue_web).
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    # 6e (migration f7da7c8741fd, already applied in production): the
    # column is nullable in the schema, but the retention sweep (app/core/
    # retention.py's forget_update_payloads) blanks old payloads to {}
    # rather than NULL, so nothing ever writes a NULL here.
    payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_telegram_update_status_update_id", "status", "update_id"),
    )


class WebUpdate(Base):
    """The web-chat transport's own idempotency marker (web-chat plan
    track 2, reworked to avoid an ALTER on `telegram_update` -- see that
    model's docstring for why).

    One row per web-origin update, `update_id`-keyed to the matching
    `telegram_update` row but with **no foreign key** to it: an FK
    constraint takes a SHARE ROW EXCLUSIVE lock on the referenced table
    at creation time, which is exactly the kind of lock this rework
    exists to avoid taking on `telegram_update`. The two rows are
    written together, in one transaction, by `app/db/queue.py`'s
    `enqueue_web` -- application code keeps them in sync since the
    database no longer does.

    `client_key` is POST /api/send's idempotency key, nullable because a
    retried request may not always carry one, with a partial unique
    index (see the migration) rather than a plain one, so NULL rows are
    never compared against each other for uniqueness. `enqueue_web`
    conflicts on this index (`ON CONFLICT (client_key) WHERE client_key
    IS NOT NULL DO NOTHING`), then re-selects on a conflict, so a
    retried POST with the same key returns the same `update_id`.

    Holds no conversation content -- see app/core/purge.py's
    PURGED_TABLES (it is purged like `web_session`) and
    tests/test_export.py's NOT_EXPORTED (it is not exported, for the
    same reason).
    """

    __tablename__ = "web_update"

    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    client_key: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index(
            "uq_web_update_client_key",
            "client_key",
            unique=True,
            postgresql_where=text("client_key IS NOT NULL"),
        ),
    )


class WebSession(Base):
    """A logged-in web-chat session (web-chat plan section 4, track 1).

    `token_hash` is the primary key rather than a surrogate id: the only
    read this table ever serves is "does this cookie's hashed token name
    a live session" (app/web/auth.py, track 2), so a surrogate id would
    be a second key nothing looks up by. Only sha256(token) is ever
    stored -- never the token itself -- the same shape as
    TELEGRAM_SECRET_TOKEN's hmac.compare_digest check in
    app/tg/webhook.py: a leaked row cannot be replayed as a cookie.

    `expires_at` is the absolute session ceiling (WEB_SESSION_MAX_DAYS);
    `last_seen_at` is the idle timeout's clock (WEB_SESSION_IDLE_HOURS),
    both enforced by track 2's session validation, not by a database
    constraint -- there is no CHECK here for the same reason
    `user_state.quiet_until` has none: "is this still valid" depends on
    the current time, which a CHECK constraint cannot read.
    """

    __tablename__ = "web_session"

    token_hash: Mapped[bytes] = mapped_column(sa.LargeBinary, primary_key=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # How it was signed in: `browser` (passphrase + code) or `miniapp`
    # (Telegram's initData, app/web/miniapp.py). Only a `miniapp`
    # session may call /api/miniapp/*.
    via: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="browser")

    __table_args__ = (
        sa.CheckConstraint("via IN ('browser', 'miniapp')", name="ck_web_session_via"),
    )


class Job(Base):
    """A unit of deferred background work (phase-2 plan section 3).

    Deliberately the same column vocabulary as TelegramUpdate above --
    status/attempts/locked_at/error -- so app/db/queue.py's generic
    mechanics drive both tables with one implementation.

    `dedup_key` is nullable and unique: an ON CONFLICT DO NOTHING insert
    keyed on it makes enqueueing idempotent (e.g. 'scene:<id>' can only
    ever queue one summary), while a NULL key means "no deduplication"
    and always inserts, since NULLs do not conflict in a unique index.

    `run_after` gates claiming; phase 3 will use it for scheduled kinds.
    """

    __tablename__ = "job"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)  # extract|summarize_scene
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    dedup_key: Mapped[str | None] = mapped_column(String, unique=True)
    run_after: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="pending", server_default=sa.text("'pending'")
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    locked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_job_status_run_after", "status", "run_after"),)


class Scene(Base):
    """One conversational session (phase-2 plan section 4).

    Closed by app/core/scene.py after SCENE_IDLE_HOURS of silence, at
    which point a `summarize_scene` job fills `summary`. A scene with
    fewer than 3 summarizable messages is never summarized and keeps
    summary=NULL, which is a valid terminal state, not a pending one.
    """

    __tablename__ = "scene"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    summary: Mapped[str | None] = mapped_column(String)
    message_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )


class Message(Base):
    """A stored chat message, user or assistant side (plan section 5).

    1b only ever wrote role="user" rows. 1c's idempotent turn
    (app/core/turn.py) writes both: the user row (moved there from
    router.py) and the assistant row (reply_to_update, sent_at, usage,
    cost).
    """

    __tablename__ = "message"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    role: Mapped[str] = mapped_column(String, nullable=False)
    content: Mapped[str] = mapped_column(String, nullable=False)
    ooc: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    update_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("telegram_update.update_id")
    )
    # Assistant rows' idempotency key (plan section 8 step 2) — unused
    # until 1c writes assistant rows.
    reply_to_update: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    sent_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    model: Mapped[str | None] = mapped_column(String)
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_cached: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    usd_cost: Mapped[decimal.Decimal | None] = mapped_column(Numeric(10, 6))
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # 2a (phase-2 plan section 4). scene_id is nullable because Phase 1
    # rows predate scenes; kind defaults to 'chat' for the same reason.
    scene_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("scene.id"))
    kind: Mapped[str] = mapped_column(
        String, nullable=False, default="chat", server_default=text("'chat'")
    )

    # 3a (phase-3 plan section 4). The idempotency key for a proactive
    # send, exactly as reply_to_update is for a reply: unique, so the
    # "did I already generate this?" check in plan section 7 step 2 is
    # a lookup the database enforces rather than a race the worker's
    # concurrency-of-1 happens to hide.
    outbound_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("outbound.id"), unique=True
    )

    __table_args__ = (
        CheckConstraint(
            "kind in ('chat', 'checkin', 'welfare', 'canned', 'system', 'outbound')",
            name="ck_message_kind",
        ),
    )


class UserState(Base):
    """The singleton row of live bot state (plan section 5).

    id is pinned to 1 by a default and a check constraint, so there is
    always exactly one row and it is never ambiguous which one to read.
    autoincrement=False mirrors TelegramUpdate.update_id: this id is a
    fixed sentinel, not a generated identity, so Alembic must not invent
    a sequence for it.
    """

    __tablename__ = "user_state"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, server_default=text("1")
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    persona_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    intensity: Mapped[int] = mapped_column(
        Integer, nullable=False, default=3, server_default=text("3")
    )
    timezone: Mapped[str] = mapped_column(
        String, nullable=False, default="Europe/Paris", server_default=text("'Europe/Paris'")
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    # 2c (phase-2 plan section 4). Written only by an accepted proposal
    # button today; 2d adds /due and /focus as the other writers. The
    # extractor can never reach them -- see app/core/extract.py.
    focus_on: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    focus_since: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    due_action: Mapped[str | None] = mapped_column(String)
    due_set_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    # 2d (phase-2 plan section 4). `awaiting` names a pending
    # conversational step -- 'checkin_note', 5c's 'so_counter', and the
    # menu's 'menu:<key>' prompts -- and `awaiting_ref` is the row it
    # refers to (a checkin.id, a standing_order.id, or the prompt's own
    # Telegram message id). Both are
    # cleared by a pause word or any slash command (plan section 9), so
    # they can never strand the plain-text path.
    streak: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_checkin_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    awaiting: Mapped[str | None] = mapped_column(String)
    awaiting_ref: Mapped[int | None] = mapped_column(BigInteger)
    # The menu redesign: when the pending step was opened. Only a /menu
    # text prompt (`awaiting = 'menu:<key>'`, app/core/menu_prompt.py)
    # reads it, to expire after MENU_PROMPT_TTL_MIN; the check-in note
    # step expires on the local-date boundary instead and ignores it.
    # Cleared together with the other two (app/core/checkin.py's
    # clear_awaiting).
    awaiting_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    # 3a (phase-3 plan section 4). The counters the outbound gate
    # reads. None of them are written by a model -- `quiet_until` by
    # /quiet, `welfare_at` by the welfare trigger, and the other three
    # by app/core/outbound.py's two counter functions.
    #
    # `last_user_msg_at` is *any* inbound update (text, command or
    # button press), not just a message that produced a turn: pressing
    # [Чек-ин] is the user being present, and a bot that nagged
    # someone mid-check-in would be obviously broken.
    #
    # `ignored_in_row` is the back-off. It counts sent-but-unanswered
    # outbound messages and resets to 0 on any inbound update, so the
    # bot notices it is being ignored and stops -- fixed intents
    # included (plan section 11).
    quiet_until: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    last_user_msg_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    last_outbound_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    ignored_in_row: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    welfare_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    # 5a (phase-5 plan sections 2 and 5). The one piece of nickname
    # state that survives between turns: which nickname app/core/
    # voice.py used last, so choose_nickname() never repeats it back to
    # back. Written only by voice.remember_nickname()'s targeted
    # UPDATE -- never through update_state(), so a nickname rotation
    # leaves no state_change row (it is not a decision worth auditing,
    # the same reasoning set_counters() already applies to the traffic
    # counters above).
    nickname_last: Mapped[str | None] = mapped_column(String)

    # 5e (phase-5 plan sections 2, 3 and 11a). The last scene that got a
    # callback ("## Можно вспомнить"), so app/core/callbacks.py can tell
    # "this scene already had its one callback" from "this is a new
    # scene, check again" without a second table. Written only by
    # app/core/callbacks.py's own targeted UPDATE (`mark_delivered`) --
    # never through update_state(), the same narrow-writer pattern
    # app/core/voice.py's `nickname_last` already established.
    #
    # **No foreign key**, deliberately, though the plan allows one: this
    # column lives on `user_state`, a KEPT table (app/core/purge.py),
    # while `scene` is PURGED. purge.py's own TRUNCATE is intentionally
    # CASCADE-free (see that module's docstring -- "if a future table
    # ever references a purged one and is not itself listed here, the
    # statement fails loudly"), and Postgres enforces that at the
    # statement level regardless of the FK's ON DELETE action: TRUNCATE
    # refuses outright when a table outside the statement references one
    # inside it. A bare bigint avoids reintroducing exactly the failure
    # mode that invariant exists to catch -- `reset_values` below already
    # nulls this column on every `/delete`, which is what an ON DELETE
    # SET NULL would have bought anyway.
    callback_scene: Mapped[int | None] = mapped_column(BigInteger)
    # Phase 5 (spec 2026-09-25): Anchor's own scarce attention, computed
    # in code by app/core/attention.py (the only writer, a targeted
    # UPDATE). 'short' adds a prompt flag and nothing else: an inbound
    # turn is always answered.
    attention: Mapped[str] = mapped_column(
        String, nullable=False, default="present", server_default=text("'present'")
    )
    attention_until: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    # 8a (phase-8 plan section 4). Six base32 characters that every
    # file Anchor creates in the vault carries; /delete replaces it, so
    # a file re-uploaded from before a delete is recognisably an orphan
    # (app/vault/epoch.py). A Python default rather than a server one:
    # Postgres cannot draw it from a CSPRNG without an extension, and
    # every insert of this row goes through SQLAlchemy.
    vault_epoch: Mapped[str] = mapped_column(String, nullable=False, default=new_epoch)
    # 8e (8e plan section 5): whether Anchor may index and retrieve the
    # user's classified vault notes at all. `/vault notes on|off` is its
    # only writer (app/vault/consent.py); off also deletes everything
    # derived from notes, and /delete resets it, so the next pass cannot
    # rebuild an index from the same notes without a fresh yes.
    notes_consent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Access windows (docs/decisions.md, "Access windows for notes and
    # the library"): when the consent above lapses, and the `until` a
    # "closes tomorrow" reminder was already sent for. Both null while
    # consent is off. Written only by app/vault/consent.py and
    # app/core/access_windows.py.
    notes_consent_until: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    notes_warned_until: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # R2, memory confirmation (anchor-recall-skills-plan.md section 4):
    # «Спрашивать перед записью». Off is the old behaviour (the extractor
    # writes); on, its facts wait in `memory_candidate` for a daily card,
    # and `memory_card_on` is the local date of the last card sent.
    memory_confirm: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    memory_card_on: Mapped[datetime.date | None] = mapped_column(Date)

    __table_args__ = (
        CheckConstraint("id = 1", name="ck_user_state_id_singleton"),
        CheckConstraint("attention in ('present', 'short')", name="ck_user_state_attention"),
        CheckConstraint("intensity between 1 and 5", name="ck_user_state_intensity_range"),
        CheckConstraint("ignored_in_row >= 0", name="ck_user_state_ignored_non_negative"),
        CheckConstraint("vault_epoch ~ '^[a-z2-7]{6}$'", name="ck_user_state_vault_epoch"),
    )


class StateChange(Base):
    """Audit log for every user_state field write (plan section 5)."""

    __tablename__ = "state_change"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    field: Mapped[str | None] = mapped_column(String)
    old_value: Mapped[str | None] = mapped_column(String)
    new_value: Mapped[str | None] = mapped_column(String)
    source: Mapped[str | None] = mapped_column(String)  # command|pause|system
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PersonaVersion(Base):
    """One row per distinct persona.md content, keyed by its sha256 (plan section 5)."""

    __tablename__ = "persona_version"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    sha256: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    body: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SpendLedger(Base):
    """Per-call spend rows (plan section 5); today_usd() sums these for /state.

    Written by app/core/turn.py alongside each assistant message row,
    in the same transaction. Cost calculation and cap enforcement both
    live in app/core/spend.py (compute_cost, check_cap).
    """

    __tablename__ = "spend_ledger"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    # chat|ooc (Phase 1) plus 2a's extractor|summary|welfare|checkin
    # (phase-2 plan section 2). Deliberately unconstrained, as in Phase 1:
    # the ledger is an append-only record of money already spent, and a
    # constraint that rejected an unrecognized category would lose the
    # row rather than the label.
    category: Mapped[str] = mapped_column(String, nullable=False)
    model: Mapped[str | None] = mapped_column(String)
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_cached: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    usd_cost: Mapped[decimal.Decimal] = mapped_column(Numeric(10, 6), nullable=False)
    # H4: 'vendor' when OpenRouter reported the cost itself, 'computed'
    # when usd_cost is our arithmetic over token counts at config prices.
    # They are not the same kind of number -- one is what was charged,
    # the other is an estimate that a stale price setting can silently
    # skew -- and a row that does not say which it is cannot be audited.
    #
    # Nullable, with no backfill: rows written before H4 genuinely do not
    # know, and inventing a value for them would be the one thing this
    # column exists to prevent.
    #
    # 'subscription': a call through the Claude subscription route
    # (app/llm/claude_sub.py). usd_cost is 0 because nothing is charged
    # per call; the row still counts the call and its tokens, and the
    # route's daily call cap counts these rows.
    cost_source: Mapped[str | None] = mapped_column(String)

    __table_args__ = (
        CheckConstraint(
            "cost_source is null or cost_source in ('vendor', 'computed', 'subscription')",
            name="ck_spend_ledger_cost_source",
        ),
        Index("ix_spend_ledger_local_date", "local_date"),
    )


class SafetyEvent(Base):
    """One row per safety-model call outcome (H2). Never any content.

    Separate from spend_ledger, not a column on it, for a reason the
    code makes concrete: app/core/turn.py's _ledger_only() returns early
    when the response is None, so a classifier that *timed out* writes no
    ledger row at all -- the table is structurally unable to record the
    outcome that matters most. The converse is just as bad: a timeout, an
    error and a fallback_hit cost nothing, so recording them as
    zero-cost ledger rows would pollute today_by_category() and the
    daily-cap query, and the cap is row 5 of the outbound gate -- noise
    there silences proactive messages.

    Constrained, unlike spend_ledger.category. That column is
    deliberately open because it records money already spent and a
    rejected row would lose the record. Here both vocabularies are
    closed sets of module constants (app/core/welfare.py), an
    unrecognized value is a bug rather than a new label, and
    tests/test_safety_event.py pins the constants against these
    constraints. The write itself is best-effort at the call site:
    observability must never be able to fail the turn it observes.
    """

    __tablename__ = "safety_event"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    # `kind`, not `check`: `check` is a reserved word in Postgres, and
    # the name would need quoting in every raw constraint expression.
    # `kind` also matches job.kind / message.kind / outbound.kind.
    kind: Mapped[str] = mapped_column(String, nullable=False)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    model: Mapped[str | None] = mapped_column(String)

    __table_args__ = (
        CheckConstraint(
            "kind in ('welfare', 'extractor', 'tick', 'distill', 'search', 'notebook', 'review')",
            name="ck_safety_event_kind",
        ),
        CheckConstraint(
            "outcome in ('ok', 'parse_fail', 'timeout', 'error', 'fallback_hit')",
            name="ck_safety_event_outcome",
        ),
        # The only query is /state's "last 7 local days, grouped by
        # outcome", the same shape as the ledger's daily sum.
        Index("ix_safety_event_local_date", "local_date"),
    )


class WelfareShadow(Base):
    """One row per turn the welfare shadow ran on: what the classifier
    concluded beside what the decision model would have (app/core/
    welfare_shadow.py). Never any content -- levels, numbers, timings.

    Nothing reads it back. It exists to be compared in SQL, through
    `debug.welfare_shadow`, before anyone decides whether the decision
    model should ever be trusted with the verdict.

    `primary_*` is the classifier: its level and confidence only when it
    answered (`primary_outcome` 'ok'), its time always. `shadow_*` is the
    decision model: its pick, that pick's confidence and the probability
    it put on `real` -- the number a threshold would be set on, which is
    why it is kept whatever was picked.
    """

    __tablename__ = "welfare_shadow"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    primary_outcome: Mapped[str] = mapped_column(String, nullable=False)
    primary_level: Mapped[str | None] = mapped_column(String)
    primary_confidence: Mapped[float | None] = mapped_column(Float)
    primary_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    shadow_model: Mapped[str] = mapped_column(String, nullable=False)
    shadow_outcome: Mapped[str] = mapped_column(String, nullable=False)
    shadow_level: Mapped[str | None] = mapped_column(String)
    shadow_confidence: Mapped[float | None] = mapped_column(Float)
    shadow_p_real: Mapped[float | None] = mapped_column(Float)
    shadow_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "primary_outcome in ('ok', 'parse_fail', 'timeout', 'error')",
            name="ck_welfare_shadow_primary_outcome",
        ),
        CheckConstraint(
            "shadow_outcome in ('ok', 'timeout', 'error')",
            name="ck_welfare_shadow_shadow_outcome",
        ),
        CheckConstraint(
            "primary_level in ('none', 'scene', 'real')",
            name="ck_welfare_shadow_primary_level",
        ),
        CheckConstraint(
            "shadow_level in ('none', 'scene', 'real')",
            name="ck_welfare_shadow_shadow_level",
        ),
        # A level exactly when that side answered.
        CheckConstraint(
            "(primary_outcome = 'ok') = (primary_level is not null)",
            name="ck_welfare_shadow_primary_answered",
        ),
        CheckConstraint(
            "(shadow_outcome = 'ok') = (shadow_level is not null)",
            name="ck_welfare_shadow_shadow_answered",
        ),
        Index("ix_welfare_shadow_local_date", "local_date"),
    )


class Memory(Base):
    """A durable fact about the user (phase-2 plan section 4).

    Active means `superseded_by IS NULL`. A fact is never edited in
    place: a correction is a new row whose predecessor is pointed at it,
    so the history of what the bot believed stays readable.

    **The `text` column shadows sqlalchemy's `text()`** for the rest of
    this class body, which is why `sa.text(...)` is used for the
    server_defaults below rather than the bare `text(...)` every other
    model in this file uses. Declaring the column last would also work,
    but would leave a trap for whoever adds the next column.

    Two constraints beyond the plan's SQL. `ck_memory_no_self_supersede`
    stops a row from retiring itself, which would make it permanently
    invisible with no way to find it. Chains are kept linear by
    app/core/memory.py, which only ever supersedes an active row -- that
    is what makes /forget's relink (see hard_delete) unambiguous.
    """

    __tablename__ = "memory"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    pinned: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    source: Mapped[str] = mapped_column(String, nullable=False)  # user|extractor|adopt|consolidate
    confidence: Mapped[float | None] = mapped_column(Float)
    superseded_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("memory.id"))
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    use_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "kind in ('identity', 'preference', 'event', 'rule', 'technique')",
            name="ck_memory_kind",
        ),
        # char_length, not octet_length: 300 characters, which for
        # Cyrillic is not 300 bytes.
        CheckConstraint('char_length("text") <= 300', name="ck_memory_text_length"),
        CheckConstraint("superseded_by <> id", name="ck_memory_no_self_supersede"),
        Index("memory_trgm", "text", postgresql_using="gin", postgresql_ops={"text": "gin_trgm_ops"}),
    )


class PendingMemory(Base):
    """Text from /remember, parked until the user picks a kind (plan section 11).

    Section 11 offers `user_state.awaiting_ref` or "a small
    pending_memory row if simpler". This is the simpler one twice over:
    `awaiting`/`awaiting_ref` are milestone 2d columns and would be dead
    state here, and a single scalar would clobber the first text if the
    user sent `/remember A` and `/remember B` before pressing either
    keyboard. A table keeps both, and each keyboard's callback carries
    its own row id.

    The row is deleted when its kind button is pressed, which is what
    makes a replayed callback idempotent: the second press finds nothing
    and is answered "Устарело".
    """

    __tablename__ = "pending_memory"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint('char_length("text") <= 300', name="ck_pending_memory_text_length"),
    )


class MemoryCandidate(Base):
    """A fact the extractor would have written, held for the user (R2).

    anchor-recall-skills-plan.md section 4, app/core/memory_confirm.py.
    Only while «Спрашивать перед записью» is on: identity, preference and
    event facts at or above MEMORY_AUTOWRITE_MIN_CONF, past the secret
    check, wait here instead of in `memory`. A daily card lists the
    pending ones; ✓ writes through app/core/memory.write_memory (dedupe,
    supersede) and records the row it wrote in `memory_id`, ✖ rejects.
    Pending ones expire after MEMORY_CANDIDATE_TTL_DAYS; decided ones
    are deleted 30 days after their decision. Rules never come here:
    they stay proposals, as before.
    """

    __tablename__ = "memory_candidate"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    supersedes_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("memory.id", ondelete="SET NULL")
    )
    state: Mapped[str] = mapped_column(
        String, nullable=False, default="pending", server_default=sa.text("'pending'")
    )
    # The Telegram message of the card it is listed on; a tap from any
    # other message is stale.
    card_message_id: Mapped[int | None] = mapped_column(BigInteger)
    memory_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("memory.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "kind in ('identity', 'preference', 'event')", name="ck_memory_candidate_kind"
        ),
        CheckConstraint(
            "state in ('pending', 'accepted', 'rejected', 'expired')",
            name="ck_memory_candidate_state",
        ),
        CheckConstraint("char_length(text) <= 300", name="ck_memory_candidate_text"),
        CheckConstraint(
            "(state = 'pending') = (decided_at IS NULL)", name="ck_memory_candidate_decided"
        ),
        Index("ix_memory_candidate_state_created", "state", "created_at"),
    )


class SkillDraft(Base):
    """A method Echo drafted from the week, waiting for the user (R3).

    anchor-recall-skills-plan.md section 5; app/core/skills.py,
    app/core/idle/skill_draft.py. One line, «Когда …: … — …», with the
    scenes it rests on. Its card asks [Запомнить] [✏️ Править] [Нет];
    adopting writes a `technique` memory with source 'skill' (`memory_id`)
    and, for a refinement, supersedes `supersedes_memory_id`. A declined
    text is never drafted again (90 days). `retired`: a skill the cap
    moved aside, kept here so /skills can bring it back. Nothing here
    reaches a prompt.
    """

    __tablename__ = "skill_draft"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(String, nullable=False)
    evidence_scene_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), nullable=False, default=list, server_default=sa.text("'{}'")
    )
    supersedes_memory_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("memory.id", ondelete="SET NULL")
    )
    state: Mapped[str] = mapped_column(
        String, nullable=False, default="proposed", server_default=sa.text("'proposed'")
    )
    card_message_id: Mapped[int | None] = mapped_column(BigInteger)
    memory_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("memory.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "state in ('proposed', 'adopted', 'declined', 'expired', 'retired')",
            name="ck_skill_draft_state",
        ),
        CheckConstraint("char_length(text) <= 300", name="ck_skill_draft_text"),
        CheckConstraint(
            "(state = 'proposed') = (decided_at IS NULL)", name="ck_skill_draft_decided"
        ),
        Index("ix_skill_draft_state_created", "state", "created_at"),
    )


class Journal(Base):
    """One neutral sentence per notable exchange (phase-2 plan section 8).

    Written by the extractor and nothing else.

    **Amended in 3d.** This docstring used to say the journal is "never
    retrieved into a prompt". That is no longer true: phase-3 plan
    section 8 puts the last three lines into the tick decision's input,
    because "what has actually been happening" is most of what makes a
    reason to write first natural rather than invented. It is still
    never retrieved into the *persona* prompt -- only into the cheap
    model's decision, which produces a boolean and a note, never a
    reply. Unlike `memory` it is not ranked or retrieved by similarity;
    the tick takes the most recent three, full stop.

    240 characters because section 8's schema says so.
    """

    __tablename__ = "journal"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint('char_length("text") <= 240', name="ck_journal_text_length"),
        Index("ix_journal_local_date", "local_date"),
    )


class Proposal(Base):
    """A change the extractor suggested and the user has not agreed to yet.

    This table is the whole reason the extractor is safe (plan sections
    8 and 13). Model output never reaches `user_state` or a rule memory
    directly; it lands here as `pending` and only a button press applies
    it. `tg_message_id` is kept so an expired proposal's buttons can be
    edited away rather than left live on a decision that no longer
    stands.

    Exactly one proposal is pending at a time -- see
    app/core/proposal.py.
    """

    __tablename__ = "proposal"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    field: Mapped[str] = mapped_column(String, nullable=False)  # due_action|focus_on|rule
    value: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="pending", server_default=sa.text("'pending'")
    )
    tg_message_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # 5c widens this with 'standing_order' -- the extractor's own
        # proposal item (app/core/extract.py) can carry that field, even
        # though a proposal row with it is never actually inserted:
        # _apply() routes a standing_order proposal to app/core/
        # orders.propose() instead, which writes its own `standing_order`
        # row with the negotiation statuses that field needs (§"Where
        # proposals live"). The widening keeps proposal.FIELDS -- the
        # enum this constraint mirrors -- and the schema in step, so a
        # future caller cannot construct a Proposal this constraint
        # would then reject for a reason unrelated to the one enforced
        # in code.
        CheckConstraint(
            "field in ('due_action', 'focus_on', 'rule', 'standing_order', 'obligation')",
            name="ck_proposal_field",
        ),
        CheckConstraint(
            "status in ('pending', 'accepted', 'rejected', 'expired')",
            name="ck_proposal_status",
        ),
        Index("ix_proposal_status", "status"),
    )


class Checkin(Base):
    """One day's structured check-in (phase-2 plan sections 4 and 9).

    The row **is** the state machine for the flow: /checkin upserts
    today's row with the answer fields nulled, and each button fills one
    of them. That is also why section 9's "a second check-in the same day
    overwrites the first" needs no special handling -- `local_date` is
    unique, so starting again simply resets the day's row.

    `tg_message_id` is not in the plan's SQL, but section 9's stale-button
    rule cannot be implemented without it: the callback data it specifies
    (`c:r:<n>`) carries no check-in id, so "is this button from the
    current check-in?" can only be answered by comparing message ids.
    `proposal` carries the same column for the same reason.
    """

    __tablename__ = "checkin"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False, unique=True)
    day_rating: Mapped[int | None] = mapped_column(Integer)
    due_result: Mapped[str | None] = mapped_column(String)  # done|partial|no|none
    note: Mapped[str | None] = mapped_column(String)
    tg_message_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("day_rating between 1 and 5", name="ck_checkin_day_rating"),
        CheckConstraint(
            "due_result in ('done', 'partial', 'no', 'none')", name="ck_checkin_due_result"
        ),
        CheckConstraint('char_length("note") <= 500', name="ck_checkin_note_length"),
    )


class Outbound(Base):
    """One planned, sent, skipped or cancelled proactive message (phase-3 plan section 4).

    The row is the unit of exactly-once delivery. `unique (kind,
    local_date, bucket)` is what makes a duplicate heartbeat, a
    redeploy mid-morning, or two processes overlapping during a Railway
    rollout all collapse into one message: the second insert conflicts
    and does nothing. Nothing in the send path depends on the worker
    being single-threaded.

    `bucket` disambiguates several rows of the same kind on the same
    day. For a tick it is the local hour it was decided in; for the
    fixed intents and the silence nudge it is 0, because there is at
    most one of each per local date by definition. The 48-hour rule in
    plan section 5 is what keeps silence nudges apart -- local_date
    alone would permit one every midnight.

    **`status` is the whole lifecycle**, and only `planned` is live:

    - `planned`  -- a row exists and a send_outbound job is queued.
    - `sent`     -- delivered; `message_id`, `sent_at` are set.
    - `skipped`  -- the send-time gate refused it; `skip_reason` says
                    which check, and /state shows it.
    - `cancelled`-- a pause, welfare trigger, /quiet or /delete revoked
                    it before it went out (plan section 6).
    - `failed`   -- generation failed after retries. Nothing is sent.
                    There is deliberately no canned fallback: a
                    proactive message the user did not ask for has to
                    earn its place, and boilerplate does not.

    `message_id` points at the delivered message; `message.outbound_id`
    points back. Both directions are in the plan's SQL, and the
    message-side one is the idempotency key the send job actually
    reads. The FK here is `use_alter` because the two tables reference
    each other -- without it, metadata sorting cannot order the CREATEs.
    """

    __tablename__ = "outbound"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    bucket: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    planned_for: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="planned", server_default=text("'planned'")
    )
    skip_reason: Mapped[str | None] = mapped_column(String)
    tick_note: Mapped[str | None] = mapped_column(String)
    message_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("message.id", use_alter=True, name="fk_outbound_message_id")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    sent_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("kind", "local_date", "bucket", name="uq_outbound_kind_date_bucket"),
        CheckConstraint(
            "kind in ('morning', 'evening_nag', 'silence', 'tick', 'weekly_review')",
            name="ck_outbound_kind",
        ),
        CheckConstraint(
            "status in ('planned', 'sent', 'skipped', 'cancelled', 'failed')",
            name="ck_outbound_status",
        ),
        CheckConstraint('char_length("tick_note") <= 120', name="ck_outbound_tick_note_length"),
        # Both live queries are "planned rows, by when they are due":
        # cancel_outbound sweeps them, /state shows the next one.
        Index("ix_outbound_status_planned_for", "status", "planned_for"),
        Index("ix_outbound_local_date", "local_date"),
    )


class PlannerCredential(Base):
    """Anchor's OAuth grant on the planner -- one singleton row (P2).

    `id` is pinned to 1 exactly like `UserState`: there is one planner
    account linked, ever, so there is never an ambiguous row to update.
    The refresh token rotates on every use (app/planner/auth.py), so an
    env var can only ever seed it once -- this row is the durable copy.

    `notified` is the once-only gate for the "reconnect the planner"
    message: flips True the first time a revoked credential is noticed,
    so a retried PLANNER_SYNC job against a still-revoked grant does not
    resend it. See app/planner/auth.py's mark_notice_sent().
    """

    __tablename__ = "planner_credential"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, server_default=text("1")
    )
    access_token: Mapped[str] = mapped_column(String, nullable=False)
    refresh_token: Mapped[str] = mapped_column(String, nullable=False)
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    client_id: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="active", server_default=text("'active'")
    )
    # /planner on|off (app/tg/planner.py) -- a user-facing pause distinct
    # from `status`, which is the OAuth grant's own health. Turning this
    # off stops app/core/scheduler.py's maybe_enqueue_planner_sync from
    # queueing further syncs; PLANNER_ENABLED (the deploy-level switch in
    # Settings) still gates everything above that.
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    notified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("id = 1", name="ck_planner_credential_id_singleton"),
        CheckConstraint("status in ('active', 'revoked')", name="ck_planner_credential_status"),
    )


class PlannerSnapshot(Base):
    """The local cache of `get_agenda`'s output -- one singleton row (P2).

    Written only by app/planner/jobs.py's PLANNER_SYNC job. Read by the
    chat-turn path (app/core/turn.py) and never fetched from there live,
    which is what keeps a slow or unreachable planner from adding
    latency to a reply -- see app/planner/snapshot.py's module docstring.
    """

    __tablename__ = "planner_snapshot"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, server_default=text("1")
    )
    fetched_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)

    __table_args__ = (CheckConstraint("id = 1", name="ck_planner_snapshot_id_singleton"),)


class PlannerAction(Base):
    """A planner write awaiting the user's confirmation (schema for P3).

    Created now, alongside planner_credential/planner_snapshot, because
    all three ship in one migration -- P2 itself never writes a row
    here. Deliberately its own table rather than a reuse of `proposal`:
    `proposal.create()` expires any other outstanding proposal, and a
    planner action must not silently expire (or be expired by) an
    unrelated extractor proposal (design review, table 1, "reusing
    proposal for planner writes is harmless" -- it is not).
    """

    __tablename__ = "planner_action"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="pending", server_default=sa.text("'pending'")
    )
    tg_message_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    # Independent of `id`, which a /delete purge can reuse (purge.py
    # TRUNCATEs with RESTART IDENTITY) -- app/planner/jobs.py derives
    # the MCP clientRequestId from this instead, so a write made after a
    # purge never collides with the planner's own idempotency index on
    # a pre-purge row's id.
    request_key: Mapped[str] = mapped_column(
        String, nullable=False, default=lambda: uuid.uuid4().hex
    )

    __table_args__ = (
        CheckConstraint(
            "kind in ('create_task', 'create_event', 'complete_task')",
            name="ck_planner_action_kind",
        ),
        CheckConstraint(
            "status in ('pending', 'accepted', 'rejected', 'expired', 'written', 'failed')",
            name="ck_planner_action_status",
        ),
        Index("ix_planner_action_status", "status"),
        Index("ix_planner_action_request_key", "request_key", unique=True),
    )


class StudyJob(Base):
    """One research request: a /study topic or a /read URL (phase-4 plan section 4).

    `error_code` is a code from app/research/errors.py, never a message
    from a stranger's web server -- plan section 12 keeps free text from
    the web out of the database as firmly as it keeps it out of the logs.

    `local_date` is the day the quota counts against, stamped from the
    user's timezone by the caller rather than derived here, because
    "today" is a clock question and app/core/clock.py owns those.

    **Lens L4** (anchor-lens-plan.md section 9; the L4 spec sections 1
    and 6): a tap on «исследовать» under a lens garden gap makes a
    `kind='study'` job with `packet='lens'` and `lens_gap_id` set, and
    no queue row -- the idle kind `lens_research` runs it, builds its
    query (`query` stays NULL until then) and searches `PACKET_LENS`
    only. It spends the same daily /study quota. `lens_gap_id` is SET
    NULL when the garden goes (the job keeps `packet='lens'`, which is
    what the pipeline keys on), and unique while set: one research per
    gap. `offered_at` is when its result message went to Telegram --
    the cards' expiry counts from it.

    **`/interests run`**: `manual` marks a `kind='study'` job a manual
    run of one saved interest topic made (the topic's text is the
    `query`, its packet the `packet`). It rides the /study queue path
    but counts against its own daily quota, `RESEARCH_MANUAL_PER_DAY`,
    so the shared /study slot (`RESEARCH_JOBS_PER_DAY`: /study, idle
    research, lens taps) stays untouched; the quota helpers in
    app/research/jobs.py filter on this flag both ways. Only a study job
    can be manual (`ck_study_job_manual`), never a /read.

    **`/web`**: `kind='web'` is a question answered from the open web
    (app/research/jobs.py's `enqueue_web`). The question is the `query`;
    there is no packet, since any public site may be read, as for
    /read. Its own daily quota, `WEB_SEARCH_PER_DAY`. `offered_at` is
    when its answer (or the line saying why there is none) went out.
    `auto` marks a web job chat started on its own (app/core/web_auto.py,
    behind WEB_AUTO_ENABLED): the same job, counted against its own
    quota, `WEB_AUTO_PER_DAY`, and never against /web's; the quota
    helpers filter on it both ways, as on `manual`. Only a web job can
    be auto (`ck_study_job_auto`).
    """

    __tablename__ = "study_job"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    packet: Mapped[str | None] = mapped_column(String)
    query: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="queued", server_default=text("'queued'")
    )
    searches_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    pins_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    usd_cost: Mapped[decimal.Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=decimal.Decimal("0"), server_default=text("0")
    )
    error_code: Mapped[str | None] = mapped_column(String)
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    lens_gap_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("lens_gap.id", ondelete="SET NULL")
    )
    offered_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    manual: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    auto: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    __table_args__ = (
        CheckConstraint("kind in ('study', 'read', 'web')", name="ck_study_job_kind"),
        CheckConstraint("not manual or kind = 'study'", name="ck_study_job_manual"),
        CheckConstraint("not auto or kind = 'web'", name="ck_study_job_auto"),
        CheckConstraint(
            "lens_gap_id is null or (kind = 'study' and packet = 'lens')",
            name="ck_study_job_lens",
        ),
        Index(
            "ux_study_job_lens_gap_id",
            "lens_gap_id",
            unique=True,
            postgresql_where=text("lens_gap_id is not null"),
        ),
        CheckConstraint(
            "status in ('queued', 'searching', 'fetching', 'distilling', "
            "'done', 'failed', 'cancelled')",
            name="ck_study_job_status",
        ),
        CheckConstraint("char_length(query) <= 200", name="ck_study_job_query_length"),
        # /study's daily quota counts rows for one local date; /notes and
        # the completion message look up a job by id. Nothing else reads
        # this table, so one index is one more than none and enough.
        Index("ix_study_job_local_date", "local_date"),
    )


class StudyClip(Base):
    """One page we fetched, with its extracted main text (plan section 4).

    `url` is the URL *after* redirects -- the page we actually read, not
    the one we were pointed at -- because that is what a card's
    `source_url` has to mean and what the packet allowlist was checked
    against on the final hop.

    `text` is nulled 30 days after `fetched_at` by the retention sweep
    (plan section 4). The metadata stays: a clip's domain and status are
    how a later job knows not to re-read the same page, and they carry
    nothing from the page itself. An adopted card keeps its own copy of
    the sentence it needed.

    `fetch_error` and `text` are mutually exclusive in practice but not
    by constraint: a fetch that failed after reading a partial body is
    still a fetch we want a record of.
    """

    __tablename__ = "study_clip"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("study_job.id", ondelete="CASCADE"), nullable=False
    )
    url: Mapped[str] = mapped_column(String, nullable=False)
    domain: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str | None] = mapped_column(String)
    text: Mapped[str | None] = mapped_column(String)
    text_sha256: Mapped[str | None] = mapped_column(String)
    http_status: Mapped[int | None] = mapped_column(Integer)
    fetch_error: Mapped[str | None] = mapped_column(String)
    fetched_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("char_length(title) <= 300", name="ck_study_clip_title_length"),
        # The dedupe query in plan section 6 is "have we clipped this URL
        # in the last 30 days"; the retention sweep is "clips older than
        # 30 days that still have text". Both are (url|fetched_at)-shaped.
        Index("ix_study_clip_url_fetched_at", "url", "fetched_at"),
        Index("ix_study_clip_job_id", "job_id"),
    )


class StudyCard(Base):
    """A candidate technique, pending the user's decision (plan section 4).

    Three risk columns, not one, because they answer different questions
    and the difference is the audit trail. `risk_model` is what the
    distill model claimed; `risk_rules` is what app/research/risk.py
    found; `risk_final` is the max of the two. Keeping the model's claim
    means a later look can tell "the rules caught something the model
    missed" from "both agreed", which is the only way to know whether
    the rule list is earning its keep.

    `source_url` is copied from the clip by code and is never taken from
    model output (plan section 12). `rule_hits` holds rule ids only --
    never the matched text, which would put page content in a column
    that /export dumps.

    As in `Memory` above, the `text` column shadows sqlalchemy's
    `text()` for the rest of this class body, so the server_defaults use
    `sa.text(...)`.

    A `risk_final='high'` card is stored with `status='hidden'`: never
    listed, never adoptable. Stored rather than dropped so that "the
    filter is working" is observable in /export rather than inferred
    from an absence.

    **Lens L4** (the L4 spec sections 4-6): a lens research's cards are
    `kind='lens'`, set by code, never by the model. They never become a
    memory: adopting them writes one knowledge note into the vault's
    inbox, and each adopted card points at that write's
    `echo_changeset` instead. /notes never lists them.

    **`/web`**: the sentences of a web answer are `kind='web'` cards,
    set by code, each quoting the page it came from. They are shown in
    the answer message, not in /notes, and «Сохранить карточкой» adopts
    them like any other card.
    """

    __tablename__ = "study_card"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("study_job.id", ondelete="CASCADE"), nullable=False
    )
    clip_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("study_clip.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    quote: Mapped[str] = mapped_column(String, nullable=False)
    source_url: Mapped[str] = mapped_column(String, nullable=False)
    risk_model: Mapped[str] = mapped_column(String, nullable=False)
    risk_rules: Mapped[str] = mapped_column(String, nullable=False)
    risk_final: Mapped[str] = mapped_column(String, nullable=False)
    rule_hits: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, default=list, server_default=sa.text("'{}'")
    )
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="pending", server_default=sa.text("'pending'")
    )
    memory_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("memory.id"))
    echo_changeset_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("echo_changeset.id")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    # Cross-checking (app/research/crosscheck.py): the verdict of the
    # research's other pages on this card, NULL when never checked; the
    # page that settled it, and that page's verbatim quote (set only for
    # `supported` or `contradicted`, and, like `quote`, web text).
    corroboration: Mapped[str | None] = mapped_column(String)
    corroboration_clip_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "study_clip.id", ondelete="SET NULL", name="fk_study_card_corroboration_clip_id"
        ),
    )
    corroboration_quote: Mapped[str | None] = mapped_column(String)

    __table_args__ = (
        CheckConstraint(
            "kind in ('technique', 'routine', 'checkin_format', 'definition', 'lens', 'web')",
            name="ck_study_card_kind",
        ),
        CheckConstraint(
            "corroboration is null "
            "or corroboration in ('supported', 'contradicted', 'unverified')",
            name="ck_study_card_corroboration",
        ),
        CheckConstraint(
            "char_length(corroboration_quote) <= 240", name="ck_study_card_corroboration_quote_length"
        ),
        # A quote and a source stand only behind a verdict that needs them.
        CheckConstraint(
            "(corroboration_quote is null) "
            "= (corroboration is null or corroboration = 'unverified')",
            name="ck_study_card_corroboration_quote",
        ),
        CheckConstraint('char_length("text") <= 300', name="ck_study_card_text_length"),
        CheckConstraint("char_length(quote) <= 240", name="ck_study_card_quote_length"),
        CheckConstraint(
            "risk_model in ('low', 'medium', 'high')", name="ck_study_card_risk_model"
        ),
        CheckConstraint(
            "risk_rules in ('low', 'medium', 'high')", name="ck_study_card_risk_rules"
        ),
        CheckConstraint(
            "risk_final in ('low', 'medium', 'high')", name="ck_study_card_risk_final"
        ),
        CheckConstraint(
            "status in ('pending', 'adopted', 'rejected', 'hidden', 'expired')",
            name="ck_study_card_status",
        ),
        # Both invariants the schema can state: a high card is hidden,
        # and an adopted card has the memory it wrote. Stating them here
        # means a bug in app/research/ cannot leave an adoptable card
        # that section 12 says must never exist.
        CheckConstraint(
            "risk_final <> 'high' or status = 'hidden'", name="ck_study_card_high_is_hidden"
        ),
        # L4: an adopted lens card has the inbox write instead.
        CheckConstraint(
            "status <> 'adopted' or memory_id is not null "
            "or (kind = 'lens' and echo_changeset_id is not null)",
            name="ck_study_card_adopted_has_memory",
        ),
        # L4: a lens card never has a memory, and only a lens card has
        # an inbox write.
        CheckConstraint(
            "(kind = 'lens' and memory_id is null) "
            "or (kind <> 'lens' and echo_changeset_id is null)",
            name="ck_study_card_lens_target",
        ),
        # /notes pages pending cards newest first; the expiry sweep reads
        # the same two columns.
        Index("ix_study_card_status_created_at", "status", "created_at"),
        Index("ix_study_card_job_id", "job_id"),
    )


class AccessGrant(Base):
    """An opt-in, time-limited read grant for an outside assistant.

    Created only by the user pressing [Разрешить] on /grok
    (app/tg/grok.py); read by the MCP endpoint (app/web/mcp.py, then
    app/web/mcp_core.py). The capability token itself is shown to the
    user once and never stored -- only its sha256, so a leaked database
    cannot be replayed against the endpoint.

    `scopes` is what the grant may read; `dialog_days` bounds how far
    back the `dialogs` scope reaches. /revoke sets `revoked_at`, /delete
    truncates the table.

    `client` names the assistant (connector plan section 7). A `grok`
    grant has a token hash and no connection; a `claude` grant is a
    *window* on an OAuth connection (app/tg/claude.py) and has no token
    of its own. The two pairing checks keep each shape exclusive.

    `scopes` also allows `notes_knowledge` (C3), reserved for a future
    window-scoped shape of the library. No writer here ever sets it
    today: `search_library` is a standing switch on the connection
    (`OauthConnection.library_read`), never a scope in a window's
    `scopes` array (connector plan section 9's "C3 -- search_library
    without the failed threshold"; docs/decisions.md, "Index knowledge
    notes only"). `notes_personal` is refused by the same CHECK: a
    personal note must never become reachable through a grant, window
    or scope of any kind.
    """

    __tablename__ = "access_grant"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    client: Mapped[str] = mapped_column(
        String, nullable=False, default="grok", server_default=text("'grok'")
    )
    token_sha256: Mapped[str | None] = mapped_column(String, unique=True)
    connection_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("oauth_connection.id", ondelete="CASCADE")
    )
    scopes: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False)
    dialog_days: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    use_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_notified_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "scopes <@ array['memory', 'journal', 'dialogs', 'state', 'notes_knowledge']"
            "::varchar[] and cardinality(scopes) > 0",
            name="ck_access_grant_scopes",
        ),
        CheckConstraint("expires_at > created_at", name="ck_access_grant_expiry"),
        CheckConstraint(
            "dialog_days is null or dialog_days between 1 and 365",
            name="ck_access_grant_dialog_days",
        ),
        CheckConstraint("client in ('grok', 'claude')", name="ck_access_grant_client"),
        CheckConstraint(
            "(client = 'grok') = (token_sha256 is not null)",
            name="ck_access_grant_client_token",
        ),
        CheckConstraint(
            "(client = 'claude') = (connection_id is not null)",
            name="ck_access_grant_client_connection",
        ),
    )


class OauthConnection(Base):
    """claude.ai's one OAuth connection (connector plan sections 5 and 7).

    Created when claude.ai redeems an authorization code that the user
    approved by typing it into Telegram. At most one is active: the
    partial unique index makes a second unrevoked row impossible, and
    app/web/oauth_store.py revokes the old one in the same transaction
    that inserts the new. `expires_at` is absolute (30 days); refreshing
    never moves it. Only app/web/oauth_store.py writes this table.

    `library_read` (C3, connector plan sections 6 and 9) is a standing
    switch, not a `/claude` window: while true, the connection is alive
    and `library_until` has not passed, `search_library` works with no
    `/claude` window open at all. Since the access windows, `/claude
    library on` opens it for CLAUDE_LIBRARY_WINDOW_DAYS (14). A new
    connection starts with it off; app/tg/claude.py's `/claude library
    on|off` is the only writer besides the disconnect/revoke paths that
    zero every column here.

    `library_write` (W2b, anchor-claude-write-plan.md section 5) is a
    second standing switch, off by default, that needs `library_read`
    on to be turned on -- turning `library_read` off also turns this
    off (app/web/oauth_store.py's `set_library`). Gates the six write
    tools (app/web/claude_write.py); never a grant/window scope.
    """

    __tablename__ = "oauth_connection"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    library_read: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    library_write: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Access windows: when `library_read` (and with it `library_write`)
    # lapses, and the `until` a reminder was already sent for. Null
    # while the library is off.
    library_until: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    library_warned_until: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    __table_args__ = (
        CheckConstraint("expires_at > created_at", name="ck_oauth_connection_expiry"),
        Index(
            "uq_oauth_connection_active",
            text("(true)"),
            unique=True,
            postgresql_where=text("revoked_at is null"),
        ),
    )


class ClaudeLibraryRead(Base):
    """One row per local date `search_library` was actually read (C3).

    Content-free by construction: a date and a count, never the query,
    a heading or a chunk. Written only by app/core/grants.py's
    `record_library_read`, on every call that reaches the notes engine
    (not on a refusal). Read only by app/tg/claude.py's once-a-day
    digest job, which reports the count and never the rows behind it.
    /delete truncates the table like every other Claude table.
    """

    __tablename__ = "claude_library_read"

    local_date: Mapped[datetime.date] = mapped_column(Date, primary_key=True)
    count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    __table_args__ = (CheckConstraint("count >= 0", name="ck_claude_library_read_count"),)


class ClaudeWriteLimit(Base):
    """A user-set override of one of Claude's write caps
    (app/core/claude_write_limits.py's `SPECS`), set from `/claude
    limits` or the web app's state screen. One row per overridden cap;
    no row means the default. Only a cap name and a number -- no
    content. `/delete` truncates it."""

    __tablename__ = "claude_write_limit"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (CheckConstraint("value >= 0", name="ck_claude_write_limit_value"),)


class LlmModelOverride(Base):
    """The model the user chose for one LLM role from ⚙️ Настройки ›
    🧠 Модели (docs/decisions.md, "Runtime model choice"). One row per
    overridden role; no row means the env default (app/config.py's
    `LLM_MODEL` and friends), and ↩️ «По умолчанию» deletes the row.

    `role` is one of app/llm/models.py's `ROLES`
    (`ck_llm_model_override_role`). `model` is an OpenRouter id, empty
    only for `welfare_shadow` ("switched off", `ck_llm_model_override_
    model`). The three prices are USD per million tokens as OpenRouter's
    catalog gave them when the model was picked, nullable (a curated pick
    made while OpenRouter was unreachable has none); app/core/spend.py
    bills at them for an overridden model. Each change is audited as a
    `state_change` row, `model:<role>`. A model id, three numbers and a
    time -- no content -- so `debug.llm_model_override` shows role, model
    and updated_at. `/export` includes it and `/delete` truncates it.
    """

    __tablename__ = "llm_model_override"

    role: Mapped[str] = mapped_column(String, primary_key=True)
    model: Mapped[str] = mapped_column(String, nullable=False)
    price_in: Mapped[decimal.Decimal | None] = mapped_column(Numeric(12, 6))
    price_cached: Mapped[decimal.Decimal | None] = mapped_column(Numeric(12, 6))
    price_out: Mapped[decimal.Decimal | None] = mapped_column(Numeric(12, 6))
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "role in ('persona', 'cheap', 'safety', 'judge', 'garden', 'suggest', "
            "'research', 'deep', 'welfare_shadow')",
            name="ck_llm_model_override_role",
        ),
        CheckConstraint(
            "model <> '' or role = 'welfare_shadow'", name="ck_llm_model_override_model"
        ),
        CheckConstraint(
            "(price_in is null or price_in >= 0) and (price_cached is null or price_cached >= 0)"
            " and (price_out is null or price_out >= 0)",
            name="ck_llm_model_override_price",
        ),
    )


class ClaudeChangeset(Base):
    """One row per changeset of Claude's writes to the vault (W2b,
    anchor-claude-write-plan.md sections 6.3 and 7).

    No paths, no text -- only ids, counts and times. `vault_ref` is
    vaultd's own opaque changeset id (app/vault/client.py's
    `put_knowledge`/`rename_knowledge`/`undo_changeset` all take it).
    `kind='write'` rows are minted or reused by app/web/claude_write.py
    (a 10-minute idle window per connection); `kind='undo'` rows are
    recorded when `/claude undo` or the `undo_changeset` tool restores
    one. `created`/`renamed` count, within a write changeset, how many
    of its files were a `create_note` or a `rename_note` -- needed only
    for the daily digest's "(создана)"/"(переименована)" markers,
    since `GET /v1/changes` does not itself distinguish a create or a
    rename from a plain update. `undone_at` is set on the *write* row
    once it has been undone (never on an undo row itself: an undo
    cannot be undone). `/export` includes this table (ids, counts,
    times); `/delete` truncates it, cascading from `oauth_connection`.
    """

    __tablename__ = "claude_changeset"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    connection_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("oauth_connection.id", ondelete="CASCADE"), nullable=False
    )
    vault_ref: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    files: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    refused: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    renamed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # Rev. 3 (anchor-claude-write-plan.md section 14): folders Claude's
    # writes created (create_note/rename_note, either one), and files
    # touched by a rename (the moved note plus its rewritten backlinks)
    # -- vaultd's own `folders_created`/`files_moved` counts, summed
    # here so the bot's own mirrored caps (app/core/claude_write_limits)
    # and the digest's "новых папок" line are ledger-backed too, not
    # in-memory. `moves` never overlaps `files`: a rename's files count
    # against MOVE_FILES_PER_CHANGESET/MOVES_PER_DAY only, never
    # FILES_PER_CHANGESET.
    folders: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    moves: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_write_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    undone_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("kind in ('write', 'undo')", name="ck_claude_changeset_kind"),
        CheckConstraint("files >= 0", name="ck_claude_changeset_files"),
        CheckConstraint("bytes >= 0", name="ck_claude_changeset_bytes"),
        CheckConstraint("refused >= 0", name="ck_claude_changeset_refused"),
        CheckConstraint("created >= 0", name="ck_claude_changeset_created"),
        CheckConstraint("renamed >= 0", name="ck_claude_changeset_renamed"),
        CheckConstraint("folders >= 0", name="ck_claude_changeset_folders"),
        CheckConstraint("moves >= 0", name="ck_claude_changeset_moves"),
        Index("ix_claude_changeset_connection_id", "connection_id"),
    )


class OauthRequest(Base):
    """An authorization request the user approved in Telegram.

    Pending requests live only in memory (app/web/oauth_store.py's
    PendingStore): nothing is written for a stranger who merely opens
    /oauth/authorize. A row appears when `/claude connect <code>`
    matches, carrying the sha256 of a 60-second authorization code and
    everything that code is bound to. Redeeming it is one atomic UPDATE
    from `approved` to `redeemed`; a second redemption finds it
    `redeemed` and revokes what the first one issued.
    """

    __tablename__ = "oauth_request"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String, nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String, nullable=False)
    resource: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    code_challenge: Mapped[str] = mapped_column(String, nullable=False)
    code_sha256: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    code_expires_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    status: Mapped[str] = mapped_column(String, nullable=False)
    connection_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("oauth_connection.id", ondelete="CASCADE")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "status in ('approved', 'redeemed', 'expired')", name="ck_oauth_request_status"
        ),
    )


class OauthToken(Base):
    """An access or refresh token for a connection; only its sha256.

    `audience` is the canonical resource URI the token is bound to.
    A refresh token is rotated on every use: the old row gets
    `replaced_at` (and `replaced_by`), and presenting it again more than
    30 seconds later is the standard theft signal, which revokes the
    whole connection. `request_id` lets a replayed authorization code
    revoke every token issued from it.
    """

    __tablename__ = "oauth_token"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    connection_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("oauth_connection.id", ondelete="CASCADE"), nullable=False
    )
    # SET NULL, not the plan's CASCADE: requests are swept after a day,
    # and a live token must outlive the request that minted it.
    request_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("oauth_request.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)
    token_sha256: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    audience: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    replaced_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("oauth_token.id", ondelete="SET NULL")
    )
    replaced_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("kind in ('access', 'refresh')", name="ck_oauth_token_kind"),
        CheckConstraint("expires_at > created_at", name="ck_oauth_token_expiry"),
        Index("ix_oauth_token_connection_id", "connection_id"),
    )


class NotebookEntry(Base):
    """One of Anchor's own working notes (phase-5 plan sections 3 and 6).

    `kind` is one of `intention` (written only by the user or, from 5d,
    the weekly review -- never by `notebook_reflect`), `observation` or
    `open_thread` (both written by `notebook_reflect`, never by the
    user directly). `source` says who actually wrote this row --
    `anchor`, `user` or `review` -- and app/core/notebook.py's own
    validation, not this table, is what enforces that Anchor can never
    close or edit a `user`- or `review`-sourced row (`ck_notebook_entry_
    closed_consistent` only keeps `closed_by`/`closed_at` in step with
    `active`, it says nothing about who may set them).

    `active=false` is the only closed state; `closed_by` records who
    closed it (`anchor`, `user` or `expiry`) and is required exactly
    when `active` is false, never when it is true -- a closed row with
    no author, or an active one that already carries a closer, are both
    the kind of bug this constraint turns into a failed insert instead
    of a silent data quality problem months later.

    `scene_id` is the reflection job's own scene, kept for the
    idempotency check (`run_notebook_reflect` looks for an existing row
    with this `scene_id` before calling the model again) and for
    nothing else -- ON DELETE SET NULL because purging that scene must
    never fail the notebook wipe or leave a dangling reference.

    `lens_round_id` and `lens_note_ids` (L5, anchor-lens-plan.md section
    7; migration 3d3efa0cbc9a): an entry the idle reflect rephrased on
    the lens names the `reflect` round it came out of and the lens notes
    it rests on. Every other write -- the per-scene notebook, the user,
    the review, an ungrounded reflect -- leaves `'{}'` and NULL, and an
    update clears both, since the new text no longer rests on the old
    notes. The ids are `lens_note` ids, not a foreign key (a note that
    leaves the lens leaves its id behind, as on `review_proposal`); the
    round is SET NULL, never a reason to lose the entry.
    """

    __tablename__ = "notebook_entry"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    # `sa.text(...)`, not the bare `text(...)` every other model in this
    # file uses: this class also has a `text` *column*, and by the time
    # this line runs, that name is already bound in the class body to
    # the mapped_column() above -- the exact trap `Memory`'s own
    # docstring warns about.
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    closed_by: Mapped[str | None] = mapped_column(String)
    scene_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("scene.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    closed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    lens_round_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("lens_round.id", ondelete="SET NULL")
    )
    lens_note_ids: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, default=list, server_default=sa.text("'{}'")
    )

    __table_args__ = (
        CheckConstraint(
            "kind in ('intention', 'observation', 'open_thread')",
            name="ck_notebook_entry_kind",
        ),
        CheckConstraint('char_length("text") <= 240', name="ck_notebook_entry_text_length"),
        CheckConstraint(
            "source in ('anchor', 'user', 'review')", name="ck_notebook_entry_source"
        ),
        CheckConstraint(
            "closed_by is null or closed_by in ('anchor', 'user', 'expiry')",
            name="ck_notebook_entry_closed_by",
        ),
        # Plan (implementation plan §"Design decisions"): active rows
        # carry no closer, closed rows always do.
        CheckConstraint(
            "(active and closed_by is null and closed_at is null) or "
            "(not active and closed_by is not null and closed_at is not null)",
            name="ck_notebook_entry_closed_consistent",
        ),
        # The one query shape every reader needs: active rows of one
        # kind (`/mind`'s grouping, the reflection job's per-kind cap,
        # the prompt's three lines).
        Index("ix_notebook_entry_active_kind", "active", "kind"),
    )


class StandingOrder(Base):
    """A negotiated recurring commitment (phase-5 plan sections 3 and 7;
    milestone 5c).

    The row **is** the negotiation's state machine, the same shape
    `Checkin` and `Proposal` already use for theirs:
    `proposed` -> (`awaiting_counter` -> `countered`) -> `active` |
    `declined`, or `expired` off the two waiting states after
    `PROPOSAL_TTL_DAYS` (app/core/orders.py). `retired` is the terminal
    state for an order the user had accepted and later removed with
    `/orders`' [Снять].

    `counter_of` is what makes "one round only" checkable in the
    database, not just in code: a row with `counter_of` set is itself a
    counter and can never be countered again (`ck_standing_order_not_
    self_counter` only rules out the degenerate self-reference; the "a
    counter can't be countered" rule is enforced in app/core/orders.py,
    because it depends on the *original* row's own `counter_of` being
    null, which a single-row CHECK cannot see).

    `weekday` is required exactly when `cadence='weekly'` and forbidden
    otherwise -- `ck_standing_order_weekly_needs_weekday` -- because a
    `weekly` order with no weekday would have nothing for
    `app/core/orders.py`'s `due_today()` to compare against, and a
    `daily`/`weekdays`/`once` order with one would silently carry a
    number nothing ever reads.

    `tg_message_id` mirrors `Checkin.tg_message_id` and `Proposal.
    tg_message_id`: the proposal card's message, so its buttons can be
    edited away once the row is decided.
    """

    __tablename__ = "standing_order"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(String, nullable=False)
    cadence: Mapped[str] = mapped_column(String, nullable=False)
    weekday: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    counter_of: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("standing_order.id")
    )
    tg_message_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    retired_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    # 5d (phase-5 plan section 3): links a review-proposed order back to
    # its review_proposal row, so app/tg/orders.py's so:a/so:r callbacks
    # can call review.mark_proposal() on it -- see that migration's own
    # docstring for why ON DELETE SET NULL. Written only by
    # app/core/orders.py's own targeted UPDATE (link_review_proposal),
    # never by app/core/review.py directly.
    review_proposal_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("review_proposal.id", ondelete="SET NULL")
    )

    __table_args__ = (
        CheckConstraint('char_length("text") <= 200', name="ck_standing_order_text_length"),
        CheckConstraint(
            "cadence in ('daily', 'weekdays', 'weekly', 'once')",
            name="ck_standing_order_cadence",
        ),
        CheckConstraint(
            "status in ('proposed', 'awaiting_counter', 'countered', 'active', "
            "'declined', 'retired', 'expired')",
            name="ck_standing_order_status",
        ),
        CheckConstraint(
            "source in ('anchor', 'user', 'review')", name="ck_standing_order_source"
        ),
        CheckConstraint(
            "(cadence = 'weekly') = (weekday is not null)",
            name="ck_standing_order_weekly_needs_weekday",
        ),
        CheckConstraint(
            "weekday is null or weekday between 1 and 7", name="ck_standing_order_weekday_range"
        ),
        CheckConstraint("counter_of is null or counter_of <> id", name="ck_standing_order_not_self_counter"),
        Index("ix_standing_order_status", "status"),
    )


class Obligation(Base):
    """One thing the user still owes (phase 5, spec 2026-09-25: the debt queue).

    Unlike `StandingOrder` (recurring), a debt is one-shot: it is opened,
    then closed as `done` or `dropped`. `closed_at` is set exactly when
    the row is no longer open (`ck_obligation_closed_iff_not_open`).

    Writers live in app/core/obligations.py only, and every path to an
    open row is a command, a button, or code: `/due` (kind='focus'), a
    missed evening check-in (kind='checkin'), or an accepted extractor
    proposal (kind='promised'). The extractor itself never inserts one.
    At most `obligations.MAX_OPEN` rows are open; the cap is enforced in
    code because a CHECK cannot count rows.
    """

    __tablename__ = "obligation"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    # A plain-string server_default: `text` is this class's own column
    # name here, shadowing sqlalchemy's text() inside the class body.
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="open", server_default="open"
    )
    opened_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    due_local_date: Mapped[datetime.date | None] = mapped_column(Date)
    closed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    last_mentioned_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint('char_length("text") <= 200', name="ck_obligation_text_length"),
        CheckConstraint(
            "kind in ('checkin', 'focus', 'promised', 'missed', 'custom')",
            name="ck_obligation_kind",
        ),
        CheckConstraint(
            "source in ('user', 'checkin', 'command', 'proposal')", name="ck_obligation_source"
        ),
        CheckConstraint("status in ('open', 'done', 'dropped')", name="ck_obligation_status"),
        CheckConstraint(
            "(status = 'open') = (closed_at is null)", name="ck_obligation_closed_iff_not_open"
        ),
        Index("ix_obligation_status_opened", "status", "opened_at"),
        Index(
            "uq_obligation_checkin_date",
            "kind",
            "due_local_date",
            unique=True,
            postgresql_where=sa_text("kind = 'checkin'"),
        ),
    )


class CheckinOrderResult(Base):
    """One order's answer within one day's check-in (phase-5 plan
    sections 3 and 7; milestone 5c).

    `(checkin_id, order_id)` is the primary key, not a surrogate id:
    exactly one answer per order per check-in, and `app/core/orders.py`'s
    `record_result` upserts against it -- a replayed `c:o:<id>:<d|n>`
    callback overwrites its own answer rather than adding a second row,
    the same idempotency shape `Checkin`'s own upsert gives the day's
    three fields.

    Both foreign keys cascade: purging a check-in or an order (this
    table is truncated ahead of both in app/core/purge.py, so the
    cascade never actually fires there) must not leave an orphaned
    result behind.
    """

    __tablename__ = "checkin_order_result"

    checkin_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("checkin.id", ondelete="CASCADE"), primary_key=True
    )
    order_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("standing_order.id", ondelete="CASCADE"), primary_key=True
    )
    result: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        CheckConstraint("result in ('done', 'no')", name="ck_checkin_order_result_result"),
    )


class WeeklyReview(Base):
    """One local week's safety-model analysis (phase-5 plan sections 3
    and 8; milestone 5d).

    `week_start` is the local Monday, unique -- the scheduled review
    skips any week that already has a row (enforced by the outbound
    gate's own `weekly_review` kind rule), and `/review` upserts against
    it to regenerate. `analysis` is the validated JSON
    (wins/misses/patterns/intentions/proposals), never the raw model
    output. `message_id` points at the persona message that carried the
    summary -- nullable because the row is written by
    app/core/review.py before that message exists yet (the send path
    generates the message after the analysis, then calls
    `review.set_message_id`).
    """

    __tablename__ = "weekly_review"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    week_start: Mapped[datetime.date] = mapped_column(Date, nullable=False, unique=True)
    analysis: Mapped[dict] = mapped_column(JSONB, nullable=False)
    message_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("message.id"))
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ReviewProposal(Base):
    """One suggestion from a weekly review, sent as its own card (phase-5
    plan sections 3 and 8; milestone 5d).

    `kind='standing_order'` also gets its own `standing_order` row (via
    `app/core/orders.py`'s `propose(..., source='review')`, linked back
    by `standing_order.review_proposal_id`); `kind='persona_note'`
    becomes a `persona_amendment` on adoption. `status` mirrors
    `Proposal`'s own vocabulary (pending/adopted/rejected/expired) --
    the same shape, a different table, because a review proposal is not
    the extractor's pending-change-to-user_state kind of thing.
    """

    __tablename__ = "review_proposal"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    review_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("weekly_review.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)
    # `sa.text(...)`, not the bare `text(...)` every other model in this
    # file uses: this class has a `text` *column* (Memory's and
    # NotebookEntry's own docstrings warn about exactly this trap), so
    # by the time `status`'s server_default below runs, `text` already
    # names the mapped_column() above, not sqlalchemy's `text()`.
    text: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="pending", server_default=sa.text("'pending'")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    # L2 (anchor-lens-plan.md sections 5 and 7): the lens round this
    # proposal came out of, and the `lens_note` ids it names as its
    # grounds -- ids, not a foreign key, so a note that leaves the lens
    # leaves its id behind and the card skips it. Both null when the
    # lens was not used (or the round fell back to the first pass).
    lens_round_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("lens_round.id", ondelete="SET NULL", name="fk_review_proposal_lens_round_id")
    )
    lens_note_ids: Mapped[list[int] | None] = mapped_column(ARRAY(Integer))

    __table_args__ = (
        CheckConstraint(
            "kind in ('standing_order', 'persona_note')", name="ck_review_proposal_kind"
        ),
        CheckConstraint(
            "status in ('pending', 'adopted', 'rejected', 'expired')",
            name="ck_review_proposal_status",
        ),
        CheckConstraint('char_length("text") <= 200', name="ck_review_proposal_text_length"),
        CheckConstraint(
            'reason is null or char_length(reason) <= 160', name="ck_review_proposal_reason_length"
        ),
        Index("ix_review_proposal_status", "status"),
    )


class IdleRun(Base):
    """One idle-work attempt: planned, run, and its outcome (Phase 6 plan
    section 3; milestone 6a).

    `status` is the run's own lifecycle -- `queued` (planned by
    app/core/idle/planner.py) -> `running` (claimed by app/core/idle/
    runner.py) -> `done` | `failed` | `skipped`, and `done` rows with
    `reversible=true` may additionally move to `undone` via /digest's
    undo button (app/core/idle/undo.py). `skip_reason` doubles as the
    failure code on a `failed` row -- there is deliberately no separate
    error_code column, since the two never both apply to one row and the
    plan's data model gives this table only one.

    `summary` is counts, codes and cost only, never text -- app/core/
    idle/'s whole privacy property (plan section 8's "Logs and idle_run.
    summary contain only IDs, counts, codes, cost -- never text").
    """

    __tablename__ = "idle_run"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="queued", server_default=text("'queued'")
    )
    skip_reason: Mapped[str | None] = mapped_column(String)
    usd_cost: Mapped[decimal.Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=decimal.Decimal("0"), server_default=text("0")
    )
    summary: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'"))
    reversible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    started_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    undone_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            # L3 (anchor-lens-plan.md section 8; migration b3e9f5a1c7d2):
            # the weekly lens garden. L4 (section 9): `lens_research`,
            # which runs the research a garden tap asked for.
            # anchor-interest-suggestions-plan.md section 5a (migration
            # a5d1c8e3f702): `interest_suggest`, the weekly batch of
            # suggested topics. R3 (migration e5a9c3d7f1b4): `skill_draft`.
            "kind in ('backfill', 'consolidate', 'reflect', 'prebrief', 'critique', "
            "'lens_garden', 'lens_research', 'interest_suggest', 'skill_draft', 'research', "
            "'canary')",
            name="ck_idle_run_kind",
        ),
        CheckConstraint(
            "status in ('queued', 'running', 'done', 'failed', 'skipped', 'undone')",
            name="ck_idle_run_status",
        ),
        # /digest's two live queries: "runs in the last N hours/days" and
        # per-day per-kind counts for the planner's max-per-day checks.
        Index("ix_idle_run_local_date_kind", "local_date", "kind"),
    )


class IdleChange(Base):
    """The undo log for one idle_run's writes (Phase 6 plan section 3;
    milestone 6a; `after` is 6a's own addition to the plan's SQL).

    Reversed in app/core/idle/undo.py by replaying rows in reverse `id`
    order: `insert` -> delete, `supersede` -> clear the pointer,
    `close` -> reactivate, `update` -> restore `before`. `after` is the
    row's state right after the change (including on `insert`, where
    there is no `before`) -- undo.py compares it against the row's
    *current* state before touching it, and skips (reports) that row on
    a mismatch, which is what makes undo safe against something else
    having changed the row since.

    Only `memory` and `notebook_entry` in 6a: nothing else is
    idle-reversible yet (the plan's consolidate/reflect kinds, 6b).
    """

    __tablename__ = "idle_change"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("idle_run.id", ondelete="CASCADE"), nullable=False
    )
    table_name: Mapped[str] = mapped_column(String, nullable=False)
    row_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    op: Mapped[str] = mapped_column(String, nullable=False)
    before: Mapped[dict | None] = mapped_column(JSONB)
    after: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "table_name in ('memory', 'notebook_entry')", name="ck_idle_change_table_name"
        ),
        CheckConstraint(
            "op in ('insert', 'supersede', 'close', 'update')", name="ck_idle_change_op"
        ),
        Index("ix_idle_change_run_id", "run_id"),
    )


class BriefNote(Base):
    """Tomorrow's pre-drafted morning notes (Phase 6 plan section 3;
    milestone 6a's table, milestone 6c's writer and reader).

    Keyed on the morning it is *for*, not on when it was written -- the
    prebrief kind writes tonight for tomorrow's `local_date`, and the
    morning outbound (6c) reads today's row and stamps `used_at`. A row
    never used by its own date is simply stale and ignored, not deleted
    -- the daily retention sweep (6e) is what actually clears it.
    """

    __tablename__ = "brief_note"

    local_date: Mapped[datetime.date] = mapped_column(Date, primary_key=True)
    notes: Mapped[list] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    used_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))


class InterestTopic(Base):
    """A user-picked research topic for idle `research` (Phase 6 plan
    sections 3 and 6.5; milestone 6a's table, milestone 6d's writer and
    reader -- `/interests add <packet> <тема>`).

    Topics come only from the user, never chosen by the model (plan
    section 1's "Out of scope": "Autonomous topic choice for research").
    One amendment, the owner's: the model may *suggest* topics
    (`InterestSuggestion`, `/interests suggest`), but a row exists here
    only after the user taps a suggestion's button -- the topic is still
    created by a tap, never by the model. `active=false` is how
    `/interests`' [✖] retires one without losing its history.

    **The `text` column shadows sqlalchemy's `text()`** for the rest of
    this class body, exactly the trap `Memory`'s own docstring warns
    about -- `sa.text(...)` is used below rather than the bare
    `text(...)` every other model in this file uses.
    """

    __tablename__ = "interest_topic"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(String, nullable=False)
    packet: Mapped[str] = mapped_column(String, nullable=False)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("true")
    )
    last_run_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint('char_length("text") <= 100', name="ck_interest_topic_text_length"),
        CheckConstraint(
            "packet in ('forums', 'guides', 'ref')", name="ck_interest_topic_packet"
        ),
    )


class InterestSuggestBatch(Base):
    """One run of the topic-suggestion call (anchor-interest-suggestions-plan.md
    sections 4 and 5a): `/interests suggest`, or the weekly idle kind
    `interest_suggest`.

    This is the owner's amendment to `InterestTopic`'s "topics come only
    from the user": the model may *propose* topics here, and a topic
    exists only after a tap on a suggestion's button (an
    `interest_topic` row, made by app/core/interests.add_topic).

    `origin` is `manual` or `weekly`. The daily suggestion quota
    (`INTEREST_SUGGEST_PER_DAY`) counts manual batches by `local_date`
    (stamped by the caller from the user's timezone, like
    `StudyJob.local_date`); a weekly batch is not counted against it, but
    a batch of either kind pushes the next weekly one back. `status` is
    `queued` -> `done` | `failed`, and `error_code` is a code from
    app/research/errors.py, never a message. `usd_cost` is what the call
    cost; the same amount is in `spend_ledger` under `interest_suggest`.

    `epoch` is six random base32 characters (app/vault/epoch.py's
    alphabet), the lens garden's trick: it is in every button's callback
    data (`is:<a|r|x>:<suggestion id>:<epoch>`), and a tap only counts
    while its suggestion's batch still has that epoch and the suggestion
    is `open`. A Python default rather than a server one, as
    `UserState.vault_epoch`.

    `message_id` and `sent_at` are the batch's one Telegram message. A
    `done` batch with `sent_at` null has not gone out: quiet hours, a
    pause or `/quiet` held it (app/core/report.py `may_report_now`), and
    the send hook delivers it later, or the next `/interests suggest`
    re-sends it instead of paying for a new one. A message id without a
    `sent_at` is refused (`ck_interest_suggest_batch_sent`).
    """

    __tablename__ = "interest_suggest_batch"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    origin: Mapped[str] = mapped_column(
        String, nullable=False, default="manual", server_default=text("'manual'")
    )
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="queued", server_default=text("'queued'")
    )
    error_code: Mapped[str | None] = mapped_column(String)
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    usd_cost: Mapped[decimal.Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=decimal.Decimal("0"), server_default=text("0")
    )
    epoch: Mapped[str] = mapped_column(String, nullable=False, default=new_epoch)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    sent_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("origin in ('manual', 'weekly')", name="ck_interest_suggest_batch_origin"),
        CheckConstraint(
            "status in ('queued', 'done', 'failed')", name="ck_interest_suggest_batch_status"
        ),
        CheckConstraint("epoch ~ '^[a-z2-7]{6}$'", name="ck_interest_suggest_batch_epoch"),
        CheckConstraint(
            "message_id is null or sent_at is not null", name="ck_interest_suggest_batch_sent"
        ),
        Index("ix_interest_suggest_batch_local_date_origin", "local_date", "origin"),
        Index(
            "ix_interest_suggest_batch_unsent",
            "created_at",
            postgresql_where=sa.text("status = 'done' and sent_at is null"),
        ),
    )


class InterestSuggestion(Base):
    """One topic the model proposed in a batch (plan section 4).

    `text`, `packet` and `why` are model output, validated in code before
    they are stored (app/research/suggest.py): the text is 3 to 100
    characters with no URL and no risky wording, the packet is one that
    has sites, and `why` is one line of at most 160. They are never in a
    debug view -- what the model guessed the user cares about is content.

    `position` is the number the message shows, unique within the batch.
    `status` is `open` until a tap: `added` (a button added it as a
    topic, and `topic_id` points at it), `dismissed` (the model is told
    not to offer it again), or `expired` (a newer batch was made, or the
    batch sat unsent too long). Expiring on the next batch is what makes
    an old button stale, so no sweep is needed. A tap is a conditional
    `UPDATE ... WHERE status = 'open'`, so a replayed tap changes
    nothing.

    **The `text` column shadows sqlalchemy's `text()`** in this class
    body, as it does in `InterestTopic`; `sa.text(...)` is used below.
    """

    __tablename__ = "interest_suggestion"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("interest_suggest_batch.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    packet: Mapped[str] = mapped_column(String, nullable=False)
    why: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="open", server_default=sa.text("'open'")
    )
    topic_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("interest_topic.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("batch_id", "position", name="uq_interest_suggestion_position"),
        CheckConstraint("position >= 0", name="ck_interest_suggestion_position"),
        CheckConstraint('char_length("text") <= 100', name="ck_interest_suggestion_text_length"),
        CheckConstraint("char_length(why) <= 160", name="ck_interest_suggestion_why_length"),
        CheckConstraint(
            "packet in ('forums', 'guides', 'ref')", name="ck_interest_suggestion_packet"
        ),
        CheckConstraint(
            "status in ('open', 'added', 'dismissed', 'expired')",
            name="ck_interest_suggestion_status",
        ),
        CheckConstraint(
            "status <> 'open' or decided_at is null", name="ck_interest_suggestion_decided"
        ),
        CheckConstraint(
            "topic_id is null or status = 'added'", name="ck_interest_suggestion_topic"
        ),
        Index("ix_interest_suggestion_status_batch_id", "status", "batch_id"),
    )


class PacketSite(Base):
    """The owner's word on one domain of one /study packet
    (app/core/packets.py; docs/decisions.md, "Packet sites the owner
    approves").

    `action` is `add` (the domain is in the packet though its env list,
    PACKET_FORUMS / PACKET_GUIDES / PACKET_REF, does not name it) or
    `remove` (the domain is out of the packet: an env domain the owner
    took out, or an added one taken out again). A packet's effective
    list is its env list minus the removed plus the added, env order
    first -- only while RESEARCH_SOURCES_ENABLED is on; off, the env list
    is the packet exactly, so turning it off is a clean rollback. One row
    per (packet, domain): a new word replaces the old. PACKET_LENS is
    env-only and never here.

    Only a tap writes a row: the owner's add or remove in /menu or the
    Mini App, or «➕» on a candidate. Never in a debug view: which sites
    the owner reads says what they care about.
    """

    __tablename__ = "packet_site"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    packet: Mapped[str] = mapped_column(String, nullable=False)
    domain: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("packet", "domain", name="uq_packet_site_packet_domain"),
        CheckConstraint("packet in ('forums', 'guides', 'ref')", name="ck_packet_site_packet"),
        CheckConstraint("action in ('add', 'remove')", name="ck_packet_site_action"),
        CheckConstraint(
            "char_length(domain) between 3 and 253", name="ck_packet_site_domain_length"
        ),
    )


class SiteSuggest(Base):
    """One «Подобрать сайты» run for one packet (app/research/site_suggest.py).

    The research role's model, with its web search, is asked for sites
    that suit the packet's kind and the owner's saved topic names --
    nothing else leaves -- and what survives validation is stored as
    `packet_candidate` rows (origin `suggested`) pointing here. Counted
    by `local_date` against `site_suggest.SUGGEST_PER_DAY`. `status` is
    `queued` -> `done` | `failed`; `error_code` is a code, never a
    message. `usd_cost` is the call's cost (also in `spend_ledger` under
    `site_suggest`). A queued run waits for a busy Claude subscription
    through its queue row's `run_after`.

    `message_id` and `sent_at` are the run's one Telegram message (its
    candidates with «➕» / «✖»); a `done` run with `sent_at` null was
    held by quiet hours or a pause and goes out on a later tick. Its
    debug view leaves out the packet and the message id.
    """

    __tablename__ = "site_suggest"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    packet: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="queued", server_default=text("'queued'")
    )
    error_code: Mapped[str | None] = mapped_column(String)
    local_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    usd_cost: Mapped[decimal.Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=decimal.Decimal("0"), server_default=text("0")
    )
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    sent_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("packet in ('forums', 'guides', 'ref')", name="ck_site_suggest_packet"),
        CheckConstraint("status in ('queued', 'done', 'failed')", name="ck_site_suggest_status"),
        CheckConstraint(
            "message_id is null or sent_at is not null", name="ck_site_suggest_sent"
        ),
        Index("ix_site_suggest_local_date", "local_date"),
    )


class PacketCandidate(Base):
    """A domain that might belong in a packet, waiting for the owner
    (app/core/packets.py).

    `origin` is `filtered` -- a search for one of this packet's jobs
    returned a page on this domain, and the allowlist dropped it (no
    model call; the host only, never a URL) -- or `suggested`, from a
    «Подобрать сайты» run (`suggest_id`, SET NULL), with the model's
    one-line `why` (web-derived text, screened and cut to 120 before it
    is stored, and never put in front of the persona). `seen_count` and
    `last_seen_at` order the candidates; at most
    `packets.CANDIDATES_MAX` stay open per packet, the least seen and
    oldest dropped.

    `status` is `open` until a tap: `added` (the domain went into the
    packet as a `packet_site` row) or `dismissed` (never offered again
    for this packet). One row per (packet, domain). `epoch` is six
    random base32 characters in every button's callback data
    (`ps:<a|x>:<id>:<epoch>`), so a button from before /delete -- which
    restarts the ids -- is stale rather than a tap on another domain.
    Never in a debug view beyond states, counts and times.
    """

    __tablename__ = "packet_candidate"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    packet: Mapped[str] = mapped_column(String, nullable=False)
    domain: Mapped[str] = mapped_column(String, nullable=False)
    origin: Mapped[str] = mapped_column(String, nullable=False)
    why: Mapped[str | None] = mapped_column(String)
    seen_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="open", server_default=text("'open'")
    )
    epoch: Mapped[str] = mapped_column(String, nullable=False, default=new_epoch)
    suggest_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("site_suggest.id", ondelete="SET NULL")
    )
    first_seen_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("packet", "domain", name="uq_packet_candidate_packet_domain"),
        CheckConstraint(
            "packet in ('forums', 'guides', 'ref')", name="ck_packet_candidate_packet"
        ),
        CheckConstraint(
            "origin in ('filtered', 'suggested')", name="ck_packet_candidate_origin"
        ),
        CheckConstraint(
            "status in ('open', 'added', 'dismissed')", name="ck_packet_candidate_status"
        ),
        CheckConstraint(
            "char_length(domain) between 3 and 253", name="ck_packet_candidate_domain_length"
        ),
        CheckConstraint(
            "why is null or char_length(why) <= 120", name="ck_packet_candidate_why_length"
        ),
        CheckConstraint("seen_count >= 1", name="ck_packet_candidate_seen_count"),
        CheckConstraint("epoch ~ '^[a-z2-7]{6}$'", name="ck_packet_candidate_epoch"),
        CheckConstraint(
            "(status = 'open') = (decided_at is null)", name="ck_packet_candidate_decided"
        ),
        Index("ix_packet_candidate_packet_status", "packet", "status"),
    )


class BackupLog(Base):
    """One encrypted-backup attempt (Phase 6 plan section 9.1; milestone
    6a's table only -- 6e writes and reads it).

    No content ever: `object_key`, `bytes` and `sha256` describe the
    ciphertext object on the bucket, never what is inside it.
    """

    __tablename__ = "backup_log"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    object_key: Mapped[str | None] = mapped_column(String)
    bytes: Mapped[int | None] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String)

    __table_args__ = (
        CheckConstraint(
            "status in ('ok', 'failed', 'pruned', 'purged')", name="ck_backup_log_status"
        ),
    )


class HeartbeatState(Base):
    """A single-row marker of when the heartbeat last ran (Phase 6 plan
    section 2; milestone 6a; 6e's `/readyz` reads it).

    Its own tiny table rather than a `user_state` column, by decision
    (approved plan §7): `user_state`'s columns are audited or narrowly-
    written traffic counters, and a liveness timestamp bumped every 60s
    by the heartbeat loop is neither. Singleton shape copied from
    `UserState.id` -- pinned to 1 by a default and a check constraint, so
    there is always exactly one row and it is never ambiguous which one
    to read or write.
    """

    __tablename__ = "heartbeat_state"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, server_default=text("1")
    )
    heartbeat_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (CheckConstraint("id = 1", name="ck_heartbeat_state_id_singleton"),)


class SubscriptionRateLimit(Base):
    """The Claude subscription's limits as the CLI last reported them
    (app/llm/claude_sub.py): one row per window, keyed by the CLI's
    `rate_limit_type` (`five_hour`, `seven_day`, `seven_day_opus`,
    `seven_day_sonnet`, `overage`), upserted on every `rate_limit_event`.
    One more key, `cooldown`, is ours: a 429 with no event behind it
    rests the route for a while.

    The guard reads it before every call: past CLAUDE_SUB_SKIP_PERCENT
    of the five-hour window, a live rejection, or overage in use, and
    the call is not made (`SubscriptionBusy`), so unattended work never
    eats the window Relay and the owner's own Claude share.

    Numbers and times only, no content: `debug.subscription_rate_limit`
    shows every column. Not exported (an operational marker, like
    `heartbeat_state`), and kept by `/delete`.
    """

    __tablename__ = "subscription_rate_limit"

    rate_limit_type: Mapped[str] = mapped_column(String, primary_key=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    # Percent of the window used, 0..100, as the CLI reported it.
    utilization: Mapped[decimal.Decimal | None] = mapped_column(Numeric(5, 1))
    resets_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    overage_status: Mapped[str | None] = mapped_column(String)
    observed_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(
            "status in ('allowed', 'allowed_warning', 'rejected')",
            name="ck_subscription_rate_limit_status",
        ),
        CheckConstraint(
            "utilization is null or (utilization >= 0 and utilization <= 100)",
            name="ck_subscription_rate_limit_utilization",
        ),
    )


class PersonaAmendment(Base):
    """A `persona_note` proposal the user adopted (phase-5 plan sections
    3 and 9; milestone 5d).

    `status` is `trial` (the `amendment_trial` job is running or
    queued) -> `active` | `failed`, or `active` -> `revoked` via
    `/amendments`' own button. `persona_sha` is `persona.md`'s hash at
    adoption -- **persona.md is never written by this codebase**; an
    amendment only ever changes what the live prompt carries under
    `## Поправки (одобрены тобой)` (app/core/prompt.py), never the file
    itself. If a later manual edit changes the hash, the amendment stays
    active but `/amendments` flags it "(персона изменилась — проверь)".

    `eval_report` holds pass/fail per blocking case only -- no model
    text, per the implementation plan's non-negotiable on that point.
    """

    __tablename__ = "persona_amendment"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    proposal_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("review_proposal.id"))
    eval_report: Mapped[dict | None] = mapped_column(JSONB)
    persona_sha: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    activated_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "status in ('trial', 'active', 'failed', 'revoked')",
            name="ck_persona_amendment_status",
        ),
        CheckConstraint('char_length("text") <= 200', name="ck_persona_amendment_text_length"),
        Index("ix_persona_amendment_status", "status"),
    )


# --- 8a: the vault (phase-8 plan section 6) --------------------------------
#
# Four tables, all empty until 8b. Every invariant the plan states in a
# comment is a CHECK here, for the same reason as study_card's: a bug in
# app/vault/ must not be able to store a row the plan says cannot exist.


class VaultHold(Base):
    """A vault change that waits for a yes in Telegram (plan section 8)."""

    __tablename__ = "vault_hold"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="pending", server_default=sa.text("'pending'")
    )
    # {"file_ids": [...]} for mass_delete, or {"file_id", "kind", "text",
    # "supersedes_id"} for a rule. The only column here with content.
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    tg_message_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("kind in ('mass_delete', 'rule')", name="ck_vault_hold_kind"),
        CheckConstraint(
            "status in ('pending', 'confirmed', 'reverted', 'expired', 'stale')",
            name="ck_vault_hold_status",
        ),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_vault_hold_payload_object"),
        CheckConstraint(
            "kind <> 'mass_delete' or coalesce(jsonb_typeof(payload -> 'file_ids'), '') = 'array'",
            name="ck_vault_hold_mass_delete_payload",
        ),
        CheckConstraint(
            "kind <> 'rule' or coalesce(payload ?& array['file_id', 'kind', 'text', 'supersedes_id'], false)",
            name="ck_vault_hold_rule_payload",
        ),
    )


class VaultFile(Base):
    """One file Anchor tracks in the vault: a fact, a journal day or a note."""

    __tablename__ = "vault_file"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Vault-relative, exactly as vaultd reports it. Content: a file name
    # the user chose is theirs, so no debug view carries it.
    path: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    role: Mapped[str] = mapped_column(String, nullable=False)
    # For a fact, always the lineage's current head (8b keeps it there).
    memory_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("memory.id", ondelete="SET NULL")
    )
    local_date: Mapped[datetime.date | None] = mapped_column(Date)
    state: Mapped[str] = mapped_column(
        String, nullable=False, default="ok", server_default=sa.text("'ok'")
    )
    # A code from app/vault/errors.py, never free text.
    reason: Mapped[str | None] = mapped_column(String)
    hold_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("vault_hold.id", ondelete="SET NULL")
    )
    # 8e: a note's effective class as vaultd reported it, and nothing for
    # a fact or a journal day. The chunk tables' composite foreign keys
    # point at (id, note_class), so the database refuses a chunk filed
    # under the other class, and refuses reclassifying a note while its
    # old-class chunks exist (8e plan section 5).
    note_class: Mapped[str | None] = mapped_column(String)
    disk_sha256: Mapped[str | None] = mapped_column(String)
    render_digest: Mapped[str | None] = mapped_column(String)
    missing_since: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # V1 (anchor-vault-org-plan.md section 3): a knowledge or lens
    # note's `domain` and `domain2` properties, as vaultd's graph
    # reported them -- one of six fixed words, or nothing. Migration
    # a6c1e9d4b7f2.
    domain: Mapped[str | None] = mapped_column(String)
    domain2: Mapped[str | None] = mapped_column(String)
    # V4 (anchor-vault-org-plan.md section 8): False for a note under a
    # `search_exclude` folder, as vaultd's manifest reported it. Its
    # chunks are kept (consent, /export and /delete as before), but
    # search_library skips them (app/vault/_chunks.py). An old vaultd
    # sends no flag: searchable. Migration d7b3e1f9a4c2.
    searchable: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.text("true")
    )

    __table_args__ = (
        # L3: `report` is the lens garden's note in Anchor/Reports
        # (migration b3e9f5a1c7d2): no memory, no date, no class.
        CheckConstraint(
            "role in ('fact', 'journal', 'note', 'report')", name="ck_vault_file_role"
        ),
        CheckConstraint(
            "state in ('ok', 'quarantined', 'held', 'restore', 'diverged', 'dismissed')",
            name="ck_vault_file_state",
        ),
        CheckConstraint(
            "(role = 'fact' and local_date is null and note_class is null)"
            " or (role = 'journal' and memory_id is null and local_date is not null"
            " and note_class is null)"
            " or (role = 'note' and memory_id is null and local_date is null"
            " and note_class is not null)"
            " or (role = 'report' and memory_id is null and local_date is null"
            " and note_class is null)",
            name="ck_vault_file_role_columns",
        ),
        CheckConstraint(
            "note_class in ('personal', 'knowledge')", name="ck_vault_file_note_class"
        ),
        CheckConstraint(
            "domain in ('philosophy', 'mind', 'technics', 'politics', 'art', 'religion')",
            name="ck_vault_file_domain",
        ),
        CheckConstraint(
            "domain2 in ('philosophy', 'mind', 'technics', 'politics', 'art', 'religion')",
            name="ck_vault_file_domain2",
        ),
        UniqueConstraint("id", "note_class", name="uq_vault_file_id_note_class"),
        CheckConstraint(
            "(state = 'held') = (hold_id is not null)", name="ck_vault_file_held_has_hold"
        ),
        CheckConstraint(
            "reason is null or reason ~ '^[a-z][a-z_]{0,39}$'", name="ck_vault_file_reason_code"
        ),
        CheckConstraint(
            "path <> '' and left(path, 1) <> '/' and position(chr(92) in path) = 0",
            name="ck_vault_file_path_relative",
        ),
        Index("ix_vault_file_memory_id", "memory_id"),
    )


class _NoteChunk:
    """The shape both chunk tables share (8e plan section 5, milestone 8d).

    A searchable piece of a classified note: a derived copy of the
    user's own notes, rebuildable from the vault, purged by /delete and
    by `/vault notes off`, omitted from /export.

    **Personal and knowledge chunks never share a table.** Each table's
    `note_class` is a constant pinned by a CHECK, and its foreign key is
    `(file_id, note_class) -> vault_file(id, note_class)`, so a chunk
    can only sit under a file of its own class. Only
    app/vault/notes_personal.py and notes_knowledge.py name these
    models (tests/test_vault_notes_isolation.py).
    """

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    file_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ord: Mapped[int] = mapped_column(Integer, nullable=False)
    heading: Mapped[str | None] = mapped_column(String)
    text: Mapped[str] = mapped_column(String, nullable=False)
    tsv: Mapped[str] = mapped_column(
        TSVECTOR,
        sa.Computed(
            "to_tsvector('russian', coalesce(heading, '') || ' ' || \"text\")", persisted=True
        ),
    )


def _note_chunk_args(table: str, note_class: str) -> tuple:
    return (
        CheckConstraint(f"note_class = '{note_class}'", name=f"ck_{table}_class"),
        CheckConstraint("char_length(heading) <= 200", name=f"ck_{table}_heading_length"),
        CheckConstraint('char_length("text") <= 1200', name=f"ck_{table}_text_length"),
        ForeignKeyConstraint(
            ["file_id", "note_class"],
            ["vault_file.id", "vault_file.note_class"],
            ondelete="CASCADE",
            name=f"fk_{table}_file_class",
        ),
        UniqueConstraint("file_id", "ord", name=f"uq_{table}_file_ord"),
        Index(f"ix_{table}_tsv", "tsv", postgresql_using="gin"),
    )


class NoteChunkPersonal(_NoteChunk, Base):
    """A chunk of a personal note. Its text reaches only the persona's turn."""

    __tablename__ = "note_chunk_personal"

    note_class: Mapped[str] = mapped_column(
        String, nullable=False, default="personal", server_default=sa.text("'personal'")
    )

    __table_args__ = _note_chunk_args("note_chunk_personal", "personal")


class NoteChunkKnowledge(_NoteChunk, Base):
    """A chunk of a generic-knowledge note: reference material, not the user's view."""

    __tablename__ = "note_chunk_knowledge"

    note_class: Mapped[str] = mapped_column(
        String, nullable=False, default="knowledge", server_default=sa.text("'knowledge'")
    )

    __table_args__ = _note_chunk_args("note_chunk_knowledge", "knowledge")


class VaultStatus(Base):
    """Singleton, id = 1. Operational timestamps only, no content."""

    __tablename__ = "vault_status"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, server_default=sa.text("1")
    )
    last_ok_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    last_unavailable_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    ob_running_since: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    # Timestamps of vault-driven forgets, for 8c's rolling-hour cap.
    forgets_window: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=sa.text("'[]'::jsonb")
    )
    # Claude's write caps changed and vaultd's copy has not taken the
    # new values yet (app/core/claude_write_limits.py's `push`); the
    # vault sync pass retries while this is set.
    limits_push_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # The user's last «сбросить счётчики» for Claude's writes: every
    # hourly/daily cap counts only changesets started since (app/core/
    # claude_write_limits.py's `reset_counters`). NULL = never.
    claude_counters_reset_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # `/claude limits off [часы]`: until this moment every Claude write
    # cap is at its spec's maximum (app/core/claude_write_limits.py's
    # `lift`). NULL or past = the user's own caps.
    claude_unlimited_until: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    __table_args__ = (
        CheckConstraint("id = 1", name="ck_vault_status_singleton"),
        CheckConstraint(
            "jsonb_typeof(forgets_window) = 'array'", name="ck_vault_status_forgets_array"
        ),
    )


# --- L1: the lens (anchor-lens-plan.md section 5) ---------------------------
#
# Four tables, and one module that names them from Python:
# app/vault/lens.py (tests/test_vault_notes_isolation.py). Claude Code
# reads the first two through the `lens` schema's SECURITY DEFINER
# functions, as `anchor_lens`, and nothing else (plan section 11;
# migration e4c7a2d9b1f3). The debug views carry no title, summary,
# body or link target. L2 adds a fifth, `lens_round` (at the end of this
# file), owned by the same module, and `lens.rounds()` (c6d2e8a4f917).
# L3 adds `lens_garden_run` and `lens_gap` after it, the same module's
# too, and `lens.gaps()` (b3e9f5a1c7d2).


class LensNote(Base):
    """One lens note, kept whole (plan section 5): the text Echo's
    self-improvement loops will read from L2, and Claude Code reads now.

    A derived copy of a note the user put in the lens, like the chunk
    tables: rebuildable from the vault, purged by /delete, cascaded away
    with its `vault_file` row by `/vault notes off`, omitted from
    /export. Written only while notes consent, VAULT_KNOWLEDGE_ENABLED
    and LENS_ENABLED are all on; any of them off deletes the rows.
    """

    __tablename__ = "lens_note"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    vault_file_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("vault_file.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    # From the manifest's `lens_kind`: under a `lens_person_folders`
    # entry, or not (plan section 3).
    kind: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    # The frontmatter `summary`, as vaultd's graph reports it (<= 300).
    summary: Mapped[str | None] = mapped_column(String)
    # L3: the frontmatter `aliases`, as vaultd's graph reports them, for
    # the garden's mention matching (migration b3e9f5a1c7d2). Not part
    # of the lens's version hash; tags are not stored.
    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, default=list, server_default=sa.text("'{}'")
    )
    # The note as app/vault/notes_text.prepare_body leaves it: no
    # frontmatter, no %% comments %%, no code, secrets masked.
    body: Mapped[str] = mapped_column(String, nullable=False)
    body_hash: Mapped[str] = mapped_column(String, nullable=False)
    chars: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # When this row -- and its id -- was made (migration f3a8c1d6b2e4).
    # A row is made anew whenever its note's file is, so a garden gap
    # takes as its note under a new id only a row made after the gap
    # was raised (app/core/lens_graph.py's `match_gap_notes`).
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("kind in ('person', 'concept')", name="ck_lens_note_kind"),
        CheckConstraint("chars >= 0", name="ck_lens_note_chars"),
    )


class NoteLink(Base):
    """One wikilink out of a knowledge or lens note (plan sections 4-5),
    from vaultd's `GET /v1/knowledge/graph`.

    Exactly one of three shapes: to a visible knowledge/lens note
    (`dst_file_id`), to no note at all (`unresolved_text`, the link's
    own target text), or to a note that exists but is not the bot's to
    see (`outside`) -- counted, never named: vaultd sends nothing that
    identifies it, and there is nothing here to hold it either.
    """

    __tablename__ = "note_link"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    src_file_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("vault_file.id", ondelete="CASCADE"), nullable=False
    )
    dst_file_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("vault_file.id", ondelete="CASCADE")
    )
    unresolved_text: Mapped[str | None] = mapped_column(String)
    outside: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.text("false")
    )
    # V1 (anchor-vault-org-plan.md section 3.1): `link` for a body link,
    # else the typed property it came from. No unique key: the sync pass
    # rewrites the table as a multiset keyed on (src, target, type).
    type: Mapped[str] = mapped_column(
        String, nullable=False, default="link", server_default=sa.text("'link'")
    )

    __table_args__ = (
        CheckConstraint(
            "(dst_file_id is not null)::int + (unresolved_text is not null)::int"
            " + outside::int = 1",
            name="ck_note_link_one_target",
        ),
        CheckConstraint(
            "type in ('link', 'author', 'extends', 'opposes', 'answers')",
            name="ck_note_link_type",
        ),
        Index("ix_note_link_src_file_id", "src_file_id"),
        Index("ix_note_link_dst_file_id", "dst_file_id"),
    )


class LensVersion(Base):
    """One row per distinct state of the lens (plan section 5): a hash
    over the sorted `body_hash` list and the sorted lens-to-lens edges.
    Content-free; L2's `lens_round` will point at it."""

    __tablename__ = "lens_version"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hash: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    note_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LensRead(Base):
    """One call of a `lens` schema function (plan section 11): which
    function and how many rows it returned. Inserted by the function
    itself, as its owner, before it returns; read by /lens and the
    daily digest («Claude Code прочитал линзу: N раз»)."""

    __tablename__ = "lens_read"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    fn: Mapped[str] = mapped_column(String, nullable=False)
    rows: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (Index("ix_lens_read_at", "at"),)


class LensRound(Base):
    """One round of self-selection (anchor-lens-plan.md section 7; L2):
    which lens notes the selector picked for one weekly review, why,
    and what became of it.

    `outcome` is `grounded` (the review's proposals were rewritten to
    rest on the selection), `empty` (the selector found nothing that
    fits this week) or `fallback` (a selector or grounding call failed;
    the review kept its first-pass proposals). `selected_note_ids` are
    `lens_note` ids in the selector's order, after validation.
    `rationale` is the selector's `why`: model text written from the
    week's analysis, so it is derived from the conversations and only
    the user sees it (the card's «почему эти заметки?»). Neither the
    debug view nor `lens.rounds()` carries it.

    `weekly_review_id` is set once the review row exists (the round runs
    inside the analysis, before it is stored) and cascades with it; the
    version is SET NULL, never a reason to lose the round.

    **L5** (migration 3d3efa0cbc9a): `consumer` is `review` or `reflect`
    (the idle reflect's own round, app/core/idle/reflect_lens.py). A
    reflect round points at its `idle_run` through `idle_run_id`, SET
    NULL like `lens_garden_run.idle_run_id`: the round outlives idle
    pruning, because `rounds_since_used` is counted from rounds and they
    are the selection's audit trail. `ck_lens_round_link` keeps each
    consumer to its own link: a review round never names an idle run, a
    reflect round never a weekly review. A reflect round stores no
    rationale (the L5 spec's deviation 3: it would be written from the
    week, and no screen shows it).
    """

    __tablename__ = "lens_round"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    consumer: Mapped[str] = mapped_column(String, nullable=False)
    weekly_review_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("weekly_review.id", ondelete="CASCADE")
    )
    lens_version_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("lens_version.id", ondelete="SET NULL")
    )
    selected_note_ids: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, default=list, server_default=sa.text("'{}'")
    )
    rationale: Mapped[str | None] = mapped_column(String)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    idle_run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("idle_run.id", ondelete="SET NULL")
    )

    __table_args__ = (
        CheckConstraint("consumer in ('review', 'reflect')", name="ck_lens_round_consumer"),
        CheckConstraint(
            "outcome in ('grounded', 'empty', 'fallback')", name="ck_lens_round_outcome"
        ),
        CheckConstraint(
            "(consumer = 'review' and idle_run_id is null) "
            "or (consumer = 'reflect' and weekly_review_id is null)",
            name="ck_lens_round_link",
        ),
        Index("ix_lens_round_weekly_review_id", "weekly_review_id"),
        Index("ix_lens_round_idle_run_id", "idle_run_id"),
    )


class LensGardenRun(Base):
    """One run of the lens garden (anchor-lens-plan.md section 8; L3): a
    weekly idle job that looks for gaps in how the lens is organised.

    One row per local ISO week (`iso_week` is UNIQUE, `2026-W40`), so
    "not twice in a week" holds in the database as well as in the gate.
    Its own table, not a column on `idle_run`: gaps must outlive idle
    pruning (`idle_run_id` is SET NULL), and `idle_run.summary` may hold
    no text, while `findings` does -- the deterministic step's ids and
    scores, the clusters with the names the model gave them, and the
    unresolved link text out of lens notes. All of it lens-only.

    `sent_at`, `tg_message_id`, `sent_gap_ids` and `sent_reopened` are
    the run's one Telegram message (owner amendment (b) to the L3 spec):
    when it was sent, its id, the gaps it lists in order, and each one's
    `reopened` count at that moment -- so a tap re-renders the same
    message with the same numbering, counts and «снова» marks, even
    after a later run reopened one of its gaps. `sent_at` without a
    message id is a run marked sent with nothing to say.
    """

    __tablename__ = "lens_garden_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    idle_run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("idle_run.id", ondelete="SET NULL")
    )
    iso_week: Mapped[str] = mapped_column(String, nullable=False)
    lens_version_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("lens_version.id", ondelete="SET NULL")
    )
    findings: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    sent_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    tg_message_id: Mapped[int | None] = mapped_column(BigInteger)
    sent_gap_ids: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, default=list, server_default=sa.text("'{}'")
    )
    sent_reopened: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, default=list, server_default=sa.text("'{}'")
    )

    __table_args__ = (
        UniqueConstraint("iso_week", name="uq_lens_garden_run_iso_week"),
        CheckConstraint("iso_week ~ '^[0-9]{4}-W[0-9]{2}$'", name="ck_lens_garden_run_iso_week"),
        CheckConstraint(
            "tg_message_id is null or sent_at is not null", name="ck_lens_garden_run_sent"
        ),
    )


class LensGap(Base):
    """One gap the garden proposed (plan section 8; L3): a `link` between
    two lens notes, a `missing_note`, a `tension` between two notes, or a
    `bridge` between two clusters.

    `garden_run_id` is the run that last raised or reopened it (CASCADE).
    `note_ids` are `lens_note` ids, and `titles` their titles when the gap
    was raised. A `lens_note` id changes whenever its note's file does
    (moved, renamed, out of the lens and back), so a gap's notes are
    found by id, else by the stored title among notes made after the gap
    (app/core/lens_graph.py's `match_gap_notes`; `created_at` is the
    run's clock before it read the lens), and `note_ids` follow them in
    place; `titles` never change. `title` is the proposed note's title (missing_note) and
    `detail` the model's one sentence. All of it is lens-derived: the
    model saw lens titles, summaries and links only (L3 spec section 6),
    which is why `lens.gaps()` may show it to Claude Code.

    `signature` is a sha256 over the kind and the normalised titles
    (app/core/lens_graph.py); the partial unique index
    `ux_lens_gap_signature_live` refuses a second live gap with it, so
    only a `resolved` one may recur. `recheck` is the step-1 payload the
    next run tests (an edge, a title, a path). `status` moves open ->
    done | dismissed on a tap, open | done -> resolved on a recheck (or
    when a note is gone), and done -> open again (`reopened` + 1) when a
    done gap fails its recheck. `tg_message_id` is the message whose
    keyboard carries it.

    **L4** (the L4 spec sections 1 and 6, with the owner's amendment
    (b)): a tap on «исследовать» moves an open gap to `researched` and
    stamps `research_requested_at`, which is never cleared -- each gap
    is researched at most once. When its research finishes, the result
    goes out as its own Telegram message, whose id is
    `research_message_id` (the «в Inbox» and «не нужно» buttons are
    that message's). Adopting the results moves it to `done` (the next
    garden rechecks it); a research that found nothing, or results the
    user declined, move it back to `open`; a recheck PASS or GONE
    resolves it like an open gap.
    """

    __tablename__ = "lens_gap"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    garden_run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("lens_garden_run.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)
    note_ids: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, default=list, server_default=sa.text("'{}'")
    )
    titles: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, default=list, server_default=sa.text("'{}'")
    )
    title: Mapped[str | None] = mapped_column(String)
    detail: Mapped[str] = mapped_column(String, nullable=False)
    signature: Mapped[str] = mapped_column(String, nullable=False)
    recheck: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=sa.text("'{}'")
    )
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="open", server_default=sa.text("'open'")
    )
    reopened: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    tg_message_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    research_requested_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    research_message_id: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        CheckConstraint(
            "kind in ('link', 'missing_note', 'tension', 'bridge')", name="ck_lens_gap_kind"
        ),
        CheckConstraint(
            "status in ('open', 'done', 'dismissed', 'resolved', 'researched')",
            name="ck_lens_gap_status",
        ),
        CheckConstraint("char_length(title) <= 80", name="ck_lens_gap_title_len"),
        CheckConstraint("char_length(detail) <= 300", name="ck_lens_gap_detail_len"),
        CheckConstraint("signature ~ '^[0-9a-f]{64}$'", name="ck_lens_gap_signature"),
        CheckConstraint("reopened >= 0", name="ck_lens_gap_reopened"),
        CheckConstraint(
            "(status = 'resolved') = (resolved_at is not null)", name="ck_lens_gap_resolved_at"
        ),
        Index("ix_lens_gap_garden_run_id", "garden_run_id"),
        Index(
            "ux_lens_gap_signature_live",
            "signature",
            unique=True,
            postgresql_where=sa.text("status <> 'resolved'"),
        ),
    )


class EchoChangeset(Base):
    """One of Echo's own writes to the vault (lens L4; anchor-lens-plan.md
    sections 9 and 14.5, the L4 spec section 5): adopting a lens
    research writes one knowledge note into the inbox through vaultd's
    `PUT /v1/echo/inbox`, and this row is its ledger entry.

    No path, no name, no text, no hash -- ids and times only, like
    `claude_changeset`. `vault_ref` is vaultd's changeset id (minted by
    app/core/echo_write.py, which is the only writer of this table): the
    row is committed *before* the write, so a write whose answer was
    lost is replayed with the same id (vaultd answers `replayed`) rather
    than made twice; `confirmed_at` is set once vaultd has answered, and
    at most one unconfirmed row may exist per gap. `card_ids` are the
    `study_card` rows the note holds, which point back here once
    adopted. `undone_at` is set by `/lens undo`. The gap and the job are
    SET NULL, so the ledger outlives the garden. No debug view, as for
    `claude_changeset`: `/export` carries it, `/delete` truncates it,
    and vaultd's own undo store is wiped by `POST /v1/purge`.
    """

    __tablename__ = "echo_changeset"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    vault_ref: Mapped[str] = mapped_column(String, nullable=False)
    lens_gap_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("lens_gap.id", ondelete="SET NULL")
    )
    study_job_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("study_job.id", ondelete="SET NULL")
    )
    card_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), nullable=False, default=list, server_default=text("'{}'")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    undone_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    # L6a (docs/decisions.md): what the write was. `research` -- an
    # adopted research's inbox note (every row before L6a); `link` -- the
    # link sentence «применить» wrote into two lens notes; `note` -- a
    # garden draft written into the inbox. A link or note row points at
    # its draft (SET NULL: the ledger outlives the garden).
    purpose: Mapped[str] = mapped_column(
        String, nullable=False, default="research", server_default=sa_text("'research'")
    )
    lens_gap_draft_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("lens_gap_draft.id", ondelete="SET NULL")
    )

    __table_args__ = (
        CheckConstraint(
            "purpose in ('research', 'link', 'note')", name="ck_echo_changeset_purpose"
        ),
        UniqueConstraint("vault_ref", name="uq_echo_changeset_vault_ref"),
        # vaultd's own changeset id rule (vaultd/vaultd/api.py).
        CheckConstraint("vault_ref ~ '^[A-Za-z0-9_-]{1,64}$'", name="ck_echo_changeset_vault_ref"),
        CheckConstraint(
            "undone_at is null or confirmed_at is not null", name="ck_echo_changeset_undone"
        ),
        Index(
            "ux_echo_changeset_open_gap",
            "lens_gap_id",
            unique=True,
            postgresql_where=text("confirmed_at is null"),
        ),
    )


class LensGapDraft(Base):
    """What the garden made for one gap on a tap (L6a, docs/decisions.md):
    the line «применить» would write into two lens notes (`kind='link'`),
    or a note «набросать» drafted for a missing one (`kind='note'`).

    **This holds model text made from lens notes.** `text` is the line or
    the draft, kept only while it can still be written: from `ready`
    (the job stored it) through `writing` (claimed by the confirm tap, so
    a lost answer can be replayed with the same text), and cleared once
    the draft is written, declined, expired or stale (a CHECK pins it).
    `note_ids` are the `lens_note` rows the job read and `note_shas`
    the `vault_file.disk_sha256` of each when the draft was made: the
    version Echo read, which vaultd's compare-and-swap checks again at
    the write. `message_id` is the Telegram card with «Да, записать».
    `status`: queued -> ready | failed (with `error_code`) | stale; ready
    -> writing -> written; ready -> declined | expired | stale. At most
    one live (queued, ready or writing) draft per gap. CASCADE with the
    gap: the garden dies with the lens. No debug view: it holds text.
    `/export` carries it and `/delete` truncates it.
    """

    __tablename__ = "lens_gap_draft"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    gap_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("lens_gap.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="queued", server_default=sa_text("'queued'")
    )
    text: Mapped[str | None] = mapped_column(String)
    note_ids: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), nullable=False, default=list, server_default=sa_text("'{}'")
    )
    note_shas: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, default=list, server_default=sa_text("'{}'")
    )
    error_code: Mapped[str | None] = mapped_column(String)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    offered_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("kind in ('link', 'note')", name="ck_lens_gap_draft_kind"),
        CheckConstraint(
            "status in ('queued', 'ready', 'writing', 'written', 'declined', 'failed', "
            "'expired', 'stale')",
            name="ck_lens_gap_draft_status",
        ),
        CheckConstraint(
            "(status in ('ready', 'writing')) = (text is not null)", name="ck_lens_gap_draft_text"
        ),
        CheckConstraint("char_length(text) <= 6000", name="ck_lens_gap_draft_text_len"),
        CheckConstraint(
            "cardinality(note_ids) = cardinality(note_shas)", name="ck_lens_gap_draft_shas"
        ),
        CheckConstraint(
            "error_code ~ '^[a-z][a-z_]{0,39}$'", name="ck_lens_gap_draft_error_code"
        ),
        Index("ix_lens_gap_draft_gap_id", "gap_id"),
        Index(
            "ux_lens_gap_draft_live",
            "gap_id",
            unique=True,
            postgresql_where=sa_text("status in ('queued', 'ready', 'writing')"),
        ),
    )

class BoardPair(Base):
    """One tracked pair between a card on one of the user's task boards
    and a planner task (app/planner/board_sync.py, app/planner/board_job.py).

    **This is user content.** `title` is the card's text and the task's
    title as last synced, so the row carries a task title from both the
    vault and the planner: `/export` includes the table, `/delete`
    truncates it, nothing logs a column of it, and there is no debug view
    (`board` is a file name the user chose, `title` their own words).

    `board` is the board's file name as vaultd reports it, `block_id` the
    card's block id there, `task_id` the planner's id; `title`, `done` and
    `due` are the snapshot the next pass compares both sides against.
    `status` is `ok`, or `held` while a field of the pair cannot be carried
    (a title that cannot be a card, a due date that is not a date). `deps`
    is the snapshot of the card's dependencies: the sorted planner task ids
    its `after:` line and the task's `blockedBy` last agreed on (null until
    the first pass that compared them). `deps_card` is null while the
    card's line shows `deps`; when the line could not be written, the
    task ids it resolved to as last read, so its own changes are read
    against that (app/planner/board_sync.py, "Dependencies"). `state` is
    the task's state as last synced (`planned`, `wip`, `done`: the card's
    lane by role, app/planner/board_sync.py, "Lanes by role"), null until
    a pass compared states; `done` is kept in step with it. `lane` is the
    name of the planner column the task sat in when both sides last agreed
    (the board's lane of that name, when it has one: "Collection per board
    and columns by name"), null until a pass compared columns by name; a
    lane name is the user's own words like `title`. Written only
    by app/planner/board_job.py, after the board write succeeded.
    """

    __tablename__ = "board_pair"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    board: Mapped[str] = mapped_column(String, nullable=False)
    block_id: Mapped[str] = mapped_column(String, nullable=False)
    task_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    done: Mapped[bool] = mapped_column(Boolean, nullable=False)
    due: Mapped[datetime.date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String, nullable=False, server_default=text("'ok'"))
    deps: Mapped[list | None] = mapped_column(JSONB)
    deps_card: Mapped[list | None] = mapped_column(JSONB)
    state: Mapped[str | None] = mapped_column(String)
    lane: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("board", "block_id", name="uq_board_pair_block"),
        UniqueConstraint("board", "task_id", name="uq_board_pair_task"),
        # The plugin's block ids (vaultd/vaultd/boards.py's `_BLOCK_ID_RE`).
        CheckConstraint("block_id ~ '^[A-Za-z0-9-]{1,64}$'", name="ck_board_pair_block_id"),
        CheckConstraint("status in ('ok', 'held')", name="ck_board_pair_status"),
        CheckConstraint("state in ('planned', 'wip', 'done')", name="ck_board_pair_state"),
    )


class BoardSubPair(Base):
    """One tracked pair between a subtask inside a board card and a planner
    subtask (app/planner/board_sync.py, "Subtasks").

    **User content**, like `board_pair`: `title` is the subtask's text as
    last synced. `/export` includes it, `/delete` truncates it, nothing logs
    a column of it, no debug view.

    `board` and `block_id` (the subtask's block id, unique on the board
    with the cards' ones) name it; `card_block_id` is the card it sits in,
    `parent_block_id` the subtask it sits under (null: right under the
    card), `task_id` the planner subtask. `title`, `done`, `due` are the
    snapshot. `status` is `ok`, `held` (a field cannot be carried) or
    `detached`: the subtask left the card while the planner kept it, and
    since the bot never deletes a planner task the pair is let go of
    instead -- kept so no pass adds it back, dropped once the planner
    subtask is gone too.
    """

    __tablename__ = "board_sub_pair"

    board: Mapped[str] = mapped_column(String, primary_key=True)
    block_id: Mapped[str] = mapped_column(String, primary_key=True)
    card_block_id: Mapped[str] = mapped_column(String, nullable=False)
    task_id: Mapped[str] = mapped_column(String, nullable=False)
    parent_block_id: Mapped[str | None] = mapped_column(String)
    title: Mapped[str] = mapped_column(String, nullable=False)
    done: Mapped[bool] = mapped_column(Boolean, nullable=False)
    due: Mapped[datetime.date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String, nullable=False, server_default=text("'ok'"))
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("board", "task_id", name="uq_board_sub_pair_task"),
        CheckConstraint("block_id ~ '^[A-Za-z0-9-]{1,64}$'", name="ck_board_sub_pair_block_id"),
        CheckConstraint("status in ('ok', 'held', 'detached')", name="ck_board_sub_pair_status"),
    )


class BoardSyncRun(Base):
    """One board's outcome in one board-sync pass, or (`board` null) the
    outcome of a pass that never reached a board. Counts and codes only:
    no title, no card text. `/boards` shows the newest per board and the
    daily digest sums the last day's conflicts and skipped titles; each
    pass deletes rows older than RUNS_KEEP_DAYS (app/planner/board_job.py).

    `board` is still the user's file name, so `/export` includes the table,
    `/delete` truncates it, and there is no debug view.
    """

    __tablename__ = "board_sync_run"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    board: Mapped[str | None] = mapped_column(String)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    cards_added: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    cards_changed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    cards_tagged: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    cards_removed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    tasks_created: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    tasks_changed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    tasks_untagged: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    paired: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    conflicts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    waiting: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    held: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    subs_added: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    subs_changed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    subs_removed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    subs_created: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    subs_detached: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    deps_changed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    subs_paired: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    states_changed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    states_held: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    tasks_moved: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    collections_created: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))

    __table_args__ = (
        CheckConstraint(
            "outcome in ('ok', 'changed', 'busy', 'unavailable', 'refused', 'planner_unavailable',"
            " 'no_boards', 'missing', 'not_board')",
            name="ck_board_sync_run_outcome",
        ),
        Index("ix_board_sync_run_at", "at"),
    )


class CodeWindow(Base):
    """One code window (anchor-code-window-plan.md section 4.2, CW1): a
    stretch of time, opened by the user from Telegram, during which
    Claude Code may list and read vault notes over HTTPS.

    `pending` is a card waiting for «Открыть» (no times but
    `created_at`); `open` has `opened_at` and `expires_at`; `closed` has
    `closed_at` and `closed_reason` (`expired`, `off`, `replaced` or
    `delete`). At most one row is `open` (`ux_code_window_open`). A row
    past `expires_at` is closed for every reader, and marked so lazily
    by whoever notices (app/vault/code_access.py).

    `roots` holds the folders the user typed into Telegram, already in
    `message`; never a note's path, title or text. Written and read
    only by app/vault/code_access.py."""

    __tablename__ = "code_window"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    roots: Mapped[list] = mapped_column(JSONB, nullable=False)
    ttl_s: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    opened_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))
    closed_reason: Mapped[str | None] = mapped_column(String)
    notified_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("status in ('pending', 'open', 'closed')", name="ck_code_window_status"),
        CheckConstraint(
            "closed_reason is null or closed_reason in ('expired', 'off', 'replaced', 'delete')",
            name="ck_code_window_closed_reason",
        ),
        CheckConstraint("ttl_s in (3600, 21600, 86400)", name="ck_code_window_ttl"),
        CheckConstraint(
            "jsonb_typeof(roots) = 'array' and jsonb_array_length(roots) <= 8",
            name="ck_code_window_roots",
        ),
        CheckConstraint(
            "(status = 'pending') = (opened_at is null) and (opened_at is null) = (expires_at is null)",
            name="ck_code_window_opened",
        ),
        CheckConstraint(
            "(status = 'closed') = (closed_at is not null)"
            " and (closed_at is null) = (closed_reason is null)",
            name="ck_code_window_closed",
        ),
        Index("ux_code_window_open", "status", unique=True, postgresql_where=text("status = 'open'")),
    )


class CodeRead(Base):
    """One successful read through a code window (plan section 4.2):
    `route` is `tree` or `file`, `files` the entry count (tree) or 1
    (file), `bytes` the size of the answer relayed. Counts only -- never
    a path, a root or text. Read by `/vault code` and the daily digest
    («Claude Code читал vault: N файлов, M запросов»)."""

    __tablename__ = "code_read"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    window_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("code_window.id", ondelete="CASCADE"), nullable=False
    )
    at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    route: Mapped[str] = mapped_column(String, nullable=False)
    files: Mapped[int] = mapped_column(Integer, nullable=False)
    bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        CheckConstraint("route in ('tree', 'file')", name="ck_code_read_route"),
        CheckConstraint("files >= 0 and bytes >= 0", name="ck_code_read_counts"),
        Index("ix_code_read_at", "at"),
        Index("ix_code_read_window_id", "window_id"),
    )
