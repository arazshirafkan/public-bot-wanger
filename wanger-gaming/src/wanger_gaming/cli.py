"""Command line: ``python -m wanger_gaming <command>``.

run-once [--dry-run]   one full pass: fetch → process → publish (the GitHub Actions entrypoint)
serve                  always-on server: a run every minute + heartbeat (deploy/)
health                 is the server's heartbeat fresh? (Docker healthcheck)
sources list           the sources of config/sources.yaml (+ health from the database, if any)
sources test [ids]     live-test feeds: robots.txt, fetch, parse, rule sample (no database)
languages              the languages, their channel variables and the daily AI budget
ai-check               one small real request: does the Gemini key work?
calendar-check         one real IGDB request: do the Twitch id and secret work?
seed                   write config/sources.yaml and glossary.yaml into the database
validate-config        load and validate config/*.yaml
migrate [upgrade|downgrade] [revision]   alembic (same as `alembic upgrade head`)
db-check               exit 1 unless the database is at the latest migration
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from collections.abc import Coroutine, Sequence
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from wanger_gaming import PHASE, __version__
from wanger_gaming.config.loader import ConfigError, load_config
from wanger_gaming.config.models import AppConfig
from wanger_gaming.logging_setup import configure
from wanger_gaming.settings import Settings

log = logging.getLogger("wanger_gaming.cli")

EXIT_OK, EXIT_SETUP, EXIT_RUN_FAILED = 0, 1, 2


def _out(text: str) -> None:
    sys.stdout.write(text + ("" if text.endswith("\n") else "\n"))
    sys.stdout.flush()


def _run(coro: Coroutine[Any, Any, int]) -> int:
    if sys.platform == "win32":  # psycopg's async mode needs the selector loop on Windows
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(coro)
    return asyncio.run(coro)


def _load(settings: Settings) -> AppConfig:
    return load_config(settings.config_dir)


# ---------------------------------------------------------------- database helpers


def _alembic_config(settings: Settings) -> Any:
    from alembic.config import Config

    ini = Path("alembic.ini")
    if not ini.is_file():
        raise ConfigError("alembic.ini not found: run from the wanger-gaming/ folder")
    cfg = Config(str(ini))
    cfg.attributes["settings"] = settings
    return cfg


async def _revision_problem(settings: Settings) -> str | None:
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy.exc import SQLAlchemyError

    from wanger_gaming.db.engine import create_engine
    from wanger_gaming.settings import describe_db_error

    assert settings.database_url is not None
    head = ScriptDirectory.from_config(_alembic_config(settings)).get_current_head()
    engine = create_engine(settings.database_url.get_secret_value())
    try:
        async with engine.connect() as conn:
            current = await conn.run_sync(
                lambda sync_conn: MigrationContext.configure(sync_conn).get_current_revision()
            )
    except (SQLAlchemyError, OSError) as exc:  # a clear line, not a traceback with the host
        return describe_db_error(exc)
    finally:
        await engine.dispose()
    if current != head:
        return (
            f"database is at revision {current or 'none'}, code expects {head}: "
            "run `python -m wanger_gaming migrate` first"
        )
    return None


# ---------------------------------------------------------------- run-once


async def _run_once(settings: Settings, args: argparse.Namespace) -> int:
    from wanger_gaming.runtime import SetupError, build
    from wanger_gaming.services.pipeline import Pipeline, RunOptions
    from wanger_gaming.services.targets import PublishSetupError

    config = _load(settings)
    if settings.database_url is not None:
        problem = await _revision_problem(settings)
        if problem:
            _out(f"✖ {problem}")
            return EXIT_SETUP
    try:
        async with build(settings, config, dry_run=args.dry_run, out=_out) as deps:
            mode = deps.target.mode.value
            _out(f"▶ run-once: mode={mode}, channel={deps.target.key}, phase {PHASE}")
            summary = await Pipeline(deps).run_once(
                RunOptions(
                    trigger=args.trigger,
                    only_sources=frozenset(args.source) if args.source else None,
                )
            )
    except (SetupError, PublishSetupError) as exc:
        _out(f"✖ {exc}")
        return EXIT_SETUP
    data = summary.as_dict()
    _out(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    if summary.status.value == "failed":
        return EXIT_RUN_FAILED
    return EXIT_OK


# ---------------------------------------------------------------- serve


async def _serve(settings: Settings, _args: argparse.Namespace) -> int:
    """The always-on server: a run every minute and the heartbeat."""
    from wanger_gaming.serve import Server, factory_for

    config = _load(settings)
    if settings.database_url is None:
        _out("✖ serve needs WANGER_GAMING_DATABASE_URL")
        return EXIT_SETUP
    problem = await _revision_problem(settings)
    if problem:
        _out(f"✖ {problem}")
        return EXIT_SETUP
    server = Server(
        config,
        factory_for(settings, config, _out),
        settings.database_url.get_secret_value(),
        out=_out,
        dashboard_token=settings.dashboard_token,
        mode=settings.publish_mode.value,
    )
    task = asyncio.current_task()
    if task is not None and sys.platform != "win32":  # docker stop (SIGTERM) → a clean stop
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, task.cancel)
    _out(f"✔ Wanger Gaming News server started (phase {PHASE})")
    try:
        await server.run()
    except asyncio.CancelledError:
        pass
    finally:
        _out(f"■ server stopped after {server.runs} runs")
    return EXIT_OK


async def _health(settings: Settings, _args: argparse.Namespace) -> int:
    """Docker healthcheck: is this server's heartbeat fresh? (0 healthy, 1 not)"""
    from wanger_gaming.db.engine import create_engine, session_factory
    from wanger_gaming.db.repositories import Repositories
    from wanger_gaming.domain.server import age
    from wanger_gaming.ports import SystemClock
    from wanger_gaming.services.server import read_heartbeat, status_line

    config = _load(settings)
    if settings.database_url is None:
        _out("✖ no database configured")
        return 1
    engine = create_engine(settings.database_url.get_secret_value())
    try:
        async with session_factory(engine)() as session:
            beat = await read_heartbeat(Repositories(session))
    finally:
        await engine.dispose()
    now = SystemClock().now()
    worker = config.pipeline.worker
    _out(status_line(beat, now, worker))
    seen = age(beat, now)
    return 0 if seen is not None and seen.total_seconds() < 3 * worker.heartbeat_seconds else 1


