from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CreateTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=4000)
    # MVP-0 supports only web research reports; other upstream types come in later phases.
    report_type: Literal["research_report"] = "research_report"
    report_source: Literal["web"] = "web"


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


class TaskResponse(BaseModel):
    task_id: str
    run_id: str
    status: str
    query: str
    report_type: str
    report_source: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    cost_usd: float | None
    error: ErrorInfo | None
    report: ReportOut | None
