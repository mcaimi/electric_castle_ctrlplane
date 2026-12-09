"""Shared helpers for upstream registries (backends and gateways)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import httpx

from ec_ctrlplane.config import ConfigError, UpstreamSettings

STATUS_TTL_S = 10.0


def describe_error(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx.ConnectError):
        return "connection failed"
    return type(exc).__name__


def bearer_auth_headers(api_key: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


async def cached_status[T](
    *,
    lock: asyncio.Lock,
    status: T | None,
    status_at: float,
    probe: Callable[[], Awaitable[T]],
    refresh: bool,
    ttl_s: float = STATUS_TTL_S,
) -> tuple[T, float]:
    """Return a cached status or refresh it under `lock`. Yields `(status, status_at)`."""
    async with lock:
        fresh = time.monotonic() - status_at < ttl_s
        if status is not None and fresh and not refresh:
            return status, status_at
        new_status = await probe()
        return new_status, time.monotonic()


async def openapi_version(
    client: httpx.AsyncClient,
    path: str,
    headers: dict[str, str] | None = None,
) -> str | None:
    """Read `info.version` from an OpenAPI document. Missing or malformed docs yield None."""
    try:
        resp = await client.get(path, headers=headers or {})
        if resp.status_code == 200:
            version = resp.json().get("info", {}).get("version")
            return version if isinstance(version, str) else None
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    return None


def resolve_api_key(settings: UpstreamSettings) -> tuple[str | None, str | None]:
    """Return `(api_key, key_error)`. Exactly one of the two is set."""
    try:
        return settings.resolve_api_key(), None
    except ConfigError as exc:
        return None, str(exc)


def make_client(
    settings: UpstreamSettings,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings.base_url,
        timeout=settings.timeout_s,
        transport=transport,
        follow_redirects=False,
    )


def build_entries[TSettings: UpstreamSettings, TEntity](
    settings: list[TSettings],
    factory: Callable[..., TEntity],
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[TEntity]:
    """Build upstream entities from settings, resolving keys and creating httpx clients."""
    entries: list[TEntity] = []
    for item in settings:
        key, key_error = resolve_api_key(item)
        client = make_client(item, transport)
        entries.append(factory(settings=item, client=client, api_key=key, key_error=key_error))
    return entries
