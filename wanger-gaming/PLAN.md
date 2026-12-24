# Wanger Gaming News — plan and status

| Phase | Scope | Status |
|---|---|---|
| 1 | skeleton, database + migrations, tested sources, normalization, classification, dedup, publishing to the **test** channel, CLI, workflow, tests | **done** (2026-12-23) |
| 2 | AI, verified English base text, multi-language engine, human review, glossary of game names | **done** (2026-12-23) |
| 3 | story clustering, several sources, contradictions, claims/evidence, release-date history | **done** (2026-12-23) |
| 4 | free games and big sales, release calendar (free, permitted APIs only) | **done** (2026-12-24) |
| 5 | breaking, trends, digests, editorial rules, statistics, dashboard, always-on server, mother bot | **done** (2026-12-24) |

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

## Phase 3 — what exists

- **Stories:** reports of one event within 48 hours are one story and one post. Roles: lead, support
  (merged), update (posted as a reply to the lead), contradiction (a human decides). A plain repeat in
  English is merged before the AI and costs no request.
- **Several sources:** outlets of one owner, copied texts and reports that cite the same outlet count as
  one origin. Confidence: one source ≤ 69, two ≤ 89, an official source ≥ 90, contradicted ≤ 49. A
  post names up to three independent sources if they reported before it went out.
- **Contradictions:** release date, number of people laid off, copies sold, deal value, denial of a rumour.
  A lead that is not out yet is held; an approved post says "Reports differ" with every side.
- **Claims and evidence:** each claim keeps the excerpt of every report that supports or denies it.
- **Release history:** first date, more precise, delayed, earlier, cancelled, disputed; per platform when
  the reports name different ones. `/game`, `/releases`.
- **Commands:** `/stories`, `/story N`, `/split N`.

## Phase 4 — what exists

- **Free games:** GamerPower's documented API, once an hour. Full games in the big stores with a known end at
  least 8 hours away; no keys, DLC, betas or small shops. An offer is an article like any other (baseline,
  dedup, stories, AI text, checks, translation). `/free` lists the current ones with their end.
- **Big sales:** only seasonal sales of the platforms' own stores, from the news feeds. Other shops are deals
  and are left out.
- **Release calendar:** IGDB, once a day, 180 days ahead, games with 5 or more followers. `/releases` and
  `/game` show it next to our own news. Works only with the owner's Twitch client.
- **Weekly post:** Mondays from 08:00 UTC, up to 12 games of the next 7 days, in every language that is on,
  without AI. A game whose date differs in our own news is left out.

## Phase 5 — what exists

- **Breaking:** `articles.breaking_at` (migration 0005), set on approval (rules or human). 🚨, first in the
  queues, with sound at night. Thresholds and caps: `config/pipeline.yaml` → `breaking`.
- **Trends:** distinct stories of a day or week against the usual rate of 14 days; `/trends`, dashboard, digests.
- **Digests:** daily 21:00, Sunday 19:00, local time of each language; titles and links of the channel's own posts.
- **Editorial rules and daily limits:** `config/editorial.yaml`, `/rules`. They only make the bot stricter.
- **Quiet hours:** silent posts from 23:00 to 08:00 local time.
- `/stats [days]`, the read-only dashboard (`serve`, port 8083 of the server's localhost), the signed mother webhook.
- The server itself is **off** until the owner adds `wanger-gaming` to `COMPOSE_PROFILES`.

Thresholds of Phase 3: `config/pipeline.yaml` → `stories`, chosen on 17 real pairs in
`tests/fixtures/story_pairs.yaml` and looked over on 430 live items of 2026-12-23.

## Known limits

- The breaking and trend thresholds were chosen without real traffic; judge them on the test channel.
- No mother bot exists yet; the webhook was tested only against a fake receiver.
- The owner's server was not reachable from the build machine: its free memory is unknown.

- Matching is lexical, on the English texts. Two outlets that describe one event with few common words
  stay two stories (two posts); a wrong merge is undone with `/split N`.
- Confirmation counts independent *outlets that repeat each other's facts*, not eyewitnesses: a mistake
  copied without naming its source looks independent.
- The release history starts with this phase; earlier news is not filled in. A post that is already out
  is not edited when more sources or a contradiction arrive.

- **IGDB has not been tried with a real key** (none on the build machine): the request and the answer follow
  its documentation. Run `calendar-check` first. Its calendar uses a game's *first* release, so a later port
  to another platform is missing.
- GamerPower gives times without a zone; they are read as New York time, which matches its RSS feed.
- **No real AI answer has been seen yet:** the build machine has no key. The prompts must be judged on
  the test channel (`ai-check`, then `test` mode) before any public channel opens.
- The checks see numbers, months, names, language and words of doubt. A wrong verb or cause is caught
  only by the AI check, so a bad translation is unlikely, not impossible.
- Word lists (doubt, months) of the 13 languages were not reviewed by native speakers. A missing word
  rejects a good translation; it does not let a bad one through.
- The names in `config/glossary.yaml` are unverified proposals and are not used.
- `/releases` and `/game` know only what this bot has read since it started.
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
| different game, same sentence | no | 90–94 | a word is swapped for an unlike one |
| launch trailer / gameplay trailer | no | 84 | below 92 |
| buyer and seller swapped | no | 83 | word order matters |
