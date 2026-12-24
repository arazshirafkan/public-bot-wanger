"""What the owner changed in the bot: kept in ``settings``, read again in every run and laid over
the config files, which are never rewritten. Pure.

Only a fixed list of keys, each with bounds, can be changed. No safety rule can be loosened:
``min_confidence`` stays ≥ 50, and guards, sensitive types and contradictions are not settings.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from wanger_trade.config.models import NEVER_AUTO_BELOW, AppConfig

PAUSED_KEY = "admin.paused"
MARKETS_OFF_KEY = "admin.markets_off"
SOURCES_OFF_KEY = "admin.sources_off"
OVERRIDES_KEY = "admin.overrides"
KEYS = (PAUSED_KEY, MARKETS_OFF_KEY, SOURCES_OFF_KEY, OVERRIDES_KEY)
SWITCHED_OFF = "switched off in the bot (/sources)"
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


@dataclass(frozen=True, slots=True)
class Override:
    key: str
    label_fa: str
    path: tuple[str, ...]  # where the value lives in AppConfig
    low: int = 0
    high: int = 100
    choices: tuple[str, ...] = ()

    def parse(self, text: str) -> int | str:
        """The value an admin typed, or ValueError with a Persian message."""
        text = text.strip().lower()
        if self.choices:
            if text not in self.choices:
                raise ValueError(f"یکی از: {'، '.join(self.choices)}")
            return text
        try:
            value = int(text.translate(_DIGITS))
        except ValueError:
            raise ValueError("یک عدد لازم است") from None
        if not self.low <= value <= self.high:
            raise ValueError(f"عددی بین {self.low} و {self.high}")
        return value

    def current(self, config: AppConfig) -> Any:
        value: Any = config
        for name in self.path:
            value = getattr(value, name)
        return value


OVERRIDES: dict[str, Override] = {
    o.key: o
    for o in (
        Override("mode", "انتشار خودکار (auto) یا فقط با تأیید (semi)",
                 ("editorial", "default_mode"), choices=("auto", "semi")),
        Override("min_confidence", "حداقل اطمینان انتشار خودکار",
                 ("editorial", "auto_publish", "min_confidence"), NEVER_AUTO_BELOW),
        Override("min_importance", "حداقل اهمیت انتشار خودکار",
                 ("editorial", "auto_publish", "min_importance")),
        Override("breaking", "آستانهٔ اهمیت خبر فوری 🚨",
                 ("pipeline", "breaking", "importance_at_least")),
        Override("breaking_per_hour", "حداکثر خبر فوری در ساعت (۰ = خاموش)",
                 ("pipeline", "breaking", "max_per_hour"), 0, 20),
        Override("max_posts", "حداکثر پست در هر اجرا",
                 ("pipeline", "publish", "max_posts_per_run"), 1, 30),
        Override("ai_calls", "حداکثر درخواست AI در هر اجرا",
                 ("pipeline", "ai", "max_calls_per_run"), 0, 50),
        Override("review_cards", "حداکثر کارت بازبینی در هر اجرا",
                 ("editorial", "review", "max_cards_per_run"), 1, 50),
        Override("daily_hour", "ساعت خلاصهٔ روزانه (تهران)",
                 ("pipeline", "digest", "daily_hour"), 0, 23),
    )
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class AdminState:
    paused: bool = False
    markets_off: frozenset[str] = frozenset()
    sources_off: frozenset[str] = frozenset()
    overrides: Mapping[str, int | str] = field(default_factory=dict)

    @classmethod
    def of(cls, stored: Mapping[str, Any]) -> AdminState:
        """From the ``settings`` rows. A stored value is checked again; a bad one is ignored."""
        overrides: dict[str, int | str] = {}
        raw = stored.get(OVERRIDES_KEY)
        for key, value in raw.items() if isinstance(raw, dict) else ():
            if key in OVERRIDES:
                try:
                    overrides[key] = OVERRIDES[key].parse(str(value))
                except ValueError:
                    continue
        return cls(
            paused=stored.get(PAUSED_KEY) is True,
            markets_off=_ids(stored.get(MARKETS_OFF_KEY)),
            sources_off=_ids(stored.get(SOURCES_OFF_KEY)),
            overrides=overrides,
        )

    def toggled(self, market: str) -> list[str]:
        return sorted(self.markets_off ^ {market})

    def market_off(self, market: str | None) -> bool:
        return market is not None and market in self.markets_off


def _ids(value: Any) -> frozenset[str]:
    return frozenset(str(v) for v in value) if isinstance(value, list) else frozenset()


def _with(model: Any, path: tuple[str, ...], value: Any) -> Any:
    head, *rest = path
    inner = _with(getattr(model, head), tuple(rest), value) if rest else value
    return model.model_copy(update={head: inner})


def apply(config: AppConfig, state: AdminState) -> AppConfig:
    """The config of this run: the files plus the owner's changes."""
    for key, value in state.overrides.items():
        config = _with(config, OVERRIDES[key].path, value)
    if state.sources_off:
        sources = [
            s.model_copy(update={"active": False, "inactive_reason": SWITCHED_OFF})
            if s.active and s.id in state.sources_off
            else s
            for s in config.sources.sources
        ]
        config = _with(config, ("sources", "sources"), sources)
    return config
