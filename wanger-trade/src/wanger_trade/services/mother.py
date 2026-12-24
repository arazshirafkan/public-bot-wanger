"""Tell Wanger's mother bot what this run did, through a signed webhook
(``adapters/mother.py``): only counts, only when something happened, never in a dry run."""

from __future__ import annotations

from typing import Any

from wanger_trade import PHASE
from wanger_trade.db.repositories import Repositories
from wanger_trade.ports import MotherSender
from wanger_trade.services.context import RunContext


def payload(run: dict[str, Any], pending: int) -> dict[str, Any] | None:
    publish = run.get("publish") or {}
    sent = int(publish.get("sent") or 0)
    editions = sum(((run.get("editions") or {}).get("sent") or {}).values())
    cards = int((run.get("review") or {}).get("cards") or 0)
    errors = len(run.get("errors") or [])
    digests = [kind for kind, state in (run.get("digests") or {}).items() if state == "sent"]
    calendar = (run.get("calendar") or {}).get("post") == "sent"
    if not (sent or editions or cards or errors or digests or calendar):
        return None
    return {
        "phase": PHASE,
        "run_id": run.get("run_id"),
        "status": run.get("status"),
        "published": sent,
        "breaking": int(publish.get("breaking") or 0),
        "editions": editions,
        "digests": digests,
        "calendar": calendar,
        "review_cards": cards,
        "pending_review": pending,
        "errors": errors,
    }


async def notify(
    sender: MotherSender, repos: Repositories, ctx: RunContext, run: dict[str, Any]
) -> bool:
    counts = await repos.articles.status_counts()
    body = payload(run, counts.get("pending_review", 0) + counts.get("held", 0))
    if body is None:
        return False
    sent = await sender.send("run", body)
    if not sent:
        await ctx.event(repos, "warning", "mother_webhook_failed")
        await repos.commit()
    return sent
