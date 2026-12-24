"""Command line: ``python -m wanger_rapnews <command>`` (run inside ``wanger-rap-news/``).

serve           the always-on roles: app (HTTP + Telegram), worker, scheduler (--roles)
run-once        one pass of every role whose server heartbeat is stale (GitHub Actions)
health          are the heartbeats of these roles fresh? (Docker healthcheck)
validate-config load config/*.yaml and the templates
doctor          check settings, config, database revision and the bot (getMe, webhook)
db-check        exit 1 unless the database is at the latest migration
migrate         alembic upgrade / downgrade
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import signal
import sys
from collections.abc import Coroutine, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from wanger_rapnews import PHASE, __version__
from wanger_rapnews.config.loader import ConfigError, load_config
from wanger_rapnews.config.models import AppConfig
from wanger_rapnews.core.logging_setup import configure
from wanger_rapnews.settings import ROLES, Settings, describe_db_error, token_problems

log = logging.getLogger("wanger_rapnews.cli")

EXIT_OK, EXIT_SETUP, EXIT_RUN_FAILED = 0, 1, 2


def _out(text: str) -> None:
    sys.stdout.write(text + ("" if text.endswith("\n") else "\n"))
    sys.stdout.flush()


def _run(coro: Coroutine[Any, Any, int]) -> int:
    return asyncio.run(coro)


def _load(settings: Settings) -> AppConfig:
    return load_config(settings.config_dir)


def _settings_problems(settings: Settings, *, need_db: bool = True) -> list[str]:
    problems = []
    if need_db and settings.database_url is None:
        problems.append("WANGER_RAPNEWS_DATABASE_URL is not set")
    try:
        if not settings.admin_list:
            problems.append("WANGER_RAPNEWS_ADMIN_IDS is empty: nobody could manage the bot")
    except ValueError as exc:
        problems.append(str(exc))
    if settings.bot_token is not None:
        hints = token_problems(settings.bot_token.get_secret_value())
        if hints:
            problems.append(
                "WANGER_RAPNEWS_BOT_TOKEN does not look like a token: " + "; ".join(hints)
            )
    if settings.telegram_mode == "webhook":
        problems.extend(settings.webhook_problems())
    # Phase 6: optional, but a half-set or weak value is an error, never silently ignored
    problems.extend(settings.dashboard_problems())
    problems.extend(settings.mother_problems())
    return problems


# ---------------------------------------------------------------- database


def _alembic_config(settings: Settings) -> Any:
    from alembic.config import Config

    ini = Path("alembic.ini")
    if not ini.is_file():
        raise ConfigError("alembic.ini not found: run from the wanger-rap-news/ folder")
    cfg = Config(str(ini))
    cfg.attributes["settings"] = settings
    return cfg


async def _revision_problem(settings: Settings) -> str | None:
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy.exc import SQLAlchemyError

    from wanger_rapnews.core.db_engine import create_engine

    assert settings.database_url is not None
    logging.getLogger("alembic.runtime.migration").setLevel(logging.WARNING)  # a check, not a run
    head = ScriptDirectory.from_config(_alembic_config(settings)).get_current_head()
    engine = create_engine(settings.database_url.get_secret_value())
    try:
        async with engine.connect() as conn:
            current = await conn.run_sync(
                lambda sync_conn: MigrationContext.configure(sync_conn).get_current_revision()
            )
    except (SQLAlchemyError, OSError) as exc:  # one clear line, not a traceback with the host
        return describe_db_error(exc)
    finally:
        await engine.dispose()
    if current != head:
        return (
            f"database is at revision {current or 'none'}, code expects {head}: "
            "run `python -m wanger_rapnews migrate` first"
        )
    return None


async def _db_check(settings: Settings, _args: argparse.Namespace) -> int:
    if settings.database_url is None:
        _out("✖ WANGER_RAPNEWS_DATABASE_URL is not set")
        return EXIT_SETUP
    problem = await _revision_problem(settings)
    _out(f"✖ {problem}" if problem else "✔ database is at the latest migration")
    return EXIT_SETUP if problem else EXIT_OK


def _migrate(settings: Settings, args: argparse.Namespace) -> int:
    from alembic import command

    if settings.database_url is None:
        _out("✖ WANGER_RAPNEWS_DATABASE_URL is not set")
        return EXIT_SETUP
    cfg = _alembic_config(settings)
    revision = args.revision or ("head" if args.direction == "upgrade" else "-1")
    if args.direction == "upgrade":
        command.upgrade(cfg, revision)
    else:
        command.downgrade(cfg, revision)
    _out(f"✔ {args.direction} {revision}")
    return EXIT_OK


# ---------------------------------------------------------------- serve / run-once


async def _serve(settings: Settings, args: argparse.Namespace) -> int:
    from wanger_rapnews.runtime import SetupError, build
    from wanger_rapnews.serve import Server, parse_roles

    try:
        roles = parse_roles(args.roles)
    except ValueError as exc:
        _out(f"✖ {exc}")
        return EXIT_SETUP
    problems = _settings_problems(settings)
    if problems:
        for item in problems:
            _out(f"✖ {item}")
        return EXIT_SETUP
    config = _load(settings)
    while (problem := await _revision_problem(settings)) is not None:
        _out(f"✖ {problem} — retrying in a minute")  # e.g. a deploy whose migrate still runs
        await asyncio.sleep(60)
    try:
        rt = build(settings, config, separate_processes=roles != set(ROLES))
    except SetupError as exc:
        _out(f"✖ {exc}")
        return EXIT_SETUP
    server = Server(rt, roles, _out)
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    assert main_task is not None
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # not on Windows
            loop.add_signal_handler(sig, main_task.cancel)
    _out(
        f"✔ Wanger Rap News {__version__} (phase {PHASE}) started: roles {','.join(sorted(roles))},"
        f" telegram {settings.telegram_mode}, redis {'on' if settings.redis_url else 'off'}"
    )
    try:
        await server.run()
    except asyncio.CancelledError:
        _out("■ stopped")
    return EXIT_OK


async def _run_once(settings: Settings, args: argparse.Namespace) -> int:
    from wanger_rapnews.runtime import SetupError, build
    from wanger_rapnews.serve import run_once

    problems = _settings_problems(settings)
    if problems:
        for item in problems:
            _out(f"✖ {item}")
        return EXIT_SETUP
    config = _load(settings)
    problem = await _revision_problem(settings)
    if problem:
        _out(f"✖ {problem}")
        return EXIT_SETUP
    try:
        rt = build(settings, config, use_telegram=not args.no_telegram)
    except SetupError as exc:
        _out(f"✖ {exc}")
        return EXIT_SETUP
    try:
        summary = await run_once(rt, trigger=args.trigger, max_seconds=args.max_seconds)
    finally:
        await rt.close()
    _out(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return EXIT_OK


async def _health(settings: Settings, args: argparse.Namespace) -> int:
    """Docker healthcheck: 0 when every listed role's heartbeat is fresh, else 1."""
    from wanger_rapnews.core.db_engine import create_engine
    from wanger_rapnews.core.heartbeat import age
    from wanger_rapnews.observability.metrics import heartbeats
    from wanger_rapnews.ports import SystemClock
    from wanger_rapnews.serve import parse_roles
    from wanger_rapnews.storage.db import Database

    if settings.database_url is None:
        _out("✖ WANGER_RAPNEWS_DATABASE_URL is not set")
        return EXIT_SETUP
    config = _load(settings)
    roles = parse_roles(args.roles)
    db = Database(create_engine(settings.database_url.get_secret_value()))
    try:
        async with db.tx() as repos:
            beats = await heartbeats(repos)
    except Exception as exc:
        _out(f"✖ {describe_db_error(exc)}")
        return 1
    finally:
        await db.dispose()
    now = SystemClock().now()
    limit = 3 * config.pipeline.worker.heartbeat_seconds
    healthy = True
    for role in sorted(roles):
        seen = age(beats.get(role), now)
        fresh = seen is not None and seen.total_seconds() < limit
        healthy &= fresh
        _out(f"{'✔' if fresh else '✖'} {role}: " + (
            f"heartbeat {int(seen.total_seconds())} s ago" if seen is not None else "no heartbeat"
        ))  # fmt: skip
    return EXIT_OK if healthy else 1  # Docker: 0 healthy, 1 unhealthy


