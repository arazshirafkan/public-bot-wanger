# Wanger Trade News — ARCHITECTURE

```
feeds → fetch (SSRF guard, robots, 304) → parse → normalize → classify → screen → dedup → articles
articles(new) → queue → publish: claim → send → record → Telegram test channel
```

All state is in PostgreSQL; a run is stateless and holds a lease lock, so it may be started by
GitHub's schedule, cron-job.org, a person or `serve`.

| Layer | Contents |
|---|---|
| `domain/`, `formatting/` | pure rules: text, URLs, markets, screening, duplicates, freshness, the post |
| `services/` | ingest, dedup, queue, publish, coordination (lock), health, server heartbeat |
| `adapters/` | HTTP, feeds, Telegram |
| `db/` | tables, repositories (the only SQL), engine |
| `runtime.py`, `cli.py`, `serve.py` | composition root and entrypoints |

Article statuses: `baseline`, `stale`, `throttled`, `duplicate`, `rejected`, `held`, `new`, `queued`,
`published`, `previewed`, `uncertain`, `failed`, `expired`.

Future ports (added to `ports.py` when built): AIProvider (Phase 2), EventMatcher (Phase 3),
MarketDataProvider and calendar (Phase 4). A failing data API must never stop the news.

## Decisions

- **ADR-T01 — Base.** Copied from Wanger Sports' own Phase 1 state (commit 60cd053), not from its
  current state, so no later-phase or sports code came along. No imports between bots; no shared
  package until the shared core is in `main`.
- **ADR-T02 — Screening already in Phase 1.** The rules "sensitive news waits for the owner" and
  "advertising is never published" also hold for the test channel, so `held` and `rejected` exist
  from the start. The cards come with the AI in Phase 2.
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
  minimal server is here; the dashboard is Phase 5 (port 8084 is only reserved).
- **ADR-T09 — The disclaimer is fixed text** and is never cut: only the headline is shortened.
- **ADR-T10 — Small moves are not news.** `price_move` needs the market's percentage from
  `markets.yaml`, or a word such as "record high". Official institutions are exempt.
- **ADR-T11 — Status line.** Official institutions: «رسمی»; everyone else: «گزارش اولیه». «تأییدشده»
  needs independent sources (Phase 3).
