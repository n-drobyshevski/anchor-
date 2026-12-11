"""/export (phase-2 plan sections 11 and 14).

The export's job is to be an accurate record, so the tests care about
two things beyond "it has rows": that the numbers survive the round trip
exactly, and that nothing about it reaches a log.
"""

from __future__ import annotations

import datetime
import decimal
import json
import logging

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Update
from sqlalchemy import select

from app.config import Settings
from app.core import export
from app.db import models
from app.db.models import (
    Checkin,
    Journal,
    Memory,
    Message,
    NotebookEntry,
    Proposal,
    Scene,
    SpendLedger,
    StateChange,
    TelegramUpdate,
    UserState,
)
from app.tg import data as data_ui
from app.tg.router import build_router
from conftest import FakeLLMProvider, FakeSession

pytestmark = pytest.mark.asyncio

CHAT_ID = 555
TIMEZONE = "Europe/Paris"
SECRET_TEXT = "пользователь живёт в Лилле"
NOTE_CHUNK_TEXT = "Бегаю по утрам в парке."
KNOWLEDGE_CHUNK_TEXT = "Hyperstition: fictions that make themselves real."


def _command_update(update_id: int, text: str) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 0,
            "chat": {"id": CHAT_ID, "type": "private"},
            "from": {"id": CHAT_ID, "is_bot": False, "first_name": "Test"},
            "text": text,
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text)}],
        },
    }


def _build_dp(sessionmaker):
    fake = FakeSession()
    bot = Bot(token="123456:TESTTOKEN", session=fake)
    dp = Dispatcher()
    dp.include_router(build_router(sessionmaker, Settings(), FakeLLMProvider(), FakeLLMProvider()))
    return dp, bot, fake


