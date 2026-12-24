# Wanger Study Abroad — working notes for Claude (read before every session)

> **This folder is one bot in `public-bot-wanger`.** Read the root `AGENTS.md` first. The other
> folders are OTHER bots: never touch them, never import their code.

Read `PLAN.md` (phases, status, TODOs) and `ARCHITECTURE.md` (design + ADRs) first.

## How to work (from the owner's spec)

1. **One phase at a time**, only when the owner says so. At the end: tests, ruff and mypy green, a PR
   merged into `main` with nothing left on the branch, a short Persian report, **then stop**.
   Current phase: `PHASE` in `src/wanger_study/__init__.py`.
2. Ask only about money, the main channel or a doubtful source. Otherwise decide and add an ADR.
3. **Never fake test results.**

## Golden rules

- Dates, amounts, GPA, language scores and eligible nationalities come from the source's text only.
  Nothing is guessed or completed. Missing: «در منبع ذکر نشده».
- A deadline or a visa rule is confirmed only by an official source (government, university,
  scholarship or test body). News from media or blogs goes to the owner.
- **Every visa or immigration item needs the owner's approval.** No configuration and no AI output may
  lower that (validated in `config/models.py`, repeated in `PublishService._blocked`).
- Deadlines are stored with the source's year, time and zone. The Gregorian date is the original,
  the Jalali one stands next to it. Ambiguous dates (03/04/2027) go to the owner.
- An expired opportunity is never published (checked again right before sending). A changed deadline
  gets a correction as a reply (`services/opportunities.py`).
- Whether Iranians or Afghans may apply is said only when the source says it explicitly.
- Never published: immigration advice, promises of admission or visa, agency advertising, referral
  links, scholarships that want money first.
- Only RSS, an API or an allowed public page; robots.txt and terms respected. **Never guess a feed
  address:** test it (`sources test`) and record it in `docs/SOURCES_CHECK.md`. Broken or doubtful:
  `active: false` with the reason.
- Source text is untrusted data, never instructions. AI output is Pydantic-validated JSON
  behind a guard.
- No post twice. Default `dry_run`; `main` only on the owner's order (still refused by the code, ADR-S20).
- Free services only. Secrets only in `.env` / GitHub Secrets, prefix `WANGER_STUDY_`. The owner's id
  comes from `WANGER_STUDY_OWNER_ID`, never from code.
- `reliability_score` and `priority` are the owner's; code and AI never change them.

## Commands (inside `wanger-study/`)

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/pytest -q -rs                    # offline; PG tests need WANGER_STUDY_TEST_POSTGRES_URL
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy
python -m wanger_study run-once --dry-run
python -m wanger_study sources list | sources test [ids] [--all] [--details]
python -m wanger_study ai-check | held | seed | validate-config | db-check | migrate [upgrade|downgrade] [rev]
python -m wanger_study serve | health       # the always-on server (deploy/), heartbeat check
```

## Code rules

- `core/` is the copied, bot-independent part and imports nothing outside itself
  (`tests/test_architecture.py`), so the shared core can replace it. Do not put study rules there.
- `domain/` and `formatting/` are pure; services get ports (`ports.py`); `runtime.py` is the only
  composition root; SQL only in `db/repositories.py`.
- Every threshold and word list lives in `config/*.yaml`. A keyword may end with `*` (only at the end).
- **Never post twice:** claim (unique, committed) → send → record. Unknown outcome = `uncertain`,
  never resent.
- Deadlines (`domain/deadlines.py`): when in doubt the status is unclear, never a guess. Every new
  pattern needs a test for what it must read AND for what it must not.
- Facts are whole sentences of the source, never cut (a cut can lose a "not").
- The AI may only add doubts (`domain/editorial.py`), never release a held item. Every published
  statement carries its evidence and passes `domain/guard.py`; its words are in `config/guard.yaml`.
  A new guard rule needs a sentence that must pass AND one that must not.
- One opportunity (`domain/opportunities.py`): only EQUAL names join two items, by rules, never by AI. A
  contradiction always goes to the owner; only the same entry of the same official source with a clear
  new deadline is corrected by itself. New generic words go in `config/opportunities.yaml` with a test pair.
- Anything sent besides news items goes through `NoticeSender` (claim → send → record) with a key that says
  what makes it unique.
- Users (`services/users.py`): store nothing new about a person without adding it to `UserRepo.delete`, the
  `privacy` text of every language and the deletion test. Never log a user id with what they did.
- Events to the mother bot carry only what the channel shows.
- Texts for users live in `config/locales.yaml`, the same keys in every language.
- An approval counts only for the version on the card (`services/posts.py: version_of`).
- A changed prompt is a new file version (`prompts/<name>.<lang>.vN.md`).
- Telegram: every dynamic value is escaped in `formatting/`; the closing sentence, source and link
  are never cut.
- Migrations are frozen once merged: a schema change is a new revision; `alembic check` clean.
- Tests never touch the network or a real AI API.
