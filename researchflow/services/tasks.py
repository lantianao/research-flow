import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError

from researchflow.adapters.research import ResearchAdapter, ResearchRequest
from researchflow.api.schemas import CreateTaskRequest
from researchflow.config import Settings
from researchflow.errors import ErrorCode, RFError
from researchflow.events.publisher import EventPublisher
from researchflow.ids import new_id, utcnow
from researchflow.persistence.models import TERMINAL_STATUSES, AgentRun, RunStatus, Task
from researchflow.persistence.repository import TaskRepository
from researchflow.runtime.runner import TaskRunner

logger = logging.getLogger(__name__)

MAX_ERROR_MESSAGE_CHARS = 500
WORKFLOW_TYPE = "gpt_researcher"

_TERMINAL_EVENT = {
    RunStatus.SUCCEEDED: "task.completed",
    RunStatus.FAILED: "task.failed",
    RunStatus.CANCELLED: "task.cancelled",
}


def request_hash(request: CreateTaskRequest) -> str:
    canonical = json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class TaskService:
    def __init__(
        self,
        *,
        settings: Settings,
        repo: TaskRepository,
        publisher: EventPublisher,
        runner: TaskRunner,
        adapter: ResearchAdapter,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._publisher = publisher
        self._runner = runner
        self._adapter = adapter
        self._clock = clock
        self._shutting_down = False

    async def create(
        self, request: CreateTaskRequest, user_id: str, idempotency_key: str | None
    ) -> tuple[Task, AgentRun]:
        digest = request_hash(request)
        if idempotency_key:
            replay = await self._replay(user_id, idempotency_key, digest)
            if replay:
                return replay

        now = self._clock()
        task = Task(
            id=new_id("tsk"),
            user_id=user_id,
            query=request.query,
            report_type=request.report_type,
            report_source=request.report_source,
            idempotency_key=idempotency_key,
            request_hash=digest if idempotency_key else None,
            created_at=now,
        )
        run = AgentRun(id=new_id("run"), task_id=task.id, workflow_type=WORKFLOW_TYPE, status=RunStatus.QUEUED, created_at=now)
        try:
            await self._repo.create(task, run)
        except IntegrityError:
            # A concurrent request with the same key won the insert.
            replay = await self._replay(user_id, idempotency_key, digest) if idempotency_key else None
            if replay:
                return replay
            raise

        logger.info("task created", extra={"task_id": task.id, "run_id": run.id})
        await self._publisher.publish(task.id, run.id, "task.queued")
        research = ResearchRequest(query=task.query, report_type=task.report_type, report_source=task.report_source)
        self._runner.submit(run.id, lambda: self._execute(task.id, run.id, research))
        return task, run

    async def _replay(self, user_id: str, key: str, digest: str) -> tuple[Task, AgentRun] | None:
        existing = await self._repo.find_by_idempotency_key(user_id, key)
        if existing is None:
            return None
        task, run = existing
        retention = timedelta(hours=self._settings.idempotency_retention_hours)
        if task.created_at < self._clock() - retention:
            await self._repo.release_idempotency_key(task.id)
            return None
        if task.request_hash != digest:
            raise RFError(422, ErrorCode.IDEMPOTENCY_KEY_REUSED, "Idempotency-Key was already used with a different request body")
        return existing

    async def get(self, task_id: str, user_id: str) -> tuple[Task, AgentRun]:
        row = await self._repo.get(task_id, user_id)
        if row is None:
            raise RFError(404, ErrorCode.TASK_NOT_FOUND, "Task not found")
        return row

    async def cancel(self, task_id: str, user_id: str) -> tuple[Task, AgentRun]:
        task, run = await self.get(task_id, user_id)
        if run.status in TERMINAL_STATUSES:
            return task, run
        signalled = self._runner.cancel(run.id)
        if run.status == RunStatus.QUEUED or not signalled:
            # Not executing (waiting for a slot, or no local job): finish it here.
            # A running job handles CancelledError itself in _execute.
            await self._finish(task.id, run.id, RunStatus.CANCELLED)
        return await self.get(task_id, user_id)

    async def _execute(self, task_id: str, run_id: str, request: ResearchRequest) -> None:
        if not await self._repo.mark_running(run_id, self._clock()):
            return
        await self._publisher.publish(task_id, run_id, "task.started")
        started = time.monotonic()

        async def emit(event_type: str, payload: dict[str, Any]) -> None:
            await self._publisher.publish(task_id, run_id, event_type, payload)

        try:
            async with asyncio.timeout(self._settings.max_run_seconds):
                result = await self._adapter.run(request, emit)
        except asyncio.CancelledError:
            if self._shutting_down:
                await self._finish(task_id, run_id, RunStatus.FAILED, ErrorCode.SHUTDOWN, "Server shut down during the run")
            else:
                await self._finish(task_id, run_id, RunStatus.CANCELLED)
            raise
        except TimeoutError:
            await self._finish(
                task_id, run_id, RunStatus.FAILED, ErrorCode.TIMEOUT, f"Run exceeded {self._settings.max_run_seconds:g}s"
            )
            return
        except Exception as exc:
            logger.exception("research failed", extra={"task_id": task_id, "run_id": run_id})
            message = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_MESSAGE_CHARS]
            await self._finish(task_id, run_id, RunStatus.FAILED, ErrorCode.RESEARCH_FAILED, message)
            return

        latency_ms = int((time.monotonic() - started) * 1000)
        saved = await self._repo.save_success(
            run_id,
            self._clock(),
            report_markdown=result.report_markdown,
            source_urls=result.source_urls,
            cost_usd=result.cost_usd,
            latency_ms=latency_ms,
        )
        if saved:
            await self._publisher.publish(
                task_id,
                run_id,
                "task.completed",
                {"report_chars": len(result.report_markdown), "source_count": len(result.source_urls), "cost_usd": result.cost_usd},
            )

    async def _finish(
        self, task_id: str, run_id: str, status: RunStatus, error_code: ErrorCode | None = None, message: str | None = None
    ) -> None:
        changed = await self._repo.finish(run_id, status, self._clock(), error_code=error_code, error_message=message)
        if changed:
            payload = {"error_code": error_code, "message": message} if error_code else {}
            await self._publisher.publish(task_id, run_id, _TERMINAL_EVENT[status], payload)

    async def recover_orphans(self) -> None:
        """Fail runs left active by a previous process (single-instance MVP, DESIGN §15.4)."""
        orphans = await self._repo.fail_active_runs(self._clock(), ErrorCode.ORPHANED, "Server restarted during the run")
        for task_id, run_id in orphans:
            await self._publisher.publish(task_id, run_id, "task.failed", {"error_code": ErrorCode.ORPHANED})
        if orphans:
            logger.warning("orphaned runs failed", extra={"count": len(orphans)})

    async def shutdown(self, timeout_seconds: float = 10) -> None:
        self._shutting_down = True
        await self._runner.shutdown(timeout_seconds)
        leftovers = await self._repo.fail_active_runs(self._clock(), ErrorCode.SHUTDOWN, "Server shut down before the run finished")
        for task_id, run_id in leftovers:
            await self._publisher.publish(task_id, run_id, "task.failed", {"error_code": ErrorCode.SHUTDOWN})
