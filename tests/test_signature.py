"""Tests for the signature refresher.

The refresher is what keeps a Xiaomi camera working when the uplink to
the Xiaomi cloud is down. It harvests the resolved URL from the go2rtc log
and writes it back into the stream.
"""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.xiaomi_go2rtc.signature import (
    CameraTarget,
    SignatureRefresher,
    cloud_source,
    harvest,
    normalize_resolved,
    refresh_camera,
    signature_age_ok,
)

CAMERA = CameraTarget(
    stream_name="xiaomi_cam161",
    did="259917631",
    ip="192.0.2.161",
    model="mijia.camera.v3",
    user_id="1793992516",
    transport="udp",
)

SIGNED_URL = (
    "xiaomi://192.0.2.161?client_private=SECRET&client_public=SECRET"
    "&device_public=SECRET&did=259917631&model=mijia.camera.v3"
    "&sign=SIGNATURE&transport=udp"
)


def _log_line(message: str, timestamp: int | None = None) -> str:
    return json.dumps(
        {
            "level": "debug",
            "time": timestamp if timestamp is not None else int(time.time() * 1000),
            "message": message,
        }
    )


def _client(log: str, sources: list[str] | None = None) -> AsyncMock:
    client = AsyncMock()
    client.get_log = AsyncMock(return_value=log)
    client.get_stream_sources = AsyncMock(
        return_value=sources if sources is not None else []
    )
    client.set_stream_sources = AsyncMock(return_value=None)
    return client


def test_the_cloud_source_carries_the_addressing() -> None:
    source = cloud_source(CAMERA)
    assert source.startswith("xiaomi://1793992516:cn@192.0.2.161?")
    assert "did=259917631" in source
    assert "model=mijia.camera.v3" in source
    assert "transport=udp" in source


def test_the_cloud_source_leaves_the_transport_out_when_it_is_unknown() -> None:
    """go2rtc picks the transport itself, a wrong value breaks the dial."""
    camera = CameraTarget(
        stream_name="xiaomi_cam158",
        did="309483277",
        ip="192.0.2.158",
        model="chuangmi.camera.ipc019",
        user_id="1793992516",
    )
    assert "transport=" not in cloud_source(camera)


@pytest.mark.asyncio
async def test_harvest_returns_the_signed_url() -> None:
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _client(log)

    resolved, timestamp = await harvest(client, CAMERA)

    assert resolved is not None
    assert "sign=SIGNATURE" in resolved
    assert "transport=udp" in resolved
    assert timestamp is not None


@pytest.mark.asyncio
async def test_harvest_ignores_the_dial_of_another_camera() -> None:
    """The go2rtc log is shared. A signature of another camera must not be
    written into this camera's stream: a cs2 signature injected into a
    different camera produces no signal at all."""
    other = (
        "xiaomi://192.0.2.99?client_private=OTHER&client_public=OTHER"
        "&device_public=OTHER&did=999&model=mijia.camera.v3"
        "&sign=OTHERSIGN&transport=udp"
    )
    log = _log_line(f"xiaomi: dial {other}")
    client = _client(log)

    resolved, _ = await harvest(client, CAMERA)

    assert resolved is None


@pytest.mark.asyncio
async def test_harvest_keeps_the_signature_of_its_own_camera() -> None:
    """Two cameras on one instance: the right one has to be picked."""
    other = (
        "xiaomi://192.0.2.99?client_private=OTHER&client_public=OTHER"
        "&device_public=OTHER&did=999&model=mijia.camera.v3"
        "&sign=OTHERSIGN&transport=udp"
    )
    log = "\n".join(
        [
            _log_line(f"xiaomi: dial {other}", timestamp=1000),
            _log_line(f"xiaomi: dial {SIGNED_URL}", timestamp=2000),
        ]
    )
    client = _client(log)

    resolved, timestamp = await harvest(client, CAMERA)

    assert resolved is not None
    assert "sign=SIGNATURE" in resolved
    assert "OTHERSIGN" not in resolved


