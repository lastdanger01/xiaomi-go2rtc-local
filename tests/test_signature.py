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
    _CameraState,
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


def _client(
    log: str,
    sources: list[str] | None = None,
    live: bool = False,
) -> AsyncMock:
    """Return a fake go2rtc client.

    ``live`` says whether the camera is really producing a picture. That
    is the question the refresher asks before it touches anything: a
    source in the config is not the same thing as a working camera.
    """
    client = AsyncMock()
    client.get_log = AsyncMock(return_value=log)
    client.get_stream_sources = AsyncMock(
        return_value=sources if sources is not None else []
    )
    client.set_stream_sources = AsyncMock(return_value=None)
    client.stream_is_live = AsyncMock(return_value=live)
    client.stream_bytes = AsyncMock(return_value=1024 if live else 0)
    client.stream_is_working = AsyncMock(return_value=live)
    return client



@pytest.fixture(autouse=True)
def no_waiting() -> None:
    """Let the refresher check as often as it likes, without waiting.

    The refresher polls go2rtc until the picture comes back. In a test
    that would mean a real wait of nearly a minute per check, so the
    wait is removed here. The real timing is verified on the hardware.
    """
    with patch(
        "custom_components.xiaomi_go2rtc.signature._sleep",
        new=AsyncMock(return_value=None),
    ):
        yield



def _accepting(log: str, sources: list[str] | None = None) -> AsyncMock:
    """Return a client whose camera accepts whatever is written.

    The camera is dark until something is written, and it works from then
    on. That is what a camera that accepts the signature looks like.
    """
    client = _client(log, sources)
    state = {"live": False}

    async def _is_live(name: str) -> bool:
        return state["live"]

    async def _write(name: str, new_sources: list[str]) -> None:
        state["live"] = True

    # The mocks are wrapped so that the calls can still be inspected.
    client.stream_is_live = AsyncMock(side_effect=_is_live)
    client.set_stream_sources = AsyncMock(side_effect=_write)

    # The bytes keep coming while the camera works. The counter grows, so
    # the refresher sees a stream that really keeps receiving.
    counter = {"bytes": 0}

    async def _bytes(name: str) -> int:
        if not state["live"]:
            return 0
        counter["bytes"] += 1024
        return counter["bytes"]

    client.stream_bytes = AsyncMock(side_effect=_bytes)

    async def _working(name: str) -> bool:
        """The camera works while it keeps receiving bytes."""
        if not state["live"]:
            return False
        return await _bytes(name) != await _bytes(name)

    client.stream_is_working = AsyncMock(side_effect=_working)
    return client


def _refusing(log: str, sources: list[str] | None = None) -> AsyncMock:
    """Return a client whose camera refuses every signature.

    The camera never comes back, no matter what is written. This is what
    a camera that rejected the signature looks like.
    """
    return _client(log, sources, live=False)



