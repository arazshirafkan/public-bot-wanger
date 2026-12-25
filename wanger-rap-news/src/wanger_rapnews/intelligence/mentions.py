"""Registry mentions without the AI (docs/DECISIONS.md D-63).

Trends and the artist timeline read ``event_entities``, which the AI's facts fill. When the AI
could not read an item (no provider, the admins' switch off, unavailable, a safety block), a
verified, active artist of the registry is linked to the item's event as «mentioned» when one
of its spellings is in the item's own text word for word — never guessed, never another role:

* by default only a Latin or Cyrillic spelling the text writes capitalised («Hichkas», also in
  a title-case headline), since Persian has no capital letters and many stage names are
  everyday words («هیچ‌کس» is also "nobody", «شایع» "rumoured");
* ``/artists match <id> on``: every spelling of that artist (an admin vouches for them);
  ``off``: none.

With the AI's reading nothing here runs: the AI finds the names and their roles. An artist the
event already links (with any role) gets no second row; its count of news still rises, as the
AI's reading of an item raises it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.enums import EntityKind, EntityRole
from wanger_rapnews.processing.similarity import capitalised_keys, ngram_keys
from wanger_rapnews.storage.models import Event
from wanger_rapnews.storage.repositories import Repos

#: settings: artist id → ``on`` (every spelling) or ``off`` (none); not listed: the default
REGISTRY_MATCH_KEY = "artists.match"
MATCH_ON = "on"
MATCH_OFF = "off"
MATCH_DEFAULT = "default"


def match_modes(value: Any) -> dict[int, str]:
    """The stored modes (a broken value is no mode)."""
    if not isinstance(value, dict):
        return {}
    out: dict[int, str] = {}
    for key, mode in value.items():
        if str(key).isdigit() and mode in (MATCH_ON, MATCH_OFF):
            out[int(key)] = str(mode)
    return out


def cased(spelling: str) -> bool:
    """A spelling in a script with letter case (Latin, Cyrillic): by default it is found only
    where the text writes it capitalised."""
    return any(c.isalpha() and c.lower() != c.upper() for c in spelling)


async def registry_mentions(
    repos: Repos, cfg: AppConfig, event: Event, text: str, now: datetime
) -> list[int]:
    """Link the registry's artists ``text`` names safely to ``event`` (role «mentioned»);
    returns their ids."""
    if not cfg.pipeline.intelligence.registry_mentions or not text.strip():
        return []
    found = await repos.artists.spellings(event.scene, ngram_keys(text))
    if not found:
        return []
    capitalised = capitalised_keys(text)
    modes = match_modes(await repos.settings.get(REGISTRY_MATCH_KEY, {}))
    ids: set[int] = set()
    for spelling, key, artist in found:
        mode = modes.get(artist.id, MATCH_DEFAULT)
        if not artist.verified or mode == MATCH_OFF:
            continue
        if mode == MATCH_ON or (cased(spelling) and key in capitalised):
            ids.add(artist.id)
    linked = {
        e.entity_id
        for e in await repos.events.entities(event.id)
        if e.kind == EntityKind.ARTIST.value
    }
    for artist_id in sorted(ids - linked):
        await repos.events.add_entity(
            event.id, EntityKind.ARTIST.value, artist_id, EntityRole.MENTIONED.value, now
        )
    await repos.artists.mentioned(sorted(ids), now)
    return sorted(ids)
