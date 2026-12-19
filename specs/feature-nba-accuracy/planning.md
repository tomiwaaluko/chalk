# NBA accuracy: planning

Date: 2026-12-19. Branch: `feature/nba-accuracy`, PR into `railway`.

## Goal

Make NBA player predictions more accurate, starting with correctness bugs in
the existing pipeline (leakage, train/serve skew, calibration) before adding
features.

## What this PR does

1. Audits the training path (`scripts/train_all.py`) against the serving path
   (`chalk/features/*`). Findings are in `design.md`.
2. Fixes the two skews that can be fixed without a database, behind the
   `--serve-parity` flag: home/away split averages and trend slopes.
3. Adds `--no-save` so a training run can report MAE without touching the
   committed files in `models/`.

## What this PR does not do

- It does not report a new MAE. No training data was available in this
  session: there is no cached matrix in `.cache/matrices`, no API keys, and
  the time budget did not allow a backfill from `nba_api`. The command to
  measure is in `design.md`.
- It does not change default training behavior or any file in `models/`.
- It does not change serving code.

## Baseline (existing file, not re-run here)

`.cache/baseline_mae_2024_25.json` in the main checkout, 22,912 rows, season
2024-25:

| Stat | MAE | Bias (pred - actual) |
|---|---|---|
| pts | 4.703 | -0.466 |
| reb | 1.961 | -0.231 |
| ast | 1.356 | -0.243 |
| fg3m | 0.884 | -0.235 |
| stl | 0.749 | +0.018 |
| blk | 0.576 | +0.030 |

The four main stats are all under-predicted. Train/serve skew is one
candidate cause; it has not been confirmed.

## Methods considered

From general knowledge of the field, not a literature search in this session:

- Minutes x per-minute rate: project minutes and per-minute production
  separately. Minutes carry most of the error when roles change.
- Shrinkage of small samples toward a player or position prior.
- Recency weighting of training rows (CLAUDE.md asks for 3x; not implemented).
- Market lines as features (already in `chalk/features/vegas.py`).
- Conformal calibration of the quantile models on a held-out season.

## Rules kept

- Features use only `game_date < as_of_date`; the new helpers have a test
  that changes current and future rows and checks earlier output is unchanged.
- Season-based walk-forward splits only; no change to `validation.py`.
- One model per stat; no change.
