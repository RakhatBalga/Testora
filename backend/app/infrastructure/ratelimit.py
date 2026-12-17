"""Rate limiting: a sliding window keyed by client IP (or user id) + route.

Used to blunt brute-force and spam against the auth endpoints and to cap
write-heavy ones. Two backends with the same semantics (at most `max_requests`
in any `window_seconds`, then HTTP 429 with Retry-After):

* Redis (when REDIS_URL is set): a sliding-window log in a sorted set, updated
  atomically by one Lua script, so every API process shares one limit.
* In-process (no REDIS_URL, or Redis unreachable): per-process lists of hit
  times; behind several processes the effective limit scales with their count.
  A Redis error never rejects a request: the check falls back to this backend
  and the outage is logged, so users are not locked out.

Client IP behind a proxy: the right-most X-Forwarded-For hop that is not one of
our own trusted proxies. The left-most entry is client-controlled and must never
be used for rate limiting.
"""

import logging
import threading
import time
import weakref
from collections import defaultdict
from ipaddress import ip_address, ip_network

import uuid

from fastapi import HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from app.infrastructure.config import settings
from app.infrastructure.redis_client import RedisError, get_redis, log_outage

logger = logging.getLogger("testora.ratelimit")

# Sweep expired keys at most this often, so memory stays bounded by the number
# of distinct clients active within one window.
_SWEEP_INTERVAL_SECONDS = 60.0
_MAX_TRACKED_KEYS = 50_000


def _trusted_proxy_networks():
    networks = []
    for raw in settings.TRUSTED_PROXY_CIDRS.split(","):
        value = raw.strip()
        if not value:
            continue
        try:
            networks.append(ip_network(value, strict=False))
        except ValueError:
            continue
    return networks


def _is_trusted_proxy(host: str | None, networks=None) -> bool:
    if not host:
        return False
    try:
        ip = ip_address(host)
    except ValueError:
        return False
    return any(ip in network for network in (networks if networks is not None else _trusted_proxy_networks()))


_first_proxied_request_logged = False


def _log_first_proxied_request(peer: str, forwarded_for: str, resolved: str, trusted: bool) -> None:
    """One-time INFO line so the owner can pick the right TRUSTED_PROXY_CIDRS."""
    global _first_proxied_request_logged
    if _first_proxied_request_logged:
        return
    _first_proxied_request_logged = True
    logger.info(
        "First proxied request: peer=%s X-Forwarded-For=%r peer_is_trusted_proxy=%s resolved_client_ip=%s "
        "TRUSTED_PROXY_CIDRS=%r. Set TRUSTED_PROXY_CIDRS to the range containing the peer (and any other "
        "proxy hops in X-Forwarded-For) so rate limiting sees real client IPs.",
        peer,
        forwarded_for,
        trusted,
        resolved,
        settings.TRUSTED_PROXY_CIDRS,
    )


def client_ip(request: Request) -> str:
    """Resolve the real client address; never trusts the left-most XFF entry."""
    peer = request.client.host if request.client else "unknown"
    forwarded = request.headers.get("x-forwarded-for")
    networks = _trusted_proxy_networks()
    peer_trusted = _is_trusted_proxy(peer, networks)
    resolved = peer
    if forwarded and peer_trusted:
        # Walk from the proxy side inwards; the first hop that is not ours is
        # the address our outermost trusted proxy saw connecting.
        for hop in reversed([h.strip() for h in forwarded.split(",")]):
            try:
                ip_address(hop)
            except ValueError:
                break  # garbage hop: fall back to the peer rather than guess
            if not _is_trusted_proxy(hop, networks):
                resolved = hop
                break
    if forwarded:
        _log_first_proxied_request(peer, forwarded, resolved, peer_trusted)
    return resolved


REDIS_KEY_PREFIX = "testora:ratelimit:"

