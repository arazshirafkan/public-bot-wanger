# Wanger Rap News — Architecture

Rap / hip-hop news to Telegram channels, one channel per language (Persian rap in Persian, Russian
rap in Russian …, D-26). Phase 1 is the **manual source-channel path**: admins register Telegram
channels as sources; every post there is published to its language's destination channel with
attribution. Phase 2 adds **public sources** (RSS / Atom feeds and web pages, §3.1), the Gemini AI
(translation, REWRITE / SUMMARIZE / SMART) and a terminology dictionary. Phase 3 adds
**intelligence** (§3.2): every item joins one event (= story cluster) of its language, the same
news by meaning is published once, claims are checked across independent sources and the «📌» line
has six states. Later phases (trends, reports) plug into the same pipeline (§9). Decisions and their
reasons: `docs/DECISIONS.md` (D-xx).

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
                  (a post not in Persian: also the AI's sensitivity look, D-54)
                                                                         ▼
     publish job: plan (sendMessage / send<Media> / sendMediaGroup by file_id) → pacing → claim →
                  send → record (published_posts, bot_messages, system_logs)
```

Phase 2, public sources (D-15 … D-22), in the scheduler role:

```
collector (every 30 s): due sources whose language has a channel (D-26) ──▶ SSRF guard + robots.txt
   ──▶ feed / listing page (conditional GET) ──▶ new entries → articles (first read = baseline, D-16)
article job: dedup (per language) → rules → relevance (rules, then AI; D-19) → AI in the channel's
   language (summary, translation, verify, post-check) → review gate (sensitive incl. an AI check
   for other languages, D-25) → approved ──▶ article_publish job (worker): headline + summary +
   excerpt ≤ 280 + link (D-18) → claim → send → record
```

Phase 3, intelligence (D-29 … D-36):

```
post (after dedup) / article (after relevance) ──▶ embedding (gemini-embedding-001, CLUSTERING, 768)
   ──▶ open events of its language, last 72 h: cosine + shared names + time + category ──▶ join the
   best one or open a new event ──▶ lead alive? → ignored_duplicate (semantic), else the pipeline
   goes on (AI text, review, publish)
intel job (collector): extract_facts → names / quotes checked against the item's own text → registry
   candidates, claims + evidence → origins (same channel / forward / SimHash copy = one) → six-state
   verdict per claim → event line → conflict: admins + hold the unpublished post; raised line:
   edit the published message in place
```

Phase 4, rap intelligence (D-37 … D-41), inside the same refresh and publisher hooks:

```
refresh (collector): event line ──▶ importance (weighted signals) ──▶ diss row (diss / beef claims
   only) ──▶ release fields of its works (evidence → per-field verdicts → columns only when
   official / confirmed) ──▶ already published and now breaking? → «🚨» edit (key breaking:<item>)
publish: before_publish → importance + breaking checks → the ITEM gets breaking_at → «🚨» header;
   after_publish → the event's importance and mark
collector step (hourly): trending snapshot per channel language → trending_topics
```

Roles (D-05): **app** (HTTP + the one Telegram reader), **worker** (inbox → albums → jobs → review
cards), **scheduler** (stale claims → `uncertain`, stuck jobs, webhook check, purge; Phase 2: the
collector, D-22). One process (`serve`) or one each (`docker-compose.yml`). PostgreSQL is the store
of record; Redis is optional and only wakes processes and paces sends (D-03).

## 2. Layers

| Package | Role | I/O |
|---|---|---|
| `core/` | copies of Wanger's shared core (D-01): Bot API client, Telegram types, safe HTML, text, SimHash, chat refs, heartbeat, JSON logs, DB base | client only |
| `config/` | `pipeline.yaml`, `classification.yaml`, `languages.yaml` (D-26), `terminology.yaml` (D-23) → pydantic models; `settings.py`: env (`WANGER_RAPNEWS_*`) | files |
| `ingestion/` | inbox + `TelegramIngestionAdapter` (polling, webhook), extract, links, album buffer, ingest guard | DB |
| `processing/` | normalize, dedup, classify, verification, transform, pipeline, review, deletions; Phase 3 pure modules `similarity.py`, `independence.py`, `claims.py`, `facts.py`; Phase 4 pure modules `importance.py`, `trending.py`, `releases.py`, `disses.py`; Phase 5 pure modules `review_levels.py`, `digest.py` | pure + services |
| `ai/` | `AIProvider` port, `GeminiProvider` (Phase 2), `NoAIProvider`, `FakeAIProvider`, versioned prompts, post-check, `AIService` (retries, budget, `ai_runs`; Phase 3: the embedding budget), terminology | provider |
| `intelligence/` | Phase 3: `items.py` (a post or an article as one shape), `events.py` (embedding, clustering, semantic duplicates), `facts.py` (the facts job: registry, claims, evidence), `status.py` (verdicts, the event line, conflicts, raised lines, publisher hooks); Phase 4 `rap.py` (importance, breaking news, disses, releases; `TrendService`) | DB, AI |
| `sources/` | Phase 2: SSRF guard, safe fetcher, robots.txt, feed and page parsers, URL canonicalisation, the collector | web |
| `publishing/` | entities → HTML, caption/text fitting, Jinja2 templates, send planner, publisher, edits; Phase 5 `corrections.py` (/correct), `daily.py` (the daily brief) | Telegram |
| `storage/` | SQLAlchemy models (33 tables), repositories (all SQL: `repositories.py`, Phase 3 `repositories_intel.py`, Phase 5 `repositories_review.py`), `Database` | DB |
| `bot/` | middleware chain (private only → admins only), router, commands (`channels.py`, Phase 2 `sources.py`, Phase 3 `intel.py`, Phase 4 `rap.py`, Phase 5 `editorial.py`), keyboards, notices | Telegram |
| `destinations.py` | Phase 2 (D-26): the channel of each language, the chat a post was published in | DB |
| `workers/`, `scheduler/` | job runner (backoff + jitter, dead letters), worker loop, housekeeping; Phase 5: the scheduler's periodic `steps` (daily brief, weekly report) | DB |
| `api/` | FastAPI: `GET/HEAD /health`, `POST /telegram/webhook`; docs pages off | HTTP |
| `observability/` | stats, heartbeats, health; Phase 5 `reports.py` (/analytics, /sourcehealth, the weekly report) | DB |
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
  a stream count or chart position in an AI text (golden rule 10, D-28), score below the
  destination's minimum, or `auto_publish` off. Cards show exactly what would be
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

### 3.1 Phase 2: public sources and articles

`articles.status` follows the same flow (`received → processing → pending_review → approved →
published`, `rejected`, `failed`, `uncertain`) plus `ignored_duplicate`, `ignored_irrelevant` (the
relevance filter, D-19) and `ignored_old` (older than `max_age_hours`, or listed when the source was
added, D-16).

- **Sources** (`/addsource`, D-27): `kind` rss (a feed) or web (a listing page whose article links
  match an optional `link_pattern` — `*` any characters, `#` a number; deliberately not a regex,
  which has no time limit in Python; read only after the admin confirmed the site's terms, D-15);
  `scene` = the channel language; `reliability` caps the status line (D-20); `priority`; `scope`
  dedicated / mixed; `mode`; `require_review`; `fetch_interval_minutes`. A failing source backs off
  (interval × 2^failures, at most 12 h) and the admins hear it once after 3 failures in a row.
- **Fetching** (D-17): every request and redirect hop through the SSRF guard (public addresses only,
  the connection pinned to the checked IP); robots.txt (RFC 9309) per host, cached 24 h;
  conditional GET (`ETag`, `Last-Modified`); 3 MB at most; per-host delay and `Crawl-delay`.
- **What is published** (D-18): the headline, the AI's short summary in the channel's language, at
  most 280 characters quoted verbatim from the source's own description (none for paywalled or
  `nosnippet` pages, none in another language) and the link; the page body is AI input only.
