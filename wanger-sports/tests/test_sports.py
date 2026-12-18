"""Rule-based sport classification (no AI): sport, competition, hashtags."""

from __future__ import annotations

import pytest

from wanger_sports.domain.sports import SportClassifier

from .conftest import make_config

CONFIG = make_config()
CLASSIFIER = SportClassifier(CONFIG.sports, CONFIG.pipeline.classification)


@pytest.mark.parametrize(
    ("title", "body", "sport", "competition"),
    [
        ("Arsenal beat Chelsea in the Premier League", "", "football", "premier_league"),
        ("Lakers win as LeBron scores 40 in NBA thriller", "", "basketball", "nba"),
        ("Verstappen takes pole for the Formula 1 finale", "", "formula1", None),
        ("Bagnaia leads MotoGP practice", "", "motogp", None),
        ("Usyk keeps WBC belt", "The boxer won on points.", "boxing", None),
        ("UFC 310: Pereira knocks out rival", "", "mma", "ufc"),
        ("Djokovic withdraws from Wimbledon", "tennis star", "tennis", "wimbledon"),
        ("England bowled out for 150 in the Test", "cricket", "cricket", None),
        ("Chiefs quarterback throws three touchdowns", "NFL", "american_football", None),
        ("Table tennis: ITTF world tour final", "", "table_tennis", None),
        ("Counter-Strike major: Vitality win", "esports", "esports", None),
        ("پرسپولیس در لیگ برتر خلیج فارس پیروز شد", "", "football", "persian_gulf_pro_league"),
        ("تیم ملی والیبال ایران به فینال رسید", "", "volleyball", None),
        ("Littler wins the world darts title", "", "other", None),
    ],
)
def test_multi_sport_feed(title: str, body: str, sport: str, competition: str | None) -> None:
    result = CLASSIFIER.classify(title, body)
    assert (result.sport, result.competition) == (sport, competition), result.explain()


def test_single_sport_feed_keeps_its_sport() -> None:
    result = CLASSIFIER.classify("Coach praises his players", "", default_sport="football")
    assert result.sport == "football" and result.reason == "source_default"
    # one mention of another sport is not enough to override the source …
    result = CLASSIFIER.classify("Golf day for the squad", "", default_sport="football")
    assert result.sport == "football" and result.reason == "source_default_kept"
    # … a clearly different sport is
    result = CLASSIFIER.classify(
        "Cricket: England bowled out for 150", "", default_sport="football"
    )
    assert result.sport == "cricket" and result.reason == "keywords"


def test_feed_tags_count() -> None:
    assert CLASSIFIER.classify("Big night in Madrid", "", ["Basketball"]).sport == "basketball"


def test_source_league_is_the_default_competition() -> None:
    result = CLASSIFIER.classify(
        "Trade deadline moves", "", default_sport="basketball", default_competition="nba"
    )
    assert result.competition == "nba" and result.hashtags == ["بسکتبال", "NBA"]


def test_hashtags() -> None:
    assert CLASSIFIER.hashtags("football", "premier_league") == ["فوتبال", "لیگ_برتر_انگلیس"]
    assert CLASSIFIER.hashtags("other", None) == ["ورزش"]
    assert len(CLASSIFIER.hashtags("football", "champions_league")) <= 3


def test_explainable() -> None:
    result = CLASSIFIER.classify("Arsenal beat Chelsea", "")
    assert "sport:football" in result.matched and result.scores["football"] >= 2
