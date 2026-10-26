from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from researchflow.ids import new_id, utcnow
from researchflow.persistence.blob import decode_text, encode_text
from researchflow.persistence.models import AgentRun, Report, ReportContent, RunStatus, RunStep, Task, ToolCall

ACTIVE_STATUSES = (RunStatus.QUEUED, RunStatus.RUNNING)


@dataclass(frozen=True)
class StoredReport:
    format: str
    content: str
    source_urls: list[str]


class TaskRepository:
    """All SQL for tasks, runs and reports. Each method is one transaction."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory

    async def ping(self) -> None:
        async with self._sessions() as session:
            await session.execute(select(1))

    async def create(self, task: Task, run: AgentRun) -> None:
        async with self._sessions.begin() as session:
            session.add(task)
            await session.flush()
            session.add(run)

    async def find_by_idempotency_key(self, user_id: str, key: str) -> tuple[Task, AgentRun] | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(Task, AgentRun)
                    .join(AgentRun, AgentRun.task_id == Task.id)
                    .where(Task.user_id == user_id, Task.idempotency_key == key)
                )
            ).first()
            return (row[0], row[1]) if row else None

    async def release_idempotency_key(self, task_id: str) -> None:
        async with self._sessions.begin() as session:
            await session.execute(update(Task).where(Task.id == task_id).values(idempotency_key=None))

    async def get(self, task_id: str, user_id: str) -> tuple[Task, AgentRun] | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(Task, AgentRun)
                    .join(AgentRun, AgentRun.task_id == Task.id)
                    .where(Task.id == task_id, Task.user_id == user_id)
                )
            ).first()
            return (row[0], row[1]) if row else None

    async def get_report(self, run_id: str) -> StoredReport | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(Report, ReportContent)
                    .join(ReportContent, ReportContent.report_id == Report.id)
                    .where(Report.run_id == run_id)
                )
            ).first()
            if row is None:
                return None
            report, content = row
            text = decode_text(content.compression, content.data, content.sha256)
            return StoredReport(format=report.format, content=text, source_urls=list(report.source_urls))

    async def mark_running(self, run_id: str, now: datetime) -> bool:
        """queued -> running. Returns False if the run is no longer queued (e.g. cancelled)."""
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(AgentRun)
                .where(AgentRun.id == run_id, AgentRun.status == RunStatus.QUEUED)
                .values(status=RunStatus.RUNNING, started_at=now)
            )
            return result.rowcount == 1

    async def finish(
        self,
        run_id: str,
        status: RunStatus,
        now: datetime,
        *,
        error_code: str | None = None,
        error_message: str | None = None,
        cost_usd: float | None = None,
        latency_ms: int | None = None,
    ) -> bool:
        """Move an active run to a terminal status. Returns False if it was already terminal."""
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(AgentRun)
                .where(AgentRun.id == run_id, AgentRun.status.in_(ACTIVE_STATUSES))
                .values(
                    status=status,
                    finished_at=now,
                    error_code=error_code,
                    error_message=error_message,
                    cost_usd=cost_usd,
                    latency_ms=latency_ms,
                )
            )
            return result.rowcount == 1

    async def save_success(
        self,
        run_id: str,
        now: datetime,
        *,
        report_markdown: str,
        source_urls: Iterable[str],
        cost_usd: float | None,
        latency_ms: int,
    ) -> bool:
        """Store the report and mark the run succeeded atomically."""
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(AgentRun)
                .where(AgentRun.id == run_id, AgentRun.status == RunStatus.RUNNING)
                .values(status=RunStatus.SUCCEEDED, finished_at=now, cost_usd=cost_usd, latency_ms=latency_ms)
            )
            if result.rowcount != 1:
                return False
            report_id = new_id("rpt")
            blob = encode_text(report_markdown)
            session.add(Report(id=report_id, run_id=run_id, format="markdown", source_urls=sorted(source_urls), created_at=now))
            await session.flush()
            session.add(
                ReportContent(
                    report_id=report_id,
                    compression=blob.compression,
                    original_size=blob.original_size,
                    sha256=blob.sha256,
                    data=blob.data,
                )
            )
            return True

    async def update_route(
        self, run_id: str, workflow_type: str, reason: str, confidence: float | None, degraded_from: str | None
    ) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(AgentRun)
                .where(AgentRun.id == run_id)
                .values(
                    workflow_type=workflow_type,
                    route_reason=reason[:255],
                    route_confidence=confidence,
                    degraded_from=degraded_from,
                )
            )

    async def set_iterations(self, run_id: str, iterations: int) -> None:
        async with self._sessions.begin() as session:
            await session.execute(update(AgentRun).where(AgentRun.id == run_id).values(iterations=iterations))

    async def increment_resume_count(self, run_id: str) -> int:
        async with self._sessions.begin() as session:
            await session.execute(
                update(AgentRun).where(AgentRun.id == run_id).values(resume_count=AgentRun.resume_count + 1)
            )
            return (await session.execute(select(AgentRun.resume_count).where(AgentRun.id == run_id))).scalar_one()

    async def start_step(self, run_id: str, step_key: str, node_name: str, now: datetime) -> str:
        """Record a node execution. Re-running a step after a resume creates a new attempt."""
        step_id = new_id("stp")
        async with self._sessions.begin() as session:
            previous = (
                await session.execute(
                    select(func.max(RunStep.attempt)).where(RunStep.run_id == run_id, RunStep.step_key == step_key)
                )
            ).scalar()
            session.add(
                RunStep(
                    id=step_id,
                    run_id=run_id,
                    step_key=step_key,
                    node_name=node_name,
                    attempt=(previous or 0) + 1,
                    status="running",
                    started_at=now,
                )
            )
        return step_id

    async def finish_step(
        self,
        step_id: str,
        status: str,
        now: datetime,
        *,
        error_code: str | None = None,
        error_message: str | None = None,
        output_summary: str | None = None,
    ) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(RunStep)
                .where(RunStep.id == step_id)
                .values(
                    status=status,
                    finished_at=now,
                    error_code=error_code,
                    error_message=error_message,
                    output_summary=output_summary,
                )
            )

    async def list_steps(self, run_id: str) -> list[RunStep]:
        async with self._sessions() as session:
            result = await session.execute(
                select(RunStep).where(RunStep.run_id == run_id).order_by(RunStep.started_at, RunStep.step_key)
            )
            return list(result.scalars())

    async def record_tool_call(
        self,
        run_id: str,
        tool: str,
        arguments_hash: str,
        status: str,
        *,
        step_id: str | None = None,
        latency_ms: int | None = None,
        error_code: str | None = None,
        skill: str | None = None,
    ) -> None:
        async with self._sessions.begin() as session:
            session.add(
                ToolCall(
                    id=new_id("tc"),
                    run_id=run_id,
                    step_id=step_id,
                    skill=skill,
                    tool=tool,
                    arguments_hash=arguments_hash,
                    status=status,
                    latency_ms=latency_ms,
                    error_code=error_code,
                    created_at=utcnow(),
                )
            )

    async def list_tool_calls(self, run_id: str) -> list[ToolCall]:
        async with self._sessions() as session:
            result = await session.execute(
                select(ToolCall).where(ToolCall.run_id == run_id).order_by(ToolCall.created_at)
            )
            return list(result.scalars())

    async def list_active_runs(self) -> list[tuple[Task, AgentRun]]:
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(Task, AgentRun)
                    .join(AgentRun, AgentRun.task_id == Task.id)
                    .where(AgentRun.status.in_(ACTIVE_STATUSES))
                )
            ).all()
            return [(row[0], row[1]) for row in rows]

    async def fail_active_runs(
        self, now: datetime, error_code: str, error_message: str, exclude_run_ids: Collection[str] = ()
    ) -> list[tuple[str, str]]:
        """Fail every queued/running run except the excluded ones. Single-instance MVP only."""
        async with self._sessions.begin() as session:
            query = select(AgentRun.task_id, AgentRun.id).where(AgentRun.status.in_(ACTIVE_STATUSES))
            if exclude_run_ids:
                query = query.where(AgentRun.id.notin_(list(exclude_run_ids)))
            rows = (await session.execute(query.with_for_update())).all()
            if rows:
                await session.execute(
                    update(AgentRun)
                    .where(AgentRun.id.in_([run_id for _, run_id in rows]))
                    .values(status=RunStatus.FAILED, finished_at=now, error_code=error_code, error_message=error_message)
                )
            return [(task_id, run_id) for task_id, run_id in rows]
