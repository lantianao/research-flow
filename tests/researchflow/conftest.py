"""Shared fixtures for ResearchFlow tests: SQLite + fakeredis + a scriptable research adapter.

Integration tests (real MySQL/Redis from docker-compose.researchflow.yml) are marked
`integration` and only run with RF_INTEGRATION=1.
"""
import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakeredis import FakeAsyncRedis
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from researchflow.adapters.research import EmitEvent, ResearchRequest, ResearchResult
from researchflow.adapters.tools import ToolOutcome
from researchflow.api.app import create_app
from researchflow.config import Settings
from researchflow.orchestration.orchestrator import Orchestrator
from researchflow.persistence.db import create_session_factory
from researchflow.persistence.documents import DocumentRepository
from researchflow.persistence.models import Base
from researchflow.persistence.repository import TaskRepository

API_KEY = "test-key"
AUTH = {"Authorization": f"Bearer {API_KEY}"}


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "integration: needs MySQL and Redis from docker-compose.researchflow.yml")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get("RF_INTEGRATION") == "1":
        return
    skip = pytest.mark.skip(reason="set RF_INTEGRATION=1 to run integration tests")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@dataclass
class FakeAdapter:
    """Stands in for upstream research: emits progress, optionally blocks, returns or raises.

    Used both as the sub-question researcher (Plan-and-Execute) and, via FakeOrchestrator,
    as the whole research step.
    """

    gate: asyncio.Event | None = None
    error: Exception | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    requests: list[ResearchRequest] = field(default_factory=list)

    async def run(self, request: ResearchRequest, emit: EmitEvent) -> ResearchResult:
        self.requests.append(request)
        await emit("research.progress", {"kind": "logs", "message": "searching"})
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        await emit("report.delta", {"delta": "# Report\n"})
        return ResearchResult(report_markdown=f"# Report\n\n{request.query}", source_urls=["https://b.example", "https://a.example"], cost_usd=0.01)

    async def research_subquery(
        self,
        question: str,
        parent_query: str,
        emit: EmitEvent,
        sources: tuple[str, ...] = ("web",),
        user_id: str = "",
    ) -> ResearchResult:
        return await self.run(
            ResearchRequest(query=question, report_type="subtopic_report", report_source="web", sources=tuple(sources)), emit
        )


@dataclass
class FakeLLM:
    """Structured-output stand-in.

    `responses` is a script consumed in order (a `None` entry simulates a model or
    parse failure). Once it is empty the LLM answers plausibly based on which prompt
    it sees, so tests only script the decisions they actually care about.
    """

    responses: list[dict[str, Any] | None] = field(default_factory=list)
    calls: list[tuple[str, str]] = field(default_factory=list)
    auto: bool = True

    async def json(self, system: str, user: str, *, max_tokens: int = 1000) -> dict[str, Any] | None:
        self.calls.append((system, user))
        if self.responses:
            return self.responses.pop(0)
        if not self.auto:
            return None
        question = user.split(":", 1)[-1].strip().splitlines()[0]
        if system.startswith("Classify"):
            return {"workflow": "plan_execute", "confidence": 0.9, "reasons": ["auto"]}
        if system.startswith("You plan research"):
            return {"sub_questions": [{"objective": question, "success_criteria": "answered"}], "reason": "auto"}
        if system.startswith("Some sub-questions failed"):
            return {"sub_questions": [], "reason": "auto"}
        if system.startswith("You are a research agent"):
            return {"action": "final", "answer": f"# Answer\n\n{question}", "sources": ["https://a.example"]}
        return None


