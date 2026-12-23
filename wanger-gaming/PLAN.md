# Wanger Gaming News — plan and status

| Phase | Scope | Status |
|---|---|---|
| 1 | skeleton, database + migrations, tested sources, normalization, classification, dedup, publishing to the **test** channel, CLI, workflow, tests | **done** (2026-12-23) |
| 2 | AI, verified English base text, multi-language engine, human review, glossary of game names | **done** (2026-12-23) |
| 3 | story clustering, several sources, contradictions, claims/evidence, release-date history | not started |
| 4 | free games and big sales, release calendar (free, permitted APIs only) | not started |
| 5 | breaking, trends, digests, editorial rules, statistics, dashboard, always-on server, mother bot | not started |

A phase starts only when the owner says so.

## Phase 1 — what exists

- **Sources:** 30 in `config/sources.yaml`, 22 active in 5 languages (en, fr, de, es, ru); see
  `docs/SOURCES_CHECK.md`. Circuit breaker, ETag, robots.txt, per-source interval and burst limit.
- **Classification** (`config/gaming.yaml`, no AI): gaming or not, platforms, publishers, series,
  22 event types + `other`, and one of `publish` / `held` / `filtered` / `irrelevant`, with the
  keywords that caused it. 47 real headlines are labelled in `tests/fixtures/classified_titles.yaml`.
- **Dedup** levels 1 and 2 (below). **Freshness:** baseline, 6-hour age limit, 5 posts per run.
- **Publishing:** `dry_run` (default) or `test`; `main` since Phase 2, only when the owner says so.
- **Runs:** GitHub Actions every 15 minutes (`9-59/15`), or `serve` on the always-on server; Actions
  stands by while the server's heartbeat is fresh.
- **Retention:** logs 14 days, article texts 30 days; keys are kept for ever.

## Phase 2 — what exists

- **Base text:** English, structured, checked against the source by rules and by a second AI request.
- **Languages:** 13 packs in `config/languages.yaml`; `fa`, `en`, `ru` on. `/lang on|off`.
- **Review:** cards with ✅ 📤 ✏️ ❌ in the admins' private chats; an edit reaches every language.
- **Commands:** `/languages`, `/lang`, `/game`, `/releases`, `/names`, `/name`, `/pending`, `/settings`,
  `/pause`, `/sources`, `/channel`, `/stats`, `/ai`, `/status`.
- **Budget:** 200 requests a day is an assumption. Google publishes no fixed number; the owner reads the
  project's real one in AI Studio and sets `ai.max_calls_per_day`. A lower limit that Google names in
  an error is learned.

| Languages | requests per item, full batches | items a day of 200 | items one by one |
|---|---|---|---|
| 1 (not English) | 0.67 | ~300 | 4 requests, ~50 |
| 3 (fa, en, ru) | 0.83 | ~240 | 4 requests, ~50 |
| 13 | 2.5 | ~80 | 4 requests, ~50 |

A rewrite adds up to 2 requests to its batch. On 2026-12-23 the feeds had 105 items of the last 24 hours
that need a text (93 `publish`, 12 `held`).

## Known limits

- **No real AI answer has been seen yet:** the build machine has no key. The prompts must be judged on
  the test channel (`ai-check`, then `test` mode) before any public channel opens.
- The checks see numbers, months, names, language and words of doubt. A wrong verb or cause is caught
  only by the AI check, so a bad translation is unlikely, not impossible.
- Word lists (doubt, months) of the 13 languages were not reviewed by native speakers. A missing word
  rejects a good translation; it does not let a bad one through.
- The names in `config/glossary.yaml` are unverified proposals and are not used.
- The same event from several outlets is posted once per outlet until Phase 3 (clustering).
- `/releases` and `/game` know only what this bot has published or stored; the history of delays is
  Phase 3.
- No Persian source: neither candidate could be reached from the build machine.

## Dedup thresholds (`tests/fixtures/dedup_pairs.yaml`)

Level 1 — exact: same canonical URL key, feed GUID or content hash. Level 2a — text: SimHash (64-bit,
2-word shingles) Hamming ≤ 12, then Jaccard ≥ 0.8 and the same numbers, for ≥ 8 tokens. Level 2b —
title: rapidfuzz `ratio` ≥ 92 on normalized titles of ≥ 4 tokens, with the same numbers. 72 hours.

| Pair | Duplicate? | ratio | Why |
|---|---|---|---|
| same headline, an article and commas differ | yes | 98 | ratio |
| "- publisher" / "- CEO" added at the end | yes | 97 | ratio |
| different sales figure, year or version number | no | 98 | the numbers differ |
| different game, same sentence | no | 90 | below 92 |
| launch trailer / gameplay trailer | no | 84 | below 92 |
| buyer and seller swapped | no | 83 | word order matters |
