"""Ingest the current season's team + player game logs for recent games.

Fetches the current season (derived from today's date, or --season) from nba_api,
upserts into the database, and prints a summary of new game IDs to use
in the dashboard.

Needs stats.nba.com to be reachable. When it is not, use
scripts/backfill_espn_game_logs.py instead.

Usage:
    python scripts/ingest_recent.py
    python scripts/ingest_recent.py --season 2025-26
"""
import argparse
import asyncio
import json
import re
import sys
from datetime import date, timedelta

import structlog
from nba_api.stats.static import players as nba_players
from sqlalchemy import text

from chalk.db.session import async_session_factory
from chalk.ingestion.nba_fetcher import (
    _season_from_date,
    ingest_player_season,
    ingest_team_season,
)
from chalk.ingestion.seed import seed_teams

log = structlog.get_logger()

INTER_REQUEST_DELAY = 2.5
_SEASON_PATTERN = re.compile(r"^(\d{4})-(\d{2})$")


def current_season(today: date | None = None) -> str:
    """NBA season label for a date, e.g. 2026-12-19 -> "2026-27"."""
    return _season_from_date(today or date.today())


def _season_arg(value: str) -> str:
    match = _SEASON_PATTERN.match(value)
    if not match or (int(match.group(1)) + 1) % 100 != int(match.group(2)):
        raise argparse.ArgumentTypeError(f"season must look like 2026-27, got {value!r}")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ingest one season's team and player game logs from nba_api.")
    parser.add_argument(
        "--season", type=_season_arg, default=None,
        help="season label such as 2026-27 (default: the season containing today)",
    )
    return parser.parse_args(argv)


async def main(season: str) -> int:
    """Ingest ``season``. Returns the number of players whose ingest failed."""
    print(f"Ingesting {season} season data...")

    async with async_session_factory() as session:
        await seed_teams(session)

        # 1. Team game logs (gets all games + scores for the full season)
        print("\n[1/2] Team game logs...")
        try:
            count = await ingest_team_season(session, season)
            print(f"  Upserted {count} team game log rows")
        except Exception as e:
            await session.rollback()
            log.error("team_season_failed", season=season, error=str(e))
            print(f"  Team ingest error: {e}")

    await asyncio.sleep(INTER_REQUEST_DELAY)

    # 2. Player game logs — only active players
    all_active = nba_players.get_active_players()
    print(f"\n[2/2] Player game logs ({len(all_active)} active players)...")
    ingested = 0
    failed = 0
    for i, player in enumerate(all_active, 1):
        # A fresh session per player: a failed upsert must not poison the next player's
        # transaction. No team_id is passed — ingest_player_season takes the team from the
        # player's own game log and refuses to store the "unknown team" sentinel 0.
        try:
            async with async_session_factory() as session:
                count = await ingest_player_season(
                    session, player["id"], season, player_name=player["full_name"],
                )
            if count > 0:
                ingested += 1
        except Exception as e:
            # Continue past individual player failures - one bad response
            # should not abort a 500-player backfill - but say so. Silently
            # swallowing this made a run that ingested nothing look
            # identical to a successful one.
            failed += 1
            log.error("player_ingest_failed", player_id=player["id"], season=season, error=str(e))
            print(f"  ! {player['full_name']} ({player['id']}): {e}")
        if i % 50 == 0 or i == len(all_active):
            print(f"  {i}/{len(all_active)} players processed ({ingested} with data, {failed} failed)")
        await asyncio.sleep(INTER_REQUEST_DELAY)

    # 3. Show recent games now in DB
    cutoff = date.today() - timedelta(days=7)
    async with async_session_factory() as session:
        # Bound parameters, not an f-string. Both values are internal today
        # (a derived season label and date.today()), so this was not exploitable -
        # but it was the only raw-SQL f-string in the repo, and that shape is
        # exactly what gets copied into a place where the inputs are not.
        r = await session.execute(
            text("""
                SELECT g.game_id, g.date, ht.abbreviation, at.abbreviation,
                       count(pl.player_id) as players
                FROM games g
                JOIN teams ht ON ht.team_id = g.home_team_id
                JOIN teams at ON at.team_id = g.away_team_id
                LEFT JOIN player_game_logs pl ON pl.game_id = g.game_id
                WHERE g.season = :season
                  AND g.date >= :cutoff
                GROUP BY g.game_id, g.date, ht.abbreviation, at.abbreviation
                ORDER BY g.date DESC
                LIMIT 15
            """),
            {"season": season, "cutoff": cutoff},
        )
        rows = r.fetchall()
    print(f"\nRecent {season} games now in DB (last 7 days):")
    for row in rows:
        print(f"  {row[1]}  {row[2]} vs {row[3]}  game_id={row[0]}  ({row[4]} player logs)")

    if rows:
        print("\nUpdate DEMO_GAME_IDS in dashboard/src/App.tsx to:")
        ids = [row[0] for row in rows[:3]]
        print(f'  const DEMO_GAME_IDS = {json.dumps(ids)};')

    if failed:
        print(f"\n{failed} player(s) failed — see player_ingest_failed log lines above.")
    return failed


if __name__ == "__main__":
    args = parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    failures = asyncio.run(main(args.season or current_season()))
    sys.exit(1 if failures else 0)
