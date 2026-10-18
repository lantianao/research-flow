"""Cache layer: keys, cache-aside behaviour, invalidation, and degradation."""
from pathlib import Path

import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from researchflow.adapters.tools import ToolOutcome
from researchflow.cache.keys import cache_key, digest
from researchflow.cache.llm_cache import CachedStructuredLLM
from researchflow.cache.retrieval_cache import CachedRetrievalService
from researchflow.cache.store import CacheStore
from researchflow.cache.tool_cache import CachedToolBox
from researchflow.retrieval.service import Evidence
from tests.researchflow.conftest import FakeLLM, make_settings


class BrokenRedis(FakeAsyncRedis):
    """Every operation fails, as if the server were down."""

    async def get(self, *args, **kwargs):
        raise RedisConnectionError("redis down")

    async def set(self, *args, **kwargs):
        raise RedisConnectionError("redis down")

    async def delete(self, *args, **kwargs):
        raise RedisConnectionError("redis down")


def _store(redis=None) -> CacheStore:
    return CacheStore(redis or FakeAsyncRedis(decode_responses=True))


def _settings(tmp_path: Path, **overrides):
    return make_settings(tmp_path, **overrides)


def test_key_shape_and_canonicalisation():
    key = cache_key("test", "llm", "v1", {"b": 2, "a": 1})
    assert key.startswith("rf:test:llm:v1:")
    assert len(key.rsplit(":", 1)[1]) == 64
    # Field order must not change the key; values must.
    assert digest({"a": 1, "b": 2}) == digest({"b": 2, "a": 1})
    assert digest({"a": 1}) != digest({"a": 2})


def test_key_never_contains_the_prompt_or_secrets():
    key = cache_key("test", "llm", "v1", {"system": "secret-sauce", "api_key": "sk-123"})
    assert "secret-sauce" not in key and "sk-123" not in key


async def test_get_or_set_computes_once_then_serves_from_cache(tmp_path: Path):
    store = _store()
    calls = []

    async def compute():
        calls.append(1)
        return {"answer": 42}

    first = await store.get_or_set("rf:test:llm:v1:k", "llm", 60, compute)
    second = await store.get_or_set("rf:test:llm:v1:k", "llm", 60, compute)

    assert first == second == {"answer": 42}
    assert len(calls) == 1
    assert store.metrics.snapshot()["llm.miss"] == 1
    assert store.metrics.snapshot()["llm.hit"] == 1
    assert store.metrics.hit_rate("llm") == 0.5


async def test_ttl_is_jittered_but_stays_close_to_the_requested_value():
    redis = FakeAsyncRedis(decode_responses=True)
    store = CacheStore(redis)
    for index in range(10):
        await store.set(f"rf:test:tool:v1:{index}", "tool", {"x": index}, 600)
    ttls = [await redis.ttl(f"rf:test:tool:v1:{index}") for index in range(10)]
    assert all(540 <= ttl <= 660 for ttl in ttls), ttls  # +/-10%
    assert len(set(ttls)) > 1, "TTLs identical: jitter is not applied"


async def test_redis_failure_degrades_to_direct_computation(tmp_path: Path):
    store = _store(BrokenRedis(decode_responses=True))
    calls = []

    async def compute():
        calls.append(1)
        return "fresh"

    assert await store.get_or_set("rf:test:llm:v1:k", "llm", 60, compute) == "fresh"
    assert await store.get_or_set("rf:test:llm:v1:k", "llm", 60, compute) == "fresh"
    assert len(calls) == 2  # no caching, but no failure either
    assert store.metrics.snapshot()["llm.error"] >= 2


async def test_llm_cache_reuses_identical_calls_and_separates_models(tmp_path: Path):
    settings = _settings(tmp_path)
    store = _store()
    inner = FakeLLM(responses=[{"workflow": "react"}, {"workflow": "plan_execute"}], auto=False)
    cached = CachedStructuredLLM(inner, store, settings, model="gpt-5.6-luna")

    first = await cached.json("sys", "user")
    repeat = await cached.json("sys", "user")
    other_model = await CachedStructuredLLM(inner, store, settings, model="gpt-other").json("sys", "user")

    assert first == repeat == {"workflow": "react"}
    assert store.metrics.snapshot()["llm.hit"] == 1  # the repeat was served from cache
    assert other_model == {"workflow": "plan_execute"}  # a different model recomputes
    assert len(inner.calls) == 2  # only the first call and the other model reached the LLM


async def test_llm_cache_can_be_disabled(tmp_path: Path):
    settings = _settings(tmp_path, LLM_EXACT_CACHE_ENABLED=False)
    store = _store()
    inner = FakeLLM(responses=[{"a": 1}, {"a": 2}], auto=False)
    cached = CachedStructuredLLM(inner, store, settings, model="m")

    assert await cached.json("s", "u") == {"a": 1}
    assert await cached.json("s", "u") == {"a": 2}
    assert store.metrics.snapshot()["llm.bypass"] == 2


class CountingToolBox:
    def __init__(self, outcome: ToolOutcome | None = None) -> None:
        self.outcome = outcome or ToolOutcome(status="succeeded", content="result", source_urls=["https://a.example"])
        self.calls: list[tuple[str, str]] = []

    async def web_search(self, query: str) -> ToolOutcome:
        self.calls.append(("web_search", query))
        return self.outcome

    async def fetch_page(self, url: str) -> ToolOutcome:
        self.calls.append(("fetch_page", url))
        return self.outcome

    async def local_search(self, query: str) -> ToolOutcome:
        self.calls.append(("local_search", query))
        return self.outcome


