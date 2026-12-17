"""Writing grading through the job queue (GRADING_MODE=queue).

The queue is the `GradingQueue` port with an in-memory fake adapter; the worker
side is `app.worker.process_grading_job`, run here in the test thread.
"""

from datetime import timedelta

import pytest
from arq import Retry
from sqlalchemy.exc import OperationalError

from app.application import writing as writing_service
from app.application.ports import QueueUnavailable
from app.domain.models.ai_quota import AIReservation
from app.domain.models.writing import WritingSubmission, WritingTask
from app.infrastructure.ai.base import Feedback
from app.infrastructure.config import settings
from app.infrastructure.time import utcnow
from app.worker import process_grading_job, retry_delay

ESSAY = (
    "Family influence matters because parents model behaviour every day. Schools can teach civic duties "
    "and teamwork, but children usually copy habits that they see repeatedly at home, so parental examples "
    "shape kindness, responsibility, and honesty. For this reason, a balanced approach is best, with "
    "teachers providing structure while families reinforce values through daily routines and conversations. "
    "This combination gives young people consistent guidance in many different settings."
)


class FakeGradingQueue:
    """In-memory GradingQueue: the job id is the submission id, as in the arq adapter."""

    def __init__(self):
        self.jobs: list[int] = []
        self.down = False

    def enqueue_writing(self, submission_id: int) -> bool:
        if self.down:
            raise QueueUnavailable("redis down")
        if submission_id in self.jobs:
            return False
        self.jobs.append(submission_id)
        return True

    def ping(self) -> bool:
        return not self.down

    def take(self) -> int:
        return self.jobs.pop(0)


class CountingGrader:
    def __init__(self, error: bool = False, raises: BaseException | None = None):
        self.calls = 0
        self.error = error
        self.raises = raises

    def grade(self, *, task_type, prompt, text, min_words):
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        if self.error:
            return Feedback(band=0.0, criteria={}, summary="provider timeout", suggestions=[], error=True)
        return Feedback(
            band=7.0,
            criteria={
                "Task Response": 7.0,
                "Coherence & Cohesion": 7.0,
                "Lexical Resource": 7.0,
                "Grammatical Range & Accuracy": 7.0,
            },
            summary="Good.",
            suggestions=["More examples."],
        )

    def improve(self, *, task_type, prompt, text):
        return None


@pytest.fixture()
def queue_api(api, monkeypatch):
    queue = FakeGradingQueue()
    monkeypatch.setattr(settings, "GRADING_MODE", "queue")
    monkeypatch.setattr(writing_service, "get_grading_queue", lambda: queue)
    with api.Session() as db:
        task = WritingTask(task_type=2, title="Task 2", prompt="Discuss.", min_words=50, duration_minutes=40)
        db.add(task)
        db.commit()
        api.task_id = task.id
    api.queue = queue
    return api


def _use_grader(monkeypatch, grader):
    monkeypatch.setattr(writing_service, "get_writing_grader", lambda: grader)
    return grader


def _submit(api, headers=None, **body):
    return api.client.post(
        "/writing/submit",
        json={"task_id": api.task_id, "text": ESSAY, **body},
        headers={**api.headers, **(headers or {})},
    )


def _row(api, submission_id) -> WritingSubmission:
    with api.Session() as db:
        row = db.get(WritingSubmission, submission_id)
        db.expunge(row)
        return row


def _remaining(api) -> int:
    return api.client.get("/writing/quota", headers=api.headers).json()["remaining"]


def test_submit_in_queue_mode_answers_202_and_enqueues_without_grading(queue_api, monkeypatch):
    grader = _use_grader(monkeypatch, CountingGrader())

    res = _submit(queue_api)

    assert res.status_code == 202
    body = res.json()
    assert body["status"] == "queued" and body["band"] is None
    assert queue_api.queue.jobs == [body["id"]]
    assert grader.calls == 0
    # Polling sees the queued state until the worker runs.
    polled = queue_api.client.get(f"/writing/submissions/{body['id']}", headers=queue_api.headers)
    assert polled.status_code == 200 and polled.json()["status"] == "queued"


