"""Tests for the constants of the integration."""

from __future__ import annotations

import pytest

from custom_components.xiaomi_go2rtc.const import rtsp_url_for


@pytest.mark.parametrize(
    ("go2rtc_url", "expected"),
    [
        ("http://127.0.0.1:1984", "rtsp://127.0.0.1:8554"),
        ("http://192.0.2.42:1984", "rtsp://192.0.2.42:8554"),
        ("http://localhost:1984", "rtsp://localhost:8554"),
        ("https://go2rtc.example:1984", "rtsps://go2rtc.example:8554"),
        ("http://192.0.2.42:1234", "rtsp://192.0.2.42:1234"),
        ("rtsp://192.0.2.42:8554", "rtsp://192.0.2.42:8554"),
        ("", "rtsp://localhost:8554"),
    ],
)
def test_the_rtsp_address_follows_the_go2rtc_address(
    go2rtc_url: str, expected: str
) -> None:
    """The two addresses are one setting, not two.

    Filling in both by hand is a chance to get them out of step, and a
    wrong RTSP address means the signature refresher cannot pull the
    stream - which is what keeps the camera alive without the uplink.
    """
    assert rtsp_url_for(go2rtc_url) == expected
