"""App assembly: `uvicorn bridge.app:create_app --factory`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from . import __version__
from .a2a import Notifier, jsonrpc_routes
from .api import make_router
from .config import Settings
from .core import Bridge, BridgeError
from .security import AuthMiddleware

log = logging.getLogger("bridge")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    bridge = Bridge(settings)
    notifier = Notifier()

    async def housekeeping() -> None:
        last_gc = 0.0
        while True:
            await asyncio.sleep(15)
            try:
                if bridge.sweep():
                    notifier.notify()
                if time.time() - last_gc > 3600:
                    last_gc = time.time()
                    gone = bridge.gc()
                    if any(gone.values()):
                        log.info("retention: removed %s", gone)
            except Exception:  # keep the loop alive whatever happens
                log.exception("housekeeping failed")

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(housekeeping())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            notifier.notify()
            bridge.close()

    # No interactive docs and no schema endpoint: nothing to enumerate without a token.
    app = FastAPI(
        title="A2A bridge", version=__version__, lifespan=lifespan,
        docs_url=None, redoc_url=None, openapi_url=None,
    )
    app.state.bridge = bridge
    app.state.notifier = notifier
    app.state.settings = settings

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    app.include_router(make_router(bridge, settings, notifier))
    app.router.routes.extend(jsonrpc_routes(bridge, notifier))

    @app.exception_handler(BridgeError)
    async def bridge_error(request: Request, exc: BridgeError) -> JSONResponse:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return JSONResponse(
            {"error": exc.kind, "message": exc.message}, status_code=exc.http_status, headers=headers
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            {"error": "http_error", "message": str(exc.detail)},
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(x) for x in first.get("loc", []))
        return JSONResponse(
            {"error": "invalid", "message": f"{where}: {first.get('msg', 'bad request')}"}, status_code=400
        )

    app.add_middleware(AuthMiddleware, bridge=bridge, settings=settings)
    return app
