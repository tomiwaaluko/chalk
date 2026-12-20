"""Tests for the ESPN/Gemini injury fetcher."""
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from chalk.db.models import Injury, Player, Team
from chalk.exceptions import IngestError
from chalk.features.roster import get_absent_players
from chalk.ingestion import injury_fetcher
from chalk.ingestion.injury_fetcher import (
    GEMINI_MODEL,
    MISSING_GEMINI_KEY_MESSAGE,
    _extract_espn_player_records,
    _extract_with_gemini,
    _filter_valid_player_ids,
    _match_player_id_by_name,
    _parse_gemini_json,
    fetch_and_store_injuries,
    get_player_status,
    ingest_injuries,
    resolve_player_id,
)


SAMPLE_ESPN_RESPONSE = {
    "injuries": [
        {
            "team": {"displayName": "Los Angeles Lakers"},
            "injuries": [
                {
                    "athlete": {"displayName": "LeBron James"},
                    "status": "Day-To-Day",
                    "details": {"detail": "Left ankle soreness"},
                }
            ],
        }
    ]
}


async def _seed_player(session, player_id: int = 2544, name: str = "LeBron James"):
    session.add(
        Team(
            team_id=1610612747,
            name="Lakers",
            abbreviation="LAL",
            conference="West",
            division="Pacific",
            city="Los Angeles",
        )
    )
    session.add(
        Player(
            player_id=player_id,
            name=name,
            team_id=1610612747,
            position="F",
            is_active=True,
        )
    )
    await session.commit()


class TestEspnParsing:
    def test_extracts_player_records(self):
        records = _extract_espn_player_records(SAMPLE_ESPN_RESPONSE)

        assert records == [
            {
                "full_name": "LeBron James",
                "team": "Los Angeles Lakers",
                "raw_status": "Day-To-Day",
                "raw_notes": "Left ankle soreness",
            }
        ]


class TestGeminiParsing:
    def test_valid_json(self):
        parsed = _parse_gemini_json(
            '{"player_name":"LeBron James","status":"Questionable",'
            '"injury_type":"ankle","return_date":"2026-04-20",'
            '"notes":"Left ankle soreness"}'
        )

        assert parsed == {
            "player_name": "LeBron James",
            "status": "Questionable",
            "injury_type": "ankle",
            "return_date": date(2026, 4, 20),
            "notes": "Left ankle soreness",
        }

    def test_malformed_json_skips_gracefully(self):
        assert _parse_gemini_json("```json nope```") is None

    def test_missing_fields_default_to_nulls(self):
        parsed = _parse_gemini_json('{"player_name":"LeBron James"}')

        assert parsed == {
            "player_name": "LeBron James",
            "status": "Active",
            "injury_type": None,
            "return_date": None,
            "notes": None,
        }

    @pytest.mark.asyncio
    async def test_extract_with_gemini_uses_raw_record_prompt(self):
        client = MagicMock()
        client.models.generate_content.return_value = MagicMock(
            text='{"player_name":"LeBron James","status":"Out"}'
        )
        record = {
            "full_name": "LeBron James",
            "team": "Los Angeles Lakers",
            "raw_status": "Out",
            "raw_notes": "Ankle",
        }

        with patch("chalk.ingestion.injury_fetcher.types") as mock_types:
            mock_types.GenerateContentConfig.return_value = MagicMock()
            parsed = await _extract_with_gemini(client, record)

        assert parsed["player_name"] == "LeBron James"
        assert parsed["status"] == "Out"
        assert client.models.generate_content.call_args.kwargs["model"] == GEMINI_MODEL
        prompt = client.models.generate_content.call_args.kwargs["contents"]
        assert "Player: LeBron James" in prompt
        assert "Notes: Ankle" in prompt


class TestPlayerMatching:
    @pytest.mark.asyncio
    async def test_exact_match(self, session):
        await _seed_player(session)
        assert await _match_player_id_by_name(session, "LeBron James") == 2544

    @pytest.mark.asyncio
    async def test_case_insensitive_match(self, session):
        await _seed_player(session)
        assert await _match_player_id_by_name(session, "lebron james") == 2544

    @pytest.mark.asyncio
    async def test_no_match_returns_none(self, session):
        await _seed_player(session)
        assert await _match_player_id_by_name(session, "Unknown Player") is None


