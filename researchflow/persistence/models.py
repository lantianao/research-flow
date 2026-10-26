from datetime import datetime
from enum import StrEnum

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.dialects.mysql import DATETIME as MYSQL_DATETIME
from sqlalchemy.dialects.mysql import LONGBLOB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from researchflow.ids import utcnow


# MySQL DATETIME defaults to second precision, which collapses step ordering; keep microseconds.
TIMESTAMP_US = DateTime().with_variant(MYSQL_DATETIME(fsp=6), "mysql")


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset({RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED})


class Base(DeclarativeBase):
    pass


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (UniqueConstraint("user_id", "idempotency_key", name="uq_tasks_user_idempotency_key"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    query: Mapped[str] = mapped_column(Text)
    report_type: Mapped[str] = mapped_column(String(32))
    report_source: Mapped[str] = mapped_column(String(32))
    sources: Mapped[str] = mapped_column(String(64), default="web")  # comma-separated: web,local
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP_US, default=utcnow)


class AgentRun(Base):
    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    workflow_type: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), index=True)
    error_code: Mapped[str | None] = mapped_column(String(32))
    error_message: Mapped[str | None] = mapped_column(Text)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP_US, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(TIMESTAMP_US)
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP_US)
    # Routing decision (Phase 2): why this workflow ran, for audit and eval
    route_reason: Mapped[str | None] = mapped_column(String(255))
    route_confidence: Mapped[float | None] = mapped_column(Float)
    degraded_from: Mapped[str | None] = mapped_column(String(32))
    iterations: Mapped[int] = mapped_column(Integer, default=0)
    resume_count: Mapped[int] = mapped_column(Integer, default=0)


class RunStep(Base):
    """One graph node execution. `(run_id, step_key, attempt)` identifies it (DESIGN §14.1)."""

    __tablename__ = "run_steps"
    __table_args__ = (UniqueConstraint("run_id", "step_key", "attempt", name="uq_run_steps_key_attempt"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    step_key: Mapped[str] = mapped_column(String(64))
    node_name: Mapped[str] = mapped_column(String(64))
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(TIMESTAMP_US, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP_US)
    error_code: Mapped[str | None] = mapped_column(String(32))
    error_message: Mapped[str | None] = mapped_column(Text)
    output_summary: Mapped[str | None] = mapped_column(Text)


class ToolCall(Base):
    """Tool invocations, including rejected ones (arguments are hashed, never stored raw)."""

    __tablename__ = "tool_calls"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    step_id: Mapped[str | None] = mapped_column(ForeignKey("run_steps.id"))
    skill: Mapped[str | None] = mapped_column(String(64))  # which capability domain owned the tool
    tool: Mapped[str] = mapped_column(String(64))
    arguments_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP_US, default=utcnow)


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id"), unique=True)
    format: Mapped[str] = mapped_column(String(16))
    source_urls: Mapped[list[str]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP_US, default=utcnow)


class ReportContent(Base):
    """Report body, kept apart from `reports` so list queries never load it (ADR-006)."""

    __tablename__ = "report_contents"

    report_id: Mapped[str] = mapped_column(ForeignKey("reports.id"), primary_key=True)
    compression: Mapped[str] = mapped_column(String(16))
    original_size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    data: Mapped[bytes] = mapped_column(LargeBinary().with_variant(LONGBLOB(), "mysql"))


class DocumentStatus(StrEnum):
    INDEXING = "indexing"
    ACTIVE = "active"
    FAILED = "failed"
    DELETED = "deleted"


class Document(Base):
    """A user file. `active_version_id` is the only source of truth for retrieval."""

    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("user_id", "content_hash", name="uq_documents_user_content"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(128))
    content_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), index=True)
    active_version_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP_US, default=utcnow)


class DocumentVersion(Base):
    """One indexing attempt. Parser/tokenizer/embedding versions make the index reproducible."""

    __tablename__ = "document_versions"
    __table_args__ = (UniqueConstraint("document_id", "version", name="uq_document_versions_doc_version"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    parser_version: Mapped[str] = mapped_column(String(32))
    tokenizer_version: Mapped[str] = mapped_column(String(32))
    embedding_model: Mapped[str] = mapped_column(String(64))
    index_status: Mapped[str] = mapped_column(String(16), index=True)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP_US, default=utcnow)
    activated_at: Mapped[datetime | None] = mapped_column(TIMESTAMP_US)


class DocumentBlob(Base):
    """The uploaded bytes, compressed (ADR-006)."""

    __tablename__ = "document_blobs"

    document_version_id: Mapped[str] = mapped_column(ForeignKey("document_versions.id"), primary_key=True)
    compression: Mapped[str] = mapped_column(String(16))
    original_size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    data: Mapped[bytes] = mapped_column(LargeBinary().with_variant(LONGBLOB(), "mysql"))


class DocumentText(Base):
    """Parsed text, kept so the index can be rebuilt without re-parsing."""

    __tablename__ = "document_texts"

    document_version_id: Mapped[str] = mapped_column(ForeignKey("document_versions.id"), primary_key=True)
    compression: Mapped[str] = mapped_column(String(16))
    original_size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    data: Mapped[bytes] = mapped_column(LargeBinary().with_variant(LONGBLOB(), "mysql"))


class Chunk(Base):
    """Chunk metadata; the text itself lives in the Qdrant payload."""

    __tablename__ = "chunks"
    __table_args__ = (UniqueConstraint("document_version_id", "ordinal", name="uq_chunks_version_ordinal"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    document_version_id: Mapped[str] = mapped_column(ForeignKey("document_versions.id"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    heading_path: Mapped[str | None] = mapped_column(String(512))
    page: Mapped[int | None] = mapped_column(Integer)
    char_count: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))


class Skill(Base):
    """Registered skills. The manifest on disk is the source of truth for behaviour;
    this table stores the enable flag an operator can flip without a redeploy."""

    __tablename__ = "skills"
    __table_args__ = (UniqueConstraint("name", "version", name="uq_skills_name_version"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), index=True)
    version: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(16))
    manifest: Mapped[dict] = mapped_column(JSON)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP_US, default=utcnow)
