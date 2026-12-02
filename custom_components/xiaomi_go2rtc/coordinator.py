"""Data coordinator for the xiaomi_go2rtc integration.

The coordinator owns the go2rtc client and the list of cameras. It refreshes
the camera list from the Xiaomi cloud (through go2rtc) and keeps the go2rtc
streams in sync with it.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import time
from typing import Any

from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import Go2RtcClient, Go2RtcError, XiaomiCamera, XiaomiStream, query_value
from .const import (
    ATTR_CAMERA_IP,
    ATTR_DID,
    ATTR_MAC,
    ATTR_MODEL,
    ATTR_NATIVE_STREAM_NAME,
    ATTR_STREAM_NAME,
    ATTR_TRANSPORT,
    ATTR_TRANSCODE_STREAM,
    ATTR_VIDEO_CODEC,
    ATTR_XIAOMI_NAME,
    CONF_CAMERAS,
    CONF_GO2RTC_URL,
    CONF_READ_ONLY,
    CONF_REGION,
    CONF_RTSP_URL,
    CONF_STREAM_PREFIX,
    DEFAULT_REGION,
    DEFAULT_RTSP_URL,
    DOMAIN,
    SNAPSHOT_CACHE,
    SNAPSHOT_INTERVAL_SECONDS,
    SNAPSHOT_MAX_AGE_SECONDS,
    SNAPSHOT_REQUEST_TIMEOUT_SECONDS,
    SNAPSHOT_TIMEOUT_SECONDS,
    rtsp_url_for,
)
from .signature import (
    CameraTarget,
    SignatureRefresher,
    put_stream,
    put_stream_verified,
)
from .transcode import (
    needs_transcode,
    preload_codec,
    transcode_name,
    transcode_source,
    video_codec,
)

_LOGGER = logging.getLogger(__name__)

# How often the camera list is refreshed. The Xiaomi cloud is not polled for
# anything else, so this is deliberately slow.
SCAN_INTERVAL_SECONDS = 300


class XiaomiGo2RtcCoordinator(DataUpdateCoordinator[list[dict[str, Any]]]):
    """Keep the go2rtc streams and the camera list in sync."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        session: ClientSession,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=_timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.entry = entry
        self.session = session
        self.go2rtc_url: str = self._value(CONF_GO2RTC_URL, "")
        self.region: str = self._value(CONF_REGION, DEFAULT_REGION)
        # The RTSP address is derived from the go2rtc address when it was
        # not set on its own. Filling in both by hand is a chance to get
        # them out of step, and a wrong RTSP address means the signature
        # refresher cannot pull the stream.
        self.rtsp_base_url: str = self._value(
            CONF_RTSP_URL, ""
        ) or rtsp_url_for(self.go2rtc_url)
        self.stream_prefix: str = self._value(CONF_STREAM_PREFIX, "xiaomi_cam")
        self.read_only: bool = bool(self._value(CONF_READ_ONLY, False))
        self.client = Go2RtcClient.create(self.go2rtc_url, session)
        self.cameras: list[dict[str, Any]] = []
        self.ws_tasks: set[asyncio.Task] = set()
        # Streams this integration created itself. Only those may be removed
        # again when the user deletes a camera device.
        self.created_streams: set[str] = set()
        # Keeps the P2P signature fresh, so the camera keeps working when
        # the uplink to the Xiaomi cloud is down. It is only started when
        # this integration owns the direct connection to the camera.
        self.refresher: SignatureRefresher | None = None
        self.user_id: str = ""
        # The pictures of the cameras, taken in the background.
        self.snapshots: dict[str, tuple[float, bytes]] = {}
        self.snapshot_task: asyncio.Task | None = None
        self.snapshot_stop = asyncio.Event()

    # --- entry values --------------------------------------------------------

    def _value(self, key: str, default: str) -> str:
        """Return one setting of the entry.

        The options flow writes to entry.options, the config flow to
        entry.data. The options win, so a change made after the setup takes
        effect.
        """
        if key in self.entry.options:
            return self.entry.options[key]
        return self.entry.data.get(key, default)

    def selected_dids(self) -> set[str]:
        """Return the dids of the cameras the user chose.

        An empty set means the user did not narrow the selection down, in
        which case every camera of the account is used.
        """
        selection = self._value(CONF_CAMERAS, None)
        if isinstance(selection, list):
            return {
                str(item.get("did"))
                for item in selection
                if isinstance(item, dict) and item.get("did")
            }
        return set()

    def selected_stream_names(self) -> set[str]:
        """Return the go2rtc stream names the user chose.

        Only an explicit ``stream_name`` counts. The ``name`` of a camera is
        the name the Xiaomi app gives it, and that is not the name of a
        go2rtc stream, so it must not be used for the comparison.

        A selection that was made in normal mode carries no ``stream_name``
        at all. Those cameras are matched by their did instead, see
        :meth:`selected_dids`.
        """
        selection = self._value(CONF_CAMERAS, None)
        if isinstance(selection, list):
            names = {
                str(item.get("stream_name"))
                for item in selection
                if isinstance(item, dict) and item.get("stream_name")
            }
            return names
        return set()

    # --- helpers -------------------------------------------------------------

    def webrtc_ws_url(self, stream_name: str) -> str:
        """Return the go2rtc WebSocket URL for one stream."""
        base = self.go2rtc_url.rstrip("/")
        if base.startswith("https://"):
            base = "wss://" + base[len("https://") :]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://") :]
        return f"{base}/api/ws?src={stream_name}"

    async def get_frame(self, stream_name: str) -> bytes | None:
        """Return a JPEG snapshot of a stream.

        The picture comes from the background snapshot task when there is a
        fresh one. Home Assistant asks a camera for a snapshot with a hard
        timeout of ten seconds, and go2rtc answers such a request with the
        next keyframe of the stream. A Xiaomi camera sends a keyframe only
        every few seconds, and sometimes only every half minute. Asking on
        demand therefore fails far too often on such a camera.

        When there is no fresh picture yet, one is taken on the spot. That
        wait is bounded by the deadline of Home Assistant: a request that
        waits longer is cut off by Home Assistant anyway, and the wait would
        only block the request for nothing. The background task is the one
        that waits patiently for a stingy camera.
        """
        cached = self._cached_snapshot(stream_name)
        if cached is not None:
            return cached

        return await self._take_snapshot(
            stream_name, timeout=SNAPSHOT_REQUEST_TIMEOUT_SECONDS
        )

    def _cached_snapshot(self, stream_name: str) -> bytes | None:
        """Return the stored picture of a stream, when it is still fresh."""
        entry = self.snapshots.get(stream_name)
        if entry is None:
            return None
        taken, data = entry
        if time.monotonic() - taken > SNAPSHOT_MAX_AGE_SECONDS:
            return None
        return data

    async def _take_snapshot(
        self,
        stream_name: str,
        timeout: int = SNAPSHOT_TIMEOUT_SECONDS,
    ) -> bytes | None:
        """Take a picture of a stream and store it.

        go2rtc is asked to keep its own copy of the keyframe for a moment.
        That way a request that arrives while the background task is
        waiting for the next keyframe is answered at once instead of
        waiting for a keyframe of its own.

        The timeout differs per caller. The background task waits patiently
        for a stingy camera, a request from Home Assistant does not.
        """
        data = await self.client.get_frame(
            stream_name,
            timeout=timeout,
            cache=SNAPSHOT_CACHE,
        )
        if data:
            self.snapshots[stream_name] = (time.monotonic(), data)
        return data

    async def _snapshot_loop(self) -> None:
        """Keep a fresh picture of every camera.

        Every camera gets a task of its own, so that one camera that does
        not answer cannot hold up the others. A camera that is unreachable
        would otherwise keep the whole loop waiting for its timeout, and the
        pictures of the other cameras would go stale.

        A Xiaomi camera accepts a single direct session, but that limit is
        per camera: two different cameras do not compete with each other.
        """
        tasks: dict[str, asyncio.Task] = {}
        try:
            while not self.snapshot_stop.is_set():
                wanted = {
                    str(camera.get(ATTR_STREAM_NAME, ""))
                    for camera in list(self.cameras)
                }
                wanted.discard("")

                for stream_name in wanted - set(tasks):
                    tasks[stream_name] = asyncio.create_task(
                        self._snapshot_camera(stream_name)
                    )
                for stream_name in set(tasks) - wanted:
                    tasks.pop(stream_name).cancel()

                try:
                    await asyncio.wait_for(
                        self.snapshot_stop.wait(),
                        timeout=SNAPSHOT_INTERVAL_SECONDS,
                    )
                except asyncio.TimeoutError:
                    continue
        finally:
            for task in tasks.values():
                task.cancel()

    async def _snapshot_camera(self, stream_name: str) -> None:
        """Keep the picture of one camera fresh.

        The picture is taken over and over, because a Xiaomi camera sends a
        keyframe only every few seconds and sometimes only every half
        minute. A failure is not fatal here: the next round tries again.
        """
        while not self.snapshot_stop.is_set():
            try:
                await self._take_snapshot(stream_name)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Cannot take a snapshot of %s: %s", stream_name, err
                )
            try:
                await asyncio.wait_for(
                    self.snapshot_stop.wait(),
                    timeout=SNAPSHOT_INTERVAL_SECONDS,
                )
            except asyncio.TimeoutError:
                continue

    def _start_snapshots(self) -> None:
        """Start the background snapshot task."""
        if self.snapshot_task is not None:
            return
        self.snapshot_stop.clear()
        self.snapshot_task = asyncio.create_task(self._snapshot_loop())

    async def _stop_snapshots(self) -> None:
        """Stop the background snapshot task."""
        self.snapshot_stop.set()
        if self.snapshot_task is not None:
            self.snapshot_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self.snapshot_task
            self.snapshot_task = None

    async def _async_update_data(self) -> list[dict[str, Any]]:
        """Refresh the camera list and the go2rtc streams."""
        if self.read_only:
            return await self._async_update_data_read_only()

        try:
            users = await self.client.list_xiaomi_users()
        except Go2RtcError as err:
            raise UpdateFailed(f"cannot reach go2rtc: {err}") from err

        if not users:
            _LOGGER.debug("go2rtc holds no Xiaomi token, keeping the current cameras")
            return self.cameras

        user_id = users[0]
        self.user_id = user_id

        try:
            cloud_cameras = await self.client.list_xiaomi_cameras(user_id, self.region)
        except Go2RtcError as err:
            raise UpdateFailed(f"cannot list the Xiaomi cameras: {err}") from err

        selected = self.selected_dids()
        if selected:
            cloud_cameras = [
                camera for camera in cloud_cameras if camera.did in selected
            ]

        cameras = await self._sync_streams(cloud_cameras)
        self.cameras = cameras
        self._sync_refresher(cameras)
        self._start_snapshots()
        await self._check_log_level()
        return cameras

    def _sync_refresher(self, cameras: list[dict[str, Any]]) -> None:
        """Keep the signature refresher in step with the camera list.

        The refresher is what makes a camera work without the uplink, so it
        only runs when this integration owns the direct connection to the
        camera. In read only mode the camera belongs to another go2rtc and
        this integration must not touch it.
        """
        if self.read_only:
            return

        targets = [
            CameraTarget(
                # The signature belongs to the stream that dials the camera
                # directly. A transcoded stream is an alias that reads the
                # native stream over RTSP, so a signature written into the
                # alias would make a second stream dial the same camera.
                # A Xiaomi camera accepts one direct session, and two
                # streams fighting over that session is what made the
                # picture come and go.
                stream_name=str(
                    camera.get(ATTR_NATIVE_STREAM_NAME)
                    or camera.get(ATTR_STREAM_NAME, "")
                ),
                did=str(camera.get(ATTR_DID, "")),
                ip=str(camera.get(ATTR_CAMERA_IP, "")),
                model=str(camera.get(ATTR_MODEL, "")),
                user_id=self.user_id,
                transport=self._transport_for(camera),
                rtsp_base=self.rtsp_base_url,
            )
            for camera in cameras
            if camera.get(ATTR_STREAM_NAME) and camera.get(ATTR_DID)
        ]

        if self.refresher is None:
            self.refresher = SignatureRefresher(self.client, targets)
            self.refresher.start()
        else:
            self.refresher.set_cameras(targets)

    async def _check_log_level(self) -> None:
        """Warn when the go2rtc log level makes harvesting impossible.

        The signature refresher reads the resolved URL from the go2rtc log.
        go2rtc only writes that URL when it logs at debug or trace. At info
        there is nothing to harvest, and the camera silently stays dark
        when the uplink is down - a failure with no visible cause.
        """
        try:
            level = await self.client.get_log_level()
        except Go2RtcError as err:
            _LOGGER.debug("Cannot read the go2rtc log level: %s", err)
            return
        if level.lower() in ("debug", "trace"):
            return
        _LOGGER.warning(
            "The go2rtc log level is %r. The Xiaomi signature can only be "
            "harvested from the log at level debug or trace, so the camera "
            "will stop working when the uplink is down. Set log.level to "
            "debug in the go2rtc configuration.",
            level or "(unset)",
        )

    def _transport_for(self, camera: dict[str, Any]) -> str:
        """Return the transport a camera needs.

        go2rtc decides this itself: a cs2 camera only answers over UDP, and
        go2rtc picks the right transport when it dials. The transport comes
        back in the URL it logs, so an empty value means "keep whatever
        go2rtc chose" rather than a guess that could break the dial.
        """
        return str(camera.get(ATTR_TRANSPORT, "") or "")

    async def _async_update_data_read_only(self) -> list[dict[str, Any]]:
        """Refresh the camera list in read only mode.

        Read only mode never touches the Xiaomi cloud and never writes to
        go2rtc. It only looks at the streams that go2rtc already serves and
        points Home Assistant at them.

        That is what makes a second Home Assistant safe: the camera keeps
        its single direct session on the go2rtc that owns it, and the other
        Home Assistant pulls the picture over RTSP.
        """
        try:
            streams = await self.client.list_xiaomi_streams()
        except Go2RtcError as err:
            raise UpdateFailed(f"cannot read the go2rtc streams: {err}") from err

        if not streams:
            _LOGGER.debug("go2rtc serves no Xiaomi stream, keeping the current cameras")
            return self.cameras

        selected_names = self.selected_stream_names()
        selected_dids = self.selected_dids()
        if selected_names or selected_dids:
            # A camera is kept when either the did or the stream name matches.
            # A selection that was made in normal mode only carries the did,
            # a selection that was made in read only mode carries the stream
            # name. Both have to keep working, because the mode can be
            # switched after the setup.
            streams = [
                stream
                for stream in streams
                if stream.name in selected_names or stream.did in selected_dids
            ]

        cameras = [_read_only_camera(stream) for stream in streams]
        self.cameras = cameras
        # The pictures are taken from the go2rtc that serves the streams, so
        # this is safe in read only mode too: the camera is not dialled, only
        # the stream that already exists is read.
        self._start_snapshots()
        return cameras

    async def _sync_streams(
        self, cloud_cameras: list[XiaomiCamera]
    ) -> list[dict[str, Any]]:
        """Make the go2rtc streams match the cameras of the account.

        A camera that go2rtc already serves keeps its stream untouched: it may
        carry a resolved P2P signature that the refresher maintains, and
        rewriting it would throw that signature away.

        A camera that go2rtc does not know yet gets a stream of its own. The
        stream is named after the did of the camera, because an IP changes
        while a did does not.
        """
        try:
            config = await self.client.get_config()
        except Go2RtcError as err:
            raise UpdateFailed(f"cannot read the go2rtc config: {err}") from err

        existing = config.get("streams") or {}
        # This integration owns these streams, so it has to look at the
        # native stream of a camera. The transcoded stream always reports
        # H.264, and that would hide the codec the camera really speaks.
        by_did = _streams_by_did(existing, prefer_transcode=False)

        cameras: list[dict[str, Any]] = []
        for camera in cloud_cameras:
            stream_name = by_did.get(camera.did)
            if stream_name is None:
                stream_name = self._stream_name(camera)
                try:
                    await self.client.set_stream_sources(stream_name, [camera.url])
                except Go2RtcError as err:
                    _LOGGER.error(
                        "Cannot create the go2rtc stream %s: %s", stream_name, err
                    )
                    continue
                self.created_streams.add(stream_name)

            cameras.append(
                {
                    ATTR_STREAM_NAME: stream_name,
                    ATTR_XIAOMI_NAME: camera.name,
                    ATTR_CAMERA_IP: camera.ip,
                    ATTR_DID: camera.did,
                    ATTR_MODEL: camera.model,
                    ATTR_MAC: camera.mac,
                    ATTR_TRANSPORT: query_value(camera.url, "transport"),
                }
            )

        await self._sync_transcodes(cameras)
        return cameras

    async def _sync_transcodes(self, cameras: list[dict[str, Any]]) -> None:
        """Give every camera a stream a browser can actually show.

        A Xiaomi camera that speaks H.265 has no picture in a browser: Chrome
        has no H.265 decoder for WebRTC. go2rtc can fix that by transcoding
        to H.264, but only if somebody creates the transcoding stream.

        A Home Assistant that only reads the streams of another go2rtc can
        pick the transcoded stream that is already there. A Home Assistant
        that builds its own streams has to create it, and that is what this
        does. Without it the camera shows up in Home Assistant and stays
        black.

        The probe also brings back the resolved signature of the camera, so
        the same call that finds out the codec also keeps the camera
        reachable without the uplink.
        """
        for camera in cameras:
            stream_name = str(camera.get(ATTR_STREAM_NAME, ""))
            if not stream_name:
                continue

            try:
                probe = await self.client.probe_stream(stream_name)
            except Exception as err:  # noqa: BLE001
                # One camera that does not answer must not break the other
                # cameras. The probe is a nice-to-have: it tells the codec
                # and brings back the signature. Without it the camera
                # keeps its current setup and is tried again later.
                _LOGGER.warning(
                    "Cannot probe the stream %s, keeping its current setup: %s",
                    stream_name,
                    err,
                )
                continue

            if probe.resolved_url:
                await self._write_resolved(stream_name, probe.resolved_url)

            codec = video_codec(probe.medias)
            if not needs_transcode(codec):
                # A camera that already speaks H.264 needs no transcoding
                # stream, but it still needs a preload. Without one, go2rtc
                # stops the producer as soon as the last consumer is gone,
                # and the next snapshot dials the camera again. Every dial
                # is a new P2P session with a new identity, and a camera
                # that is dialled every fifteen seconds rebuilds its
                # session over and over: the picture flickers, the camera
                # gets hammered, and go2rtc logs a fresh dial every time.
                #
                # The preload is what makes one session last. It is the
                # difference between a camera that is dialled once and one
                # that is dialled forever.
                await self._preload(stream_name, video=preload_codec(codec))
                continue

            target = transcode_name(stream_name)
            source = transcode_source(self.rtsp_base_url, stream_name)
            try:
                current = await self.client.get_stream_sources(target)
            except Go2RtcError:
                current = None

            if current != [source]:
                try:
                    await self.client.set_stream_sources(target, [source])
                except Go2RtcError as err:
                    _LOGGER.error(
                        "Cannot create the transcoding stream %s: %s", target, err
                    )
                    continue
                self.created_streams.add(target)

            # The entity points at the transcoded stream, because that is
            # the one a browser can show. The native stream is remembered
            # separately: that is the stream that holds the direct session
            # with the camera, so that is the one the signature belongs to.
            camera[ATTR_NATIVE_STREAM_NAME] = stream_name
            camera[ATTR_STREAM_NAME] = target
            camera[ATTR_VIDEO_CODEC] = codec
            camera[ATTR_TRANSCODE_STREAM] = target

            # The native stream needs a preload as well.
            #
            # The native stream is the one that holds the direct session
            # with the camera. Without a preload go2rtc stops its producer
            # as soon as the last consumer is gone, and the next reader
            # has to dial the camera again. Every dial is a new P2P
            # session with a new identity, so a camera that is dialled
            # every minute rebuilds its session over and over: the
            # producer is torn down, the transcoding stream behind it
            # loses its input, and the alias the other services read
            # answers 404 until everything is back.
            #
            # The preload has to ask for the codec the camera really
            # sends. A preload that asks for H.264 on a camera that
            # speaks H.265 is refused, and the stream stays without one.
            await self._preload(stream_name, video=preload_codec(codec))

            await self._preload(target)

    async def _write_resolved(self, stream_name: str, resolved: str) -> None:
        """Write a resolved signature back into a stream.

        The resolved source goes in ALONE. It is the one direct source of
        the camera, and it is the one that holds the P2P session.

        A stream that also carries the cloud source has two direct sources
        for one camera. go2rtc starts a producer for each of them, so the
        camera is dialled twice and has to keep two sessions straight. The
        one that loses is torn down and built again, which is a new session
        every time - the picture flickers and the camera never gets to
        settle.

        One source, one session, one owner.
        """
        try:
            current = await self.client.get_stream_sources(stream_name)
        except Go2RtcError:
            return
        if not current:
            return

        already = [source for source in current if source.startswith("xiaomi://")]
        if already and already[0] == resolved and len(already) == 1:
            return

        # A working picture is never taken apart for a signature.
        #
        # The write rebuilds the stream and detaches the producer, so
        # writing into a stream that works is what makes a picture that
        # was fine go dark. This check runs every five minutes, so a
        # signature that the camera refuses would otherwise take the
        # camera down again and again.
        #
        # "Working" means the byte counter still moves. A producer that
        # is there but stopped receiving is a dead session, and a dead
        # session has to be replaced rather than left alone.
        if await self.client.stream_is_working(stream_name):
            return

        sources = [resolved]
        sources.extend(s for s in current if not s.startswith("xiaomi://"))

        # The write is only kept when the picture really comes back. A
        # camera that refuses the signature gets its previous source
        # back, so it is left with something that works.
        cloud = [source for source in current if source.startswith("xiaomi://")]
        fallback = cloud if cloud else None
        await put_stream_verified(
            self.client, stream_name, sources, fallback=fallback
        )

    async def _preload(self, stream_name: str, video: str = "h264") -> None:
        """Keep a transcoded stream warm.

        Without a preload the transcoder is stopped when nobody is watching,
        and the next time the picture is opened the whole chain - dial the
        camera, start ffmpeg, wait for the first frame - has to start over.
        """
        # Only write the preload when it is missing.
        #
        # A preload that is written again restarts the consumer, and go2rtc
        # stops the producer with it. On a Xiaomi camera that means a new
        # P2P session every time the coordinator runs, so the picture
        # flickers, the camera is dialled over and over, and the session
        # never gets to settle.
        try:
            if await self.client.is_preloaded(stream_name):
                return
        except Go2RtcError as err:
            _LOGGER.debug("Cannot read the preload of %s: %s", stream_name, err)

        try:
            await self.client.set_preload(stream_name, video=video)
        except Go2RtcError as err:
            _LOGGER.debug("Cannot preload %s: %s", stream_name, err)

    def _stream_name(self, camera: XiaomiCamera) -> str:
        """Return the go2rtc stream name of one camera.

        The did is the identity of a camera; its IP changes over time, so it
        must not be part of the name.
        """
        if camera.did:
            return f"{self.stream_prefix}{camera.did}"
        return f"{self.stream_prefix}_camera"

    async def remove_camera(self, stream_name: str) -> None:
        """Remove a stream this integration created itself.

        A stream that go2rtc already had before is left alone: something else
        may be using it.

        In read only mode nothing is ever removed: this integration did not
        create the stream and does not own it.
        """
        if self.read_only:
            _LOGGER.debug(
                "Read only mode keeps the go2rtc stream %s, this integration does not own it",
                stream_name,
            )
            return
        if stream_name not in self.created_streams:
            _LOGGER.debug(
                "Keeping the go2rtc stream %s, this integration did not create it",
                stream_name,
            )
            return
        with suppress(Go2RtcError):
            await self.client.delete_stream(stream_name)
        self.created_streams.discard(stream_name)

    async def close(self) -> None:
        """Release everything the coordinator holds."""
        for task in list(self.ws_tasks):
            task.cancel()
        self.ws_tasks.clear()
        await self._stop_snapshots()
        if self.refresher is not None:
            await self.refresher.stop()
            self.refresher = None