# ---------------------------------------------------------------- sources


async def _sources_list(settings: Settings, _args: argparse.Namespace) -> int:
    config = _load(settings)
    health: dict[str, Any] = {}
    if settings.database_url is not None:
        from wanger_gaming.db.engine import create_engine, session_factory
        from wanger_gaming.db.repositories import Repositories

        engine = create_engine(settings.database_url.get_secret_value())
        try:
            async with session_factory(engine)() as session:
                health = await Repositories(session).sources.all_health()
        finally:
            await engine.dispose()
    tz = ZoneInfo(config.pipeline.timezone)
    for source in config.sources.sources:
        flag = "✔" if source.active else "·"
        row = health.get(source.id)
        state = ""
        if row is not None:
            last = (
                row.last_success_at.astimezone(tz).strftime("%m-%d %H:%M")
                if row.last_success_at
                else "-"
            )
            state = (
                f"  [{row.state}, ok={row.total_successes} fail={row.total_failures}, last={last}]"
            )
        reason = (
            f"  ({source.inactive_reason})" if not source.active and source.inactive_reason else ""
        )
        _out(
            f"{flag} {source.id:<24} {source.scope.value:<7} "
            f"rel={source.reliability_score:<3} prio={source.priority:<3} {source.language} "
            f"{source.name}{state}{reason}"
        )
    active = len(config.active_sources)
    _out(f"\n{active} active / {len(config.sources.sources)} in config/sources.yaml")
    return EXIT_OK


