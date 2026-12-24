"""Release intelligence (spec §11 Phase 4: artist, title, type, release_date, label, producer,
featured_artists, platforms, official_url; docs/DECISIONS.md D-40). Pure.

Every item that names a work and says something about its release adds one piece of evidence
(its verbatim details, D-32). Each field then gets a status with the same rules as a claim
(``processing/claims.verdict``): «رسمی» from an official source, «تأییدشده» from two
independent origins, «گزارش» from one, «شایعه» when only hedged, ⚠️ when two origins give
different dates. A field is written into the work's columns only when it is official or
confirmed (golden rules 9, 11: a reported date stays «گزارش», shown with its sources); the rest
stays in ``facts`` with its status.

Dates are read only when the text writes a full date (day, month and year) — ISO, ``20.12.2026``,
«۲۰ آذر ۱۴۰۵» (the Persian calendar, converted), "December 20, 2026", «20 декабря 2026». A
date without a year («جمعه»، «۲۰ آذر») is kept as written and never completed by guessing.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from wanger_rapnews.config.models import IntelligenceConfig
from wanger_rapnews.enums import ClaimSlot, ReleaseStatus, Reliability, Stance, Verification
from wanger_rapnews.processing.claims import Proof, value_key, verdict
from wanger_rapnews.processing.independence import Report, origin_index, origins

#: the fields of a work's release and how their values are compared
LIST_FIELDS = ("featured", "producers", "platforms")
ESTABLISHED = (Verification.OFFICIAL.value, Verification.CONFIRMED.value)

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_JALALI = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)
_ENGLISH = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_RUSSIAN = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
_ISO = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_SLASHED = re.compile(r"\b(\d{4})/(\d{1,2})/(\d{1,2})\b")
_DOTTED = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")
_DAY_MONTH_YEAR = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?\s+([^\W\d_]+)\s+(\d{4})")
_MONTH_DAY_YEAR = re.compile(r"([a-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})")


def jalali_to_gregorian(jy: int, jm: int, jd: int) -> date:
    """The Persian (Solar Hijri) calendar's date as a Gregorian date (the arithmetic algorithm;
    exact for the years news uses)."""
    jy += 1595
    days = -355668 + 365 * jy + (jy // 33) * 8 + ((jy % 33) + 3) // 4 + jd
    days += (jm - 1) * 31 if jm < 7 else (jm - 7) * 30 + 186
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    leap = (gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0
    months = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    gd = days + 1
    gm = 0
    while gm < 12 and gd > months[gm]:
        gd -= months[gm]
        gm += 1
    return date(gy, gm + 1, gd)


def _safe(year: int, month: int, day: int, *, jalali: bool = False) -> date | None:
    try:
        if jalali:
            if not (1 <= month <= 12 and 1 <= day <= (31 if month <= 6 else 30)):
                return None
            return jalali_to_gregorian(year, month, day)
        return date(year, month, day)
    except ValueError:
        return None


def _month(word: str) -> tuple[int, bool] | None:
    """(month number, Persian calendar) of a month's name."""
    word = word.lower().replace("\u200c", "")
    if word in _JALALI:
        return _JALALI.index(word) + 1, True
    for names in (_ENGLISH, _RUSSIAN):
        for i, name in enumerate(names):
            if word == name or (len(word) >= 3 and names is _ENGLISH and name.startswith(word)):
                return i + 1, False
    return None


def parse_date(text: str | None) -> date | None:
    """A full date written in ``text`` (None when there is none or it lacks a year)."""
    if not text:
        return None
    value = text.translate(_DIGITS).lower()
    if m := _ISO.search(value):
        return _safe(int(m[1]), int(m[2]), int(m[3]))
    if m := _SLASHED.search(value):
        year = int(m[1])
        return _safe(year, int(m[2]), int(m[3]), jalali=1300 <= year < 1500)
    if m := _DOTTED.search(value):
        return _safe(int(m[3]), int(m[2]), int(m[1]))
    for m in _DAY_MONTH_YEAR.finditer(value):
        found = _month(m[2])
        if found is not None:
            month, jalali = found
            return _safe(int(m[3]), month, int(m[1]), jalali=jalali)
    for m in _MONTH_DAY_YEAR.finditer(value):
        found = _month(m[1])
        if found is not None and not found[1]:
            return _safe(int(m[3]), found[0], int(m[2]))
    return None


def platform_of_url(url: str, hosts: Mapping[str, str]) -> str | None:
    """The platform a link points to (its host or a parent domain of it)."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return None
    if host.startswith("www."):
        host = host[4:]
    while host:
        if host in hosts:
            return hosts[host]
        _, _, host = host.partition(".")
        if "." not in host:
            return hosts.get(host)
    return None


def platform_name(name: str, names: Mapping[str, str]) -> str:
    """A platform as the text wrote it → its usual name (unknown names are kept as written)."""
    key = " ".join(name.lower().replace("\u200c", " ").split())
    return names.get(key, name.strip())


@dataclass(frozen=True, slots=True)
class FieldVerdict:
    value: str
    status: Verification
    origins: int
    sources: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "status": self.status.value,
            "origins": self.origins,
            "sources": list(self.sources),
        }


@dataclass(frozen=True, slots=True)
class ReleaseView:
    """A work's release, each field with its status (D-40)."""

    status: ReleaseStatus
    #: field → its versions (most origins first); ``release_date`` may be ⚠️
    fields: dict[str, list[FieldVerdict]] = field(default_factory=dict)
    release_date: date | None = None
    featured: list[str] = field(default_factory=list)
    producers: list[str] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    label: str | None = None
    official_url: str | None = None

    def facts(self) -> dict[str, Any]:
        return {name: [v.to_dict() for v in versions] for name, versions in self.fields.items()}


