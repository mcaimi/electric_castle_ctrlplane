"""Registry of configured electric_castle backends, with status and scope discovery."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from ec_ctrlplane.config import BackendSettings
from ec_ctrlplane.upstream import (
    bearer_auth_headers,
    build_entries,
    cached_status,
    describe_error,
    openapi_version,
)

Scope = Literal["read", "write", "admin"]
SCOPE_ORDER: tuple[Scope, ...] = ("read", "write", "admin")
# Tokens look like ec_<8 hex prefix>_<secret>; the prefix is public (listed by /api-keys).
_TOKEN_PREFIX_RE = re.compile(r"^ec_([0-9a-f]{8})_")


class BackendStatus(BaseModel):
    """Public view of a backend. Never includes the URL or the API key."""

    id: str
    name: str
    reachable: bool
    ready: bool
    version: str | None = None
    scopes: list[Scope] = []
    key_prefix: str | None = None
    error: str | None = None


def expand_scopes(granted: list[str]) -> list[Scope]:
    """Expand granted scopes using the hierarchy admin > write > read."""
    ranks = [i for i, scope in enumerate(SCOPE_ORDER) if scope in granted]
    return list(SCOPE_ORDER[: max(ranks) + 1]) if ranks else []


@dataclass
class Backend:
    settings: BackendSettings
    client: httpx.AsyncClient
    api_key: str | None
    key_error: str | None = None
    _status: BackendStatus | None = None
    _status_at: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def id(self) -> str:
        return self.settings.id

    @property
    def key_prefix(self) -> str | None:
        """Public prefix of the configured key, so the UI can recognise it in key lists."""
        match = _TOKEN_PREFIX_RE.match(self.api_key or "")
        return match.group(1) if match else None

    def auth_headers(self) -> dict[str, str]:
        return bearer_auth_headers(self.api_key)

    async def status(self, *, refresh: bool = False) -> BackendStatus:
        status, self._status_at = await cached_status(
            lock=self._lock,
            status=self._status,
            status_at=self._status_at,
            probe=self._probe,
            refresh=refresh,
        )
        self._status = status
        return status

    async def _probe(self) -> BackendStatus:
        base: dict[str, Any] = {
            "id": self.id,
            "name": self.settings.name,
            "key_prefix": self.key_prefix,
        }
        try:
            ready_resp = await self.client.get("/readyz")
        except httpx.HTTPError as exc:
            return BackendStatus(**base, reachable=False, ready=False, error=describe_error(exc))
        ready = ready_resp.status_code == 200
        version = await openapi_version(self.client, "/api/v1/openapi.json", self.auth_headers())
        if self.key_error:
            return BackendStatus(
                **base, reachable=True, ready=ready, version=version, error=self.key_error
            )
        scopes, error = await self._scopes()
        return BackendStatus(
            **base, reachable=True, ready=ready, version=version, scopes=scopes, error=error
        )

    async def _scopes(self) -> tuple[list[Scope], str | None]:
        """There is no whoami endpoint: an admin-only call tells us the granted scopes."""
        try:
            resp = await self.client.get("/api/v1/api-keys", headers=self.auth_headers())
        except httpx.HTTPError as exc:
            return [], describe_error(exc)
        if resp.status_code == 200:
            return list(SCOPE_ORDER), None
        if resp.status_code == 401:
            return [], "API key rejected"
        if resp.status_code == 403:
            details = _error_details(resp)
            granted = details.get("granted_scopes", [])
            if isinstance(granted, list):
                return expand_scopes([str(s) for s in granted]), None
        return [], f"unexpected scope probe response: HTTP {resp.status_code}"


def _error_details(resp: httpx.Response) -> dict[str, Any]:
    try:
        details = resp.json().get("error", {}).get("details", {})
    except ValueError:
        return {}
    return details if isinstance(details, dict) else {}


class BackendRegistry:
    def __init__(self, backends: list[Backend]) -> None:
        self._backends = {b.id: b for b in backends}

    @classmethod
    def from_settings(
        cls,
        settings: list[BackendSettings],
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> BackendRegistry:
        return cls(build_entries(settings, Backend, transport))

    def get(self, backend_id: str) -> Backend | None:
        return self._backends.get(backend_id)

    def all(self) -> list[Backend]:
        return list(self._backends.values())

    async def statuses(self) -> list[BackendStatus]:
        return list(await asyncio.gather(*(b.status() for b in self.all())))

    async def aclose(self) -> None:
        await asyncio.gather(*(b.client.aclose() for b in self.all()))
