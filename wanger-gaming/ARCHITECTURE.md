# Wanger Gaming News — architecture

## Runtime (free)

GitHub Actions (public repository) or the shared always-on VM (`../deploy/`) → this Python package →
a free managed PostgreSQL → the Telegram Bot API. All state is in the database; runs are stateless.

## Layers (ports & adapters)

| Layer | Folder | Rule |
|---|---|---|
| domain | `domain/` | pure functions, no I/O |
| ports | `ports.py` | protocols: clock, fetcher, bot, lock, limiter |
| adapters | `adapters/` | HTTP (SSRF guard, robots.txt), feeds, Telegram |
| services | `services/` | the stages of a run |
| storage | `db/`, `migrations/` | SQLAlchemy tables, repositories, Alembic |
| entry | `cli.py`, `serve.py`, `runtime.py` | wiring |

## The run (`Pipeline.run_once`)

lock → seed sources → **ingest** (fetch concurrently; then per source: parse → normalize → classify →
freshness → dedup → store) → **queue** → **publish** (claim → send → record) → **retention** (once a day).

Article status: `baseline`, `stale`, `irrelevant`, `filtered`, `held`, `throttled`, `duplicate`, or
`new` → `queued` → `published` / `previewed` / `expired` / `failed` / `uncertain`.

## Classification (rule-based, `domain/gaming.py`)

The first that applies wins:

1. **filtered / forbidden** — piracy, cheats, account sales (title, tags and text);
2. **irrelevant** — films, TV, phones, tech. A title about a film is rejected unless a game word stands
   outside the film phrase; some phrases ("film adaptation") always reject. An item of a `mixed` source
   must also show that it is about gaming;
3. **filtered** — guides, lists, shop deals, sponsored posts, reviews and columns (title and tags);
4. **held** — a sensitive event or an accusation in the title *or the first 500 characters*;
5. **publish**.

Platforms are shown only when the title or the feed's tags name them.

## Security

Feed URLs pass an SSRF guard (public addresses, ports 80/443, every redirect); 5 MB limit; XML entities
off; everything from a feed is escaped for Telegram HTML and only http(s) links become links. Tokens
and database passwords are redacted from logs and errors.

## ADRs

**ADR-001 — Copied from Wanger Sports, no shared package.** The shared core (Wanger News Phase 8) is
not in `main` yet, so the code is a copy, as `AGENTS.md` asks. The base is Sports' *Phase 1* state plus
its later `serve`/heartbeat, because the later phases there assume a main channel in one language,
which this bot must not have. The AI, guard and review code is copied and adapted in Phase 2.

**ADR-002 — No main channel.** There is no setting for one. Channel roles are `test`, `language` and
`preview`; `PUBLISH_MODE=main` will mean "every enabled language in its own channel" and is refused now.

**ADR-003 — The taxonomy is configuration, not tables.** Platforms, publishers, series, event types and
keywords live in `config/gaming.yaml`; articles store the ids found. A keyword fix needs no migration.

**ADR-004 — Sensitive items are `held` in Phase 1.** There is no review yet, so they are stored with the
reason and never queued. The set in `ALWAYS_SENSITIVE` is code: the config is refused without it.
Sensitive words are also looked for in the text, which holds some harmless items: the safe side.

**ADR-005 — The language is part of the post key.** `published_posts` is unique on (article, channel,
language), because in `test` mode every language of one item goes to the same channel. Phase 1 posts
use the language `orig`.

**ADR-006 — A source may be active only in a language with keywords.** Otherwise the bot could not see
that an item is a rumour or an obituary. An article's language is its source's language: a detector
was dropped because names of games mislead it (an English headline was read as Portuguese).

**ADR-007 — A film based on a game is not gaming news.** Trailers, casting and box office of such films
are rejected, as the owner's scope says; single-outlet reviews, columns and podcasts are not news.

**ADR-008 — Bankruptcy counts as `legal`,** so it is held; "Report: …" headlines count as `rumor_leak`.

**ADR-009 — `serve` already exists in Phase 1, without the dashboard.** The deploy kit needs a service to
run. Port 8083 is reserved; the read-only dashboard comes in Phase 5.

**ADR-010 — Retention.** The server runs every minute, so a run that did nothing is not logged; logs go
after 14 days and article texts after 30. Article rows stay: without their keys an old feed item
would look new and could be posted again.