# ---------------------------------------------------------------- checks


def _validate(settings: Settings, _args: argparse.Namespace) -> int:
    from wanger_rapnews.ai.prompts import PromptBook
    from wanger_rapnews.enums import Verification
    from wanger_rapnews.publishing.render import Attribution, DailyLine, Renderer

    config = _load(settings)
    renderer = Renderer(settings.templates_dir, config.pipeline.templates, config.languages)
    for code in config.languages.codes:  # D-26: every channel language's templates
        pack = config.languages.pack(code)
        cta = pack.cta_text or config.pipeline.defaults.destination.cta_text
        renderer.body(
            body_html=pack.test_message,
            headline="Headline",
            status_label=pack.status[Verification.UNVERIFIED],
            correction=True,
            language=code,
        )
        renderer.footer(
            Attribution(
                source_username="source_channel",
                source_title=pack.test_source,
                source_url="https://t.me/source_channel/1",
                cta_text=cta,
                destination_username="destination_channel",
            ),
            language=code,
        )
        renderer.article_body(  # Phase 2: a public-source item
            headline="Headline",
            summary="Summary",
            excerpt="Excerpt",
            status_label=pack.status[Verification.REPORTED],
            language=code,
        )
        renderer.article_footer(
            site_name="Example News",
            url="https://news.example/article",
            cta_text=cta,
            destination_username="destination_channel",
            language=code,
        )
        renderer.daily(  # Phase 5 (D-44): the daily brief
            title=pack.daily_title,
            date="2026-12-23",
            lines=[
                DailyLine(
                    n="1",
                    headline="Headline",
                    url="https://t.me/destination_channel/1",
                    status=pack.status[Verification.OFFICIAL],
                    source="@source_channel",
                )
            ],
            cta_text=cta,
            destination_username="destination_channel",
            language=code,
        )
    missing = PromptBook.load(settings.prompts_dir).missing()
    topics = len(config.classification.sensitive)
    _out(
        f"✔ config OK: {topics} sensitive topics, {len(config.classification.categories)} "
        f"categories, channel languages {', '.join(config.languages.codes)}, templates render"
    )
    if missing:
        _out(f"⚠ prompts missing (needed from phase 2): {', '.join(missing)}")
    return EXIT_OK


