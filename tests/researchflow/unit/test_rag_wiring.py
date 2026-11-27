"""Phase 3 wiring: the local_search tool, the upstream vector-store contract, the document API."""
import asyncio
from typing import Any

import pytest

from researchflow.adapters.tools import TOOL_SPECS, UpstreamToolBox
from researchflow.adapters.vector_store import HybridVectorStore
from researchflow.retrieval.service import Evidence
from tests.researchflow.conftest import AUTH, FakeAdapter, FakeLLM


class FakeRetrieval:
    """Stands in for RetrievalService; records queries so wiring can be asserted."""

    def __init__(self, evidence: list[Evidence] | None = None, error: Exception | None = None) -> None:
        self.evidence = evidence if evidence is not None else [_evidence("chk_1")]
        self.error = error
        self.calls: list[tuple[str, str, int | None]] = []

    async def search(self, query: str, user_id: str, top_k: int | None = None) -> list[Evidence]:
        self.calls.append((query, user_id, top_k))
        if self.error is not None:
            raise self.error
        return self.evidence


def _evidence(chunk_id: str, text: str = "Streams append entries to a log.") -> Evidence:
    return Evidence(
        evidence_id=chunk_id,
        document_id="doc_1",
        version_id="dver_1",
        text=text,
        title="notes.md",
        source="notes.md",
        page=7,
        heading_path="Redis > Streams",
        retrieval_scores={"rrf": 0.03, "dense": 0.8, "bm25": 9.1},
    )


async def test_local_search_tool_formats_evidence_with_provenance():
    retrieval = FakeRetrieval()
    outcome = await UpstreamToolBox(retrieval=retrieval, user_id="usr_default").local_search("streams")

    assert outcome.status == "succeeded"
    assert "Redis > Streams, p.7" in outcome.content  # heading and page are shown to the agent
    assert outcome.source_urls == ["notes.md"]
    assert retrieval.calls == [("streams", "usr_default", None)]


async def test_local_search_without_a_knowledge_base_is_rejected_not_crashed():
    outcome = await UpstreamToolBox(retrieval=None).local_search("streams")
    assert (outcome.status, outcome.error_code) == ("rejected", "LOCAL_SEARCH_UNAVAILABLE")


async def test_local_search_reports_failures_as_tool_failures():
    outcome = await UpstreamToolBox(retrieval=FakeRetrieval(error=RuntimeError("qdrant down")), user_id="u").local_search("q")
    assert (outcome.status, outcome.error_code) == ("failed", "TOOL_FAILED")
    assert "qdrant down" in outcome.content


async def test_empty_knowledge_base_returns_a_plain_answer():
    outcome = await UpstreamToolBox(retrieval=FakeRetrieval(evidence=[]), user_id="u").local_search("q")
    assert outcome.status == "succeeded"
    assert "No matching passages" in outcome.content


def test_local_search_is_registered_so_the_guard_and_prompt_know_it():
    assert "local_search" in TOOL_SPECS
    assert next(iter(TOOL_SPECS["local_search"]["arguments"])) == "query"


async def test_vector_store_matches_the_upstream_contract():
    """Upstream calls asimilarity_search(query, k, filter) and reads Document.metadata."""
    retrieval = FakeRetrieval(evidence=[_evidence("chk_1"), _evidence("chk_2")])
    store = HybridVectorStore(retrieval, "usr_default")

    documents = await store.asimilarity_search("streams", k=2, filter=None)

    assert [document.page_content for document in documents] == [item.text for item in retrieval.evidence]
    metadata = documents[0].metadata
    assert metadata["source"] == "notes.md"
    assert metadata["chunk_id"] == "chk_1"
    assert metadata["page"] == 7
    assert metadata["retrieval_scores"]["rrf"] == 0.03
    assert retrieval.calls == [("streams", "usr_default", 2)]
    store.add_documents([object()])  # upstream may call this; ingestion must stay ours


async def test_document_endpoints_require_the_rag_stack(harness_factory):
    """Without QDRANT_URL the API says so instead of failing deep inside a request."""
    async with harness_factory(QDRANT_URL="") as h:
        listed = await h.client.get("/api/v1/documents", headers=AUTH)
        uploaded = await h.client.post(
            "/api/v1/documents", headers=AUTH, files={"file": ("a.md", b"# hi", "text/markdown")}
        )
    assert listed.status_code == 503
    assert listed.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert uploaded.status_code == 503


