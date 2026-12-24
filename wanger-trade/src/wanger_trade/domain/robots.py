"""robots.txt by RFC 9309: the group of our own name (else ``*``), then the LONGEST matching rule;
on a tie Allow wins. (Python's RobotFileParser takes the first match, which misreads the common
"Disallow: /" followed by "Allow: /api/".) Pure."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit


@dataclass(frozen=True, slots=True)
class Robots:
    #: (user agents, [(allow, path pattern)])
    groups: tuple[tuple[tuple[str, ...], tuple[tuple[bool, str], ...]], ...]

    @classmethod
    def parse(cls, text: str) -> Robots:
        groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
        naming = False  # consecutive user-agent lines share one group
        for raw in text.lstrip("\ufeff").splitlines():
            key, colon, value = raw.split("#", 1)[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if not colon:
                continue
            if key == "user-agent":
                if not naming:
                    groups.append(([], []))
                groups[-1][0].append(value.lower())
                naming = True
            elif key in ("allow", "disallow"):
                naming = False
                if groups and value:  # an empty Disallow forbids nothing
                    groups[-1][1].append((key == "allow", value))
        return cls(tuple((tuple(agents), tuple(rules)) for agents, rules in groups))

    def allows(self, agent: str, url: str) -> bool:
        parts = urlsplit(url)
        path = _normal((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
        name = agent.split("/", 1)[0].lower()
        mine = [rules for agents, rules in self.groups if name in agents]
        rules = mine or [rules for agents, rules in self.groups if "*" in agents]
        best, allowed = -1, True
        for allow, pattern in (rule for group in rules for rule in group):
            if _matches(pattern, path) and (len(pattern), allow) > (best, allowed):
                best, allowed = len(pattern), allow
        return allowed


def _normal(path: str) -> str:
    return quote(unquote(path), safe="/?&=%*$:@!,;+~()'")


def _matches(pattern: str, path: str) -> bool:
    end = pattern.endswith("$")
    parts = _normal(pattern[:-1] if end else pattern).split("*")
    regex = ".*".join(map(re.escape, parts)) + ("$" if end else "")
    return re.match(regex, path) is not None
