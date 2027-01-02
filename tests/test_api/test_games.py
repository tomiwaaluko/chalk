"""Tests for the /v1/games/today endpoint."""
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from chalk.api.dependencies import get_db, get_redis
from chalk.api.main import app
from chalk.api.routes import games as games_route
from chalk.api.routes.games import ET_TZ
from chalk.api.schemas import TodayGamesResponse


def _today_et() -> date:
    """The date the route considers "today".

    The route works in US Eastern (the NBA's scheduling zone), not in the
    process's local zone. Asserting against date.today() passes on a developer
    machine in ET and fails on a UTC CI runner for the four to five hours
    between 8 PM ET and midnight ET, when UTC has already rolled over.
    """
    return datetime.now(ET_TZ).date()


def _make_redis():
    """Return a mock Redis that has no cached data."""
    r = AsyncMock()
    r.get = AsyncMock(return_value=None)
    r.setex = AsyncMock()
    r.aclose = AsyncMock()
    return r


def _make_empty_result():
    """Mock result where scalars().all() returns [] and scalar() returns None."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.scalar.return_value = None
    result.scalar_one_or_none.return_value = None
    return result


def _make_games_result(games):
    """Mock result where scalars().all() returns the given games."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = games
    result.scalar.return_value = None
    result.scalar_one_or_none.return_value = None
    return result


def _make_evidence_result():
    """Mock result for the future-schedule evidence query."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.scalar.return_value = None
    result.scalar_one_or_none.return_value = "0022500999"
    return result


@pytest.mark.asyncio
async def test_today_games_empty_db_is_unavailable():
    db = AsyncMock()
    empty = _make_empty_result()
    db.execute = AsyncMock(side_effect=[empty, empty, empty])

    redis = _make_redis()

    async def fake_db():
        yield db

    async def fake_redis():
        yield redis

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/v1/games/today")
        assert resp.status_code == 200
        data = resp.json()
        assert data["games"] == []
        assert data["slate_status"] == "unavailable"
        redis.setex.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_today_games_no_slate_but_future_game_is_no_games():
    empty = _make_empty_result()
    evidence = _make_evidence_result()

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[empty, empty, evidence])

    redis = _make_redis()

    async def fake_db():
        yield db

    async def fake_redis():
        yield redis

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/v1/games/today")
        assert resp.status_code == 200
        data = resp.json()
        assert data["games"] == []
        assert data["slate_status"] == "no_games"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_today_games_returns_game_list():
    mock_game = MagicMock()
    mock_game.game_id = "0022500100"
    mock_game.date = _today_et()
    mock_game.home_team_id = 1
    mock_game.away_team_id = 2
    mock_game.status = "scheduled"

    mock_home = MagicMock()
    mock_home.abbreviation = "BOS"
    mock_away = MagicMock()
    mock_away.abbreviation = "LAL"

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_make_games_result([mock_game]))
    db.get = AsyncMock(
        side_effect=lambda model, tid: mock_home if tid == 1 else mock_away
    )

    redis = _make_redis()

    async def fake_db():
        yield db

    async def fake_redis():
        yield redis

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/v1/games/today")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["games"]) >= 1
        assert data["slate_status"] == "ok"
        game = data["games"][0]
        assert game["game_id"] == "0022500100"
        assert game["home_team"] == "BOS"
        assert game["away_team"] == "LAL"
        assert game["status"] == "scheduled"
        assert redis.setex.await_count >= 1
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_today_games_tomorrow_fallback_is_ok():
    tomorrow = _today_et() + timedelta(days=1)
    mock_game = MagicMock()
    mock_game.game_id = "0022500200"
    mock_game.date = tomorrow
    mock_game.home_team_id = 1
    mock_game.away_team_id = 2
    mock_game.status = "scheduled"

    mock_home = MagicMock()
    mock_home.abbreviation = "NYK"
    mock_away = MagicMock()
    mock_away.abbreviation = "MIA"

    empty = _make_empty_result()
    tomorrow_result = _make_games_result([mock_game])

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[empty, tomorrow_result])
    db.get = AsyncMock(
        side_effect=lambda model, tid: mock_home if tid == 1 else mock_away
    )

    redis = _make_redis()

    async def fake_db():
        yield db

    async def fake_redis():
        yield redis

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/v1/games/today")
        assert resp.status_code == 200
        data = resp.json()
        assert data["slate_status"] == "ok"
        assert len(data["games"]) == 1
        assert data["date"] == str(tomorrow)
        assert data["games"][0]["game_id"] == "0022500200"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_today_games_response_schema():
    db = AsyncMock()
    empty = _make_empty_result()
    db.execute = AsyncMock(side_effect=[empty, empty, empty])
    redis = _make_redis()

    async def fake_db():
        yield db

    async def fake_redis():
        yield redis

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/v1/games/today")
        data = resp.json()
        assert "date" in data
        assert "games" in data
        assert "slate_status" in data
        date.fromisoformat(data["date"])
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_today_games_no_stale_fallback():
    """When no current slate exists, return empty list rather than stale games."""

    empty = _make_empty_result()

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[empty, empty, empty])

    redis = _make_redis()

    async def fake_db():
        yield db

    async def fake_redis():
        yield redis

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/v1/games/today")
        assert resp.status_code == 200
        data = resp.json()
        # The route's "today" is the US Eastern date; date.today() is the runner's (UTC in
        # CI), which is a day ahead between midnight and 5 AM UTC.
        assert data["date"] == str(_today_et())
        assert data["games"] == []
        assert data["slate_status"] == "unavailable"
    finally:
        app.dependency_overrides.clear()


def test_cached_today_payload_without_slate_status_parses():
    """Legacy Redis entries omitted slate_status; default keeps them valid."""
    today = _today_et()
    parsed = TodayGamesResponse.model_validate(
        {
            "date": today,
            "games": [
                {
                    "game_id": "0022500100",
                    "date": today,
                    "home_team_id": 1,
                    "away_team_id": 2,
                    "home_team": "BOS",
                    "away_team": "LAL",
                    "status": "scheduled",
                }
            ],
        }
    )
    assert parsed.slate_status == "ok"


@pytest.mark.asyncio
async def test_today_games_never_calls_upstream_scoreboard():
    assert not hasattr(games_route, "ingest_today_scoreboard")

    empty = _make_empty_result()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[empty, empty, empty])
    redis = _make_redis()

    async def fake_db():
        yield db

    async def fake_redis():
        yield redis

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis

    mock_ingest = AsyncMock()
    mock_cdn = AsyncMock()
    mock_espn = AsyncMock()
    try:
        with (
            patch(
                "chalk.ingestion.nba_fetcher.ingest_today_scoreboard", mock_ingest
            ),
            patch("chalk.ingestion.nba_fetcher._fetch_scoreboard_cdn", mock_cdn),
            patch("chalk.ingestion.nba_fetcher._fetch_scoreboard_espn", mock_espn),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/v1/games/today")
        assert resp.status_code == 200
        mock_ingest.assert_not_awaited()
        mock_cdn.assert_not_awaited()
        mock_espn.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()