def _dying(log: str, sources: list[str] | None = None) -> AsyncMock:
    """Return a client whose camera accepts a producer and then drops it.

    A Xiaomi camera accepts a single session. A producer that competes
    with the one a preload already holds is torn down a few seconds
    later. The producer exists, so a naive check says the picture is
    fine, and the write is kept - while the picture blinks.
    """
    client = _client(log, sources, live=False)
    state = {"writes": 0}

    async def _bytes(name: str) -> int:
        # The bytes stop coming right after the write, so the stream
        # never settles.
        return 1024 if state["writes"] < 1 else 0

    async def _write(name: str, new_sources: list[str]) -> None:
        state["writes"] += 1

    client.stream_bytes = AsyncMock(side_effect=_bytes)
    client.set_stream_sources = AsyncMock(side_effect=_write)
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
async def test_refresh_writes_only_the_signed_source() -> None:
    """The stream carries ONE direct source for the camera.

    A signed source and a cloud source at the same time mean two direct
    connections to one camera. go2rtc starts a producer for each, so the
    camera is dialled twice and has to keep two P2P sessions straight.
    The one that loses is torn down and built again, which is a new
    session every time: the picture flickers and the camera is dialled
    over and over.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _accepting(log, sources=[cloud_source(CAMERA)])

    await refresh_camera(client, CAMERA)

    written = client.set_stream_sources.await_args.args[1]
    assert len(written) == 1
    assert written[0].startswith("xiaomi://192.0.2.161?client_private=")
    assert "sign=SIGNATURE" in written[0]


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
    client = _client(log, sources=[resolved], live=True)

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
        "custom_components.xiaomi_go2rtc.signature._sleep",
        new=fake_sleep,
    ):
        # The first harvest sees the old signature, so the cloud source is
        # written. The harvest after that sees the fresh one.
        await refresh_camera(client, CAMERA)

    written = client.set_stream_sources.await_args.args[1]
    # The cloud source goes in ALONE. The signed source it replaces is
    # dropped, so the camera only ever has one direct source.
    assert written == [cloud_source(CAMERA)]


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
    """The cloud source never joins the signed one.

    Two cloud sources mean two direct connections to the same camera. A
    Xiaomi camera accepts one session, so a second direct dial fights the
    first one and the picture breaks.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _client(log, sources=[SIGNED_URL], live=True)

    await refresh_camera(client, CAMERA)

    # The signed source is already there and nothing changed, so there is
    # no write at all.
    client.set_stream_sources.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_replaces_the_cloud_source_with_the_signed_one() -> None:
    """The signed source takes the place of the cloud source.

    The stream ends up with exactly one direct source, so the camera is
    dialled once and keeps one session.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _accepting(log, sources=[cloud_source(CAMERA)])

    await refresh_camera(client, CAMERA)

    written = client.set_stream_sources.await_args.args[1]
    assert len(written) == 1
    assert written[0] == SIGNED_URL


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


@pytest.mark.asyncio
async def test_a_camera_that_fails_is_left_alone_for_a_while() -> None:
    """A camera that cannot be reached is not dialled over and over.

    Retrying every few seconds does not bring a camera back any sooner.
    It only floods the log and keeps the camera busy with sessions it will
    never finish. The wait grows with every failure.
    """
    camera = CameraTarget(
        stream_name="xiaomi_cam_down",
        did="259917631",
        ip="192.0.2.161",
        model="mijia.camera.v3",
        user_id="1793992516",
    )
    client = _client("")
    refresher = SignatureRefresher(client, [camera])

    with patch(
        "custom_components.xiaomi_go2rtc.signature.refresh_camera",
        new=AsyncMock(side_effect=OSError("no route to host")),
    ) as refresh:
        await refresher._refresh_all()
        await refresher._refresh_all()
        await refresher._refresh_all()

    # The first attempt is made, the next ones are skipped.
    assert refresh.await_count == 1


@pytest.mark.asyncio
async def test_a_camera_that_works_again_is_picked_up_quickly() -> None:
    """The backoff is forgotten after a success."""
    camera = CameraTarget(
        stream_name="xiaomi_cam_back",
        did="259917631",
        ip="192.0.2.161",
        model="mijia.camera.v3",
        user_id="1793992516",
    )
    client = _client("")
    refresher = SignatureRefresher(client, [camera])

    with patch(
        "custom_components.xiaomi_go2rtc.signature.refresh_camera",
        new=AsyncMock(side_effect=OSError("no route to host")),
    ) as refresh:
        await refresher._refresh_all()

    assert refresh.await_count == 1

    # The camera comes back. The next attempt is made as soon as the wait
    # has passed - not one round later.
    state = refresher._state["xiaomi_cam_back"]
    state.failed_at -= state.backoff_seconds + 1

    with patch(
        "custom_components.xiaomi_go2rtc.signature.refresh_camera",
        new=AsyncMock(return_value="xiaomi://192.0.2.161?sign=ok"),
    ) as refresh:
        await refresher._refresh_all()

    assert refresh.await_count == 1


@pytest.mark.asyncio
async def test_the_backoff_grows_with_every_failure() -> None:
    """Every failure in a row waits longer than the one before."""
    from custom_components.xiaomi_go2rtc.signature import _CameraState

    state = _CameraState()
    assert state.backoff_seconds == 0

    state.failed(0.0)
    first = state.backoff_seconds
    state.failed(0.0)
    second = state.backoff_seconds
    state.failed(0.0)
    third = state.backoff_seconds

    assert first < second < third


@pytest.mark.asyncio
async def test_a_working_camera_is_never_taken_apart() -> None:
    """A camera that shows a picture is left alone.

    A write rebuilds the stream and detaches the producer. So a refresher
    that writes into a working camera every few minutes turns a picture
    that was fine into a picture that flickers - and, when the signature
    it writes is refused, into a picture that is gone.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _client(log, sources=[SIGNED_URL], live=True)

    await refresh_camera(client, CAMERA)

    client.set_stream_sources.assert_not_called()


@pytest.mark.asyncio
async def test_a_refused_signature_is_never_written_again() -> None:
    """A signature the camera rejected is not written again.

    go2rtc keeps dialling a refused signature, and every one of those
    dials writes a fresh line into the log with a fresh timestamp. A
    refresher that trusts the timestamp sees a brand new signature that
    the camera already rejected, writes it back, and the camera refuses it
    again. That is a dial storm that never ends.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _refusing(log, sources=[cloud_source(CAMERA)])
    state = _CameraState()

    await refresh_camera(client, CAMERA, state=state)

    # The first attempt is allowed: the camera has to try the signature
    # once to find out that it refuses it.
    assert state.refused_sign == "SIGNATURE", (
        "the refused signature was not remembered"
    )

    # The next round must not write it again.
    client.set_stream_sources.reset_mock()
    await refresh_camera(client, CAMERA, state=state)

    written = [
        call.args[1][0]
        for call in client.set_stream_sources.await_args_list
        if call.args[1]
    ]
    for source in written:
        assert "sign=SIGNATURE" not in source, (
            f"the refused signature was written again: {source}"
        )


@pytest.mark.asyncio
async def test_a_camera_that_refuses_the_signature_gets_the_working_one_back() -> None:
    """A write that does not bring a picture back is undone.

    The camera is left with something that works instead of something
    that looks right.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _refusing(log, sources=[cloud_source(CAMERA)])

    await refresh_camera(client, CAMERA)

    written = [
        call.args[1][0]
        for call in client.set_stream_sources.await_args_list
        if call.args[1]
    ]
    assert written, "nothing was written at all"
    # The last write is the fallback: the cloud source.
    assert written[-1] == cloud_source(CAMERA)


