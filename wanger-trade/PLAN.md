# Wanger Trade News — PLAN

**One phase at a time; at the end of each, a report and a stop.**

| Phase | Scope | Status |
|---|---|---|
| 1 | Skeleton, database, tested sources, normalization, classification, screening, dedup, the **test** channel, CLI, workflow, tests | ✅ built (2026-12-23), approved |
| 2 | AI (Gemini free tier), Persian summary, hallucination guard and financial guard, human review cards and admin commands, financial glossary | ✅ built (2026-12-23), waiting for the owner's review |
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

## Phase 2 — what is built

- **AI:** `AIProvider` port, Gemini adapter (free tier; fallback model; budget per run and per day),
  prompts `summarize_fa_v1`, `rewrite_fa_v1`, `verify_v1`; every call is an `ai_runs` row.
- **Numbers:** `domain/quantities.py` — value, sign, scale and unit in 21 languages' notations.
- **Guards:** `domain/guard.py` (names, quotations, evidence, glossary) and
  `domain/finance_guard.py` (figures, direction, actual/forecast/previous, assets, causes, certainty,
  forbidden wording). Words in `config/guard.yaml`.
- **Routing:** `domain/editorial.py`: guard → sensitive → too thin → confidence < 50 → mode.
- **Review:** cards ✅ 📤 ✏️ ❌, commands, `/panel`, `/markets`, `/asset`; strangers get no answer.
- **Glossary:** 46 proposals in `config/glossary.yaml`, none verified yet; new names are proposed.
- **Post:** summary and "actual | forecast | previous"; `main` possible, only with Persian texts.
- **Database:** Alembic `0002`: `ai_runs`, `summaries`, `review_requests`, `name_glossary`,
  `telegram_updates`, and new columns of `articles`.

## Known limits

- The guards compare words and figures, not meaning. The AI verifier covers part of the rest; a wrong
  but plausible sentence without figures can still pass. Watch the test channel before `main`.
- Unforeseen wording in a correct draft costs a rewrite or a card.
- No real Gemini call was made while building (no key here): run `ai-check` first.
- Buttons and commands are read at the next run (15 minutes on Actions, 1 minute on the server).
- One outlet is never "confirmed" (confidence ≤ 69) before Phase 3.
- The rules read words, not meaning: some news is held or dropped without need, and a sensitive item
  worded in an unforeseen way can pass.
- Mostly official institutions, one English news feed and one Persian crypto feed: the other media
  forbid automated use, or their terms could not be read (`docs/SOURCES_CHECK.md`).

## TODO

- Dedup still reads numbers with `domain/text.normalize_numbers` (English and Persian notation): move
  it to `domain/quantities.py` when a source in another language is switched on.
- Phase 3: `owner_group` = one independent source; "⚠️ گزارش‌های متفاوت"; the "تأییدشده" status.
- Phase 4: official release calendars or FRED, CoinGecko — report limits and publishing terms before
  building; US/EU daylight saving; `config/channels.yaml` (13 languages, off); `/calendar`; a fixed
  disclaimer per language.
- Phase 5: the dashboard on `127.0.0.1:8084`; the server's memory and the database's free limits
  before switching on.
- When the shared core of Wanger News Phase 8 is in `main`, replace the copied core.

## Waiting for the owner

- Check the terms in `config/glossary.yaml` (or with `/names` in the bot).
- When to switch to the main channel.
- Doubtful sources stay off (owner's decision, 2026-12-23) unless a written permission arrives.
