"""Capabilities the use cases need, as interfaces.

The use cases call `get_writing_grader()` and its siblings; which provider
answers (mock, Gemini, Qwen, ...) is decided outside the application layer and
registered once with `configure` (see `app/bootstrap.py`). The same holds for
the grading job queue (`get_grading_queue`) and the cache (`get_cache`).
"""

from typing import Any, Callable, Protocol

from app.domain.grading import Feedback


class WritingGrader(Protocol):
    def grade(self, *, task_type: int, prompt: str, text: str, min_words: int) -> Feedback: ...

    def improve(self, *, task_type: int, prompt: str, text: str) -> str | None: ...


class SpeakingGrader(Protocol):
    def grade(self, *, part: int, questions: list[str], audio_path: str, transcript: str | None) -> Feedback: ...


class VocabularyCoach(Protocol):
    """Results expose `error` and `to_dict()`; a quiz also lists `questions`."""

    def enrich_word(self, *, word: str, context: str | None, native_language: str | None) -> Any: ...

    def generate_quiz(self, *, words: list[dict], native_language: str | None, num_questions: int) -> Any: ...


class GradingQueue(Protocol):
    """Hands a stored submission to a background worker for grading."""

    def enqueue_writing(self, submission_id: int) -> bool:
        """Enqueue the grading job of one submission.

        The job id is derived from the submission id, so enqueueing a submission
        whose job is still waiting or running is a no-op that returns False.
        Raises QueueUnavailable when the queue cannot be reached.
        """
        ...

    def ping(self) -> bool: ...


class QueueUnavailable(Exception):
    """The job queue could not accept a job (broker down or unreachable)."""


class Cache(Protocol):
    """Key-value cache with a time to live. Values are JSON-serialisable.

    Implementations never raise on a backend outage: a failed read is a miss,
    a failed write or delete is logged and ignored.
    """

    def get(self, key: str) -> Any | None: ...

    def set(self, key: str, value: Any, ttl_seconds: int) -> None: ...

    def delete(self, key: str) -> None: ...

    def delete_prefix(self, prefix: str) -> int: ...


_providers: dict[str, Callable[[], Any]] = {}


def configure(
    *,
    writing_grader: Callable[[], WritingGrader],
    speaking_grader: Callable[[], SpeakingGrader],
    vocabulary_coach: Callable[[], VocabularyCoach],
) -> None:
    """Register the factories that build each capability (called at startup)."""
    _providers.update(writing=writing_grader, speaking=speaking_grader, vocabulary=vocabulary_coach)


def configure_queue(grading_queue: Callable[[], GradingQueue]) -> None:
    _providers["grading_queue"] = grading_queue


def configure_cache(cache: Callable[[], Cache]) -> None:
    _providers["cache"] = cache


def _resolve(name: str):
    try:
        factory = _providers[name]
    except KeyError:
        raise RuntimeError("AI providers are not configured; import app.bootstrap before using them") from None
    return factory()


def get_writing_grader() -> WritingGrader:
    return _resolve("writing")


def get_speaking_grader() -> SpeakingGrader:
    return _resolve("speaking")


def get_vocabulary_coach() -> VocabularyCoach:
    return _resolve("vocabulary")


def get_grading_queue() -> GradingQueue:
    return _resolve("grading_queue")


def get_cache() -> Cache:
    return _resolve("cache")
