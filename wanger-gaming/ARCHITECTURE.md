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
| AI | `ai/`, `prompts/` | Gemini over REST behind the `AIProvider` protocol; versioned prompt files |
| storage | `db/`, `migrations/` | SQLAlchemy tables, repositories, Alembic |
| entry | `cli.py`, `serve.py`, `runtime.py` | wiring |

## The run (`Pipeline.run_once`)

lock → seed → **inbox** (buttons and commands; settings apply from here on) → **ingest** (fetch
concurrently; then per source: parse → normalize → classify → freshness → dedup → store) → **queue** →
**ai** (translate what is approved → merge plain repeats → new base texts and
their stories → translate) → **review** cards → **publish** →
**retention** (once a day).

Article status: `baseline`, `stale`, `irrelevant`, `filtered`, `held`, `throttled`, `duplicate`, or
`new` → `ai_pending` → `pending_review` | `queued` → `published` / `previewed` / `expired` / `failed` /
`uncertain` / `rejected`, or `merged` into another item's story. Each language of a queued item has its own row in `deliveries`: `translate` →
`ready` → `sent` / `rejected` / `expired` / `failed` / `uncertain`.

## From an item to 13 languages

1. **draft** (≤ 4 items per request): structured English text with names, quotes, claims and evidence.
2. **guard** (`domain/guard.py`): every number, month, name, quote, platform and release date must be in
   the source, read with the source language's own rules; then the AI **verify** request. A problem →
   one **rewrite** → still a problem → a human.
3. **story** (`services/stories.py`): lead, support (merged, no post), update (a reply) or contradiction
   (a human). Claims, evidence and the number of independent origins are stored.
4. **route**: safety reasons first (guard, sensitive, the story, confidence < 50), then the publish mode.
5. **translate** (≤ 12 texts per request, items x languages): stored once per (base text, language,
   prompt version).
6. **check** each translation (`domain/translation.py`): language, numbers, months, names, certainty;
   then one AI **check** request for all. A failure closes that language only.
7. **deliver**: per language, most important first, claim → send → record.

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

Feed text goes to the AI only as JSON between random markers, and the answer must match a schema.
Strangers' Telegram messages are neither answered nor stored.

Feed URLs pass an SSRF guard (public addresses, ports 80/443, every redirect); 5 MB limit; XML entities
off; everything from a feed is escaped for Telegram HTML and only http(s) links become links. Tokens
and database passwords are redacted from logs and errors.

## ADRs

**ADR-001 — Copied from Wanger Sports, no shared package.** The shared core (Wanger News Phase 8) is
not in `main` yet, so the code is a copy, as `AGENTS.md` asks. The base is Sports' *Phase 1* state plus
its later `serve`/heartbeat, because the later phases there assume a main channel in one language,
which this bot must not have. The AI, guard and review code is copied and adapted in Phase 2.

**ADR-002 — No main channel.** There is no setting for one. Channel roles are `test`, `language` and
`preview`; `PUBLISH_MODE=main` means "every enabled language in its own channel".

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
run. Port 8083 is reserved; the read-only dashboard came in Phase 5 (ADR-038).

**ADR-010 — Retention.** The server runs every minute, so a run that did nothing is not logged; logs go
after 14 days and article texts after 30. Article rows stay: without their keys an old feed item
would look new and could be posted again.

**ADR-011 — An English base text, not a Persian one.** All languages are translated from it, so no
channel depends on another and a check has one reference. English needs no translation. An owner's edit
must therefore be English; a Persian reply is refused with an explanation.

**ADR-012 — `deliveries` is the queue of each language.** One row per (article, language). A rejected
or broken language ends its own row; the article ends when no row is open. An approval, an expiry and
"publish now" work on rows, not on channels.

**ADR-013 — One request for many languages, and one check for all of them.** 2 requests per base batch
(≤ 4 items) + 2 per translation batch (≤ 12 texts). The quota is spread over the day, so items gather
into fuller batches while they wait. Budget: `python -m wanger_gaming languages`.

**ADR-014 — Numbers are read per language** (`config/languages.yaml`, `domain/languages.py`): decimal and
group signs, scales (`млрд`, 万/亿, `mil millones`), digits and percent. An ambiguous number keeps
every possible reading; a translation passes only if one of them is in the base text.

**ADR-015 — The status is set by rules.** `rumor` if the rules *or* the AI say so (a rewrite cannot take
it back), else `official` for a company's own feed, else `report`. A translated rumour needs a word of
doubt in the title too when the English title has one.

**ADR-016 — The AI also writes the text of sensitive items,** so the owner decides on a finished text.
They are never translated before the approval.

**ADR-017 — Without a Gemini key the bot stays in Phase 1 mode** on the test channel; `main` is refused.
Items move over when the key appears or disappears.

