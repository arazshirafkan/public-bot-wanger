"""Read-only dashboard + API (Phase 7, spec C15), served by ``serve``.

Every ``/api/*`` route needs ``Authorization: Bearer <WANGER_SPORTS_DASHBOARD_TOKEN>`` (compared in
constant time); without a token the app is not built at all. Read-only by design: every
decision (approve, publish, settings) stays in the bot, where the admin check and the safety
rules live. Only counts, titles, links and scores are shown — never a secret, never full text.
The page (``/``) is three static files with a strict Content-Security-Policy; it keeps the token
in ``sessionStorage`` only.
"""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from datetime import timedelta
from importlib import resources
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from wanger_sports import PHASE, __version__
from wanger_sports.config.models import AppConfig
from wanger_sports.db.engine import session_factory
from wanger_sports.db.repositories import Repositories
from wanger_sports.domain.admin_settings import PAUSED_KEY
from wanger_sports.domain.server import age
from wanger_sports.ports import Clock
from wanger_sports.services.ai_stage import daily_quota, quota_day_start
from wanger_sports.services.insights import InsightsService
from wanger_sports.services.server import read_heartbeat

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}
FILES = {
    "/": ("dashboard.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
STATUSES = (
    "pending_review",
    "held",
    "queued",
    "published",
    "merged",
    "rejected",
    "duplicate",
    "expired",
    "skipped",
    "failed",
    "uncertain",
)


async def _repos(request: Request) -> AsyncIterator[Repositories]:
    async with request.app.state.sessions() as session:
        yield Repositories(session)


Repos = Annotated[Repositories, Depends(_repos)]


def create_app(config: AppConfig, engine: AsyncEngine, token: SecretStr, clock: Clock) -> FastAPI:
    secret = token.get_secret_value()
    if len(secret) < 16:
        raise ValueError("WANGER_SPORTS_DASHBOARD_TOKEN must be at least 16 characters")
    sessions = session_factory(engine)
    insights = InsightsService(config)
    app = FastAPI(
        title="Wanger Sports", version=__version__, docs_url=None, redoc_url=None, openapi_url=None
    )

    async def authorized(request: Request) -> None:
        header = request.headers.get("authorization", "")
        given = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
        if not given or not hmac.compare_digest(given.encode(), secret.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    auth = [Depends(authorized)]
    app.state.sessions = sessions

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        for k, v in HEADERS.items():
            response.headers.setdefault(k, v)
        return response

    for path, (name, media_type) in FILES.items():
        body = resources.files("wanger_sports.api").joinpath("static", name).read_bytes()

        def page(body: bytes = body, media_type: str = media_type) -> Response:
            return Response(content=body, media_type=media_type)

        app.add_api_route(path, page, methods=["GET"], include_in_schema=False)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/overview", dependencies=auth)
    async def overview(r: Repos) -> dict[str, Any]:
        now = clock.now()
        since = now - timedelta(hours=24)
        ai = config.pipeline.ai
        beat = await read_heartbeat(r)
        seen = age(beat, now)
        return {
            "phase": PHASE,
            "version": __version__,
            "now": now.isoformat(),
            "paused": bool(await r.settings.get(PAUSED_KEY)),
            "server_seconds_ago": None if seen is None else int(seen.total_seconds()),
            "statuses_24h": await r.articles.status_counts(since),
            "posts_24h": await r.posts.sent_count(since),
            "sports_24h": await r.articles.counts_by("sport", since),
            "ai_today": await r.ai_runs.count_since(quota_day_start(now, ai.quota_reset_timezone)),
            "ai_quota": await daily_quota(r, ai),
        }

    @app.get("/api/articles", dependencies=auth)
    async def articles(
        r: Repos,
        status: str = Query("pending_review"),
        limit: int = Query(30, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        if status not in STATUSES:
            raise HTTPException(status_code=400, detail=f"status must be one of {STATUSES}")
        out = []
        for a in await r.articles.recent_by_status(status, limit):
            summary = await r.summaries.get(a.summary_id)
            out.append(
                {
                    "id": a.id,
                    "title": summary.title if summary else a.title_original,
                    "source": a.source_id,
                    "sport": a.sport,
                    "event_type": a.event_type,
                    "importance": a.importance_score,
                    "confidence": a.confidence_score,
                    "reason": a.review_reason or a.status_reason,
                    "story": a.story_id,
                    "url": a.url,
                    "fetched_at": a.fetched_at.isoformat(),
                }
            )
        return out

    @app.get("/api/stories", dependencies=auth)
    async def stories(r: Repos, limit: int = Query(20, ge=1, le=100)) -> list[dict[str, Any]]:
        return [
            {
                "id": s.id,
                "title": s.title,
                "sport": s.sport,
                "status": s.status,
                "independent_sources": s.independent_sources,
                "confidence": s.confidence_score,
                "importance": s.importance_score,
                "contradictions": len(s.contradictions or []),
                "last_updated": s.last_updated.isoformat(),
            }
            for s in await r.stories.recent(limit)
        ]

    @app.get("/api/sources", dependencies=auth)
    async def sources(r: Repos) -> list[dict[str, Any]]:
        health = await r.sources.all_health()
        out = []
        for s in config.sources.sources:
            h = health.get(s.id)
            out.append(
                {
                    "id": s.id,
                    "name": s.name,
                    "active": s.active,
                    "reliability": s.reliability_score,
                    "state": h.state if h else None,
                    "consecutive_failures": h.consecutive_failures if h else 0,
                    "last_success_at": h.last_success_at.isoformat()
                    if h and h.last_success_at
                    else None,
                }
            )
        return out

    @app.get("/api/ai", dependencies=auth)
    async def ai_usage(r: Repos, days: int = Query(7, ge=1, le=60)) -> list[dict[str, Any]]:
        usage = await r.ai_runs.usage(clock.now() - timedelta(days=days))
        return [
            {
                "operation": u.operation,
                "calls": u.calls,
                "failed": u.failed,
                "input_tokens": u.input_tokens,
                "output_tokens": u.output_tokens,
                "cost_usd": round(u.cost_usd, 6),
            }
            for u in usage
        ]

    @app.get("/api/trending", dependencies=auth)
    async def trending(r: Repos) -> list[dict[str, Any]]:
        rows = await r.trending.recent(clock.now() - timedelta(hours=24), 20)
        return [
            {
                "name": t.name,
                "kind": t.kind,
                "count": t.count,
                "ratio": round(t.ratio, 1),
                "window_minutes": t.window_minutes,
                "detected_at": t.detected_at.isoformat(),
            }
            for t in rows
        ]

    @app.get("/api/recommend", dependencies=auth)
    async def recommend(
        r: Repos,
        story: int | None = Query(None, ge=1),
        names: str = Query("", max_length=200),
    ) -> list[dict[str, Any]]:
        found = await insights.recommend(r, clock.now(), story_id=story, names=names)
        return [
            {
                "story": x.candidate.story_id,
                "title": x.candidate.title,
                "url": x.candidate.url,
                "shared": list(x.shared),
                "score": x.score,
            }
            for x in found
        ]

    return app
