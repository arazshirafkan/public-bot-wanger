# Wanger Sports — PLAN

Phases from the owner's spec. The owner first asked for one phase at a time; on 2026-12-19 they
asked for all remaining phases (3–7) in one go, with one report at the end.

| Phase | Scope (spec C15) | Status |
|---|---|---|
| 1 | Collection, normalization, rule-based sport classification, dedup levels 1–2, Telegram publishing to the **test** channel, CLI, Actions | ✅ built (2026-12-18) |
| 2 | AI (Gemini free tier) translation + summary, entity extraction with the glossary, importance and confidence, **basic human review**, publishing to the main channel (after the owner's approval) | ✅ built (2026-12-18) |
| 3 | Story clustering, transfer/injury intelligence, multi-source verification, contradictions, claim/evidence | ✅ built (2026-12-19) |
| 4 | Sports data provider: fixtures, results, lineups, standings (live score if a free option exists) | ✅ built (2026-12-19): fixtures, results, standings; line-ups and live scores not free (see below) |
| 5 | Breaking, trending, transfer sagas, timelines, related news | ✅ built (2026-12-19) |
| 6 | Full admin bot, analytics, daily/weekly reports, AI cost tracking, source reliability history | ✅ built (2026-12-19) |
| 7 | Web dashboard, full multi-channel, multilingual, recommendation | ✅ built (2026-12-19) |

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

## Phase 2 — what is built

- **AI** behind the `AIProvider` port; Gemini (free tier) over REST: the key only in the
  `x-goog-api-key` header, JSON schema output validated with Pydantic, safety settings, a fallback
  model when the first is overloaded, quota errors classified (a stated daily limit is kept).
  Prompts are versioned files (`prompts/summarize.fa.v1.md`, `verify.v1.md`, `rewrite.fa.v1.md`);
  article text is data between random-boundary markers.
- **AI stage** (`services/ai_stage.py`): batches of 4; cache by (text, prompt version);
  summarize → guard layer 1 → verify → one rewrite → else a human; every call in `ai_runs`
  (tokens, cost, prompt version, status). Budget: 12 calls/run, 200/day paced over the day;
  dry runs ≤ 2 calls.
- **Accuracy (A6):** `domain/guard.py` — numbers, Latin names, entities, «quotes», claim /
  transfer / injury evidence must be in the source; verified glossary spellings; Persian text,
  length limits, no links/markup. Transfer levels only lowered (`domain/transfer.py`).
  «اطلاعات کافی برای تأیید این مورد وجود ندارد.» / «زمان بازگشت هنوز مشخص نیست.» are used.
- **Entities + glossary (C3):** entities (fa + original + type) on `articles` (teams, players,
  coaches); `config/glossary.yaml` (37 unverified proposals) → `name_glossary`; new names →
  proposals; `/names`, `/name`.
- **Scores:** importance (source priority, sport and competition weights, AI factors, recency)
  and confidence (reliability, primary source, guard; single source ≤ 69), each with its
  breakdown in `articles.scores`.
- **Human review (C9):** `config/editorial.yaml` — sensitive event types (transfer rumours,
  deaths, suspensions, injuries, legal; cannot be removed), sensitive words in the source,
  importance ≥ 90, confidence < 50, guard failures, insufficient information → a card to the
  owner/admins with ✅ تأیید · 📤 انتشار فوری · ✏️ ویرایش · ❌ رد; per-event-type mode
  auto / semi / manual. Taps and commands are read with getUpdates at the next run (ADR-013).
  Commands: /start /help /status /pending /approve /publish /reject /names /name.
- **Templates (C14):** normal 📰, transfer 🔄 + level, result ⚽ + 🏆, injury 🏥 + return,
  breaking 🚨; max 3 hashtags; status line «📌 وضعیت».
- **Main channel (B2):** `PUBLISH_MODE=main` (owner's switch) only with the AI on; never a post
  without a Persian text there.
- **Migration 0002** (ai_runs, summaries, review_requests, name_glossary, telegram_updates, new
  `articles` columns); queued Phase 1 items go back to `new` so they get a Persian text.
- **CLI:** `ai-check` (one real call on a made-up item), `validate-config` checks the prompts.

## Phase 3 — what is built

- **Stories** (`domain/stories.py`, pure; `services/stories.py`): a report joins a story inside
  36 h when sport and event family fit (result + report + line-up = one family; a rumour and an
  official transfer = one family) and it shares ≥ 2 names (glossary spellings and aliases count
  as one name) or 1 name + a similar title, or a very similar title. A transfer story is about
  ONE player. Conservative: a wrong merge hides news, a missed merge only costs a post.
- **Roles:** lead (the story's post), support (the same news elsewhere: `merged`, no post, raises
  the story's confidence), update (something new for a published story — a stronger transfer
  level, a fee / contract / return date / ban length it did not have: a 🔁 post sent as a REPLY
  to the story's post), contradiction (a human decides; the lead waits too if not yet sent).
- **Merging without AI:** a plain repeat (≥ 2 shared glossary names, no "official / fee / out
  for / denies …" words, no different score) of a story whose lead has a checked summary is
  merged before the AI: no call.
- **Independent sources (C6):** `sources.yaml` → `owner_group` (one newsroom = one source) and
  nearly identical texts (an agency copy) = one origin. Confidence (ADR-017): 1 source ≤ 69,
  2 ≤ 89, 3+ uncapped, + 8 per extra source; an official source confirming it ≥ 95; a
  contradiction ≤ 59; a failed guard ≤ 49 (always wins).
- **Contradictions:** score, fee, contract length, return date, ban length (numbers differ),
  report vs denial → «⚠️ گزارش‌های متفاوت» with every source's value, in the review card and in
  the post; never a side picked. Same owner group = a correction, not a contradiction.
- **Claims + evidence (C6):** each checked claim with its verbatim excerpt; later reports that
  contain its names and numbers add evidence; ≥ 2 independent origins = «confirmed», an
  official denial = «denied».
- **Records:** `transfers` (C6 type list, level after `domain/transfer.py`, a "done" type lowered
  with the level), `injuries` (body part, severity, return only if stated), `suspensions`
  (reason, length only if stated). Prompt versions `summarize_fa_v2`, `rewrite_fa_v2`.
- **Line-ups:** «🟢 ترکیب رسمی» only from an official source, else «⚠️ ترکیب احتمالی».
- **Migration 0003** (story_clusters, claims, evidence, transfers, injuries, suspensions,
  `articles.story_id/story_role`), status `merged`.

## Phase 4 — what is built

- **football-data.org free plan** behind `SportsDataProvider` (`adapters/sportsdata/`): key only
  in the `X-Auth-Token` header (secret `WANGER_SPORTS_FOOTBALL_DATA_KEY`), one fixed host, 8
  requests/min (plan: 10), ≤ 4 per run. No key or any error → the stage is skipped; the news
  pipeline never waits for it and no result is ever guessed.
- **Tables** (migration 0004): `teams`, `matches` (C2 fields, status scheduled / live /
  finished / postponed / cancelled / suspended), `standings` (latest table per competition).
- **Posts from data (no AI):** ⚽ «نتیجهٔ نهایی» when the provider first reports a tracked match
  finished (≤ 6 h; Persian team names from the glossary, else the original), and once a day
  after 10:00 Tehran «📅 بازی‌های امروز» (kick-off in Tehran time). Same never-twice claim.
- **Cross-check (C7):** a news report naming both teams of one finished match: a different score
  → human review with «⚠️ گزارش‌های متفاوت» (football-data.org vs the outlet); the same score →
  one more independent source.
- **Commands:** `/standings [PL|PD|SA|BL1|FL1]`, `/fixtures`. **CLI:** `data-check`.
- **Live scores / line-ups (C7 report):** the free plan has no line-ups or statistics and its
  scores are delayed; live scores also need an always-on process (not a 5–15 min Actions cron).
  Free options checked: football-data.org (free: delayed, 12 competitions, 10 req/min) is the
  one used. Live score = a paid plan + the always-on server (`deploy/`) — the owner's decision.

## Phase 5 — what is built

- **Breaking** (`domain/breaking.py`, `pipeline.yaml` → `breaking`): fresh (≤ 1 h) and important
  enough — general threshold 85, lower ones for the C6 kinds (official transfer 75, death 50,
  coaching change 70, record 75 …); at most 3 🚨 per hour. A flag only: never a safety check.
- **Trending** (`domain/trending.py`): distinct stories per player / team / coach in 30 min and
  2 h windows vs their rate over the previous 72 h (copies of one story count once); ≥ 3 stories
  and ≥ 3× the usual → a `trending_topics` row (history kept) and a private alert to the admins
  (once per entity per 12 h). `/trending`.
- **Transfer sagas:** `transfers` rows by player → `/transfers` (the week: 🔴 → 🟡 → 🔵 per
  player) and `/transfers name` (the saga, step by step).
- **Story timeline:** `/story N` — sources, independent count, contradictions, timeline (Tehran
  time), claims and their status.
- **Related news:** a story's first post links up to 2 published stories of the last 7 days
  that share its player or ≥ 2 names («📎 مرتبط»).
- **Matching fixes:** the spellings of one name (glossary original + aliases) count as ONE shared
  name; before the AI the titles must also be similar (`min_title_jaccard_before_ai`).
- **Migration 0005** (`trending_topics`).

## Phase 7 — what is built

- **Always-on server** (`serve.py`, `python -m wanger_sports serve`; `deploy/`): a full run every
  60 s (commands and taps answered within about a minute), a heartbeat in `settings`, the
  dashboard. Scheduled Actions runs (`trigger=cron`) **stand by** while the heartbeat is younger
  than 5 min and take over when the server stops (SIGTERM clears it at once). `health` = the
  Docker healthcheck; `/status` says who runs the bot. In `deploy/docker-compose.yml` behind the
  `wanger-sports` profile: **off on the server until the owner opts in**, so it can never disturb
  Wanger News' deploys.
- **Read-only dashboard + API** (`api/app.py`, the `[api]` extra: FastAPI + uvicorn): `/` (a page
  with a strict CSP, the token kept in `sessionStorage`), `/api/overview`, `/api/articles?status=`,
  `/api/stories`, `/api/sources`, `/api/ai`, `/api/trending`, `/api/recommend`. Bearer token
  `WANGER_SPORTS_DASHBOARD_TOKEN` (≥ 16 characters, compared in constant time); no token → no
  dashboard. No write route at all: every decision stays in the bot. On the server it listens on
  `127.0.0.1:8081` only (an SSH tunnel; deploy/README.md).
- **Multi-channel** (`config/channels.yaml`, `domain/routing.py`, `services/editions.py`): extra
  channels by sport / competition / event type / min importance / min confidence (≥ 50) /
  breaking only. An item goes there only after the main channel published it. The chat comes from
  the variable in `chat_env` (never in git). In `test` mode every edition goes to the test channel
  first. Never twice (`edition:<channel>:<article>`). The 3 sample channels are **off**.
- **Multilingual** (English; Arabic and Turkish ready): prompt `localize_v1` translates the
  checked Persian summary (4 items per call, 1 call per run by default, inside the daily quota);
  a deterministic check (`domain/localize.py`: no number that is not in the source or the summary,
  bounded length) — a failed check is stored and never published; never translated twice
  (`summaries`, origin `localize`). Template `formatting/templates_i18n.py`.
- **Recommendation** (`domain/recommend.py`): published stories of 14 days ranked by shared
  names, importance and recency — `/recommend N` or `/recommend Kane, Bayern`, and
  `/api/recommend`.
- No migration (the Phase 1–6 tables hold everything).

## Phase 6 — what is built

- **Editorial rules engine** (`domain/rules.py`, `config/rules.yaml`, spec C11): rules as data
  (`when: event_type == transfer_rumor and confidence < 70` → `then: {human_review: true}`),
  parsed by a small grammar (and/or/not, ( ), == != < <= > >= in, lists) — never `eval`. Actions:
  `human_review`, `hold`, `priority` (critical/high/normal/low: the publish queue order),
  `confidence_min` (only when the guard passed and nothing contradicts it), `confidence_max`,
  `breaking`. Rules only make the bot stricter or reorder it: the safety checks run first and a
  rule can never publish what they send to a human. Matched rules are stored in
  `articles.scores.rules`; the card says «قاعدهٔ سردبیری: …». The 3 spec examples are in the file
  (the 4th, `duplicate_similarity > 0.92 → merge`, is the dedup thresholds). `/rules`.
- **Admin settings from the bot** (`domain/admin_settings.py`): `/settings` (mode, min_confidence
  ≥ 50, min_importance, breaking threshold and per-hour cap, max_posts, ai_calls, review_cards,
  daily_hour — each bounded), `/pause` `/resume` (no channel post at all), `/sources on|off ID`,
  `/sports on|off ID`. Stored in `settings`, applied on top of the files at the start of every
  run (the files are never rewritten).
- **More commands:** `/leagues`, `/channel` (read-only: the channel and mode stay env decisions),
  `/stats` (24 h: statuses, posts, sports, busiest sources, event types), `/ai` (calls, failures,
  tokens and estimated cost per operation, today and 7 days; the quota), `/live` (explains that
  live scores are not free and shows the stored matches of the last hours).
- **Digests** (`domain/digest.py`, `services/digest.py`, `pipeline.yaml` → `digest`): «Wanger
  Sports Daily» at 22:00 Tehran — per sport (with its emoji) the most important posts of the day,
  only sports with important news, none on a quiet day — and the weekly top 10 on Friday 21:00.
  Built only from posts already sent (Persian title + link to the post); no AI call. Never twice
  (`daily:<date>`, `weekly:<YYYY-Www>` through `publish_text`).
- **Source reliability history** (migration 0006, `source_reliability_history`): every change of
  `reliability_score` in `sources.yaml` is a row. `/sources` shows health, the last changes and a
  **suggestion** (rejected share in 30 days, `domain/reliability.py`) — shown only, never applied.
- **Mother bot** (`adapters/mother/webhook.py`): the same signed protocol as Wanger News
  (HMAC-SHA256, `X-Wanger-*` headers), HTTPS only, SSRF-checked; a `run` report when a run
  published, sent cards or failed. Off unless `WANGER_SPORTS_MOTHER_URL` and `_SECRET` are set.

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

Phase 7:

- **Owner (optional):** to run the bot on the always-on server, after merge: `bootstrap.sh`, fill
  `/opt/wanger/env/wanger-sports.env`, `COMPOSE_PROFILES=wanger-sports` in `deploy/.env`
  (deploy/README.md). Until then GitHub Actions runs it, as before.
- **Owner (optional):** extra channels: set `enabled: true` in `config/channels.yaml`, create the
  channel (bot as admin), set its variable (e.g. `WANGER_SPORTS_EN_CHANNEL_ID`) in GitHub
  variables and/or the server's env file. Read the English posts in the test channel first.
- **Owner (optional):** `WANGER_SPORTS_DASHBOARD_TOKEN` (server env file) for the dashboard.
- The Docker image was not built here (this sandbox's proxy blocks PyPI inside Docker builds);
  `deploy.yml` builds it on GitHub (arm64). The wheel was built and checked.
- Real translations were not tested (no Gemini key): the tests use `tests/fake_ai.py`.

Phase 6:

- **Owner (optional):** to connect the mother bot, add the secrets `WANGER_SPORTS_MOTHER_URL`
  (https) and `WANGER_SPORTS_MOTHER_SECRET` (the same HMAC key the mother bot expects).
- Commands and settings are read on the next run (≤ ~15 min on Actions); instant answers come
  with the always-on server (Phase 7 `serve`).
- Reliability suggestions need ≥ 10 human decisions per source in 30 days; until then none.

Phase 4:

- **Owner (optional):** register at football-data.org (free plan), save the key as the secret
  `WANGER_SPORTS_FOOTBALL_DATA_KEY`, run `data-check` from Actions. **Not tested with the real
  API** (no key here): the tests use recorded-shape JSON and a mock transport.
- **Owner:** check the glossary spellings of the clubs (result posts use them).
- Basketball / F1 / tennis data: no reliable free API found that fits; the port is ready for
  another adapter.

Phase 3:

- **Owner:** set `owner_group` in `config/sources.yaml` for sources owned by one group (e.g. two
  sites of the same newspaper), or they count as two independent sources.
- Story thresholds are in `pipeline.yaml` → `stories`; measured only on test cases so far —
  watch `system_logs` (`story_join`) in the first days.
- Embedding similarity (pgvector) would find more matches; not free on every database, so the
  rules stay deterministic (ADR-018).

Phase 2:

- **Owner:** create a Gemini API key in Google AI Studio (free tier) and save it as the secret
  `WANGER_SPORTS_GEMINI_API_KEY`; run `ai-check` from Actions. **Not tested with the real API
  yet** (no key in the build environment): every test uses `tests/fake_ai.py`. The first real
  outputs must be read in the test channel before `main`.
- **Owner:** check the 37 Persian spellings in `config/glossary.yaml` and set `verified: true`
  (or verify them in the bot with `/names`).
- **Owner:** press Start once in the bot (and each admin), or review cards cannot reach you.
- **Owner:** decide when to switch `WANGER_SPORTS_PUBLISH_MODE` to `main` (and set
  `WANGER_SPORTS_TELEGRAM_CHANNEL_ID`).
- Free-tier numbers (requests per day/minute) differ by model and change; `pipeline.yaml` →
  `ai` holds conservative values. If `ai_runs` shows `quota` often, lower `max_calls_per_run`
  or raise the interval.
- Taps wait for the next run (≤ ~15 min). Instant answers need the always-on server (`deploy/`,
  a `serve` command) — later, when the owner wants it.
- Single source → confidence ≤ 69 («گزارش اولیه»): ✅ multi-source confirmation built in Phase 3.
- Team/player popularity for importance (C6) is an admin table — later phase.

Phase 1:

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
