"""Qdrant access: one collection per embedding model/dimension, dense + sparse named vectors."""
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any

from qdrant_client import AsyncQdrantClient, models

from researchflow.config import Settings
from researchflow.retrieval.sparse import SparseVector

logger = logging.getLogger(__name__)

DENSE = "dense"
SPARSE = "sparse"


# Qdrant only accepts an unsigned integer or a UUID as a point id, but our chunk
# ids are MySQL primary keys of the form "chk_<hex>". uuid5 maps one to the other
# deterministically, so re-indexing a chunk overwrites its point instead of
# duplicating it, and the real chunk id travels in the payload.
_POINT_NAMESPACE = uuid.UUID("6f1b9c2e-0d5a-4f3b-9c7a-2f8e1d4a6b30")


def point_id(chunk_id: str) -> str:
    return str(uuid.uuid5(_POINT_NAMESPACE, chunk_id))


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

    async def ping(self) -> None:
        """Readiness probe; raises when Qdrant is unreachable."""
        await self._client.get_collections()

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
                    id=point_id(point.chunk_id),
                    vector={DENSE: point.dense, SPARSE: models.SparseVector(indices=point.sparse.indices, values=point.sparse.values)},
                    # chunk_id travels in the payload: the point id is a derived
                    # UUID, but callers need the MySQL id back (Evidence.evidence_id).
                    payload={**point.payload, "chunk_id": point.chunk_id, "text": point.text},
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
