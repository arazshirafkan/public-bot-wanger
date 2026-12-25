"""The read-only web dashboard under ``/dashboard`` (Phase 6, docs/DECISIONS.md D-49).

Off unless ``WANGER_RAPNEWS_DASHBOARD_TOKEN`` (32–256 characters) is set: then no route exists
and ``/dashboard`` is a plain 404. With it:

* **Login** with the token in a form (POST, at most 4 KB, compared in constant time). A good one
  gets a session cookie ``wr_dash=<expiry>.<HMAC-SHA256>``, signed with a key derived from the
  token (a new token ends every session): HttpOnly, Secure (``dashboard.secure_cookie``),
  SameSite=Strict, Path=/dashboard, for ``dashboard.session_hours``. The server stores nothing.
* **Failed logins** per address: ``dashboard.max_failures`` within ``dashboard.lockout_minutes``
  and that address gets 429 until the oldest failure is older than the window. D-61: kept in the
  database (``settings`` rows ``dashboard.fail.<HMAC of the address>``, never the address
  itself), so a restart never lifts a lock; when the database fails, the in-memory count decides.
  ``X-Forwarded-For`` is never trusted: behind a proxy every request shares one address, so the
  lock is then for everyone — the token still never leaks.
* **Every response** has a strict Content-Security-Policy (no script at all; style from
  ``/dashboard/dashboard.css`` only; forms only to this site; no frames), nosniff, no referrer,
  no-store and DENY framing. Templates (``templates/dashboard/``) are Jinja2 with autoescape on;
  a link is printed only when it is http(s).
* **Read only:** the pages show what the bot has done; every decision stays in the Telegram bot
  (the admin check, the review cards). A cross-site form post is refused (``Sec-Fetch-Site``),
  and with SameSite=Strict it would carry no cookie anyway.

Open it through an SSH tunnel (``deploy/docker-compose.yml`` publishes the app on 127.0.0.1
only) or behind a TLS proxy — never as plain HTTP on the internet."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs

import jinja2
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from wanger_rapnews import __version__
from wanger_rapnews.config.models import DashboardConfig
from wanger_rapnews.core.text import to_persian_digits
from wanger_rapnews.observability.dashboard import PAGES, DashboardData, Page
from wanger_rapnews.ports import Clock

log = logging.getLogger("wanger_rapnews.dashboard")

PREFIX = "/dashboard"
COOKIE = "wr_dash"
#: the session key is HMAC(token, this): the cookie never contains the token or its hash
SESSION_CONTEXT = b"wanger-rapnews/dashboard/session/v1"
COOKIE_SHAPE = re.compile(r"[0-9]{1,12}\.[0-9a-f]{64}")
MAX_FORM_BYTES = 4096
#: failed-login memory: at most this many addresses (the oldest is forgotten first)
MAX_ADDRESSES = 1024
#: D-61: an address is stored as HMAC(key, address); the key is HMAC(token, this)
LOGIN_CONTEXT = b"wanger-rapnews/dashboard/login/v1"
CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'none'"
)
HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "X-Robots-Tag": "noindex, nofollow",
}
FILTERED = ("news", "events")


class SessionSigner:
    """Stateless sessions: ``<expiry>.<HMAC(key, expiry)>``; nothing to store or clean up."""

    def __init__(self, token: str, hours: float, clock: Clock) -> None:
        self._token = token.encode()
        self._key = hmac.new(self._token, SESSION_CONTEXT, hashlib.sha256).digest()
        self.seconds = int(hours * 3600)
        self._clock = clock

    def token_ok(self, given: str) -> bool:
        return hmac.compare_digest(given.encode("utf-8", "replace"), self._token)

    def issue(self) -> str:
        expiry = int(self._clock.now().timestamp()) + self.seconds
        return f"{expiry}.{self._sign(expiry)}"

    def valid(self, value: str | None) -> bool:
        if not value or not COOKIE_SHAPE.fullmatch(value):
            return False
        raw, _, signature = value.partition(".")
        expiry = int(raw)
        now = int(self._clock.now().timestamp())
        if expiry <= now or expiry > now + self.seconds:
            return False
        return hmac.compare_digest(signature, self._sign(expiry))

    def _sign(self, expiry: int) -> str:
        return hmac.new(self._key, str(expiry).encode(), hashlib.sha256).hexdigest()


class LoginLimiter:
    """Failed logins per address, in memory: ``max_failures`` within ``window`` locks the address
    out until the oldest of them leaves the window. A good login clears the address."""

    def __init__(self, max_failures: int, window: timedelta, clock: Clock) -> None:
        self._max = max_failures
        self._window = window
        self._clock = clock
        self._failures: dict[str, list[datetime]] = {}

    def retry_after(self, address: str) -> int:
        """Seconds until this address may try again; 0 = now."""
        recent = self._recent(address)
        if len(recent) < self._max:
            return 0
        until = recent[-self._max] + self._window
        return max(1, int((until - self._clock.now()).total_seconds()) + 1)

    def failed(self, address: str) -> None:
        recent = self._recent(address)
        recent.append(self._clock.now())
        self._failures.pop(address, None)
        self._failures[address] = recent[-self._max :]  # most recent last in the dict
        while len(self._failures) > MAX_ADDRESSES:
            self._failures.pop(next(iter(self._failures)))

    def succeeded(self, address: str) -> None:
        self._failures.pop(address, None)

    def _recent(self, address: str) -> list[datetime]:
        cutoff = self._clock.now() - self._window
        kept = [moment for moment in self._failures.get(address, []) if moment > cutoff]
        if not kept:
            self._failures.pop(address, None)
        return kept


class LoginStore(Protocol):
    """D-61: where failed logins are kept (``DashboardData``: the ``settings`` table)."""

    async def login_failures(self, name: str) -> list[float]: ...

    async def add_login_failure(
        self, name: str, keep: int, window: timedelta, limit: int
    ) -> list[float]: ...

    async def clear_login_failures(self, name: str) -> None: ...


class StoredLoginLimiter:
    """D-61: ``LoginLimiter``'s rule, kept in the database so a restart never lifts a lock. An
    address is stored only as an HMAC keyed by the token (a new token starts afresh). The
    in-memory limiter counts too: when the database fails, it decides alone (logged, without
    the error's text)."""

    def __init__(
        self,
        max_failures: int,
        window: timedelta,
        clock: Clock,
        store: LoginStore,
        token: str,
    ) -> None:
        self._max = max_failures
        self._window = window
        self._clock = clock
        self._store = store
        self._key = hmac.new(token.encode(), LOGIN_CONTEXT, hashlib.sha256).digest()
        self._memory = LoginLimiter(max_failures, window, clock)

    def name(self, address: str) -> str:
        return hmac.new(self._key, address.encode(), hashlib.sha256).hexdigest()[:40]

    async def retry_after(self, address: str) -> int:
        """Seconds until this address may try again; 0 = now."""
        wait = self._memory.retry_after(address)
        try:
            recent = await self._recent(address)
        except Exception as exc:  # the database: the in-memory count decides
            log.warning("dashboard_login_store_failed", extra={"error": type(exc).__name__})
            return wait
        if len(recent) < self._max:
            return wait
        until = recent[-self._max] + self._window.total_seconds()
        return max(wait, 1, int(until - self._clock.now().timestamp()) + 1)

    async def failed(self, address: str) -> None:
        self._memory.failed(address)
        try:
            await self._store.add_login_failure(
                self.name(address), self._max, self._window, MAX_ADDRESSES
            )
        except Exception as exc:
            log.warning("dashboard_login_store_failed", extra={"error": type(exc).__name__})

    async def succeeded(self, address: str) -> None:
        self._memory.succeeded(address)
        try:
            await self._store.clear_login_failures(self.name(address))
        except Exception as exc:
            log.warning("dashboard_login_store_failed", extra={"error": type(exc).__name__})

    async def _recent(self, address: str) -> list[float]:
        cutoff = (self._clock.now() - self._window).timestamp()
        moments = await self._store.login_failures(self.name(address))
        return sorted(moment for moment in moments if moment > cutoff)


def safe_url(value: Any) -> str | None:
    """A link the page may print: http(s), short, nothing that could leave the attribute."""
    if not isinstance(value, str) or len(value) > 2000:
        return None
    if not value.startswith(("https://", "http://")):
        return None
    if any(c in value for c in "\"'<>\\` \t\r\n"):
        return None
    return value


def secured(response: Response) -> Response:
    for name, value in HEADERS.items():
        response.headers[name] = value
    return response


def same_site(request: Request) -> bool:
    """A form post from another site is refused (``Sec-Fetch-Site``; old browsers send none)."""
    return request.headers.get("sec-fetch-site") in (None, "same-origin", "none")


async def form_token(request: Request) -> str | None:
    """``token`` from a small urlencoded form; None for anything else."""
    kind = request.headers.get("content-type", "")
    if not kind.startswith("application/x-www-form-urlencoded"):
        return None
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > MAX_FORM_BYTES:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_FORM_BYTES:
            return None
    try:
        fields = parse_qs(body.decode("utf-8"), max_num_fields=4)
    except (UnicodeDecodeError, ValueError):
        return None
    values = fields.get("token") or []
    return values[0].strip() if len(values) == 1 else None


class Dashboard:
    def __init__(
        self,
        data: DashboardData,
        cfg: DashboardConfig,
        token: str,
        clock: Clock,
        templates_dir: Path,
        languages: tuple[str, ...] = (),
    ) -> None:
        self._data = data
        self._cfg = cfg
        self._signer = SessionSigner(token, cfg.session_hours, clock)
        self._limiter = StoredLoginLimiter(  # D-61: kept in the database
            cfg.max_failures, timedelta(minutes=cfg.lockout_minutes), clock, data, token
        )
        self._languages = languages
        folder = templates_dir / "dashboard"
        self._env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(folder),
            autoescape=True,
            undefined=jinja2.StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self._env.filters["safe_url"] = safe_url
        self._css = (folder / "dashboard.css").read_bytes()
        self.router = self._routes()

    # ---------------------------------------------------------------- routes
    def _routes(self) -> APIRouter:
        router = APIRouter(prefix=PREFIX)
        data = self._data
        pages: dict[str, Callable[[Request], Awaitable[Page]]] = {
            "": lambda request: data.overview(),
            "news": lambda request: data.news(data.scene(request.query_params.get("scene"))),
            "review": lambda request: data.review(),
            "events": lambda request: data.events(data.scene(request.query_params.get("scene"))),
            "sources": lambda request: data.sources(),
            "corrections": lambda request: data.corrections(),
            "routes": lambda request: data.routes(),
        }

        @router.get("/login")
        async def login_page(request: Request) -> Response:
            if self._signed_in(request):
                return self._redirect(PREFIX)
            return self._render("login.html.j2", error=None)

        @router.post("/login")
        async def login(request: Request) -> Response:
            if not same_site(request):
                return secured(Response("forbidden", status_code=403))
            address = request.client.host if request.client else "unknown"
            wait = await self._limiter.retry_after(address)
            if wait:
                minutes = to_persian_digits(str(max(1, -(-wait // 60))))
                response = self._render(
                    "login.html.j2",
                    status=429,
                    error=f"تلاش‌های ناموفق زیاد بود؛ {minutes} دقیقهٔ دیگر دوباره امتحان کنید.",
                )
                response.headers["Retry-After"] = str(wait)
                return response
            token = await form_token(request)
            if token is None or not self._signer.token_ok(token):
                await self._limiter.failed(address)
                log.warning("dashboard_login_refused", extra={"client": address})
                return self._render("login.html.j2", status=401, error="توکن درست نیست.")
            await self._limiter.succeeded(address)
            log.info("dashboard_login", extra={"client": address})
            response = self._redirect(PREFIX)
            response.set_cookie(
                COOKIE,
                self._signer.issue(),
                max_age=self._signer.seconds,
                path=PREFIX,
                secure=self._cfg.secure_cookie,
                httponly=True,
                samesite="strict",
            )
            return response

        @router.post("/logout")
        async def logout(request: Request) -> Response:
            if not same_site(request):
                return secured(Response("forbidden", status_code=403))
            response = self._redirect(f"{PREFIX}/login")
            response.delete_cookie(
                COOKIE,
                path=PREFIX,
                secure=self._cfg.secure_cookie,
                httponly=True,
                samesite="strict",
            )
            return response

        @router.get("/dashboard.css")
        async def stylesheet() -> Response:
            return secured(Response(self._css, media_type="text/css; charset=utf-8"))

        for slug, load in pages.items():
            router.add_api_route(
                f"/{slug}" if slug else "",
                self._page_handler(slug, load),
                methods=["GET"],
                name=f"dashboard_{slug or 'overview'}",
            )
        return router

    def _page_handler(
        self, slug: str, load: Callable[[Request], Awaitable[Page]]
    ) -> Callable[[Request], Awaitable[Response]]:
        async def handler(request: Request) -> Response:
            if not self._signed_in(request):
                return self._redirect(f"{PREFIX}/login")
            page = await load(request)
            filters = None
            if slug in FILTERED:
                current = self._data.scene(request.query_params.get("scene"))
                filters = [("", "همه", current is None)] + [
                    (code, code, code == current) for code in self._languages
                ]
            return self._render(
                "page.html.j2", page=page, current=slug, pages=PAGES, filters=filters
            )

        return handler

    # ---------------------------------------------------------------- helpers
    def _signed_in(self, request: Request) -> bool:
        return self._signer.valid(request.cookies.get(COOKIE))

    def _render(self, template: str, *, status: int = 200, **context: Any) -> Response:
        html = self._env.get_template(template).render(version=__version__, **context)
        return secured(HTMLResponse(html, status_code=status))

    @staticmethod
    def _redirect(path: str) -> Response:
        return secured(RedirectResponse(path, status_code=303))
