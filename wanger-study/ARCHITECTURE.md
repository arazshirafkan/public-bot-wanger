# Wanger Study Abroad — ARCHITECTURE

```
feeds → fetch (SSRF guard, robots, 304) → parse → normalize → classify → read deadlines → screen → dedup → articles
articles(new, held) → queue → AI: summarize → guard → verify → (one rewrite) → queued | held
held → card to the owner → approve | publish now | edit | reject (read by getUpdates at the next run)
articles(queued) → publish: gate (approval, expiry) → claim → send → record → Telegram test channel
published + open deadlines → reminders, calendar, weekly report (notices: claim → send → record)
```

All state is in PostgreSQL; a run is stateless and holds a lease lock, so it may be started by GitHub's
schedule, cron-job.org, a person or `serve`.

| Layer | Contents |
|---|---|
| `core/` | copied and bot-independent: HTTP, robots, feeds, Gemini, prompts, daily quota, Telegram client, mother bot webhook, text, URLs, fingerprints, DB engine, heartbeat |
| `domain/`, `formatting/` | pure study rules: categories, countries, deadlines, Jalali, facts, screening, duplicates, the Persian draft, the guard, the post, the card |
| `ai/` | the answers each AI operation must give |
| `services/` | inbox, commands, ingest, dedup, queue, AI stage, review, posts, publish, coordination (lock), health, server heartbeat |
| `db/` | tables, repositories (the only SQL) |
| `runtime.py`, `cli.py`, `serve.py` | composition root and entrypoints |

Article statuses: `baseline`, `stale`, `throttled`, `duplicate`, `rejected`, `held`, `expired`, `new`,
`ai_pending`, `queued`, `published`, `previewed`, `uncertain`, `failed`, `skipped`.

`deadlines` keeps every deadline as the source states it: verbatim words, the sentence, year/month/day,
time, zone as written, offset, and the exact UTC moment when all of that is clear. A replaced deadline
stays with `superseded_at`: the correction shows what the old post said.

## Decisions

- **ADR-S01 — A separable core.** Copied from Wanger Trade's Phase 1 state (commit c0e2fa8). What every
  news bot needs lives in `core/` and imports nothing of this bot (tested), so the shared core can
  replace the folder. No shared package now, no imports between bots.
- **ADR-S02 — Unofficial news always waits.** The owner's rule covers deadlines and visa rules; nearly
  every opportunity has a deadline, so every media/blog item is held. A relayed call is not the
  institution's own word either: `own_names` (FU Berlin) holds what does not name the institution.
- **ADR-S03 — `serve` without a dashboard.** The deploy kit needs `serve`/`health`. A run every 15
  minutes is enough: deadlines do not change by the minute. Port 8085 is only reserved.
- **ADR-S04 — RSS/Atom only in Phase 1.** `api` and `page` exist as names and are refused by the
  configuration until built. Consequence: no official source yet for the Netherlands, Türkiye,
  Australia and most tests, because none of them offers a usable feed (`docs/SOURCES_CHECK.md`).
  Duolingo and LSAC are on by the owner's decision; `title_names` keeps their other blog posts out.
- **ADR-S05 — Deadlines are read by rules, conservatively.** The nearest cue before a date gives it its
  role. No year, no day, two readings, a two-digit year, an impossible or a Jalali date: unclear, so
  the owner decides. `03.04.2027` counts as ambiguous too, even from a German source.
- **ADR-S06 — Open means surely open.** Without a stated time or zone, a deadline counts as open only
  while it is open in the earliest time zone. A post may be missed on the last day; an expired one is
  never sent. Checked when the item arrives and again right before sending.
- **ADR-S07 — Facts are quoted, not summarised.** Without AI, a rephrased condition could lose a "not".
  Funding and conditions are whole sentences of the feed (at most 260 characters), sentences about
  Iranians or Afghans first. The feed's own summary is shown only when the licence allows it (`excerpt`).
- **ADR-S08 — A changed deadline.** The same entry with a new deadline, or the same headline (dates
  aside) with another one, is held. If the old one is already posted, the change is logged and marked
  corrected in reply (ADR-S23).
- **ADR-S09 — Visa words anywhere.** Not only visa news: a scholarship whose text mentions a visa is
  held as well. It costs some false holds. The rule is checked in the configuration (the category must
  exist, come first and need approval), at screening and at the last gate.
- **ADR-S10 — Upfront fees.** A scholarship text that asks for a processing, registration or application
  fee is rejected, even from an official source. "No application fee" is recognised.
- **ADR-S11 — An institution's country is its news' country.** Other sources must name the country
  themselves; "students from Turkey" is an origin, not a destination.
- **ADR-S12 — Doubtful sources stay off.** Terms that forbid reuse, or that could not be read or found:
  `active: false` with the reason, even if the feed works.
