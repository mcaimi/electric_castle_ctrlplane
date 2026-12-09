"""Same-origin reverse proxy to electric_castle backends and gateway admin APIs.

Each upstream's API key is injected server-side and never reaches the browser.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from ec_ctrlplane.backends import Backend, BackendRegistry, BackendStatus
from ec_ctrlplane.config import UpstreamSettings
from ec_ctrlplane.gateways import Gateway, GatewayRegistry, GatewayStatus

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
    "x-api-key",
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
# Backend operations that wait for slow work before answering; proxied with `slow_timeout_s`.
_SLOW_BACKEND_CALLS = [
    ("POST", re.compile(r"^/api/v1/runtimes(/[^/]+)?/rescan$")),
    ("POST", re.compile(r"^/api/v1/gpus/rescan$")),
]


class Upstream(Protocol):
    @property
    def settings(self) -> UpstreamSettings: ...

    @property
    def client(self) -> httpx.AsyncClient: ...

    @property
    def key_error(self) -> str | None: ...

    @property
    def id(self) -> str: ...

    def auth_headers(self) -> dict[str, str]: ...


def error_response(status: int, code: str, message: str, **details: Any) -> JSONResponse:
    """Error in the same envelope electric_castle uses."""
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "details": details}},
    )


def build_router() -> APIRouter:
    router = APIRouter(prefix="/ui-api")

    @router.get("/backends", response_model=list[BackendStatus], tags=["backends"])
    async def list_backends(request: Request) -> list[BackendStatus]:
        """Status of every configured backend."""
        registry: BackendRegistry = request.app.state.registry
        return await registry.statuses()

    @router.get("/backends/{backend_id}", response_model=BackendStatus, tags=["backends"])
    async def get_backend(backend_id: str, request: Request) -> Response | BackendStatus:
        """Status of one backend; `?refresh=1` bypasses the cache."""
        backend = _lookup(request, backend_id)
        if backend is None:
            return _unknown(backend_id)
        return await backend.status(refresh=request.query_params.get("refresh") == "1")

    @router.get("/backends/{backend_id}/readyz", tags=["backends"])
    async def readyz(backend_id: str, request: Request) -> Response:
        """The backend's readiness, passed through."""
        backend = _lookup(request, backend_id)
        if backend is None:
            return _unknown(backend_id)
        return await _forward(backend, request, "/readyz", require_key=False)

    async def proxy(backend_id: str, path: str, request: Request) -> Response:
        """The backend's `/api/v1/{path}`, with the backend's API key injected."""
        backend = _lookup(request, backend_id)
        if backend is None:
            return _unknown(backend_id)
        upstream_path = f"/api/v1/{path}"
        timeout_s = backend.settings.slow_timeout_s if _is_slow(request, upstream_path) else None
        return await _forward(backend, request, upstream_path, timeout_s=timeout_s)

    _add_passthrough(router, "/backends/{backend_id}/api/v1/{path:path}", proxy, "backends")

    @router.get("/gateways", response_model=list[GatewayStatus], tags=["gateways"])
    async def list_gateways(request: Request) -> list[GatewayStatus]:
        """Status of every configured gateway."""
        gateways: GatewayRegistry = request.app.state.gateways
        return await gateways.statuses()

    @router.get("/gateways/{gateway_id}", response_model=GatewayStatus, tags=["gateways"])
    async def get_gateway(gateway_id: str, request: Request) -> Response | GatewayStatus:
        """Status of one gateway; `?refresh=1` bypasses the cache."""
        gateway = _lookup_gateway(request, gateway_id)
        if gateway is None:
            return _unknown_gateway(gateway_id)
        return await gateway.status(refresh=request.query_params.get("refresh") == "1")

    @router.get("/gateways/{gateway_id}/openapi.json", tags=["gateways"])
    async def gateway_openapi(gateway_id: str, request: Request) -> Response:
        """The gateway's OpenAPI document, passed through unchanged."""
        gateway = _lookup_gateway(request, gateway_id)
        if gateway is None:
            return _unknown_gateway(gateway_id)
        return await _forward(gateway, request, "/openapi.json", require_key=False)

    async def gateway_admin(gateway_id: str, path: str, request: Request) -> Response:
        """The gateway's `/admin/{path}`, with the gateway's admin key injected."""
        gateway = _lookup_gateway(request, gateway_id)
        if gateway is None:
            return _unknown_gateway(gateway_id)
        return await _forward(gateway, request, f"/admin/{path}")

    # Only the gateway admin API is exposed; its public API is served by the gateway itself.
    _add_passthrough(router, "/gateways/{gateway_id}/admin/{path:path}", gateway_admin, "gateways")

    return router


