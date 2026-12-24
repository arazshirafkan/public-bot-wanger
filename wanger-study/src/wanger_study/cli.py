"""Command line: ``python -m wanger_study <command>``.

run-once [--dry-run]   one full pass: fetch → process → publish (the GitHub Actions entrypoint)
sources list           the sources of config/sources.yaml (+ health from the database, if any)
sources test [ids]     live-test feeds: robots.txt, fetch, parse, classify a sample (no database)
seed                   write the taxonomy files and config/sources.yaml into the database
held [--limit N]       what waits for the owner, and why (read-only; you decide in the bot)
ai-check               one real Gemini call on a made-up item (key, model, quota)
validate-config        load and validate config/*.yaml
migrate [upgrade|downgrade] [revision]   alembic (same as `alembic upgrade head`)
serve                  the always-on server: regular runs + heartbeat (deploy/)
health                 exit 1 unless the server's heartbeat is fresh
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

from wanger_study import PHASE, __version__
from wanger_study.config.loader import ConfigError, load_config
from wanger_study.config.models import AppConfig
from wanger_study.core.logging_setup import configure
from wanger_study.settings import Settings

log = logging.getLogger("wanger_study.cli")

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
        raise ConfigError("alembic.ini not found: run from the wanger-study/ folder")
    cfg = Config(str(ini))
    cfg.attributes["settings"] = settings
    return cfg


async def _revision_problem(settings: Settings) -> str | None:
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy.exc import SQLAlchemyError

    from wanger_study.core.db_engine import create_engine
    from wanger_study.settings import describe_db_error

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
            "run `python -m wanger_study migrate` first"
        )
    return None


# ---------------------------------------------------------------- run-once


async def _run_once(settings: Settings, args: argparse.Namespace) -> int:
    from wanger_study.runtime import SetupError, build
    from wanger_study.services.pipeline import Pipeline, RunOptions
    from wanger_study.services.publish import PublishSetupError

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
    """The always-on server: regular runs and the heartbeat."""
    from wanger_study.serve import Server, factory_for

    config = _load(settings)
    if settings.database_url is None:
        _out("✖ serve needs WANGER_STUDY_DATABASE_URL")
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
    )
    task = asyncio.current_task()
    if task is not None and sys.platform != "win32":  # docker stop (SIGTERM) → a clean stop
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, task.cancel)
    _out(f"✔ Wanger Study Abroad server started (phase {PHASE})")
    try:
        await server.run()
    except asyncio.CancelledError:
        pass
    finally:
        _out(f"■ server stopped after {server.runs} runs")
    return EXIT_OK


async def _health(settings: Settings, _args: argparse.Namespace) -> int:
    """Docker healthcheck: is this server's heartbeat fresh? (0 healthy, 1 not)"""
    from wanger_study.core.db_engine import create_engine, session_factory
    from wanger_study.core.heartbeat import age
    from wanger_study.db.repositories import Repositories
    from wanger_study.ports import SystemClock
    from wanger_study.services.server import read_heartbeat, status_line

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
        from wanger_study.core.db_engine import create_engine, session_factory
        from wanger_study.db.repositories import Repositories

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
            f"{flag} {source.id:<24} {source.country or '-':<3} "
            f"{source.source_type.value:<20} "
            f"rel={source.reliability_score:<3} prio={source.priority:<3} {source.language} "
            f"{source.name}{state}{reason}"
        )
    active = len(config.active_sources)
    _out(f"\n{active} active / {len(config.sources.sources)} in config/sources.yaml")
    return EXIT_OK


