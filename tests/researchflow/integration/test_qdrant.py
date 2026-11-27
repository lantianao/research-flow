"""Hybrid RAG against a real Qdrant (docker-compose.researchflow.yml).

This is where the sparse-vector IDF modifier, payload filtering and collection
lifecycle are actually exercised; the unit tests use an in-memory stand-in.
"""
import os
import uuid
from collections.abc import AsyncIterator

import pytest

from researchflow.config import Settings
from researchflow.ids import new_id
from researchflow.retrieval.qdrant_index import IndexPoint, QdrantIndex, collection_name, point_id, scope_filter
from researchflow.retrieval.sparse import build_sparse
from tests.researchflow.conftest import API_KEY

pytestmark = pytest.mark.integration

DIM = 8


def _settings() -> Settings:
    url = os.environ.get("QDRANT_URL")
    if not url:
        pytest.skip("integration tests need QDRANT_URL")
    return Settings(_env_file=None, RF_API_KEY=API_KEY, APP_ENV=f"it{uuid.uuid4().hex[:8]}", QDRANT_URL=url)


def _dense(values: list[float]) -> list[float]:
    norm = sum(value * value for value in values) ** 0.5 or 1.0
    return [value / norm for value in values]


@pytest.fixture
async def index() -> AsyncIterator[QdrantIndex]:
    """A throwaway collection per run; APP_ENV keeps the name unique."""
    from qdrant_client import AsyncQdrantClient

    settings = _settings()
    client = AsyncQdrantClient(url=settings.qdrant_url)
    name = collection_name(settings, "fake-embed", DIM)
    qdrant_index = QdrantIndex(client, name)
    try:
        await qdrant_index.ensure_collection(DIM)
        yield qdrant_index
    finally:
        await client.delete_collection(name)
        await client.close()


def _point(chunk_id: str, text: str, dense: list[float], version_id: str = "dver_1", user_id: str = "usr_default") -> IndexPoint:
    return IndexPoint(
        chunk_id=chunk_id,
        text=text,
        dense=_dense(dense),
        sparse=build_sparse(text),
        payload={
            "user_id": user_id,
            "document_id": "doc_1",
            "version_id": version_id,
            "filename": "notes.md",
            "source": "notes.md",
            "ordinal": 0,
            "page": None,
            "heading_path": None,
        },
    )


async def test_collection_is_created_with_both_vector_kinds(index: QdrantIndex):
    await index.ensure_collection(DIM)  # idempotent
    await index.upsert([_point(new_id("chk"), "redis streams consumer groups", [1, 0, 0, 0, 0, 0, 0, 0])])

    dense_hits = await index.search_dense(_dense([1, 0, 0, 0, 0, 0, 0, 0]), scope_filter("usr_default"), 5)
    sparse_hits = await index.search_sparse(build_sparse("consumer groups"), scope_filter("usr_default"), 5)

    assert [hit.payload["text"] for hit in dense_hits] == ["redis streams consumer groups"]
    assert sparse_hits, "BM25 sparse search returned nothing: check the IDF modifier"
    assert sparse_hits[0].score > 0


async def test_sparse_search_ranks_by_term_overlap_including_chinese(index: QdrantIndex):
    ids = [new_id("chk") for _ in range(3)]
    await index.upsert(
        [
            _point(ids[0], "Qdrant 支持稀疏向量与混合检索", [1, 0, 0, 0, 0, 0, 0, 0]),
            _point(ids[1], "Kafka partitions provide ordering", [0, 1, 0, 0, 0, 0, 0, 0]),
            _point(ids[2], "稀疏向量 用于 BM25 检索", [0, 0, 1, 0, 0, 0, 0, 0]),
        ]
    )

    hits = await index.search_sparse(build_sparse("稀疏向量 检索"), scope_filter("usr_default"), 5)

    assert {hit.payload["chunk_id"] for hit in hits} == {ids[0], ids[2]}  # only the Chinese passages match
    assert all(hit.score > 0 for hit in hits)


async def test_payload_filters_scope_by_user_and_version(index: QdrantIndex):
    mine = new_id("chk")
    theirs = new_id("chk")
    stale = new_id("chk")
    await index.upsert(
        [
            _point(mine, "shared text about fusion", [1, 0, 0, 0, 0, 0, 0, 0]),
            _point(theirs, "shared text about fusion", [1, 0, 0, 0, 0, 0, 0, 0], user_id="usr_other"),
            _point(stale, "shared text about fusion", [1, 0, 0, 0, 0, 0, 0, 0], version_id="dver_old"),
        ]
    )

    query = _dense([1, 0, 0, 0, 0, 0, 0, 0])
    scoped = await index.search_dense(query, scope_filter("usr_default", version_ids=["dver_1"]), 10)

    assert {hit.payload["chunk_id"] for hit in scoped} == {mine}  # other users and stale versions are invisible


async def test_delete_version_and_document_remove_points(index: QdrantIndex):
    keep = new_id("chk")
    drop = new_id("chk")
    await index.upsert(
        [
            _point(keep, "keep this passage", [1, 0, 0, 0, 0, 0, 0, 0]),
            _point(drop, "drop this passage", [0, 1, 0, 0, 0, 0, 0, 0], version_id="dver_old"),
        ]
    )

    await index.delete_version("dver_old")
    remaining = await index.search_dense(_dense([1, 1, 0, 0, 0, 0, 0, 0]), scope_filter("usr_default"), 10)
    assert {hit.payload["chunk_id"] for hit in remaining} == {keep}

    await index.delete_document("usr_default", "doc_1")
    assert await index.search_dense(_dense([1, 1, 0, 0, 0, 0, 0, 0]), scope_filter("usr_default"), 10) == []


async def test_real_chunk_ids_are_accepted(index: QdrantIndex):
    """Qdrant only takes an unsigned integer or a UUID as a point id, and our chunk
    ids are MySQL keys like "chk_<hex>". This failed in production for a whole
    phase because the fixtures here hand-wrote UUIDs instead of real ids."""
    chunk_id = new_id("chk")
    assert chunk_id.startswith("chk_")

    await index.upsert([_point(chunk_id, "qdrant point id contract", [1, 0, 0, 0, 0, 0, 0, 0])])
    hits = await index.search_dense(_dense([1, 0, 0, 0, 0, 0, 0, 0]), scope_filter("usr_default"), 5)

    assert [hit.payload["chunk_id"] for hit in hits] == [chunk_id]
    assert str(hits[0].id) == point_id(chunk_id), "the point id is derived, not the chunk id"
    # Deterministic: re-indexing the same chunk overwrites instead of duplicating.
    await index.upsert([_point(chunk_id, "qdrant point id contract", [1, 0, 0, 0, 0, 0, 0, 0])])
    assert len(await index.search_dense(_dense([1, 0, 0, 0, 0, 0, 0, 0]), scope_filter("usr_default"), 5)) == 1
