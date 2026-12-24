# Wanger Trade News — PLAN

**One phase at a time; at the end of each, a report and a stop.**

| Phase | Scope | Status |
|---|---|---|
| 1 | Skeleton, database, tested sources, normalization, classification, screening, dedup, the **test** channel, CLI, workflow, tests | ✅ built (2026-12-23), approved |
| 2 | AI (Gemini free tier), Persian summary, hallucination guard and financial guard, human review cards and admin commands, financial glossary | ✅ built (2026-12-23), approved |
| 3 | Story clustering, multi-source verification, contradictions, claim/evidence, comparing numbers between sources | ✅ built (2026-12-23), approved |
| 4 | Economic calendar, market data from a free API whose terms allow it, separate channels and other languages | ✅ built (2026-12-24), approved |
| 5 | Breaking, trending, daily and weekly digests, editorial rules, analytics, read-only dashboard, the always-on server, mother bot | ✅ built (2026-12-24), waiting for the owner's review; the server profile stays off until the owner switches it on |

## Phase 1 — what is built

- **Config:** 29 sources (13 active since Phase 4), 8 markets, 42 assets, 20 event types, editorial word lists.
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

## Phase 3 — what is built

- **Stories** (`domain/stories.py`, `services/stories.py`, `config/stories.yaml`): reports meet by
  subject (economy, institution, indicator, asset, month, direction) and figure, so a Persian and an
  English report of one event meet. A plain repeat of a prepared story is merged without an AI call.
- **Independent sources:** one `owner_group` = one; agency copies and outlets that only quote the
  same agency = one. Two or more, or the institution itself: «تأییدشده», confidence up to 89.
- **Contradictions:** figure, forecast, previous value, decision, denial. Both reports wait for the
  owner, also one already approved or queued; the card and the post show both values. A price that
  moved between two reports is not a contradiction (thresholds: `pipeline.yaml → stories`).
- **Updates:** the institution's confirmation, the first figure, or a much bigger price move is a
  reply under the story's post.
- **Claims and evidence:** reported / confirmed / denied / unverified; `/story N` shows them.
- **Database:** Alembic `0003`: `story_clusters`, `claims`, `evidence`, two columns of `articles`.

## Phase 4 — what is built

- **Economic calendar** (`config/calendar.yaml`, `services/calendar.py`): official schedules of BLS,
  BEA, the Fed, Eurostat and ONS, and hand-copied dates of the FOMC, ECB, Bank of England and EIA.
  «📅 رویدادهای امروز» once a Tehran day between 07:30 and 11:00; `/calendar`; `calendar [day]` in
  the CLI. Summer time by the institution's own zone.
- **Market data** (`config/market_data.yaml`): CoinGecko in crypto posts (**off**: the owner decides),
  ECB reference rates in `/asset EUR/USD`.
- **Channels and languages** (`config/channels.yaml`, `languages.yaml`, `services/editions.py`): 8
  Persian market channels and 12 languages, all off. Rules + one AI check for every translation.
- **robots.txt by RFC 9309** (`domain/robots.py`); two sources had to be switched off.
- **Database:** Alembic `0004`: `calendar_events`.

## Phase 5 — what is built

- **Breaking** (`domain/breaking.py`): 🚨 for fresh, important, undisputed news, at most 3 an hour;
  checked again just before the send. Extra channels say it in their language.
- **Digests** (`domain/digest.py`, `services/digest.py`): daily 22:00, weekly Saturday 11:00 Tehran,
  from posts already sent; no AI.
- **Trends** (`domain/trending.py`, `services/insights.py`): private alerts and `/trending`.
- **Editorial rules** (`config/rules.yaml`, `domain/rules.py`): a small grammar, never `eval`.
- **Settings in the bot** (`domain/admin_state.py`): `/settings`, `/sources on|off`; `/stats`, `/ai`,
  `/rules`, `/channel`; a reliability change is only suggested, from the owner's own decisions.
- **Dashboard** (`api/`): read-only, token, strict CSP; inside `serve`, `127.0.0.1:8084`.
- **Mother bot** (`adapters/mother.py`): signed webhook, counts only.
- **Small free database:** the config is mirrored only when it changed, recent items and the
  glossary are read only when needed (91 → 20 KB per quiet run), daily clean-up.
- **Database:** Alembic `0005`: `trending_topics`.

## Known limits

- The breaking and digest thresholds were chosen without real Gemini scores: watch the test channel.
- Trends need 24 hours of history and count only assets and the institutions of `stories.yaml`.
- The digests are Persian and go to the main target only.
- The server's memory was measured here (about 130 MB with the dashboard), not on the owner's VM.

- The hand-copied dates need a yearly look (`checked` / `until` in `calendar.yaml`; the bot tells the
  owner when a schedule has ended). BLS had not published its 2027 dates on 2026-12-24.
- Eurostat gives days without hours. The calendar has no forecasts and no results: they are news.
- The calendar post is Persian and goes to the main target only.
- The rules for translations catch figures, units, clean reversals, lost doubt and signal wording;
  the AI check does the rest. Have a speaker read each language in the test channel first.
- A story with contradicting reports is not translated.

- With the active sources (one English outlet, one Persian crypto outlet, institutions) two
  independent reports of one event will be rare; most posts stay «گزارش اولیه» or «رسمی».
- Matching needs a subject listed in `config/stories.yaml` or `markets.yaml`. A missed match costs an
  extra post. A monthly and an annual rate with no period in the text can look contradictory: the
  owner is asked.
- A sent post is never edited; what comes later is a reply. Without an AI key there are no stories.

- The guards compare words and figures, not meaning. The AI verifier covers part of the rest; a wrong
  but plausible sentence without figures can still pass. Watch the test channel before `main`.
- Unforeseen wording in a correct draft costs a rewrite or a card.
- No real Gemini call was made while building (no key here): run `ai-check` first.
- Buttons and commands are read at the next run (15 minutes on Actions, 1 minute on the server).
- One outlet is never "confirmed" (confidence ≤ 69).
- The rules read words, not meaning: some news is held or dropped without need, and a sensitive item
  worded in an unforeseen way can pass.
- Mostly official institutions, one English news feed and one Persian crypto feed: the other media
  forbid automated use, or their terms could not be read (`docs/SOURCES_CHECK.md`).

## TODO

- Dedup still reads numbers with `domain/text.normalize_numbers` (English and Persian notation): move
  it to `domain/quantities.py` when a source in another language is switched on.
- When the shared core of Wanger News Phase 8 is in `main`, replace the copied core.

## Waiting for the owner

- Is the channel non-commercial (no ads, paid posts, referral)? Only then may the free CoinGecko plan
  be switched on (`market_data.yaml`).
- Which extra channels or languages to start.
- Check the terms in `config/glossary.yaml` (or with `/names` in the bot).
- When to switch to the main channel.
- Doubtful sources stay off (owner's decision, 2026-12-23) unless a written permission arrives.
