"""as_of_date-gated rolling features for MLB batters and pitchers.

A feature for a game on date D may only use logs with ``game_date < D``. That
excludes same-day games too, so game 2 of a doubleheader never sees game 1.
The training frame (one row per historical player-game) and the inference
path (one row per player as of a date) produce identical values for the same
cutoff, which the tests assert.
"""
from collections.abc import Sequence
from datetime import date, datetime

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from chalk.mlb.models import MlbBatterGameLog, MlbPitcherGameLog

BATTER_STATS: tuple[str, ...] = (
    "h", "total_bases", "hr", "rbi", "r", "bb", "so", "plate_appearances",
)
BATTER_TARGETS: tuple[str, ...] = ("h", "total_bases", "hr", "rbi", "r", "so")
PITCHER_STATS: tuple[str, ...] = (
    "so", "outs_recorded", "er", "h", "bb", "pitches_thrown", "batters_faced",
)
PITCHER_TARGETS: tuple[str, ...] = ("so", "outs_recorded", "er")
WINDOWS: tuple[int, ...] = (5, 10, 20)
_KEY_COLUMNS = ("game_pk", "player_id", "team_id", "game_date", "season")


def feature_columns(
    stats: Sequence[str], windows: Sequence[int] = WINDOWS
) -> list[str]:
    return [f"{stat}_avg_{w}" for stat in stats for w in windows] + [
        "games_prior", "days_rest",
    ]


def _cutoff(as_of_date: date | datetime) -> pd.Timestamp:
    # Normalize to midnight: a datetime later on day D must still exclude D's games.
    return pd.Timestamp(as_of_date).normalize()


def build_training_frame(
    logs: pd.DataFrame, stats: Sequence[str], windows: Sequence[int] = WINDOWS
) -> pd.DataFrame:
    """One row per player-game; features use only that player's earlier dates."""
    df = logs.copy()
    df["game_date"] = pd.to_datetime(df["game_date"])
    df = df.sort_values(["player_id", "game_date", "game_pk"]).reset_index(drop=True)
    by_player = df.groupby("player_id", sort=False)

    for stat in stats:
        prior = by_player[stat].shift(1)
        prior_by_player = prior.groupby(df["player_id"])
        for w in windows:
            df[f"{stat}_avg_{w}"] = (
                prior_by_player.rolling(w, min_periods=1).mean()
                .reset_index(level=0, drop=True)
            )
    df["games_prior"] = by_player.cumcount().astype(float)
    df["days_rest"] = (df["game_date"] - by_player["game_date"].shift(1)).dt.days

    # Later games on the same day inherit the day's first game's features,
    # which were computed from strictly earlier dates only.
    cols = feature_columns(stats, windows)
    day_groups = df.groupby(["player_id", "game_date"], sort=False)
    later_same_day = day_groups.cumcount() > 0
    df.loc[later_same_day, cols] = np.nan
    df[cols] = df.groupby(["player_id", "game_date"], sort=False)[cols].ffill()
    return df


def build_features_as_of(
    logs: pd.DataFrame,
    as_of_date: date | datetime,
    stats: Sequence[str],
    windows: Sequence[int] = WINDOWS,
) -> pd.DataFrame:
    """One row per player with history, using only logs with game_date < as_of_date."""
    cutoff = _cutoff(as_of_date)
    past = logs.copy()
    past["game_date"] = pd.to_datetime(past["game_date"])
    past = past[past["game_date"] < cutoff].sort_values(
        ["player_id", "game_date", "game_pk"]
    )
    grouped = past.groupby("player_id")
    result = pd.DataFrame(index=pd.Index(sorted(past["player_id"].unique()), name="player_id"))
    for w in windows:
        recent = grouped.tail(w).groupby("player_id")
        for stat in stats:
            result[f"{stat}_avg_{w}"] = recent[stat].mean()
    result["games_prior"] = grouped.size().astype(float)
    result["days_rest"] = (cutoff - grouped["game_date"].max()).dt.days
    return result[feature_columns(stats, windows)].reset_index()


async def _load_logs(
    session: AsyncSession, model, columns: Sequence[str], as_of_date: date | datetime
) -> pd.DataFrame:
    cutoff = _cutoff(as_of_date).date()
    selected = [getattr(model, c) for c in (*_KEY_COLUMNS, *columns)]
    rows = (
        await session.execute(select(*selected).where(model.game_date < cutoff))
    ).all()
    return pd.DataFrame(rows, columns=[*_KEY_COLUMNS, *columns])


async def load_batter_logs(
    session: AsyncSession, as_of_date: date | datetime
) -> pd.DataFrame:
    """Batter logs strictly before as_of_date, as a DataFrame."""
    return await _load_logs(session, MlbBatterGameLog, BATTER_STATS, as_of_date)


async def load_pitcher_logs(
    session: AsyncSession, as_of_date: date | datetime
) -> pd.DataFrame:
    """Pitcher logs strictly before as_of_date, as a DataFrame."""
    return await _load_logs(
        session, MlbPitcherGameLog, (*PITCHER_STATS, "is_starter"), as_of_date
    )
