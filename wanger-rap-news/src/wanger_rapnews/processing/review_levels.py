"""The review level of an item from its categories (Phase 5, docs/DECISIONS.md D-42). Pure.

``automatic``: published at once when nothing else needs a human; ``semi``: the admins get the
card and the item is published after ``review.semi_delay_minutes`` unless one rejects it;
``manual``: it waits for an admin's ✅. An item of several categories gets the strictest level,
and every other reason to review (sensitive news, low scores, the post-check …) still applies
at any level: a level only ever adds review. The sensitive categories (death, arrest, legal,
release from custody, injury) are ``manual`` whatever the configuration says (golden rule 8).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from wanger_rapnews.config.models import ReviewConfig
from wanger_rapnews.enums import SENSITIVE_CATEGORIES, Category, ReviewLevel

#: ``settings`` key of /review's changes: {"default": level, "<category>": level}
REVIEW_LEVELS_KEY = "review.levels"
DEFAULT = "default"
#: review reasons (``bot/texts.py`` REASON_FA): ``category_manual:<category>`` …
CATEGORY_MANUAL = "category_manual"
CATEGORY_SEMI = "category_semi"


def parse_level(value: Any) -> ReviewLevel | None:
    try:
        return ReviewLevel(str(value).strip().lower())
    except ValueError:
        return None


def configured_levels(
    cfg: ReviewConfig, overrides: Mapping[str, Any] | None
) -> tuple[ReviewLevel, dict[str, ReviewLevel]]:
    """(the default level, every category's level): pipeline.yaml, then /review's changes —
    the sensitive categories are ``manual`` whatever either says."""
    changes = overrides or {}
    default = parse_level(changes.get(DEFAULT)) or cfg.default_level
    levels: dict[str, ReviewLevel] = {}
    for category in Category:
        level = parse_level(changes.get(category.value)) or cfg.levels.get(category) or default
        if category in SENSITIVE_CATEGORIES:
            level = ReviewLevel.MANUAL
        levels[category.value] = level
    return default, levels


def level_for(
    categories: Iterable[str], cfg: ReviewConfig, overrides: Mapping[str, Any] | None
) -> tuple[ReviewLevel, str | None]:
    """The strictest level among an item's categories and the category that set it; an item
    without a known category gets the default level (category None)."""
    default, levels = configured_levels(cfg, overrides)
    best: ReviewLevel | None = None
    why: str | None = None
    for name in sorted(set(categories)):
        level = levels.get(name)
        if level is not None and (best is None or level.rank > best.rank):
            best, why = level, name
    if best is None:
        return default, None
    return best, why


def item_categories(
    classification: Mapping[str, Any] | None, ai_categories: Sequence[str] | None, cfg: ReviewConfig
) -> list[str]:
    """The rule categories (the keyword classifier) and, when ``review.ai_categories``, the
    AI's — more categories can only make the review stricter."""
    found = [str(c) for c in (classification or {}).get("categories") or []]
    if cfg.ai_categories:
        found.extend(str(c) for c in ai_categories or [])
    return sorted(set(found))


def apply_level(
    reasons: Sequence[str], level: ReviewLevel, category: str | None
) -> tuple[list[str], bool]:
    """(the reasons to review, semi-automatic?). ``manual`` adds a reason; ``semi`` makes an
    item that nothing else holds wait for a veto; with other reasons a human decides anyway."""
    out = list(reasons)
    tag = category or DEFAULT
    if level is ReviewLevel.MANUAL:
        out.append(f"{CATEGORY_MANUAL}:{tag}")
        return list(dict.fromkeys(out)), False
    if level is ReviewLevel.SEMI and not out:
        return [f"{CATEGORY_SEMI}:{tag}"], True
    return out, False


def auto_approve_moment(now: datetime, cfg: ReviewConfig) -> datetime:
    return now + timedelta(minutes=cfg.semi_delay_minutes)


def semi_review(review: dict[str, Any], moment: datetime) -> dict[str, Any]:
    """The ``review`` JSON of a semi-automatic item (its card shows the moment)."""
    return {**review, "level": ReviewLevel.SEMI.value, "auto_at": moment.isoformat()}
