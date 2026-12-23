"""Which languages are active in this run, and the reading rules of each."""

from __future__ import annotations

from wanger_gaming.config.models import AppConfig
from wanger_gaming.domain.enums import PublishMode
from wanger_gaming.domain.languages import LanguageRules
from wanger_gaming.services.targets import Target


class Rules:
    """``LanguageRules`` made on first use (a run rarely needs all 13)."""

    def __init__(self, config: AppConfig) -> None:
        self._packs = config.languages.languages
        self._made: dict[str, LanguageRules] = {}

    def __getitem__(self, code: str) -> LanguageRules:
        if code not in self._made:
            self._made[code] = LanguageRules(code, self._packs[code])
        return self._made[code]


def active_languages(config: AppConfig, target: Target) -> list[str]:
    """On, and in main mode with a channel of its own. The test channel (and the dry run) takes
    every language that is on, so a language can be tried before its channel exists."""
    enabled = config.languages.enabled
    if target.mode is PublishMode.MAIN:
        return [code for code in enabled if code in target.channels]
    return enabled
