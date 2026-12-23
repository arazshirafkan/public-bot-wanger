"""Spreading the provider's daily quota evenly over the day (from the core). Pure.

A run may use what is "due" by the end of its slot: quota × (part of the day gone + one run
interval), minus what was already used today. Missed runs leave their share to later runs;
the day's total never goes over the quota, so the quota lasts until every reset — every day
of the month.
"""

from __future__ import annotations

import math


def paced_allowance(
    *,
    quota: int,
    used: int,
    elapsed_fraction: float,
    interval_fraction: float,
    per_run_cap: int,
) -> int:
    """Calls this run may make (0 = wait for the next run)."""
    due = quota * min(1.0, max(0.0, elapsed_fraction) + max(0.0, interval_fraction))
    return max(0, min(per_run_cap, math.floor(due) - used, quota - used))


def calls_per_item(
    languages: int, *, items: int, texts_per_call: int, items_per_call: int, checks: bool = True
) -> float:
    """AI requests per item when ``items`` are prepared together. ``languages`` includes English,
    which needs no translation. ``checks``: the AI also checks base texts and translations."""
    factor = 2 if checks else 1
    base = math.ceil(items / items_per_call)
    translated = max(0, languages - 1)
    per_request = max(1, texts_per_call // translated) if translated else 1
    translation = math.ceil(items / per_request) if translated else 0
    return factor * (base + translation) / items
