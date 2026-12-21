# Based on wanger-news/src/wanger_news/adapters/http/fetcher.py (docs/DECISIONS.md D-01, D-17).
# Differences: every request connects to the address the guard checked (IP pinning: the URL
# names the IP, ``Host`` and TLS SNI name the host, so DNS cannot change between the check and
# the connection), gzip/deflate are decoded here with the size limit applied to the decoded
# bytes as they are produced (a "zip bomb" stops at the limit), and ``max_bytes`` per call.
"""Outbound HTTP for public sources: SSRF guard on every hop, size cap, retries with backoff
and jitter. Every byte that arrives is untrusted."""

from __future__ import annotations

import asyncio
import random
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from wanger_rapnews.config.models import HttpConfig
from wanger_rapnews.sources.ssrf import CheckedUrl, SsrfBlocked, UrlGuard

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
FEED_ACCEPT = (
    "application/rss+xml, application/atom+xml, application/rdf+xml, application/xml;q=0.9, "
    "text/xml;q=0.9, */*;q=0.5"
)
HTML_ACCEPT = "text/html, application/xhtml+xml;q=0.9, */*;q=0.5"
#: at most this many of a host's addresses are tried when connecting fails
_MAX_ADDRESSES = 2
_KEEP_HEADERS = ("x-robots-tag", "content-language")


@dataclass(frozen=True, slots=True)
class FetchResult:
    url: str  # final URL after redirects
    status: int
    body: bytes
    content_type: str | None
    etag: str | None
    last_modified: str | None
    not_modified: bool = False
    attempts: int = 1
    headers: dict[str, str] = field(default_factory=dict)  # only _KEEP_HEADERS