async def _sources_test(settings: Settings, args: argparse.Namespace) -> int:
    from wanger_study.core.http.robots import RobotsChecker
    from wanger_study.runtime import feed_client, safe_fetcher
    from wanger_study.services.sources_check import check_sources

    config = _load(settings)
    if args.ids:
        unknown = sorted(set(args.ids) - {s.id for s in config.sources.sources})
        if unknown:
            _out(f"✖ unknown source id(s): {', '.join(unknown)}")
            return EXIT_SETUP
        sources = [s for s in config.sources.sources if s.id in set(args.ids)]
    else:
        sources = config.sources.sources if args.all else config.active_sources
    async with feed_client(config) as client:
        fetcher = safe_fetcher(config, client)
        robots = RobotsChecker(fetcher, config.pipeline.http.robots_user_agent)
        results = await check_sources(config, fetcher, robots, sources, details=args.details)
    tz = ZoneInfo(config.pipeline.timezone)
    failed = 0
    for r in results:
        active = "" if r.source.active else " [inactive]"
        if r.ok:
            newest = r.newest.astimezone(tz).strftime("%Y-%m-%d %H:%M") if r.newest else "undated"
            categories = ", ".join(f"{k}={v}" for k, v in r.categories.most_common())
            verdicts = ", ".join(f"{k}={v}" for k, v in sorted(r.verdicts.items()))
            _out(
                f"✔ {r.source.id}{active}: {r.entries} items ({r.dated} dated), newest {newest} "
                f"Tehran; categories: {categories}; screening: {verdicts}"
            )
            for title in r.sample:
                _out(f"    · {title}")
            for line in r.details:
                _out(f"    - {line}")
            if r.warning:
                _out(f"    ⚠ malformed but usable: {r.warning[:120]}")
        else:
            failed += 1
            _out(f"✖ {r.source.id}{active}: {r.error}")
    _out(f"\n{len(results) - failed} ok, {failed} failed (of {len(results)})")
    return EXIT_OK if failed == 0 or not args.strict else EXIT_RUN_FAILED


async def _seed(settings: Settings, _args: argparse.Namespace) -> int:
    from wanger_study.core.db_engine import create_engine, session_factory
    from wanger_study.db.repositories import Repositories
    from wanger_study.ports import SystemClock
    from wanger_study.services.pipeline import seed

    if settings.database_url is None:
        _out("✖ WANGER_STUDY_DATABASE_URL is not set")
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
    _out(f"✔ seeded {counts['terms']} taxonomy terms and {counts['sources']} sources")
    return EXIT_OK


async def _held(settings: Settings, args: argparse.Namespace) -> int:
    """The owner's queue, newest first. Decisions are made in the bot's private chat."""
    from wanger_study.core.db_engine import create_engine, session_factory
    from wanger_study.db.repositories import Repositories
    from wanger_study.domain.enums import ArticleStatus

    if settings.database_url is None:
        _out("✖ WANGER_STUDY_DATABASE_URL is not set")
        return EXIT_SETUP
    problem = await _revision_problem(settings)
    if problem:
        _out(f"✖ {problem}")
        return EXIT_SETUP
    engine = create_engine(settings.database_url.get_secret_value())
    try:
        async with session_factory(engine)() as session:
            rows = await Repositories(session).articles.recent(
                [ArticleStatus.HELD], max(1, args.limit)
            )
    finally:
        await engine.dispose()
    for row in rows:
        _out(
            f"#{row.id} {row.effective_at:%Y-%m-%d} {row.source_id} [{row.category}] "
            f"{row.title_original}\n    {row.status_reason}\n    {row.url}"
        )
    _out(f"\n{len(rows)} item(s) waiting for the owner")
    return EXIT_OK


# ---------------------------------------------------------------- config / database


def _validate_config(settings: Settings, _args: argparse.Namespace) -> int:
    config = _load(settings)
    _out(
        f"✔ config OK: {len(config.countries.active)} countries, "
        f"{len(config.levels.levels)} levels, {len(config.fields_of_study.fields)} fields, "
        f"{len(config.categories.categories)} categories, "
        f"{len(config.active_sources)}/{len(config.sources.sources)} sources active; "
        f"publish mode {settings.publish_mode.value}"
    )
    return EXIT_OK


AI_CHECK_ITEM = {
    "id": "check",
    "language": "en",
    "source_text": "Example University opens applications for its master's scholarship\n\n"
    "The scholarship covers full tuition and pays 900 euros per month. "
    "Applicants need a bachelor's degree and at least IELTS 6.5.",
}


