"""Where things are published (Phase 2, docs/DECISIONS.md D-26): one active destination channel
per language. A post or an article goes to the active channel of its ``scene``. An edit, a
correction or a deletion goes to the channel the post was actually published in — even after
another channel took over that language, because message ids belong to one chat.

A destination whose language is not (or no longer) configured counts as the default language.
"""

from __future__ import annotations

from dataclasses import dataclass

from wanger_rapnews.channel_settings import DestinationConfig
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import ChannelRole
from wanger_rapnews.storage.models import Channel
from wanger_rapnews.storage.repositories import Repos


@dataclass(frozen=True, slots=True)
class Destination:
    channel: Channel
    settings: DestinationConfig
    #: a configured language code
    language: str

    @property
    def label(self) -> str:
        c = self.channel
        return f"@{c.username}" if c.username else (c.title or str(c.chat_id))


async def every_active(repos: Repos, cfg: AppConfig) -> list[Destination]:
    """Every active destination channel, newest first — two of one language included (only
    ``/setdestination`` and its checks need those; everything else uses
    ``active_destinations``)."""
    out = []
    for channel, row in await repos.channels.active_destinations():  # newest first
        settings = DestinationConfig.of(row, cfg.pipeline.defaults.destination)
        out.append(Destination(channel, settings, cfg.languages.code(settings.default_language)))
    return out


async def active_destinations(repos: Repos, cfg: AppConfig) -> list[Destination]:
    """One per language, in the order of ``languages.yaml``. Should two channels of one language
    ever be active, the newest wins (the rule ``/setdestination`` keeps)."""
    by_language: dict[str, Destination] = {}
    for destination in await every_active(repos, cfg):
        by_language.setdefault(destination.language, destination)
    order = cfg.languages.codes
    return sorted(by_language.values(), key=lambda d: order.index(d.language))


async def routed_destinations(repos: Repos, cfg: AppConfig) -> list[Destination]:
    """D-60: every channel with an active route that is not a main channel (those are in
    ``active_destinations``), in the language its copies are written in."""
    main = {d.channel.chat_id for d in await active_destinations(repos, cfg)}
    out = []
    for _, channel, row in await repos.routes.listing(active_only=True):
        if channel.chat_id in main:
            continue
        settings = DestinationConfig.of(row, cfg.pipeline.defaults.destination)
        out.append(Destination(channel, settings, cfg.languages.code(settings.default_language)))
    return out


async def destination_for(repos: Repos, cfg: AppConfig, language: str | None) -> Destination | None:
    """The active channel of this language (None: no channel for it yet)."""
    code = cfg.languages.code(language)
    for destination in await active_destinations(repos, cfg):
        if destination.language == code:
            return destination
    return None


async def destination_of_chat(repos: Repos, cfg: AppConfig, chat_id: int) -> Destination | None:
    """The channel something was published in, active or not."""
    channel = await repos.channels.by_chat_id(chat_id)
    if channel is None or channel.role != ChannelRole.DESTINATION.value:
        return None
    settings = DestinationConfig.of(
        await repos.channels.destination_settings(channel.id), cfg.pipeline.defaults.destination
    )
    return Destination(channel, settings, cfg.languages.code(settings.default_language))


async def active_scenes(repos: Repos, cfg: AppConfig) -> list[str]:
    """The languages that have an active channel: only their public sources are read."""
    return [d.language for d in await active_destinations(repos, cfg)]
