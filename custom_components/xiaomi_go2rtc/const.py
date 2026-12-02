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

# How long to wait for a probe of one stream.
#
# A probe makes go2rtc dial the camera, and a camera that does not answer
# makes go2rtc wait about twenty seconds before it gives up. The client
# has to wait longer than go2rtc does. A client that gives up first
# cancels the request, and a cancelled request is not something the caller
# can catch: it tears down whatever was waiting for it, and one camera
# that is not answering would break the whole integration.
PROBE_TIMEOUT: Final = 45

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

# The stream that dials the camera directly.
#
# The entity can point at a transcoded stream instead, but a transcoded
# stream is only an alias: it reads the native stream over RTSP. The
# signature belongs to the native stream, because that is the one that
# holds the direct session with the camera. A Xiaomi camera accepts a
# single direct session, so a signature written into the alias would make
# two streams dial the same camera and fight over that one session.
ATTR_NATIVE_STREAM_NAME: Final = "native_stream_name"

# Home Assistant asks a camera for a snapshot with a hard timeout of ten
# seconds. go2rtc answers such a request with the next **keyframe** of the
# stream, and a Xiaomi camera sends a keyframe only every few seconds - or
# every half minute, when it decides to be stingy. A snapshot that is taken
# on request therefore fails far too often on such a camera.
#
# The integration keeps a picture of every camera instead, taken in the
# background with a patient timeout, and hands that picture out. The picture
# is at most one keyframe interval old, which for a security camera is the
# difference between a picture and a black box.
SNAPSHOT_INTERVAL_SECONDS: Final = 15

# How long a stored picture is still handed out. A picture that is older
# than this is not a picture of the camera any more, so it is thrown away
# and a new one is taken.
SNAPSHOT_MAX_AGE_SECONDS: Final = 120

# How long the background task waits for a keyframe of a stingy camera.
SNAPSHOT_TIMEOUT_SECONDS: Final = 90

# How long a request from Home Assistant may wait for a picture.
#
# Home Assistant gives a camera ten seconds and no more (its
# CAMERA_IMAGE_TIMEOUT). A request that waits longer than that is cut off
# by Home Assistant anyway, and the wait blocks the request for nothing.
# The request therefore gets a shorter deadline than the background task:
# when there is no stored picture yet, it asks go2rtc for one and lets go
# before Home Assistant gives up.
SNAPSHOT_REQUEST_TIMEOUT_SECONDS: Final = 8

# How long go2rtc keeps its own copy of the last keyframe of a stream.
#
# go2rtc can hand out the keyframe it has already instead of waiting for
# the next one, which turns a request for a picture into an instant answer.
# The duration is deliberately shorter than the polling interval: the
# background task has to get a fresh picture every round, and a cached
# picture would keep refreshing its own lifetime and never be replaced.
SNAPSHOT_CACHE: Final = "10s"

# How long the client waits between two byte counts before it decides that a
# producer has stopped receiving.
#
# A producer that exists but no longer receives bytes is the failure that
# hides the longest. go2rtc keeps the producer in its stream list: the id
# stays, the byte counter stays at the value it reached, and the preload
# consumer stays attached to it. Nothing moves any more.
#
# Every check that only asks "are there bytes?" answers "yes" for such a
# stream, so the integration believes the camera works, never rewrites the
# signature and never falls back to the cloud source. The camera stays dark
# until somebody restarts go2rtc by hand.
#
# A security camera streams continuously, so a pause of this length without
# a single new byte means the session is dead.
STALL_CHECK_SECONDS: Final = 8
