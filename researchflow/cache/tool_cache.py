"""Tool cache for idempotent read-only tools only (DESIGN §13.2).

`web_search`, `fetch_page` and `local_search` are all read-only, so replaying a recent
result is safe. Rejected and failed outcomes are never cached: they usually reflect a
transient condition or a guard decision that must be re-evaluated and re-audited.
"""
import logging

from researchflow.adapters.tools import ToolBox, ToolOutcome
from researchflow.cache.keys import cache_key
from researchflow.cache.store import CacheStore
from researchflow.config import Settings

logger = logging.getLogger(__name__)

CACHE_TYPE = "tool"
KEY_VERSION = "v1"
CACHEABLE_TOOLS = ("web_search", "fetch_page", "local_search")


class CachedToolBox:
    """Decorates a ToolBox; the retrieval-backed tool additionally depends on the user."""

    def __init__(self, inner: ToolBox, store: CacheStore, settings: Settings, user_id: str = "") -> None:
        self._inner = inner
        self._store = store
        self._settings = settings
        self._user_id = user_id

    async def web_search(self, query: str) -> ToolOutcome:
        return await self._cached("web_search", {"query": query}, lambda: self._inner.web_search(query))

    async def fetch_page(self, url: str) -> ToolOutcome:
        return await self._cached("fetch_page", {"url": url}, lambda: self._inner.fetch_page(url))

    async def local_search(self, query: str) -> ToolOutcome:
        # Scoped by user: two users must never share a knowledge-base result.
        return await self._cached(
            "local_search", {"query": query, "user_id": self._user_id}, lambda: self._inner.local_search(query)
        )

    async def _cached(self, tool: str, arguments: dict, compute) -> ToolOutcome:
        if not self._settings.tool_cache_enabled or tool not in CACHEABLE_TOOLS:
            self._store.bypass(CACHE_TYPE)
            return await compute()

        key = cache_key(self._settings.app_env, CACHE_TYPE, KEY_VERSION, {"tool": tool, "arguments": arguments})
        hit = await self._store.get(key, CACHE_TYPE)
        if hit is not None and isinstance(hit[0], dict):
            return ToolOutcome(**hit[0])

        outcome = await compute()
        if outcome.status == "succeeded":  # never cache failures or guard rejections
            await self._store.set(
                key,
                CACHE_TYPE,
                {
                    "status": outcome.status,
                    "content": outcome.content,
                    "source_urls": list(outcome.source_urls),
                    "error_code": outcome.error_code,
                },
                self._settings.tool_cache_ttl_seconds,
            )
        return outcome
