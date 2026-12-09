from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from asgi_lifespan import LifespanManager

from ec_ctrlplane.app import create_app
from tests.conftest import FakeBackends, make_settings


def _echo(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "method": request.method,
            "path": request.url.path,
            "query": str(request.url.query, "ascii"),
            "body": request.content.decode() or None,
        },
    )


async def test_injects_backend_key_and_strips_client_auth(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    fake.handlers["alpha"] = _echo
    fake.handlers["beta"] = _echo

    await client.get(
        "/ui-api/backends/alpha/api/v1/instances",
        headers={"Authorization": "Bearer evil", "Cookie": "session=1"},
    )
    await client.get("/ui-api/backends/beta/api/v1/gpus")

    alpha_req, beta_req = fake.requests
    assert alpha_req.headers["authorization"] == "Bearer ec_a_secret"
    assert "cookie" not in alpha_req.headers
    assert beta_req.headers["authorization"] == "Bearer ec_b_secret"


async def test_passes_method_query_and_body(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["alpha"] = _echo
    resp = await client.post(
        "/ui-api/backends/alpha/api/v1/instances?start=false&x=1&x=2",
        json={"name": "demo"},
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "method": "POST",
        "path": "/api/v1/instances",
        "query": "start=false&x=1&x=2",
        "body": json.dumps({"name": "demo"}, separators=(",", ":")),
    }


async def test_passes_upstream_status_and_error_envelope(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    envelope = {"error": {"code": "name_taken", "message": "taken", "details": {}}}
    fake.handlers["alpha"] = lambda _: httpx.Response(409, json=envelope)
    resp = await client.post("/ui-api/backends/alpha/api/v1/instances", json={})
    assert resp.status_code == 409
    assert resp.json() == envelope


async def test_delete_204(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["alpha"] = lambda _: httpx.Response(204)
    resp = await client.delete("/ui-api/backends/alpha/api/v1/instances/demo?force=true")
    assert resp.status_code == 204
    assert fake.requests[0].url.params["force"] == "true"


async def test_rewrites_location(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["alpha"] = lambda _: httpx.Response(
        201, json={}, headers={"Location": "/api/v1/instances/abc"}
    )
    resp = await client.post("/ui-api/backends/alpha/api/v1/instances", json={})
    assert resp.headers["location"] == "/ui-api/backends/alpha/api/v1/instances/abc"


async def test_rewrites_absolute_location(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["alpha"] = lambda _: httpx.Response(
        201, json={}, headers={"Location": "http://alpha:8800/api/v1/instances/abc"}
    )
    resp = await client.post("/ui-api/backends/alpha/api/v1/instances", json={})
    assert resp.headers["location"] == "/ui-api/backends/alpha/api/v1/instances/abc"


async def test_leaves_external_location(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["alpha"] = lambda _: httpx.Response(
        302, headers={"Location": "https://example.com/elsewhere"}
    )
    resp = await client.get("/ui-api/backends/alpha/api/v1/instances")
    assert resp.headers["location"] == "https://example.com/elsewhere"


async def test_drops_response_auth_and_cookies(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    fake.handlers["alpha"] = lambda _: httpx.Response(
        200,
        json={"ok": True},
        headers={
            "Set-Cookie": "session=1",
            "WWW-Authenticate": "Bearer",
            "Content-Type": "application/json",
        },
    )
    resp = await client.get("/ui-api/backends/alpha/api/v1/instances")
    assert resp.status_code == 200
    assert "set-cookie" not in resp.headers
    assert "www-authenticate" not in resp.headers
    assert resp.headers["content-type"].startswith("application/json")


async def test_backend_misconfigured(fake: FakeBackends, static_dir: Path) -> None:
    fake.handlers["nokey"] = lambda _: httpx.Response(200, json={"status": "ready"})
    settings = make_settings(
        backends=[{"id": "nokey", "name": "No key", "url": "http://nokey:8800"}]
    )
    app = create_app(settings, static_dir=static_dir, transport=httpx.MockTransport(fake))
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://ui"
        ) as http,
    ):
        resp = await http.get("/ui-api/backends/nokey/api/v1/instances")
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "backend_misconfigured"
        # readyz does not require a key
        ready = await http.get("/ui-api/backends/nokey/readyz")
        assert ready.status_code == 200
    assert not any(r.url.path.startswith("/api/v1/") for r in fake.requests)


async def test_unknown_backend(client: httpx.AsyncClient) -> None:
    resp = await client.get("/ui-api/backends/nope/api/v1/instances")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "backend_not_found"


async def test_unreachable_backend(client: httpx.AsyncClient) -> None:
    resp = await client.get("/ui-api/backends/down/api/v1/instances")
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "backend_unreachable"


async def test_timeout(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    fake.handlers["alpha"] = slow
    resp = await client.get("/ui-api/backends/alpha/api/v1/instances")
    assert resp.status_code == 504
    assert resp.json()["error"]["code"] == "backend_timeout"


async def test_readyz_proxied(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["alpha"] = lambda _: httpx.Response(503, json={"status": "starting"})
    resp = await client.get("/ui-api/backends/alpha/readyz")
    assert resp.status_code == 503
    assert fake.requests[0].url.path == "/readyz"


def _read_timeout(request: httpx.Request) -> float:
    return float(request.extensions["timeout"]["read"])


@pytest.mark.parametrize("path", ["runtimes/rescan", "runtimes/vllm-0.9/rescan", "gpus/rescan"])
async def test_rescan_uses_slow_timeout(
    client: httpx.AsyncClient, fake: FakeBackends, path: str
) -> None:
    fake.handlers["alpha"] = _echo
    resp = await client.post(f"/ui-api/backends/alpha/api/v1/{path}")
    assert resp.status_code == 200
    assert fake.requests[0].url.path == f"/api/v1/{path}"
    assert _read_timeout(fake.requests[0]) == 150


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "instances"),
        ("GET", "runtimes/rescan"),
        ("GET", "runtimes/vllm"),
        ("POST", "runtimes/a/b/rescan"),
        ("POST", "gpus/0/rescan"),
    ],
)
async def test_other_calls_use_default_timeout(
    client: httpx.AsyncClient, fake: FakeBackends, method: str, path: str
) -> None:
    fake.handlers["alpha"] = _echo
    await client.request(method, f"/ui-api/backends/alpha/api/v1/{path}")
    assert _read_timeout(fake.requests[0]) == 10


async def test_rescan_unknown_runtime_passes_through(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    envelope = {
        "error": {
            "code": "runtime_not_found",
            "message": "runtime 'nope' not found",
            "details": {"name": "nope"},
        }
    }
    fake.handlers["alpha"] = lambda _: httpx.Response(404, json=envelope)
    resp = await client.post("/ui-api/backends/alpha/api/v1/runtimes/nope/rescan")
    assert resp.status_code == 404
    assert resp.json() == envelope


async def test_rescan_timeout(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    fake.handlers["alpha"] = slow
    resp = await client.post("/ui-api/backends/alpha/api/v1/runtimes/rescan")
    assert resp.status_code == 504
    assert resp.json()["error"]["code"] == "backend_timeout"
