"""Tests for the ESPN box-score parser and player resolver in chalk/ingestion/nba_fetcher.py.

The payload in tests/fixtures/espn/summary_401910117.json is a trimmed real ESPN summary
(WSH @ BOS, 2026-12-16, final 114-119). Real payloads have no team "points" statistic and
combine makes/attempts under one key - the two things the old parser got wrong.
"""
import json
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chalk.exceptions import IngestError
from chalk.ingestion.nba_fetcher import (
    EspnPlayerResolver,
    _build_rows_from_espn_boxscore,
    _espn_competitor_scores,
    _is_playoff_game_id,
    ingest_game_boxscores_espn,
    ingest_player_season,
)
from scripts.ingest_recent import current_season, parse_args

FIXTURES = Path(__file__).parent.parent / "fixtures" / "espn"
BOS, WSH, LAL, GSW = 1610612738, 1610612764, 1610612747, 1610612744
GAME_DATE = date(2026, 12, 16)


@pytest.fixture
def summary() -> dict:
    return json.loads((FIXTURES / "summary_401910117.json").read_text(encoding="utf-8"))


def _build(payload: dict, resolver=None, unresolved=None):
    return _build_rows_from_espn_boxscore(
        payload, "401910117", GAME_DATE, "2026-27", resolver or EspnPlayerResolver(), unresolved,
    )


def _player(player_rows: list[dict], player_id: int) -> dict:
    return next(r for r in player_rows if r["player_id"] == player_id)


class TestEspnTeamRows:
    def test_real_payload_has_no_team_points_statistic(self, summary):
        """Guards the fixture: if ESPN ever adds "points" back, this test file needs a look."""
        for team in summary["boxscore"]["teams"]:
            names = {s["name"] for s in team["statistics"]}
            assert "points" not in names
            assert "fieldGoalsMade-fieldGoalsAttempted" in names
            assert "fieldGoalsAttempted" not in names

    def test_team_points_come_from_the_header_score(self, summary):
        team_rows, _ = _build(summary)

        assert _espn_competitor_scores(summary) == {"BOS": 119, "WSH": 114}
        assert {r["team_id"]: r["pts"] for r in team_rows} == {BOS: 119, WSH: 114}

    def test_team_stats_parse_combined_made_attempted_keys(self, summary):
        team_rows, _ = _build(summary)
        bos = next(r for r in team_rows if r["team_id"] == BOS)
        wsh = next(r for r in team_rows if r["team_id"] == WSH)

        assert bos["fg3a_rate"] == pytest.approx(37 / 79)  # FG 37-79, 3PT 12-37
        assert wsh["fg3a_rate"] == pytest.approx(25 / 98)  # FG 44-98, 3PT 7-25
        assert (bos["ast"], bos["to_committed"], bos["oreb"], bos["dreb"]) == (27, 21, 14, 33)
        assert (wsh["ast"], wsh["to_committed"], wsh["oreb"], wsh["dreb"]) == (24, 17, 16, 28)
        assert bos["game_id"] == "401910117" and bos["season"] == "2026-27"
        assert bos["game_date"] == GAME_DATE

    def test_falls_back_to_player_totals_row_when_header_is_missing(self, summary):
        del summary["header"]
        team_rows, _ = _build(summary)
        assert {r["team_id"]: r["pts"] for r in team_rows} == {BOS: 119, WSH: 114}

    def test_legacy_separate_keys_still_parse(self):
        """Older payloads: a "points" statistic and separate made / attempted keys."""
        payload = {
            "boxscore": {
                "teams": [{
                    "team": {"abbreviation": "LAL"},
                    "statistics": [
                        {"name": "points", "displayValue": "110"},
                        {"name": "assists", "displayValue": "25"},
                        {"name": "turnovers", "displayValue": "10"},
                        {"name": "fieldGoalsAttempted", "displayValue": "85"},
                        {"name": "threePointFieldGoalsAttempted", "displayValue": "34"},
                    ],
                }],
                "players": [{"team": {"abbreviation": "LAL"}, "statistics": []}],
            }
        }
        team_rows, player_rows = _build_rows_from_espn_boxscore(
            payload, "0022500916", date(2026, 4, 14), "2025-26", {},
        )
        assert player_rows == []
        assert (team_rows[0]["pts"], team_rows[0]["ast"], team_rows[0]["to_committed"]) == (110, 25, 10)
        assert team_rows[0]["fg3a_rate"] == pytest.approx(0.4)


