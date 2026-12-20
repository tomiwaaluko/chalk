# Design + Implementation Spec — MLB Slice 2

## Modules (additive only, under `chalk/mlb/`)

### `chalk/mlb/features.py`
- `BATTER_STATS` / `PITCHER_STATS`: the rolled input columns. `BATTER_TARGETS`
  (`h`, `total_bases`, `hr`, `rbi`, `r`, `so`) and `PITCHER_TARGETS`
  (`so`, `outs_recorded`, `er`) are the per-stat model targets for slice 3.
- `feature_columns(stats, windows)`: `{stat}_avg_{w}` for each stat and window,
  plus `games_prior` and `days_rest`.
- `build_training_frame(logs, stats, windows)`: sorts by
  `(player_id, game_date, game_pk)`. For each window it shifts by one and takes a
  rolling mean per player. Rows after the first game on the same day then inherit
  that first game's features (mask to NaN, then forward-fill within the
  `(player_id, game_date)` group), so a doubleheader leaks nothing. The input
  DataFrame is not mutated.
- `build_features_as_of(logs, as_of_date, stats, windows)`: filters to
  `game_date < normalize(as_of_date)` and returns one row per player with history.
- `load_batter_logs` / `load_pitcher_logs(session, as_of_date)`: async SQLAlchemy
  selects with `WHERE game_date < cutoff`, so the gate is applied in SQL too.

### `chalk/mlb/training.py`
- `walk_forward_splits(seasons, min_train_seasons)`: expanding window
  `[(seasons[:i], seasons[i])]`.
- `evaluate_stat(frame, stat, feature_cols, splits, model_factory, baseline_col,
  min_games_prior=5)`: fits one regressor per split for a single stat and returns
  per-split `mae_model` and `mae_baseline`. The baseline is the 10-game rolling
  average, falling back to the training mean.

## Database
No schema change. There is still a single alembic head (`a7b8c9d0e1f2`).

## Security / production
Read-only against MLB tables. No production DB writes, no cron, no API surface.

## Next slice (3)
1. Backfill 2018–2026 into a disposable Postgres, never the production database.
2. A `scripts/mlb_train.py` runner that uses XGBoost per target, applies the 3x
   recency weighting, and logs walk-forward MAE.
3. Opponent starting-pitcher and park features. Target MAE thresholds will be set
   from the slice 3 baseline numbers.
