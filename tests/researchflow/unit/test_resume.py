"""Restart recovery: resume from the checkpoint instead of redoing finished work (ADR-013)."""
import asyncio

from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from researchflow.config import Settings
from tests.researchflow.conftest import AUTH, FakeAdapter, FakeLLM

PLAN = {"sub_questions": [{"objective": "first part"}, {"objective": "second part"}]}


class BlockingAdapter(FakeAdapter):
    """Answers `first part` immediately and blocks on `second part` until released."""

    def __init__(self) -> None:
        super().__init__()
        self.questions: list[str] = []
        self.block = asyncio.Event()
        self.blocking = False

    async def research_subquery(self, question, parent_query, emit, *args, **kwargs):
        self.questions.append(question)
        if question == "second part" and self.blocking:
            await self.block.wait()
        return await super().research_subquery(question, parent_query, emit, *args, **kwargs)


async def _mark_running(settings: Settings, run_id: str) -> None:
    """Simulate a killed process: the run row is left in `running`."""
    engine = create_async_engine(settings.resolved_database_url(), poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE agent_runs SET status='running', finished_at=NULL, error_code=NULL WHERE id=:id"),
            {"id": run_id},
        )
    await engine.dispose()


async def test_resume_continues_from_the_checkpointed_plan(harness_factory):
    saver = InMemorySaver()

    first = BlockingAdapter()
    first.blocking = True
    async with harness_factory(adapter=first, llm=FakeLLM(responses=[PLAN]), checkpoint_saver=saver) as h:
        created = await h.create("compare two systems")
        while "first part" not in first.questions:
            await asyncio.sleep(0.02)
        settings = h.settings
        task_id, run_id = created["task_id"], created["run_id"]
    # Leaving the context shut the server down mid-run; pretend the process was killed.
    await _mark_running(settings, run_id)

    second = BlockingAdapter()  # not blocking this time
    # An auto-answering LLM would plan a single sub-question, so seeing both parts
    # proves the plan came from the checkpoint rather than from a fresh planner run.
    async with harness_factory(adapter=second, llm=FakeLLM(responses=[]), checkpoint_saver=saver) as h2:
        body = await h2.wait_status(task_id, "succeeded", timeout=10)
        events = await h2.events(task_id)
        steps = await h2.app.state.repo.list_steps(run_id)

    assert "second part" in second.questions  # the unfinished sub-question was picked up
    assert "planner" not in [s.node_name for s in steps if s.attempt > 1]  # planning was not redone
    assert "first part" in body["report"]["content"] and "second part" in body["report"]["content"]
    assert "task.resumed" in [e["event"] for e in events]
    # A sub-question interrupted inside an unfinished superstep may be re-executed
    # (at-least-once, hence read-only idempotent tools); a finished one is restored
    # from the checkpoint. Both outcomes are correct, so only the bound is asserted.
    assert second.questions.count("first part") <= 1


async def test_resume_is_capped_and_then_fails_as_orphaned(harness_factory):
    saver = InMemorySaver()
    adapter = BlockingAdapter()
    adapter.blocking = True
    async with harness_factory(adapter=adapter, llm=FakeLLM(responses=[PLAN]), checkpoint_saver=saver, MAX_RESUMES=0) as h:
        created = await h.create("compare two systems")
        while "first part" not in adapter.questions:
            await asyncio.sleep(0.02)
        settings, task_id, run_id = h.settings, created["task_id"], created["run_id"]
    await _mark_running(settings, run_id)

    async with harness_factory(adapter=BlockingAdapter(), checkpoint_saver=saver, MAX_RESUMES=0) as h2:
        body = (await h2.client.get(f"/api/v1/tasks/{task_id}", headers=AUTH)).json()

    assert body["status"] == "failed"
    assert body["error"]["code"] == "ORPHANED"


async def test_resume_disabled_fails_the_run(harness_factory):
    saver = InMemorySaver()
    adapter = BlockingAdapter()
    adapter.blocking = True
    async with harness_factory(adapter=adapter, llm=FakeLLM(responses=[PLAN]), checkpoint_saver=saver) as h:
        created = await h.create("compare two systems")
        while "first part" not in adapter.questions:
            await asyncio.sleep(0.02)
        settings, task_id = h.settings, created["task_id"]
    await _mark_running(settings, created["run_id"])

    async with harness_factory(adapter=BlockingAdapter(), checkpoint_saver=saver, RESUME_ORPHAN_RUNS=False) as h2:
        body = (await h2.client.get(f"/api/v1/tasks/{task_id}", headers=AUTH)).json()

    assert body["status"] == "failed"
    assert body["error"]["code"] == "ORPHANED"