- **ADR-S13 — Status line.** Phase 1 posts are «رسمی». «گزارش اولیه» is for what the owner approves
  (Phase 2), «تأییدشده» for a report an official source confirms (Phase 3).
- **ADR-S14 — Age limit of 72 hours, duplicate window of 30 days.** Calls stay valid for weeks and are
  repeated for weeks, unlike market or sports news.
- **ADR-S15 — Every statement carries its evidence.** The AI returns no free text: title, summary, funding
  and conditions each name the source's words. The guard needs those words in the source, one after
  another, and then checks against the whole sentences around them, so a cut cannot hide a "not".
- **ADR-S16 — The AI may only add doubts.** Its flags (visa, doubtful, too thin) and a failed guard hold an
  item; nothing it answers releases one. It never writes the deadline, country, status, source or link.
  Funding or conditions the rules found but the AI left out read «در منبع آمده است؛ لینک را ببینید».
- **ADR-S17 — One waiting state.** `held` is everything that waits for the owner; held items get a Persian
  text too, so the card shows the exact post.
- **ADR-S18 — Approval is for one version.** The card's buttons carry the text's id and a hash of the
  deadline. A new text or deadline voids them. Approval skips the hold rules, never the expiry check.
  The owner's own text is compared with the source too; the result is shown, not enforced.
- **ADR-S19 — A daily cap below the free quota.** Counted in `ai_runs`, spread over Google's quota day,
  lowered when a 429 names a smaller limit. Used up or down: items wait, nothing is lost.
- **ADR-S20 — The main channel stays refused by the code.** Phase 2 has not seen real traffic yet. Opening
  it is the owner's order and a code change; from then on a checked Persian text is required.
- **ADR-S21 — A stranger's message is not kept.** Since Phase 5 the few fields an answer needs are stored until
  the answer is given, then emptied; a name never is.
- **ADR-S22 — Opportunities are matched by rules, and only by equal names.** The name is the headline without
  generic words, dates, countries and levels. Kind, year, country and level must not contradict, and deadlines
  more than 150 days apart are two rounds. A name that merely contains the other is a hint for the owner when
  the deadlines are equal. A missed match costs a card; a wrong one would hide news or correct the wrong post.
- **ADR-S23 — What is corrected without the owner.** Only this: the same entry of the same official source
  states a new, clear deadline, nothing else in it needs the owner, and the post is out. Everything else
  (another entry, another source, visa news, an unclear date) waits. The text is the bot's own (before, now,
  source), without an AI. It is sent even when the new deadline has passed: it offers nothing, it takes back a
  wrong date.
- **ADR-S24 — A correction is a revision.** `published_posts` is unique per (article, channel, revision), so the
  protection against double posts covers corrections too. "Before" is what was stated when the post was
  claimed. A refused correction leaves its item published.
- **ADR-S25 — «تأییدشده» is computed when the post is made,** from what official sources of the same
  opportunity state then. A confirmed report still waits for the owner: only its dates are confirmed.
- **ADR-S26 — Reminders speak only of what is on the channel** (`services/calls.py`): one item per opportunity,
  the corrected one if there is a correction, nothing while a changed date waits for the owner. The key holds the
  date, so a changed deadline gets its own reminders. Late by more than a day: not sent, because "30 days left"
  would be wrong.
- **ADR-S27 — The weekly report has two readers.** The channel gets the week's opportunities, the owner gets the
  bot's numbers in private. An empty calendar or report is not sent.
- **ADR-S28 — Buttons carry their state.** Country, level, field and page are in the button's data, so what a user
  looks for is not stored. The search reads only `config/*.yaml` words; no AI sees a user's text.
- **ADR-S29 — One reader of Telegram.** `getUpdates` allows one. The server's loop holds the lease `inbox` and answers
  users at any time; what admins decide also needs the run lock, because it changes items a run may be using. A run
  that finds the lease taken processes only stored admin updates.
- **ADR-S30 — Membership fails open per channel.** If the bot cannot see a channel's members, that channel is not
  demanded and `/channels` says so. Reading and deleting one's own data never needs a membership.
- **ADR-S31 — A saved opportunity, not a saved post.** The key is the opportunity, so a correction or an official
  confirmation takes over, and its new deadline is told once.
- **ADR-S32 — A broadcast fixes its recipients at the confirmation** and claims each person before the copy: an unknown
  outcome is counted as not arrived and never repeated.
- **ADR-S33 — Other languages quote, they do not translate.** The guard checks Persian texts only, so a translation
  would be unchecked. Names, dates and status are localised; the rest is the source's own sentence.
- **ADR-S34 — Events to the mother bot are at least once.** The cursor moves after a 2xx only; every event has a
  stable `id`. Only what the channel shows is sent, never a held item or anything about users. Both settings or
  neither; the address is treated as a secret.
- **ADR-S35 — The shared core is not used yet.** It is not in `main`; building one is a separate job of the owner.
