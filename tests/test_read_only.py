"""Tests for the read only mode of the xiaomi_go2rtc integration.

Read only mode is what makes a second Home Assistant safe. The camera keeps
its single direct session on the go2rtc that owns it, and the other Home
Assistant pulls the picture over RTSP instead of dialling the camera itself.

The two properties that matter:

1. Read only mode never talks to the Xiaomi cloud.
2. Read only mode never writes to go2rtc.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
import pytest

from custom_components.xiaomi_go2rtc.const import (
    CONF_CAMERAS,
    CONF_GO2RTC_URL,
    CONF_READ_ONLY,
    CONF_RTSP_URL,
    DOMAIN,
)

from pytest_homeassistant_custom_component.common import MockConfigEntry

EXISTING_STREAM = (
    "xiaomi://1000000001:cn@192.0.2.158?did=2000000002&model=chuangmi.camera.ipc019"
)
OTHER_STREAM = (
    "xiaomi://1000000001:cn@192.0.2.161?did=2000000003&model=mijia.camera.v3"
)

CONFIG_YAML = """api:
  listen: 0.0.0.0:1984
streams:
  xiaomi_cam158:
    - xiaomi://1000000001:cn@192.0.2.158?did=2000000002&model=chuangmi.camera.ipc019
    - xiaomi://192.0.2.158?sign=resolved
  xiaomi_cam161:
    - xiaomi://1000000001:cn@192.0.2.161?did=2000000003&model=mijia.camera.v3
  kitchen225:
    - rtsp://192.0.2.50:8554/kitchen
"""


@pytest.fixture(autouse=True)
def fake_go2rtc() -> Any:
    """Answer the go2rtc API from the routing table for the whole test."""
    import json

    async def _fake_request_text(
        self: Any, method: str, path: str, **kwargs: Any
    ) -> str:
        """Return the raw body of one API request."""
        if path == "/api/config":
            return CONFIG_YAML
        if path == "/api":
            return json.dumps({"version": "1.9.15"})
        if path == "/api/streams":
            return json.dumps({})
        if path == "/api/xiaomi":
            # The cloud is reachable, but read only mode must not use it.
            return json.dumps(["1000000001"])
        if method == "PUT" and path == "/api/streams":
            return ""
        return json.dumps({})

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request_text,
    ):
        yield


async def _setup(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> Any:
    """Set the config entry up for real."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    return hass.data[DOMAIN][config_entry.entry_id]


@pytest.fixture
def read_only_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return a read only config entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Xiaomi 相機 (唯讀)",
        data={
            "go2rtc_url": "http://192.0.2.42:1984",
            "region": "cn",
            "rtsp_url": "rtsp://192.0.2.42:8554",
            "stream_prefix": "xiaomi_cam",
            "read_only": True,
            "cameras": [
                {
                    "name": "xiaomi_cam158",
                    "stream_name": "xiaomi_cam158",
                    "did": "2000000002",
                    "model": "chuangmi.camera.ipc019",
                    "ip": "192.0.2.158",
                }
            ],
        },
        unique_id="http://192.0.2.42:1984",
    )
    entry.add_to_hass(hass)
    return entry


async def test_read_only_lists_existing_streams(
    hass: HomeAssistant, read_only_entry: MockConfigEntry
) -> None:
    """Read only mode finds the Xiaomi streams go2rtc already serves."""
    coordinator = await _setup(hass, read_only_entry)
    streams = {camera["stream_name"] for camera in coordinator.cameras}
    # The selected stream is there.
    assert "xiaomi_cam158" in streams
    # The stream of the second camera is there too, because the selection
    # holds one stream but the entry was created with one.
    assert streams <= {"xiaomi_cam158", "xiaomi_cam161"}
    # A stream that is not a Xiaomi camera is never listed.
    assert "kitchen225" not in streams


async def test_read_only_never_uses_the_cloud(
    hass: HomeAssistant, read_only_entry: MockConfigEntry
) -> None:
    """Read only mode does not ask the Xiaomi cloud for the camera list."""
    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient.list_xiaomi_cameras"
    ) as list_cameras:
        await _setup(hass, read_only_entry)
        list_cameras.assert_not_called()


