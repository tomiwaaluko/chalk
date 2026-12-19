"""Bulk training features must match the serving definitions and never leak."""
import numpy as np
import pandas as pd
import pytest

from chalk.features.bulk import (
    rolling_split_avg,
    rolling_trend_slope,
    usage_rate_from_averages,
)
from chalk.features.rolling import compute_trend_slope


def _frame(n: int = 30, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rows = []
    for pid in (1, 2):
        dates = pd.date_range("2024-01-01", periods=n, freq="2D")
        for i, d in enumerate(dates):
            rows.append({
                "player_id": pid,
                "game_date": d,
                "is_home": int(rng.integers(0, 2)),
                "pts": float(rng.integers(0, 40)),
            })
    # Shuffle so the helpers cannot rely on input order.
    return pd.DataFrame(rows).sample(frac=1.0, random_state=seed).reset_index(drop=True)


def _serving_split(df: pd.DataFrame, row: pd.Series, home: int, window: int) -> float:
    """Reference: what get_rolling_avg_split returns for this row."""
    prior = df[
        (df["player_id"] == row["player_id"])
        & (df["game_date"] < row["game_date"])
        & (df["is_home"] == home)
    ].sort_values("game_date", ascending=False).head(window)
    return float(prior["pts"].mean()) if len(prior) else 0.0


def _serving_trend(df: pd.DataFrame, row: pd.Series, window: int) -> float:
    """Reference: what get_stat_trend returns for this row."""
    prior = df[
        (df["player_id"] == row["player_id"]) & (df["game_date"] < row["game_date"])
    ].sort_values("game_date", ascending=False).head(window)
    return compute_trend_slope(list(prior.sort_values("game_date")["pts"]))


@pytest.mark.parametrize("home", [1, 0])
def test_split_avg_matches_serving_definition(home):
    df = _frame()
    got = rolling_split_avg(df, "pts", df["is_home"] == home, window=10)
    for idx, row in df.iterrows():
        assert got.loc[idx] == pytest.approx(_serving_split(df, row, home, 10))


def test_split_avg_uses_last_n_games_at_location_not_last_n_overall():
    # 12 home games then 12 away games: the last 10 games overall hold no home
    # game, but serving still returns the last 10 home games.
    dates = pd.date_range("2024-01-01", periods=25, freq="2D")
    df = pd.DataFrame({
        "player_id": 1,
        "game_date": dates,
        "is_home": [1] * 12 + [0] * 13,
        "pts": [20.0] * 12 + [5.0] * 13,
    })
    got = rolling_split_avg(df, "pts", df["is_home"] == 1, window=10)
    assert got.iloc[-1] == pytest.approx(20.0)


def test_trend_slope_matches_serving_definition():
    df = _frame()
    got = rolling_trend_slope(df, "pts", window=10)
    for idx, row in df.iterrows():
        assert got.loc[idx] == pytest.approx(_serving_trend(df, row, 10), abs=1e-9)


def test_trend_slope_zero_with_fewer_than_three_prior_games():
    df = _frame(n=5)
    got = rolling_trend_slope(df, "pts", window=10)
    ordered = df.sort_values(["player_id", "game_date"])
    for _, grp in ordered.groupby("player_id"):
        assert list(got.loc[grp.index[:3]]) == [0.0, 0.0, 0.0]


def test_no_leakage_from_current_or_future_games():
    df = _frame()
    cutoff = df["game_date"].sort_values().iloc[len(df) // 2]
    changed = df.copy()
    future = changed["game_date"] >= cutoff
    changed.loc[future, "pts"] = changed.loc[future, "pts"] + 1000.0

    at_or_before = df["game_date"] <= cutoff
    for home in (1, 0):
        base = rolling_split_avg(df, "pts", df["is_home"] == home)
        after = rolling_split_avg(changed, "pts", changed["is_home"] == home)
        pd.testing.assert_series_equal(base[at_or_before], after[at_or_before])

    base = rolling_trend_slope(df, "pts")
    after = rolling_trend_slope(changed, "pts")
    pd.testing.assert_series_equal(base[at_or_before], after[at_or_before])


def test_usage_rate_matches_serving_formula():
    # Serving: (total_fga + 0.44*total_fta + total_tov) / total_min * 36
    fga, fta, tov, mins = [10, 20, 15], [4, 6, 2], [2, 3, 1], [30, 36, 24]
    expected = (sum(fga) + 0.44 * sum(fta) + sum(tov)) / sum(mins) * 36
    got = usage_rate_from_averages(
        pd.Series([np.mean(fga)]), pd.Series([np.mean(fta)]),
        pd.Series([np.mean(tov)]), pd.Series([np.mean(mins)]),
    )
    assert got.iloc[0] == pytest.approx(expected)


def test_usage_rate_zero_minutes_and_no_history():
    got = usage_rate_from_averages(
        pd.Series([5.0, np.nan]), pd.Series([1.0, np.nan]),
        pd.Series([1.0, np.nan]), pd.Series([0.0, np.nan]),
    )
    assert got.iloc[0] == 0.0
    assert np.isnan(got.iloc[1])


def test_output_aligned_to_input_index():
    df = _frame()
    got = rolling_trend_slope(df, "pts")
    assert list(got.index) == list(df.index)
    assert not got.isna().any()
