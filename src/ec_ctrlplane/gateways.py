"""Registry of configured electric_castle AI gateways, with status discovery via the admin API."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel

from ec_ctrlplane.config import GatewaySettings
from ec_ctrlplane.upstream import (
    bearer_auth_headers,
    build_entries,
    cached_status,
    describe_error,
    openapi_version,
)


class GatewayStatus(BaseModel):
    """Public view of a gateway. Never includes the admin URL or the admin key."""

    id: str
    name: str
    # Configured address for inference clients; null when not set.
    public_url: str | None = None
    reachable: bool
    authorized: bool = False
    version: str | None = None
    error: str | None = None


@dataclass
class Gateway:
    settings: GatewaySettings
    client: httpx.AsyncClient
    api_key: str | None
    key_error: str | None = None
    _status: GatewayStatus | None = None
    _status_at: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def id(self) -> str:
        return self.settings.id

    def auth_headers(self) -> dict[str, str]:
        return bearer_auth_headers(self.api_key)

    async def status(self, *, refresh: bool = False) -> GatewayStatus:
        status, self._status_at = await cached_status(
            lock=self._lock,
            status=self._status,
            status_at=self._status_at,
            probe=self._probe,
            refresh=refresh,
        )
        self._status = status
        return status

    async def _probe(self) -> GatewayStatus:
        base: dict[str, Any] = {
            "id": self.id,
            "name": self.settings.name,
            "public_url": self.settings.public_base_url,
        }
        try:
            health = await self.client.get("/healthz")
        except httpx.HTTPError as exc:
            return GatewayStatus(**base, reachable=False, error=describe_error(exc))
        if health.status_code != 200:
            return GatewayStatus(
                **base, reachable=False, error=f"health check failed: HTTP {health.status_code}"
            )
        version = await openapi_version(self.client, "/openapi.json")
        if self.key_error:
            return GatewayStatus(**base, reachable=True, version=version, error=self.key_error)
        authorized, error = await self._check_admin_key()
        return GatewayStatus(
            **base, reachable=True, authorized=authorized, version=version, error=error
        )

    async def _check_admin_key(self) -> tuple[bool, str | None]:
        try:
            resp = await self.client.get("/admin/keys", headers=self.auth_headers())
        except httpx.HTTPError as exc:
            return False, describe_error(exc)
        if resp.status_code == 200:
            return True, None
        if resp.status_code in (401, 403):
            return False, "admin key rejected"
        return False, f"unexpected admin probe response: HTTP {resp.status_code}"


class GatewayRegistry:
    def __init__(self, gateways: list[Gateway]) -> None:
        self._gateways = {g.id: g for g in gateways}

    @classmethod
    def from_settings(
        cls,
        settings: list[GatewaySettings],
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> GatewayRegistry:
        return cls(build_entries(settings, Gateway, transport))

    def get(self, gateway_id: str) -> Gateway | None:
        return self._gateways.get(gateway_id)

    def all(self) -> list[Gateway]:
        return list(self._gateways.values())

    async def statuses(self) -> list[GatewayStatus]:
        return list(await asyncio.gather(*(g.status() for g in self.all())))

    async def aclose(self) -> None:
        await asyncio.gather(*(g.client.aclose() for g in self.all()))
