"""Synchronous and asynchronous HTTP clients for GTFS-Realtime feeds.

Requires the optional ``http`` extra: ``pip install "gtfs-rt-kit[http]"``.
"""

from __future__ import annotations

import asyncio
import time
import zlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import TracebackType

from .decode import parse_feed
from .errors import FeedFetchError
from .models import Alert, Feed, TripUpdate, VehiclePosition
from .retry import RetryPolicy

try:
    import httpx
except ImportError as error:  # pragma: no cover - exercised in a subprocess test
    raise ImportError(
        'The HTTP clients need httpx. Install it with: pip install "gtfs-rt-kit[http]"'
    ) from error

__all__ = ["DEFAULT_TIMEOUT", "AsyncGtfsRtClient", "GtfsRtClient"]

DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_ACCEPT = "application/x-protobuf, application/octet-stream;q=0.9, */*;q=0.1"


def _default_headers(extra: Mapping[str, str] | None) -> dict[str, str]:
    from . import __version__

    headers = {"User-Agent": f"gtfs-rt-kit/{__version__}", "Accept": _ACCEPT}
    if extra:
        headers.update(extra)
    return headers


def _status_error(url: str, response: httpx.Response) -> FeedFetchError:
    return FeedFetchError(
        f"GET {url} returned HTTP {response.status_code}",
        url=url,
        status_code=response.status_code,
    )


def _transport_error(url: str, error: httpx.TransportError) -> FeedFetchError:
    kind = "timed out" if isinstance(error, httpx.TimeoutException) else "failed"
    return FeedFetchError(f"GET {url} {kind}: {error!r}", url=url)


def _check_max_bytes(max_bytes: int | None) -> int | None:
    if max_bytes is not None and max_bytes < 1:
        raise ValueError("max_bytes must be a positive number of bytes or None")
    return max_bytes


def _too_large(url: str, max_bytes: int, status_code: int) -> FeedFetchError:
    return FeedFetchError(
        f"GET {url} returned more than max_bytes={max_bytes} bytes",
        url=url,
        status_code=status_code,
    )


@dataclass(frozen=True, slots=True)
class _Cached:
    """Validators and decoded feed of the last ``fetch_if_changed`` response for a URL."""

    etag: str | None
    last_modified: str | None
    feed: Feed

    @property
    def headers(self) -> dict[str, str]:
        headers = {}
        if self.etag:
            headers["If-None-Match"] = self.etag
        if self.last_modified:
            headers["If-Modified-Since"] = self.last_modified
        return headers


def _remember(url: str, cache: dict[str, _Cached], cached: _Cached | None, reply: _Reply) -> Feed:
    """Feed for ``reply`` and the cache entry for the next conditional request.

    ``cached`` is the entry the request was built from. It is passed in rather than
    read again, because a concurrent call may have replaced or dropped it meanwhile.
    """
    if reply.status_code == 304 and cached is not None:
        # A 304 may carry new validators (RFC 9111, section 4.3.4); keep the feed.
        cache[url] = _Cached(
            reply.headers.get("ETag") or cached.etag,
            reply.headers.get("Last-Modified") or cached.last_modified,
            cached.feed,
        )
        return cached.feed
    feed = parse_feed(reply.content)
    etag = reply.headers.get("ETag")
    last_modified = reply.headers.get("Last-Modified")
    if etag or last_modified:
        cache[url] = _Cached(etag, last_modified, feed)
    else:
        cache.pop(url, None)
    return feed


@dataclass(frozen=True, slots=True)
class _Reply:
    status_code: int
    headers: httpx.Headers
    content: bytes


# With max_bytes set, only these encodings are accepted and the body is inflated here,
# a slice at a time, so a small compressed response cannot expand past the limit.
_LIMITED_ACCEPT_ENCODING = "gzip, deflate"


