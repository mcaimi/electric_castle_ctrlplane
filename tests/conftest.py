from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
from asgi_lifespan import LifespanManager

from ec_ctrlplane.app import create_app
from ec_ctrlplane.config import Settings

Handler = Callable[[httpx.Request], httpx.Response]


class FakeBackends:
    """Routes upstream requests to per-host handlers and records them."""

    def __init__(self) -> None:
        self.handlers: dict[str, Handler] = {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.handlers.get(request.url.host)
        if handler is None:
            raise httpx.ConnectError("connection refused", request=request)
        resp = handler(request)
        # Hand back an unread stream, as a network transport would.
        return httpx.Response(
            resp.status_code, headers=resp.headers, stream=httpx.ByteStream(resp.content)
        )


def make_settings(**overrides: object) -> Settings:
    data: dict[str, object] = {
        "backends": [
            {"id": "alpha", "name": "Alpha", "url": "http://alpha:8800", "api_key": "ec_a_secret"},
            {"id": "beta", "name": "Beta", "url": "http://beta:8800", "api_key": "ec_b_secret"},
            {"id": "down", "name": "Down", "url": "http://down:8800", "api_key": "ec_d_secret"},
        ],
        "gateways": [
            {
                "id": "gw",
                "name": "Gateway",
                "url": "http://gw:8000",
                "public_url": "https://gw.example.com/",
                "api_key": "gw_admin",
            },
            {"id": "gw-down", "name": "Down", "url": "http://gw-down:8000", "api_key": "x"},
        ],
    }
    data.update(overrides)
    return Settings.model_validate(data)


@pytest.fixture
def fake() -> FakeBackends:
    return FakeBackends()


@pytest.fixture
def static_dir(tmp_path: Path) -> Path:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html><div id=root></div>")
    (tmp_path / "assets" / "app.js").write_text("console.log('hi')")
    (tmp_path / "favicon.svg").write_text("<svg/>")
    return tmp_path


@pytest.fixture
async def client(fake: FakeBackends, static_dir: Path) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(make_settings(), static_dir=static_dir, transport=httpx.MockTransport(fake))
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://ui"
        ) as http,
    ):
        yield http
