"""Shared test fixtures.

The DB fixture reuses an already-running Postgres cluster (checked via
pg_isready). It creates a throwaway `anchor_test_<rand>` database for
the whole test session, runs `alembic upgrade head` programmatically
against it, and drops it at teardown. TEST_DATABASE_URL overrides the
whole thing when set (that database's lifecycle is then not ours to
manage). When no usable cluster is found, DB-dependent tests are
skipped rather than erroring.

**Postgres 18, and the locale.** Production runs Postgres 18
(Railway's postgres-ssl:18), so the fixture targets 18 and warns when
it finds an older major version -- Phase 1 was written against 16 and
still passes on both, but 2b's pg_trgm work should be exercised on the
version that actually serves it. See scripts/setup-postgres.sh.

The locale matters far more than the major version, and is pinned
explicitly: the test database is created with TEMPLATE template0 and
LOCALE 'C.UTF-8' rather than inheriting whatever template1 happens to
carry. Under a plain `C` locale pg_trgm silently stops seeing Cyrillic
-- show_trgm('привет мир') returns zero trigrams and every similarity()
is 0, with no error anywhere -- which would make 2b's memory retrieval
quietly return nothing. Pinning the locale here means the test suite
can never accidentally pass under a locale production does not use.

Cleanup between tests is TRUNCATE, not transaction rollback: the SKIP
LOCKED queue test needs two connections that both see committed rows,
which a rolled-back-per-test transaction would hide from each other.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import fcntl
import functools
import hashlib
import os
import random
import re
import shutil
import string
import subprocess
import tempfile
import threading
import urllib.parse
import warnings
from pathlib import Path
from typing import AsyncGenerator

import asyncpg
import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    EditMessageText,
    SendChatAction,
    SendDocument,
    SendMessage,
    SendRichMessage,
    TelegramMethod,
)
from aiogram.types import Message as TgMessage

from app.core.clock import FrozenClock, SystemClock, combine_local
from app.db.models import Base
from app.db.session import create_engine_and_sessionmaker
from app.llm.provider import LLMResponse, LLMUsage

REPO_ROOT = Path(__file__).resolve().parent.parent


# Newest first: the version production runs comes first, and the search
# falls back rather than failing outright on a machine that only has an
# older cluster.
PREFERRED_PG_MAJORS = (18, 17, 16)
PRODUCTION_PG_MAJOR = 18


def _find_pg_isready() -> str | None:
    for major in PREFERRED_PG_MAJORS:
        candidate = f"/usr/lib/postgresql/{major}/bin/pg_isready"
        if os.path.exists(candidate):
            return candidate
    return shutil.which("pg_isready")


def _admin_dsn() -> str:
    """DSN used only to create/drop the throwaway test database."""
    return os.environ.get(
        "ANCHOR_ADMIN_DATABASE_URL", "postgresql://anchor:anchor@127.0.0.1:5432/postgres"
    )


def _admin_host_port() -> tuple[str, int]:
    """Host and port from the admin DSN, for the pg_isready probe.

    Parsed rather than hardcoded to 127.0.0.1:5432 so that pointing
    ANCHOR_ADMIN_DATABASE_URL at a second cluster (a Postgres 18 one on
    5433, say) probes *that* cluster rather than reporting a different
    one as ready.
    """
    parsed = urllib.parse.urlparse(_admin_dsn())
    return parsed.hostname or "127.0.0.1", parsed.port or 5432


# --- running in parallel (pytest -n auto) -----------------------------------
#
# Each xdist worker gets its own throwaway database, so tests in
# different workers never see each other's rows. What they do share is
# the cluster: the roles `anchor_debug` and `anchor_lens` exist once for
# every database. The migrations create (and their downgrades drop)
# them, and `/lens code on|off` flips `anchor_lens` LOGIN, and Postgres
# refuses two concurrent changes to one role ("tuple concurrently
# updated"). So:
#
# - every alembic run takes CLUSTER_LOCK, a file lock all workers share;
# - the tests that flip the role run on one worker (`xdist_group`, which
#   needs `--dist loadgroup`, set in pyproject.toml) and hold the same
#   lock while they run.

CLUSTER_LOCK = Path(tempfile.gettempdir()) / "anchor-tests-cluster.lock"
LENS_ROLE_FILES = frozenset({"test_lens_commands.py", "test_menu_flows.py"})


@contextlib.contextmanager
def cluster_lock():
    """Held across every change to cluster-wide state; see above."""
    with CLUSTER_LOCK.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.path.name in LENS_ROLE_FILES:
            item.add_marker(pytest.mark.xdist_group("lens_role"))


@pytest.fixture(autouse=True)
def _lens_role_lock(request):
    if request.node.path.name not in LENS_ROLE_FILES:
        yield
        return
    with cluster_lock():
        yield


@pytest.fixture(autouse=True)
def _packet_snapshot():
    """Each test starts with no stored packet sites in this process's
    snapshot (app/core/packets.py): the snapshot is module state, and a
    test that wrote sites must not hand them to the next one."""
    from app.core import packets

    packets.reset_cache()
    yield
    packets.reset_cache()


def _run_alembic_upgrade(database_url: str) -> None:
    """Run `alembic upgrade head` programmatically against `database_url`.

    migrations/env.py reads DATABASE_URL from app.config, so we point it
    at the throwaway test database via the environment for the duration
    of this call.
    """
    from alembic import command
    from alembic.config import Config

    prior = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url
    try:
        cfg = Config(str(REPO_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
        with cluster_lock():
            command.upgrade(cfg, "head")
    finally:
        if prior is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prior


# --- scrypt, memoized ------------------------------------------------------
#
# The web login hashes the passphrase with scrypt at N=2**17 (~115 ms of
# CPU and 128 MiB each, by design), and the web tests log in hundreds of
# times with the same passphrase and hash. scrypt is a pure function, so
# the tests memoize it: every distinct input still runs the real hash
# once per worker, and every output is the real one. Tests that spy on
# `hashlib.scrypt` (test_web_auth.py) wrap this and still see each call.

_real_scrypt = hashlib.scrypt


@functools.lru_cache(maxsize=256)
def _scrypt_memo(password, salt, n, r, p, maxmem, dklen):
    return _real_scrypt(password, salt=salt, n=n, r=r, p=p, maxmem=maxmem, dklen=dklen)


def _memo_scrypt(password, *, salt, n, r, p, maxmem=0, dklen=64):
    return _scrypt_memo(bytes(password), bytes(salt), n, r, p, maxmem, dklen)


hashlib.scrypt = _memo_scrypt

# Twelve test modules build their passphrase hash at import time, each
# with a fresh random salt, so the memo above never hit and every xdist
# worker paid ~4 s of scrypt just collecting. One hash per passphrase per
# run is enough: no test compares two hashes' salts.
import scripts.web_passphrase as _web_passphrase  # noqa: E402

_web_passphrase.make_hash = functools.lru_cache(maxsize=16)(_web_passphrase.make_hash)


# --- migrated templates ---------------------------------------------------
#
# Running every migration from an empty database costs a few seconds, and
# it runs under `cluster_lock`, so on four workers the migration tests
# queued behind each other. Instead each (migrations, revision) pair is
# migrated once into a template database, kept across runs, and cloned
# with CREATE DATABASE ... TEMPLATE, which takes tens of milliseconds. The
# name carries a hash of migrations/ and alembic.ini, so editing a
# migration builds fresh templates and the stale ones are dropped.

TEMPLATE_PREFIX = "anchor_tpl_"
_TEMPLATE_REVISION = re.compile(r"^(head|[0-9a-f]{12})$")
_templates_pruned = False


@functools.lru_cache(maxsize=1)
def _migrations_hash() -> str:
    digest = hashlib.sha256()
    paths = sorted((REPO_ROOT / "migrations").rglob("*.py")) + [REPO_ROOT / "alembic.ini"]
    for path in paths:
        digest.update(str(path.relative_to(REPO_ROOT)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def can_clone_migrated(revision: str) -> bool:
    return bool(_TEMPLATE_REVISION.match(revision)) and not os.environ.get("TEST_DATABASE_URL")


def _admin_fetch(*statements: str):
    async def go():
        conn = await asyncpg.connect(_admin_dsn())
        try:
            out = None
            for sql in statements:
                out = await conn.fetch(sql)
            return out
        finally:
            await conn.close()

    return asyncio.run(go())


def _upgrade_unlocked(database_url: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    prior = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url
    try:
        cfg = Config(str(REPO_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
        command.upgrade(cfg, revision)
    finally:
        if prior is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prior


def _kick(name: str) -> str:
    return (
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{name}' AND pid <> pg_backend_pid()"
    )


def clone_migrated(name: str, revision: str) -> None:
    """Create database `name` (which must not exist) already migrated to
    `revision` ("head" or a revision id), from its cached template."""
    global _templates_pruned
    current = f"{TEMPLATE_PREFIX}{_migrations_hash()}_"
    template = current + revision
    base = _admin_dsn().rsplit("/", 1)[0]
    with cluster_lock():
        if not _templates_pruned:
            stale = _admin_fetch(
                f"SELECT datname FROM pg_database WHERE datname LIKE '{TEMPLATE_PREFIX}%' "
                f"AND datname NOT LIKE '{current}%'"
            )
            for row in stale:
                _admin_fetch(_kick(row[0]), f'DROP DATABASE IF EXISTS "{row[0]}"')
            _templates_pruned = True
        exists = _admin_fetch(f"SELECT 1 FROM pg_database WHERE datname = '{template}'")
        if not exists:
            # Built under a scratch name and renamed, so a run killed
            # mid-build never leaves a half-migrated template behind.
            building = f"{template}_b"
            _admin_fetch(_kick(building), f'DROP DATABASE IF EXISTS "{building}"')
            _admin_fetch(
                f'CREATE DATABASE "{building}" TEMPLATE template0 '
                "LOCALE 'C.UTF-8' ENCODING 'UTF8'"
            )
            try:
                _upgrade_unlocked(f"{base}/{building}", revision)
            except BaseException:
                _admin_fetch(_kick(building), f'DROP DATABASE IF EXISTS "{building}"')
                raise
            _admin_fetch(_kick(building), f'ALTER DATABASE "{building}" RENAME TO "{template}"')
        _admin_fetch(_kick(template), f'CREATE DATABASE "{name}" TEMPLATE "{template}"')


@pytest.fixture(scope="session")
def test_database_url() -> str:
    override = os.environ.get("TEST_DATABASE_URL")
    if override:
        # Normalize to the asyncpg driver exactly as app.config does. A bare
        # postgresql:// URL makes SQLAlchemy reach for psycopg2, which is not
        # a dependency of this project.
        raw_url = override.replace("postgresql+asyncpg://", "postgresql://", 1)
        asyncpg_url = raw_url.replace("postgresql://", "postgresql+asyncpg://", 1)
        # The caller owns this database's lifecycle, but it still needs the
        # schema; `alembic upgrade head` is idempotent, so re-running is safe.
        _run_alembic_upgrade(raw_url)
        yield asyncpg_url
        return

    pg_isready = _find_pg_isready()
    if pg_isready is None:
        pytest.skip("pg_isready not found; PostgreSQL is required for DB tests")

    host, port = _admin_host_port()
    ready = subprocess.run(
        [pg_isready, "-h", host, "-p", str(port)], capture_output=True, check=False
    )
    if ready.returncode != 0:
        pytest.skip(f"PostgreSQL is not accepting connections on {host}:{port}")

    db_name = "anchor_test_" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
    admin_dsn = _admin_dsn()
    base = admin_dsn.rsplit("/", 1)[0]
    raw_url = f"{base}/{db_name}"
    asyncpg_url = raw_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    async def _create() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            server_major = int(conn.get_server_version().major)
            if server_major < PRODUCTION_PG_MAJOR:
                warnings.warn(
                    f"tests are running on PostgreSQL {server_major}; production runs "
                    f"{PRODUCTION_PG_MAJOR}. Run scripts/setup-postgres.sh to match it.",
                    stacklevel=1,
                )
        finally:
            await conn.close()

    async def _drop() -> None:
        conn = await asyncpg.connect(admin_dsn)
        try:
            await conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{db_name}' AND pid <> pg_backend_pid()"
            )
            await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        finally:
            await conn.close()

    asyncio.run(_create())
    # LOCALE/TEMPLATE pinned on purpose -- see the module docstring: the
    # template is built from template0 with C.UTF-8, and a clone keeps it.
    clone_migrated(db_name, "head")
    try:
        yield asyncpg_url
    finally:
        asyncio.run(_drop())


# Derived from the metadata rather than hand-listed. The hand-written
# list had silently gone stale twice: `outbound` (3a) survived only
# because it FKs `message` and got caught by CASCADE, and
# `safety_event` (H2) has no FK at all, so its rows leaked between
# tests in the same file and made assertions pass or fail depending on
# test order.
_TABLES = tuple(t.name for t in Base.metadata.sorted_tables)
_NON_EMPTY = " UNION ALL ".join(
    f"SELECT '{name}' WHERE EXISTS (SELECT 1 FROM \"{name}\")" for name in _TABLES
)
# The tables whose id sequence a test advanced, even if the rows it
# numbered are gone again: pg_sequences shows last_value NULL once a
# sequence is restarted and not used since.
_USED_SEQUENCES = (
    "SELECT d.refobjid::regclass::text, s.schemaname || '.' || s.sequencename "
    "FROM pg_sequences s "
    "JOIN pg_namespace n ON n.nspname = s.schemaname "
    "JOIN pg_class c ON c.relname = s.sequencename AND c.relnamespace = n.oid "
    "JOIN pg_depend d ON d.objid = c.oid AND d.deptype IN ('a', 'i') "
    "WHERE s.schemaname = 'public' AND s.last_value IS NOT NULL"
)


class _Cleaner:
    """Empties the test database between tests, on one connection.

    The end state is what `TRUNCATE <every table> RESTART IDENTITY
    CASCADE` left -- every table empty, every id sequence at its start --
    but that statement cost ~90 ms a test, more than most tests
    themselves: TRUNCATE gives each table a new file on disk, and a fresh
    connection per test loaded the catalog for all 65 first. Now:

    - one connection for the whole run, on its own thread and event loop
      (each test has its own loop, and an asyncpg connection is bound to
      one);
    - only the tables a test left rows in are emptied, with DELETE, and
      only the sequences it advanced are restarted;
    - the foreign keys are not checked during the deletes
      (`session_replication_role = replica`): every table holding a row
      is emptied, so none can dangle, and the order stops mattering --
      `message` <-> `outbound` reference each other.

    ~7 ms. That setting needs a superuser, which the local cluster and
    CI's are; on a TEST_DATABASE_URL without one, the touched tables are
    truncated instead (~25 ms).
    """

    def __init__(self, dsn: str) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        # No statement cache: a test may change the schema under it.
        self._conn = self._call(asyncpg.connect(dsn, statement_cache_size=0))
        self._superuser = self._call(
            self._conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        )

    def _call(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    async def _clean(self) -> None:
        tables = sorted(row[0] for row in await self._conn.fetch(_NON_EMPTY))
        sequences = await self._conn.fetch(_USED_SEQUENCES)
        if self._superuser:
            async with self._conn.transaction():
                await self._conn.execute("SET LOCAL session_replication_role = replica")
                for name in tables:
                    await self._conn.execute(f'DELETE FROM "{name}"')
                for row in sequences:
                    await self._conn.execute(f"ALTER SEQUENCE {row[1]} RESTART")
            return
        touched = set(tables) | {row[0].strip('"') for row in sequences}
        touched &= set(_TABLES)
        if touched:
            names = ", ".join(f'"{name}"' for name in sorted(touched))
            await self._conn.execute(f"TRUNCATE TABLE {names} RESTART IDENTITY CASCADE")

    def clean(self) -> None:
        self._call(self._clean())

    def close(self) -> None:
        try:
            self._call(self._conn.close())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join()
            self._loop.close()


@pytest.fixture(scope="session")
def _cleaner(test_database_url: str):
    cleaner = _Cleaner(test_database_url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        yield cleaner
    finally:
        cleaner.close()


@pytest_asyncio.fixture()
async def sessionmaker(test_database_url: str, _cleaner: _Cleaner):
    """A fresh engine/sessionmaker per test, emptied at teardown.

    A fresh engine per test avoids binding asyncpg connections to an
    event loop other than the current test's (pytest-asyncio's default
    fixture loop scope here is "function").
    """
    engine, maker = create_engine_and_sessionmaker(test_database_url)
    try:
        yield maker
    finally:
        await engine.dispose()
        _cleaner.clean()


class FakeSession(BaseSession):
    """Captures outgoing methods instead of making real HTTP requests.

    Lifted out of test_worker.py/test_messages.py (1a/1b), where it was
    duplicated verbatim, and extended with a SendChatAction branch: 1c's
    turn.run() pings sendChatAction every 4s while waiting on the LLM
    (app/tg/send.py), and without this branch every turn test would hit
    make_request's NotImplementedError the instant typing starts.

    2b adds the inline-keyboard methods (plan section 11). `edits`
    records every editMessageText so tests can assert that paging edits
    one message rather than sending a new one per tap, and `answered`
    records every answerCallbackQuery -- a button that is never answered
    spins in the real client until Telegram times it out, so "did we
    answer?" is a property worth asserting rather than assuming.

    `rich` (10.1's sendRichMessage, for the rich /state view) mirrors
    `sent` but for rich messages -- a real sendRichMessage response
    carries no `.text` the way sendMessage's does, so the returned
    TgMessage is built without one.
    """

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[SendMessage] = []
        self.rich: list[SendRichMessage] = []
        self.chat_actions: list[SendChatAction] = []
        self.edits: list[EditMessageText] = []
        # Keyboard-only edits (L4: a stale press on a lens result
        # message removes its keyboard and leaves its text alone).
        self.markup_edits: list[EditMessageReplyMarkup] = []
        self.answered: list[AnswerCallbackQuery] = []
        self.documents: list[SendDocument] = []
        self._next_message_id = 1

    async def close(self) -> None:
        pass

    async def make_request(self, bot: Bot, method: TelegramMethod, timeout: int | None = None):
        if isinstance(method, SendMessage):
            self.sent.append(method)
            message_id = self._next_message_id
            self._next_message_id += 1
            return TgMessage.model_validate(
                {
                    "message_id": message_id,
                    "date": 0,
                    "chat": {"id": method.chat_id, "type": "private"},
                    "text": method.text,
                },
                context={"bot": bot},
            )
        if isinstance(method, SendRichMessage):
            self.rich.append(method)
            message_id = self._next_message_id
            self._next_message_id += 1
            return TgMessage.model_validate(
                {
                    "message_id": message_id,
                    "date": 0,
                    "chat": {"id": method.chat_id, "type": "private"},
                },
                context={"bot": bot},
            )
        if isinstance(method, SendChatAction):
            self.chat_actions.append(method)
            return True
        if isinstance(method, AnswerCallbackQuery):
            self.answered.append(method)
            return True
        if isinstance(method, EditMessageText):
            self.edits.append(method)
            return TgMessage.model_validate(
                {
                    "message_id": method.message_id,
                    "date": 0,
                    "chat": {"id": method.chat_id, "type": "private"},
                    "text": method.text,
                },
                context={"bot": bot},
            )
        if isinstance(method, SendDocument):
            # SendDocument.__returning__ is Message, so this must hand
            # back a TgMessage like the SendMessage branch, not True.
            # `method.document` is the BufferedInputFile itself, so a
            # test reads .filename and parses .data with no HTTP layer
            # and nothing uploaded.
            self.documents.append(method)
            message_id = self._next_message_id
            self._next_message_id += 1
            return TgMessage.model_validate(
                {
                    "message_id": message_id,
                    "date": 0,
                    "chat": {"id": method.chat_id, "type": "private"},
                },
                context={"bot": bot},
            )
        if isinstance(method, EditMessageReplyMarkup):
            self.markup_edits.append(method)
            return True
        raise NotImplementedError(f"FakeSession cannot handle {method!r}")

    async def stream_content(
        self,
        url: str,
        headers: dict | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        raise NotImplementedError
        yield b""  # pragma: no cover


def make_bot(token: str = "123456:TESTTOKEN") -> tuple[Bot, FakeSession]:
    """A Bot wired to a fresh FakeSession, for tests that don't need the
    session object directly (most do, to assert on .sent)."""
    fake_session = FakeSession()
    return Bot(token=token, session=fake_session), fake_session


def _rich_text_of(node) -> str:
    """The plain string a RichTextUnion node would read as -- str as-is,
    a list concatenated, and a Bold/DateTime/... entity by its own
    `text` field (a date_time entity's `text` is exactly the fallback
    string the old plain /state would have printed -- see
    app/tg/state_view.py)."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_rich_text_of(item) for item in node)
    if isinstance(node, dict):
        return _rich_text_of(node.get("text"))
    return str(node)


def flatten_rich_message(rich_message) -> str:
    """Flattens a sent/edited InputRichMessage back to newline-joined
    text, so /state's existing plain-text assertions keep working
    against the rich view. A table row's cells join with ": " (label,
    value), reconstructing the same "Label: value" shape _format_state's
    lines have; a details block's own table is walked too, after its
    summary line. A buttons block (app/tg/menu.py's render_rich, whose
    buttons live in the body rather than a separate reply_markup)
    contributes each button's own text, one per line, so a menu
    section's flattened text still reads as "everything this message
    shows", buttons included.

    Structure-aware rather than a fully generic walk: a naive "collect
    every string" would scatter a row's label and value onto separate
    fragments and break both `in` and `==` assertions lifted from the
    plain-text tests.
    """
    lines: list[str] = []

    def walk_block(block: dict) -> None:
        kind = block["type"]
        if kind in ("heading", "paragraph", "footer"):
            lines.append(_rich_text_of(block["text"]))
        elif kind == "table":
            for row in block["cells"]:
                lines.append(": ".join(_rich_text_of(cell.get("text")) for cell in row))
            if block.get("caption"):
                lines.append(_rich_text_of(block["caption"]))
        elif kind == "details":
            lines.append(_rich_text_of(block["summary"]))
            for inner in block["blocks"]:
                walk_block(inner)
        elif kind == "buttons":
            for button in block["buttons"]:
                lines.append(_rich_text_of(button.get("text")))
        # divider and anything else: nothing to collect.

    dumped = rich_message.model_dump(mode="json", exclude_none=True)
    for block in dumped["blocks"]:
        walk_block(block)
    return "\n".join(lines)


def rich_callback_data(rich_message) -> list[str]:
    """Every `callback_data` a rich message's own buttons carry, in
    document order -- the rich-view equivalent of reading
    `InlineKeyboardMarkup.inline_keyboard` flat, for tests asserting on
    app/tg/menu.py's `render_rich` (whose buttons are `InputRichBlock
    Buttons` blocks in the body, not a `reply_markup`)."""
    data: list[str] = []
    dumped = rich_message.model_dump(mode="json", exclude_none=True)
    for block in dumped["blocks"]:
        if block["type"] == "buttons":
            for button in block["buttons"]:
                if button.get("callback_data") is not None:
                    data.append(button["callback_data"])
    return data


class FakeLLMProvider:
    """A canned `LLMProvider` -- every test uses this, never the network.

    `raises` is a list of exceptions consumed one per call, front first;
    once exhausted (or if empty), `complete()` returns the canned
    LLMResponse. This is what lets test_turn.py drive turn.py's retry
    loop deterministically: e.g. `raises=[LLMRetryableError(), LLMRetryableError()]`
    fails twice then succeeds on the third call, and a longer list (or
    a non-retryable LLMError) exercises the final-failure path.
    """

    def __init__(
        self,
        text: str = "Тестовый ответ Anchor.",
        usage: LLMUsage | None = None,
        model: str = "cydonia-fake",
        raises: list[Exception] | None = None,
    ) -> None:
        self.calls = 0
        self.text = text
        self.usage = usage or LLMUsage(
            input_tokens=100, cached_tokens=20, output_tokens=50, cost_usd=None
        )
        self.model = model
        self._raises = list(raises) if raises else []
        self.closed = False
        self.received_messages: list[list] = []
        self.received_conversation_ids: list[str] = []
        self.received_schemas: list = []

    async def complete(
        self,
        messages,
        *,
        conversation_id: str,
        json_schema=None,
    ) -> LLMResponse:
        self.calls += 1
        self.received_messages.append(messages)
        self.received_conversation_ids.append(conversation_id)
        self.received_schemas.append(json_schema)
        if self._raises:
            raise self._raises.pop(0)
        return LLMResponse(text=self.text, usage=self.usage, model=self.model)

    async def close(self) -> None:
        self.closed = True


@pytest.fixture()
def fake_llm_provider() -> FakeLLMProvider:
    return FakeLLMProvider()


# --- 3a: the clock (phase-3 plan section 3) ---------------------------
#
# Every time-dependent function under app/core/ now takes a Clock. Most
# tests do not care what time it is and just need *a* clock, so `clock`
# hands them the real one. Tests that do care build a FrozenClock at the
# instant they mean -- `frozen_clock` is the factory for that, and the
# Paris DST dates live in tests/test_clock.py.


@pytest.fixture()
def clock() -> SystemClock:
    """The real clock, for tests whose behaviour does not depend on time."""
    return SystemClock()


@pytest.fixture()
def frozen_clock():
    """Factory: `frozen_clock(2026, 10, 25, 9, 0, tz="Europe/Paris")`.

    Takes a *local* wall-clock reading in `tz` and returns a FrozenClock
    pinned to the matching instant, because every Phase 3 rule is stated
    in local time ("09:00", "quiet from 22:30") and converting by hand in
    each test is where the DST bugs would hide.
    """

    def _make(
        year: int,
        month: int,
        day: int,
        hour: int = 0,
        minute: int = 0,
        second: int = 0,
        *,
        tz: str = "Europe/Paris",
    ) -> FrozenClock:
        return FrozenClock(
            combine_local(
                datetime.date(year, month, day),
                datetime.time(hour, minute, second),
                tz,
            )
        )

    return _make
