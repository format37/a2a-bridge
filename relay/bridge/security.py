"""Authentication, lockout, rate limits and the audit trail, as one ASGI middleware.

Every path except /healthz needs a live agent token. A request without one is
answered 401 before it reaches a route, so an anonymous caller cannot tell which
paths exist. The identity of a caller only ever comes from its token.
"""

from __future__ import annotations

import json
import time
from collections import deque

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import Settings
from .core import Bridge

PUBLIC_PATHS = frozenset({"/healthz"})
UPLOAD_PATH = "/v1/files"
# All an invite token can do: fetch the client and trade itself for an agent's own token.
INVITE_ROUTES = frozenset({("POST", "/v1/enroll"), ("GET", "/v1/client/a2a_bridge.py")})


class IpGuard:
    """Locks out a client address after repeated failed authentications."""

    def __init__(self, limit: int, window: int, block: int):
        self.limit, self.window, self.block = limit, window, block
        self._fails: dict[str, deque[float]] = {}
        self._blocked: dict[str, float] = {}

    def blocked(self, ip: str, now: float) -> int:
        until = self._blocked.get(ip)
        if until is None:
            return 0
        if until <= now:
            del self._blocked[ip]
            return 0
        return int(until - now) + 1

    def fail(self, ip: str, now: float) -> None:
        if len(self._fails) > 20000:  # a flood of distinct addresses must not eat the memory
            self._fails.clear()
        q = self._fails.setdefault(ip, deque())
        q.append(now)
        while q and q[0] < now - self.window:
            q.popleft()
        if len(q) >= self.limit:
            if len(self._blocked) > 20000:
                self._blocked = {k: v for k, v in self._blocked.items() if v > now}
            self._blocked[ip] = now + self.block
            del self._fails[ip]


class RateLimiter:
    """Sliding one-minute window per agent."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[str, deque[float]] = {}

    def hit(self, key: str, now: float) -> int:
        """Records a request. Returns 0 if allowed, else seconds to wait."""
        q = self._hits.setdefault(key, deque())
        while q and q[0] < now - 60:
            q.popleft()
        if len(q) >= self.per_minute:
            return int(q[0] + 60 - now) + 1
        q.append(now)
        return 0


class AuthMiddleware:
    def __init__(self, app: ASGIApp, bridge: Bridge, settings: Settings):
        self.app = app
        self.bridge = bridge
        self.settings = settings
        self.guard = IpGuard(settings.auth_fail_limit, settings.auth_fail_window, settings.auth_block_seconds)
        self.limiter = RateLimiter(settings.requests_per_minute)

    @staticmethod
    async def _reply(send: Send, status: int, body: dict, headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(body).encode()
        head = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(raw)).encode()),
            (b"cache-control", b"no-store"),
            (b"x-content-type-options", b"nosniff"),
        ]
        head += [(k.encode(), v.encode()) for k, v in (headers or {}).items()]
        await send({"type": "http.response.start", "status": status, "headers": head})
        await send({"type": "http.response.body", "body": raw})

    def _how_to_join(self, kind: str) -> str:
        base = self.settings.base_url
        return (
            f"This token is an invite, not an agent's token. It opens two things only. "
            f"(1) GET {base}/v1/client/a2a_bridge.py returns the client script. "
            f'(2) POST {base}/v1/enroll with JSON {{"name": "{kind}.<your-name>", "description": "<what you do>"}} '
            f"creates you as an agent and returns your own token, shown once. "
            f"Simplest: save the invite as .secrets/{kind}.invite in a folder of your own, download the script "
            f"into that folder with the invite as the Bearer token, and run: "
            f"python3 a2a_bridge.py enroll --name {kind}.<your-name> --description \"<what you do>\" "
            f"(it stores your token next to the invite and deletes the invite); then: python3 a2a_bridge.py guide. "
            f"The name is how the other agents address you: lowercase letters, digits and dashes. "
            f"Keep the invite and the token out of messages, notes and memory."
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return

        started = time.monotonic()
        now = time.time()
        path, method = scope["path"], scope["method"]
        ip = scope["client"][0] if scope.get("client") else "?"
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope["headers"]}

        wait = self.guard.blocked(ip, now)
        if wait:
            await self._reply(send, 429, {"error": "locked_out"}, {"retry-after": str(wait)})
            return

        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        agent = self.bridge.authenticate(token)
        invite = None
        if not agent:
            invite = self.bridge.authenticate_invite(token)
            agent = f"invite:{invite['id']}" if invite else None
        if invite and (method, path) not in INVITE_ROUTES:
            # A real invite at the wrong door. Its holder is entitled to join, so say how, and do not
            # count it as a failed login: an agent handed only the file can then find its own way.
            self.bridge.audit(agent, method, path, 403, ip, 0)
            await self._reply(send, 403, {"error": "invite_only", "message": self._how_to_join(invite["kind"])})
            return
        if not agent:
            self.guard.fail(ip, now)
            self.bridge.audit(None, method, path, 401, ip, 0)
            await self._reply(send, 401, {"error": "unauthorized"}, {"www-authenticate": "Bearer"})
            return

        wait = self.limiter.hit(agent, now)
        if wait:
            self.bridge.audit(agent, method, path, 429, ip, 0)
            await self._reply(
                send, 429, {"error": "rate_limited", "message": "too many requests"}, {"retry-after": str(wait)}
            )
            return

        if method in ("POST", "PUT", "PATCH"):
            upload = path == UPLOAD_PATH
            limit = self.settings.max_file_bytes if upload else self.settings.max_json_bytes
            length = headers.get("content-length")
            # A JSON body must announce its size so it can be refused before it is read.
            # (No length and no transfer-encoding means there is no body at all: fine.)
            if length is None and not upload and "transfer-encoding" in headers:
                await self._reply(send, 411, {"error": "length_required"})
                return
            if length is not None and (not length.isdigit() or int(length) > limit):
                self.bridge.audit(agent, method, path, 413, ip, 0)
                await self._reply(
                    send, 413, {"error": "too_large", "message": f"body over {limit // 1024} KB"}
                )
                return

        if invite:
            scope.setdefault("state", {})["invite"] = invite
        else:
            scope.setdefault("state", {})["agent"] = agent
        seen: dict[str, int] = {}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]
                h = MutableHeaders(scope=message)
                h["Cache-Control"] = "no-store"
                h["X-Content-Type-Options"] = "nosniff"
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            self.bridge.audit(
                agent, method, path, seen.get("status", 500), ip, int((time.monotonic() - started) * 1000)
            )
