# Wanger Trade News — ARCHITECTURE

```
feeds → fetch (SSRF guard, robots, 304) → parse → normalize → classify → screen → dedup → articles
articles(new, held) → queue → AI: summarize → guards → verify → (rewrite once) → scores → route
route → queued → publish: claim → send → record → Telegram channel
      → pending_review → card → the owner (getUpdates) → queued | rejected | edited
```

All state is in PostgreSQL; a run is stateless and holds a lease lock, so it may be started by
GitHub's schedule, cron-job.org, a person or `serve`.

| Layer | Contents |
|---|---|
| `domain/`, `formatting/` | pure rules: text, URLs, markets, screening, duplicates, freshness, quantities, guards, editorial routing, calendar, translation rules, robots.txt, the posts and the card |
| `ai/` | the AI port, Gemini adapter, prompt files, answer schemas |
| `services/` | ingest, dedup, queue, AI stage, review, inbox, commands, calendar, market data, publish, editions, coordination (lock), health, server heartbeat |
| `adapters/` | HTTP, feeds, Telegram, market data |
| `db/` | tables, repositories (the only SQL), engine |
| `runtime.py`, `cli.py`, `serve.py` | composition root and entrypoints |

Article statuses: `baseline`, `stale`, `throttled`, `duplicate`, `rejected`, `held`, `new`, `ai_pending`,
`pending_review`, `queued`,
`published`, `previewed`, `uncertain`, `failed`, `expired`.

Data ports (`ports.py`): `MarketDataProvider`, `ReferenceRateProvider`. A failing data API never stops the news.

## Decisions

- **ADR-T01 — Base.** Copied from Wanger Sports' own Phase 1 state (commit 60cd053), not from its
  current state, so no later-phase or sports code came along. No imports between bots; no shared
  package until the shared core is in `main`.
- **ADR-T02 — Screening already in Phase 1.** The rules "sensitive news waits for the owner" and
  "advertising is never published" also hold for the test channel, so `held` and `rejected` exist
  from the start.
- **ADR-T03 — A source is not evidence.** An item needs a market word or asset of its own; the
  source's market only breaks ties. Exception: feeds that hold nothing but market news
  (`evidence_required: false`: the Fed's monetary feed and BLS).
- **ADR-T04 — Event precedence.** Sensitive event types are tested first; the headline decides, then
  the feed's `default_event`, then the body. Sensitive words in the body also hold an item, except:
  an official rate decision or data release (headline only), and "forecast"/"report" words inside a
  data report, because every such report names the forecast.
- **ADR-T05 — Numbers and direction in dedup.** `+0.2%` ≠ `-0.2%`, `5m` ≠ `5bn`, rises ≠ falls,
  EURUSD ≠ GBPUSD. A missed copy costs one extra post; a wrong one hides news.
- **ADR-T06 — A time window for identical text.** The Fed gives every decision the same headline and
  text. With the original core's rule (identical text = copy, for ever) the second rate decision
  would never have been published. Identical text counts only within `dedup.window_hours` of the
  item's own time; the same URL still counts always.
- **ADR-T07 — Doubtful sources stay off.** Where the terms forbid automated collection or
  redistribution, or could not be read, the source is `active: false` with the reason, even if the
  feed works. The owner decides.
- **ADR-T08 — `serve` without a dashboard.** The deploy kit needs a real `serve`/`health`, so the
  minimal server is here; the dashboard came with Phase 5 (ADR-T38).
- **ADR-T09 — The disclaimer is fixed text** and is never cut: only the headline is shortened.
- **ADR-T10 — Small moves are not news.** `price_move` needs the market's percentage from
  `markets.yaml`, or a word such as "record high". Official institutions are exempt.
- **ADR-T11 — Status line.** Official institutions: «رسمی»; everyone else: «گزارش اولیه». «تأییدشده»
  needs independent sources (ADR-T22).
- **ADR-T12 — One number reader.** Guards never compare digits: `domain/quantities.py` turns a
  figure into value, scale, unit and sign by the notation of the text's language («1.250» is 1250 in
  German). An unknown language fails the guard instead of being guessed.
- **ADR-T13 — Strict guard, cheap mistakes.** A doubtful figure, direction, role or cause fails. A
  false alarm costs one rewrite and at worst a card; a miss would publish a wrong number.
  Percentage points and basis points are not converted into each other.
- **ADR-T14 — Held items get a Persian text too**, so the card shows the finished post and one tap
  publishes it. The hold reasons come from the source text and stay; the publish stage checks once
  more that a held item was approved by a human.
