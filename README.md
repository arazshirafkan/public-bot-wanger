# Wanger Public Bots

This repository contains Wanger's public news bots: Python services run by GitHub Actions to collect news, summarize and fact-check it with AI, and publish it to Telegram channels. **Each bot has its own directory.** Telegram Serverless bots live separately in [Wanger-bot](https://github.com/arazshirafkan/Wanger-bot).

> This repository must remain **public**: GitHub Actions provides an unlimited monthly allowance for public repositories, and these bots run every few minutes.

| Directory | Bot | Workflow | Secret prefix |
|---|---|---|---|
| [`wanger-news/`](wanger-news/) | Wanger News: news collection, verification, and publishing | `wanger-news.yml` | `WANGER_NEWS_` |
| [`wanger-sports/`](wanger-sports/) | Wanger Sports: multi-sport news (Phase 7) | `wanger-sports.yml` | `WANGER_SPORTS_` |
| [`wanger-rap-news/`](wanger-rap-news/) | Wanger Rap News: Persian rap and hip-hop news from source channels (Phase 1) | `wanger-rap-news.yml` | `WANGER_RAPNEWS_` |
| [`wanger-gaming/`](wanger-gaming/) | Wanger Gaming News: gaming news, with a separate channel for each language (Phase 5) | `wanger-gaming.yml` | `WANGER_GAMING_` |
| [`wanger-trade/`](wanger-trade/) | Wanger Trade News: financial-market and crypto news (Phase 5) | `wanger-trade.yml` | `WANGER_TRADE_` |
| [`wanger-study/`](wanger-study/) | Wanger Study Abroad: scholarships, admissions, student visas, and exams (Phase 6) | `wanger-study.yml` | `WANGER_STUDY_` |

## Always-on server

All bots in this repository run on one free server ([`deploy/`](deploy/); see [`deploy/README.md`](deploy/README.md) for deployment instructions). Each bot continuously polls Telegram on the server and responds within seconds. GitHub Actions and cron-job.org act as fallbacks and do no work while the server is healthy. The server pulls the latest `main` every five minutes.

## Repository rules

- Each bot is an independent project with its own `pyproject.toml`, configuration, prompts, migrations, tests, README, and `CLAUDE.md`. A bot must not import code from another bot.
- Each bot has its own workflow: `.github/workflows/<directory>.yml`.
- Secrets and variables use the bot-specific prefix (for example, `WANGER_NEWS_…`). No bot may use another bot's token, database, or channel.
- Each bot has its own cron-job.org timer as a fallback for the always-on server.
- Each bot has two services on the server, defined in `deploy/docker-compose.yml`, and its own secrets file.
- **Shared core** (owner decision, 2026-12-17): planned for Phase 8. Until then, the “independent bot” rule remains in effect.

## Adding a new news bot

1. Create a directory named `wanger-<topic>`, following the structure of `wanger-news/` (an independent Python package with its own `pyproject.toml`, `README.md`, and `CLAUDE.md`).
2. Copy `.github/workflows/wanger-news.yml` to `.github/workflows/wanger-<topic>.yml`. Replace `wanger-news` (directory, `paths`, and `concurrency` groups), `wanger_news` (Python package), and `WANGER_NEWS_` (secrets and variables) with the new bot's names. Keep the step that does nothing until the database secret exists.
3. Under **Settings → Secrets and variables → Actions**, create the new bot's secrets and variables using its own prefix.
4. Create a separate cron-job.org job for the new workflow (see step 7 in `wanger-news/README.md`).
5. Add a row to the table above and to the table in `AGENTS.md`.
