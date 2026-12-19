"""The always-on server's state in ``settings`` (Phase 7): the heartbeat (copied from Wanger
News, ``domain/server.py``)."""

from __future__ import annotations

from datetime import datetime

from wanger_sports.config.models import WorkerConfig
from wanger_sports.db.repositories import Repositories
from wanger_sports.domain.server import Heartbeat, age, alive
from wanger_sports.domain.text import to_persian_digits

HEARTBEAT_KEY = "server.heartbeat"
#: the triggers that stand by while the server is alive (GitHub's schedule, cron-job.org)
STANDBY_TRIGGERS = frozenset({"cron", "schedule"})


async def read_heartbeat(repos: Repositories) -> Heartbeat | None:
    return Heartbeat.from_value(await repos.settings.get(HEARTBEAT_KEY))


async def write_heartbeat(repos: Repositories, beat: Heartbeat) -> None:
    await repos.settings.set(HEARTBEAT_KEY, beat.as_dict(), beat.at)
    await repos.commit()


def status_line(beat: Heartbeat | None, now: datetime, cfg: WorkerConfig) -> str:
    """One line for /status: who runs the bot right now."""
    if beat is None:
        return "اجرا: زمان‌بندی‌شده (GitHub Actions)؛ سرور همیشه‌روشن ندارد"
    seen = age(beat, now)
    assert seen is not None
    minutes = int(seen.total_seconds() // 60)
    when = "همین الان" if minutes < 1 else f"{to_persian_digits(str(minutes))} دقیقه پیش"
    if alive(beat, now, cfg.fallback_after_minutes):
        return f"اجرا: 🖥 سرور همیشه‌روشن — آخرین علامت حیات {when}"
    return f"اجرا: ⚠️ سرور خاموش است (آخرین علامت حیات {when})؛ GitHub Actions جایش کار می‌کند"
