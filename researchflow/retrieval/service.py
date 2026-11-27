"""Hybrid retrieval: dense + BM25 -> RRF -> optional rerank -> Evidence (DESIGN §12.2/§12.3)."""
import logging
from dataclasses import dataclass, field
from typing import Any

from researchflow.config import Settings
from researchflow.persistence.documents import DocumentRepository
from researchflow.retrieval.embeddings import Embedder
from researchflow.retrieval.fusion import rrf_fuse
from researchflow.retrieval.qdrant_index import QdrantIndex, scope_filter
from researchflow.retrieval.rerank import Candidate, Reranker
from researchflow.retrieval.sparse import build_sparse

logger = logging.getLogger(__name__)


def _chunk_id(hit: Any) -> str:
    """The MySQL chunk id, which the index carries in the payload."""
    return str((hit.payload or {}).get("chunk_id") or hit.id)


@dataclass(frozen=True)
class Evidence:
    evidence_id: str  # chunk id doubles as the evidence id in Phase 3
    document_id: str
    version_id: str
    text: str
    title: str
    source: str
    page: int | None
    heading_path: str | None
    retrieval_scores: dict[str, float] = field(default_factory=dict)

    def as_metadata(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "title": self.title,
            "chunk_id": self.evidence_id,
            "document_id": self.document_id,
            "version_id": self.version_id,
            "page": self.page,
            "heading_path": self.heading_path,
            "retrieval_scores": self.retrieval_scores,
        }


class RetrievalService:
    def __init__(
        self,
        *,
        settings: Settings,
        documents: DocumentRepository,
        index: QdrantIndex,
        embedder: Embedder,
        reranker: Reranker,
    ) -> None:
        self._settings = settings
        self._documents = documents
        self._index = index
        self._embedder = embedder
        self._reranker = reranker

    async def ping(self) -> None:
        """Readiness probe; raises when the index is unreachable."""
        await self._index.ping()

    async def search(self, query: str, user_id: str, top_k: int | None = None) -> list[Evidence]:
        if not query.strip():
            return []
        version_ids = await self._documents.active_version_ids(user_id)
        if not version_ids:
            return []

        flt = scope_filter(user_id, version_ids=version_ids)
        dense_hits = await self._index.search_dense(
            await self._embedder.embed_query(query), flt, self._settings.dense_top_k
        )
        sparse_hits = await self._index.search_sparse(build_sparse(query), flt, self._settings.bm25_top_k)

        # Key by the chunk id from the payload, not the point id: Qdrant point ids
        # are UUIDs derived from the chunk id, while callers need the MySQL id.
        payloads: dict[str, dict[str, Any]] = {}
        for hit in [*dense_hits, *sparse_hits]:
            payloads[_chunk_id(hit)] = hit.payload or {}

        fused = rrf_fuse(
            {
                "dense": [(_chunk_id(hit), float(hit.score)) for hit in dense_hits],
                "bm25": [(_chunk_id(hit), float(hit.score)) for hit in sparse_hits],
            },
            k=self._settings.rrf_k,
        )

        limit = top_k or self._settings.final_context_top_k
        shortlist = fused[: self._settings.rerank_top_k]
        scores = await self._reranker.rerank(
            query,
            [Candidate(chunk_id=hit.chunk_id, text=str(payloads.get(hit.chunk_id, {}).get("text", ""))) for hit in shortlist],
        )
        if scores:
            shortlist.sort(key=lambda hit: (-scores.get(hit.chunk_id, 0.0), -hit.rrf_score))

        return [self._to_evidence(hit, payloads.get(hit.chunk_id, {}), scores) for hit in shortlist[:limit]]

    @staticmethod
    def _to_evidence(hit: Any, payload: dict[str, Any], rerank_scores: dict[str, float]) -> Evidence:
        retrieval_scores = {"rrf": round(hit.rrf_score, 6), **{name: round(score, 6) for name, score in hit.scores.items()}}
        if hit.chunk_id in rerank_scores:
            retrieval_scores["rerank"] = rerank_scores[hit.chunk_id]
        return Evidence(
            evidence_id=hit.chunk_id,
            document_id=str(payload.get("document_id", "")),
            version_id=str(payload.get("version_id", "")),
            text=str(payload.get("text", "")),
            title=str(payload.get("filename", "")),
            source=str(payload.get("source", payload.get("filename", ""))),
            page=payload.get("page"),
            heading_path=payload.get("heading_path"),
            retrieval_scores=retrieval_scores,
        )
