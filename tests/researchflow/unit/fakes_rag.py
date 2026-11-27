"""In-memory stand-ins for Qdrant and the embedder, so RAG tests stay offline and free."""
from dataclasses import dataclass, field
from typing import Any

from researchflow.retrieval.qdrant_index import IndexPoint, point_id
from researchflow.retrieval.sparse import build_sparse
from researchflow.retrieval.tokenize import tokenize


@dataclass
class FakeEmbedder:
    """Deterministic bag-of-words vectors: shared vocabulary means higher cosine score."""

    model: str = "fake-embed"
    dim: int = 16
    calls: list[int] = field(default_factory=list)

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for token in tokenize(text):
            vector[hash(token) % self.dim] += 1.0
        norm = sum(value * value for value in vector) ** 0.5 or 1.0
        return [value / norm for value in vector]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(len(texts))
        return [self._vector(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


@dataclass
class _Hit:
    id: str
    score: float
    payload: dict[str, Any]


class FakeIndex:
    """Implements the QdrantIndex surface with dict storage and cosine/overlap scoring."""

    def __init__(self) -> None:
        self.points: dict[str, IndexPoint] = {}
        self.collection_dim: int | None = None
        self.deleted_versions: list[str] = []
        self.ping_error: Exception | None = None  # set to simulate an unreachable index

    @property
    def name(self) -> str:
        return "fake"

    async def ping(self) -> None:
        if self.ping_error is not None:
            raise self.ping_error

    async def ensure_collection(self, dim: int) -> None:
        self.collection_dim = dim

    async def upsert(self, points: list[IndexPoint]) -> None:
        for point in points:
            self.points[point.chunk_id] = point

    def _matches(self, point: IndexPoint, flt: Any) -> bool:
        wanted: dict[str, Any] = getattr(flt, "wanted", {})
        for key, value in wanted.items():
            actual = point.payload.get(key)
            if isinstance(value, list):
                if actual not in value:
                    return False
            elif actual != value:
                return False
        return True

    async def search_dense(self, vector: list[float], flt: Any, limit: int) -> list[_Hit]:
        hits = [
            _Hit(
                id=point_id(point.chunk_id),
                score=sum(a * b for a, b in zip(vector, point.dense, strict=True)),
                payload={**point.payload, "chunk_id": point.chunk_id, "text": point.text},
            )
            for point in self.points.values()
            if self._matches(point, flt)
        ]
        return sorted(hits, key=lambda hit: -hit.score)[:limit]

    async def search_sparse(self, sparse: Any, flt: Any, limit: int) -> list[_Hit]:
        wanted = dict(zip(sparse.indices, sparse.values, strict=True))
        hits = []
        for point in self.points.values():
            if not self._matches(point, flt):
                continue
            point_sparse = build_sparse(point.text)
            overlap = sum(
                weight * dict(zip(point_sparse.indices, point_sparse.values, strict=True)).get(index, 0.0)
                for index, weight in wanted.items()
            )
            if overlap:
                hits.append(
                    _Hit(
                        id=point_id(point.chunk_id),
                        score=overlap,
                        payload={**point.payload, "chunk_id": point.chunk_id, "text": point.text},
                    )
                )
        return sorted(hits, key=lambda hit: -hit.score)[:limit]

    async def delete_document(self, user_id: str, document_id: str) -> None:
        for chunk_id, point in list(self.points.items()):
            if point.payload.get("user_id") == user_id and point.payload.get("document_id") == document_id:
                del self.points[chunk_id]

    async def delete_version(self, version_id: str) -> None:
        self.deleted_versions.append(version_id)
        for chunk_id, point in list(self.points.items()):
            if point.payload.get("version_id") == version_id:
                del self.points[chunk_id]


class FakeFilter:
    """Mimics the subset of qdrant Filter that FakeIndex needs."""

    def __init__(self, **wanted: Any) -> None:
        self.wanted = wanted


def fake_scope_filter(user_id: str, *, version_ids: list[str] | None = None, document_ids: list[str] | None = None) -> FakeFilter:
    wanted: dict[str, Any] = {"user_id": user_id}
    if version_ids is not None:
        wanted["version_id"] = version_ids
    if document_ids is not None:
        wanted["document_id"] = document_ids
    return FakeFilter(**wanted)
