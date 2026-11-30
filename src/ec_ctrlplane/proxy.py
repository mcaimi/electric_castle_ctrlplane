"""Same-origin reverse proxy to electric_castle backends, injecting each backend's API key."""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from ec_ctrlplane.backends import Backend, BackendRegistry, BackendStatus

# Request headers never forwarded upstream: hop-by-hop, auth (we inject our own),
# and browser context the backend has no use for.
_DROP_REQUEST_HEADERS = {
    "authorization",
    "connection",
    "content-length",
    "cookie",
    "host",
    "keep-alive",
    "origin",
    "proxy-authorization",
    "referer",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_DROP_RESPONSE_HEADERS = {
    "connection",
    "content-length",
    "keep-alive",
    "set-cookie",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "www-authenticate",
}
_METHODS = ["GET", "POST", "PATCH", "PUT", "DELETE"]


def error_response(status: int, code: str, message: str, **details: Any) -> JSONResponse:
    """Error in the same envelope electric_castle uses."""
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "details": details}},
    )


def build_router() -> APIRouter:
    router = APIRouter(prefix="/ui-api")

    @router.get("/backends", response_model=list[BackendStatus])
    async def list_backends(request: Request) -> list[BackendStatus]:
        registry: BackendRegistry = request.app.state.registry
        return await registry.statuses()

    @router.get("/backends/{backend_id}", response_model=BackendStatus)
    async def get_backend(backend_id: str, request: Request) -> Response | BackendStatus:
        backend = _lookup(request, backend_id)
        if backend is None:
            return _unknown(backend_id)
        return await backend.status(refresh=request.query_params.get("refresh") == "1")

    @router.get("/backends/{backend_id}/readyz")
    async def readyz(backend_id: str, request: Request) -> Response:
        backend = _lookup(request, backend_id)
        if backend is None:
            return _unknown(backend_id)
        return await _forward(backend, request, "/readyz")

    @router.api_route("/backends/{backend_id}/api/v1/{path:path}", methods=_METHODS)
    async def proxy(backend_id: str, path: str, request: Request) -> Response:
        backend = _lookup(request, backend_id)
        if backend is None:
            return _unknown(backend_id)
        return await _forward(backend, request, f"/api/v1/{path}")

    return router


def _lookup(request: Request, backend_id: str) -> Backend | None:
    registry: BackendRegistry = request.app.state.registry
    return registry.get(backend_id)


def _unknown(backend_id: str) -> JSONResponse:
    return error_response(
        404, "backend_not_found", f"unknown backend {backend_id!r}", backend_id=backend_id
    )


async def _forward(backend: Backend, request: Request, upstream_path: str) -> Response:
    if backend.key_error and upstream_path.startswith("/api/"):
        return error_response(503, "backend_misconfigured", backend.key_error)
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _DROP_REQUEST_HEADERS}
    headers.update(backend.auth_headers())
    upstream = backend.client.build_request(
        request.method,
        upstream_path,
        params=request.url.query,
        headers=headers,
        content=await request.body(),
    )
    try:
        resp = await backend.client.send(upstream, stream=True)
    except httpx.TimeoutException:
        return error_response(
            504, "backend_timeout", f"backend {backend.id!r} timed out", backend_id=backend.id
        )
    except httpx.HTTPError:
        return error_response(
            502,
            "backend_unreachable",
            f"backend {backend.id!r} is unreachable",
            backend_id=backend.id,
        )
    response_headers = {
        k: v for k, v in resp.headers.items() if k.lower() not in _DROP_RESPONSE_HEADERS
    }
    # Location points at the backend; rewrite it to the proxied path.
    location = response_headers.get("location")
    if location:
        response_headers["location"] = _rewrite_location(backend, location)
    return StreamingResponse(
        resp.aiter_raw(),
        status_code=resp.status_code,
        headers=response_headers,
        background=BackgroundTask(resp.aclose),
    )


def _rewrite_location(backend: Backend, location: str) -> str:
    prefix = f"/ui-api/backends/{backend.id}"
    if location.startswith(backend.settings.base_url):
        location = location[len(backend.settings.base_url) :]
    return prefix + location if location.startswith("/") else location