**ADR-018 — `main` is open technically, closed by default.** It needs the owner's variable, the key and a
separate channel per language. A language without a channel variable is skipped.

**ADR-019 — Local names need a human.** `config/glossary.yaml` holds unverified proposals; `/name` (or
`verified: true` in the file) makes one usable. A name verified in the bot is not undone by the file.

**ADR-020 — Edits stop at the first post.** Editing takes a queued item out of every queue; once one
language has it, the edit is refused, because it could no longer reach all languages.

**ADR-021 — A story is found by a shared name and shared words** (`domain/stories.py`), on the English
base texts, never by an AI verdict. Without a common game, series, studio or person nothing joins, and
two different games never do. The event type is only a hint, because outlets label one event differently.
Repeated patches and sales of one source are separate stories.

**ADR-022 — Merging before the AI is only for certain repeats.** English, not sensitive, no word of news
or denial, and no number, month, season or platform that the story lacks. Everything else costs a
request, because a silent merge could hide an update or a contradiction.

**ADR-023 — Independence is counted in origins, not outlets.** Same `owner_group`, nearly the same text or
the same cited outlet = one origin. A rumour never counts, so repeating a rumour never confirms it; only
an official source turns the story, any other firm report of it goes to a human.

**ADR-024 — The bot never picks a side.** Different dates or figures of independent sources = contradiction:
both wait for a human, and an approved post shows every side. A later date from an official source, the
same owner or a report of a delay is a change, not a contradiction.

**ADR-025 — An update replies, it does not edit.** The old post stays as it was; in each language the new
post answers the lead's message in the same channel, if there is one.

**ADR-026 — The release history is computed from statements.** One row per approved, non-rumour item; the
steps (first, precise, delayed …) are derived on reading, so a rejected or edited item leaves no trace.
Rows are kept for ever. No backfill of items older than Phase 3.

**ADR-027 — Figures are optional data.** Layoffs, sales and deal value are kept only with verbatim evidence
and a readable number; one that fails is dropped without rejecting the text.

**ADR-028 — A documented API may be read although robots.txt closes its path.** Only for a source with
`transport: api` whose config names the page where the site itself permits it (`api_config.permission`).
GamerPower: robots.txt disallows `/api/*` for crawlers, its API page offers the API to programs, free, also
commercially, with a link back. The RSS feed has neither the end of an offer nor its price. Feeds are
always bound by robots.txt.

**ADR-029 — Free games are ordinary articles.** The API's answer becomes a short English text made by rules, then
everything of Phases 1 to 3 applies. `offers` serves only `/free`. `min_hours_left` is larger than the age
limit of an article, so an offer is never posted after its end.

**ADR-030 — Big sales come from the news, not from a price API.** CheapShark closes its API in robots.txt and
asks for its own redirect links, which are affiliate links; the bot leaves those out.

**ADR-031 — The calendar comes from IGDB with the owner's own Twitch client.** Official, dates per platform and
region, free for non-commercial use. Only worldwide, North American and European dates. Without the client
the bot works as before. Not used: RAWG (no redistribution), Wikidata (robots.txt), the undocumented
endpoints of Steam and Epic.

**ADR-032 — The weekly post is made by rules in every language.** Names, platforms and dates from the language
pack need no AI and no quota; the texts are stored as checked translations (`calendar_v1`) and use the same
queues. Our own news wins: a game with another date there is left out.

**ADR-033 — Breaking is a flag, not a way in.** It is set only on an item that is already approved, never on a
rumour or a follow-up, and changes the icon, the order and the sound. Fixed caps keep it rare.

**ADR-034 — Digests are per language channel, without AI.** They repeat titles that channel already published, so
nothing new has to be checked and a language that is off changes nothing elsewhere. They use `published_posts`
with a key of their own (`digest:daily:<date>:channel:…`) and the same claim → send → record.

**ADR-035 — Quiet hours mean silence, not delay.** Waiting until morning would let news expire and would need
a second queue per time zone; Telegram's `disable_notification` does the job.

**ADR-036 — Editorial rules can only be stricter.** Actions are skip, hold and review; there is no "publish".
Rules on the original title run before the AI (no quota spent), all rules again on the checked text. A daily
limit never leaves out an item above the breaking threshold.

**ADR-037 — Trends are computed, not stored.** Without two earlier windows of history there is no trend.

**ADR-038 — The dashboard only reads.** Bearer token (16+ characters), strict CSP, port on the server's
localhost only. Decisions stay in Telegram. Without a token it is not served, and a dashboard problem never
stops the bot.

**ADR-039 — The mother bot gets counts and ids only,** signed with HMAC, over https, never in a dry run; a
failure is logged and ignored.
