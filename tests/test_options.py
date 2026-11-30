"""Tests for the xiaomi_go2rtc options flow.

The options flow is where the camera selection is changed after the setup.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant
import pytest

from custom_components.xiaomi_go2rtc.const import (
    CONF_CAMERAS,
    CONF_GO2RTC_URL,
    CONF_REGION,
    DOMAIN,
)

from pytest_homeassistant_custom_component.common import MockConfigEntry

CAMERA_URL = (
    "xiaomi://1000000001:cn@192.0.2.161?did=2000000003&model=mijia.camera.v3"
)
OTHER_CAMERA_URL = (
    "xiaomi://1000000001:cn@192.0.2.158?did=2000000002&model=chuangmi.camera.ipc019"
)

ROUTES: dict[str, Any] = {
    "GET /api": {"version": "1.9.15"},
    "GET /api/xiaomi?plain": ["1000000001"],
    "GET /api/xiaomi?id": {
        "sources": [
            {
                "name": "客廳摄像机",
                "info": "ip: 192.0.2.161, mac: AA:BB:CC:DD:EE:FF",
                "url": CAMERA_URL,
            },
            {
                "name": "摄像机2",
                "info": "ip: 192.0.2.158, mac: 11:22:33:44:55:66",
                "url": OTHER_CAMERA_URL,
            },
        ]
    },
}


def _fake_request(routes: dict[str, Any]) -> Any:
    """Return a replacement for the client's request method."""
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
            from custom_components.xiaomi_go2rtc.api import Go2RtcError

            raise Go2RtcError(f"{key} not found")
        value = normalised[key]
        if isinstance(value, str):
            return value
        if path.endswith("/api/config"):
            return yaml.safe_dump(value)
        return json.dumps(value)

    return _request_text


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return a config entry with one selected camera."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Xiaomi 相機 (1)",
        data={
            CONF_GO2RTC_URL: "http://192.0.2.42:1984",
            CONF_REGION: "cn",
            "rtsp_url": "rtsp://192.0.2.42:8554",
            "stream_prefix": "xiaomi_cam",
            CONF_CAMERAS: [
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


async def _start(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    """Start the options flow."""
    return await hass.config_entries.options.async_init(entry.entry_id)


async def test_the_options_menu_is_shown(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The options flow starts with a menu."""
    result = await _start(hass, config_entry)

    assert result["type"] is data_entry_flow.FlowResultType.MENU
    assert result["step_id"] == "init"


async def test_the_camera_step_lists_every_camera(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The camera step of the options offers every camera of the account."""
    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request(ROUTES),
    ):
        result = await _start(hass, config_entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "cameras"}
        )

    assert result["step_id"] == "cameras"
    schema = result["data_schema"].schema
    field = next(key for key in schema if str(key) == CONF_CAMERAS)
    assert set(schema[field].options) == {CAMERA_URL, OTHER_CAMERA_URL}


async def test_the_camera_selection_can_be_changed(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Picking another set of cameras stores them in the options."""
    with patch(
        "custom_components.xiaomi_go2rtc.api.Go2RtcClient._request_text",
        _fake_request(ROUTES),
    ):
        result = await _start(hass, config_entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "cameras"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_CAMERAS: [OTHER_CAMERA_URL]}
        )

    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    cameras = result["data"][CONF_CAMERAS]
    assert len(cameras) == 1
    assert cameras[0]["did"] == "2000000002"


async def test_the_connection_settings_can_be_changed(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The go2rtc address can be changed in the options."""
    result = await _start(hass, config_entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "connection"}
    )

    assert result["step_id"] == "connection"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_GO2RTC_URL: "http://192.0.2.99:1984",
            CONF_REGION: "cn",
            "rtsp_url": "rtsp://192.0.2.99:8554",
            "stream_prefix": "xiaomi_cam",
        },
    )

    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_GO2RTC_URL] == "http://192.0.2.99:1984"


async def test_the_address_change_moves_the_entry_data_and_unique_id(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Pointing the entry at another go2rtc moves the data and the unique id.

    The options flow can only write the options. When it leaves the data
    and the unique id behind, the entry keeps claiming the go2rtc it was
    created with, and the data still names a machine that is not there any
    more.
    """
    result = await _start(hass, config_entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "connection"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_GO2RTC_URL: "http://192.0.2.99:1984",
            CONF_REGION: "cn",
            "rtsp_url": "",
            "stream_prefix": "xiaomi_cam",
        },
    )

    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY

    entry = hass.config_entries.async_get_entry(config_entry.entry_id)
    assert entry is not None
    assert entry.data[CONF_GO2RTC_URL] == "http://192.0.2.99:1984"
    assert entry.unique_id == "http://192.0.2.99:1984"


async def test_the_unique_id_is_not_moved_when_it_is_already_in_use(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """A taken unique id is left alone instead of breaking the other entry."""
    other = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_GO2RTC_URL: "http://192.0.2.99:1984", CONF_REGION: "cn"},
        options={},
        unique_id="http://192.0.2.99:1984",
    )
    other.add_to_hass(hass)

    result = await _start(hass, config_entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "connection"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_GO2RTC_URL: "http://192.0.2.99:1984",
            CONF_REGION: "cn",
            "rtsp_url": "",
            "stream_prefix": "xiaomi_cam",
        },
    )

    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY

    entry = hass.config_entries.async_get_entry(config_entry.entry_id)
    assert entry is not None
    assert entry.unique_id == "http://192.0.2.42:1984"
