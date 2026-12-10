"""The Telegram Mini App's sign-in and page (docs/miniapp/README.md).

Two routes, registered by `setup_miniapp` only when MINIAPP_ENABLED:

- `GET /app` serves `static/miniapp.html`. Its headers come from
  app/web/security.py, which lets Telegram Web (and only it) frame this
  one page; every other page stays unframeable.
- `POST /api/miniapp/session` exchanges Telegram's `initData` for a
  short-lived web session, returned in the JSON body (not a cookie: a
  cookie inside Telegram's webviews and Telegram Web's third-party iframe
  is unreliable at best). The page sends it back as
  `Authorization: Bearer ...`; app/web/http.py's `_request_token` reads
  it, and app/web/security.py exempts such a request from the CSRF check
  that only cookies need.

**What initData proves.** Telegram signs it with a key derived from the
bot token (HMAC-SHA256 with key "WebAppData"), so only Telegram and this
server can produce a valid one. On top of the signature we require:

- `auth_date` no older than MINIAPP_AUTH_MAX_AGE_S (and not in the
  future by more than a minute's clock skew), so a leaked initData
  string is useless soon after;
- `user.id == ALLOWED_CHAT_ID`: Echo has exactly one user, and a Mini
  App opened by anyone else (from a forwarded link, say) gets nothing.

The token, the initData and the user's name are never logged; failures
log a reason code only.
"""

from __future__ import annotations

import datetime
import json
import logging
from dataclasses import dataclass
from urllib.parse import parse_qsl

from aiogram.utils.web_app import check_webapp_signature
from aiohttp import web

from app.config import Settings
from app.core.clock import Clock
from app.web import auth
from app.web.http import _json, _rate_limited, _read_body

logger = logging.getLogger(__name__)

# A session from initData lives this long at most. The Mini App signs in
# afresh every time it is opened, so it never needs the browser's 14 days.
MINIAPP_SESSION_LIFETIME = datetime.timedelta(hours=12)
# initData is a query string of a handful of short fields; anything this
# long is not one.
MAX_INIT_DATA_LEN = 4096
# Tolerated clock skew for an auth_date slightly ahead of ours.
FUTURE_SKEW_S = 60


@dataclass(frozen=True)
class InitDataError(Exception):
    reason: str


def verify_init_data(init_data: str, *, settings: Settings, clock: Clock) -> int:
    """The Telegram user id `init_data` was signed for, after every check
    above. Raises InitDataError(reason) otherwise; `reason` is a short
    code, safe to log."""
    if not init_data or len(init_data) > MAX_INIT_DATA_LEN:
        raise InitDataError("malformed")
    try:
        signed = check_webapp_signature(settings.TELEGRAM_BOT_TOKEN, init_data)
    except ValueError:
        raise InitDataError("malformed") from None
    if not signed:
        raise InitDataError("signature")

    fields = dict(parse_qsl(init_data, strict_parsing=True))
    try:
        auth_date = int(fields["auth_date"])
    except (KeyError, ValueError):
        raise InitDataError("malformed") from None
    age = clock.now_utc().timestamp() - auth_date
    if age > settings.MINIAPP_AUTH_MAX_AGE_S or age < -FUTURE_SKEW_S:
        raise InitDataError("stale")

    try:
        user = json.loads(fields["user"])
        user_id = int(user["id"])
    except (KeyError, ValueError, TypeError):
        raise InitDataError("malformed") from None
    if user_id != settings.ALLOWED_CHAT_ID:
        raise InitDataError("user")
    return user_id


def _log(event: str, **extra) -> None:
    logger.info(event, extra={"event": event, "route": "miniapp", **extra})


async def page(request: web.Request) -> web.StreamResponse:
    from app.web.routes import STATIC_DIR

    path = STATIC_DIR / "miniapp.html"
    if not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Content-Type": "text/html; charset=utf-8"})


async def session(request: web.Request) -> web.Response:
    app = request.app
    settings: Settings = app["settings"]
    clock: Clock = app["clock"]

    retry = app["web_rate_limiter"].check_miniapp_sign_in()
    if retry is not None:
        return _rate_limited(retry)

    body, error = await _read_body(request)
    if error is not None:
        return error
    init_data = body.get("init_data")
    if not isinstance(init_data, str):
        return _json(400, {"error": "bad_request"})

    try:
        verify_init_data(init_data, settings=settings, clock=clock)
    except InitDataError as exc:
        _log("miniapp_login_fail", reason=exc.reason)
        return _json(401, {"error": "invalid"})

    async with app["sessionmaker"]() as db:
        token, expires_at = await auth.create_session(
            db, clock, settings, via=auth.VIA_MINIAPP, lifetime=MINIAPP_SESSION_LIFETIME
        )
    _log("miniapp_login_ok")
    return _json(200, {"token": token, "expires_at": expires_at.isoformat()})


def setup_miniapp(app: web.Application) -> None:
    """Called from app/web/routes.py's setup_web when MINIAPP_ENABLED."""
    from app.web import miniapp_api, miniapp_knowledge

    app.router.add_get("/app", page)
    app.router.add_post("/api/miniapp/session", session)
    miniapp_api.register(app)
    miniapp_knowledge.register(app)
