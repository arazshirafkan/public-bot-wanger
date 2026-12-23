"""Duplicate detection levels 1 and 2 (no AI): thresholds checked on labelled pairs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from wanger_gaming.domain.duplicates import numbers, same_text, same_title
from wanger_gaming.domain.normalize import title_key
from wanger_gaming.domain.text import tokens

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
    assert numbers(["gta", "6", "ps5", "2027"]) == {"6", "ps5", "2027"}
    a = set(
        tokens("Fable moves to a new release window in 2027 after long talks inside the studio")
    )
    b = set(
        tokens("Fable moves to a new release window in 2028 after long talks inside the studio")
    )
    assert same_text(a, a, DEDUP) == 1.0
    assert same_text(a, b, DEDUP) is None


def test_text_jaccard_threshold() -> None:
    base = "Capcom confirmed a new Mega Man game with two playable heroes and a co-op mode"
    near = base + " today"
    other = "Sega confirmed a new Sonic game with three playable heroes and an online mode"
    assert same_text(set(tokens(base)), set(tokens(near)), DEDUP) is not None
    assert same_text(set(tokens(base)), set(tokens(other)), DEDUP) is None
