"""Constants for the xiaomi_go2rtc integration."""

from __future__ import annotations

import urllib.parse
from typing import Final

DOMAIN: Final = "xiaomi_go2rtc"

# The Xiaomi account is not stored by this integration. go2rtc owns the
# account and the pass token; this integration only talks to the go2rtc API.
CONF_GO2RTC_URL: Final = "go2rtc_url"
CONF_REGION: Final = "region"
CONF_RTSP_URL: Final = "rtsp_url"
CONF_CAMERAS: Final = "cameras"
CONF_STREAM_PREFIX: Final = "stream_prefix"
CONF_USER_ID: Final = "user_id"

# Read only mode: this Home Assistant only reads streams that another
# go2rtc already serves. It never talks to the Xiaomi cloud and never
# creates or deletes a go2rtc stream.
#
# A Xiaomi camera accepts one direct session, so a second Home Assistant
# that dials the camera itself would fight the first one. In read only mode
# the camera stays owned by one go2rtc and the other Home Assistant pulls
# the picture over RTSP.
CONF_READ_ONLY: Final = "read_only"

DEFAULT_REGION: Final = "cn"
DEFAULT_GO2RTC_URL: Final = "http://localhost:1984"
DEFAULT_RTSP_URL: Final = "rtsp://localhost:8554"
DEFAULT_STREAM_PREFIX: Final = "xiaomi_cam"


def rtsp_url_for(go2rtc_url: str) -> str:
    """Return the RTSP address that belongs to a go2rtc API address.

    go2rtc serves RTSP on port 8554 and its API on port 1984. Filling in
    both by hand is a chance to get them out of step, and a wrong RTSP
    address means the signature refresher cannot pull the stream - which
    is what keeps the camera alive when the uplink is down.

    An address that is already an RTSP one is returned unchanged.
    """
    address = (go2rtc_url or "").strip()
    if not address:
        return DEFAULT_RTSP_URL
    if address.startswith("rtsp://") or address.startswith("rtsps://"):
        return address

    parts = urllib.parse.urlsplit(address if "//" in address else f"//{address}")
    host = parts.hostname or "localhost"
    port = parts.port
    if port == 1984:
        port = 8554
    elif port is None:
        port = 8554
    scheme = "rtsps" if parts.scheme == "https" else "rtsp"
    return f"{scheme}://{host}:{port}"

# Xiaomi cloud regions understood by go2rtc. The empty string is the default
# endpoint (api.io.mi.com); the rest map to regional endpoints.
REGIONS: Final = {
    "": "api.io.mi.com (預設)",
    "cn": "cn - 中國",
    "de": "de - 德國",
    "i2": "i2 - 印度",
    "ru": "ru - 俄羅斯",
    "sg": "sg - 新加坡",
    "us": "us - 美國",
}

# go2rtc answers with 401 and a JSON body when the login needs a second step.
# The body is the go2rtc xiaomi.LoginError struct.
LOGIN_ERROR_CAPTCHA: Final = "captcha"
LOGIN_ERROR_VERIFY_PHONE: Final = "verify_phone"
LOGIN_ERROR_VERIFY_EMAIL: Final = "verify_email"

# How long to wait for the go2rtc API before giving up. Camera discovery is a
# single request, so this only needs to cover a local round trip.
API_TIMEOUT: Final = 15

# The stream source of a camera entity points at the go2rtc RTSP server.
# go2rtc serves every configured stream under its own name.
ATTR_STREAM_NAME: Final = "stream_name"
ATTR_CAMERA_IP: Final = "camera_ip"
ATTR_DID: Final = "did"
ATTR_MODEL: Final = "model"
ATTR_MAC: Final = "mac"
ATTR_XIAOMI_NAME: Final = "xiaomi_name"

# The transport the camera was dialled with. Empty means go2rtc picks it.
ATTR_TRANSPORT: Final = "transport"

# A camera entry as stored in the config entry options.
CONF_CAMERA_NAME: Final = "name"
CONF_CAMERA_URL: Final = "url"
CONF_CAMERA_INFO: Final = "info"

# The video codec the camera was found to speak. It tells the user why a
# picture is transcoded.
ATTR_VIDEO_CODEC: Final = "video_codec"

# The stream that transcodes the camera to a codec a browser can show.
ATTR_TRANSCODE_STREAM: Final = "transcode_stream"
