"""The `anchor_debug` role sees operational metadata, never conversation text.

Migration 9e4b2c7a1f05 gives Claude Code a way to debug production
without reading the dialogs: content-free views in the `debug` schema
and a role that can read them and nothing else. The role boundary is
the part that must hold even if every client-side guard is bypassed,
so it is asserted here in SQL.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.db.models import (
    Message,
    NoteChunkKnowledge,
    NoteChunkPersonal,
    VaultFile,
    VaultHold,
    VaultStatus,
)

# Free-text columns: what a user wrote, what the model wrote, or what was
# derived from either. None may appear as a column of any debug view.
CONTENT_COLUMNS = {
    "telegram_update": {"payload"},
    "job": {"payload"},
    "scene": {"summary"},
    "message": {"content"},
    "user_state": {"due_action", "chat_id"},
    "state_change": {"old_value", "new_value"},
    "persona_version": {"body"},
    "memory": {"text"},
    "pending_memory": {"text"},
    "journal": {"text"},
    "proposal": {"value", "reason"},
    "checkin": {"note"},
    "outbound": {"tick_note"},
    "study_job": {"packet", "query"},
    # `/interests suggest`: the model's proposed topics are what it
    # guessed the user cares about. The batch's epoch is a callback
    # token, kept out like the Telegram message id.
    "interest_suggest_batch": {"epoch", "message_id"},
    "interest_suggestion": {"text", "packet", "why", "topic_id"},
    # Packet sites: a domain (and which packet it is for) hints at the
    # owner's interests; a candidate's `why` is web-derived text; the
    # epoch is a callback token; message_id is a Telegram id.
    "packet_site": {"packet", "domain"},
    "site_suggest": {"packet", "message_id"},
    "packet_candidate": {"packet", "domain", "why", "epoch"},
    "study_clip": {"text", "url", "title", "text_sha256"},
    # Cross-checking: the other page's verbatim quote is web text too;
    # the verdict and the page's id are not.
    "study_card": {"text", "quote", "source_url", "corroboration_quote"},
    "access_grant": {"token_sha256"},
    # Claude access. The client id is a URL, the redirect and resource
    # too; the challenge and the hashes are credential material.
    "oauth_connection": {"client_id"},
    "oauth_request": {"client_id", "redirect_uri", "resource", "scope", "code_challenge", "code_sha256"},
    # 8a. A path is a file name the user chose, a note's title is
    # content, and a hash of a short fact confirms a guess at its text.
    # V1 (anchor-vault-org-plan.md section 3.3): a domain is the
    # user's own label for what a note is about.
    "vault_file": {"path", "disk_sha256", "render_digest", "domain", "domain2"},
    "vault_hold": {"payload"},
    "note_chunk_personal": {"heading", "text", "tsv"},
    "note_chunk_knowledge": {"heading", "text", "tsv"},
    # Timestamps only; forgets_window is a JSON array of them.
    "vault_status": set(),
    # L1 (anchor-lens-plan.md section 5): a lens note's title, summary
    # and body are the user's notes; a link's target text names a note.
    # lens_version (hashes, counts) and lens_read (a function name and
    # a row count) carry nothing else.
    "lens_note": {"title", "summary", "body"},
    "note_link": {"unresolved_text"},
    "lens_version": set(),
    "lens_read": set(),
    # L2 (plan section 7): the selector's why is model text about the
    # user's week and notes; a review proposal's text and reason are
    # what the review told the user.
    "lens_round": {"rationale"},
    "review_proposal": {"text", "reason"},
    # L3 (plan section 8): a gap's titles, proposed title and detail
    # name and discuss lens notes; its signature is a hash of a few
    # short titles (guessable) and its recheck payload holds titles too.
    # A run's findings carry cluster names and unresolved link text.
    "lens_gap": {"titles", "title", "detail", "signature", "recheck"},
    "lens_garden_run": {"findings"},
    # The welfare shadow: outcomes, levels, confidences and timings, the
    # same things welfare.py already logs. No text column exists.
    "welfare_shadow": set(),
    # Runtime model choice: a role, an OpenRouter model id and a time.
    # The prices are left out of the view, but are not content either.
    "llm_model_override": set(),
    # CW1 (anchor-code-window-plan.md section 4.2): the folders the user
    # typed for a window stay out of the view (it shows n_roots); the
    # ledger is counts, times and a route name.
    "code_window": {"roots"},
    "code_read": set(),
    # The Claude subscription's limits: numbers and times only.
    "subscription_rate_limit": set(),
    # R2: a held fact is the user's own; its view shows kind, state,
    # confidence and times.
    "memory_candidate": {"text", "card_message_id"},
    # R3: a drafted skill is drawn from the user's week; its view shows
    # states, ids, the evidence count and times.
    "skill_draft": {"text", "card_message_id", "evidence_scene_ids"},
}


async def _debug_columns(session) -> dict[str, set[str]]:
    rows = await session.execute(
        text(
            "select table_name, column_name from information_schema.columns "
            "where table_schema = 'debug'"
        )
    )
    columns: dict[str, set[str]] = {}
    for table, column in rows:
        columns.setdefault(table, set()).add(column)
    return columns


async def test_no_debug_view_exposes_a_content_column(sessionmaker):
    async with sessionmaker() as session:
        columns = await _debug_columns(session)
    assert columns, "debug schema has no views"
    for view, cols in columns.items():
        leaked = cols & CONTENT_COLUMNS.get(view, set())
        assert not leaked, f"debug.{view} exposes {leaked}"


async def test_the_card_view_shows_the_cross_check_verdict_but_not_its_quote(sessionmaker):
    async with sessionmaker() as session:
        columns = (await _debug_columns(session))["study_card"]
    assert {"corroboration", "corroboration_clip_id"} <= columns
    assert "corroboration_quote" not in columns


async def test_the_job_view_shows_the_manual_flag_but_not_the_topic(sessionmaker):
    async with sessionmaker() as session:
        columns = (await _debug_columns(session))["study_job"]
    assert {"manual", "auto"} <= columns
    assert not {"packet", "query"} & columns


async def test_the_suggestion_views_show_counts_and_states_but_not_what_was_proposed(
    sessionmaker,
):
    async with sessionmaker() as session:
        columns = await _debug_columns(session)
    assert {"origin", "status", "error_code", "local_date", "usd_cost"} <= columns[
        "interest_suggest_batch"
    ]
    assert {"batch_id", "position", "status", "decided_at"} <= columns["interest_suggestion"]


async def test_every_debug_view_source_is_classified(sessionmaker):
    # A view may only exist over a table whose free-text columns are
    # listed above, so the leak check never silently skips one. Tables
    # with no view (web_session, planner_credential, ...) are simply
    # invisible to anchor_debug and need no entry.
    async with sessionmaker() as session:
        views = set(await _debug_columns(session))
    unclassified = views - set(CONTENT_COLUMNS) - {"spend_ledger", "safety_event"}
    assert not unclassified, f"classify these tables in CONTENT_COLUMNS: {unclassified}"


async def test_debug_role_reads_views_but_not_tables(sessionmaker):
    async with sessionmaker() as session:
        session.add(Message(role="user", content="очень личное"))
        await session.commit()

    async with sessionmaker() as session:
        await session.execute(text("set local role anchor_debug"))
        row = (
            await session.execute(text("select role, content_len from debug.message"))
        ).one()
        assert row == ("user", len("очень личное"))

    for table in ("message", "telegram_update", "memory", "journal", "scene"):
        async with sessionmaker() as session:
            await session.execute(text("set local role anchor_debug"))
            with pytest.raises(ProgrammingError, match="permission denied"):
                await session.execute(text(f"select * from public.{table}"))


VAULT_VIEWS = ("vault_hold", "vault_status", "note_chunk_personal", "note_chunk_knowledge")


async def test_debug_role_reads_the_vault_views_granted_by_their_own_migration(sessionmaker):
    """9e4b2c7a1f05's GRANT ON ALL TABLES only covered the views that
    existed then; b8d24f6e0a17 must grant its own, or these fail."""
    async with sessionmaker() as session:
        hold = VaultHold(kind="mass_delete", payload={"file_ids": [1, 2, 3]})
        session.add(hold)
        await session.flush()
        personal = VaultFile(
            path="Секретная заметка.md", role="note", note_class="personal", disk_sha256="a" * 64
        )
        knowledge = VaultFile(path="Секрет CCRU.md", role="note", note_class="knowledge")
        session.add_all([personal, knowledge])
        await session.flush()
        session.add(NoteChunkPersonal(file_id=personal.id, ord=0, heading="Секрет", text="очень личное"))
        session.add(NoteChunkKnowledge(file_id=knowledge.id, ord=0, heading="Секрет", text="Land"))
        session.add(VaultStatus(id=1))
        await session.commit()

    # 8e: debug.vault_file is re-granted by c3e8f5a1d2b6's CREATE OR
    # REPLACE, and carries both notes; each chunk view carries one.
    for view in (*VAULT_VIEWS, "vault_file"):
        async with sessionmaker() as session:
            await session.execute(text("set local role anchor_debug"))
            rows = (await session.execute(text(f"select * from debug.{view}"))).all()
            assert len(rows) == (2 if view == "vault_file" else 1)
            assert "Секрет" not in repr(rows)
            assert "a" * 64 not in repr(rows)
            assert ".md" not in repr(rows)

    async with sessionmaker() as session:
        await session.execute(text("set local role anchor_debug"))
        hold_row = (await session.execute(text("select file_count from debug.vault_hold"))).one()
        assert hold_row == (3,)
        seen = (
            await session.execute(text("select seen, note_class from debug.vault_file order by id"))
        ).all()
        assert seen == [(True, "personal"), (False, "knowledge")]

    for table in VAULT_VIEWS:
        async with sessionmaker() as session:
            await session.execute(text("set local role anchor_debug"))
            with pytest.raises(ProgrammingError, match="permission denied"):
                await session.execute(text(f"select * from public.{table}"))
