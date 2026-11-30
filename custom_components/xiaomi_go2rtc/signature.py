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


async def put_stream(
    client: Go2RtcClient, name: str, sources: list[str], retries: int = 4
) -> bool:
    """Replace the source list of a stream.

    go2rtc rewrites its own YAML file on every stream change, and that
    rewrite races with the next write. When the two collide the API
    answers 400 even though the config on disk is fine. A short retry
    clears it.
    """
    for attempt in range(retries):
        try:
            await client.set_stream_sources(name, sources)
            return True
        except Go2RtcError as err:
            if attempt == retries - 1:
                _LOGGER.warning(
                    "Cannot write the go2rtc stream %s: %s", name, err
                )
                return False
            await asyncio.sleep(1.5 * (attempt + 1))
    return False


async def refresh_camera(
    client: Go2RtcClient,
    camera: CameraTarget,
    existing: list[str] | None = None,
) -> str | None:
    """Make sure the stream of one camera carries a fresh signature.

    The resolved source stays first and the cloud source stays behind it as
    a fallback. The cloud source is what makes a fresh signature appear at
    all: go2rtc only logs a resolved URL when it dials the camera, and the
    cloud source is the one that can always dial.
    """
    resolved, timestamp = await harvest(client, camera)

    # No signature in the log yet, or it is too old to use. Pulling the
    # stream makes go2rtc dial the camera, and the dial is what puts a
    # fresh signature into the log. Without this the refresher deadlocks:
    # nobody watches the picture, nothing dials, nothing can be harvested.
    if (resolved is None or not signature_age_ok(timestamp)) and camera.rtsp_base:
        await trigger_dial(camera.rtsp_base, camera.stream_name)
        resolved, timestamp = await harvest(client, camera)

    if resolved is None or not signature_age_ok(timestamp):
        # Either nothing was harvested or the signature is too old to be
        # worth using. Write the cloud source first so go2rtc dials the
        # camera and mints a new signature, then harvest it again.
        cloud = cloud_source(camera)
        current = existing if existing is not None else await current_sources(
            client, camera.stream_name
        )
        # Replace the cloud source that is already there instead of adding
        # a second one. Two cloud sources mean two direct connections to
        # the same camera, and a Xiaomi camera accepts only one session.
        sources = [cloud]
        for source in current or []:
            if not _is_cloud_source(source):
                sources.append(source)
        if current == sources:
            # The cloud source is already the only source. Writing it again
            # would rebuild the stream for nothing.
            return None
        if not await put_stream(client, camera.stream_name, sources):
            return None

        # The dial is not instant. The fresh signature shows up in the log
        # only AFTER that dial, so the log is polled for a signature that
        # is newer than the write.
        deadline = time.time() + 90
        while time.time() < deadline:
            await asyncio.sleep(5)
            resolved, timestamp = await harvest(client, camera)
            if resolved and timestamp and signature_age_ok(timestamp):
                break
        else:
            _LOGGER.debug(
                "No fresh signature in the go2rtc log for %s yet", camera.stream_name
            )
            return None

    resolved = normalize_resolved(resolved, camera)
    cloud = cloud_source(camera)

    current = existing if existing is not None else await current_sources(
        client, camera.stream_name
    )
    if current is not None:
        already = [source for source in current if source.startswith("xiaomi://")]
        if already and already[0] == resolved and cloud in current:
            # Nothing changed. Writing again would detach the producer and
            # make the picture hiccup.
            return resolved

    sources = [resolved]
    if cloud != resolved:
        sources.append(cloud)
    if not await put_stream(client, camera.stream_name, sources):
        return None
    return resolved


class SignatureRefresher:
    """Keeps the signature of the cameras fresh in the background.

    One instance belongs to one config entry. It runs as a task inside
    Home Assistant, so it stops when the entry is unloaded.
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

    def set_cameras(self, cameras: list[CameraTarget]) -> None:
        """Replace the camera list the refresher works on."""
        self.cameras = cameras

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
        for camera in list(self.cameras):
            try:
                await refresh_camera(self.client, camera)
            except Exception as err:  # noqa: BLE001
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
    "refresh_camera",
    "signature_age_ok",
    "trigger_dial",
]
