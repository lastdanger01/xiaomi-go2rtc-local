"""Options flow for the xiaomi_go2rtc integration.

The options flow is where the cameras are managed after the setup. It lists
the cameras of the Xiaomi account again and lets the user pick which ones
should be in Home Assistant. A camera that is deselected loses its entity,
and its go2rtc stream is left alone unless this integration created it.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, OptionsFlow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import Go2RtcClient, Go2RtcError, XiaomiCamera, XiaomiStream
from .const import (
    CONF_CAMERAS,
    CONF_GO2RTC_URL,
    CONF_READ_ONLY,
    CONF_REGION,
    CONF_RTSP_URL,
    CONF_STREAM_PREFIX,
    DEFAULT_GO2RTC_URL,
    DEFAULT_REGION,
    DEFAULT_RTSP_URL,
    REGIONS,
)

_LOGGER = logging.getLogger(__name__)

CONNECTION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_GO2RTC_URL, default=DEFAULT_GO2RTC_URL): str,
        vol.Required(CONF_REGION, default=DEFAULT_REGION): vol.In(
            {key: key for key in REGIONS}
        ),
        # Empty means the RTSP address is derived from the go2rtc address.
        vol.Optional(CONF_RTSP_URL, default=""): str,
        vol.Optional(CONF_STREAM_PREFIX, default="xiaomi_cam"): str,
        vol.Optional(CONF_READ_ONLY, default=False): bool,
    }
)


async def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
    """Return the options flow of one config entry."""
    return XiaomiGo2RtcOptionsFlow(config_entry)


class XiaomiGo2RtcOptionsFlow(OptionsFlow):
    """Handle the options of one go2rtc connection."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialise the options flow."""
        self._entry = config_entry
        self._cameras: list[XiaomiCamera] = []
        self._streams: list[XiaomiStream] = []

    def _value(self, key: str, default: Any) -> Any:
        """Return one setting of the entry, the options win."""
        if key in self._entry.options:
            return self._entry.options[key]
        return self._entry.data.get(key, default)

    def _sync_entry_address(self, user_input: dict[str, Any]) -> None:
        """Move the entry to the go2rtc address the user just entered.

        The options flow can only write the options. The data and the unique
        id are left behind by it, and both hold the address the entry was
        created with. A Home Assistant that was pointed at another go2rtc
        would then keep claiming the old one, and the data of the entry
        would still name a machine that is not there any more.

        The unique id is the go2rtc address, so it follows the address. It is
        only changed when it is still free, because Home Assistant logs an
        error when two entries of one integration share a unique id.
        """
        address = user_input.get(CONF_GO2RTC_URL)
        if not address or address == self._entry.data.get(CONF_GO2RTC_URL):
            return

        data = dict(self._entry.data)
        data.update(user_input)
        self.hass.config_entries.async_update_entry(self._entry, data=data)

        if self._entry.unique_id == address:
            return
        taken = self.hass.config_entries.async_entry_for_domain_unique_id(
            self._entry.domain, address
        )
        if taken is not None and taken.entry_id != self._entry.entry_id:
            _LOGGER.warning(
                "Not moving the unique id of %s to %s: it is already in use",
                self._entry.title,
                address,
            )
            return
        self.hass.config_entries.async_update_entry(self._entry, unique_id=address)

    @property
    def read_only(self) -> bool:
        """Return True when this entry only reads existing go2rtc streams."""
        return bool(self._value(CONF_READ_ONLY, False))

    async def _list_cameras(self) -> list[XiaomiCamera]:
        """Return the cameras of every Xiaomi account go2rtc holds a token for."""
        session = async_get_clientsession(self.hass)
        client = Go2RtcClient.create(
            self._value(CONF_GO2RTC_URL, DEFAULT_GO2RTC_URL), session
        )
        try:
            users = await client.list_xiaomi_users()
        except Go2RtcError:
            return []

        region = self._value(CONF_REGION, DEFAULT_REGION)
        cameras: list[XiaomiCamera] = []
        seen: set[str] = set()
        for user_id in users:
            try:
                found = await client.list_xiaomi_cameras(user_id, region)
            except Go2RtcError:
                continue
            for camera in found:
                key = camera.did or camera.url
                if key in seen:
                    continue
                seen.add(key)
                cameras.append(camera)
        return cameras

    async def _list_streams(self) -> list[XiaomiStream]:
        """Return the Xiaomi streams go2rtc already serves.

        Read only mode picks these, because it never talks to the Xiaomi
        cloud and has no camera list to pick from.
        """
        session = async_get_clientsession(self.hass)
        client = Go2RtcClient.create(
            self._value(CONF_GO2RTC_URL, DEFAULT_GO2RTC_URL), session
        )
        try:
            return await client.list_xiaomi_streams()
        except Go2RtcError:
            return []

    def _current_selection(self) -> list[dict[str, Any]]:
        """Return the cameras that are currently selected."""
        for source in (self._entry.options, self._entry.data):
            selection = source.get(CONF_CAMERAS)
            if isinstance(selection, list):
                return [item for item in selection if isinstance(item, dict)]
        return []

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Show the menu of the options."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["connection", "cameras"],
        )

    async def async_step_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Manage the go2rtc connection settings."""
        if user_input is not None:
            data = dict(self._entry.options)
            data.update(user_input)
            self._sync_entry_address(user_input)
            return self.async_create_entry(title="", data=data)

        current = {
            CONF_GO2RTC_URL: self._value(CONF_GO2RTC_URL, DEFAULT_GO2RTC_URL),
            CONF_REGION: self._value(CONF_REGION, DEFAULT_REGION),
            CONF_RTSP_URL: self._value(CONF_RTSP_URL, DEFAULT_RTSP_URL),
            CONF_STREAM_PREFIX: self._value(CONF_STREAM_PREFIX, "xiaomi_cam"),
        }

        return self.async_show_form(
            step_id="connection",
            data_schema=self.add_suggested_values_to_schema(
                CONNECTION_SCHEMA, current
            ),
        )

    async def async_step_cameras(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Let the user pick the cameras that should be in Home Assistant."""
        errors: dict[str, str] = {}

        if self.read_only:
            return await self.async_step_streams(user_input)

        try:
            self._cameras = await self._list_cameras()
        except Go2RtcError:
            errors["base"] = "cannot_connect"
            self._cameras = []

        if not self._cameras and not errors:
            errors["base"] = "no_cameras"

        if user_input is not None and self._cameras:
            selected = user_input.get(CONF_CAMERAS) or []
            if not selected:
                errors["base"] = "no_camera_selected"
            else:
                data = dict(self._entry.options)
                data[CONF_CAMERAS] = [
                    {
                        "name": camera.name,
                        "url": camera.url,
                        "info": camera.info,
                        "ip": camera.ip,
                        "mac": camera.mac,
                        "did": camera.did,
                        "model": camera.model,
                    }
                    for camera in self._cameras
                    if camera.url in selected
                ]
                return self.async_create_entry(title="", data=data)

        options = {camera.url: camera.name for camera in self._cameras}
        current = {
            item.get("url")
            for item in self._current_selection()
            if item.get("url")
        }
        default = [url for url in options if url in current] or list(options)

        schema = vol.Schema(
            {
                vol.Required(CONF_CAMERAS, default=default): cv.multi_select(options)
            }
        )

        return self.async_show_form(
            step_id="cameras",
            data_schema=schema,
            errors=errors,
        )


    async def async_step_streams(
        self, user_input: dict[str, Any] | None = None
    ) -> Any:
        """Let the user pick the existing go2rtc streams to read.

        Read only mode picks streams instead of cameras. The streams
        already exist, so this integration never creates or deletes one.
        """
        errors: dict[str, str] = {}

        self._streams = await self._list_streams()
        if not self._streams:
            errors["base"] = "no_cameras"

        if user_input is not None and self._streams:
            selected = user_input.get(CONF_CAMERAS) or []
            chosen = [s for s in self._streams if s.name in selected]
            if not chosen:
                errors["base"] = "no_camera_selected"
            else:
                data = dict(self._entry.options)
                data[CONF_CAMERAS] = [
                    {
                        "name": stream.name,
                        "stream_name": stream.name,
                        "did": stream.did,
                        "model": stream.model,
                        "ip": stream.ip,
                    }
                    for stream in chosen
                ]
                return self.async_create_entry(title="", data=data)

        options = {stream.name: stream.name for stream in self._streams}
        current = {
            item.get("stream_name") or item.get("name")
            for item in self._current_selection()
            if isinstance(item, dict)
        }
        default = [name for name in options if name in current] or list(options)

        schema = vol.Schema(
            {
                vol.Required(CONF_CAMERAS, default=default): cv.multi_select(options)
            }
        )

        return self.async_show_form(
            step_id="cameras",
            data_schema=schema,
            errors=errors,
        )


__all__ = ["XiaomiGo2RtcOptionsFlow", "async_get_options_flow"]