- **ADR-T15 — The AI's event type can only add caution.** It fills in "other" or adds a review
  reason; it never replaces the rules' type. An institution's own rate decision or data stays
  automatic when every check passes (the owner's exception).
- **ADR-T16 — Status and confidence.** One outlet is capped at 69 («گزارش اولیه»); an official
  institution speaking for itself is not («رسمی»).
- **ADR-T17 — `other` is semi-automatic.** When neither rules nor AI can say what kind of news it
  is, the owner approves it. Everything else that passes the checks is automatic (`editorial.yaml`).
- **ADR-T18 — A switched-off market is skipped, not stored for later**: its news would be old when
  the market is switched on again.
- **ADR-T19 — The owner's edit is checked but not blocked.** The card of an edited text lists what
  does not match the source; the owner decides.
- **ADR-T20 — Left out of the copied commands:** everything about sports, stories, digests and
  statistics. Digests, statistics and settings came with Phase 5.
- **ADR-T21 — Stories meet by subject and figure, not by similar text.** The sources write in
  different languages. Other economy, indicator, month, asset, direction or name = other story. No
  AI matching: it could join two events unseen.
- **ADR-T22 — Confirmation.** Independent = another owner, other wording, not quoting the same
  agency. A rumour, an opinion or a "may" is never confirmed by repetition.
- **ADR-T23 — Contradictions are read from the source texts**, never from the AI's draft, and never
  resolved by the bot. They withdraw an earlier approval, because it was given without knowing. When
  the owner rejects one report, the other still needs a tap.
- **ADR-T24 — A refused story stays refused.** The same news from another outlet is merged, not
  offered again.
- **ADR-T25 — Sent posts are not edited.** An update is a reply, so claim → send → record stays the
  only way out. Confidence of a sent post keeps the value it was sent with.
- **ADR-T26 — The calendar is made of official schedules only.** Machine-readable files where they
  exist; dates copied by hand (with the day they were checked) where they do not. No page is
  scraped, no hour is guessed. FRED was not used: it needs a key and some of its series carry third
  parties' rights, and the institutions publish their own dates.
- **ADR-T27 — A gap is said aloud.** A source that failed, is older than a week or ends before today
  is named in the post, and the owner gets one message when that list changes. A day without events
  has no post. A readable file without any expected release is an error, not an empty day.
- **ADR-T28 — robots.txt by the longest rule.** Python's parser takes the first match; RFC 9309 takes
  the most specific. This allows BEA's `/API/` file and forbids the feeds of Eurostat and EIA that
  Phases 1-3 read by mistake: both are off.
- **ADR-T29 — CoinGecko is built but off.** The free Demo plan is for non-commercial use, which only
  the owner can judge. Its API host disallows crawlers in robots.txt; the documented API with a key
  is not crawling, so that rule is not applied to it. CoinPaprika's terms forbid redistribution.
- **ADR-T30 — A price is asked at the moment of sending** and only shown with unit, change, time and
  source, at most 10 minutes old. It is not on the review card and not in the extra channels, because
  both can be read or sent later. The ECB's daily rates are not current prices: only in `/asset`.
- **ADR-T31 — Extra channels follow the main one.** They get only what the main target already sent,
  so decisions and the owner's edits come first. Their posts have no `article_id`, only an
  idempotency key with channel, chat and article.
- **ADR-T32 — Translations start from the checked Persian text**, are stored in `summaries` and never
  asked twice. Refused = closed for that language. An outage stores nothing. Labels, status and
  disclaimer are fixed texts; the figures line is written by code or left out. Hashtags are symbols.
- **ADR-T33 — Translations use what is left of the AI quota.** News come first.
- **ADR-T34 — 🚨 is decided twice.** Importance when the item is scored; freshness (the source's own
  time, an undated item never), disagreement and the hourly cap just before the send. So an item
  approved late is ordinary news. Rumours and opinions can never carry it, whatever a rule says.
- **ADR-T35 — Digests repeat, they do not write.** Only headlines the channel already got, each with
  its time and status; no AI, no rumour. A digest missed by more than two hours is not sent.
- **ADR-T36 — Rules and settings can only be stricter than the safety checks.** The rule language has
  no action that publishes, raises confidence or clears a hold; a misspelled value is a config error.
  `/settings` has a fixed list with bounds (confidence never below 50) and is laid over the files at
  every run; the files stay the base.
- **ADR-T37 — Trends stay private.** "Much in the news" next to an asset's name in the channel could
  be read as a signal.
- **ADR-T38 — The dashboard only reads.** Every decision stays in the bot, behind the admin check. It
  needs a token, is published on the server's localhost only, and its failure never stops the news.
- **ADR-T39 — A quiet run is cheap.** The server runs every minute and free plans count traffic (often
  about 5 GB a month), so nothing is read or written that did not change.
