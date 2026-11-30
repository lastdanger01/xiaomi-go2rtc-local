"""Camera entity for the xiaomi_go2rtc integration.

The camera talks to go2rtc in two ways:

- RTSP for the HLS fallback and for anything that speaks plain RTSP.
- The go2rtc WebSocket API for WebRTC, which is what the Home Assistant
  frontend uses.

The WebRTC path is implemented natively on the entity rather than through a
registered provider. That way the integration works on its own, and it cannot
end up fighting Home Assistant's built-in go2rtc integration over the same
stream.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
from typing import Any

from aiohttp import ClientSession, ClientWebSocketResponse, WSMsgType
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from webrtc_models import RTCIceCandidateInit

try:  # Home Assistant 2025.12 and newer
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
except ImportError:  # pragma: no cover - older Home Assistant
    from typing import Any as AddConfigEntryEntitiesCallback

from .const import (
    ATTR_CAMERA_IP,
    ATTR_DID,
    ATTR_MAC,
    ATTR_MODEL,
    ATTR_STREAM_NAME,
    ATTR_TRANSCODE_STREAM,
    ATTR_VIDEO_CODEC,
    ATTR_XIAOMI_NAME,
    DOMAIN,
)
from .coordinator import XiaomiGo2RtcCoordinator

_LOGGER = logging.getLogger(__name__)

# go2rtc answers the WebRTC offer over its WebSocket API. The default STUN
# servers are the ones go2rtc itself uses for its own peer connections.
DEFAULT_ICE_SERVERS: list[dict[str, Any]] = [
    {"urls": ["stun:stun.cloudflare.com:3478", "stun:stun.l.google.com:19302"]},
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the cameras of one config entry."""
    coordinator: XiaomiGo2RtcCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        XiaomiGo2RtcCamera(coordinator, camera)
        for camera in coordinator.cameras
        if camera.get(ATTR_STREAM_NAME)
    ]
    if entities:
        async_add_entities(entities)