async def _sources_test(settings: Settings, args: argparse.Namespace) -> int:
    from wanger_gaming.adapters.http.robots import RobotsChecker
    from wanger_gaming.runtime import feed_client, safe_fetcher
    from wanger_gaming.services.sources_check import check_sources

    config = _load(settings)
    if args.ids:
        unknown = sorted(set(args.ids) - {s.id for s in config.sources.sources})
        if unknown:
            _out(f"✖ unknown source id(s): {', '.join(unknown)}")
            return EXIT_SETUP
        sources = [s for s in config.sources.sources if s.id in set(args.ids)]
    else:
        sources = (
            config.sources.sources
            if args.all
            else [s for s in config.active_sources if s.fetch_url]
        )
    async with feed_client(config) as client:
        fetcher = safe_fetcher(config, client)
        robots = RobotsChecker(fetcher, config.pipeline.http.robots_user_agent)
        results = await check_sources(config, fetcher, robots, sources)
    tz = ZoneInfo(config.pipeline.timezone)
    failed = 0
    for r in results:
        active = "" if r.source.active else " [inactive]"
        if r.ok:
            newest = r.newest.astimezone(tz).strftime("%Y-%m-%d %H:%M") if r.newest else "undated"
            decisions = ", ".join(f"{k}={v}" for k, v in r.decisions.most_common())
            _out(
                f"✔ {r.source.id}{active}: {r.entries} items ({r.dated} dated), newest {newest} "
                f"Tehran; rules: {decisions}"
            )
            for title in r.sample:
                _out(f"    · {title}")
            if r.warning:
                _out(f"    ⚠ malformed but usable: {r.warning[:120]}")
        else:
            failed += 1
            _out(f"✖ {r.source.id}{active}: {r.error}")
    _out(f"\n{len(results) - failed} ok, {failed} failed (of {len(results)})")
    return EXIT_OK if failed == 0 or not args.strict else EXIT_RUN_FAILED


async def _seed(settings: Settings, _args: argparse.Namespace) -> int:
    from wanger_gaming.db.engine import create_engine, session_factory
    from wanger_gaming.db.repositories import Repositories
    from wanger_gaming.ports import SystemClock
    from wanger_gaming.services.pipeline import seed

    if settings.database_url is None:
        _out("✖ WANGER_GAMING_DATABASE_URL is not set")
        return EXIT_SETUP
    problem = await _revision_problem(settings)
    if problem:
        _out(f"✖ {problem}")
        return EXIT_SETUP
    config = _load(settings)
    engine = create_engine(settings.database_url.get_secret_value())
    try:
        async with session_factory(engine)() as session:
            repos = Repositories(session)
            counts = await seed(repos, config, SystemClock())
            await repos.commit()
    finally:
        await engine.dispose()
    _out(f"✔ seeded {counts['sources']} sources")
    return EXIT_OK


# ---------------------------------------------------------------- languages / AI


def _languages(settings: Settings, _args: argparse.Namespace) -> int:
    from wanger_gaming.domain.quota import calls_per_item

    config = _load(settings)
    packs, ai = config.languages.languages, config.pipeline.ai
    channels = settings.language_channels({code: p.chat_env for code, p in packs.items()})
    for code, pack in packs.items():
        channel = "channel set" if code in channels else f"no {pack.chat_env}"
        _out(f"{'✔' if pack.enabled else '·'} {code}  {pack.name:<11} {channel}")
    _out(f"\nAI budget: {ai.max_calls_per_day} requests a day (config, not Google's number)")
    checks = ai.verify and ai.verify_translations
    for others in (0, 1, 2, len(packs) - 1):
        n = others + 1  # English needs no translation
        shape = {"texts_per_call": ai.texts_per_call, "items_per_call": ai.articles_per_call}
        full = calls_per_item(n, items=12, checks=checks, **shape)
        alone = calls_per_item(n, items=1, checks=checks, **shape)
        _out(
            f"English + {others:>2} more: {full:.2f} requests per item in full batches "
            f"(~{ai.max_calls_per_day / full:.0f} items a day), {alone:.0f} when items come "
            f"one by one (~{ai.max_calls_per_day / alone:.0f})"
        )
    return EXIT_OK


