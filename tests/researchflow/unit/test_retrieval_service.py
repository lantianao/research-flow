"""Retrieval and ingestion against in-memory fakes: scoping, versioning, reranking."""
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from researchflow.persistence.db import create_session_factory
from researchflow.persistence.documents import DocumentRepository
from researchflow.persistence.models import Base
from researchflow.retrieval.ingestion import IngestionService, Upload
from researchflow.retrieval.rerank import NoopReranker, build_reranker
from researchflow.retrieval.service import RetrievalService
from tests.researchflow.conftest import FakeLLM, make_settings
from tests.researchflow.unit.fakes_rag import FakeEmbedder, FakeIndex, fake_scope_filter


@pytest.fixture
async def rag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Ingestion + retrieval over SQLite and the in-memory index."""
    monkeypatch.setattr("researchflow.retrieval.service.scope_filter", fake_scope_filter)
    settings = make_settings(tmp_path, CHUNK_SIZE=200, CHUNK_OVERLAP=20, FINAL_CONTEXT_TOP_K=5, RERANK_TOP_K=10)
    engine = create_async_engine(settings.resolved_database_url(), poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    documents = DocumentRepository(create_session_factory(engine))
    index, embedder = FakeIndex(), FakeEmbedder()
    ingestion = IngestionService(settings=settings, documents=documents, index=index, embedder=embedder)

    def service(reranker=None) -> RetrievalService:
        return RetrievalService(
            settings=settings,
            documents=documents,
            index=index,
            embedder=embedder,
            reranker=reranker or NoopReranker(),
        )

    try:
        yield settings, documents, index, ingestion, service
    finally:
        await engine.dispose()


def _upload(name: str, text: str) -> Upload:
    return Upload(filename=name, media_type="text/markdown", data=text.encode("utf-8"))


async def _ingest(ingestion: IngestionService, upload: Upload, user_id: str = "usr_default") -> tuple[str, str]:
    document_id, version_id, duplicate = await ingestion.register(upload, user_id)
    if not duplicate:
        await ingestion.index_version(upload, user_id, document_id, version_id)
    return document_id, version_id


async def test_ingest_then_retrieve_returns_scored_evidence(rag):
    _, documents, index, ingestion, service = rag
    document_id, version_id = await _ingest(
        ingestion, _upload("streams.md", "# Redis\n\n## Streams\n\nXREADGROUP reads new messages for a consumer group.")
    )

    evidence = await service().search("XREADGROUP consumer group", "usr_default")

    assert evidence, "hybrid search found nothing"
    top = evidence[0]
    assert "XREADGROUP" in top.text
    assert (top.document_id, top.version_id) == (document_id, version_id)
    assert top.heading_path == "Redis > Streams"
    assert top.source == "streams.md"
    assert set(top.retrieval_scores) >= {"rrf", "dense", "bm25"}  # every path is reported
    assert index.collection_dim == FakeEmbedder().dim


async def test_retrieval_is_scoped_to_the_user(rag):
    _, _, _, ingestion, service = rag
    await _ingest(ingestion, _upload("mine.md", "Qdrant stores sparse and dense vectors."), user_id="usr_default")
    await _ingest(ingestion, _upload("theirs.md", "Qdrant stores sparse and dense vectors."), user_id="usr_other")

    mine = await service().search("Qdrant vectors", "usr_default")

    assert {item.source for item in mine} == {"mine.md"}


async def test_only_the_active_version_is_searchable(rag):
    _, documents, index, ingestion, service = rag
    first_upload = _upload("notes.md", "Kafka partitions provide ordering per partition.")
    document_id, first_version = await _ingest(ingestion, first_upload)

    # Second version of the same document: different bytes, same filename.
    second_upload = _upload("notes.md", "Kafka consumer groups rebalance on failure.")
    _, second_version, _ = await ingestion.register(second_upload, "usr_default")
    await ingestion.index_version(second_upload, "usr_default", document_id, second_version)

    assert await documents.active_version_ids("usr_default") == [second_version]
    assert first_version in index.deleted_versions  # superseded points are dropped
    hits = await service().search("Kafka", "usr_default")
    assert {item.version_id for item in hits} == {second_version}


async def test_failed_ingestion_leaves_no_active_version_and_no_points(rag):
    _, documents, index, ingestion, service = rag
    bad = _upload("empty.md", "   ")

    document_id, version_id, _ = await ingestion.register(bad, "usr_default")
    with pytest.raises(Exception, match="No readable text"):
        await ingestion.index_version(bad, "usr_default", document_id, version_id)

    document, version = await documents.get(document_id, "usr_default")
    assert document.status == "failed" and document.active_version_id is None
    assert version.index_status == "failed"
    assert await documents.active_version_ids("usr_default") == []
    assert index.points == {}
    assert await service().search("anything", "usr_default") == []


async def test_identical_upload_is_not_indexed_twice(rag):
    _, _, index, ingestion, _ = rag
    upload = _upload("dup.md", "Reciprocal rank fusion merges ranked lists.")
    await _ingest(ingestion, upload)
    points_after_first = len(index.points)

    _, _, duplicate = await ingestion.register(upload, "usr_default")

    assert duplicate is True
    assert len(index.points) == points_after_first


async def test_unsupported_and_oversized_uploads_are_rejected(rag):
    settings, documents, _, ingestion, _ = rag
    with pytest.raises(Exception, match="Unsupported file type"):
        ingestion.validate(Upload(filename="a.exe", media_type="application/octet-stream", data=b"x"))
    with pytest.raises(Exception, match="MAX_UPLOAD_BYTES"):
        ingestion.validate(_upload("big.md", "x" * (settings.max_upload_bytes + 1)))
    with pytest.raises(Exception, match="empty"):
        ingestion.validate(Upload(filename="empty.md", media_type="text/markdown", data=b""))
    assert await documents.list_documents("usr_default") == []


async def test_llm_reranker_reorders_and_degrades_safely(rag):
    _, _, _, ingestion, service = rag
    await _ingest(ingestion, _upload("a.md", "Alpha passage about streams."))
    await _ingest(ingestion, _upload("b.md", "Beta passage about streams."))

    baseline = await service().search("streams", "usr_default")
    assert len(baseline) == 2
    last_chunk = baseline[-1].evidence_id

    # Score the previously-last candidate highest: it must move to the front.
    reranker = build_reranker(
        "llm", FakeLLM(responses=[{"scores": [{"id": 2, "score": 0.9}, {"id": 1, "score": 0.1}]}], auto=False)
    )
    reranked = await service(reranker).search("streams", "usr_default")
    assert reranked[0].evidence_id == last_chunk
    assert reranked[0].retrieval_scores["rerank"] == 0.9

    # A model failure keeps the fusion order instead of raising.
    degraded = await service(build_reranker("llm", FakeLLM(responses=[None], auto=False))).search("streams", "usr_default")
    assert [item.evidence_id for item in degraded] == [item.evidence_id for item in baseline]
    assert "rerank" not in degraded[0].retrieval_scores


async def test_delete_removes_points_and_hides_the_document(rag):
    _, documents, index, ingestion, service = rag
    document_id, _ = await _ingest(ingestion, _upload("gone.md", "Temporary knowledge about fusion."))

    assert await ingestion.delete(document_id, "usr_default") is True

    assert index.points == {}
    assert await documents.list_documents("usr_default") == []
    assert await service().search("fusion", "usr_default") == []
    assert await ingestion.delete(document_id, "usr_default") is False  # idempotent
