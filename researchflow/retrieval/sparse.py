"""Sparse (BM25) vectors: term frequencies keyed by a stable token hash.

Qdrant applies the IDF part itself (`modifier=idf`), so we only send TF.
"""
from dataclasses import dataclass
from hashlib import blake2b

from researchflow.retrieval.tokenize import tokenize


@dataclass(frozen=True)
class SparseVector:
    indices: list[int]
    values: list[float]

    def __bool__(self) -> bool:
        return bool(self.indices)


def token_id(token: str) -> int:
    """Stable 32-bit id; the same token must map to the same id across processes."""
    return int.from_bytes(blake2b(token.encode("utf-8"), digest_size=4).digest(), "big")


def build_sparse(text: str) -> SparseVector:
    counts: dict[int, float] = {}
    for token in tokenize(text):
        counts[token_id(token)] = counts.get(token_id(token), 0.0) + 1.0
    return SparseVector(indices=list(counts), values=list(counts.values()))
