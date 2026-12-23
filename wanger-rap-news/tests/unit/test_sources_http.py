"""Phase 2 HTTP for public sources: SSRF guard with IP pinning, the fetcher (no network: httpx
MockTransport and a static resolver), robots.txt (RFC 9309)."""

from __future__ import annotations

import gzip
import zlib
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from wanger_rapnews.config.models import HttpConfig
from wanger_rapnews.sources.fetcher import FetchError, SafeFetcher
from wanger_rapnews.sources.robots import RobotsChecker, parse_robots
from wanger_rapnews.sources.ssrf import (
    SsrfBlocked,
    StaticResolver,
    UrlGuard,
    is_public_address,
)

PUBLIC = "93.184.216.34"
PUBLIC2 = "93.184.216.35"


def guard(table: dict[str, list[str]] | None = None) -> UrlGuard:
    return UrlGuard(StaticResolver(table or {"news.example": [PUBLIC]}), [80, 443])


async def no_sleep(_: float) -> None:
    return None


def resp(status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> httpx.Response:
    """A streamed response, as the network gives it (``content=`` would be read at once)."""
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))


def fetcher(
    handler: object, table: dict[str, list[str]] | None = None, **cfg: object
) -> SafeFetcher:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    return SafeFetcher(client, guard(table), HttpConfig(**cfg), sleep=no_sleep, rng=lambda: 0.0)  # type: ignore[arg-type]


# ------------------------------------------------------------------ SSRF guard


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",  # cloud metadata
        "100.64.0.1",  # carrier-grade NAT
        "0.0.0.0",
        "::1",
        "fd00::1",
        "fe80::1%eth0",
        "::ffff:10.0.0.1",  # IPv4-mapped
        "::a00:1",  # IPv4-compatible (deprecated) → 10.0.0.1
        "64:ff9b::a00:1",  # NAT64 → 10.0.0.1
        "2002:a00:1::",  # 6to4 → 10.0.0.1
        "224.0.0.1",  # multicast
        "not-an-ip",
    ],
)
def test_non_public_addresses(address: str) -> None:
    assert not is_public_address(address)


@pytest.mark.parametrize("address", [PUBLIC, "2606:4700::6810:84e5", "64:ff9b::5db8:d822"])
def test_public_addresses(address: str) -> None:
    assert is_public_address(address)


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("file:///etc/passwd", "scheme"),
        ("ftp://news.example/feed", "scheme"),
        ("http://user:pw@news.example/feed", "credentials"),
        ("http://news.example:8080/feed", "port"),
        ("http://localhost/feed", "internal"),
        ("http://metadata.google.internal/computeMetadata/v1/", "internal"),
        ("http://printer.local/", "internal"),
        ("http://intranet/", "not a public host"),
        ("http://127.0.0.1/", "non-public"),
        ("http://[::1]/", "non-public"),
        ("http://169.254.169.254/latest/meta-data/", "non-public"),
        ("http://unknown.example/", "cannot resolve"),
    ],
)
async def test_guard_blocks(url: str, why: str) -> None:
    with pytest.raises(SsrfBlocked, match=why):
        await guard().check(url)


async def test_guard_blocks_a_name_with_any_private_address() -> None:
    g = guard({"mixed.example": [PUBLIC, "10.1.2.3"]})
    with pytest.raises(SsrfBlocked, match="non-public"):
        await g.check("https://mixed.example/feed")


async def test_guard_returns_checked_addresses_ipv4_first() -> None:
    g = guard({"news.example": ["2606:4700::6810:84e5", PUBLIC]})
    checked = await g.check("https://NEWS.example./feed#top")
    assert checked.host == "news.example"
    assert checked.addresses == (PUBLIC, "2606:4700::6810:84e5")
    assert checked.port == 443
    assert not checked.literal
    assert checked.url.fragment == ""


async def test_guard_idn_host_is_checked_in_ascii() -> None:
    g = guard({"xn--bcher-kva.example": [PUBLIC]})
    checked = await g.check("https://bücher.example/feed")
    assert checked.host == "xn--bcher-kva.example"


# ------------------------------------------------------------------ fetcher


async def test_fetch_connects_to_the_checked_address_with_host_and_sni() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return resp(200, b"<rss/>", {"etag": '"v1"'})

    result = await fetcher(handler).fetch("https://news.example/feed?x=1")
    request = seen[0]
    assert request.url.host == PUBLIC  # pinned: DNS is not asked again
    assert request.headers["host"] == "news.example"
    assert request.extensions["sni_hostname"] == "news.example"  # TLS checks the real name
    assert request.headers["user-agent"].startswith("WangerRapNewsBot/")
    assert result.url == "https://news.example/feed?x=1"
    assert result.body == b"<rss/>"
    assert result.etag == '"v1"'


