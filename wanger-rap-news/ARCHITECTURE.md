# Wanger Rap News — Architecture

Persian rap / hip-hop news to a Telegram channel. Phase 1 is the **manual source-channel path**:
admins register Telegram channels as sources; every post there is published to one destination
channel with attribution. Later phases (public sources, AI, clustering, trends) plug into the same
pipeline (§9). Decisions and their reasons: `docs/DECISIONS.md` (D-xx below).

## 1. Overview

```
Telegram ──getUpdates (polling) or POST /telegram/webhook (secret_token)──┐
                                                                         ▼
                                               telegram_updates (inbox, stored first)
                                                                         │ worker
            guard → idempotency → album buffer (2.5 s) → extract ────────┤
                                                                         ▼
     process job: normalize → exact / near dedup → rule classification → transform by mode
                  (COPY: no AI) → review gate ──(sensitive, require_review, AI failed …)──▶ admins
                                                                         ▼
     publish job: plan (sendMessage / send<Media> / sendMediaGroup by file_id) → pacing → claim →
                  send → record (published_posts, bot_messages, system_logs)
```

Roles (D-05): **app** (HTTP + the one Telegram reader), **worker** (inbox → albums → jobs → review
cards), **scheduler** (stale claims → `uncertain`, stuck jobs, webhook check, purge). One process
(`serve`) or one each (`docker-compose.yml`). PostgreSQL is the store of record; Redis is optional
and only wakes processes and paces sends (D-03).

## 2. Layers

| Package | Role | I/O |
|---|---|---|
| `core/` | copies of Wanger's shared core (D-01): Bot API client, Telegram types, safe HTML, text, SimHash, chat refs, heartbeat, JSON logs, DB base | client only |
| `config/` | `pipeline.yaml`, `classification.yaml` → pydantic models; `settings.py`: env (`WANGER_RAPNEWS_*`) | files |
| `ingestion/` | inbox + `TelegramIngestionAdapter` (polling, webhook), extract, links, album buffer, ingest guard | DB |
| `processing/` | normalize, dedup, classify, verification, transform, pipeline, review, deletions | pure + services |
| `ai/` | `AIProvider` port, `NoAIProvider`, `FakeAIProvider`, versioned prompts, post-check, `AIService` (retries, `ai_runs`) | provider |
| `publishing/` | entities → HTML, caption/text fitting, Jinja2 templates, send planner, publisher, edits | Telegram |
| `storage/` | SQLAlchemy models (13 tables), repositories (all SQL), `Database` | DB |
| `bot/` | middleware chain (private only → admins only), router, commands, keyboards, notices | Telegram |
| `workers/`, `scheduler/` | job runner (backoff + jitter, dead letters), worker loop, housekeeping | DB |
| `api/` | FastAPI: `GET/HEAD /health`, `POST /telegram/webhook`; docs pages off | HTTP |
| `observability/` | stats, heartbeats, health | DB |
| `runtime.py` | the only composition root; `serve.py` runs the roles; `cli.py` | — |

Pure modules have no I/O and are unit-tested directly; services get ports (`ports.py`: `BotApi`,
`Clock`, `WakeBus`, `SendThrottle`) injected, so tests run the whole bot against a fake Telegram.

## 3. Pipeline and statuses

`telegram_posts.processing_status`:

```
received ─▶ processing ─▶ pending_review ─▶ approved ─▶ published
   ▲  buffered (album)        │  rejected        │ failed (dead letter; /retry)
   │                          ▼                  ▼ uncertain (maybe sent: never re-sent, D-09)
   └─ edit before publishing   ignored_duplicate · ignored_loop · ignored_unsupported (D-09)
```

- **Guard** (in order): updates from a destination (current or former) are dropped before anything
  else; the bot's own messages (`bot_messages`, D-10) are dropped; forwards of either are stored as
  `ignored_loop`; only active source channels are processed; a chat can never be both source and
  destination (checked at registration).
- **Idempotency:** UNIQUE `(chat_id, source_message_id)` and `(chat_id, media_group_id)`; the inbox
  is keyed by `update_id`; every job by a unique `job_key`; every send by an idempotency key.
