# Wanger Rap News — working notes for Claude (read before every session)

> **This folder is one bot in `public-bot-wanger`, the repository of Wanger's news-style Python
> bots.** Read the repository root's `AGENTS.md` for the rules shared by all bots here. The other
> folders are OTHER bots, each with its own workflow, secrets, database and channels: never touch
> them. (The Telegram Serverless bots live in the separate `Wanger-bot` repository.)

Read `PLAN.md` (phases, status, TODOs), `ARCHITECTURE.md` (design, Telegram limits, deployment)
and `docs/DECISIONS.md` (every decision, including where this bot differs from the spec) first.

## How to work (owner's spec §0)

1. **One phase at a time.** Start a phase only when the owner says so. At its end: the report in
   the spec's 6-part format (in Persian), then **stop and wait**. Current phase: `PHASE` in
   `src/wanger_rapnews/__init__.py`.
2. Inspect first, then write. Never delete or rewrite existing code; changes are additive.
3. **Never fake test results.** Report only what was actually run, with the real numbers.
4. A spec item that Telegram or a library cannot do: document the limit in `ARCHITECTURE.md` §4,
   propose a legal way, continue. Never work around Telegram's rules.
5. Every important decision: a short entry with its reason in `docs/DECISIONS.md`.
6. Small commits with clear messages.

## قوانین طلایی (مشخصات §۱ — هیچ‌وقت نقض نشوند)

1. شایعه به‌عنوان خبر رسمی منتشر نمی‌شود. ۲. AI هیچ خبر، نقل‌قول، تاریخ، عدد، مبلغ، اسم، علت یا رابطه‌ای
نمی‌سازد. ۳. نقل‌قول ترجمه‌شده برچسب «ترجمهٔ نقل‌قول اصلی» دارد. ۴. Attribution هیچ‌وقت حذف نمی‌شود. ۵. کانال
مقصد هیچ‌وقت منبع نیست. ۶. هیچ پستی دو بار منتشر نمی‌شود. ۷. آلبوم شکسته نمی‌شود. ۸. خبر حساس (مرگ، بازداشت،
اتهام، حقوقی، خشونت، شخصی، پزشکی) بدون بازبینی انسانی منتشر نمی‌شود. ۹. اطلاعات تأییدنشدهٔ افراد به‌عنوان
حقیقت ذخیره نمی‌شود. ۱۰. عدد استریم یا چارت بدون منبع و زمان منتشر نمی‌شود. ۱۱. اگر مطمئن نیستی: «تأییدنشده».

## Commands (run inside `wanger-rap-news/`)

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/pytest -q          # offline; PostgreSQL / Redis tests need these two variables:
WANGER_RAPNEWS_TEST_POSTGRES_URL=postgresql://… WANGER_RAPNEWS_TEST_REDIS_URL=redis://… .venv/bin/pytest -q
.venv/bin/ruff check src tests migrations && .venv/bin/ruff format --check src tests migrations
.venv/bin/mypy                                  # strict, src/
python -m wanger_rapnews serve [--roles app,worker,scheduler]
python -m wanger_rapnews run-once [--no-telegram]   # GitHub Actions fallback: stale roles only
python -m wanger_rapnews migrate | db-check | health | doctor [--offline] | validate-config
docker compose up -d --build && curl http://127.0.0.1:8080/health
```

## Code rules

- Layers: `processing/`, `publishing/fit.py`, `planner.py`, `ingestion/extract.py`, `links.py` and
  `normalize.py` are pure (no I/O). Services get ports (`ports.py`) injected; `runtime.py` is the only
  composition root. SQL only in `storage/repositories.py` (Phase 3+ also `repositories_intel.py`,
  Phase 5+ also `repositories_review.py`, Phase 6+ also `repositories_routing.py` and
  `repositories_dashboard.py`).
- `core/` is a copy of Wanger News' core (D-01): fix a bug there AND in the other copies.
- Every threshold and limit lives in `config/pipeline.yaml` / `classification.yaml` (defaults in
  `config/models.py`) — no magic numbers. Templates in `templates/`, prompts in `prompts/`.
- PostgreSQL is the store of record (D-03): queue, locks, idempotency, album buffer, dedup. Redis
  only wakes processes and paces sends; every Redis error falls back to the local version.
- **Never post twice:** claim (unique idempotency key, committed) → send → record. Use `RETURNING`,
  never `rowcount`. Unknown outcome = `uncertain`, never re-sent. A held claim → `Deferred`.
- Updates are stored in `telegram_updates` before the offset moves / before the webhook's 200.
- Loop guard order: destination chats (current and former) → the bot's own messages
  (`bot_messages`) → forwards of either (`ignored_loop`) → only active source channels.
- Telegram HTML only through `core/telegram_html.py` / `publishing/`; limits counted in UTF-16
  after entity parsing; attribution and CTA always whole (`publishing/fit.py`).
- Sensitive topics: a minimum list is built into `processing/classify.py` (YAML can add, never
  remove). A sensitive post or edit always waits for a human. A post or edit not in Persian also
  gets the AI's look (D-54, `Transformer.sensitive_check`, `ai.sensitive_check`): «sensitive» or no
  answer → a human; without an AI provider the keyword lists alone, as before.
- AI: only through `AIProvider`; Pydantic-validated output; versioned prompt files; every call an
  `ai_runs` row; the deterministic post-check sends invented facts to review. No AI text in COPY (D-31:
  embeddings and facts are analysis and read COPY posts too; what is published is the source's text).
  Tests use `FakeAIProvider`; tests never touch the network or a real AI API.
- The bot token, database URL and webhook secret never reach a log or an exception message.
- Every admin input is validated (`bot/parsing.py`, `channel_settings.py`); admin check is the
  middleware chain (`bot/middlewares.py`); replies to admins are in Persian.

## Phase 2 rules (public sources, AI, languages)

- **Every web request goes through `sources/fetcher.py`** (`SafeFetcher`): the SSRF guard
  (`sources/ssrf.py`) on every hop, the connection pinned to the checked IP, size and redirect
  limits, `trust_env=False`. Never call httpx (or any client) for a source directly. robots.txt
  (`sources/robots.py`) is always followed; a web source needs the admin's `terms_ok` (D-15).
  Only the collector (scheduler role) requests pages; the app role never does.
- **An article publishes only** the headline, the AI's short summary, at most 280 characters of
  the source's own description (none if paywalled / `nosnippet` / another language) and the link
  (D-18). `articles.content` is AI input only and is never published or stored for paywalled pages.
- The first read of a source is a baseline: nothing it lists is published (D-16). A web source's
  `link_pattern` is a `LinkPattern` (`*`, `#`), never a regex (D-27).
