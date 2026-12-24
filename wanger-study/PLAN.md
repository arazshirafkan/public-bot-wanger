# Wanger Study Abroad — PLAN

**One phase at a time, only on the owner's order; at the end of each, a report and a stop.**

| Phase | Scope | Status |
|---|---|---|
| 1 | Skeleton, database, tested sources, normalization, classification, deadlines by rules, dedup, the **test** channel, CLI, workflow with the database gate, deploy files (profile off), tests | ✅ built (2026-12-24) |
| 2 | Gemini free tier with a daily budget, Persian summary, guard for numbers, dates and conditions, review cards and the owner's panel | ✅ built (2026-12-24) |
| 3 | One opportunity from several items, several sources, contradictions, changed deadlines, correction posts | ✅ built (2026-12-24) |
| 4 | Deadline calendar, reminders 30, 7 and 1 days before in the channel, weekly report | ✅ built (2026-12-24) |
| 5 | Users in private chat: search by country, level and field, saved opportunities, personal reminders, full deletion of a user's data; mandatory membership (at most 10 channels, managed only by the owner in private) and broadcast | ✅ built (2026-12-24) |
| 6 | More languages, the mother bot, the shared core if it is ready | ✅ built (2026-12-24), except the shared core: not ready, see below |

## Phase 1 — what is built

- **Config:** 32 sources (11 active), 8 countries, 5 levels, 9 fields, 5 categories.
- **Database:** Alembic `0001`: `taxonomy_terms`, `sources`, `source_health`, `channels`, `articles`,
  `deadlines`, `published_posts`, `processing_jobs`, `system_logs`, `settings`.
- **Deadlines:** several in one text, no year, time zones, ambiguous dates, expired ones, rolling
  admission; month names in English, German, Italian, Dutch, Turkish and Persian.
- **Publishing:** `dry_run` / `test`; `main` refused. `held` lists the owner's queue.
- **Server kit:** `serve`, `health`, heartbeat, standby of scheduled runs; behind an off profile.

## Phase 2 — what is built

- **AI:** Gemini over REST, prompts `summarize`, `rewrite`, `verify` (v1), at most 200 calls a day spread
  over the day; every call in `ai_runs`. Without a key the bot works as in Phase 1.
- **Guard:** numbers, units, dates, times, test scores, negations and limits, nationalities, names, promises.
- **Owner:** cards (approve, publish now, edit, reject), `/panel` and commands, pause and resume.
- **Database:** Alembic `0002`: `ai_runs`, `summaries`, `review_requests`, `telegram_updates`.

## Phase 3 — what is built

- **One opportunity:** `opportunities` and `articles.opportunity_id`, matched by name, kind, year, country and level.
- **Several sources:** official replaces or confirms a report; «تأییدشده» when an official source states the
  same dates; contradictions reach the owner with what each source says.
- **Corrections:** short posts written by the bot, in reply to the post they correct; one per change.
- **Database:** Alembic `0003`: `opportunities`, reply and revision columns.

## Phase 4 — what is built

- **Reminders** 30, 7 and 1 days before, in reply to the post, between 9:00 and 22:00 Tehran time.
- **Calendar** every Saturday and **weekly report** every Friday in the channel; numbers for the owner in
  private. Admin commands `/calendar` and `/report`.
- **Database:** Alembic `0004`: `notices`.

## Phase 5 — what is built

- **Private chat for everyone:** search by country, level and field (buttons or words), saved opportunities,
  reminders 30, 7 and 1 days before (each can be switched off), a message when a saved deadline changes.
- **Privacy:** no name, username or message text is kept; `/privacy` and `/delete` work without membership.
- **Owner:** `/channels`, `/addchannel`, `/removechannel` (at most 10), `/broadcast` (with confirmation), `/users`.
- **Server:** `serve` answers at once (long polling); without it, messages are read at the next run.
- **Database:** Alembic `0005`: `users`, `saved_calls`, `required_channels`, `broadcasts`, `broadcast_deliveries`.