async def _calendar_check(settings: Settings, _args: argparse.Namespace) -> int:
    """The calendar as IGDB answers it now. Nothing is stored or sent."""
    import httpx

    from wanger_gaming.adapters.igdb import CalendarError
    from wanger_gaming.ports import SystemClock
    from wanger_gaming.runtime import calendar_source

    config = _load(settings)
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        source = calendar_source(settings, config, client)
        if source is None:
            _out("✖ WANGER_GAMING_IGDB_CLIENT_ID and WANGER_GAMING_IGDB_CLIENT_SECRET are not set")
            return EXIT_SETUP
        try:
            entries = await source.upcoming(SystemClock().now())
        except CalendarError as exc:
            _out(f"✖ {exc}")
            return EXIT_RUN_FAILED
    for e in entries[:20]:
        _out(f"  {e.date} {e.game} ({', '.join(e.platforms)}), {e.hypes} followers")
    _out(f"✔ {len(entries)} dates of upcoming games")
    return EXIT_OK if entries else EXIT_RUN_FAILED


async def _ai_check(settings: Settings, _args: argparse.Namespace) -> int:
    """One real translation request with an invented sentence. Nothing is stored or sent."""
    import httpx

    from wanger_gaming.ai.gemini import GeminiProvider
    from wanger_gaming.ai.prompts import PromptLibrary
    from wanger_gaming.ai.provider import AIError

    config = _load(settings)
    if settings.gemini_api_key is None:
        _out("✖ WANGER_GAMING_GEMINI_API_KEY is not set")
        return EXIT_SETUP
    ai = config.pipeline.ai
    packs = {c: config.languages.languages[c] for c in config.languages.enabled if c != "en"}
    item = {
        "id": "check",
        "status": "report",
        "title": "Example Game gets a free update",
        "summary": "Example Game gets a free update with 12 new levels.",
        "keep_names": ["Example Game"],
        "local_names": {},
        "languages": list(packs),
    }
    languages = [{"code": c, "name": p.name, "notes": p.notes} for c, p in packs.items()]
    async with httpx.AsyncClient(timeout=ai.timeout_seconds, follow_redirects=False) as http:
        prompts = PromptLibrary.load(settings.prompts_dir)
        provider = GeminiProvider(settings.gemini_api_key, http, ai, prompts)
        try:
            result = await provider.translate([item], languages=languages)
        except AIError as exc:
            _out(f"✖ {ai.model}: {exc.status}: {exc}")
            return EXIT_RUN_FAILED
    for text in result.data.translations:
        _out(f"[{text.language}] {text.title} — {text.summary}")
    usage = result.usage
    _out(f"✔ {usage.model}: {usage.input_tokens} tokens in, {usage.output_tokens} out")
    return EXIT_OK


# ---------------------------------------------------------------- config / database


def _validate_config(settings: Settings, _args: argparse.Namespace) -> int:
    config = _load(settings)
    _out(
        f"✔ config OK: {len(config.gaming.platforms)} platforms, "
        f"{len(config.gaming.publishers)} publishers, {len(config.gaming.franchises)} series, "
        f"{len(config.gaming.events)} event types, sources in {'/'.join(config.gaming.languages)}; "
        f"{len(config.active_sources)}/{len(config.sources.sources)} sources active; "
        f"posts in {'/'.join(config.languages.enabled)} (of {len(config.languages.languages)}); "
        f"publish mode {settings.publish_mode.value}"
    )
    return EXIT_OK


