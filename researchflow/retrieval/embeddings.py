"""Embeddings via the upstream `Memory` wrapper, so provider config stays in one place."""
import logging
from typing import Protocol

from researchflow.config import Settings

logger = logging.getLogger(__name__)


class Embedder(Protocol):
    model: str

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


class UpstreamEmbedder:
    """Wraps `gpt_researcher.memory.Memory`; `EMBEDDING` is `provider:model`."""

    def __init__(self, settings: Settings) -> None:
        provider, _, model = settings.embedding.partition(":")
        self.provider = provider
        self.model = model or provider
        self._batch_size = settings.embedding_batch_size
        self._embeddings = None

    def _client(self):
        if self._embeddings is None:
            from gpt_researcher.memory import Memory  # noqa: PLC0415 - heavy import

            self._embeddings = Memory(self.provider, self.model).get_embeddings()
        return self._embeddings

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        client = self._client()
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start : start + self._batch_size]
            vectors.extend(await client.aembed_documents(batch))
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        return await self._client().aembed_query(text)