- **Dedup:** canonical URL (tracking parameters, `www.`, scheme removed) and feed guid, then the same
  exact / near fingerprint as posts, within the article's language (D-26).
- **Manual items:** `/publish <url> [language]` stores an article (`origin: manual`) that the
  collector reads with the same rules; it skips only the channel's score gates and `auto_publish`.
- **AI:** SMART summarizes an article (an article is always a short summary); translation when the
  source's language is not the channel's; `verify` + `classify` give the status line and scores;
  the post-check (numbers, dates, names, quotes, in Persian, English and Russian forms) sends an
  invented fact to a human. The terminology glossary (Persian output only, D-23) is in the prompt.
  D-62: each output language has its own dictionary (`terminology.language`); a text finds a
  term through another language's forms too («آلبوم» → Album), but only the output language's
  form goes into the prompt.

### 3.2 Phase 3: events, duplicates, claims and the six states

- **Events** (D-29): one table for events and clusters; one event per piece of news per language.
  The matching is conservative (a wrong merge is worse than a duplicate); an admin merges two events
  with `/event <id> merge <id>`, and moves an item that joined by mistake to an event of its own
  with `/event <id> split <item>` (D-52: bookkeeping only; the item's status stays).
- **Semantic duplicates** (D-31): decided before any AI text; a duplicate is `ignored_duplicate`
  (level `semantic`), stays one more source of its event, and `/approve` can still publish it.
  Posts and articles share the events; exact / near copies join their original's event.
- **Facts** (D-32, D-34): one `extract_facts` call per member, in the collector (D-36). Names,
  quotes, values and attributions must be in the item's own text; AI-found artists are candidates.
- **Status** (D-33, D-35): claims get a verdict from their independent origins; the event line is
  ⚠️ on any conflict, otherwise the main claim's status. A post's line only rises (and only with a
  second origin); a conflict goes to the admins and holds the unpublished post. Publisher hooks
  (`PublishGate`): `before_publish` (hold / raise) and `after_publish` (the event's first
  publication; a line raised during the send gets its edit job).

### 3.3 Phase 4: importance, breaking news, trends, releases and disses

- **Importance** (D-37): the weighted mean of an event's signals (category, verified artists'
  news priority, independent sources, line, source priority, the AI's score); a missing signal
  leaves the mean. Stored with its parts (`events.importance_details`).
- **Breaking news** (D-38): high importance + an official / confirmed line + a fresh event + room
  under the per-language caps. Decided in `before_publish` (only the item is written there: the
  collector locks event → items, the publisher items → event) or, once published, in the refresh
  that raised the line (an in-place edit under `breaking:<item>`). Only items with a «📌» line;
  `/settings breaking off`.
- **Trends** (D-39): independent origins across all events naming an entity, window against the
  baseline rate; `/trending` live, an hourly snapshot from the collector's periodic steps.
- **Registry mentions without the AI** (D-63, `intelligence/mentions.py`): when the AI did not read
  an item (no provider, switched off, unavailable, blocked), a verified, active artist whose
  spelling the item's own text has word for word is linked to its event as `mentioned`. By default
  only a capitalised Latin / Cyrillic spelling (`similarity.capitalised_keys`); `/artists match <id>
  on|off|default` (settings `artists.match`). No other role is guessed, so importance, breaking
  news and disses do not change. The timeline shows one line per event, the artist's strongest part.
- **Releases** (D-40): the facts job stores each item's verbatim release details as evidence on
  the work; the refresh turns them into per-field verdicts (the claims' rules and origins) and
  writes a column only when official or confirmed.
- **Disses** (D-41): a row per event whose claims say diss / beef; «تأییدنشده» unless that claim
  is official or confirmed; sides only as the text names them.

### 3.4 Phase 5: review levels, corrections, the daily brief and reports

- **Review levels** (D-42): the pipeline's last transaction (posts and articles alike) takes the
  strictest level of the item's categories (`processing/review_levels.py`; `/review` changes in
  `settings`). `manual` adds a review reason. `semi`, when nothing else holds the item, makes it
  `pending_review` with `auto_approve_at`. The worker's cycle (`approve_due`, before the jobs)
  approves what nobody decided by then, through the same path as an admin's ✅. Sensitive
  categories are always manual.
- **Corrections** (D-43): `CorrectionService` (`publishing/corrections.py`) resolves the item and
  the chat it went to, writes a `corrections` row, then:
  - **edit:** stores the admin's text in `meta.correction` (the composers use it from now on) and
    edits in place under `correct:<id>`. On a refusal it follows the channel's `edit_fallback`: a
    reply «⚠️ اصلاح خبر» under `correction:<item>:c<id>`, or only a log.
  - **delete:** `deleteMessages` within 48 hours, else a withdrawal note under `withdraw:<id>`.
  - **note:** a reply under `note:<id>`.

  A withdrawn item (`withdrawn_at`) is skipped by every later edit (source edits, the «📌» line,
  «🚨») and by the brief.
- **Daily brief** (D-44): a scheduler step (`DailyBriefService.tick`) checks every active
  destination's local time. When it is due, the brief reads the channel's own sends since its last
  brief (`published_posts` of kind post / article). It writes one line per event (the event's
  importance first), then claim → send → record under `daily:<chat>:<local date>:0` (kind
  `daily`, so the loop guard knows the bot's own message).
- **Reports** (D-45, D-46): `ReportService` reads only the database. The weekly report is a
  scheduler step to the admins (marker `weekly.last`); `/analytics` and `/sourcehealth` answer
  on demand. D-59: each part to each admin is a claim → send → record of its own
  (`weekly:<week>:<admin>:<part>`, kind `report`, never counted as a channel's): a refused part
  again after `weekly.retry_minutes`, an unknown outcome never; the week's text is kept in
  `weekly.parts`. Without a bot token neither the brief nor the report claims anything.
- **A routed channel's brief** (D-60): the copies a channel shows (`route_copies`, `sent`) are its
  news too. The `daily` step also covers active routed channels (`routed_destinations`,
  `daily.routed`), each in its language and time zone. A copy's line is its own headline, linked
  to the copy's message: the published AI text for a translated copy, the news' headline for a
  same-language one. No new AI text.

### 3.5 Phase 6: routed channels, multilingual copies, the dashboard and the mother bot

- **Routed channels** (D-47): a routed channel is a `channels` row with role `destination` and
  `active = false` (the main channel of a language stays the only active one), so the loop guard,
  "a destination is never a source" and `/destination <channel> …` hold for it unchanged. Its
  rule is a `routes` row: scenes, and any one of categories / breaking / minimum importance
  (none = every item of those scenes). The scheduler step `routes` (`RouteService.tick`,
  `publishing/routing.py`) matches items published in their main channel since the rule's
  `since` (every rule change sets it to now) and writes one `route_copies` row per item ×
  channel (UNIQUE). Copies are rendered with the routed channel's own template, CTA and
  settings (`compose.load_context(chat_id=…)`), planned with the same planner (an album stays
  one album) and sent claim → send → record under `route:<chat>:<item>:<index>` (kind
  `routed`). A copy waits while its item waits for a human (a held source edit) and follows it
  afterwards: a withdrawal (delete ≤ 48 h, else a note `routeoff:<copy>`), a changed text or
  «📌» line (re-rendered, edited in place under `routesync:<copy>:<index>:<hash>`), an admin's
  note (`routenote:<copy>:<note>`; under a translated copy the note is translated alone, D-53). A
  failure the bot cannot fix goes to the admins.
- **Multilingual copies** (D-48): a channel of another language gets an AI text in its language
  (`Transformer.run(mode=SMART, analyse=False)`: translate, then summarize / rewrite) from what
  was published (the admin's correction, else the source text), with the channel's quote mark
  and the post-check. It waits for an admin (`rc:a:<id>` / `rc:r:<id>`) when the news was
  sensitive, was held for review, or the post-check found something. Without AI it waits, then
  is skipped — the source text is never posted in another language. Every AI text is kept in
  `summaries` / `translations` (D-24).
- **Dashboard** (D-49): `api/dashboard.py` (login, cookie, limiter, headers, templates in
  `templates/dashboard/`) on top of `observability/dashboard.py` (read-only page data) and
  `storage/repositories_dashboard.py`. Mounted in the app role's FastAPI only when
  `WANGER_RAPNEWS_DASHBOARD_TOKEN` is set.
- **Mother bot** (D-50): `ecosystem/mother.py`: `MotherBotPort` with `NullMotherBot` (default) and
  `WebhookMotherBot` (signed HTTPS POST); `MotherFeed` is the scheduler step `mother` that turns
  new `published_posts` / `corrections` rows into events v1 (`news.published`, `news.copied`,
  `news.corrected`, `daily.published`), at least once, with backoff. One-way: nothing listens.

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

| A message longer than 4096 characters is refused | Long admin replies (`/sources`, `/terms`) are sent in parts cut between lines (`bot/notify.py`); a channel text is split by `fit.py` | — |
| One link preview per message, chosen by Telegram unless set | An article's message asks for the preview of the article page (`link_preview_options.url`; `articles.link_preview: off` disables) | — |

**Phase 2: limits of the web, robots.txt and the AI** (checked against RFC 9309, schema.org, the
Gemini API documentation):

| Limitation | What the bot does | Legal way forward |
|---|---|---|
| A site's **terms of use** cannot be read by a program | A web source is read only after an admin confirms the terms (`/source <id> terms on`, D-15) | The admin reads the terms; RSS feeds are published to be read |
| robots.txt may forbid our user agent or a path; it may be unreachable | Followed per RFC 9309: 4xx = allowed, 5xx / network = disallowed for now (asked again within an hour) | Ask the site for permission, or use its feed |
| Paywalled or `nosnippet` pages | No excerpt; a paywalled page's text is not stored | The link to the source is always published |
| Pages that need JavaScript, or an anti-bot challenge (403 / 503) | Read as plain HTML only; a challenge is a failed fetch — never bypassed (spec §4) | The site's RSS feed, or ask the site |
| A proxy from the environment would bypass the SSRF address check | The fetcher ignores proxy variables (`trust_env=False`); a host that can reach the web only through a proxy cannot read sources | The shared VM (`deploy/`) has direct access |
| A source's text may contain instructions for the AI (prompt injection) | Source text sits between random boundary markers and is treated as data; output is Pydantic-validated JSON, post-checked | — |
| Gemini's free tier: requests per minute / per day per Google project; the day resets at midnight Pacific; 429 / 503 under load | A daily budget (150) and a per-minute pace (8) below the limits; a fallback model on 503; over budget, articles wait and AI-mode posts go to a human (D-21) | A paid tier raises the limits (prices in `pipeline.yaml`) |
| Gemini may refuse a text (safety) or return invalid JSON | `AIBlocked` / `AIFailed` → human review, never a half-made text | — |

**Phase 3: limits of embeddings, the AI's facts and edits:**

| Limitation | What the bot does | Legal way forward |
|---|---|---|
| Embeddings are a free-tier Gemini API too (requests per minute and per day) | Their own daily budget (1000), stored once per item and text; without a vector an item opens its own event (no wrong merge) | A paid tier |
| Similarity thresholds are not calibrated on real rap news yet | Conservative defaults; every match's scores are stored (`event_members.similarity`) for tuning; admins merge what the machine kept apart | Tune `pipeline.yaml` from the stored scores |
| The AI may invent names, quotes or numbers | Kept only when they are in the item's own text (D-32); candidates are never facts (D-34) | — |
| An edited message shows Telegram's "edited" mark | A raised status line is the only automatic edit after publishing; each value once (D-33) | `edit_status_on_upgrade: false` |
| A post published before a conflict was known cannot be "unpublished" | The admins are told; the line is never lowered automatically | The admin corrects it (Phase 5 `/correct`) |

**Phase 4: limits of breaking news, trends and release data:**

| Limitation | What the bot does | Legal way forward |
|---|---|---|
| Adding «🚨» after publishing is an edit: Telegram shows "edited", and subscribers get no new notification | One edit per item (`breaking:<item>`), only when the line was raised by a second source; never a second message | `breaking.edit_published: false`; or a separate short alert post (Phase 6 routing) |
| A bot cannot pin or notify louder than a normal post | «🚨» is a header only; pinning is not used | An admin pins by hand |
| The Bot API gives no stream counts, chart positions or views (golden rule 10) | Trends come from news coverage (independent origins), never from streams; a stream / chart number exists only as a claim of a source, with its time | An official platform API with its terms (owner's decision) |
| Release dates in news are often partial («جمعه»، «ماه آینده») | Only full dates are read; partial ones stay as written in the evidence, never completed | — |
| Without the AI, names are found only by spelling: Persian has no capital letters and many stage names are everyday words («هیچ‌کس»، «شایع») | By default only capitalised Latin / Cyrillic spellings link an artist (D-63); a Persian one only after an admin's `/artists match <id> on` | An AI provider (it reads names in context) |
| Platform links are read from the post's text and text links only | Buttons (inline keyboards) of forwarded posts are not read | — |

**Phase 5: limits of corrections, the brief and the review timer:**

| Limitation | What the bot does | Legal way forward |
|---|---|---|
| `deleteMessage` / `deleteMessages` work only on messages sent less than 48 hours ago (Bot API) | `/correct … delete` deletes within `corrections.delete_max_hours` (≤ 48); after that it publishes a «⚠️ اصلاح خبر» withdrawal note under the news and records it as withdrawn | An admin of the channel deletes the old message by hand in the Telegram app |
| Editing a message can be refused (e.g. the message was deleted, or its type cannot carry the new text) | The channel's `edit_fallback`: a «⚠️ اصلاح خبر» reply with the right text, or only a log plus a message to the admin (default `log`) | `/destination edit_fallback correction`; or `/correct <id> <text>` by hand |
| An edited message shows Telegram's "edited" mark, and subscribers get no notification of an edit | A correction edit is visible as "edited"; for a change readers must notice, the admin sends a note (`/correct <id> <text>`) | — |
| A bot cannot schedule a message on Telegram's side | The brief and the semi-automatic timer run on the bot's own clock: the scheduler's tick (about a minute) and the worker's cycle (seconds) | — |
| The brief links to the channel's own messages; a private channel's `t.me/c/…` links open only for its members | Public channels get `t.me/<name>/<id>` | Give the channel a username |
| One message holds at most 4096 characters | The brief drops its least important lines until it fits; the help text is split into several messages (`split_reply`) if it ever grows past the limit | — |
| Phase 6: a copy older than 48 hours cannot be deleted either | A withdrawn news item's copies are deleted within `corrections.delete_max_hours`; older copies get a withdrawal note under them (`routeoff:<copy>`) | An admin of the routed channel deletes it by hand |
| Phase 6: an edit cannot change a message's type or layout (text ↔ media, an album's shape) | A copy is edited in place only when its new plan has the same layout; otherwise the admins are told (its main channel follows the same rule) | `/correct <id> <text>` adds a note |
| Phase 6: a bot sees no reactions or comments of a routed channel, and a copy shows no "forwarded from" | A copy is the bot's own message with the source's attribution and the routed channel's CTA, never a forward (D-47) | — |
| Phase 6: Telegram has no translation API for bots | Translated copies come from the bot's own AI (`AIProvider`), post-checked, with «ترجمهٔ نقل‌قول اصلی» on translated quotes; an admin's notes are mirrored to copies of the same language and translated (post-checked, the same review rule) for the others (D-53) | — |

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

**Phase 2** (migrations `0002`, `0003`; additive, D-24): `sources` (a feed or a web page, with
`url_key`, reliability, priority, scope, mode, review, interval, terms, link pattern, scene, health
counters, the conditional-GET validators and robots.txt state), `source_health` (one row per fetch,
30 days), `articles` (canonical `url_key` and `(source_id, guid_key)` UNIQUE; title, description,
AI-only content, language, scene, status, relevance, classification, scores, AI output, excerpt,
review), `summaries` and `translations` (every AI text with its model and prompt version),
`terminology` (the admins' terms). `article_id` next to `telegram_post_id` in `processing_jobs`,
`published_posts`, `ai_runs` and `system_logs`. `scene` (D-26) on `source_channel_settings`,
`sources`, `telegram_posts` and `articles` (default `fa`).

**Phase 3** (migration `0004`, additive; it needs pgvector on PostgreSQL — Neon, Supabase and
the `pgvector/pgvector` image have it):

- `artists` (scene, stage_name, `name_key`, original_name / country / city — admins only, golden
  rule 9 — category, active, official / social links, `news_priority_score` 0–100, verified,
  mentions), `artist_aliases` (every spelling, UNIQUE per scene), `labels`, `tracks`, `albums`
  (title, kind, artist, label, featured, producers, release_date, platforms, official_url, status;
  release fields are filled in Phase 4).
- **`events` and `story_clusters` are one table** (`events`): scene, title, categories, name keys,
  the lead item, centroid, member / origin counts, the six-state `verification` with its details,
  notified conflicts, `published_at`, `merged_into`, importance and `breaking_at` (Phase 4).
  `event_members` (= `cluster_members`): one row per item (a post or an article, each UNIQUE), role
  lead / duplicate, `linked_by` new / exact / near / semantic / admin, the similarity scores, the
  source key and reliability, SimHash, forward origin, `facts_status`. `event_entities` link
  artists, labels and works to events with a role.
- `claims` (event, `kind:slot` key, main, status, confidence, origins, versions) and `evidence`
  (claim, member, stance, value, value key, verbatim quote, hedged, attributed_to).
- `embeddings` (one per item and model, with the text's hash; `vector` on PostgreSQL, JSON on
  SQLite).

**Phase 4** (migration `0005`, additive): `trending_topics` (scene, entity kind / id, name, window,
mentions, baseline, score, rank, event ids, computed_at; 30 days), `disses` (scene, event UNIQUE,
from / to artist, kind diss / diss_response / beef, status confirmed / unconfirmed, the claim, its
line and origins, the track, first seen), `events.importance_details`, `breaking_at` on
`telegram_posts` and `articles`. Works keep their release evidence and per-field verdicts in
`facts`.

**Phase 5** (migration `0006`, additive): `corrections` (the item, kind edit / delete / note /
source_edit / edit_fallback, status pending / done / fallback / failed, the admin's text, admin,
destination chat, result JSON, error), `auto_approve_at` (the semi-automatic deadline) and
`withdrawn_at` (the news was withdrawn) on `telegram_posts` and `articles`. The brief's and the
weekly report's markers are `settings` rows (`daily.done`, `weekly.last`); the brief itself is a
`published_posts` row of kind `daily`.

**Phase 6** (migration `0007`, additive): `routes` (one per routed channel, UNIQUE channel: scenes,
categories, breaking, min_importance 0–100, active, since, who / when) and `route_copies` (route,
channel, the post or the article — one of the two, language, translated, status pending / review /
sent / uncertain / skipped / rejected / failed / withdrawn, reason, the published text and the AI
draft as JSON, the fingerprint of the main messages `main_key`, attempts, next attempt, decided
by, message ids, error, sent / withdrawn moments; UNIQUE channel + post and channel + article).
The mother bot's cursor and backoff are the `settings` row `mother.feed`; copies are
`published_posts` rows of kind `routed`.

**After Phase 6** (migration `0008`, D-62): `terminology.language` (default `fa`: every term so
far is Persian) and `UNIQUE (language, term_key)` in place of `UNIQUE (term_key)`; the
downgrade keeps the Persian terms only.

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
- AI: source text is data between random boundary markers; only Pydantic-validated JSON is
  accepted; the deterministic post-check sends invented numbers, dates, names and quotes to a human.
  The Gemini key (`WANGER_RAPNEWS_GEMINI_API_KEY`) is this bot's own, sent only in a header and
  redacted like the other secrets.
- Public sources (D-17): `http` / `https` on ports 80 and 443 only, no credentials in links; every
  request and every redirect hop resolves the host and refuses any non-public address (private,
  loopback, link-local and cloud metadata, CGNAT, multicast, reserved, IPv4 inside IPv6); the
  connection is pinned to the checked address (no DNS rebinding); at most 5 redirects and 3 MB; no
  proxy from the environment. `/addsource` and `/publish` refuse internal links at once
  (`ssrf.precheck`). robots.txt is always followed; a web source also needs the admin's terms
  confirmation (D-15). The app role never requests a page: only the collector does.
- Dashboard (D-49): off without `WANGER_RAPNEWS_DASHBOARD_TOKEN` (32–256 characters; then no
  route exists). Login form compared in constant time; a stateless session cookie
  `<expiry>.<HMAC>` keyed from the token (HttpOnly, Secure, SameSite=Strict, Path=/dashboard);
  failed logins locked out per address (429), stored in `settings` under an HMAC of the address
  keyed from the token, so a restart never lifts a lock (D-61; the in-memory count decides when
  the database fails); a Content-Security-Policy with no script at all,
  nosniff, no referrer, no-store, no framing; Jinja2 autoescape; links only http(s). Read only:
  every decision stays in the bot. The server publishes the app on 127.0.0.1 only: open it
  through an SSH tunnel or a TLS proxy.
- Mother bot (D-50): https only, no redirects, no proxy from the environment, a timeout; every
  batch is signed (HMAC-SHA256 over the timestamp and the body); the URL and key are secrets
  (redacted in logs) and only what the channels show leaves the server. Nothing listens for it.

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
- Database: PostgreSQL with pgvector, required since Phase 3 (migration `0004` stops with a clear
  message otherwise): Neon, Supabase or the `pgvector/pgvector:pg16` image (amd64 and arm64).
- Free options and their risks: `PLAN.md`.

## 9. Later phases (design only; spec §11)

- **Phase 2 — public sources and AI (built, §3.1, D-15 … D-27):** `sources` + `articles` with
  reliability and priority, a fetcher that respects robots.txt and terms with SSRF protection, a
  relevance filter per channel language, Gemini behind `AIProvider` (chosen in config), translation,
  REWRITE / SUMMARIZE / SMART, a terminology dictionary in the prompts, one destination channel per
  language (D-26). Public sources publish only a headline, a short summary, a limited excerpt and
  the link.
- **Phase 3 — intelligence (built, §3.2, D-29 … D-36):** entity extraction into `artists` /
  `labels` / `tracks` / `albums`; embeddings in pgvector; events (= clusters) and semantic
  duplicates across channels and sites; multi-source verification through claims and evidence;
  the six-state status line; `/artists`, `/artist`, `/events`, `/event`.
- **Phase 4 — rap-specific (built, §3.3, D-37 … D-41):** importance score (0–100, configurable
  weights), breaking news (🚨), trending windows, artist timelines, release intelligence, diss /
  beef timelines (a diss is never declared without sources: `Unconfirmed`); `/trending`,
  `/timeline`, `/releases`, `/release`, `/disses`, `/beef`. (0.6.2: `/release <a12> <field> <value>`
  sets a field by hand, D-58; a quote saying «به‌زودی» / soon never makes a work released, D-57;
  without the AI, registry spellings found word for word feed trends and timelines, D-63.)
- **Phase 5 — quality and reports (built, §3.4, D-42 … D-46):** review level per category
  (automatic / semi / manual; sensitive ones always manual), the correction system (`/correct`
  edit / delete / «⚠️ اصلاح خبر», `/corrections`), the daily brief «🎤 Wanger Persian Rap Daily»,
  the weekly report, `/analytics`, `/sourcehealth`.
- **Phase 6 — expansion (built, §3.5, D-47 … D-50):** routed channels with rules (e.g. releases →
  A, breaking → A + B: `/route`, `/routes`), multilingual copies (an AI text in the channel's
  language, reviewed when it must be), the read-only web dashboard, and the connection point to
  the Wanger "mother bot" (signed outbound events; one-way). More languages remain one pack in
  `languages.yaml` each.
