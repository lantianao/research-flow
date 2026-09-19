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
from researchflow.api.app import create_app
from researchflow.config import Settings
from researchflow.persistence.db import create_session_factory
from researchflow.persistence.models import Base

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
    """Emits a progress event, optionally blocks on `gate`, then returns or raises."""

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


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "RF_API_KEY": API_KEY,
        "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'rf.db').as_posix()}",
        "APP_ENV": "test",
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

    async def create(self, query: str = "what is mvp-0", **headers: str) -> dict[str, Any]:
        response = await self.client.post("/api/v1/tasks", json={"query": query}, headers={**AUTH, **headers})
        assert response.status_code == 202, response.text
        return response.json()

    async def wait_status(self, task_id: str, *statuses: str, timeout: float = 5) -> dict[str, Any]:
        async with asyncio.timeout(timeout):
            while True:
                body = (await self.client.get(f"/api/v1/tasks/{task_id}", headers=AUTH)).json()
                if body["status"] in statuses:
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


async def create_schema(settings: Settings) -> None:
    engine = create_async_engine(settings.resolved_database_url(), poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()


@pytest.fixture
def harness_factory(tmp_path: Path) -> Callable[..., Any]:
    @asynccontextmanager
    async def factory(
        adapter: FakeAdapter | None = None,
        redis: Any = None,
        mount_upstream: bool = False,
        before_start: Callable[[Settings], Any] | None = None,
        **setting_overrides: Any,
    ) -> AsyncIterator[Harness]:
        settings = make_settings(tmp_path, **setting_overrides)
        await create_schema(settings)
        if before_start is not None:
            await before_start(settings)
        engine = create_async_engine(settings.resolved_database_url(), poolclass=NullPool)
        fake_redis = redis if redis is not None else FakeAsyncRedis(decode_responses=True)
        adapter = adapter or FakeAdapter()
        app = create_app(
            settings,
            adapter=adapter,
            redis=fake_redis,
            session_factory=create_session_factory(engine),
            mount_upstream=mount_upstream,
        )
        try:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://rf.test") as client:
                    yield Harness(client=client, adapter=adapter, settings=settings, redis=fake_redis, app=app)
        finally:
            await engine.dispose()

    return factory
