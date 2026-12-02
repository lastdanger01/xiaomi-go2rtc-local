"""Tests for the xiaomi_go2rtc integration.

These tests use a fake go2rtc server, so no Xiaomi account and no camera are
needed to run them.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.xiaomi_go2rtc.api import (
    Go2RtcAuthError,
    Go2RtcClient,
    Go2RtcError,
    XiaomiCamera,
    _parse_field,
    _query_value,
    encode_captcha,
)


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


class FakeSession:
    """A fake aiohttp session that answers from a routing table."""

    def __init__(self, routes: dict[str, FakeResponse]) -> None:
        """Initialise the fake session."""
        self.routes = routes
        self.requests: list[tuple[str, str, dict[str, Any]]] = []

    def request(
        self, method: str, url: str, **kwargs: Any
    ) -> FakeResponse:
        """Return the configured response."""
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        key = f"{method} {path}"
        self.requests.append((method, url, kwargs))
        if key not in self.routes:
            return FakeResponse(404, "not found")
        return self.routes[key]

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        """Return the configured response for a GET."""
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        self.requests.append(("GET", url, kwargs))
        return self.routes.get(f"GET {path}", FakeResponse(404, "not found"))

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        """Return the configured response for a POST."""
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        self.requests.append(("POST", url, kwargs))
        return self.routes.get(f"POST {path}", FakeResponse(404, "not found"))


@pytest.fixture
def client() -> Go2RtcClient:
    """Return a client backed by a fake session."""
    session = FakeSession({})
    return Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]


# --- parsing ---------------------------------------------------------------


def test_parse_field_reads_ip_and_mac() -> None:
    """The info string carries the ip and the mac."""
    assert _parse_field("ip: 192.0.2.158, mac: 11:22:33:44:55:66", "ip") == (
        "192.0.2.158"
    )
    assert _parse_field("ip: 192.0.2.158, mac: 11:22:33:44:55:66", "mac") == (
        "11:22:33:44:55:66"
    )
    assert _parse_field("ip: 1.2.3.4", "nothing") == ""


def test_query_value_reads_did_and_model() -> None:
    """The source URL carries the did and the model."""
    url = (
        "xiaomi://1000000001:cn@192.0.2.158"
        "?did=2000000002&model=chuangmi.camera.ipc019"
    )
    assert _query_value(url, "did") == "2000000002"
    assert _query_value(url, "model") == "chuangmi.camera.ipc019"
    assert _query_value(url, "vendor") == ""


def test_xiaomi_camera_from_source() -> None:
    """A camera is built from one go2rtc source entry."""
    camera = XiaomiCamera.from_source(
        {
            "name": "客廳摄像机",
            "info": "ip: 192.0.2.161, mac: AA:BB:CC:DD:EE:FF",
            "url": (
                "xiaomi://1000000001:cn@192.0.2.161"
                "?did=2000000003&model=mijia.camera.v3"
            ),
        }
    )
    assert camera.name == "客廳摄像机"
    assert camera.ip == "192.0.2.161"
    assert camera.mac == "AA:BB:CC:DD:EE:FF"
    assert camera.did == "2000000003"
    assert camera.model == "mijia.camera.v3"


# --- client ----------------------------------------------------------------


def test_list_xiaomi_users_reads_the_plain_list() -> None:
    """Without a user id go2rtc answers with a list of user ids."""
    session = FakeSession({"GET api/xiaomi": FakeResponse(200, '["1000000001"]')})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    users = _run(client.list_xiaomi_users())

    assert users == ["1000000001"]


def test_list_xiaomi_cameras_parses_the_sources() -> None:
    """With a user id go2rtc answers with the camera list."""
    body = json.dumps(
        {
            "sources": [
                {
                    "name": "摄像机2",
                    "info": "ip: 192.0.2.158, mac: 11:22:33:44:55:66",
                    "url": (
                        "xiaomi://1000000001:cn@192.0.2.158"
                        "?did=2000000002&model=chuangmi.camera.ipc019"
                    ),
                }
            ]
        }
    )
    session = FakeSession({"GET api/xiaomi": FakeResponse(200, body)})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    cameras = _run(client.list_xiaomi_cameras("1000000001", "cn"))

    assert len(cameras) == 1
    assert cameras[0].did == "2000000002"
    # the region must be passed on
    assert session.requests[0][2]["params"] == {"id": "1000000001", "region": "cn"}


def test_set_stream_sources_sends_every_source() -> None:
    """go2rtc replaces the whole source list, so all of them are sent."""
    session = FakeSession({"PUT api/streams": FakeResponse(200, "")})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    _run(
        client.set_stream_sources(
            "xiaomi_cam158",
            [
                "xiaomi://192.0.2.158?sign=abc",
                "xiaomi://1000000001:cn@192.0.2.158?did=2000000002",
            ],
        )
    )

    params = session.requests[0][2]["params"]
    assert params == [
        ("name", "xiaomi_cam158"),
        ("src", "xiaomi://192.0.2.158?sign=abc"),
        ("src", "xiaomi://1000000001:cn@192.0.2.158?did=2000000002"),
    ]


def test_delete_stream_uses_src_not_name() -> None:
    """Deleting uses src; name would be ignored by go2rtc."""
    session = FakeSession({"DELETE api/streams": FakeResponse(200, "")})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    _run(client.delete_stream("xiaomi_cam158"))

    assert session.requests[0][2]["params"] == {"src": "xiaomi_cam158"}


def test_xiaomi_login_ok() -> None:
    """A successful login returns without raising."""
    session = FakeSession({"POST api/xiaomi": FakeResponse(200, "")})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    _run(client.xiaomi_login("user@example.com", "secret"))

    assert session.requests[0][2]["data"] == {
        "username": "user@example.com",
        "password": "secret",
    }


def test_xiaomi_login_captcha_is_raised_as_auth_error() -> None:
    """A captcha request becomes a Go2RtcAuthError."""
    body = json.dumps({"captcha": "YmFzZTY0"})
    session = FakeSession({"POST api/xiaomi": FakeResponse(401, body)})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    with pytest.raises(Go2RtcAuthError) as err:
        _run(client.xiaomi_login("user@example.com", "secret"))

    assert err.value.captcha == b"base64"
    assert err.value.kind == "captcha"


def test_xiaomi_login_verify_phone_is_raised_as_auth_error() -> None:
    """A phone verification request becomes a Go2RtcAuthError."""
    body = json.dumps({"verify_phone": "+886 ******123"})
    session = FakeSession({"POST api/xiaomi": FakeResponse(401, body)})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    with pytest.raises(Go2RtcAuthError) as err:
        _run(client.xiaomi_login("user@example.com", "secret"))

    assert err.value.verify_phone == "+886 ******123"
    assert err.value.kind == "verify_phone"


def test_xiaomi_login_verify_email_is_raised_as_auth_error() -> None:
    """An email verification request becomes a Go2RtcAuthError."""
    body = json.dumps({"verify_email": "u***@example.com"})
    session = FakeSession({"POST api/xiaomi": FakeResponse(401, body)})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    with pytest.raises(Go2RtcAuthError) as err:
        _run(client.xiaomi_login("user@example.com", "secret"))

    assert err.value.kind == "verify_email"


def test_unreachable_go2rtc_raises_go2rtc_error() -> None:
    """An unreachable go2rtc becomes a Go2RtcError, not an aiohttp error."""

    class BrokenSession:
        """A session whose requests always fail."""

        def request(self, *args: Any, **kwargs: Any) -> Any:
            """Fail like aiohttp does."""
            import aiohttp

            raise aiohttp.ClientError("connection refused")

    client = Go2RtcClient.create("http://go2rtc:1984", BrokenSession())  # type: ignore[arg-type]

    with pytest.raises(Go2RtcError):
        _run(client.get_version())


def test_get_frame_returns_none_when_there_is_no_picture() -> None:
    """A failing frame request returns None instead of raising."""
    session = FakeSession({"GET api/frame.jpeg": FakeResponse(404, "")})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    assert _run(client.get_frame("xiaomi_cam158")) is None


def test_get_frame_returns_the_jpeg() -> None:
    """A working frame request returns the bytes."""
    session = FakeSession({"GET api/frame.jpeg": FakeResponse(200, "JPEGDATA")})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    assert _run(client.get_frame("xiaomi_cam158")) == b"JPEGDATA"


def test_encode_captcha_is_base64() -> None:
    """The captcha image travels as base64."""
    assert encode_captcha(b"hello") == "aGVsbG8="


# --- the real go2rtc payload -----------------------------------------------


def test_real_xiaomi_source_shape() -> None:
    """The payload go2rtc really returns is parsed correctly.

    This is the response captured from a live go2rtc instance.
    """
    body = json.dumps(
        {
            "sources": [
                {
                    "name": "摄像机2",
                    "info": "ip: 192.0.2.158, mac: 11:22:33:44:55:66",
                    "url": (
                        "xiaomi://1000000001:cn@192.0.2.158"
                        "?did=2000000002&model=chuangmi.camera.ipc019"
                    ),
                },
                {
                    "name": "小米智能摄像机 标准版2K",
                    "info": "ip: 192.0.2.110, mac: 77:88:99:AA:BB:CC",
                    "url": (
                        "xiaomi://1000000001:cn@192.0.2.110"
                        "?did=2000000004&model=isa.camera.hlc7"
                    ),
                },
                {
                    "name": "客廳摄像机",
                    "info": "ip: 192.0.2.161, mac: AA:BB:CC:DD:EE:FF",
                    "url": (
                        "xiaomi://1000000001:cn@192.0.2.161"
                        "?did=2000000003&model=mijia.camera.v3"
                    ),
                },
            ]
        }
    )
    session = FakeSession({"GET api/xiaomi": FakeResponse(200, body)})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    cameras = _run(client.list_xiaomi_cameras("1000000001", "cn"))

    assert [c.did for c in cameras] == ["2000000002", "2000000004", "2000000003"]
    assert [c.model for c in cameras] == [
        "chuangmi.camera.ipc019",
        "isa.camera.hlc7",
        "mijia.camera.v3",
    ]


def _run(coro: Any) -> Any:
    """Run a coroutine without needing pytest-asyncio."""
    import asyncio

    return asyncio.run(coro)


# --- preload ---------------------------------------------------------------


def test_is_preloaded_needs_the_consumer_on_the_stream() -> None:
    """A name in the preload list is not enough to call a stream warm.

    Rewriting a stream rebuilds the stream object and detaches the preload
    consumer from it, but go2rtc keeps the name in /api/preload. The list
    then says the stream is warm while the stream has no consumer at all,
    so the producer never comes back and the caller never writes the
    preload again.
    """
    preload = json.dumps(
        {
            "xiaomi_cam309483277": {
                "consumer": {"id": 111, "format_name": "preload"},
                "query": "video=h265",
            }
        }
    )
    detached = json.dumps(
        {
            "xiaomi_cam309483277": {
                "producers": [{"id": None, "bytes_recv": None}],
                "consumers": [],
            }
        }
    )
    attached = json.dumps(
        {
            "xiaomi_cam309483277": {
                "producers": [{"id": 222, "bytes_recv": 1024}],
                "consumers": [{"id": 111, "format_name": "preload"}],
            }
        }
    )

    session = FakeSession(
        {
            "GET api/preload": FakeResponse(200, preload),
            "GET api/streams": FakeResponse(200, detached),
        }
    )
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]
    assert _run(client.is_preloaded("xiaomi_cam309483277")) is False

    session = FakeSession(
        {
            "GET api/preload": FakeResponse(200, preload),
            "GET api/streams": FakeResponse(200, attached),
        }
    )
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]
    assert _run(client.is_preloaded("xiaomi_cam309483277")) is True


def test_reapply_preload_keeps_the_codec_of_the_camera() -> None:
    """The preload is put back with the query it had before.

    The codec has to stay the one the camera sends: a preload that asks
    for the wrong codec is refused and the stream stays without one.
    """
    preload = json.dumps(
        {
            "xiaomi_cam309483277": {
                "consumer": {"id": 111, "format_name": "preload"},
                "query": "video=h265",
            }
        }
    )
    session = FakeSession(
        {
            "GET api/preload": FakeResponse(200, preload),
            "PUT api/preload": FakeResponse(200, ""),
        }
    )
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    assert _run(client.reapply_preload("xiaomi_cam309483277")) is True

    written = [
        (method, kwargs.get("params"))
        for method, _url, kwargs in session.requests
        if method == "PUT"
    ]
    assert written == [
        ("PUT", {"src": "xiaomi_cam309483277", "video": "h265"})
    ]


def test_reapply_preload_does_nothing_without_a_preload() -> None:
    """A stream that was never preloaded has no query to write back."""
    session = FakeSession({"GET api/preload": FakeResponse(200, "{}")})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    assert _run(client.reapply_preload("xiaomi_cam309483277")) is False
    assert not [r for r in session.requests if r[0] == "PUT"]


# --- stall detection -------------------------------------------------------


def test_a_frozen_producer_is_not_a_working_picture() -> None:
    """A producer that stopped receiving is the leftover of a dead session.

    go2rtc keeps the producer in its stream list: the id stays, the byte
    counter stays at the value it reached, and the preload consumer stays
    attached to it. A check that only asks "are there bytes?" calls that a
    working picture, so the integration never rewrites the expired
    signature and never falls back to the cloud source. The camera stays
    dark until somebody restarts go2rtc by hand.
    """
    frozen = json.dumps(
        {
            "xiaomi_cam309483277": {
                "producers": [{"id": 27, "bytes_recv": 667959874}],
                "consumers": [{"id": 26, "format_name": "preload"}],
            }
        }
    )
    session = FakeSession({"GET api/streams": FakeResponse(200, frozen)})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    with patch("asyncio.sleep", new=AsyncMock()):
        assert _run(client.stream_is_stalled("xiaomi_cam309483277")) is True
        assert _run(client.stream_is_working("xiaomi_cam309483277")) is False


def test_a_producer_that_still_receives_is_a_working_picture() -> None:
    """A camera that streams keeps counting bytes, so it is left alone."""
    growing = json.dumps(
        {
            "xiaomi_cam309483277": {
                "producers": [{"id": 27, "bytes_recv": 667959874}],
                "consumers": [{"id": 26, "format_name": "preload"}],
            }
        }
    )
    session = FakeSession({"GET api/streams": FakeResponse(200, growing)})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    counts = iter([100, 200, 300, 400])

    async def _bytes(_self: Any, _name: str) -> int:
        return next(counts)

    with patch.object(Go2RtcClient, "stream_bytes", new=_bytes):
        assert _run(client.stream_is_working("xiaomi_cam309483277")) is True


def test_a_producer_without_an_id_is_not_a_stall() -> None:
    """A producer that never connected has no bytes to compare.

    That is not a frozen session, it is a stream that never came up. The
    caller treats it as "no picture" anyway.
    """
    never = json.dumps(
        {
            "xiaomi_cam309483277": {
                "producers": [{"id": None, "bytes_recv": None}],
                "consumers": [],
            }
        }
    )
    session = FakeSession({"GET api/streams": FakeResponse(200, never)})
    client = Go2RtcClient.create("http://go2rtc:1984", session)  # type: ignore[arg-type]

    with patch("asyncio.sleep", new=AsyncMock()):
        assert _run(client.stream_is_stalled("xiaomi_cam309483277")) is False
        assert _run(client.stream_is_working("xiaomi_cam309483277")) is False
