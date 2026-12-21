# Core copy: wanger-news/src/wanger_news/domain/server.py (docs/DECISIONS.md D-01).
# Fix a bug here AND in the other copies until the shared core (Wanger News Phase 8) replaces them.
"""The always-on server's heartbeat (Phase 7). Pure.

The server (``serve``) writes a heartbeat into ``settings`` every ``worker.heartbeat_seconds``.
Scheduled GitHub Actions runs read it: while it is fresh they do nothing (the server does the
work); when it is older than ``worker.fallback_after_minutes`` they take over again — so the bot
keeps running when the free server is down, and the two never read Telegram at the same time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any


@dataclass(frozen=True, slots=True)
class Heartbeat:
    at: datetime
    host: str = ""
    version: str = ""
    started_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "at": self.at.isoformat(),
            "host": self.host,
            "version": self.version,
            "started_at": self.started_at.isoformat() if self.started_at else None,
        }

    @classmethod
    def from_value(cls, value: Any) -> Heartbeat | None:
        """None for no heartbeat, or one the server cleared when it was stopped on purpose."""
        if not isinstance(value, dict) or not value.get("at") or value.get("stopped"):
            return None
        try:
            at = datetime.fromisoformat(str(value["at"]))
            started = value.get("started_at")
            return cls(
                at=at,
                host=str(value.get("host") or ""),
                version=str(value.get("version") or ""),
                started_at=datetime.fromisoformat(str(started)) if started else None,
            )
        except ValueError:
            return None


def age(beat: Heartbeat | None, now: datetime) -> timedelta | None:
    return None if beat is None else max(timedelta(0), now - beat.at)


def alive(beat: Heartbeat | None, now: datetime, fallback_after_minutes: float) -> bool:
    """Is the server running? (A heartbeat from the future, a clock skew, counts as fresh.)"""
    seen = age(beat, now)
    return seen is not None and seen < timedelta(minutes=fallback_after_minutes)
