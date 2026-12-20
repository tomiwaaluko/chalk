"""Tests for the injury context attached to player predictions."""
from datetime import date

import pytest

from chalk.db.models import Injury, Player, Team
from chalk.predictions.player import _get_injury_context

LAKERS_ID = 1610612747
AS_OF = date(2024, 1, 15)
LEBRON, DAVIS, REAVES, RUSSELL = 2544, 203076, 1630559, 1626156


@pytest.fixture
async def roster_db(session):
    session.add(
        Team(
            team_id=LAKERS_ID,
            name="Los Angeles Lakers",
            abbreviation="LAL",
            conference="West",
            division="Pacific",
            city="Los Angeles",
        )
    )
    session.add_all(
        Player(player_id=pid, name=name, team_id=LAKERS_ID, position="G", is_active=True)
        for pid, name in [
            (LEBRON, "LeBron James"),
            (DAVIS, "Anthony Davis"),
            (REAVES, "Austin Reaves"),
            (RUSSELL, "D'Angelo Russell"),
        ]
    )
    await session.commit()
    return session


async def _report(session, player_id: int, status: str) -> None:
    session.add(
        Injury(player_id=player_id, report_date=AS_OF, status=status, description="", source="test")
    )
    await session.commit()


class TestInjuryContextStatusNormalization:
    @pytest.mark.parametrize("status", ["Out", "out", "OUT", " Out "])
    async def test_out_teammate_counts_regardless_of_casing(self, roster_db, status):
        await _report(roster_db, DAVIS, status)

        ctx = await _get_injury_context(roster_db, LEBRON, LAKERS_ID, AS_OF)

        assert ctx.absent_teammates == ["Anthony Davis"]
        assert ctx.opportunity_adjustment == 1.05

    async def test_questionable_teammate_is_not_absent(self, roster_db):
        await _report(roster_db, DAVIS, "QUESTIONABLE")
        await _report(roster_db, REAVES, "Doubtful")

        ctx = await _get_injury_context(roster_db, LEBRON, LAKERS_ID, AS_OF)

        assert ctx.absent_teammates == []
        assert ctx.opportunity_adjustment == 1.0

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            ("OUT", "out"),
            ("out", "out"),
            ("QUESTIONABLE", "questionable"),
            (" Doubtful ", "questionable"),
            ("Probable", "active"),
        ],
    )
    async def test_own_status_is_normalized(self, roster_db, status, expected):
        await _report(roster_db, LEBRON, status)

        ctx = await _get_injury_context(roster_db, LEBRON, LAKERS_ID, AS_OF)

        assert ctx.player_status == expected
