"""Exposes Hybrid RAG through the contract upstream already expects.

With `report_source="langchain_vectorstore"` and this object as `vector_store`,
upstream's `_get_context_by_vectorstore` (gpt_researcher/skills/researcher.py)
generates sub-queries, compresses context and writes a cited report on top of our
retrieval -- see `gpt_researcher/vector_store/vector_store.py` for the contract.
"""
import logging
from typing import Any

from researchflow.retrieval.service import RetrievalService

logger = logging.getLogger(__name__)


class HybridVectorStore:
    """Read-only view over the Hybrid RAG index for one user."""

    def __init__(self, service: RetrievalService, user_id: str) -> None:
        self._service = service
        self._user_id = user_id

    async def asimilarity_search(self, query: str, k: int = 4, filter: dict[str, Any] | None = None) -> list[Any]:  # noqa: A002 - name fixed by the upstream contract
        from langchain_core.documents import Document  # noqa: PLC0415 - keep import cost out of module import

        evidence = await self._service.search(query, self._user_id, top_k=k)
        return [Document(page_content=item.text, metadata=item.as_metadata()) for item in evidence]

    def add_documents(self, documents: list[Any]) -> None:
        """Upstream calls this for ad-hoc loads; ingestion must go through our pipeline
        so that versions, chunk metadata and sparse vectors stay consistent."""
        logger.debug("ignoring upstream add_documents (%d docs): use POST /api/v1/documents", len(documents))
