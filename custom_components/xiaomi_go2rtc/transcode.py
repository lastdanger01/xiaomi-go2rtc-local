"""Detect what a camera speaks and build a transcoding stream for it.

Why this exists
---------------
A Xiaomi camera that speaks H.265 cannot be shown in a browser. Chrome has
no H.265 decoder for WebRTC, so the picture stays black even though the
camera streams perfectly well over RTSP.

go2rtc can fix that by transcoding to H.264. The transcoded stream looks
like this:

    xiaomi_cam158_h264:
      - ffmpeg:rtsp://127.0.0.1:8554/xiaomi_cam158#video=h264#audio=aac

A Home Assistant that only reads the streams another go2rtc already serves
can simply pick the transcoded one. A Home Assistant that builds its own
streams has to create it. That is what this module is for: it works out
which codec a camera speaks, and it builds the transcoding source when the
browser cannot use the camera as it is.

Two details matter and are easy to get wrong:

- The transcoding source has to point at the **local RTSP port of the same
  go2rtc**, not at the camera. A source that dials the camera a second
  time makes two direct sessions to one camera, and a Xiaomi camera
  accepts only one.
- The transcoding stream has to live under a **different name** than the
  stream it reads. A stream that reads itself makes ffmpeg read its own
  output.

The timeout is raised as well. go2rtc gives ffmpeg five seconds by
default, and a Xiaomi camera often needs longer than that for the first
dial, so the transcoder would fail at the very moment it starts.
"""

from __future__ import annotations

# The suffix of the transcoding stream. The native stream keeps its own
# name, so the transcoded one is easy to recognise.
TRANSCODE_SUFFIX = "_h264"

# How long ffmpeg is allowed to take. go2rtc uses five seconds by default,
# which a Xiaomi camera regularly exceeds on the first dial.
FFMPEG_TIMEOUT_SECONDS = 20

# The codecs a browser cannot decode in WebRTC.
BROWSER_UNUSABLE_VIDEO_CODECS = ("H265", "HEVC")

# The codecs that work in a browser.
BROWSER_USABLE_VIDEO_CODECS = ("H264", "AVC", "VP8", "VP9", "AV1")


def parse_media_codecs(media: str) -> list[str]:
    """Return the codec names of one go2rtc media line.

    go2rtc writes a media line as a string:

        video, recvonly, H265
        audio, recvonly, PCMA/16000

    The kind comes first and the direction second. Everything after that
    is a codec, possibly with a clock rate or a channel count attached.
    """
    parts = [part.strip() for part in (media or "").split(",")]
    if len(parts) < 3:
        return []
    codecs: list[str] = []
    for part in parts[2:]:
        name = part.split("/", 1)[0].strip()
        if name:
            codecs.append(name.upper())
    return codecs


def video_codec(medias: list[str]) -> str:
    """Return the video codec a stream speaks, or an empty string.

    Only the video medias count. A camera that also offers PCMA audio says
    nothing about whether its picture can be shown in a browser.
    """
    for media in medias:
        parts = [part.strip() for part in (media or "").split(",")]
        if len(parts) < 3:
            continue
        if parts[0].lower() != "video":
            continue
        for codec in parse_media_codecs(media):
            if codec in ("", "ANY"):
                continue
            return codec
    return ""


def needs_transcode(codec: str) -> bool:
    """Does this codec have to be transcoded for a browser?

    A camera whose codec is not known is left alone. Guessing would mean
    starting a transcoder for a camera that does not need one, and every
    transcoder is a second producer that competes for the camera.
    """
    codec = (codec or "").upper()
    if not codec:
        return False
    return codec in BROWSER_UNUSABLE_VIDEO_CODECS


def preload_codec(codec: str) -> str:
    """Return the codec a preload has to ask for.

    A preload that asks for a codec the camera does not send is refused
    by go2rtc, and the stream stays without a preload. A stream without a
    preload has its producer torn down as soon as the last consumer is
    gone, so the camera is dialled again and again.
    """
    codec = (codec or "").upper()
    if codec in ("H265", "HEVC"):
        return "h265"
    if codec in ("H264", "AVC"):
        return "h264"
    return "h264"


def transcode_name(stream: str) -> str:
    """Return the name of the transcoding stream of one stream."""
    return f"{stream}{TRANSCODE_SUFFIX}"


def transcode_source(rtsp_base: str, stream: str) -> str:
    """Return the source that transcodes one stream to H.264.

    The source reads the **local RTSP port of the same go2rtc**, so the
    camera is only ever dialled once. The audio is transcoded as well,
    because the native PCMA track cannot be played in a browser either.
    """
    base = (rtsp_base or "").rstrip("/")
    return (
        f"ffmpeg:{base}/{stream}"
        f"#video=h264#audio=aac#timeout={FFMPEG_TIMEOUT_SECONDS}"
    )


def transcode_origin(source: str) -> str:
    """Return the stream a transcoding source reads from.

    A transcoding source looks like
    ``ffmpeg:rtsp://127.0.0.1:8554/xiaomi_cam158#video=h264#audio=aac``.
    The name of the stream it reads from is the last path element before
    the fragment.
    """
    body = source.split("ffmpeg:", 1)[-1]
    body = body.split("#", 1)[0]
    _, _, path = body.partition("://")
    _, _, path = path.partition("/")
    path = path.split("?", 1)[0]
    name = path.rsplit("/", 1)[-1]
    return name or ""


__all__ = [
    "BROWSER_UNUSABLE_VIDEO_CODECS",
    "BROWSER_USABLE_VIDEO_CODECS",
    "FFMPEG_TIMEOUT_SECONDS",
    "TRANSCODE_SUFFIX",
    "needs_transcode",
    "preload_codec",
    "parse_media_codecs",
    "transcode_name",
    "transcode_origin",
    "transcode_source",
    "video_codec",
]
