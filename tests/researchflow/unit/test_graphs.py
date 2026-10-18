"""Graph behaviour: bounded loops, guarded tools, parallel steps, audit records."""
import asyncio

from researchflow.adapters.tools import ToolOutcome
from tests.researchflow.conftest import AUTH, FakeAdapter, FakeLLM, FakeToolBox

REACT = "react"


async def test_react_answers_after_using_a_tool(harness_factory):
    llm = FakeLLM(
        responses=[
            {"action": "tool", "tool": "web_search", "arguments": {"query": "redis streams"}, "thought": "look it up"},
            {"action": "final", "answer": "# Streams\n\nAn append-only log [1].", "sources": ["https://a.example"]},
        ]
    )
    tools = FakeToolBox()
    async with harness_factory(llm=llm, tools=tools) as h:
        created = await h.create("What is a Redis Stream?", workflow_type=REACT)
        body = await h.wait_status(created["task_id"], "succeeded")

    assert body["workflow_type"] == "react"
    assert body["report"]["content"].startswith("# Streams")
    assert tools.calls == [("web_search", "redis streams")]
    assert [s["node"] for s in body["steps"]] == ["agent", "execute_tool", "agent", "finalize"]


async def test_react_stops_at_max_iterations_with_a_partial_answer(harness_factory):
    """A model that never finishes must not loop forever."""
    always_search = {"action": "tool", "tool": "web_search", "arguments": {"query": "again"}}
    llm = FakeLLM(responses=[dict(always_search) for _ in range(20)], auto=False)
    tools = FakeToolBox()
    async with harness_factory(llm=llm, tools=tools, MAX_REACT_ITERATIONS=3) as h:
        created = await h.create("What is a Redis Stream?", workflow_type=REACT)
        body = await h.wait_status(created["task_id"], "succeeded")

    assert len(tools.calls) == 3
    assert "Partial result" in body["report"]["content"]
    assert body["report"]["content"].count("web_search") == 3


async def test_react_stops_when_the_tool_budget_is_spent(harness_factory):
    llm = FakeLLM(responses=[{"action": "tool", "tool": "web_search", "arguments": {"query": "x"}} for _ in range(10)], auto=False)
    tools = FakeToolBox()
    async with harness_factory(llm=llm, tools=tools, MAX_TOOL_CALLS=2, MAX_REACT_ITERATIONS=9) as h:
        created = await h.create("What is a Redis Stream?", workflow_type=REACT)
        await h.wait_status(created["task_id"], "succeeded")

    assert len(tools.calls) == 2


async def test_tool_guard_rejects_unknown_tools_and_bad_arguments(harness_factory):
    llm = FakeLLM(
        responses=[
            {"action": "tool", "tool": "run_shell", "arguments": {"cmd": "rm -rf /"}},
            {"action": "tool", "tool": "fetch_page", "arguments": {"url": ""}},
            {"action": "final", "answer": "# Done", "sources": []},
        ]
    )
    tools = FakeToolBox()
    async with harness_factory(llm=llm, tools=tools) as h:
        created = await h.create("What is a Redis Stream?", workflow_type=REACT)
        await h.wait_status(created["task_id"], "succeeded")
        calls = await h.app.state.repo.list_tool_calls(created["run_id"])

    assert tools.calls == []  # neither call reached a real tool
    assert [(c.tool, c.status, c.error_code) for c in calls] == [
        ("run_shell", "rejected", "UNKNOWN_TOOL"),
        ("fetch_page", "rejected", "INVALID_ARGUMENTS"),
    ]


async def test_unsafe_url_is_rejected_by_the_tool_and_recorded(harness_factory):
    """The upstream SSRF guard's verdict is surfaced as a rejected tool call."""
    llm = FakeLLM(
        responses=[
            {"action": "tool", "tool": "fetch_page", "arguments": {"url": "http://127.0.0.1:8000/admin"}},
            {"action": "final", "answer": "# Done", "sources": []},
        ]
    )
    tools = FakeToolBox(page_result=ToolOutcome(status="rejected", content="loopback blocked", error_code="UNSAFE_URL"))
    async with harness_factory(llm=llm, tools=tools) as h:
        created = await h.create("What is a Redis Stream?", workflow_type=REACT)
        await h.wait_status(created["task_id"], "succeeded")
        calls = await h.app.state.repo.list_tool_calls(created["run_id"])

    assert [(c.tool, c.status, c.error_code) for c in calls] == [("fetch_page", "rejected", "UNSAFE_URL")]


