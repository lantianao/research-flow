import asyncio

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from researchflow.config import Settings
from researchflow.persistence.db import create_session_factory
from researchflow.persistence.models import AgentRun, RunStatus, Task
from researchflow.persistence.repository import TaskRepository
from tests.researchflow.conftest import AUTH, FakeAdapter


async def test_requires_api_key(harness_factory):
    async with harness_factory() as h:
        missing = await h.client.post("/api/v1/tasks", json={"query": "q"})
        wrong = await h.client.get("/api/v1/tasks/tsk_x", headers={"Authorization": "Bearer nope"})
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "UNAUTHORIZED"
    assert missing.json()["error"]["request_id"]
    assert wrong.status_code == 401


async def test_create_runs_to_completion(harness_factory):
    async with harness_factory() as h:
        created = await h.create("compare agents")
        assert created["status"] == "queued"
        assert created["task_id"].startswith("tsk_") and created["run_id"].startswith("run_")
        assert created["events_url"] == f"/api/v1/tasks/{created['task_id']}/events"

        body = await h.wait_status(created["task_id"], "succeeded")
    assert "# Report\n\ncompare agents" in body["report"]["content"]  # the sub-report, composed into the final report
    assert body["report"]["source_urls"] == ["https://a.example", "https://b.example"]
    assert body["error"] is None
    assert body["started_at"] and body["finished_at"]
    # Routing is recorded and the graph's steps are auditable
    assert body["workflow_type"] == "plan_execute"
    assert "comparison" in body["route_reason"]
    assert [step["node"] for step in body["steps"]] == ["planner", "execute_step", "finalize"]
    assert all(step["status"] == "succeeded" for step in body["steps"])


async def test_unsupported_report_type_is_rejected(harness_factory):
    async with harness_factory() as h:
        response = await h.client.post(
            "/api/v1/tasks", json={"query": "q", "report_type": "deep"}, headers=AUTH
        )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


async def test_unknown_task_returns_404(harness_factory):
    async with harness_factory() as h:
        for path in ("/api/v1/tasks/tsk_missing", "/api/v1/tasks/tsk_missing/events"):
            response = await h.client.get(path, headers=AUTH)
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "TASK_NOT_FOUND"


async def test_idempotency_key_replays_and_rejects_different_body(harness_factory):
    async with harness_factory() as h:
        first = await h.create("same", **{"Idempotency-Key": "k1"})
        second = await h.create("same", **{"Idempotency-Key": "k1"})
        conflict = await h.client.post(
            "/api/v1/tasks", json={"query": "different"}, headers={**AUTH, "Idempotency-Key": "k1"}
        )
        await h.wait_status(first["task_id"], "succeeded")
    assert second["task_id"] == first["task_id"]
    assert second["run_id"] == first["run_id"]
    assert conflict.status_code == 422
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len(h.adapter.requests) == 1


async def test_cancel_running_task(harness_factory):
    adapter = FakeAdapter(gate=asyncio.Event())
    async with harness_factory(adapter=adapter) as h:
        created = await h.create()
        await asyncio.wait_for(adapter.started.wait(), 5)
        response = await h.client.post(f"/api/v1/tasks/{created['task_id']}/cancel", headers=AUTH)
        assert response.status_code == 202
        body = await h.wait_status(created["task_id"], "cancelled")
        events = await h.events(created["task_id"])
    assert body["report"] is None
    assert events[-1]["event"] == "task.cancelled"


async def test_cancel_queued_task_while_slot_is_busy(harness_factory):
    adapter = FakeAdapter(gate=asyncio.Event())
    async with harness_factory(adapter=adapter, MAX_CONCURRENT_RUNS=1) as h:
        first = await h.create("first")
        await asyncio.wait_for(adapter.started.wait(), 5)
        second = await h.create("second")
        response = await h.client.post(f"/api/v1/tasks/{second['task_id']}/cancel", headers=AUTH)
        assert response.json()["status"] == "cancelled"
        adapter.gate.set()
        await h.wait_status(first["task_id"], "succeeded")
        # Give the cancelled job a chance to (wrongly) run.
        await asyncio.sleep(0.1)
        second_body = await h.wait_status(second["task_id"], "cancelled")
    assert [r.query for r in adapter.requests] == ["first"]
    assert second_body["started_at"] is None


