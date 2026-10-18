"""Rerankers. Default is a no-op so RRF order wins unless reranking is enabled."""
import logging
from dataclasses import dataclass
from typing import Any, Protocol

from researchflow.adapters.llm import StructuredLLM

logger = logging.getLogger(__name__)

MAX_SNIPPET_CHARS = 600

SYSTEM = """Score how well each passage answers the question.

Reply with JSON only: {"scores": [{"id": 1, "score": 0.0}, ...]}
score is 0.0 (irrelevant) to 1.0 (fully answers). Include every id exactly once."""


@dataclass(frozen=True)
class Candidate:
    chunk_id: str
    text: str


class Reranker(Protocol):
    async def rerank(self, query: str, candidates: list[Candidate]) -> dict[str, float]:
        """Return chunk_id -> score; an empty dict means "keep the incoming order"."""
        ...


class NoopReranker:
    async def rerank(self, query: str, candidates: list[Candidate]) -> dict[str, float]:
        return {}


class LLMReranker:
    """Batch-scores candidates with the configured LLM; degrades to RRF order on failure."""

    def __init__(self, llm: StructuredLLM) -> None:
        self._llm = llm

    async def rerank(self, query: str, candidates: list[Candidate]) -> dict[str, float]:
        if not candidates:
            return {}
        listing = "\n\n".join(
            f"[{index}] {candidate.text[:MAX_SNIPPET_CHARS]}" for index, candidate in enumerate(candidates, start=1)
        )
        payload = await self._llm.json(SYSTEM, f"Question: {query}\n\nPassages:\n{listing}", max_tokens=1500)
        if not payload:
            logger.warning("reranker unavailable; keeping fusion order")
            return {}
        return self._parse(payload, candidates)

    @staticmethod
    def _parse(payload: dict[str, Any], candidates: list[Candidate]) -> dict[str, float]:
        scores: dict[str, float] = {}
        for item in payload.get("scores") or []:
            if not isinstance(item, dict):
                continue
            index, score = item.get("id"), item.get("score")
            if not isinstance(index, int) or not isinstance(score, int | float):
                continue
            if 1 <= index <= len(candidates):
                scores[candidates[index - 1].chunk_id] = float(score)
        return scores


def build_reranker(kind: str, llm: StructuredLLM | None) -> Reranker:
    if kind == "llm" and llm is not None:
        return LLMReranker(llm)
    return NoopReranker()
