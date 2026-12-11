from __future__ import annotations

import subprocess
import sys
import tracemalloc
from collections.abc import AsyncIterator, Callable, Iterator

import httpx
import pytest

from gtfs_rt_kit import AsyncGtfsRtClient, FeedFetchError, GtfsRtClient, RetryPolicy
from gtfs_rt_kit.errors import FeedDecodeError

URL = "https://feeds.example.org/vehicles.pb"
Handler = Callable[[httpx.Request], httpx.Response]


def sequence(*responses: httpx.Response | Exception) -> tuple[Handler, list[httpx.Request]]:
    """A transport handler returning (or raising) ``responses`` in order."""
    calls: list[httpx.Request] = []
    pending: Iterator[httpx.Response | Exception] = iter(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        item = next(pending)
        if isinstance(item, Exception):
            raise item
        return item

    return handler, calls


def sync_client(handler: Handler, sleeps: list[float], **kwargs: object) -> GtfsRtClient:
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return GtfsRtClient(http_client=http, sleep=sleeps.append, **kwargs)  # type: ignore[arg-type]


def test_fetch_decodes_feed(vehicles_bytes: bytes) -> None:
    handler, calls = sequence(httpx.Response(200, content=vehicles_bytes))
    with sync_client(handler, []) as client:
        feed = client.fetch(URL)
    assert len(feed.vehicles) == 4
    assert str(calls[0].url) == URL


def test_shortcuts(vehicles_bytes: bytes, trip_updates_bytes: bytes, alerts_bytes: bytes) -> None:
    handler, _ = sequence(
        httpx.Response(200, content=vehicles_bytes),
        httpx.Response(200, content=trip_updates_bytes),
        httpx.Response(200, content=alerts_bytes),
    )
    client = sync_client(handler, [])
    assert len(client.vehicles(URL)) == 4
    assert len(client.trip_updates(URL)) == 4
    assert len(client.alerts(URL)) == 2


def test_retries_transient_failures(vehicles_bytes: bytes) -> None:
    handler, calls = sequence(
        httpx.ConnectError("refused"),
        httpx.Response(503, headers={"Retry-After": "2"}),
        httpx.Response(200, content=vehicles_bytes),
    )
    sleeps: list[float] = []
    client = sync_client(handler, sleeps, retry=RetryPolicy(attempts=3, backoff=0.25))
    assert client.fetch_bytes(URL) == vehicles_bytes
    assert len(calls) == 3
    assert sleeps == [0.25, 2.0]


def test_gives_up_after_last_attempt() -> None:
    handler, calls = sequence(*(httpx.Response(502) for _ in range(3)))
    sleeps: list[float] = []
    client = sync_client(handler, sleeps)
    with pytest.raises(FeedFetchError, match="HTTP 502") as info:
        client.fetch(URL)
    assert info.value.status_code == 502
    assert info.value.url == URL
    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]


def test_does_not_retry_client_errors() -> None:
    handler, calls = sequence(httpx.Response(404))
    with pytest.raises(FeedFetchError, match="HTTP 404"):
        sync_client(handler, []).fetch(URL)
    assert len(calls) == 1


