"""The AI's entities and claims, checked against the item's OWN text before anything is stored
(golden rule 2; docs/DECISIONS.md D-32, D-34). Pure.

- A name (artist, label, work, event) is kept only when its words appear in the text, in the
  same order — a translated, transliterated or invented name is dropped.
- A claim is kept only when its quote is in the text word for word (punctuation aside) and its
  value is inside its quote. A claim the AI made up has no quote to stand on.
- The text's own rumour words (the rule classifier) make every claim of it a rumour, whatever
  the AI said (golden rule 1).
- One claim per kind and slot per item (the first, or the one marked main); one main claim.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from wanger_rapnews.ai.provider import FactsOutput
from wanger_rapnews.config.models import IntelligenceConfig
from wanger_rapnews.enums import ClaimKind, ClaimSlot, EntityRole, Stance, WorkKind
from wanger_rapnews.processing.claims import claim_key, value_key
from wanger_rapnews.processing.normalize import tokens

#: a quote shorter than this many words proves nothing
MIN_QUOTE_WORDS = 2


def _words(text: str) -> list[str]:
    return tokens(text)


def _split_words(text: str) -> list[str]:
    return tokens(text, zwnj=" ")


def contains(haystack: Sequence[str], needle: Sequence[str]) -> bool:
    """``needle`` is a contiguous run of ``haystack`` (word lists)."""
    if not needle or len(needle) > len(haystack):
        return False
    first = needle[0]
    size = len(needle)
    for i, word in enumerate(haystack[: len(haystack) - size + 1]):
        if word == first and list(haystack[i : i + size]) == list(needle):
            return True
    return False


@dataclass(frozen=True, slots=True)
class _Text:
    joined: list[str]
    split: list[str]

    @classmethod
    def of(cls, text: str) -> _Text:
        return cls(_words(text), _split_words(text))

    def has(self, fragment: str) -> bool:
        """Writers join or split at a ZWNJ («می‌رود», «می رود»): both forms are tried."""
        return contains(self.joined, _words(fragment)) or contains(
            self.split, _split_words(fragment)
        )


@dataclass(frozen=True, slots=True)
class CheckedClaim:
    kind: ClaimKind
    slot: ClaimSlot
    value: str | None
    value_key: str | None
    quote: str
    stance: Stance
    hedged: bool
    attributed_to: str | None
    main: bool

    @property
    def key(self) -> str:
        return claim_key(self.kind.value, self.slot.value)


@dataclass(frozen=True, slots=True)
class CheckedFacts:
    artists: list[tuple[str, EntityRole]] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    works: list[tuple[str, WorkKind, str | None]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    claims: list[CheckedClaim] = field(default_factory=list)
    #: what was dropped and why (kept in the job's details for the admins)
    dropped: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, object]:
        return {
            "artists": len(self.artists),
            "labels": len(self.labels),
            "works": len(self.works),
            "claims": len(self.claims),
            "dropped": self.dropped[:20],
        }


def check_facts(
    output: FactsOutput, text: str, *, rumor_in_text: bool, cfg: IntelligenceConfig
) -> CheckedFacts:
    source = _Text.of(text)
    dropped: list[str] = []
    artists: list[tuple[str, EntityRole]] = []
    seen: set[str] = set()
    for artist in output.artists:
        name = artist.name.strip()
        key = "".join(_words(name))
        if not key or key in seen:
            continue
        if not source.has(name):
            dropped.append(f"artist not in text: {name[:40]}")
            continue
        seen.add(key)
        artists.append((name, artist.role))
    labels = _names(output.labels, source, "label", dropped)
    events = _names(output.events, source, "event", dropped)
    works: list[tuple[str, WorkKind, str | None]] = []
    for work in output.works:
        title = work.title.strip()
        if not source.has(title):
            dropped.append(f"work not in text: {title[:40]}")
            continue
        artist_name = work.artist.strip() if work.artist else None
        if artist_name and not source.has(artist_name):
            artist_name = None
        works.append((title, work.kind, artist_name))
    claims: list[CheckedClaim] = []
    keys: set[str] = set()
    has_main = False
    ordered = sorted(output.claims, key=lambda c: not c.main)  # a main claim wins its slot
    for claim in ordered:
        quote = claim.quote.strip()
        if len(_words(quote)) < MIN_QUOTE_WORDS or not source.has(quote):
            dropped.append(f"quote not in text: {claim.kind.value}:{claim.slot.value}")
            continue
        value = claim.value.strip() if claim.value and claim.value.strip() else None
        if claim.slot is ClaimSlot.HAPPENED:
            value = None
        elif value is None:
            dropped.append(f"no value: {claim.kind.value}:{claim.slot.value}")
            continue
        elif not _Text.of(quote).has(value):
            dropped.append(f"value not in quote: {claim.kind.value}:{claim.slot.value}")
            continue
        # an attribution is a name too: kept only when the text has it (golden rule 2)
        attributed = (claim.attributed_to or "").strip()[:200] or None
        if attributed and not source.has(attributed):
            dropped.append(f"attribution not in text: {attributed[:40]}")
            attributed = None
        checked = CheckedClaim(
            kind=claim.kind,
            slot=claim.slot,
            value=value,
            value_key=value_key(value),
            quote=quote,
            stance=claim.stance,
            hedged=claim.rumor or rumor_in_text,
            attributed_to=attributed,
            main=claim.main and not has_main,
        )
        if checked.key in keys:
            continue
        keys.add(checked.key)
        has_main = has_main or checked.main
        claims.append(checked)
        if len(claims) >= cfg.max_claims:
            break
    limit = cfg.max_entities
    return CheckedFacts(
        artists=artists[:limit],
        labels=labels[:limit],
        works=works[:limit],
        events=events[:limit],
        claims=claims,
        dropped=dropped,
    )


def _names(names: Sequence[str], source: _Text, what: str, dropped: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in names:
        name = raw.strip()
        key = "".join(_words(name))
        if not key or key in seen:
            continue
        if not source.has(name):
            dropped.append(f"{what} not in text: {name[:40]}")
            continue
        seen.add(key)
        out.append(name)
    return out
