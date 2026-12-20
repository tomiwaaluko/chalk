"""Tests for the daily box-score fallback: per-game CDN -> ESPN, and player team refresh."""
from contextlib import asynccontextmanager
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from chalk.db.models import Player, PlayerGameLog, Team
from chalk.ingestion import nba_fetcher
from chalk.ingestion.nba_fetcher import (
    ingest_game_boxscores_cdn,
    ingest_game_boxscores_espn,
    ingest_game_boxscores_with_fallback,
    sync_player_teams_from_logs,
)

LAL, GSW, BOS = 1610612747, 1610612744, 1610612738
TRADED, STAYED, NO_LOGS = 900001, 900002, 900003


def _player_row(game_id: str, player_id: int, team_id: int, game_date: date) -> dict:
    return {
        "game_id": game_id, "player_id": player_id, "team_id": team_id,
        "game_date": game_date, "season": "2025-26", "min_played": 30.0,
        "pts": 10, "reb": 5, "ast": 5, "stl": 1, "blk": 0, "to_committed": 2,
        "fg3m": 1, "fg3a": 3, "fgm": 4, "fga": 9, "ftm": 1, "fta": 2,
        "plus_minus": 3, "starter": True,
    }


def _game(game_id: str, game_date: date = date(2026, 3, 1), home: int = GSW, away: int = BOS):
    return MagicMock(game_id=game_id, date=game_date, season="2025-26",
                     home_team_id=home, away_team_id=away)


async def _team_of(session, player_id: int) -> int:
    result = await session.execute(select(Player.team_id).where(Player.player_id == player_id))
    return result.scalar_one()


@pytest.fixture
async def roster_db(session):
    session.add_all(
        Team(team_id=team_id, name=name, abbreviation=abbr, conference="West",
             division="Pacific", city=name)
        for team_id, name, abbr in [(LAL, "Lakers", "LAL"), (GSW, "Warriors", "GSW"), (BOS, "Celtics", "BOS")]
    )
    session.add_all(
        Player(player_id=player_id, name=name, team_id=LAL, position="G", is_active=True)
        for player_id, name in [(TRADED, "Traded Guard"), (STAYED, "Loyal Guard"), (NO_LOGS, "New Guard")]
    )
    await session.commit()
    return session


class TestSyncPlayerTeamsFromLogs:
    async def test_team_follows_the_most_recent_stored_game(self, roster_db):
        roster_db.add_all([
            PlayerGameLog(**_player_row("0022500100", TRADED, LAL, date(2025, 11, 1))),
            PlayerGameLog(**_player_row("0022500900", TRADED, GSW, date(2026, 3, 1))),
            PlayerGameLog(**_player_row("0022500900", STAYED, LAL, date(2026, 3, 1))),
        ])
        await roster_db.flush()

        updated = await sync_player_teams_from_logs(roster_db, [TRADED, STAYED, NO_LOGS, 424242])
        await roster_db.commit()

        assert updated == 1
        assert await _team_of(roster_db, TRADED) == GSW
        assert await _team_of(roster_db, STAYED) == LAL
        assert await _team_of(roster_db, NO_LOGS) == LAL

    async def test_older_game_written_later_does_not_restore_a_former_team(self, roster_db):
        roster_db.add(PlayerGameLog(**_player_row("0022500900", TRADED, GSW, date(2026, 3, 1))))
        await roster_db.flush()
        assert await sync_player_teams_from_logs(roster_db, [TRADED]) == 1

        # The November game with his old team is stored after the March one.
        roster_db.add(PlayerGameLog(**_player_row("0022500100", TRADED, LAL, date(2025, 11, 1))))
        await roster_db.flush()

        assert await sync_player_teams_from_logs(roster_db, [TRADED]) == 0
        assert await _team_of(roster_db, TRADED) == GSW

    async def test_team_zero_is_never_stored(self, roster_db):
        roster_db.add(PlayerGameLog(**_player_row("0022500900", TRADED, 0, date(2026, 3, 1))))
        await roster_db.flush()

        assert await sync_player_teams_from_logs(roster_db, [TRADED]) == 0
        assert await _team_of(roster_db, TRADED) == LAL


class TestEspnIngestRefreshesExistingPlayers:
    """ingest_game_boxscores_espn must move a traded player who already has a players row."""

    async def _ingest(self, session, game, player_rows):
        with (
            patch.object(nba_fetcher, "_fetch_boxscore_espn", AsyncMock(return_value={})),
            patch.object(
                nba_fetcher, "_build_rows_from_espn_boxscore", MagicMock(return_value=([], player_rows))
            ),
        ):
            return await ingest_game_boxscores_espn(session, [game])

    async def test_traded_player_gets_his_new_team(self, roster_db):
        game = _game("401910117")
        rows = [_player_row(game.game_id, TRADED, GSW, game.date)]

        assert await self._ingest(roster_db, game, rows) == (0, 1)

        assert await _team_of(roster_db, TRADED) == GSW

    async def test_late_ingest_of_an_older_game_keeps_the_current_team(self, roster_db):
        march = _game("401910900", date(2026, 3, 1))
        await self._ingest(roster_db, march, [_player_row(march.game_id, TRADED, GSW, march.date)])

        november = _game("401910100", date(2025, 11, 1), home=LAL)
        await self._ingest(
            roster_db, november, [_player_row(november.game_id, TRADED, LAL, november.date)]
        )

        assert await _team_of(roster_db, TRADED) == GSW


