"""Tests for the xiaomi_go2rtc camera entity.

These tests go through the real setup path: a config entry is set up and the
camera entities have to appear on their own.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.xiaomi_go2rtc.const import (
    ATTR_CAMERA_IP,
    ATTR_DID,
    ATTR_MAC,
    ATTR_MODEL,
    ATTR_STREAM_NAME,
    ATTR_XIAOMI_NAME,
    DOMAIN,
)

from pytest_homeassistant_custom_component.common import MockConfigEntry

CAMERA_URL = (
    "xiaomi://1000000001:cn@192.0.2.161?did=2000000003&model=mijia.camera.v3"
)

ROUTES: dict[str, Any] = {
    "GET /api": {"version": "1.9.15", "host": "192.0.2.42:1984"},
    "GET /api/xiaomi?plain": ["1000000001"],
    "GET /api/xiaomi?id": {
        "sources": [
            {
                "name": "客廳摄像机",
                "info": "ip: 192.0.2.161, mac: AA:BB:CC:DD:EE:FF",
                "url": CAMERA_URL,
            }
        ]
    },
    "GET /api/config": {"streams": {}},
    "GET /api/streams": {},
    "PUT /api/streams": "",
}


@pytest.fixture(autouse=True)
def fake_go2rtc() -> Any:
    """Answer the go2rtc API from the routing table for the whole test.

    The patch has to stay active for the whole test: the coordinator refreshes
    in the background, so a patch that only covers the setup would let the
    refresh fall through to the real network.
    """
    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request(ROUTES),
    ):
        yield


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return a config entry for one camera."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Xiaomi 相機 (1)",
        data={
            "go2rtc_url": "http://192.0.2.42:1984",
            "region": "cn",
            "rtsp_url": "rtsp://192.0.2.42:8554",
            "stream_prefix": "xiaomi_cam",
            "cameras": [
                {
                    "name": "客廳摄像机",
                    "url": CAMERA_URL,
                    "info": "ip: 192.0.2.161, mac: AA:BB:CC:DD:EE:FF",
                    "ip": "192.0.2.161",
                    "mac": "AA:BB:CC:DD:EE:FF",
                    "did": "2000000003",
                    "model": "mijia.camera.v3",
                }
            ],
        },
        unique_id="http://192.0.2.42:1984",
    )
    entry.add_to_hass(hass)
    return entry


def _fake_request(routes: dict[str, Any]) -> Any:
    """Return a replacement for the client's request method.

    The fake returns the raw body, because that is what the real client does.
    /api/config is answered with YAML by go2rtc, the other endpoints with
    JSON.
    """
    import json

    import yaml

    def _key(method: str, path: str) -> str:
        """Build the route key of a request."""
        return f"{method} {path.lstrip('/')}"

    normalised: dict[str, Any] = {}
    for route, value in routes.items():
        method, _, path = route.partition(" ")
        normalised[_key(method.strip(), path)] = value

    async def _request_text(
        self: Any, method: str, path: str, **kwargs: Any
    ) -> str:
        key = _key(method, path)
        params = kwargs.get("params") or {}
        if path.endswith("/api/xiaomi"):
            key = f"{key}?id" if params.get("id") else f"{key}?plain"

        if key not in normalised:
            fallback = _key(method, path)
            if fallback in normalised:
                key = fallback
            else:
                from custom_components.xiaomi_go2rtc.api import Go2RtcError

                raise Go2RtcError(f"{key} not found")

        value = normalised[key]
        if isinstance(value, str):
            return value
        if path.endswith("/api/config"):
            return yaml.safe_dump(value)
        return json.dumps(value)

    return _request_text


async def _setup(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> Any:
    """Set the config entry up for real."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    return hass.data[DOMAIN][config_entry.entry_id]