async def test_fetch_plain_http_pins_without_sni() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return resp(200, b"ok")

    await fetcher(handler).fetch("http://news.example/feed")
    assert seen[0].url.host == PUBLIC
    assert "sni_hostname" not in seen[0].extensions


async def test_fetch_tries_the_next_address_when_one_does_not_answer() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == PUBLIC:
            raise httpx.ConnectError("no route", request=request)
        return resp(200, b"ok")

    f = fetcher(handler, {"news.example": [PUBLIC, PUBLIC2]})
    result = await f.fetch("https://news.example/feed", retries=0)
    assert result.body == b"ok"
    assert hosts == [PUBLIC, PUBLIC2]


async def test_every_redirect_hop_is_checked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return resp(302, headers={"location": "http://169.254.169.254/latest/"})

    with pytest.raises(FetchError) as info:
        await fetcher(handler).fetch("https://news.example/feed")
    assert info.value.kind == "blocked"


async def test_redirect_to_a_name_resolving_privately_is_blocked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "news.example":
            return resp(301, headers={"location": "https://evil.example/x"})
        return resp(200, b"secret")

    table = {"news.example": [PUBLIC], "evil.example": ["192.168.0.10"]}
    with pytest.raises(FetchError) as info:
        await fetcher(handler, table).fetch("https://news.example/feed")
    assert info.value.kind == "blocked"


