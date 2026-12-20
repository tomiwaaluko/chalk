"""Walk-forward evaluation of one-model-per-stat MLB regressors.

Never random k-fold: each split trains on every season before the validation
season and validates on that one season only.
"""
from collections.abc import Callable, Sequence

import numpy as np
import pandas as pd


def walk_forward_splits(
    seasons: Sequence[str], min_train_seasons: int = 2
) -> list[tuple[list[str], str]]:
    """[(train_seasons, valid_season)] with every train season < valid season."""
    ordered = sorted(set(seasons))
    return [(ordered[:i], ordered[i]) for i in range(min_train_seasons, len(ordered))]


def evaluate_stat(
    frame: pd.DataFrame,
    stat: str,
    feature_cols: Sequence[str],
    splits: Sequence[tuple[Sequence[str], str]],
    model_factory: Callable[[], object],
    baseline_col: str,
    min_games_prior: int = 5,
) -> list[dict]:
    """Per-split MAE of the model vs a rolling-average baseline for one stat."""
    eligible = frame[frame["games_prior"] >= min_games_prior]
    results = []
    for train_seasons, valid_season in splits:
        train = eligible[eligible["season"].isin(train_seasons)]
        valid = eligible[eligible["season"] == valid_season]
        if train.empty or valid.empty:
            continue
        model = model_factory()
        model.fit(train[list(feature_cols)], train[stat])
        pred = np.asarray(model.predict(valid[list(feature_cols)]), dtype=float)
        actual = valid[stat].to_numpy(dtype=float)
        baseline = valid[baseline_col].fillna(train[stat].mean()).to_numpy(dtype=float)
        results.append({
            "stat": stat,
            "train_seasons": f"{train_seasons[0]}-{train_seasons[-1]}",
            "valid_season": valid_season,
            "n_train": len(train),
            "n_valid": len(valid),
            "mae_model": float(np.mean(np.abs(pred - actual))),
            "mae_baseline": float(np.mean(np.abs(baseline - actual))),
        })
    return results
