"""Tests for Railway ingestion cron behavior."""

import pytest

from scripts.railway_ingest import _missing_player_logs_should_fail, _odds_ingest_enabled


def test_missing_player_logs_warning_does_not_fail_by_default():
    assert _missing_player_logs_should_fail(False) is False


def test_missing_player_logs_can_fail_in_strict_mode():
    assert _missing_player_logs_should_fail(True) is True


@pytest.mark.parametrize("api_key", ["", "   ", None])
def test_odds_step_is_skipped_without_an_api_key(api_key):
    assert _odds_ingest_enabled(api_key) is False


def test_odds_step_runs_with_an_api_key():
    assert _odds_ingest_enabled("odds-key") is True