async def test_redirects_are_followed_and_limited() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        n = int(request.url.path.strip("/") or 0)
        return httpx.Response(302, headers={"location": f"/{n + 1}"})

    with pytest.raises(FetchError) as info:
        await fetcher(handler, max_redirects=3).fetch("https://news.example/0")
    assert info.value.kind == "redirects"

    def ok_after_one(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return resp(301, headers={"location": "/new"})
        return resp(200, b"moved")

    result = await fetcher(ok_after_one).fetch("https://news.example/old")
    assert result.url == "https://news.example/new"
    assert result.body == b"moved"


async def test_size_limit_on_declared_and_streamed_bodies() -> None:
    big = b"x" * 20_000

    def declared(request: httpx.Request) -> httpx.Response:
        return resp(200, big, {"content-length": str(len(big))})

    def streamed(request: httpx.Request) -> httpx.Response:
        return resp(200, big)  # no content-length: stopped while reading

    for handler in (declared, streamed):
        with pytest.raises(FetchError) as info:
            await fetcher(handler, max_response_bytes=10_000).fetch("https://news.example/f")
        assert info.value.kind == "too_large"


async def test_gzip_bomb_stops_at_the_limit() -> None:
    bomb = gzip.compress(b"\0" * 5_000_000)  # ~5 KB on the wire, 5 MB decoded
    assert len(bomb) < 10_000

    def handler(request: httpx.Request) -> httpx.Response:
        return resp(200, bomb, {"content-encoding": "gzip"})

    with pytest.raises(FetchError) as info:
        await fetcher(handler, max_response_bytes=100_000).fetch("https://news.example/f")
    assert info.value.kind == "too_large"


async def test_gzip_and_deflate_are_decoded() -> None:
    text = "سلام رپ فارسی".encode() * 50

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/gz":
            return resp(200, gzip.compress(text), {"content-encoding": "gzip"})
        if request.url.path == "/zlib":
            return resp(200, zlib.compress(text), {"content-encoding": "deflate"})
        raw = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        body = raw.compress(text) + raw.flush()
        return resp(200, body, {"content-encoding": "deflate"})

    f = fetcher(handler)
    for path in ("/gz", "/zlib", "/raw"):
        assert (await f.fetch(f"https://news.example{path}")).body == text


async def test_unknown_encoding_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return resp(200, b"??", {"content-encoding": "br"})

    with pytest.raises(FetchError) as info:
        await fetcher(handler).fetch("https://news.example/f")
    assert info.value.kind == "encoding"


async def test_retry_on_5xx_then_success_and_no_retry_on_404() -> None:
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return resp(503 if calls["n"] == 1 else 200, b"ok")

    result = await fetcher(flaky, retries=2).fetch("https://news.example/f")
    assert result.attempts == 2

    def missing(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return resp(404)

    calls["n"] = 0
    with pytest.raises(FetchError) as info:
        await fetcher(missing, retries=2).fetch("https://news.example/f")
    assert info.value.status == 404
    assert calls["n"] == 1


async def test_conditional_get_and_304() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["if-none-match"] == '"v1"'
        assert request.headers["if-modified-since"] == "Mon, 01 Dec 2026 10:00:00 GMT"
        return resp(304)

    result = await fetcher(handler).fetch(
        "https://news.example/f", etag='"v1"', last_modified="Mon, 01 Dec 2026 10:00:00 GMT"
    )
    assert result.not_modified
    assert result.body == b""


def test_client_settings() -> None:
    client = SafeFetcher.client(HttpConfig())
    try:
        assert client.follow_redirects is False
        assert client.trust_env is False  # no proxy from the environment
        assert client.headers["accept-encoding"] == "gzip, deflate"
    finally:
        import asyncio

        asyncio.run(client.aclose())


# ------------------------------------------------------------------ robots.txt (RFC 9309)


def test_longest_match_wins_and_allow_wins_a_tie() -> None:
    rules = parse_robots("User-agent: *\nAllow: /\nDisallow: /private\n", "WangerRapNewsBot")
    assert rules.allows("/news/1")
    assert not rules.allows("/private/x")  # urllib.robotparser would allow this
    tie = parse_robots("User-agent: *\nDisallow: /a\nAllow: /a\n", "WangerRapNewsBot")
    assert tie.allows("/a")


def test_wildcards_and_end_anchor() -> None:
    rules = parse_robots(
        "User-agent: *\nDisallow: /*.php$\nDisallow: /search*q=\nAllow: /feed\n",
        "WangerRapNewsBot",
    )
    assert not rules.allows("/index.php")
    assert rules.allows("/index.php?x=1")  # $ anchors the end
    assert not rules.allows("/search?page=2&q=rap")
    assert rules.allows("/feed")


def test_our_group_wins_over_star_and_groups_merge() -> None:
    text = (
        "User-agent: *\nDisallow: /\n\n"
        "User-agent: wangerrapnewsbot\nDisallow: /drafts\n\n"
        "User-agent: Googlebot\nDisallow: /feed\n\n"
        "User-agent: WangerRapNewsBot\nCrawl-delay: 5\nDisallow: /tmp\n"
    )
    rules = parse_robots(text, "WangerRapNewsBot")
    assert rules.allows("/feed")  # our own groups only; '*' does not apply
    assert not rules.allows("/drafts/1")
    assert not rules.allows("/tmp/x")
    assert rules.crawl_delay == 5


def test_star_group_disallow_all_and_empty_disallow() -> None:
    assert not parse_robots("User-agent: *\nDisallow: /\n", "WangerRapNewsBot").allows("/feed")
    assert parse_robots("User-agent: *\nDisallow:\n", "WangerRapNewsBot").allows("/feed")
    assert parse_robots("", "WangerRapNewsBot").allows("/anything")
    # robots.txt itself is always allowed
    assert parse_robots("User-agent: *\nDisallow: /\n", "X").allows("/robots.txt")


def test_percent_encoding_and_non_ascii_paths() -> None:
    rules = parse_robots("User-agent: *\nDisallow: /اخبار\n", "WangerRapNewsBot")
    assert not rules.allows("/%D8%A7%D8%AE%D8%A8%D8%A7%D8%B1/1")
    assert not rules.allows("/اخبار/1")


async def test_robots_checker_status_rules_and_cache() -> None:
    calls: list[str] = []
    status = {"code": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if status["code"] != 200:
            return resp(status["code"])
        return resp(200, b"User-agent: *\nDisallow: /private\nCrawl-delay: 3\n")

    now = {"t": datetime(2026, 12, 21, tzinfo=UTC)}
    checker = RobotsChecker(fetcher(handler), "WangerRapNewsBot", lambda: now["t"], 24)
    allowed = await checker.check("https://news.example/feed")
    assert allowed.allowed and allowed.crawl_delay == 3
    assert not (await checker.check("https://news.example/private/1")).allowed
    assert calls == ["/robots.txt"]  # one fetch per host while cached

    status["code"] = 404
    now["t"] += timedelta(hours=25)
    decision = await checker.check("https://news.example/private/1")
    assert decision.allowed and "no robots.txt" in decision.reason  # 4xx → no restrictions

    status["code"] = 503
    now["t"] += timedelta(hours=25)
    decision = await checker.check("https://news.example/feed")
    assert not decision.allowed and "unreachable" in decision.reason  # 5xx → disallow all
    calls.clear()
    now["t"] += timedelta(minutes=61)  # unreachable is asked again within the hour
    status["code"] = 200
    assert (await checker.check("https://news.example/feed")).allowed
    assert calls == ["/robots.txt"]
