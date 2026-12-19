"""Tests for the rate-limiting middleware and cache-bypass token gate."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from chalk.api import ratelimit
from chalk.api.dependencies import get_db, get_redis
from chalk.api.main import app
from chalk.config import settings


class FakeRedisCounter:
    """Minimal in-memory stand-in for the Redis commands the limiter uses."""

    def __init__(self):
        self.counts: dict[str, int] = {}

    async def set(self, key: str, value: int, ex: int | None = None, nx: bool = False) -> bool | None:
        if nx and key in self.counts:
            return None
        self.counts[key] = int(value)
        return True

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]


def _mock_db_empty():
    """DB session whose queries return no rows."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.scalar.return_value = None
    result.scalar_one_or_none.return_value = None
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    return db


def _mock_redis():
    r = AsyncMock()
    r.get = AsyncMock(return_value=None)
    r.set = AsyncMock(return_value=True)
    r.setex = AsyncMock()
    r.delete = AsyncMock(return_value=1)
    r.aclose = AsyncMock()
    return r


@pytest.fixture
def api_client_factory(monkeypatch):
    """Override app dependencies with mocks and yield a client factory."""
    db = _mock_db_empty()
    redis = _mock_redis()

    async def fake_db():
        yield db

    async def fake_redis():
        yield redis

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis
    # Avoid outbound NBA API calls from the /today auto-ingest fallback.
    monkeypatch.setattr(
        "chalk.api.routes.games.ingest_today_scoreboard", AsyncMock(return_value=0)
    )

    def make():
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    yield make
    app.dependency_overrides.clear()


@pytest.fixture
def limiter_on(monkeypatch):
    """Enable rate limiting against an in-memory counter."""
    fake = FakeRedisCounter()
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(ratelimit, "_get_redis", lambda: fake)
    monkeypatch.setattr(ratelimit, "_redis_retry_at", 0.0)
    return fake


