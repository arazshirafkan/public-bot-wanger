"""Duplicate detection levels 1 and 2 (no AI): thresholds checked on labelled pairs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from wanger_trade.domain.duplicates import numbers, same_text, same_title
from wanger_trade.domain.normalize import title_key
from wanger_trade.domain.text import tokens

from .conftest import make_config

DEDUP = make_config().pipeline.dedup
PAIRS: list[dict[str, Any]] = yaml.safe_load(
    (Path(__file__).parent / "fixtures" / "dedup_pairs.yaml").read_text("utf-8")
)["pairs"]


@pytest.mark.parametrize("pair", PAIRS, ids=[p["why"] for p in PAIRS])
def test_title_threshold_on_labelled_pairs(pair: dict[str, Any]) -> None:
    score = same_title(title_key(pair["a"]), title_key(pair["b"]), DEDUP)
    assert (score is not None) is pair["duplicate"], (pair, score)


def test_numbers_keep_sign_decimals_and_unit() -> None:
    assert tokens("GDP -0.2% (+1,250.5) $4.2bn 10-year ۲٫۵٪ −3%") == [
        "gdp", "-0.2%", "+1250.5", "4.2bn", "10", "year", "2.5%", "-3%",
    ]  # fmt: skip
    assert numbers(["gdp", "-0.2%", "4.2bn", "q3"]) == {"-0.2%", "4.2bn", "q3"}


BASE = "The central bank lowered its growth forecast for next year to 1.2% and kept its key rate"


def test_text_needs_the_same_numbers_and_direction() -> None:
    a = set(tokens(BASE + " as oil prices rise"))
    assert same_text(a, a, DEDUP) == 1.0
    assert (
        same_text(a, set(tokens(BASE.replace("1.2%", "1.3%") + " as oil prices rise")), DEDUP)
        is None
    )
    assert same_text(a, set(tokens(BASE + " as oil prices fall")), DEDUP) is None


def test_text_jaccard_threshold() -> None:
    other = (
        "The government lowered its spending plan for next year to 1.2% of output and kept taxes"
    )
    assert same_text(set(tokens(BASE)), set(tokens(BASE + " unchanged")), DEDUP) is not None
    assert same_text(set(tokens(BASE)), set(tokens(other)), DEDUP) is None
