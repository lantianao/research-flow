import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

logger = logging.getLogger(__name__)

Job = Callable[[], Awaitable[None]]


class TaskRunner(Protocol):
    def submit(self, run_id: str, job: Job) -> None: ...

    def cancel(self, run_id: str) -> bool: ...

    async def shutdown(self, timeout_seconds: float) -> None: ...


class InProcessTaskRunner:
    """Runs jobs as asyncio tasks in the API process, bounded by a semaphore (ADR-003)."""

    def __init__(self, max_concurrency: int) -> None:
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def submit(self, run_id: str, job: Job) -> None:
        task = asyncio.create_task(self._run(run_id, job), name=f"run:{run_id}")
        self._tasks[run_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(run_id, None))

    async def _run(self, run_id: str, job: Job) -> None:
        async with self._semaphore:
            try:
                await job()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("run job crashed", extra={"run_id": run_id})

    def cancel(self, run_id: str) -> bool:
        task = self._tasks.get(run_id)
        if task is None or task.done():
            return False
        task.cancel()
        return True

    async def shutdown(self, timeout_seconds: float) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=timeout_seconds)