def test_worker_grades_the_queued_submission(queue_api, monkeypatch):
    grader = _use_grader(monkeypatch, CountingGrader())
    submission_id = _submit(queue_api).json()["id"]

    outcome = process_grading_job(queue_api.Session, queue_api.queue.take(), job_try=1)

    assert outcome == "graded"
    assert grader.calls == 1
    res = queue_api.client.get(f"/writing/submissions/{submission_id}", headers=queue_api.headers).json()
    assert res["status"] == "graded" and res["band"] == 7.0
    assert _remaining(queue_api) == settings.FREE_WRITING_SUBMISSIONS - 1


def test_worker_failure_marks_failed_and_refunds(queue_api, monkeypatch):
    _use_grader(monkeypatch, CountingGrader(error=True))
    submission_id = _submit(queue_api).json()["id"]

    assert process_grading_job(queue_api.Session, queue_api.queue.take(), job_try=1) == "failed"

    row = _row(queue_api, submission_id)
    assert row.status == "failed" and row.band is None
    assert row.feedback["summary"] == writing_service.GRADING_FAILED_SUMMARY
    assert _remaining(queue_api) == settings.FREE_WRITING_SUBMISSIONS
    with queue_api.Session() as db:
        assert db.query(AIReservation).filter(AIReservation.status == "reserved").count() == 0


def test_double_enqueue_and_duplicate_job_grade_once(queue_api, monkeypatch):
    grader = _use_grader(monkeypatch, CountingGrader())
    submission_id = _submit(queue_api).json()["id"]

    # The job id is the submission id: a second enqueue is refused.
    assert queue_api.queue.enqueue_writing(submission_id) is False
    assert queue_api.queue.jobs == [submission_id]

    assert process_grading_job(queue_api.Session, submission_id, job_try=1) == "graded"
    # A late duplicate run finds the submission no longer queued.
    assert process_grading_job(queue_api.Session, submission_id, job_try=1) == "skipped"
    assert grader.calls == 1


def test_idempotency_key_header_returns_the_same_submission(queue_api, monkeypatch):
    _use_grader(monkeypatch, CountingGrader())
    key = {"Idempotency-Key": "essay-key-0001"}

    first = _submit(queue_api, headers=key)
    second = _submit(queue_api, headers=key)

    assert first.status_code == second.status_code == 202
    assert first.json()["id"] == second.json()["id"]
    assert queue_api.queue.jobs == [first.json()["id"]]
    assert _submit(queue_api, headers={"Idempotency-Key": "bad key!"}).status_code == 422


def test_stale_queued_submission_is_failed_and_its_job_skipped(queue_api, monkeypatch):
    grader = _use_grader(monkeypatch, CountingGrader())
    submission_id = _submit(queue_api).json()["id"]
    with queue_api.Session() as db:
        row = db.get(WritingSubmission, submission_id)
        row.status_updated_at = utcnow() - timedelta(minutes=settings.grading_stale_minutes + 1)
        db.commit()
        assert writing_service.reconcile_stale_writing(db) == 1

    row = _row(queue_api, submission_id)
    assert row.status == "failed"
    assert row.feedback["summary"] == writing_service.INTERRUPTED_SUMMARY
    assert process_grading_job(queue_api.Session, queue_api.queue.take(), job_try=1) == "skipped"
    assert grader.calls == 0


def test_transient_error_requeues_then_fails_after_the_last_try(queue_api, monkeypatch):
    grader = _use_grader(monkeypatch, CountingGrader(raises=OperationalError("SELECT 1", {}, Exception("db blip"))))
    submission_id = _submit(queue_api).json()["id"]

    with pytest.raises(Retry) as retry:
        process_grading_job(queue_api.Session, submission_id, job_try=1)
    assert retry.value.defer_score == retry_delay(1) * 1000
    assert _row(queue_api, submission_id).status == "queued"

    assert process_grading_job(queue_api.Session, submission_id, job_try=settings.GRADING_JOB_MAX_TRIES) == "failed"
    row = _row(queue_api, submission_id)
    assert row.status == "failed" and row.feedback["summary"] == writing_service.GRADING_FAILED_SUMMARY
    assert grader.calls == 2
    assert _remaining(queue_api) == settings.FREE_WRITING_SUBMISSIONS


