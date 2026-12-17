"""The Redis rate-limit backend: same limits as in-process, shared, fail-open to local."""

import pytest
from fastapi import HTTPException

from app.infrastructure import ratelimit
from app.infrastructure.ratelimit import RateLimiter

fakeredis = pytest.importorskip("fakeredis")
pytest.importorskip("lupa")  # fakeredis runs Lua scripts through lupa


@pytest.fixture()
def redis_client():
    return fakeredis.FakeRedis()


def test_redis_backend_allows_the_limit_then_answers_429(redis_client):
    limiter = RateLimiter(max_requests=10, window_seconds=60, redis_client=redis_client)

    for _ in range(10):
        limiter.check("203.0.113.10:/auth/login")
    with pytest.raises(HTTPException) as exc:
        limiter.check("203.0.113.10:/auth/login")

    assert exc.value.status_code == 429
    assert 1 <= int(exc.value.headers["Retry-After"]) <= 61
    # Another client has its own bucket.
    limiter.check("198.51.100.7:/auth/login")


def test_redis_backend_is_shared_between_processes(redis_client):
    # Two limiter instances stand in for two API processes on one Redis.
    first = RateLimiter(max_requests=3, window_seconds=60, redis_client=redis_client)
    second = RateLimiter(max_requests=3, window_seconds=60, redis_client=redis_client)

    first.check("k")
    second.check("k")
    first.check("k")
    with pytest.raises(HTTPException):
        second.check("k")


def test_redis_window_slides(redis_client, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(ratelimit.time, "time", lambda: now[0])
    limiter = RateLimiter(max_requests=2, window_seconds=60, redis_client=redis_client)

    limiter.check("k")
    now[0] += 30
    limiter.check("k")
    with pytest.raises(HTTPException) as exc:
        limiter.check("k")
    assert exc.value.headers["Retry-After"] == "31"
    now[0] += 31  # the first hit left the window
    limiter.check("k")
    # The bucket key expires with the window, so idle clients cost no memory.
    assert 0 < redis_client.pttl(f"{ratelimit.REDIS_KEY_PREFIX}60:k") <= 60_000


class _BrokenRedis:
    def register_script(self, script):
        def run(**kwargs):
            raise ratelimit.RedisError("connection refused")

        run.registered_client = self
        return run


def test_redis_outage_falls_back_to_the_in_process_limiter(caplog):
    limiter = RateLimiter(max_requests=2, window_seconds=60, redis_client=_BrokenRedis())

    limiter.check("k")  # no exception: the request is not rejected because Redis failed
    limiter.check("k")
    with pytest.raises(HTTPException) as exc:
        limiter.check("k")  # the local fallback still enforces the limit
    assert exc.value.status_code == 429
    assert "in-process fallback" in caplog.text


def test_without_redis_url_the_in_process_limiter_is_used(monkeypatch):
    monkeypatch.setattr(ratelimit, "get_redis", lambda: None)
    limiter = RateLimiter(max_requests=1, window_seconds=60)

    limiter.check("k")
    with pytest.raises(HTTPException):
        limiter.check("k")
    assert "k" in limiter._hits


def test_auth_endpoint_limit_through_redis(api, monkeypatch, redis_client):
    monkeypatch.setattr(ratelimit, "get_redis", lambda: redis_client)

    codes = [
        api.client.post("/auth/login", data={"username": "nobody", "password": "wrong-password"}).status_code
        for _ in range(11)
    ]

    assert 429 not in codes[:10]
    assert codes[10] == 429
    assert any(key.startswith(ratelimit.REDIS_KEY_PREFIX.encode()) for key in redis_client.keys())