class FetchError(Exception):
    """kind: timeout | connect | http_status | too_large | blocked | redirects | encoding"""

    def __init__(
        self,
        kind: str,
        message: str,
        retryable: bool,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message
        self.retryable = retryable
        self.status = status
        self.retry_after = retry_after


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


class _Decoder:
    """``Content-Encoding`` gzip / deflate / identity, with the limit on the decoded size."""

    def __init__(self, encoding: str | None, limit: int, status: int) -> None:
        codings = [c.strip().lower() for c in (encoding or "").split(",") if c.strip()]
        codings = [c for c in codings if c != "identity"]
        if len(codings) > 1 or (codings and codings[0] not in ("gzip", "x-gzip", "deflate")):
            raise FetchError("encoding", f"unsupported content-encoding: {encoding}", False, status)
        self._kind = codings[0] if codings else None
        self._limit = limit
        self._status = status
        self._z: Any = None
        if self._kind in ("gzip", "x-gzip"):
            self._z = zlib.decompressobj(zlib.MAX_WBITS | 16)
        elif self._kind == "deflate":
            self._z = zlib.decompressobj()  # zlib-wrapped; raw deflate is tried on error
        self._first = True
        self.out = bytearray()

    def _too_large(self) -> FetchError:
        return FetchError("too_large", f"body > {self._limit} bytes", False, self._status)

    def feed(self, data: bytes) -> None:
        if self._z is None:
            self.out.extend(data)
            if len(self.out) > self._limit:
                raise self._too_large()
            return
        try:
            self._inflate(data)
        except zlib.error as exc:
            if self._kind == "deflate" and self._first:
                self._z = zlib.decompressobj(-zlib.MAX_WBITS)  # raw deflate (old servers)
                self._first = False
                try:
                    self._inflate(data)
                except zlib.error as again:
                    raise FetchError("encoding", "bad deflate data", False, self._status) from again
                return
            raise FetchError("encoding", f"bad {self._kind} data", False, self._status) from exc
        self._first = False

    def _inflate(self, data: bytes) -> None:
        pending = data
        while pending:
            room = self._limit - len(self.out) + 1
            chunk = self._z.decompress(pending, room)
            self.out.extend(chunk)
            if len(self.out) > self._limit:
                raise self._too_large()
            pending = self._z.unconsumed_tail
            if not chunk and pending:
                break  # pragma: no cover - zlib made no progress

    def finish(self) -> bytes:
        if self._z is not None:
            try:
                self.out.extend(self._z.flush())
            except zlib.error as exc:
                raise FetchError("encoding", f"bad {self._kind} data", False, self._status) from exc
            if len(self.out) > self._limit:
                raise self._too_large()
        return bytes(self.out)


class SafeFetcher:
    def __init__(
        self,
        client: httpx.AsyncClient,
        guard: UrlGuard,
        cfg: HttpConfig,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._client = client
        self._guard = guard
        self._cfg = cfg
        self._sleep = sleep
        self._rng = rng

    @staticmethod
    def client(cfg: HttpConfig) -> httpx.AsyncClient:
        """The client for public sources: no connection reuse (a pinned connection must never
        carry another host's request), no automatic redirects, no proxy from the environment
        (the guard's address check would not apply to a proxy's connection)."""
        return httpx.AsyncClient(
            timeout=httpx.Timeout(cfg.timeout_seconds, connect=cfg.connect_timeout_seconds),
            limits=httpx.Limits(max_keepalive_connections=0),
            follow_redirects=False,
            trust_env=False,
            headers={"Accept-Encoding": "gzip, deflate"},
        )

    def backoff(self, attempt: int) -> float:
        """Exponential backoff with "equal jitter": half fixed, half random."""
        ceiling = min(
            float(self._cfg.backoff_max_seconds),
            float(self._cfg.backoff_base_seconds) * 2.0**attempt,
        )
        return ceiling / 2 + self._rng() * ceiling / 2

    async def fetch(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        accept: str = FEED_ACCEPT,
        retries: int | None = None,
        max_bytes: int | None = None,
    ) -> FetchResult:
        max_retries = self._cfg.retries if retries is None else retries
        limit = min(max_bytes or self._cfg.max_response_bytes, self._cfg.max_response_bytes)
        attempt = 0
        while True:
            try:
                result = await self._fetch_once(url, etag, last_modified, accept, limit)
                return replace(result, attempts=attempt + 1)
            except FetchError as exc:
                if not exc.retryable or attempt >= max_retries:
                    raise
                delay = self.backoff(attempt)
                if exc.retry_after is not None:
                    if exc.retry_after > self._cfg.retry_after_max_seconds:
                        raise
                    delay = max(delay, exc.retry_after)
                attempt += 1
                await self._sleep(delay)

    def _request(self, checked: CheckedUrl, address: str, headers: dict[str, str]) -> httpx.Request:
        url = checked.url
        if checked.literal:
            return self._client.build_request("GET", url, headers=headers)
        ip = f"[{address}]" if ":" in address else address
        pinned = dict(headers)
        pinned["Host"] = url.netloc.decode("ascii")
        extensions = {"sni_hostname": checked.host} if url.scheme == "https" else None
        return self._client.build_request(
            "GET", url.copy_with(host=ip), headers=pinned, extensions=extensions
        )

    async def _send(self, checked: CheckedUrl, headers: dict[str, str]) -> httpx.Response:
        last: httpx.TransportError | None = None
        for address in checked.addresses[:_MAX_ADDRESSES]:
            try:
                return await self._client.send(
                    self._request(checked, address, headers), stream=True, follow_redirects=False
                )
            except httpx.ConnectError as exc:  # this address does not answer: try the next
                last = exc
        assert last is not None
        raise last

    async def _fetch_once(
        self, url: str, etag: str | None, last_modified: str | None, accept: str, limit: int
    ) -> FetchResult:
        headers = {"User-Agent": self._cfg.user_agent, "Accept": accept}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        current: str | httpx.URL = url
        for _hop in range(self._cfg.max_redirects + 1):
            try:
                checked = await self._guard.check(current)
            except SsrfBlocked as exc:
                raise FetchError("blocked", str(exc), retryable=False) from exc
            try:
                resp = await self._send(checked, headers)
                try:
                    if resp.status_code in _REDIRECTS:
                        location = resp.headers.get("location")
                        if not location:
                            raise FetchError(
                                "http_status", "redirect without location", False, resp.status_code
                            )
                        current = checked.url.join(location)
                        continue
                    return await self._read(str(checked.url), resp, limit)
                finally:
                    await resp.aclose()
            except httpx.TimeoutException as exc:
                raise FetchError("timeout", type(exc).__name__, retryable=True) from exc
            except httpx.InvalidURL as exc:
                raise FetchError("blocked", f"malformed url: {exc}", retryable=False) from exc
            except httpx.TransportError as exc:
                raise FetchError("connect", type(exc).__name__, retryable=True) from exc
        raise FetchError("redirects", f"more than {self._cfg.max_redirects} redirects", False)

    async def _read(self, url: str, resp: httpx.Response, limit: int) -> FetchResult:
        status = resp.status_code

        def result(body: bytes, not_modified: bool = False) -> FetchResult:
            return FetchResult(
                url=url,
                status=status,
                body=body,
                content_type=resp.headers.get("content-type"),
                etag=resp.headers.get("etag"),
                last_modified=resp.headers.get("last-modified"),
                not_modified=not_modified,
                headers={k: resp.headers[k] for k in _KEEP_HEADERS if k in resp.headers},
            )

        if status == 304:
            return result(b"", not_modified=True)
        if status == 429 or status >= 500:
            raise FetchError(
                "http_status",
                f"HTTP {status}",
                True,
                status,
                _retry_after(resp.headers.get("retry-after")),
            )
        if status >= 400:
            raise FetchError("http_status", f"HTTP {status}", False, status)
        encoding = resp.headers.get("content-encoding")
        declared = resp.headers.get("content-length")
        if not encoding and declared and declared.isdigit() and int(declared) > limit:
            raise FetchError("too_large", f"content-length {declared} > {limit}", False, status)
        decoder = _Decoder(encoding, limit, status)
        async for chunk in resp.aiter_raw():
            decoder.feed(chunk)
        return result(decoder.finish())
