"""Duplicate detection levels 1 and 2 (no AI): thresholds checked on labelled pairs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from wanger_study.core.text import tokens
from wanger_study.domain.duplicates import numbers, same_opportunity, same_text, same_title, undated
from wanger_study.domain.normalize import title_key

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


BASE = "The scholarship covers tuition and a monthly stipend of 1200 euros for master students"


def test_text_needs_the_same_numbers_and_direction() -> None:
    a = set(tokens(BASE + " and applications open today"))
    assert same_text(a, a, DEDUP) == 1.0
    other = BASE.replace("1200", "1300") + " and applications open today"
    assert same_text(a, set(tokens(other)), DEDUP) is None
    assert same_text(a, set(tokens(BASE + " and applications close today")), DEDUP) is None


def test_text_jaccard_threshold() -> None:
    other = "The bursary covers travel and a monthly allowance of 1200 euros for exchange students"
    assert same_text(set(tokens(BASE)), set(tokens(BASE + " abroad")), DEDUP) is not None
    assert same_text(set(tokens(BASE)), set(tokens(other)), DEDUP) is None


def test_same_opportunity_ignores_only_the_dates() -> None:
    def same(a: str, b: str) -> bool:
        return same_opportunity(undated(title_key(a)), undated(title_key(b)), DEDUP)

    first = "Example Global Scholarship for master students: deadline 31 January 2027"
    assert same(first, "Example Global Scholarship for master students: deadline 15 March 2027")
    assert not same(first, "Example Global Scholarship for doctoral students: deadline 1 May 2027")
    assert not same("Apply by 1 May 2027", "Apply by 2 May 2027")  # too little to compare