async def test_cancel_finished_task_is_a_no_op(harness_factory):
    async with harness_factory() as h:
        created = await h.create()
        await h.wait_status(created["task_id"], "succeeded")
        response = await h.client.post(f"/api/v1/tasks/{created['task_id']}/cancel", headers=AUTH)
    assert response.json()["status"] == "succeeded"


async def test_research_error_fails_run_with_code(harness_factory):
    """Every sub-question failing is a failed run, not an empty report."""
    async with harness_factory(adapter=FakeAdapter(error=RuntimeError("search provider down"))) as h:
        created = await h.create()
        body = await h.wait_status(created["task_id"], "failed")
        steps = body["steps"]
    assert body["error"]["code"] == "RESEARCH_FAILED"
    assert "search provider down" in body["error"]["message"]
    assert body["report"] is None
    assert [s["status"] for s in steps if s["node"] == "execute_step"] == ["failed"]


async def test_run_timeout_fails_run(harness_factory):
    adapter = FakeAdapter(gate=asyncio.Event())
    async with harness_factory(adapter=adapter, MAX_RUN_SECONDS=0.1) as h:
        created = await h.create()
        body = await h.wait_status(created["task_id"], "failed")
    assert body["error"]["code"] == "TIMEOUT"


async def test_orphaned_runs_are_failed_on_startup(harness_factory):
    async def seed(settings: Settings) -> None:
        engine = create_async_engine(settings.resolved_database_url(), poolclass=NullPool)
        repo = TaskRepository(create_session_factory(engine))
        await repo.create(
            Task(id="tsk_old", user_id="usr_default", query="q", report_type="research_report", report_source="web"),
            AgentRun(id="run_old", task_id="tsk_old", workflow_type="gpt_researcher", status=RunStatus.RUNNING),
        )
        await engine.dispose()

    async with harness_factory(before_start=seed) as h:
        body = (await h.client.get("/api/v1/tasks/tsk_old", headers=AUTH)).json()
        events = await h.events("tsk_old")
    assert body["status"] == "failed"
    assert body["error"]["code"] == "ORPHANED"
    assert events[-1]["event"] == "task.failed"


async def test_shutdown_fails_active_runs(harness_factory):
    adapter = FakeAdapter(gate=asyncio.Event())
    async with harness_factory(adapter=adapter) as h:
        created = await h.create()
        await asyncio.wait_for(adapter.started.wait(), 5)
        repo: TaskRepository = h.app.state.repo
    _, run = await repo.get(created["task_id"], "usr_default")
    assert run.status == "failed"
    assert run.error_code == "SHUTDOWN"


async def test_health_endpoints(harness_factory):
    async with harness_factory() as h:
        live = await h.client.get("/health/live")
        ready = await h.client.get("/health/ready")
    assert live.json() == {"status": "ok"}
    assert ready.status_code == 200
    assert ready.json()["checks"] == {"mysql": "ok", "redis": "ok"}


async def test_workflow_type_is_validated_against_enabled_workflows(harness_factory):
    async with harness_factory(ENABLED_WORKFLOWS="plan_execute") as h:
        disabled = await h.client.post(
            "/api/v1/tasks", json={"query": "q", "workflow_type": "react"}, headers=AUTH
        )
        unknown = await h.client.post(
            "/api/v1/tasks", json={"query": "q", "workflow_type": "reflective"}, headers=AUTH
        )
    assert disabled.status_code == 422
    assert disabled.json()["error"]["code"] == "INVALID_REQUEST"
    assert "not enabled" in disabled.json()["error"]["message"]
    assert unknown.status_code == 422  # rejected by the schema before reaching the router


async def test_workflow_type_takes_part_in_the_idempotency_hash(harness_factory):
    async with harness_factory() as h:
        first = await h.create("compare a and b", workflow_type="plan_execute", **{"Idempotency-Key": "k"})
        conflict = await h.client.post(
            "/api/v1/tasks",
            json={"query": "compare a and b", "workflow_type": "react"},
            headers={**AUTH, "Idempotency-Key": "k"},
        )
        await h.wait_status(first["task_id"], "succeeded")
    assert conflict.status_code == 422
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