def _as_list(sources: Any) -> list[Any]:
    """Return the sources of a stream as a list."""
    if isinstance(sources, str):
        return [sources]
    if isinstance(sources, list):
        return sources
    return []


def _transcode_origin(source: str) -> str:
    """Return the stream a transcoding source reads from.

    A transcoded stream looks like
    ``ffmpeg:rtsp://127.0.0.1:8554/xiaomi_cam158#video=h264#audio=aac``.
    The name of the stream it reads from is the last path element before the
    fragment.
    """
    body = source.split("ffmpeg:", 1)[-1]
    body = body.split("#", 1)[0]
    _, _, path = body.partition("://")
    _, _, path = path.partition("/")
    path = path.split("?", 1)[0]
    name = path.rsplit("/", 1)[-1]
    return name or ""


def _read_only_camera(stream: XiaomiStream) -> dict[str, Any]:
    """Turn one existing go2rtc stream into a camera description.

    The camera name is taken from the stream name, because read only mode
    never sees the Xiaomi cloud and therefore never learns the name the
    camera has in the app.
    """
    return {
        ATTR_STREAM_NAME: stream.name,
        ATTR_XIAOMI_NAME: stream.name,
        ATTR_CAMERA_IP: stream.ip,
        ATTR_DID: stream.did,
        ATTR_MODEL: stream.model,
        ATTR_MAC: "",
    }