def test_a_signature_that_is_too_old_is_not_usable() -> None:
    old = int((time.time() - 7200) * 1000)
    assert signature_age_ok(old) is False
    assert signature_age_ok(int(time.time() * 1000)) is True


def test_the_resolved_url_keeps_the_transport_of_the_camera() -> None:
    """A cs2 camera only answers over UDP."""
    url = (
        "xiaomi://192.0.2.161?client_private=SECRET&sign=SIGNATURE&transport=tcp"
    )
    result = normalize_resolved(url, CAMERA)
    assert "transport=udp" in result


@pytest.mark.asyncio
async def test_refresh_writes_the_signed_source_first() -> None:
    """The resolved source has to be first, the cloud source second.

    go2rtc tries the sources in order and falls through on failure, so the
    offline capable source must be the one that is tried first.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _client(log, sources=[cloud_source(CAMERA)])

    await refresh_camera(client, CAMERA)

    written = client.set_stream_sources.await_args.args[1]
    assert written[0].startswith("xiaomi://192.0.2.161?client_private=")
    assert "sign=SIGNATURE" in written[0]
    assert written[1] == cloud_source(CAMERA)


@pytest.mark.asyncio
async def test_refresh_does_not_write_when_nothing_changed() -> None:
    """Every write rebuilds the stream and detaches the producer, so a
    pointless write makes the picture hiccup."""
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    resolved = (
        "xiaomi://192.0.2.161?client_private=SECRET&client_public=SECRET"
        "&device_public=SECRET&did=259917631&model=mijia.camera.v3"
        "&sign=SIGNATURE&transport=udp"
    )
    client = _client(log, sources=[resolved, cloud_source(CAMERA)])

    await refresh_camera(client, CAMERA)

    client.set_stream_sources.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_falls_back_to_the_cloud_source_when_the_signature_is_old() -> None:
    """A signature that is too old cannot be used.

    The cloud source is written so go2rtc dials the camera and mints a new
    signature, which then shows up in the log.
    """
    old = int((time.time() - 7200) * 1000)

    state = {"log": _log_line(f"xiaomi: dial {SIGNED_URL}", timestamp=old)}

    async def fake_sleep(_seconds: float) -> None:
        """Move the clock so the fresh signature counts as new."""
        state["log"] = _log_line(f"xiaomi: dial {SIGNED_URL}")

    client = _client("", sources=[SIGNED_URL, cloud_source(CAMERA)])

    async def get_log() -> str:
        return state["log"]

    client.get_log = get_log

    with patch(
        "custom_components.xiaomi_go2rtc.signature.asyncio.sleep",
        new=fake_sleep,
    ):
        # The first harvest sees the old signature, so the cloud source is
        # written. The harvest after that sees the fresh one.
        await refresh_camera(client, CAMERA)

    written = client.set_stream_sources.await_args.args[1]
    assert cloud_source(CAMERA) in written
    assert len(
        [source for source in written if source.startswith("xiaomi://") and "@" in source]
    ) == 1


@pytest.mark.asyncio
async def test_the_refresher_walks_through_every_camera() -> None:
    """Every camera gets its own refresh, one after the other."""
    camera_a = CameraTarget(
        stream_name="xiaomi_cam158",
        did="309483277",
        ip="192.0.2.158",
        model="chuangmi.camera.ipc019",
        user_id="1793992516",
    )
    client = _client("")
    refresher = SignatureRefresher(client, [camera_a, CAMERA])

    with patch(
        "custom_components.xiaomi_go2rtc.signature.refresh_camera",
        new=AsyncMock(return_value=None),
    ) as refresh:
        await refresher._refresh_all()

    assert refresh.await_count == 2
    assert [call.args[1].did for call in refresh.await_args_list] == [
        "309483277",
        "259917631",
    ]


@pytest.mark.asyncio
async def test_refresh_does_not_add_a_second_cloud_source() -> None:
    """Two cloud sources mean two direct connections to the same camera.

    A Xiaomi camera accepts one session, so a second direct dial fights
    the first one and the picture breaks. The stream starts without a
    cloud source, so one has to be added - and exactly one.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _client(log, sources=[SIGNED_URL])

    await refresh_camera(client, CAMERA)

    written = client.set_stream_sources.await_args.args[1]
    cloud_sources = [
        source
        for source in written
        if source.startswith("xiaomi://") and "@" in source
    ]
    assert len(cloud_sources) == 1


