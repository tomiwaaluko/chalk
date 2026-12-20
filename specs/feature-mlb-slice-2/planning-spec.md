# Planning Spec — MLB Expansion, Slice 2: Features + Walk-Forward Evaluation

> Requirements only. Follows slice 1 (data foundation, `specs/feature-mlb-expansion/`).

| | |
|---|---|
| **Branch** | `feature/mlb-slice-2` |
| **Base** | `railway` |
| **Date** | 2026-12-19 |

## Baseline
- Slice 1 is merged to `railway`. Both follow-up fixes from
  `claude/sport-expansion-recommendation-o4hwzq` (schedule upsert de-dup by gamePk;
  dropping the `mlb_games` matchup uniqueness constraint, migration `a7b8c9d0e1f2`)
  are already on `railway`. Cherry-picking them produced empty commits, so this
  branch does not include them again.
- `pytest tests/test_mlb` at branch start: 54 passed.

## Problem statement
MLB logs can be stored, but nothing turns them into model inputs or measures
whether a model beats a naive baseline. Slice 3 (trained per-stat models and
predictions) needs leakage-safe features and an honest evaluation harness first.

## Scope
**In:**
- Rolling-average features (5/10/20 games) for batters and pitchers, plus games played
  before the cutoff and days of rest.
- Strict `game_date < as_of_date` gate. Same-day games are excluded, so a
  doubleheader's game 2 never sees game 1.
- A training frame (one row per historical player-game) whose features match the
  live inference path for the same cutoff.
- Walk-forward per-stat evaluation that reports model MAE against a rolling-average
  baseline. One model per stat; never random k-fold.

**Out:** opponent/park/handedness features, trained model artifacts, predictions,
API, betting, fantasy, cron wiring, MLB injuries.

## Success criteria
1. Each feature function takes `as_of_date` and is tested for same-day and
   future leakage, including doubleheaders and datetime cutoffs late on the same day.
2. Training-frame features equal inference-path features for every historical row (tested).
3. Walk-forward splits always train on seasons strictly before the validation season (tested).
4. The full existing suite still passes, and no NBA module is touched.

## Constraints and risks
- No MAE targets yet. Real metrics need a 2018+ backfill into a non-production
  database, which is deferred to slice 3 (see the design spec).
- Pandas groupby-rolling over about 1M batter rows should take seconds. If it
  doesn't, the fallback is polars.
