"""The collector (Phase 2, spec §11; docs/DECISIONS.md D-15 … D-17, D-22): it fetches the public
sources that are due, stores their new items as ``articles`` with an ``article`` job each, and
runs those jobs (the article pipeline).

It runs in the scheduler role under its own lease lock (``collector``): a slow site or a slow AI
never delays channel posts (the worker), and two servers never fetch one source at once.

- every request goes through the SSRF guard (each redirect hop too) and robots.txt (RFC 9309);
  a web source is read only after an admin confirmed that the site's terms allow it
- a feed is asked with its ETag / Last-Modified (304 → nothing new, almost no traffic)
- the first fetch of a source marks what it already lists as seen (D-16), so adding a source
  never floods the channel; items older than ``sources.max_age_hours`` are never published
- a web source: its listing page gives article links; the pages are read one by one with a
  pause between them (``web.per_host_delay_seconds``, longer when robots.txt asks), across
  runs when needed (the queue is kept on the source row)
- a failing source waits longer each time (interval × 2^failures, at most
  ``max_backoff_minutes``); the admins are told once, and again when it works again
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from wanger_rapnews.bot import texts
from wanger_rapnews.bot.notify import Notifier
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.telegram_html import esc
from wanger_rapnews.destinations import active_scenes
from wanger_rapnews.enums import (
    INTEL_JOB_KINDS,
    ArticleOrigin,
    ArticleStatus,
    JobKind,
    SourceKind,
)
from wanger_rapnews.ports import WORK_TOPIC, Clock, WakeBus
from wanger_rapnews.processing.articles import enqueue_article, is_manual
from wanger_rapnews.scheduler.scheduler import parse_moment
from wanger_rapnews.sources.articles import (
    Candidate,
    canonical,
    freshness,
    from_entry,
    from_page,
    policy_of,
)
from wanger_rapnews.sources.feeds import FeedParseError, parse_feed
from wanger_rapnews.sources.fetcher import (
    FEED_ACCEPT,
    HTML_ACCEPT,
    FetchError,
    FetchResult,
    SafeFetcher,
)
from wanger_rapnews.sources.robots import RobotsChecker, RobotsDecision
from wanger_rapnews.sources.web import LinkPattern, article_links, decode_html, parse_page
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import Source, SourceHealth
from wanger_rapnews.storage.repositories import short_id
from wanger_rapnews.workers.errors import RetryLater
from wanger_rapnews.workers.jobs import JobRunner

log = logging.getLogger("wanger_rapnews.collector")

COLLECTOR_LOCK = "collector"
#: ``settings`` key of the admins' switch (``/settings sources on|off``); missing = on. Off: no
#: source is read (no request to any site); stored items are still processed
SOURCES_ENABLED_KEY = "sources.enabled"
#: a web source remembers this many article links it has seen (its listing repeats them)
MAX_SEEN_LINKS = 300
#: a web source with pages still queued is looked at again after this long at the earliest
QUEUE_RECHECK_SECONDS = 60.0
#: the longest pause robots.txt can ask for between two requests (longer is capped: a day)
MAX_ROBOTS_DELAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class FetchReport:
    """What one fetch of one source did (also the ``source_health`` row)."""

    status: str  # ok | not_modified | error | blocked | robots | parse_error | missing | …
    items: int = 0
    new_items: int = 0
    ignored: int = 0
    http_status: int | None = None
    error: str | None = None
    retry_after: float | None = None
    notes: dict[str, int] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.status in ("error", "blocked", "parse_error")


@dataclass(frozen=True, slots=True)
class _Snap:
    """A source as read in the first transaction (no ORM object crosses an HTTP request)."""

    id: int
    kind: str
    name: str
    url: str
    language: str | None
    #: D-26: the channel its items are for (its language)
    scene: str
    link_pattern: str | None
    etag: str | None
    last_modified: str | None
    first: bool
    interval_minutes: int
    failures: int
    meta: dict[str, Any]

    @classmethod
    def of(cls, source: Source, interval_minutes: int) -> _Snap:
        return cls(
            id=source.id,
            kind=source.kind,
            name=source.name,
            url=source.url,
            language=source.language,
            scene=source.scene,
            link_pattern=source.link_pattern,
            etag=source.etag,
            last_modified=source.last_modified,
            first=source.last_success_at is None,
            interval_minutes=interval_minutes,
            failures=source.consecutive_failures,
            meta=dict(source.meta or {}),
        )


@dataclass(slots=True)
class _Read:
    """The result of reading a source: its report, the items found, what to store on it."""

    report: FetchReport
    candidates: list[Candidate] = field(default_factory=list)
    etag: str | None = None
    last_modified: str | None = None
    meta: dict[str, Any] | None = None
    #: web sources with pages left: when to look again (sooner than the interval)
    next_at: datetime | None = None


def _fetch_error_fa(exc: FetchError) -> str:
    """Why an admin's /publish link could not be read, in Persian."""
    match exc.kind:
        case "blocked":
            return "نشانی عمومی نیست یا محافظ SSRF آن را رد کرد."
        case "http_status":
            return f"سایت پاسخ HTTP {exc.status} داد؛ لینک را بررسی کنید."
        case "too_large":
            return "صفحه بزرگ‌تر از حد مجاز است."
        case "redirects":
            return "این لینک بیش از حد مجاز به جای دیگری می‌رود."
        case _:
            return "صفحه خوانده نشد (فشرده‌سازی یا رمزگذاری ناشناخته)."


