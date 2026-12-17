"""Server mode state in ``settings`` (Phase 7): the heartbeat and the outage notice."""

from __future__ import annotations

from datetime import datetime

from wanger_news.config.models import WorkerConfig
from wanger_news.db.repositories import Repositories
from wanger_news.domain.server import Heartbeat, age, alive
from wanger_news.domain.text import to_persian_digits

HEARTBEAT_KEY = "server.heartbeat"
DOWN_NOTICE_KEY = "server.down_noticed"  # the heartbeat time the owner was told about
INBOX_LOCK = "inbox"  # the listener's lock: one reader of Telegram at a time


async def read_heartbeat(repos: Repositories) -> Heartbeat | None:
    return Heartbeat.from_value(await repos.settings.get(HEARTBEAT_KEY))


async def write_heartbeat(repos: Repositories, beat: Heartbeat) -> None:
    await repos.settings.set(HEARTBEAT_KEY, beat.as_dict(), beat.at)
    await repos.commit()


def status_line(beat: Heartbeat | None, now: datetime, cfg: WorkerConfig) -> str:
    """One line for /status and the panel: who runs the bot right now."""
    if beat is None:
        return "اجرا: زمان‌بندی‌شده (GitHub Actions)، سرور همیشه‌روشن ندارد"
    seen = age(beat, now)
    assert seen is not None
    minutes = int(seen.total_seconds() // 60)
    when = "همین الان" if minutes < 1 else f"{to_persian_digits(str(minutes))} دقیقه پیش"
    if alive(beat, now, cfg.fallback_after_minutes):
        return f"اجرا: 🖥 سرور همیشه‌روشن ({beat.host or 'server'}) — آخرین علامت حیات {when}"
    return f"اجرا: ⚠️ سرور خاموش است (آخرین علامت حیات {when})؛ GitHub Actions جایش کار می‌کند"
