"""The HTTP API the bot talks to (plan section 5.4).

All JSON. Every route except `/healthz` requires `Authorization: Bearer
<VAULT_API_TOKEN>`, compared with `hmac.compare_digest`; anything else
gets a bare 401.

**Status codes are part of the security boundary:**

- 400: the path (or body) is malformed. Says nothing about the vault.
- 403: a write, delete or purge on a path that is not writable, or one
  that crosses a symlink. The bot's code should never produce one.
- 404: *every* read refusal. A note that is unclassified or `never`,
  any note while `Anchor/settings.md` is unusable, the settings file
  itself, a note that does not exist, a dot-folder, a symlink, a
  folder: all the same 404 with the same body, so the bot cannot probe
  for what it may not see.
- 409: a board that changed since the caller read it, a prune plan
  that no longer matches, or, on the code routes, `settings_unusable`
  (below).
- 412: compare-and-swap failed (see store.py) -- on `POST
  /v1/echo/links`, for either of its two notes.
- 422: a file in Anchor's own folders that is not UTF-8. It is Anchor's
  scope, so it exists as far as the bot is concerned, but it cannot be
  returned as text.

**The code routes** (`POST /v1/code/tree`, `POST /v1/code/file`;
code.py, anchor-code-window-plan.md section 3) exist only when
`VAULT_CODE_ACCESS` is on; off, they are not registered and answer
whatever an unknown route answers (the bare 404, after the same 401
check as everything else). On, their bodies are JSON so that no path
rides in a query string, and:

- 400 `bad_body`: not the expected JSON object (exactly `{roots}` for
  the tree, exactly `{path, roots}` for a file), a root or path that is
  not a string, or more than CODE_ROOTS_MAX roots. 400
  `malformed_path`: a root or path `paths.parse_rel` refuses.
- 404 `not_found`, the same body as every read refusal above, for
  every file refusal: outside the roots, missing, a folder, a symlink,
  a dot segment, `Anchor/` in any case, `never`, not `.md`, not UTF-8
  (not a 422 here), over CODE_FILE_MAX_BYTES. The tree has no 404: a
  root that would be refused contributes nothing.
- 409 `settings_unusable`: `Anchor/settings.md` is invalid or present
  only in the wrong case, so a `never_folders` rule may not be applied
  and nothing is served.

**Echo's link sentence** (`POST /v1/echo/links`, lens_links.py) exists
only when `VAULT_LENS_LINKS` is on, registered like the code routes.
On, a body that is not exactly `{notes: [{path, if_sha256} x2], reason,
changeset}` is 400 `bad_body` (a path `paths.parse_rel` refuses is
`malformed_path`); a missing note 404; a note that changed 412; a
«Мостики» that already holds two links 409 `{"error": "bridges_full"}`
(a rule the user can act on, not a safety check: a fixed code, no path,
no content); every other refusal the bare 403, its reason in the log
only.

**Claude's property patch** (`PATCH /v1/knowledge/note/properties`,
properties.py) takes its path in the JSON body, `{path, base_hash, set,
changeset}`; anything else is 400 `bad_body`. A forbidden key or a bad
value is the same bare 403 as every other knowledge refusal; CAS is
412, a missing note 404.

**What a write tells Claude.** `PUT /v1/knowledge` and the property patch
answer `unresolved_links`: the links the write added that lead to no
knowledge or lens note, as Claude wrote them (graph.py). A link to a
note Claude may not see is listed like a link to nothing. A rename
answers `stale_references`: how many Canvas and Base files still name
the old note, a count only (links.py). Neither is ever logged.

**Logs** carry the method, the route template (`/v1/file`, never the
query), the status and the latency, and for the code tree the entry
count. Never a path, a root or content.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from aiohttp import web

from vaultd import boards, classes, code, echo, frontmatter, graph, knowledge, lens_links, paths, properties, prune, streams
from vaultd import limits as limits_mod
from vaultd.config import BODY_MAX_BYTES, CODE_ROOTS_MAX, ECHO_UNDOS_PER_HOUR, NOTE_MAX_BYTES
from vaultd.manifest import Manifest
from vaultd.store import Conflict, Missing, Store, sha256
from vaultd.undo import CLAUDE, ECHO, WRITERS, CapExceeded, FileEntry, UndoStore

logger = logging.getLogger("vaultd.api")

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_CHANGESET_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NOT_FOUND = {"error": "not_found"}


class StatusSource(Protocol):
    def snapshot(self) -> dict[str, Any]: ...


STORE_KEY = web.AppKey("store", Store)
MANIFEST_KEY = web.AppKey("manifest", Manifest)
LOCK_KEY = web.AppKey("write_lock", asyncio.Lock)
SCAN_LOCK_KEY = web.AppKey("scan_lock", asyncio.Lock)
STATUS_KEY = web.AppKey("status", object)
TOKEN_KEY = web.AppKey("token", bytes)
UNDO_KEY = web.AppKey("undo_store", UndoStore)
CLOCK_KEY = web.AppKey("clock", object)
CODE_ACCESS_KEY = web.AppKey("code_access", bool)
LENS_LINKS_KEY = web.AppKey("lens_links", bool)


def _refused() -> web.Response:
    """The one 403, empty body, every knowledge-write acceptance failure gets."""
    return web.Response(status=403)


def _log_refused(request: web.Request, reason: str) -> None:
    """Log which rule refused -- the HTTP response never carries this.

    One record per refusal, `reason` a code from `undo.REFUSAL_REASONS`
    (never a path, folder name or title).
    """
    logger.info(
        "knowledge refused",
        extra={"event": "knowledge_refused", "route": _route_template(request), "reason": reason},
    )


def _log_io_error(step: str, exc: OSError | None = None) -> None:
    """Log where a write failed on disk -- the answer is only `io_error`.
    `reason` is the step and the errno's name (`lens_link_write:ENOSPC`),
    a fixed vocabulary: never the exception's text, which names a path."""
    code = errno.errorcode.get(exc.errno, "") if exc is not None and exc.errno else ""
    logger.warning(
        "io error",
        extra={"event": "io_error", "reason": f"{step}:{code}" if code else step},
    )


def _now_iso(clock: Callable[[], datetime]) -> str:
    return clock().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _route_template(request: web.Request) -> str:
    route = request.match_info.route
    resource = route.resource if route is not None else None
    return resource.canonical if resource is not None else "unmatched"


