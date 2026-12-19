# Wanger Sports — ARCHITECTURE

A sports news bot: public RSS sources → normalize → classify the sport → dedup → a short Persian
summary (AI, checked against the source) → scores → a human for anything sensitive → Telegram.
Phases 1 and 2 are built; the rest of the spec (section C) is designed below and scheduled in
`PLAN.md`.

## Runtime (free)

```
GitHub Actions (cron */15, or workflow_dispatch)            free managed PostgreSQL (Neon / Supabase)
  python -m wanger_sports run-once ─────────────────────────▶ all state: sources, articles, posts,
     │                                                         jobs, locks, logs, settings
     ├─ fetch RSS (SafeFetcher: SSRF guard, robots.txt, ETag)
     ├─ Gemini API (free tier, Phase 2) ──▶ Persian summary / verify / rewrite (JSON, validated)
     └─ Telegram Bot API (parse_mode=HTML)
          ├─ getUpdates ◀── admins' taps and commands (read at the start of every run)
          ├─ review cards ──▶ the owner's / admins' private chats
          └─ posts ──▶ the test channel, or the main channel (PUBLISH_MODE=main, AI on)
```

Actions is stateless; every run is idempotent because the state is in the database: a run lock,
`processing_jobs`, and a unique claim per (article, channel). Docker / compose are for
development only. Redis is optional and not used: queue, lock and rate limit sit behind ports
(`ports.py`) with PostgreSQL implementations.

## Layers (ports & adapters)

| Layer | Package | Rule |
|---|---|---|
| Domain (pure) | `domain/` — text, urls, fingerprint, normalize, language, sports, duplicates, freshness, article, enums; Phase 2: summary, guard, transfer, glossary, scoring, editorial, quota | no I/O |
| Formatting (pure) | `formatting/` — `telegram_html` (escape, split), `post` (B5), `templates_fa` (C14 + review card) | every dynamic value escaped |
| Ports | `ports.py` — Clock, FeedFetcher, BotApi, RunLock, RateLimiter, AIProvider (`ai/provider.py`); future EventMatcher, SportsDataProvider | interfaces only |
| Adapters | `adapters/http` (fetcher, ssrf, robots), `adapters/feeds` (parser), `adapters/telegram` (client, types), `ai/gemini.py` + `ai/prompts.py` | the only network code |
| Persistence | `db/tables.py`, `db/repositories.py` | the only SQL |
| Services | `services/` — ingest, queue, ai_stage, review, inbox, commands, posts, publish, dedup, health, coordination, pipeline, sources_check | get ports injected |
| Composition | `runtime.py` (the only place that builds real adapters), `cli.py` | |

## The run (`Pipeline.run_once`)

1. **Lock** — a lease row `lock:pipeline` in `settings`, taken under `pg_advisory_xact_lock` (a
   transaction-scoped lock works through poolers such as Neon's/Supabase's). A second concurrent
   run returns `skipped_locked`. A crashed run frees the lease after 20 minutes.
2. **Seed** — mirror `config/sports.yaml`, `config/sources.yaml` and `config/glossary.yaml` into
   the tables (a source removed from the file stays, inactive; `reliability_score` always comes
   from the file; a name an admin verified in the bot is never un-verified by the file).
2b. **Inbox** (Phase 2) — getUpdates from the stored offset; every update is stored before the
   offset moves; review taps, edit replies and admin commands are applied (admins only).
3. **Ingest** (each source isolated: one failing source is logged, the rest continue) — circuit
   breaker → per-source rate limit → robots.txt → conditional GET → parse → normalize →
   classify the sport → freshness (`baseline` on the first fetch, `stale` if too old) → dedup
   (`duplicate` with level and score) → insert.
4. **Queue** — with the AI active (enabled + a key): `new` → `ai_pending` + an `ai` job; without
   it (Phase 1 path): `new` → `queued` + a `publish` job with the source's priority.
4b. **AI** (Phase 2, `services/ai_stage.py`) — batches of 4: cache → `summarize` → guard layer 1
   (deterministic) → `verify` (layer 2) → one `rewrite` (+ verify) on any issue → transfer level
   checked (only lowered) → importance + confidence → sensitivity → route: `queued` (+ publish
   job, priority = importance), `pending_review` or `held`. New names → unverified proposals.
   Every call is an `ai_runs` row. Quota/outage → jobs back untouched; failures → a human after
   `ai.max_attempts`.