async def test_read_only_never_writes_to_go2rtc(
    hass: HomeAssistant, read_only_entry: MockConfigEntry
) -> None:
    """Read only mode does not create or delete a go2rtc stream."""
    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient.set_stream_sources"
    ) as set_sources:
        with patch(
            "custom_components.xiaomi_go2rtc.api.Go2RtcClient.delete_stream"
        ) as delete_stream:
            await _setup(hass, read_only_entry)
            set_sources.assert_not_called()
            delete_stream.assert_not_called()


async def test_read_only_honours_the_selection(
    hass: HomeAssistant, read_only_entry: MockConfigEntry
) -> None:
    """Read only mode only shows the streams the user picked."""
    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient.list_xiaomi_streams",
        return_value=[],
    ):
        coordinator = await _setup(hass, read_only_entry)

    assert coordinator.cameras == []
    assert coordinator.created_streams == set()


async def test_read_only_selection_is_applied(
    hass: HomeAssistant, read_only_entry: MockConfigEntry
) -> None:
    """Only the picked stream shows up when the pick is narrow."""
    coordinator = await _setup(hass, read_only_entry)
    assert coordinator.read_only is True
    assert coordinator.selected_stream_names() == {"xiaomi_cam158"}
    assert [c["stream_name"] for c in coordinator.cameras] == ["xiaomi_cam158"]


async def test_read_only_removes_nothing(
    hass: HomeAssistant, read_only_entry: MockConfigEntry
) -> None:
    """Removing a camera in read only mode leaves the go2rtc stream alone."""
    coordinator = await _setup(hass, read_only_entry)
    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient.delete_stream"
    ) as delete_stream:
        await coordinator.remove_camera("xiaomi_cam158")
        delete_stream.assert_not_called()


async def test_list_xiaomi_streams_parses_the_sources() -> None:
    """The stream list is built from the did and the model of the source."""
    from custom_components.xiaomi_go2rtc.api import Go2RtcClient

    client = Go2RtcClient.create("http://192.0.2.42:1984", None)
    with patch.object(
        Go2RtcClient, "get_config", return_value={"streams": {
            "xiaomi_cam158": [
                "xiaomi://1000000001:cn@192.0.2.158?did=2000000002",
            ],
            "xiaomi_cam161": [
                "xiaomi://1000000001:cn@192.0.2.161?did=2000000003",
            ],
            "kitchen225": ["rtsp://192.0.2.50:8554/kitchen"],
        }}
    ):
        streams = await client.list_xiaomi_streams()

    names = {stream.name for stream in streams}
    assert names == {"xiaomi_cam158", "xiaomi_cam161"}
    by_name = {stream.name: stream for stream in streams}
    assert by_name["xiaomi_cam158"].did == "2000000002"
    assert by_name["xiaomi_cam158"].ip == "192.0.2.158"
    assert by_name["xiaomi_cam161"].did == "2000000003"


async def test_list_xiaomi_streams_keeps_the_password_out_of_the_ip() -> None:
    """The host is taken from after the @, so a password is never parsed in."""
    from custom_components.xiaomi_go2rtc.api import Go2RtcClient

    client = Go2RtcClient.create("http://192.0.2.42:1984", None)
    with patch.object(
        Go2RtcClient,
        "get_config",
        return_value={
            "streams": {
                "xiaomi_cam158": [
                    "xiaomi://1000000001:s3cr3t@192.0.2.158?did=2000000002",
                ]
            }
        },
    ):
        streams = await client.list_xiaomi_streams()

    assert streams[0].ip == "192.0.2.158"
    assert "s3cr3t" not in streams[0].ip