async def _seed_everything(sessionmaker, *extra_update_ids: int) -> None:
    """One row in each of the nine exported tables.

    `extra_update_ids` are queue rows for updates a test will feed
    afterwards -- message.update_id is a foreign key into
    telegram_update, so a command handler storing its own reply needs
    its row to exist first, exactly as the real webhook path guarantees.
    """
    now = datetime.datetime.now(datetime.timezone.utc)
    today = datetime.date.today()
    async with sessionmaker() as session:
        session.add(UserState(id=1, chat_id=CHAT_ID, timezone=TIMEZONE, streak=3))
        await session.commit()
        session.add(TelegramUpdate(update_id=1, payload={"update_id": 1}))
        for update_id in extra_update_ids:
            session.add(TelegramUpdate(update_id=update_id, payload={}))
        await session.commit()
        scene = Scene(started_at=now, ended_at=now, summary="Говорили про отчёт.")
        session.add(scene)
        await session.commit()
        await session.refresh(scene)
        session.add_all(
            [
                Message(
                    role="user", content=SECRET_TEXT, ooc=False, kind="chat",
                    update_id=1, scene_id=scene.id,
                    usd_cost=decimal.Decimal("0.000108"),
                ),
                Memory(kind="identity", text=SECRET_TEXT, source="user"),
                # 5b.
                NotebookEntry(kind="observation", text=SECRET_TEXT, source="anchor"),
                Checkin(local_date=today, day_rating=4, due_result="partial", note="устал"),
                Proposal(field="due_action", value="сдать отчёт", reason="договорились"),
                Journal(local_date=today, text="Поговорили про отчёт."),
                StateChange(field="intensity", old_value="3", new_value="4", source="command"),
                SpendLedger(
                    local_date=today, category="chat", usd_cost=decimal.Decimal("0.000108")
                ),
                # 3a and H2. Both reached /export only in 4a, when the
                # coverage test at the bottom of this file found them
                # missing.
                models.Outbound(
                    kind="morning",
                    local_date=today,
                    bucket=0,
                    planned_for=now,
                    status="sent",
                    sent_at=now,
                ),
                models.SafetyEvent(
                    local_date=today, kind="welfare", outcome="ok", model="fake-safety"
                ),
                models.WelfareShadow(
                    local_date=today,
                    primary_outcome="timeout",
                    primary_ms=8000,
                    shadow_model="fake-decider",
                    shadow_outcome="ok",
                    shadow_level="scene",
                    shadow_confidence=0.7,
                    shadow_p_real=0.2,
                    shadow_ms=150,
                ),
            ]
        )
        await session.commit()

    # 4a. Added in a second flush because study_clip and study_card need
    # the ids of the rows above them.
    async with sessionmaker() as session:
        job = models.StudyJob(kind="read", local_date=today, status="done")
        session.add(job)
        await session.flush()
        clip = models.StudyClip(
            job_id=job.id,
            url="https://example.com/sleep",
            domain="example.com",
            title="Как высыпаться",
            text="Ложитесь спать в одно и то же время каждый день.",
            http_status=200,
        )
        session.add(clip)
        await session.flush()
        session.add(
            models.StudyCard(
                job_id=job.id,
                clip_id=clip.id,
                kind="technique",
                text="Ложиться в одно и то же время.",
                quote="Ложитесь спать в одно и то же время каждый день.",
                source_url="https://example.com/sleep",
                risk_model="low",
                risk_rules="low",
                risk_final="low",
            )
        )
        await session.commit()

    # 5c. A second flush for the same reason as study_card above --
    # checkin_order_result needs both a checkin and a standing_order id.
    async with sessionmaker() as session:
        checkin_row = (await session.execute(select(Checkin))).scalars().one()
        order = models.StandingOrder(
            text="пить воду по утрам", cadence="daily", status="active", source="user"
        )
        session.add(order)
        await session.flush()
        session.add(
            models.CheckinOrderResult(checkin_id=checkin_row.id, order_id=order.id, result="no")
        )
        # Phase 5: an open debt.
        session.add(models.Obligation(text="прислать отчёт", kind="promised", source="user"))
        await session.commit()

    # 5d. A third flush -- weekly_review needs its id before
    # review_proposal, which needs its own before persona_amendment.
    async with sessionmaker() as session:
        review = models.WeeklyReview(
            week_start=today,
            analysis={"wins": [], "misses": [], "patterns": [], "intentions": [], "proposals": []},
        )
        session.add(review)
        await session.flush()
        proposal = models.ReviewProposal(
            review_id=review.id, kind="persona_note", text="меньше вопросов утром"
        )
        session.add(proposal)
        await session.flush()
        session.add(
            models.PersonaAmendment(
                text="меньше вопросов утром",
                status="trial",
                proposal_id=proposal.id,
                persona_sha="deadbeef",
            )
        )
        await session.commit()

    # 6a. A fourth flush -- idle_change needs idle_run's id.
    async with sessionmaker() as session:
        run = models.IdleRun(kind="backfill", local_date=today, status="done", reversible=True)
        session.add(run)
        await session.flush()
        session.add(
            models.IdleChange(
                run_id=run.id, table_name="memory", row_id=1, op="insert", after={"id": 1}
            )
        )
        session.add(models.BriefNote(local_date=today, notes=["сон"]))
        topic = models.InterestTopic(text="сон", packet="ref")
        session.add(topic)
        await session.flush()
        batch = models.InterestSuggestBatch(local_date=today, status="done")
        session.add(batch)
        await session.flush()
        session.add(
            models.InterestSuggestion(
                batch_id=batch.id,
                position=1,
                text="бессонница",
                packet="forums",
                why="рядом с темой про сон",
                status="added",
                topic_id=topic.id,
            )
        )
        session.add(models.PacketSite(packet="forums", domain="forum.example", action="add"))
        site_run = models.SiteSuggest(packet="forums", status="done", local_date=today)
        session.add(site_run)
        await session.flush()
        session.add(
            models.PacketCandidate(
                packet="forums",
                domain="board.example",
                origin="suggested",
                why="форум по теме",
                suggest_id=site_run.id,
            )
        )
        await session.commit()

    # P2. planner_credential is deliberately not seeded here -- it is
    # not in EXPORTED_MODELS (see NOT_EXPORTED below) and this function
    # exists to cover exported tables only.
    async with sessionmaker() as session:
        session.add(
            models.PlannerSnapshot(id=1, fetched_at=now, payload={"events": [], "tasks": []})
        )
        session.add(models.PlannerAction(kind="create_task", payload={"title": "x"}))
        await session.commit()

    # 8a: the two exported vault tables, plus the two omitted ones so the
    # omission is tested against rows that exist.
    async with sessionmaker() as session:
        hold = models.VaultHold(
            kind="rule",
            payload={"file_id": 1, "kind": "rule", "text": "не звонить после десяти", "supersedes_id": None},
        )
        session.add(hold)
        await session.flush()
        session.add(
            models.VaultFile(
                path="Anchor/Memory/0001-abcdef.md", role="fact", state="held", hold_id=hold.id
            )
        )
        note = models.VaultFile(path="Бег.md", role="note", note_class="personal")
        library = models.VaultFile(path="Library/CCRU.md", role="note", note_class="knowledge")
        session.add_all([note, library])
        await session.flush()
        session.add(models.NoteChunkPersonal(file_id=note.id, ord=0, heading="Бег", text=NOTE_CHUNK_TEXT))
        session.add(
            models.NoteChunkKnowledge(file_id=library.id, ord=0, heading="CCRU", text=KNOWLEDGE_CHUNK_TEXT)
        )
        session.add(models.VaultStatus(id=1, last_ok_at=now))
        await session.commit()

    # W2b: claude_changeset needs a live oauth_connection's id.
    async with sessionmaker() as session:
        connection = models.OauthConnection(
            client_id="claude-ai", created_at=now, expires_at=now + datetime.timedelta(days=30)
        )
        session.add(connection)
        await session.flush()
        session.add(
            models.ClaudeChangeset(
                connection_id=connection.id,
                vault_ref="chg_export_test",
                kind="write",
                files=1,
                bytes=42,
                created_at=now,
                last_write_at=now,
            )
        )
        session.add(models.ClaudeWriteLimit(name="creates_per_day", value=5, updated_at=now))
        session.add(
            models.LlmModelOverride(
                role="persona", model="openai/gpt-4.1-nano", price_in=0.1, price_out=0.4
            )
        )
        # R2: a fact held for the confirmation card.
        session.add(models.MemoryCandidate(kind="preference", text=SECRET_TEXT, confidence=0.9))
        # R3: a drafted skill.
        session.add(models.SkillDraft(text=SECRET_TEXT))
        await session.commit()

    # L4: one of Echo's inbox writes (its gap and job are SET NULL, so
    # the row stands alone here).
    async with sessionmaker() as session:
        session.add(
            models.EchoChangeset(vault_ref="echo_export_test", card_ids=[1], created_at=now, confirmed_at=now)
        )
        await session.commit()

    # L6a: a declined «применить» draft (its gap, not exported, is seeded
    # only for the foreign key; a declined draft keeps no text).
    async with sessionmaker() as session:
        version = models.LensVersion(hash="e" * 64, note_count=2)
        session.add(version)
        await session.flush()
        garden = models.LensGardenRun(iso_week="2026-W40", lens_version_id=version.id, findings={})
        session.add(garden)
        await session.flush()
        gap = models.LensGap(
            garden_run_id=garden.id, kind="link", note_ids=[1, 2], titles=["A", "B"],
            detail="", signature="1" * 64,
        )
        session.add(gap)
        await session.flush()
        session.add(
            models.LensGapDraft(
                gap_id=gap.id, kind="link", status="declined", note_ids=[1, 2],
                note_shas=["a" * 64, "b" * 64], created_at=now, decided_at=now,
            )
        )
        await session.commit()

    # Board sync: one tracked pair and one pass.
    async with sessionmaker() as session:
        session.add(
            models.BoardPair(
                board="Work tasks.md", block_id="abcd1234", task_id="t1", title="Отчёт",
                done=False, created_at=now, updated_at=now,
            )
        )
        session.add(models.BoardSyncRun(at=now, board="Work tasks.md", outcome="ok", conflicts=1))
        session.add(
            models.BoardSubPair(
                board="Work tasks.md", block_id="sub12345", card_block_id="abcd1234", task_id="s1",
                title="Пункт", done=False, created_at=now, updated_at=now,
            )
        )
        await session.commit()