- **Albums:** items arrive as separate updates with one `media_group_id` and no end marker; they are
  merged into one `buffered` row and flushed after `albums.window_seconds` (2.5) without a new
  item. A late item after publishing is logged and the admins are told, never posted alone.
- **Dedup** (D-11): SHA-256 of the normalized text + media `file_unique_id`s; SimHash (64 bit,
  2-word shingles, ≤ 3 bits, ≥ 10 tokens, 7 days). An admin can still publish a "duplicate".
- **Classification:** keyword sets on the normalized text (both ZWNJ forms): sensitive topics (a
  built-in minimum that YAML cannot remove), rumour and hedge words, 26 categories
  (`release_from_custody` is distinct from `new_release`). Every match is stored with the post.
- **Modes:** COPY (no AI, source entities kept); REWRITE / SUMMARIZE / SMART through `AIService`
  (Phase 1: no provider → review, D-07). The «📌 وضعیت» line only in AI modes, capped at «گزارش» in
  Phase 1 (D-08).
- **Review gate:** sensitive topic, `require_review`, AI unavailable / failed / post-check problem,
  score below the destination's minimum, or `auto_publish` off. Cards show exactly what would be
  published; ✅ / ❌ buttons, `/pending`, `/approve`, `/reject`.
- **Publishing:** `publishing/planner.py` (D-06). Attribution and CTA always whole; captions over
  1024 → `separate_text` (default) or `truncate` (the link to the original stays); texts over 4096 →
  split, footer whole in the last part. Media that cannot be sent → the text alone (never lost).
  Protected-content posts → text only (D-12).
- **Edits** (`edited_channel_post`): per source `ignore` / `update_destination` (default) /
  `create_correction`; a sensitive edit waits for a human; if the destination cannot be edited the
  destination's `edit_fallback` decides (`log` default, or `correction`).
- **Deletions:** `/markdeleted <link>` logs it, withdraws a post not yet published, and deletes the
  copy only when `mirror_deletes` is on (off by default).
- **Pause:** `/pause` stops publish jobs (deferred, no attempt used); receiving and processing
  continue; `/resume` releases the queue.

## 4. Telegram Bot API limitations (and the legal way around each)

Checked against the official Bot API documentation and Bot FAQ. Nothing here uses an unofficial
method (spec §4).

| Limitation | What the bot does | Legal way forward |
|---|---|---|
| A bot gets `channel_post` / `edited_channel_post` **only as an administrator** of the channel | `/testsourcechannel` checks `getChatMember` and says exactly what is missing; `/addsourcechannel` warns | The channel owner adds the bot as admin (no rights needed beyond that) |
| **No history:** a bot cannot read posts made before it joined | Only new posts are processed | A future, optional Telegram Client adapter (below) with the owner's own account |
| **Deletions are not reported** | `/markdeleted <link>` (manual); optional mirror | The Telegram Client adapter could receive deletion updates |
| **No views / forwards counts** on messages | `views`, `forwards` columns exist and stay NULL | Filled by the Telegram Client adapter, if the owner ever adds it |
| Album items arrive **one update each**, no "album complete" marker | Buffer with a quiet window (2.5 s), one Event, one `sendMediaGroup` | — |
| `sendMediaGroup`: 2–10 items; documents only with documents, audio only with audio | The planner follows these rules; anything else → `copyMessages` (album kept) + text as a reply | — |
| Text 1–4096, caption 0–1024 characters **after entity parsing** (UTF-16) | `publishing/fit.py` measures the parsed text; attribution never cut | — |
| Rate limits: about 1 message/s per chat, **20/min per channel**, ~30/s overall; `429 retry_after` | 3 s between sends per destination (shared via Redis when present); `RetryAfter` honoured; a long wait defers the job without using an attempt | Bursts wait in the queue |
| `getUpdates` is refused (409) while a webhook is set, and only one `getUpdates` reader may run | Polling deletes a webhook first; one reader under the `inbox` lease lock | — |
| Unread updates are kept **24 hours** at most | Always-on server; GitHub Actions fallback after 5 minutes without heartbeats | — |
| Webhooks need HTTPS (ports 443, 80, 88, 8443) and are retried until a 2xx | Stored before the 200; `X-Telegram-Bot-Api-Secret-Token` checked in constant time; 1 MB body limit | A reverse proxy with TLS in front of port 8080 |
| A bot **cannot start a chat**: it can only message admins who pressed Start | Notices to admins who never started the bot fail quietly (logged) | Each admin sends `/start` once |
| `deleteMessage` only for messages younger than 48 hours (with the rights) | Mirror deletes report a failure to the admins | Delete by hand in the channel |
| Editing an unchanged message fails ("message is not modified"); media changes need `editMessageMedia` | Treated as success; a changed layout or media → `edit_fallback` | — |
| `file_id` is per bot and re-usable; downloads are limited (20 MB) | Media is re-sent by `file_id`, never downloaded | — |
| Protected content ("Restrict saving content") | Media not re-uploaded; text with attribution (D-12) | The source owner may allow it |
| Private-channel links (`t.me/c/<id>/<msg>`) open for members only | Attribution also names the channel; no link when none can be built | — |

