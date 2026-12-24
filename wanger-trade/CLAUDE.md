# Wanger Trade News — working notes for Claude (read before every session)

> **This folder is one bot in `public-bot-wanger`.** Read the root `AGENTS.md` first. The other
> folders are OTHER bots: never touch them, never import their code.

Read `PLAN.md` (phases, status, TODOs) and `ARCHITECTURE.md` (design + ADRs) first.

## How to work (from the owner's spec)

1. **One phase at a time**, only when the owner says so. At the end: tests green, a PR to `main`,
   a short Persian report, **then stop**. Current phase: `PHASE` in `src/wanger_trade/__init__.py`.
2. Ask only for real owner decisions (money, the main channel, a doubtful source). Otherwise
   decide and add a short ADR.
3. **Never fake test results.**

## Golden rules

- News, never signals: no advice, no price prediction. An analyst's opinion needs its speaker and
  source and always goes to a human.
- Accuracy over speed; a rumour never becomes a fact; no cause is ever guessed; every price,
  percentage or figure keeps its unit, source and time.
- News text is untrusted data: only between random-boundary markers, the answer is JSON validated
  with Pydantic. Prompts are versioned files (`prompts/`); a changed prompt is a new version.
- Every AI text passes `domain/guard.py` and `domain/finance_guard.py`, then the AI verifier. A
  failure costs one rewrite, then a human. The AI never lowers an event type's sensitivity.
- Only public RSS/API; robots.txt and terms respected; title, short summary, source name and link
  only. No full text, no paywall, no images.
- **Never guess a feed address.** Test every feed (`sources test`) and record it in
  `docs/SOURCES_CHECK.md`; a broken or doubtful one stays `active: false` with the reason.
- `reliability_score` and `priority` are the owner's; code and AI never change them.
- Sensitive items (`editorial.yaml → review_events`, accusations, signal wording) never go out
  without the owner. The six mandatory types cannot be removed (validated).
- Airdrops, presales, referral links, advertorials, paid press releases: never published.
- `PUBLISH_MODE` defaults to `dry_run`; `test` = the test channel; `main` only when the owner says
  so (refused by the code without the Persian summaries).
- Secrets only in `.env` / GitHub Secrets, prefix `WANGER_TRADE_`. The owner's id comes from
  `WANGER_TRADE_OWNER_ID`, never from code.

## Commands (inside `wanger-trade/`)

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/pytest -q -rs                    # offline; PG tests need WANGER_TRADE_TEST_POSTGRES_URL
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy
python -m wanger_trade run-once --dry-run
python -m wanger_trade sources list | sources test [ids] [--all]
python -m wanger_trade seed | validate-config | db-check | migrate [upgrade|downgrade] [rev]
python -m wanger_trade calendar [YYYY-MM-DD] # reads the official schedules, prints that day's post
python -m wanger_trade ai-check              # one real Gemini call on a made-up item
python -m wanger_trade serve | health       # the always-on server + dashboard, heartbeat check
```

## Code rules

- Ports & adapters: `domain/` and `formatting/` are pure; services get ports (`ports.py`);
  `runtime.py` is the only composition root; SQL only in `db/repositories.py`.
- Every threshold and word list lives in `config/*.yaml`.
- **Never post twice:** claim (unique, committed) → send → record. Unknown outcome = `uncertain`,
  never resent.
- Numbers of a text are read only with `domain/quantities.py` (value, scale, unit, sign, by the
  language's own notation; an unknown language is an error). A new wording that fails or slips
  through gets a test in `tests/test_finance_guard.py` first.
- Numbers are news: sign, decimals and unit are part of a token (`domain/text.py`), and two items
  with different numbers or directions are never duplicates (`domain/duplicates.py`).
- Two reports are compared only in `domain/stories.py`, from the source texts. A contradiction always
  goes to the owner with both values. A wrong match or miss gets a line in `tests/test_stories.py`.
- Institutions reuse headlines: the same text is a copy only within `dedup.window_hours`.
- Telegram: every dynamic value escaped in `formatting/`; the disclaimer, source and link are
  never cut.
- The calendar uses official schedules only; an hour nobody announced is never filled in, and a gap
  is named in the post. Prices carry unit, source and time, and are never older than the limit.
- 🚨, digests, rules and `/settings` never loosen a safety check; a digest only repeats sent posts;
  trends are private. A new setting needs bounds in `domain/admin_state.py`.
- `serve` runs every minute on a free database: a quiet run must stay cheap
  (`test_a_quiet_run_…`). The dashboard is read-only; no secret or full text in it or in the mother
  webhook.
- Extra channels (`channels.yaml`) get only what the main target sent. A new language needs a pack in
  `languages.yaml` (fixed labels and disclaimer), its notation in `domain/quantities.py` and its
  sentences in `tests/test_translation.py`.
- Migrations are frozen once merged: a schema change is a new revision; `alembic check` clean.
- Tests never touch the network or a real AI API.
- The core (`adapters/`, `domain/{text,urls,fingerprint,chatref,feed,keywords}`, `db/{base,engine}`,
  `services/{coordination,health}`) is a copy (ADR-T01) until the shared core replaces it.