## Phase 6 — what is built

- **Languages:** the private chat in Persian, English and Arabic: the language of the user's app first, then
  `/language`. One more language is one more block in `config/locales.yaml`. The channel stays Persian.
- **Mother bot:** what the channel shows, as signed one-way HTTPS events (`core/mother.py`,
  `services/mother.py`). Off until `WANGER_STUDY_MOTHER_URL` and `WANGER_STUDY_MOTHER_SECRET` are set.
- **Shared core: not moved, because it is not ready.** `main` has no shared package (checked 2026-12-24).
  `core/` stays a folder that imports nothing of this bot, so it can be replaced when the owner orders it.

## Known limits of Phase 6

- Readers of English and Arabic see funding and conditions in the source's own language: nothing is translated.
- Arabic search words are not configured; Arabic users have the buttons, or type in English.
- The mother bot does not exist yet: the events were tested only against a fake receiver.
- The English and Arabic texts were not checked by a native speaker.

## Known limits of Phase 5

- **Without the always-on server a user waits up to about 30 minutes for every tap.** Do not advertise the
  private chat before the server runs.
- Search covers what is on the channel (`published`), so it grows with the posts.
- A broadcast is copied from the owner's chat: deleting that message before the end stops it from arriving.

## Known limits of Phase 4

- A reminder is due on one day (two for 30 and 7). If no run happens in that time, it is not made up for.
- A deadline that changed while the item was no longer in the feed is not known: the reminder repeats what the
  source last said, and says so with its closing sentence.

## Known limits of Phase 3

- Matching reads headlines only. A call without a name of its own ("Applications are open") or with a
  translated name is not joined to others; it is then a second card or post, never a wrong merge.
- An item is re-read only while it stays in the feed: a change made later on the page is not seen.
- Few official sources overlap today, so contradictions will be rare until more sources are active.

## Known limits of Phase 2

- **Not yet run with a real Gemini key or a real bot:** the tests use fakes. `ai-check` and the first days in
  the test channel are the real test of the prompts and of how often the guard stops a correct text.
- The guard compares words and numbers, not meaning; the second AI look and the owner cover the rest.
  Persian wording it does not know only costs a card.
- Taps are read at the next run (up to about 30 minutes). An unanswered card expires after 7 days.
- Cards and the panel need `PUBLISH_MODE=test`; a dry run neither sends nor decides anything.

## Known limits of Phase 1

- **Few posts.** Official feeds mostly carry other news. When the sources were checked on 2026-12-24,
  7 of 285 items could have been published (six of them from LSAC, mostly old) and 11 were for the owner.
- **No active official source for the Netherlands, Türkiye, Australia, IELTS, TOEFL, PTE and GRE:** no feed,
  or refused (`docs/SOURCES_CHECK.md`). DAAD is unavailable since an incident on 17 December 2026.
- Only the feed's text is read, not the page: «در منبع ذکر نشده» means "not in the feed".
- An institution's news gets the institution's country (ADR-S11): a German university's scholarship for a
  stay in a third country would be shown under Germany.
- The rules read words, not meaning: some items are held or dropped without need, and an unforeseen
  wording can slip through. That is why the bot posts to the test channel only.

## TODO

- Main channel: opens on the owner's order; then a checked Persian text becomes mandatory (ADR-S20).
- Next sources: DAAD when it is back; public pages or APIs for NL, TR, AU and the tests (transport
  `page`: terms and robots.txt first).
- When the shared core is in `main`, replace `core/`.

## Dedup thresholds

Chosen with `tests/fixtures/dedup_pairs.yaml`: title ratio 92, token Jaccard 0.8, the same numbers, no
opposite direction (opens/closes), no replaced word.

## Waiting for the owner

- Confirm `reliability_score`, `priority` and `owner_group` in `config/sources.yaml`.
- Doubtful source: DAAD (after the incident).