class TestGetPlayerStatus:
    @pytest.mark.asyncio
    async def test_returns_active_when_no_record(self):
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        status = await get_player_status(mock_session, player_id=2544, game_date=date(2024, 1, 15))
        assert status == "Active"

    @pytest.mark.asyncio
    async def test_returns_injury_status(self):
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = "Out"
        mock_session.execute = AsyncMock(return_value=mock_result)

        status = await get_player_status(mock_session, player_id=2544, game_date=date(2024, 1, 15))
        assert status == "Out"

    @pytest.mark.asyncio
    async def test_returns_active_when_injury_outside_seven_day_window(self):
        """No row within the 7-day window → treat as Active (stale Out ignored)."""
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        status = await get_player_status(mock_session, player_id=2544, game_date=date(2024, 1, 15))
        assert status == "Active"


class TestResolvePlayerId:
    @pytest.mark.asyncio
    async def test_returns_db_match_without_static_fallback(self):
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = 2544
        mock_session.execute = AsyncMock(return_value=mock_result)

        with patch("chalk.ingestion.injury_fetcher._get_static_player_lookup") as mock_lookup:
            player_id = await resolve_player_id(mock_session, "LeBron James")
            assert player_id == 2544
            mock_lookup.assert_not_called()

    @pytest.mark.asyncio
    async def test_falls_back_to_static_lookup_with_normalized_name(self):
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        injury_fetcher._get_static_player_lookup.cache_clear()
        static_players = [
            {"id": 202710, "full_name": "Jimmy Butler", "is_active": True},
            {"id": 204456, "full_name": "T.J. McConnell", "is_active": True},
            {"id": 1630549, "full_name": "Day'Ron Sharpe", "is_active": True},
            {"id": 1629029, "full_name": "Luka Doncic", "is_active": True},
        ]
        with patch("chalk.ingestion.injury_fetcher.nba_static_players.get_players", return_value=static_players):
            assert await resolve_player_id(mock_session, "Jimmy Butler III") == 202710
            assert await resolve_player_id(mock_session, "T.J. McConnell") == 204456
            assert await resolve_player_id(mock_session, "Day'Ron Sharpe") == 1630549
            assert await resolve_player_id(mock_session, "Luka Doncic") == 1629029
        injury_fetcher._get_static_player_lookup.cache_clear()

    @pytest.mark.asyncio
    async def test_returns_none_when_no_db_or_static_match(self):
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        with patch("chalk.ingestion.injury_fetcher._get_static_player_lookup", return_value={}):
            player_id = await resolve_player_id(mock_session, "Unknown Player")
            assert player_id is None

    @pytest.mark.asyncio
    async def test_falls_back_to_hardcoded_rookie_mapping(self):
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        with patch("chalk.ingestion.injury_fetcher._get_static_player_lookup", return_value={}):
            player_id = await resolve_player_id(mock_session, "LJ Cryer")
            # NBA person ID per nba.com/player/1643018 (the map used to carry a wrong ID).
            assert player_id == 1643018

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("display_name", "expected_id"),
        [
            ("AJ Dybantsa", 1643407),
            ("Cameron Boozer", 1643409),
            ("Chris Cenac Jr.", 1643416),  # suffix stripped on both sides
            ("Karim Lopez", 1643510),  # stored as "Karim López"
        ],
    )
    async def test_resolves_2026_rookies_missing_from_pinned_nba_api(self, display_name, expected_id):
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_session.execute = AsyncMock(return_value=mock_result)

        # Real static lookup on purpose: the pinned nba_api must not know these players,
        # otherwise the hardcoded entries are dead weight and can be dropped.
        player_id = await resolve_player_id(mock_session, display_name)
        assert player_id == expected_id


class TestFilterValidPlayerIds:
    @pytest.mark.asyncio
    async def test_filters_out_missing_player_ids(self):
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(100,)]
        mock_session.execute = AsyncMock(return_value=mock_result)

        rows = [
            {"player_id": 100, "report_date": date(2026, 4, 14), "status": "Out", "description": "Knee", "source": "espn"},
            {"player_id": 999, "report_date": date(2026, 4, 14), "status": "Out", "description": "Ankle", "source": "espn"},
        ]
        filtered = await _filter_valid_player_ids(mock_session, rows)
        assert len(filtered) == 1
        assert filtered[0]["player_id"] == 100

    @pytest.mark.asyncio
    async def test_returns_empty_for_empty_input(self):
        mock_session = AsyncMock()
        filtered = await _filter_valid_player_ids(mock_session, [])
        assert filtered == []
        mock_session.execute.assert_not_called()


