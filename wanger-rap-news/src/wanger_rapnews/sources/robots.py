# Based on wanger-news/src/wanger_news/adapters/http/robots.py (docs/DECISIONS.md D-01, D-17).
# Difference: an RFC 9309 matcher of its own instead of urllib.robotparser, which does not
# support the ``*`` and ``$`` wildcards and lets the FIRST matching rule win (RFC 9309: the
# longest match wins, Allow on a tie) — so "Allow: /" before "Disallow: /private" would let it
# read /private. Also: Crawl-delay is read, and decisions are cached for a set time.
"""robots.txt (RFC 9309): checked before every fetch of a public source."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit, urlunsplit

from wanger_rapnews.sources.fetcher import FetchError, SafeFetcher

#: RFC 9309 §2.5: a crawler must parse at least 500 KiB
MAX_ROBOTS_BYTES = 512 * 1024
_TOKEN = re.compile(r"[A-Za-z_-]+")
_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")
#: printable ASCII stays; everything else (non-ASCII, spaces, controls) is percent-encoded
_SAFE = "".join(chr(c) for c in range(0x21, 0x7F) if chr(c) != "%")


def _encode(path: str) -> str:
    return _ESCAPE.sub(lambda m: m.group(0).upper(), quote(path, safe=_SAFE + "%"))


@dataclass(frozen=True, slots=True)
class Rule:
    allow: bool
    pattern: str
    regex: re.Pattern[str]

    @staticmethod
    def make(allow: bool, raw: str) -> Rule:
        pattern = _encode(raw)
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        regex = ".*".join(re.escape(part) for part in body.split("*"))
        return Rule(allow, pattern, re.compile(regex + ("$" if anchored else ""), re.DOTALL))


@dataclass(slots=True)
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    crawl_delay: float | None = None


@dataclass(frozen=True, slots=True)
class RobotsRules:
    """The rules of the groups that apply to one product token."""

    rules: tuple[Rule, ...]
    crawl_delay: float | None

    def allows(self, path: str) -> bool:
        target = _encode(path or "/")
        if target == "/robots.txt":
            return True
        best: Rule | None = None
        for rule in self.rules:
            if not rule.regex.match(target):
                continue
            if (
                best is None
                or len(rule.pattern) > len(best.pattern)
                or (len(rule.pattern) == len(best.pattern) and rule.allow and not best.allow)
            ):
                best = rule
        return best is None or best.allow


def parse_robots(text: str, token: str) -> RobotsRules:
    """RFC 9309 §2.2: groups of user-agent lines and their rules; the groups naming ``token``
    (case-insensitive) are merged, else the ``*`` groups, else nothing applies."""
    groups: list[_Group] = []
    current: _Group | None = None
    in_rules = False
    for raw_line in text.lstrip("﻿").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key in ("user-agent", "useragent", "user agent"):
            if current is None or in_rules:
                current = _Group()
                groups.append(current)
                in_rules = False
            current.agents.append(value)
        elif key in ("allow", "disallow"):
            if current is None:
                continue  # a rule before any user-agent line belongs to no group
            in_rules = True
            if value:  # an empty Disallow allows everything: no rule
                current.rules.append(Rule.make(key == "allow", value))
        elif key == "crawl-delay":
            if current is None:
                continue
            in_rules = True
            try:
                delay = float(value)
            except ValueError:
                continue
            if delay >= 0:
                current.crawl_delay = delay
    wanted = token.lower()

    def names(group: _Group, agent: str) -> bool:
        for value in group.agents:
            match = _TOKEN.match(value)
            if match and match.group(0).lower() == agent:
                return True
        return False

    chosen = [g for g in groups if names(g, wanted)]
    if not chosen:
        chosen = [g for g in groups if any(a.strip() == "*" for a in g.agents)]
    rules = tuple(r for g in chosen for r in g.rules)
    delays = [g.crawl_delay for g in chosen if g.crawl_delay is not None]
    return RobotsRules(rules, max(delays) if delays else None)


@dataclass(frozen=True, slots=True)
class RobotsDecision:
    allowed: bool
    reason: str
    crawl_delay: float | None = None


@dataclass(slots=True)
class _Cached:
    rules: RobotsRules | None  # None: a decision for the whole host (no file / unreachable)
    decision: RobotsDecision | None
    expires: datetime


class RobotsChecker:
    """One robots.txt fetch per host per ``cache_hours`` (in memory); the per-source decision
    is also stored on the source row."""

    def __init__(
        self,
        fetcher: SafeFetcher,
        user_agent_token: str,
        now: Callable[[], datetime],
        cache_hours: float,
    ) -> None:
        self._fetcher = fetcher
        self._token = user_agent_token
        self._now = now
        self._ttl = timedelta(hours=cache_hours)
        self._cache: dict[str, _Cached] = {}

    @staticmethod
    def robots_url(url: str) -> str:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))

    async def check(self, url: str) -> RobotsDecision:
        robots_url = self.robots_url(url)
        cached = self._cache.get(robots_url)
        now = self._now()
        if cached is None or cached.expires <= now:
            cached = await self._load(robots_url, now)
            self._cache[robots_url] = cached
        if cached.decision is not None:
            return cached.decision
        assert cached.rules is not None
        parts = urlsplit(url)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if cached.rules.allows(path):
            return RobotsDecision(True, "allowed", cached.rules.crawl_delay)
        return RobotsDecision(False, "disallowed by robots.txt", cached.rules.crawl_delay)

    async def _load(self, robots_url: str, now: datetime) -> _Cached:
        expires = now + self._ttl
        try:
            result = await self._fetcher.fetch(
                robots_url, accept="text/plain, */*", retries=0, max_bytes=MAX_ROBOTS_BYTES
            )
        except FetchError as exc:
            if exc.kind == "too_large":
                # §2.5: only the first 500 KiB must be parsed; a bigger file is not readable
                # here, so the safe answer is "not allowed" until it is fixed.
                return _Cached(None, RobotsDecision(False, "robots.txt too large"), expires)
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                # §2.3.1.3: robots.txt "unavailable" → no restrictions.
                return _Cached(None, RobotsDecision(True, f"no robots.txt ({exc.status})"), expires)
            # §2.3.1.4: "unreachable" (5xx, network) → assume complete disallow for now, and
            # ask again sooner than a day.
            soon = now + min(self._ttl, timedelta(hours=1))
            return _Cached(
                None, RobotsDecision(False, f"robots.txt unreachable ({exc.kind})"), soon
            )
        text = result.body.decode("utf-8", errors="replace")
        return _Cached(parse_robots(text, self._token), None, expires)
