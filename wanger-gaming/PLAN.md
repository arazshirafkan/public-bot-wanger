# Wanger Gaming News — plan and status

| Phase | Scope | Status |
|---|---|---|
| 1 | skeleton, database + migrations, tested sources, normalization, classification, dedup, publishing to the **test** channel, CLI, workflow, tests | **done** (2026-12-23) |
| 2 | AI, verified English base text, multi-language engine, human review, glossary of game names | not started |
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
- **Publishing:** `dry_run` (default) or `test`. `main` is refused.
- **Runs:** GitHub Actions every 15 minutes (`9-59/15`), or `serve` on the always-on server; Actions
  stands by while the server's heartbeat is fresh.
- **Retention:** logs 14 days, article texts 30 days; keys are kept for ever.

## Known limits of Phase 1

- Posts show the source's own title in its own language; no summary and no translation.
- `held` items wait in the database: the review cards arrive in Phase 2. Nobody is notified yet.
- Rules have no understanding: columns with an unusual title can pass, and some harmless items are
  held because their text mentions a sensitive word (on purpose: the safe side).
- The same event in different languages, or with a different headline, is posted once per outlet
  until Phase 3 (clustering).
- Two posts with the same title within 72 hours are taken as duplicates, so a second "Team Fortress 2
  Update Released" in three days is not posted.
- "Confidence below 50 → review" needs the AI's confidence (Phase 2).
- No Persian source: neither candidate could be reached from the build machine.

## For Phase 2

- `published_posts` already has the language in its key; `channels.language` exists.
- `config/languages.yaml` (13 languages, `chat_env`), translations in one request per item for all
  active languages, one stored row per (item, language, prompt version).
- Number checks per language (`1.250` German, `1 250` Russian, 万/亿 Chinese, Persian/Arabic digits).
- Budget of the free Gemini quota for 1, 3 and 13 languages, from the quota of the day.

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
