"""ASGI application: the backend and gateway proxy plus the built web UI, when configured."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ec_ctrlplane import __version__
from ec_ctrlplane.backends import BackendRegistry
from ec_ctrlplane.config import Settings
from ec_ctrlplane.gateways import GatewayRegistry
from ec_ctrlplane.proxy import build_router, error_response


def create_app(
    settings: Settings,
    *,
    static_dir: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.registry = BackendRegistry.from_settings(settings.backends, transport)
        app.state.gateways = GatewayRegistry.from_settings(settings.gateways, transport)
        try:
            yield
        finally:
            await app.state.registry.aclose()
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
    _mount_spa(app, static_dir.expanduser() if static_dir is not None else None)
    return app


def _mount_spa(app: FastAPI, static_dir: Path | None) -> None:
    root = static_dir.resolve() if static_dir is not None else None
    if root is not None and (root / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")

    # Sync on purpose: FastAPI runs it in a thread pool, so the filesystem checks don't block.
    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> Response:
        if path.startswith("ui-api/"):
            return error_response(404, "not_found", f"no route for /{path}")
        if root is None:
            return error_response(
                503, "ui_not_configured", "no web UI configured (set server.ui_dir)"
            )
        candidate = (root / path).resolve()
        if path and candidate.is_relative_to(root) and candidate.is_file():
            return FileResponse(candidate)
        index = root / "index.html"
        if index.is_file():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return error_response(
            503,
            "ui_not_built",
            f"no index.html in {root} (run `npm run build` in electric_castle_ui/web)",
        )