class TestFetchAndStoreInjuries:
    @pytest.mark.asyncio
    async def test_missing_api_key_returns_early(self, monkeypatch):
        mock_session = AsyncMock()
        monkeypatch.setattr(injury_fetcher.settings, "gemini_api_key", None)

        with patch("chalk.ingestion.injury_fetcher.log.info") as mock_log:
            summary = await fetch_and_store_injuries(mock_session)

        assert summary == {"processed": 0, "inserted": 0, "skipped": 0, "errors": 0, "recovered": 0}
        mock_log.assert_called_once_with(MISSING_GEMINI_KEY_MESSAGE)
        mock_session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_valid_record_is_inserted(self, monkeypatch):
        mock_session = AsyncMock()
        monkeypatch.setattr(injury_fetcher.settings, "gemini_api_key", "test-key")

        with (
            patch("chalk.ingestion.injury_fetcher.genai") as mock_genai,
            patch("chalk.ingestion.injury_fetcher.types") as mock_types,
            patch("chalk.ingestion.injury_fetcher._fetch_espn_injuries", new_callable=AsyncMock, return_value=SAMPLE_ESPN_RESPONSE),
            patch("chalk.ingestion.injury_fetcher._extract_with_gemini", new_callable=AsyncMock) as mock_extract,
            patch("chalk.ingestion.injury_fetcher._match_player_id_by_name", new_callable=AsyncMock, return_value=2544),
            patch("chalk.ingestion.injury_fetcher.upsert_injuries", new_callable=AsyncMock, return_value=1) as mock_upsert,
            patch("chalk.ingestion.injury_fetcher._recovered_player_rows", new_callable=AsyncMock, return_value=[]),
            patch("chalk.ingestion.injury_fetcher.asyncio.sleep", new_callable=AsyncMock),
        ):
            mock_client = MagicMock()
            mock_genai.Client.return_value = mock_client
            mock_types.GenerateContentConfig.return_value = MagicMock()
            mock_extract.return_value = {
                "player_name": "LeBron James",
                "status": "Questionable",
                "injury_type": "ankle",
                "return_date": None,
                "notes": "Left ankle soreness",
            }

            summary = await fetch_and_store_injuries(mock_session)

        assert summary == {"processed": 1, "inserted": 1, "skipped": 0, "errors": 0, "recovered": 0}
        mock_genai.Client.assert_called_once_with(api_key="test-key")
        row = mock_upsert.call_args.args[1][0]
        assert row["player_id"] == 2544
        assert row["status"] == "Questionable"
        assert row["source"] == "ESPN/Gemini"

    @pytest.mark.asyncio
    async def test_malformed_gemini_json_skips_player(self, monkeypatch):
        mock_session = AsyncMock()
        monkeypatch.setattr(injury_fetcher.settings, "gemini_api_key", "test-key")

        with (
            patch("chalk.ingestion.injury_fetcher.genai") as mock_genai,
            patch("chalk.ingestion.injury_fetcher.types") as mock_types,
            patch("chalk.ingestion.injury_fetcher._fetch_espn_injuries", new_callable=AsyncMock, return_value=SAMPLE_ESPN_RESPONSE),
            patch("chalk.ingestion.injury_fetcher._extract_with_gemini", new_callable=AsyncMock, return_value=None),
            patch("chalk.ingestion.injury_fetcher.upsert_injuries", new_callable=AsyncMock, return_value=0),
            patch("chalk.ingestion.injury_fetcher._recovered_player_rows", new_callable=AsyncMock, return_value=[]),
            patch("chalk.ingestion.injury_fetcher.asyncio.sleep", new_callable=AsyncMock),
        ):
            mock_genai.Client.return_value = MagicMock()
            mock_types.GenerateContentConfig.return_value = MagicMock()
            summary = await fetch_and_store_injuries(mock_session)

        assert summary == {"processed": 1, "inserted": 0, "skipped": 1, "errors": 0, "recovered": 0}

    @pytest.mark.asyncio
    async def test_ingest_wrapper_returns_inserted_count(self, monkeypatch):
        mock_session = AsyncMock()
        with patch(
            "chalk.ingestion.injury_fetcher.fetch_and_store_injuries",
            new_callable=AsyncMock,
            return_value={"processed": 2, "inserted": 1, "skipped": 1, "errors": 0},
        ):
            assert await ingest_injuries(mock_session) == 1