# Sliding-window log, atomic in Redis. KEYS[1] = bucket; ARGV = now (ms),
# window (ms), limit, unique member. Drops hits older than the window; if the
# bucket is full returns {0, oldest hit ms}, else records the hit and returns {1, 0}.
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
if redis.call('ZCARD', key) >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  return {0, tonumber(oldest[2])}
end
redis.call('ZADD', key, now, ARGV[4])
redis.call('PEXPIRE', key, window)
return {1, 0}
"""


_limiters: "weakref.WeakSet[RateLimiter]" = weakref.WeakSet()


def reset_all_limiters() -> None:
    """Forget every counter (used by tests so state never leaks between them)."""
    for limiter in list(_limiters):
        with limiter._lock:
            limiter._hits.clear()


def _too_many(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many attempts. Please wait and try again.",
        headers={"Retry-After": str(retry_after)},
    )


class RateLimiter:
    def __init__(self, max_requests: int, window_seconds: int, name: str | None = None, redis_client=None):
        self.max_requests = max_requests
        self.window = window_seconds
        self.name = name
        # None = use the shared client from REDIS_URL (if any) at check time.
        self._redis = redis_client
        self._script = None
        self._hits: dict[str, list[float]] = defaultdict(list)
        self._lock = threading.Lock()
        self._last_sweep = time.monotonic()
        _limiters.add(self)

    def _client_ip(self, request: Request) -> str:
        return client_ip(request)

    def _sweep(self, now: float) -> None:
        """Drop keys whose hits all expired (caller holds the lock)."""
        if now - self._last_sweep < _SWEEP_INTERVAL_SECONDS and len(self._hits) < _MAX_TRACKED_KEYS:
            return
        self._last_sweep = now
        for key in [k for k, hits in self._hits.items() if not hits or now - hits[-1] >= self.window]:
            del self._hits[key]

    def _redis_client(self):
        return self._redis if self._redis is not None else get_redis()

    def check(self, key: str) -> None:
        """Count one request for `key`; raise HTTP 429 when over the limit."""
        client = self._redis_client()
        if client is not None:
            try:
                self._check_redis(client, key)
                return
            except RedisError as exc:
                log_outage("rate limiting", exc)
        self._check_local(key)

    def _check_redis(self, client, key: str) -> None:
        if self._script is None or self._script.registered_client is not client:
            self._script = client.register_script(_SLIDING_WINDOW_LUA)
        now_ms = int(time.time() * 1000)
        window_ms = int(self.window * 1000)
        allowed, oldest = self._script(
            keys=[f"{REDIS_KEY_PREFIX}{self.window}:{key}"],
            args=[now_ms, window_ms, self.max_requests, f"{now_ms}-{uuid.uuid4().hex[:12]}"],
            client=client,
        )
        if not int(allowed):
            raise _too_many(max(1, (int(oldest) + window_ms - now_ms) // 1000 + 1))

    def _check_local(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._sweep(now)
            recent = [t for t in self._hits[key] if now - t < self.window]
            if len(recent) >= self.max_requests:
                self._hits[key] = recent
                raise _too_many(int(self.window - (now - recent[0])) + 1)
            recent.append(now)
            self._hits[key] = recent

    async def __call__(self, request: Request) -> None:
        resolved = self._client_ip(request)
        key = f"{resolved}:{request.url.path}"
        try:
            if self._redis_client() is not None:
                # A network round trip: keep it off the event loop.
                await run_in_threadpool(self.check, key)
            else:
                self.check(key)
        except HTTPException:
            # Shows which address the bucket is keyed on. If `peer` is a proxy and
            # `bucket_ip` equals it, every client behind that proxy shares one
            # bucket: add the peer's range to TRUSTED_PROXY_CIDRS.
            logger.info(
                "Rate limited %s: bucket_ip=%s peer=%s X-Forwarded-For=%r",
                request.url.path,
                resolved,
                request.client.host if request.client else "unknown",
                request.headers.get("x-forwarded-for"),
            )
            raise


# 10 auth attempts per IP per minute is generous for humans, painful for bots.
auth_rate_limit = RateLimiter(max_requests=10, window_seconds=60)