async def _db_check(settings: Settings, _args: argparse.Namespace) -> int:
    if settings.database_url is None:
        _out("✖ WANGER_GAMING_DATABASE_URL is not set")
        return EXIT_SETUP
    problem = await _revision_problem(settings)
    _out(f"✖ {problem}" if problem else "✔ database is at the latest migration")
    return EXIT_SETUP if problem else EXIT_OK


def _migrate(settings: Settings, args: argparse.Namespace) -> int:
    from alembic import command

    if settings.database_url is None:
        _out("✖ WANGER_GAMING_DATABASE_URL is not set")
        return EXIT_SETUP
    cfg = _alembic_config(settings)
    if args.direction == "upgrade":
        command.upgrade(cfg, args.revision or "head")
    else:
        command.downgrade(cfg, args.revision or "-1")
    _out(f"✔ {args.direction} {args.revision or ('head' if args.direction == 'upgrade' else '-1')}")
    return EXIT_OK


# ---------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wanger-gaming", description=f"Wanger Gaming News Bot {__version__} (phase {PHASE})"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run-once", help="one full pass: fetch → process → publish")
    run.add_argument("--dry-run", action="store_true", help="do everything except sending")
    run.add_argument("--trigger", default="manual", help="who started the run (cron/manual)")
    run.add_argument("--source", action="append", help="only this source id (repeatable)")

    sub.add_parser("serve", help="always-on server: a run every minute (deploy/)")
    sub.add_parser("health", help="is the always-on server's heartbeat fresh? (exit 0/1)")

    sources = sub.add_parser("sources", help="list or live-test the sources")
    ssub = sources.add_subparsers(dest="sources_command", required=True)
    ssub.add_parser("list", help="the sources of config/sources.yaml")
    test = ssub.add_parser("test", help="live-test feeds (needs internet, no database)")
    test.add_argument("ids", nargs="*", help="source ids (default: every active source)")
    test.add_argument("--all", action="store_true", help="inactive sources too")
    test.add_argument("--strict", action="store_true", help="exit 2 if any feed fails")

    sub.add_parser("languages", help="languages, channel variables and the daily AI budget")
    sub.add_parser("ai-check", help="one small real Gemini request (nothing is sent)")
    sub.add_parser("calendar-check", help="one real IGDB request (nothing is stored)")
    sub.add_parser("seed", help="write the sources and names into the database")
    sub.add_parser("validate-config", help="load and validate config/*.yaml")
    sub.add_parser("db-check", help="is the database at the latest migration?")
    mig = sub.add_parser("migrate", help="alembic upgrade (default) or downgrade")
    mig.add_argument("direction", nargs="?", choices=["upgrade", "downgrade"], default="upgrade")
    mig.add_argument("revision", nargs="?", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = Settings()
    except ValueError as exc:
        _out(f"✖ invalid environment settings: {exc}")
        return EXIT_SETUP
    configure(settings.log_level, settings.log_format, settings.secrets())
    try:
        if args.command == "run-once":
            return _run(_run_once(settings, args))
        if args.command == "serve":
            return _run(_serve(settings, args))
        if args.command == "health":
            return _run(_health(settings, args))
        if args.command == "sources":
            if args.sources_command == "list":
                return _run(_sources_list(settings, args))
            return _run(_sources_test(settings, args))
        if args.command == "languages":
            return _languages(settings, args)
        if args.command == "ai-check":
            return _run(_ai_check(settings, args))
        if args.command == "calendar-check":
            return _run(_calendar_check(settings, args))
        if args.command == "seed":
            return _run(_seed(settings, args))
        if args.command == "validate-config":
            return _validate_config(settings, args)
        if args.command == "db-check":
            return _run(_db_check(settings, args))
        if args.command == "migrate":
            return _migrate(settings, args)
    except ConfigError as exc:
        _out(f"✖ {exc}")
        return EXIT_SETUP
    raise AssertionError(f"unknown command {args.command}")