class _LimitedBody:
    """Collects a response body of at most ``max_bytes`` decoded bytes."""

    def __init__(self, url: str, response: httpx.Response, max_bytes: int) -> None:
        self._url = url
        self._status = response.status_code
        self._max = max_bytes
        # Deflate never shrinks data by more than a few bytes per block, so raw input
        # far beyond the decoded limit can only be padding (e.g. empty stored blocks).
        self._raw_left = 2 * max_bytes + 1024
        self._body = bytearray()
        encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
        self._raw_deflate_fallback = encoding == "deflate"
        self._inflate: zlib._Decompress | None
        if encoding in {"", "identity"}:
            self._inflate = None
            length = response.headers.get("Content-Length", "")
            if length.isdigit() and int(length) > max_bytes:
                raise self._too_large()
        elif encoding in {"gzip", "x-gzip", "deflate"}:
            # MAX_WBITS | 32 accepts both gzip and zlib headers.
            self._inflate = zlib.decompressobj(zlib.MAX_WBITS | 32)
        else:
            raise FeedFetchError(
                f"GET {url} used Content-Encoding {encoding!r}, which max_bytes cannot limit",
                url=url,
                status_code=self._status,
            )

    def _too_large(self) -> FeedFetchError:
        return _too_large(self._url, self._max, self._status)

    def _append(self, data: bytes) -> None:
        self._body += data
        if len(self._body) > self._max:
            raise self._too_large()

    def add(self, chunk: bytes) -> None:
        self._raw_left -= len(chunk)
        if self._raw_left < 0:
            raise self._too_large()
        if self._inflate is None:
            self._append(chunk)
            return
        data = chunk
        while data:
            room = self._max - len(self._body) + 1
            try:
                self._append(self._inflate.decompress(data, room))
            except zlib.error as error:
                if self._raw_deflate_fallback and not self._body:
                    # Some servers send raw deflate without the zlib header.
                    self._raw_deflate_fallback = False
                    self._inflate = zlib.decompressobj(-zlib.MAX_WBITS)
                    continue
                raise FeedFetchError(
                    f"GET {self._url} sent a corrupt compressed body: {error}",
                    url=self._url,
                    status_code=self._status,
                ) from error
            self._raw_deflate_fallback = False
            data = self._inflate.unconsumed_tail

    def finish(self) -> bytes:
        if self._inflate is not None:
            self._append(self._inflate.flush())
        return bytes(self._body)


def _loaded_body(url: str, response: httpx.Response, max_bytes: int) -> bytes:
    """Body of a response that is already in memory (a transport that preloads it)."""
    if len(response.content) > max_bytes:
        raise _too_large(url, max_bytes, response.status_code)
    return response.content


def _read_body(url: str, response: httpx.Response, max_bytes: int | None) -> bytes:
    if max_bytes is None:
        return response.read()
    if response.is_stream_consumed:
        return _loaded_body(url, response, max_bytes)
    body = _LimitedBody(url, response, max_bytes)
    for chunk in response.iter_raw():
        body.add(chunk)
    return body.finish()


async def _aread_body(url: str, response: httpx.Response, max_bytes: int | None) -> bytes:
    if max_bytes is None:
        return await response.aread()
    if response.is_stream_consumed:
        return _loaded_body(url, response, max_bytes)
    body = _LimitedBody(url, response, max_bytes)
    async for chunk in response.aiter_raw():
        body.add(chunk)
    return body.finish()


def _request_headers(
    conditional: Mapping[str, str] | None, max_bytes: int | None
) -> dict[str, str] | None:
    headers = dict(conditional or {})
    if max_bytes is not None:
        headers["Accept-Encoding"] = _LIMITED_ACCEPT_ENCODING
    return headers or None


class GtfsRtClient:
    """Blocking client that downloads and decodes GTFS-Realtime feeds.

    Args:
        timeout: Seconds, or an ``httpx.Timeout``, for each request.
        retry: How transient failures are retried.
        headers: Extra request headers, for example an API key.
        http_client: Your own ``httpx.Client``; it is not closed by :meth:`close`.
        sleep: Called between retries (replace it in tests).
        max_bytes: Refuse responses larger than this many bytes with a
            :class:`~gtfs_rt_kit.errors.FeedFetchError`. ``None`` (the default) means
            no limit, as in 0.1.0; static GTFS archives can exceed 100 MB.

    Example:
        >>> with GtfsRtClient() as client:  # doctest: +SKIP
        ...     feed = client.fetch("https://example.org/vehicles.pb")
    """

    def __init__(
        self,
        *,
        timeout: float | httpx.Timeout = DEFAULT_TIMEOUT,
        retry: RetryPolicy | None = None,
        headers: Mapping[str, str] | None = None,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_bytes: int | None = None,
    ) -> None:
        self.retry = retry or RetryPolicy()
        self.max_bytes = _check_max_bytes(max_bytes)
        self._cache: dict[str, _Cached] = {}
        self._sleep = sleep
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(
            timeout=timeout, headers=_default_headers(headers), follow_redirects=True
        )

    def _get(self, url: str, headers: Mapping[str, str] | None = None) -> _Reply:
        """GET ``url`` with retries; a 304 is a reply only when ``headers`` are conditional."""
        policy = self.retry
        for attempt in range(1, policy.attempts + 1):
            last = attempt == policy.attempts
            try:
                request_headers = _request_headers(headers, self.max_bytes)
                with self._http.stream("GET", url, headers=request_headers) as response:
                    if response.is_success:
                        content = _read_body(url, response, self.max_bytes)
                        return _Reply(response.status_code, response.headers, content)
                    if response.status_code == 304 and headers:
                        return _Reply(304, response.headers, b"")
            except httpx.TransportError as error:
                if last:
                    raise _transport_error(url, error) from error
                self._sleep(policy.delay(attempt))
                continue
            if last or not policy.should_retry_status(response.status_code):
                raise _status_error(url, response)
            self._sleep(policy.delay(attempt, response.headers.get("Retry-After")))
        raise AssertionError("unreachable")  # pragma: no cover

    def fetch_bytes(self, url: str) -> bytes:
        """Download the raw feed payload, retrying transient failures."""
        return self._get(url).content

    def fetch(self, url: str) -> Feed:
        """Download and decode a feed."""
        return parse_feed(self.fetch_bytes(url))

    def fetch_if_changed(self, url: str) -> Feed:
        """Download and decode a feed unless it is unchanged since the last call.

        The ``ETag`` and ``Last-Modified`` of the previous response for ``url`` are sent
        back as ``If-None-Match`` and ``If-Modified-Since``. When the server answers
        ``304 Not Modified``, the previously returned :class:`Feed` object is returned
        again, so ``new is old`` tells you nothing changed. Servers that send neither
        header always get a plain request.
        """
        cached = self._cache.get(url)
        reply = self._get(url, cached.headers if cached else None)
        return _remember(url, self._cache, cached, reply)

    def vehicles(self, url: str) -> tuple[VehiclePosition, ...]:
        """Vehicle positions from the feed at ``url``."""
        return self.fetch(url).vehicles

    def trip_updates(self, url: str) -> tuple[TripUpdate, ...]:
        """Trip updates from the feed at ``url``."""
        return self.fetch(url).trip_updates

    def alerts(self, url: str) -> tuple[Alert, ...]:
        """Service alerts from the feed at ``url``."""
        return self.fetch(url).alerts

    def close(self) -> None:
        """Close the underlying HTTP client if this instance created it."""
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> GtfsRtClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


