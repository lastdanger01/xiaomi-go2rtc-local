"""Keep the Xiaomi camera working when the uplink is down.

Why this exists
---------------
go2rtc's normal Xiaomi source resolves the P2P signature against the Xiaomi
cloud on every dial. When the uplink fails, the camera becomes unreachable
even though it sits on the local network and has a perfectly good
connection to the go2rtc that serves it.

A **resolved** source carries the signature inline:

    xiaomi://<ip>?client_private=..&client_public=..&sign=..&transport=tcp

That source never touches the cloud. go2rtc logs it when it dials the
camera, so the signature can be harvested from the log and written back
into the stream. The camera then keeps working with the WAN down.

The signature is good for roughly two to two and a half hours, so it has
to be refreshed before it expires. That is what this module does, from
inside the integration: a background task harvests the signature from
the go2rtc log and writes it back.

Source order is what makes the fallback work. go2rtc tries a stream's
sources in order and falls through on failure:

    xiaomi://<ip>?client_private=..&sign=..   # resolved: offline capable
    xiaomi://<user>:cn@<ip>?did=..&model=..    # cloud: can mint a fresh one

The resolved source must stay first. The cloud source is kept as a later
fallback because it can obtain a new signature once the WAN returns, and
because a rejected signature can never be harvested again - harvesting
needs a successful dial.

Secrets
-------
Nothing secret is stored in the config entry, written to disk, or logged.
The resolved URL is harvested from the go2rtc log at runtime and pushed
straight back into go2rtc.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

from .api import Go2RtcError, Go2RtcClient, query_value

_LOGGER = logging.getLogger(__name__)


async def _sleep(seconds: float) -> None:
    """Wait a moment.

    This is a function of its own so that a test can remove the wait
    without touching ``asyncio.sleep`` itself, which would break every
    timer in the event loop.
    """
    await asyncio.sleep(seconds)

# A signed URL is good for roughly two hours. Measured on a real camera: a
# signature minted at 19:01 still worked at 20:43 and was dead by 21:33.
# Ninety minutes is a safe cut-off.
SIGNATURE_MAX_MINUTES = 90

# How often the signature is checked. A signature lasts about two hours, so
# checking every ten minutes is frequent enough without being wasteful.
DEFAULT_REFRESH_SECONDS = 600

# The signature is written back only when it really changed. Every write
# rebuilds the stream object and detaches the running producer, so a
# pointless write makes the picture hiccup.
_WRITE_GRACE_SECONDS = 30

# How long a failed attempt is remembered before the next one is made.
#
# A camera that is down - rebooting, changing its address, waiting for a
# DHCP lease - cannot be dialled. Retrying every few seconds does not make
# it come back any sooner, it only floods the log and hammers the camera
# with sessions it will never accept. The wait grows with every failure
# and shrinks again after a success, so a camera that comes back is picked
# up quickly while a camera that stays down is left alone.
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 1800

# The signature of one camera is written back at most once per this many
# seconds, even when the refresher asks for it more often. A write detaches
# the running producer, so a write that happens too soon after the previous
# one breaks a session that was working fine.
WRITE_MIN_INTERVAL_SECONDS = 300

# How long an installed signature is trusted before it is renewed. A
# signature lasts about two hours, so renewing it after an hour leaves
# plenty of room for the renewal to fail and be retried.
SIGNATURE_RENEW_SECONDS = 3600

# How long the refresher waits for a picture to come back after a write,
# and how often it looks while waiting. The wait is counted in attempts
# so that a caller who shortens the sleep does not shorten the number of
# chances it gets.
LIVE_POLL_SECONDS = 3.0
LIVE_POLL_ATTEMPTS = 15

# How often the go2rtc log is polled for a signature that the camera
# just minted. A Xiaomi camera answers a dial in about sixteen seconds.
HARVEST_POLL_SECONDS = 5.0
HARVEST_POLL_ATTEMPTS = 18

# A producer that exists is not a working picture.
#
# A Xiaomi camera accepts a single session. A new producer that competes
# with the one a preload already holds is torn down a few seconds later,
# so the picture blinks: it comes, it goes, and every snapshot starts a
# new session again.
#
# A write is therefore only kept when the stream keeps receiving bytes
# for this many seconds. The check has to outlast the teardown, which
# happens after a few seconds.
LIVE_STABLE_SECONDS = 12.0

# How many times in a row the stream has to show that it is still
# receiving before it counts as a stable picture.
LIVE_STABLE_CHECKS = 3

# How long to wait before a signature that the camera refused is tried
# again, and how much that wait grows with every refusal.
#
# A camera that refuses a signature keeps being dialled by go2rtc, and
# every one of those dials mints a NEW signature. A refresher that only
# remembers the last signature therefore never sees the same one twice
# and never backs off: it writes, the camera refuses, it writes again.
#
# Each of those writes rebuilds the stream, which detaches the
# transcoding stream behind it, and the alias the other services read
# answers 404 until it is back. So a camera that refuses signatures is
# left on the source that works, and the signed source is only tried
# again after a real wait.
REFUSED_BACKOFF_BASE_SECONDS = 900.0
REFUSED_BACKOFF_MAX_SECONDS = 3600.0


@dataclass(frozen=True)
class CameraTarget:
    """One camera the refresher keeps signed.

    The did is the identity of a camera; its IP changes over time, so the
    name of the stream must not be built from the IP.
    """

    stream_name: str
    did: str
    ip: str
    model: str
    user_id: str
    # The transport the camera was dialled with. Empty means go2rtc picks it,
    # which is the safe default: a wrong value stops the camera answering.
    transport: str = ""
    # The RTSP base of the go2rtc that serves the camera. It is needed to
    # pull the stream, which is what makes go2rtc dial the camera at all.
    rtsp_base: str = ""


def _is_cloud_source(source: str) -> bool:
    """Is this the cloud source?

    The cloud source carries the Xiaomi account id in front of the colon.
    The resolved source has no account, only the camera address.
    """
    rest = source[len("xiaomi://") :] if source.startswith("xiaomi://") else source
    if "@" not in rest:
        return False
    # The cloud source carries the account id: "user:region@host".
    account = rest.split("@", 1)[0]
    return ":" in account


def cloud_source(camera: CameraTarget) -> str:
    """The cloud source: needs the WAN, but can mint a fresh signature.

    The transport is only written when it is known. go2rtc picks the right
    one by itself, and a wrong value stops the camera from answering.
    """
    source = (
        f"xiaomi://{camera.user_id}:cn@{camera.ip}"
        f"?did={camera.did}&model={camera.model}"
    )
    if camera.transport:
        source += f"&transport={camera.transport}"
    return source


def normalize_resolved(url: str, camera: CameraTarget) -> str:
    """Keep the resolved URL pointing at the camera it belongs to.

    The signature belongs to a device, not to an address. A camera that
    changes its IP keeps the same signature, so the URL is rewritten to
    the address the camera has right now - otherwise the source would
    keep dialling an address that no longer exists.

    The transport is forced as well: a cs2 camera only answers over UDP.
    """
    parts = urllib.parse.urlsplit(url)
    query = {
        key: value[0]
        for key, value in urllib.parse.parse_qs(parts.query).items()
    }
    changed = False

    if parts.hostname != camera.ip:
        query.pop("host", None)
        changed = True
    if camera.transport and query.get("transport") != camera.transport:
        query["transport"] = camera.transport
        changed = True

    if not changed:
        return url
    return f"xiaomi://{camera.ip}?{urllib.parse.urlencode(query)}"


def signature_age_ok(
    resolved_at_ms: int | None, max_age_minutes: int = SIGNATURE_MAX_MINUTES
) -> bool:
    """Is the harvested signature still usable?"""
    if not resolved_at_ms:
        return True
    age_minutes = (time.time() * 1000 - resolved_at_ms) / 60000.0
    return age_minutes < max_age_minutes


async def rtsp_describe(
    rtsp_base: str, stream: str, timeout: float = 15.0
) -> tuple[str | None, str]:
    """DESCRIBE an RTSP stream with plain sockets.

    A DESCRIBE is enough to make go2rtc dial the camera; the media does not
    have to flow. It works without ffmpeg on the host, which matters
    because Home Assistant does not always have it.
    """
    parts = urllib.parse.urlsplit(rtsp_base)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 554

    def _describe() -> tuple[str | None, str]:
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
        except OSError:
            return None, ""
        try:
            sock.settimeout(timeout)
            request = (
                f"DESCRIBE rtsp://{host}:{port}/{stream} RTSP/1.0\r\n"
                "CSeq: 1\r\n"
                "Accept: application/sdp\r\n"
                "User-Agent: xiaomi-go2rtc-local\r\n\r\n"
            )
            sock.sendall(request.encode())
            buffer = b""
            while b"\r\n\r\n" not in buffer:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buffer += chunk
            head, _, rest = buffer.partition(b"\r\n\r\n")
            match = re.search(rb"Content-Length:\s*(\d+)", head, re.I)
            want = int(match.group(1)) if match else 0
            body = rest
            while len(body) < want:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                body += chunk
            status = head.decode(errors="replace").split("\r\n")[0]
            return status, body[:want].decode(errors="replace")
        except OSError:
            return None, ""
        finally:
            try:
                sock.close()
            except OSError:
                pass

    return await asyncio.get_running_loop().run_in_executor(None, _describe)


async def trigger_dial(
    rtsp_base: str, stream: str, timeout: float = 45.0
) -> None:
    """Pull the stream so go2rtc dials the camera and logs its URL.

    This is what breaks the deadlock. go2rtc only writes the resolved URL
    into its log when it actually dials the camera. When nobody is looking
    at the picture, nothing dials, no signature shows up in the log, and
    the refresher has nothing to harvest. Pulling the stream forces the
    dial, and the signature appears.
    """
    status, _ = await rtsp_describe(rtsp_base, stream, timeout=timeout)
    if status is None:
        _LOGGER.debug("Cannot pull %s to force a dial", stream)


async def harvest(
    client: Go2RtcClient, camera: CameraTarget | None = None
) -> tuple[str | None, int | None]:
    """Return the resolved URL and its timestamp from the go2rtc log.

    The go2rtc log is shared by every stream on the instance, so it can
    contain a dial line for a DIFFERENT camera. Taking the last line
    blindly mixes credentials between cameras: a cs2 signature from one
    camera injected into another camera's stream produces no signal at all.
    """
    try:
        log = await client.get_log()
    except Go2RtcError as err:
        _LOGGER.debug("Cannot read the go2rtc log: %s", err)
        return None, None

    best: tuple[int, str] | None = None
    for line in log.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = str(entry.get("message", ""))
        if "xiaomi: dial" not in message or "client_private" not in message:
            continue
        raw = message.split("xiaomi: dial ", 1)[1].strip()
        if camera is not None:
            # The did is the stable identity of a camera. The IP changes
            # over time, so matching on the IP alone would miss the
            # signature as soon as the camera got a new address.
            did = query_value(raw, "did")
            if did:
                if did != camera.did:
                    continue
            else:
                # A dial line without a did can only be told apart by its
                # address.
                parts = urllib.parse.urlsplit(raw)
                if parts.hostname != camera.ip:
                    continue
        timestamp = int(entry.get("time", 0))
        if best is None or timestamp > best[0]:
            best = (timestamp, raw)

    if best is None:
        return None, None

    timestamp, raw = best
    parts = urllib.parse.urlsplit(raw)
    query = {
        key: value[0]
        for key, value in urllib.parse.parse_qs(parts.query).items()
    }
    if camera is not None and camera.transport:
        query["transport"] = camera.transport
    return f"xiaomi://{parts.hostname}?{urllib.parse.urlencode(query)}", timestamp


async def current_sources(client: Go2RtcClient, name: str) -> list[str] | None:
    """Return the sources a stream currently has, or None when unknown."""
    try:
        return await client.get_stream_sources(name)
    except Go2RtcError:
        return None


def _signed_source(sources: list[str] | None) -> str:
    """Return the signed source of a stream, if it has one."""
    for source in sources or []:
        if not source.startswith("xiaomi://"):
            continue
        if "client_private" in source:
            return source
    return ""


async def wait_for_live(
    client: Go2RtcClient,
    name: str,
    timeout: float = 45.0,
    poll: float = 3.0,
) -> bool:
    """Wait until the stream really produces a picture again.

    A signature that the camera refuses is not something the log can be
    trusted about. go2rtc keeps dialling the refused signature, and every
    one of those attempts writes a fresh line into the log with a fresh
    timestamp. A harvest that only looks at the timestamp therefore sees
    a "brand new" signature that the camera has already rejected, and
    writes it back - which takes the picture down and leaves the camera
    refusing the very same signature over and over.

    The only trustworthy answer comes from go2rtc itself: does the stream
    carry a producer that received bytes?
    """
    deadline = time.time() + timeout
    for _ in range(LIVE_POLL_ATTEMPTS):
        try:
            if await client.stream_is_live(name):
                return True
        except Exception:  # noqa: BLE001
            pass
        if time.time() >= deadline:
            return False
        await _sleep(poll)


async def wait_for_stable_live(
    client: Go2RtcClient,
    name: str,
    timeout: float = 45.0,
    stable: float = LIVE_STABLE_SECONDS,
    poll: float = LIVE_POLL_SECONDS,
) -> bool:
    """Wait until the stream keeps receiving bytes.

    A producer that exists is not enough. A Xiaomi camera accepts one
    session, so a producer that competes with the one a preload already
    holds is torn down a few seconds later. The picture then blinks: it
    comes and goes, and every snapshot starts another session.

    So the stream has to keep receiving bytes for a while before it
    counts as working. Only then is the signature that produced it
    really accepted by the camera.
    """
    deadline = time.time() + timeout
    last = -1
    # How many times in a row the stream has to show that it is still
    # receiving. The camera tears a losing producer down after a few
    # seconds, so three checks in a row are enough to tell a picture
    # that lasts from one that blinks.
    steady = 0
    for _ in range(LIVE_POLL_ATTEMPTS * 4):
        try:
            current = await client.stream_bytes(name)
        except Exception:  # noqa: BLE001
            current = -1
        if current > 0 and current != last:
            steady += 1
            last = current
        elif current <= 0:
            steady = 0
        if steady >= LIVE_STABLE_CHECKS:
            return True
        if time.time() >= deadline:
            return False
        await _sleep(poll)
    return False


async def put_stream(
    client: Go2RtcClient, name: str, sources: list[str], retries: int = 4
) -> bool:
    """Replace the source list of a stream.

    go2rtc rewrites its own YAML file on every stream change, and that
    rewrite races with the next write. When the two collide the API
    answers 400 even though the config on disk is fine. A short retry
    clears it.

    The write rebuilds the stream object, and that detaches the preload
    consumer from it. go2rtc keeps the name in ``/api/preload``, but the
    new stream has no consumer, so it never dials the camera: the
    producer stays without an id and without a single byte. The preload
    is therefore put back right after the write, before anything asks
    whether the stream works.
    """
    for attempt in range(retries):
        try:
            await client.set_stream_sources(name, sources)
            await _reapply_preload(client, name)
            return True
        except Go2RtcError as err:
            if attempt == retries - 1:
                _LOGGER.warning(
                    "Cannot write the go2rtc stream %s: %s", name, err
                )
                return False
            await _sleep(1.5 * (attempt + 1))
    return False


async def _reapply_preload(client: Go2RtcClient, name: str) -> bool:
    """Put the preload consumer back on a stream that was just rebuilt.

    A stream without a consumer is not dialled at all, so a rebuilt
    stream stays dark until the preload is back. The query the preload
    had is kept, because the codec has to stay the one the camera sends.
    """
    try:
        return await client.reapply_preload(name)
    except Go2RtcError as err:
        _LOGGER.debug("Cannot put the preload of %s back: %s", name, err)
        return False


async def put_stream_verified(
    client: Go2RtcClient,
    name: str,
    sources: list[str],
    fallback: list[str] | None = None,
    timeout: float = 45.0,
) -> bool:
    """Write a source into a stream and check that the picture comes back.

    A write rebuilds the stream and detaches the producer. When the camera
    refuses the source that was written, the picture stays dark and the
    camera is dialled over and over with a signature it has already
    rejected.

    So the write is only kept when go2rtc reports a producer that really
    receives bytes. Otherwise the previous sources are put back and the
    caller can try something else.
    """
    if not await put_stream(client, name, sources):
        return False
    if await wait_for_stable_live(
        client, name, timeout=timeout, stable=LIVE_STABLE_SECONDS
    ):
        return True
    if fallback:
        _LOGGER.warning(
            "The stream %s did not come back with the new source, "
            "putting the previous one back",
            name,
        )
        await put_stream(client, name, fallback)
    return False


def _refused_signature(sources: list[str]) -> str:
    """Return the signature of a source the camera refused."""
    for source in sources:
        if source.startswith("xiaomi://") and "client_private" in source:
            return query_value(source, "sign") or ""
    return ""


async def refresh_camera(
    client: Go2RtcClient,
    camera: CameraTarget,
    existing: list[str] | None = None,
    state: "_CameraState | None" = None,
    now: float | None = None,
) -> str | None:
    """Make sure the stream of one camera carries a fresh signature.

    The stream carries ONE direct source: the resolved, signed one. A
    second source would be a second direct connection to the same camera,
    and a Xiaomi camera accepts only one session at a time.

    The signature is written only when it is really needed. A write
    rebuilds the stream and detaches the running producer, so a write that
    changes nothing makes the picture hiccup for no reason.

    The result tells the caller what happened:

    * the resolved signature - the camera is fine and the stream is right.
    * None - the camera could not be reached or signed. The caller backs
      off instead of trying again right away.
    """
    now = time.time() if now is None else now
    resolved, timestamp = await harvest(client, camera)

    current = existing if existing is not None else await current_sources(
        client, camera.stream_name
    )

    # The signature that is installed right now, and the newest one the log
    # knows about.
    installed = _signed_source(current)
    installed_sign = query_value(installed, "sign") if installed else ""
    fresh_sign = query_value(resolved, "sign") if resolved else ""

    # A signature the camera already refused is never written again.
    #
    # go2rtc keeps dialling a refused signature, and every one of those
    # attempts writes a fresh line into the log with a fresh timestamp. A
    # refresher that only looks at the timestamp sees a brand new
    # signature that the camera rejected a moment ago, writes it back, and
    # the camera refuses it again - over and over, for as long as the
    # refresher runs.
    if state is not None and fresh_sign and fresh_sign == state.refused_sign:
        # The camera refused this signature already. go2rtc keeps
        # dialling it, so the log keeps showing it as new. Writing it
        # again would only produce another refusal.
        state.failed(now)
        return None

    # Does the picture work right now?
    #
    # A source in the config is not the same thing as a working camera.
    #
    # "Working" means the byte counter still moves. A producer that is
    # there but stopped receiving is the leftover of a session that died:
    # go2rtc keeps it, the preload stays attached to it, and the camera
    # stays dark. Treating that as a working picture is what kept the
    # integration from ever rewriting the expired signature or falling
    # back to the cloud source.
    live = await client.stream_is_working(camera.stream_name)

    if live and installed:
        # The camera works with a signature. It is left alone.
        if state is not None and not state.written_at:
            # The signature was put there by somebody else. Assume it is
            # fresh, so the picture is not taken apart right after a
            # restart.
            state.written_at = now
        elif state is not None and now - state.written_at < SIGNATURE_RENEW_SECONDS:
            if state is not None:
                state.succeeded(now, wrote=False)
            return resolved
        # Otherwise the signature is old enough to be renewed. That is
        # done below, but only with the safety net of a verified write.

    cloud = cloud_source(camera)

    if live:
        # The camera works without a signature - it is on the cloud source.
        # The signature the log knows about was minted by that very dial,
        # so the camera accepted it. Writing it in gives the camera a
        # signature that keeps working when the uplink goes down.
        if not resolved or not signature_age_ok(timestamp):
            if state is not None:
                state.failed(now)
            return None
        if installed_sign and installed_sign == fresh_sign:
            if state is not None:
                state.succeeded(now, wrote=False)
            return resolved
        if state is not None and not state.may_write(now):
            if state is not None:
                state.succeeded(now, wrote=False)
            return resolved
        # A camera that refused signatures before is left on the source
        # that works.
        #
        # Every attempt rebuilds the stream. The transcoding stream
        # behind it is detached while the stream is rebuilt, and the
        # alias the other services read answers 404 until it is back.
        # The picture is fine on the cloud source, so there is nothing to
        # gain from a write that only risks breaking it.
        if state is not None and not state.may_try_signed(now):
            state.succeeded(now, wrote=False)
            return resolved
        if not await put_stream_verified(
            client,
            camera.stream_name,
            [normalize_resolved(resolved, camera)],
            fallback=[cloud],
        ):
            if state is not None:
                state.failed(now)
                state.refused(now)
                state.refused_sign = _refused_signature([resolved])
            return None
        if state is not None:
            state.succeeded(now, wrote=True)
        return resolved

    # The picture is dark. The camera has to be dialled again.
    #
    # The cloud source comes first: it mints a fresh signature whenever the
    # uplink to the Xiaomi cloud is up, and it is the only source that can.
    if current != [cloud]:
        if not await put_stream(client, camera.stream_name, [cloud]):
            if state is not None:
                state.failed(now)
            return None

        # The dial is not instant. The picture comes back a moment later.
        if await wait_for_stable_live(
            client, camera.stream_name, timeout=60.0, stable=LIVE_STABLE_SECONDS
        ):
            resolved, timestamp = await harvest(client, camera)
            fresh_sign = query_value(resolved, "sign") if resolved else ""
            if resolved and signature_age_ok(timestamp):
                # The cloud source brought the camera back and minted a
                # signature the camera accepted. It is written in so the
                # camera keeps working when the uplink goes down.
                if state is not None and state.may_write(now):
                    if await put_stream_verified(
                        client,
                        camera.stream_name,
                        [normalize_resolved(resolved, camera)],
                        fallback=[cloud],
                    ):
                        state.succeeded(now, wrote=True)
                        return resolved
                    # The camera refused the signature the cloud source
                    # minted. It is remembered so it is never written
                    # again: go2rtc keeps dialling it, and every one of
                    # those dials writes a fresh timestamp into the log.
                    state.failed(now)
                    state.refused(now)
                    state.refused_sign = _refused_signature([resolved])
                    return None
                if state is not None:
                    state.succeeded(now, wrote=True)
                return resolved

    # The cloud source did not bring the camera back. The uplink is down,
    # so the harvested signature is the only thing left that can reach the
    # camera.
    if not resolved or not signature_age_ok(timestamp):
        if camera.rtsp_base:
            # Pulling the stream makes go2rtc dial the camera, and the dial
            # is what puts a signature into the log.
            await trigger_dial(camera.rtsp_base, camera.stream_name)
            resolved, timestamp = await harvest(client, camera)
            fresh_sign = query_value(resolved, "sign") if resolved else ""
    if not resolved or not signature_age_ok(timestamp):
        if state is not None:
            state.failed(now)
        return None

    if state is not None and not state.may_write(now):
        if state is not None:
            state.succeeded(now, wrote=False)
        return resolved

    # The resolved source goes in ALONE.
    #
    # A stream that carries both a signed and a cloud source has two direct
    # sources for one camera, and go2rtc starts a producer for each of them.
    # Two producers mean two P2P sessions with two identities, and the
    # camera has to pick one. The loser is torn down and rebuilt, which is a
    # new session every time - the picture flickers and the camera never gets
    # to settle.
    #
    # One source, one session, one owner.
    #
    # The write is only kept when the camera really produces a picture
    # afterwards. A camera that refuses the signature gets the cloud source
    # back, so it is left with something that works instead of something
    # that looks right.
    if not await put_stream_verified(
        client,
        camera.stream_name,
        [normalize_resolved(resolved, camera)],
        fallback=[cloud],
    ):
        if state is not None:
            state.failed(now)
            state.refused(now)
            state.refused_sign = _refused_signature([resolved])
        return None
    if state is not None:
        state.succeeded(now, wrote=True)
    return resolved


class _CameraState:
    """What the refresher remembers about one camera.

    The state is what keeps a camera that is down from being dialled over
    and over. A camera that cannot be reached is remembered with the time
    it failed and how often it failed, and the next attempt waits longer
    than the last one.
    """

    def __init__(self) -> None:
        # The time of the last attempt that did not work.
        self.failed_at: float = 0.0
        # How many attempts in a row did not work.
        self.failures: int = 0
        # The time the last signature was written into the stream. A write
        # detaches the producer, so two writes close together break a
        # session that was working fine.
        self.written_at: float = 0.0
        # The signature the camera refused. It is remembered so the same
        # signature is never written again: go2rtc keeps dialling it, and
        # every one of those dials writes a fresh timestamp into the log.
        self.refused_sign: str = ""
        # How many signatures this camera refused in a row, and when the
        # last refusal happened. The count decides how long the next
        # attempt waits: a camera that refuses every signature is left
        # alone, because every write breaks the picture for the other
        # services that read the stream.
        self.refused_count: int = 0
        self.refused_at: float = 0.0

    @property
    def backoff_seconds(self) -> float:
        """How long to wait before the next attempt."""
        if not self.failures:
            return 0.0
        wait = BACKOFF_BASE_SECONDS * (2 ** (self.failures - 1))
        return min(wait, BACKOFF_MAX_SECONDS)

    def may_attempt(self, now: float) -> bool:
        """Is it time for another attempt?"""
        if not self.failures:
            return True
        return now - self.failed_at >= self.backoff_seconds

    def may_write(self, now: float) -> bool:
        """Is it time to write a signature into the stream again?"""
        if not self.written_at:
            return True
        return now - self.written_at >= WRITE_MIN_INTERVAL_SECONDS

    @property
    def refused_backoff_seconds(self) -> float:
        """How long to wait before a refused signature is tried again."""
        if not self.refused_count:
            return 0.0
        wait = REFUSED_BACKOFF_BASE_SECONDS * (2 ** (self.refused_count - 1))
        return min(wait, REFUSED_BACKOFF_MAX_SECONDS)

    def may_try_signed(self, now: float) -> bool:
        """Is it time to try a signed source again?

        A camera that refuses signatures is left on the source that
        works. Every attempt rebuilds the stream, and the alias the other
        services read answers 404 while it is being rebuilt.
        """
        if not self.refused_count:
            return True
        return now - self.refused_at >= self.refused_backoff_seconds

    def refused(self, now: float) -> None:
        """Remember that the camera refused the signature."""
        self.refused_count += 1
        self.refused_at = now

    def succeeded(self, now: float, wrote: bool) -> None:
        """Remember that the attempt worked."""
        self.failed_at = 0.0
        self.failures = 0
        if wrote:
            self.written_at = now
            # A camera that accepted a signature is tried again from
            # scratch.
            self.refused_count = 0
            self.refused_sign = ""

    def failed(self, now: float) -> None:
        """Remember that the attempt did not work."""
        self.failed_at = now
        self.failures += 1


class SignatureRefresher:
    """Keeps the signature of the cameras fresh in the background.

    One instance belongs to one config entry. It runs as a task inside
    Home Assistant, so it stops when the entry is unloaded.

    The refresher is the only thing that writes a signature into a stream,
    so it is also the only thing that decides when a camera is dialled.
    A camera that fails is left alone for a while instead of being dialled
    every few seconds: a dial storm does not bring a camera back, it only
    floods the log and keeps the camera busy with sessions it will never
    finish.
    """

    def __init__(
        self,
        client: Go2RtcClient,
        cameras: list[CameraTarget],
        refresh_seconds: int = DEFAULT_REFRESH_SECONDS,
    ) -> None:
        self.client = client
        self.cameras = cameras
        self.refresh_seconds = refresh_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._state: dict[str, _CameraState] = {}

    def set_cameras(self, cameras: list[CameraTarget]) -> None:
        """Replace the camera list the refresher works on."""
        self.cameras = cameras

    def _state_for(self, camera: CameraTarget) -> _CameraState:
        """Return the state of one camera, creating it when needed."""
        state = self._state.get(camera.stream_name)
        if state is None:
            state = _CameraState()
            self._state[camera.stream_name] = state
        return state

    def start(self) -> None:
        """Start refreshing in the background."""
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop refreshing."""
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _refresh_all(self) -> None:
        """Refresh the signature of every camera, one after the other."""
        now = time.time()
        for camera in list(self.cameras):
            state = self._state_for(camera)
            if not state.may_attempt(now):
                # The camera is still down and the wait has not passed yet.
                _LOGGER.debug(
                    "Skipping %s, it failed %d times in a row, waiting %ds",
                    camera.stream_name,
                    state.failures,
                    int(state.backoff_seconds - (now - state.failed_at)),
                )
                continue
            try:
                await refresh_camera(
                    self.client, camera, state=state, now=now
                )
            except Exception as err:  # noqa: BLE001
                state.failed(time.time())
                _LOGGER.debug(
                    "Signature refresh of %s failed: %s", camera.stream_name, err
                )

    async def _run(self) -> None:
        """Refresh the signature of every camera, over and over."""
        while not self._stop.is_set():
            await self._refresh_all()
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self.refresh_seconds
                )
            except asyncio.TimeoutError:
                continue


__all__ = [
    "CameraTarget",
    "SignatureRefresher",
    "cloud_source",
    "current_sources",
    "harvest",
    "normalize_resolved",
    "put_stream_verified",
    "refresh_camera",
    "signature_age_ok",
    "trigger_dial",
    "wait_for_live",
    "wait_for_stable_live",
]
