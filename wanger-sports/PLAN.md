# Wanger Sports — PLAN

Phases from the owner's spec. **One phase at a time; at the end of each, a report and a stop.**

| Phase | Scope (spec C15) | Status |
|---|---|---|
| 1 | Collection, normalization, rule-based sport classification, dedup levels 1–2, Telegram publishing to the **test** channel, CLI, Actions | ✅ built (2026-12-18), waiting for the owner's review |
| 2 | AI (Gemini free tier) translation + summary, entity extraction with the glossary, importance and confidence, **basic human review**, publishing to the main channel (after the owner's approval) | ⏳ |
| 3 | Story clustering, transfer/injury intelligence, multi-source verification, contradictions, claim/evidence | ⏳ |
| 4 | Sports data provider: fixtures, results, lineups, standings (live score if a free option exists) | ⏳ |
| 5 | Breaking, trending, transfer sagas, timelines, related news | ⏳ |
| 6 | Full admin bot, analytics, daily/weekly reports, AI cost tracking, source reliability history | ⏳ |
| 7 | Web dashboard, full multi-channel, multilingual, recommendation | ⏳ |

The roadmap's design is in `ARCHITECTURE.md` §Future (spec section C).

## Phase 1 — what is built

- **Config:** `config/sources.yaml` (33 seed sources, 29 active), `config/sports.yaml` (20 sports
  + `other`, 24 competitions, en/fa keywords, Persian hashtags), `config/pipeline.yaml` (every
  threshold). `validate-config` checks every reference.
- **Database:** Alembic `0001` with exactly the Phase 1 tables: `sources`, `source_health`,
  `sports`, `channels`, `articles`, `published_posts`, `processing_jobs`, `system_logs`,
  `settings`. Upgrade/downgrade tested on SQLite and PostgreSQL; `alembic check` reports no drift.
- **Ingest:** safe fetcher (http/https only, ports 80/443, private/internal IPs blocked at every
  redirect hop, ≤ 5 redirects, 5 MB, 15 s, retries with exponential backoff + jitter, Retry-After),
  robots.txt (cached 24 h), ETag/Last-Modified (304), per-source `rate_limit`, circuit breaker in
  `source_health`.
- **Normalization:** HTML → text, canonical URL (tracking params removed), UTC, language detection,
  `image_url` stored only.
- **Sport classification** (rule-based, explainable — every decision keeps its matched keywords).
- **Dedup** levels 1 and 2 (below).
- **Freshness:** a source's first fetch stores everything as `baseline` (never posted); items older
  than `MAX_ARTICLE_AGE_HOURS` (6) are `stale` at ingest and `expired` at publish time;
  `MAX_POSTS_PER_RUN` (5) per run.
- **Publishing:** `dry_run` (default) / `test` (test channel) / `main` (refused in Phase 1). The bot
  must be an administrator with "Post messages" in the channel, else a clear error. Never twice:
  unique claim per (article, channel); unknown outcomes become `uncertain` and are never resent;
  429 `retry_after` respected; 4096-char limit.
- **Post format (B5):** `📰 title` / `📰 منبع: source` / `🔗 link` / up to 3 hashtags, all escaped.
- **CLI:** `run-once [--dry-run]`, `sources list|test`, `seed`, `validate-config`, `db-check`, `migrate`.
- **Actions:** `.github/workflows/wanger-sports.yml` (tests on push; cron every 15 min; gated on
  the database secret; concurrency group `wanger-sports-run`).

## Dedup thresholds (measured on `tests/fixtures/dedup_pairs.yaml`)

Level 1 — exact: the same canonical URL key, the same feed GUID, or the same content hash (only
for texts of ≥ 3 tokens). Level 2a — near text: SimHash (64-bit, 2-word shingles) Hamming ≤ 12 as a
prefilter, then token-set Jaccard ≥ 0.8 and **the same numbers**, for texts of ≥ 8 tokens.
Level 2b — near title: rapidfuzz `fuzz.ratio` ≥ **92** on normalized titles of ≥ 4 tokens, with the
same numbers. Window: 72 hours.

| Pair (shortened) | Duplicate? | `fuzz.ratio` | `token_sort_ratio` | Decision |
|---|---|---|---|---|
| Arsenal beat Chelsea 2-1 in (the) Premier League | yes | 95 | 95 | ✔ duplicate |
| Salah signs (a) new Liverpool contract until 2028 | yes | 98 | 98 | ✔ duplicate |
| The Chequered Flag Podcast (repeated) | yes | 100 | 100 | ✔ duplicate |
| Verstappen takes pole for (the) Abu Dhabi GP | yes | 96 | 96 | ✔ duplicate |
| NBA trade intel: Execs/execs on (the) … | yes | 96 | 96 | ✔ duplicate |
| Man Utd sack manager after 4-0 defeat (+ suffix) | yes | 92 | 92 | ✔ duplicate (at the threshold) |
| … beat … 2-1 vs … draw 2-2 | no | 88 | 83 | ✔ different (score and ratio) |
| … contract until 2028 vs 2029 | no | 98 | 98 | ✔ different (numbers differ) |
| Liverpool v Arsenal: match preview vs report | no | 86 | 86 | ✔ different |
| Arsenal v Chelsea (3 words) | no | 100 | 100 | ✔ too short for level 2 |
| Djokovic vs Alcaraz withdraws from Australian Open | no | 87 | 83 | ✔ different |
| England bowled out for 150 vs England bowl SA out for 150 | no | 69 | 95 | ✔ different |
| Arsenal beat Chelsea 2-1 vs Chelsea beat Arsenal 2-1 | no | 83 | **100** | ✔ different |

`token_sort_ratio` was rejected: it ignores word order and calls a swapped winner/loser identical
(100). `fuzz.ratio` ≥ 92 separates every labelled pair; the closest negatives are 88 and 87. The
test `tests/test_dedup.py` checks every pair, so a threshold change that breaks one fails CI.

## Real TODOs

- **Owner:** confirm or change the proposed `reliability_score` and `priority` of each source.
- **Owner:** choose the Persian sources (`varzesh3`, `isna-sport` are candidates; both unreachable
  from the build machine) and decide on `uefa` (invalid XML) and `mma-fighting` (HTTP 404).
- **Owner:** create the bot, the test channel (bot as admin with "Post messages"), the free
  database, the secrets and variables (README).
- `hltv` returns HTTP 403 to GitHub's runners (works elsewhere): the circuit breaker pauses it;
  the owner decides whether to keep it.
- `formula1-com` items are undated: they get the fetch time, so the freshness rule cannot see
  their real age (low risk: the first fetch is baseline, and later items really are new).
- Multi-sport feeds put many items into `other` (BBC Sport: 23 of 50) — by design (no guessing);
  Phase 3 entities will improve it. More keywords can be added in `config/sports.yaml`.
- Not added to `deploy/` (the always-on server): Phase 1 has no `serve` command. Add it when the
  owner wants the bot on the server.
- The shared core (Wanger News Phase 8) will replace the copied core modules (ADR-001).
- GitHub disables schedules in a public repository after 60 days without commits; an external
  timer (cron-job.org → workflow_dispatch) avoids that, as for Wanger News.
