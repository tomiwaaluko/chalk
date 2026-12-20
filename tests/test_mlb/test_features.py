"""Tests for as_of_date-gated MLB rolling features (no future/same-day leakage)."""
from datetime import date, datetime

import numpy as np
import pandas as pd

from chalk.mlb.features import (
    BATTER_STATS,
    build_features_as_of,
    build_training_frame,
    feature_columns,
    load_batter_logs,
)
from chalk.mlb.models import MlbBatterGameLog, MlbGame, MlbPlayer, MlbTeam

STATS = ("h", "hr")
WINDOWS = (2, 3)


def _logs(rows):
    """rows: (game_pk, player_id, game_date, h, hr)."""
    return pd.DataFrame(
        [
            {"game_pk": pk, "player_id": pid, "team_id": 147, "game_date": d,
             "season": str(d.year), "h": h, "hr": hr}
            for pk, pid, d, h, hr in rows
        ]
    )


LOGS = _logs([
    (1, 10, date(2024, 6, 1), 1, 0),
    (2, 10, date(2024, 6, 2), 3, 1),
    (3, 10, date(2024, 6, 4), 2, 0),
    (4, 10, date(2024, 6, 4), 4, 2),   # doubleheader game 2
    (5, 10, date(2024, 6, 6), 0, 0),
    (6, 20, date(2024, 6, 2), 5, 1),
])


class TestBuildFeaturesAsOf:
    def test_excludes_same_day_and_future_games(self):
        feats = build_features_as_of(LOGS, date(2024, 6, 4), STATS, WINDOWS)
        row = feats.set_index("player_id").loc[10]
        assert row["games_prior"] == 2
        assert row["h_avg_3"] == (1 + 3) / 2
        assert row["days_rest"] == 2

    def test_datetime_cutoff_still_excludes_that_day(self):
        feats = build_features_as_of(LOGS, datetime(2024, 6, 4, 23, 0), STATS, WINDOWS)
        assert feats.set_index("player_id").loc[10, "games_prior"] == 2

    def test_player_without_history_is_absent(self):
        feats = build_features_as_of(LOGS, date(2024, 6, 2), STATS, WINDOWS)
        assert set(feats["player_id"]) == {10}

    def test_columns_match_feature_columns(self):
        feats = build_features_as_of(LOGS, date(2024, 6, 7), STATS, WINDOWS)
        assert list(feats.columns) == ["player_id", *feature_columns(STATS, WINDOWS)]


class TestBuildTrainingFrame:
    def test_first_game_has_no_history(self):
        frame = build_training_frame(LOGS, STATS, WINDOWS)
        first = frame[frame["game_pk"] == 1].iloc[0]
        assert first["games_prior"] == 0
        assert np.isnan(first["h_avg_2"])

    def test_doubleheader_game_two_does_not_see_game_one(self):
        frame = build_training_frame(LOGS, STATS, WINDOWS).set_index("game_pk")
        cols = feature_columns(STATS, WINDOWS)
        pd.testing.assert_series_equal(
            frame.loc[3, cols], frame.loc[4, cols], check_names=False
        )
        assert frame.loc[4, "games_prior"] == 2

    def test_window_uses_only_prior_dates(self):
        frame = build_training_frame(LOGS, STATS, WINDOWS).set_index("game_pk")
        # Game 5 (6/6) sees 6/1, 6/2 and both 6/4 games; window 2 = the 6/4 pair.
        assert frame.loc[5, "h_avg_2"] == (2 + 4) / 2
        assert frame.loc[5, "games_prior"] == 4

    def test_matches_inference_path_for_every_row(self):
        frame = build_training_frame(LOGS, STATS, WINDOWS)
        cols = feature_columns(STATS, WINDOWS)
        for _, row in frame[frame["games_prior"] > 0].iterrows():
            live = build_features_as_of(LOGS, row["game_date"], STATS, WINDOWS)
            live_row = live.set_index("player_id").loc[row["player_id"], cols]
            np.testing.assert_allclose(
                row[cols].to_numpy(dtype=float), live_row.to_numpy(dtype=float)
            )

    def test_does_not_mutate_input(self):
        before = LOGS.copy()
        build_training_frame(LOGS, STATS, WINDOWS)
        pd.testing.assert_frame_equal(LOGS, before)


class TestLoadBatterLogs:
    async def test_loads_only_games_before_as_of_date(self, session):
        session.add(MlbTeam(team_id=147, name="New York Yankees", abbreviation="NYY"))
        session.add(MlbPlayer(player_id=543305, name="Aaron Judge", team_id=147, position="RF"))
        for pk, d in ((1001, date(2024, 6, 1)), (1002, date(2024, 6, 2))):
            session.add(MlbGame(
                game_pk=pk, date=d, season="2024", game_type="R",
                home_team_id=147, away_team_id=147, status="Final",
            ))
            session.add(MlbBatterGameLog(
                game_pk=pk, player_id=543305, team_id=147, game_date=d, season="2024",
                ab=4, r=1, h=2, doubles=0, triples=0, hr=1, rbi=2, bb=0, so=1,
                sb=0, cs=0, hbp=0, total_bases=5, plate_appearances=4, position="RF",
            ))
        await session.commit()

        logs = await load_batter_logs(session, date(2024, 6, 2))

        assert list(logs["game_pk"]) == [1001]
        assert set(BATTER_STATS) <= set(logs.columns)
