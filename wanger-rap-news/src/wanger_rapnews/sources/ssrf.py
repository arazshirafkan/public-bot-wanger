# Based on wanger-news/src/wanger_news/adapters/http/ssrf.py (docs/DECISIONS.md D-01, D-17).
# Differences: the URL is parsed by httpx (the same parser the request uses, so the check and
# the request cannot disagree), ``check`` returns the checked addresses for IP pinning, IPv6
# forms that embed an IPv4 address (NAT64, IPv4-compatible) are checked by that address, and
# single-label host names are refused.
"""SSRF guard: every outbound URL (and every redirect hop) must point at a public address."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

import httpx

_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa", ".lan", ".intranet")
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


class Resolver(Protocol):
    async def resolve(self, host: str, port: int) -> list[str]: ...


class SystemResolver:
    async def resolve(self, host: str, port: int) -> list[str]:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return sorted({str(info[4][0]) for info in infos})


class StaticResolver:
    """For tests: a fixed host → addresses map (no network)."""

    def __init__(self, table: dict[str, list[str]], default: list[str] | None = None) -> None:
        self._table = table
        self._default = default
        self.calls: list[str] = []

    async def resolve(self, host: str, port: int) -> list[str]:
        self.calls.append(host)
        if host in self._table:
            return self._table[host]
        if self._default is not None:
            return self._default
        raise OSError(f"cannot resolve {host}")


class SsrfBlocked(Exception):
    pass


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if any(ip in net for net in _NAT64) or (ip in _IPV4_COMPATIBLE and int(ip) > 1):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]
    return None


def is_public_address(address: str) -> bool:
    try:
        ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(
            address.split("%", 1)[0]
        )
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(ip)
        if embedded is not None and not (embedded.is_global and not embedded.is_multicast):
            return False
    return ip.is_global and not ip.is_multicast


@dataclass(frozen=True, slots=True)
class CheckedUrl:
    """A URL that passed the guard: connect only to ``addresses`` (IP pinning, D-17)."""

    url: httpx.URL
    host: str  # ASCII (IDNA) host name, as sent in ``Host`` and TLS SNI
    port: int
    addresses: tuple[str, ...]  # all public; IPv4 first
    literal: bool  # the URL names an IP address itself


def _ipv4_first(addresses: Iterable[str]) -> tuple[str, ...]:
    def key(address: str) -> tuple[int, str]:
        return (4 if ":" in address else 0, address)

    return tuple(sorted(dict.fromkeys(addresses), key=key))


class UrlGuard:
    def __init__(self, resolver: Resolver, allowed_ports: Iterable[int]) -> None:
        self._resolver = resolver
        self._ports = frozenset(allowed_ports)

    async def check(self, url: str | httpx.URL) -> CheckedUrl:
        try:
            parsed = httpx.URL(url)
            port = parsed.port
            host = parsed.raw_host.decode("ascii").lower().rstrip(".")
        except (httpx.InvalidURL, UnicodeError, ValueError, TypeError) as exc:
            raise SsrfBlocked(f"malformed url: {exc}") from exc
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise SsrfBlocked(f"scheme not allowed: {scheme or '-'}")
        if parsed.userinfo:
            raise SsrfBlocked("credentials in url")
        if not host:
            raise SsrfBlocked("no host")
        port = port or (443 if scheme == "https" else 80)
        if port not in self._ports:
            raise SsrfBlocked(f"port not allowed: {port}")
        try:
            ipaddress.ip_address(host)
            literal, addresses = True, [host]
        except ValueError:
            literal = False
            if host == "localhost" or host.endswith(_INTERNAL_SUFFIXES):
                raise SsrfBlocked(f"internal host: {host}") from None
            if "." not in host:
                raise SsrfBlocked(f"not a public host name: {host}") from None
            try:
                addresses = await self._resolver.resolve(host, port)
            except OSError as exc:
                raise SsrfBlocked(f"cannot resolve {host}: {exc}") from exc
        if not addresses:
            raise SsrfBlocked(f"no address for {host}")
        if any(not is_public_address(a) for a in addresses):
            raise SsrfBlocked(f"{host} resolves to a non-public address")
        return CheckedUrl(
            url=parsed.copy_with(fragment=None),
            host=host,
            port=port,
            addresses=_ipv4_first(a.split("%", 1)[0] for a in addresses),
            literal=literal,
        )


#: a host name after IDNA encoding (``raw_host``): letters, digits, dots, hyphens, underscores
_HOSTNAME = re.compile(r"[a-z0-9_.-]+")


def precheck(url: str, allowed_ports: Iterable[int]) -> str | None:
    """Why ``url`` can never pass the guard, without asking DNS (None: it may pass): for an
    admin's ``/addsource`` and ``/publish``, so an internal address is refused at once with a
    clear answer. ``UrlGuard.check`` still decides at fetch time, every redirect hop included.
    The reasons: malformed, scheme, credentials, host, port, internal."""
    try:
        parsed = httpx.URL(url)
        port = parsed.port
        host = parsed.raw_host.decode("ascii").lower().rstrip(".")
    except (httpx.InvalidURL, UnicodeError, ValueError, TypeError):
        return "malformed"
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return "scheme"
    if parsed.userinfo:
        return "credentials"
    if not host:
        return "host"
    if (port or (443 if scheme == "https" else 80)) not in frozenset(allowed_ports):
        return "port"
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not _HOSTNAME.fullmatch(host):
            return "malformed"  # a space or another character no host name has
        if host == "localhost" or host.endswith(_INTERNAL_SUFFIXES) or "." not in host:
            return "internal"
        return None
    return None if is_public_address(host) else "internal"
