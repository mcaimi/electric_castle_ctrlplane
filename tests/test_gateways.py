from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from asgi_lifespan import LifespanManager

from ec_ctrlplane.app import create_app
from ec_ctrlplane.config import ConfigError, Settings
from tests.conftest import FakeBackends, Handler, make_settings


def _gateway(admin_status: int = 200) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/openapi.json":
            return httpx.Response(200, json={"info": {"version": "0.1.0"}})
        if path == "/admin/keys":
            if admin_status == 401:
                return httpx.Response(
                    401,
                    json={
                        "error": {
                            "message": "Invalid admin key",
                            "type": "authentication_error",
                            "code": "invalid_api_key",
                            "param": None,
                        }
                    },
                )
            return httpx.Response(admin_status, json=[])
        return httpx.Response(404)

    return handler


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


async def test_gateway_list_reports_status(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["gw"] = _gateway()

    resp = await client.get("/ui-api/gateways")
    assert resp.status_code == 200
    by_id = {g["id"]: g for g in resp.json()}
    assert by_id["gw"] == {
        "id": "gw",
        "name": "Gateway",
        "public_url": "https://gw.example.com",
        "reachable": True,
        "authorized": True,
        "version": "0.1.0",
        "error": None,
    }
    assert by_id["gw-down"]["reachable"] is False
    assert by_id["gw-down"]["error"] == "connection failed"
    assert by_id["gw-down"]["public_url"] is None
    probe = next(r for r in fake.requests if r.url.path == "/admin/keys")
    assert probe.headers["authorization"] == "Bearer gw_admin"


async def test_gateway_list_never_leaks_secrets(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    fake.handlers["gw"] = _gateway()
    body = (await client.get("/ui-api/gateways")).text
    assert "gw_admin" not in body
    assert "gw:8000" not in body


async def test_rejected_admin_key(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["gw"] = _gateway(401)
    status = (await client.get("/ui-api/gateways/gw")).json()
    assert status["reachable"] is True
    assert status["authorized"] is False
    assert status["error"] == "admin key rejected"


async def test_gateway_status_cached_and_refresh(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    fake.handlers["gw"] = _gateway()
    await client.get("/ui-api/gateways/gw")
    await client.get("/ui-api/gateways/gw")
    probes = sum(r.url.path == "/healthz" for r in fake.requests)
    assert probes == 1
    await client.get("/ui-api/gateways/gw?refresh=1")
    assert sum(r.url.path == "/healthz" for r in fake.requests) == 2


async def test_unknown_gateway_status(client: httpx.AsyncClient) -> None:
    resp = await client.get("/ui-api/gateways/nope")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "gateway_not_found"


async def test_admin_proxy_injects_key_and_strips_client_auth(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    fake.handlers["gw"] = _echo
    resp = await client.post(
        "/ui-api/gateways/gw/admin/keys?x=1",
        json={"name": "demo"},
        headers={"Authorization": "Bearer evil", "x-api-key": "evil", "Cookie": "s=1"},
    )
    assert resp.status_code == 200
    assert resp.json() == {
        "method": "POST",
        "path": "/admin/keys",
        "query": "x=1",
        "body": json.dumps({"name": "demo"}, separators=(",", ":")),
    }
    req = fake.requests[0]
    assert req.headers["authorization"] == "Bearer gw_admin"
    assert "x-api-key" not in req.headers
    assert "cookie" not in req.headers


async def test_admin_proxy_passes_upstream_error(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    envelope = {"error": {"message": "nope", "type": "not_found", "code": None, "param": None}}
    fake.handlers["gw"] = lambda _: httpx.Response(404, json=envelope)
    resp = await client.delete("/ui-api/gateways/gw/admin/keys/abc")
    assert resp.status_code == 404
    assert resp.json() == envelope


async def test_admin_proxy_rewrites_location(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["gw"] = lambda _: httpx.Response(
        201, json={}, headers={"Location": "http://gw:8000/admin/backends/b1"}
    )
    resp = await client.post("/ui-api/gateways/gw/admin/backends", json={})
    assert resp.headers["location"] == "/ui-api/gateways/gw/admin/backends/b1"


@pytest.mark.parametrize("path", ["v1/models", "v1/responses", "mcp", "healthz"])
async def test_public_api_not_proxied(
    client: httpx.AsyncClient, fake: FakeBackends, path: str
) -> None:
    fake.handlers["gw"] = _echo
    resp = await client.post(f"/ui-api/gateways/gw/{path}", json={})
    assert resp.status_code in (404, 405)
    assert fake.requests == []


async def test_admin_proxy_unknown_unreachable_timeout(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    resp = await client.get("/ui-api/gateways/nope/admin/keys")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "gateway_not_found"

    resp = await client.get("/ui-api/gateways/gw-down/admin/keys")
    assert resp.status_code == 502
    assert resp.json()["error"] == {
        "code": "gateway_unreachable",
        "message": "gateway 'gw-down' is unreachable",
        "details": {"gateway_id": "gw-down"},
    }

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    fake.handlers["gw"] = slow
    resp = await client.get("/ui-api/gateways/gw/admin/keys")
    assert resp.status_code == 504
    assert resp.json()["error"]["code"] == "gateway_timeout"


async def test_gateway_without_key(fake: FakeBackends, static_dir: Path) -> None:
    fake.handlers["nokey"] = _gateway()
    settings = make_settings(
        gateways=[{"id": "nokey", "name": "No key", "url": "http://nokey:8000"}]
    )
    app = create_app(settings, static_dir=static_dir, transport=httpx.MockTransport(fake))
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://ui"
        ) as http,
    ):
        status = (await http.get("/ui-api/gateways/nokey")).json()
        assert status["reachable"] is True
        assert status["authorized"] is False
        assert "no API key" in status["error"]

        resp = await http.get("/ui-api/gateways/nokey/admin/keys")
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "gateway_misconfigured"
    assert not any(r.url.path == "/admin/keys" for r in fake.requests)


async def test_public_url_reported_when_unreachable(
    client: httpx.AsyncClient, fake: FakeBackends
) -> None:
    status = (await client.get("/ui-api/gateways/gw")).json()
    assert status["reachable"] is False
    assert status["public_url"] == "https://gw.example.com"


def test_public_url_optional_and_validated() -> None:
    gw = {"id": "gw", "name": "G", "url": "http://gw:8000", "api_key": "k"}
    assert Settings.model_validate({"gateways": [gw]}).gateways[0].public_base_url is None
    with pytest.raises(ValueError, match="public_url"):
        Settings.model_validate({"gateways": [{**gw, "public_url": "not a url"}]})


def test_duplicate_gateway_id() -> None:
    gw = {"id": "gw", "name": "G", "url": "http://gw:8000", "api_key": "k"}
    with pytest.raises(ValueError, match="duplicate gateway id 'gw'"):
        Settings.model_validate({"gateways": [gw, gw]})


def test_gateway_and_backend_may_share_id() -> None:
    item = {"id": "same", "name": "S", "url": "http://same:8000", "api_key": "k"}
    settings = Settings.model_validate({"backends": [item], "gateways": [item]})
    assert settings.gateways[0].id == settings.backends[0].id


def test_gateway_key_error_mentions_gateway() -> None:
    settings = Settings.model_validate(
        {"gateways": [{"id": "gw", "name": "G", "url": "http://gw:8000"}]}
    )
    with pytest.raises(ConfigError, match="gateway 'gw': no API key"):
        settings.gateways[0].resolve_api_key()


async def test_gateway_openapi_proxied(client: httpx.AsyncClient, fake: FakeBackends) -> None:
    fake.handlers["gw"] = _gateway()
    resp = await client.get("/ui-api/gateways/gw/openapi.json")
    assert resp.status_code == 200
    assert resp.json() == {"info": {"version": "0.1.0"}}
    assert fake.requests[0].url.path == "/openapi.json"

    resp = await client.get("/ui-api/gateways/nope/openapi.json")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "gateway_not_found"


async def test_gateway_openapi_does_not_need_key(fake: FakeBackends, static_dir: Path) -> None:
    fake.handlers["nokey"] = _gateway()
    settings = make_settings(
        gateways=[{"id": "nokey", "name": "No key", "url": "http://nokey:8000"}]
    )
    app = create_app(settings, static_dir=static_dir, transport=httpx.MockTransport(fake))
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://ui"
        ) as http,
    ):
        resp = await http.get("/ui-api/gateways/nokey/openapi.json")
    assert resp.status_code == 200
