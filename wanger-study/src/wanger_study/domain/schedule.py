"""When something is due: reminder days and weekly times. Pure."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def reminder_stage(days_left: int, days: Sequence[int], grace: int) -> int | None:
    """The reminder that a deadline ``days_left`` away calls for. A day that was missed is made up
    for within ``grace`` days, never later: "30 days left" is not said on day 12."""
    stages = sorted(set(days))
    for i, stage in enumerate(stages):
        earliest = max(stage - grace, 1, stages[i - 1] + 1 if i else 1)
        if earliest <= days_left <= stage:
            return stage
    return None


def weekly_slot(now: datetime, weekday: str, hour: int, catch_up_hours: int) -> datetime | None:
    """The weekly time (in ``now``'s zone) that has come and is at most ``catch_up_hours`` ago."""
    back = (now.weekday() - WEEKDAYS.index(weekday)) % 7
    slot = (now - timedelta(days=back)).replace(hour=hour, minute=0, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=7)
    return slot if now - slot <= timedelta(hours=catch_up_hours) else None
