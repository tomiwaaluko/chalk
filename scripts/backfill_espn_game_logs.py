"""Catch the database up on games, team logs and player logs from ESPN's public API.

For when the daily ingest has been off and stats.nba.com / cdn.nba.com are unreachable.
Needs no API key. Never touches injuries, odds or predictions.

The default is a READ-ONLY dry run: it opens a read-only transaction, reads the current
state, fetches ESPN, and prints what it would write. Nothing is written without --apply.

    # 1. dry run (read-only). Start defaults to 3 days before the latest stored player log.
    python -m scripts.backfill_espn_game_logs

    # 2. write, once the dry run looks right
    python -m scripts.backfill_espn_game_logs --apply

    # explicit range
    python -m scripts.backfill_espn_game_logs --start 2026-05-17 --end 2026-12-18 --apply

Safe to re-run: every write is INSERT ... ON CONFLICT, existing player rows are left alone,
and games are matched to stored rows by date and teams, so an existing NBA-ID game is
reused and never duplicated under an ESPN ID. See chalk/ingestion/espn_backfill.py.

If a run leaves a date incomplete (a failed fetch or write, a skipped game, an unresolved
player) it exits 2 and remembers the earliest such date: the next run without --start
resumes from there, not from the latest stored log.

Exit code: 0 clean, 2 finished with problems listed in the report, 1 could not run.
"""
import argparse
import asyncio
import json
import sys
import warnings
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import structlog


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill NBA games and game logs from ESPN (dry run unless --apply)."
    )
    parser.add_argument(
        "--start", type=date.fromisoformat,
        help="first game date, YYYY-MM-DD (default: 3 days before the latest stored player log, "
        "or the earliest date an earlier run left incomplete)",
    )
    parser.add_argument(
        "--end", type=date.fromisoformat,
        help="last game date, YYYY-MM-DD (default: yesterday, US Eastern)",
    )
    parser.add_argument("--apply", action="store_true", help="write to the database (default: read-only dry run)")
    parser.add_argument(
        "--overwrite", action="store_true",
        help="with --apply: replace existing team/player log rows with ESPN's numbers "
        "(default: only insert missing rows and repair zero-point team rows)",
    )
    parser.add_argument(
        "--skip-boxscores", action="store_true",
        help="dry run only: skip the per-game box-score fetch (faster, but row counts and "
        "unresolved players are not checked)",
    )
    parser.add_argument(
        "--seed-teams", action="store_true",
        help="with --apply: upsert the 30 teams first if any are missing (fresh local databases)",
    )
    parser.add_argument("--concurrency", type=int, default=4, help="parallel ESPN requests (default 4)")
    parser.add_argument("--report-json", type=Path, help="also write the full report as JSON to this path")
    args = parser.parse_args(argv)
    if args.overwrite and not args.apply:
        parser.error("--overwrite only makes sense with --apply")
    if args.skip_boxscores and args.apply:
        parser.error("--skip-boxscores is for dry runs; --apply needs the box scores")
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    return args


def _describe_target(database_url: str) -> str:
    """Host, port and database name only - never the user or password."""
    parts = urlsplit(database_url)
    return f"{parts.hostname or '?'}:{parts.port or 5432}/{parts.path.lstrip('/') or '?'}"


async def _run(args: argparse.Namespace) -> int:
    from chalk.config import settings
    from chalk.db.session import engine
    from chalk.ingestion.espn_backfill import (
        BackfillOptions,
        redact,
        render_report,
        report_to_json,
        run_backfill,
    )

    print(f"database: {_describe_target(settings.DATABASE_URL)}", file=sys.stderr)
    options = BackfillOptions(
        start=args.start,
        end=args.end,
        apply=args.apply,
        overwrite=args.overwrite,
        fetch_boxscores=not args.skip_boxscores,
        seed_teams=args.seed_teams,
        concurrency=args.concurrency,
    )
    try:
        report = await run_backfill(engine, options)
    except Exception as exc:
        # Driver errors can echo the DSN; print a redacted one-liner, not the traceback.
        print(f"backfill could not run: {type(exc).__name__}: {redact(str(exc))[:500]}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()

    print(render_report(report))
    if args.report_json:
        args.report_json.write_text(json.dumps(report_to_json(report), indent=2), encoding="utf-8")
        print(f"\nJSON report: {args.report_json}", file=sys.stderr)
    if report.aborted:
        return 1
    return 2 if report.has_issues else 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    # Keep stdout for the report; structured logs (retries, unmapped players) go to stderr.
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.platform == "win32":
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
