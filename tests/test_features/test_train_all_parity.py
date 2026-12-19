"""Smoke test: the --serve-parity matrix builds and uses serving definitions."""
import asyncio
import importlib.util
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

TEAM_A, TEAM_B = 10, 20
N_GAMES = 30


def _load_train_all():
    path = Path(__file__).resolve().parents[2] / "scripts" / "train_all.py"
    spec = importlib.util.spec_from_file_location("train_all_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Result:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return self

    def all(self):
        return self._items


class _FakeSession:
    """Returns logs, games, players, team logs in the order train_all asks."""

    def __init__(self, *batches):
        self._batches = list(batches)

    async def execute(self, _stmt):
        return _Result(self._batches.pop(0))


def _fake_data():
    rng = np.random.default_rng(1)
    start = date(2021, 11, 1)
    logs, games, team_logs = [], [], []
    for i in range(N_GAMES):
        d = start + timedelta(days=2 * i)
        gid = f"G{i:03d}"
        home, away = (TEAM_A, TEAM_B) if i % 2 == 0 else (TEAM_B, TEAM_A)
        games.append(SimpleNamespace(game_id=gid, home_team_id=home, away_team_id=away))
        for team in (TEAM_A, TEAM_B):
            team_logs.append(SimpleNamespace(
                team_id=team, game_date=d, pts=110, ast=25, to_committed=13, oreb=10, dreb=33,
            ))
        for pid, team in ((1, TEAM_A), (2, TEAM_B)):
            fga = int(rng.integers(5, 20))
            logs.append(SimpleNamespace(
                game_id=gid, player_id=pid, team_id=team, game_date=d, season="2021-22",
                min_played=float(rng.integers(20, 38)), pts=int(rng.integers(5, 35)),
                reb=int(rng.integers(0, 12)), ast=int(rng.integers(0, 10)),
                stl=1, blk=0, to_committed=int(rng.integers(0, 5)),
                fg3m=2, fg3a=5, fgm=fga // 2, fga=fga,
                ftm=3, fta=int(rng.integers(0, 8)), plus_minus=0,
            ))
    players = [SimpleNamespace(player_id=1), SimpleNamespace(player_id=2)]
    return logs, games, players, team_logs


def _build(tmp_path, monkeypatch, serve_parity):
    train_all = _load_train_all()
    monkeypatch.setattr(train_all, "MATRIX_DIR", tmp_path)
    session = _FakeSession(*_fake_data())
    return asyncio.run(
        train_all.build_master_player_matrix(session, min_games=5, serve_parity=serve_parity)
    )


def test_parity_matrix_uses_serving_usage_and_rest_definitions(tmp_path, monkeypatch):
    df = _build(tmp_path, monkeypatch, serve_parity=True)
    assert len(df) > 0
    assert (tmp_path / "fast_master_matrix_parity.parquet").exists()
    assert not (tmp_path / "fast_master_matrix.parquet").exists()

    expected_usage = (
        (df["fga_avg_10g"] + 0.44 * df["fta_avg_10g"] + df["to_committed_avg_10g"])
        / df["min_played_avg_10g"] * 36
    )
    np.testing.assert_allclose(df["usage_rate_10g"], expected_usage)
    np.testing.assert_allclose(df["min_share_10g"], df["min_played_avg_10g"] / 48.0)
    assert df["days_rest"].max() <= 7
    assert not df.isna().any().any()


def test_parity_changes_trend_but_not_plain_rolling_averages(tmp_path, monkeypatch):
    base = _build(tmp_path / "a", monkeypatch, serve_parity=False)
    parity = _build(tmp_path / "b", monkeypatch, serve_parity=True)
    merged = base.merge(parity, on=["player_id", "game_id"], suffixes=("_base", "_parity"))
    assert len(merged) > 0
    np.testing.assert_allclose(merged["pts_avg_10g_base"], merged["pts_avg_10g_parity"])
    assert not np.allclose(merged["pts_trend_10g_base"], merged["pts_trend_10g_parity"])
    # Default usage is a share of team shots (< 1); serving usage is per 36 minutes.
    assert merged["usage_rate_10g_base"].max() <= 1.0
    assert merged["usage_rate_10g_parity"].min() > 1.0
