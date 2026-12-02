"""Client for the go2rtc HTTP and WebSocket API.

This integration never sees the Xiaomi account credentials or the pass token.
go2rtc owns the account: it logs in, keeps the token and mints the P2P
signatures. Everything here is plain go2rtc API traffic.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import json
import logging
from typing import Any

import aiohttp
import yaml

from .const import (
    API_TIMEOUT,
    PROBE_TIMEOUT,
    STALL_CHECK_SECONDS,
    LOGIN_ERROR_CAPTCHA,
    LOGIN_ERROR_VERIFY_EMAIL,
    LOGIN_ERROR_VERIFY_PHONE,
)
from .transcode import transcode_origin

_LOGGER = logging.getLogger(__name__)


class Go2RtcError(Exception):
    """Base error for the go2rtc client."""


class Go2RtcAuthError(Go2RtcError):
    """The Xiaomi login needs a second step.

    The attributes mirror go2rtc's ``xiaomi.LoginError`` struct: exactly one of
    them is set, depending on what Xiaomi asked for.
    """

    def __init__(
        self,
        captcha: bytes | None = None,
        verify_phone: str | None = None,
        verify_email: str | None = None,
    ) -> None:
        """Initialise the error."""
        super().__init__("xiaomi login needs a second step")
        self.captcha = captcha
        self.verify_phone = verify_phone
        self.verify_email = verify_email

    @property
    def kind(self) -> str:
        """Return which second step is needed."""
        if self.captcha:
            return LOGIN_ERROR_CAPTCHA
        if self.verify_phone:
            return LOGIN_ERROR_VERIFY_PHONE
        return LOGIN_ERROR_VERIFY_EMAIL


@dataclass(frozen=True)
class XiaomiCamera:
    """A camera as reported by the Xiaomi cloud through go2rtc."""

    name: str
    url: str
    info: str
    ip: str = ""
    mac: str = ""
    did: str = ""
    model: str = ""

    @classmethod
    def from_source(cls, source: dict[str, Any]) -> XiaomiCamera:
        """Build a camera from one entry of go2rtc's ``sources`` array."""
        url = source.get("url", "")
        info = source.get("info", "")
        return cls(
            name=source.get("name", "") or "Xiaomi camera",
            url=url,
            info=info,
            ip=_parse_field(info, "ip"),
            mac=_parse_field(info, "mac"),
            did=_query_value(url, "did"),
            model=_query_value(url, "model"),
        )


@dataclass(frozen=True)
class StreamProbe:
    """What a probe of one go2rtc stream found out.

    The medias are the media lines go2rtc wrote, for example
    ``video, recvonly, H265``. The resolved URL is the source go2rtc dialled
    the camera with, which carries the P2P signature.
    """

    medias: list[str] = field(default_factory=list)
    resolved_url: str = ""


@dataclass(frozen=True)
class XiaomiStream:
    """A Xiaomi camera that go2rtc already serves.

    Read only mode works with these: the stream exists, so the Home
    Assistant only has to point at it.
    """

    name: str
    did: str = ""
    model: str = ""
    ip: str = ""
    source: str = ""
    transcoded: bool = False


