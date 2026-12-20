"""Bulk (pandas) feature helpers that match the serving-time SQL features.

`scripts/train_all.py` builds the training matrix in pandas while live
predictions use the per-player SQL functions in `chalk/features/rolling.py`.
Two features share a name across both paths but were computed differently
(train/serve skew). The helpers here reproduce the serving definitions.

Leakage rule: every value for a row uses only that player's rows that come
strictly earlier in time (game_date < as_of_date). The current row is never
included.
"""
import numpy as np
import pandas as pd

from chalk.features.rolling import compute_trend_slope

PLAYER_COL = "player_id"
DATE_COL = "game_date"


def _sorted(df: pd.DataFrame) -> pd.DataFrame:
    return df.sort_values([PLAYER_COL, DATE_COL], kind="mergesort")


def rolling_split_avg(
    df: pd.DataFrame,
    col: str,
    location_mask: pd.Series,
    window: int = 10,
) -> pd.Series:
    """Average of `col` over the player's last `window` games at one location.

    Matches `get_rolling_avg_split`: the window counts games at that location
    only (last 10 home games), not home games inside the last 10 games overall.
    Returns 0.0 when the player has no earlier game at that location.
    """
    ordered = _sorted(df)
    mask = location_mask.reindex(ordered.index).fillna(False).astype(bool)
    players = ordered[PLAYER_COL]

    at_location = ordered.loc[mask]
    # Average over the last `window` games at this location, current one included.
    inclusive = (
        at_location.groupby(PLAYER_COL)[col]
        .rolling(window, min_periods=1)
        .mean()
        .reset_index(level=0, drop=True)
    )

    carried = pd.Series(np.nan, index=ordered.index, dtype="float64")
    carried.loc[inclusive.index] = inclusive
    # Carry the latest value forward, then shift one row so the current game
    # is excluded (as_of_date gate).
    carried = carried.groupby(players).ffill()
    carried = carried.groupby(players).shift(1)
    return carried.fillna(0.0).reindex(df.index)


def usage_rate_from_averages(
    fga_avg: pd.Series,
    fta_avg: pd.Series,
    tov_avg: pd.Series,
    min_avg: pd.Series,
) -> pd.Series:
    """Usage proxy (FGA + 0.44*FTA + TOV) / MIN * 36, as in `get_usage_features`.

    Inputs are rolling means over the same prior games, so the ratio of means
    equals the ratio of totals that serving computes. 0.0 when minutes are 0;
    NaN stays NaN (no prior games) so the caller can drop those rows.
    """
    rate = (fga_avg + 0.44 * fta_avg + tov_avg) / min_avg.where(min_avg > 0) * 36
    return rate.mask(min_avg == 0, 0.0)


def _slope_ignoring_nan(values: np.ndarray) -> float:
    return compute_trend_slope([float(v) for v in values if not np.isnan(v)])


def rolling_trend_slope(df: pd.DataFrame, col: str, window: int = 10) -> pd.Series:
    """Linear-regression slope of `col` over the player's previous `window` games.

    Matches `get_stat_trend`: games in chronological order, 0.0 with fewer
    than 3 earlier games.
    """
    ordered = _sorted(df)
    players = ordered[PLAYER_COL]
    previous = ordered.groupby(PLAYER_COL)[col].shift(1).astype("float64")
    slopes = (
        previous.groupby(players)
        .rolling(window, min_periods=1)
        .apply(_slope_ignoring_nan, raw=True)
        .reset_index(level=0, drop=True)
    )
    return slopes.fillna(0.0).reindex(df.index)
