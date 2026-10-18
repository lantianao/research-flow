"""Qdrant access: one collection per embedding model/dimension, dense + sparse named vectors."""
import logging
import re
from dataclasses import dataclass
from typing import Any

from qdrant_client import AsyncQdrantClient, models

from researchflow.config import Settings
from researchflow.retrieval.sparse import SparseVector

logger = logging.getLogger(__name__)

DENSE = "dense"
SPARSE = "sparse"


@dataclass(frozen=True)
class IndexPoint:
    chunk_id: str
    text: str
    dense: list[float]
    sparse: SparseVector
    payload: dict[str, Any]


def collection_name(settings: Settings, model: str, dim: int) -> str:
    """Model and dimension are part of the name: changing them builds a new index."""
    slug = re.sub(r"[^a-z0-9]+", "_", f"{settings.app_env}_{model}".lower()).strip("_")
    return f"rf_{slug}_{dim}"


class QdrantIndex:
    def __init__(self, client: AsyncQdrantClient, name: str) -> None:
        self._client = client
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    async def ensure_collection(self, dim: int) -> None:
        if await self._client.collection_exists(self._name):
            return
        await self._client.create_collection(
            collection_name=self._name,
            vectors_config={DENSE: models.VectorParams(size=dim, distance=models.Distance.COSINE)},
            # Qdrant computes IDF; we only supply term frequencies.
            sparse_vectors_config={SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)},
        )
        for field in ("user_id", "document_id", "version_id"):
            await self._client.create_payload_index(
                collection_name=self._name, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD
            )
        logger.info("created Qdrant collection", extra={"collection": self._name})

    async def upsert(self, points: list[IndexPoint]) -> None:
        if not points:
            return
        await self._client.upsert(
            collection_name=self._name,
            points=[
                models.PointStruct(
                    id=point.chunk_id,
                    vector={DENSE: point.dense, SPARSE: models.SparseVector(indices=point.sparse.indices, values=point.sparse.values)},
                    payload={**point.payload, "text": point.text},
                )
                for point in points
            ],
            wait=True,
        )

    async def search_dense(self, vector: list[float], flt: models.Filter, limit: int) -> list[models.ScoredPoint]:
        response = await self._client.query_points(
            collection_name=self._name, query=vector, using=DENSE, query_filter=flt, limit=limit, with_payload=True
        )
        return list(response.points)

    async def search_sparse(self, sparse: SparseVector, flt: models.Filter, limit: int) -> list[models.ScoredPoint]:
        if not sparse:
            return []
        response = await self._client.query_points(
            collection_name=self._name,
            query=models.SparseVector(indices=sparse.indices, values=sparse.values),
            using=SPARSE,
            query_filter=flt,
            limit=limit,
            with_payload=True,
        )
        return list(response.points)

    async def delete_document(self, user_id: str, document_id: str) -> None:
        await self._client.delete(
            collection_name=self._name,
            points_selector=models.FilterSelector(filter=scope_filter(user_id, document_ids=[document_id])),
            wait=True,
        )

    async def delete_version(self, version_id: str) -> None:
        await self._client.delete(
            collection_name=self._name,
            points_selector=models.FilterSelector(
                filter=models.Filter(must=[models.FieldCondition(key="version_id", match=models.MatchValue(value=version_id))])
            ),
            wait=True,
        )


def scope_filter(user_id: str, *, version_ids: list[str] | None = None, document_ids: list[str] | None = None) -> models.Filter:
    """Always scoped by user; retrieval additionally pins the active versions."""
    must: list[models.Condition] = [models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))]
    if version_ids is not None:
        must.append(models.FieldCondition(key="version_id", match=models.MatchAny(any=version_ids)))
    if document_ids is not None:
        must.append(models.FieldCondition(key="document_id", match=models.MatchAny(any=document_ids)))
    return models.Filter(must=must)