def _streams_by_did(
    streams: dict[str, Any], prefer_transcode: bool = True
) -> dict[str, str]:
    """Map every did that appears in a source to the stream that serves it.

    A camera that go2rtc already knows is found this way, whatever the stream
    is called. That keeps a second direct connection to the same camera from
    being created.

    When go2rtc also serves a transcoded version of a camera, that one wins.
    A camera that speaks H.265 cannot be shown in a browser, and the
    transcoded stream is the one that works there.

    That preference only makes sense when the transcoded stream is read as it
    is. A Home Assistant that builds its own streams has to probe the
    **native** stream first: only the native stream carries the codec the
    camera really speaks. Probing the transcoded stream always reports H.264,
    which hides the fact that no transcoding is needed at all. A camera that
    speaks H.264 natively would then be pointed at a transcoded stream that
    may not even produce a picture, while its own native stream sits right
    there working. So the caller that owns the streams asks for the native
    one.
    """
    base: dict[str, str] = {}
    for name, sources in streams.items():
        for source in _as_list(sources):
            if not isinstance(source, str):
                continue
            did = query_value(source, "did")
            if did and did not in base:
                base[did] = name

    if not prefer_transcode:
        return base

    # A transcoding stream reads from the stream it transcodes. That makes it
    # a better choice for a browser than the original.
    found = dict(base)
    for name, sources in streams.items():
        for source in _as_list(sources):
            if not isinstance(source, str) or "ffmpeg:" not in source:
                continue
            origin = _transcode_origin(source)
            if not origin:
                continue
            for did, base_name in base.items():
                if base_name == origin:
                    found[did] = name
    return found


def _timedelta(seconds: int) -> Any:
    """Return a timedelta, kept separate to avoid a top-level import."""
    from datetime import timedelta

    return timedelta(seconds=seconds)


__all__ = ["XiaomiGo2RtcCoordinator"]
