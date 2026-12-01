"""Tests for the transcoding that the integration sets up itself.

The point of these tests is the case a self-sufficient Home Assistant runs
into: it builds its own go2rtc streams, so nobody left a transcoded stream
behind. A camera that speaks H.265 would then be black in the browser.

The integration has to notice the codec and build the transcoding stream
by itself.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch, AsyncMock

from homeassistant.core import HomeAssistant
import pytest

from custom_components.xiaomi_go2rtc.const import (
    ATTR_STREAM_NAME,
    ATTR_TRANSCODE_STREAM,
    ATTR_VIDEO_CODEC,
    DOMAIN,
)

from pytest_homeassistant_custom_component.common import MockConfigEntry

H265_URL = (
    "xiaomi://1000000001:cn@192.0.2.158?did=2000000002"
    "&model=chuangmi.camera.ipc019&transport=tcp"
)
H264_URL = (
    "xiaomi://1000000001:cn@192.0.2.161?did=2000000003"
    "&model=mijia.camera.v3&transport=udp"
)

H265_CONFIG_YAML = """streams:
  xiaomi_cam158:
    - xiaomi://1000000001:cn@192.0.2.158?did=2000000002&model=chuangmi.camera.ipc019
"""

H264_CONFIG_YAML = """streams:
  xiaomi_cam161:
    - xiaomi://1000000001:cn@192.0.2.161?did=2000000003&model=mijia.camera.v3
"""

H265_PROBE = {
    "producers": [
        {
            "url": (
                "xiaomi://192.0.2.158?client_private=aa&client_public=bb"
                "&device_public=cc&did=2000000002&sign=dd&transport=tcp"
            ),
            "medias": [
                "video, recvonly, H265",
                "audio, recvonly, PCMA/16000",
            ],
        }
    ]
}

H264_PROBE = {
    "producers": [
        {
            "url": (
                "xiaomi://192.0.2.161?client_private=aa&client_public=bb"
                "&device_public=cc&did=2000000003&sign=dd&transport=udp"
            ),
            "medias": [
                "video, recvonly, H264",
                "audio, recvonly, PCMA/8000",
            ],
        }
    ]
}


def _params(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Return the query parameters of a request as a dict.

    go2rtc calls use a list of pairs for the repeated parameters. The
    ``src`` parameter can appear more than once, so all of its values are
    kept.
    """
    params = kwargs.get("params") or {}
    if isinstance(params, dict):
        return params
    result: dict[str, Any] = {}
    for key, value in params:
        if key == "src":
            result.setdefault("src", []).append(value)
        else:
            result.setdefault(key, value)
    return result


@pytest.fixture
def written() -> dict[str, Any]:
    """Collect what the integration wrote to go2rtc."""
    return {"streams": [], "preload": []}


@pytest.fixture
def camera_case(request: Any) -> dict[str, Any]:
    """Return the camera, the config and the probe of the tested case.

    A test can replace the case with an indirect parameter, which is how
    the same setup is used for a camera that speaks H.264.
    """
    case = {
        "url": H265_URL,
        "did": "2000000002",
        "name": "攝影機",
        "ip": "192.0.2.158",
        "stream": "xiaomi_cam158",
        "config": H265_CONFIG_YAML,
        "probe": H265_PROBE,
    }
    override = getattr(request, "param", None)
    if override:
        case.update(override)
    return case


@pytest.fixture(autouse=True)
def fake_go2rtc(written: dict[str, Any], camera_case: dict[str, Any]) -> Any:
    """Answer the go2rtc API from the routing table for the whole test."""

    async def _fake_request_text(
        self: Any, method: str, path: str, **kwargs: Any
    ) -> str:
        """Return the raw body of one API request."""
        params = _params(kwargs)

        if path == "/api/config":
            return camera_case["config"]
        if path == "/api":
            return json.dumps({"version": "1.9.15"})
        if path == "/api/xiaomi":
            if params.get("id"):
                return json.dumps(
                    {
                        "sources": [
                            {
                                "name": camera_case["name"],
                                "info": (
                                    f"ip: {camera_case['ip']},"
                                    " mac: AA:BB:CC:DD:EE:FF"
                                ),
                                "url": camera_case["url"],
                            }
                        ]
                    }
                )
            return json.dumps(["1000000001"])
        if path == "/api/streams" and method == "GET":
            if params.get("src") == camera_case["stream"]:
                return json.dumps(camera_case["probe"])
            if params.get("src"):
                return json.dumps({})
            # The whole stream list: a stream that was written to is
            # reported as a producer that really receives bytes, so the
            # integration can see that a write brought the picture back.
            live = {}
            for name, sources in written["streams"]:
                live[name] = {
                    "producers": [
                        {
                            "id": 1,
                            "bytes_recv": 1024,
                            "url": sources[0] if sources else "",
                        }
                    ],
                    "consumers": [],
                }
            return json.dumps(live)
        if path == "/api/streams" and method == "PUT":
            sources = params.get("src") or []
            if isinstance(sources, str):
                sources = [sources]
            written["streams"].append((params.get("name"), list(sources)))
            return ""
        if path == "/api/preload":
            if method == "PUT":
                written["preload"].append(params.get("src"))
            return ""
        return json.dumps({})

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request_text,
    ):
        yield



@pytest.fixture(autouse=True)
def no_waiting() -> None:
    """Let the integration check as often as it likes, without waiting.

    A write is only kept when the picture comes back. In a test that
    would mean a real wait of nearly a minute per write, so the wait is
    removed here. The real timing is verified on the hardware.
    """
    with patch(
        "custom_components.xiaomi_go2rtc.signature._sleep",
        new=AsyncMock(return_value=None),
    ):
        yield


