from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from asgi_lifespan import LifespanManager

from ec_ctrlplane.app import create_app
from ec_ctrlplane.backends import expand_scopes
from tests.conftest import FakeBackends, make_settings


def _backend(scope_status: int, granted: list[str] | None = None) -> object:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/readyz":
            return httpx.Response(200, json={"status": "ready"})
        if path == "/api/v1/openapi.json":
            return httpx.Response(200, json={"info": {"version": "0.1.0"}})
        if path == "/api/v1/api-keys":
            if scope_status == 403:
                return httpx.Response(
                    403,
                    json={
                        "error": {
                            "code": "forbidden",
                            "message": "nope",
                            "details": {"required_scope": "admin", "granted_scopes": granted},
                        }
                    },
                )
            return httpx.Response(scope_status, json={"items": []})
        return httpx.Response(404)

    return handler


@pytest.mark.parametrize(
    ("granted", "expected"),
    [
        (["admin"], ["read", "write", "admin"]),
        (["write"], ["read", "write"]),
        (["read"], ["read"]),
        (["bogus"], []),
        ([], []),
    ],
)
def test_expand_scopes(granted: list[str], expected: list[str]) -> None:
    assert expand_scopes(granted) == expected


async def test_backend_list_reports_status_and_scopes(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    fake.handlers["alpha"] = _backend(200)  # type: ignore[assignment]
    fake.handlers["beta"] = _backend(403, ["read"])  # type: ignore[assignment]

    resp = await client.get("/ui-api/backends")
    assert resp.status_code == 200
    by_id = {b["id"]: b for b in resp.json()}

    assert by_id["alpha"] == {
        "id": "alpha",
        "name": "Alpha",
        "reachable": True,
        "ready": True,
        "version": "0.1.0",
        "scopes": ["read", "write", "admin"],
        "key_prefix": None,
        "error": None,
    }
    assert by_id["beta"]["scopes"] == ["read"]
    assert by_id["down"]["reachable"] is False
    assert by_id["down"]["error"] == "connection failed"


async def test_backend_list_never_leaks_secrets(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    fake.handlers["alpha"] = _backend(200)  # type: ignore[assignment]
    body = (await client.get("/ui-api/backends")).text
    assert "ec_a_secret" not in body
    assert "alpha:8800" not in body


async def test_rejected_key(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["alpha"] = _backend(401)  # type: ignore[assignment]
    resp = await client.get("/ui-api/backends/alpha")
    assert resp.json()["scopes"] == []
    assert resp.json()["error"] == "API key rejected"


async def test_status_is_cached(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["alpha"] = _backend(200)  # type: ignore[assignment]
    await client.get("/ui-api/backends/alpha")
    first = len(fake.requests)
    await client.get("/ui-api/backends/alpha")
    assert len(fake.requests) == first
    await client.get("/ui-api/backends/alpha?refresh=1")
    assert len(fake.requests) == 2 * first


async def test_key_prefix_exposed_but_not_secret(fake: FakeBackends, static_dir: Path) -> None:
    token = "ec_5a4db0c5_" + "s" * 40
    settings = make_settings(
        backends=[{"id": "k", "name": "K", "url": "http://k:8800", "api_key": token}]
    )
    fake.handlers["k"] = _backend(200)  # type: ignore[assignment]
    app = create_app(settings, static_dir=static_dir, transport=httpx.MockTransport(fake))
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://ui"
        ) as c,
    ):
        resp = await c.get("/ui-api/backends/k")
    assert resp.json()["key_prefix"] == "5a4db0c5"
    assert "s" * 40 not in resp.text
