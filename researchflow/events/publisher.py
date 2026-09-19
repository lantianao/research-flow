import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from researchflow.config import Settings
from researchflow.ids import utcnow

logger = logging.getLogger(__name__)

TERMINAL_EVENTS = frozenset({"task.completed", "task.failed", "task.cancelled"})


@dataclass(frozen=True)
class StreamEvent:
    id: str
    type: str
    data: str  # JSON


class EventPublisher:
    """Run events on a Redis Stream per run (`rf:{env}:events:{run_id}`).

    Publishing is best effort: MySQL holds the authoritative state, so a Redis
    failure is logged and the run continues (DESIGN §14.4).
    """

    def __init__(self, redis: Redis, settings: Settings, clock: Callable[[], datetime] = utcnow) -> None:
        self._redis = redis
        self._settings = settings
        self._clock = clock

    async def publish(self, task_id: str, run_id: str, event_type: str, payload: dict[str, Any] | None = None) -> str | None:
        key = self._settings.stream_key(run_id)
        ttl = self._settings.sse_stream_retention_seconds
        try:
            sequence = await self._redis.incr(f"{key}:seq")
            data = json.dumps(
                {
                    "task_id": task_id,
                    "run_id": run_id,
                    "sequence": sequence,
                    "timestamp": self._clock().isoformat() + "Z",
                    "payload": payload or {},
                },
                ensure_ascii=False,
            )
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.xadd(key, {"type": event_type, "data": data}, maxlen=self._settings.sse_stream_maxlen, approximate=True)
                pipe.expire(key, ttl)
                pipe.expire(f"{key}:seq", ttl)
                event_id, _, _ = await pipe.execute()
            return str(event_id)
        except RedisError:
            logger.warning("event publish failed", extra={"run_id": run_id, "event_type": event_type}, exc_info=True)
            return None

    async def read(self, run_id: str, after_id: str, count: int = 100) -> list[StreamEvent]:
        response = await self._redis.xread({self._settings.stream_key(run_id): after_id}, count=count)
        return [
            StreamEvent(id=str(entry_id), type=str(fields["type"]), data=str(fields["data"]))
            for _, entries in response
            for entry_id, fields in entries
        ]

    async def first_id(self, run_id: str) -> str | None:
        entries = await self._redis.xrange(self._settings.stream_key(run_id), count=1)
        return str(entries[0][0]) if entries else None
