"""D-56: a source edits a post after its facts were read (docs/DECISIONS.md).

Called by ingestion, inside the edit's own transaction: it only queues the member's ``intel``
job for this edit, ``facts_edit_delay_seconds`` later, so a burst of edits is read once (the
job of an older edit finds a newer one and does nothing). The job (``FactsService.run`` with
``edit``) drops the evidence whose quote the edited text no longer has — without AI — and then
asks the AI to read the edited text. Nothing is sent from here.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import JobKind, MemberRole
from wanger_rapnews.storage.models import TelegramPost
from wanger_rapnews.storage.repositories import Repos


def edit_mark(post: TelegramPost) -> str:
    """Which edit of the post a job is for: Telegram's edit date (to the second), or the
    text's digest when there is none."""
    if post.edit_date is not None:
        return str(int(post.edit_date.timestamp()))
    raw = f"{post.text or ''}\x00{post.caption or ''}"
    return "h" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def edit_prefix(member_id: int) -> str:
    return f"intel:{member_id}:e"


async def read_facts_again(repos: Repos, cfg: AppConfig, post: TelegramPost, now: datetime) -> bool:
    """Queue the facts of an edited post again. False when there is nothing to read again: no
    event yet (its first facts will read the edited text), facts off, a withdrawn post, a
    duplicate without facts, or the item's edits already read ``facts_max_edits`` times."""
    icfg = cfg.pipeline.intelligence
    if not (icfg.facts and icfg.facts_after_edits) or post.withdrawn_at is not None:
        return False
    member = await repos.events.member_for(post_id=post.id)
    if member is None:
        return False
    if member.role == MemberRole.DUPLICATE.value and not icfg.facts_for_duplicates:
        return False
    prefix = edit_prefix(member.id)
    mark = edit_mark(post)
    if await repos.jobs.count_with_prefix(prefix) >= icfg.facts_max_edits:
        await repos.logs.add(
            "facts_edit_not_read", now, post_id=post.id, event_id=member.event_id, edit=mark
        )
        return False
    return await repos.jobs.enqueue(
        key=f"{prefix}{mark}",
        kind=JobKind.INTEL.value,
        post_id=post.id,
        now=now,
        run_after=now + timedelta(seconds=icfg.facts_edit_delay_seconds),
        max_attempts=icfg.facts_max_attempts,
        details={"member": member.id, "event": member.event_id, "edit": mark},
    )