# --- contents ---


async def test_export_contains_every_exported_table_with_rows(sessionmaker, clock):
    await _seed_everything(sessionmaker)
    async with sessionmaker() as session:
        payload = await export.build_export(session, clock)

    expected = {m.__tablename__ for m in export.EXPORTED_MODELS}
    assert set(payload["tables"]) == expected
    for name, rows in payload["tables"].items():
        assert rows, f"{name} exported empty despite being seeded"


async def test_export_omits_the_plumbing_tables(sessionmaker, clock):
    """telegram_update, job and pending_memory are transport and queue;
    their only real content is message text `messages` already carries.
    8a adds vault_chunk (a copy of the user's own notes, which live in
    their vault) and vault_status (timestamps); 8e splits the chunks
    into note_chunk_personal and note_chunk_knowledge."""
    await _seed_everything(sessionmaker)
    async with sessionmaker() as session:
        payload = await export.build_export(session, clock)

    for name in (
        "telegram_update", "job", "pending_memory", "persona_version",
        "note_chunk_personal", "note_chunk_knowledge", "vault_status",
    ):
        assert name not in payload["tables"]
    dumped = json.dumps(payload, default=str, ensure_ascii=False)
    assert NOTE_CHUNK_TEXT not in dumped
    assert KNOWLEDGE_CHUNK_TEXT not in dumped
    # vault_file is exported with its class.
    classes = {row["path"]: row["note_class"] for row in payload["tables"]["vault_file"]}
    assert classes["Library/CCRU.md"] == "knowledge"


