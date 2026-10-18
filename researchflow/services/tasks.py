import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError

from researchflow.api.schemas import CreateTaskRequest
from researchflow.config import Settings
from researchflow.errors import ErrorCode, RFError
from researchflow.events.publisher import EventPublisher
from researchflow.ids import new_id, utcnow
from researchflow.orchestration.orchestrator import Orchestrator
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
        orchestrator: Orchestrator,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._publisher = publisher
        self._runner = runner
        self._orchestrator = orchestrator
        self._clock = clock
        self._shutting_down = False

    async def create(
        self, request: CreateTaskRequest, user_id: str, idempotency_key: str | None
    ) -> tuple[Task, AgentRun]:
        self._orchestrator.router.validate(request.workflow_type)  # 422 before anything is persisted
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
            sources=",".join(request.sources),
            idempotency_key=idempotency_key,
            request_hash=digest if idempotency_key else None,
            created_at=now,
        )
        run = AgentRun(
            id=new_id("run"),
            task_id=task.id,
            workflow_type=request.workflow_type,  # replaced by the router's decision when the run starts
            status=RunStatus.QUEUED,
            created_at=now,
        )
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
        self._submit(task, run)
        return task, run

    def _submit(self, task: Task, run: AgentRun, resume: bool = False) -> None:
        sources = tuple(part for part in (task.sources or "web").split(",") if part)
        self._runner.submit(
            run.id,
            lambda: self._execute(
                task.id, run.id, task.user_id, task.query, run.workflow_type, sources, resume=resume
            ),
        )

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

    async def _execute(
        self,
        task_id: str,
        run_id: str,
        user_id: str,
        query: str,
        workflow_type: str,
        sources: tuple[str, ...] = ("web",),
        *,
        resume: bool = False,
    ) -> None:
        if not resume and not await self._repo.mark_running(run_id, self._clock()):
            return
        await self._publisher.publish(task_id, run_id, "task.resumed" if resume else "task.started")
        started = time.monotonic()

        async def emit(event_type: str, payload: dict[str, Any]) -> None:
            await self._publisher.publish(task_id, run_id, event_type, payload)

        try:
            async with asyncio.timeout(self._settings.max_run_seconds):
                if resume:
                    result = await self._orchestrator.resume(
                        run_id=run_id,
                        emit=emit,
                        workflow=workflow_type,
                        query=query,
                        task_id=task_id,
                        user_id=user_id,
                        sources=sources,
                    )
                else:
                    result = await self._orchestrator.run(
                        task_id=task_id,
                        run_id=run_id,
                        user_id=user_id,
                        query=query,
                        requested_workflow=workflow_type,
                        emit=emit,
                        sources=sources,
                    )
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
        """Resume or fail runs left active by a previous process (DESIGN §15.4, ADR-013).

        Resuming needs a checkpoint, `RESUME_ORPHAN_RUNS`, and a run that has not
        already used up its resume attempts; everything else is failed as ORPHANED.
        """
        resumable = []
        if self._settings.resume_orphan_runs and self._orchestrator.can_resume:
            resumable = await self._repo.list_active_runs()

        resumed: set[str] = set()
        for task, run in resumable:
            if run.resume_count >= self._settings.max_resumes:
                continue
            if not await self._orchestrator.has_checkpoint(run.id):
                continue
            await self._repo.increment_resume_count(run.id)
            await self._repo.mark_running(run.id, self._clock())  # no-op when it was already running
            self._submit(task, run, resume=True)
            resumed.add(run.id)
            logger.info("resuming orphaned run", extra={"task_id": task.id, "run_id": run.id})

        orphans = await self._repo.fail_active_runs(
            self._clock(), ErrorCode.ORPHANED, "Server restarted during the run", exclude_run_ids=resumed
        )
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