def _add_passthrough(
    router: APIRouter, path: str, endpoint: Callable[..., Awaitable[Response]], tag: str
) -> None:
    """One route per method, so each gets its own OpenAPI operation id."""
    for method in _METHODS:
        router.add_api_route(path, endpoint, methods=[method], tags=[tag])


def _is_slow(request: Request, upstream_path: str) -> bool:
    return any(
        request.method == method and pattern.match(upstream_path)
        for method, pattern in _SLOW_BACKEND_CALLS
    )


def _lookup(request: Request, backend_id: str) -> Backend | None:
    registry: BackendRegistry = request.app.state.registry
    return registry.get(backend_id)


def _unknown(backend_id: str) -> JSONResponse:
    return error_response(
        404, "backend_not_found", f"unknown backend {backend_id!r}", backend_id=backend_id
    )


def _lookup_gateway(request: Request, gateway_id: str) -> Gateway | None:
    gateways: GatewayRegistry = request.app.state.gateways
    return gateways.get(gateway_id)


def _unknown_gateway(gateway_id: str) -> JSONResponse:
    return error_response(
        404, "gateway_not_found", f"unknown gateway {gateway_id!r}", gateway_id=gateway_id
    )


async def _forward(
    target: Upstream,
    request: Request,
    upstream_path: str,
    *,
    require_key: bool = True,
    timeout_s: float | None = None,
) -> Response:
    kind = target.settings.kind
    if target.key_error and require_key:
        return error_response(503, f"{kind}_misconfigured", target.key_error)
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _DROP_REQUEST_HEADERS}
    headers.update(target.auth_headers())
    upstream = target.client.build_request(
        request.method,
        upstream_path,
        params=request.url.query,
        headers=headers,
        content=await request.body(),
        # None keeps the client's default (`timeout_s`).
        timeout=timeout_s if timeout_s is not None else httpx.USE_CLIENT_DEFAULT,
    )
    id_detail = {f"{kind}_id": target.id}
    try:
        resp = await target.client.send(upstream, stream=True)
    except httpx.TimeoutException:
        return error_response(
            504, f"{kind}_timeout", f"{kind} {target.id!r} timed out", **id_detail
        )
    except httpx.HTTPError:
        return error_response(
            502, f"{kind}_unreachable", f"{kind} {target.id!r} is unreachable", **id_detail
        )
    response_headers = {
        k: v for k, v in resp.headers.items() if k.lower() not in _DROP_RESPONSE_HEADERS
    }
    # Location points at the upstream; rewrite it to the proxied path.
    location = response_headers.get("location")
    if location:
        response_headers["location"] = _rewrite_location(target, location)
    return StreamingResponse(
        resp.aiter_raw(),
        status_code=resp.status_code,
        headers=response_headers,
        background=BackgroundTask(resp.aclose),
    )


def _rewrite_location(target: Upstream, location: str) -> str:
    prefix = f"/ui-api/{target.settings.kind}s/{target.id}"
    base_url = target.settings.base_url
    if location.startswith(base_url):
        location = location[len(base_url) :]
    return prefix + location if location.startswith("/") else location