@web.middleware
async def log_requests(request: web.Request, handler):
    started = time.monotonic()
    status = 500
    try:
        response = await handler(request)
        status = response.status
        return response
    except web.HTTPException as exc:
        status = exc.status
        raise
    finally:
        logger.info(
            "request",
            extra={
                "method": request.method,
                "route": _route_template(request),
                "status": status,
                "latency_ms": int((time.monotonic() - started) * 1000),
            },
        )


@web.middleware
async def require_token(request: web.Request, handler):
    if request.path == "/healthz":
        return await handler(request)
    expected = b"Bearer " + request.app[TOKEN_KEY]
    got = request.headers.get("Authorization", "").encode("utf-8", "surrogateescape")
    if not hmac.compare_digest(got, expected):
        return web.json_response({"error": "unauthorized"}, status=401)
    return await handler(request)


def _json_error(code: str, status: int) -> web.Response:
    return web.json_response({"error": code}, status=status)


def _rel_from_query(request: web.Request) -> str:
    raw = request.query.get("path", "")
    return paths.parse_rel(raw)


async def healthz(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def status(request: web.Request) -> web.Response:
    """The supervisor's snapshot, plus `code_access` and `lens_links`:
    whether the code routes (VAULT_CODE_ACCESS) and Echo's link-sentence
    route (VAULT_LENS_LINKS) exist, so the bot can say which switch is
    off instead of guessing from a 404."""
    return web.json_response(
        {
            **request.app[STATUS_KEY].snapshot(),
            "code_access": request.app[CODE_ACCESS_KEY],
            "lens_links": request.app[LENS_LINKS_KEY],
        }
    )


async def manifest(request: web.Request) -> web.Response:
    async with request.app[SCAN_LOCK_KEY]:
        scan = await asyncio.to_thread(request.app[MANIFEST_KEY].scan)
    return web.json_response(
        {"files": [e.as_json() for e in scan.entries], "summary": scan.summary.as_json()}
    )


def _read_for_bot(store: Store, rel: str) -> tuple[str, str | None, bytes] | None:
    """(scope, class, bytes) if the manifest would list this path, else None.

    The class is recomputed here, at read time, from the note's bytes and
    the settings file as they are now, through the same
    classes.effective_class the manifest uses.
    """
    if paths.has_dot_segment(rel) or not rel.endswith(".md") or classes.is_settings_file(rel):
        return None
    try:
        data = paths.read_file(store.vault_path, rel)
    except paths.Refused:
        return None
    if data is None:
        return None
    if paths.is_writable(rel):
        return "anchor", None, data
    if len(data) > NOTE_MAX_BYTES:
        return None
    rules = classes.load_rules(store.vault_path)
    resolved = classes.effective_class(rel, frontmatter.note_mark(data), rules)
    if resolved.note_class is None:
        return None
    return "note", resolved.note_class, data


async def get_file(request: web.Request) -> web.Response:
    try:
        rel = _rel_from_query(request)
    except paths.Malformed:
        return _json_error("malformed_path", 400)
    found = await asyncio.to_thread(_read_for_bot, request.app[STORE_KEY], rel)
    if found is None:
        return web.json_response(_NOT_FOUND, status=404)
    scope, note_class, data = found
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        return _json_error("not_utf8", 422)
    body = {"path": rel, "sha256": hashlib.sha256(data).hexdigest(), "content": content}
    if scope == "note":
        body["class"] = note_class
    return web.json_response(body)


async def put_file(request: web.Request) -> web.Response:
    try:
        rel = _rel_from_query(request)
    except paths.Malformed:
        return _json_error("malformed_path", 400)
    if not paths.is_writable(rel):
        return _json_error("not_writable", 403)
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    if not isinstance(body, dict) or set(body) != {"content", "if_sha256"}:
        return _json_error("bad_body", 400)
    content, if_sha = body["content"], body["if_sha256"]
    if not isinstance(content, str):
        return _json_error("bad_body", 400)
    if if_sha is not None and not (isinstance(if_sha, str) and _SHA_RE.match(if_sha)):
        return _json_error("bad_body", 400)
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        return _json_error("bad_body", 400)
    if len(data) > BODY_MAX_BYTES:
        return _json_error("too_large", 413)
    store = request.app[STORE_KEY]
    async with request.app[LOCK_KEY]:
        try:
            new_sha = await asyncio.to_thread(store.put, rel, data, if_sha)
        except Conflict:
            return _json_error("precondition_failed", 412)
        except paths.Refused:
            return _json_error("not_writable", 403)
        except OSError:
            return _json_error("io_error", 500)
    return web.json_response({"sha256": new_sha})


async def delete_file(request: web.Request) -> web.Response:
    try:
        rel = _rel_from_query(request)
    except paths.Malformed:
        return _json_error("malformed_path", 400)
    if not paths.is_writable(rel):
        return _json_error("not_writable", 403)
    if_sha = request.query.get("if_sha256", "")
    if not _SHA_RE.match(if_sha):
        return _json_error("bad_body", 400)
    store = request.app[STORE_KEY]
    async with request.app[LOCK_KEY]:
        try:
            await asyncio.to_thread(store.delete, rel, if_sha)
        except Missing:
            return web.json_response(_NOT_FOUND, status=404)
        except Conflict:
            return _json_error("precondition_failed", 412)
        except paths.Refused:
            return _json_error("not_writable", 403)
        except OSError:
            return _json_error("io_error", 500)
    return web.json_response({"deleted": True})


async def purge(request: web.Request) -> web.Response:
    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    async with request.app[LOCK_KEY]:
        try:
            count = await asyncio.to_thread(store.purge)
        except paths.Refused:
            return _json_error("not_writable", 403)
        except OSError:
            return _json_error("io_error", 500)
        await asyncio.to_thread(undo_store.purge)
    logger.info("purge", extra={"count": count})
    return web.json_response({"deleted": count})


# -- knowledge: the class boundary Claude cannot cross ----------------------


async def get_knowledge(request: web.Request) -> web.Response:
    try:
        rel = _rel_from_query(request)
    except paths.Malformed:
        return _json_error("malformed_path", 400)
    data, reason = await asyncio.to_thread(_read_knowledge, request.app[STORE_KEY], rel)
    if data is None:
        _log_refused(request, reason)
        return web.json_response(_NOT_FOUND, status=404)
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        _log_refused(request, "bad_utf8")
        return web.json_response(_NOT_FOUND, status=404)
    return web.json_response(
        {"path": rel, "sha256": hashlib.sha256(data).hexdigest(), "content": content, "class": reason}
    )


def _read_knowledge(store: Store, rel: str) -> tuple[bytes | None, str]:
    """(bytes, class) if `rel` is a readable knowledge or lens note, else (None, reason).

    Lens notes read like knowledge (lens plan section 4); the class goes
    back with the content, so a caller can tell the read-only ones
    apart. `reason` is only ever looked at when the first element is
    None (the 404 path); the same closed set of codes
    `knowledge.Refused` uses.
    """
    path_reason = knowledge.candidate_path_reason(rel)
    if path_reason is not None:
        return None, path_reason
    try:
        data = paths.read_file(store.vault_path, rel)
    except paths.Refused:
        return None, "symlink"
    if data is None:
        return None, "missing"
    if len(data) > NOTE_MAX_BYTES:
        return None, "too_large"
    rules = classes.load_rules(store.vault_path)
    if rules.state == "invalid":
        return None, "settings_invalid"
    note_class = knowledge._class_of(rel, data, rules)  # noqa: SLF001 - same package
    if note_class not in classes.READABLE_KNOWLEDGE:
        return None, "not_knowledge"
    return data, note_class


def _parse_json_body(body: Any, keys: frozenset[str]) -> dict | None:
    if not isinstance(body, dict) or set(body) != keys:
        return None
    return body


async def put_knowledge(request: web.Request) -> web.Response:
    try:
        rel = _rel_from_query(request)
    except paths.Malformed:
        return _json_error("malformed_path", 400)
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    body = _parse_json_body(raw, frozenset({"content", "if_sha256", "changeset"}))
    if body is None:
        return _json_error("bad_body", 400)
    content, if_sha, changeset = body["content"], body["if_sha256"], body["changeset"]
    if not isinstance(content, str):
        return _json_error("bad_body", 400)
    if if_sha is not None and not (isinstance(if_sha, str) and _SHA_RE.match(if_sha)):
        return _json_error("bad_body", 400)
    if not (isinstance(changeset, str) and _CHANGESET_RE.match(changeset)):
        return _json_error("bad_body", 400)

    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    now = lambda: _now_iso(request.app[CLOCK_KEY])  # noqa: E731
    async with request.app[LOCK_KEY]:
        try:
            await asyncio.to_thread(undo_store.precheck, changeset, "write", 1)
        except CapExceeded as exc:
            _log_refused(request, exc.reason)
            return _refused()
        try:
            new_folders = await asyncio.to_thread(knowledge.pending_new_folders, store, rel, if_sha)
        except knowledge.Refused as exc:
            _log_refused(request, exc.reason)
            return _refused()
        if new_folders:
            try:
                await asyncio.to_thread(undo_store.precheck_folders, changeset, len(new_folders))
            except CapExceeded as exc:
                _log_refused(request, exc.reason)
                return _refused()
        try:
            new_sha, pre_image, unresolved = await asyncio.to_thread(
                knowledge.perform_put, store, rel, content, if_sha, now=now
            )
        except knowledge.Refused as exc:
            _log_refused(request, exc.reason)
            return _refused()
        except Missing:
            return web.json_response(_NOT_FOUND, status=404)
        except Conflict:
            return _json_error("precondition_failed", 412)
        except OSError:
            return _json_error("io_error", 500)
        if new_folders:
            await asyncio.to_thread(undo_store.append_folders, changeset, "write", list(new_folders))
        await asyncio.to_thread(undo_store.append, changeset, "write", [FileEntry(rel, pre_image, new_sha)])
    logger.info("knowledge_write", extra={"event": "knowledge_put"})
    return web.json_response(
        {"sha256": new_sha, "folders_created": len(new_folders), "unresolved_links": unresolved}
    )


async def patch_knowledge_properties(request: web.Request) -> web.Response:
    """`PATCH /v1/knowledge/note/properties` (vault-org plan section 5):
    set or remove a few properties of one knowledge or lens note,
    rewriting its frontmatter block only (properties.py). Body exactly
    `{path, base_hash, set, changeset}`, the path in the body, never the
    query. The same class boundary, CAS (412), pre-image and undo as
    `PUT /v1/knowledge`, one file in the changeset; every refusal the
    same bare 403, its reason in the log only. Answers the new hash,
    `frontmatter_bytes`, the size of the new block, which is what the
    bot's byte cap counts, and `unresolved_links`, as `PUT` does."""
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    body = _parse_json_body(raw, frozenset({"path", "base_hash", "set", "changeset"}))
    if body is None:
        return _json_error("bad_body", 400)
    path, if_sha, changeset, values = body["path"], body["base_hash"], body["changeset"], body["set"]
    if not (isinstance(if_sha, str) and _SHA_RE.match(if_sha)):
        return _json_error("bad_body", 400)
    if not (isinstance(changeset, str) and _CHANGESET_RE.match(changeset)):
        return _json_error("bad_body", 400)
    if not isinstance(path, str):
        return _json_error("bad_body", 400)
    try:
        rel = paths.parse_rel(path)
    except paths.Malformed:
        return _json_error("malformed_path", 400)
    # The shape of `set` is checked before the lock, like every other
    # body check; perform_set_properties checks it again under the lock.
    try:
        properties.validate_set(values)
    except knowledge.Refused as exc:
        _log_refused(request, exc.reason)
        return _refused()

    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    now = lambda: _now_iso(request.app[CLOCK_KEY])  # noqa: E731
    async with request.app[LOCK_KEY]:
        try:
            await asyncio.to_thread(undo_store.precheck, changeset, "write", 1)
        except CapExceeded as exc:
            _log_refused(request, exc.reason)
            return _refused()
        try:
            new_sha, pre_image, fm_bytes, unresolved = await asyncio.to_thread(
                properties.perform_set_properties, store, rel, values, if_sha, now=now
            )
        except knowledge.Refused as exc:
            _log_refused(request, exc.reason)
            return _refused()
        except Missing:
            return web.json_response(_NOT_FOUND, status=404)
        except Conflict:
            return _json_error("precondition_failed", 412)
        except OSError:
            return _json_error("io_error", 500)
        await asyncio.to_thread(undo_store.append, changeset, "write", [FileEntry(rel, pre_image, new_sha)])
    logger.info("knowledge_write", extra={"event": "knowledge_properties"})
    return web.json_response(
        {"sha256": new_sha, "frontmatter_bytes": fm_bytes, "unresolved_links": unresolved}
    )


async def rename_knowledge(request: web.Request) -> web.Response:
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    body = _parse_json_body(raw, frozenset({"path", "new_path", "if_sha256", "changeset"}))
    if body is None:
        return _json_error("bad_body", 400)
    try:
        old_rel = paths.parse_rel(body["path"]) if isinstance(body["path"], str) else None
        new_rel = paths.parse_rel(body["new_path"]) if isinstance(body["new_path"], str) else None
    except paths.Malformed:
        return _json_error("malformed_path", 400)
    if old_rel is None or new_rel is None:
        return _json_error("bad_body", 400)
    if_sha, changeset = body["if_sha256"], body["changeset"]
    if not (isinstance(if_sha, str) and _SHA_RE.match(if_sha)):
        return _json_error("bad_body", 400)
    if not (isinstance(changeset, str) and _CHANGESET_RE.match(changeset)):
        return _json_error("bad_body", 400)

    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    now = lambda: _now_iso(request.app[CLOCK_KEY])  # noqa: E731
    async with request.app[LOCK_KEY]:
        try:
            plan = await asyncio.to_thread(knowledge.plan_rename, store.vault_path, old_rel, new_rel, if_sha)
        except knowledge.Refused as exc:
            _log_refused(request, exc.reason)
            return _refused()
        except Missing:
            return web.json_response(_NOT_FOUND, status=404)
        except Conflict:
            return _json_error("precondition_failed", 412)
        n_files = 1 + len(plan.backlinks)
        try:
            await asyncio.to_thread(undo_store.precheck_moves, changeset, n_files)
        except CapExceeded as exc:
            _log_refused(request, exc.reason)
            return _refused()
        if plan.new_folders:
            try:
                await asyncio.to_thread(undo_store.precheck_folders, changeset, len(plan.new_folders))
            except CapExceeded as exc:
                _log_refused(request, exc.reason)
                return _refused()
        try:
            entries = await asyncio.to_thread(knowledge.perform_rename, store, plan, now=now)
        except knowledge.Refused as exc:
            _log_refused(request, exc.reason)
            return _refused()
        except knowledge.RenameRaced:
            return _json_error("precondition_failed", 412)
        except knowledge.MidRenameFailure as exc:
            # The vault is left with a duplicate, not a loss; record what
            # is certain (the new path was created) so undoing this
            # changeset can still remove it. One file moved (the new
            # path exists now), even though the old one could not be
            # removed.
            await asyncio.to_thread(undo_store.append_move, changeset, "write", exc.entries, 1)
            return _json_error("io_error", 500)
        if plan.new_folders:
            await asyncio.to_thread(undo_store.append_folders, changeset, "write", list(plan.new_folders))
        await asyncio.to_thread(undo_store.append_move, changeset, "write", entries, n_files)
    logger.info("knowledge_rename", extra={"event": "knowledge_rename", "count": len(entries)})
    return web.json_response(
        {
            "path": entries[0].path,
            "sha256": entries[0].written_sha256,
            "relinked": len(entries) - 2,
            "folders_created": len(plan.new_folders),
            "files_moved": len(entries) - 1,
            "stale_references": plan.stale_references,
        }
    )


async def get_knowledge_tree(request: web.Request) -> web.Response:
    """`GET /v1/knowledge/tree` (rev. 3, BUILD item 4): what Claude sees
    before it writes -- knowledge folders and note titles, no bodies.
    No refusal shape here: an unusable settings file just answers with
    empty lists (`knowledge.build_tree`), the same as everywhere else."""
    store = request.app[STORE_KEY]
    tree = await asyncio.to_thread(_build_tree, store)
    return web.json_response(tree)


def _build_tree(store: Store) -> dict:
    rules = classes.load_rules(store.vault_path)
    return knowledge.build_tree(store.vault_path, rules)


async def get_knowledge_graph(request: web.Request) -> web.Response:
    """`GET /v1/knowledge/graph` (lens plan section 4): knowledge and lens
    notes and the links between them, built by graph.py. The log line
    carries counts only, never a path, title or link text."""
    store = request.app[STORE_KEY]
    body = await asyncio.to_thread(_build_graph, store)
    logger.info(
        "knowledge_graph",
        extra={"event": "knowledge_graph", "count": len(body["nodes"])},
    )
    return web.json_response(body)


def _build_graph(store: Store) -> dict:
    rules = classes.load_rules(store.vault_path)
    return graph.build_graph(store.vault_path, rules)


async def put_echo_inbox(request: web.Request) -> web.Response:
    """`PUT /v1/echo/inbox` (lens L4, echo.py): Echo's one write, a new
    knowledge note in the inbox. Body `{name, content, changeset}`; the
    answer `{name, sha256, replayed}`, where `name` is the basename
    vaultd chose (`name 2` .. `name 9` when taken). A refusal is the
    same bare 403 as the knowledge routes', its reason in the log only.
    The log line carries no name, path or content."""
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    body = _parse_json_body(raw, frozenset({"name", "content", "changeset"}))
    if body is None:
        return _json_error("bad_body", 400)
    name, content, changeset = body["name"], body["content"], body["changeset"]
    if not isinstance(name, str) or not isinstance(content, str):
        return _json_error("bad_body", 400)
    if not (isinstance(changeset, str) and _CHANGESET_RE.match(changeset)):
        return _json_error("bad_body", 400)

    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    now = lambda: _now_iso(request.app[CLOCK_KEY])  # noqa: E731
    async with request.app[LOCK_KEY]:
        try:
            replay = await asyncio.to_thread(undo_store.echo_replay, changeset)
        except CapExceeded as exc:
            _log_refused(request, exc.reason)
            return _refused()
        if replay is not None:
            rel, sha = replay
            logger.info("echo_write", extra={"event": "echo_replayed"})
            return web.json_response({"name": rel.rsplit("/", 1)[-1], "sha256": sha, "replayed": True})
        try:
            planned = await asyncio.to_thread(echo.plan, store, name, content, now=now)
            await asyncio.to_thread(undo_store.precheck_echo, changeset)
            rel, sha = await asyncio.to_thread(echo.perform, store, planned)
        except (knowledge.Refused, CapExceeded) as exc:
            _log_refused(request, exc.reason)
            return _refused()
        except OSError:
            return _json_error("io_error", 500)
        if planned.new_folders:
            await asyncio.to_thread(
                undo_store.append_folders, changeset, "write", list(planned.new_folders), writer=ECHO
            )
        await asyncio.to_thread(
            undo_store.append, changeset, "write", [FileEntry(rel, None, sha)], writer=ECHO
        )
    logger.info("echo_write", extra={"event": "echo_put", "count": len(planned.new_folders)})
    return web.json_response({"name": rel.rsplit("/", 1)[-1], "sha256": sha, "replayed": False})


async def put_echo_stream(request: web.Request) -> web.Response:
    """`PUT /v1/echo/streams` (streams.py): create Echo's note for one
    planner stream, or replace it if it is still the note Echo left.
    Body `{name, stream, body, changeset}`: a bare basename, the
    stream's key and the body text; vaultd writes the frontmatter
    (`anchor: never`) and builds the path. The answer is
    `{name, sha256, changed}`, `changed: false` when the note already
    held this body (nothing written, no changeset spent). A refusal is
    the same bare 403 as every other write's, its reason in the log
    only. The log line carries no name, key or content."""
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    parsed = _parse_json_body(raw, frozenset({"name", "stream", "body", "changeset"}))
    if parsed is None:
        return _json_error("bad_body", 400)
    name, stream, text, changeset = parsed["name"], parsed["stream"], parsed["body"], parsed["changeset"]
    if not all(isinstance(v, str) for v in (name, stream, text)):
        return _json_error("bad_body", 400)
    if not (isinstance(changeset, str) and _CHANGESET_RE.match(changeset)):
        return _json_error("bad_body", 400)

    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    now = lambda: _now_iso(request.app[CLOCK_KEY])  # noqa: E731
    async with request.app[LOCK_KEY]:
        try:
            planned = await asyncio.to_thread(streams.plan, store, name, stream, text, now=now)
            if planned.data is None:
                assert planned.pre_image is not None
                logger.info("echo_write", extra={"event": "stream_unchanged"})
                return web.json_response(
                    {"name": name, "sha256": hashlib.sha256(planned.pre_image).hexdigest(), "changed": False}
                )
            await asyncio.to_thread(undo_store.precheck_streams, changeset)
            sha = await asyncio.to_thread(streams.perform, store, planned)
        except (knowledge.Refused, CapExceeded) as exc:
            _log_refused(request, exc.reason)
            return _refused()
        except OSError:
            return _json_error("io_error", 500)
        await asyncio.to_thread(
            undo_store.append_stream,
            changeset,
            FileEntry(planned.rel, planned.pre_image, sha),
            list(planned.new_folders),
        )
    logger.info("echo_write", extra={"event": "stream_put", "count": len(planned.new_folders)})
    return web.json_response({"name": name, "sha256": sha, "changed": True})


async def post_echo_links(request: web.Request) -> web.Response:
    """`POST /v1/echo/links` (lens_links.py): one sentence linking the
    other note in each of two lens notes -- a paragraph at the end of
    the text, or an item under «## Мостики» when their domains differ --
    so they link each other, as one Echo changeset (`purpose:
    lens_link`). Body `{notes: [{path, if_sha256}, {path, if_sha256}],
    reason, changeset}`; the answer `{files, written: [{path, sha256}],
    replayed}`. `files: 0` when both notes already link each other
    (nothing written, no changeset). A replayed changeset id answers
    what it recorded and writes nothing. A full «Мостики» is 409
    `{"error": "bridges_full"}`, with nothing written and no changeset.
    The log line carries the count only: never a path, title or reason."""
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    body = _parse_json_body(raw, frozenset({"notes", "reason", "changeset"}))
    if body is None:
        return _json_error("bad_body", 400)
    notes_raw, reason, changeset = body["notes"], body["reason"], body["changeset"]
    if not isinstance(reason, str) or not isinstance(notes_raw, list) or len(notes_raw) != 2:
        return _json_error("bad_body", 400)
    if not (isinstance(changeset, str) and _CHANGESET_RE.match(changeset)):
        return _json_error("bad_body", 400)
    notes: list[tuple[str, str]] = []
    for item in notes_raw:
        item = _parse_json_body(item, frozenset({"path", "if_sha256"}))
        if item is None or not isinstance(item["path"], str):
            return _json_error("bad_body", 400)
        if not (isinstance(item["if_sha256"], str) and _SHA_RE.match(item["if_sha256"])):
            return _json_error("bad_body", 400)
        try:
            notes.append((paths.parse_rel(item["path"]), item["if_sha256"]))
        except paths.Malformed:
            return _json_error("malformed_path", 400)

    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    now = lambda: _now_iso(request.app[CLOCK_KEY])  # noqa: E731
    async with request.app[LOCK_KEY]:
        try:
            # A record still pending under this id is an earlier try that
            # died mid-write (lens_links.py, "The record comes first"):
            # settle it, so this retry plans afresh on the same hashes.
            if await asyncio.to_thread(undo_store.is_pending, changeset):
                settled = await asyncio.to_thread(lens_links.recover, store, undo_store, changeset)
                logger.info("echo_write", extra={"event": "lens_link_recovered", "count": int(settled)})
            replay = await asyncio.to_thread(undo_store.lens_link_replay, changeset)
        except CapExceeded as exc:
            _log_refused(request, exc.reason)
            return _refused()
        except OSError as exc:
            _log_io_error("lens_link_recover", exc)
            return _json_error("io_error", 500)
        if replay is not None:
            logger.info("echo_write", extra={"event": "lens_link_replayed", "count": len(replay)})
            return web.json_response({"files": len(replay), "written": replay, "replayed": True})
        step = "lens_link_plan"
        try:
            edits = await asyncio.to_thread(lens_links.plan, store, notes, reason, now=now)
            if edits:
                await asyncio.to_thread(undo_store.precheck_lens_link, changeset, len(edits))
                step = "lens_link_record"
                entries = [FileEntry(e.rel, e.pre_image, sha256(e.data)) for e in edits]
                await asyncio.to_thread(undo_store.begin_lens_link, changeset, entries)
            step = "lens_link_write"
            written = await asyncio.to_thread(lens_links.perform, store, edits)
            if written:
                step = "lens_link_commit"
                await asyncio.to_thread(undo_store.commit_lens_link, changeset)
        except (knowledge.Refused, CapExceeded) as exc:
            _log_refused(request, exc.reason)
            if exc.reason == lens_links.BRIDGES_FULL:
                # Raised by `plan`, before any record or write.
                return _json_error(lens_links.BRIDGES_FULL, 409)
            return _refused()
        except Missing:
            _log_refused(request, "missing")
            return web.json_response(_NOT_FOUND, status=404)
        except Conflict:
            await _settle_lens_link(store, undo_store, changeset)
            return _json_error("precondition_failed", 412)
        except OSError as exc:
            _log_io_error(step, exc)
            await _settle_lens_link(store, undo_store, changeset)
            return _json_error("io_error", 500)
    logger.info("echo_write", extra={"event": "lens_link_put", "count": len(written)})
    return web.json_response(
        {
            "files": len(written),
            "written": [{"path": rel, "sha256": sha} for rel, _pre, sha in written],
            "replayed": False,
        }
    )


async def _settle_lens_link(store: Store, undo_store: UndoStore, changeset: str) -> None:
    """After a failed link-sentence write: settle its pending record now
    (put back what was written, drop the record). An OSError here leaves
    it pending, for the retry or the next boot."""
    try:
        if await asyncio.to_thread(undo_store.is_pending, changeset):
            await asyncio.to_thread(lens_links.recover, store, undo_store, changeset)
    except OSError as exc:
        _log_io_error("lens_link_recover", exc)


def _read_boards(store: Store, subs: bool = False, titles: bool = False, lanes: bool = False, modified: bool = False) -> list[dict]:
    rules = classes.load_rules(store.vault_path)
    out = []
    for name in rules.task_boards if rules.state == "ok" else ():
        try:
            data = paths.read_file(store.vault_path, name)
        except paths.Refused:
            data = None
        if data is None:
            out.append({"name": name, "state": "missing"})
            continue
        board = boards.parse(data)
        if board is None:
            out.append({"name": name, "state": "not_board"})
            continue
        item = {"name": name, "state": "ok", "sha256": hashlib.sha256(data).hexdigest(), **boards.describe(board, name=name, subs=subs, titles=titles, lanes=lanes)}
        if modified:
            # When the file last changed: the bot holds its own writes back
            # while the user is still editing the board (board_job.py).
            try:
                mtime = paths.modified_at(store.vault_path, name)
            except paths.Refused:
                mtime = None
            item["modified"] = int(mtime) if mtime is not None else None
        out.append(item)
    return out


async def get_boards(request: web.Request) -> web.Response:
    """`GET /v1/boards` (boards.py): the task boards the user named in
    `Anchor/settings.md`, each as its lanes' titles and its active cards
    (lane, first line, checked, date, block id). With `?subs=1` each card
    also carries its subtasks and its `after:` links (board_subs.py); an
    older bot, which checks a card's keys exactly, asks without it. With
    `?subs=1&titles=1` also the plain titles on the `after:` line
    (`after_titles`); asked without, a title counts as `after_raw_extra`,
    so a bot that predates titles neither breaks on the key nor rewrites
    the line without them. With `?lanes=1` each board also names its done
    lane (`done_lane_title`, the first complete lane, null when it has
    none) and flags its complete lanes (`lane_complete`, parallel to
    `lanes`): asked for only by a bot that knows the keys, and that reads
    them as "this vaultd takes `move`". Nothing else of the file. No list, an invalid settings file:
    no boards."""
    subs = request.query.get("subs") == "1"
    titles = subs and request.query.get("titles") == "1"
    lanes = request.query.get("lanes") == "1"
    # `?modified=1`: each ok board also carries `modified`, the file's
    # mtime in epoch seconds (or null), so the bot can leave a board alone
    # while the user is editing it. Asked without, the old shape.
    modified = request.query.get("modified") == "1"
    found = await asyncio.to_thread(_read_boards, request.app[STORE_KEY], subs, titles, lanes, modified)
    logger.info("boards", extra={"event": "boards_read", "count": len(found)})
    return web.json_response({"boards": found})


async def post_board(request: web.Request) -> web.Response:
    """`POST /v1/boards` (boards.py): apply card operations to one named
    board. Body `{name, if_sha256, ops, changeset}`; the answer is the
    board's new hash. A board that changed since `if_sha256` is a 409
    and nothing is written; any other refusal is the bare 403, its
    reason in the log only. The log carries no name and no card text."""
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    body = _parse_json_body(raw, frozenset({"name", "if_sha256", "ops", "changeset"}))
    if body is None:
        return _json_error("bad_body", 400)
    name, expected, ops, changeset = body["name"], body["if_sha256"], body["ops"], body["changeset"]
    if not isinstance(name, str) or not isinstance(expected, str) or not isinstance(ops, list):
        return _json_error("bad_body", 400)
    if not (isinstance(changeset, str) and _CHANGESET_RE.match(changeset)):
        return _json_error("bad_body", 400)

    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    async with request.app[LOCK_KEY]:
        try:
            rules = await asyncio.to_thread(classes.load_rules, store.vault_path)
            if rules.state != "ok" or name not in rules.task_boards:
                raise knowledge.Refused("boards_unavailable")
            try:
                data = await asyncio.to_thread(paths.read_file, store.vault_path, name)
            except paths.Refused:
                raise knowledge.Refused("symlink") from None
            if data is None:
                raise knowledge.Refused("boards_unavailable")
            if hashlib.sha256(data).hexdigest() != expected:
                _log_refused(request, "board_changed")
                return _json_error("conflict", 409)
            new = await asyncio.to_thread(boards.apply, data, ops, name=name, named=rules.task_boards)
            if new == data:
                return web.json_response({"sha256": expected, "changed": False})
            await asyncio.to_thread(undo_store.precheck_boards, changeset)
            try:
                sha = await asyncio.to_thread(store.put_unchecked, name, new, expected)
            except Conflict:
                _log_refused(request, "board_changed")
                return _json_error("conflict", 409)
            except paths.Refused:
                raise knowledge.Refused("symlink") from None
        except (knowledge.Refused, CapExceeded) as exc:
            _log_refused(request, exc.reason)
            return _refused()
        except OSError:
            return _json_error("io_error", 500)
        await asyncio.to_thread(undo_store.append_board, changeset, FileEntry(name, data, sha))
    kinds: dict[str, int] = {}
    for op in ops:
        kinds[str(op.get("op"))] = kinds.get(str(op.get("op")), 0) + 1
    logger.info(
        "boards",
        extra={"event": "board_write", "count": len(ops), "ops": ",".join(f"{k}:{n}" for k, n in sorted(kinds.items()))},
    )
    return web.json_response({"sha256": sha, "changed": True})


_PLAN_HASH_RE = re.compile(r"^[0-9a-f]{32}$")


def _plan_summary(plan: prune.Plan) -> dict:
    return {
        "plan_hash": plan.plan_hash,
        "config_error": plan.config_error,
        "notes": plan.notes,
        "edges_before": plan.edges_before,
        "edges_after": plan.edges_after,
        "removals": len(plan.removals),
        "files": len(plan.files),
        "unresolved": len(plan.unresolved),
        "orphans": len(plan.orphans),
    }


async def get_graph_prune(request: web.Request) -> web.Response:
    """`GET /v1/graph/prune` (prune.py): the dry run -- the plan's counts,
    its hash, and the report as Markdown. Writes nothing. The log line
    carries counts only."""
    store = request.app[STORE_KEY]
    when = request.app[CLOCK_KEY]().strftime("%Y-%m-%d")
    async with request.app[LOCK_KEY]:
        try:
            plan = await asyncio.to_thread(prune.build_plan, store.vault_path)
        except prune.TooLarge:
            _log_refused(request, "prune_too_large")
            return _refused()
    body = _plan_summary(plan)
    body["report"] = prune.report(plan, when=when)
    logger.info("graph_prune", extra={"event": "graph_prune_plan", "count": body["removals"]})
    return web.json_response(body)


async def post_graph_prune(request: web.Request) -> web.Response:
    """`POST /v1/graph/prune` (prune.py): apply the plan whose hash the
    caller read in a dry run, as one Echo changeset (`purpose: prune`).
    Body `{plan_hash, changeset}`; the answer `{files, removed,
    replayed}`. A plan that no longer matches the vault is 409
    `plan_changed` (nothing written); a replayed changeset id answers
    what it recorded. An empty plan writes nothing and records no
    changeset."""
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    body = _parse_json_body(raw, frozenset({"plan_hash", "changeset"}))
    if body is None:
        return _json_error("bad_body", 400)
    plan_hash, changeset = body["plan_hash"], body["changeset"]
    if not (isinstance(plan_hash, str) and _PLAN_HASH_RE.match(plan_hash)):
        return _json_error("bad_body", 400)
    if not (isinstance(changeset, str) and _CHANGESET_RE.match(changeset)):
        return _json_error("bad_body", 400)
    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    now = lambda: _now_iso(request.app[CLOCK_KEY])  # noqa: E731
    async with request.app[LOCK_KEY]:
        try:
            replay = await asyncio.to_thread(undo_store.prune_replay, changeset)
        except CapExceeded as exc:
            _log_refused(request, exc.reason)
            return _refused()
        if replay is not None:
            return web.json_response({**replay, "replayed": True})
        try:
            plan, written = await asyncio.to_thread(prune.apply_plan, store, plan_hash, now=now)
        except prune.PlanChanged:
            _log_refused(request, "plan_changed")
            return _json_error("plan_changed", 409)
        except prune.TooLarge:
            _log_refused(request, "prune_too_large")
            return _refused()
        except OSError:
            return _json_error("io_error", 500)
        if written:
            entries = [FileEntry(rel, pre, sha) for rel, pre, sha in written]
            await asyncio.to_thread(undo_store.append_prune, changeset, entries, len(plan.removals))
    logger.info("graph_prune", extra={"event": "graph_prune_apply", "count": len(written)})
    return web.json_response({"files": len(written), "removed": len(plan.removals), "replayed": False})


async def get_changes(request: web.Request) -> web.Response:
    changes = await asyncio.to_thread(request.app[UNDO_KEY].list_changes)
    return web.json_response({"changes": changes})


async def undo_changeset(request: web.Request) -> web.Response:
    """`POST /v1/undo?changeset=<id>[&writer=claude|echo]`. The writer
    (default `claude`) must be the changeset's own, in both directions
    (lens L4: Claude's undo tool can never take back Echo's note, nor
    `/lens undo` a Claude write), and each writer's undos count against
    its own hourly cap: the user's `undos_per_hour` for Claude, the
    constant `ECHO_UNDOS_PER_HOUR` for Echo."""
    changeset = request.query.get("changeset", "")
    if not _CHANGESET_RE.match(changeset):
        return _json_error("bad_body", 400)
    writer = request.query.get("writer", CLAUDE)
    if writer not in WRITERS:
        return _json_error("bad_body", 400)
    store = request.app[STORE_KEY]
    undo_store = request.app[UNDO_KEY]
    async with request.app[LOCK_KEY]:
        kind = await asyncio.to_thread(undo_store.kind_of, changeset)
        # A pending link-sentence record (lens_links.py) is settled by its
        # retry or the next boot, never undone by hand.
        if kind is None or await asyncio.to_thread(undo_store.is_pending, changeset):
            return web.json_response(_NOT_FOUND, status=404)
        if kind == "undo":
            _log_refused(request, "undo_of_undo")
            return _refused()
        if await asyncio.to_thread(undo_store.writer_of, changeset) != writer:
            _log_refused(request, "changeset_writer_mismatch")
            return _refused()
        if writer == ECHO:
            undos_per_hour, cap_reason = ECHO_UNDOS_PER_HOUR, "cap_echo"
        else:
            undos_per_hour = (await asyncio.to_thread(undo_store.limits.get)).undos_per_hour
            cap_reason = "cap_undos"
        if await asyncio.to_thread(undo_store.count_recent, "undo", writer) >= undos_per_hour:
            _log_refused(request, cap_reason)
            return _refused()
        entries = await asyncio.to_thread(undo_store.files_of, changeset)
        restored = 0
        refused = 0
        recorded: list[FileEntry] = []
        # Reverse chronological: a file written twice in one changeset
        # must have its later write undone first, so each step's CAS
        # check lines up with what the step before it just restored.
        for entry in reversed(entries):
            ok, record = await asyncio.to_thread(knowledge.undo_one, store, entry)
            if ok:
                restored += 1
                if record is not None:
                    recorded.append(record)
            else:
                refused += 1
        # Folders this changeset created (rev. 3): removed deepest first,
        # only if still empty after the file restores above -- a
        # non-empty one (a later write, or your own new file, landed in
        # it) is silently left in place.
        folders = await asyncio.to_thread(undo_store.folders_of, changeset)
        for folder in reversed(folders):
            await asyncio.to_thread(knowledge.remove_folder_if_empty, store, folder)
        if recorded:
            undo_id = undo_store.new_undo_id()
            await asyncio.to_thread(undo_store.append, undo_id, "undo", recorded, writer=writer)
            await asyncio.to_thread(undo_store.mark_undone, changeset)
    logger.info("knowledge_undo", extra={"event": "knowledge_undo", "count": restored})
    return web.json_response({"restored": restored, "refused": refused})


# -- the code window (code.py): read-only, registered only when on ---------


class _BadBody(Exception):
    pass


def _code_roots(raw: Any) -> list[str]:
    """The roots list, each parsed like any path. `_BadBody` for a wrong
    shape, `paths.Malformed` for a malformed root."""
    if not isinstance(raw, list) or len(raw) > CODE_ROOTS_MAX:
        raise _BadBody
    if not all(isinstance(item, str) for item in raw):
        raise _BadBody
    return [paths.parse_rel(item) for item in raw]


async def post_code_tree(request: web.Request) -> web.Response:
    """`POST /v1/code/tree`: body `{roots}`, answer `{files, truncated}`
    (code.build_tree). The log line carries the entry count only."""
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    body = _parse_json_body(raw, frozenset({"roots"}))
    if body is None:
        return _json_error("bad_body", 400)
    try:
        roots = _code_roots(body["roots"])
    except _BadBody:
        return _json_error("bad_body", 400)
    except paths.Malformed:
        return _json_error("malformed_path", 400)
    try:
        tree = await asyncio.to_thread(code.build_tree, request.app[STORE_KEY].vault_path, roots)
    except code.SettingsUnusable:
        return _json_error("settings_unusable", 409)
    logger.info("code_tree", extra={"event": "code_tree", "count": len(tree["files"])})
    return web.json_response(tree)


async def post_code_file(request: web.Request) -> web.Response:
    """`POST /v1/code/file`: body `{path, roots}`, answer `{path, class,
    sha256, text}` (code.read_file). Every refusal is the one 404."""
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    body = _parse_json_body(raw, frozenset({"path", "roots"}))
    if body is None or not isinstance(body["path"], str):
        return _json_error("bad_body", 400)
    try:
        roots = _code_roots(body["roots"])
        rel = paths.parse_rel(body["path"])
    except _BadBody:
        return _json_error("bad_body", 400)
    except paths.Malformed:
        return _json_error("malformed_path", 400)
    try:
        found = await asyncio.to_thread(code.read_file, request.app[STORE_KEY].vault_path, rel, roots)
    except code.SettingsUnusable:
        return _json_error("settings_unusable", 409)
    if found is None:
        return web.json_response(_NOT_FOUND, status=404)
    return web.json_response(found)


def _limits_json(current: limits_mod.Limits) -> dict:
    return {
        "values": current.as_json(),
        "defaults": limits_mod.DEFAULTS.as_json(),
        "bounds": {k: [spec.min, spec.max] for k, spec in limits_mod.SPECS.items()},
    }


async def get_limits(request: web.Request) -> web.Response:
    current = await asyncio.to_thread(request.app[UNDO_KEY].limits.get)
    return web.json_response(_limits_json(current))


async def put_limits(request: web.Request) -> web.Response:
    """Replace the caps with the body's keys over the defaults (never
    over the stored values): the bot always sends its full set, so a
    key it leaves out is a key it wants back at the default."""
    try:
        raw = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _json_error("bad_body", 400)
    try:
        new = limits_mod.validate(raw)
    except limits_mod.Invalid:
        return _json_error("bad_body", 400)
    store = request.app[UNDO_KEY].limits
    async with request.app[LOCK_KEY]:
        await asyncio.to_thread(store.put, new)
    logger.info("limits_set", extra={"event": "limits_set"})
    return web.json_response(_limits_json(new))


def make_app(
    *,
    token: str,
    store: Store,
    manifest_: Manifest,
    status_source: StatusSource,
    undo_store: UndoStore,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    code_access: bool = False,
    lens_links: bool = False,
) -> web.Application:
    app = web.Application(
        middlewares=[log_requests, require_token],
        client_max_size=BODY_MAX_BYTES + 4096,
    )
    app[TOKEN_KEY] = token.encode("utf-8")
    app[STORE_KEY] = store
    app[MANIFEST_KEY] = manifest_
    app[LOCK_KEY] = asyncio.Lock()
    app[SCAN_LOCK_KEY] = asyncio.Lock()
    app[STATUS_KEY] = status_source
    app[UNDO_KEY] = undo_store
    app[CLOCK_KEY] = clock
    app[CODE_ACCESS_KEY] = code_access
    app[LENS_LINKS_KEY] = lens_links
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/v1/status", status)
    app.router.add_get("/v1/manifest", manifest)
    app.router.add_get("/v1/file", get_file)
    app.router.add_put("/v1/file", put_file)
    app.router.add_delete("/v1/file", delete_file)
    app.router.add_post("/v1/purge", purge)
    app.router.add_get("/v1/knowledge", get_knowledge)
    app.router.add_put("/v1/knowledge", put_knowledge)
    app.router.add_post("/v1/knowledge/rename", rename_knowledge)
    app.router.add_patch("/v1/knowledge/note/properties", patch_knowledge_properties)
    app.router.add_get("/v1/knowledge/tree", get_knowledge_tree)
    app.router.add_get("/v1/knowledge/graph", get_knowledge_graph)
    app.router.add_put("/v1/echo/inbox", put_echo_inbox)
    app.router.add_put("/v1/echo/streams", put_echo_stream)
    app.router.add_get("/v1/boards", get_boards)
    app.router.add_post("/v1/boards", post_board)
    app.router.add_get("/v1/graph/prune", get_graph_prune)
    app.router.add_post("/v1/graph/prune", post_graph_prune)
    app.router.add_get("/v1/changes", get_changes)
    app.router.add_post("/v1/undo", undo_changeset)
    app.router.add_get("/v1/limits", get_limits)
    app.router.add_put("/v1/limits", put_limits)
    if code_access:
        app.router.add_post("/v1/code/tree", post_code_tree)
        app.router.add_post("/v1/code/file", post_code_file)
    if lens_links:
        app.router.add_post("/v1/echo/links", post_echo_links)
    return app
