"""Reciprocal Rank Fusion over the dense and sparse result lists (DESIGN §12.2)."""
from collections.abc import Sequence
from dataclasses import dataclass, field


@dataclass
class FusedHit:
    chunk_id: str
    rrf_score: float = 0.0
    ranks: dict[str, int] = field(default_factory=dict)
    scores: dict[str, float] = field(default_factory=dict)


def rrf_fuse(paths: dict[str, Sequence[tuple[str, float]]], k: int = 60) -> list[FusedHit]:
    """`paths` maps a retriever name to its ranked (chunk_id, score) list.

    Keeps every path's rank and raw score so retrieval can be explained and evaluated.
    """
    fused: dict[str, FusedHit] = {}
    for path, hits in paths.items():
        for rank, (chunk_id, score) in enumerate(hits, start=1):
            hit = fused.setdefault(chunk_id, FusedHit(chunk_id=chunk_id))
            hit.ranks[path] = rank
            hit.scores[path] = score
            hit.rrf_score += 1.0 / (k + rank)
    return sorted(fused.values(), key=lambda hit: (-hit.rrf_score, hit.chunk_id))