async def test_the_bytes_are_valid_json_and_round_trip(sessionmaker, clock):
    await _seed_everything(sessionmaker)
    async with sessionmaker() as session:
        payload = await export.build_export(session, clock)

    parsed = json.loads(export.to_bytes(payload).decode("utf-8"))
    assert set(parsed["tables"]) == set(payload["tables"])
    assert parsed["tables"]["memory"][0]["text"] == SECRET_TEXT


async def test_money_survives_exactly_as_a_string(sessionmaker, clock):
    """usd_cost is Numeric(10, 6). Through a float it would quietly stop
    being the number that was stored."""
    await _seed_everything(sessionmaker)
    async with sessionmaker() as session:
        payload = await export.build_export(session, clock)
    parsed = json.loads(export.to_bytes(payload).decode("utf-8"))

    value = parsed["tables"]["spend_ledger"][0]["usd_cost"]
    assert isinstance(value, str)
    assert decimal.Decimal(value) == decimal.Decimal("0.000108")


async def test_datetimes_and_dates_are_iso(sessionmaker, clock):
    await _seed_everything(sessionmaker)
    async with sessionmaker() as session:
        payload = await export.build_export(session, clock)
    parsed = json.loads(export.to_bytes(payload).decode("utf-8"))

    created = parsed["tables"]["memory"][0]["created_at"]
    assert "T" in created
    datetime.datetime.fromisoformat(created)  # raises if it is not ISO-8601

    local_date = parsed["tables"]["journal"][0]["local_date"]
    assert datetime.date.fromisoformat(local_date) == datetime.date.today()


async def test_cyrillic_is_readable_not_escaped(sessionmaker, clock):
    """The file is meant to be opened and read, not only re-imported."""
    await _seed_everything(sessionmaker)
    async with sessionmaker() as session:
        payload = await export.build_export(session, clock)

    raw = export.to_bytes(payload).decode("utf-8")
    assert SECRET_TEXT in raw
    assert "\\u0436" not in raw


async def test_an_empty_database_still_exports_every_table(sessionmaker, clock):
    async with sessionmaker() as session:
        payload = await export.build_export(session, clock)

    assert set(payload["tables"]) == {m.__tablename__ for m in export.EXPORTED_MODELS}
    assert all(rows == [] for rows in payload["tables"].values())


async def test_filename_uses_the_local_date(clock):
    expected = datetime.datetime.now(
        __import__("zoneinfo").ZoneInfo(TIMEZONE)
    ).strftime("%Y%m%d")
    assert export.export_filename(clock, TIMEZONE) == f"anchor-export-{expected}.json"


# --- the command ---