@dataclass
class FakeToolBox:
    search_result: ToolOutcome = field(
        default_factory=lambda: ToolOutcome(status="succeeded", content="[1] Result (https://a.example)", source_urls=["https://a.example"])
    )
    page_result: ToolOutcome = field(
        default_factory=lambda: ToolOutcome(status="succeeded", content="page text", source_urls=["https://a.example"])
    )
    local_result: ToolOutcome = field(
        default_factory=lambda: ToolOutcome(status="succeeded", content="[1] notes.md\nlocal passage", source_urls=["notes.md"])
    )
    calls: list[tuple[str, str]] = field(default_factory=list)

    async def web_search(self, query: str) -> ToolOutcome:
        self.calls.append(("web_search", query))
        return self.search_result

    async def fetch_page(self, url: str) -> ToolOutcome:
        self.calls.append(("fetch_page", url))
        return self.page_result

    async def local_search(self, query: str) -> ToolOutcome:
        self.calls.append(("local_search", query))
        return self.local_result


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "RF_API_KEY": API_KEY,
        "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'rf.db').as_posix()}",
        "APP_ENV": "test",
        # Empty, so create_app does not build a real AsyncQdrantClient: the
        # default is non-empty, which made every plain harness construct a live
        # client against 127.0.0.1:6333. Tests that want the RAG stack go
        # through rag_harness_factory, which injects a fake index.
        "QDRANT_URL": "",
        "SSE_HEARTBEAT_SECONDS": 0.2,
        "SSE_POLL_SECONDS": 0.02,
        "MAX_RUN_SECONDS": 5,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@dataclass
class Harness:
    client: httpx.AsyncClient
    adapter: FakeAdapter
    settings: Settings
    redis: FakeAsyncRedis
    app: Any
    llm: Any = None
    orchestrator: Any = None
    index: Any = None  # the in-memory Qdrant stand-in, when the RAG stack is wired

    # The default query hits the "comparison" routing rule, i.e. Plan-and-Execute.
    async def create(
        self,
        query: str = "compare mvp-0 and phase 2",
        workflow_type: str | None = None,
        sources: list[str] | None = None,
        **headers: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"query": query}
        if workflow_type:
            body["workflow_type"] = workflow_type
        if sources:
            body["sources"] = sources
        response = await self.client.post("/api/v1/tasks", json=body, headers={**AUTH, **headers})
        assert response.status_code == 202, response.text
        return response.json()

    async def wait_status(self, task_id: str, *statuses: str, timeout: float = 5) -> dict[str, Any]:
        async with asyncio.timeout(timeout):
            while True:
                body = (await self.client.get(f"/api/v1/tasks/{task_id}", headers=AUTH)).json()
                if body["status"] in statuses:
                    return body
                await asyncio.sleep(0.02)

    async def wait_document(self, document_id: str, *statuses: str, timeout: float = 5) -> dict[str, Any]:
        async with asyncio.timeout(timeout):
            while True:
                response = await self.client.get(f"/api/v1/documents/{document_id}", headers=AUTH)
                body = response.json()
                if body.get("status") in statuses or body.get("index_status") in statuses:
                    return body
                await asyncio.sleep(0.02)

    async def events(self, task_id: str, last_event_id: str | None = None) -> list[dict[str, Any]]:
        headers = dict(AUTH)
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        async with asyncio.timeout(5):
            response = await self.client.get(f"/api/v1/tasks/{task_id}/events", headers=headers)
        assert response.status_code == 200, response.text
        return parse_sse(response.text)


def parse_sse(text: str) -> list[dict[str, Any]]:
    events = []
    for block in text.strip().split("\n\n"):
        event: dict[str, Any] = {"id": None}
        data_lines = []
        for line in block.splitlines():
            key, _, value = line.partition(": ")
            if key == "data":
                data_lines.append(value)
            else:
                event[key] = value
        event["data"] = json.loads("\n".join(data_lines))
        events.append(event)
    return events


def make_engine(settings: Settings):
    """SQLite engine for tests, tolerant of the concurrent writes a run produces.

    Graph nodes, audit rows and events are written from several tasks at once; plain
    SQLite rejects that with "database is locked" (MySQL in production does not care).
    WAL plus a busy timeout makes the writes queue instead of failing.
    """
    return create_async_engine(
        settings.resolved_database_url(), poolclass=NullPool, connect_args={"timeout": 30}
    )


async def create_schema(settings: Settings) -> None:
    engine = make_engine(settings)
    async with engine.begin() as connection:
        await connection.exec_driver_sql("PRAGMA journal_mode=WAL")  # file-level: applies to later connections too
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()


