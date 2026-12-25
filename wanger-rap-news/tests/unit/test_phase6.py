"""Phase 6, the pure parts (docs/DECISIONS.md D-47 … D-50): routing rules and their parsers, why a
translated copy waits for an admin, the dashboard's session cookie, login limiter and links, and
the mother bot's signature. No database, no network."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from datetime import UTC, datetime, timedelta

import pytest

from tests.conftest import make_settings
from wanger_rapnews.api.dashboard import (
    LoginLimiter,
    SessionSigner,
    StoredLoginLimiter,
    safe_url,
)
from wanger_rapnews.ecosystem.mother import batch_body, signature
from wanger_rapnews.processing.routes import (
    Rule,
    RuleError,
    copy_review_reasons,
    digest,
    item_categories,
    match,
    parse_categories,
    parse_importance,
    parse_scenes,
    parse_switch,
)

TOKEN = "t" * 40


class Clock:
    def __init__(self) -> None:
        self.current = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current


# ------------------------------------------------------------------ routing rules (D-47)


def test_a_rule_without_a_condition_takes_every_item_of_its_scenes() -> None:
    rule = Rule(scenes=("fa",))
    assert match(rule, scene="fa", categories=[], breaking=False, importance=None) == "all"
    assert match(rule, scene="ru", categories=[], breaking=True, importance=99) is None


def test_any_one_condition_is_enough() -> None:
    rule = Rule(scenes=("fa", "ru"), categories=("album", "ep"), breaking=True, min_importance=70)
    common = {"scene": "ru", "breaking": False, "importance": None}
    assert match(rule, categories=["single"], **common) is None
    assert match(rule, categories=["ep", "album"], **common) == "category:album"
    assert match(rule, scene="fa", categories=[], breaking=True, importance=None) == "breaking"
    assert match(rule, scene="fa", categories=[], breaking=False, importance=70) == "importance:70"
    assert match(rule, scene="fa", categories=[], breaking=False, importance=69) is None
    assert match(rule, scene="de", categories=["album"], breaking=True, importance=100) is None


def test_the_parsers_refuse_what_they_do_not_know_in_persian() -> None:
    assert parse_categories("album، ep,single album") == ("album", "ep", "single")
    assert parse_categories("all") is None and parse_categories("همه") is None
    with pytest.raises(RuleError, match="دستهٔ ناشناخته"):
        parse_categories("album,albumz")
    with pytest.raises(RuleError):
        parse_categories("  ")
    assert parse_switch("ON") is True and parse_switch("خاموش") is False
    with pytest.raises(RuleError, match="on یا off"):
        parse_switch("maybe")
    assert parse_importance("۷۰") == 70 and parse_importance("0") == 0
    assert parse_importance("off") is None
    for bad in ("101", "-1", "70.5", "²", "١٠١", "x"):
        with pytest.raises(RuleError, match="۰ تا ۱۰۰"):
            parse_importance(bad)
    assert parse_scenes("ru, fa ru", ("fa", "ru")) == ("ru", "fa")
    with pytest.raises(RuleError, match="زبان ناشناخته"):
        parse_scenes("fa,de", ("fa", "ru"))


def test_categories_come_from_the_stored_keyword_classification() -> None:
    assert item_categories({"categories": {"album": ["آلبوم"], "concert": ["کنسرت"]}}) == [
        "album",
        "concert",
    ]
    assert item_categories(None) == [] and item_categories({}) == []


# ------------------------------------------------------------------ translated copies (D-48)


def test_a_translation_waits_for_an_admin_when_the_news_needed_one() -> None:
    assert copy_review_reasons({"categories": {"album": []}}, None, []) == []
    assert copy_review_reasons({"sensitive": {"death": ["درگذشت"]}}, None, []) == ["sensitive"]
    assert "reviewed_news" in copy_review_reasons({}, {"reasons": ["category_semi:x"]}, [])
    assert copy_review_reasons({}, None, ["invented_number"]) == ["invented_number"]


def test_a_digest_changes_with_any_part() -> None:
    assert digest("a", "b") == digest("a", "b") and len(digest("a")) == 32
    assert digest("a", "b") != digest("ab") != digest("a", None, "b")


# ------------------------------------------------------------------ the dashboard (D-49)


def test_a_session_cookie_is_signed_expires_and_never_holds_the_token() -> None:
    clock = Clock()
    signer = SessionSigner(TOKEN, 12, clock)
    cookie = signer.issue()
    assert TOKEN not in cookie and signer.valid(cookie)
    assert hashlib.sha256(TOKEN.encode()).hexdigest() not in cookie
    expiry, _, sig = cookie.partition(".")
    for forged in (
        f"{int(expiry) + 60}.{sig}",  # a longer life with the old signature
        f"{expiry}.{'0' * 64}",
        f"{expiry}.{sig.upper()}",
        f"{expiry}{sig}",
        "",
        None,
        "٣" * 10 + "." + sig,
    ):
        assert not signer.valid(forged), forged
    assert not SessionSigner("u" * 40, 12, clock).valid(cookie)  # a new token ends every session
    clock.current += timedelta(hours=12)
    assert not signer.valid(cookie)
    assert signer.token_ok(TOKEN) and not signer.token_ok(TOKEN[:-1]) and not signer.token_ok("")


def test_the_login_limiter_locks_an_address_for_its_window() -> None:
    clock = Clock()
    limiter = LoginLimiter(3, timedelta(minutes=15), clock)
    for _ in range(3):
        assert limiter.retry_after("a") == 0
        limiter.failed("a")
    assert 0 < limiter.retry_after("a") <= 15 * 60 + 1
    assert limiter.retry_after("b") == 0  # another address is not locked
    clock.current += timedelta(minutes=15, seconds=1)
    assert limiter.retry_after("a") == 0
    limiter.failed("a")
    limiter.succeeded("a")
    assert limiter.retry_after("a") == 0


class DownStore:
    """D-61: a database that is down (its error has a URL that must never be logged)."""

    async def login_failures(self, name: str) -> list[float]:
        raise OSError("connection refused: postgresql://rap:secret-pw@db/rap")

    async def add_login_failure(
        self, name: str, keep: int, window: timedelta, limit: int
    ) -> list[float]:
        raise OSError("connection refused: postgresql://rap:secret-pw@db/rap")

    async def clear_login_failures(self, name: str) -> None:
        raise OSError("connection refused: postgresql://rap:secret-pw@db/rap")


async def test_without_the_database_the_login_lock_holds_in_memory(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    limiter = StoredLoginLimiter(3, timedelta(minutes=15), clock, DownStore(), TOKEN)
    with caplog.at_level(logging.WARNING, logger="wanger_rapnews.dashboard"):
        for _ in range(3):
            assert await limiter.retry_after("a") == 0
            await limiter.failed("a")
        assert 0 < await limiter.retry_after("a") <= 15 * 60 + 1
        assert await limiter.retry_after("b") == 0
        await limiter.succeeded("a")
        assert await limiter.retry_after("a") == 0
    assert [r.getMessage() for r in caplog.records].count("dashboard_login_store_failed") == 10
    assert all("secret" not in str(r.__dict__) for r in caplog.records)


def test_a_stored_address_is_only_an_hmac_keyed_by_the_token() -> None:
    clock = Clock()
    one = StoredLoginLimiter(3, timedelta(minutes=15), clock, DownStore(), TOKEN)
    renewed = StoredLoginLimiter(3, timedelta(minutes=15), clock, DownStore(), TOKEN + "x")
    name = one.name("10.0.0.1")
    assert re.fullmatch(r"[0-9a-f]{40}", name) and name == one.name("10.0.0.1")
    assert name not in (one.name("10.0.0.2"), renewed.name("10.0.0.1"))


def test_only_plain_http_links_are_printed() -> None:
    assert safe_url("https://t.me/rap_dest/5") == "https://t.me/rap_dest/5"
    for bad in ("javascript:alert(1)", "data:text/html,x", "//evil", 'https://x/"><b>', None, 5):
        assert safe_url(bad) is None


def test_settings_refuse_a_weak_dashboard_token() -> None:
    assert make_settings(dashboard_token="x" * 31).dashboard_problems()
    assert make_settings(dashboard_token="x" * 31 + "!").dashboard_problems()
    good = make_settings(dashboard_token="x" * 32)
    assert not good.dashboard_problems() and good.dashboard_enabled
    assert "x" * 32 in good.secrets()  # redacted in logs
    assert not make_settings().dashboard_enabled


# ------------------------------------------------------------------ the mother bot (D-50)


def test_the_signature_covers_the_timestamp_and_the_exact_body() -> None:
    moment = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    body = batch_body([{"id": "e1", "type": "news.published", "text": "سلام"}], moment)
    data = json.loads(body)
    assert data["bot"] == "wanger-rap-news" and data["version"] == 1
    assert "سلام" in body.decode()  # UTF-8, not \\u escapes
    sig = signature(b"k" * 32, "1798113600", body)
    expected = hmac.new(b"k" * 32, b"1798113600." + body, hashlib.sha256).hexdigest()
    assert sig == f"sha256={expected}"
    assert signature(b"k" * 32, "1798113601", body) != sig
    assert signature(b"k" * 32, "1798113600", body + b" ") != sig
