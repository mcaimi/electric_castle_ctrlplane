from __future__ import annotations

import json

import httpx

from tests.conftest import FakeBackends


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