class AsyncGtfsRtClient:
    """Asynchronous counterpart of :class:`GtfsRtClient`.

    Example:
        >>> async with AsyncGtfsRtClient() as client:  # doctest: +SKIP
        ...     feed = await client.fetch("https://example.org/vehicles.pb")
    """

    def __init__(
        self,
        *,
        timeout: float | httpx.Timeout = DEFAULT_TIMEOUT,
        retry: RetryPolicy | None = None,
        headers: Mapping[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_bytes: int | None = None,
    ) -> None:
        self.retry = retry or RetryPolicy()
        self.max_bytes = _check_max_bytes(max_bytes)
        self._cache: dict[str, _Cached] = {}
        self._sleep = sleep
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=timeout, headers=_default_headers(headers), follow_redirects=True
        )

    async def _get(self, url: str, headers: Mapping[str, str] | None = None) -> _Reply:
        policy = self.retry
        for attempt in range(1, policy.attempts + 1):
            last = attempt == policy.attempts
            try:
                request_headers = _request_headers(headers, self.max_bytes)
                async with self._http.stream("GET", url, headers=request_headers) as response:
                    if response.is_success:
                        content = await _aread_body(url, response, self.max_bytes)
                        return _Reply(response.status_code, response.headers, content)
                    if response.status_code == 304 and headers:
                        return _Reply(304, response.headers, b"")
            except httpx.TransportError as error:
                if last:
                    raise _transport_error(url, error) from error
                await self._sleep(policy.delay(attempt))
                continue
            if last or not policy.should_retry_status(response.status_code):
                raise _status_error(url, response)
            await self._sleep(policy.delay(attempt, response.headers.get("Retry-After")))
        raise AssertionError("unreachable")  # pragma: no cover

    async def fetch_bytes(self, url: str) -> bytes:
        """Download the raw feed payload, retrying transient failures."""
        return (await self._get(url)).content

    async def fetch(self, url: str) -> Feed:
        """Download and decode a feed."""
        return parse_feed(await self.fetch_bytes(url))

    async def fetch_if_changed(self, url: str) -> Feed:
        """Asynchronous :meth:`GtfsRtClient.fetch_if_changed`."""
        cached = self._cache.get(url)
        reply = await self._get(url, cached.headers if cached else None)
        return _remember(url, self._cache, cached, reply)

    async def vehicles(self, url: str) -> tuple[VehiclePosition, ...]:
        """Vehicle positions from the feed at ``url``."""
        return (await self.fetch(url)).vehicles

    async def trip_updates(self, url: str) -> tuple[TripUpdate, ...]:
        """Trip updates from the feed at ``url``."""
        return (await self.fetch(url)).trip_updates

    async def alerts(self, url: str) -> tuple[Alert, ...]:
        """Service alerts from the feed at ``url``."""
        return (await self.fetch(url)).alerts

    async def aclose(self) -> None:
        """Close the underlying HTTP client if this instance created it."""
        if self._owns_client:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncGtfsRtClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()
