# Wanger Sports — working notes for Claude (read before every session)

> **This folder is one bot in `public-bot-wanger`, the repository of Wanger's news-style Python
> bots.** Read the repository root's `AGENTS.md` for the rules shared by all bots. The other
> folders are OTHER bots, each with its own workflow, secrets, database and channels: never
> touch them, never import their code.

Read `PLAN.md` (phases, status, TODOs) and `ARCHITECTURE.md` (design + ADRs) first.

## How to work (from the owner's spec)

1. Inspect first, then code. Never delete or rewrite existing projects.
2. **One phase at a time.** At the end of a phase: report (spec B9), then **stop and wait**.
   Current phase: `PHASE` in `src/wanger_sports/__init__.py`.
3. Ask only when a decision is really the owner's (sources, money, opening the main channel).
   Otherwise decide and record an ADR in `ARCHITECTURE.md`.
4. A feature too big for the phase gets its interface (`ports.py`) and a place in `PLAN.md`.
5. **Never fake test results.** Report only what was actually run, with the real output.

## Golden rules

- Everything free: GitHub Actions + a free managed PostgreSQL; Gemini free tier (Phase 2).
- Secrets only in `.env` / GitHub Secrets, every name prefixed `WANGER_SPORTS_`. The owner is
  `WANGER_SPORTS_OWNER_ID` (env, never hard-coded). Nothing secret in code or logs.
- Only public RSS/API sources; robots.txt and terms respected; never the full text — title, short
  summary, source name and link. No images (only `image_url` stored); never generate one.
- Never invent a feed URL. A failing feed is reported and set `active: false` with a reason.
- `reliability_score` is set by a human in `config/sources.yaml`; code never changes it.
- Default `PUBLISH_MODE=dry_run`; `test` = the test channel; `main` only with the AI active (the
  owner switches it). Never a post without a Persian text in the main channel.
- Phase 2 AI rules: a feed item reaches the main channel only with a guard-checked or
  human-approved Persian summary. All AI goes through `AIProvider` (`ai/provider.py`); prompts are
  versioned files in `prompts/` (a changed prompt = a new version file); article text is data
  between random-boundary markers; answers are Pydantic-validated JSON; every call is an
  `ai_runs` row. Guard failures go to a human, never to auto-publish. Safety reasons (guard,
  insufficient, C9 sensitive, confidence < 50) win over the publish mode (`domain/editorial.py`).
  Transfer levels are only lowered (`domain/transfer.py`). Only a human verifies a Persian name.
  Tests use `tests/fake_ai.py`; never a real AI API in tests.
- Review taps and admin commands: only ids in `admin_id_set`; strangers get no answer.

## Commands (inside `wanger-sports/`)

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/pytest -q -rs                    # offline; PG tests need WANGER_SPORTS_TEST_POSTGRES_URL
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy
python -m wanger_sports run-once --dry-run # fetch + process, show posts, send nothing
python -m wanger_sports sources list | sources test [ids] [--all]
python -m wanger_sports seed | validate-config | db-check | ai-check | data-check | migrate [upgrade|downgrade] [rev]
python -m wanger_sports serve | health      # Phase 7: always-on server (deploy/), heartbeat check
```

## Code rules

- Ports & adapters: `domain/` and `formatting/` are pure; services get ports (`ports.py`);
  `runtime.py` is the only composition root; SQL only in `db/repositories.py`.
- Every threshold lives in `config/pipeline.yaml` (defaults in `config/models.py`).
- **Never post twice:** claim (unique idempotency key + unique (article, channel), committed) →
  send → record. Unknown outcome = `uncertain`, never resent. `RETURNING`, never `rowcount`.
- Telegram: `parse_mode=HTML`, every dynamic value escaped in `formatting/`.
- Migrations are frozen once written: a schema change is a new revision; `alembic check` clean.
- Tests never touch the network or a real AI API.
- The core (`adapters/`, `domain/{text,urls,fingerprint,chatref,feed,keywords}`, `db/{base,engine}`,
  `services/health`) is a copy of Wanger News' core (ADR-001). Fix a core bug in both bots until
  the shared core (Wanger News Phase 8) replaces the copies.
