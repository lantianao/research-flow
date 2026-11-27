from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Header, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from researchflow.api.auth import require_api_key
from researchflow.api.schemas import (
    CreateTaskRequest,
    DocumentAcceptedResponse,
    DocumentOut,
    ErrorInfo,
    ReportOut,
    StepOut,
    TaskCreatedResponse,
    TaskResponse,
)
from researchflow.errors import ErrorCode, RFError
from researchflow.events.sse import task_event_stream
from researchflow.persistence.models import AgentRun, RunStatus, Task
from researchflow.retrieval.ingestion import Upload
from researchflow.services.documents import DocumentService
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
        sources=[part for part in (task.sources or "web").split(",") if part],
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


def _documents(request: Request) -> DocumentService:
    service = getattr(request.app.state, "documents", None)
    if service is None:
        raise RFError(503, ErrorCode.SERVICE_UNAVAILABLE, "Document indexing is not configured (set QDRANT_URL)")
    return service


def _document_out(document: Any, version: Any | None) -> DocumentOut:
    return DocumentOut(
        document_id=document.id,
        filename=document.filename,
        media_type=document.media_type,
        status=document.status,
        version_id=version.id if version else None,
        version=version.version if version else None,
        index_status=version.index_status if version else None,
        chunk_count=version.chunk_count if version else None,
        error=version.error_message if version else None,
        created_at=document.created_at,
    )


@api_router.post("/documents", status_code=202, response_model=DocumentAcceptedResponse)
async def upload_document(
    request: Request, user_id: UserId, file: Annotated[UploadFile, File()]
) -> DocumentAcceptedResponse:
    service = _documents(request)
    upload = Upload(filename=file.filename or "upload", media_type=file.content_type or "application/octet-stream", data=await file.read())
    document_id, version_id, duplicate = await service.submit(upload, user_id)
    return DocumentAcceptedResponse(
        document_id=document_id, version_id=version_id, status="indexed" if duplicate else "indexing", duplicate=duplicate
    )


@api_router.get("/documents", response_model=list[DocumentOut])
async def list_documents(request: Request, user_id: UserId) -> list[DocumentOut]:
    repo = _documents(request).documents
    return [_document_out(document, None) for document in await repo.list_documents(user_id)]


@api_router.get("/documents/{document_id}", response_model=DocumentOut)
async def get_document(document_id: str, request: Request, user_id: UserId) -> DocumentOut:
    row = await _documents(request).documents.get(document_id, user_id)
    if row is None:
        raise RFError(404, ErrorCode.DOCUMENT_NOT_FOUND, "Document not found")
    return _document_out(*row)


@api_router.delete("/documents/{document_id}", status_code=204)
async def delete_document(document_id: str, request: Request, user_id: UserId) -> Response:
    if not await _documents(request).delete(document_id, user_id):
        raise RFError(404, ErrorCode.DOCUMENT_NOT_FOUND, "Document not found")
    return Response(status_code=204)


@api_router.get("/skills")
async def list_skills(request: Request, user_id: UserId) -> dict[str, Any]:
    """Registered skills with their tools, risk level and enable state (DESIGN §11)."""
    stack = getattr(request.app.state, "skills", None)
    if stack is None:
        return {"skills": []}
    return {"skills": stack.registry.describe()}


@api_router.get("/cache/stats")
async def cache_stats(request: Request, user_id: UserId) -> dict[str, Any]:
    """Cache hit/miss/bypass/error counters since process start (DESIGN §13.3)."""
    cache = getattr(request.app.state, "cache", None)
    if cache is None:
        return {"enabled": False, "counters": {}, "hit_rates": {}}
    settings = request.app.state.settings
    return {
        "enabled": True,
        "caches": {
            "llm": settings.llm_cache_enabled,
            "tool": settings.tool_cache_enabled,
            "retrieval": settings.retrieval_cache_enabled,
        },
        "counters": cache.metrics.snapshot(),
        "hit_rates": {kind: cache.metrics.hit_rate(kind) for kind in ("llm", "tool", "retrieval")},
    }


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
    # Only when retrieval is wired: with QDRANT_URL empty the app runs without
    # an index and must not report a dependency it does not have (DESIGN §21.2).
    retrieval = getattr(request.app.state, "retrieval", None)
    if retrieval is not None:
        try:
            await retrieval.ping()
            checks["qdrant"] = "ok"
        except Exception:  # qdrant-client has no single exception base like SQLAlchemyError
            checks["qdrant"] = "unavailable"
    ready_ = all(value == "ok" for value in checks.values())
    return JSONResponse({"status": "ok" if ready_ else "unavailable", "checks": checks}, status_code=200 if ready_ else 503)
