"""Settings an admin changes from the bot: stored in ``settings``, applied on top of the config
files at the start of every run. Pure.

Only a fixed list of keys, each with bounds, can be changed. Safety is never loosened: the
minimum confidence stays >= 50 and the sensitive events always go to a human.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from wanger_gaming.config.models import NEVER_AUTO_BELOW, AppConfig
from wanger_gaming.domain.text import to_ascii_digits

OVERRIDES_KEY = "admin.overrides"
PAUSED_KEY = "admin.paused"
SOURCES_OFF_KEY = "admin.sources_off"
LANGUAGES_KEY = "admin.languages"  # {"de": true, "ru": false}: over languages.yaml → enabled


@dataclass(frozen=True, slots=True)
class Override:
    key: str
    label_fa: str
    low: int = 0
    high: int = 100
    choices: tuple[str, ...] = ()

    def parse(self, text: str) -> Any:
        """The value an admin typed, or ValueError (with a Persian message)."""
        text = to_ascii_digits(text.strip().lower())
        if self.choices:
            if text not in self.choices:
                raise ValueError(f"یکی از: {', '.join(self.choices)}")
            return text
        try:
            value = int(text)
        except ValueError:
            raise ValueError("یک عدد لازم است") from None
        if not self.low <= value <= self.high:
            raise ValueError(f"بین {self.low} و {self.high}")
        return value


OVERRIDES: dict[str, Override] = {
    o.key: o
    for o in (
        Override("mode", "حالت انتشار", choices=("auto", "semi", "manual")),
        Override("min_confidence", "حداقل اطمینان انتشار خودکار", NEVER_AUTO_BELOW, 100),
        Override("min_importance", "حداقل اهمیت انتشار خودکار"),
        Override("max_posts", "حداکثر پست هر زبان در هر اجرا", 0, 30),
        Override("ai_calls", "حداکثر درخواست AI در هر اجرا", 0, 50),
        Override("breaking", "خبر فوری 🚨", choices=("on", "off")),
        Override("digest", "خلاصهٔ روزانه و هفتگی", choices=("on", "off")),
        Override("review_cards", "حداکثر کارت بررسی در هر اجرا", 0, 50),
    )
}


@dataclass(slots=True)
class AdminState:
    overrides: dict[str, Any] = field(default_factory=dict)
    paused: bool = False
    sources_off: list[str] = field(default_factory=list)
    languages: dict[str, bool] = field(default_factory=dict)

    @classmethod
    def of(cls, values: Mapping[str, Any]) -> AdminState:
        raw = values.get(OVERRIDES_KEY)
        overrides = {}
        for key, value in raw.items() if isinstance(raw, dict) else ():
            spec = OVERRIDES.get(key)
            if spec is None:
                continue
            try:  # a stored value is checked again (never trust a row blindly)
                overrides[key] = spec.parse(str(value))
            except ValueError:
                continue
        languages = values.get(LANGUAGES_KEY)
        return cls(
            overrides=overrides,
            paused=bool(values.get(PAUSED_KEY)),
            sources_off=sorted({str(s) for s in values.get(SOURCES_OFF_KEY) or []}),
            languages={str(k): bool(v) for k, v in languages.items()}
            if isinstance(languages, dict)
            else {},
        )


def apply(config: AppConfig, state: AdminState) -> AppConfig:
    """The config of this run: the files plus the admin's changes."""
    if state == AdminState():
        return config
    o = state.overrides
    p, editorial = config.pipeline, config.editorial

    def changed(**keys: str) -> dict[str, Any]:
        return {name: o[key] for name, key in keys.items() if key in o}

    editorial = editorial.model_copy(
        update={
            **changed(default_mode="mode"),
            "auto_publish": editorial.auto_publish.model_copy(
                update=changed(min_confidence="min_confidence", min_importance="min_importance")
            ),
            "review": editorial.review.model_copy(update=changed(max_cards_per_run="review_cards")),
        }
    )
    posts = {"max_posts_per_run": 0} if state.paused else changed(max_posts_per_run="max_posts")
    pipeline = p.model_copy(
        update={
            "publish": p.publish.model_copy(update=posts),
            "ai": p.ai.model_copy(update=changed(max_calls_per_run="ai_calls")),
            "breaking": p.breaking.model_copy(
                update={"enabled": o["breaking"] == "on"} if "breaking" in o else {}
            ),
            "digest": p.digest.model_copy(
                update={"daily": o["digest"] == "on", "weekly": o["digest"] == "on"}
                if "digest" in o
                else {}
            ),
        }
    )
    off = set(state.sources_off)
    sources = config.sources.model_copy(
        update={
            "sources": [
                s.model_copy(update={"active": False, "inactive_reason": "admin: /sources off"})
                if s.id in off and s.active
                else s
                for s in config.sources.sources
            ]
        }
    )
    languages = config.languages.model_copy(
        update={
            "languages": {
                code: pack.model_copy(update={"enabled": state.languages.get(code, pack.enabled)})
                for code, pack in config.languages.languages.items()
            }
        }
    )
    return config.model_copy(
        update={
            "editorial": editorial,
            "pipeline": pipeline,
            "sources": sources,
            "languages": languages,
        }
    )