@pytest.mark.asyncio
async def test_refresh_keeps_the_cloud_source_where_it_is() -> None:
    """The cloud source is the fallback and stays behind the signed one."""
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _client(log, sources=[SIGNED_URL])

    await refresh_camera(client, CAMERA)

    written = client.set_stream_sources.await_args.args[1]
    assert written[0] == SIGNED_URL
    assert written[1] == cloud_source(CAMERA)


@pytest.mark.asyncio
async def test_harvest_matches_on_the_did_when_the_ip_changed() -> None:
    """A camera keeps its signature when it changes its IP.

    The did is the stable identity of a device. Matching on the IP alone
    would miss the signature as soon as the camera got a new address.
    """
    moved = (
        "xiaomi://192.0.2.222?client_private=SECRET&client_public=SECRET"
        "&device_public=SECRET&did=259917631&model=mijia.camera.v3"
        "&sign=SIGNATURE&transport=udp"
    )
    log = _log_line(f"xiaomi: dial {moved}")
    client = _client(log)

    resolved, _ = await harvest(client, CAMERA)

    assert resolved is not None
    assert "sign=SIGNATURE" in resolved


def test_the_resolved_url_follows_the_camera_to_its_new_ip() -> None:
    """The signature belongs to a device, not to an address.

    The source has to point at the address the camera has right now,
    otherwise it keeps dialling an address that no longer exists.
    """
    moved = (
        "xiaomi://192.0.2.222?client_private=SECRET&sign=SIGNATURE&transport=udp"
    )
    result = normalize_resolved(moved, CAMERA)
    assert result.startswith("xiaomi://192.0.2.161?")
    assert "sign=SIGNATURE" in result


@pytest.mark.asyncio
async def test_refresh_pulls_the_stream_when_no_signature_is_in_the_log() -> None:
    """Without a pull nothing dials the camera, so nothing can be harvested.

    That deadlock is what leaves a camera dark for hours with only a
    vague symptom.
    """
    # An empty log: there is nothing to harvest yet.
    client = _client("", sources=[cloud_source(CAMERA)])
    camera = CameraTarget(
        stream_name=CAMERA.stream_name,
        did=CAMERA.did,
        ip=CAMERA.ip,
        model=CAMERA.model,
        user_id=CAMERA.user_id,
        transport=CAMERA.transport,
        rtsp_base="rtsp://192.0.2.42:8554",
    )

    with patch(
        "custom_components.xiaomi_go2rtc.signature.trigger_dial",
        new=AsyncMock(return_value=None),
    ) as dial:
        with patch(
            "custom_components.xiaomi_go2rtc.signature.asyncio.sleep",
            new=AsyncMock(),
        ):
            await refresh_camera(client, camera)

    dial.assert_called_once_with("rtsp://192.0.2.42:8554", CAMERA.stream_name)


@pytest.mark.asyncio
async def test_the_refresher_does_not_pull_when_the_signature_is_fresh() -> None:
    """A fresh signature needs no dial, so no stream is pulled."""
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _client(log, sources=[SIGNED_URL, cloud_source(CAMERA)])
    camera = CameraTarget(
        stream_name=CAMERA.stream_name,
        did=CAMERA.did,
        ip=CAMERA.ip,
        model=CAMERA.model,
        user_id=CAMERA.user_id,
        transport=CAMERA.transport,
        rtsp_base="rtsp://192.0.2.42:8554",
    )

    with patch(
        "custom_components.xiaomi_go2rtc.signature.trigger_dial",
        new=AsyncMock(return_value=None),
    ) as dial:
        await refresh_camera(client, camera)

    dial.assert_not_called()
