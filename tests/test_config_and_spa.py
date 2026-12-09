from __future__ import annotations

import warnings
from pathlib import Path

import httpx
import pytest
from asgi_lifespan import LifespanManager

from ec_ctrlplane.app import create_app
from ec_ctrlplane.config import BackendSettings, ConfigError, Settings, load_settings
from tests.conftest import make_settings


def test_load_example_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EC_LOCAL_KEY", "ec_x_y")
    monkeypatch.setenv("EC_LOCAL_GW_ADMIN_KEY", "gw_admin")
    settings = load_settings(Path(__file__).parent.parent / "config.example.toml")
    assert settings.server.port == 8900
    assert settings.server.ui_dir == Path("../electric_castle_ui/web/dist")
    assert [b.id for b in settings.backends] == ["local"]
    assert settings.backends[0].resolve_api_key() == "ec_x_y"
    assert settings.backends[0].slow_timeout_s == 150
    assert [g.id for g in settings.gateways] == ["local-gw"]
    assert settings.gateways[0].resolve_api_key() == "gw_admin"


def test_key_resolution_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key_file = tmp_path / "k"
    key_file.write_text("from-file\n")
    backend = BackendSettings(
        id="a",
        name="A",
        url="http://a:1",
        api_key="inline",
        api_key_env="EC_TEST_KEY",
        api_key_file=key_file,
    )
    monkeypatch.setenv("EC_TEST_KEY", "from-env")
    assert backend.resolve_api_key() == "from-env"
    monkeypatch.delenv("EC_TEST_KEY")
    assert backend.resolve_api_key() == "from-file"
    key_file.write_text("")
    assert backend.resolve_api_key() == "inline"


def test_missing_key() -> None:
    backend = BackendSettings(id="a", name="A", url="http://a:1")
    with pytest.raises(ConfigError, match="no API key"):
        backend.resolve_api_key()


@pytest.mark.parametrize(
    "toml",
    [
        '[[backends]]\nid="a"\nname="A"\nurl="http://a"\n[[backends]]\nid="a"\nname="B"\nurl="http://b"',
        '[[backends]]\nid="Bad Id"\nname="A"\nurl="http://a"',
        '[[backends]]\nid="a"\nname="A"\nurl="http://a"\ntimeout_s=30\nslow_timeout_s=20',
        '[[backends]]\nid="a"\nname="A"\nurl="http://a"\nslow_timeout_s=0',
        "not toml [",
    ],
)
def test_invalid_config(tmp_path: Path, toml: str) -> None:
    path = tmp_path / "c.toml"
    path.write_text(toml)
    with pytest.raises(ConfigError):
        load_settings(path)


async def test_spa_fallback(client: httpx.AsyncClient) -> None:
    resp = await client.get("/b/alpha/instances/demo")
    assert resp.status_code == 200
    assert "id=root" in resp.text


async def test_spa_static_files(client: httpx.AsyncClient) -> None:
    assert (await client.get("/assets/app.js")).text == "console.log('hi')"
    assert (await client.get("/favicon.svg")).text == "<svg/>"


async def test_spa_no_traversal(client: httpx.AsyncClient) -> None:
    resp = await client.get("/..%2F..%2Fetc%2Fpasswd")
    assert "root:" not in resp.text


async def test_unknown_ui_api_route_is_json_404(client: httpx.AsyncClient) -> None:
    resp = await client.get("/ui-api/nothing")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


async def test_healthz(client: httpx.AsyncClient) -> None:
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def _get(settings: Settings, url: str, static_dir: Path | None = None) -> httpx.Response:
    app = create_app(settings, static_dir=static_dir)
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://ui"
        ) as http,
    ):
        return await http.get(url)


async def test_ui_dir_from_settings(static_dir: Path) -> None:
    settings = make_settings(server={"ui_dir": str(static_dir)})
    resp = await _get(settings, "/assets/app.js")
    assert resp.text == "console.log('hi')"


async def test_ui_not_configured() -> None:
    resp = await _get(make_settings(), "/")
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "ui_not_configured"


async def test_ui_not_built(tmp_path: Path) -> None:
    resp = await _get(make_settings(), "/", static_dir=tmp_path)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "ui_not_built"


async def test_own_openapi_spec(client: httpx.AsyncClient) -> None:
    resp = await client.get("/ui-api/openapi.json")
    assert resp.status_code == 200
    spec = resp.json()
    assert spec["info"]["title"] == "electric_castle console"
    assert "/ui-api/backends" in spec["paths"]
    assert "/ui-api/gateways/{gateway_id}/openapi.json" in spec["paths"]
    assert set(spec["paths"]["/ui-api/gateways/{gateway_id}/admin/{path}"]) == {
        "get",
        "post",
        "patch",
        "put",
        "delete",
    }
    assert {"BackendStatus", "GatewayStatus"} <= set(spec["components"]["schemas"])
    assert "/healthz" not in spec["paths"]
    assert "/{path}" not in spec["paths"]


def test_openapi_operation_ids_unique() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        spec = create_app(make_settings()).openapi()
    ids = [op["operationId"] for item in spec["paths"].values() for op in item.values()]
    assert len(ids) == len(set(ids))


async def test_swagger_page(client: httpx.AsyncClient) -> None:
    resp = await client.get("/ui-api/docs")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert "swagger-ui" in resp.text
    assert "/ui-api/openapi.json" in resp.text
    # The SPA keeps the root paths FastAPI would otherwise claim.
    for path in ("/docs", "/docs/oauth2-redirect", "/redoc"):
        resp = await client.get(path)
        assert "<div id=root>" in resp.text
