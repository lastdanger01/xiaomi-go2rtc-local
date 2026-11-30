"""Fixtures for the xiaomi_go2rtc tests."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.xiaomi_go2rtc.const import DOMAIN

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: Any) -> None:
    """Enable loading of the custom integration in every test."""
    return


@pytest.fixture(autouse=True)
def no_real_network() -> Any:
    """Keep the tests off the network.

    The signature refresher pulls a stream to make go2rtc dial the camera.
    A real pull would try to reach an RTSP server, which is slow and
    reaches outside the test.
    """
    with patch(
        "custom_components.xiaomi_go2rtc.signature.rtsp_describe",
        new=AsyncMock(return_value=(None, "")),
    ):
        yield


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Allow the coordinator's update interval timer to linger."""
    return True


@pytest.fixture(autouse=True)
def threaded_dns_resolver() -> Any:
    """Use the threaded DNS resolver instead of the asyncio one.

    The asyncio resolver keeps a pycares channel thread alive after the
    session is closed, which the test framework reports as a leaked thread.
    It has nothing to do with the code under test.
    """
    from aiohttp.resolver import ThreadedResolver

    with patch(
        "homeassistant.helpers.aiohttp_client.AsyncResolver",
        ThreadedResolver,
    ):
        yield


@pytest.fixture
def go2rtc_routes() -> dict[str, Any]:
    """Return the fake go2rtc responses used by the default tests."""
    return {
        "GET /api": {
            "version": "1.9.15",
            "host": "192.0.2.42:1984",
        },
        "GET /api/config": {
            "api": {"listen": "0.0.0.0:1984"},
            "streams": {
                "xiaomi_cam158": [
                    "xiaomi://192.0.2.158?sign=resolved",
                    "xiaomi://1000000001:cn@192.0.2.158?did=2000000002",
                ]
            },
        },
        "GET /api/streams": {
            "xiaomi_cam158": {"producers": [], "consumers": []},
        },
        "GET /api/xiaomi": ["1000000001"],
        "PUT /api/streams": "",
    }


@pytest.fixture
def mock_go2rtc(go2rtc_routes: dict[str, Any]) -> Any:
    """Patch aiohttp so the go2rtc API answers from the routing table."""

    class FakeResponse:
        """A minimal aiohttp response."""

        def __init__(self, status: int, body: str = "") -> None:
            """Initialise the response."""
            self.status = status
            self._body = body

        async def text(self) -> str:
            """Return the body."""
            return self._body

        async def read(self) -> bytes:
            """Return the body as bytes."""
            return self._body.encode()

        async def __aenter__(self) -> FakeResponse:
            """Enter the context manager."""
            return self

        async def __aexit__(self, *args: Any) -> None:
            """Exit the context manager."""

    import json

    class FakeSession:
        """A fake aiohttp session."""

        def __init__(self) -> None:
            """Initialise the session."""
            self.requests: list[tuple[str, str, dict[str, Any]]] = []

        def _route(self, method: str, url: str) -> FakeResponse:
            path = url.split("://", 1)[-1].split("/", 1)[-1]
            key = f"{method} {path}"
            self.requests.append((method, url, {}))
            if key not in go2rtc_routes:
                return FakeResponse(404, "not found")
            value = go2rtc_routes[key]
            body = value if isinstance(value, str) else json.dumps(value)
            return FakeResponse(200, body)

        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            """Route a request."""
            path = url.split("://", 1)[-1].split("/", 1)[-1]
            self.requests.append((method, url, kwargs))
            value = go2rtc_routes.get(f"{method} {path}")
            if value is None:
                return FakeResponse(404, "not found")
            body = value if isinstance(value, str) else json.dumps(value)
            return FakeResponse(200, body)

        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            """Route a GET."""
            return self._route("GET", url)

        def post(self, url: str, **kwargs: Any) -> FakeResponse:
            """Route a POST."""
            return self._route("POST", url)

        def ws_connect(self, url: str, **kwargs: Any) -> Any:
            """Return a fake websocket."""
            raise ConnectionError("no websocket in tests")

    fake = FakeSession()

    with patch(
        "homeassistant.helpers.aiohttp_client.async_get_clientsession",
        return_value=fake,
    ):
        yield fake


__all__ = ["DOMAIN"]
