"""The terminology dictionary (spec §11; docs/DECISIONS.md D-23): how this channel writes rap
terms in Persian (Diss Track → «دیس‌ترک», Feature → «فیت» …).

``config/terminology.yaml`` holds the defaults; admins add, change or switch off terms with
``/addterm`` and ``/removeterm`` (the ``terminology`` table wins over the file). Only the terms
that appear in a source text go into the prompt (``{glossary}``), so a prompt stays short and
an unrelated term never nudges the AI. The glossary is the channel's own instruction, so it is
outside the untrusted-data markers; it is one line per term, length-limited and validated.

D-62: every output language has its own dictionary (``terminology.languages`` in the file,
``/addterm ru …``); a prompt gets its output language's. A text in another language finds the
terms through that language's forms too (a Persian «آلبوم» → Album → the Russian form), but
another language's form never goes into the prompt.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from wanger_rapnews.config.models import TERMS_LANGUAGE as PERSIAN
from wanger_rapnews.config.models import TerminologyConfig
from wanger_rapnews.core.text import clean_text, normalize_for_match
from wanger_rapnews.ports import Clock
from wanger_rapnews.processing.classify import KeywordSet
from wanger_rapnews.processing.normalize import tokens
from wanger_rapnews.storage.db import Database
from wanger_rapnews.storage.models import TerminologyTerm

MAX_TERM = 100
MAX_NOTE = 300
#: the language of the first dictionary's forms (``terminology.terms``): its glossary goes only
#: into prompts that write Persian (D-26); D-62: every other language has its own dictionary
TERMS_LANGUAGE = PERSIAN
#: at most this many terms in one prompt
MAX_IN_PROMPT = 25


class TermError(ValueError):
    """An admin's term is not valid (the message is shown to the admin, in Persian)."""


@dataclass(frozen=True, slots=True)
class Entry:
    term: str
    #: the term's form in its dictionary's language (Persian for ``terms``; D-62)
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

    def found(self, text: str, through: Collection[str] = ()) -> list[Entry]:
        """The entries ``text`` has; ``through`` (D-62): the keys another language's forms
        found in it."""
        forms = [tokens(text, zwnj=""), tokens(text, zwnj=" ")]
        found = [e for e, words in self._sets if e.key in through or words.found(forms)]
        return found[:MAX_IN_PROMPT]

    @staticmethod
    def render(entries: Sequence[Entry]) -> str:
        lines = []
        for entry in entries:
            note = f" ({entry.note})" if entry.note else ""
            lines.append(f"- {entry.term} → {entry.fa}{note}")
        return "\n".join(lines)

    def for_text(self, text: str) -> str:
        return self.render(self.found(text))


def parse_term(
    raw: str, language: str = TERMS_LANGUAGE, label: str = "فارسی"
) -> tuple[str, str, str | None]:
    """``Term = فارسی`` or ``Term = فارسی | note`` → (term, fa, note). D-62: for another
    language (``label``: its Persian name) the form is in that language."""
    text = clean_text(raw).replace("\n", " ")
    if "=" not in text:
        if language == TERMS_LANGUAGE:
            raise TermError("قالب درست: /addterm Diss Track = دیس‌ترک | توضیح اختیاری")
        raise TermError(
            f"قالب درست: /addterm {language} Diss Track = معادل {label} | توضیح اختیاری"
        )
    term, _, rest = text.partition("=")
    fa, _, note = rest.partition("|")
    term, fa, note = term.strip(), fa.strip(), note.strip()
    if not term or not fa:
        raise TermError(f"هم اصطلاح و هم معادل {label} لازم است.")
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

    async def entries(self, language: str = TERMS_LANGUAGE) -> list[Entry]:
        """One language's terms (D-62): the config's, overridden (or switched off) by the
        admins' rows of that language."""
        async with self._db.tx() as repos:
            rows = await repos.terms.all(language)
        return self._merged(language, rows)

    def _config_entries(self, language: str) -> list[Entry]:
        if language == TERMS_LANGUAGE:
            return [Entry(item.term, item.fa, item.note, "config") for item in self._cfg.terms]
        items = self._cfg.languages.get(language, [])
        return [Entry(item.term, item.form, item.note, "config") for item in items]

    def _merged(self, language: str, rows: Sequence[TerminologyTerm]) -> list[Entry]:
        merged: dict[str, Entry] = {}
        for entry in self._config_entries(language):
            merged[entry.key] = entry
        for row in rows:
            if row.language != language:
                continue
            if not row.active:
                merged.pop(row.term_key, None)
                continue
            merged[row.term_key] = Entry(row.term, row.fa, row.note, "admin")
        return sorted(merged.values(), key=lambda e: e.key)

    async def glossary_for(self, text: str, language: str | None = TERMS_LANGUAGE) -> str:
        """The prompt lines for the terms in ``text``, from the output language's dictionary
        (D-62; empty when it has none). The other languages' forms, switched-off ones too, only
        find which terms the text has: a Persian text finds Album through «آلبوم» for a Russian
        prompt, which still gets only the Russian form."""
        if language is None:
            return ""
        async with self._db.tx() as repos:
            rows = await repos.terms.all()
        target = Glossary(self._merged(language, rows))
        if not target.entries:
            return ""
        others = [
            entry
            for code in (TERMS_LANGUAGE, *self._cfg.languages)
            if code != language
            for entry in self._config_entries(code)
        ]
        others += [Entry(r.term, r.fa, r.note, "admin") for r in rows if r.language != language]
        through = {entry.key for entry in Glossary(others).found(text)}
        return target.render(target.found(text, through))

    async def glossary(self, language: str = TERMS_LANGUAGE) -> Glossary:
        return Glossary(await self.entries(language))

    async def add(
        self, raw: str, by: int | None, language: str = TERMS_LANGUAGE, label: str = "فارسی"
    ) -> Entry:
        term, fa, note = parse_term(raw, language, label)
        async with self._db.tx() as repos:
            await repos.terms.upsert(
                term=term,
                term_key=term_key(term),
                fa=fa,
                note=note,
                active=True,
                by=by,
                now=self._clock.now(),
                language=language,
            )
        return Entry(term, fa, note, "admin")

    async def remove(self, raw: str, by: int | None, language: str = TERMS_LANGUAGE) -> bool:
        """Switch a term off (a config term too: the row remembers it is off). False when the
        term is unknown in that language's dictionary."""
        key = term_key(clean_text(raw).strip())
        known = {e.key: e for e in await self.entries(language)}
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
                language=language,
            )
        return True
