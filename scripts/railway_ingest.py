"""
Railway cron job — daily data ingestion.

Schedule: 0 7 * * *  (7:00 AM UTC daily)

Steps:
  1. seed_yesterday_games   — create game records for yesterday via NBA scoreboard
  2. ingest_yesterday_stats — ingest team + player box scores for yesterday's games
  3. seed_today_games       — create game records for today (needed by prediction cron)
  4. ingest_injuries        — refresh injury report
  5. fetch_odds_lines       — fetch Odds API game totals and player props
  6. validate_row_counts    — sanity check: logs exist for yesterday's games
"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone

import structlog

log = structlog.get_logger()


def _missing_player_logs_should_fail(strict_validation: bool) -> bool:
    """Return whether validation should make the cron exit non-zero."""
    return strict_validation


def _odds_ingest_enabled(odds_api_key: str | None) -> bool:
    """Return whether the odds step can run; it needs an Odds API key."""
    return bool((odds_api_key or "").strip())


async def main_async() -> bool:
    from sqlalchemy import func, select

    from chalk.config import settings
    from chalk.db.models import Game, Player, PlayerGameLog
    from chalk.db.session import async_session_factory
    from chalk.ingestion.injury_fetcher import ingest_injuries
    from chalk.ingestion.nba_fetcher import (
        ingest_game_boxscores_cdn,
        ingest_game_boxscores_espn,
        ingest_player_season,
        ingest_team_season,
        ingest_today_scoreboard,
    )
    from chalk.ingestion.odds_fetcher import fetch_game_totals, fetch_player_props

    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date()
    today = datetime.now(timezone.utc).date()
    failed = False
    strict_validation = settings.INGEST_STRICT_VALIDATION

    async def run_step(name, coro):
        nonlocal failed
        log.info("step_start", step=name)
        try:
            result = await coro
            log.info("step_done", step=name)
            return result
        except Exception as e:
            log.error("step_failed", step=name, error=str(e))
            failed = True
            return None

    # Each step gets its own session to avoid asyncpg state issues
    async def with_session(coro_fn):
        async with async_session_factory() as session:
            return await coro_fn(session)

    # 1. Seed game records for yesterday so subsequent steps can find them
    await run_step(
        "seed_yesterday_games",
        with_session(lambda s: ingest_today_scoreboard(s, yesterday)),
    )

    # 2. Ingest team + player box scores for yesterday's games
    # Uses fresh sessions per-call to avoid stale connections during long nba_api retries
    async def ingest_yesterday_stats(_unused_session):
        async with async_session_factory() as session:
            result = await session.execute(select(Game).where(Game.date == yesterday))
            games = result.scalars().all()

        if not games:
            log.info("no_games_yesterday", date=str(yesterday))
            return 0

        # Ingest full team season logs (one call per season covers all teams)
        seen_seasons: set[str] = set()
        team_stats_failed = False
        for game in games:
            if game.season not in seen_seasons:
                seen_seasons.add(game.season)
                try:
                    async with async_session_factory() as session:
                        tc = await ingest_team_season(session, game.season)
                    log.info("team_season_ingested", season=game.season, rows=tc)
                except Exception as e:
                    log.error("team_season_failed", season=game.season, error=str(e))
                    team_stats_failed = True

        # Ingest player game logs — use active roster for each team playing yesterday
        if team_stats_failed:
            async with async_session_factory() as session:
                team_rows, player_rows = await ingest_game_boxscores_cdn(session, games)
            if not player_rows:
                async with async_session_factory() as session:
                    team_rows, player_rows = await ingest_game_boxscores_espn(session, games)
            if player_rows:
                log.info(
                    "yesterday_stats_done",
                    player_rows=player_rows,
                    team_rows=team_rows,
                    date=str(yesterday),
                    source="fallback_boxscore",
                )
                return player_rows
            log.warning("boxscore_fallback_no_rows", date=str(yesterday), games=len(games))
            return 0

        player_count = 0
        team_ids: set[int] = set()
        for game in games:
            team_ids.add(game.home_team_id)
            team_ids.add(game.away_team_id)

        # All games on the same date share a season
        season = games[0].season

        async with async_session_factory() as session:
            p_result = await session.execute(
                select(Player.player_id)
                .where(Player.team_id.in_(team_ids))
                .where(Player.is_active.is_(True))
            )
            player_ids = [r[0] for r in p_result.all()]

        # Circuit breaker: if N consecutive players fail, nba_api is likely
        # unreachable from this IP. Fall back instead of burning hours.
        CIRCUIT_BREAKER_THRESHOLD = 3
        consecutive_failures = 0

        for index, pid in enumerate(player_ids):
            try:
                async with async_session_factory() as session:
                    pc = await ingest_player_season(session, pid, season)
                player_count += pc
                consecutive_failures = 0  # reset on success
            except Exception as e:
                consecutive_failures += 1
                log.error(
                    "player_ingest_failed",
                    player_id=pid,
                    error=str(e),
                    consecutive_failures=consecutive_failures,
                )
                if consecutive_failures >= CIRCUIT_BREAKER_THRESHOLD:
                    skipped = len(player_ids) - index - 1
                    log.warning(
                        "circuit_breaker_fallback",
                        consecutive_failures=consecutive_failures,
                        fallback="nba_cdn_boxscore",
                        skipped_players=skipped,
                    )
                    async with async_session_factory() as session:
                        team_rows, fallback_player_rows = await ingest_game_boxscores_cdn(
                            session,
                            games,
                        )
                    if not fallback_player_rows:
                        async with async_session_factory() as session:
                            team_rows, fallback_player_rows = await ingest_game_boxscores_espn(
                                session,
                                games,
                            )
                    if fallback_player_rows:
                        player_count += fallback_player_rows
                        log.info(
                            "yesterday_stats_done",
                            player_rows=player_count,
                            team_rows=team_rows,
                            date=str(yesterday),
                            source="fallback_boxscore",
                        )
                        return player_count
                    log.warning("boxscore_fallback_no_rows", date=str(yesterday), games=len(games))
                    break

        log.info("yesterday_stats_done", player_rows=player_count, date=str(yesterday))
        return player_count

    await run_step("ingest_yesterday_stats", with_session(ingest_yesterday_stats))

    # 3. Seed today's game records so the prediction cron can find them
    await run_step(
        "seed_today_games",
        with_session(lambda s: ingest_today_scoreboard(s, today)),
    )

    # 4. Refresh injury report
    async def do_ingest_injuries(session):
        count = await ingest_injuries(session)
        await session.commit()
        log.info("injuries_ingested", count=count)
        return count

    await run_step("ingest_injuries", with_session(do_ingest_injuries))

    # 5. Fetch odds lines for today's games
    async def fetch_odds_lines(session):
        if not _odds_ingest_enabled(settings.ODDS_API_KEY):
            log.info("odds_skipped_missing_api_key", date=str(today))
            return 0
        result = await session.execute(select(Game).where(Game.date == today))
        games = result.scalars().all()
        if not games:
            log.info("no_games_today_odds_skipped", date=str(today))
            return 0
        props = await fetch_player_props(session, today)
        totals = await fetch_game_totals(session, today)
        log.info(
            "odds_fetched",
            game_count=len(games),
            props=props,
            totals=totals,
            date=str(today),
        )
        return props + totals

    await run_step("fetch_odds_lines", with_session(fetch_odds_lines))

    # 6. Validate: if games existed yesterday, player logs must exist
    async def validate_row_counts(session):
        nonlocal failed
        game_result = await session.execute(
            select(func.count()).select_from(Game).where(Game.date == yesterday)
        )
        game_count = game_result.scalar()

        if game_count == 0:
            log.info("no_games_validation_skipped", date=str(yesterday))
            return

        log_result = await session.execute(
            select(func.count())
            .select_from(PlayerGameLog)
            .where(PlayerGameLog.game_date == yesterday)
        )
        log_count = log_result.scalar()

        if log_count == 0:
            log.warning(
                "validation_failed_no_player_logs",
                games=game_count,
                date=str(yesterday),
                strict_validation=strict_validation,
            )
            if _missing_player_logs_should_fail(strict_validation):
                failed = True
            return

        log.info("validation_passed", player_logs=log_count, games=game_count, date=str(yesterday))

    await run_step("validate_row_counts", with_session(validate_row_counts))

    return failed


def main():
    failed = asyncio.run(main_async())
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