- AI calls only through `AIService` (budget per day and per minute, the admins' switch, D-21); a
  translated quote carries the channel's mark; the post-check reads Persian, English and Russian
  numbers and dates. Every AI text is also written to `summaries` / `translations` (D-24).
- **A terminology dictionary per output language** (D-62, `ai/terminology.py`): Persian is
  `terminology.terms`, the others `terminology.languages` and rows with `language`; a prompt gets
  only its output language's forms (another language's forms only find the term in the text).
  The bot never invents a language's forms: the admins choose them.
- **One destination channel per language** (D-26): `config/languages.yaml` holds each language's
  labels, keywords and prompts' language; templates are `templates/<name>.<code>.html.j2`. A source
  (channel or site) has a `scene`; dedup, relevance and the destination follow it. Edits and
  corrections go to the chat the post was published in (`destinations.py`).
- Tests: `FakeWeb` (`tests/fakes.py`) stands in for the network — the fetcher is real, the
  transport and DNS are fake; `FakeAIProvider` for the AI. Never a real site or AI API.

## Phase 3 rules (events, duplicates, claims, the six states)

- **Every item joins one event of its language** before any AI text is written
  (`intelligence/events.py`); a semantic duplicate of a live lead is `ignored_duplicate` (level
  `semantic`), never published automatically. When unsure (no AI, no budget, no vector) an item opens
  its own event: **a wrong merge is worse than a duplicate** (D-29). Thresholds: `pipeline.yaml`.
- **Facts only with a verbatim quote** from the item's own text (`processing/facts.py`): names,
  quotes, values and attributions the text does not have are dropped (golden rule 2). AI-found names
  are candidates (`verified: false`); real names, countries and cities come from admins only
  (golden rule 9).
- **One origin never confirms** (D-35): same channel, a forward of it or a SimHash copy is one origin.
- **The «📌» line only rises** (`claims.raised`: with a second origin) and is never lowered by the
  machine; «متناقض» is never printed by the machine — a conflict goes to the admins and holds the
  unpublished post (`intelligence/status.py`, `PublishGate`). A raised published line is edited in
  place under its own send key (`status:<item>:<line>:<n>`), never as a correction message.
- Facts and status-edit jobs (`intel`, `article_intel`) run in the collector (scheduler role,
  D-36), never in the worker. Tests: `FakeAIProvider.vectors` decides which texts are one news.
- An admin's `/event <id> split <item>` (D-52) is bookkeeping only: the item and its evidence get
  an event of their own, its status stays (only `/approve` publishes a semantic duplicate), and
  the lead or an exact / near copy never splits. SQLite does not enforce foreign keys: anything
  that deletes rows (claims, events) needs a PostgreSQL test.
- An admin's `/event <keep> merge <other>` (D-55, `EventService.settle_merge`) leaves one lead —
  what is already out if only one side is, else the kept live lead — and what still waits (in the
  pipeline or for an admin) becomes its semantic duplicate. Approved, published or uncertain items
  are never touched by a merge; the reply names them.
- A source edit of an event member (D-56, `intelligence/edited.py`) queues `intel:<member>:e<edit>`
  after `facts_edit_delay_seconds`: evidence whose quote the edited text no longer has goes (no AI,
  `still_quoted`), then the AI reads the text again; an older edit's job does nothing.

## Phase 4 rules (importance, breaking news, trends, releases, disses)

- Rap-specific logic lives in `intelligence/rap.py` (RapIntel, TrendService) on top of the pure
  `processing/importance.py`, `trending.py`, `releases.py`, `disses.py`; it runs inside the status
  service's transactions. Weights, thresholds and caps: `pipeline.yaml` (`importance`, `breaking`,
  `trending`, `releases`, `disses`).
