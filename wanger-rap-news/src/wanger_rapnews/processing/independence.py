"""Which items of an event are independent (spec §11 multi-source verification; D-35)? Pure.
Adapted from Wanger News' ``domain/independence.py`` (copied, not imported: D-01).

Five pages running the same text are ONE source. Two items are the same origin when:
- they come from the same source (``chat:<id>`` for a channel, ``site:<host>`` for a site: two
  feeds of one site are one origin);
- one is a forward of the other's channel, or both forward the same channel;
- their texts are nearly the same (SimHash within ``syndication_max_distance`` bits): a copied
  or syndicated text says nothing new about whether it is true.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from wanger_rapnews.enums import Reliability

#: strongest first (a reliability "rank" for comparisons)
RELIABILITY_ORDER = (Reliability.OFFICIAL, Reliability.HIGH, Reliability.MEDIUM, Reliability.LOW)


def rank(reliability: Reliability | str) -> int:
    """0 = official … 3 = low (lower is stronger)."""
    return RELIABILITY_ORDER.index(Reliability(reliability))


@dataclass(frozen=True, slots=True)
class Report:
    member_id: int
    source_key: str
    reliability: Reliability
    simhash: int | None = None
    #: a forwarded channel post: the chat it was forwarded from
    forwarded_from: int | None = None


@dataclass(slots=True)
class Origin:
    reports: list[Report] = field(default_factory=list)

    @property
    def best(self) -> Report:
        """The most reliable report speaks for the origin."""
        return min(self.reports, key=lambda r: (rank(r.reliability), r.member_id))

    @property
    def reliability(self) -> Reliability:
        return self.best.reliability

    @property
    def member_ids(self) -> list[int]:
        return sorted(r.member_id for r in self.reports)


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & 0xFFFFFFFFFFFFFFFF).count("1")


def origins(reports: Sequence[Report], syndication_max_distance: int) -> list[Origin]:
    """Group reports into independent origins (union-find), most reliable origin first."""
    parent = list(range(len(reports)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        parent[find(i)] = find(j)

    for i, a in enumerate(reports):
        for j in range(i + 1, len(reports)):
            b = reports[j]
            same = (
                a.source_key == b.source_key
                or (a.forwarded_from is not None and a.forwarded_from == b.forwarded_from)
                or (a.forwarded_from is not None and f"chat:{a.forwarded_from}" == b.source_key)
                or (b.forwarded_from is not None and f"chat:{b.forwarded_from}" == a.source_key)
                or (
                    a.simhash is not None
                    and b.simhash is not None
                    and hamming(a.simhash, b.simhash) <= syndication_max_distance
                )
            )
            if same:
                union(i, j)
    groups: dict[int, Origin] = {}
    for i, report in enumerate(reports):
        groups.setdefault(find(i), Origin()).reports.append(report)
    return sorted(groups.values(), key=lambda o: (rank(o.reliability), o.best.member_id))


def origin_index(member_id: int, groups: Sequence[Origin]) -> int | None:
    for n, origin in enumerate(groups):
        if member_id in origin.member_ids:
            return n
    return None