def test_timeout_is_reported() -> None:
    handler, _ = sequence(httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow"))
    client = sync_client(handler, [], retry=RetryPolicy(attempts=2))
    with pytest.raises(FeedFetchError, match="timed out") as info:
        client.fetch(URL)
    assert info.value.status_code is None


def test_invalid_payload_is_not_retried() -> None:
    handler, calls = sequence(httpx.Response(200, content=b"\xff\xff"))
    with pytest.raises(FeedDecodeError):
        sync_client(handler, []).fetch(URL)
    assert len(calls) == 1


def test_default_client_headers_and_close() -> None:
    client = GtfsRtClient(headers={"Authorization": "token"}, timeout=3.0)
    http = client._http
    assert http.headers["User-Agent"].startswith("gtfs-rt-kit/")
    assert http.headers["Authorization"] == "token"
    assert http.timeout.read == 3.0
    client.close()
    assert http.is_closed


def test_borrowed_client_is_not_closed() -> None:
    http = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    GtfsRtClient(http_client=http).close()
    assert not http.is_closed
    http.close()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def async_client(handler: Handler, sleeps: list[float], **kwargs: object) -> AsyncGtfsRtClient:
    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return AsyncGtfsRtClient(http_client=http, sleep=sleep, **kwargs)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_async_fetch_with_retries(
    vehicles_bytes: bytes, trip_updates_bytes: bytes, alerts_bytes: bytes
) -> None:
    handler, calls = sequence(
        httpx.ReadTimeout("slow"),
        httpx.Response(429, headers={"Retry-After": "1"}),
        httpx.Response(200, content=vehicles_bytes),
        httpx.Response(200, content=trip_updates_bytes),
        httpx.Response(200, content=alerts_bytes),
    )
    sleeps: list[float] = []
    async with async_client(handler, sleeps) as client:
        assert len(await client.vehicles(URL)) == 4
        assert len(await client.trip_updates(URL)) == 4
        assert len(await client.alerts(URL)) == 2
    assert sleeps == [0.5, 1.0]
    assert len(calls) == 5


@pytest.mark.anyio
async def test_async_failures() -> None:
    handler, _ = sequence(
        httpx.ConnectError("down"), httpx.ConnectError("down"), httpx.Response(410)
    )
    client = async_client(handler, [], retry=RetryPolicy(attempts=2))
    with pytest.raises(FeedFetchError, match="failed"):
        await client.fetch(URL)
    with pytest.raises(FeedFetchError, match="HTTP 410"):
        await client.fetch(URL)


@pytest.mark.anyio
async def test_async_default_client_closes() -> None:
    client = AsyncGtfsRtClient()
    http = client._http
    await client.aclose()
    assert http.is_closed


def test_unknown_attribute() -> None:
    import gtfs_rt_kit

    with pytest.raises(AttributeError, match="no attribute 'nope'"):
        _ = gtfs_rt_kit.nope


def test_helpful_error_without_httpx() -> None:
    code = (
        "import sys; sys.modules['httpx'] = None\n"
        "import gtfs_rt_kit\n"
        "gtfs_rt_kit.parse_feed\n"
        "try:\n"
        "    gtfs_rt_kit.GtfsRtClient\n"
        "except ImportError as error:\n"
        "    print(error)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert 'pip install "gtfs-rt-kit[http]"' in result.stdout


def test_max_bytes_rejects_large_responses(vehicles_bytes: bytes) -> None:
    handler, calls = sequence(httpx.Response(200, content=vehicles_bytes))
    client = sync_client(handler, [], max_bytes=len(vehicles_bytes) - 1)
    with pytest.raises(FeedFetchError, match="max_bytes") as info:
        client.fetch(URL)
    assert info.value.status_code == 200
    assert len(calls) == 1


def test_max_bytes_without_content_length(vehicles_bytes: bytes) -> None:
    chunks = [vehicles_bytes[:50], vehicles_bytes[50:]]
    handler, _ = sequence(httpx.Response(200, content=iter(chunks)))
    client = sync_client(handler, [], max_bytes=60)
    with pytest.raises(FeedFetchError, match="max_bytes"):
        client.fetch_bytes(URL)


def test_max_bytes_allows_responses_at_the_limit(vehicles_bytes: bytes) -> None:
    handler, _ = sequence(httpx.Response(200, content=vehicles_bytes))
    client = sync_client(handler, [], max_bytes=len(vehicles_bytes))
    assert client.fetch_bytes(URL) == vehicles_bytes


def test_max_bytes_must_be_positive() -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        GtfsRtClient(max_bytes=0)


def test_fetch_if_changed_returns_previous_feed_on_304(
    vehicles_bytes: bytes, alerts_bytes: bytes
) -> None:
    modified = "Mon, 12 Oct 2026 06:06:00 GMT"
    handler, calls = sequence(
        httpx.Response(
            200, content=vehicles_bytes, headers={"ETag": '"v1"', "Last-Modified": modified}
        ),
        httpx.Response(304),
        httpx.Response(200, content=alerts_bytes, headers={"ETag": '"v2"'}),
    )
    client = sync_client(handler, [])
    first = client.fetch_if_changed(URL)
    assert "If-None-Match" not in calls[0].headers
    assert client.fetch_if_changed(URL) is first
    assert calls[1].headers["If-None-Match"] == '"v1"'
    assert calls[1].headers["If-Modified-Since"] == modified
    changed = client.fetch_if_changed(URL)
    assert changed is not first
    assert len(changed.alerts) == 2


def test_plain_fetch_is_not_conditional(vehicles_bytes: bytes) -> None:
    handler, calls = sequence(
        httpx.Response(200, content=vehicles_bytes, headers={"ETag": '"v1"'}),
        httpx.Response(200, content=vehicles_bytes),
        httpx.Response(304),
    )
    client = sync_client(handler, [])
    client.fetch_if_changed(URL)
    client.fetch(URL)
    assert "If-None-Match" not in calls[1].headers
    # A plain fetch never sends conditions, so a 304 is an error, not a stale feed.
    with pytest.raises(FeedFetchError, match="HTTP 304"):
        client.fetch(URL)


def test_fetch_if_changed_without_validators_never_sends_conditions(
    vehicles_bytes: bytes,
) -> None:
    handler, calls = sequence(
        httpx.Response(200, content=vehicles_bytes),
        httpx.Response(200, content=vehicles_bytes),
    )
    client = sync_client(handler, [])
    client.fetch_if_changed(URL)
    client.fetch_if_changed(URL)
    assert "If-None-Match" not in calls[1].headers
    assert "If-Modified-Since" not in calls[1].headers


@pytest.mark.anyio
async def test_async_fetch_if_changed_and_max_bytes(vehicles_bytes: bytes) -> None:
    handler, calls = sequence(
        httpx.Response(200, content=vehicles_bytes, headers={"ETag": '"v1"'}),
        httpx.Response(304),
        httpx.Response(200, content=vehicles_bytes + vehicles_bytes),
    )
    async with async_client(handler, [], max_bytes=len(vehicles_bytes)) as client:
        first = await client.fetch_if_changed(URL)
        assert await client.fetch_if_changed(URL) is first
        assert calls[1].headers["If-None-Match"] == '"v1"'
        with pytest.raises(FeedFetchError, match="max_bytes"):
            await client.fetch_if_changed(URL)


def test_304_refreshes_the_stored_validators(vehicles_bytes: bytes) -> None:
    handler, calls = sequence(
        httpx.Response(200, content=vehicles_bytes, headers={"ETag": '"v1"'}),
        httpx.Response(304, headers={"ETag": '"v2"'}),
        httpx.Response(304),
    )
    client = sync_client(handler, [])
    first = client.fetch_if_changed(URL)
    assert client.fetch_if_changed(URL) is first
    assert client.fetch_if_changed(URL) is first
    assert calls[2].headers["If-None-Match"] == '"v2"'


def test_too_large_error_keeps_the_real_status(vehicles_bytes: bytes) -> None:
    handler, _ = sequence(httpx.Response(203, content=vehicles_bytes))
    client = sync_client(handler, [], max_bytes=10)
    with pytest.raises(FeedFetchError) as info:
        client.fetch(URL)
    assert info.value.status_code == 203


def test_304_after_a_concurrent_call_cleared_the_cache(vehicles_bytes: bytes) -> None:
    # Another call for the same URL got a response without validators and dropped the
    # cache entry while this request was waiting for its 304.
    client: GtfsRtClient

    def handler(request: httpx.Request) -> httpx.Response:
        if "If-None-Match" not in request.headers:
            return httpx.Response(200, content=vehicles_bytes, headers={"ETag": '"v1"'})
        client._cache.clear()
        return httpx.Response(304)

    client = GtfsRtClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    first = client.fetch_if_changed(URL)
    assert client.fetch_if_changed(URL) is first


def test_max_bytes_stops_a_gzip_bomb_while_decompressing() -> None:
    import gzip

    bomb = gzip.compress(b"\0" * 50_000_000)  # about 50 KB on the wire
    handler, calls = sequence(
        httpx.Response(200, content=iter([bomb]), headers={"Content-Encoding": "gzip"})
    )
    client = sync_client(handler, [], max_bytes=1_000_000)
    tracemalloc.start()
    try:
        with pytest.raises(FeedFetchError, match="max_bytes"):
            client.fetch_bytes(URL)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 10_000_000  # the 50 MB body is never inflated
    assert calls[0].headers["Accept-Encoding"] == "gzip, deflate"


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_max_bytes_decodes_compressed_feeds(vehicles_bytes: bytes, encoding: str) -> None:
    import gzip
    import zlib

    body = gzip.compress(vehicles_bytes) if encoding == "gzip" else zlib.compress(vehicles_bytes)
    handler, _ = sequence(
        httpx.Response(200, content=iter([body]), headers={"Content-Encoding": encoding})
    )
    client = sync_client(handler, [], max_bytes=len(vehicles_bytes))
    assert client.fetch_bytes(URL) == vehicles_bytes


def test_max_bytes_rejects_unknown_encodings(vehicles_bytes: bytes) -> None:
    handler, _ = sequence(
        httpx.Response(200, content=iter([b"x"]), headers={"Content-Encoding": "br"})
    )
    with pytest.raises(FeedFetchError, match="Content-Encoding"):
        sync_client(handler, [], max_bytes=100).fetch_bytes(URL)


async def achunks(data: bytes) -> AsyncIterator[bytes]:
    """A streamed body for the async mock transport."""
    yield data


@pytest.mark.anyio
async def test_async_max_bytes_with_gzip(vehicles_bytes: bytes) -> None:
    import gzip

    handler, _ = sequence(
        httpx.Response(
            200,
            content=achunks(gzip.compress(vehicles_bytes)),
            headers={"Content-Encoding": "gzip"},
        ),
        httpx.Response(
            200,
            content=achunks(gzip.compress(b"\0" * 10_000)),
            headers={"Content-Encoding": "gzip"},
        ),
    )
    async with async_client(handler, [], max_bytes=len(vehicles_bytes)) as client:
        assert await client.fetch_bytes(URL) == vehicles_bytes
        with pytest.raises(FeedFetchError, match="max_bytes"):
            await client.fetch_bytes(URL)


def test_max_bytes_accepts_raw_deflate(vehicles_bytes: bytes) -> None:
    import zlib

    packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    body = packer.compress(vehicles_bytes) + packer.flush()
    handler, _ = sequence(
        httpx.Response(200, content=iter([body]), headers={"Content-Encoding": "deflate"})
    )
    assert sync_client(handler, [], max_bytes=10_000).fetch_bytes(URL) == vehicles_bytes


def test_max_bytes_reports_corrupt_compressed_bodies() -> None:
    handler, _ = sequence(
        httpx.Response(
            200, content=iter([b"not gzip at all"]), headers={"Content-Encoding": "gzip"}
        )
    )
    with pytest.raises(FeedFetchError, match="corrupt"):
        sync_client(handler, [], max_bytes=10_000).fetch_bytes(URL)


def test_max_bytes_caps_compressed_padding() -> None:
    import zlib

    # Empty deflate blocks: the body keeps growing on the wire but inflates to nothing.
    packer = zlib.compressobj()
    padding = b"".join(packer.compress(b"") + packer.flush(zlib.Z_SYNC_FLUSH) for _ in range(2000))
    assert len(padding) > 10_000
    handler, _ = sequence(
        httpx.Response(200, content=iter([padding]), headers={"Content-Encoding": "deflate"})
    )
    with pytest.raises(FeedFetchError, match="max_bytes"):
        sync_client(handler, [], max_bytes=100).fetch_bytes(URL)


def test_max_bytes_trusts_a_declared_content_length() -> None:
    handler, _ = sequence(
        httpx.Response(200, content=iter([b"x"]), headers={"Content-Length": "5000"})
    )
    with pytest.raises(FeedFetchError, match="max_bytes"):
        sync_client(handler, [], max_bytes=100).fetch_bytes(URL)
