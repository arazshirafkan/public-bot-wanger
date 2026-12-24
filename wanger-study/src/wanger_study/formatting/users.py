"""What a user of the private chat reads, in their language. Dates and facts come from the stored
deadline; a missing one is said to be missing, in every language."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from wanger_study.config.models import CountryConfig, LanguageConfig, TermConfig
from wanger_study.core.telegram_html import esc, link
from wanger_study.core.text import to_persian_digits, truncate
from wanger_study.domain.deadlines import Deadline, DeadlineSet
from wanger_study.domain.enums import DeadlineStatus
from wanger_study.domain.facts import Facts
from wanger_study.domain.jalali import MONTHS_FA, to_jalali

Keyboard = list[list[dict[str, Any]]]
MAX_SHOWN = 4


def button(text: str, *data: object) -> dict[str, Any]:
    return {"text": text, "callback_data": ":".join(["u", *(str(d) for d in data)])}


class Locale:
    def __init__(self, code: str, config: LanguageConfig) -> None:
        self.code = code
        self._cfg = config

    def __call__(self, key: str, **values: object) -> str:
        shown = {k: self.number(v) if isinstance(v, int) else v for k, v in values.items()}
        return self._cfg.texts[key].format(**shown)

    def number(self, value: object) -> str:
        return to_persian_digits(str(value)) if self._cfg.digits == "fa" else str(value)

    def country(self, country: CountryConfig) -> str:
        return f"{country.flag} {self._cfg.countries.get(country.id, country.name_fa)}"

    def level(self, term: TermConfig) -> str:
        return self._cfg.levels.get(term.id, term.name_fa)

    def field(self, term: TermConfig) -> str:
        return self._cfg.fields.get(term.id, term.name_fa)

    @property
    def name(self) -> str:
        return self._cfg.name

    # ---------------------------------------------------------------- dates
    def left(self, deadline: Deadline, now: datetime) -> str:
        days = deadline.days_left(now)
        if days is None:
            return ""
        if deadline.surely_over(now) or days < 0:
            return self("over")
        return self("days_left", days=days) if days else self("last_day")

    def day(self, deadline: Deadline) -> str:
        day = deadline.date
        assert day is not None
        text = f"{self.number(day.day)} {self._cfg.months[day.month - 1]} {self.number(day.year)}"
        if self._cfg.jalali:
            year, month, dom = to_jalali(day)
            text += f" ({self.number(dom)} {MONTHS_FA[month - 1]} {self.number(year)})"
        return text

    def deadline(self, deadline: Deadline, now: datetime) -> str:
        """The whole truth about one deadline: date, days left, time and zone as stated."""
        if deadline.status is DeadlineStatus.ROLLING:
            return self("rolling")
        if deadline.date is None:
            return f"«{esc(deadline.raw)}»"
        text = f"{self.day(deadline)} — {self.left(deadline, now)}"
        clock = (
            self.number(deadline.at_time.strftime("%H:%M"))
            if deadline.at_time is not None
            else esc(deadline.time_text or self("not_stated"))
        )
        text += f"\n   {self('time', text=clock)}"
        if deadline.tz_text:
            text += f" {self('zone', text=esc(deadline.tz_text))}"
        return text

    def deadlines(self, deadlines: DeadlineSet, now: datetime) -> str:
        shown = [d for d in deadlines.items if not d.surely_over(now)][:MAX_SHOWN]
        shown = shown or deadlines.items[:MAX_SHOWN]
        text = "\n• ".join(self.deadline(d, now) for d in shown)
        return self("deadline", text=text or self("not_stated"))

    def short(self, deadlines: DeadlineSet, now: datetime) -> str:
        """One line for a list: the next open deadline."""
        coming = deadlines.open(now)
        if coming:
            return f"{self.day(coming[0])} — {self.left(coming[0], now)}"
        if deadlines.rolling:
            return self("rolling")
        return f"«{esc(deadlines.items[0].raw)}»" if deadlines.items else self("not_stated")


def notice(
    loc: Locale,
    head: str,
    title: str,
    deadlines: DeadlineSet,
    status_key: str,
    source_name: str,
    url: str,
    now: datetime,
) -> str:
    return "\n".join(
        [
            head,
            esc(truncate(title, 300)),
            "",
            loc.deadlines(deadlines, now),
            loc("status", text=loc(status_key)),
            loc("source", text=link(url, source_name)),
            "",
            loc("closing"),
        ]
    )


def listing(
    loc: Locale, head: str, rows: Sequence[tuple[int, str, DeadlineSet, bool]], now: datetime
) -> str:
    """rows: number, title, deadlines, "the source leaves a criterion open"."""
    lines = [head, ""]
    for number, title, deadlines, unstated in rows:
        mark = " ❔" if unstated else ""
        lines.append(f"<b>{loc.number(number)}.</b> {esc(truncate(title, 110))}{mark}")
        lines.append(f"   ⏰ {loc.short(deadlines, now)}")
    if any(row[3] for row in rows):
        lines += ["", loc("results_unstated")]
    return "\n".join(lines)


def rows_of(buttons: Sequence[dict[str, Any]], per_row: int) -> Keyboard:
    return [list(buttons[i : i + per_row]) for i in range(0, len(buttons), per_row)]


def detail(
    loc: Locale,
    title: str,
    countries: Sequence[str],
    levels: Sequence[str],
    facts: Facts,
    deadlines: DeadlineSet,
    status_key: str,
    source_name: str,
    url: str,
    now: datetime,
) -> str:
    """One call for readers of another language than the channel's: the source's own words in
    quotation marks, everything else from the stored facts. Nothing is translated."""

    def quoted(values: Sequence[str], long: bool) -> str:
        if values:
            return " / ".join(f"«{esc(v)}»" for v in values)
        return loc("see_source") if long else loc("not_stated")

    missing = loc("not_stated")
    where = loc("country", text=esc(", ".join(countries)) or missing)
    level = loc("level", text=esc(", ".join(levels)) or missing)
    lines = [
        f"🎓 <b>{esc(truncate(title, 400))}</b>",
        "",
        f"{where} | {level}",
        loc("funding", text=quoted(facts.funding, facts.funding_long)),
        loc("conditions", text=quoted(facts.conditions, facts.conditions_long)),
        loc.deadlines(deadlines, now),
        loc("status", text=loc(status_key)),
        loc("source", text=link(url, source_name)),
        "",
        loc("closing"),
    ]
    return "\n".join(lines)
