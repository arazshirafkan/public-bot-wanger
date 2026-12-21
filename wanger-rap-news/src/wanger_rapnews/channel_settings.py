"""Per-channel settings (spec §6): ``source_channel_settings`` / ``destination_settings`` rows
over the config defaults, and the keys admins may change (``/sourcesettings``, ``/destination``)
with strict parsing — every admin input is validated (spec §8)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from enum import Enum
from typing import Any

from wanger_rapnews.config.models import DestinationDefaults, SourceDefaults
from wanger_rapnews.enums import CaptionOverflow, EditBehavior, EditFallback, Mode
from wanger_rapnews.storage.models import DestinationSettings, SourceChannelSettings


class SettingError(ValueError):
    pass


def _row_values(settings: Any) -> dict[str, Any]:
    out = {}
    for f in fields(settings):
        value = getattr(settings, f.name)
        out[f.name] = value.value if isinstance(value, Enum) else value
    return out


_TRUE = {"1", "true", "on", "yes", "روشن", "بله", "فعال"}
_FALSE = {"0", "false", "off", "no", "خاموش", "خیر", "غیرفعال"}


def parse_bool(raw: str) -> bool:
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise SettingError("مقدار باید on یا off باشد")


def _enum(kind: type[Any], *, nullable: bool = False) -> Callable[[str], Any]:
    def parse(raw: str) -> Any:
        value = raw.strip().lower()
        if nullable and value in ("default", "null", "none", "پیش‌فرض"):
            return None
        try:
            return kind(value)
        except ValueError:
            options = ", ".join(m.value for m in kind)
            raise SettingError(f"مقدارهای مجاز: {options}") from None

    return parse


def _int(low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        value = raw.strip()
        if not value.lstrip("-").isdigit() or not low <= int(value) <= high:
            raise SettingError(f"عددی بین {low} و {high}")
        return int(value)

    return parse


def _cta(raw: str) -> str:
    value = " ".join(raw.split())
    if not 1 <= len(value) <= 200:
        raise SettingError("متن CTA باید ۱ تا ۲۰۰ نویسه باشد")
    return value


def _language(raw: str) -> str:
    value = raw.strip().lower()
    if value not in ("fa", "en"):
        raise SettingError("زبان‌های مجاز: fa, en")
    return value


@dataclass(frozen=True, slots=True)
class SourceSettings:
    mode: Mode | None
    preserve_media: bool
    add_source_link: bool
    add_destination_link: bool
    require_review: bool
    edit_behavior: EditBehavior
    priority: int

    @classmethod
    def defaults(cls, d: SourceDefaults) -> SourceSettings:
        return cls(
            mode=d.mode,
            preserve_media=d.preserve_media,
            add_source_link=d.add_source_link,
            add_destination_link=d.add_destination_link,
            require_review=d.require_review,
            edit_behavior=d.edit_behavior,
            priority=d.priority,
        )

    @classmethod
    def of(cls, row: SourceChannelSettings | None, d: SourceDefaults) -> SourceSettings:
        if row is None:
            return cls.defaults(d)
        return cls(
            mode=Mode(row.mode) if row.mode else None,
            preserve_media=row.preserve_media,
            add_source_link=row.add_source_link,
            add_destination_link=row.add_destination_link,
            require_review=row.require_review,
            edit_behavior=EditBehavior(row.edit_behavior),
            priority=row.priority,
        )

    def row_values(self) -> dict[str, Any]:
        return _row_values(self)

    def with_value(self, key: str, raw: str) -> SourceSettings:
        if key not in SOURCE_KEYS:
            raise SettingError(f"کلیدهای مجاز: {', '.join(SOURCE_KEYS)}")
        return replace(self, **{key: SOURCE_KEYS[key](raw)})


SOURCE_KEYS: dict[str, Callable[[str], Any]] = {
    "mode": _enum(Mode, nullable=True),
    "preserve_media": parse_bool,
    "add_source_link": parse_bool,
    "add_destination_link": parse_bool,
    "require_review": parse_bool,
    "edit_behavior": _enum(EditBehavior),
    "priority": _int(0, 100),
}


@dataclass(frozen=True, slots=True)
class DestinationConfig:
    default_mode: Mode
    default_language: str
    auto_publish: bool
    minimum_confidence: int
    minimum_importance: int
    cta_text: str
    caption_overflow: CaptionOverflow
    edit_fallback: EditFallback
    mirror_deletes: bool

    @classmethod
    def defaults(cls, d: DestinationDefaults) -> DestinationConfig:
        return cls(
            default_mode=d.default_mode,
            default_language=d.default_language,
            auto_publish=d.auto_publish,
            minimum_confidence=d.minimum_confidence,
            minimum_importance=d.minimum_importance,
            cta_text=d.cta_text,
            caption_overflow=d.caption_overflow,
            edit_fallback=d.edit_fallback,
            mirror_deletes=d.mirror_deletes,
        )

    @classmethod
    def of(cls, row: DestinationSettings | None, d: DestinationDefaults) -> DestinationConfig:
        if row is None:
            return cls.defaults(d)
        return cls(
            default_mode=Mode(row.default_mode),
            default_language=row.default_language,
            auto_publish=row.auto_publish,
            minimum_confidence=row.minimum_confidence,
            minimum_importance=row.minimum_importance,
            cta_text=row.cta_text,
            caption_overflow=CaptionOverflow(row.caption_overflow),
            edit_fallback=EditFallback(row.edit_fallback),
            mirror_deletes=row.mirror_deletes,
        )

    def row_values(self) -> dict[str, Any]:
        return _row_values(self)

    def with_value(self, key: str, raw: str) -> DestinationConfig:
        if key not in DESTINATION_KEYS:
            raise SettingError(f"کلیدهای مجاز: {', '.join(DESTINATION_KEYS)}")
        return replace(self, **{key: DESTINATION_KEYS[key](raw)})


DESTINATION_KEYS: dict[str, Callable[[str], Any]] = {
    "default_mode": _enum(Mode),
    "default_language": _language,
    "auto_publish": parse_bool,
    "minimum_confidence": _int(0, 100),
    "minimum_importance": _int(0, 100),
    "cta_text": _cta,
    "caption_overflow": _enum(CaptionOverflow),
    "edit_fallback": _enum(EditFallback),
    "mirror_deletes": parse_bool,
}


def effective_mode(source: SourceSettings, destination: DestinationConfig) -> Mode:
    return source.mode or destination.default_mode