class Collector:
    def __init__(
        self,
        db: Database,
        cfg: AppConfig,
        clock: Clock,
        fetcher: SafeFetcher,
        robots: RobotsChecker,
        notifier: Notifier,
        runner: JobRunner,
        wake: WakeBus,
        worker_id: str,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock
        self._fetcher = fetcher
        self._robots = robots
        self._notifier = notifier
        self._runner = runner
        self._wake = wake
        self._id = worker_id
        self._sleep = sleep
        self._monotonic = monotonic
        self._policy = policy_of(cfg.pipeline.sources.url_policy)
        #: Phase 4+: periodic steps of the scheduler role (trending snapshots, reports), each
        #: due by its own clock; one failing never stops the cycle (set by runtime.py)
        self.steps: list[tuple[str, Callable[[], Awaitable[Any]]]] = []

    # ---------------------------------------------------------------- the cycle
    async def _extend(self) -> bool:
        ttl = timedelta(minutes=self._cfg.pipeline.locks.run_ttl_minutes)
        async with self._db.tx() as repos:
            return await repos.locks.acquire(COLLECTOR_LOCK, self._id, self._clock.now(), ttl)

    async def tick(self) -> dict[str, Any]:
        """One cycle: due sources, then due article jobs, within ``sources.tick_budget_seconds``
        (the work left is done in the next cycle). ``{"locked": True}``: another collector."""
        if not await self._extend():
            return {"locked": True}
        deadline = self._monotonic() + self._cfg.pipeline.sources.tick_budget_seconds
        out: dict[str, Any] = {}
        try:
            out["sources"] = await self.fetch_due(deadline)
            out["articles"] = await self.process_due(deadline)
            out["intel"] = await self.process_intel(deadline)
            for name, step in self.steps:
                if self._monotonic() >= deadline:
                    break
                try:
                    out[name] = await step()
                except Exception:  # a report or a snapshot never stops the collector
                    log.exception("collector step %s failed", name)
                    out[name] = "error"
        finally:
            async with self._db.tx() as repos:
                await repos.locks.release(COLLECTOR_LOCK, self._id)
        if any(key.startswith("article:approved") for key in out["articles"]):
            await self._wake.notify(WORK_TOPIC)  # the worker publishes it at once
        return out

    async def fetch_due(self, deadline: float) -> dict[str, int]:
        cfg = self._cfg.pipeline.sources
        async with self._db.tx() as repos:
            if not await repos.settings.get(SOURCES_ENABLED_KEY, True):
                return {"off": 1}  # /settings sources off: no request to any site
            # D-26: a source is read only for a language that has a channel — its items would
            # have nowhere to go (it is read again, from where it stopped, once there is one)
            scenes = await active_scenes(repos, self._cfg)
            due = await repos.sources.due(self._clock.now(), cfg.sources_per_tick, scenes)
            ids = [s.id for s in due]
        counts: Counter[str] = Counter()
        for source_id in ids:
            if self._monotonic() >= deadline:
                break  # still due: the next cycle takes it
            await self._extend()
            try:
                report = await self.fetch_source(source_id, deadline=deadline)
            except Exception:
                log.exception("source_fetch_crashed", extra={"source": source_id})
                counts["crashed"] += 1
                continue
            counts[report.status] += 1
            counts["new"] += report.new_items
        return dict(counts)

    async def process_due(self, deadline: float) -> dict[str, int]:
        """Article jobs one at a time, so the time budget is checked between two articles."""
        counts: Counter[str] = Counter()
        for _ in range(self._cfg.pipeline.sources.articles_per_tick):
            if self._monotonic() >= deadline:
                break
            done = await self._runner.run_due(
                1, kinds=[JobKind.ARTICLE.value], before_each=self._extend
            )
            if not done:
                break
            counts.update(done)
        return dict(counts)

    async def process_intel(self, deadline: float) -> dict[str, int]:
        """Phase 3: facts (one AI call each) and status edits, one at a time — a slow AI
        never delays a channel post (D-22)."""
        counts: Counter[str] = Counter()
        kinds = sorted(INTEL_JOB_KINDS)
        for _ in range(self._cfg.pipeline.intelligence.intel_jobs_per_tick):
            if self._monotonic() >= deadline:
                break
            done = await self._runner.run_due(1, kinds=kinds, before_each=self._extend)
            if not done:
                break
            counts.update(done)
        return dict(counts)

    # ---------------------------------------------------------------- one source
    def interval_minutes(self, source: Source) -> int:
        return max(source.fetch_interval_minutes, self._cfg.pipeline.sources.min_interval_minutes)

    async def fetch_source(self, source_id: int, *, deadline: float | None = None) -> FetchReport:
        """Fetch one source now (the collector, or an admin's /fetch)."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            source = await repos.sources.get_for_update(source_id)
            if source is None:
                return FetchReport("missing")
            if not source.active:
                return FetchReport("inactive")
            if source.kind == SourceKind.WEB.value and not source.terms_ok:
                return FetchReport("terms_not_confirmed")
            snap = _Snap.of(source, self.interval_minutes(source))
            # a lease: a crash during the fetch never makes the source due again at once
            source.next_fetch_at = now + timedelta(minutes=snap.interval_minutes)
            source.last_fetched_at = now
            source.updated_at = now
        started = self._monotonic()
        decision = await self._robots.check(snap.url)
        if not decision.allowed:
            read = _Read(FetchReport("robots", error=decision.reason))
        else:
            read = await self._read(snap, decision, deadline)
        stored = (0, 0)
        if read.candidates:
            stored = await self._store(snap, read.candidates)
        report = replace(read.report, new_items=stored[0], ignored=stored[1])
        await self._finish(snap, read, report, decision, started)
        return report

    async def _read(self, snap: _Snap, decision: RobotsDecision, deadline: float | None) -> _Read:
        try:
            if snap.kind == SourceKind.RSS.value:
                return await self._read_feed(snap)
            return await self._read_web(snap, decision, deadline)
        except FetchError as exc:
            status = "blocked" if exc.kind == "blocked" else "error"
            return _Read(
                FetchReport(
                    status, http_status=exc.status, error=str(exc)[:500],
                    retry_after=exc.retry_after,
                )
            )  # fmt: skip
        except FeedParseError as exc:
            return _Read(FetchReport("parse_error", error=str(exc)[:500]))

    async def _read_feed(self, snap: _Snap) -> _Read:
        cfg = self._cfg.pipeline
        result = await self._fetcher.fetch(
            snap.url, etag=snap.etag, last_modified=snap.last_modified, accept=FEED_ACCEPT
        )
        if result.not_modified:
            return _Read(
                FetchReport("not_modified", http_status=result.status),
                etag=snap.etag,
                last_modified=snap.last_modified,
            )
        feed = parse_feed(
            result.body, result.url, cfg.sources.max_entries_per_fetch, result.content_type
        )
        candidates: list[Candidate] = []
        skipped: Counter[str] = Counter()
        for entry in feed.entries:
            found = from_entry(
                entry,
                feed,
                source_language=snap.language,
                site_name=snap.name,
                policy=self._policy,
                cfg=cfg.articles,
            )
            if isinstance(found, str):
                skipped[found] += 1
            else:
                candidates.append(found)
        if feed.warning:
            skipped["parser_warning"] += 1
        return _Read(
            FetchReport(
                "ok", items=len(feed.entries), http_status=result.status, notes=dict(skipped)
            ),
            candidates=candidates,
            etag=result.etag,
            last_modified=result.last_modified,
        )

    # ---------------------------------------------------------------- web sources
    def _page_gap(self, decision: RobotsDecision) -> float:
        """Seconds between two requests to the site: ours, or robots.txt's Crawl-delay."""
        web = self._cfg.pipeline.sources.web
        return max(web.per_host_delay_seconds, decision.crawl_delay or 0.0)

    async def _read_web(
        self, snap: _Snap, decision: RobotsDecision, deadline: float | None
    ) -> _Read:
        cfg = self._cfg.pipeline
        web, http = cfg.sources.web, cfg.sources.http
        now = self._clock.now()
        meta = dict(snap.meta)
        queue: list[str] = [str(u) for u in meta.get("queue") or []]
        seen: list[str] = [str(k) for k in meta.get("seen") or []]
        gap = self._page_gap(decision)
        not_before = parse_moment(meta.get("next_request_at"))
        if not_before is not None and now < not_before:
            # robots.txt asked for a longer pause than one cycle can wait: not yet
            return _Read(
                FetchReport("ok", notes={"waiting": 1}),
                etag=snap.etag,
                last_modified=snap.last_modified,
                meta=meta,
                next_at=not_before,
            )
        etag, last_modified = snap.etag, snap.last_modified
        notes: Counter[str] = Counter()
        items = 0
        listing_at = parse_moment(meta.get("listing_at"))
        requests = 0
        if (
            not queue
            or listing_at is None
            or now - listing_at >= timedelta(minutes=snap.interval_minutes)
        ):
            listing = await self._fetcher.fetch(
                snap.url, etag=snap.etag, last_modified=snap.last_modified, accept=HTML_ACCEPT
            )
            requests += 1
            meta["listing_at"] = now.isoformat()
            etag, last_modified = listing.etag, listing.last_modified
            if listing.not_modified:
                notes["listing_not_modified"] += 1
            else:
                links = self._listing_links(snap, listing)
                items = len(links)
                queued, seen = await self._new_links(snap, links, seen)
                queue.extend(u for u in queued if u not in queue)
        candidates: list[Candidate] = []
        limit = web.max_links_per_fetch
        while queue and len(candidates) + notes["skipped"] < limit:
            if deadline is not None and self._monotonic() >= deadline:
                break
            if requests and gap > http.max_crawl_delay_seconds:
                # a pause longer than a cycle waits in place: one request per cycle, the
                # next one only after the pause (robots.txt Crawl-delay is respected)
                break
            if requests:
                await self._sleep(gap)
            link = queue.pop(0)
            page_decision = await self._robots.check(link)
            if not page_decision.allowed:
                notes["robots"] += 1
                notes["skipped"] += 1
                continue
            requests += 1
            found = await self._read_page(snap, link)
            if isinstance(found, str):
                notes[found] += 1
                notes["skipped"] += 1
            else:
                candidates.append(found)
        if not queue:
            meta.pop("next_request_at", None)
        elif requests and gap > http.max_crawl_delay_seconds:
            meta["next_request_at"] = (
                self._clock.now() + min(MAX_ROBOTS_DELAY, timedelta(seconds=gap))
            ).isoformat()
        meta["queue"] = queue
        meta["seen"] = seen[-MAX_SEEN_LINKS:]
        next_at = None
        if queue:
            later = parse_moment(meta.get("next_request_at"))
            next_at = max(
                self._clock.now() + timedelta(seconds=QUEUE_RECHECK_SECONDS),
                later or self._clock.now(),
            )
        notes.pop("skipped", None)
        return _Read(
            FetchReport("ok", items=items, notes=dict(notes)),
            candidates=candidates,
            etag=etag,
            last_modified=last_modified,
            meta=meta,
            next_at=next_at,
        )

    def _listing_links(self, snap: _Snap, listing: FetchResult) -> list[str]:
        cfg = self._cfg.pipeline.sources
        page = parse_page(
            decode_html(listing.body, listing.content_type),
            listing.url,
            robots_token=cfg.http.robots_user_agent,
            max_paragraphs=0,
            x_robots_tag=listing.headers.get("x-robots-tag"),
        )
        pattern = LinkPattern(snap.link_pattern) if snap.link_pattern else None
        return article_links(page, listing.url, pattern, cfg.web.max_links_per_fetch * 5)

    async def _new_links(
        self, snap: _Snap, links: Sequence[str], seen: list[str]
    ) -> tuple[list[str], list[str]]:
        """Links not seen before. On the first listing (``first_fetch: baseline``) every link
        only becomes "seen": what the site showed before the source was added is never
        published (D-16)."""
        keyed: list[tuple[str, str]] = []
        for link in links:
            found = canonical(link, self._policy)
            if found is not None:
                keyed.append((found[0], found[1]))
        seen_set = set(seen)
        async with self._db.tx() as repos:
            known = await repos.articles.known_url_keys(key for _, key in keyed)
        fresh = [(url, key) for url, key in keyed if key not in seen_set and key not in known]
        baseline = snap.first and self._cfg.pipeline.sources.first_fetch == "baseline"
        out: list[str] = []
        for url, key in fresh:
            if key in seen_set:
                continue
            seen_set.add(key)
            seen.append(key)
            if not baseline:
                out.append(url)
        return out, seen

    async def _read_page(self, snap: _Snap, link: str) -> Candidate | str:
        cfg = self._cfg.pipeline
        try:
            result = await self._fetcher.fetch(link, accept=HTML_ACCEPT, retries=0)
        except FetchError as exc:
            log.info("page_fetch_failed", extra={"source": snap.id, "error": str(exc)[:200]})
            return f"page_{exc.kind}"
        page = parse_page(
            decode_html(result.body, result.content_type),
            result.url,
            robots_token=cfg.sources.http.robots_user_agent,
            max_paragraphs=cfg.sources.web.body_paragraphs,
            x_robots_tag=result.headers.get("x-robots-tag"),
        )
        if not (page.is_article or page.published is not None or snap.link_pattern):
            return "not_article"  # a category or tag page: no headline of its own
        return from_page(
            page,
            origin=ArticleOrigin.WEB,
            policy=self._policy,
            cfg=cfg.articles,
            source_language=snap.language,
            site_name=snap.name,
        )

    # ---------------------------------------------------------------- an admin's /publish <url>
    async def read_manual(self, article_id: uuid.UUID) -> str | None:
        """Read the page of an admin's ``/publish`` link before its article job goes on.
        None: the job goes on (the page is read, or there was nothing to read); a string: the
        job's outcome, the item was left out and the admins are told why. The rules of a web
        source's page apply: the SSRF guard, robots.txt, the page's own snippet and paywall
        signals (D-17, D-18). A temporary error is retried like any job."""
        async with self._db.tx() as repos:
            article = await repos.articles.get(article_id)
            if article is None or article.origin != ArticleOrigin.MANUAL.value:
                return None
            if (article.meta or {}).get("fetch") != "pending":
                return None
            url = article.url
        cfg = self._cfg.pipeline
        decision = await self._robots.check(url)
        if not decision.allowed:
            return await self._manual_left_out(
                article_id, "robots", "robots.txt این سایت خواندن این صفحه را اجازه نمی‌دهد."
            )
        try:
            result = await self._fetcher.fetch(url, accept=HTML_ACCEPT, retries=0)
        except FetchError as exc:
            if exc.retryable:  # a timeout, a 429 or 5xx: the job is retried (backoff)
                raise RetryLater(f"page_{exc.kind}", delay=exc.retry_after) from None
            return await self._manual_left_out(article_id, exc.kind, _fetch_error_fa(exc))
        page = parse_page(
            decode_html(result.body, result.content_type),
            result.url,
            robots_token=cfg.sources.http.robots_user_agent,
            max_paragraphs=cfg.sources.web.body_paragraphs,
            x_robots_tag=result.headers.get("x-robots-tag"),
        )
        found = from_page(page, origin=ArticleOrigin.MANUAL, policy=self._policy, cfg=cfg.articles)
        if isinstance(found, str):
            return await self._manual_left_out(
                article_id, found, "صفحه عنوان خبر یا نشانی معتبری ندارد."
            )
        now = self._clock.now()
        async with self._db.tx() as repos:
            article = await repos.articles.get_for_update(article_id)
            if article is None or (article.meta or {}).get("fetch") != "pending":
                return None
            other = None
            if found.url_key != article.url_key:  # the page's canonical link
                other = await repos.articles.by_url_key(found.url_key)
            if other is not None:
                article.status = ArticleStatus.IGNORED_DUPLICATE.value
                article.duplicate_of = other.id
                article.status_reason = "the same article is stored already"
                article.meta = {**(article.meta or {}), "fetch": "done"}
                article.processed_at = now
                article.updated_at = now
                await repos.logs.add("duplicate", now, article_id=article.id, of=str(other.id))
            else:
                values = found.row()
                for name in ("origin", "guid", "guid_key", "meta"):
                    values.pop(name)
                for name, value in values.items():
                    setattr(article, name, value)
                article.meta = {**(article.meta or {}), **found.meta, "fetch": "done"}
                article.fetched_at = now
                article.updated_at = now
                await repos.logs.add("manual_page_read", now, article_id=article.id)
                return None
        return "manual:duplicate"  # the admins hear it from tell_manual

    async def tell_manual(self, article_id: uuid.UUID, outcome: str) -> None:
        """An admin's /publish that turned out to be a duplicate: the admins hear it, with the
        way to publish it all the same. (Every other outcome shows itself: the channel, a
        review card, or the note of ``_manual_left_out``.)"""
        if not outcome.startswith(("duplicate", "manual:duplicate")):
            return
        async with self._db.tx() as repos:
            article = await repos.articles.get(article_id)
            if article is None or not is_manual(article) or article.duplicate_of is None:
                return
            other = await repos.articles.get(article.duplicate_of)
            if other is None:
                return
            sid, other_sid = short_id(article.id), short_id(other.id)
            status = texts.STATUS_FA.get(other.status, other.status)
        await self._notifier.send(
            f"🔗 خبرِ لینک /publish تکراری است: همان خبر قبلاً ثبت شده (<code>{other_sid}</code>، "
            f"وضعیت: {esc(status)}). اگر باز هم باید منتشر شود: /approve {sid}",
            everyone=True,
        )

    async def _manual_left_out(self, article_id: uuid.UUID, reason: str, why: str) -> str:
        """The /publish link is not published: the item is REJECTED with the reason, and the
        admins hear why (the admin can send /publish again once the link is fixed)."""
        now = self._clock.now()
        async with self._db.tx() as repos:
            article = await repos.articles.get_for_update(article_id)
            if article is None:
                return "missing"
            article.status = ArticleStatus.REJECTED.value
            article.status_reason = f"manual: {reason}"
            article.meta = {**(article.meta or {}), "fetch": "failed"}
            article.processed_at = now
            article.updated_at = now
            url = article.url
            await repos.logs.add("manual_page_failed", now, article_id=article.id, reason=reason)
        await self._notifier.send(
            f"⛔️ لینک /publish منتشر نمی‌شود: {esc(url)}\n{esc(why)}", everyone=True
        )
        return f"manual:{reason}"

    # ---------------------------------------------------------------- storing
    async def _store(self, snap: _Snap, candidates: Sequence[Candidate]) -> tuple[int, int]:
        """(new items queued, items stored as already seen / too old). The same article from
        two sources, or a feed repeating its entries, is stored once (unique keys)."""
        cfg = self._cfg.pipeline
        baseline = snap.first and cfg.sources.first_fetch == "baseline"
        now = self._clock.now()
        new = ignored = 0
        async with self._db.tx() as repos:
            known = await repos.articles.known_url_keys(c.url_key for c in candidates)
            for candidate in candidates:
                if candidate.url_key in known:
                    continue
                known.add(candidate.url_key)
                source_date, too_old = freshness(candidate.source_date, now, cfg.sources)
                status, reason = ArticleStatus.RECEIVED, None
                if baseline:
                    status, reason = ArticleStatus.IGNORED_OLD, "first fetch (baseline)"
                elif too_old:
                    status, reason = ArticleStatus.IGNORED_OLD, "older than max_age_hours"
                article = await repos.articles.insert(
                    {
                        **candidate.row(),
                        "source_id": snap.id,
                        "scene": snap.scene,
                        "source_date": source_date,
                        "status": status.value,
                        "status_reason": reason,
                        "fetched_at": now,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                if article is None:
                    continue  # the same guid of this source (a changed link) — seen already
                if status is ArticleStatus.RECEIVED:
                    await enqueue_article(repos, article.id, now, cfg.publish.max_attempts)
                    new += 1
                else:
                    ignored += 1
        return new, ignored

    async def _finish(
        self,
        snap: _Snap,
        read: _Read,
        report: FetchReport,
        decision: RobotsDecision,
        started: float,
    ) -> None:
        cfg = self._cfg.pipeline.sources
        now = self._clock.now()
        notices: list[str] = []
        async with self._db.tx() as repos:
            source = await repos.sources.get_for_update(snap.id)
            if source is None:
                return
            await repos.sources.add_health(
                SourceHealth(
                    source_id=snap.id,
                    fetched_at=now,
                    status=report.status,
                    http_status=report.http_status,
                    latency_ms=int((self._monotonic() - started) * 1000),
                    items=report.items,
                    new_items=report.new_items,
                    error=report.error,
                )
            )
            meta = dict(read.meta if read.meta is not None else source.meta or {})
            source.robots_allowed = decision.allowed
            source.robots_checked_at = now
            source.robots_reason = decision.reason[:200]
            interval = timedelta(minutes=snap.interval_minutes)
            if report.status == "robots":
                if meta.get("robots_notified") != decision.reason:
                    meta["robots_notified"] = decision.reason
                    notices.append(
                        f"🤖 منبع «{esc(snap.name)}» (<code>{snap.id}</code>) خوانده نمی‌شود: "
                        f"robots.txt سایت اجازه نمی‌دهد ({esc(decision.reason)}). هر روز دوباره "
                        f"بررسی می‌شود. /source {snap.id}"
                    )
                source.last_error = decision.reason
                unreachable = "unreachable" in decision.reason
                wait = timedelta(hours=1 if unreachable else cfg.http.robots_cache_hours)
                source.next_fetch_at = now + max(interval, wait)
            elif report.failed:
                source.consecutive_failures = snap.failures + 1
                source.last_error = report.error
                minutes = min(
                    cfg.max_backoff_minutes,
                    snap.interval_minutes * 2 ** min(source.consecutive_failures, 16),
                )
                wait = timedelta(minutes=minutes)
                if report.retry_after:
                    wait = max(wait, timedelta(seconds=report.retry_after))
                source.next_fetch_at = now + wait
                if source.consecutive_failures >= cfg.notify_after_failures and not meta.get(
                    "failure_notified"
                ):
                    meta["failure_notified"] = True
                    notices.append(
                        f"⚠️ منبع «{esc(snap.name)}» (<code>{snap.id}</code>) "
                        f"{source.consecutive_failures} بار پشت سر هم خوانده نشد: "
                        f"{esc((report.error or report.status)[:200])}\n"
                        f"تلاش بعدی با فاصلهٔ بیشتر است. جزئیات: /source {snap.id}"
                    )
            else:
                if meta.pop("failure_notified", None):
                    notices.append(
                        f"✅ منبع «{esc(snap.name)}» (<code>{snap.id}</code>) دوباره خوانده شد."
                    )
                meta.pop("robots_notified", None)
                source.consecutive_failures = 0
                source.last_error = None
                source.last_success_at = now
                source.etag = (read.etag or "")[:255] or None
                source.last_modified = (read.last_modified or "")[:64] or None
                source.next_fetch_at = read.next_at or now + interval
            source.meta = meta or None
            source.updated_at = now
            if report.new_items or report.failed:
                await repos.logs.add(
                    "source_fetched", now, level="warning" if report.failed else "info",
                    source=snap.id, status=report.status, new=report.new_items,
                    error=(report.error or None),
                )  # fmt: skip
        for text in notices:
            await self._notifier.send(text)