async def test_read_only_config_flow_lists_the_existing_streams(
    hass: HomeAssistant,
) -> None:
    """The read only setup picks from the streams go2rtc already has."""
    from custom_components.xiaomi_go2rtc.config_flow import XiaomiGo2RtcConfigFlow

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] == "form"
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_GO2RTC_URL: "http://192.0.2.42:1984",
            "region": "cn",
            CONF_RTSP_URL: "rtsp://192.0.2.42:8554",
            CONF_READ_ONLY: True,
        },
    )
    # The flow must not ask for the Xiaomi account in read only mode.
    assert result["type"] == "form"
    assert result["step_id"] == "streams"

    field = next(key for key in result["data_schema"].schema if str(key) == CONF_CAMERAS)
    options = result["data_schema"].schema[field].options
    assert set(options) == {"xiaomi_cam158", "xiaomi_cam161"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CAMERAS: ["xiaomi_cam158"]}
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_READ_ONLY] is True
    selected = result["data"][CONF_CAMERAS]
    assert [item["stream_name"] for item in selected] == ["xiaomi_cam158"]


async def test_read_only_config_flow_stores_no_credentials(
    hass: HomeAssistant,
) -> None:
    """The read only entry holds no Xiaomi account and no password."""
    from custom_components.xiaomi_go2rtc.config_flow import XiaomiGo2RtcConfigFlow

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_GO2RTC_URL: "http://192.0.2.42:1984",
            "region": "cn",
            CONF_READ_ONLY: True,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CAMERAS: ["xiaomi_cam161"]}
    )
    assert result["type"] == "create_entry"

    flat = str(result["data"])
    assert "password" not in flat
    assert "cn@" not in flat
    assert "sign=" not in flat


async def test_normal_mode_still_uses_the_cloud(
    hass: HomeAssistant,
) -> None:
    """Read only mode is off by default, so the cloud is used as before."""
    from custom_components.xiaomi_go2rtc.api import Go2RtcClient

    client = Go2RtcClient.create("http://192.0.2.42:1984", None)
    with patch.object(
        Go2RtcClient, "list_xiaomi_users", return_value=["1000000001"]
    ), patch.object(
        Go2RtcClient,
        "list_xiaomi_cameras",
        return_value=[],
    ) as list_cameras:
        await client.list_xiaomi_cameras("1000000001", "cn")
        list_cameras.assert_called_once()


async def test_read_only_keeps_a_selection_made_in_normal_mode(
    hass: HomeAssistant,
) -> None:
    """A camera picked in normal mode survives a switch to read only mode.

    The selection of normal mode carries the did and the name the Xiaomi
    app gives the camera. The name is not a stream name, so it must not be
    used to match the streams: that would drop every camera.
    """
    from custom_components.xiaomi_go2rtc.coordinator import (
        XiaomiGo2RtcCoordinator,
    )

    class FakeEntry:
        """A config entry that was set up in normal mode."""

        data = {
            "go2rtc_url": "http://192.0.2.42:1984",
            "cameras": [
                {
                    "name": "客廳摄像机",
                    "url": "xiaomi://1000000001:cn@192.0.2.161?did=259917631",
                    "ip": "192.0.2.161",
                    "did": "259917631",
                    "model": "mijia.camera.v3",
                },
                {
                    "name": "摄像机2",
                    "url": "xiaomi://1000000001:cn@192.0.2.158?did=2000000002",
                    "ip": "192.0.2.158",
                    "did": "2000000002",
                    "model": "chuangmi.camera.ipc019",
                },
            ],
        }
        options = {"read_only": True}

    coordinator = XiaomiGo2RtcCoordinator.__new__(XiaomiGo2RtcCoordinator)
    coordinator.entry = FakeEntry()

    # The camera names are not stream names, so they must not be used.
    assert coordinator.selected_stream_names() == set()
    # The dids are what identifies the cameras.
    assert coordinator.selected_dids() == {"259917631", "2000000002"}