- **Breaking news «🚨» never for a rumour or a single unconfirmed report** (golden rule 1): only
  official / confirmed lines, high importance, a fresh event, under the caps (D-38). The publish
  transaction writes only the ITEM's `breaking_at` (never the event row: lock order); a published
  item gets «🚨» by one edit under its own key `breaking:<item>`. Only items with a «📌» line.
- Artist news priority orders news only, never artistic worth; a candidate never raises importance.
- Trends count independent origins across events (one channel = one origin); never streams.
  Without the AI's reading (D-63, `intelligence/mentions.py`) only a verified, active artist whose
  spelling the item's own text has word for word is linked, as `mentioned` (never another role):
  by default a capitalised Latin / Cyrillic spelling; every spelling only after an admin's
  `/artists match <id> on`. The timeline shows one line per event, the artist's strongest part.
- Release fields: verbatim inside the work's own quote; a column only when official / confirmed;
  only full dates are parsed (D-40). A quote with an `upcoming` word (classification.yaml, D-57)
  never makes a work «released» nor keeps a release claim «happened» — dropped, never turned.
  An admin's `/release <a12> <field> <value>` (D-58) lives in `facts.admin` and `apply_admin` runs
  after every consolidation: a source never undoes it; the title, kind and `work_key` never change.
  A diss only from a diss / beef claim; «تأییدنشده» unless that claim is official / confirmed;
  sides never guessed (D-41).

## Phase 5 rules (review levels, corrections, the daily brief, reports)

- **A review level only adds review** (`processing/review_levels.py`, D-42): the strictest level of
  an item's categories; `semi` only when nothing else holds the item; the sensitive categories are
  always `manual` (config validation and `/review` both refuse less — golden rule 8). A semi item
  goes out through the same path as an admin's ✅ (`approve_due` in the worker cycle), never around it.
- **Corrections** (`publishing/corrections.py`, D-43): only published news; every one a
  `corrections` row; each send under its own key (`correct:`, `correction:<item>:c`, `withdraw:`,
  `note:`). An edit Telegram refuses follows the channel's `edit_fallback`; delete only within 48
  hours (Bot API), after that a withdrawal note. A withdrawn item (`withdrawn_at`) is never edited
  again (source edits, «📌», «🚨») and never listed; the admin's corrected text is never replaced by
  a later source edit. `/correct` arguments are never cut (`bot/parsing.py` TEXT_ARGS_COMMANDS).
- **The daily brief** (`publishing/daily.py`, D-44) lists only what the channel already published,
  with each headline as published, its source and its «📌» line; no AI. A routed channel's brief
  (D-60) lists the copies it shows, each with the copy's own headline and message link. One a day
  per channel under `daily:<chat>:<local date>:0`. Reports (`observability/reports.py`, D-45,
  D-46) only read the database and go to the admins, never to a channel. Periodic work goes in
  `Scheduler.steps`.
  The weekly report (D-59): each part to each admin under `weekly:<week>:<admin>:<part>` (kind
  `report`, left out of channel counts); without a bot token (`PublishService.can_send`) a step
  claims nothing.

## Phase 6 rules (routed channels, multilingual copies, the dashboard, the mother bot)

- **A routed channel is a destination row with `active = false`** plus a `routes` row (D-47): the
  main channel of each language stays the only active one, so the loop guard and "a destination is
  never a source" cover routed channels unchanged. Copies are made only of items published in their
  main channel, only after the rule's `since` (every rule change sets it to now), one per item ×
  channel (`route_copies` UNIQUE, send key `route:<chat>:<item>:<index>`, kind `routed`), by the
  scheduler step `routes` (`publishing/routing.py`). A copy never re-renders while its item waits for
  a human (`settled()`); it follows withdrawals, edits, «📌» and notes under its own keys.
- **A copy in another language is an AI text** (D-48): `Transformer.run(mode=SMART, analyse=False)`
  from what was published, with the post-check and the channel's quote mark; sensitive, reviewed or
  post-checked items wait for an admin (`rc:a:<id>`). Never the source's text in another language:
  without AI the copy waits, then is skipped. Every AI text is audited (D-24). An admin's note
  under it is the admin's own words translated alone (D-53, `Transformer.translate_text`), under the
  same review rule (`rn:a:<copy>.<note>`; its state in settings `route.note.<copy>.<note>`).
- **The dashboard is read only** (D-49, `api/dashboard.py`): off without
  `WANGER_RAPNEWS_DASHBOARD_TOKEN`; no action buttons, no script (CSP), autoescape on, the security
  headers on every response, links only http(s). Page data comes from `observability/dashboard.py`.
  The failed-login lock (D-61) is stored in `settings` (`dashboard.fail.<HMAC of the address>`),
  never the address itself; a database error falls back to the in-memory count.
- **The mother bot is one-way** (D-50, `ecosystem/mother.py`): signed HTTPS POSTs of public events,
  at least once with stable ids; nothing listens for it. Never send it a token, a review card or a
  held item.