async def test_tool_cache_serves_repeated_read_only_calls(tmp_path: Path):
    inner = CountingToolBox()
    cached = CachedToolBox(inner, _store(), _settings(tmp_path), user_id="usr_default")

    first = await cached.web_search("redis streams")
    second = await cached.web_search("redis streams")

    assert (first.status, first.content, first.source_urls) == (second.status, second.content, second.source_urls)
    assert inner.calls == [("web_search", "redis streams")]


async def test_tool_cache_never_caches_failures_or_rejections(tmp_path: Path):
    settings, store = _settings(tmp_path), _store()
    for status, error_code in (("failed", "TOOL_FAILED"), ("rejected", "UNSAFE_URL")):
        inner = CountingToolBox(ToolOutcome(status=status, content="nope", error_code=error_code))
        cached = CachedToolBox(inner, store, settings, user_id="u")
        await cached.fetch_page("http://127.0.0.1/admin")
        await cached.fetch_page("http://127.0.0.1/admin")
        assert len(inner.calls) == 2, f"{status} outcome was cached"


async def test_tool_cache_keeps_users_apart(tmp_path: Path):
    settings, store = _settings(tmp_path), _store()
    mine = CountingToolBox(ToolOutcome(status="succeeded", content="my notes"))
    theirs = CountingToolBox(ToolOutcome(status="succeeded", content="their notes"))

    first = await CachedToolBox(mine, store, settings, user_id="usr_a").local_search("q")
    second = await CachedToolBox(theirs, store, settings, user_id="usr_b").local_search("q")

    assert first.content == "my notes"
    assert second.content == "their notes"  # not served from the other user's entry


class FakeDocuments:
    def __init__(self, version_ids: list[str]) -> None:
        self.version_ids = version_ids

    async def active_version_ids(self, user_id: str) -> list[str]:
        return list(self.version_ids)


class CountingRetrieval:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def search(self, query: str, user_id: str, top_k: int | None = None) -> list[Evidence]:
        self.calls.append(query)
        return [
            Evidence(
                evidence_id="chk_1",
                document_id="doc_1",
                version_id="dver_1",
                text="passage",
                title="notes.md",
                source="notes.md",
                page=3,
                heading_path="A > B",
                retrieval_scores={"rrf": 0.03, "dense": 0.8},
            )
        ]


def _cached_retrieval(inner, store, settings, documents) -> CachedRetrievalService:
    return CachedRetrievalService(inner, store, settings, documents, "jieba-1", "text-embedding-3-small")


async def test_retrieval_cache_round_trips_evidence(tmp_path: Path):
    inner, store = CountingRetrieval(), _store()
    cached = _cached_retrieval(inner, store, _settings(tmp_path), FakeDocuments(["dver_1"]))

    first = await cached.search("streams", "usr_default")
    second = await cached.search("streams", "usr_default")

    assert inner.calls == ["streams"]
    assert [item.evidence_id for item in second] == ["chk_1"]
    assert second[0].page == 3 and second[0].heading_path == "A > B"
    assert second[0].retrieval_scores == first[0].retrieval_scores


async def test_reindexing_a_document_invalidates_retrieval_entries(tmp_path: Path):
    """The active version ids are part of the key, so no explicit purge is needed."""
    inner, store = CountingRetrieval(), _store()
    documents = FakeDocuments(["dver_1"])
    cached = _cached_retrieval(inner, store, _settings(tmp_path), documents)

    await cached.search("streams", "usr_default")
    documents.version_ids = ["dver_2"]  # the document was re-indexed
    await cached.search("streams", "usr_default")

    assert inner.calls == ["streams", "streams"]


async def test_changing_retrieval_parameters_invalidates_entries(tmp_path: Path):
    inner, store = CountingRetrieval(), _store()
    documents = FakeDocuments(["dver_1"])
    await _cached_retrieval(inner, store, _settings(tmp_path), documents).search("q", "u")
    await _cached_retrieval(inner, store, _settings(tmp_path, RRF_K=10), documents).search("q", "u")
    await _cached_retrieval(inner, store, _settings(tmp_path, RERANKER="llm"), documents).search("q", "u")

    assert len(inner.calls) == 3  # each configuration computes its own entry


async def test_retrieval_cache_can_be_disabled(tmp_path: Path):
    inner, store = CountingRetrieval(), _store()
    cached = _cached_retrieval(inner, store, _settings(tmp_path, RETRIEVAL_CACHE_ENABLED=False), FakeDocuments(["dver_1"]))

    await cached.search("q", "u")
    await cached.search("q", "u")

    assert len(inner.calls) == 2
    assert store.metrics.snapshot()["retrieval.bypass"] == 2


async def test_cache_stats_endpoint_reports_counters(harness_factory):
    from tests.researchflow.conftest import AUTH

    async with harness_factory() as h:
        created = await h.create()
        await h.wait_status(created["task_id"], "succeeded")
        stats = (await h.client.get("/api/v1/cache/stats", headers=AUTH)).json()
        unauthorised = await h.client.get("/api/v1/cache/stats")

    assert stats["enabled"] is True
    assert set(stats["caches"]) == {"llm", "tool", "retrieval"}
    assert "hit_rates" in stats
    assert unauthorised.status_code == 401
