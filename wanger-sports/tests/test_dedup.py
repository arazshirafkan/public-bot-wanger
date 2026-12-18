"""Duplicate detection levels 1 and 2 (no AI): thresholds checked on labelled pairs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from wanger_sports.domain.duplicates import numbers, same_text, same_title
from wanger_sports.domain.normalize import title_key
from wanger_sports.domain.text import tokens

from .conftest import make_config

DEDUP = make_config().pipeline.dedup
PAIRS: list[dict[str, Any]] = yaml.safe_load(
    (Path(__file__).parent / "fixtures" / "dedup_pairs.yaml").read_text("utf-8")
)["pairs"]


@pytest.mark.parametrize("pair", PAIRS, ids=[p["why"] for p in PAIRS])
def test_title_threshold_on_labelled_pairs(pair: dict[str, Any]) -> None:
    score = same_title(title_key(pair["a"]), title_key(pair["b"]), DEDUP)
    assert (score is not None) is pair["duplicate"], (pair, score)


def test_numbers_must_agree() -> None:
    assert numbers(["arsenal", "2", "1", "u21"]) == {"2", "1", "u21"}
    a = set(tokens("Salah signs new Liverpool contract until 2028 after long talks with the club"))
    b = set(tokens("Salah signs new Liverpool contract until 2029 after long talks with the club"))
    assert same_text(a, a, DEDUP) == 1.0
    assert same_text(a, b, DEDUP) is None


def test_text_jaccard_threshold() -> None:
    base = "Arsenal came from behind to beat Chelsea at the Emirates with two late goals on Sunday"
    near = base + " afternoon"
    other = "Chelsea came from behind to beat Arsenal at Stamford Bridge with two early goals"
    assert same_text(set(tokens(base)), set(tokens(near)), DEDUP) is not None
    assert same_text(set(tokens(base)), set(tokens(other)), DEDUP) is None
