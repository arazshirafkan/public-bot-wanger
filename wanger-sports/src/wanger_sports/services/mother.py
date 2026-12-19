"""MOTHER stage (Phase 6): tell Wanger's mother bot what this run did, through a signed
webhook (``adapters/mother/webhook.py``). Only counts and post ids, never a secret; only when
something happened (a post, a review card, an error), and never in a dry run.
"""

from __future__ import annotations

from typing import Any, Protocol

from wanger_sports import PHASE
from wanger_sports.db.repositories import Repositories
from wanger_sports.services.context import RunContext


class MotherSender(Protocol):
    async def send(self, kind: str, payload: dict[str, Any]) -> bool: ...


def payload(run: dict[str, Any], pending: int) -> dict[str, Any] | None:
    publish = run.get("publish") or {}
    sent = int(publish.get("sent", 0) or 0)
    cards = int((run.get("review") or {}).get("cards", 0) or 0)
    errors = len(run.get("errors") or [])
    if not (sent or cards or errors):
        return None
    return {
        "phase": PHASE,
        "run_id": run.get("run_id"),
        "status": run.get("status"),
        "published": sent,
        "review_cards": cards,
        "pending_review": pending,
        "errors": errors,
        "data_posts": {
            k: v for k, v in (run.get("data") or {}).items() if k in ("results", "fixtures")
        },
        "digests": publish.get("digests") or {},
    }


class MotherNotifier:
    def __init__(self, sender: MotherSender) -> None:
        self._sender = sender

    async def run(self, repos: Repositories, ctx: RunContext, run: dict[str, Any]) -> bool:
        counts = await repos.articles.status_counts()
        body = payload(run, counts.get("pending_review", 0))
        if body is None:
            return False
        body["at"] = ctx.now().isoformat()
        sent = await self._sender.send("run", body)
        await ctx.event(repos, "info" if sent else "warning", "mother_webhook", sent=sent)
        await repos.commit()
        return sent