@pytest.mark.asyncio
async def test_a_dark_camera_is_helped_by_the_cloud_source() -> None:
    """A camera that shows nothing is dialled again through the cloud.

    The cloud source is the only source that can mint a fresh signature
    while the uplink to the Xiaomi cloud is up.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _accepting(log, sources=[SIGNED_URL])

    await refresh_camera(client, CAMERA)

    written = [
        call.args[1][0]
        for call in client.set_stream_sources.await_args_list
        if call.args[1]
    ]
    assert written[0] == cloud_source(CAMERA), (
        "the cloud source was not tried first"
    )


@pytest.mark.asyncio
async def test_a_producer_that_is_torn_down_again_is_not_accepted() -> None:
    """A producer that exists but dies again is not a working picture.

    A Xiaomi camera accepts a single session. A producer that competes
    with the one a preload already holds is torn down a few seconds
    later. The picture then blinks: it comes and goes, and every snapshot
    starts another session.

    The write must therefore be undone, so the camera keeps the source
    that works.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _dying(log, sources=[cloud_source(CAMERA)])

    await refresh_camera(client, CAMERA)

    written = [
        call.args[1][0]
        for call in client.set_stream_sources.await_args_list
        if call.args[1]
    ]
    assert written, "nothing was written at all"
    assert written[-1] == cloud_source(CAMERA), (
        "the camera was left with a source that does not keep working"
    )


@pytest.mark.asyncio
async def test_a_camera_that_refuses_every_signature_is_left_alone() -> None:
    """A camera that refuses every signature is left on the source that works.

    go2rtc keeps dialling a refused signature, and every one of those
    dials mints a NEW signature. A refresher that only remembers the
    last signature therefore never sees the same one twice, never backs
    off, and keeps writing.

    Every write rebuilds the stream. The transcoding stream behind it is
    detached while the stream is rebuilt, and the alias the other
    services read answers 404 until it is back. The picture is fine on
    the cloud source, so a write that only risks breaking it is not
    worth it.
    """
    from custom_components.xiaomi_go2rtc.signature import _CameraState

    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _refusing(log, sources=[cloud_source(CAMERA)])
    state = _CameraState()

    await refresh_camera(client, CAMERA, state=state)
    assert state.refused_count == 1, "the refusal was not counted"

    # The next round mints a different signature. The camera refuses it
    # again, and the second refusal is remembered.
    client.set_stream_sources.reset_mock()
    await refresh_camera(client, CAMERA, state=state)

    # After the refusals, the signed source is not tried again right
    # away: the camera stays on the source that works.
    client.set_stream_sources.reset_mock()
    client.get_log = AsyncMock(
        return_value=_log_line(f"xiaomi: dial {SIGNED_URL}", timestamp=9999)
    )
    await refresh_camera(client, CAMERA, state=state)

    written = [
        call.args[1][0]
        for call in client.set_stream_sources.await_args_list
        if call.args[1]
    ]
    for source in written:
        assert "sign=SIGNATURE" not in source, (
            f"a refused camera was written to again: {source}"
        )


@pytest.mark.asyncio
async def test_the_refusal_backoff_grows() -> None:
    """Every refusal in a row waits longer than the one before."""
    from custom_components.xiaomi_go2rtc.signature import _CameraState

    state = _CameraState()
    assert state.refused_backoff_seconds == 0

    state.refused(0.0)
    first = state.refused_backoff_seconds
    state.refused(0.0)
    second = state.refused_backoff_seconds
    state.refused(0.0)
    third = state.refused_backoff_seconds

    assert first < second < third


@pytest.mark.asyncio
async def test_a_frozen_camera_is_helped_by_the_cloud_source() -> None:
    """A camera whose producer stopped receiving is a dead camera.

    The producer is still there: it keeps its id, its byte counter and the
    preload consumer that is attached to it. A check that only asks "are
    there bytes?" calls that a working picture, so the refresher believes
    the camera is fine, never rewrites the expired signature and never
    falls back to the cloud source. The camera stays dark until somebody
    restarts go2rtc by hand.

    So the frozen producer has to be recognised as a dead camera, and the
    cloud source has to be written.
    """
    log = _log_line(f"xiaomi: dial {SIGNED_URL}")
    client = _accepting(log, sources=[SIGNED_URL])

    async def _frozen(name: str) -> bool:
        """The producer exists but no longer receives anything."""
        return False

    client.stream_is_working = AsyncMock(side_effect=_frozen)

    await refresh_camera(client, CAMERA)

    written = [
        call.args[1][0]
        for call in client.set_stream_sources.await_args_list
        if call.args[1]
    ]
    assert written, "the frozen camera was left alone"
    assert written[0] == cloud_source(CAMERA), (
        "the cloud source was not written into the frozen camera"
    )
