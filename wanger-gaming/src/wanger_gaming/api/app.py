"""Read-only dashboard and API, served by ``serve`` when WANGER_GAMING_DASHBOARD_TOKEN is set.

Every ``/api/*`` route needs ``Authorization: Bearer <token>`` (compared in constant time). Every
decision stays in the bot, where the admin check and the safety rules live. Only counts, titles,
links and scores are shown: never a secret, never a full text. The page keeps the token in
``sessionStorage`` only and has a strict Content-Security-Policy.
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

from wanger_gaming import PHASE, __version__
from wanger_gaming.config.models import AppConfig
from wanger_gaming.db.engine import session_factory
from wanger_gaming.db.repositories import Repositories
from wanger_gaming.domain.admin_settings import LANGUAGES_KEY, PAUSED_KEY
from wanger_gaming.domain.enums import ArticleStatus
from wanger_gaming.domain.server import age
from wanger_gaming.ports import Clock
from wanger_gaming.services.budget import daily_quota, quota_day_start
from wanger_gaming.services.insights import InsightsService
from wanger_gaming.services.server import read_heartbeat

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
STATUSES = tuple(s.value for s in ArticleStatus)


async def _repos(request: Request) -> AsyncIterator[Repositories]:
    async with request.app.state.sessions() as session:
        yield Repositories(session)


Repos = Annotated[Repositories, Depends(_repos)]


def create_app(
    config: AppConfig, engine: AsyncEngine, token: SecretStr, clock: Clock, mode: str = ""
) -> FastAPI:
    secret = token.get_secret_value()
    if len(secret) < 16:
        raise ValueError("WANGER_GAMING_DASHBOARD_TOKEN must be at least 16 characters")
    sessions = session_factory(engine)
    insights = InsightsService(config)
    app = FastAPI(
        title="Wanger Gaming News",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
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
        body = resources.files("wanger_gaming.api").joinpath("static", name).read_bytes()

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
        seen = age(await read_heartbeat(r), now)
        found = await insights.stats(r, now, 1)
        waiting = await r.articles.status_counts()
        return {
            "phase": PHASE,
            "version": __version__,
            "mode": mode,
            "now": now.isoformat(),
            "paused": bool(await r.settings.get(PAUSED_KEY)),
            "server_seconds_ago": None if seen is None else int(seen.total_seconds()),
            "new_24h": found["new"],
            "posts_24h": found["posts"],
            "breaking_24h": len(await r.articles.breaking_since(since)),
            "waiting": waiting.get("pending_review", 0) + waiting.get("held", 0),
            "ai_today": await r.ai_runs.count_since(quota_day_start(now, ai.quota_reset_timezone)),
            "ai_quota": await daily_quota(r, ai),
        }

    @app.get("/api/articles", dependencies=auth)
    async def articles(
        r: Repos,
        status: str = Query("pending_review", max_length=20),
        limit: int = Query(30, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        if status not in STATUSES:
            raise HTTPException(status_code=400, detail=f"status must be one of {STATUSES}")
        out = []
        for a in await r.articles.recent([ArticleStatus(status)], limit):
            base = await r.texts.base(a.base_text_id)
            out.append(
                {
                    "id": a.id,
                    "title": base.title if base else a.title_original,
                    "source": a.source_id,
                    "event_type": a.event_type,
                    "importance": a.importance_score,
                    "confidence": a.confidence_score,
                    "breaking": a.breaking_at is not None,
                    "reason": a.review_reason or a.status_reason,
                    "story": a.story_id,
                    "url": a.url,
                    "fetched_at": a.fetched_at.isoformat(),
                }
            )
        return out

    @app.get("/api/stories", dependencies=auth)
    async def stories(r: Repos, limit: int = Query(30, ge=1, le=100)) -> list[dict[str, Any]]:
        hours = config.pipeline.stories.window_hours
        return [
            {
                "id": s.id,
                "title": s.title,
                "reports": len(s.reports),
                "independent_sources": s.independent_sources,
                "confirmed": s.confirmed,
                "contradictions": len(s.contradictions or []),
            }
            for s in await r.stories.open_since(clock.now() - timedelta(hours=hours), limit)
        ]

    @app.get("/api/sources", dependencies=auth)
    async def sources(r: Repos) -> list[dict[str, Any]]:
        health = await r.sources.all_health()
        out = []
        for s in config.sources.sources:
            h = health.get(s.id)
            last = h.last_success_at if h else None
            out.append(
                {
                    "id": s.id,
                    "name": s.name,
                    "active": s.active,
                    "reliability": s.reliability_score,
                    "state": h.state if h else None,
                    "consecutive_failures": h.consecutive_failures if h else 0,
                    "last_success_at": last.isoformat() if last else None,
                }
            )
        return out

    @app.get("/api/languages", dependencies=auth)
    async def languages(r: Repos) -> list[dict[str, Any]]:
        counts = await r.deliveries.counts(clock.now() - timedelta(hours=24))
        changed = await r.settings.get(LANGUAGES_KEY) or {}
        return [
            {
                "code": code,
                "name": pack.native,
                "enabled": bool(changed.get(code, pack.enabled)),
                "queue": counts.get(code, {}),
            }
            for code, pack in config.languages.languages.items()
        ]

    @app.get("/api/ai", dependencies=auth)
    async def ai_usage(r: Repos, days: int = Query(7, ge=1, le=30)) -> list[dict[str, Any]]:
        usage = await r.ai_runs.usage(clock.now() - timedelta(days=days))
        return [
            {
                "operation": u.operation,
                "calls": u.calls,
                "failed": u.failed,
                "input_tokens": u.input_tokens,
                "output_tokens": u.output_tokens,
            }
            for u in usage
        ]

    @app.get("/api/trends", dependencies=auth)
    async def trending(r: Repos) -> list[dict[str, Any]]:
        found = await insights.trends(r, clock.now(), timedelta(days=1))
        return [{"name": t.name, "count": t.count, "ratio": t.ratio} for t in found]

    @app.get("/api/stats", dependencies=auth)
    async def stats(r: Repos, days: int = Query(7, ge=1, le=30)) -> dict[str, Any]:
        return await insights.stats(r, clock.now(), days)

    @app.get("/api/problems", dependencies=auth)
    async def problems(r: Repos) -> list[dict[str, Any]]:
        return [
            {
                "at": row.created_at.isoformat(),
                "level": row.level,
                "event": row.event,
                "error": str((row.context or {}).get("error") or "")[:300],
            }
            for row in await r.logs.recent(50, ["warning", "error"])
        ]

    return app
