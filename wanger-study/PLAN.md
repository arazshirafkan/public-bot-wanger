# Wanger Study Abroad — PLAN

**One phase at a time, only on the owner's order; at the end of each, a report and a stop.**

| Phase | Scope | Status |
|---|---|---|
| 1 | Skeleton, database, tested sources, normalization, classification, deadlines by rules, dedup, the **test** channel, CLI, workflow with the database gate, deploy files (profile off), tests | ✅ built (2026-12-24), waiting for the owner's review |
| 2 | Gemini free tier with a daily budget, Persian summary, guard for numbers, dates and conditions, review cards and the owner's panel | ⏳ |
| 3 | One opportunity from several items, several sources, contradictions, changed deadlines, correction posts | ⏳ |
| 4 | Deadline calendar, reminders 30, 7 and 1 days before in the channel, weekly report | ⏳ |
| 5 | Users in private chat: search by country, level and field, saved opportunities, personal reminders, full deletion of a user's data; mandatory membership (at most 10 channels, managed only by the owner in private) and broadcast | ⏳ |
| 6 | More languages, the mother bot, the shared core if it is ready | ⏳ |

## Phase 1 — what is built

- **Config:** 32 sources (9 active), 8 countries, 5 levels, 9 fields, 5 categories.
- **Database:** Alembic `0001`: `taxonomy_terms`, `sources`, `source_health`, `channels`, `articles`,
  `deadlines`, `published_posts`, `processing_jobs`, `system_logs`, `settings`.
- **Deadlines:** several in one text, no year, time zones, ambiguous dates, expired ones, rolling
  admission; month names in English, German, Italian, Dutch, Turkish and Persian.
- **Publishing:** `dry_run` / `test`; `main` refused. `held` lists the owner's queue.
- **Server kit:** `serve`, `health`, heartbeat, standby of scheduled runs; behind an off profile.

## Known limits of Phase 1

- **Few posts.** Official feeds mostly carry other news. When the sources were checked on 2026-12-24,
  one of 220 items could have been published and six were for the owner.
- **No active official source for the Netherlands, Türkiye, Australia and the language tests:** no feed,
  or refused (`docs/SOURCES_CHECK.md`). DAAD is unavailable since an incident on 17 December 2026.
- Only the feed's text is read, not the page: «در منبع ذکر نشده» means "not in the feed".
- Headlines and quotes are in the source's language until Phase 2.
- `held` items cannot be approved yet, and a changed deadline is recorded but not corrected in public.
- An institution's news gets the institution's country (ADR-S11): a German university's scholarship for a
  stay in a third country would be shown under Germany.
- The rules read words, not meaning: some items are held or dropped without need, and an unforeseen
  wording can slip through. That is why Phase 1 posts to the test channel only.

## TODO

- Phase 2: AI provider, versioned prompts, daily budget; the guard compares numbers, dates and conditions
  with the source; cards; approval of held items (their deadline is checked again).
- Phase 3: use `deadlines.superseded_at` and "correction due" for the reply; `owner_group` = one source.
- Next sources: DAAD when it is back; public pages or APIs for NL, TR, AU and the tests (transport
  `page`: terms and robots.txt first).
- When the shared core is in `main`, replace `core/`.

## Dedup thresholds

Chosen with `tests/fixtures/dedup_pairs.yaml`: title ratio 92, token Jaccard 0.8, the same numbers, no
opposite direction (opens/closes), no replaced word.

## Waiting for the owner

- Confirm `reliability_score`, `priority` and `owner_group` in `config/sources.yaml`.
- Doubtful sources: Duolingo English Test and LSAC (terms), DAAD (after the incident).
