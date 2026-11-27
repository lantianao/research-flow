"""End-to-end against real MySQL + Redis (docker-compose.researchflow.yml). Research itself is faked.

Run: RF_INTEGRATION=1 with MYSQL_* and REDIS_URL pointing at the compose services;
MYSQL_ROOT_PASSWORD is required because each run creates and drops its own database.

The throwaway database is created with the **same collation as docker-compose declares**
(parsed from the file, not hard-coded here). A hand-made test database once differed from
the deployed one, so the integration suite passed while production failed with MySQL error
1267 -- the checkpointer compares json_extract() output, which is always utf8mb4_0900_ai_ci.
"""
import asyncio
import os
import re
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from researchflow.api.app import create_app
from researchflow.config import Settings
from researchflow.ids import utcnow
from researchflow.orchestration.checkpoint import checkpointer
from researchflow.orchestration.orchestrator import Orchestrator
from researchflow.persistence.db import create_session_factory
from researchflow.persistence.repository import TaskRepository
from tests.researchflow.conftest import API_KEY, AUTH, FakeAdapter, FakeLLM, FakeToolBox, Harness

pytestmark = pytest.mark.integration

ALEMBIC_INI = Path(__file__).parents[3] / "researchflow" / "persistence" / "alembic.ini"
COMPOSE_FILE = Path(__file__).parents[3] / "docker-compose.researchflow.yml"


def compose_collation() -> str:
    """The collation the deployed MySQL runs with, read from docker-compose."""
    match = re.search(r"--collation-server=([A-Za-z0-9_]+)", COMPOSE_FILE.read_text(encoding="utf-8"))
    assert match, f"no --collation-server in {COMPOSE_FILE.name}; the test database must match production"
    return match.group(1)


def _settings(database: str) -> Settings:
    # Environment only (no .env): unique APP_ENV isolates this run's stream keys.
    return Settings(
        _env_file=None,
        RF_API_KEY=API_KEY,
        APP_ENV=f"it-{uuid.uuid4().hex[:8]}",
        DATABASE_URL="",  # force the URL to be built from MYSQL_* so the throwaway database wins
        MYSQL_DATABASE=database,
        SSE_HEARTBEAT_SECONDS=0.5,
        SSE_POLL_SECONDS=0.05,
    )


def _admin_url() -> str:
    """Root connection used only to create and drop the throwaway database."""
    password = os.environ.get("MYSQL_ROOT_PASSWORD")
    if not password:
        pytest.skip("integration tests need MYSQL_ROOT_PASSWORD to create their own database")
    host = os.environ.get("MYSQL_HOST", "127.0.0.1")
    port = os.environ.get("MYSQL_PORT", "3306")
    from urllib.parse import quote_plus

    return f"mysql+aiomysql://root:{quote_plus(password)}@{host}:{port}/mysql?charset=utf8mb4"


@pytest.fixture
async def database() -> AsyncIterator[str]:
    """A fresh database per run, created exactly like the deployed one, dropped afterwards."""
    name = f"researchflow_it_{uuid.uuid4().hex[:8]}"
    user = os.environ.get("MYSQL_USER", "researchflow")
    collation = compose_collation()
    charset = collation.split("_")[0]
    engine = create_async_engine(_admin_url(), poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            await connection.execute(text(f"CREATE DATABASE `{name}` CHARACTER SET {charset} COLLATE {collation}"))
            await connection.execute(text(f"GRANT ALL ON `{name}`.* TO '{user}'@'%'"))
            await connection.execute(text("FLUSH PRIVILEGES"))
        yield name
    finally:
        async with engine.connect() as connection:
            await connection.execute(text(f"DROP DATABASE IF EXISTS `{name}`"))
        await engine.dispose()


async def test_test_database_matches_the_deployed_collation(database: str) -> None:
    """Guards the gap that let MySQL error 1267 reach production."""
    engine = create_async_engine(_admin_url(), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            actual = (
                await connection.execute(
                    text(
                        "SELECT default_collation_name FROM information_schema.schemata WHERE schema_name = :name"
                    ),
                    {"name": database},
                )
            ).scalar_one()
    finally:
        await engine.dispose()
    assert actual == compose_collation()


@pytest.fixture
async def harness(database: str) -> AsyncIterator[Harness]:
    settings = _settings(database)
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
    # Qdrant is wired here (unlike the SQLite harnesses, which leave QDRANT_URL empty),
    # so readiness covers all three backing services.
    assert ready.json() == {"status": "ok", "checks": {"mysql": "ok", "redis": "ok", "qdrant": "ok"}}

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


async def test_skills_table_round_trips_on_mysql(database: str) -> None:
    """Migration 0005 plus the startup upsert, on the engine that actually runs it.

    SQLite accepts a lot that MySQL does not (JSON columns, the composite unique key,
    DATETIME(6)), so the schema and the idempotent upsert are checked here.
    """
    from sqlalchemy import select, update
    from sqlalchemy.exc import IntegrityError

    from researchflow.persistence.models import Skill
    from researchflow.skills.stack import SkillStack
    from tests.researchflow.unit.fakes_skills import FakeMCPProvider

    settings = _settings(database)
    config = Config(str(ALEMBIC_INI))
    config.attributes["url"] = settings.resolved_database_url()
    await asyncio.to_thread(command.upgrade, config, "head")

    engine = create_async_engine(settings.resolved_database_url(), poolclass=NullPool)
    sessions = create_session_factory(engine)
    try:
        async def sync() -> SkillStack:
            stack = SkillStack(settings, mcp=FakeMCPProvider())  # no server, no token
            await stack.sync_to_db(sessions)
            return stack

        await sync()
        await sync()  # the upsert must not duplicate rows on every start

        async with sessions() as session:
            rows = {row.name: row for row in (await session.execute(select(Skill))).scalars()}
        assert set(rows) == {"web_research", "local_knowledge", "github_research"}
        assert rows["github_research"].manifest["allowed_tools"], "the JSON column survived the round trip"
        assert all(row.enabled for row in rows.values())

        # The composite unique key is real, not just declared in the model.
        async with sessions() as session:
            session.add(
                Skill(
                    id="skl_duplicate",
                    name="web_research",
                    version=rows["web_research"].version,
                    provider="builtin",
                    manifest={},
                    enabled=True,
                    created_at=utcnow(),
                )
            )
            with pytest.raises(IntegrityError):
                await session.commit()

        # An operator disables a skill; the next start keeps the flag but refreshes the manifest.
        async with sessions.begin() as session:
            await session.execute(update(Skill).where(Skill.name == "local_knowledge").values(enabled=False))
        restarted = await sync()
        assert not restarted.registry.is_enabled("local_knowledge")
        assert restarted.registry.is_enabled("web_research")

        # tool_calls.skill: added by the same migration, nullable for non-skill callers.
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT column_name, is_nullable FROM information_schema.columns "
                        "WHERE table_schema = :db AND table_name = 'tool_calls' AND column_name = 'skill'"
                    ),
                    {"db": database},
                )
            ).all()
        assert columns == [("skill", "YES")]
    finally:
        await engine.dispose()