**`TelegramIngestionAdapter`** (`ingestion/adapter.py`): `BotApiPolling` and `BotApiWebhook` today. A
Telegram Client (MTProto) adapter would be one more class writing into `telegram_updates`
(`via="mtproto"`) and filling `views` / `forwards`; nothing after the inbox changes. It needs the
owner's own account and `api_id`, and must follow Telegram's API Terms of Service; it is not built and
only the owner can decide to add it.

## 5. Data model

**Phase 1** (migration `0001`): `admins`, `channels` (role source / destination, UNIQUE chat id),
`source_channel_settings`, `destination_settings`, `telegram_posts` (the Event: text, entities, media
`[type, file_id, file_unique_id …]`, links, hashes, classification, status), `published_posts` (one row
per send: idempotency key, destination message ids, status claimed / sent / failed / uncertain),
`bot_messages` (D-10), `processing_jobs` (queue + dead letters), `ai_runs`, `settings` (pause, review
settings, heartbeats), `system_logs` (every step of every post), `telegram_updates` (inbox, D-04),
`locks` (D-04). Column types are frozen in the migration; upgrade and downgrade are tested on SQLite
and PostgreSQL, and `alembic check` must report no drift. pgvector is created when available.

**Phase 2+ (design only; spec §6):**

- `sources`, `source_health`, `articles` (public sources, Phase 2), `translations`, `summaries`,
  `terminology` (glossary for AI prompts and display).
- `artists` (stage_name, original_name — only when the artist made it public, golden rule 9 —
  aliases, category, country, city, active, official_links, social_links, `news_priority_score`),
  `labels`, `tracks`, `albums` (release intelligence: title, type, release_date, label, producer,
  featured artists, platforms, official_url).
- **`events` and `story_clusters` are one concept** (the spec asks to merge them or define them
  precisely): an **event** is a real-world happening (a release, a concert, an arrest, a diss) and it
  *is* the cluster. `event_members` (= `cluster_members`) links items (`telegram_posts`, `articles`)
  to an event with a similarity score and who linked it (embedding, rule, admin). There is no separate
  `story_clusters` table, so the two can never disagree. Merging two events keeps the older id and
  records the merge.
- `claims` belong to an event ("album X is released on date D"); `evidence` links a claim to an item
  and its source, with a stance (supports / contradicts). An event's status (Official, Confirmed,
  Reported, Rumor, Unverified, Conflicting) is computed from its claims and evidence; one source's
  priority alone never confirms a claim.
- `corrections` (edit / delete / «⚠️ اصلاح خبر» history), `trending_topics` (window, score),
  `embeddings` (pgvector, one per item and model, for clustering and semantic duplicates).

## 6. Reliability

