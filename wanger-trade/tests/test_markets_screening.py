"""Markets, assets, events and what may go out without a human — on the real config/*.yaml."""

from __future__ import annotations

from typing import Any

import pytest

from wanger_trade.config.models import SourceConfig
from wanger_trade.domain.markets import Classification, MarketClassifier, Texts
from wanger_trade.domain.screening import Screener, Screening, percents

from .conftest import make_config, source

CONFIG = make_config()
CLASSIFIER, SCREENER = MarketClassifier(CONFIG), Screener(CONFIG)
MEDIA = source("media", "https://media.example/rss")
CRYPTO = source("coins", "https://coins.example/rss", market="crypto")
OFFICIAL = source(
    "agency", "https://agency.example/rss", market="macro", source_type="official_statistics"
)


def judge(
    title: str,
    body: str = "",
    tags: list[str] | None = None,
    src: SourceConfig = MEDIA,
    url: str = "https://media.example/a",
) -> tuple[Classification, Screening]:
    texts = Texts.of(title, body, tags or [])
    cls = CLASSIFIER.classify(texts, src)
    return cls, SCREENER.screen(texts, tags or [], url, src, cls)


@pytest.mark.parametrize(
    ("title", "market", "event"),
    [
        ("Federal Reserve issues FOMC statement", "macro", "rate_decision"),
        ("US consumer prices rise 0.3% in November", "macro", "economic_data"),
        ("OPEC+ extends production cuts to March", "energy", "opec_supply"),
        ("Spot bitcoin ETFs see $500 million of inflows", "crypto", "etf_flow"),
        ("Ethereum mainnet activates its next network upgrade", "crypto", "protocol_upgrade"),
        ("Gold prices jump 3% to a record high", "metals", "price_move"),
        ("Nvidia quarterly results: shares rise 6%", "stocks", "earnings"),
        ("بانک مرکزی اروپا نرخ بهره را ثابت نگه داشت", "macro", "rate_decision"),
        ("نرخ بیکاری آمریکا به ۴٫۳ درصد رسید", "macro", "economic_data"),
        ("ورود سرمایه ۵۰۰ میلیون دلاری به صندوق‌های قابل معامله بیت‌کوین", "crypto", "etf_flow"),
    ],
)
def test_ordinary_market_news_passes(title: str, market: str, event: str) -> None:
    cls, screening = judge(title)
    assert (cls.market, cls.event.value, screening.verdict.value) == (market, event, "pass"), (
        cls,
        screening,
    )


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        ("Crypto exchange hacked for $40 million", "event:hack_exploit"),
        ("Crypto lender files for bankruptcy", "event:bankruptcy_insolvency"),
        ("SEC sues crypto exchange over token sales", "event:lawsuit_enforcement"),
        ("US announces new tariffs on copper", "event:sanctions_tariffs"),
        ("Bank reportedly in talks to buy crypto exchange", "event:rumor"),
        ("Goldman analysts see gold prices higher next year", "event:analyst_opinion"),
        ("Stablecoin issuer accused of money laundering", "allegation:accused"),
        ("صرافی ارز دیجیتال هک شد", "event:hack_exploit"),
        ("تحلیلگران: قیمت طلا بالاتر می‌رود", "event:analyst_opinion"),
        ("تحریم‌های تازه علیه صادرات نفت", "event:sanctions_tariffs"),
        ("مدیر صرافی ارز دیجیتال به کلاهبرداری متهم شد", "allegation:کلاهبرداری"),
        ("Bitcoin up 7%: buy now", "forbidden:buy now"),
        ("سیگنال بیت‌کوین با سود تضمینی", "forbidden:سود تضمینی"),
    ],
)
def test_sensitive_news_waits_for_a_human(title: str, reason: str) -> None:
    _, screening = judge(title)
    assert screening.verdict.value == "hold", screening
    assert reason in screening.reasons


def test_a_sensitive_body_is_enough() -> None:
    _, screening = judge("Bitcoin ETFs take in $1bn", "The issuer is accused of fraud.")
    assert screening.verdict.value == "hold"