async def test_the_camera_is_created(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """One camera entity shows up for the selected camera."""
    await _setup(hass, config_entry)

    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, config_entry.entry_id)

    assert len(entries) == 1
    assert entries[0].unique_id == "2000000003"

    state = hass.states.get(entries[0].entity_id)
    assert state is not None
    assert state.attributes[ATTR_STREAM_NAME] == "xiaomi_cam2000000003"
    assert state.attributes[ATTR_DID] == "2000000003"
    assert state.attributes[ATTR_MODEL] == "mijia.camera.v3"
    assert state.attributes[ATTR_CAMERA_IP] == "192.0.2.161"
    assert state.attributes[ATTR_MAC] == "AA:BB:CC:DD:EE:FF"


async def test_the_stream_source_is_the_rtsp_url(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The camera points at the go2rtc RTSP server."""
    from homeassistant.components.camera import async_get_stream_source

    await _setup(hass, config_entry)

    registry = er.async_get(hass)
    entity_id = er.async_entries_for_config_entry(registry, config_entry.entry_id)[
        0
    ].entity_id

    source = await async_get_stream_source(hass, entity_id)

    assert source == "rtsp://192.0.2.42:8554/xiaomi_cam2000000003"


async def test_the_webrtc_url_is_built_from_the_api_url(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The WebSocket URL is the go2rtc API URL in its websocket form."""
    coordinator = await _setup(hass, config_entry)

    assert coordinator.webrtc_ws_url("xiaomi_cam2000000003") == (
        "ws://192.0.2.42:1984/api/ws?src=xiaomi_cam2000000003"
    )


async def test_an_https_api_url_becomes_a_websocket_url(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """An https API URL becomes a wss URL."""
    coordinator = await _setup(hass, config_entry)
    coordinator.go2rtc_url = "https://go2rtc.example.com"

    assert coordinator.webrtc_ws_url("xiaomi_cam2000000003") == (
        "wss://go2rtc.example.com/api/ws?src=xiaomi_cam2000000003"
    )


async def test_the_camera_image_comes_from_go2rtc(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A still image is fetched from go2rtc."""
    coordinator = await _setup(hass, config_entry)

    registry = er.async_get(hass)
    entity_id = er.async_entries_for_config_entry(registry, config_entry.entry_id)[
        0
    ].entity_id

    camera = hass.data["camera"].get_entity(entity_id)
    assert camera is not None

    with patch.object(
        coordinator.client, "get_frame", return_value=b"JPEGDATA"
    ) as get_frame:
        image = await camera.async_camera_image()

    assert image == b"JPEGDATA"
    assert get_frame.call_count == 1
    assert get_frame.call_args.args[0] == "xiaomi_cam2000000003"


async def test_a_stored_picture_is_handed_out(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A picture taken in the background is used instead of a new one.

    Home Assistant asks for a snapshot with a hard timeout of ten seconds,
    and go2rtc answers with the next keyframe. A Xiaomi camera sends a
    keyframe only every few seconds, and sometimes every half minute, so
    asking on demand fails far too often. The picture that the background
    task took is therefore used when there is one.
    """
    coordinator = await _setup(hass, config_entry)

    registry = er.async_get(hass)
    entity_id = er.async_entries_for_config_entry(registry, config_entry.entry_id)[
        0
    ].entity_id

    camera = hass.data["camera"].get_entity(entity_id)
    assert camera is not None

    with patch.object(
        coordinator.client, "get_frame", return_value=b"JPEGDATA"
    ) as get_frame:
        # The background task took a picture already.
        await coordinator._take_snapshot("xiaomi_cam2000000003")
        calls_after_snapshot = get_frame.call_count

        image = await camera.async_camera_image()

    assert image == b"JPEGDATA"
    # The stored picture was handed out, so no second request was made.
    assert get_frame.call_count == calls_after_snapshot


async def test_a_request_does_not_wait_longer_than_home_assistant(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A request from Home Assistant gives up before Home Assistant does.

    Home Assistant cuts a camera off after ten seconds. A request that
    waits longer is cut off anyway, and the wait only blocks the request
    for nothing. The request therefore uses a shorter deadline than the
    background task, which is the one that waits patiently.
    """
    from custom_components.xiaomi_go2rtc.const import (
        SNAPSHOT_REQUEST_TIMEOUT_SECONDS,
        SNAPSHOT_TIMEOUT_SECONDS,
    )

    assert SNAPSHOT_REQUEST_TIMEOUT_SECONDS < 10
    assert SNAPSHOT_REQUEST_TIMEOUT_SECONDS < SNAPSHOT_TIMEOUT_SECONDS

    coordinator = await _setup(hass, config_entry)

    registry = er.async_get(hass)
    entity_id = er.async_entries_for_config_entry(registry, config_entry.entry_id)[
        0
    ].entity_id

    camera = hass.data["camera"].get_entity(entity_id)
    assert camera is not None

    with patch.object(
        coordinator.client, "get_frame", return_value=b"JPEGDATA"
    ) as get_frame:
        # No stored picture yet, so the request takes one itself.
        await camera.async_camera_image()

    assert get_frame.call_count == 1
    assert (
        get_frame.call_args.kwargs["timeout"] == SNAPSHOT_REQUEST_TIMEOUT_SECONDS
    )


async def test_a_slow_camera_does_not_hold_up_the_other_cameras(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """One camera that does not answer must not block the others.

    Every camera gets a task of its own. A camera that never answers would
    otherwise keep the whole loop waiting for its timeout, and the pictures
    of the other cameras would go stale.
    """
    import asyncio

    coordinator = await _setup(hass, config_entry)

    slow = "xiaomi_cam2000000004"
    fast = "xiaomi_cam2000000003"
    coordinator.cameras = [
        {ATTR_STREAM_NAME: slow},
        {ATTR_STREAM_NAME: fast},
    ]

    async def _get_frame(
        stream_name: str, timeout: int = 10, cache: str | None = None
    ) -> bytes:
        """Answer fast for one camera and never for the other."""
        if stream_name == slow:
            await asyncio.sleep(3600)
        return b"JPEGDATA"

    with patch.object(coordinator.client, "get_frame", side_effect=_get_frame):
        coordinator._start_snapshots()
        try:
            # Wait for the fast camera to have a picture.
            async with asyncio.timeout(5):
                while fast not in coordinator.snapshots:
                    await asyncio.sleep(0.05)
        finally:
            await coordinator._stop_snapshots()

    assert fast in coordinator.snapshots
    assert coordinator.snapshots[fast][1] == b"JPEGDATA"
    # The camera that never answers has no picture, but the other one does.
    assert slow not in coordinator.snapshots


async def test_the_camera_implements_webrtc_natively(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The camera implements WebRTC natively.

    The native implementation keeps the integration independent of the
    built-in go2rtc integration, so it must not be treated as a plain camera
    that relies on a registered provider.
    """
    from homeassistant.components.camera import StreamType

    await _setup(hass, config_entry)

    registry = er.async_get(hass)
    entity_id = er.async_entries_for_config_entry(registry, config_entry.entry_id)[
        0
    ].entity_id

    camera = hass.data["camera"].get_entity(entity_id)
    assert camera is not None

    assert camera._supports_native_async_webrtc is True
    assert StreamType.WEB_RTC in camera.camera_capabilities.frontend_stream_types


async def test_the_device_is_registered(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The camera shows up as a device with the Xiaomi details."""
    await _setup(hass, config_entry)

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_device(identifiers={(DOMAIN, "2000000003")})

    assert device is not None
    assert device.manufacturer == "Xiaomi"
    assert device.model == "mijia.camera.v3"


async def test_the_stream_is_created_in_go2rtc(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A camera that go2rtc does not know yet gets a stream."""
    coordinator = await _setup(hass, config_entry)

    # go2rtc does not know the stream yet, so the coordinator has to create it
    with patch.object(coordinator.client, "get_config", return_value={"streams": {}}):
        with patch.object(coordinator.client, "set_stream_sources") as set_sources:
            await coordinator.async_refresh()

    set_sources.assert_called_once_with("xiaomi_cam2000000003", [CAMERA_URL])


async def test_an_existing_stream_is_not_overwritten(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A stream that go2rtc already has keeps its sources.

    An existing stream may carry a resolved P2P signature that the refresher
    maintains. Rewriting it would throw that signature away.
    """
    coordinator = await _setup(hass, config_entry)

    existing = {
        "xiaomi_cam2000000003": [
            "xiaomi://192.0.2.161?sign=resolved",
            "xiaomi://1000000001:cn@192.0.2.161?did=2000000003",
        ]
    }

    with patch.object(
        coordinator.client, "get_config", return_value={"streams": existing}
    ):
        with patch.object(coordinator.client, "set_stream_sources") as set_sources:
            await coordinator.async_refresh()

    set_sources.assert_not_called()


async def test_only_the_selected_cameras_become_entities(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A camera the user did not pick does not get an entity.

    The account of the user may hold more cameras than the ones they want in
    Home Assistant. Only the selected ones may show up.
    """
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            "cameras": [
                {
                    "name": "客廳摄像机",
                    "url": CAMERA_URL,
                    "info": "ip: 192.0.2.161, mac: AA:BB:CC:DD:EE:FF",
                    "ip": "192.0.2.161",
                    "mac": "AA:BB:CC:DD:EE:FF",
                    "did": "2000000003",
                    "model": "mijia.camera.v3",
                }
            ],
        },
    )

    other = {
        "sources": [
            {
                "name": "客廳摄像机",
                "info": "ip: 192.0.2.161, mac: AA:BB:CC:DD:EE:FF",
                "url": CAMERA_URL,
            },
            {
                "name": "摄像机2",
                "info": "ip: 192.0.2.158, mac: 11:22:33:44:55:66",
                "url": (
                    "xiaomi://1000000001:cn@192.0.2.158"
                    "?did=2000000002&model=chuangmi.camera.ipc019"
                ),
            },
        ]
    }

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request({**ROUTES, "GET /api/xiaomi?id": other}),
    ):
        await _setup(hass, config_entry)

    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, config_entry.entry_id)

    assert len(entries) == 1
    assert entries[0].unique_id == "2000000003"


async def test_an_existing_stream_is_reused_by_did(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A camera go2rtc already serves keeps its stream.

    The stream may be called something else entirely. The camera is found by
    its did, so no second direct connection to the same camera is created.
    """
    coordinator = await _setup(hass, config_entry)

    existing = {
        "kitchen_cam": [
            "xiaomi://192.0.2.161?sign=resolved",
            "xiaomi://1000000001:cn@192.0.2.161?did=2000000003",
        ]
    }

    with patch.object(
        coordinator.client, "get_config", return_value={"streams": existing}
    ):
        with patch.object(coordinator.client, "set_stream_sources") as set_sources:
            await coordinator.async_refresh()

    set_sources.assert_not_called()
    assert coordinator.cameras[0][ATTR_STREAM_NAME] == "kitchen_cam"


async def test_a_stream_of_another_camera_is_not_touched(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A stream this integration did not create is never deleted."""
    coordinator = await _setup(hass, config_entry)

    # the stream was already there, so the integration did not create it
    coordinator.created_streams.discard("xiaomi_cam2000000003")

    with patch.object(coordinator.client, "delete_stream") as delete_stream:
        await coordinator.remove_camera("xiaomi_cam2000000003")

    delete_stream.assert_not_called()


async def test_a_created_stream_is_removed(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A stream this integration created is deleted again."""
    coordinator = await _setup(hass, config_entry)

    with patch.object(coordinator.client, "delete_stream") as delete_stream:
        await coordinator.remove_camera("xiaomi_cam2000000003")

    delete_stream.assert_called_once_with("xiaomi_cam2000000003")