async def _doctor(settings: Settings, args: argparse.Namespace) -> int:
    problems = _settings_problems(settings)
    for item in problems:
        _out(f"✖ {item}")
    try:
        _validate(settings, args)
    except (ConfigError, ValidationError, Exception) as exc:  # report, do not crash
        _out(f"✖ config: {exc}")
        problems.append("config")
    problems.extend(_doctor_ai(settings))
    if settings.database_url is not None:
        problem = await _revision_problem(settings)
        _out(f"✖ {problem}" if problem else "✔ database is at the latest migration")
        if problem:
            problems.append(problem)
    if settings.redis_url is not None:
        from wanger_rapnews.adapters import redis as redis_adapter

        client = redis_adapter.connect(settings.redis_url.get_secret_value())
        ok = await redis_adapter.ping(client)
        await client.aclose()
        _out("✔ redis answers" if ok else "⚠ redis does not answer (the bot works without it)")
    else:
        _out("ℹ redis not configured (optional: wake-ups and send pacing between processes)")
    if settings.bot_token is None:
        _out("✖ WANGER_RAPNEWS_BOT_TOKEN is not set: Telegram is not read, nothing is sent")
        problems.append("token")
    elif not args.offline:
        problems.extend(await _doctor_telegram(settings))
    _out("all good" if not problems else f"{len(problems)} problem(s)")
    return EXIT_OK if not problems else EXIT_SETUP


