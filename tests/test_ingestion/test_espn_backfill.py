"""Tests for the ESPN game-log backfill (chalk/ingestion/espn_backfill.py).

ESPN is never hit: payloads come from tests/fixtures/espn (trimmed real responses).
The Postgres tests at the bottom run only when CHALK_TEST_POSTGRES_URL points at a
disposable database, e.g.

    docker run -d --name chalk-test-pg -e POSTGRES_USER=chalk -e POSTGRES_PASSWORD=chalk \
        -e POSTGRES_DB=chalk -p 127.0.0.1:55440:5432 postgres:15
    CHALK_TEST_POSTGRES_URL=postgresql+asyncpg://chalk:chalk@127.0.0.1:55440/chalk pytest ...
"""
import json
import os
from datetime import date
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from chalk.config import settings
from chalk.db.models import Base, Game, Player, PlayerGameLog, TeamGameLog
from chalk.exceptions import IngestError
from chalk.ingestion import espn_backfill
from chalk.ingestion.espn_backfill import (
    BackfillOptions,
    EspnGame,
    ExistingGame,
    GamePlan,
    attach_boxscore,
    drop_double_booked,
    merge_scoreboard_games,
    next_resume_date,
    parse_scoreboard,
    plan_games,
    redact,
    render_report,
    report_to_json,
    run_backfill,
    seasons_in_range,
)
from chalk.ingestion.nba_fetcher import EspnPlayerResolver
from scripts.backfill_espn_game_logs import _describe_target, _parse_args

FIXTURES = Path(__file__).parent.parent / "fixtures" / "espn"

BOS, WSH, LAL, MIN, SAS, NYK = (
    1610612738, 1610612764, 1610612747, 1610612750, 1610612759, 1610612752,
)


@pytest.fixture(autouse=True)
def _isolated_cache_dir(monkeypatch, tmp_path):
    """Keep the ESPN cache and the resume-state file out of the real .cache directory."""
    monkeypatch.setattr(settings, "NBA_API_CACHE_DIR", tmp_path)


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _espn_game(event_id="401910117", game_date=date(2026, 12, 16), home=BOS, away=WSH, **kwargs) -> EspnGame:
    defaults = dict(
        season="2026-27", season_type=2, home_score=119, away_score=114, completed=True,
    )
    defaults.update(kwargs)
    return EspnGame(event_id=event_id, game_date=game_date, home_team_id=home, away_team_id=away, **defaults)


def _stored(game_id, game_date=date(2026, 12, 16), home=BOS, away=WSH, **kwargs) -> ExistingGame:
    defaults = dict(season="2026-27", is_playoffs=False, status="final")
    defaults.update(kwargs)
    return ExistingGame(game_id=game_id, date=game_date, home_team_id=home, away_team_id=away, **defaults)