async def test_returns_429_after_limit(api_client_factory, limiter_on, monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_PER_MINUTE", 3)
    async with api_client_factory() as client:
        for _ in range(3):
            resp = await client.get("/v1/games/today")
            assert resp.status_code == 200
        resp = await client.get("/v1/games/today")
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers


async def test_predict_paths_use_stricter_limit(api_client_factory, limiter_on, monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_PER_MINUTE", 100)
    monkeypatch.setattr(settings, "RATE_LIMIT_PREDICT_PER_MINUTE", 1)
    async with api_client_factory() as client:
        resp1 = await client.get("/v1/games/0042500401/predict")
        resp2 = await client.get("/v1/games/0042500401/predict")
    # First request passes the limiter (404: game not in mocked DB), second is throttled.
    assert resp1.status_code == 404
    assert resp2.status_code == 429


async def test_health_is_exempt(api_client_factory, limiter_on, monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_PER_MINUTE", 1)
    async with api_client_factory() as client:
        for _ in range(5):
            resp = await client.get("/v1/health")
            assert resp.status_code == 200


async def test_degrades_to_local_counter_when_redis_unavailable(
    api_client_factory, monkeypatch
):
    """A Redis outage must not remove the limit entirely.

    This previously asserted fail-open: every request was allowed when Redis
    was unreachable. That is worse than it sounds, because the ingest stampede
    lock in routes/games.py ALSO defaults to acquired on a Redis error - so one
    outage removed both abuse controls at the same moment, exactly when the
    backend could least absorb the load.

    The limiter now degrades to an in-process counter instead.
    """
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_PER_MINUTE", 2)

    def broken():
        raise ConnectionError("redis down")

    monkeypatch.setattr(ratelimit, "_get_redis", broken)
    monkeypatch.setattr(ratelimit, "_redis_retry_at", 0.0)
    # Start from a clean slate so an earlier test's counts don't leak in.
    ratelimit._local_counts.clear()
    ratelimit._local_window = None

    async with api_client_factory() as client:
        # Requests up to the limit are still served - the API stays up.
        for _ in range(2):
            assert (await client.get("/v1/games/today")).status_code == 200
        # Beyond it, the local counter still throttles.
        assert (await client.get("/v1/games/today")).status_code == 429


async def test_redis_failure_backs_off_before_retrying(api_client_factory, monkeypatch):
    """After a Redis failure, later requests skip Redis until the backoff expires.

    Otherwise every request during an outage waits out the socket timeout and
    logs its own warning.
    """
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_PER_MINUTE", 100)
    monkeypatch.setattr(ratelimit, "_redis_retry_at", 0.0)
    ratelimit._local_counts.clear()
    ratelimit._local_window = None

    attempts = 0

    def broken():
        nonlocal attempts
        attempts += 1
        raise ConnectionError("redis down")

    monkeypatch.setattr(ratelimit, "_get_redis", broken)
    clock = [1_000_000.0]
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: clock[0]))

    async with api_client_factory() as client:
        for _ in range(3):
            assert (await client.get("/v1/games/today")).status_code == 200
        assert attempts == 1

        clock[0] += ratelimit._REDIS_RETRY_SECONDS
        assert (await client.get("/v1/games/today")).status_code == 200
        assert attempts == 2


async def test_local_counter_resets_on_window_rollover(monkeypatch):
    """The in-process fallback must use fixed windows, not accumulate forever."""
    ratelimit._local_counts.clear()
    ratelimit._local_window = None

    assert ratelimit._local_incr("k", window=100) == 1
    assert ratelimit._local_incr("k", window=100) == 2
    # New minute -> counts reset.
    assert ratelimit._local_incr("k", window=101) == 1


async def test_local_counter_is_bounded(monkeypatch):
    """A caller rotating identifiers must not grow the fallback map without limit."""
    ratelimit._local_counts.clear()
    ratelimit._local_window = None

    for i in range(ratelimit._MAX_LOCAL_KEYS + 50):
        ratelimit._local_incr(f"key-{i}", window=200)

    assert len(ratelimit._local_counts) <= ratelimit._MAX_LOCAL_KEYS


async def test_local_counter_overflow_fails_closed_and_preserves_counts():
    """Overflow must throttle the new key, not reset everyone else's.

    Bounding the map by clearing it made the ceiling resettable by the party it
    constrains - flush with 10k keys, spend your allowance, flush again - and
    the flush also zeroed legitimate callers' counters. New keys are now
    throttled once the map is full.
    """
    ratelimit._local_counts.clear()
    ratelimit._local_window = None

    # An established caller with a count worth protecting.
    assert ratelimit._local_incr("victim", window=300) == 1
    assert ratelimit._local_incr("victim", window=300) == 2

    # Fill the map.
    for i in range(ratelimit._MAX_LOCAL_KEYS):
        ratelimit._local_incr(f"filler-{i}", window=300)

    # A brand-new key is refused rather than admitted.
    assert ratelimit._local_incr("attacker", window=300) == ratelimit._OVERFLOW_COUNT
    assert len(ratelimit._local_counts) <= ratelimit._MAX_LOCAL_KEYS

    # And the established caller's count survived - it was not reset.
    assert ratelimit._local_counts["victim"] == 2


async def test_nocache_without_token_is_rejected(api_client_factory, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_INVALIDATION_TOKEN", "sekrit")
    async with api_client_factory() as client:
        resp = await client.get("/v1/games/0042500401/predict?nocache=true")
    assert resp.status_code == 403


async def test_nocache_with_wrong_token_is_rejected(api_client_factory, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_INVALIDATION_TOKEN", "sekrit")
    async with api_client_factory() as client:
        resp = await client.get(
            "/v1/games/0042500401/predict?nocache=true",
            headers={"X-Invalidation-Token": "wrong"},
        )
    assert resp.status_code == 403


async def test_nocache_disabled_when_no_token_configured(api_client_factory, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_INVALIDATION_TOKEN", "")
    async with api_client_factory() as client:
        resp = await client.get(
            "/v1/games/0042500401/predict?nocache=true",
            headers={"X-Invalidation-Token": "anything"},
        )
    assert resp.status_code == 403


async def test_nocache_with_valid_token_bypasses_cache(api_client_factory, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_INVALIDATION_TOKEN", "sekrit")
    async with api_client_factory() as client:
        # Game not in mocked DB → 404 proves the request passed the token gate.
        resp = await client.get(
            "/v1/games/0042500401/predict?nocache=true",
            headers={"X-Invalidation-Token": "sekrit"},
        )
    assert resp.status_code == 404


async def test_today_auto_ingest_skipped_when_lock_held(monkeypatch):
    """When another worker holds the ingest lock, no outbound fetch happens."""
    db = _mock_db_empty()
    redis = _mock_redis()
    redis.set = AsyncMock(return_value=None)  # lock not acquired

    async def fake_db():
        yield db

    async def fake_redis():
        yield redis

    mock_ingest = AsyncMock(return_value=0)
    monkeypatch.setattr("chalk.api.routes.games.ingest_today_scoreboard", mock_ingest)

    app.dependency_overrides[get_db] = fake_db
    app.dependency_overrides[get_redis] = fake_redis
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/v1/games/today")
        assert resp.status_code == 200
        mock_ingest.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


class _FakeClient:
    def __init__(self, host: str):
        self.host = host


class _FakeRequest:
    """Minimal stand-in for starlette's Request for _client_ip()."""

    def __init__(self, headers: dict, peer: str | None = "10.0.0.1"):
        self.headers = headers
        self.client = _FakeClient(peer) if peer else None


def test_client_ip_uses_nth_entry_from_the_right(monkeypatch):
    """With one trusted proxy the client address is the last XFF entry.

    Entries to the left of it are supplied by the caller. Taking the leftmost
    would let anyone choose their own rate-limit bucket.
    """
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    req = _FakeRequest({"x-forwarded-for": "1.2.3.4, 203.0.113.7"})
    assert ratelimit._client_ip(req) == "203.0.113.7"


def test_client_ip_prepended_spoof_is_ignored(monkeypatch):
    """A caller-prepended entry must not become the bucket key.

    This is the case that matters in production. A request to the public URL
    always traverses the edge proxy, which APPENDS the address it observed - so
    a caller who sends ``X-Forwarded-For: 9.9.9.9`` produces
    ``9.9.9.9, <their real address>`` and still lands in their own bucket. Only
    the rightmost entry was written by a hop we control.
    """
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    req = _FakeRequest({"x-forwarded-for": "9.9.9.9, 198.51.100.4"})
    assert ratelimit._client_ip(req) == "198.51.100.4"


def test_client_ip_falls_back_when_chain_is_shorter_than_configured(monkeypatch):
    """Too few hops means the request did not traverse the expected chain.

    Residual limitation, stated honestly: with ``TRUSTED_PROXY_HOPS = 1`` a
    single-entry header is indistinguishable from a legitimate one-hop request,
    so it IS trusted - the header alone cannot tell the two apart. That is safe
    on Railway because the public URL always passes through the edge; it would
    not be safe if the container were directly reachable, in which case
    ``TRUSTED_PROXY_HOPS`` should be 0.
    """
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 2)
    # Two hops expected, one supplied -> the chain is wrong, use the peer.
    req = _FakeRequest({"x-forwarded-for": "9.9.9.9"}, peer="198.51.100.4")
    assert ratelimit._client_ip(req) == "198.51.100.4"


def test_client_ip_ignores_header_entirely_when_no_proxy_configured(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 0)
    req = _FakeRequest({"x-forwarded-for": "9.9.9.9"}, peer="198.51.100.4")
    assert ratelimit._client_ip(req) == "198.51.100.4"


def test_client_ip_handles_two_hops(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 2)
    req = _FakeRequest({"x-forwarded-for": "1.2.3.4, 203.0.113.7, 10.0.0.9"})
    assert ratelimit._client_ip(req) == "203.0.113.7"


def test_client_ip_falls_back_when_no_header(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    assert ratelimit._client_ip(_FakeRequest({}, peer="198.51.100.4")) == "198.51.100.4"
    assert ratelimit._client_ip(_FakeRequest({}, peer=None)) == "unknown"


def test_client_ip_rejects_non_ip_entry(monkeypatch):
    """A misconfigured hop count must not let a caller mint arbitrary buckets.

    If TRUSTED_PROXY_HOPS is set higher than the real hop count, the selected
    entry is one the caller wrote. Without an IP check that could be any string,
    giving them a fresh bucket per request while honest traffic - which sends no
    header, falls short of the hop count, and lands on the shared proxy peer -
    collapses into one bucket. That is worse than having no limiter.
    """
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 2)
    req = _FakeRequest(
        {"x-forwarded-for": "not-an-ip, 198.51.100.9"}, peer="203.0.113.1"
    )
    assert ratelimit._client_ip(req) == "203.0.113.1"


def test_client_ip_accepts_ipv6(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    req = _FakeRequest({"x-forwarded-for": "2001:db8::1"})
    assert ratelimit._client_ip(req) == "2001:db8::1"


def test_client_ip_accepts_ipv4_with_port(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    req = _FakeRequest({"x-forwarded-for": "198.51.100.9:41234"})
    assert ratelimit._client_ip(req) == "198.51.100.9"


def test_client_ip_alternate_spellings_share_one_bucket(monkeypatch):
    """One address must map to one bucket however it is written.

    The bucket key is the selected XFF entry, so if a port or a non-canonical
    IPv6 form survived into it, a caller who controls that entry (a hop count
    set higher than the real chain) could rotate ports or spellings to get a
    fresh allowance per request - the same bypass the IP check exists to close.
    """
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 2)
    v4 = {
        ratelimit._client_ip(_FakeRequest({"x-forwarded-for": f"{entry}, 10.0.0.9"}))
        for entry in ("203.0.113.7", "203.0.113.7:1", "203.0.113.7:65535")
    }
    assert v4 == {"203.0.113.7"}

    v6 = {
        ratelimit._client_ip(_FakeRequest({"x-forwarded-for": f"{entry}, 10.0.0.9"}))
        for entry in ("2001:db8::1", "2001:0db8:0:0:0:0:0:1", "[2001:DB8::1]:443")
    }
    assert v6 == {"2001:db8::1"}


def test_trusted_proxy_hops_is_bounded():
    """An out-of-range hop count must be rejected at config load, not silently used."""
    import pydantic
    import pytest as _pytest

    from chalk.config import Settings

    with _pytest.raises(pydantic.ValidationError):
        Settings(TRUSTED_PROXY_HOPS=99)
    with _pytest.raises(pydantic.ValidationError):
        Settings(TRUSTED_PROXY_HOPS=-1)
