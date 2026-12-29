"""Who may talk to the desktop server: this machine, from its own pages.

The server has no login, and it can read any file of the user's, open paths and
spend cloud credit. Binding to loopback is not enough on its own: a web page can
rebind its hostname to 127.0.0.1 (refused by the `Host` check), or simply post
to the server from the user's browser (refused by the `Origin` check).
"""

from __future__ import annotations

import re

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_LOOPBACK = r"(localhost|127\.0\.0\.1|\[::1\])(:\d+)?"
_HOST_RE = re.compile(_LOOPBACK, re.IGNORECASE)
ORIGIN_REGEX = rf"^https?://{_LOOPBACK}$"
_ORIGIN_RE = re.compile(ORIGIN_REGEX, re.IGNORECASE)
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Host names accepted on top of loopback. Empty outside the test suite, whose
# in-process clients call themselves "test" and "testserver".
EXTRA_ALLOWED_HOSTS: frozenset[str] = frozenset()


class LoopbackGuard:
    """Pure ASGI, so it covers websockets as well as HTTP.

    Starlette's `TrustedHostMiddleware` splits `Host` on ":" and so cannot
    express `[::1]`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = {name: value.decode("latin-1") for name, value in scope["headers"]}
        host = headers.get(b"host", "")
        origin = headers.get(b"origin")
        is_websocket = scope["type"] == "websocket"

        if not (_HOST_RE.fullmatch(host) or host in EXTRA_ALLOWED_HOSTS):
            status, reason = 400, "host not allowed"
        elif (
            origin is not None
            # A websocket is a GET that CORS does not protect.
            and (is_websocket or scope["method"] not in _SAFE_METHODS)
            and not _ORIGIN_RE.match(origin)
        ):
            status, reason = 403, "origin not allowed"
        else:
            await self.app(scope, receive, send)
            return

        if is_websocket:
            await send({"type": "websocket.close", "code": 1008, "reason": reason})
        else:
            await PlainTextResponse(reason, status_code=status)(scope, receive, send)
