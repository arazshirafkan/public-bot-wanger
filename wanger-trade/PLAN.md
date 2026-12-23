# Wanger Trade News — PLAN

**One phase at a time; at the end of each, a report and a stop.**

| Phase | Scope | Status |
|---|---|---|
| 1 | Skeleton, database, tested sources, normalization, classification, screening, dedup, the **test** channel, CLI, workflow, tests | ✅ built (2026-12-23), waiting for the owner's review |
| 2 | AI (Gemini free tier), Persian summary, hallucination guard and financial guard, human review cards and admin commands, financial glossary | ⏳ |
| 3 | Story clustering, multi-source verification, contradictions, claim/evidence, comparing numbers between sources | ⏳ |
| 4 | Economic calendar, market data from a free API whose terms allow it, separate channels and other languages | ⏳ |
| 5 | Breaking, trending, daily and weekly digests, editorial rules, analytics, read-only dashboard, the server switched on, mother bot | ⏳ |

## Phase 1 — what is built

- **Config:** 29 sources (15 active), 8 markets, 42 assets, 20 event types, editorial word lists.
- **Database:** Alembic `0001`, written for this bot: `markets`, `assets`, `sources`,
  `source_health`, `channels`, `articles`, `published_posts`, `processing_jobs`, `system_logs`,
  `settings`.
- **Ingest:** SSRF-safe fetcher, robots.txt, ETag/304, per-source limits, circuit breaker; the first
  read of a source is the baseline; maximum age 3 hours.
- **Classification:** rule-based and explainable. Ambiguous symbols (ONE, GAS, LINK …) need a second
  sign: the asset's name, a cashtag or a pair.
- **Screening:** pass / hold / reject (`domain/screening.py`).
- **Dedup:** exact and near, aware of sign, unit and direction, only within 72 hours.
- **Publishing:** `dry_run` / `test`; `main` refused. The post format of the spec without the summary
  and the "actual | forecast | previous" line (both need Phase 2).
- **Server kit:** `serve`, `health`, heartbeat, standby of scheduled runs; behind an off profile.

## Known limits of Phase 1

- Titles are in the source's language (mostly English) until Phase 2.
- `held` items wait in the database; there are no review cards before Phase 2.
- The rules read words, not meaning: some news is held or dropped without need, and a sensitive item
  worded in an unforeseen way can pass. That is why Phase 1 posts to the test channel only.
- Mostly official institutions, one English news feed and one Persian crypto feed: the other media
  forbid automated use, or their terms could not be read (`docs/SOURCES_CHECK.md`).

## TODO

- Phase 2: AI provider and versioned prompts (random boundary, Pydantic JSON); guards; numbers per
  language (`domain/text.normalize_numbers` knows English and Persian notation only); review cards;
  `/markets`, `/asset`; the owner only, strangers get no answer; held items of Phase 1 older than the
  age limit stay unpublished.
- Phase 3: `owner_group` = one independent source; "⚠️ گزارش‌های متفاوت"; the "تأییدشده" status.
- Phase 4: official release calendars or FRED, CoinGecko — report limits and publishing terms before
  building; US/EU daylight saving; `config/channels.yaml` (13 languages, off); `/calendar`; a fixed
  disclaimer per language.
- Phase 5: the dashboard on `127.0.0.1:8084`; the server's memory and the database's free limits
  before switching on.
- When the shared core of Wanger News Phase 8 is in `main`, replace the copied core.

## Waiting for the owner

- Confirm `reliability_score`, `priority` and `owner_group` in `config/sources.yaml`.
- The doubtful sources in `docs/SOURCES_CHECK.md` (permission or a decision).
