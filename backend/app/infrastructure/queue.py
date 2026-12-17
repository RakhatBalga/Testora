"""arq (Redis) adapter for the `GradingQueue` port (`app/application/ports.py`).

The API's request handlers are synchronous (threadpool), arq is asyncio. The
adapter owns one background event loop thread and runs every Redis call there,
so it works the same from a request thread, a script or a test.

Job identity: `writing-grade:<submission id>`. arq refuses a second job with an
id that is still queued or running, so a double submit or a double retry can
never grade one essay twice. Results are not kept (`keep_result=0` in the
worker), so a later retry of the same submission can reuse the id.
"""

import asyncio
import dataclasses
import threading
from datetime import timedelta

from arq.connections import ArqRedis, RedisSettings, create_pool
from redis.exceptions import RedisError

from app.application.ports import QueueUnavailable
from app.infrastructure.config import settings

WRITING_JOB = "grade_writing"
QUEUE_NAME = "testora:grading"
# Upper bound for one enqueue round trip from a request thread.
_CALL_TIMEOUT_SECONDS = 5.0


def writing_job_id(submission_id: int) -> str:
    return f"writing-grade:{submission_id}"


def redis_settings(url: str | None = None, *, fail_fast: bool = True) -> RedisSettings:
    """arq connection settings for REDIS_URL.

    The API side fails fast (a submit must not hang on a dead Redis); the worker
    keeps arq's default of five connection retries so it can start before Redis.
    """
    base = RedisSettings.from_dsn(url or settings.REDIS_URL)
    if not fail_fast:
        return base
    return dataclasses.replace(base, conn_timeout=2, conn_retries=1, conn_retry_delay=1)


class ArqGradingQueue:
    def __init__(self, url: str | None = None):
        url = url or settings.REDIS_URL
        self._settings = redis_settings(url) if url else None
        self._pool: ArqRedis | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                threading.Thread(target=loop.run_forever, name="arq-client", daemon=True).start()
                self._loop = loop
            return self._loop

    def _run(self, coro):
        if self._settings is None:
            coro.close()
            raise QueueUnavailable("REDIS_URL is not set")
        future = asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())
        try:
            return future.result(timeout=_CALL_TIMEOUT_SECONDS)
        except (RedisError, OSError, TimeoutError, asyncio.TimeoutError) as exc:
            future.cancel()
            raise QueueUnavailable(f"grading queue unavailable: {exc!r}") from exc

    async def _get_pool(self) -> ArqRedis:
        if self._pool is None:
            self._pool = await create_pool(self._settings, default_queue_name=QUEUE_NAME)
        return self._pool

    async def _enqueue(self, submission_id: int) -> bool:
        pool = await self._get_pool()
        job = await pool.enqueue_job(
            WRITING_JOB,
            submission_id,
            _job_id=writing_job_id(submission_id),
            # A job still waiting after the stale window belongs to a submission the
            # sweep has already failed and refunded: arq drops it instead of running it.
            _expires=timedelta(minutes=settings.grading_stale_minutes),
        )
        return job is not None

    async def _ping(self) -> bool:
        pool = await self._get_pool()
        return bool(await pool.ping())

    def enqueue_writing(self, submission_id: int) -> bool:
        return self._run(self._enqueue(submission_id))

    def ping(self) -> bool:
        try:
            return self._run(self._ping())
        except QueueUnavailable:
            return False


_queue: ArqGradingQueue | None = None


def get_arq_queue() -> ArqGradingQueue:
    """The process-wide adapter (created on first use)."""
    global _queue
    if _queue is None:
        _queue = ArqGradingQueue()
    return _queue
