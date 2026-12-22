"""The terminology dictionary (spec §11; docs/DECISIONS.md D-23): how this channel writes rap
terms in Persian (Diss Track → «دیس‌ترک», Feature → «فیت» …).

``config/terminology.yaml`` holds the defaults; admins add, change or switch off terms with
``/addterm`` and ``/removeterm`` (the ``terminology`` table wins over the file). Only the terms
that appear in a source text go into the prompt (``{glossary}``), so a prompt stays short and
an unrelated term never nudges the AI. The glossary is the channel's own instruction, so it is
outside the untrusted-data markers; it is one line per term, length-limited and validated.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from wanger_rapnews.config.models import TerminologyConfig
from wanger_rapnews.core.text import clean_text, normalize_for_match
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.classify import KeywordSet
from wanger_rapnews.processing.normalize import tokens
from wanger_rapnews.storage.db import Database

MAX_TERM = 100
MAX_NOTE = 300
#: the language of the dictionary's forms: its glossary goes only into prompts that write
#: Persian (D-26 — a Russian summary gets no Persian terms; a dictionary per language is a TODO)
TERMS_LANGUAGE = "fa"
#: at most this many terms in one prompt
MAX_IN_PROMPT = 25


class TermError(ValueError):
    """An admin's term is not valid (the message is shown to the admin, in Persian)."""


@dataclass(frozen=True, slots=True)
class Entry:
    term: str
    fa: str
    note: str | None = None
    origin: Literal["config", "admin"] = "config"

    @property
    def key(self) -> str:
        return term_key(self.term)


def term_key(term: str) -> str:
    return normalize_for_match(term)[:MAX_TERM]


def _variants(entry: Entry) -> list[str]:
    """The English term (with a plural for one Latin word) and its Persian form."""
    out = [entry.term, entry.fa]
    words = entry.term.split()
    if len(words) == 1 and words[0].isascii() and words[0].isalpha():
        out += [f"{words[0]}s", f"{words[0]}es"]
    return out


class Glossary:
    """Pure: which terms appear in a text, and their prompt lines."""

    def __init__(self, entries: Sequence[Entry]) -> None:
        self.entries = list(entries)
        self._sets = [(entry, KeywordSet.of(_variants(entry))) for entry in self.entries]

    def found(self, text: str) -> list[Entry]:
        forms = [tokens(text, zwnj=""), tokens(text, zwnj=" ")]
        return [entry for entry, words in self._sets if words.found(forms)][:MAX_IN_PROMPT]

    @staticmethod
    def render(entries: Sequence[Entry]) -> str:
        lines = []
        for entry in entries:
            note = f" ({entry.note})" if entry.note else ""
            lines.append(f"- {entry.term} → {entry.fa}{note}")
        return "\n".join(lines)

    def for_text(self, text: str) -> str:
        return self.render(self.found(text))


def parse_term(raw: str) -> tuple[str, str, str | None]:
    """``Term = فارسی`` or ``Term = فارسی | note`` → (term, fa, note)."""
    text = clean_text(raw).replace("\n", " ")
    if "=" not in text:
        raise TermError("قالب درست: /addterm Diss Track = دیس‌ترک | توضیح اختیاری")
    term, _, rest = text.partition("=")
    fa, _, note = rest.partition("|")
    term, fa, note = term.strip(), fa.strip(), note.strip()
    if not term or not fa:
        raise TermError("هم اصطلاح و هم معادل فارسی لازم است.")
    if len(term) > MAX_TERM or len(fa) > MAX_TERM or len(note) > MAX_NOTE:
        raise TermError(f"اصطلاح و معادل حداکثر {MAX_TERM} و توضیح حداکثر {MAX_NOTE} نویسه.")
    if any(c in term + fa + note for c in "<>{}`"):
        raise TermError("نویسه‌های < > { } ` مجاز نیستند.")
    return term, fa, note or None


class TerminologyService:
    def __init__(self, db: Database, cfg: TerminologyConfig, clock: Clock) -> None:
        self._db = db
        self._cfg = cfg
        self._clock = clock

    async def entries(self) -> list[Entry]:
        """The config terms, overridden (or switched off) by the admins' rows."""
        merged: dict[str, Entry] = {}
        for item in self._cfg.terms:
            entry = Entry(item.term, item.fa, item.note, "config")
            merged[entry.key] = entry
        async with self._db.tx() as repos:
            rows = await repos.terms.all()
        for row in rows:
            if not row.active:
                merged.pop(row.term_key, None)
                continue
            merged[row.term_key] = Entry(row.term, row.fa, row.note, "admin")
        return sorted(merged.values(), key=lambda e: e.key)

    async def glossary_for(self, text: str, language: str | None = TERMS_LANGUAGE) -> str:
        """The prompt lines for the terms in ``text`` — empty for another output language."""
        if language != TERMS_LANGUAGE:
            return ""
        return (await self.glossary()).for_text(text)

    async def glossary(self) -> Glossary:
        return Glossary(await self.entries())

    async def add(self, raw: str, by: int | None) -> Entry:
        term, fa, note = parse_term(raw)
        async with self._db.tx() as repos:
            await repos.terms.upsert(
                term=term,
                term_key=term_key(term),
                fa=fa,
                note=note,
                active=True,
                by=by,
                now=self._clock.now(),
            )
        return Entry(term, fa, note, "admin")

    async def remove(self, raw: str, by: int | None) -> bool:
        """Switch a term off (a config term too: the row remembers it is off). False when the
        term is unknown."""
        key = term_key(clean_text(raw).strip())
        known = {e.key: e for e in await self.entries()}
        if key not in known:
            return False
        entry = known[key]
        async with self._db.tx() as repos:
            await repos.terms.upsert(
                term=entry.term,
                term_key=key,
                fa=entry.fa,
                note=entry.note,
                active=False,
                by=by,
                now=self._clock.now(),
            )
        return True