def _doctor_ai(settings: Settings) -> list[str]:
    """Phase 2 (D-21): can the AI be used? No AI is not a setup problem (the bot works
    without it); a missing prompt file is."""
    from wanger_rapnews.runtime import ai_problem

    try:
        config = _load(settings)
    except Exception:  # already reported by the config check
        return []
    note = ai_problem(settings, config)
    if note is None:
        _out(f"✔ AI: gemini ({config.pipeline.ai.model})")
        return []
    if note.startswith("prompt files missing"):
        _out(f"✖ AI: {note}")
        return ["prompts"]
    _out(
        f"⚠ AI: {note} — no AI: articles and REWRITE / SUMMARIZE / SMART posts wait for a "
        "human (COPY posts are published)"
    )
    return []


async def _doctor_telegram(settings: Settings) -> list[str]:
    import httpx

    from wanger_rapnews.core.telegram_client import TelegramClient, TelegramError

    assert settings.bot_token is not None
    problems: list[str] = []
    async with httpx.AsyncClient(timeout=20) as http:
        api = TelegramClient(settings.bot_token, http, base_url=settings.telegram_api_base)
        try:
            me = await api.call("getMe", idempotent=True)
            _out(f"✔ bot: @{me.get('username')} (id {me.get('id')})")
            info = await api.call("getWebhookInfo", idempotent=True)
        except TelegramError as exc:
            _out(f"✖ Telegram: {exc.description}")
            return ["telegram"]
    url = (info or {}).get("url") or ""
    if settings.telegram_mode == "webhook" and url != settings.webhook_url:
        _out("⚠ webhook mode, but Telegram has another webhook URL (serve registers it)")
    elif settings.telegram_mode == "polling" and url:
        _out("⚠ polling mode, but a webhook is set (serve removes it at start)")
    else:
        _out(f"✔ telegram mode: {settings.telegram_mode}")
    if (info or {}).get("last_error_message"):
        _out(f"⚠ last webhook error: {info['last_error_message']}")
    return problems


# ---------------------------------------------------------------- entrypoint


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wanger_rapnews", description=f"Wanger Persian Rap News {__version__} (phase {PHASE})"
    )
    sub = p.add_subparsers(dest="command", required=True)
    sp = sub.add_parser("serve", help="run the always-on roles")
    sp.add_argument("--roles", default=",".join(ROLES), help="app,worker,scheduler (default all)")
    sp = sub.add_parser("run-once", help="one pass of the roles whose heartbeat is stale")
    sp.add_argument("--trigger", default="manual", choices=["manual", "cron"])
    sp.add_argument("--max-seconds", type=float, default=120.0)
    sp.add_argument("--no-telegram", action="store_true", help="do not call Telegram at all")
    sp = sub.add_parser("health", help="exit 0 when the heartbeats are fresh")
    sp.add_argument("--roles", default=",".join(ROLES))
    sub.add_parser("validate-config", help="load config/*.yaml and render the templates")
    sp = sub.add_parser("doctor", help="check the whole setup")
    sp.add_argument("--offline", action="store_true", help="skip the Telegram checks")
    sub.add_parser("db-check", help="exit 1 unless the database is at the latest migration")
    sp = sub.add_parser("migrate", help="alembic upgrade (default) or downgrade")
    sp.add_argument("direction", nargs="?", default="upgrade", choices=["upgrade", "downgrade"])
    sp.add_argument("revision", nargs="?", default=None)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        settings = Settings()
    except ValidationError as exc:
        _out(f"✖ settings: {exc.errors()[0].get('loc')} {exc.errors()[0].get('msg')}")
        return EXIT_SETUP
    configure(settings.log_level, settings.log_format, settings.secrets())
    try:
        match args.command:
            case "serve":
                return _run(_serve(settings, args))
            case "run-once":
                return _run(_run_once(settings, args))
            case "health":
                return _run(_health(settings, args))
            case "validate-config":
                return _validate(settings, args)
            case "doctor":
                return _run(_doctor(settings, args))
            case "db-check":
                return _run(_db_check(settings, args))
            case "migrate":
                return _migrate(settings, args)
    except ConfigError as exc:
        _out(f"✖ {exc}")
        return EXIT_SETUP
    except KeyboardInterrupt:
        return EXIT_OK
    return EXIT_SETUP


if __name__ == "__main__":
    raise SystemExit(main())