LAKERS_TEAM_ID = 1610612747


def _espn_feed(*names: str) -> dict:
    return {
        "injuries": [
            {
                "team": {"displayName": "Los Angeles Lakers"},
                "injuries": [
                    {
                        "athlete": {"displayName": name},
                        "status": "Out",
                        "details": {"detail": "Knee"},
                    }
                    for name in names
                ],
            }
        ]
    }


def _gemini_out(name: str) -> dict:
    return {
        "player_name": name,
        "status": "Out",
        "injury_type": "knee",
        "return_date": None,
        "notes": "Knee",
    }


async def _seed_roster(session, players: dict[int, str]) -> None:
    session.add(
        Team(
            team_id=LAKERS_TEAM_ID,
            name="Lakers",
            abbreviation="LAL",
            conference="West",
            division="Pacific",
            city="Los Angeles",
        )
    )
    for player_id, name in players.items():
        session.add(
            Player(
                player_id=player_id,
                name=name,
                team_id=LAKERS_TEAM_ID,
                position="F",
                is_active=True,
            )
        )
    await session.commit()


async def _seed_report(session, player_id: int, days_ago: int, status: str = "Out") -> None:
    session.add(
        Injury(
            player_id=player_id,
            report_date=date.today() - timedelta(days=days_ago),
            status=status,
            source="ESPN/Gemini",
        )
    )
    await session.commit()


async def _refresh(session, feed, extract) -> dict:
    """Run a refresh against the real session with ESPN and Gemini stubbed."""
    fetch = feed if isinstance(feed, AsyncMock) else AsyncMock(return_value=feed)
    with (
        patch("chalk.ingestion.injury_fetcher.genai"),
        patch("chalk.ingestion.injury_fetcher.types"),
        patch("chalk.ingestion.injury_fetcher._fetch_espn_injuries", fetch),
        patch("chalk.ingestion.injury_fetcher._extract_with_gemini", AsyncMock(side_effect=extract)),
        patch("chalk.ingestion.injury_fetcher.asyncio.sleep", new_callable=AsyncMock),
    ):
        return await fetch_and_store_injuries(session)


async def _absent_ids(session) -> list[int]:
    absent = await get_absent_players(session, LAKERS_TEAM_ID, date.today())
    return sorted(player.player_id for player in absent)


async def _extract_listed(client, record):
    return _gemini_out(record["full_name"])