- **Never post twice:** claim (unique key, committed) → send → record, with `RETURNING`. A held claim
  waits (`Deferred claim_held`); an unknown outcome is `uncertain` and never re-sent; `/retry` only
  resets definite failures (D-13). Tested with two real processes on PostgreSQL.
- **Nothing lost:** updates stored before the offset moves / before the webhook's 200; jobs retried
  with exponential backoff and jitter (5 s … 600 s), then a dead letter visible in `/failed`; a stuck
  `running` job returns to the queue; a missing destination, a pause or a long 429 defers without
  using attempts; the media of a post that cannot be sent never takes its text with it.
- **One reader, one worker, one scheduler:** lease locks in `locks`. Heartbeats per role in
  `settings`; a clean stop clears them; `run-once` (GitHub Actions) works only for stale roles.
- **Redis down** → local wake-ups and local pacing; logged, nothing else changes.

## 7. Security

- No secret in code or git: everything from `.env` / GitHub Secrets; `.env` is git-ignored; the
  token, database URL and webhook secret are redacted from logs and never put in exception messages.
- Admin check is the first middleware (private chats only → `ADMIN_IDS` only; strangers get «دسترسی
  ندارید» at most once per 10 minutes). Every command argument is validated (`bot/parsing.py`,
  `channel_settings.py`), lengths are capped.
- Webhook: `secret_token` set on `setWebhook` and compared in constant time; body size limit; JSON
  shape check; no OpenAPI / docs routes. `/health` shows no secrets.
- Output: every dynamic value is HTML-escaped; only Telegram's allowed tags; unsafe link schemes
  dropped from entities.
- AI (Phase 2): source text is data between random boundary markers; only Pydantic-validated JSON is
  accepted; the deterministic post-check rejects invented numbers, dates, names and quotes. Phase 2
  public sources need URL validation and SSRF protection (private / loopback / metadata addresses
  blocked at every redirect, size and redirect limits) — the copy in Wanger News' core is the model.

## 8. Deployment

- `Dockerfile`: one image (Python 3.12 slim, non-root uid 10001), entry point `python -m
  wanger_rapnews`.
- `docker-compose.yml` (development / self-hosting): postgres (pgvector), redis, migrate, app,
  worker, scheduler, each role with a heartbeat health check.
- Shared always-on server (`../deploy/`): one service `wanger-rap-news` running `serve` (all roles,
  no Redis needed) after `wanger-rap-news-migrate`, behind a compose profile until the owner opts in.
- GitHub Actions (`.github/workflows/wanger-rap-news.yml`): tests on every change; the scheduled
  `run-once` does nothing until the database secret exists, and stands by while the server's
  heartbeats are fresh.
- Free options and their risks: `PLAN.md`.

## 9. Later phases (design only; spec §11)

- **Phase 2 — public sources and AI:** `sources` + `articles` with reliability and priority, a fetcher
  that respects robots.txt and terms (copied from Wanger News' core, with SSRF protection), a Persian
  rap relevance filter, real AI providers behind `AIProvider` (chosen in config), translation,
  REWRITE / SUMMARIZE / SMART, a terminology dictionary in the prompts. Public sources publish only a
  headline, a short summary, a limited excerpt and the link.
- **Phase 3 — intelligence:** entity extraction into `artists` / `labels` / `tracks`; embeddings in
  pgvector; events (= clusters) and semantic duplicates; multi-source verification through claims and
  evidence; the six-state status line.
- **Phase 4 — rap-specific:** importance score (0–100, configurable weights), breaking news (🚨),
  trending windows, artist timelines, release intelligence, diss / beef timelines (a diss is never
  declared without sources: `Unconfirmed`).
- **Phase 5 — quality and reports:** review level per category (automatic / semi / manual), the
  correction system, daily brief «🎤 Wanger Persian Rap Daily», weekly report, analytics, source
  health.
- **Phase 6 — expansion:** web dashboard (the FastAPI app), several destinations with routing rules
  (e.g. releases → A, breaking → A + B: `destination_settings` becomes one row per channel with
  rules), multilingual output, and a small port for the Wanger "mother bot" (outbound events +
  health), designed when its interface is known.
