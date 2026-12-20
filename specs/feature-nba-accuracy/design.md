# NBA accuracy: design

## Audit findings

Training builds features in pandas (`scripts/train_all.py::build_master_player_matrix`).
Serving builds them with SQL (`chalk/features/pipeline.py::generate_features`).
Features with the same name must mean the same thing in both. Found by
reading the code; none of these were measured.

### Train/serve skew

| # | Feature | Training | Serving | Status |
|---|---|---|---|---|
| 1 | `{pts,reb,ast}_avg_10g_{home,away}` | home games inside the last 10 games overall | last 10 home games | fixed behind `--serve-parity` |
| 2 | `{pts,reb,ast}_trend_10g` | `avg_5g - avg_10g` | regression slope over last 10 games | fixed behind `--serve-parity` |
| 3 | `game_number_in_season` | player's own game count, starting at 1 | team games played before the date, starting at 0 | open |
| 4 | `days_rest` | no previous game = 3, capped at 10 | no previous game = 7, capped at 7 | fixed behind `--serve-parity` |
| 5 | `usage_rate_10g` (and `opportunity_score` built from it) | mean share of team FGA, team summed over qualified players only; range about 0 to 0.4 | `(FGA + 0.44*FTA + TOV) / MIN * 36`; range about 5 to 30 | fixed behind `--serve-parity` |
| 7 | `min_share_10g` | mean share of qualified teammates' minutes | average minutes / 48 | fixed behind `--serve-parity` |
| 8 | `starter_rate_10g` | share of games with 20+ minutes | share of games with the `starter` flag | open |
| 9 | `ast_to_ratio_10g` with zero turnovers | average assists | total assists | open |
| 6 | Rows with no home (or away) game in the last 10 | NaN, row dropped by `dropna` | 0.0 | fixed by #1 |

Items 2, 5 and 7 matter most: the two definitions have different units, so
the model learns split points that do not apply to live inputs. Whether the
committed production models were trained on this bulk matrix or on the
per-row `build_training_matrix` path was not checked; if they came from the
per-row path, they are not affected.

### Leakage

- Rolling features use `shift(1)` per player before rolling. No leak found.
- Opponent rolling features use `shift(1)` per team. No leak found.
- `usage_rate_approx`, `min_share_raw` and `was_starter` use current-game
  values but are shifted before use and excluded from the feature list.
- The `min_games >= 100` filter counts games across all seasons including
  validation and test. This is a selection effect on who is evaluated, not a
  feature leak. It makes reported MAE cover established players only.

### Evaluation and calibration

- `train_player_stat_model` early-stops on the validation season and then
  reports validation MAE. That number is optimistic. Test MAE is not affected.
- No recency weighting is applied although CLAUDE.md calls for 3x.
- The 2024-25 baseline shows negative bias on pts, reb, ast and fg3m
  (-0.47, -0.23, -0.24, -0.23). Cause not established.
- Quantile coverage was not checked in this session.

## Change

### `chalk/features/bulk.py` (new)

- `rolling_split_avg(df, col, location_mask, window=10)`: per player, average
  of the last `window` games at that location before the row. 0.0 if none.
- `rolling_trend_slope(df, col, window=10)`: per player, slope over the
  previous `window` games using `compute_trend_slope`. 0.0 with fewer than 3.

Both sort by `(player_id, game_date)` internally and return a Series aligned
to the input index.

### `scripts/train_all.py`

- `usage_rate_from_averages(...)` in `bulk.py`: the serving usage formula
  applied to the existing 10-game rolling means.
- `--serve-parity`: overwrite features 1, 2, 4, 5 and 7 with serving definitions, cache
  to `fast_master_matrix_parity.parquet`, and do not save models.
- `--no-save`: train and print MAE without writing to `models/`.
- Default behavior is unchanged.

## Tests

`tests/test_features/test_bulk_parity.py` compares each helper against a
plain reference implementation of the serving query for every row, and checks
that changing current or future rows does not change earlier output.

## How to measure

Needs a database with `player_game_logs`, `games` and `team_game_logs` for
2015-16 through 2023-24 (`DATABASE_URL` pointing at a local copy, not
production):

```
python scripts/train_all.py --stats pts reb ast fg3m --skip-quantile --no-save
python scripts/train_all.py --stats pts reb ast fg3m --skip-quantile --serve-parity
```

Compare the `Test MAE` column (2023-24). This compares two training matrices
on their own features. The real gain from removing skew only shows when the
parity-trained model is scored on serving features, so also run
`scripts/evaluate_baseline.py` against a model trained with `--serve-parity`
before promoting it.

## Rollout

Keep the flag off until the comparison above shows test MAE is no worse and
the serving-feature evaluation improves. Then make parity the default and
retrain.

## Next experiments

1. Fix items 3, 8 and 9 the same way.
2. Generate the training matrix and the serving features for the same 200
   player-games and diff every column. This finds skew without reading code.
3. Recency weights via `sample_weight`.
4. Minutes model feeding per-minute rate models.
5. Quantile coverage check on 2023-24, then conformal adjustment.
