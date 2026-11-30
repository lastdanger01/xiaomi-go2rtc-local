"""Config flow for the xiaomi_go2rtc integration.

The flow walks the user through three things:

1. Point at the go2rtc instance.
2. Make sure go2rtc holds a Xiaomi token, logging in if needed.
3. Pick the cameras to bring into Home Assistant.

Step 2 is the interesting one: the Xiaomi account is never stored by this
integration. The credentials go straight to go2rtc's own login endpoint and
are only kept there.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    Go2RtcAuthError,
    Go2RtcClient,
    Go2RtcError,
    XiaomiCamera,
    XiaomiStream,
    encode_captcha,
)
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
    DOMAIN,
    REGIONS,
    rtsp_url_for,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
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

STEP_LOGIN_SCHEMA = vol.Schema(
    {
        vol.Required("username"): str,
        vol.Required("password"): str,
    }
)

STEP_CAPTCHA_SCHEMA = vol.Schema({vol.Required("captcha"): str})

STEP_VERIFY_SCHEMA = vol.Schema({vol.Required("verify"): str})


class XiaomiGo2RtcConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow for the xiaomi_go2rtc integration."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialise the flow."""
        self._client: Go2RtcClient | None = None
        self._data: dict[str, Any] = {}
        self._cameras: list[XiaomiCamera] = []
        self._streams: list[XiaomiStream] = []
        self._pending_login: dict[str, str] = {}

    # --- helpers ------------------------------------------------------------

    def _get_client(self) -> Go2RtcClient:
        """Return the go2rtc client, creating it if needed."""
        if self._client is None:
            session = async_get_clientsession(self.hass)
            self._client = Go2RtcClient.create(
                self._data.get(CONF_GO2RTC_URL, DEFAULT_GO2RTC_URL), session
            )
        return self._client

    async def _list_cameras(self) -> list[XiaomiCamera]:
        """Return the cameras of every Xiaomi account go2rtc holds a token for.

        go2rtc can hold the tokens of more than one Xiaomi account. The
        cameras of all of them are collected, and a camera that shows up
        twice is only listed once.
        """
        client = self._get_client()
        users = await client.list_xiaomi_users()
        if not users:
            return []

        region = self._data.get(CONF_REGION, DEFAULT_REGION)
        cameras: list[XiaomiCamera] = []
        seen: set[str] = set()
        for user_id in users:
            try:
                found = await client.list_xiaomi_cameras(user_id, region)
            except Go2RtcError as err:
                _LOGGER.warning("Cannot list the cameras of %s: %s", user_id, err)
                continue
            for camera in found:
                key = camera.did or camera.url
                if key in seen:
                    continue
                seen.add(key)
                cameras.append(camera)
        return cameras

    # --- steps --------------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask where go2rtc is and check that it answers."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._data = dict(user_input)
            client = self._get_client()
            try:
                await client.get_version()
            except Go2RtcError:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(self._data[CONF_GO2RTC_URL])
                self._abort_if_unique_id_configured()
                if self._data.get(CONF_READ_ONLY):
                    # Read only mode never talks to the Xiaomi cloud, so it
                    # needs no Xiaomi account and no login.
                    return await self.async_step_streams()
                return await self.async_step_login()

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, user_input or {}
            ),
            errors=errors,
        )

    async def async_step_streams(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick the existing go2rtc streams to read.

        This is the read only path: the streams already exist, so the user
        only chooses which of them should show up in Home Assistant.
        """
        errors: dict[str, str] = {}

        try:
            self._streams = await self._get_client().list_xiaomi_streams()
        except Go2RtcError:
            errors["base"] = "cannot_connect"
            self._streams = []

        if not self._streams and not errors:
            errors["base"] = "no_cameras"

        if user_input is not None and self._streams:
            selected = user_input.get(CONF_CAMERAS) or []
            chosen = [stream for stream in self._streams if stream.name in selected]
            if not chosen:
                errors["base"] = "no_camera_selected"
            else:
                data = dict(self._data)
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
                return self.async_create_entry(
                    title=f"Xiaomi 相機 (唯讀, {len(chosen)})", data=data
                )

        options = {stream.name: stream.name for stream in self._streams}
        schema = vol.Schema(
            {
                vol.Required(CONF_CAMERAS, default=list(options)): cv.multi_select(
                    options
                )
            }
        )

        return self.async_show_form(
            step_id="streams",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Log the Xiaomi account in.

        When go2rtc already holds a token, the login is skipped: there is
        nothing to ask the user for.
        """
        errors: dict[str, str] = {}
        client = self._get_client()

        if user_input is not None:
            username = user_input["username"]
            password = user_input["password"]
            self._pending_login = {"username": username, "password": password}
            try:
                await client.xiaomi_login(username, password)
            except Go2RtcAuthError as err:
                return await self._handle_auth_error(err)
            except Go2RtcError:
                errors["base"] = "login_failed"
            else:
                self._pending_login = {}
                return await self.async_step_cameras()

        try:
            users = await client.list_xiaomi_users()
        except Go2RtcError:
            users = []

        if users:
            return await self.async_step_cameras()

        return self.async_show_form(
            step_id="login",
            data_schema=STEP_LOGIN_SCHEMA,
            errors=errors,
        )
    async def _handle_auth_error(self, err: Go2RtcAuthError) -> ConfigFlowResult:
        """Turn go2rtc's auth error into the matching step."""
        if err.captcha:
            return self.async_show_form(
                step_id="captcha",
                data_schema=STEP_CAPTCHA_SCHEMA,
                description_placeholders={"captcha": encode_captcha(err.captcha)},
            )
        if err.verify_phone or err.verify_email:
            target = err.verify_phone or err.verify_email
            return self.async_show_form(
                step_id="verify",
                data_schema=STEP_VERIFY_SCHEMA,
                description_placeholders={"target": target},
            )
        return self.async_show_form(
            step_id="login",
            data_schema=STEP_LOGIN_SCHEMA,
            errors={"base": "login_failed"},
        )

    async def async_step_captcha(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Continue the login with the captcha answer."""
        errors: dict[str, str] = {}
        client = self._get_client()

        if user_input is not None:
            try:
                await client.xiaomi_login_with_captcha(user_input["captcha"])
            except Go2RtcAuthError as err:
                return await self._handle_auth_error(err)
            except Go2RtcError:
                errors["base"] = "login_failed"
            else:
                return await self.async_step_cameras()

        return self.async_show_form(
            step_id="captcha",
            data_schema=STEP_CAPTCHA_SCHEMA,
            errors=errors,
        )

    async def async_step_verify(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Continue the login with the verification code."""
        errors: dict[str, str] = {}
        client = self._get_client()

        if user_input is not None:
            try:
                await client.xiaomi_login_with_verify(user_input["verify"])
            except Go2RtcAuthError as err:
                return await self._handle_auth_error(err)
            except Go2RtcError:
                errors["base"] = "login_failed"
            else:
                return await self.async_step_cameras()

        return self.async_show_form(
            step_id="verify",
            data_schema=STEP_VERIFY_SCHEMA,
            errors=errors,
        )

    async def async_step_cameras(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick the cameras to add."""
        errors: dict[str, str] = {}

        try:
            self._cameras = await self._list_cameras()
        except Go2RtcError:
            errors["base"] = "cannot_connect"
            self._cameras = []

        if not self._cameras and not errors:
            errors["base"] = "no_cameras"

        if user_input is not None and self._cameras:
            selected = user_input.get(CONF_CAMERAS) or []
            chosen = [c for c in self._cameras if c.url in selected]
            if not chosen:
                errors["base"] = "no_camera_selected"
            else:
                data = dict(self._data)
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
                    for camera in chosen
                ]
                return self.async_create_entry(
                    title=f"Xiaomi 相機 ({len(chosen)})", data=data
                )

        options = {camera.url: camera.name for camera in self._cameras}
        schema = vol.Schema(
            {
                vol.Required(CONF_CAMERAS, default=list(options)): cv.multi_select(
                    options
                )
            }
        )

        return self.async_show_form(
            step_id="cameras",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconfigure the go2rtc address."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            data = dict(entry.data)
            data.update(user_input)
            self._data = data
            self._client = None
            try:
                await self._get_client().get_version()
            except Go2RtcError:
                errors["base"] = "cannot_connect"
            else:
                # The camera selection stays as it is: it is not part of this
                # form, and dropping it would remove the cameras.
                #
                # The unique id is the go2rtc address, so it follows the
                # address. Without this the entry keeps the address it was
                # created with, and a Home Assistant that was moved to
                # another go2rtc still claims the old one.
                #
                # The options follow too. The options win over the data, so
                # leaving them behind would keep the old go2rtc in charge.
                options = dict(entry.options)
                options.update(user_input)
                return self.async_update_reload_and_abort(
                    entry,
                    data=data,
                    options=options,
                    unique_id=str(data[CONF_GO2RTC_URL]),
                )

        current = {
            CONF_GO2RTC_URL: entry.data.get(CONF_GO2RTC_URL, DEFAULT_GO2RTC_URL),
            CONF_REGION: entry.data.get(CONF_REGION, DEFAULT_REGION),
            CONF_RTSP_URL: entry.data.get(CONF_RTSP_URL, ""),
            CONF_STREAM_PREFIX: entry.data.get(CONF_STREAM_PREFIX, "xiaomi_cam"),
        }

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, current
            ),
            errors=errors,
        )

    def _get_reconfigure_entry(self) -> ConfigEntry:
        """Return the config entry being reconfigured."""
        return self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> Any:
        """Return the options flow."""
        from .options import XiaomiGo2RtcOptionsFlow

        return XiaomiGo2RtcOptionsFlow(config_entry)


__all__ = ["XiaomiGo2RtcConfigFlow"]