class TestParseScoreboard:
    def test_uses_us_eastern_date_not_utc(self):
        """Every 2026-12-16 tip-off is 2026-12-17 in UTC; the stored date must be the 16th."""
        payload = _fixture("scoreboard_20261216.json")
        games, skipped = parse_scoreboard(payload, date(2026, 12, 16))

        assert len(games) == 13
        assert not skipped
        assert {g.game_date for g in games} == {date(2026, 12, 16)}
        assert all(e["date"].startswith("2026-12-17") for e in payload["events"])

    def test_maps_teams_scores_and_season(self):
        games, _ = parse_scoreboard(_fixture("scoreboard_20261216.json"), date(2026, 12, 16))
        game = next(g for g in games if g.event_id == "401910117")

        assert (game.home_team_id, game.away_team_id) == (BOS, WSH)
        assert (game.home_score, game.away_score) == (119, 114)
        assert game.season == "2026-27"  # ESPN season year 2027
        assert game.completed is True
        assert game.is_playoffs is False

    def test_espn_abbreviation_aliases_resolve(self):
        """ESPN says GS / NY / SA / NO / UTAH / WSH where the NBA says GSW / NYK / ..."""
        games, _ = parse_scoreboard(_fixture("scoreboard_20261216.json"), date(2026, 12, 16))
        assert all(g.home_team_id and g.away_team_id for g in games)
        assert len({t for g in games for t in g.teams}) == 26

    def test_playoff_game_gets_previous_season_and_playoff_flag(self):
        games, _ = parse_scoreboard(_fixture("scoreboard_20260613.json"), date(2026, 6, 13))

        assert len(games) == 1
        assert games[0].season == "2025-26"
        assert games[0].is_playoffs is True
        assert games[0].game_date == date(2026, 6, 13)
        assert (games[0].home_team_id, games[0].away_team_id) == (SAS, NYK)

    def test_skips_cup_championship(self):
        """The Cup final is not a regular-season game in NBA records; do not store it as one."""
        games, skipped = parse_scoreboard(_fixture("scoreboard_20261211.json"), date(2026, 12, 11))

        assert games == []
        assert skipped == {"nba_cup_championship": 1}

    @pytest.mark.parametrize(
        ("season_type", "reason"),
        [(1, "preseason_or_offseason"), (4, "preseason_or_offseason"), (None, "unknown_season_type")],
    )
    def test_skips_non_counting_season_types(self, season_type, reason):
        payload = _fixture("scoreboard_20261216.json")
        payload["events"] = payload["events"][:1]
        payload["events"][0]["season"]["type"] = season_type

        games, skipped = parse_scoreboard(payload, date(2026, 12, 16))
        assert games == []
        assert skipped == {reason: 1}

    def test_skips_events_between_non_franchise_teams(self):
        payload = _fixture("scoreboard_20261216.json")
        payload["events"] = payload["events"][:1]
        payload["events"][0]["competitions"][0]["competitors"][0]["team"]["abbreviation"] = "EAST"

        games, skipped = parse_scoreboard(payload, date(2026, 12, 16))
        assert games == []
        assert skipped == {"non_franchise_teams": 1}

    def test_play_in_is_kept_and_is_not_playoffs(self):
        payload = _fixture("scoreboard_20261216.json")
        payload["events"] = payload["events"][:1]
        payload["events"][0]["season"] = {"year": 2026, "type": 5, "slug": "play-in-season"}

        games, _ = parse_scoreboard(payload, date(2026, 4, 15))
        assert len(games) == 1
        assert games[0].is_playoffs is False
        assert games[0].season == "2025-26"

    def test_unfinished_game_is_marked_not_completed(self):
        payload = _fixture("scoreboard_20261216.json")
        payload["events"] = payload["events"][:1]
        payload["events"][0]["competitions"][0]["status"]["type"]["completed"] = False

        games, _ = parse_scoreboard(payload, date(2026, 12, 16))
        assert games[0].completed is False


class TestPlanGames:
    RANGE = (date(2026, 12, 16), date(2026, 12, 16))

    def test_new_game_is_stored_under_the_espn_event_id(self):
        plans = plan_games([_espn_game()], [], *self.RANGE)

        assert len(plans) == 1
        assert plans[0].is_new_game
        assert plans[0].game_id == "401910117"
        assert plans[0].skip_reason is None

    def test_existing_nba_id_game_is_reused_not_duplicated(self):
        """Same date and teams under an NBA ID: rows go to the NBA ID, no ESPN-ID game row."""
        plans = plan_games([_espn_game()], [_stored("0022600391")], *self.RANGE)

        assert plans[0].game_id == "0022600391"
        assert plans[0].matched_by == "date_and_teams"
        assert not plans[0].is_new_game

    def test_existing_espn_id_game_is_matched_by_id(self):
        plans = plan_games([_espn_game()], [_stored("401910117", status="scheduled")], *self.RANGE)

        assert plans[0].game_id == "401910117"
        assert plans[0].matched_by == "game_id"
        assert plans[0].meta_changes == {"status": ("scheduled", "final")}

    def test_reversed_home_away_still_matches(self):
        stored = _stored("0022600391", home=WSH, away=BOS)
        plans = plan_games([_espn_game()], [stored], *self.RANGE)

        assert plans[0].game_id == "0022600391"
        assert any("reverse" in note for note in plans[0].notes)

    def test_prefers_nba_id_when_matchup_is_already_stored_twice(self):
        stored = [_stored("401910117"), _stored("0022600391")]
        plans = plan_games([_espn_game(event_id="999")], stored, *self.RANGE)

        assert plans[0].game_id == "0022600391"
        assert any("more than once" in note for note in plans[0].notes)

    def test_same_teams_stored_one_day_off_is_skipped_not_duplicated(self):
        """A stored row on the 17th with no ESPN game on the 17th is the same game, date-shifted."""
        stored = _stored("0022600391", game_date=date(2026, 12, 17))
        plans = plan_games([_espn_game()], [stored], *self.RANGE)

        assert plans[0].skip_reason is not None
        assert "one day off" in plans[0].skip_reason
        assert plans[0].is_new_game  # nothing was attached to the shifted row

    def test_back_to_back_between_same_teams_is_not_a_date_conflict(self):
        """ESPN has its own game on the 17th, so the stored 17th row is a different game."""
        stored = _stored("0022600400", game_date=date(2026, 12, 17))
        espn = [_espn_game(), _espn_game(event_id="401910200", game_date=date(2026, 12, 17))]
        plans = plan_games(espn, [stored], *self.RANGE)

        assert len(plans) == 1  # the 17th is outside the range: context only
        assert plans[0].skip_reason is None
        assert plans[0].is_new_game

    def test_reports_season_and_playoff_flag_corrections(self):
        game = _espn_game(event_id="401859967", game_date=date(2026, 6, 13), home=SAS, away=NYK,
                          season="2025-26", season_type=3)
        stored = _stored("0042500405", game_date=date(2026, 6, 13), home=SAS, away=NYK,
                         season="2026-27", is_playoffs=False)
        plans = plan_games([game], [stored], date(2026, 6, 13), date(2026, 6, 13))

        assert plans[0].meta_changes == {
            "season": ("2026-27", "2025-26"),
            "is_playoffs": (False, True),
        }

    def test_ignores_unfinished_and_out_of_range_games(self):
        espn = [
            _espn_game(event_id="1", completed=False),
            _espn_game(event_id="2", game_date=date(2026, 12, 15)),
            _espn_game(event_id="3"),
        ]
        plans = plan_games(espn, [], *self.RANGE)
        assert [p.espn.event_id for p in plans] == ["3"]

    def test_stored_id_with_different_teams_is_refused(self):
        stored = _stored("401910117", home=LAL, away=MIN)
        plans = plan_games([_espn_game()], [stored], *self.RANGE)
        assert "different matchup" in plans[0].skip_reason