async def test_the_command_sends_a_document_with_the_right_name(sessionmaker):
    await _seed_everything(sessionmaker, 2)
    dp, bot, fake = _build_dp(sessionmaker)

    await dp.feed_update(
        bot, Update.model_validate(_command_update(2, "/export"), context={"bot": bot})
    )

    assert len(fake.documents) == 1
    sent = fake.documents[0]
    assert sent.document.filename.startswith("anchor-export-")
    assert sent.document.filename.endswith(".json")
    # parse_mode is explicitly None: everything this bot sends is plain text.
    assert sent.parse_mode is None

    parsed = json.loads(sent.document.data.decode("utf-8"))
    assert parsed["tables"]["memory"][0]["text"] == SECRET_TEXT


async def test_a_replayed_export_sends_one_document(sessionmaker):
    await _seed_everything(sessionmaker, 2)
    dp, bot, fake = _build_dp(sessionmaker)

    for _ in range(2):
        await dp.feed_update(
            bot, Update.model_validate(_command_update(2, "/export"), context={"bot": bot})
        )

    assert len(fake.documents) == 1


async def test_export_logs_no_contents(sessionmaker, caplog):
    """Plan section 11: "Never logs contents". Sizes and counts only."""
    await _seed_everything(sessionmaker, 2)
    dp, bot, fake = _build_dp(sessionmaker)

    with caplog.at_level(logging.DEBUG):
        await dp.feed_update(
            bot, Update.model_validate(_command_update(2, "/export"), context={"bot": bot})
        )

    blob = "\n".join(
        [r.getMessage() for r in caplog.records]
        + [str(v) for r in caplog.records for v in vars(r).values()]
    )
    assert SECRET_TEXT not in blob
    assert "Лилл" not in blob
    assert "устал" not in blob


async def test_an_oversized_export_explains_instead_of_failing(sessionmaker):
    """Without the guard the failure is an opaque Telegram API error."""
    await _seed_everything(sessionmaker, 2)
    dp, bot, fake = _build_dp(sessionmaker)

    original = data_ui.DOCUMENT_LIMIT
    data_ui.DOCUMENT_LIMIT = 10
    try:
        await dp.feed_update(
            bot, Update.model_validate(_command_update(2, "/export"), context={"bot": bot})
        )
    finally:
        data_ui.DOCUMENT_LIMIT = original

    assert fake.documents == []
    assert fake.sent[-1].text.startswith("Слишком много данных")


# --- coverage ---

# Tables deliberately left out of /export, each with the reason. A new
# table must be added to EXPORTED_MODELS or named here; there is no
# third option, and that is the whole point of the test below.
NOT_EXPORTED = {
    "telegram_update": "transport: Telegram's own envelope around text `messages` carries",
    "job": "queue plumbing; payloads reference rows that are exported",
    "pending_memory": "unclassified /remember text, exported once it becomes a memory",
    "persona_version": "a hash of a file in this repo, not user data",
    # Web-chat plan track 1 (app/db/models.py's WebSession). Holds only
    # sha256(token) and timestamps -- a login credential's fingerprint,
    # not conversation content -- and /export handing back a still-valid
    # session's hash would be a second way to leak the very credential
    # the design goes out of its way never to store in plaintext
    # (app/web/auth.py, track 2). purge.py still wipes it: "delete all
    # my data" and "give me all my data" are not the same promise.
    "web_session": "a session credential's hash, not conversation content",
    # Web-chat plan track 2 (app/db/models.py's WebUpdate, added when the
    # migration was reworked to avoid an ALTER on telegram_update). No
    # content: only the client_key idempotency marker for a browser-
    # originated update. purge.py still wipes it, same reasoning as
    # web_session above.
    "web_update": "an idempotency marker for a browser update, not conversation content",
    # 6a.
    "backup_log": "ciphertext object keys and sizes, not user data (plan section 3)",
    "heartbeat_state": "operational liveness marker, not user data",
    "planner_credential": "live OAuth tokens; never exported (design review section 3.2)",
    "access_grant": "token hashes and grant bookkeeping, not user data",
    # Claude access (connector plan section 7).
    "oauth_connection": "credentials and approval plumbing; hashes only, no content",
    "oauth_request": "credentials and approval plumbing; hashes only, no content",
    "oauth_token": "credentials and approval plumbing; hashes only, no content",
    # C3 (connector plan section 9): a derived, content-free daily
    # counter (a date and a count), not user-authored data -- omitted
    # like the other derived tables just below, rather than exported.
    "claude_library_read": "a derived daily read counter, no query or chunk text",
    # 8a (phase-8 plan section 6).
    # 8e (8e plan section 5): vault_chunk split by class, same reason.
    "note_chunk_personal": "a derived copy of the user's own personal notes, rebuildable from the vault",
    "note_chunk_knowledge": "a derived copy of the user's own library notes, rebuildable from the vault",
    "vault_status": "operational timestamps, no content",
    # L1 (anchor-lens-plan.md section 5): derived from the vault, like
    # the chunk tables, or content-free counters.
    "lens_note": "a derived whole copy of the user's own lens notes, rebuildable from the vault",
    "note_link": "the links between the user's own notes, rebuildable from the vault",
    "lens_version": "hashes and counts of the lens, no content",
    "lens_read": "a derived log of Claude Code's lens reads: a function name and a row count",
    # L2 (plan section 7): which lens notes a review drew on, and the
    # selector's why. The exported review_proposal rows carry the round
    # id and the note ids each proposal rests on.
    "lens_round": "a derived record of which lens notes a review drew on, and the selector's why",
    # L3 (plan section 8): the garden's derived proposals about the lens,
    # already in the vault as the Anchor/Reports note.
    "lens_garden_run": "a derived weekly run of the lens garden: ids, scores and clusters",
    "lens_gap": "derived proposals about how the lens is organised, also in the vault's report",
    # CW1 (anchor-code-window-plan.md section 4.2): left out like lens_read.
    "code_window": "the code window's bookkeeping: times, a lifetime and folders already in `message`",
    "code_read": "a derived log of Claude Code's vault reads: a route and counts",
    # The Claude subscription route (app/llm/claude_sub.py).
    "subscription_rate_limit": "the subscription's limits as last reported: numbers and times, no content",
}


