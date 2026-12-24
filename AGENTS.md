# AGENTS.md — public-bot-wanger

Orientation for AI coding assistants (and humans). This repository holds Wanger's **news-style
bots**: independent Python projects that GitHub Actions runs on a timer to collect, verify,
summarise and publish news to Telegram. One folder per bot. (The Telegram Serverless bots live in
the separate `Wanger-bot` repository.)

| Folder | Bot | Workflow | Secret prefix |
|---|---|---|---|
| `wanger-news/` | Wanger News | `.github/workflows/wanger-news.yml` | `WANGER_NEWS_` |
| `wanger-sports/` | Wanger Sports | `.github/workflows/wanger-sports.yml` | `WANGER_SPORTS_` |
| `wanger-rap-news/` | Wanger Rap News | `.github/workflows/wanger-rap-news.yml` | `WANGER_RAPNEWS_` |
| `wanger-gaming/` | Wanger Gaming News | `.github/workflows/wanger-gaming.yml` | `WANGER_GAMING_` |
| `wanger-trade/` | Wanger Trade News | `.github/workflows/wanger-trade.yml` | `WANGER_TRADE_` |
| `wanger-study/` | Wanger Study Abroad | `.github/workflows/wanger-study.yml` | `WANGER_STUDY_` |

## Rules for every bot

- Before changing a bot, read its folder's `CLAUDE.md` (and README) and follow it. Work only inside
  the folder of the bot you are working on, unless the task says otherwise.
- Bots are independent: each has its own `pyproject.toml`, config, prompts, migrations and tests,
  and no bot imports another bot's code. If a new bot needs something an existing bot has, copy it
  into the new folder; ask the owner before creating any shared package.
- One workflow per bot, named after its folder: `.github/workflows/<folder>.yml`, with `paths`
  filters on `<folder>/**` and its own workflow file, `working-directory: <folder>`,
  `cache-dependency-path: <folder>/pyproject.toml`, and `concurrency` groups prefixed `<folder>-`.
- Secrets and variables carry the bot's own prefix (`WANGER_NEWS_…`). A bot never uses another
  bot's token, database or channels.
- Every workflow's `run` job does nothing (apart from a read-only `check-sources`) until that bot's
  database secret exists (see `wanger-news.yml`), so a new or copied workflow cannot publish by
  accident.
- The repository stays public: GitHub-hosted runners are free without a monthly quota only in
  public repositories, and these bots run every few minutes.
- Tests never touch the network and never call a real AI API.

## Always-on server (Phase 7)

All bots run on one small free VM: `deploy/` (Persian guide in `deploy/README.md`). Each bot is a
`<folder>-migrate` + `<folder>` service in `deploy/docker-compose.yml` (command `serve`), with a
secrets file `/opt/wanger/env/<folder>.env` on the server (template: `deploy/env/<folder>.env.example`)
and its folder name in `deploy/bots`. The server pulls `main` every 5 minutes. GitHub Actions runs
stand by while the bot's heartbeat is fresh. `.github/workflows/deploy.yml` checks the kit.

**Shared core:** the owner approved a shared core for the news-style bots (2026-12-17); it is built in
Wanger News' Phase 8. Until then the "no shared package" rule above still holds.

## Repository hygiene rules

1. **No binary blobs.** Never commit `.whl`, `.egg`, `.so`, `.dylib` or other large non-source
   files. Install dependencies via `pip` in CI or the server instead. The `repo-hygiene.yml`
   workflow blocks them on every push and PR.
2. **No hardcoded owner/channel IDs in source (outside tests).** Use environment variables with
   the bot's secret prefix (e.g. `WANGER_NEWS_OWNER_ID`). Existing defaults must be `0` — the real
   value comes from `.env`. The `repo-hygiene.yml` workflow blocks the owner ID `5557901897` in
   non-test Python files.
3. **Keep the repo public.** GitHub-hosted runners are free without a monthly quota only in public
   repos, and these bots run every few minutes. Because it is public, never commit `.env` files,
   tokens or API keys.

## Adding a news-style bot

1. Create `wanger-<topic>/` as a self-contained Python package, with `wanger-news/` as the
   reference (`pyproject.toml`, `src/<package>/`, `tests/`, `README.md`, `CLAUDE.md`).
2. Copy `.github/workflows/wanger-news.yml` to `.github/workflows/wanger-<topic>.yml` and replace
   `wanger-news` (folder, paths, concurrency groups), `wanger_news` (package) and `WANGER_NEWS_`
   (secrets, variables) with the new bot's names. Keep the database gate.
3. The owner creates the new bot's secrets and variables and a separate cron-job.org job for its
   workflow.
4. Add the bot to the tables in `README.md` and here.
