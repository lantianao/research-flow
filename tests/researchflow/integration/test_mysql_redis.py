"""End-to-end against real MySQL + Redis (docker-compose.researchflow.yml). Research itself is faked.

Run: RF_INTEGRATION=1 with DATABASE_URL (or MYSQL_*) and REDIS_URL pointing at the compose services.
"""
import asyncio
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from researchflow.api.app import create_app
from researchflow.config import Settings
from researchflow.orchestration.checkpoint import checkpointer
from researchflow.orchestration.orchestrator import Orchestrator
from researchflow.persistence.db import create_session_factory
from researchflow.persistence.repository import TaskRepository
from tests.researchflow.conftest import API_KEY, AUTH, FakeAdapter, FakeLLM, FakeToolBox, Harness

pytestmark = pytest.mark.integration

ALEMBIC_INI = Path(__file__).parents[3] / "researchflow" / "persistence" / "alembic.ini"


def _settings() -> Settings:
    # Environment only (no .env): unique APP_ENV isolates this run's stream keys.
    return Settings(
        _env_file=None,
        RF_API_KEY=API_KEY,
        APP_ENV=f"it-{uuid.uuid4().hex[:8]}",
        SSE_HEARTBEAT_SECONDS=0.5,
        SSE_POLL_SECONDS=0.05,
    )


@pytest.fixture
async def harness() -> AsyncIterator[Harness]:
    settings = _settings()
    config = Config(str(ALEMBIC_INI))
    config.attributes["url"] = settings.resolved_database_url()
    # Round-trip proves the migration is reversible on MySQL (SQLite does not enforce FK index rules).
    await asyncio.to_thread(command.upgrade, config, "head")
    await asyncio.to_thread(command.downgrade, config, "base")
    await asyncio.to_thread(command.upgrade, config, "head")

    adapter = FakeAdapter(gate=asyncio.Event())
    engine = create_async_engine(settings.resolved_database_url(), poolclass=NullPool)
    session_factory = create_session_factory(engine)
    async with checkpointer(settings) as saver:
        orchestrator = Orchestrator(
            settings=settings,
            repo=TaskRepository(session_factory),
            llm=FakeLLM(),
            tools=FakeToolBox(),
            research_subquery=adapter.research_subquery,
            checkpointer=saver,
        )
        app = create_app(
            settings, orchestrator=orchestrator, checkpoint_saver=saver, session_factory=session_factory, mount_upstream=False
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://rf.test") as client:
                yield Harness(
                    client=client,
                    adapter=adapter,
                    settings=settings,
                    redis=app.state.redis,
                    app=app,
                    llm=orchestrator._llm,
                    orchestrator=orchestrator,
                )
    await engine.dispose()


async def test_full_flow_on_mysql_and_redis(harness: Harness) -> None:
    h = harness
    ready = await h.client.get("/health/ready")
    assert ready.json() == {"status": "ok", "checks": {"mysql": "ok", "redis": "ok"}}

    key = uuid.uuid4().hex
    created = await h.create("integration flow", **{"Idempotency-Key": key})
    assert (await h.create("integration flow", **{"Idempotency-Key": key}))["task_id"] == created["task_id"]
    conflict = await h.client.post("/api/v1/tasks", json={"query": "other"}, headers={**AUTH, "Idempotency-Key": key})
    assert conflict.status_code == 422

    await asyncio.wait_for(h.adapter.started.wait(), 5)
    to_cancel = await h.create("to cancel")
    h.adapter.gate.set()
    body = await h.wait_status(created["task_id"], "succeeded")
    assert "# Report\n\nintegration flow" in body["report"]["content"]  # sub-report, composed in finalize

    events = await h.events(created["task_id"])
    names = [e["event"] for e in events]
    assert names[:4] == ["task.snapshot", "task.queued", "task.started", "workflow.selected"]
    assert names[-1] == "task.completed"
    assert {"plan.created", "step.started", "step.completed", "report.delta"} <= set(names)
    resumed = await h.events(created["task_id"], last_event_id=events[3]["id"])
    assert [e["event"] for e in resumed] == ["task.snapshot", *names[4:]]

    # Audit trail and MySQL checkpoints
    steps = await h.app.state.repo.list_steps(created["run_id"])
    assert [s.node_name for s in steps] == ["planner", "execute_step", "finalize"]
    assert await h.orchestrator.has_checkpoint(created["run_id"])

    # The second task runs immediately now that the gate is open; cancel is a no-op or a real cancel.
    cancelled = await h.client.post(f"/api/v1/tasks/{to_cancel['task_id']}/cancel", headers=AUTH)
    assert cancelled.status_code == 202
    final = await h.wait_status(to_cancel["task_id"], "succeeded", "cancelled")
    assert final["status"] in {"succeeded", "cancelled"}