4c. **Review** (Phase 2) — waiting items that became too old expire; cards for new
   `pending_review` items go to the owner/admins (✅ / 📤 / ✏️ / ❌).
5. **Publish** — check the channel once (getMe + getChatMember: admin with "Post messages");
   claim jobs one by one (`FOR UPDATE SKIP LOCKED`); expire items older than the limit; render
   (the Persian C14 template from the summary; without a summary the Phase 1 post — never in the
   main channel, where such an item goes to a human);
   claim the post (unique key) → send → record. Stops on 429 (job re-pended), on a chat-level
   error (attempt not counted), after `MAX_POSTS_PER_RUN`.
6. **Log** — `run_finished` with counters into `system_logs` (warnings/errors are stored too).

Article statuses: `new → ai_pending → queued | pending_review | held` → (`queued` after an
approval, or `rejected`) → `published | previewed | expired | failed | uncertain`; without AI
`new → queued`; at ingest `baseline | stale | duplicate | throttled | skipped`.

## Sport classification (rule-based)

Score per sport = 3 × title hits + 1 × body hits + 2 × feed-tag hits (keywords en/fa from
`config/sports.yaml`; a competition hit counts for its sport). A single-sport source keeps its
sport unless another leads by ≥ 6; a multi-sport source needs ≥ 2, else `other` (#ورزش). At most
3 hashtags: sport, competition, … The result keeps `scores` and `matched` keywords
(`articles.classification`) so every decision is explainable.

## Security

- Secrets only from env (`WANGER_SPORTS_*`), `SecretStr` in settings, a log redactor that masks
  bot tokens, database URLs and the Gemini key (sent only in the `x-goog-api-key` header, never in
  a URL). `OWNER_ID` comes from env; review taps, edits and commands are accepted only from
  `admin_id_set` (owner + `ADMIN_IDS`); anyone else gets no answer.
- Prompt injection: article text is data between random-boundary markers, declared as data; the
  answer is JSON validated with Pydantic; only ids we sent are accepted; then the guard.
- Every fetch: http/https only, ports 80/443, DNS resolved and private / loopback / link-local /
  reserved addresses refused at every redirect hop (≤ 5), 5 MB cap, timeouts.
- Telegram: `parse_mode=HTML`, everything escaped, links are `href`-escaped and only http(s).
- Copyright: a short rewritten Persian summary + source + link; never the full text (the AI gets
  at most 4000 characters and is told to summarise, not translate); no images.

## ADRs

**ADR-001 — "the same core" = a copy of Wanger News' core, for now.** The owner approved a shared
core (2026-12-17), but it is built in Wanger News' Phase 8 and does not exist yet; AGENTS.md says
that until then bots do not share a package. So the core modules (HTTP/SSRF/robots, feed parser,
Telegram client, HTML formatting, text/url/fingerprint helpers, db base/engine, source health)
were copied with the package renamed, and the architecture is the same (ports, repositories,
claim → send → record). Phase 8 moves both bots onto the shared package. Until then a core bug
is fixed in both copies.

**ADR-002 — the core's own httpx Telegram client instead of aiogram.** Phase 1 only sends
messages; the core client already classifies outcomes (sent / not sent / uncertain / 429) which
is what "never post twice" needs, and it is tested. aiogram 3 is planned for the admin bot
(Phase 6), where its router and filters help.

**ADR-003 — run lock = lease in `settings` + transaction advisory lock**, not a session advisory
lock: session locks break with transaction poolers (Neon/Supabase pooled URLs).

**ADR-004 — dry run persists.** A dry run stores articles and writes a `dry_run` post row, so the
article is `previewed` and never sent later (switching to `test` will not flood old items). With
no database configured, a dry run uses a throwaway in-memory SQLite.

**ADR-005 — classify at ingest**, for every stored item (also `baseline` and duplicates), so the
statistics per sport are complete; the queue stage only moves `new` → `queued`.

**ADR-006 — `fuzz.ratio` ≥ 92 for titles, not `token_sort_ratio`** (word order matters: "A beat B"
≠ "B beat A"). Measured table in `PLAN.md`.

**ADR-007 — pgvector deferred to Phase 3.** The image has the extension; migration 0001 does not
create it or any vector column, so Phase 1 runs on any PostgreSQL. Phase 3 adds `CREATE EXTENSION
vector` and an embedding column in a new migration.

**ADR-008 — FastAPI not used in Phase 1** (nothing to serve). The API/webhook arrives with the
admin bot or dashboard.

**ADR-009 — not on the always-on server (`deploy/`) yet.** Phase 1 has no `serve` command; GitHub
Actions is the production runner, as the spec asks.

**ADR-010 — the Phase 2 AI pieces come from the core, the stage is smaller.** The provider
port, the Gemini adapter, prompt files with random-boundary markers, schemas, guard layer 1,
verify/rewrite and the review service are copied from Wanger News Phase 2 (ADR-001). Wanger News'
AI stage works on story clusters (its Phase 3); here every item is one source report, so the
stage (`services/ai_stage.py`) is a smaller version with the same rules. Clusters arrive in
Phase 3.

**ADR-011 — AI budget.** Free-tier quotas are per Google project and change; `pipeline.yaml`
holds conservative numbers (12 calls/run, 200/day) and the daily quota is spread over the day
(`domain/quota.py`), counted from `ai_runs` since Google's reset (midnight Pacific). A daily
limit stated in a 429 is stored and used. A batch starts only when summarize + verify fit.
Same text + same prompt version → the stored summary is reused (no call). No key → no AI stage
and the Phase 1 path (test channel only); the main channel is refused.

**ADR-012 — transfer levels are only lowered, by keywords in the AI's evidence sentence.** The
AI proposes a C6 level with a verbatim sentence (checked by the guard). `domain/transfer.py`
keeps the level only if that sentence has words of that level and, for "official", no hedging
word ("could", "interested", "reportedly" …). Anything below official is `transfer_rumor`, which
C9 sends to a human. A rumour can never become official (A6).

**ADR-013 — review over getUpdates in each Actions run.** No server and no public URL needed;
taps are applied at the start of the next run (≤ ~15 min). The offset and every update are in the
database (stored before the offset moves). Not a webhook (a second runtime) and not the
always-on server yet (ADR-009; the core shows how: one listener, never two getUpdates).

**ADR-014 — glossary: the owner's file + a table.** `config/glossary.yaml` (versioned, edited by
the owner) is synced into `name_glossary`; the AI's new names are added as unverified proposals
(only names really in the source); admins verify with `/names` and `/name ID [spelling]`. A
verified spelling is mandatory: the prompt says so and the guard checks it (`glossary_mismatch`).
The shipped file has only unverified proposals: only a human verifies.

