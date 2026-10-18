from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CreateTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=4000)
    # Only web research reports for now; other upstream types come in later phases.
    report_type: Literal["research_report"] = "research_report"
    report_source: Literal["web"] = "web"
    # "auto" lets the router choose; an explicit workflow that is disabled returns 422.
    workflow_type: Literal["auto", "react", "plan_execute"] = "auto"
    # Knowledge sources: the web, the user's indexed documents, or both (Phase 3).
    sources: list[Literal["web", "local"]] = Field(default_factory=lambda: ["web"], min_length=1)


class TaskCreatedResponse(BaseModel):
    task_id: str
    run_id: str
    status: str
    events_url: str


class ErrorInfo(BaseModel):
    code: str
    message: str | None


class ReportOut(BaseModel):
    format: str
    content: str
    source_urls: list[str]


class DocumentOut(BaseModel):
    document_id: str
    filename: str
    media_type: str
    status: str
    version_id: str | None = None
    version: int | None = None
    index_status: str | None = None
    chunk_count: int | None = None
    error: str | None = None
    created_at: datetime


class DocumentAcceptedResponse(BaseModel):
    document_id: str
    version_id: str
    status: str
    duplicate: bool = False


class StepOut(BaseModel):
    step_key: str
    node: str
    status: str
    attempt: int
    started_at: datetime
    finished_at: datetime | None
    summary: str | None


class TaskResponse(BaseModel):
    task_id: str
    run_id: str
    status: str
    query: str
    report_type: str
    report_source: str
    sources: list[str]
    workflow_type: str
    route_reason: str | None
    route_confidence: float | None
    degraded_from: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    cost_usd: float | None
    error: ErrorInfo | None
    report: ReportOut | None
    steps: list[StepOut] = []
