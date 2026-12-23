"""Inline keyboards for the settings (spec §8: inline keyboards preferred). ``callback_data``
stays far below Telegram's 64-byte limit (``ds:-1001234567890:caption_overflow`` is 33 bytes:
a channel's database id is shorter still).

Phase 2 (D-26): a source's buttons include its language (the channel its posts go to) and its
reliability; a destination's buttons name their channel (``ds:<channel id>:<key>``), because
there is one destination per language."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from wanger_rapnews.bot.texts import EDIT_FA, MODE_FA
from wanger_rapnews.channel_settings import DestinationConfig, SourceSettings
from wanger_rapnews.enums import CaptionOverflow, EditBehavior, EditFallback, Mode, Reliability

MODE_CYCLE: list[Mode | None] = [None, Mode.COPY, Mode.REWRITE, Mode.SUMMARIZE, Mode.SMART]
OVERFLOW_FA = {"separate_text": "متن جدا", "truncate": "کوتاه‌کردن"}
FALLBACK_FA = {"log": "فقط گزارش", "correction": "پیام اصلاحیه"}


def _flag(label: str, value: bool) -> str:
    return f"{label}: {'✅' if value else '⛔️'}"


def source_keyboard(channel_id: int, s: SourceSettings, scene_label: str = "") -> dict[str, Any]:
    """``scene_label``: the source's language as the admins read it («روسی (ru)»)."""
    mode = MODE_FA[s.mode.value] if s.mode else "پیش‌فرض مقصد"

    def button(text: str, key: str) -> dict[str, str]:
        return {"text": text, "callback_data": f"ss:{channel_id}:{key}"}

    return {
        "inline_keyboard": [
            [button(f"حالت: {mode}", "mode")],
            [button(f"زبان و کانال مقصد: {scene_label or s.scene}", "scene")],
            [button(f"اعتبار منبع: {s.reliability.label_fa}", "reliability")],
            [button(_flag("رسانه", s.preserve_media), "preserve_media"),
             button(_flag("بازبینی دستی", s.require_review), "require_review")],
            [button(_flag("لینک منبع", s.add_source_link), "add_source_link"),
             button(_flag("@مقصد", s.add_destination_link), "add_destination_link")],
            [button(f"ویرایش‌ها: {EDIT_FA[s.edit_behavior.value]}", "edit_behavior")],
            [button("اولویت −۱۰", "priority-"), button(f"اولویت {s.priority}", "noop"),
             button("اولویت +۱۰", "priority+")],
        ]
    }  # fmt: skip


def destination_keyboard(channel_id: int, d: DestinationConfig) -> dict[str, Any]:
    def button(text: str, key: str) -> dict[str, str]:
        return {"text": text, "callback_data": f"ds:{channel_id}:{key}"}

    return {
        "inline_keyboard": [
            [button(f"حالت پیش‌فرض: {MODE_FA[d.default_mode.value]}", "default_mode")],
            [button(_flag("انتشار خودکار", d.auto_publish), "auto_publish")],
            [button(f"کپشن بلند: {OVERFLOW_FA[d.caption_overflow.value]}", "caption_overflow")],
            [button(f"خطای ویرایش: {FALLBACK_FA[d.edit_fallback.value]}", "edit_fallback")],
            [button(_flag("حذف در مقصد با /markdeleted", d.mirror_deletes), "mirror_deletes")],
        ]
    }


def next_in(values: list[Any], current: Any) -> Any:
    index = values.index(current) if current in values else -1
    return values[(index + 1) % len(values)]


def cycle_source(
    s: SourceSettings, key: str, languages: Sequence[str] = ("fa",)
) -> tuple[str, str] | None:
    """The (key, raw value) a source button sets; None for an unknown button."""
    if key == "mode":
        nxt = next_in(MODE_CYCLE, s.mode)
        return "mode", nxt.value if nxt else "default"
    if key == "scene":
        return key, next_in(list(languages), s.scene)
    if key == "reliability":
        return key, next_in(list(Reliability), s.reliability).value
    if key in ("preserve_media", "require_review", "add_source_link", "add_destination_link"):
        return key, "off" if getattr(s, key) else "on"
    if key == "edit_behavior":
        return key, next_in(list(EditBehavior), s.edit_behavior).value
    if key in ("priority+", "priority-"):
        step = 10 if key.endswith("+") else -10
        return "priority", str(max(0, min(100, s.priority + step)))
    return None


def cycle_destination(d: DestinationConfig, key: str) -> tuple[str, str] | None:
    if key == "default_mode":
        return key, next_in(list(Mode), d.default_mode).value
    if key in ("auto_publish", "mirror_deletes"):
        return key, "off" if getattr(d, key) else "on"
    if key == "caption_overflow":
        return key, next_in(list(CaptionOverflow), d.caption_overflow).value
    if key == "edit_fallback":
        return key, next_in(list(EditFallback), d.edit_fallback).value
    return None
