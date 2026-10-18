"""Exact LLM cache: identical prompt + model + decoding settings -> identical answer.

Wraps any `StructuredLLM`. Non-deterministic calls (temperature > 0) are only cached
when explicitly allowed, because replaying one sample as if it were the distribution
is usually wrong (DESIGN §13.2).
"""
import logging

from researchflow.adapters.llm import StructuredLLM
from researchflow.cache.keys import cache_key
from researchflow.cache.store import CacheStore
from researchflow.config import Settings

logger = logging.getLogger(__name__)

CACHE_TYPE = "llm"
KEY_VERSION = "v1"


class CachedStructuredLLM:
    """Caches structured (JSON) completions by the hash of everything that shapes them."""

    def __init__(self, inner: StructuredLLM, store: CacheStore, settings: Settings, model: str = "unknown") -> None:
        self._inner = inner
        self._store = store
        self._settings = settings
        # Part of the key: changing FAST_LLM must not hit entries from the old model.
        self._model = model

    async def json(self, system: str, user: str, *, max_tokens: int = 1000) -> dict | None:
        if not self._settings.llm_cache_enabled:
            self._store.bypass(CACHE_TYPE)
            return await self._inner.json(system, user, max_tokens=max_tokens)

        key = cache_key(
            self._settings.app_env,
            CACHE_TYPE,
            KEY_VERSION,
            {
                "model": self._model,
                "system": system,
                "user": user,
                "max_tokens": max_tokens,
                "temperature": 0,  # structured calls are made with temperature 0
                "format": "json",
            },
        )
        # A failed call returns None; caching that briefly avoids hammering a broken model,
        # so empty results get the short TTL rather than the full one.
        return await self._store.get_or_set(
            key,
            CACHE_TYPE,
            self._settings.llm_cache_ttl_seconds,
            lambda: self._inner.json(system, user, max_tokens=max_tokens),
            cache_empty_ttl=self._settings.cache_empty_ttl_seconds,
        )
