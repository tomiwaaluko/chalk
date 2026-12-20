"""Tests for game upserts in chalk.ingestion.seed."""
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from chalk.db.models import Game, Team
from chalk.ingestion import seed
from chalk.ingestion.seed import upsert_games

LAKERS_ID = 1610612747
WARRIORS_ID = 1610612744
GAME_DATE = date(2024, 1, 15)
NBA_GAME_ID = "0022300001"
ESPN_GAME_ID = "401585001"


def _game_row(game_id: str, **overrides) -> dict:
    row = {
        "game_id": game_id,
        "date": GAME_DATE,
        "season": "2023-24",
        "home_team_id": LAKERS_ID,
        "away_team_id": WARRIORS_ID,
        "is_playoffs": False,
    }
    row.update(overrides)
    return row


def _team(team_id: int, name: str, abbreviation: str) -> Team:
    return Team(
        team_id=team_id,
        name=name,
        abbreviation=abbreviation,
        conference="West",
        division="Pacific",
        city=name,
    )


async def _game_ids(session) -> list[str]:
    result = await session.execute(select(Game.game_id).order_by(Game.game_id))
    return list(result.scalars().all())


@pytest.fixture
async def teams_db(session):
    session.add_all([_team(LAKERS_ID, "Lakers", "LAL"), _team(WARRIORS_ID, "Warriors", "GSW")])
    await session.commit()
    return session


class TestUpsertGames:
    async def test_inserts_then_updates_without_duplicating(self, teams_db):
        await upsert_games(teams_db, [_game_row(NBA_GAME_ID, status="scheduled")])
        await upsert_games(teams_db, [_game_row(NBA_GAME_ID, status="final")])
        # A re-ingest that omits status must not wipe the stored one.
        await upsert_games(teams_db, [_game_row(NBA_GAME_ID)])
        await teams_db.commit()

        assert await _game_ids(teams_db) == [NBA_GAME_ID]
        game = await teams_db.get(Game, NBA_GAME_ID)
        assert game.status == "final"

    async def test_new_game_without_status_gets_the_default(self, teams_db):
        await upsert_games(teams_db, [_game_row(NBA_GAME_ID)])
        await teams_db.commit()

        game = await teams_db.get(Game, NBA_GAME_ID)
        assert game.status == "scheduled"

    async def test_mixed_batch_updates_only_rows_that_carry_a_status(self, teams_db):
        other_id, other_date = "0022300002", date(2024, 1, 16)
        await upsert_games(
            teams_db,
            [_game_row(NBA_GAME_ID, status="final"), _game_row(other_id, date=other_date, status="final")],
        )
        await upsert_games(
            teams_db,
            [_game_row(NBA_GAME_ID), _game_row(other_id, date=other_date, status="postponed")],
        )
        await teams_db.commit()

        assert (await teams_db.get(Game, NBA_GAME_ID)).status == "final"
        assert (await teams_db.get(Game, other_id)).status == "postponed"

    async def test_same_matchup_under_another_id_is_skipped(self, teams_db):
        await upsert_games(teams_db, [_game_row(NBA_GAME_ID)])
        await upsert_games(teams_db, [_game_row(ESPN_GAME_ID)])
        await teams_db.commit()

        assert await _game_ids(teams_db) == [NBA_GAME_ID]


class TestUpsertGamesMatchupRace:
    """A concurrent ingest commits the matchup between the pre-check and the insert."""

    @pytest.fixture
    def stale_first_check(self, monkeypatch):
        """Make the first pre-check miss the existing row, as a racing writer would."""
        real_filter = seed._filter_new_matchups
        calls = []

        async def _filter(session, game_rows):
            calls.append(game_rows)
            if len(calls) == 1:
                return list(game_rows)
            return await real_filter(session, game_rows)

        monkeypatch.setattr(seed, "_filter_new_matchups", _filter)
        return calls

    async def test_conflict_is_retried_and_keeps_the_callers_transaction(
        self, teams_db, stale_first_check
    ):
        await upsert_games(teams_db, [_game_row(NBA_GAME_ID)])
        await teams_db.commit()
        # Uncommitted work the caller did before this upsert in the same transaction.
        teams_db.add(_team(1610612738, "Celtics", "BOS"))
        await teams_db.flush()
        stale_first_check.clear()

        await upsert_games(
            teams_db,
            [_game_row(ESPN_GAME_ID), _game_row("0022300002", date=date(2024, 1, 16))],
        )
        await teams_db.commit()

        assert len(stale_first_check) == 2
        # The racing duplicate is dropped; the rest of the batch still lands.
        assert await _game_ids(teams_db) == [NBA_GAME_ID, "0022300002"]
        assert await teams_db.get(Team, 1610612738) is not None

    async def test_persistent_conflict_is_raised(self, teams_db, monkeypatch):
        async def _never_filters(session, game_rows):
            return list(game_rows)

        await upsert_games(teams_db, [_game_row(NBA_GAME_ID)])
        await teams_db.commit()
        monkeypatch.setattr(seed, "_filter_new_matchups", _never_filters)

        with pytest.raises(IntegrityError):
            await upsert_games(teams_db, [_game_row(ESPN_GAME_ID)])

        await teams_db.rollback()
        assert await _game_ids(teams_db) == [NBA_GAME_ID]