@pytest.fixture
def config_entry(hass: HomeAssistant, camera_case: dict[str, Any]) -> MockConfigEntry:
    """Return a config entry for the tested camera."""
    return _make_entry(hass, camera_case)


def _make_entry(
    hass: HomeAssistant, case: dict[str, Any]
) -> MockConfigEntry:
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
                    "name": case["name"],
                    "url": case["url"],
                    "ip": case["ip"],
                    "mac": "AA:BB:CC:DD:EE:FF",
                    "did": case["did"],
                    "model": "chuangmi.camera.ipc019",
                }
            ],
        },
        unique_id="http://192.0.2.42:1984",
    )
    entry.add_to_hass(hass)
    return entry


async def _setup(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> Any:
    """Set the config entry up for real."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN][config_entry.entry_id]


async def test_a_camera_that_speaks_h265_gets_a_transcoding_stream(
    hass: HomeAssistant, config_entry: MockConfigEntry, written: dict[str, Any]
) -> None:
    """A camera a browser cannot show gets a transcoded stream.

    Without this the camera shows up in Home Assistant and stays black.
    """
    coordinator = await _setup(hass, config_entry)

    cameras = coordinator.cameras
    assert len(cameras) == 1
    camera = cameras[0]

    # The entity now points at the transcoded stream.
    assert camera[ATTR_STREAM_NAME] == "xiaomi_cam158_h264"
    assert camera[ATTR_TRANSCODE_STREAM] == "xiaomi_cam158_h264"
    assert camera[ATTR_VIDEO_CODEC] == "H265"

    created = [item for item in written["streams"] if item[0] == "xiaomi_cam158_h264"]
    assert created, "the transcoding stream was not created"

    source = created[0][1][0]
    assert source.startswith("ffmpeg:rtsp://192.0.2.42:8554/xiaomi_cam158")
    assert "video=h264" in source
    assert "audio=aac" in source

    # The transcoded stream is kept warm, so the picture is fast.
    assert "xiaomi_cam158_h264" in written["preload"]


async def test_the_resolved_signature_is_written_back(
    hass: HomeAssistant, config_entry: MockConfigEntry, written: dict[str, Any]
) -> None:
    """The signature the probe found is written into the stream.

    That is what keeps the camera working when the uplink to the Xiaomi
    cloud is down.
    """
    await _setup(hass, config_entry)

    written_to_stream = [
        item for item in written["streams"] if item[0] == "xiaomi_cam158"
    ]
    assert written_to_stream, "the resolved signature was not written back"

    sources = written_to_stream[0][1]
    assert sources[0].startswith("xiaomi://192.0.2.158?")
    assert "client_private=aa" in sources[0]
    # The signed source goes in ALONE. A second direct source would give
    # the camera two P2P sessions to keep straight.
    assert len(sources) == 1


async def test_the_signature_is_not_written_into_the_transcoding_stream(
    hass: HomeAssistant, config_entry: MockConfigEntry, written: dict[str, Any]
) -> None:
    """The signature belongs to the native stream, not to the alias.

    A transcoding stream is an alias: it reads the native stream over
    RTSP. A Xiaomi camera accepts a single direct session, so a direct
    source written into the alias makes a second stream dial the same
    camera. The two streams then fight over that one session, and the
    picture comes and goes.
    """
    await _setup(hass, config_entry)

    for name, sources in written["streams"]:
        if name != "xiaomi_cam158_h264":
            continue
        for source in sources:
            assert not source.startswith("xiaomi://"), (
                f"a direct source was written into the transcoding stream: {source}"
            )

    # The native stream is the one that holds the direct session, so the
    # signature goes there.
    native = [item for item in written["streams"] if item[0] == "xiaomi_cam158"]
    assert native, "nothing was written to the native stream"


async def test_a_camera_that_speaks_h264_is_left_alone(
    hass: HomeAssistant,
    written: dict[str, Any],
    camera_case: dict[str, Any],
) -> None:
    """A camera a browser can show does not get a transcoder.

    Every transcoder is a second producer that competes for the camera.
    """
    camera_case.update(
        {
            "url": H264_URL,
            "did": "2000000003",
            "name": "客廳攝影機",
            "ip": "192.0.2.161",
            "stream": "xiaomi_cam161",
            "config": H264_CONFIG_YAML,
            "probe": H264_PROBE,
        }
    )

    coordinator = await _setup(hass, _make_entry(hass, camera_case))

    camera = coordinator.cameras[0]
    assert camera[ATTR_STREAM_NAME] == "xiaomi_cam161"
    assert camera.get(ATTR_VIDEO_CODEC) is None

    created = [item for item in written["streams"] if item[0] == "xiaomi_cam161_h264"]
    assert not created, "a transcoder was started for a camera that needs none"


@pytest.mark.parametrize(
    "camera_case",
    [
        {
            "url": H264_URL,
            "did": "2000000003",
            "ip": "192.0.2.161",
            "stream": "xiaomi_cam161",
            "config": H264_CONFIG_YAML,
            "probe": H264_PROBE,
        }
    ],
    indirect=True,
)
async def test_a_camera_that_speaks_h264_is_kept_warm_too(
    hass: HomeAssistant, config_entry: MockConfigEntry, written: dict[str, Any]
) -> None:
    """A camera that needs no transcoding still needs a preload.

    go2rtc stops the producer as soon as the last consumer is gone. The
    next snapshot then dials the camera again, and every dial is a new
    P2P session with a new identity: the camera is dialled every fifteen
    seconds, the picture flickers, and the camera never settles.

    The preload is what makes one session last. It is the difference
    between a camera that is dialled once and one that is dialled forever.
    """
    await _setup(hass, config_entry)

    assert "xiaomi_cam161" in written["preload"], (
        "the native stream of a camera that speaks H.264 was not preloaded"
    )
