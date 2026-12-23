"""Where this run may post: nowhere (dry run), the test channel, or one channel per language."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from wanger_gaming.domain.chatref import ChatRef
from wanger_gaming.domain.enums import ChannelRole, PublishMode

PREVIEW_CHAT = "preview"


class PublishSetupError(Exception):
    """Publishing cannot run (wrong mode, no channel, bot not admin). Nothing was sent."""


def chat_key(chat: ChatRef | None) -> str:
    return PREVIEW_CHAT if chat is None else str(chat.api_value).lower()


@dataclass(frozen=True, slots=True)
class Target:
    mode: PublishMode
    #: the test channel; None in main mode and in a dry run without a channel (preview)
    chat: ChatRef | None
    #: main mode: language → its own channel. None of them is the main one.
    channels: Mapping[str, ChatRef] = field(default_factory=dict)

    @property
    def key(self) -> str:
        if self.mode is PublishMode.MAIN:
            return "languages:" + ",".join(self.channels)
        return chat_key(self.chat)

    @property
    def role(self) -> ChannelRole:
        if self.mode is PublishMode.MAIN:
            return ChannelRole.LANGUAGE
        return ChannelRole.PREVIEW if self.chat is None else ChannelRole.TEST

    def chat_for(self, language: str) -> ChatRef | None:
        return self.channels.get(language) if self.mode is PublishMode.MAIN else self.chat


def resolve_target(
    mode: PublishMode,
    test: ChatRef | None,
    *,
    dry_run: bool,
    channels: Mapping[str, ChatRef] | None = None,
    ai: bool = False,
) -> Target:
    """``main`` is the owner's switch. It needs the AI (every post is a checked text in the
    channel's language) and separate channels."""
    if dry_run or mode is PublishMode.DRY_RUN:
        return Target(PublishMode.DRY_RUN, test)
    if mode is PublishMode.TEST:
        if test is None:
            raise PublishSetupError(
                "PUBLISH_MODE=test needs WANGER_GAMING_TELEGRAM_TEST_CHANNEL_ID"
            )
        return Target(PublishMode.TEST, test)
    channels = dict(channels or {})
    if not ai:
        raise PublishSetupError(
            "PUBLISH_MODE=main needs WANGER_GAMING_GEMINI_API_KEY: a language channel only gets "
            "checked texts in its own language"
        )
    if not channels:
        raise PublishSetupError(
            "PUBLISH_MODE=main needs at least one language channel (WANGER_GAMING_CHANNEL_FA, …)"
        )
    keys = [chat_key(c) for c in channels.values()] + ([chat_key(test)] if test else [])
    if len(keys) != len(set(keys)):
        raise PublishSetupError(
            "two languages (or a language and the test channel) have the same channel: "
            "every language needs its own"
        )
    return Target(PublishMode.MAIN, None, channels)
