"""Sports data (Phase 4, spec C2 Match / C7): matches and standings as the data provider states
them. Pure: parsing a provider's JSON, statuses, Persian result / fixtures / table text, and the
cross-check of a news report's score against the data (never a guess: no data → no check).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from wanger_sports.domain.text import normalize_for_match, to_persian_digits

#: spec C2 match statuses
SCHEDULED, LIVE, FINISHED, POSTPONED, CANCELLED, SUSPENDED = (
    "scheduled",
    "live",
    "finished",
    "postponed",
    "cancelled",
    "suspended",
)
#: football-data.org v4 statuses → ours
FD_STATUS = {
    "SCHEDULED": SCHEDULED,
    "TIMED": SCHEDULED,
    "IN_PLAY": LIVE,
    "PAUSED": LIVE,
    "LIVE": LIVE,
    "FINISHED": FINISHED,
    "AWARDED": FINISHED,
    "POSTPONED": POSTPONED,
    "CANCELLED": CANCELLED,
    "SUSPENDED": SUSPENDED,
}
STATUS_FA = {
    SCHEDULED: "برنامه‌ریزی‌شده",
    LIVE: "در جریان",
    FINISHED: "پایان‌یافته",
    POSTPONED: "به تعویق افتاد",
    CANCELLED: "لغو شد",
    SUSPENDED: "نیمه‌کاره ماند",
}


@dataclass(frozen=True, slots=True)
class TeamRef:
    external_id: str
    name: str
    short_name: str = ""
    tla: str = ""

    def spellings(self) -> set[str]:
        return {
            k for k in (normalize_for_match(s) for s in (self.name, self.short_name)) if len(k) >= 3
        }


@dataclass(frozen=True, slots=True)
class MatchData:
    """One match as the provider states it. ``home_score``/``away_score`` only when given."""

    provider: str
    external_id: str
    sport: str
    competition_code: str
    competition_name: str
    season: str
    home: TeamRef
    away: TeamRef
    scheduled_at: datetime
    status: str
    home_score: int | None = None
    away_score: int | None = None
    winner: str | None = None  # home | away | draw
    venue: str = ""
    referee: str = ""
    matchday: int | None = None
    stage: str = ""
    raw_status: str = ""

    @property
    def score(self) -> str | None:
        if self.home_score is None or self.away_score is None:
            return None
        return f"{self.home_score}-{self.away_score}"


@dataclass(frozen=True, slots=True)
class StandingRow:
    position: int
    team: TeamRef
    played: int
    won: int
    draw: int
    lost: int
    goals_for: int
    goals_against: int
    points: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "team": self.team.name,
            "team_id": self.team.external_id,
            "short_name": self.team.short_name,
            "played": self.played,
            "won": self.won,
            "draw": self.draw,
            "lost": self.lost,
            "goals_for": self.goals_for,
            "goals_against": self.goals_against,
            "points": self.points,
        }


class DataFormatError(ValueError):
    """The provider's JSON is not what we expect (the item is skipped, never guessed)."""


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise DataFormatError("utcDate missing")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DataFormatError(f"bad utcDate {value!r}") from exc


def _team(node: object) -> TeamRef:
    if not isinstance(node, Mapping) or node.get("id") is None or not node.get("name"):
        raise DataFormatError("team without id/name")
    return TeamRef(
        external_id=str(node["id"]),
        name=str(node["name"]),
        short_name=str(node.get("shortName") or ""),
        tla=str(node.get("tla") or ""),
    )


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_fd_match(node: Mapping[str, Any]) -> MatchData:
    """A football-data.org v4 match object."""
    comp = node.get("competition") or {}
    season = node.get("season") or {}
    score = node.get("score") or {}
    full = score.get("fullTime") or {}
    status = FD_STATUS.get(str(node.get("status") or ""), SCHEDULED)
    home_score, away_score = _int(full.get("home")), _int(full.get("away"))
    if status == SCHEDULED:
        home_score = away_score = None
    winner = {"HOME_TEAM": "home", "AWAY_TEAM": "away", "DRAW": "draw"}.get(
        str(score.get("winner") or "")
    )
    referees = [r.get("name") for r in node.get("referees") or [] if isinstance(r, Mapping)]
    start = str(season.get("startDate") or "")[:4]
    end = str(season.get("endDate") or "")[:4]
    return MatchData(
        provider="football-data",
        external_id=str(node.get("id") or ""),
        sport="football",
        competition_code=str(comp.get("code") or ""),
        competition_name=str(comp.get("name") or ""),
        season=f"{start}-{end}" if start and end and start != end else start,
        home=_team(node.get("homeTeam")),
        away=_team(node.get("awayTeam")),
        scheduled_at=_parse_time(node.get("utcDate")),
        status=status,
        home_score=home_score,
        away_score=away_score,
        winner=winner if status == FINISHED else None,
        venue=str(node.get("venue") or ""),
        referee=str(referees[0]) if referees and referees[0] else "",
        matchday=_int(node.get("matchday")),
        stage=str(node.get("stage") or ""),
        raw_status=str(node.get("status") or ""),
    )


