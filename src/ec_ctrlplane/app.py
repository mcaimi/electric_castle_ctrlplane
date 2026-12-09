"""ASGI application: the backend and gateway proxy plus the built web UI, when configured."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from ec_ctrlplane import __version__
from ec_ctrlplane.backends import BackendRegistry
from ec_ctrlplane.config import Settings
from ec_ctrlplane.gateways import GatewayRegistry
from ec_ctrlplane.proxy import build_router
from ec_ctrlplane.spa import mount_spa


def create_app(
    settings: Settings,
    *,
    static_dir: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.backends = BackendRegistry.from_settings(settings.backends, transport)
        app.state.gateways = GatewayRegistry.from_settings(settings.gateways, transport)
        try:
            yield
        finally:
            await app.state.backends.aclose()
            await app.state.gateways.aclose()

    app = FastAPI(
        title="electric_castle console",
        version=__version__,
        lifespan=lifespan,
        # Under /ui-api so they are served before the SPA fallback and proxied by the UI dev server.
        openapi_url="/ui-api/openapi.json",
        docs_url="/ui-api/docs",
        redoc_url=None,
        # No OAuth flows; the default would register /docs/oauth2-redirect over the SPA.
        swagger_ui_oauth2_redirect_url=None,
    )
    app.include_router(build_router())

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    if static_dir is None:
        static_dir = settings.server.ui_dir
    mount_spa(app, static_dir.expanduser() if static_dir is not None else None)
    return app