@pytest.fixture
def harness_factory(tmp_path: Path) -> Callable[..., Any]:
    @asynccontextmanager
    async def factory(
        adapter: FakeAdapter | None = None,
        redis: Any = None,
        # False by default (upstream's import is slow); None defers to RF_MOUNT_UPSTREAM.
        mount_upstream: bool | None = False,
        before_start: Callable[[Settings], Any] | None = None,
        llm: FakeLLM | None = None,
        tools: FakeToolBox | None = None,
        checkpoint_saver: Any = None,
        research_subquery: Any = None,
        build_rag: Callable[..., tuple[Any, Any]] | None = None,
        skills: Any = None,
        **setting_overrides: Any,
    ) -> AsyncIterator[Harness]:
        settings = make_settings(tmp_path, **setting_overrides)
        await create_schema(settings)
        if before_start is not None:
            await before_start(settings)
        engine = make_engine(settings)
        session_factory = create_session_factory(engine)
        fake_redis = redis if redis is not None else FakeAsyncRedis(decode_responses=True)
        adapter = adapter or FakeAdapter()
        llm = llm if llm is not None else FakeLLM()
        # The app builds the RAG stack (fake index in tests) and shares its runner,
        # so the orchestrator sees the same retrieval service the API does.
        captured: dict[str, Any] = {}

        def capture(settings_: Settings, sessions_: Any, publisher_: Any, runner_: Any) -> tuple[Any, Any]:
            captured["pair"] = build_rag(settings_, sessions_, publisher_, runner_)
            return captured["pair"]

        orchestrator_factory = None if build_rag else FakeToolBox()
        app = create_app(
            settings,
            orchestrator=None,
            checkpoint_saver=checkpoint_saver,
            redis=fake_redis,
            session_factory=session_factory,
            build_rag=capture if build_rag else None,
            skills=skills,
            mount_upstream=mount_upstream,
            orchestrator_factory=lambda retrieval: Orchestrator(
                settings=settings,
                repo=TaskRepository(session_factory),
                llm=llm,
                tools=tools if tools is not None else orchestrator_factory,
                research_subquery=research_subquery or adapter.research_subquery,
                checkpointer=checkpoint_saver,
                retrieval=retrieval,
                skills=skills,  # None keeps the direct tool path (pre-Phase-5 behaviour)
            ),
        )
        try:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://rf.test") as client:
                    yield Harness(
                        client=client,
                        adapter=adapter,
                        settings=settings,
                        redis=fake_redis,
                        app=app,
                        llm=llm,
                        orchestrator=app.state.service._orchestrator,
                    )
        finally:
            await engine.dispose()

    return factory


@pytest.fixture
def rag_harness_factory(harness_factory: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    """harness_factory plus a working Hybrid RAG stack over the in-memory index.

    Real ingestion/retrieval code runs; only Qdrant and the embedding provider are faked,
    so these tests stay offline and free.
    """
    from researchflow.retrieval.ingestion import IngestionService
    from researchflow.retrieval.rerank import NoopReranker
    from researchflow.retrieval.service import RetrievalService
    from researchflow.services.documents import DocumentService
    from tests.researchflow.unit.fakes_rag import FakeEmbedder, FakeIndex, fake_scope_filter

    monkeypatch.setattr("researchflow.retrieval.service.scope_filter", fake_scope_filter)

    @asynccontextmanager
    async def factory(**kwargs: Any) -> AsyncIterator[Harness]:
        index, embedder = FakeIndex(), FakeEmbedder()

        def build(settings: Settings, session_factory: Any, publisher: Any, runner: Any) -> tuple[Any, Any]:
            documents_repo = DocumentRepository(session_factory)
            retrieval = RetrievalService(
                settings=settings, documents=documents_repo, index=index, embedder=embedder, reranker=NoopReranker()
            )
            ingestion = IngestionService(settings=settings, documents=documents_repo, index=index, embedder=embedder)
            return retrieval, DocumentService(
                ingestion=ingestion, documents=documents_repo, publisher=publisher, runner=runner
            )

        async with harness_factory(build_rag=build, **kwargs) as harness:
            harness.index = index
            yield harness

    return factory
