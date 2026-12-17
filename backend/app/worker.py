"""Background worker that grades queued Writing submissions (GRADING_MODE=queue).

Run it next to the API, from backend/:

    arq app.worker.WorkerSettings

It is a composition root like `app.main`: it binds the ports (`app.bootstrap`)
and calls the same application service the API uses in sync mode, so grading,
quota and refund rules are identical. Per job:

* the submission must still be "queued", otherwise the job is skipped
  (double enqueue, a job that outlived the stale sweep, a manual retry);
* a transient error (grading slots busy, database or connection blip) puts the
  submission back to "queued" and retries the job after a back-off, up to
  GRADING_JOB_MAX_TRIES runs in total; after the last one it is marked failed;
* provider errors are already retried inside the AI transport (3 attempts per
  call, `infrastructure/ai/retry.py`); a grading that still fails is stored as
  failed with the review refunded, exactly as in sync mode;
* every 5 minutes (and at start-up) a sweep marks queued or pending submissions
  older than the stale window as failed and refunds them.
"""

import asyncio
import logging

from arq import Retry, cron
from arq.worker import func
from sqlalchemy.exc import InterfaceError, OperationalError

from app import bootstrap  # noqa: F401 - binds the application's ports
from app.application import writing
from app.application.ai_gate import GradingBusy
from app.infrastructure.config import settings
from app.infrastructure.database import SessionLocal
from app.infrastructure.logging import configure_logging
from app.infrastructure.queue import QUEUE_NAME, WRITING_JOB, redis_settings

logger = logging.getLogger("testora.worker")

# Worth running the job again: the same grading may succeed in a moment.
TRANSIENT_ERRORS = (GradingBusy, OperationalError, InterfaceError, ConnectionError, TimeoutError)
# Delay before the 2nd, 3rd, ... run of a job that hit a transient error.
RETRY_BACKOFF_SECONDS = (10, 30, 60)
STALE_SWEEP_MINUTES = set(range(0, 60, 5))


def retry_delay(job_try: int) -> int:
    return RETRY_BACKOFF_SECONDS[min(job_try, len(RETRY_BACKOFF_SECONDS)) - 1]


def process_grading_job(session_factory, submission_id: int, job_try: int) -> str:
    """Grade one queued submission; raise arq.Retry on a transient error.

    Returns "graded", "failed" or "skipped". Synchronous: runs in a thread.
    """
    with session_factory() as db:
        try:
            return writing.grade_queued_writing(db, submission_id)
        except TRANSIENT_ERRORS as exc:
            if job_try < settings.GRADING_JOB_MAX_TRIES:
                delay = retry_delay(job_try)
                logger.warning(
                    "Grading of writing submission %s hit a transient error (try %s/%s), retrying in %ss: %r",
                    submission_id,
                    job_try,
                    settings.GRADING_JOB_MAX_TRIES,
                    delay,
                    exc,
                )
                writing.requeue_writing(db, submission_id)
                raise Retry(defer=delay) from exc
            logger.error("Grading of writing submission %s failed after %s tries: %r", submission_id, job_try, exc)
            writing.fail_writing(db, submission_id)
            return "failed"
        except Exception:
            logger.exception("Grading of writing submission %s failed", submission_id)
            writing.fail_writing(db, submission_id)
            return "failed"


def sweep_stale(session_factory) -> int:
    with session_factory() as db:
        return writing.reconcile_stale_writing(db)


async def grade_writing(ctx: dict, submission_id: int) -> str:
    # The grading path is synchronous (SQLAlchemy, blocking AI clients).
    outcome = await asyncio.to_thread(process_grading_job, SessionLocal, submission_id, ctx["job_try"])
    logger.info("Writing submission %s: %s", submission_id, outcome)
    return outcome


async def sweep_stale_gradings(ctx: dict) -> int:
    swept = await asyncio.to_thread(sweep_stale, SessionLocal)
    if swept:
        logger.warning("Stale sweep: %s stale writing grading(s) marked failed or released", swept)
    return swept


async def startup(ctx: dict) -> None:
    configure_logging()
    # Same guard as the API: never grade production essays with the mock grader.
    from app.main import _validate_ai_configuration

    _validate_ai_configuration()
    logger.info(
        "Grading worker started (queue %s, max %s concurrent jobs)", QUEUE_NAME, settings.MAX_CONCURRENT_GRADINGS
    )


class WorkerSettings:
    functions = [
        func(
            grade_writing,
            name=WRITING_JOB,
            max_tries=settings.GRADING_JOB_MAX_TRIES,
            # A grading may legitimately run up to the stale window.
            timeout=settings.grading_stale_minutes * 60,
        )
    ]
    cron_jobs = [cron(sweep_stale_gradings, minute=STALE_SWEEP_MINUTES, run_at_startup=True)]
    redis_settings = redis_settings(settings.REDIS_URL or "redis://localhost:6379/0", fail_fast=False)
    queue_name = QUEUE_NAME
    # The grading gate admits MAX_CONCURRENT_GRADINGS model calls per process.
    max_jobs = settings.MAX_CONCURRENT_GRADINGS
    # Results live in PostgreSQL; not keeping them in Redis frees the job id, so
    # a later manual retry of the same submission can be enqueued again.
    keep_result = 0
    # Liveness key for `arq --check app.worker.WorkerSettings` (compose health check).
    health_check_interval = 60
    on_startup = startup
