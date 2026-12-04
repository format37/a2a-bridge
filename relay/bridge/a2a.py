"""The A2A v1.0 face of the relay, built on the official SDK.

The SDK owns the JSON-RPC binding: parsing, the A2A-Version check, error codes and
serialisation. We implement its `RequestHandler` interface directly instead of an
`AgentExecutor`, because no agent runs inside the relay: a task is stored as
SUBMITTED and the addressed agent pulls it later through the worker API.

One handler serves every agent. The agent being addressed is the `{agent}` path
segment; the caller is whoever the bearer token belongs to.
"""

from __future__ import annotations

import asyncio
from typing import Any

from a2a.auth.user import User
from a2a.extensions.common import HTTP_EXTENSION_HEADER, get_requested_extensions
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.request_handler import RequestHandler, validate_request_params
from a2a.server.routes import ServerCallContextBuilder, create_jsonrpc_routes
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import (
    A2AError,
    ExtendedAgentCardNotConfiguredError,
    InvalidParamsError,
    PushNotificationNotSupportedError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from google.protobuf.json_format import MessageToDict, ParseDict
from starlette.exceptions import HTTPException
from starlette.requests import Request

from . import __version__
from .core import Bridge, BridgeError

ERRORS: dict[str, type[A2AError]] = {
    "not_found": TaskNotFoundError,
    "terminal": UnsupportedOperationError,
    "not_cancelable": TaskNotCancelableError,
}


class Notifier:
    """Wakes long-polls when something changed. Single event loop, so no locks."""

    def __init__(self) -> None:
        self._waiters: set[asyncio.Event] = set()

    def notify(self) -> None:
        for ev in list(self._waiters):
            ev.set()

    async def wait(self, timeout: float) -> bool:
        ev = asyncio.Event()
        self._waiters.add(ev)
        try:
            await asyncio.wait_for(ev.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            self._waiters.discard(ev)


class AgentUser(User):
    def __init__(self, name: str):
        self._name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name


class BridgeContextBuilder(ServerCallContextBuilder):
    def __init__(self, bridge: Bridge):
        self.bridge = bridge

    def build(self, request: Request) -> ServerCallContext:
        caller = request.scope.get("state", {}).get("agent")
        target = request.path_params.get("agent", "")
        if not caller:
            raise HTTPException(401)
        if not self.bridge.get_agent(target):
            raise HTTPException(404, "no such agent")
        return ServerCallContext(
            user=AgentUser(caller),
            state={"headers": dict(request.headers), "caller": caller, "target": target},
            requested_extensions=get_requested_extensions(request.headers.getlist(HTTP_EXTENSION_HEADER)),
        )


def _a2a_error(e: BridgeError) -> Exception:
    if e.kind == "rate_limited":
        return HTTPException(429, e.message, headers={"Retry-After": str(e.retry_after or 60)})
    return ERRORS.get(e.kind, InvalidParamsError)(message=e.message)


def _task(task: dict[str, Any]) -> pb.Task:
    return ParseDict(task, pb.Task())


class BridgeRequestHandler(RequestHandler):
    def __init__(self, bridge: Bridge, notifier: Notifier):
        self.bridge = bridge
        self.notifier = notifier

    @staticmethod
    def _ids(context: ServerCallContext) -> tuple[str, str]:
        return context.state["caller"], context.state["target"]

    @validate_request_params
    async def on_message_send(self, params: pb.SendMessageRequest, context: ServerCallContext) -> pb.Task:
        caller, target = self._ids(context)
        message = MessageToDict(params.message)
        metadata = MessageToDict(params.metadata) if params.HasField("metadata") else {}
        try:
            task = self.bridge.send_message(caller, target, message, metadata)
        except BridgeError as e:
            raise _a2a_error(e) from None
        self.notifier.notify()
        # The addressed agent is never live inside the relay, so the reply is always the
        # stored task (as with returnImmediately); the caller polls GetTask for the outcome.
        cfg = params.configuration
        if params.HasField("configuration") and cfg.HasField("history_length"):
            if cfg.history_length <= 0:
                task.pop("history", None)
            else:
                task["history"] = task.get("history", [])[-cfg.history_length :]
        return _task(task)

    @validate_request_params
    async def on_get_task(self, params: pb.GetTaskRequest, context: ServerCallContext) -> pb.Task | None:
        caller, target = self._ids(context)
        history = params.history_length if params.HasField("history_length") else None
        try:
            return _task(self.bridge.get_task(caller, params.id, history, peer=target))
        except BridgeError as e:
            raise _a2a_error(e) from None

    async def on_list_tasks(
        self, params: pb.ListTasksRequest, context: ServerCallContext
    ) -> pb.ListTasksResponse:
        caller, target = self._ids(context)
        after = None
        if params.HasField("status_timestamp_after"):
            ts = params.status_timestamp_after
            after = ts.seconds + ts.nanos / 1e9
        try:
            page = self.bridge.list_tasks(
                caller,
                peer=target,
                context_id=params.context_id or None,
                state=pb.TaskState.Name(params.status) if params.status else None,
                after_ts=after,
                page_size=params.page_size if params.HasField("page_size") else 50,
                page_token=params.page_token,
                history_length=params.history_length if params.HasField("history_length") else 0,
                include_artifacts=params.include_artifacts if params.HasField("include_artifacts") else False,
            )
        except BridgeError as e:
            raise _a2a_error(e) from None
        return ParseDict(page, pb.ListTasksResponse())

    @validate_request_params
    async def on_cancel_task(self, params: pb.CancelTaskRequest, context: ServerCallContext) -> pb.Task | None:
        caller, _ = self._ids(context)
        try:
            task = self.bridge.cancel_task(caller, params.id)
        except BridgeError as e:
            raise _a2a_error(e) from None
        self.notifier.notify()
        return _task(task)

    # Streaming and push need a live agent or a reachable webhook; the cards say so too.

    async def on_message_send_stream(self, params, context):  # type: ignore[override]
        raise UnsupportedOperationError(message="streaming is not supported; poll GetTask")
        yield  # pragma: no cover

    async def on_subscribe_to_task(self, params, context):  # type: ignore[override]
        raise UnsupportedOperationError(message="streaming is not supported; poll GetTask")
        yield  # pragma: no cover

    async def on_create_task_push_notification_config(self, params, context):  # type: ignore[override]
        raise PushNotificationNotSupportedError

    async def on_get_task_push_notification_config(self, params, context):  # type: ignore[override]
        raise PushNotificationNotSupportedError

    async def on_list_task_push_notification_configs(self, params, context):  # type: ignore[override]
        raise PushNotificationNotSupportedError

    async def on_delete_task_push_notification_config(self, params, context):  # type: ignore[override]
        raise PushNotificationNotSupportedError

    async def on_get_extended_agent_card(self, params, context):  # type: ignore[override]
        raise ExtendedAgentCardNotConfiguredError


def build_card(agent: dict[str, Any], base_url: str) -> pb.AgentCard:
    name = agent["name"]
    modes = ["text/plain", "application/json", "application/pdf", "application/octet-stream"]
    return ParseDict(
        {
            "name": name,
            "description": agent["description"] or f"{name} on the A2A bridge",
            "version": __version__,
            "supportedInterfaces": [
                {"url": f"{base_url}/agents/{name}/rpc", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
            ],
            "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
            "securitySchemes": {
                "bearer": {
                    "httpAuthSecurityScheme": {
                        "scheme": "Bearer",
                        "description": "Per-agent bridge token. The token decides who the caller is.",
                    }
                }
            },
            "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
            "defaultInputModes": modes,
            "defaultOutputModes": modes,
            "skills": agent["skills"],
        },
        pb.AgentCard(),
    )


def jsonrpc_routes(bridge: Bridge, notifier: Notifier) -> list:
    return create_jsonrpc_routes(
        BridgeRequestHandler(bridge, notifier),
        rpc_url="/agents/{agent}/rpc",
        context_builder=BridgeContextBuilder(bridge),
    )
