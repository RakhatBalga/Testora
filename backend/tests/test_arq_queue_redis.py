"""The arq adapter and worker against a real Redis.

Skipped unless TEST_REDIS_URL points at a disposable Redis (the suite flushes
the grading queue keys it uses), e.g. TEST_REDIS_URL=redis://localhost:6379/15.
"""

import asyncio
import os

import pytest

from app.application import writing as writing_service
from app.domain.models.writing import WritingSubmission
from app.infrastructure.config import settings
from app.infrastructure.queue import QUEUE_NAME, WRITING_JOB, ArqGradingQueue, redis_settings, writing_job_id

REDIS_URL = os.environ.get("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL is not set")


def _flush():
    import redis

    client = redis.Redis.from_url(REDIS_URL)
    for key in client.scan_iter("arq:*"):
        client.delete(key)
    client.delete(QUEUE_NAME)


@pytest.fixture()
def arq_queue():
    _flush()
    yield ArqGradingQueue(REDIS_URL)
    _flush()


def test_job_id_deduplicates_a_double_enqueue(arq_queue):
    assert arq_queue.ping() is True
    assert arq_queue.enqueue_writing(4242) is True
    assert arq_queue.enqueue_writing(4242) is False  # same submission, same job id
    assert arq_queue.enqueue_writing(4243) is True


def test_unreachable_redis_is_reported_not_raised_by_ping():
    assert ArqGradingQueue("redis://127.0.0.1:1/0").ping() is False


def test_worker_grades_a_job_end_to_end(arq_queue, api, monkeypatch):
    from arq.worker import Worker, func

    from app import worker as worker_module
    from tests.test_grading_queue import ESSAY, CountingGrader

    monkeypatch.setattr(settings, "GRADING_MODE", "queue")
    monkeypatch.setattr(writing_service, "get_grading_queue", lambda: arq_queue)
    grader = CountingGrader()
    monkeypatch.setattr(writing_service, "get_writing_grader", lambda: grader)
    monkeypatch.setattr(worker_module, "SessionLocal", api.Session)
    from app.domain.models.writing import WritingTask

    with api.Session() as db:
        task = WritingTask(task_type=2, title="Task 2", prompt="Discuss.", min_words=50, duration_minutes=40)
        db.add(task)
        db.commit()
        task_id = task.id

    res = api.client.post("/writing/submit", json={"task_id": task_id, "text": ESSAY}, headers=api.headers)
    assert res.status_code == 202
    submission_id = res.json()["id"]
    assert arq_queue.enqueue_writing(submission_id) is False  # its job is still waiting

    async def run_worker_once():
        # Built inside the running loop: arq binds the worker to the current loop.
        worker = Worker(
            functions=[func(worker_module.grade_writing, name=WRITING_JOB, max_tries=settings.GRADING_JOB_MAX_TRIES)],
            redis_settings=redis_settings(REDIS_URL),
            queue_name=QUEUE_NAME,
            keep_result=0,
            burst=True,
            poll_delay=0.05,
            handle_signals=False,
        )
        await asyncio.wait_for(worker.main(), 30)
        await worker.close()
        return worker

    worker = asyncio.run(run_worker_once())
    assert worker.jobs_complete == 1

    with api.Session() as db:
        row = db.get(WritingSubmission, submission_id)
        assert row.status == "graded" and row.band == 7.0
    assert grader.calls == 1
    # No result is kept, so the id is free again for a later manual retry.
    assert arq_queue.enqueue_writing(submission_id) is True
    assert writing_job_id(submission_id) == f"writing-grade:{submission_id}"