def parse_fd_matches(payload: Mapping[str, Any]) -> tuple[list[MatchData], int]:
    """All parsable matches and the number skipped (malformed)."""
    out: list[MatchData] = []
    skipped = 0
    for node in payload.get("matches") or []:
        try:
            match = parse_fd_match(node)
        except DataFormatError:
            skipped += 1
            continue
        if match.external_id:
            out.append(match)
        else:
            skipped += 1
    return out, skipped


def parse_fd_standings(payload: Mapping[str, Any]) -> list[StandingRow]:
    """The TOTAL table of a league (cup groups: the first TOTAL table only)."""
    for table in payload.get("standings") or []:
        if table.get("type") not in (None, "TOTAL"):
            continue
        rows: list[StandingRow] = []
        for row in table.get("table") or []:
            try:
                rows.append(
                    StandingRow(
                        position=int(row["position"]),
                        team=_team(row.get("team")),
                        played=int(row.get("playedGames") or 0),
                        won=int(row.get("won") or 0),
                        draw=int(row.get("draw") or 0),
                        lost=int(row.get("lost") or 0),
                        goals_for=int(row.get("goalsFor") or 0),
                        goals_against=int(row.get("goalsAgainst") or 0),
                        points=int(row.get("points") or 0),
                    )
                )
            except (KeyError, TypeError, ValueError, DataFormatError):
                continue
        return rows
    return []


# ------------------------------------------------------------------ cross-check (spec C7)


@dataclass(frozen=True, slots=True)
class DataCheck:
    """``confirmed``: the report's score is the data's; ``mismatch``: it is not."""

    verdict: str  # confirmed | mismatch
    match_id: int
    data_score: str
    news_scores: tuple[str, ...]
    home: str
    away: str


@dataclass(frozen=True, slots=True)
class KnownMatch:
    match_id: int
    home: frozenset[str]  # normalized spellings
    away: frozenset[str]
    home_score: int
    away_score: int
    home_name: str
    away_name: str


def _mentions(spellings: Iterable[str], text: str) -> bool:
    return any(f" {s} " in f" {text} " for s in spellings)


def cross_check(
    news_text: str, news_scores: Sequence[str], matches: Sequence[KnownMatch]
) -> DataCheck | None:
    """The finished match both of whose teams the report names; None when no such single
    match, or the report states no score (nothing to compare: never a guess)."""
    if not news_scores:
        return None
    text = normalize_for_match(news_text)
    hits = [m for m in matches if _mentions(m.home, text) and _mentions(m.away, text)]
    if len(hits) != 1:
        return None
    m = hits[0]
    forms = {f"{m.home_score}-{m.away_score}", f"{m.away_score}-{m.home_score}"}
    verdict = "confirmed" if forms & set(news_scores) else "mismatch"
    return DataCheck(
        verdict,
        m.match_id,
        f"{m.home_score}-{m.away_score}",
        tuple(sorted(news_scores)),
        m.home_name,
        m.away_name,
    )


# ------------------------------------------------------------------ Persian text


@dataclass(frozen=True, slots=True)
class NamedMatch:
    """A match with the Persian names to show (the glossary's, else the original)."""

    home_fa: str
    away_fa: str
    competition_fa: str
    scheduled_at: datetime
    status: str
    home_score: int | None = None
    away_score: int | None = None
    hashtags: Sequence[str] = field(default_factory=tuple)


def fa(value: object) -> str:
    return to_persian_digits(str(value))


def tehran_time(at: datetime, timezone: str = "Asia/Tehran") -> str:
    return fa(at.astimezone(ZoneInfo(timezone)).strftime("%H:%M"))
