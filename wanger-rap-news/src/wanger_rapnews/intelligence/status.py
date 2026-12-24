"""The six-state status of an event (spec §11 Phase 3; docs/DECISIONS.md D-33, D-35).

``refresh(event)`` runs after each member's facts were stored:

1. the members are grouped into independent origins (processing/independence.py: one channel,
   a forward of it, or a syndicated copy — SimHash — is ONE origin);
2. every claim gets a verdict from its evidence (processing/claims.py): 🟢 رسمی (an official
   source stated it), 🔵 تأییدشده (``confirm_min_origins`` independent sources of at least
   ``confirm_min_reliability``), 🟡 گزارش, 🟠 شایعه, 🔴 تأییدنشده, ⚠️ متناقض (a denial, or two
   different dates / numbers);
3. the event's line: ⚠️ when any claim conflicts, otherwise its main claim's status.

What a reader sees changes only in the safe direction: a post's «📌» line is RAISED (never
lowered) to «رسمی» / «تأییدشده» / «گزارش», and only when a second independent origin states its
main claim (``claims.raised``). A conflict is not shown by the machine — it goes to a human:
the admins are told once per conflicting claim, and a post of the event that is not out yet
waits for /approve (``before_publish``). A line that rose after the post went out is edited in
place (``edit_status_on_upgrade``).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.enums import (
    ArticleStatus,
    ClaimSlot,
    ItemKind,
    JobKind,
    PostStatus,
    Reliability,
    Stance,
    Verification,
)
from wanger_rapnews.intelligence.events import ref_of, reports_of
from wanger_rapnews.intelligence.items import ItemRef
from wanger_rapnews.intelligence.rap import RapIntel
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.claims import Proof, event_line, raised, verdict
from wanger_rapnews.processing.independence import origin_index, origins
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Article, Claim, Event, Evidence, TelegramPost
from wanger_rapnews.storage.repositories import Repos, short_id

log = logging.getLogger("wanger_rapnews.status")

#: the review reason of a held post (Persian label in bot/texts.py)
CONFLICTING = "conflicting"
#: the edit job that adds «🚨» to a published item (Phase 4, D-38)
BREAKING = "breaking"
#: versions of one claim shown to the admins
MAX_VERSIONS_SHOWN = 6


class StatusEditor(Protocol):
    """What the status service needs to edit a published «📌» line (``publishing/edits.py``)."""

    async def edit_post_status(self, post_id: uuid.UUID, key: str) -> str: ...

    async def edit_article_status(self, article_id: uuid.UUID, key: str) -> str: ...


@dataclass(frozen=True, slots=True)
class Refreshed:
    line: Verification | None
    conflicts: tuple[str, ...]
    raised: int
    notified: bool

    def __str__(self) -> str:
        return f"{self.line.value if self.line else '-'}:{self.raised}"


def _has_line(item: TelegramPost | Article, kind: ItemKind) -> bool:
    if kind is ItemKind.ARTICLE:
        return True  # an article always shows its «📌» line
    mode = (item.mode_used or "copy").lower()
    return mode != "copy" and bool((item.ai_output or {}).get("text"))


def _status_of(item: TelegramPost | Article) -> str:
    return item.processing_status if isinstance(item, TelegramPost) else item.status


def _approved(item: TelegramPost | Article) -> bool:
    return (item.review or {}).get("decision") == "approved"


class StatusService:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        notifier: Notifier,
        editor: StatusEditor | None = None,
        rap: RapIntel | None = None,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._notifier = notifier
        self._editor = editor
        #: Phase 4 (D-37 … D-41): importance, breaking news, disses, releases
        self._rap = rap

    @property
    def enabled(self) -> bool:
        return self._cfg.pipeline.intelligence.enabled

    # ---------------------------------------------------------------- refresh
    async def refresh(self, event_id: int) -> Refreshed | None:
        cfg = self._cfg.pipeline.intelligence
        now = self._clock.now()
        notice: str | None = None
        async with self._db.tx() as repos:
            event = await repos.events.get_for_update(event_id)
            if event is None:
                return None
            members = await repos.events.members(event.id)
            groups = origins(reports_of(members), cfg.syndication_max_distance)
            by_member = {m.id: m for m in members}
            rows = await repos.events.evidence(event.id)
            claims = await repos.events.claims(event.id)
            evidence: dict[int, list[Evidence]] = {}
            for row, claim in rows:
                evidence.setdefault(claim.id, []).append(row)
            details: list[dict[str, Any]] = []
            statuses: list[tuple[str, bool, Verification]] = []
            for claim in claims:
                items = evidence.get(claim.id, [])
                proofs = [
                    Proof(
                        member_id=e.member_id,
                        origin=origin_index(e.member_id, groups) or 0,
                        reliability=Reliability(by_member[e.member_id].reliability),
                        stance=Stance(e.stance),
                        value_key=e.value_key,
                        hedged=e.hedged,
                    )
                    for e in items
                    if e.member_id in by_member
                ]
                found = verdict(ClaimSlot(claim.slot), proofs, cfg)
                claim.status = found.status.value
                claim.confidence = found.confidence
                claim.origins = found.origins
                claim.versions = self._versions(found.versions, items, by_member, groups)
                claim.updated_at = now
                statuses.append((claim.claim_key, claim.main, found.status))
                details.append(
                    {"key": claim.claim_key, "status": found.status.value, "why": found.why}
                )
            line = event_line(statuses)
            main = next((c for c in claims if c.claim_key == line.main), None)
            main_origins = main.origins if main is not None else 0
            event.origin_count = len(groups)
            event.verification = line.line.value if line.line else None
            event.verification_details = {
                "line": event.verification,
                "main": line.main,
                "main_origins": main_origins,
                "conflicts": list(line.conflicts),
                "claims": details,
                "origins": len(groups),
            }
            event.updated_at = now
            new_conflicts = [k for k in line.conflicts if k not in (event.conflict_notified or [])]
            if new_conflicts:
                event.conflict_notified = [*(event.conflict_notified or []), *new_conflicts]
                notice = await self._conflict_notice(repos, event, claims, new_conflicts)
                await repos.logs.add(
                    "event_conflict", now, level="warning", event_id=event.id,
                    claims=new_conflicts,
                )  # fmt: skip
            count = 0
            if line.line is not None and line.line is not Verification.CONFLICTING:
                count = await self._raise_lines(repos, event, members, line.line, main_origins, now)
            if self._rap is not None and await self._rap.on_refresh(repos, event, claims, now):
                await self._mark_breaking(repos, event, members, now)
        if notice is not None:
            await self._notifier.send(notice)
        return Refreshed(line.line, line.conflicts, count, notice is not None)

    @staticmethod
    def _versions(
        versions: dict[str, list[int]],
        items: list[Evidence],
        by_member: dict[int, Any],
        groups: Any,
    ) -> list[dict[str, Any]]:
        out = []
        for key, group_ids in versions.items():
            shown = next((e.value for e in items if e.value_key == key and e.value), key)
            sources = sorted(
                {
                    by_member[e.member_id].source_name
                    for e in items
                    if e.value_key == key and e.member_id in by_member
                }
            )
            out.append({"value": shown, "key": key, "origins": len(group_ids), "sources": sources})
        denials = sorted(
            {
                by_member[e.member_id].source_name
                for e in items
                if e.stance == Stance.DENIES.value and e.member_id in by_member
            }
        )
        if denials:
            out.append(
                {"value": None, "key": "denied", "origins": len(denials), "sources": denials}
            )
        return out

    async def _raise_lines(
        self,
        repos: Repos,
        event: Event,
        members: list[Any],
        line: Verification,
        main_origins: int,
        now: datetime,
    ) -> int:
        """Raise the «📌» line of the event's items that show one; a published one is edited
        in place by a job (so a 429 retries it)."""
        cfg = self._cfg.pipeline.intelligence
        count = 0
        for member in members:
            ref = ref_of(member)
            item = await self._item_for_update(repos, ref)
            if item is None or not _has_line(item, ref.kind):
                continue
            status = _status_of(item)
            if status not in (
                PostStatus.APPROVED.value,
                PostStatus.PENDING_REVIEW.value,
                PostStatus.PUBLISHED.value,
            ):
                continue
            current = item.verification
            better = raised(current, line, main_origins)
            if better.value == current:
                continue
            item.verification = better.value
            item.updated_at = now
            count += 1
            await repos.logs.add(
                "status_raised", now, **ref.ids(), event_id=event.id,
                before=current, after=better.value,
            )  # fmt: skip
            if status == PostStatus.PUBLISHED.value and cfg.edit_status_on_upgrade:
                await self._enqueue_edit(repos, ref, member.id, better, now)
        return count

    async def _mark_breaking(
        self, repos: Repos, event: Event, members: list[Any], now: datetime
    ) -> None:
        """The event just became breaking news after it went out: its published items get
        «🚨» by an in-place edit (D-38), each once (its own send key)."""
        if not self._cfg.pipeline.breaking.edit_published:
            return
        for member in members:
            ref = ref_of(member)
            item = await self._item_for_update(repos, ref)
            if item is None or _status_of(item) != PostStatus.PUBLISHED.value:
                continue
            if item.breaking_at is not None or not _has_line(item, ref.kind):
                continue
            if item.withdrawn_at is not None:  # Phase 5 (D-43): withdrawn by /correct
                continue
            item.breaking_at = now
            item.updated_at = now
            post_id, article_id = ref.ai_ids()
            await repos.jobs.enqueue(
                key=f"breaking:{member.id}",
                kind=(JobKind.INTEL if ref.is_post else JobKind.ARTICLE_INTEL).value,
                post_id=post_id,
                article_id=article_id,
                now=now,
                max_attempts=self._cfg.pipeline.publish.max_attempts,
                details={"sync": BREAKING, "member": member.id},
            )

    async def _enqueue_edit(
        self, repos: Repos, ref: ItemRef, member_id: int, line: Verification, now: datetime
    ) -> None:
        post_id, article_id = ref.ai_ids()
        await repos.jobs.enqueue(
            key=f"status:{member_id}:{line.value}",
            kind=(JobKind.INTEL if ref.is_post else JobKind.ARTICLE_INTEL).value,
            post_id=post_id,
            article_id=article_id,
            now=now,
            max_attempts=self._cfg.pipeline.publish.max_attempts,
            details={"sync": line.value, "member": member_id},
        )

    @staticmethod
    async def _item_for_update(repos: Repos, ref: ItemRef) -> TelegramPost | Article | None:
        if ref.is_post:
            return await repos.posts.get_for_update(ref.id)
        return await repos.articles.get_for_update(ref.id)

    # ---------------------------------------------------------------- the status edit job
    async def sync(self, ref: ItemRef, line: str) -> str:
        """The ``status:<member>:<line>`` job: edit the published message so it shows the line
        stored on the item (each line once: the send key carries it)."""
        if self._editor is None:
            return "no_editor"
        async with self._db.tx() as repos:
            item = await (repos.posts.get(ref.id) if ref.is_post else repos.articles.get(ref.id))
            if item is None:
                return "missing"
            if _status_of(item) != PostStatus.PUBLISHED.value:
                return f"skip:{_status_of(item)}"
            if line == BREAKING:
                if item.breaking_at is None:
                    return "stale"
            elif item.verification != line:
                return "stale"  # raised again meanwhile: that line has its own job
        key = f"breaking:{ref.id}" if line == BREAKING else f"status:{ref.id}:{line}"
        if ref.is_post:
            return await self._editor.edit_post_status(ref.id, key)
        return await self._editor.edit_article_status(ref.id, key)

    # ---------------------------------------------------------------- publisher hooks
    async def before_publish(self, repos: Repos, kind: str, item: Any) -> str | None:
        """In the publish transaction: hold an item of a conflicting event for a human (unless
        an admin approved it), and raise its line to the event's (the plan is built after)."""
        if not self.enabled:
            return None
        ref = ItemRef(ItemKind(kind), item.id)
        member = await repos.events.member_for(**ref.ids())
        if member is None:
            return None
        event = await repos.events.get(member.event_id)
        if event is None:
            return None
        now = self._clock.now()
        if event.verification == Verification.CONFLICTING.value and not _approved(item):
            await self._hold(repos, ref, item, event, now)
            return "held:conflicting"
        if event.verification and _has_line(item, ref.kind):
            details = event.verification_details or {}
            better = raised(item.verification, event.verification, details.get("main_origins", 0))
            if better.value != item.verification:
                await repos.logs.add(
                    "status_raised", now, **ref.ids(), event_id=event.id,
                    before=item.verification, after=better.value,
                )  # fmt: skip
                item.verification = better.value
        # Phase 4: «🚨» before the message is built (the item only), and only on an item that
        # shows a «📌» line: a COPY post stays as its source wrote it (D-38)
        if self._rap is not None and _has_line(item, ref.kind):
            await self._rap.before_publish(repos, item, event, now)
        return None

    async def after_publish(self, kind: str, item_id: uuid.UUID, shown: str | None) -> None:
        """The event's first publication; and a line raised while the item was being sent
        (``shown`` is the line it was sent with) gets its edit job."""
        if not self.enabled:
            return
        ref = ItemRef(ItemKind(kind), item_id)
        now = self._clock.now()
        async with self._db.tx() as repos:
            member = await repos.events.member_for(**ref.ids())
            if member is None:
                return
            event = await repos.events.get_for_update(member.event_id)
            if event is not None and event.published_at is None:
                event.published_at = now
            item = await (repos.posts.get(ref.id) if ref.is_post else repos.articles.get(ref.id))
            if event is not None and self._rap is not None:
                await self._rap.after_publish(repos, item, event)
            if (
                item is not None
                and item.verification != shown
                and item.verification is not None
                and _has_line(item, ref.kind)
                and self._cfg.pipeline.intelligence.edit_status_on_upgrade
            ):
                await self._enqueue_edit(
                    repos, ref, member.id, Verification(item.verification), now
                )

    async def _hold(
        self, repos: Repos, ref: ItemRef, item: Any, event: Event, now: datetime
    ) -> None:
        review = {
            "reasons": [CONFLICTING],
            "mode_requested": item.mode_used,
            "since": now.isoformat(),
            "event": event.id,
        }
        if ref.is_post:
            item.processing_status = PostStatus.PENDING_REVIEW.value
            review["version"] = item.content_version
        else:
            item.status = ArticleStatus.PENDING_REVIEW.value
        item.review = review
        item.status_reason = CONFLICTING
        item.updated_at = now
        await repos.logs.add(
            "pending_review", now, **ref.ids(), reasons=[CONFLICTING], event_id=event.id
        )

    # ---------------------------------------------------------------- admins
    async def _conflict_notice(
        self, repos: Repos, event: Event, claims: list[Claim], keys: list[str]
    ) -> str:
        published = event.published_at is not None
        lines = [
            f"⚠️ <b>تناقض در یک خبر</b> — رویداد <code>{event.id}</code>",
            f"«{esc(event.title[:200])}»",
        ]
        for claim in claims:
            if claim.claim_key not in keys:
                continue
            lines.append(f"\nادعا: {esc(texts.claim_fa(claim.kind, claim.slot))}")
            for version in (claim.versions or [])[:MAX_VERSIONS_SHOWN]:
                sources = "، ".join(version.get("sources") or []) or "-"
                if version.get("key") == "denied":
                    lines.append(f"• ❌ تکذیب — {esc(sources)}")
                else:
                    lines.append(f"• «{esc(str(version.get('value') or '-'))}» — {esc(sources)}")
        lines.append("")
        if published:
            lines.append(
                "این خبر منتشر شده است؛ وضعیتِ آن خودکار پایین نمی‌آید — اگر لازم است اصلاحش کنید."
            )
        else:
            lines.append("تا تصمیم شما، خبرِ منتشرنشدهٔ این رویداد منتظر تأیید می‌ماند (/pending).")
        lines.append(f"جزئیات: /event {event.id}")
        lead = event.lead_post_id or event.lead_article_id
        if lead is not None:
            lines.append(f"خبر اصلی: <code>{short_id(lead)}</code>")
        return "\n".join(lines)