**ADR-015 — one source is never "confirmed".** Confidence = reliability (set by a human), primary
source, guard result; capped at 69 for a single source (independent confirmation is Phase 3)
and at 49 when the guard failed. So Phase 2 posts say at most «گزارش اولیه»; < 50 never goes out
without a human.

**ADR-016 — the main channel.** `PUBLISH_MODE=main` is allowed from Phase 2, only with the AI
active (every post Persian and guard-checked or human-approved), only by the owner (a repository
variable). The claim is per (article, channel), so the test channel and the main channel never
block or repeat each other. Breaking (🚨) is a flag: importance ≥ 85 and ≤ 1 hour old; it changes
the template only, never a safety check.

**ADR-017 — confidence with independent sources (Phase 3).** raw = weighted(reliability,
primary source, guard) + 8 per independent source after the first (≤ 24). Caps: 1 source ≤ 69,
2 ≤ 89, 3+ none; an official source (club / league / federation / player account) stating it —
for a transfer only at the level "official" — lifts it to ≥ 95 (spec C11 example); a
contradiction ≤ 59; a failed guard ≤ 49, applied last. Independence: same `owner_group` or a
near-identical text (Jaccard ≥ 0.8, an agency copy) = one origin. Every number in
`pipeline.yaml` → `scoring`; the breakdown is stored in `articles.scores`.

**ADR-018 — deterministic story clustering.** Names (AI entities + glossary spellings/aliases,
players/teams/coaches only), title words, sport, event family, a 36 h window and, for transfers,
the player. No embeddings: pgvector is not on every free database and an embedding call costs
quota; rules are explainable and testable. A plain repeat is merged before the AI (no call).

