"""Tests for the xiaomi_go2rtc config flow."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant import config_entries, data_entry_flow
from homeassistant.core import HomeAssistant
import pytest

from custom_components.xiaomi_go2rtc.const import (
    CONF_CAMERAS,
    CONF_GO2RTC_URL,
    CONF_REGION,
    DOMAIN,
)

CAMERA_URL = (
    "xiaomi://1000000001:cn@192.0.2.158"
    "?did=2000000002&model=chuangmi.camera.ipc019"
)

OTHER_CAMERA_URL = (
    "xiaomi://1000000001:cn@192.0.2.161"
    "?did=2000000003&model=mijia.camera.v3"
)


@pytest.fixture
def xiaomi_sources() -> dict[str, Any]:
    """Return the camera list go2rtc reports."""
    return {
        "sources": [
            {
                "name": "客廳摄像机",
                "info": "ip: 192.0.2.161, mac: AA:BB:CC:DD:EE:FF",
                "url": (
                    "xiaomi://1000000001:cn@192.0.2.161"
                    "?did=2000000003&model=mijia.camera.v3"
                ),
            },
            {
                "name": "摄像机2",
                "info": "ip: 192.0.2.158, mac: 11:22:33:44:55:66",
                "url": CAMERA_URL,
            },
        ]
    }


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    """Start the config flow."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_the_user_step_shows_the_go2rtc_form(hass: HomeAssistant) -> None:
    """The flow starts by asking where go2rtc is."""
    result = await _start(hass)

    assert result["type"] is data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}


async def test_unreachable_go2rtc_is_reported(hass: HomeAssistant) -> None:
    """A go2rtc that does not answer gives an error on the first step."""
    from custom_components.xiaomi_go2rtc.api import Go2RtcError

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient.get_version",
        side_effect=Go2RtcError("cannot reach go2rtc"),
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_GO2RTC_URL: "http://192.0.2.99:1984", CONF_REGION: "cn"},
        )

    assert result["errors"] == {"base": "cannot_connect"}


async def test_the_full_flow_creates_an_entry(
    hass: HomeAssistant, xiaomi_sources: dict[str, Any]
) -> None:
    """Going through the flow stores the go2rtc address and the cameras."""
    routes = {
        "GET /api": {"version": "1.9.15"},
        "GET /api/xiaomi?id": xiaomi_sources,
        "GET /api/xiaomi?plain": ["1000000001"],
        "GET /api/config": {"streams": {}},
        "GET /api/streams": {},
    }

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request(routes),
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_GO2RTC_URL: "http://192.0.2.42:1984", CONF_REGION: "cn"},
        )

        # go2rtc already holds a token, so the login step is skipped
        assert result["type"] is data_entry_flow.FlowResultType.FORM
        assert result["step_id"] == "cameras"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CAMERAS: [CAMERA_URL]}
        )

    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_GO2RTC_URL] == "http://192.0.2.42:1984"
    assert result["data"][CONF_REGION] == "cn"

    cameras = result["data"][CONF_CAMERAS]
    assert len(cameras) == 1
    assert cameras[0]["did"] == "2000000002"
    assert cameras[0]["model"] == "chuangmi.camera.ipc019"
    assert cameras[0]["ip"] == "192.0.2.158"


async def test_selecting_no_camera_is_rejected(
    hass: HomeAssistant, xiaomi_sources: dict[str, Any]
) -> None:
    """An empty selection does not create an entry."""
    routes = {
        "GET /api": {"version": "1.9.15"},
        "GET /api/xiaomi?id": xiaomi_sources,
        "GET /api/xiaomi?plain": ["1000000001"],
    }

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request(routes),
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_GO2RTC_URL: "http://192.0.2.42:1984", CONF_REGION: "cn"},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CAMERAS: []}
        )

    assert result["type"] is data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"base": "no_camera_selected"}


async def test_the_login_step_is_shown_when_there_is_no_token(
    hass: HomeAssistant
) -> None:
    """Without a token in go2rtc the user is asked for the account."""
    routes = {
        "GET /api": {"version": "1.9.15"},
        "GET /api/xiaomi?plain": [],
    }

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request(routes),
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_GO2RTC_URL: "http://192.0.2.42:1984", CONF_REGION: "cn"},
        )

    assert result["type"] is data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "login"