class TestAttachBoxscore:
    def _plan(self, existing: ExistingGame | None = None, **game_kwargs) -> GamePlan:
        game = _espn_game(**game_kwargs)
        return GamePlan(
            espn=game, game_id=existing.game_id if existing else game.event_id,
            game_date=game.game_date, existing=existing,
        )

    def test_builds_rows_for_a_real_boxscore(self):
        plan = self._plan()
        attach_boxscore(plan, _fixture("summary_401910117.json"), EspnPlayerResolver())

        assert plan.skip_reason is None
        assert plan.unresolved == []
        assert plan.notes == []  # player points add up to team points
        assert {r["team_id"]: r["pts"] for r in plan.team_rows} == {BOS: 119, WSH: 114}
        assert len(plan.player_rows) == 21
        assert {r["game_id"] for r in plan.player_rows} == {"401910117"}
        assert {r["season"] for r in plan.player_rows} == {"2026-27"}

    def test_rows_use_the_stored_game_id(self):
        plan = self._plan(existing=_stored("0022600391"))
        attach_boxscore(plan, _fixture("summary_401910117.json"), EspnPlayerResolver())

        assert {r["game_id"] for r in plan.team_rows + plan.player_rows} == {"0022600391"}

    def test_refuses_boxscore_that_disagrees_with_the_scoreboard(self):
        plan = self._plan(home_score=120)
        attach_boxscore(plan, _fixture("summary_401910117.json"), EspnPlayerResolver())

        assert "disagree" in plan.skip_reason
        assert plan.team_rows == [] and plan.player_rows == []

    def test_refuses_boxscore_for_other_teams(self):
        plan = self._plan(home=LAL, away=MIN)
        attach_boxscore(plan, _fixture("summary_401910117.json"), EspnPlayerResolver())
        assert "two scoreboard teams" in plan.skip_reason

    def test_refuses_two_names_resolving_to_one_player(self):
        payload = _fixture("summary_401910117.json")
        athletes = payload["boxscore"]["players"][0]["statistics"][0]["athletes"]
        athletes[1]["athlete"]["displayName"] = athletes[0]["athlete"]["displayName"]

        plan = self._plan()
        attach_boxscore(plan, payload, EspnPlayerResolver())
        assert "same player ID" in plan.skip_reason

    def test_unresolved_player_is_reported_and_other_rows_survive(self):
        payload = _fixture("summary_401910117.json")
        payload["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["athlete"]["displayName"] = "Zz Unknown"

        plan = self._plan()
        attach_boxscore(plan, payload, EspnPlayerResolver())

        assert plan.skip_reason is None
        assert [u["name"] for u in plan.unresolved] == ["Zz Unknown"]
        assert len(plan.player_rows) == 20
        assert plan.notes == []  # the unresolved player's points still count toward the check

    def test_row_diff_against_stored_rows(self):
        """Missing rows are inserted, zero-point team rows repaired, everything else left alone."""
        existing = _stored("0022600391")
        existing.team_points = {BOS: 0}  # written by the old parser
        existing.player_ids = {1628369}  # Jayson Tatum already stored
        plan = self._plan(existing=existing)
        attach_boxscore(plan, _fixture("summary_401910117.json"), EspnPlayerResolver())

        assert [r["team_id"] for r in plan.new_team_rows()] == [WSH]
        assert [r["team_id"] for r in plan.repair_team_rows()] == [BOS]
        assert plan.kept_team_rows() == []
        assert len(plan.new_player_rows()) == 20
        assert [r["player_id"] for r in plan.kept_player_rows()] == [1628369]


class TestDropDoubleBooked:
    @staticmethod
    def _plan(event_id: str, minutes: float, home=BOS, away=WSH, team=BOS) -> GamePlan:
        game = _espn_game(event_id=event_id, home=home, away=away)
        plan = GamePlan(espn=game, game_id=event_id, game_date=game.game_date)
        plan.player_rows = [
            {"player_id": 7, "team_id": team, "min_played": minutes, "pts": 0},
            {"player_id": 8 if team == BOS else 9, "team_id": team, "min_played": 30.0, "pts": 12},
        ]
        return plan

    def test_keeps_the_row_with_more_minutes(self):
        played = self._plan("1", 12.0)
        phantom = self._plan("2", 0.0, home=LAL, away=MIN, team=LAL)

        dropped = drop_double_booked([played, phantom], [])

        assert [(d["player_id"], d["game_id"]) for d in dropped] == [(7, "2")]
        assert [r["player_id"] for r in played.player_rows] == [7, 8]
        assert [r["player_id"] for r in phantom.player_rows] == [9]

    def test_tie_drops_both_rows(self):
        first = self._plan("1", 5.0)
        second = self._plan("2", 5.0, home=LAL, away=MIN, team=LAL)

        dropped = drop_double_booked([first, second], [])

        assert sorted(d["game_id"] for d in dropped) == ["1", "2"]
        assert all(r["player_id"] != 7 for r in first.player_rows + second.player_rows)

    def test_drops_row_when_player_already_has_a_stored_log_that_day(self):
        stored = _stored("0022600400", home=LAL, away=MIN)
        stored.player_ids = {7}
        plan = self._plan("1", 20.0)

        dropped = drop_double_booked([plan], [stored])

        assert [d["player_id"] for d in dropped] == [7]
        assert [r["player_id"] for r in plan.player_rows] == [8]

    def test_rerun_of_the_same_game_drops_nothing(self):
        stored = _stored("1")
        stored.player_ids = {7, 8}
        plan = self._plan("1", 20.0)
        plan.existing = stored

        assert drop_double_booked([plan], [stored]) == []
        assert len(plan.player_rows) == 2


class TestMergeScoreboardGames:
    def test_finished_copy_of_a_postponed_game_wins_in_either_order(self):
        postponed = _espn_game(event_id="7", game_date=date(2026, 12, 10), completed=False)
        played = _espn_game(event_id="7", game_date=date(2026, 12, 16), completed=True)

        for first, second in ((postponed, played), (played, postponed)):
            games: dict = {}
            merge_scoreboard_games(games, [first])
            merge_scoreboard_games(games, [second])
            assert games == {"7": played}


class TestResumeState:
    def test_round_trip_and_clear(self):
        assert espn_backfill.read_resume_date("db-a") is None

        assert espn_backfill.write_resume_date("db-a", date(2026, 6, 3)) is True
        assert espn_backfill.write_resume_date("db-b", date(2026, 11, 1)) is True
        assert espn_backfill.read_resume_date("db-a") == date(2026, 6, 3)
        assert espn_backfill.read_resume_date("db-b") == date(2026, 11, 1)

        assert espn_backfill.write_resume_date("db-a", None) is True
        assert espn_backfill.read_resume_date("db-a") is None
        assert espn_backfill.read_resume_date("db-b") == date(2026, 11, 1)

    def test_corrupt_state_file_is_ignored(self, tmp_path):
        (tmp_path / "espn_backfill_state.json").write_text("{not json", encoding="utf-8")
        assert espn_backfill.read_resume_date("db-a") is None

    def test_target_key_holds_no_credentials_and_separates_databases(self):
        one = create_async_engine("postgresql+asyncpg://user:hunter2@db.example.com:5432/postgres")
        two = create_async_engine("postgresql+asyncpg://other:hunter2@db.example.com:5432/postgres")

        assert espn_backfill.target_key(one) != espn_backfill.target_key(two)
        assert "hunter2" not in espn_backfill.target_key(one)
        assert "user" not in espn_backfill.target_key(one)

    @pytest.mark.parametrize(
        ("prior", "start", "end", "earliest", "expected"),
        [
            (None, date(2026, 5, 17), date(2026, 6, 1), None, None),  # clean run, nothing recorded
            (None, date(2026, 5, 17), date(2026, 6, 1), date(2026, 6, 3), date(2026, 6, 3)),  # new hole
            (date(2026, 6, 3), date(2026, 6, 3), date(2026, 6, 3), None, None),  # range covered and fixed it
            (date(2026, 6, 3), date(2026, 5, 17), date(2026, 12, 18), date(2026, 11, 1), date(2026, 11, 1)),
            (date(2026, 6, 3), date(2026, 12, 15), date(2026, 12, 18), None, date(2026, 6, 3)),  # later run: hole stays
            (date(2026, 6, 3), date(2026, 12, 15), date(2026, 12, 18), date(2026, 12, 16), date(2026, 6, 3)),
            (date(2026, 12, 20), date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 22), date(2026, 12, 20)),
            # Codex: a clean May 17–June 1 apply must not drop a pending November 1 hole.
            (date(2026, 11, 1), date(2026, 5, 17), date(2026, 6, 1), None, date(2026, 11, 1)),
            (date(2026, 11, 1), date(2026, 5, 17), date(2026, 6, 1), date(2026, 5, 20), date(2026, 5, 20)),
        ],
    )
    def test_next_resume_date(self, prior, start, end, earliest, expected):
        assert next_resume_date(prior, start, end, earliest) == expected

    def test_clean_range_before_pending_date_keeps_resume_state(self):
        """A successful explicit backfill that never revisits November must keep that hole."""
        espn_backfill.write_resume_date("db-a", date(2026, 11, 1))
        resume = next_resume_date(date(2026, 11, 1), date(2026, 5, 17), date(2026, 6, 1), None)
        assert resume == date(2026, 11, 1)
        assert espn_backfill.write_resume_date("db-a", resume) is True
        assert espn_backfill.read_resume_date("db-a") == date(2026, 11, 1)