class TestCdnReportsFailedGames:
    async def test_failed_and_non_nba_games_are_collected(self):
        served, broken, empty, espn_only = (
            _game("0022500901"), _game("0022500902"), _game("0022500903"), _game("401910117"),
        )
        payloads = {served.game_id: {"ok": True}, empty.game_id: {"ok": False}}

        async def _fetch(game_id):
            if game_id not in payloads:
                raise RuntimeError("cdn 403")
            return payloads[game_id]

        def _build(payload, game_date, season):
            if not payload["ok"]:
                return [], []
            return [{"team": 1}, {"team": 2}], [_player_row(served.game_id, TRADED, GSW, game_date)]

        fetch = AsyncMock(side_effect=_fetch)
        failed: list = []
        with (
            patch.object(nba_fetcher, "_fetch_boxscore_cdn", fetch),
            patch.object(nba_fetcher, "_build_rows_from_live_boxscore", _build),
            patch.object(nba_fetcher, "upsert_player", AsyncMock()),
            patch.object(nba_fetcher, "upsert_team_game_logs", AsyncMock(return_value=2)),
            patch.object(nba_fetcher, "upsert_player_game_logs", AsyncMock(return_value=1)),
        ):
            counts = await ingest_game_boxscores_cdn(
                AsyncMock(), [served, broken, empty, espn_only], failed
            )

        assert counts == (2, 1)
        assert failed == [broken, empty, espn_only]
        # The CDN has no feed for an ESPN event ID, so it is never requested.
        assert [call.args[0] for call in fetch.await_args_list] == [
            served.game_id, broken.game_id, empty.game_id,
        ]


class TestBoxscoreFallbackIsPerGame:
    @staticmethod
    def _session_factory():
        sessions: list = []

        @asynccontextmanager
        async def factory():
            session = MagicMock(name=f"session-{len(sessions)}")
            sessions.append(session)
            yield session

        return factory, sessions

    @staticmethod
    def _cdn(counts: tuple[int, int], failing: list):
        async def cdn(session, games, failed_games=None):
            failed_games.extend(failing)
            return counts

        return AsyncMock(side_effect=cdn)

    async def test_espn_covers_the_game_the_cdn_missed_on_a_mixed_slate(self):
        served, broken, espn_only = _game("0022500901"), _game("0022500902"), _game("401910117")
        factory, sessions = self._session_factory()
        # The CDN returns a positive aggregate count even though two games are missing.
        cdn = self._cdn((2, 21), [broken, espn_only])
        espn = AsyncMock(return_value=(4, 43))

        with (
            patch.object(nba_fetcher, "ingest_game_boxscores_cdn", cdn),
            patch.object(nba_fetcher, "ingest_game_boxscores_espn", espn),
        ):
            counts = await ingest_game_boxscores_with_fallback(factory, [served, broken, espn_only])

        assert counts == (6, 64)
        espn.assert_awaited_once()
        assert espn.await_args.args[1] == [broken, espn_only]
        # One session per source.
        assert len(sessions) == 2
        assert espn.await_args.args[0] is sessions[1]

    async def test_espn_is_not_called_when_the_cdn_served_every_game(self):
        games = [_game("0022500901"), _game("0022500902")]
        factory, sessions = self._session_factory()
        espn = AsyncMock(return_value=(0, 0))

        with (
            patch.object(nba_fetcher, "ingest_game_boxscores_cdn", self._cdn((4, 42), [])),
            patch.object(nba_fetcher, "ingest_game_boxscores_espn", espn),
        ):
            counts = await ingest_game_boxscores_with_fallback(factory, games)

        assert counts == (4, 42)
        espn.assert_not_awaited()
        assert len(sessions) == 1

    async def test_espn_takes_the_whole_slate_when_the_cdn_is_down(self):
        games = [_game("0022500901"), _game("0022500902")]
        factory, _ = self._session_factory()
        espn = AsyncMock(return_value=(4, 40))

        with (
            patch.object(nba_fetcher, "ingest_game_boxscores_cdn", self._cdn((0, 0), games)),
            patch.object(nba_fetcher, "ingest_game_boxscores_espn", espn),
        ):
            counts = await ingest_game_boxscores_with_fallback(factory, games)

        assert counts == (4, 40)
        assert espn.await_args.args[1] == games