class TestRecoveredPlayersAreReconciled:
    """A player who leaves the ESPN feed has recovered; the 7-day lookback must not keep him out."""

    @pytest.fixture(autouse=True)
    def _gemini_key(self, monkeypatch):
        monkeypatch.setattr(injury_fetcher.settings, "gemini_api_key", "test-key")

    @pytest.mark.asyncio
    async def test_player_missing_from_successful_feed_is_no_longer_absent(self, session):
        await _seed_roster(session, {1: "Recovered Player", 2: "Still Hurt"})
        await _seed_report(session, 1, days_ago=1)
        await _seed_report(session, 2, days_ago=1)
        assert await _absent_ids(session) == [1, 2]

        summary = await _refresh(session, _espn_feed("Still Hurt"), _extract_listed)

        assert await _absent_ids(session) == [2]
        assert await get_player_status(session, 1, date.today()) == "Active"
        assert summary["inserted"] == 1
        assert summary["recovered"] == 1

    @pytest.mark.asyncio
    async def test_same_day_report_is_overwritten_when_player_leaves_feed(self, session):
        await _seed_roster(session, {1: "Recovered Player", 2: "Still Hurt"})
        await _seed_report(session, 1, days_ago=0)

        await _refresh(session, _espn_feed("Still Hurt"), _extract_listed)

        assert await _absent_ids(session) == [2]

    @pytest.mark.asyncio
    async def test_rerun_is_idempotent(self, session):
        await _seed_roster(session, {1: "Recovered Player", 2: "Still Hurt"})
        await _seed_report(session, 1, days_ago=2)

        await _refresh(session, _espn_feed("Still Hurt"), _extract_listed)
        second = await _refresh(session, _espn_feed("Still Hurt"), _extract_listed)

        assert second["recovered"] == 0
        rows = (await session.execute(select(Injury).where(Injury.player_id == 1))).scalars().all()
        assert sorted(row.status for row in rows) == ["Active", "Out"]

    @pytest.mark.asyncio
    async def test_report_older_than_the_lookback_is_left_alone(self, session):
        await _seed_roster(session, {1: "Long Gone", 2: "Still Hurt"})
        await _seed_report(session, 1, days_ago=8)

        summary = await _refresh(session, _espn_feed("Still Hurt"), _extract_listed)

        assert summary["recovered"] == 0

    @pytest.mark.asyncio
    async def test_listed_player_whose_extraction_failed_stays_absent(self, session):
        await _seed_roster(session, {1: "Jaren Jackson Jr.", 2: "Still Hurt"})
        await _seed_report(session, 1, days_ago=1)

        async def extract(client, record):
            if record["full_name"] == "Still Hurt":
                return _gemini_out("Still Hurt")
            return None

        # ESPN spells the name without the suffix punctuation; he is still on the feed.
        summary = await _refresh(session, _espn_feed("Jaren Jackson Jr", "Still Hurt"), extract)

        assert await _absent_ids(session) == [1, 2]
        assert summary["recovered"] == 0

    @pytest.mark.asyncio
    async def test_listed_player_whose_extraction_raised_stays_absent(self, session):
        await _seed_roster(session, {1: "Flaky Extraction", 2: "Still Hurt"})
        await _seed_report(session, 1, days_ago=1)

        async def extract(client, record):
            if record["full_name"] == "Still Hurt":
                return _gemini_out("Still Hurt")
            raise RuntimeError("gemini unavailable")

        summary = await _refresh(session, _espn_feed("Flaky Extraction", "Still Hurt"), extract)

        assert await _absent_ids(session) == [1, 2]
        assert summary["errors"] == 1
        assert summary["recovered"] == 0

    @pytest.mark.asyncio
    async def test_listed_player_who_failed_name_matching_stays_absent(self, session):
        await _seed_roster(session, {1: "Nicolas Claxton", 2: "Still Hurt"})
        await _seed_report(session, 1, days_ago=1)

        async def extract(client, record):
            if record["full_name"] == "Still Hurt":
                return _gemini_out("Still Hurt")
            return _gemini_out("N. Claxton")

        summary = await _refresh(session, _espn_feed("Nicolas Claxton", "Still Hurt"), extract)

        assert await _absent_ids(session) == [1, 2]
        assert summary["skipped"] == 1
        assert summary["recovered"] == 0

    @pytest.mark.asyncio
    async def test_empty_feed_leaves_prior_reports_in_place(self, session):
        await _seed_roster(session, {1: "Still Out"})
        await _seed_report(session, 1, days_ago=1)

        summary = await _refresh(session, {"injuries": []}, _extract_listed)

        assert await _absent_ids(session) == [1]
        assert summary["recovered"] == 0
        assert await get_player_status(session, 1, date.today()) == "Out"

    @pytest.mark.asyncio
    async def test_failed_fetch_leaves_prior_reports_in_place(self, session):
        await _seed_roster(session, {1: "Still Out"})
        await _seed_report(session, 1, days_ago=1)

        failing_fetch = AsyncMock(side_effect=IngestError("ESPN down"))
        with pytest.raises(IngestError):
            await _refresh(session, failing_fetch, _extract_listed)

        assert await _absent_ids(session) == [1]

    @pytest.mark.asyncio
    async def test_skipped_gemini_extraction_leaves_prior_reports_in_place(self, session, monkeypatch):
        monkeypatch.setattr(injury_fetcher.settings, "gemini_api_key", None)
        await _seed_roster(session, {1: "Still Out"})
        await _seed_report(session, 1, days_ago=1)

        summary = await _refresh(session, _espn_feed("Someone Else"), _extract_listed)

        assert await _absent_ids(session) == [1]
        assert summary == {"processed": 0, "inserted": 0, "skipped": 0, "errors": 0, "recovered": 0}
