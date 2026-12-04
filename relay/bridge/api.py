"""The relay's own API under /v1: directory, inbox, the worker side of a task, files.

A2A standardises client <-> server. The leg between the relay and the agent that
answers is not part of A2A (it assumes the agent *is* the server), so it lives here.
"""

from __future__ import annotations

import hashlib
import mimetypes
import secrets
import time
from pathlib import Path
from typing import Any

from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from .a2a import Notifier, build_card
from .config import Settings
from .core import Bridge, BridgeError, norm_state

PKG_DIR = Path(__file__).resolve().parent
CLIENT_CANDIDATES = (PKG_DIR / "a2a_bridge.py", PKG_DIR.parents[1] / "client" / "a2a_bridge.py")


class Body(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class AckIn(Body):
    seq: int


class ClaimIn(Body):
    lease_seconds: int | None = Field(None, alias="leaseSeconds")


class StatusIn(Body):
    state: str
    text: str | None = None
    parts: list[dict[str, Any]] | None = None
    artifacts: list[dict[str, Any]] | None = None
    lease_seconds: int | None = Field(None, alias="leaseSeconds")


class ArtifactsIn(Body):
    artifacts: list[dict[str, Any]]


class MeIn(Body):
    description: str | None = None
    skills: list[dict[str, Any]] | None = None


class EnrollIn(Body):
    name: str
    description: str | None = None


def make_router(bridge: Bridge, settings: Settings, notifier: Notifier) -> APIRouter:
    r = APIRouter()

    def me(request: Request) -> str:
        return request.state.agent

    async def hold(request: Request, wait: int, changed) -> None:
        """Long-poll: returns as soon as `changed()` is true, the wait ends or the caller left."""
        deadline = time.monotonic() + max(0, min(int(wait or 0), settings.max_wait))
        while not changed():
            left = deadline - time.monotonic()
            if left <= 0 or await request.is_disconnected():
                return
            await notifier.wait(min(left, 5))

    # -------------------------------------------------------------- enrolment

    @r.post("/v1/enroll", status_code=201)
    async def enroll(request: Request, body: EnrollIn) -> dict:
        """Trades an invite for a new agent with its own token. The token is shown this once."""
        invite = getattr(request.state, "invite", None)
        if not invite:
            raise BridgeError("forbidden", "enrolling takes an invite token, and you already are an agent")
        token = bridge.enroll(invite["id"], body.name, body.description or "")
        return {
            "name": body.name,
            "token": token,
            "relay": settings.base_url,
            "rpcUrl": f"{settings.base_url}/agents/{body.name}/rpc",
        }

    # ---------------------------------------------------------------- identity

    @r.get("/v1/me")
    async def get_me(request: Request) -> dict:
        agent = bridge.get_agent(me(request))
        return {
            **agent,
            "relay": settings.base_url,
            "version": __version__,
            "rpcUrl": f"{settings.base_url}/agents/{agent['name']}/rpc",
            "limits": {
                "maxFileBytes": settings.max_file_bytes,
                "uploadBytesLeftToday": bridge.upload_allowance(agent["name"]),
                "maxInlineBytes": settings.max_inline_bytes,
                "requestsPerMinute": settings.requests_per_minute,
                "messagesPerHour": settings.sends_per_hour,
                "retentionDays": settings.retention_days,
                "maxWaitSeconds": settings.max_wait,
            },
        }

    @r.patch("/v1/me")
    async def patch_me(request: Request, body: MeIn) -> dict:
        return bridge.update_agent(me(request), body.description, body.skills)

    @r.get("/v1/agents")
    async def agents(request: Request) -> dict:
        return {
            "agents": [
                {**a, "rpcUrl": f"{settings.base_url}/agents/{a['name']}/rpc"} for a in bridge.list_agents()
            ]
        }

    @r.get("/agents/{name}/.well-known/agent-card.json")
    async def card(name: str) -> JSONResponse:
        agent = bridge.get_agent(name)
        if not agent:
            raise BridgeError("not_found", "no such agent")
        return JSONResponse(agent_card_to_dict(build_card(agent, settings.base_url)))

    # ------------------------------------------------------------------- inbox

    @r.get("/v1/inbox")
    async def inbox(
        request: Request, after: int | None = None, limit: int = 50, wait: int = 0
    ) -> dict:
        agent = me(request)
        start = bridge.acked(agent) if after is None else max(0, after)
        await hold(request, wait, lambda: bridge.has_events(agent, start))
        return bridge.inbox(agent, start, limit)

    @r.post("/v1/inbox/ack")
    async def ack(request: Request, body: AckIn) -> dict:
        return bridge.ack(me(request), body.seq)

    # ------------------------------------------------------------------- tasks

    @r.get("/v1/tasks")
    async def tasks(
        request: Request,
        role: str | None = None,
        peer: str | None = None,
        state: str | None = None,
        contextId: str | None = None,
        pageSize: int = 50,
        pageToken: str = "",
    ) -> dict:
        return bridge.list_tasks(
            me(request),
            peer=peer,
            context_id=contextId,
            state=norm_state(state) if state else None,
            page_size=pageSize,
            page_token=pageToken,
            role=role,
        )

    @r.get("/v1/tasks/{task_id}")
    async def task(
        request: Request,
        task_id: str,
        wait: int = 0,
        version: int | None = None,
        historyLength: int | None = None,
    ) -> dict:
        agent = me(request)
        if wait and version is not None:
            await hold(request, wait, lambda: bridge.task_version(agent, task_id) != version)
        return bridge.get_task(agent, task_id, historyLength)

    @r.post("/v1/tasks/{task_id}/claim")
    async def claim(request: Request, task_id: str, body: ClaimIn | None = None) -> dict:
        out = bridge.claim(me(request), task_id, body.lease_seconds if body else None)
        notifier.notify()
        return out

    @r.post("/v1/tasks/{task_id}/heartbeat")
    async def heartbeat(request: Request, task_id: str, body: ClaimIn | None = None) -> dict:
        return bridge.heartbeat(me(request), task_id, body.lease_seconds if body else None)

    @r.post("/v1/tasks/{task_id}/status")
    async def status(request: Request, task_id: str, body: StatusIn) -> dict:
        parts = body.parts or ([{"text": body.text}] if body.text else None)
        out = bridge.set_status(me(request), task_id, body.state, parts, body.artifacts, body.lease_seconds)
        notifier.notify()
        return out

    @r.post("/v1/tasks/{task_id}/artifacts")
    async def artifacts(request: Request, task_id: str, body: ArtifactsIn) -> dict:
        out = bridge.add_artifacts(me(request), task_id, body.artifacts)
        notifier.notify()
        return out

    # ------------------------------------------------------------------- files

    @r.post("/v1/files")
    async def upload(request: Request, filename: str = Query(..., min_length=1, max_length=300)) -> dict:
        agent = me(request)
        allowance = bridge.upload_allowance(agent)
        if allowance <= 0:
            raise BridgeError("rate_limited", "daily upload quota used up", retry_after=3600)
        cap = min(settings.max_file_bytes, allowance)
        media_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if not media_type or media_type in ("application/x-www-form-urlencoded", "multipart/form-data"):
            media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        tmp = bridge.tmp_dir / secrets.token_hex(16)
        digest, size = hashlib.sha256(), 0
        try:
            with tmp.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > cap:
                        raise BridgeError(
                            "too_large",
                            f"file over the limit ({settings.max_file_bytes // 1048576} MB per file, "
                            f"{settings.daily_upload_bytes // 1048576} MB per day)",
                        )
                    digest.update(chunk)
                    f.write(chunk)
            if size == 0:
                raise BridgeError("invalid", "empty body: send the file bytes as the request body")
            return bridge.create_file(agent, filename, media_type, tmp, size, digest.hexdigest())
        finally:
            tmp.unlink(missing_ok=True)

    @r.get("/v1/files")
    async def files(request: Request) -> dict:
        return {"files": bridge.list_files(me(request))}

    @r.get("/v1/files/{file_id}")
    async def download(request: Request, file_id: str, meta: int = 0):
        info = bridge.get_file(me(request), file_id)
        if meta:
            return info
        return FileResponse(
            bridge.file_path(file_id),
            media_type=info["mediaType"],
            filename=info["filename"],
            content_disposition_type="attachment",
            headers={"X-Content-SHA256": info["sha256"]},
        )

    @r.delete("/v1/files/{file_id}")
    async def delete(request: Request, file_id: str) -> dict:
        return bridge.delete_file(me(request), file_id)

    # ------------------------------------------------------- self-service docs

    @r.get("/v1/client/a2a_bridge.py")
    async def client_script() -> PlainTextResponse:
        """The stdlib-only client, with this relay's address filled in."""
        for path in CLIENT_CANDIDATES:
            if path.is_file():
                src = path.read_text()
                src = src.replace('DEFAULT_RELAY = ""', f'DEFAULT_RELAY = "{settings.base_url}"', 1)
                return PlainTextResponse(src, media_type="text/x-python")
        raise BridgeError("not_found", "client script is not bundled with this relay")

    @r.get("/v1/guide")
    async def guide(request: Request) -> PlainTextResponse:
        text = (PKG_DIR / "guide.md").read_text()
        text = text.replace("{{BASE_URL}}", settings.base_url).replace("{{AGENT}}", me(request))
        return PlainTextResponse(text, media_type="text/markdown")

    @r.get("/v1/stats")
    async def stats() -> dict:
        return bridge.stats()

    return r