async def test_documents_api_round_trip(rag_harness_factory):
    async with rag_harness_factory() as h:
        accepted = await h.client.post(
            "/api/v1/documents", headers=AUTH, files={"file": ("notes.md", b"# Redis\n\nStreams are a log.", "text/markdown")}
        )
        assert accepted.status_code == 202
        document_id = accepted.json()["document_id"]
        assert accepted.json()["duplicate"] is False

        detail = await h.wait_document(document_id, "active")
        listed = await h.client.get("/api/v1/documents", headers=AUTH)
        missing = await h.client.get("/api/v1/documents/doc_missing", headers=AUTH)
        deleted = await h.client.delete(f"/api/v1/documents/{document_id}", headers=AUTH)
        after_delete = await h.client.get("/api/v1/documents", headers=AUTH)

    assert detail["index_status"] == "active" and detail["chunk_count"] >= 1
    assert [item["document_id"] for item in listed.json()] == [document_id]
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "DOCUMENT_NOT_FOUND"
    assert deleted.status_code == 204
    assert after_delete.json() == []


async def test_duplicate_upload_is_reported_as_duplicate(rag_harness_factory):
    async with rag_harness_factory() as h:
        payload = {"file": ("dup.md", b"# Dup\n\nSame bytes.", "text/markdown")}
        first = await h.client.post("/api/v1/documents", headers=AUTH, files=payload)
        await h.wait_document(first.json()["document_id"], "active")
        second = await h.client.post("/api/v1/documents", headers=AUTH, files=payload)
    assert second.json()["duplicate"] is True
    assert second.json()["document_id"] == first.json()["document_id"]


async def test_local_sources_reach_the_sub_question_researcher(rag_harness_factory):
    """sources=["web","local"] must be persisted and handed to the research pass."""
    captured: list[tuple[tuple[str, ...], str]] = []
    adapter = FakeAdapter()

    async def research_subquery(question: str, parent_query: str, emit: Any, sources=("web",), user_id: str = ""):
        captured.append((tuple(sources), user_id))
        return await adapter.research_subquery(question, parent_query, emit)

    async with rag_harness_factory(research_subquery=research_subquery, llm=FakeLLM()) as h:
        created = await h.create("compare local notes and the web", sources=["web", "local"])
        body = await h.wait_status(created["task_id"], "succeeded")

    assert body["sources"] == ["web", "local"]
    assert captured and captured[0][0] == ("web", "local")
    assert captured[0][1] == "usr_default"


async def test_react_can_use_local_search(rag_harness_factory):
    llm = FakeLLM(
        responses=[
            {"action": "tool", "tool": "local_search", "arguments": {"query": "streams"}},
            {"action": "final", "answer": "# From my notes\n\nStreams are a log.", "sources": ["notes.md"]},
        ]
    )
    async with rag_harness_factory(llm=llm) as h:
        await h.client.post(
            "/api/v1/documents", headers=AUTH, files={"file": ("notes.md", b"# Redis\n\nStreams are a log.", "text/markdown")}
        )
        created = await h.create("What is a Redis Stream?", workflow_type="react", sources=["local"])
        body = await h.wait_status(created["task_id"], "succeeded")
        calls = await h.app.state.repo.list_tool_calls(created["run_id"])

    assert body["report"]["content"].startswith("# From my notes")
    assert [(call.tool, call.status) for call in calls] == [("local_search", "succeeded")]


async def test_readiness_reports_the_index(rag_harness_factory):
    """DESIGN §21.2: readiness covers MySQL, Redis and Qdrant."""
    async with rag_harness_factory() as h:
        healthy = await h.client.get("/health/ready")
        h.index.ping_error = ConnectionError("qdrant is gone")
        degraded = await h.client.get("/health/ready")

    assert healthy.status_code == 200
    assert healthy.json()["checks"] == {"mysql": "ok", "redis": "ok", "qdrant": "ok"}
    assert degraded.status_code == 503
    assert degraded.json()["checks"]["qdrant"] == "unavailable"


async def test_readiness_omits_the_index_when_there_is_none(harness_factory):
    """With QDRANT_URL empty the app runs without an index; readiness must not
    invent a dependency it does not have."""
    async with harness_factory(QDRANT_URL="") as h:
        ready = await h.client.get("/health/ready")

    assert ready.status_code == 200
    assert ready.json()["checks"] == {"mysql": "ok", "redis": "ok"}