def _fake_request(routes: dict[str, Any]) -> Any:
    """Return a replacement for the client's request method.

    The route keys are written as ``GET /api/xiaomi``. The client calls the
    path without the leading slash, so the keys are normalised on both sides.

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
        # /api/xiaomi means two different things: without a user id it lists
        # the accounts, with one it lists the cameras. The route key carries
        # the query so the two do not collide.
        key = _key(method, path)
        params = kwargs.get("params") or {}
        if path.endswith("/api/xiaomi"):
            key = f"{key}?id" if params.get("id") else f"{key}?plain"

        if key not in normalised:
            # fall back to the path-only key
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
            # go2rtc answers the config endpoint with YAML
            return yaml.safe_dump(value)
        return json.dumps(value)

    return _request_text


async def test_several_cameras_can_be_selected(
    hass: HomeAssistant, xiaomi_sources: dict[str, Any]
) -> None:
    """More than one camera can be picked, and all of them are stored."""
    routes = {
        "GET /api": {"version": "1.9.15"},
        "GET /api/xiaomi?id": xiaomi_sources,
        "GET /api/xiaomi?plain": ["1000000001"],
        "GET /api/config": {"streams": {}},
        "GET /api/streams": {},
    }

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request(routes),
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_GO2RTC_URL: "http://192.0.2.42:1984", CONF_REGION: "cn"},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CAMERAS: [CAMERA_URL, OTHER_CAMERA_URL]}
        )

    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    cameras = result["data"][CONF_CAMERAS]
    assert len(cameras) == 2
    assert {camera["did"] for camera in cameras} == {"2000000002", "2000000003"}


async def test_the_cameras_step_offers_every_camera(
    hass: HomeAssistant, xiaomi_sources: dict[str, Any]
) -> None:
    """The camera step lists every camera of the account."""
    routes = {
        "GET /api": {"version": "1.9.15"},
        "GET /api/xiaomi?id": xiaomi_sources,
        "GET /api/xiaomi?plain": ["1000000001"],
    }

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request(routes),
    ):
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_GO2RTC_URL: "http://192.0.2.42:1984", CONF_REGION: "cn"},
        )

    assert result["step_id"] == "cameras"
    schema = result["data_schema"].schema
    field = next(key for key in schema if str(key) == CONF_CAMERAS)
    # the value behind the key is the multi_select marker, it carries the options
    assert set(schema[field].options) == {CAMERA_URL, OTHER_CAMERA_URL}


async def test_the_reconfigure_step_moves_the_entry_to_another_go2rtc(
    hass: HomeAssistant,
) -> None:
    """Reconfiguring moves the data, the options and the unique id.

    The unique id is the go2rtc address, so it has to follow it. Otherwise a
    Home Assistant that was pointed at another go2rtc keeps claiming the
    old one, and the options - which win over the data - keep the old
    go2rtc in charge.
    """
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_GO2RTC_URL: "http://192.0.2.42:1984",
            CONF_REGION: "cn",
            "rtsp_url": "rtsp://192.0.2.42:8554",
            "stream_prefix": "xiaomi_cam",
            CONF_CAMERAS: [{"did": "2000000002", "url": CAMERA_URL}],
        },
        options={
            CONF_GO2RTC_URL: "http://192.0.2.42:1984",
            CONF_REGION: "cn",
            "rtsp_url": "rtsp://192.0.2.42:8554",
            "stream_prefix": "xiaomi_cam",
            CONF_CAMERAS: [{"did": "2000000002", "url": CAMERA_URL}],
        },
        unique_id="http://192.0.2.42:1984",
    )
    entry.add_to_hass(hass)

    routes = {"GET /api": {"version": "1.9.15"}}

    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request(routes),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_RECONFIGURE,
                "entry_id": entry.entry_id,
            },
        )
        assert result["step_id"] == "reconfigure"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_GO2RTC_URL: "http://192.0.2.99:1984",
                CONF_REGION: "cn",
                "rtsp_url": "rtsp://192.0.2.99:8554",
                "stream_prefix": "xiaomi_cam",
            },
        )

    assert result["type"] is data_entry_flow.FlowResultType.ABORT

    moved = hass.config_entries.async_get_entry(entry.entry_id)
    assert moved is not None
    assert moved.data[CONF_GO2RTC_URL] == "http://192.0.2.99:1984"
    assert moved.options[CONF_GO2RTC_URL] == "http://192.0.2.99:1984"
    assert moved.unique_id == "http://192.0.2.99:1984"