**ADR-019 — an update is a reply.** Something new for a published story (stronger transfer
level, a stated fee / contract / return / ban) is published as a 🔁 post replying to the story's
post (`reply_parameters` with `allow_sending_without_reply`), so the channel shows the story's
thread; the same never-twice claim applies. Other reports of the story are `merged` (no post) and
only raise its confidence.

**ADR-020 — contradictions go to a human.** Numbers that differ between two independent sources
(score, fee, contract, return, ban) or a report vs a denial: the new report AND a not-yet-sent
lead wait for a human; the card and the post show «⚠️ گزارش‌های متفاوت» with each source's value.
The system never picks a side (spec A6).

**ADR-021 — sports data beside the news, never in its way (Phase 4).** football-data.org (free
plan) is the first `SportsDataProvider`. Its stage runs after the inbox, is isolated like every
stage, and is skipped without a key or on any provider error. Result and fixtures posts are
rendered from the data only (no AI) and use `PublishService.publish_text`: the same claim →
send → record protocol, keyed `result:<provider>:<id>` / `fixtures:<date>`. A match first seen
long after it ended gets no post (B3: never old news). News scores are cross-checked against
it: a mismatch is a contradiction (ADR-020), a match an extra independent source.

**ADR-022 — trending counts stories, not articles (Phase 5).** A widely copied story would
otherwise look like a trend. Baseline = the entity's average per window over 72 h (floor 0.5 so
a new name is not "infinitely" rising). Detections are rows (`trending_topics`), never deleted;
alerts go to the admins' private chats (not the channel): a trend is a signal for the editors.

**ADR-023 — breaking is rare by construction.** Thresholds per C6 kind plus a 3-per-hour cap,
kept in `settings` (`breaking.recent`); the flag changes the template only.

**ADR-024 — rules can only tighten (Phase 6).** Editorial rules (spec C11) are data in
`config/rules.yaml`, parsed by a fixed grammar (no `eval`, unknown fields and actions are
config errors). They are applied after the confidence formula and before routing; routing still
runs every safety check first, and a rule's `human_review` / `hold` only replaces an `auto`
decision. `confidence_min` never lifts a failed guard or a contradicted report. So no rule can
publish anything the safety rules send to a human.

**ADR-025 — admin settings are overrides, not file edits (Phase 6).** `/settings`, `/pause`,
`/sources`, `/sports` write to `settings`; each run reads them and builds its config as
"files + overrides" (`domain/admin_settings.apply`). Only a fixed list of keys, each bounded
(`min_confidence` ≥ 50); the channel, the publish mode and `reliability_score` stay env / file
decisions of the owner. A stored value is re-validated on every read.

**ADR-026 — digests repeat, never add (Phase 6).** The daily and weekly reports list posts the
channel already sent (Persian title + link), so they need no AI call and cannot state anything
new (spec A6). Keyed `daily:<date>` / `weekly:<week>` through `publish_text` (never twice).

**ADR-027 — one mother-bot protocol (Phase 6).** Wanger Sports signs its reports exactly like
Wanger News (envelope, headers, HMAC of `<timestamp>.<body>`), so one receiver serves both; it
adds an SSRF check of the URL before every call. Copied, not imported (repository rule until the
shared core).

**ADR-028 — the server is a run loop, not a second pipeline (Phase 7).** `serve` repeats the
same `Pipeline.run_once` every 60 s (inbox included) and writes a heartbeat; scheduled Actions
runs stand by while it is fresh. Simpler than Wanger News' separate listener (answers in about a
minute instead of seconds), with one code path and the same run lock, so Telegram is never read
twice. On the shared server it is behind a compose profile: a bot the owner has not configured
can never break the other bots' deploys.