@pytest.mark.parametrize(
    ("title", "extra", "reason"),
    [
        ("Claim your token airdrop now", {}, "promo:"),
        ("Crypto presale raises $5 million", {}, "promo:"),
        ("ایردراپ تازهٔ شبکهٔ سولانا", {}, "promo:"),
        ("Bitcoin casino launches", {"tags": ["Sponsored"]}, "promo_tag:"),
        ("بهترین صرافی ارز دیجیتال", {"tags": ["رپورتاژ"]}, "promo_tag:"),
        ("New crypto wallet", {"url": "https://x.example/press-release/1"}, "promo_url:"),
        ("Bitcoin wallet launches", {"body": "Use our referral code for a bonus."}, "promo:"),
        ("Bitcoin price prediction 2030", {}, "technical:"),
        ("EURUSD technical analysis: key levels", {}, "technical:"),
        ("تحلیل تکنیکال بیت‌کوین", {}, "technical:"),
        ("Morning markets podcast: oil, gold", {}, "roundup:"),
        ("Bitcoin rises 1% on Tuesday", {}, "small_move:1%<5%"),
        ("Bitcoin rises again", {}, "small_move:size not stated"),
        ("Actor wins award for new film", {}, "not_market_news"),
        ("Parliament elects a new speaker", {}, "not_market_news"),
        ("رئیس‌جمهور با همتای خود دیدار کرد", {}, "not_market_news"),
    ],
)
def test_not_news_is_rejected(title: str, extra: dict[str, Any], reason: str) -> None:
    _, screening = judge(title, **extra)
    assert screening.verdict.value == "reject", screening
    assert screening.reasons[0].startswith(reason), screening


def test_a_crypto_feed_is_no_evidence_by_itself() -> None:
    cls, screening = judge("Actor wins award for new film", src=CRYPTO)
    assert cls.market is None and screening.verdict.value == "reject"


def test_official_facts_are_automatic_and_official_warnings_are_held() -> None:
    body = "Prices of imported goods subject to tariffs rose."
    _, facts = judge("Consumer Price Index rises 0.3% in November", body, src=OFFICIAL)
    assert facts.verdict.value == "pass"
    # an official text about an airdrop fraud is not advertising: a human decides
    _, warning = judge("Agency warns of crypto airdrop fraud", src=OFFICIAL)
    assert warning.verdict.value == "hold"


@pytest.mark.parametrize(
    ("text", "assets"),
    [
        ("One of the biggest gas producers will link its bonds", []),
        ("ONE more day of GAS trading, LINK in bio", []),
        ("$LINK joins the index", ["LINK"]),
        ("LINK/USDT pair is added", ["LINK"]),
        ("Chainlink adds a bank", ["LINK"]),
        ("BTC and Ethereum funds", ["BTC", "ETH"]),
        ("btc is not a symbol in lower case", []),
        ("EURUSD at 1.10", ["EUR/USD"]),
        ("بیت‌کوین و اتریوم", ["BTC", "ETH"]),
    ],
)
def test_assets(text: str, assets: list[str]) -> None:
    cls, _ = judge(text)
    assert sorted(cls.assets) == sorted(assets)


def test_hashtags_are_at_most_three() -> None:
    cls, _ = judge("Bitcoin, Ethereum, Solana and XRP ETFs approved")
    assert len(cls.assets) == 4 and cls.hashtags == ["بیت_کوین", "اتریوم", "کریپتو"]


def test_percents() -> None:
    assert percents("up 2.5% then ۳٫۱ درصد, 25 bps, -4 percent") == [2.5, 3.1, 4.0]


def test_a_forecast_inside_a_data_report_is_no_opinion() -> None:
    body = "Analysts had a forecast of 0.2%."
    _, data = judge("Canada October GDP +0.2% vs +0.1% expected", body)
    assert data.verdict.value == "pass"
    _, opinion = judge("Analysts: Canada GDP will grow 2% next year", body)
    assert opinion.verdict.value == "hold"
