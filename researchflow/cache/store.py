"""Redis cache-aside store: jittered TTLs, single-flight, metrics, and degradation.

A cache failure must never fail the business operation (DESIGN §13.3): reads fall
through to the computation, and writes are logged and dropped.
"""
import asyncio
import json
import logging
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from researchflow.ids import utcnow

logger = logging.getLogger(__name__)

TTL_JITTER = 0.1  # +/-10%, so entries written together do not all expire together
LOCK_TTL_SECONDS = 30
LOCK_WAIT_SECONDS = 5.0
LOCK_POLL_SECONDS = 0.05


class CacheMetrics:
    """In-process counters for hit / miss / bypass / error, exposed by the API."""

    def __init__(self) -> None:
        self._counts: Counter[str] = Counter()

    def record(self, cache_type: str, outcome: str) -> None:
        self._counts[f"{cache_type}.{outcome}"] += 1

    def snapshot(self) -> dict[str, int]:
        return dict(self._counts)

    def hit_rate(self, cache_type: str) -> float | None:
        hits = self._counts.get(f"{cache_type}.hit", 0)
        misses = self._counts.get(f"{cache_type}.miss", 0)
        total = hits + misses
        return hits / total if total else None


class CacheStore:
    def __init__(self, redis: Redis, metrics: CacheMetrics | None = None) -> None:
        self._redis = redis
        self.metrics = metrics or CacheMetrics()

    async def get_or_set(
        self,
        key: str,
        cache_type: str,
        ttl_seconds: int,
        compute: Callable[[], Awaitable[Any]],
        *,
        cache_empty_ttl: int | None = None,
    ) -> Any:
        """Cache-aside with single-flight; `compute` runs once per key per process group.

        `cache_empty_ttl` stores empty results under a short TTL to stop repeated
        misses from hammering the backend (DESIGN §13.3).
        """
        hit = await self.get(key, cache_type)
        if hit is not None:
            return hit[0]

        lock_key = f"{key}:lock"
        holds_lock = await self._acquire(lock_key)
        if not holds_lock:
            waited = await self._wait_for(key, cache_type)
            if waited is not None:
                return waited[0]

        try:
            value = await compute()
        finally:
            if holds_lock:
                await self._release(lock_key)

        ttl = ttl_seconds
        if not value and cache_empty_ttl is not None:
            ttl = cache_empty_ttl
        await self.set(key, cache_type, value, ttl)
        return value

    async def get(self, key: str, cache_type: str) -> tuple[Any] | None:
        """Returns a 1-tuple on hit (so a cached `None` is distinguishable), else None."""
        try:
            raw = await self._redis.get(key)
        except RedisError:
            self.metrics.record(cache_type, "error")
            logger.warning("cache read failed; computing directly", extra={"cache_type": cache_type}, exc_info=True)
            return None
        if raw is None:
            self.metrics.record(cache_type, "miss")
            return None
        try:
            envelope = json.loads(raw)
        except (TypeError, ValueError):
            self.metrics.record(cache_type, "error")
            logger.warning("cache entry is not valid JSON; ignoring", extra={"cache_type": cache_type})
            return None
        self.metrics.record(cache_type, "hit")
        return (envelope.get("value"),)

    async def set(self, key: str, cache_type: str, value: Any, ttl_seconds: int) -> None:
        envelope = {
            "value": value,
            "created_at": utcnow().isoformat(),
            "ttl_seconds": ttl_seconds,
            "cache_type": cache_type,
        }
        jittered = max(1, int(ttl_seconds * (1 + random.uniform(-TTL_JITTER, TTL_JITTER))))
        try:
            await self._redis.set(key, json.dumps(envelope, ensure_ascii=False, default=str), ex=jittered)
        except (RedisError, TypeError, ValueError):
            self.metrics.record(cache_type, "error")
            logger.warning("cache write failed; continuing", extra={"cache_type": cache_type}, exc_info=True)

    def bypass(self, cache_type: str) -> None:
        """Record a deliberate skip (caching disabled, or a non-cacheable input)."""
        self.metrics.record(cache_type, "bypass")

    async def _acquire(self, lock_key: str) -> bool:
        try:
            return bool(await self._redis.set(lock_key, "1", nx=True, ex=LOCK_TTL_SECONDS))
        except RedisError:
            return False  # without Redis there is no single-flight, only direct computation

    async def _release(self, lock_key: str) -> None:
        try:
            await self._redis.delete(lock_key)
        except RedisError:
            pass  # the lock expires on its own

    async def _wait_for(self, key: str, cache_type: str) -> tuple[Any] | None:
        """Wait for the lock holder's result instead of duplicating the work."""
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(LOCK_POLL_SECONDS)
            try:
                raw = await self._redis.get(key)
            except RedisError:
                return None
            if raw is not None:
                return await self.get(key, cache_type)
        return None