**ADR-029 — the dashboard is read-only (Phase 7).** Approvals, publishing and settings already
have one guarded path (the bot's admin check + safety rules); a second, web path would double the
attack surface of a public repository's bot. The API shows counts, titles, links and scores; the
token is a bearer secret compared in constant time; the page has no inline script and a strict
CSP; on the server the port is bound to 127.0.0.1 (SSH tunnel).

**ADR-030 — extra channels only repeat what the main channel published.** Routing happens after
publishing, so no route can bypass the guard, review, rules or freshness; a route can only be
stricter (`min_confidence` ≥ 50). Chats come from env variables named in `channels.yaml`.

**ADR-031 — a translation translates the checked summary, and is checked again.** The
`localize` prompt gets the guard-checked Persian summary (not the source) and the source title only
for spelling; a deterministic check rejects any number that is in neither. Stored as a `summaries`
row (language, origin `localize`): reused, never re-asked, auditable.

## Future (spec section C) — design, not built

- **C1 taxonomy:** multi-sport from the start — a new sport is a row in `config/sports.yaml`
  (→ `sports` table), not an architecture change. All 20 spec sports + `other` exist; football's
  hierarchy (confederation → competition → season → team → player → match) arrives with the C2
  tables.
- **C2 models:** `articles` already has every C2 field except `embedding` (ADR-007): `teams`,
  `players`, `coaches`, `entities`, `event_type`, `country`, `competition`, `league` are there,
  nullable. `sources` has every C2 field; `SourceType` has the 9 types. Player, Team, Competition,
  Match, Match Events and SportsStoryCluster become tables in Phases 2–4 (one migration each).
- **C3 Persian names:** ✅ built in Phase 2 (ADR-014).
- **C4 event types:** `EventType` enum has the full list; Breaking is a flag on the cluster.
- **C5 pipeline:** each step is a `processing_jobs` stage (Phase 1: ingest, classify, publish).
  New steps (entities, clustering, verification, importance, translation, summary, review gate)
  are new `Stage` values and services. Before AI always: dedup, source filter, rule-based
  classification, glossary matching; AI results cached; every call logged in `ai_runs`.
- **C6 intelligence:** ✅ Phase 3 built transfer / injury / suspension / line-up handling, the
  confidence formula (ADR-017), independent sources, contradictions (ADR-020), claim/evidence,
  stories (ADR-018). Breaking, trending, sagas, timelines, related news: Phase 5.
- **C7 sports data:** ✅ Phase 4 (ADR-021). The `SportsDataProvider` port (get_matches, get_match, get_live_scores,
  get_team, get_player, get_standings, get_lineups, get_statistics) is defined in `ports.py`,
  separate from the news pipeline, which never depends on it. Live scores need an always-on
  process (not Actions); a free option will be checked and reported in Phase 4.
- **C8 channels:** the `channels` table already has the C8 fields (sports, leagues, categories,
  minimum_importance, minimum_confidence, auto_publish, language, active); routing sport/league →
  channel is evaluated in the publish stage when more than one channel exists.
- **C9 human review:** ✅ basic review built in Phase 2 (`domain/editorial.py`, `services/review.py`;
  the C9 event types cannot be removed from `editorial.yaml`). Later: per-league rules (C11).
- **C10 admin bot — getUpdates vs webhook:**

  | | getUpdates in each Actions run | webhook on a serverless function | getUpdates on the always-on server |
  |---|---|---|---|
  | Public URL needed | no | yes (HTTPS) | no |
  | Reply delay | up to the cron interval (~15 min) | instant | instant |
  | Cost | free | free tier (cold starts) | free (the existing VM, `deploy/`) |
  | State | DB (update offset) | DB | DB |
  | Fits Wanger | yes, as a fallback | needs a second runtime | **recommended** (as Wanger News Phase 7) |

  Commands are accepted only from `admin_id_set` (OWNER_ID + ADMIN_IDS). The connection to the
  "mother bot" (Wanger's central bot) gets its own integration adapter.
- **C11 editorial rules engine:** rules as data (YAML first, DB later) with a small, documented
  expression grammar (field, operator, value, AND/OR) → actions (human_review, priority, confidence
  floor, merge); evaluated after scoring, before the review gate.
- **C12 reports:** Wanger Sports Daily at a configured Tehran time (only sports with important
  news) and a weekly report — Phase 6, from `articles`, clusters and `published_posts`.
- **C13 other:** search (incl. semantic via pgvector), nothing deleted (corrections table),
  monitoring counters (Phase 1 already logs per-run counters in `system_logs`), future languages,
  the future tables list.
- **C14 Persian style:** ✅ built in Phase 2 (`formatting/templates_fa.py`, max 3 hashtags).
- **C15 phase order:** in `PLAN.md`.
