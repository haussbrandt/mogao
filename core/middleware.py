import hmac
import os
import re
import secrets
import time
from urllib.parse import quote, urlencode

import bcrypt
from fastapi import Request, Response
from fastapi.responses import RedirectResponse
from starlette._utils import get_route_path
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import Receive, Scope, Send

from core.config import settings

COOKIE_NAME = "session"
SESSION_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
ADMIN_HASH = os.environ.get("MOGAO_ADMIN_HASH", "").strip().encode()
SESSION_SECRET = os.environ.get("MOGAO_SESSION_SECRET", "")
if settings.server.authentication:
    for name in ("MOGAO_ADMIN_HASH", "MOGAO_SESSION_SECRET"):
        if not os.environ.get(name, "").strip():
            raise RuntimeError(f"{name} must be set in .env. Run ./quickstart.sh.")
    # Check the full bcrypt encoding, including the salt and checksum padding bits.
    # checkpw alone treats a truncated checksum like an incorrect password.
    if not re.fullmatch(
        rb"\$2[abxy]\$(?:0[4-9]|[12][0-9]|3[01])\$"
        rb"[./A-Za-z0-9]{21}[.Oeu][./A-Za-z0-9]{30}[.CGKOSWaeimquy26]",
        ADMIN_HASH,
    ):
        raise RuntimeError(
            "Invalid bcrypt hash in MOGAO_ADMIN_HASH. Clear its value in .env "
            "and run ./quickstart.sh to set a new password."
        )
    if len(SESSION_SECRET.strip()) < 32:
        raise RuntimeError("MOGAO_SESSION_SECRET must contain at least 32 characters.")

# Changing the password hash invalidates every session on the next startup.
SESSION_KEY = hmac.digest(SESSION_SECRET.encode(), ADMIN_HASH, "sha256")


def password_matches(password: str) -> bool:
    encoded = password.encode()
    return 0 < len(encoded) <= 72 and bcrypt.checkpw(encoded, ADMIN_HASH)


def _signature(payload: str) -> str:
    return hmac.digest(SESSION_KEY, payload.encode(), "sha256").hex()


def _cookie_mode() -> str:
    return "1" if settings.server.secure_cookies else "0"


def set_session_cookie(response: Response) -> None:
    expires_at = int(time.time()) + SESSION_MAX_AGE
    payload = f"{secrets.token_hex(32)}.{_cookie_mode()}.{expires_at}"
    response.set_cookie(
        key=COOKIE_NAME,
        value=f"{payload}.{_signature(payload)}",
        max_age=SESSION_MAX_AGE,
        httponly=True,
        secure=settings.server.secure_cookies,
        samesite="lax",
    )


def session_seconds_left(request: Request) -> int:
    cookie = request.cookies.get(COOKIE_NAME)
    if not cookie:
        return 0
    try:
        payload, signature = cookie.rsplit(".", 1)
        if not secrets.compare_digest(_signature(payload), signature):
            return 0
        _, mode, expiration = payload.split(".")
        if mode != _cookie_mode():
            return 0
        return int(expiration) - int(time.time())
    except (ValueError, TypeError):
        return 0


PUBLIC_PATHS = {
    "/login",
    "/static/android-chrome-192x192.png",
    "/static/login.css",
    "/static/page.css",
    "/static/site.webmanifest",
    "/static/variables.css",
}
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
REQUEST_HEADER = "X-Mogao-Request"


class PlaybackGZipMiddleware(GZipMiddleware):
    """Skip gzip for video fragments and already-compressed fonts."""

    _video_fragment = re.compile(r"/video/stream/playback/[^/]+/[^/]+/video/[0-9]+")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = get_route_path(scope) if scope["type"] == "http" else ""
        if path.endswith(".woff2") and path.startswith(
            ("/static/fonts/", "/video/static/fonts/")
        ):
            # Library pages request many font subsets at once. Recompressing
            # them blocks the event loop while coverage requests are waiting.
            await self.app(scope, receive, send)
            return
        if self._video_fragment.fullmatch(path):
            # Even Content-Encoding: identity leaves headers buffered by gzip.
            # A disconnect before the first chunk then makes BaseHTTPMiddleware
            # report "No response returned." Authentication still wraps us.
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if (
            request.method in WRITE_METHODS
            and request.headers.get(REQUEST_HEADER) != "1"
        ):
            return Response(content="Request header required", status_code=403)

        path = get_route_path(request.scope)
        if not settings.server.authentication or path in PUBLIC_PATHS:
            return await call_next(request)

        remaining = session_seconds_left(request)
        if remaining <= 0:
            if request.method == "GET" and (
                path == "/" or "text/html" in request.headers.get("accept", "")
            ):
                target = quote(path)
                if request.url.query:
                    target += "?" + request.url.query
                login = "/login"
                if target != "/":
                    login += "?" + urlencode({"next": target})
                return RedirectResponse(login, status_code=303)
            return Response("Authentication required", status_code=401)

        response = await call_next(request)
        if remaining <= SESSION_MAX_AGE // 2:
            set_session_cookie(response)
        return response
