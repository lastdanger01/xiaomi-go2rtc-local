"""The Xiaomi go2rtc integration.

This integration brings Xiaomi cameras into Home Assistant through a go2rtc
instance.

The important design decision: **this integration stores no Xiaomi
credentials.** The Xiaomi account, the password and the pass token all live
in go2rtc. The integration talks to go2rtc's API and asks it to list the
cameras of the account and to serve them as RTSP streams. That keeps the
credentials out of Home Assistant's config entries and out of its backups.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN
from .coordinator import XiaomiGo2RtcCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.CAMERA]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry
) -> bool:
    """Set up one go2rtc connection."""
    session = async_get_clientsession(hass)
    coordinator = XiaomiGo2RtcCoordinator(hass, entry, session)

    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:  # noqa: BLE001
        # A Xiaomi login that needs a second step, or a go2rtc that is not
        # reachable yet, should not block the setup permanently.
        _LOGGER.debug("First refresh of %s failed: %s", entry.entry_id, err)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload one go2rtc connection."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator: XiaomiGo2RtcCoordinator | None = hass.data.get(DOMAIN, {}).pop(
            entry.entry_id, None
        )
        if coordinator is not None:
            await coordinator.close()
    return unloaded


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry after its options changed."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: Any
) -> bool:
    """Allow the user to remove one camera from go2rtc.

    Removing the device also removes the go2rtc stream, otherwise go2rtc
    would keep dialling a camera that is no longer wanted.
    """
    coordinator: XiaomiGo2RtcCoordinator | None = hass.data.get(DOMAIN, {}).get(
        entry.entry_id
    )
    if coordinator is None:
        return True

    identifiers = {
        identifier
        for domain, identifier in device_entry.identifiers
        if domain == DOMAIN
    }
    for camera in coordinator.cameras:
        if camera.get("did") in identifiers or camera.get("stream_name") in identifiers:
            await coordinator.remove_camera(camera["stream_name"])
            return True

    return True


__all__ = [
    "PLATFORMS",
    "async_remove_config_entry_device",
    "async_setup_entry",
    "async_unload_entry",
]