class TestHelpers:
    def test_redact_strips_connection_strings(self):
        message = 'could not connect to "postgresql+asyncpg://user:secret@host:5432/db" (timeout)'
        assert "secret" not in redact(message)
        assert "<redacted-url>" in redact(message)

    def test_seasons_in_range_spans_the_offseason(self):
        assert seasons_in_range(date(2026, 5, 17), date(2026, 12, 18)) == ["2025-26", "2026-27"]
        assert seasons_in_range(date(2026, 12, 10), date(2026, 12, 16)) == ["2026-27"]

    def test_describe_target_hides_credentials(self):
        described = _describe_target("postgresql+asyncpg://postgres.projref:hunter2@db.example.com:5432/postgres")
        assert described == "db.example.com:5432/postgres"
        assert "hunter2" not in described and "projref" not in described


class TestCliArguments:
    def test_default_is_a_dry_run(self):
        args = _parse_args([])
        assert args.apply is False
        assert args.start is None and args.end is None

    def test_parses_dates(self):
        args = _parse_args(["--start", "2026-05-17", "--end", "2026-12-18", "--apply"])
        assert (args.start, args.end, args.apply) == (date(2026, 5, 17), date(2026, 12, 18), True)

    @pytest.mark.parametrize("argv", [["--overwrite"], ["--apply", "--skip-boxscores"], ["--concurrency", "0"]])
    def test_rejects_inconsistent_flags(self, argv):
        with pytest.raises(SystemExit):
            _parse_args(argv)


