import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from redis.exceptions import RedisError

from researchflow.config import Settings
from researchflow.events.publisher import TERMINAL_EVENTS, EventPublisher
from researchflow.persistence.models import TERMINAL_STATUSES, RunStatus
from researchflow.persistence.repository import TaskRepository

logger = logging.getLogger(__name__)

_STATUS_TO_TERMINAL_EVENT = {
    RunStatus.SUCCEEDED: "task.completed",
    RunStatus.FAILED: "task.failed",
    RunStatus.CANCELLED: "task.cancelled",
}


def format_sse(event: str, data: str, event_id: str | None = None) -> str:
    lines = [f"id: {event_id}"] if event_id else []
    lines.append(f"event: {event}")
    lines.extend(f"data: {line}" for line in data.splitlines() or [""])
    return "\n".join(lines) + "\n\n"


def _stream_id_less(a: str, b: str) -> bool:
    def parse(value: str) -> tuple[int, int]:
        ms, _, seq = value.partition("-")
        return int(ms), int(seq or 0)

    return parse(a) < parse(b)


async def task_event_stream(
    *,
    repo: TaskRepository,
    publisher: EventPublisher,
    settings: Settings,
    task_id: str,
    user_id: str,
    last_event_id: str | None,
) -> AsyncIterator[str]:
    """Snapshot from MySQL, then replay/tail the run's Redis Stream until a terminal event.

    The caller must have checked that the task exists. Redis failures degrade to
    MySQL snapshots on each heartbeat.
    """

    async def snapshot() -> tuple[str, RunStatus, dict[str, Any]]:
        row = await repo.get(task_id, user_id)
        if row is None:  # tasks are never deleted in MVP-0
            raise RuntimeError(f"task {task_id} disappeared")
        _, run = row
        data: dict[str, Any] = {
            "task_id": task_id,
            "run_id": run.id,
            "status": run.status,
            "error_code": run.error_code,
            "events_truncated": False,
        }
        return run.id, RunStatus(run.status), data

    run_id, status, data = await snapshot()
    truncated = False
    if last_event_id:
        try:
            first = await publisher.first_id(run_id)
            truncated = first is None or _stream_id_less(last_event_id, first)
        except (RedisError, ValueError):
            truncated = True
        data["events_truncated"] = truncated
    yield format_sse("task.snapshot", json.dumps(data))

    cursor = last_event_id if last_event_id and not truncated else "0-0"
    last_beat = time.monotonic()
    redis_ok = True
    # A run that is already terminal with no events left must not wait a full heartbeat.
    check_db = status in TERMINAL_STATUSES
    while True:
        try:
            events = await publisher.read(run_id, cursor)
            redis_ok = True
        except RedisError:
            if redis_ok:
                logger.warning("event stream read failed; degrading to snapshots", extra={"run_id": run_id}, exc_info=True)
            events, redis_ok = [], False

        for event in events:
            yield format_sse(event.type, event.data, event.id)
            cursor = event.id
            if event.type in TERMINAL_EVENTS:
                return

        if not events and (check_db or time.monotonic() - last_beat >= settings.sse_heartbeat_seconds):
            check_db = False
            last_beat = time.monotonic()
            _, new_status, data = await snapshot()
            if new_status in TERMINAL_STATUSES:
                # The terminal event may be published right after the DB commit; drain once more.
                try:
                    tail = await publisher.read(run_id, cursor) if redis_ok else []
                except RedisError:
                    tail = []
                for event in tail:
                    yield format_sse(event.type, event.data, event.id)
                    if event.type in TERMINAL_EVENTS:
                        return
                yield format_sse(_STATUS_TO_TERMINAL_EVENT[new_status], json.dumps(data))
                return
            if not redis_ok and new_status != status:
                status = new_status
                yield format_sse("task.snapshot", json.dumps(data))
            yield format_sse("heartbeat", "{}")

        await asyncio.sleep(settings.sse_poll_seconds)