def test_quota_spent_before_the_job_runs_fails_without_a_model_call(queue_api, monkeypatch):
    grader = _use_grader(monkeypatch, CountingGrader())
    submission_id = _submit(queue_api).json()["id"]
    monkeypatch.setattr(settings, "FREE_WRITING_SUBMISSIONS", 0)

    assert process_grading_job(queue_api.Session, submission_id, job_try=1) == "failed"
    row = _row(queue_api, submission_id)
    assert row.status == "failed" and "free" in row.feedback["summary"]
    assert grader.calls == 0


def test_queue_down_answers_503_and_keeps_no_row(queue_api, monkeypatch):
    _use_grader(monkeypatch, CountingGrader())
    queue_api.queue.down = True

    res = _submit(queue_api)

    assert res.status_code == 503
    with queue_api.Session() as db:
        assert db.query(WritingSubmission).count() == 0


def test_retry_in_queue_mode_requeues_a_failed_submission(queue_api, monkeypatch):
    _use_grader(monkeypatch, CountingGrader(error=True))
    submission_id = _submit(queue_api).json()["id"]
    process_grading_job(queue_api.Session, queue_api.queue.take(), job_try=1)

    _use_grader(monkeypatch, CountingGrader())
    res = queue_api.client.post(f"/writing/submissions/{submission_id}/retry", headers=queue_api.headers)

    assert res.status_code == 202 and res.json()["status"] == "queued"
    assert queue_api.queue.jobs == [submission_id]
    assert process_grading_job(queue_api.Session, queue_api.queue.take(), job_try=1) == "graded"
    # Only a failed submission can be retried.
    again = queue_api.client.post(f"/writing/submissions/{submission_id}/retry", headers=queue_api.headers)
    assert again.status_code == 409


def test_sync_mode_still_grades_inside_the_request(api, monkeypatch):
    queue = FakeGradingQueue()
    monkeypatch.setattr(writing_service, "get_grading_queue", lambda: queue)
    _use_grader(monkeypatch, CountingGrader())
    with api.Session() as db:
        task = WritingTask(task_type=2, title="Task 2", prompt="Discuss.", min_words=50, duration_minutes=40)
        db.add(task)
        db.commit()
        api.task_id = task.id

    res = _submit(api)

    assert settings.GRADING_MODE == "sync"
    assert res.status_code == 200
    assert res.json()["status"] == "graded" and res.json()["band"] == 7.0
    assert queue.jobs == []


def test_readiness_reports_redis_in_queue_mode(queue_api, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "_check_db", lambda: True)
    monkeypatch.setattr(main, "get_grading_queue", lambda: queue_api.queue)

    ready = queue_api.client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["redis"] == "ok" and ready.json()["grading_mode"] == "queue"

    queue_api.queue.down = True
    not_ready = queue_api.client.get("/health/ready")
    assert not_ready.status_code == 503 and not_ready.json()["redis"] == "down"


def test_queue_mode_refuses_to_start_in_production_without_redis(monkeypatch):
    from app import main

    monkeypatch.setattr(settings, "GRADING_MODE", "queue")
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "REDIS_URL", "")
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        main._validate_queue_configuration()

    monkeypatch.setattr(settings, "REDIS_URL", "redis://unreachable:6379/0")
    monkeypatch.setattr(main, "get_grading_queue", lambda: _DownQueue())
    with pytest.raises(RuntimeError, match="not reachable"):
        main._validate_queue_configuration()


class _DownQueue(FakeGradingQueue):
    def ping(self) -> bool:
        return False
