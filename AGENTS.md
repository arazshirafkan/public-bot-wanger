# AGENTS.md — public-bot-wanger

Orientation for AI coding assistants (and humans). This repository holds Wanger's **news-style
bots**: independent Python projects that GitHub Actions runs on a timer to collect, verify,
summarise and publish news to Telegram. One folder per bot. (The Telegram Serverless bots live in
the separate `Wanger-bot` repository.)

| Folder | Bot | Workflow | Secret prefix |
|---|---|---|---|
| `wanger-news/` | Wanger News | `.github/workflows/wanger-news.yml` | `WANGER_NEWS_` |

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

## Branches (every bot)

What publishes is always `main`: the workflows run on `main` (the cron-job.org jobs start them there).

1. **Start every change from the latest `origin/main`.** Continuing an older branch or session? First
   `git pull --no-rebase origin main` into it and run the tests.
2. **A branch never publishes.** Don't start a bot's `run` job on another branch, and never point a
   cron-job.org job at one.
3. **A finished branch goes to `main` through a pull request at once.** Work never stays only on a branch
   (the owner merges, with a merge commit).

## Adding a news-style bot

1. Create `wanger-<topic>/` as a self-contained Python package, with `wanger-news/` as the
   reference (`pyproject.toml`, `src/<package>/`, `tests/`, `README.md`, `CLAUDE.md`).
2. Copy `.github/workflows/wanger-news.yml` to `.github/workflows/wanger-<topic>.yml` and replace
   `wanger-news` (folder, paths, concurrency groups), `wanger_news` (package) and `WANGER_NEWS_`
   (secrets, variables) with the new bot's names. Keep the database gate.
3. The owner creates the new bot's secrets and variables and a separate cron-job.org job for its
   workflow.
4. Add the bot to the tables in `README.md` and here.
