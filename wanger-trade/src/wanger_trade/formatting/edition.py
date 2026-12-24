"""The post of an extra channel in another language. Labels, status and the disclaimer are the
fixed texts of config/languages.yaml; only the title and the summary come from the AI."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from wanger_trade.config.models import LanguagePack
from wanger_trade.formatting.post import DEFAULT_ICON, MAX_HASHTAGS, fit, hashtag, paragraphs
from wanger_trade.formatting.telegram_html import esc, link


def status_in(pack: LanguagePack, *, official: bool, confirmed: bool, sources: int) -> str:
    labels = pack.labels
    if official:
        return labels.official
    if not confirmed:
        return labels.early
    return labels.confirmed.format(n=sources) if sources > 1 else labels.confirmed_one


def render_edition(
    pack: LanguagePack,
    *,
    icon: str,
    title: str,
    summary: str,
    assets: Sequence[str],
    figures: Mapping[str, str],
    when: datetime | None,
    official: bool,
    confirmed: bool,
    sources: int,
    update: bool,
    breaking: bool = False,
    source_name: str,
    url: str,
    prefix: str = "",
    limit: int = 4096,
) -> str:
    """``when``: the source's own time, shown in UTC; None when it gave none."""
    labels = pack.labels
    note = ""
    if update:
        note = f"🔁 {labels.update_official if official else labels.update}"
    if breaking:
        note = " | ".join(p for p in (f"🚨 {labels.breaking}", note) if p)
    tail: list[str] = []
    if assets:
        tail.append(f"🏷 {esc(labels.asset)}: {esc(', '.join(assets))}")
    if figures.get("actual"):
        names = (("actual", labels.actual), ("forecast", labels.forecast),
                 ("previous", labels.previous))  # fmt: skip
        parts = [f"{esc(name)}: {esc(figures[key])}" for key, name in names if figures.get(key)]
        tail.append("📊 " + " | ".join(parts))
    if when is not None:
        tail.append(f"🕒 {esc(labels.time)}: {when.astimezone(UTC):%H:%M} UTC")
    status = status_in(pack, official=official, confirmed=confirmed, sources=sources)
    tail.append(f"📌 {esc(labels.status)}: {esc(status)}")
    tail.append(f"🔗 {esc(labels.source)}: {link(url, source_name)}")
    tags = " ".join(hashtag(a.replace("/", "")) for a in list(assets)[:MAX_HASHTAGS])
    if tags:
        tail.append(tags)
    end = "\n".join(tail) + f"\n\nℹ️ {esc(pack.disclaimer)}"

    def build(headline: str, body: str) -> str:
        blocks = [
            esc(prefix),
            esc(note),
            f"{icon or DEFAULT_ICON} <b>{esc(headline)}</b>",
            paragraphs(body),
            end,
        ]
        return "\n\n".join(b for b in blocks if b)

    return fit(build, title, summary, limit)
