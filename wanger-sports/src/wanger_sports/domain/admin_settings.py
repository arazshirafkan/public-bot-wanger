"""Settings an admin changes from the bot (Phase 6, spec C10), stored in the ``settings`` table
and applied on top of the config files at the start of every run. Pure.

Only a fixed list of keys, each with bounds, can be changed (``OVERRIDES``); safety rules can
never be loosened: ``min_confidence`` stays ≥ 50 (``NEVER_AUTO_BELOW``) and C9 stays.

- ``admin.overrides``: ``{key: value}`` of ``OVERRIDES``
- ``admin.paused``: no channel posts at all (news, results, fixtures, digests) until /resume
- ``admin.sources_off``: source ids switched off (``active: false``, reason "admin")
- ``admin.sports_off``: sport ids whose new items are not published (skipped at the queue)
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from wanger_sports.config.models import NEVER_AUTO_BELOW, AppConfig

OVERRIDES_KEY = "admin.overrides"
PAUSED_KEY = "admin.paused"
SOURCES_OFF_KEY = "admin.sources_off"
SPORTS_OFF_KEY = "admin.sports_off"


@dataclass(frozen=True, slots=True)
class Override:
    key: str
    label_fa: str
    kind: str  # "int" | "choice"
    low: int = 0
    high: int = 100
    choices: tuple[str, ...] = ()

    def parse(self, text: str) -> Any:
        """The value an admin typed, or ValueError (with a Persian message)."""
        text = text.strip().lower()
        if self.kind == "choice":
            if text not in self.choices:
                raise ValueError(f"یکی از: {', '.join(self.choices)}")
            return text
        digits = text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))
        try:
            value = int(digits)
        except ValueError:
            raise ValueError("یک عدد لازم است") from None
        if not self.low <= value <= self.high:
            raise ValueError(f"بین {self.low} و {self.high}")
        return value


OVERRIDES: dict[str, Override] = {
    o.key: o
    for o in (
        Override("mode", "حالت انتشار", "choice", choices=("auto", "semi", "manual")),
        Override("min_confidence", "حداقل اطمینان انتشار خودکار", "int", NEVER_AUTO_BELOW, 100),
        Override("min_importance", "حداقل اهمیت انتشار خودکار", "int", 0, 100),
        Override("breaking", "آستانهٔ اهمیت فوری 🚨", "int", 0, 101),
        Override("breaking_per_hour", "حداکثر فوری در ساعت", "int", 0, 20),
        Override("max_posts", "حداکثر پست در هر اجرا", "int", 0, 30),
        Override("ai_calls", "حداکثر درخواست AI در هر اجرا", "int", 0, 50),
        Override("review_cards", "حداکثر کارت بررسی در هر اجرا", "int", 0, 50),
        Override("daily_hour", "ساعت گزارش روزانه (تهران)", "int", 0, 23),
    )
}


@dataclass(slots=True)
class AdminState:
    overrides: dict[str, Any] = field(default_factory=dict)
    paused: bool = False
    sources_off: list[str] = field(default_factory=list)
    sports_off: list[str] = field(default_factory=list)

    @classmethod
    def of(cls, values: Mapping[str, Any]) -> AdminState:
        raw = values.get(OVERRIDES_KEY) or {}
        overrides = {}
        for key, value in raw.items() if isinstance(raw, dict) else ():
            spec = OVERRIDES.get(key)
            if spec is None:
                continue
            try:  # a stored value is checked again (never trust a row blindly)
                overrides[key] = spec.parse(str(value))
            except ValueError:
                continue
        return cls(
            overrides=overrides,
            paused=bool(values.get(PAUSED_KEY)),
            sources_off=sorted({str(s) for s in values.get(SOURCES_OFF_KEY) or []}),
            sports_off=sorted({str(s) for s in values.get(SPORTS_OFF_KEY) or []}),
        )

    @property
    def empty(self) -> bool:
        return not (self.overrides or self.paused or self.sources_off or self.sports_off)


def apply(config: AppConfig, state: AdminState) -> AppConfig:
    """The config of this run: the files plus the admin's changes."""
    if state.empty:
        return config
    o = state.overrides
    p = config.pipeline
    editorial = config.editorial
    if "mode" in o:
        editorial = editorial.model_copy(update={"default_mode": o["mode"]})
    auto = editorial.auto_publish.model_copy(
        update={k: o[k] for k in ("min_confidence", "min_importance") if k in o}
    )
    review = editorial.review.model_copy(
        update={"max_cards_per_run": o["review_cards"]} if "review_cards" in o else {}
    )
    editorial = editorial.model_copy(update={"auto_publish": auto, "review": review})
    if "breaking" in o:
        editorial = editorial.model_copy(update={"breaking_importance_at_least": o["breaking"]})
    breaking = p.breaking.model_copy(
        update={
            **({"importance_at_least": o["breaking"]} if "breaking" in o else {}),
            **({"max_per_hour": o["breaking_per_hour"]} if "breaking_per_hour" in o else {}),
        }
    )
    posts = 0 if state.paused else o.get("max_posts", p.publish.max_posts_per_run)
    publish = p.publish.model_copy(update={"max_posts_per_run": posts})
    ai = p.ai.model_copy(update={"max_calls_per_run": o["ai_calls"]} if "ai_calls" in o else {})
    data = p.sports_data
    if state.paused:  # no result or fixtures posts either
        data = data.model_copy(update={"result_posts": False, "fixtures_post_hour": None})
    digest = p.digest.model_copy(
        update={
            **({"daily_hour": o["daily_hour"]} if "daily_hour" in o else {}),
            **({"enabled": False} if state.paused else {}),
        }
    )
    pipeline = p.model_copy(
        update={
            "breaking": breaking,
            "publish": publish,
            "ai": ai,
            "sports_data": data,
            "digest": digest,
        }
    )
    off = set(state.sources_off)
    sources = config.sources
    if off:
        sources = sources.model_copy(
            update={
                "sources": [
                    s.model_copy(update={"active": False, "inactive_reason": "admin: /sources off"})
                    if s.id in off and s.active
                    else s
                    for s in sources.sources
                ]
            }
        )
    return config.model_copy(
        update={"editorial": editorial, "pipeline": pipeline, "sources": sources}
    )