# --------------------------------------------------------------------------- Postgres

POSTGRES_URL = os.environ.get("CHALK_TEST_POSTGRES_URL")
requires_postgres = pytest.mark.skipif(
    not POSTGRES_URL, reason="set CHALK_TEST_POSTGRES_URL to a disposable Postgres to run"
)

DAY = date(2026, 12, 16)


@pytest_asyncio.fixture
async def pg_engine():
    # The fixture drops and recreates every table, so it only ever runs against localhost.
    host = make_url(POSTGRES_URL).host
    if host not in ("localhost", "127.0.0.1", "::1"):
        pytest.fail(f"CHALK_TEST_POSTGRES_URL must point at a local disposable database, not {host!r}")
    engine = create_async_engine(POSTGRES_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
def espn_from_fixtures(monkeypatch):
    """Serve one day (2026-12-16) with one game (WSH @ BOS) from fixtures; no network."""
    scoreboard = _fixture("scoreboard_20261216.json")
    scoreboard["events"] = [e for e in scoreboard["events"] if e["id"] == "401910117"]
    summary = _fixture("summary_401910117.json")
    calls = {"summary": 0}

    async def fake_scoreboard(game_date, today):
        return scoreboard if game_date == DAY else {"events": []}

    async def fake_summary(event_id):
        calls["summary"] += 1
        assert event_id == "401910117"
        return summary

    monkeypatch.setattr(espn_backfill, "fetch_scoreboard", fake_scoreboard)
    monkeypatch.setattr(espn_backfill, "fetch_summary", fake_summary)
    return calls


async def _counts(engine) -> dict:
    async with engine.connect() as conn:
        return {
            "games": (await conn.execute(select(func.count()).select_from(Game))).scalar(),
            "players": (await conn.execute(select(func.count()).select_from(Player))).scalar(),
            "player_logs": (await conn.execute(select(func.count()).select_from(PlayerGameLog))).scalar(),
            "team_logs": (await conn.execute(select(func.count()).select_from(TeamGameLog))).scalar(),
        }


def _options(**kwargs) -> BackfillOptions:
    return BackfillOptions(start=DAY, end=DAY, **kwargs)


@requires_postgres
class TestBackfillAgainstPostgres:
    async def test_dry_run_writes_nothing(self, pg_engine, espn_from_fixtures):
        report = await run_backfill(pg_engine, _options())

        assert report.mode == "dry-run"
        assert report.applied is None
        assert len(report.plans) == 1 and report.plans[0].is_new_game
        assert len(report.missing_team_ids) == 2  # empty teams table is reported, not fixed
        assert await _counts(pg_engine) == {"games": 0, "players": 0, "player_logs": 0, "team_logs": 0}
        assert "READ ONLY" in render_report(report)
        json.dumps(report_to_json(report))  # serialisable

    async def test_read_only_connection_rejects_writes(self, pg_engine):
        conn = await espn_backfill.open_read_only(pg_engine)
        try:
            with pytest.raises(Exception, match="read-only"):
                await conn.execute(text("CREATE TABLE should_not_exist (id int)"))
        finally:
            await conn.close()

    async def test_apply_refuses_when_teams_are_missing(self, pg_engine, espn_from_fixtures):
        report = await run_backfill(pg_engine, _options(apply=True))

        assert "teams table" in report.aborted
        assert (await _counts(pg_engine))["games"] == 0

    async def test_apply_inserts_and_rerun_is_a_no_op(self, pg_engine, espn_from_fixtures):
        first = await run_backfill(pg_engine, _options(apply=True, seed_teams=True))

        assert first.aborted is None and not first.has_issues
        assert (first.applied.games_inserted, first.applied.team_rows_written) == (1, 2)
        assert first.applied.player_rows_written == 21
        assert first.applied.players_inserted == 21
        counts = await _counts(pg_engine)
        assert counts == {"games": 1, "players": 21, "player_logs": 21, "team_logs": 2}

        async with pg_engine.connect() as conn:
            game = (await conn.execute(select(Game))).one()
            assert (game.game_id, game.date, game.season) == ("401910117", DAY, "2026-27")
            assert (game.home_team_id, game.away_team_id) == (BOS, WSH)
            assert (game.is_playoffs, game.status) == (False, "final")
            points = dict((await conn.execute(select(TeamGameLog.team_id, TeamGameLog.pts))).all())
            assert points == {BOS: 119, WSH: 114}
            tatum = (await conn.execute(
                select(PlayerGameLog).where(PlayerGameLog.player_id == 1628369)
            )).one()
            assert (tatum.pts, tatum.fgm, tatum.fga, tatum.fg3m, tatum.plus_minus) == (36, 12, 27, 4, 9)
            assert tatum.team_id == BOS and tatum.starter is True
            assert (await conn.execute(
                select(func.count()).select_from(Player).where(Player.team_id == 0)
            )).scalar() == 0

        second = await run_backfill(pg_engine, _options(apply=True))
        assert second.applied.games_inserted == 0
        assert second.applied.team_rows_written == 0
        assert second.applied.player_rows_written == 0
        assert second.applied.players_inserted == 0
        assert second.plans[0].matched_by == "game_id"
        assert await _counts(pg_engine) == counts

    async def test_reuses_existing_nba_id_game_and_fills_only_gaps(self, pg_engine, espn_from_fixtures):
        """Production-like start: the game exists under an NBA ID with partial, partly bad rows."""
        from chalk.ingestion.seed import seed_teams
        from sqlalchemy.ext.asyncio import AsyncSession

        async with AsyncSession(pg_engine) as session:
            await seed_teams(session)
            session.add(Game(
                game_id="0022600391", date=DAY, season="2026-27",
                home_team_id=BOS, away_team_id=WSH, is_playoffs=False, status="scheduled",
            ))
            # Tatum is on the wrong team in players, and his stored log has NBA-sourced numbers
            # that must survive untouched.
            session.add(Player(player_id=1628369, name="Jayson Tatum", team_id=WSH, position="F"))
            await session.flush()
            session.add(TeamGameLog(
                game_id="0022600391", team_id=BOS, game_date=DAY, season="2026-27", pts=0, pace=0.0,
                off_rtg=0.0, def_rtg=0.0, ts_pct=0.0, ast=0, to_committed=0, oreb=0, dreb=0, fg3a_rate=0.0,
            ))
            session.add(PlayerGameLog(
                game_id="0022600391", player_id=1628369, team_id=BOS, game_date=DAY, season="2026-27",
                min_played=40.2, pts=36, reb=7, ast=6, stl=2, blk=0, to_committed=6, fg3m=4, fg3a=13,
                fgm=12, fga=27, ftm=8, fta=10, plus_minus=9, starter=False,
            ))
            await session.commit()

        report = await run_backfill(pg_engine, _options(apply=True))

        assert report.aborted is None and not report.has_issues
        plan = report.plans[0]
        assert (plan.game_id, plan.matched_by) == ("0022600391", "date_and_teams")
        assert report.applied.games_inserted == 0
        assert report.applied.games_refreshed == 1
        assert report.applied.team_rows_written == 2  # WSH inserted, BOS zero-point row repaired
        assert report.applied.player_rows_written == 20
        assert report.applied.player_teams_updated == 1  # Tatum back on BOS

        async with pg_engine.connect() as conn:
            games = (await conn.execute(select(Game.game_id, Game.status))).all()
            assert games == [("0022600391", "final")]  # still one game row, no ESPN-ID twin
            points = dict((await conn.execute(select(TeamGameLog.team_id, TeamGameLog.pts))).all())
            assert points == {BOS: 119, WSH: 114}
            tatum = (await conn.execute(
                select(PlayerGameLog).where(PlayerGameLog.player_id == 1628369)
            )).one()
            assert tatum.min_played == pytest.approx(40.2)  # NBA-sourced row left as it was
            assert tatum.starter is False
            assert (await conn.execute(
                select(Player.team_id).where(Player.player_id == 1628369)
            )).scalar() == BOS
            assert (await conn.execute(
                select(func.count(func.distinct(PlayerGameLog.game_id)))
            )).scalar() == 1

    async def test_overwrite_replaces_existing_rows(self, pg_engine, espn_from_fixtures):
        await run_backfill(pg_engine, _options(apply=True, seed_teams=True))
        async with pg_engine.begin() as conn:
            await conn.execute(text("UPDATE player_game_logs SET pts = 1 WHERE player_id = 1628369"))
            await conn.execute(text("UPDATE team_game_logs SET pts = 7"))

        kept = await run_backfill(pg_engine, _options(apply=True))
        assert kept.applied.player_rows_written == 0 and kept.applied.team_rows_written == 0

        replaced = await run_backfill(pg_engine, _options(apply=True, overwrite=True))
        assert replaced.applied.player_rows_written == 21
        async with pg_engine.connect() as conn:
            assert (await conn.execute(
                select(PlayerGameLog.pts).where(PlayerGameLog.player_id == 1628369)
            )).scalar() == 36
            assert set((await conn.execute(select(TeamGameLog.pts))).scalars()) == {119, 114}

    async def test_date_shifted_stored_game_is_not_duplicated(self, pg_engine, espn_from_fixtures):
        from chalk.ingestion.seed import seed_teams
        from sqlalchemy.ext.asyncio import AsyncSession

        async with AsyncSession(pg_engine) as session:
            await seed_teams(session)
            session.add(Game(
                game_id="0022600391", date=date(2026, 12, 17), season="2026-27",
                home_team_id=BOS, away_team_id=WSH, is_playoffs=False, status="scheduled",
            ))
            await session.commit()

        report = await run_backfill(pg_engine, _options(apply=True))

        assert report.has_issues
        assert "one day off" in report.skipped_plans[0].skip_reason
        assert await _counts(pg_engine) == {"games": 1, "players": 0, "player_logs": 0, "team_logs": 0}

    async def test_apply_refuses_without_the_unique_indexes_the_upserts_need(self, pg_engine, espn_from_fixtures):
        async with pg_engine.begin() as conn:
            await conn.execute(text("ALTER TABLE player_game_logs DROP CONSTRAINT uq_player_game"))

        dry = await run_backfill(pg_engine, _options())
        assert dry.missing_constraints == ["player_game_logs(game_id, player_id)"]

        report = await run_backfill(pg_engine, _options(apply=True, seed_teams=True))
        assert "no unique index" in report.aborted
        assert (await _counts(pg_engine))["games"] == 0

    async def test_unparseable_boxscore_skips_the_game_not_the_run(
        self, pg_engine, espn_from_fixtures, monkeypatch,
    ):
        async def broken_summary(event_id):
            return {"boxscore": {"teams": "not-a-list", "players": []}}

        monkeypatch.setattr(espn_backfill, "fetch_summary", broken_summary)
        report = await run_backfill(pg_engine, _options(apply=True, seed_teams=True))

        assert "could not be parsed" in report.skipped_plans[0].skip_reason
        assert report.has_issues
        assert (await _counts(pg_engine))["games"] == 0

    async def test_default_start_does_not_advance_past_an_incomplete_date(
        self, pg_engine, espn_from_fixtures, monkeypatch,
    ):
        """A failed date early in a long run must not be hidden by later successful dates."""
        late_day = date(2026, 12, 30)
        early = _fixture("scoreboard_20261216.json")
        early["events"] = [e for e in early["events"] if e["id"] == "401910117"]
        late = json.loads(json.dumps(early))
        late["events"][0]["id"] = "401919999"
        late["events"][0]["date"] = "2026-12-31T00:00Z"  # 2026-12-30 US Eastern
        summary = _fixture("summary_401910117.json")
        broken = {"early": True}

        async def scoreboard(game_date, today):
            return {DAY: early, late_day: late}.get(game_date, {"events": []})

        async def flaky_summary(event_id):
            if event_id == "401910117" and broken["early"]:
                raise ConnectionError("ESPN timeout")
            return summary

        monkeypatch.setattr(espn_backfill, "fetch_scoreboard", scoreboard)
        monkeypatch.setattr(espn_backfill, "fetch_summary", flaky_summary)

        first = await run_backfill(
            pg_engine, BackfillOptions(start=DAY, end=late_day, apply=True, seed_teams=True),
        )
        assert first.has_issues and list(first.failed_boxscores) == ["401910117"]
        assert (await _counts(pg_engine))["games"] == 1  # only the later game was written
        assert first.resume_from == DAY
        assert "resumes from 2026-12-16" in render_report(first)

        # Latest stored log is now 2026-12-30; minus 3 days of overlap would skip the 16th.
        broken["early"] = False
        dry = await run_backfill(pg_engine, BackfillOptions(end=late_day))
        assert dry.start == DAY and dry.resumed_from == DAY
        assert espn_backfill.read_resume_date(espn_backfill.target_key(pg_engine)) == DAY  # dry run keeps it

        second = await run_backfill(pg_engine, BackfillOptions(end=late_day, apply=True))
        assert second.start == DAY
        assert not second.has_issues
        assert second.applied.games_inserted == 1
        assert (await _counts(pg_engine))["games"] == 2
        assert second.resume_from is None
        assert espn_backfill.read_resume_date(espn_backfill.target_key(pg_engine)) is None

    async def test_default_start_follows_latest_stored_log(self, pg_engine, espn_from_fixtures):
        with pytest.raises(IngestError, match="explicit start"):
            await run_backfill(pg_engine, BackfillOptions(end=DAY))

        await run_backfill(pg_engine, _options(apply=True, seed_teams=True))
        report = await run_backfill(pg_engine, BackfillOptions(end=date(2026, 12, 18)))
        assert report.start == date(2026, 12, 13)  # latest log (16th) minus 3 days of overlap
