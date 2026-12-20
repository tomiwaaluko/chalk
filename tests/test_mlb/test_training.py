"""Tests for MLB walk-forward evaluation (never random k-fold)."""
import numpy as np
import pandas as pd
from sklearn.linear_model import LinearRegression

from chalk.mlb.training import evaluate_stat, walk_forward_splits


class TestWalkForwardSplits:
    def test_train_seasons_always_precede_validation(self):
        splits = walk_forward_splits(["2021", "2019", "2020", "2022"], min_train_seasons=2)
        assert splits == [(["2019", "2020"], "2021"), (["2019", "2020", "2021"], "2022")]
        for train, valid in splits:
            assert all(s < valid for s in train)

    def test_too_few_seasons_yields_no_splits(self):
        assert walk_forward_splits(["2024"], min_train_seasons=1) == []


class TestEvaluateStat:
    def _frame(self):
        rng = np.random.default_rng(0)
        n = 300
        x = rng.uniform(0, 3, n)
        return pd.DataFrame({
            "season": np.repeat(["2019", "2020", "2021"], n // 3),
            "h_avg_10": x,
            "games_prior": 10.0,
            "h": 2 * x + rng.normal(0, 0.1, n),
        })

    def test_reports_model_and_baseline_mae_per_split(self):
        frame = self._frame()
        results = evaluate_stat(
            frame, "h", ["h_avg_10"], walk_forward_splits(frame["season"], 1),
            LinearRegression, baseline_col="h_avg_10",
        )
        assert [r["valid_season"] for r in results] == ["2020", "2021"]
        assert results[0]["train_seasons"] == "2019-2019"
        assert all(r["mae_model"] < r["mae_baseline"] for r in results)

    def test_skips_rows_without_enough_history(self):
        frame = self._frame()
        frame.loc[frame["season"] == "2021", "games_prior"] = 1.0
        results = evaluate_stat(
            frame, "h", ["h_avg_10"], walk_forward_splits(frame["season"], 2),
            LinearRegression, baseline_col="h_avg_10", min_games_prior=5,
        )
        assert results == []