@dataclass
class Go2RtcClient:
    """A thin async client for the go2rtc API."""

    base_url: str
    session: aiohttp.ClientSession
    _config: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def create(cls, base_url: str, session: aiohttp.ClientSession) -> Go2RtcClient:
        """Create a client for the given go2rtc base URL."""
        return cls(base_url=base_url.rstrip("/"), session=session)

    def _url(self, path: str) -> str:
        """Return an absolute URL for an API path."""
        return f"{self.base_url}{path}"

    async def _request_text(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        timeout: float = API_TIMEOUT,
    ) -> str:
        """Perform an API request and return the raw body.

        This is the only place where the network is touched. The body is
        returned as it came in, because go2rtc answers some endpoints with
        YAML and others with JSON.

        The timeout can be given per call. A probe of a camera that does
        not answer takes go2rtc about twenty seconds before it gives up,
        so the client has to wait longer than that. A client that gives
        up first cancels the request, and a cancelled request is not an
        error the caller can handle: it tears down whatever was waiting
        for it. The camera that is not answering must not be able to
        break the whole integration.
        """
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        try:
            async with self.session.request(
                method,
                self._url(path),
                params=params,
                data=data,
                timeout=client_timeout,
            ) as resp:
                body = await resp.text()
                if resp.status >= 400:
                    raise Go2RtcError(f"{method} {path} -> {resp.status}: {body[:200]}")
                return body
        except TimeoutError as err:
            raise Go2RtcError(f"timeout talking to go2rtc at {self.base_url}") from err
        except aiohttp.ClientError as err:
            raise Go2RtcError(f"cannot reach go2rtc at {self.base_url}") from err

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> Any:
        """Perform an API request and return the decoded JSON body."""
        body = await self._request_text(
            method, path, params=params, data=data
        )
        if not body.strip():
            return None
        try:
            return json.loads(body)
        except ValueError:
            return body

    async def get_version(self) -> dict[str, Any]:
        """Return go2rtc's own info, used to check reachability."""
        result = await self._request("GET", "/api")
        if not isinstance(result, dict):
            raise Go2RtcError("unexpected response from go2rtc")
        return result

    async def get_config(self) -> dict[str, Any]:
        """Return the current go2rtc configuration.

        go2rtc answers /api/config with YAML, not JSON. The YAML is only
        read here; go2rtc itself writes the file back, so the indentation it
        uses is preserved.
        """
        body = await self._request_text("GET", "/api/config")
        try:
            parsed = yaml.safe_load(body)
        except yaml.YAMLError as err:
            raise Go2RtcError(f"cannot parse the go2rtc config: {err}") from err
        if not isinstance(parsed, dict):
            raise Go2RtcError("unexpected response from go2rtc")
        self._config = parsed
        return parsed

    async def get_streams(self) -> dict[str, Any]:
        """Return the known streams and their sources."""
        result = await self._request("GET", "/api/streams")
        if not isinstance(result, dict):
            raise Go2RtcError("unexpected response from go2rtc")
        return result

    async def stream_bytes(self, name: str) -> int:
        """Return how many bytes the stream has received so far.

        A producer that exists is not enough. A Xiaomi camera accepts a
        single session, so a new producer that competes with the one a
        preload already holds is torn down a few seconds later. The byte
        counter shows whether the stream is still receiving, which is what
        tells a stable picture from one that is about to die.
        """
        try:
            payload = await self.get_streams()
        except Go2RtcError:
            return 0
        entry = payload.get(name)
        if not isinstance(entry, dict):
            return 0
        total = 0
        for producer in entry.get("producers") or []:
            if isinstance(producer, dict) and producer.get("id") is not None:
                total += producer.get("bytes_recv") or 0
        return total

    async def stream_is_live(self, name: str) -> bool:
        """Is the stream actually producing a picture right now?

        A stream that carries a source is not the same thing as a stream
        that works. go2rtc keeps the source in its config even when the
        camera refused it, and it reports such a producer without an id
        and without a single byte received.

        That distinction decides whether a source may be written. A write
        rebuilds the stream and detaches the producer, so writing into a
        stream that is working is what makes a picture that was fine go
        dark. Writing into a stream that is already broken costs nothing.

        The whole stream list is asked for, not one stream with a video
        request: go2rtc dials a camera when it is asked for media, and
        this check must never dial anything.
        """
        try:
            payload = await self.get_streams()
        except Go2RtcError:
            return False
        entry = payload.get(name)
        if not isinstance(entry, dict):
            return False
        for producer in entry.get("producers") or []:
            if not isinstance(producer, dict):
                continue
            if producer.get("id") is None:
                # A producer without an id never connected to anything.
                continue
            if (producer.get("bytes_recv") or 0) > 0:
                return True
        return False

    async def stream_is_stalled(self, name: str) -> bool:
        """Is the producer of a stream stuck, no longer receiving bytes?

        This is the failure that hides the longest. go2rtc keeps a dead
        session in its stream list: the producer keeps its id, the byte
        counter keeps the value it reached, and the preload consumer stays
        attached to it. Nothing moves any more, but everything still looks
        like a working producer.

        A check that only asks "are there bytes?" answers "yes" for such a
        stream. The integration then believes the camera works, so it never
        rewrites the expired signature and never falls back to the cloud
        source. The camera stays dark until somebody restarts go2rtc by
        hand.

        So the byte counter is read twice, a moment apart. A camera that
        streams continuously has to show more bytes in between. A producer
        that did not receive a single byte in that window is dead, whatever
        its id says.

        A stream without any bytes is not a stall: it has no producer that
        ever received anything, and the caller already treats that as "no
        picture".
        """
        first = await self.stream_bytes(name)
        if first <= 0:
            return False
        await asyncio.sleep(STALL_CHECK_SECONDS)
        second = await self.stream_bytes(name)
        if second <= 0:
            return False
        return second == first

    async def stream_is_working(self, name: str) -> bool:
        """Is the stream really carrying a picture right now?

        This is the question that decides whether a source may be written.
        A write rebuilds the stream and detaches the producer, so writing
        into a stream that works is what makes a picture that was fine go
        dark, and refusing to write into a stream that is already broken
        means the camera never comes back.

        Both sides need to be checked. A producer without an id never
        connected to anything, and a producer whose byte counter does not
        move any more is the leftover of a session that died.
        """
        if not await self.stream_is_live(name):
            return False
        return not await self.stream_is_stalled(name)

    async def get_stream_sources(self, name: str) -> list[str]:
        """Return the source list of one stream.

        The sources live in the config, not in the runtime stream list, so the
        config is the authority for what would be written back.
        """
        config = await self.get_config()
        streams = config.get("streams") or {}
        sources = streams.get(name) or []
        if isinstance(sources, str):
            return [sources]
        return list(sources)

    async def list_xiaomi_streams(self) -> list["XiaomiStream"]:
        """Return the Xiaomi streams that go2rtc already serves.

        This is what read only mode works with: the streams that go2rtc
        created for the cameras of the Xiaomi account. No Xiaomi account is
        needed to see them, because the addressing lives in the stream
        sources themselves.

        One entry per camera. When go2rtc also serves a transcoded version of
        a camera, that one is preferred: a camera that speaks H.265 cannot
        be shown in a browser, and the transcoded stream is the one that
        works there.
        """
        config = await self.get_config()
        streams = config.get("streams") or {}
        if not isinstance(streams, dict):
            return []

        # The did of every camera, and the stream that dials it.
        base: dict[str, str] = {}
        details: dict[str, dict[str, str]] = {}
        for name, sources in streams.items():
            for source in _as_list(sources):
                if not isinstance(source, str) or "xiaomi://" not in source:
                    continue
                did = query_value(source, "did")
                if not did or did in base:
                    continue
                base[did] = name
                details[did] = {
                    "model": query_value(source, "model"),
                    "ip": _host_of(source),
                    "source": source,
                }

        # A transcoded stream points at the stream it transcodes. That makes
        # it a better choice for a browser than the original.
        preferred = dict(base)
        for name, sources in streams.items():
            for source in _as_list(sources):
                if not isinstance(source, str) or "ffmpeg:" not in source:
                    continue
                origin = _transcode_origin(source)
                if not origin:
                    continue
                for did, base_name in base.items():
                    if base_name == origin:
                        preferred[did] = name

        found: list[XiaomiStream] = []
        for did, base_name in base.items():
            info = details[did]
            found.append(
                XiaomiStream(
                    name=preferred[did],
                    did=did,
                    model=info["model"],
                    ip=info["ip"],
                    source=info["source"],
                    transcoded=preferred[did] != base_name,
                )
            )
        return found

    async def set_stream_sources(self, name: str, sources: list[str]) -> None:
        """Replace the sources of one stream.

        go2rtc replaces the whole source list on every call, so the caller has
        to pass every source that should survive.
        """
        params: list[tuple[str, str]] = [("name", name)]
        params.extend(("src", source) for source in sources)
        await self._request("PUT", "/api/streams", params=params)

    async def delete_stream(self, name: str) -> None:
        """Delete a stream."""
        await self._request("DELETE", "/api/streams", params={"src": name})

    async def probe_stream(self, name: str) -> "StreamProbe":
        """Ask go2rtc what a stream really carries.

        The probe does three things at once, and all three matter:

        - It makes go2rtc **dial the camera**. That is what puts a resolved
          signature into the producer URL.
        - It reports the **codecs** of the camera, so a Home Assistant that
          builds its own streams can tell whether the picture will play in
          a browser.
        - It reports the **resolved URL** of the producer, which is the
          signature that has to be written back to keep the camera working
          without the uplink.

        A stream that is not there yet, or a camera that does not answer,
        gives an empty result rather than an error: the caller treats that
        as "not known yet" and tries again later.
        """
        try:
            body = await self._request_text(
                "GET",
                "/api/streams",
                params={"src": name, "video": ""},
                timeout=PROBE_TIMEOUT,
            )
        except Go2RtcError as err:
            _LOGGER.debug("Cannot probe %s: %s", name, err)
            return StreamProbe()

        try:
            payload = json.loads(body)
        except ValueError:
            return StreamProbe()
        if not isinstance(payload, dict):
            return StreamProbe()

        medias: list[str] = []
        resolved: str = ""
        for producer in payload.get("producers") or []:
            if not isinstance(producer, dict):
                continue
            for media in producer.get("medias") or []:
                if isinstance(media, str) and media not in medias:
                    medias.append(media)
            url = producer.get("url")
            if isinstance(url, str) and url.startswith("xiaomi://"):
                # The resolved source is the one that carries a signature.
                # A cloud source has no signature, so it is not useful here.
                if "client_private" in url:
                    resolved = url

        return StreamProbe(medias=medias, resolved_url=resolved)

    async def get_preload(self) -> dict[str, Any]:
        """Return the streams that are currently kept warm."""
        try:
            payload = await self._request("GET", "/api/preload")
        except Go2RtcError:
            return {}
        if isinstance(payload, dict):
            return payload
        return {}

    async def is_preloaded(self, name: str) -> bool:
        """Tell whether a stream is really kept warm right now.

        A preload that is written again restarts the consumer, and go2rtc
        stops the producer with it. On a Xiaomi camera that means a new
        P2P session every time the coordinator runs, so the picture
        flickers and the camera is dialled over and over.

        The name in the preload list is not enough. Rewriting a stream
        (``PUT /api/streams``) rebuilds the stream object and detaches
        the preload consumer from it, but go2rtc keeps the name in
        ``/api/preload``. The list then says the stream is warm while the
        new stream has no consumer at all, so the producer never comes
        back: go2rtc reports it without an id and without a single byte.

        That is a deadlock, because the caller uses this answer to decide
        whether to write the preload again. It would answer "yes, it is
        already warm" and never write it, so the camera would stay dark
        and the refresher would keep rewriting the signature of a camera
        that is not answering.

        So the consumer has to be checked as well: a preload only counts
        when its consumer is attached to the stream that is live now.
        """
        payload = await self.get_preload()
        entry = payload.get(name)
        if not isinstance(entry, dict):
            return False
        consumer_id = (entry.get("consumer") or {}).get("id")
        if consumer_id is None:
            return False
        try:
            streams = await self.get_streams()
        except Go2RtcError:
            return False
        stream = streams.get(name)
        if not isinstance(stream, dict):
            return False
        for consumer in stream.get("consumers") or []:
            if isinstance(consumer, dict) and consumer.get("id") == consumer_id:
                return True
        return False

    async def set_preload(self, name: str, video: str = "h264") -> None:
        """Keep a stream warm.

        Without a preload the producer is stopped when nobody is watching,
        and every time the picture is opened the camera has to be dialled
        again. On a Xiaomi camera that takes about sixteen seconds, so the
        preload turns a slow picture into a fast one.

        The codec has to be the one the stream really carries. A preload
        that asks for a codec the camera does not send is refused with an
        error, and the stream stays without a preload - which means the
        producer is torn down again and again.
        """
        params = {"src": name}
        if video:
            params["video"] = video
        await self._request("PUT", "/api/preload", params=params)

    async def delete_preload(self, name: str) -> None:
        """Stop keeping a stream warm."""
        await self._request("DELETE", "/api/preload", params={"src": name})

    async def preload_params(self, name: str) -> dict[str, str]:
        """Return the query a preload of a stream was written with.

        go2rtc answers ``/api/preload`` with the query it remembers, for
        example ``video=h265``. The codec has to be the one the camera
        really sends: a preload that asks for the wrong codec is refused
        and the stream stays without one.
        """
        payload = await self.get_preload()
        entry = payload.get(name)
        if not isinstance(entry, dict):
            return {}
        query = entry.get("query")
        if isinstance(query, dict):
            return {str(k): str(v) for k, v in query.items()}
        if not isinstance(query, str) or not query.strip():
            return {}
        params: dict[str, str] = {}
        for part in query.split("&"):
            if not part:
                continue
            key, _, value = part.partition("=")
            params[key] = value
        return params

    async def reapply_preload(self, name: str) -> bool:
        """Attach the preload consumer to a stream that was just rebuilt.

        Rewriting a stream rebuilds the stream object, and the preload
        consumer is detached from it. go2rtc keeps the name in
        ``/api/preload``, but the new stream has no consumer, so it never
        dials the camera: the producer stays without an id and without a
        single byte.

        That is not a cosmetic problem. A stream that nobody watches is
        not dialled at all, so a rebuilt stream has to get its consumer
        back before it can be called working.

        The preload is written with the same query it had before, because
        the codec has to stay the one the camera sends.
        """
        params = await self.preload_params(name)
        if not params:
            return False
        await self._request(
            "PUT", "/api/preload", params={"src": name, **params}
        )
        return True

    async def get_log_level(self) -> str:
        """Return the log level of the go2rtc instance.

        The signature refresher harvests the resolved URL from the go2rtc
        log, and go2rtc only writes that URL when it logs at ``debug`` or
        ``trace``. At ``info`` there is nothing to harvest, so the level
        has to be known to tell the user why the camera stays dark.
        """
        config = await self.get_config()
        log = config.get("log")
        if isinstance(log, dict):
            return str(log.get("level") or "")
        if isinstance(log, str):
            return log
        return ""

    async def get_log(self) -> str:
        """Return the go2rtc log as text.

        The log is where go2rtc writes the resolved Xiaomi URL it dialled.
        Harvesting that URL is what keeps a camera working without the
        uplink, so the log has to be readable at runtime.
        """
        return await self._request_text("GET", "/api/log")

    async def get_frame(
        self,
        name: str,
        timeout: int = API_TIMEOUT,
        cache: str | None = None,
    ) -> bytes | None:
        """Return a JPEG snapshot of a stream, or None when there is no picture.

        The timeout is a parameter because the wait depends on the camera.
        go2rtc answers with the next **keyframe** of the stream, and a Xiaomi
        camera sends a keyframe only every few seconds - or every half
        minute, when it decides to be stingy. A caller that has time waits
        longer; a caller that must answer quickly does not.

        The cache parameter is passed on to go2rtc. go2rtc keeps the last
        keyframe of a stream and hands it out again while it is young, so
        the second request for the same camera is answered instantly
        instead of waiting for the next keyframe. The background task uses
        it to keep that cache warm.
        """
        params: dict[str, str] = {"src": name}
        if cache:
            params["cache"] = cache

        client_timeout = aiohttp.ClientTimeout(total=timeout)
        try:
            async with self.session.get(
                self._url("/api/frame.jpeg"),
                params=params,
                timeout=client_timeout,
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.read()
                return data or None
        except (TimeoutError, aiohttp.ClientError):
            return None

    async def list_xiaomi_users(self) -> list[str]:
        """Return the Xiaomi user ids go2rtc has a token for.

        An empty list means go2rtc holds no token at all, which means the
        Xiaomi account has to be logged in first.
        """
        result = await self._request("GET", "/api/xiaomi")
        if isinstance(result, list):
            return [str(item) for item in result]
        if isinstance(result, dict) and isinstance(result.get("sources"), list):
            return []
        return []

    async def list_xiaomi_cameras(self, user_id: str, region: str) -> list[XiaomiCamera]:
        """Return the cameras of one Xiaomi account."""
        params = {"id": user_id}
        if region:
            params["region"] = region
        result = await self._request("GET", "/api/xiaomi", params=params)
        if not isinstance(result, dict):
            raise Go2RtcError("unexpected response from go2rtc")
        sources = result.get("sources") or []
        return [XiaomiCamera.from_source(item) for item in sources]

    async def xiaomi_login(self, username: str, password: str) -> None:
        """Log the Xiaomi account in.

        Raises Go2RtcAuthError when Xiaomi asks for a captcha or a phone or
        email verification code.
        """
        await self._xiaomi_login_step({"username": username, "password": password})

    async def xiaomi_login_with_captcha(self, captcha: str) -> None:
        """Continue the Xiaomi login with the captcha answer."""
        await self._xiaomi_login_step({"captcha": captcha})

    async def xiaomi_login_with_verify(self, verify: str) -> None:
        """Continue the Xiaomi login with the verification code."""
        await self._xiaomi_login_step({"verify": verify})

    async def _xiaomi_login_step(self, data: dict[str, str]) -> None:
        """Send one step of the Xiaomi login and translate the error shape."""
        timeout = aiohttp.ClientTimeout(total=API_TIMEOUT)
        try:
            async with self.session.post(
                self._url("/api/xiaomi"),
                data=data,
                timeout=timeout,
            ) as resp:
                body = await resp.text()
                if resp.status == 401:
                    raise _auth_error_from_body(body)
                if resp.status >= 400:
                    raise Go2RtcError(f"xiaomi login failed: {resp.status}: {body[:200]}")
        except TimeoutError as err:
            raise Go2RtcError("timeout during the Xiaomi login") from err
        except aiohttp.ClientError as err:
            raise Go2RtcError("cannot reach go2rtc during the Xiaomi login") from err


def _auth_error_from_body(body: str) -> Go2RtcAuthError:
    """Build an auth error from go2rtc's 401 body.

    go2rtc's ``xiaomi.LoginError.Captcha`` is a ``[]byte``, so Go encodes it as
    a base64 string. It has to be decoded before the image can be shown.
    """
    try:
        payload = json.loads(body)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    captcha = _decode_captcha(payload.get("captcha"))
    return Go2RtcAuthError(
        captcha=captcha,
        verify_phone=payload.get("verify_phone") or None,
        verify_email=payload.get("verify_email") or None,
    )


def _decode_captcha(value: Any) -> bytes | None:
    """Decode the captcha image go2rtc sent.

    Go marshals a []byte as base64. If the value is not valid base64 it is
    returned as raw bytes, so a captcha is never lost because of an encoding
    surprise.
    """
    if not value:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if not isinstance(value, str):
        return None
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, TypeError):
        return value.encode("utf-8", errors="replace")


