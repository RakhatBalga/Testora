"""Composition edge: binds the application's ports to infrastructure.

Imported by `app.main`, `app.worker` (and by the test suite), so the use cases
never import a concrete AI provider, queue or cache themselves.
"""

from app.application import ports
from app.infrastructure.ai.factory import get_speaking_grader, get_vocabulary_coach, get_writing_grader
from app.infrastructure.cache import build_cache
from app.infrastructure.queue import get_arq_queue

ports.configure(
    writing_grader=get_writing_grader,
    speaking_grader=get_speaking_grader,
    vocabulary_coach=get_vocabulary_coach,
)
ports.configure_queue(get_arq_queue)

_cache = build_cache()
ports.configure_cache(lambda: _cache)