class TestEspnPlayerRows:
    def test_player_line_is_parsed_from_combined_keys(self, summary):
        _, player_rows = _build(summary)
        tatum = _player(player_rows, 1628369)  # 40 MIN, 36 PTS, 12-27 FG, 4-13 3PT, 8-10 FT, +9

        assert tatum["team_id"] == BOS
        assert (tatum["min_played"], tatum["pts"], tatum["reb"], tatum["ast"]) == (40.0, 36, 7, 6)
        assert (tatum["fgm"], tatum["fga"]) == (12, 27)
        assert (tatum["fg3m"], tatum["fg3a"]) == (4, 13)
        assert (tatum["ftm"], tatum["fta"]) == (8, 10)
        assert (tatum["stl"], tatum["blk"], tatum["to_committed"]) == (2, 0, 6)
        assert tatum["plus_minus"] == 9
        assert tatum["starter"] is True

    def test_negative_plus_minus_and_bench_flag(self, summary):
        _, player_rows = _build(summary)
        davis = _player(player_rows, 203076)
        conley = _player(player_rows, 201144)

        assert davis["plus_minus"] == -7
        assert conley["starter"] is False and conley["plus_minus"] == 16

    def test_player_points_add_up_to_team_points(self, summary):
        team_rows, player_rows = _build(summary)
        for team in team_rows:
            assert sum(r["pts"] for r in player_rows if r["team_id"] == team["team_id"]) == team["pts"]

    def test_did_not_play_entries_are_skipped(self, summary):
        _, player_rows = _build(summary)
        listed = sum(
            len(group["athletes"])
            for team in summary["boxscore"]["players"]
            for group in team["statistics"]
        )
        assert len(player_rows) == 21
        assert listed > len(player_rows)
        assert all(r["player_id"] != 1643590 for r in player_rows)  # Felix Okpara: DNP

    def test_zero_minute_appearance_is_kept(self, summary):
        """ESPN rounds minutes: John Ukomadu shows 0 MIN but blocked a shot. He played."""
        _, player_rows = _build(summary)
        ukomadu = _player(player_rows, 1642578)

        assert (ukomadu["min_played"], ukomadu["blk"], ukomadu["plus_minus"]) == (0.0, 1, -2)
        assert ukomadu["team_id"] == WSH

    def test_rookies_resolve_through_the_hardcoded_map(self, summary):
        _, player_rows = _build(summary)
        dybantsa = _player(player_rows, 1643407)
        assert (dybantsa["team_id"], dybantsa["pts"]) == (WSH, 19)

    def test_unresolved_players_are_collected_not_dropped_silently(self, summary):
        summary["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["athlete"]["displayName"] = "Zz Unknown"
        unresolved: list[dict] = []
        _, player_rows = _build(summary, unresolved=unresolved)

        assert len(player_rows) == 20
        assert len(unresolved) == 1
        assert unresolved[0]["name"] == "Zz Unknown"
        assert unresolved[0]["team_id"] == WSH
        assert (unresolved[0]["minutes"], unresolved[0]["pts"]) == (38.0, 31)

    def test_placeholder_minutes_mean_the_player_did_not_enter_the_game(self, summary):
        """ESPN lists a player traded that day on his old team's sheet: didNotPlay false,
        minutes "--", all zeros. Storing that would put him in two games on one date."""
        group = summary["boxscore"]["players"][0]["statistics"][0]
        phantom = group["athletes"][-1]
        phantom["didNotPlay"] = False
        phantom["athlete"]["displayName"] = "Jayson Tatum"  # a resolvable name
        phantom["stats"] = ["--", "0", "0-0", "0-0", "0-0", "0", "0", "0", "0", "0", "0", "0", "0", "0"]

        _, player_rows = _build(summary)
        assert len(player_rows) == 21
        assert [r["team_id"] for r in player_rows if r["player_id"] == 1628369] == [BOS]

    def test_non_numeric_display_values_do_not_raise(self, summary):
        athlete = summary["boxscore"]["players"][0]["statistics"][0]["athletes"][0]
        keys = summary["boxscore"]["players"][0]["statistics"][0]["keys"]
        athlete["stats"][keys.index("plusMinus")] = "--"

        _, player_rows = _build(summary)
        assert _player(player_rows, 203076)["plus_minus"] == 0


class TestEspnPlayerResolver:
    def test_db_player_matches_on_any_team(self):
        """A traded player is still the same player: the team is a tie-breaker, not a filter."""
        resolver = EspnPlayerResolver([(999001, LAL, "Zz Traded Guy")])
        assert resolver.resolve("Zz Traded Guy", GSW) == 999001

    def test_diacritics_and_punctuation_are_ignored(self):
        resolver = EspnPlayerResolver()
        assert resolver.resolve("Nikola Jokic") == 203999  # stored as "Nikola Jokić"
        assert resolver.resolve("T.J. McConnell") == resolver.resolve("TJ McConnell") == 204456

    def test_suffix_mismatch_resolves_to_the_active_player(self):
        resolver = EspnPlayerResolver()
        assert resolver.resolve("Gary Payton") == 1627780  # Gary Payton II, not his father
        assert resolver.resolve("Tim Hardaway") == 203501

    def test_son_is_never_mapped_to_retired_father(self):
        """"Kenyon Martin Jr." must not fall through to the retired Kenyon Martin (ID 2030)."""
        assert EspnPlayerResolver().resolve("Kenyon Martin Jr.") is None

    def test_exact_active_match_beats_suffix_stripped_db_match(self):
        """DB holds the retired father only; the son's exact name must not collapse onto him."""
        resolver = EspnPlayerResolver([(56, 1610612748, "Gary Payton")])
        assert resolver.resolve("Gary Payton II", GSW) == 1627780

    def test_stripped_match_never_lands_on_a_retired_namesake_in_the_db(self):
        resolver = EspnPlayerResolver([(2030, 1610612743, "Kenyon Martin")])
        assert resolver.resolve("Kenyon Martin Jr.", LAL) is None

    def test_stripped_match_rejects_conflicting_suffixes(self):
        resolver = EspnPlayerResolver([(999001, LAL, "Zz Namesake Jr.")])
        assert resolver.resolve("Zz Namesake III", LAL) is None
        assert resolver.resolve("Zz Namesake", LAL) == 999001  # one side without a suffix is fine
        assert resolver.resolve("Zz Namesake Jr", LAL) == 999001

    def test_suffix_only_difference_still_resolves_for_current_players(self):
        """ESPN and the NBA disagree on suffixes for the same player all the time."""
        resolver = EspnPlayerResolver([(999002, LAL, "Zz Tillman")])
        assert resolver.resolve("Zz Tillman Sr.", GSW) == 999002

    def test_returning_veteran_resolves_by_exact_name(self):
        assert EspnPlayerResolver().resolve("Mo Bamba") == 1628964  # inactive in pinned nba_api

    def test_hardcoded_rookies(self):
        resolver = EspnPlayerResolver()
        assert resolver.resolve("AJ Dybantsa") == 1643407
        assert resolver.resolve("Chris Cenac Jr.") == 1643416
        assert resolver.resolve("Zack Austin") == 1643113

    def test_same_name_in_db_is_split_by_team_then_by_recency(self):
        players = [(999001, LAL, "Zz Same Name"), (999002, GSW, "Zz Same Name")]
        assert EspnPlayerResolver(players).resolve("Zz Same Name", GSW) == 999002

        last_games = {999001: date(2019, 4, 1), 999002: date(2026, 5, 1)}
        resolver = EspnPlayerResolver(players, last_games)
        assert resolver.resolve("Zz Same Name", BOS) == 999002

    def test_ambiguous_name_is_left_unresolved(self):
        players = [(999001, LAL, "Zz Same Name"), (999002, GSW, "Zz Same Name")]
        assert EspnPlayerResolver(players).resolve("Zz Same Name", BOS) is None

    def test_unknown_and_empty_names(self):
        resolver = EspnPlayerResolver()
        assert resolver.resolve("Nobody Hereson") is None
        assert resolver.resolve("") is None

    def test_display_name_prefers_stored_name(self):
        resolver = EspnPlayerResolver([(203999, 1610612743, "Nikola Jokic")])
        assert resolver.display_name(203999) == "Nikola Jokic"
        assert resolver.display_name(1643407) == "AJ Dybantsa"  # hardcoded list, not a bare ID
        assert resolver.display_name(424242, "Espn Name") == "Espn Name"


class TestIngestGameBoxscoresEspnPlayers:
    @pytest.mark.asyncio
    async def test_players_missing_from_the_db_are_upserted_before_their_logs(self, summary):
        """Rows for players found via static/hardcoded data need a players row first (FK)."""
        game = MagicMock(game_id="401910117", date=GAME_DATE, season="2026-27",
                         home_team_id=BOS, away_team_id=WSH)
        session = AsyncMock()
        known = MagicMock()
        known.all.return_value = [(1628369, BOS, "Jayson Tatum")]
        session.execute = AsyncMock(return_value=known)
        upsert_player = AsyncMock()
        upsert_logs = AsyncMock(return_value=21)
        sync_teams = AsyncMock(return_value=0)

        with (
            patch("chalk.ingestion.nba_fetcher._fetch_boxscore_espn", AsyncMock(return_value=summary)),
            patch("chalk.ingestion.nba_fetcher.upsert_player", upsert_player),
            patch("chalk.ingestion.nba_fetcher.upsert_team_game_logs", AsyncMock(return_value=2)),
            patch("chalk.ingestion.nba_fetcher.upsert_player_game_logs", upsert_logs),
            patch("chalk.ingestion.nba_fetcher.sync_player_teams_from_logs", sync_teams),
        ):
            team_count, player_count = await ingest_game_boxscores_espn(session, [game])

        assert (team_count, player_count) == (2, 21)
        # Every player in the box score is checked against his latest stored game.
        assert len(sync_teams.await_args.args[1]) == 21
        assert 1628369 in sync_teams.await_args.args[1]
        upserted = {call.args[1]: call.args for call in upsert_player.await_args_list}
        assert 1628369 not in upserted  # already in the DB: left alone
        assert len(upserted) == 20
        assert upserted[1643407][2:] == ("AJ Dybantsa", WSH)
        assert all(team_id in (BOS, WSH) for _, _, _, team_id in upserted.values())


class TestPlayoffGameId:
    def test_nba_ids(self):
        assert _is_playoff_game_id("0042500401") is True
        assert _is_playoff_game_id("0022600391") is False
        assert _is_playoff_game_id("0052500101") is False  # play-in

    def test_espn_event_ids_are_never_playoffs_by_id(self):
        assert _is_playoff_game_id("401859967") is False
        assert _is_playoff_game_id("404000001") is False  # third digit 4, but not an NBA ID


def _log_entry(game_id: str, game_date: str, matchup: str) -> dict:
    return {
        "Game_ID": game_id, "GAME_DATE": game_date, "MATCHUP": matchup, "MIN": "30:00",
        "PTS": 10, "REB": 5, "AST": 5, "STL": 1, "BLK": 0, "TOV": 2, "FG3M": 1, "FG3A": 3,
        "FGM": 4, "FGA": 9, "FTM": 1, "FTA": 2, "PLUS_MINUS": 3,
    }


class TestIngestPlayerSeasonTeam:
    @staticmethod
    def _session() -> AsyncMock:
        session = AsyncMock()
        result = MagicMock(rowcount=1)
        result.scalars.return_value.first.return_value = None
        result.scalar_one_or_none.return_value = None
        session.execute = AsyncMock(return_value=result)
        # AsyncSession.begin_nested() is synchronous and returns an async context manager.
        session.begin_nested = MagicMock()
        return session

    @pytest.mark.asyncio
    async def test_refuses_to_store_team_id_zero(self):
        """An unparseable matchup must fail loudly, not write players.team_id = 0."""
        upsert_player = AsyncMock()
        payload = {"PlayerGameLog": [_log_entry("0022600001", "Oct 21, 2026", "??? vs. ???")]}
        with (
            patch("chalk.ingestion.nba_fetcher._fetch_with_backoff", AsyncMock(return_value=payload)),
            patch("chalk.ingestion.nba_fetcher.upsert_player", upsert_player),
        ):
            with pytest.raises(IngestError, match="team_id 0"):
                await ingest_player_season(self._session(), player_id=2544, season="2026-27", team_id=0)
        upsert_player.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_team_comes_from_the_most_recent_game(self):
        """Traded mid-season: the regular-season list is newest-first, playoffs are appended."""
        regular = {"PlayerGameLog": [
            _log_entry("0022500900", "Mar 01, 2026", "GSW vs. BOS"),
            _log_entry("0022500100", "Nov 01, 2025", "LAL vs. BOS"),
        ]}
        playoffs = {"PlayerGameLog": [_log_entry("0042500101", "Apr 20, 2026", "GSW @ LAL")]}
        upsert_player = AsyncMock()
        with (
            patch("chalk.ingestion.nba_fetcher._fetch_with_backoff", AsyncMock(side_effect=[regular, playoffs])),
            patch("chalk.ingestion.nba_fetcher.upsert_player", upsert_player),
        ):
            await ingest_player_season(self._session(), player_id=2544, season="2025-26")

        assert upsert_player.await_args.args[3] == GSW

    @pytest.mark.asyncio
    async def test_explicit_team_id_is_respected(self):
        payload = {"PlayerGameLog": [_log_entry("0022600001", "Oct 21, 2026", "LAL vs. GSW")]}
        upsert_player = AsyncMock()
        with (
            patch("chalk.ingestion.nba_fetcher._fetch_with_backoff", AsyncMock(return_value=payload)),
            patch("chalk.ingestion.nba_fetcher.upsert_player", upsert_player),
        ):
            await ingest_player_season(self._session(), player_id=2544, season="2026-27", team_id=BOS)

        assert upsert_player.await_args.args[3] == BOS


class TestIngestRecentScript:
    def test_season_follows_the_calendar(self):
        """The script used to be pinned to 2025-26 regardless of the date."""
        assert current_season(date(2026, 12, 19)) == "2026-27"
        assert current_season(date(2026, 6, 13)) == "2025-26"  # Finals belong to the old season
        assert current_season(date(2026, 10, 1)) == "2026-27"

    def test_season_argument(self):
        assert parse_args([]).season is None
        assert parse_args(["--season", "2025-26"]).season == "2025-26"

    @pytest.mark.parametrize("value", ["2025", "2025-27", "25-26", "2025-2026"])
    def test_rejects_malformed_season(self, value):
        with pytest.raises(SystemExit):
            parse_args(["--season", value])

    def test_never_passes_team_id_zero(self):
        source = Path(__file__).parents[2].joinpath("scripts", "ingest_recent.py").read_text(encoding="utf-8")
        assert "team_id=0" not in source