async def test_every_table_is_either_exported_or_deliberately_omitted():
    """The same pressure tests/test_delete.py puts on purge.py.

    Without this, EXPORTED_MODELS was only ever checked against itself:
    a new table added to models.py would be silently missing from
    /export, and the two tests above would still pass because both
    derive their expectation from EXPORTED_MODELS. That is a data-control
    promise failing quietly, which is the one way it must not fail.
    """
    exported = {m.__tablename__ for m in export.EXPORTED_MODELS}
    unaccounted = set(models.Base.metadata.tables) - exported - set(NOT_EXPORTED)
    assert not unaccounted, (
        "new table(s) in models.py are neither exported nor listed in "
        f"NOT_EXPORTED: {sorted(unaccounted)}"
    )


async def test_the_omission_list_does_not_name_a_table_that_is_exported():
    """Guards the guard: a stale NOT_EXPORTED entry would hide a real gap."""
    exported = {m.__tablename__ for m in export.EXPORTED_MODELS}
    assert not (exported & set(NOT_EXPORTED))
    assert set(NOT_EXPORTED) <= set(models.Base.metadata.tables)


async def test_claude_changeset_export_has_no_text_or_path_columns():
    """W2b: /export's claude_changeset carries ids, counts and times
    only -- no path, no text. Checked against the mapped columns
    directly (a stronger, name-based guard than "the seeded row looks
    fine"), so a future column named after a path or free text is
    caught here rather than only by someone reading the row by eye."""
    from app.db.models import ClaudeChangeset

    names = set(ClaudeChangeset.__table__.columns.keys())
    assert names == {
        "id", "connection_id", "vault_ref", "kind", "files", "bytes",
        "refused", "created", "renamed", "folders", "moves",
        "created_at", "last_write_at", "undone_at",
    }
    assert not any("path" in n or "text" in n for n in names)


async def test_echo_changeset_export_has_no_text_path_or_hash_columns():
    """L4 (the L4 spec section 6): Echo's inbox ledger carries ids and
    times only -- no note name, path, text or hash."""
    from app.db.models import EchoChangeset

    names = set(EchoChangeset.__table__.columns.keys())
    assert names == {
        "id", "vault_ref", "lens_gap_id", "study_job_id", "card_ids",
        "created_at", "confirmed_at", "undone_at",
        # L6a: what the write was, and the draft behind a link line.
        "purpose", "lens_gap_draft_id",
    }
    assert not any(part in n for n in names for part in ("path", "text", "name", "sha", "url"))
