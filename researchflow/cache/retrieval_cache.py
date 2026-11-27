"""Retrieval cache keyed by the active index versions, so a re-indexed document
invalidates its entries on its own -- no explicit purge needed (DESIGN §13.3).

Caches the evidence list (chunk ids, text and scores), never a final answer.
"""
import logging
from dataclasses import asdict

from researchflow.cache.keys import cache_key
from researchflow.cache.store import CacheStore
from researchflow.config import Settings
from researchflow.persistence.documents import DocumentRepository
from researchflow.retrieval.service import Evidence, RetrievalService

logger = logging.getLogger(__name__)

CACHE_TYPE = "retrieval"
KEY_VERSION = "v1"


class CachedRetrievalService:
    """Same surface as RetrievalService, so callers (tools, vector store) are unchanged."""

    def __init__(
        self,
        inner: RetrievalService,
        store: CacheStore,
        settings: Settings,
        documents: DocumentRepository,
        tokenizer_version: str,
        embedding_model: str,
    ) -> None:
        self._inner = inner
        self._store = store
        self._settings = settings
        self._documents = documents
        self._tokenizer_version = tokenizer_version
        self._embedding_model = embedding_model

    async def ping(self) -> None:
        """Forwarded, not inherited: this class wraps the service rather than subclassing it."""
        await self._inner.ping()

    async def search(self, query: str, user_id: str, top_k: int | None = None) -> list[Evidence]:
        if not self._settings.retrieval_cache_enabled or not query.strip():
            self._store.bypass(CACHE_TYPE)
            return await self._inner.search(query, user_id, top_k=top_k)

        # Active version ids are part of the key: ingesting or deleting a document
        # changes them, which retires the old entries without an explicit purge.
        version_ids = sorted(await self._documents.active_version_ids(user_id))
        key = cache_key(
            self._settings.app_env,
            CACHE_TYPE,
            KEY_VERSION,
            {
                "query": query,
                "user_id": user_id,
                "version_ids": version_ids,
                "top_k": top_k or self._settings.final_context_top_k,
                "dense_top_k": self._settings.dense_top_k,
                "bm25_top_k": self._settings.bm25_top_k,
                "rrf_k": self._settings.rrf_k,
                "rerank_top_k": self._settings.rerank_top_k,
                "reranker": self._settings.reranker,
                "tokenizer": self._tokenizer_version,
                "embedding_model": self._embedding_model,
            },
        )

        hit = await self._store.get(key, CACHE_TYPE)
        if hit is not None and isinstance(hit[0], list):
            return [Evidence(**item) for item in hit[0]]

        evidence = await self._inner.search(query, user_id, top_k=top_k)
        await self._store.set(
            key,
            CACHE_TYPE,
            [asdict(item) for item in evidence],
            self._settings.retrieval_cache_ttl_seconds if evidence else self._settings.cache_empty_ttl_seconds,
        )
        return evidence
