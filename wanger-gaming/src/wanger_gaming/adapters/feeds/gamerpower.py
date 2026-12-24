"""GamerPower's giveaways API (JSON) → the same shape as a feed.

Documented at https://www.gamerpower.com/api-read: free, no key, attribution with a link, at most
10 requests a second. Only full games in the configured stores, with a known end that is not too
close. Keys, DLC, betas and shops nobody knows are left out.
"""

from __future__ import annotations

import html
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from wanger_gaming.adapters.feeds.parser import FeedParseError
from wanger_gaming.config.models import GiveawayConfig
from wanger_gaming.domain.feed import ParsedFeed, RawEntry
from wanger_gaming.domain.offers import Offer, giveaway_game
from wanger_gaming.domain.text import truncate

#: the API's times carry no zone; its RSS feed gives the same items in UTC, five hours later
SITE_ZONE = ZoneInfo("America/New_York")
NOTE_CHARS = 400


def _time(value: Any) -> datetime | None:
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SITE_ZONE)
    except ValueError:  # "N/A": no known end
        return None


def _offer(item: dict[str, Any], cfg: GiveawayConfig, now: datetime) -> Offer | None:
    if item.get("type") != "Game" or item.get("status") != "Active":
        return None
    game = giveaway_game(str(item.get("title") or ""))
    listed = [p.strip() for p in str(item.get("platforms") or "").split(",")]
    store = next((name for key, name in cfg.stores.items() if key in listed), None)
    starts, ends = _time(item.get("published_date")), _time(item.get("end_date"))
    url = str(item.get("gamerpower_url") or "")
    if game is None or store is None or starts is None or ends is None or not item.get("id"):
        return None
    if ends - now < timedelta(hours=cfg.min_hours_left) or not url.startswith("https://"):
        return None
    worth = str(item.get("worth") or "")
    return Offer(
        external_id=f"gamerpower:{item['id']}",
        game=game,
        store=store,
        devices=tuple(cfg.devices[p] for p in listed if p in cfg.devices),
        worth=worth if worth.startswith("$") else "",
        starts_at=starts,
        ends_at=ends,
        url=url,
        note=truncate(
            " ".join(html.unescape(str(item.get("description") or "")).split()), NOTE_CHARS
        ),
    )


def parse_giveaways(body: bytes, cfg: GiveawayConfig, now: datetime) -> ParsedFeed:
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise FeedParseError(f"not JSON: {exc}"[:200]) from exc
    if isinstance(data, dict) and "status" in data:  # "No active giveaways available"
        data = []
    if not isinstance(data, list):
        raise FeedParseError("not a list of giveaways")
    offers = [o for i in data if isinstance(i, dict) and (o := _offer(i, cfg, now)) is not None]
    entries = [
        RawEntry(
            guid=o.external_id,
            link=o.url,
            title=html.escape(o.title),
            summary_html=html.escape(o.text),
            content_html="",
            author=None,
            published=o.starts_at.astimezone(UTC),
        )
        for o in offers
    ]
    return ParsedFeed("GamerPower", "en", entries, None, offers=offers)
