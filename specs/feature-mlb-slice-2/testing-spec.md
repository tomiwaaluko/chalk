# Testing Spec — MLB Slice 2

| Test | Guards |
|---|---|
| `test_features.py::TestBuildFeaturesAsOf::test_excludes_same_day_and_future_games` | `game_date < as_of_date`, same day excluded |
| `...::test_datetime_cutoff_still_excludes_that_day` | datetime cutoffs are normalized to the date |
| `...::test_player_without_history_is_absent` | no rows invented for players without history |
| `...::test_columns_match_feature_columns` | stable feature schema |
| `TestBuildTrainingFrame::test_first_game_has_no_history` | debut rows have NaN features |
| `...::test_doubleheader_game_two_does_not_see_game_one` | doubleheader leakage |
| `...::test_window_uses_only_prior_dates` | window arithmetic |
| `...::test_matches_inference_path_for_every_row` | train/serve parity |
| `...::test_does_not_mutate_input` | purity |
| `TestLoadBatterLogs::test_loads_only_games_before_as_of_date` | SQL-level gate (async session) |
| `test_training.py::TestWalkForwardSplits` (2 tests) | train seasons strictly precede the validation season |
| `TestEvaluateStat` (2 tests) | per-split MAE vs baseline; min-history filter |

Run: `pytest tests/test_mlb -q` gives 68 passed (54 at baseline + 14 new).
