"""The cache port: in-memory and Redis adapters, and the cached catalogue."""

import pytest

from app.application import catalog
from app.application import writing as writing_service
from app.domain.models.writing import WritingTask
from app.infrastructure import cache as cache_module
from app.infrastructure.cache import InMemoryCache, RedisCache
from app.infrastructure.config import settings

fakeredis = pytest.importorskip("fakeredis")


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture(params=["memory", "redis"])
def adapter(request):
    clock = _Clock()
    if request.param == "memory":
        return InMemoryCache(clock=clock), clock
    server = fakeredis.FakeServer()
    return RedisCache(fakeredis.FakeRedis(server=server)), server


def test_miss_then_hit(adapter):
    cache, _ = adapter
    assert cache.get("catalog:tests") is None
    cache.set("catalog:tests", [{"id": 1, "title": "Reading 1"}], ttl_seconds=60)
    assert cache.get("catalog:tests") == [{"id": 1, "title": "Reading 1"}]


def test_delete_and_delete_prefix(adapter):
    cache, _ = adapter
    cache.set("catalog:tests", [1], 60)
    cache.set("catalog:writing-tasks", [2], 60)
    cache.set("other:key", [3], 60)

    cache.delete("catalog:tests")
    assert cache.get("catalog:tests") is None
    assert cache.delete_prefix("catalog:") == 1
    assert cache.get("catalog:writing-tasks") is None
    assert cache.get("other:key") == [3]


def test_in_memory_ttl_expires():
    clock = _Clock()
    cache = InMemoryCache(clock=clock)
    cache.set("k", {"a": 1}, ttl_seconds=10)
    clock.now += 9.9
    assert cache.get("k") == {"a": 1}
    clock.now += 0.2
    assert cache.get("k") is None


def test_redis_ttl_is_set():
    client = fakeredis.FakeRedis()
    RedisCache(client).set("k", {"a": 1}, ttl_seconds=10)
    assert 0 < client.ttl(cache_module.KEY_PREFIX + "k") <= 10


class _DownRedis:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise cache_module.RedisError("down")

        return fail


def test_redis_outage_is_a_miss_not_an_error():
    cache = RedisCache(_DownRedis())
    cache.set("k", 1, 60)
    assert cache.get("k") is None
    cache.delete("k")
    assert cache.delete_prefix("") == 0


def _add_task(api, title):
    with api.Session() as db:
        db.add(WritingTask(task_type=2, title=title, prompt="Discuss.", min_words=250, duration_minutes=40))
        db.commit()


def test_writing_task_catalogue_is_cached_until_invalidated(api):
    _add_task(api, "First")
    titles = lambda: [t["title"] for t in api.client.get("/writing/tasks", headers=api.headers).json()]  # noqa: E731

    assert titles() == ["First"]
    _add_task(api, "Second")
    assert titles() == ["First"]  # served from the cache

    catalog.invalidate_catalog()  # what the content importer does after an import
    assert titles() == ["First", "Second"]


def test_catalogue_cache_can_be_disabled(api, monkeypatch):
    monkeypatch.setattr(settings, "CATALOG_CACHE_TTL_SECONDS", 0)
    _add_task(api, "First")
    assert len(api.client.get("/writing/tasks", headers=api.headers).json()) == 1
    _add_task(api, "Second")
    assert len(api.client.get("/writing/tasks", headers=api.headers).json()) == 2


def test_tests_catalogue_uses_the_cache(monkeypatch):
    calls = []
    store = InMemoryCache()
    monkeypatch.setattr(catalog, "get_cache", lambda: store)
    monkeypatch.setattr(catalog, "_load_published_tests", lambda db: calls.append(db) or [{"id": 1}])

    assert catalog.list_published_tests("db") == [{"id": 1}]
    assert catalog.list_published_tests("db") == [{"id": 1}]
    assert len(calls) == 1
    assert store.get(catalog.TESTS_KEY) == [{"id": 1}]


def test_writing_list_tasks_returns_plain_rows(api):
    _add_task(api, "Only")
    with api.Session() as db:
        rows = writing_service.list_tasks(db)
    assert rows[0]["title"] == "Only" and set(rows[0]) >= {"id", "prompt", "visual_data", "min_words"}
