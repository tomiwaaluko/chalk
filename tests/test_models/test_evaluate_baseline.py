"""Tests for scripts/evaluate_baseline.py scoring."""
import numpy as np
import pandas as pd
import pytest

from scripts import evaluate_baseline


class _StubModel:
    feature_names = ["pts_avg_5", "vegas_pts_line"]

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        assert list(X.columns) == self.feature_names
        return (X["pts_avg_5"] + X["vegas_pts_line"]).to_numpy()


@pytest.fixture(autouse=True)
def _stub_model(monkeypatch):
    monkeypatch.setattr(evaluate_baseline, "_load_best_available_model", lambda stat: _StubModel())


def test_missing_model_features_are_reported_not_hidden():
    X = pd.DataFrame({"pts_avg_5": [20.0, 10.0], "unused": [1.0, 2.0]})

    result = evaluate_baseline._score_stat("2024-25", "pts", X, np.array([22.0, 10.0]))

    assert result["zero_filled_features"] == ["vegas_pts_line"]
    assert result["rows"] == 2
    assert result["mae"] == pytest.approx(1.0)
    assert result["bias"] == pytest.approx(-1.0)


def test_complete_matrix_reports_no_zero_filled_features():
    X = pd.DataFrame({"pts_avg_5": [20.0], "vegas_pts_line": [2.0]})

    result = evaluate_baseline._score_stat("2024-25", "pts", X, np.array([22.0]), skipped_rows=3)

    assert result["zero_filled_features"] == []
    assert result["skipped_rows"] == 3
    assert result["mae"] == pytest.approx(0.0)