async def _ai_check(settings: Settings, _args: argparse.Namespace) -> int:
    """One real ``summarize`` call on a made-up item, and the guard on its answer: do the key, the
    model and the quota work? Nothing is stored or published. The key is never printed."""
    import httpx

    from wanger_study.ai.schemas import DraftsOutput
    from wanger_study.core.ai.gemini import GeminiProvider
    from wanger_study.core.ai.prompts import PromptLibrary
    from wanger_study.core.ai.provider import AIError
    from wanger_study.domain.guard import StudyGuard, describe

    config = _load(settings)
    if settings.gemini_api_key is None:
        _out("✖ WANGER_STUDY_GEMINI_API_KEY is not set")
        return EXIT_SETUP
    ai = config.pipeline.ai
    async with httpx.AsyncClient(timeout=ai.timeout_seconds) as http:
        prompts = PromptLibrary.load(settings.prompts_dir)
        provider = GeminiProvider(settings.gemini_api_key, http, ai, prompts)
        try:
            result = await provider.generate("summarize", [AI_CHECK_ITEM], DraftsOutput)
        except AIError as exc:
            _out(f"✖ AI check failed ({exc.status}): {str(exc)[:300]}")
            return EXIT_SETUP
    usage = result.usage
    _out(
        f"✔ AI works: model {usage.model}, "
        f"{usage.input_tokens} in / {usage.output_tokens} out tokens"
    )
    for item in result.data.items[:1]:
        draft = item.cleaned()
        _out(draft.as_lines())
        found = StudyGuard(config).check(draft, AI_CHECK_ITEM["source_text"], "en")
        _out("guard: passed" if found.passed else "guard: " + " | ".join(describe(found)))
    return EXIT_OK


async def _db_check(settings: Settings, _args: argparse.Namespace) -> int:
    if settings.database_url is None:
        _out("✖ WANGER_STUDY_DATABASE_URL is not set")
        return EXIT_SETUP
    problem = await _revision_problem(settings)
    _out(f"✖ {problem}" if problem else "✔ database is at the latest migration")
    return EXIT_SETUP if problem else EXIT_OK


def _migrate(settings: Settings, args: argparse.Namespace) -> int:
    from alembic import command

    if settings.database_url is None:
        _out("✖ WANGER_STUDY_DATABASE_URL is not set")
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
        prog="wanger-study", description=f"Wanger Study Abroad {__version__} (phase {PHASE})"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run-once", help="one full pass: fetch → process → publish")
    run.add_argument("--dry-run", action="store_true", help="do everything except sending")
    run.add_argument("--trigger", default="manual", help="who started the run (cron/manual)")
    run.add_argument("--source", action="append", help="only this source id (repeatable)")

    sources = sub.add_parser("sources", help="list or live-test the sources")
    ssub = sources.add_subparsers(dest="sources_command", required=True)
    ssub.add_parser("list", help="the sources of config/sources.yaml")
    test = ssub.add_parser("test", help="live-test feeds (needs internet, no database)")
    test.add_argument("ids", nargs="*", help="source ids (default: every active source)")
    test.add_argument("--all", action="store_true", help="inactive sources too")
    test.add_argument("--details", action="store_true", help="the decision for every item")
    test.add_argument("--strict", action="store_true", help="exit 2 if any feed fails")

    sub.add_parser("seed", help="write the taxonomy and the sources into the database")
    held = sub.add_parser("held", help="what waits for the owner, and why")
    held.add_argument("--limit", type=int, default=20)
    sub.add_parser("serve", help="always-on server: regular runs + heartbeat")
    sub.add_parser("health", help="is the always-on server's heartbeat fresh? (exit 0/1)")
    sub.add_parser("validate-config", help="load and validate config/*.yaml")
    sub.add_parser("ai-check", help="one real Gemini call on a made-up item")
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
        if args.command == "sources":
            if args.sources_command == "list":
                return _run(_sources_list(settings, args))
            return _run(_sources_test(settings, args))
        if args.command == "seed":
            return _run(_seed(settings, args))
        if args.command == "held":
            return _run(_held(settings, args))
        if args.command == "serve":
            return _run(_serve(settings, args))
        if args.command == "health":
            return _run(_health(settings, args))
        if args.command == "validate-config":
            return _validate_config(settings, args)
        if args.command == "ai-check":
            return _run(_ai_check(settings, args))
        if args.command == "db-check":
            return _run(_db_check(settings, args))
        if args.command == "migrate":
            return _migrate(settings, args)
    except ConfigError as exc:
        _out(f"✖ {exc}")
        return EXIT_SETUP
    raise AssertionError(f"unknown command {args.command}")
