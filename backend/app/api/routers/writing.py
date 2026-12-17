import re
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_db, get_current_user, user_rate_limit
from app.domain.models.writing import WritingTask, WritingSubmission
from app.domain.models.user import User
from app.api.schemas.writing import (
    WritingTaskOut,
    WritingSubmitIn,
    WritingSubmissionOut,
    WritingSubmissionSummary,
)
from app.application import writing as writing_service
from app.application.quota import quota_status
from app.infrastructure.config import settings

router = APIRouter()

_QUEUED_RESPONSE = {
    202: {"model": WritingSubmissionOut, "description": "Queue mode: stored as queued, graded by the worker"}
}

# Same format as the body's `submission_key` (schemas/writing.py).
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,80}$")


def _idempotency_key(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if not _IDEMPOTENCY_KEY.fullmatch(value):
        raise HTTPException(
            status_code=422, detail="Idempotency-Key must be 8-80 characters of letters, digits and . _ : -"
        )
    return value


def _queued_status(response: Optional[Response], sub: WritingSubmission) -> None:
    """In queue mode an essay that is still being graded answers 202 Accepted:
    the client polls GET /writing/submissions/{id} until it is graded or failed."""
    if response is not None and settings.queue_mode and sub.status in writing_service.IN_FLIGHT_STATUSES:
        response.status_code = status.HTTP_202_ACCEPTED


@router.get("/tasks", response_model=List[WritingTaskOut])
def list_tasks(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return writing_service.list_tasks(db)


@router.get("/tasks/{task_id}", response_model=WritingTaskOut)
def get_task(
    task_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    task = writing_service.get_task(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.get("/quota")
def get_quota(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return quota_status(db, WritingSubmission, current_user, settings.FREE_WRITING_SUBMISSIONS)


@router.post(
    "/submit",
    response_model=WritingSubmissionOut,
    responses=_QUEUED_RESPONSE,
    dependencies=[Depends(user_rate_limit("writing-submit", 10))],
)
def submit(
    payload: WritingSubmitIn,
    response: Response,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Plain `def`: FastAPI runs it in the threadpool, so the synchronous DB work
    # and the blocking grader never stall the event loop.
    # The Idempotency-Key header is an alternative to the body's submission_key
    # (the body wins when both are sent): a repeat returns the first submission.
    key = payload.submission_key or _idempotency_key(idempotency_key)
    task = writing_service.get_task(db, payload.task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    submission = writing_service.submit_writing(db, current_user, task, payload.text, submission_key=key)
    _queued_status(response, submission)
    return _to_out(submission, task)


@router.get("/submissions", response_model=List[WritingSubmissionSummary])
def list_submissions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return [
        {
            "id": s.id,
            "task_id": s.task_id,
            "task_title": s.task.title,
            "word_count": s.word_count,
            "status": s.status,
            "band": s.band,
            "created_at": s.created_at,
        }
        for s in writing_service.list_submissions(db, current_user)
    ]


@router.get("/submissions/{submission_id}", response_model=WritingSubmissionOut)
def get_submission(
    submission_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    sub = writing_service.get_owned_submission(db, current_user, submission_id)
    return _to_out(sub, sub.task)


@router.post(
    "/submissions/{submission_id}/retry",
    response_model=WritingSubmissionOut,
    responses=_QUEUED_RESPONSE,
    dependencies=[Depends(user_rate_limit("writing-submit", 10))],
)
def retry_submission(
    submission_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    response: Response = None,
):
    sub = writing_service.retry_writing(db, current_user, submission_id)
    _queued_status(response, sub)
    return _to_out(sub, sub.task)


def _to_out(sub: WritingSubmission, task: WritingTask) -> dict:
    return {
        "id": sub.id,
        "task_id": sub.task_id,
        "task_title": task.title,
        "task_prompt": task.prompt,
        "text": sub.text,
        "word_count": sub.word_count,
        "status": sub.status,
        "band": sub.band,
        "feedback": sub.feedback,
        "improved_text": sub.improved_text,
        "created_at": sub.created_at,
    }
