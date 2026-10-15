from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from researchflow.api.auth import require_api_key
from researchflow.api.schemas import (
    CreateTaskRequest,
    ErrorInfo,
    ReportOut,
    StepOut,
    TaskCreatedResponse,
    TaskResponse,
)
from researchflow.events.sse import task_event_stream
from researchflow.persistence.models import AgentRun, RunStatus, Task
from researchflow.services.tasks import TaskService

api_router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_key)])
health_router = APIRouter(prefix="/health")

UserId = Annotated[str, Depends(require_api_key)]


def _service(request: Request) -> TaskService:
    return request.app.state.service


def _created(task: Task, run: AgentRun) -> TaskCreatedResponse:
    return TaskCreatedResponse(
        task_id=task.id, run_id=run.id, status=run.status, events_url=f"/api/v1/tasks/{task.id}/events"
    )


@api_router.post("/tasks", status_code=202, response_model=TaskCreatedResponse)
async def create_task(
    body: CreateTaskRequest,
    request: Request,
    user_id: UserId,
    idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
) -> TaskCreatedResponse:
    task, run = await _service(request).create(body, user_id, idempotency_key)
    return _created(task, run)


@api_router.get("/tasks/{task_id}", response_model=TaskResponse)
async def get_task(task_id: str, request: Request, user_id: UserId) -> TaskResponse:
    task, run = await _service(request).get(task_id, user_id)
    repo = request.app.state.repo
    report = None
    if run.status == RunStatus.SUCCEEDED:
        stored = await repo.get_report(run.id)
        if stored:
            report = ReportOut(format=stored.format, content=stored.content, source_urls=stored.source_urls)
    steps = [
        StepOut(
            step_key=step.step_key,
            node=step.node_name,
            status=step.status,
            attempt=step.attempt,
            started_at=step.started_at,
            finished_at=step.finished_at,
            summary=step.output_summary,
        )
        for step in await repo.list_steps(run.id)
    ]
    return TaskResponse(
        task_id=task.id,
        run_id=run.id,
        status=run.status,
        query=task.query,
        report_type=task.report_type,
        report_source=task.report_source,
        workflow_type=run.workflow_type,
        route_reason=run.route_reason,
        route_confidence=run.route_confidence,
        degraded_from=run.degraded_from,
        steps=steps,
        created_at=task.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        cost_usd=run.cost_usd,
        error=ErrorInfo(code=run.error_code, message=run.error_message) if run.error_code else None,
        report=report,
    )


@api_router.post("/tasks/{task_id}/cancel", status_code=202, response_model=TaskCreatedResponse)
async def cancel_task(task_id: str, request: Request, user_id: UserId) -> TaskCreatedResponse:
    task, run = await _service(request).cancel(task_id, user_id)
    return _created(task, run)


@api_router.get("/tasks/{task_id}/events")
async def task_events(
    task_id: str,
    request: Request,
    user_id: UserId,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    await _service(request).get(task_id, user_id)  # 404 before starting the stream
    stream = task_event_stream(
        repo=request.app.state.repo,
        publisher=request.app.state.publisher,
        settings=request.app.state.settings,
        task_id=task_id,
        user_id=user_id,
        last_event_id=last_event_id,
    )
    return StreamingResponse(
        stream, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


@health_router.get("/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@health_router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    checks: dict[str, str] = {}
    try:
        await request.app.state.repo.ping()
        checks["mysql"] = "ok"
    except SQLAlchemyError:
        checks["mysql"] = "unavailable"
    try:
        await request.app.state.redis.ping()
        checks["redis"] = "ok"
    except RedisError:
        checks["redis"] = "unavailable"
    ready_ = all(value == "ok" for value in checks.values())
    return JSONResponse({"status": "ok" if ready_ else "unavailable", "checks": checks}, status_code=200 if ready_ else 503)
