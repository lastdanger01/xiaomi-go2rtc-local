"""Tests for the transcoding helper of the integration.

The transcoding is what makes a camera that speaks H.265 show a picture in
a browser. Two things have to be right: the codec has to be recognised, and
the transcoding source has to point at the local RTSP port of the same
go2rtc, so the camera is only ever dialled once.
"""

from __future__ import annotations

import pytest

from custom_components.xiaomi_go2rtc.transcode import (
    needs_transcode,
    parse_media_codecs,
    transcode_name,
    transcode_origin,
    transcode_source,
    video_codec,
)


@pytest.mark.parametrize(
    ("media", "expected"),
    [
        ("video, recvonly, H265", ["H265"]),
        ("video, recvonly, H264", ["H264"]),
        ("audio, recvonly, PCMA/16000", ["PCMA"]),
        ("video, sendonly, H264", ["H264"]),
        ("", []),
        ("video", []),
    ],
)
def test_the_codecs_of_a_media_line_are_read(
    media: str, expected: list[str]
) -> None:
    """A media line lists its codecs after the kind and the direction."""
    assert parse_media_codecs(media) == expected


@pytest.mark.parametrize(
    ("medias", "expected"),
    [
        (["video, recvonly, H265"], "H265"),
        (["video, recvonly, H264"], "H264"),
        # The audio must not be mistaken for the video codec.
        (["audio, recvonly, PCMA/8000"], ""),
        ([], ""),
    ],
)
def test_the_video_codec_of_a_stream_is_found(
    medias: list[str], expected: str
) -> None:
    """Only the video medias say anything about the picture."""
    assert video_codec(medias) == expected


@pytest.mark.parametrize(
    ("codec", "expected"),
    [
        ("H265", True),
        ("HEVC", True),
        ("H264", False),
        ("", False),
    ],
)
def test_only_a_codec_a_browser_cannot_use_is_transcoded(
    codec: str, expected: bool
) -> None:
    """Chrome cannot decode H.265, so that camera needs a transcoder.

    An unknown codec is left alone. Guessing would start a transcoder for a
    camera that does not need one, and every transcoder is a second
    producer that competes for the camera.
    """
    assert needs_transcode(codec) is expected


def test_the_transcoding_stream_has_its_own_name() -> None:
    """The transcoded stream must not read itself.

    A stream that reads its own output makes ffmpeg read what it just
    wrote, and the picture breaks up.
    """
    assert transcode_name("xiaomi_cam158") == "xiaomi_cam158_h264"
    assert transcode_name("xiaomi_cam158") != "xiaomi_cam158"


def test_the_transcoding_source_reads_the_local_rtsp_port() -> None:
    """The transcoder reads the go2rtc, not the camera.

    A source that dials the camera a second time makes two direct sessions
    to one camera, and a Xiaomi camera accepts only one. The audio is
    transcoded too, because the native PCMA track cannot be played in a
    browser either.
    """
    source = transcode_source("rtsp://127.0.0.1:8554", "xiaomi_cam158")
    assert source.startswith("ffmpeg:rtsp://127.0.0.1:8554/xiaomi_cam158")
    assert "video=h264" in source
    assert "audio=aac" in source
    # The timeout has to be raised: go2rtc gives ffmpeg five seconds by
    # default, which a Xiaomi camera regularly exceeds on the first dial.
    assert "timeout=20" in source


def test_the_origin_of_a_transcoding_source_is_found() -> None:
    """The name of the stream a transcoder reads is the last path element."""
    source = "ffmpeg:rtsp://127.0.0.1:8554/xiaomi_cam158#video=h264#audio=aac"
    assert transcode_origin(source) == "xiaomi_cam158"
