"""The AI's entities and claims, checked against the item's OWN text before anything is stored
(golden rule 2; docs/DECISIONS.md D-32, D-34). Pure.

- A name (artist, label, work, event) is kept only when its words appear in the text, in the
  same order — a translated, transliterated or invented name is dropped.
- A claim is kept only when its quote is in the text word for word (punctuation aside) and its
  value is inside its quote. A claim the AI made up has no quote to stand on.
- The text's own rumour words (the rule classifier) make every claim of it a rumour, whatever
  the AI said (golden rule 1).
- One claim per kind and slot per item (the first, or the one marked main); one main claim.
- Phase 4 (D-40): a work's release details (status, date, featured artists, producers, label,
  platforms) are kept only inside their own verbatim quote, and that quote must name the work
  (unless the text names one work only) — the AI never ties a name to a work by itself.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from wanger_rapnews.ai.provider import FactsOutput, FactWork
from wanger_rapnews.config.models import IntelligenceConfig
from wanger_rapnews.enums import ClaimKind, ClaimSlot, EntityRole, Stance, WorkKind
from wanger_rapnews.processing.claims import claim_key, value_key
from wanger_rapnews.processing.classify import KeywordSet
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


def still_quoted(text: str, quotes: Sequence[str | None]) -> list[bool]:
    """D-56: which quotes an (edited) text still has, word for word — the test check_facts
    applies to the AI's quotes (a ZWNJ written as a space or not at all counts the same)."""
    source = _Text.of(text)
    return [bool(quote) and source.has(quote or "") for quote in quotes]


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
class CheckedRelease:
    """What one item says about a work's release (Phase 4, D-40), every value verbatim."""

    #: the work's title as kept in ``CheckedFacts.works``
    title: str
    status: str | None
    release_date: str | None
    featured: tuple[str, ...]
    producers: tuple[str, ...]
    label: str | None
    platforms: tuple[str, ...]
    quote: str
    hedged: bool

    def is_empty(self) -> bool:
        return not (
            self.status
            or self.release_date
            or self.featured
            or self.producers
            or self.label
            or self.platforms
        )


@dataclass(frozen=True, slots=True)
class CheckedFacts:
    artists: list[tuple[str, EntityRole]] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    works: list[tuple[str, WorkKind, str | None]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    claims: list[CheckedClaim] = field(default_factory=list)
    #: what was dropped and why (kept in the job's details for the admins)
    dropped: list[str] = field(default_factory=list)
    #: Phase 4: release details of the works above
    releases: list[CheckedRelease] = field(default_factory=list)

    def summary(self) -> dict[str, object]:
        return {
            "artists": len(self.artists),
            "labels": len(self.labels),
            "works": len(self.works),
            "claims": len(self.claims),
            "releases": len(self.releases),
            "dropped": self.dropped[:20],
        }


def coming_words(quote: str, upcoming: KeywordSet | None) -> list[str]:
    """D-57: the words of ``upcoming`` in a quote (the work is still to come)."""
    if upcoming is None:
        return []
    return upcoming.found([tokens(quote, zwnj=""), tokens(quote, zwnj=" ")])


def check_facts(
    output: FactsOutput,
    text: str,
    *,
    rumor_in_text: bool,
    cfg: IntelligenceConfig,
    upcoming: KeywordSet | None = None,
) -> CheckedFacts:
    """``upcoming`` (D-57): words that say a work is still to come; a quote with one of them
    is never a release that happened (the AI's reading is dropped, never turned around)."""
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
    kept_works = []
    for work in output.works:
        title = work.title.strip()
        if not source.has(title):
            dropped.append(f"work not in text: {title[:40]}")
            continue
        artist_name = work.artist.strip() if work.artist else None
        if artist_name and not source.has(artist_name):
            artist_name = None
        works.append((title, work.kind, artist_name))
        kept_works.append((title, work))
    releases = [
        release
        for title, work in kept_works
        if (
            release := _release(
                title, work, source, single=len(kept_works) == 1, hedged=rumor_in_text,
                dropped=dropped, upcoming=upcoming,
            )
        )
        is not None
    ]  # fmt: skip
    claims: list[CheckedClaim] = []
    keys: set[str] = set()
    has_main = False
    ordered = sorted(output.claims, key=lambda c: not c.main)  # a main claim wins its slot
    for claim in ordered:
        quote = claim.quote.strip()
        if len(_words(quote)) < MIN_QUOTE_WORDS or not source.has(quote):
            dropped.append(f"quote not in text: {claim.kind.value}:{claim.slot.value}")
            continue
        if claim.kind is ClaimKind.RELEASE and claim.slot is ClaimSlot.HAPPENED:
            coming = coming_words(quote, upcoming)
            if coming:  # D-57: «آلبوم به‌زودی منتشر می‌شود» is not a release that happened
                dropped.append(f"release quote says it is coming: {coming[0]}")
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
        releases=releases[:limit],
    )


def _release(
    title: str,
    work: FactWork,
    source: _Text,
    *,
    single: bool,
    hedged: bool,
    dropped: list[str],
    upcoming: KeywordSet | None = None,
) -> CheckedRelease | None:
    """The release details of one work, each inside the work's own verbatim quote."""
    asked = (
        work.status
        or work.release_date
        or work.featured
        or work.producers
        or work.label
        or work.platforms
    )
    if not asked:
        return None
    quote = (work.quote or "").strip()
    if len(_words(quote)) < MIN_QUOTE_WORDS or not source.has(quote):
        dropped.append(f"release quote not in text: {title[:40]}")
        return None
    said = _Text.of(quote)
    if not single and not said.has(title):
        dropped.append(f"release quote does not name the work: {title[:40]}")
        return None

    def inside(value: str | None, what: str) -> str | None:
        value = (value or "").strip()
        if not value:
            return None
        if said.has(value):
            return value[:100]
        dropped.append(f"{what} not in release quote: {value[:40]}")
        return None

    def names(values: Sequence[str], what: str) -> tuple[str, ...]:
        out: list[str] = []
        for value in values:
            kept = inside(value, what)
            if kept and kept not in out:
                out.append(kept)
        return tuple(out)

    status = work.status
    # the work's own title is not a word about its time («Soon», «به‌زودی» as a name)
    coming = coming_words(quote.replace(title, " "), upcoming) if status == "released" else []
    if coming:  # D-57: the AI read «released», its own quote says the work is still to come
        dropped.append(f"released, but the quote says it is coming ({coming[0]}): {title[:40]}")
        status = None
    release = CheckedRelease(
        title=title,
        status=status,
        release_date=inside(work.release_date, "release date"),
        featured=names(work.featured, "featured"),
        producers=names(work.producers, "producer"),
        label=inside(work.label, "label"),
        platforms=names(work.platforms, "platform"),
        quote=quote[:600],
        hedged=hedged,
    )
    return None if release.is_empty() else release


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
