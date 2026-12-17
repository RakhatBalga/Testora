"""Shared synchronous Redis client for the rate limiter and the cache.

One lazily created client per process, with short socket timeouts: Redis is an
optimisation for these two (both fall back to in-process state), so an outage
must cost a request a few hundred milliseconds at most, never hang it.
The job queue uses arq's own async connection (see `queue.py`).
"""

import logging
import threading
import time

import redis

from app.infrastructure.config import settings

logger = logging.getLogger("testora.redis")

SOCKET_TIMEOUT_SECONDS = 0.5
# Log a Redis outage at most this often per component, so a dead Redis does not
# flood the logs with one line per request.
_OUTAGE_LOG_INTERVAL_SECONDS = 60.0

_client: redis.Redis | None = None
_client_lock = threading.Lock()
_last_outage_log: dict[str, float] = {}

RedisError = redis.RedisError


def get_redis() -> redis.Redis | None:
    """The process-wide client, or None when REDIS_URL is not set."""
    global _client
    if not settings.REDIS_URL:
        return None
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = redis.Redis.from_url(
                    settings.REDIS_URL,
                    socket_timeout=SOCKET_TIMEOUT_SECONDS,
                    socket_connect_timeout=SOCKET_TIMEOUT_SECONDS,
                    health_check_interval=30,
                )
    return _client


def ping_redis(client: redis.Redis | None = None) -> bool:
    client = client or get_redis()
    if client is None:
        return False
    try:
        return bool(client.ping())
    except RedisError:
        return False


def log_outage(component: str, exc: Exception, fallback: str = "using the in-process fallback") -> None:
    """Warn that `component` degraded because Redis failed (rate-limited log)."""
    now = time.monotonic()
    if now - _last_outage_log.get(component, float("-inf")) < _OUTAGE_LOG_INTERVAL_SECONDS:
        return
    _last_outage_log[component] = now
    logger.warning("Redis unavailable for %s, %s: %s", component, fallback, exc)