class XiaomiGo2RtcCamera(CoordinatorEntity[XiaomiGo2RtcCoordinator], Camera):
    """A Xiaomi camera served by go2rtc."""

    # The entity carries the camera name on its own. With has_entity_name the
    # frontend would show the device name and the entity name side by side,
    # and both come from the same camera name, so it would read twice.
    _attr_has_entity_name = False
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(
        self,
        coordinator: XiaomiGo2RtcCoordinator,
        camera: dict[str, Any],
    ) -> None:
        """Initialise the camera."""
        # CoordinatorEntity.__init__ does not call Camera.__init__ through the
        # MRO, so the camera has to be initialised explicitly. Without it the
        # camera is missing _webrtc_provider and friends.
        Camera.__init__(self)
        super().__init__(coordinator)
        self._camera = camera
        self._stream_name: str = camera[ATTR_STREAM_NAME]
        self._attr_unique_id = camera.get(ATTR_DID) or self._stream_name
        self._attr_name = camera.get(ATTR_XIAOMI_NAME) or self._stream_name

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._attr_unique_id)},
            name=self._attr_name,
            manufacturer="Xiaomi",
            model=camera.get(ATTR_MODEL) or None,
            connections={
                (DOMAIN, ATTR_CAMERA_IP): camera[ATTR_CAMERA_IP]
            }
            if camera.get(ATTR_CAMERA_IP)
            else None,
        )
        self._sessions: dict[str, ClientWebSocketResponse] = {}

    @property
    def stream_name(self) -> str:
        """Return the stream this entity shows.

        The coordinator can replace the native stream with a transcoded one
        after the fact, when it finds out that the camera speaks a codec a
        browser cannot use. The entity has to follow that change, otherwise
        it keeps pointing at a stream that stays black.
        """
        for camera in self.coordinator.cameras:
            if (camera.get(ATTR_DID) or "") == (self._camera.get(ATTR_DID) or ""):
                name = str(camera.get(ATTR_STREAM_NAME) or "")
                if name:
                    return name
        return self._stream_name

    @property
    def _rtsp_url(self) -> str:
        """Return the RTSP URL of this camera."""
        return f"{self.coordinator.rtsp_base_url}/{self.stream_name}"

    async def stream_source(self) -> str | None:
        """Return the RTSP source, used for the HLS fallback."""
        return self._rtsp_url

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a still image, taken by go2rtc."""
        return await self.coordinator.get_frame(self.stream_name)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the camera details as attributes."""
        attrs: dict[str, Any] = {ATTR_STREAM_NAME: self.stream_name}
        for key in (
            ATTR_CAMERA_IP,
            ATTR_DID,
            ATTR_MODEL,
            ATTR_MAC,
            ATTR_VIDEO_CODEC,
            ATTR_TRANSCODE_STREAM,
        ):
            if self._camera.get(key):
                attrs[key] = self._camera[key]
        return attrs

    # --- WebRTC -------------------------------------------------------------

    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message: Any
    ) -> None:
        """Handle a WebRTC offer by negotiating it with go2rtc."""
        from homeassistant.components.camera import WebRTCError

        ws_url = self.coordinator.webrtc_ws_url(self.stream_name)

        try:
            ws = await self.coordinator.session.ws_connect(ws_url, heartbeat=30)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Cannot reach go2rtc for WebRTC: %s", err)
            send_message(WebRTCError("webrtc_connect_failed", str(err)))
            return

        self._sessions[session_id] = ws

        async def read_messages() -> None:
            """Forward go2rtc's answer and candidates to the frontend."""
            try:
                async for msg in ws:
                    if msg.type is not WSMsgType.TEXT:
                        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                            break
                        continue

                    payload = _parse_ws_message(msg.data)
                    if payload is None:
                        continue

                    kind = payload.get("type")
                    value = payload.get("value")

                    if kind == "webrtc":
                        answer = _extract_sdp(value)
                        if answer:
                            send_message(_webrtc_answer(answer))
                    elif kind == "webrtc/candidate":
                        if isinstance(value, str) and value:
                            send_message(_webrtc_candidate(value))
                    elif kind == "error":
                        send_message(WebRTCError("webrtc_failed", str(value)))
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("WebRTC session for %s ended: %s", self.stream_name, err)

        reader = asyncio.create_task(read_messages())

        try:
            await ws.send_json(
                {
                    "type": "webrtc",
                    "value": {
                        "type": "offer",
                        "sdp": offer_sdp,
                        "ice_servers": DEFAULT_ICE_SERVERS,
                    },
                }
            )
        except Exception as err:  # noqa: BLE001
            reader.cancel()
            send_message(WebRTCError("webrtc_send_failed", str(err)))

        self._coordinator.ws_tasks.add(reader)
        reader.add_done_callback(self._coordinator.ws_tasks.discard)

    async def async_on_webrtc_candidate(
        self, session_id: str, candidate: RTCIceCandidateInit
    ) -> None:
        """Forward a local ICE candidate to go2rtc."""
        ws = self._sessions.get(session_id)
        if ws is None or ws.closed:
            return
        with suppress(Exception):
            await ws.send_json(
                {"type": "webrtc/candidate", "value": candidate.candidate}
            )

    def close_webrtc_session(self, session_id: str) -> None:
        """Close one WebRTC session."""
        ws = self._sessions.pop(session_id, None)
        if ws is not None and not ws.closed:
            with suppress(Exception):
                asyncio.create_task(ws.close())


def _parse_ws_message(data: Any) -> dict[str, Any] | None:
    """Parse one go2rtc WebSocket message."""
    if isinstance(data, (bytes, bytearray)):
        data = data.decode("utf-8", errors="replace")
    if not isinstance(data, str):
        return None
    try:
        payload = json.loads(data)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _extract_sdp(value: Any) -> str | None:
    """Pull the SDP out of go2rtc's answer message."""
    if isinstance(value, dict):
        sdp = value.get("sdp")
        return sdp if isinstance(sdp, str) else None
    if isinstance(value, str):
        return value
    return None


def _webrtc_answer(sdp: str) -> Any:
    """Build a Home Assistant WebRTC answer message."""
    from homeassistant.components.camera import WebRTCAnswer

    return WebRTCAnswer(sdp)


def _webrtc_candidate(candidate: str) -> Any:
    """Build a Home Assistant WebRTC candidate message."""
    from homeassistant.components.camera import WebRTCCandidate

    return WebRTCCandidate(RTCIceCandidateInit(candidate=candidate))


def _ws_url(api_url: str, stream_name: str) -> str:
    """Return the go2rtc WebSocket URL for a stream."""
    base = api_url.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://") :]
    return f"{base}/api/ws?src={stream_name}"


__all__ = ["XiaomiGo2RtcCamera", "async_setup_entry"]
