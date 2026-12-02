"""Registry of configured electric_castle AI gateways, with status discovery via the admin API."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel

from ec_ctrlplane.backends import STATUS_TTL_S, describe_error
from ec_ctrlplane.config import ConfigError, GatewaySettings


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
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    async def status(self, *, refresh: bool = False) -> GatewayStatus:
        async with self._lock:
            fresh = time.monotonic() - self._status_at < STATUS_TTL_S
            if self._status is not None and fresh and not refresh:
                return self._status
            self._status = await self._probe()
            self._status_at = time.monotonic()
            return self._status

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
        version = await self._version()
        if self.key_error:
            return GatewayStatus(**base, reachable=True, version=version, error=self.key_error)
        authorized, error = await self._check_admin_key()
        return GatewayStatus(
            **base, reachable=True, authorized=authorized, version=version, error=error
        )

    async def _version(self) -> str | None:
        try:
            resp = await self.client.get("/openapi.json")
            if resp.status_code == 200:
                version = resp.json().get("info", {}).get("version")
                return version if isinstance(version, str) else None
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        return None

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
        gateways = []
        for item in settings:
            try:
                key: str | None = item.resolve_api_key()
                key_error = None
            except ConfigError as exc:
                key, key_error = None, str(exc)
            client = httpx.AsyncClient(
                base_url=item.base_url,
                timeout=item.timeout_s,
                transport=transport,
                follow_redirects=False,
            )
            gateways.append(Gateway(settings=item, client=client, api_key=key, key_error=key_error))
        return cls(gateways)

    def get(self, gateway_id: str) -> Gateway | None:
        return self._gateways.get(gateway_id)

    def all(self) -> list[Gateway]:
        return list(self._gateways.values())

    async def statuses(self) -> list[GatewayStatus]:
        return list(await asyncio.gather(*(g.status() for g in self.all())))

    async def aclose(self) -> None:
        await asyncio.gather(*(g.client.aclose() for g in self.all()))
