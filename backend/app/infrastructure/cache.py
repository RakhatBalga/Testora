"""Cache adapters for the `Cache` port (`app/application/ports.py`).

`RedisCache` is shared by every API process; `InMemoryCache` is per process and
is used when REDIS_URL is empty. Both store JSON-compatible values with a TTL.
A Redis outage turns reads into misses and writes into no-ops (logged), so the
caller always falls through to the database.
"""

import json
import threading
import time
from typing import Any

import redis

from app.infrastructure.redis_client import RedisError, get_redis, log_outage

KEY_PREFIX = "testora:cache:"
# Bounds the in-process cache; the catalogue uses two keys.
_MAX_ENTRIES = 1024
_CACHE_FALLBACK = "reading from the database instead"


class InMemoryCache:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if self._clock() >= expires_at:
                del self._data[key]
                return None
            return value

    def set(self, key: str, value: Any, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            return
        # Round-trip through JSON so callers get the same detached copies and the
        # same type coercions as from Redis.
        stored = json.loads(json.dumps(value, default=str))
        with self._lock:
            if len(self._data) >= _MAX_ENTRIES and key not in self._data:
                now = self._clock()
                for stale in [k for k, (exp, _) in self._data.items() if exp <= now]:
                    del self._data[stale]
                if len(self._data) >= _MAX_ENTRIES:
                    self._data.pop(next(iter(self._data)))
            self._data[key] = (self._clock() + ttl_seconds, stored)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def delete_prefix(self, prefix: str) -> int:
        with self._lock:
            keys = [k for k in self._data if k.startswith(prefix)]
            for key in keys:
                del self._data[key]
        return len(keys)


class RedisCache:
    def __init__(self, client: redis.Redis):
        self._client = client

    def get(self, key: str) -> Any | None:
        try:
            raw = self._client.get(KEY_PREFIX + key)
        except RedisError as exc:
            log_outage("cache", exc, _CACHE_FALLBACK)
            return None
        return None if raw is None else json.loads(raw)

    def set(self, key: str, value: Any, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            return
        try:
            self._client.set(KEY_PREFIX + key, json.dumps(value, default=str), ex=ttl_seconds)
        except RedisError as exc:
            log_outage("cache", exc, _CACHE_FALLBACK)

    def delete(self, key: str) -> None:
        try:
            self._client.delete(KEY_PREFIX + key)
        except RedisError as exc:
            log_outage("cache", exc, _CACHE_FALLBACK)

    def delete_prefix(self, prefix: str) -> int:
        deleted = 0
        try:
            batch = []
            for key in self._client.scan_iter(match=_escape_glob(KEY_PREFIX + prefix) + "*", count=200):
                batch.append(key)
                if len(batch) >= 200:
                    deleted += self._client.delete(*batch)
                    batch = []
            if batch:
                deleted += self._client.delete(*batch)
        except RedisError as exc:
            log_outage("cache", exc, _CACHE_FALLBACK)
        return deleted


def _escape_glob(value: str) -> str:
    return "".join("\\" + ch if ch in "*?[]\\" else ch for ch in value)


def build_cache():
    """Redis when REDIS_URL is set, otherwise a per-process cache."""
    client = get_redis()
    return RedisCache(client) if client is not None else InMemoryCache()