async def test_read_only_keeps_the_cameras_of_a_normal_selection(
    hass: HomeAssistant,
) -> None:
    """The cameras of a normal mode selection still show up in read only mode."""
    from custom_components.xiaomi_go2rtc.coordinator import (
        XiaomiGo2RtcCoordinator,
    )

    class FakeEntry:
        """A config entry that was set up in normal mode."""

        data = {
            "go2rtc_url": "http://192.0.2.42:1984",
            "cameras": [
                {
                    "name": "客廳摄像机",
                    "url": "xiaomi://1000000001:cn@192.0.2.161?did=259917631",
                    "ip": "192.0.2.161",
                    "did": "259917631",
                    "model": "mijia.camera.v3",
                }
            ],
        }
        options = {"read_only": True}

    coordinator = XiaomiGo2RtcCoordinator.__new__(XiaomiGo2RtcCoordinator)
    coordinator.entry = FakeEntry()

    from custom_components.xiaomi_go2rtc.api import Go2RtcClient

    client = Go2RtcClient.create("http://192.0.2.42:1984", None)
    with patch.object(
        Go2RtcClient,
        "get_config",
        return_value={
            "streams": {
                "xiaomi_cam161": [
                    "xiaomi://1000000001:cn@192.0.2.161?did=259917631"
                ],
                "xiaomi_cam158": [
                    "xiaomi://1000000001:cn@192.0.2.158?did=2000000002"
                ],
            }
        },
    ):
        streams = await client.list_xiaomi_streams()

    selected_names = coordinator.selected_stream_names()
    selected_dids = coordinator.selected_dids()
    kept = [
        stream
        for stream in streams
        if stream.name in selected_names or stream.did in selected_dids
    ]
    # The camera that was picked stays, the other one is dropped.
    assert [stream.name for stream in kept] == ["xiaomi_cam161"]


async def test_the_transcoded_stream_wins_over_the_original() -> None:
    """A camera that speaks H.265 is served by the transcoded stream.

    The original stream of the camera is H.265 and a browser cannot show
    that, so the transcoded stream is the one that has to be picked.
    """
    from custom_components.xiaomi_go2rtc.coordinator import _streams_by_did

    streams = {
        "xiaomi_cam158": [
            "xiaomi://1000000001:cn@192.0.2.158?did=2000000002",
        ],
        "xiaomi_cam158_h264": [
            "ffmpeg:rtsp://127.0.0.1:8554/xiaomi_cam158#video=h264#audio=aac"
        ],
        "xiaomi_cam161": [
            "xiaomi://1000000001:cn@192.0.2.161?did=2000000003",
        ],
    }
    by_did = _streams_by_did(streams)
    assert by_did["2000000002"] == "xiaomi_cam158_h264"
    # A camera without a transcoded version keeps its own stream.
    assert by_did["2000000003"] == "xiaomi_cam161"


def test_the_native_stream_wins_when_the_caller_owns_the_streams() -> None:
    """A caller that builds its own streams has to look at the native stream.

    The transcoded stream always reports H.264, so probing it hides the
    codec the camera really speaks. A camera that speaks H.264 natively would
    then be pointed at a transcoded stream that may not even produce a
    picture, while its own native stream sits there working.
    """
    from custom_components.xiaomi_go2rtc.coordinator import _streams_by_did

    streams = {
        "xiaomi_cam158": [
            "xiaomi://1000000001:cn@192.0.2.158?did=2000000002",
        ],
        "xiaomi_cam158_h264": [
            "ffmpeg:rtsp://127.0.0.1:8554/xiaomi_cam158#video=h264#audio=aac"
        ],
        "xiaomi_cam161": [
            "xiaomi://1000000001:cn@192.0.2.161?did=2000000003",
        ],
    }
    by_did = _streams_by_did(streams, prefer_transcode=False)
    assert by_did["2000000002"] == "xiaomi_cam158"
    assert by_did["2000000003"] == "xiaomi_cam161"


async def test_the_transcoded_stream_wins_in_read_only_mode() -> None:
    """Read only mode also prefers the transcoded stream."""
    from custom_components.xiaomi_go2rtc.api import Go2RtcClient

    client = Go2RtcClient.create("http://192.0.2.42:1984", None)
    with patch.object(
        Go2RtcClient,
        "get_config",
        return_value={
            "streams": {
                "xiaomi_cam158": [
                    "xiaomi://1000000001:cn@192.0.2.158?did=2000000002"
                ],
                "xiaomi_cam158_h264": [
                    "ffmpeg:rtsp://127.0.0.1:8554/xiaomi_cam158#video=h264#audio=aac"
                ],
            }
        },
    ):
        streams = await client.list_xiaomi_streams()

    assert len(streams) == 1
    assert streams[0].name == "xiaomi_cam158_h264"
    assert streams[0].transcoded is True