def _verdicts(
    slot: ClaimSlot,
    found: Sequence[tuple[int, str, dict[str, Any]]],
    cfg: IntelligenceConfig,
) -> list[FieldVerdict]:
    """``found``: (origin, value, evidence) for one field. One verdict per distinct value; dates
    of different days written alike are ⚠️ for both (``claims.verdict``)."""
    by_key: dict[str, list[tuple[int, str, dict[str, Any]]]] = {}
    for origin, value, ev in found:
        key = value_key(value)
        if key:
            by_key.setdefault(key, []).append((origin, value, ev))
    if not by_key:
        return []
    proofs = [
        Proof(
            member_id=int(ev.get("member") or 0),
            origin=origin,
            reliability=Reliability(ev.get("reliability") or Reliability.LOW.value),
            stance=Stance.SUPPORTS,
            value_key=value_key(value),
            hedged=bool(ev.get("hedged")),
        )
        for origin, value, ev in found
    ]
    together = verdict(slot, proofs, cfg)
    out: list[FieldVerdict] = []
    for items in by_key.values():
        alone = verdict(
            slot,
            [p for p in proofs if p.value_key == value_key(items[0][1])],
            cfg,
        )
        status = (
            Verification.CONFLICTING
            if together.status is Verification.CONFLICTING
            else alone.status
        )
        sources = tuple(sorted({str(ev.get("source") or "-") for _, _, ev in items}))
        out.append(FieldVerdict(items[0][1], status, alone.origins, sources))
    out.sort(key=lambda v: (-v.origins, v.value))
    return out


def _origins(entries: Sequence[dict[str, Any]], max_distance: int) -> list[int]:
    """Each entry's independent origin (D-35, ``processing/independence.py``): the same channel
    or site, a forward of it, or a SimHash copy of another entry's text is one origin."""
    reports = []
    for n, ev in enumerate(entries):
        simhash = ev.get("simhash")
        forwarded = ev.get("forwarded_from")
        reports.append(
            Report(
                member_id=n,  # the entry's position: unique even without a member id
                source_key=str(ev.get("source_key") or ev.get("origin") or f"entry:{n}"),
                reliability=Reliability(ev.get("reliability") or Reliability.LOW.value),
                simhash=simhash if isinstance(simhash, int) else None,
                forwarded_from=forwarded if isinstance(forwarded, int) else None,
            )
        )
    groups = origins(reports, max_distance)
    return [(origin_index(n, groups) or 0) + 1 for n in range(len(entries))]


def consolidate(
    evidence: Iterable[dict[str, Any]],
    cfg: IntelligenceConfig,
) -> ReleaseView:
    """All the evidence of one work → its release view. An evidence entry: ``member``,
    ``source_key``, ``forwarded_from`` and ``simhash`` (for its origin), ``source``,
    ``reliability``, ``hedged``, and the details it gave (``status``, ``release_date``,
    ``featured``, ``producers``, ``label``, ``platforms``, ``urls``)."""
    entries = list(evidence)
    origin_ids = _origins(entries, cfg.syndication_max_distance)

    def found(name: str) -> list[tuple[int, str, dict[str, Any]]]:
        out: list[tuple[int, str, dict[str, Any]]] = []
        for n, ev in enumerate(entries):
            origin = origin_ids[n]
            raw = ev.get(name)
            values = raw if isinstance(raw, list) else [raw]
            for v in values:
                if not isinstance(v, str) or not v.strip():
                    continue
                if name == "release_date":  # one day however it is written (Jalali included)
                    day = parse_date(v)
                    v = day.isoformat() if day is not None else v
                out.append((origin, str(v), ev))
        return out

    fields: dict[str, list[FieldVerdict]] = {}
    for name, slot in (
        ("status", ClaimSlot.HAPPENED),
        ("release_date", ClaimSlot.DATE),
        ("label", ClaimSlot.TITLE),
        *((n, ClaimSlot.TITLE) for n in LIST_FIELDS),
    ):
        versions = _verdicts(slot, found(name), cfg)
        if versions:
            fields[name] = versions

    def established(name: str) -> list[str]:
        return [v.value for v in fields.get(name, []) if v.status.value in ESTABLISHED]

    status = ReleaseStatus.UNCONFIRMED
    said = established("status")
    if ReleaseStatus.RELEASED.value in said:
        status = ReleaseStatus.RELEASED
    elif ReleaseStatus.ANNOUNCED.value in said:
        status = ReleaseStatus.ANNOUNCED
    dates = established("release_date")
    labels = established("label")
    official_url = next(
        (
            str(url)
            for ev in entries
            if ev.get("reliability") == Reliability.OFFICIAL.value and not ev.get("hedged")
            for url in ev.get("urls") or []
        ),
        None,
    )
    return ReleaseView(
        status=status,
        fields=fields,
        release_date=parse_date(dates[0]) if len(dates) == 1 else None,
        featured=established("featured"),
        producers=established("producers"),
        platforms=established("platforms"),
        label=labels[0] if len(labels) == 1 else None,
        official_url=official_url,
    )