async def test_plan_execute_runs_sub_questions_in_parallel_within_the_cap(harness_factory):
    """Three sub-questions, cap of 2: the reducers must merge concurrent writes cleanly."""
    llm = FakeLLM(
        responses=[
            {
                "sub_questions": [
                    {"objective": "architecture"},
                    {"objective": "performance"},
                    {"objective": "ecosystem"},
                ]
            }
        ]
    )
    adapter = ConcurrencyProbe()
    async with harness_factory(adapter=adapter, llm=llm, MAX_PARALLEL_STEPS=2, MAX_PLAN_STEPS=3) as h:
        created = await h.create("compare two systems")
        body = await h.wait_status(created["task_id"], "succeeded")

    assert adapter.max_concurrent == 2
    assert sorted(adapter.questions) == ["architecture", "ecosystem", "performance"]
    content = body["report"]["content"]
    assert all(f"## {q}" in content for q in ("architecture", "performance", "ecosystem"))
    assert body["report"]["source_urls"] == ["https://a.example", "https://b.example"]
    assert [s["node"] for s in body["steps"]].count("execute_step") == 3


async def test_plan_execute_replans_once_when_every_step_fails(harness_factory):
    llm = FakeLLM(
        responses=[
            {"sub_questions": [{"objective": "first attempt"}]},
            {"sub_questions": [{"objective": "second attempt"}]},  # replanner
        ]
    )
    adapter = FailFirstAdapter(fail_objectives={"first attempt"})
    async with harness_factory(adapter=adapter, llm=llm) as h:
        created = await h.create("compare two systems")
        body = await h.wait_status(created["task_id"], "succeeded")
        steps = [s for s in body["steps"] if s["node"] in ("execute_step", "replanner")]

    assert [s["node"] for s in steps] == ["execute_step", "replanner", "execute_step"]
    assert "second attempt" in body["report"]["content"]


async def test_planner_failure_degrades_to_a_single_step(harness_factory):
    llm = FakeLLM(responses=[None], auto=False)  # classifier and planner both unavailable
    adapter = FakeAdapter()
    async with harness_factory(adapter=adapter, llm=llm) as h:
        created = await h.create("compare two systems")
        body = await h.wait_status(created["task_id"], "succeeded")

    assert [r.query for r in adapter.requests] == ["compare two systems"]
    assert body["workflow_type"] == "plan_execute"


class ConcurrencyProbe(FakeAdapter):
    """Records how many sub-questions run at the same time."""

    def __init__(self) -> None:
        super().__init__()
        self.questions: list[str] = []
        self.active = 0
        self.max_concurrent = 0

    async def research_subquery(self, question, parent_query, emit, *args, **kwargs):
        self.questions.append(question)
        self.active += 1
        self.max_concurrent = max(self.max_concurrent, self.active)
        try:
            await asyncio.sleep(0.05)
            return await super().research_subquery(question, parent_query, emit, *args, **kwargs)
        finally:
            self.active -= 1


class FailFirstAdapter(FakeAdapter):
    def __init__(self, fail_objectives: set[str]) -> None:
        super().__init__()
        self._fail = fail_objectives

    async def research_subquery(self, question, parent_query, emit, *args, **kwargs):
        if question in self._fail:
            raise RuntimeError(f"no sources for {question}")
        return await super().research_subquery(question, parent_query, emit, *args, **kwargs)


async def test_cost_includes_every_sub_question(harness_factory):
    """Each sub-question's upstream cost must be summed, not dropped."""
    llm = FakeLLM(responses=[{"sub_questions": [{"objective": "a"}, {"objective": "b"}]}])
    async with harness_factory(llm=llm) as h:
        created = await h.create("compare a and b")
        body = await h.wait_status(created["task_id"], "succeeded")

    # FakeAdapter reports 0.01 per sub-question
    assert body["cost_usd"] >= 0.02