def _parse_field(info: str, key: str) -> str:
    """Pull one field out of go2rtc's ``ip: x, mac: y`` info string."""
    for part in info.split(","):
        name, _, value = part.partition(":")
        if name.strip().lower() == key:
            return value.strip()
    return ""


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
    return transcode_origin(source)


def _host_of(source: str) -> str:
    """Pull the host out of a go2rtc source URL.

    The Xiaomi sources look like
    ``xiaomi://<user>:<password>@<ip>?did=<did>&model=<model>``. The
    password may contain characters that need escaping, so the host is
    taken from the part after the last ``@``.
    """
    _, _, rest = source.partition("://")
    if not rest:
        return ""
    _, _, host = rest.rpartition("@")
    if not host:
        host = rest
    return host.split("?", 1)[0].split("/", 1)[0]


def query_value(url: str, key: str) -> str:
    """Pull one query parameter out of a go2rtc source URL."""
    _, _, query = url.partition("?")
    for part in query.split("&"):
        name, _, value = part.partition("=")
        if name == key:
            return value
    return ""


# Kept under its old name so the existing tests keep working.
_query_value = query_value


def encode_captcha(captcha: bytes) -> str:
    """Encode a captcha image for transport in a config flow."""
    return base64.b64encode(captcha).decode("ascii")


async def wait_for_go2rtc(session: aiohttp.ClientSession, base_url: str) -> bool:
    """Return True when go2rtc answers on the given base URL."""
    client = Go2RtcClient.create(base_url, session)
    try:
        await client.get_version()
    except Go2RtcError:
        return False
    return True


__all__ = [
    "Go2RtcAuthError",
    "Go2RtcClient",
    "Go2RtcError",
    "XiaomiCamera",
    "XiaomiStream",
    "encode_captcha",
    "query_value",
    "wait_for_go2rtc",
]
