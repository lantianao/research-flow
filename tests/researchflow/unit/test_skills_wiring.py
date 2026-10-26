"""The skill layer wired into a running app: ReAct, audit, events, API, secrets.

These go through the real graph, repository and SSE stream; only the MCP server,
the LLM and the web tools are fakes.
"""
import pytest
from fakeredis import FakeAsyncRedis

from researchflow.skills.mcp_client import GITHUB_TOKEN_ENV
from researchflow.skills.stack import SkillStack
from tests.researchflow.conftest import AUTH, FakeLLM, FakeToolBox, make_settings
from tests.researchflow.unit.fakes_skills import FakeMCPProvider, FakeMCPTool

REACT = "react"
READ_TOOL = "search_repositories"
WRITE_TOOL = "delete_file"


def skill_stack(tmp_path, *, mcp_tools: dict | None = None, **overrides) -> SkillStack:
    """A real registry, policy and executor over a fake MCP server."""
    settings = make_settings(tmp_path, **overrides)
    provider = FakeMCPProvider(mcp_tools=mcp_tools if mcp_tools is not None else {})
    return SkillStack(settings, redis=FakeAsyncRedis(decode_responses=True), mcp=provider)


def github_tools(result="[]") -> dict[str, FakeMCPTool]:
    return {
        READ_TOOL: FakeMCPTool(name=READ_TOOL, description="Search repositories", result=result),
        WRITE_TOOL: FakeMCPTool(name=WRITE_TOOL, description="Delete a file", result="deleted"),
    }


# --------------------------------------------------------------------------- API


async def test_skills_endpoint_lists_the_registry(harness_factory, tmp_path):
    async with harness_factory(skills=skill_stack(tmp_path, mcp_tools=github_tools())) as h:
        response = await h.client.get("/api/v1/skills", headers=AUTH)

    assert response.status_code == 200
    skills = {entry["name"]: entry for entry in response.json()["skills"]}
    assert set(skills) == {"web_research", "local_knowledge", "github_research"}
    assert skills["web_research"]["tools"] == ["web_search", "fetch_page"]
    assert skills["local_knowledge"]["risk_level"] == "read_only_sensitive"

    github = skills["github_research"]
    assert github["enabled"] is True
    assert github["tools"] == [READ_TOOL], "only allow-listed tools are exposed"
    assert WRITE_TOOL not in github["allowed_tools"]


async def test_skills_endpoint_requires_authentication(harness_factory, tmp_path):
    async with harness_factory(skills=skill_stack(tmp_path)) as h:
        assert (await h.client.get("/api/v1/skills")).status_code == 401


async def test_manifests_are_persisted_and_the_database_can_disable_a_skill(harness_factory, tmp_path):
    """An operator flips `skills.enabled`; the next start honours it but still
    refreshes the manifest from disk."""
    from sqlalchemy import select, update

    from researchflow.persistence.models import Skill

    stack = skill_stack(tmp_path, mcp_tools=github_tools())
    async with harness_factory(skills=stack) as h:
        sessions = h.app.state.repo._sessions
        async with sessions.begin() as session:
            rows = {row.name: row for row in (await session.execute(select(Skill))).scalars()}
            assert set(rows) == {"web_research", "local_knowledge", "github_research"}
            assert rows["github_research"].manifest["provider"] == "mcp"
            await session.execute(update(Skill).where(Skill.name == "local_knowledge").values(enabled=False))

        # A second stack over the same database picks the flag up.
        restarted = SkillStack(h.settings, mcp=FakeMCPProvider(mcp_tools=github_tools()))
        await restarted.sync_to_db(sessions)
        await restarted.discover()

    assert not restarted.registry.is_enabled("local_knowledge")
    assert restarted.registry.is_enabled("web_research")
    described = {entry["name"]: entry for entry in restarted.registry.describe()}
    assert described["local_knowledge"]["enabled"] is False


# --------------------------------------------------------------------------- ReAct


async def test_react_selects_skills_and_audits_the_owning_skill(harness_factory, tmp_path):
    llm = FakeLLM(
        responses=[
            {"skills": ["web_research"], "reason": "general question"},
            {"action": "tool", "tool": "web_search", "arguments": {"query": "redis streams"}},
            {"action": "final", "answer": "# Streams\n\nA log [1].", "sources": ["https://a.example"]},
        ]
    )
    tools = FakeToolBox()
    async with harness_factory(llm=llm, tools=tools, skills=skill_stack(tmp_path)) as h:
        created = await h.create("What is a Redis Stream?", workflow_type=REACT)
        body = await h.wait_status(created["task_id"], "succeeded")
        calls = await h.app.state.repo.list_tool_calls(created["run_id"])
        events = await h.events(created["task_id"])

    assert body["report"]["content"].startswith("# Streams")
    assert [step["node"] for step in body["steps"]][0] == "select_skills"
    assert [(call.tool, call.skill, call.status) for call in calls] == [("web_search", "web_research", "succeeded")]

    selected = [event["data"]["payload"] for event in events if event["event"] == "skill.selected"]
    assert selected and selected[0]["skills"] == ["web_research"]
    completed = [event["data"]["payload"] for event in events if event["event"] == "tool.completed"]
    assert completed[0]["skill"] == "web_research"


async def test_react_can_use_an_mcp_tool_through_the_guard(harness_factory, tmp_path):
    mcp_tools = github_tools(result=[{"type": "text", "text": '{"html_url":"https://github.com/a/b"}'}])
    llm = FakeLLM(
        responses=[
            {"action": "tool", "tool": READ_TOOL, "arguments": {"query": "gpt-researcher"}},
            {"action": "final", "answer": "# Repo\n\nFound it [1].", "sources": ["https://github.com/a/b"]},
        ]
    )
    async with harness_factory(llm=llm, skills=skill_stack(tmp_path, mcp_tools=mcp_tools)) as h:
        # "repository" hits the stage-one rule, so no classifier call is consumed.
        created = await h.create("which repository implements this?", workflow_type=REACT)
        body = await h.wait_status(created["task_id"], "succeeded")
        calls = await h.app.state.repo.list_tool_calls(created["run_id"])

    assert body["status"] == "succeeded"
    assert [(call.tool, call.skill, call.status) for call in calls] == [(READ_TOOL, "github_research", "succeeded")]
    assert mcp_tools[READ_TOOL].calls == [{"query": "gpt-researcher"}]


async def test_a_write_tool_is_refused_and_recorded(harness_factory, tmp_path):
    """The model asks for a tool the server really offers; the guard stops it and
    the run still produces an answer."""
    mcp_tools = github_tools()
    llm = FakeLLM(
        responses=[
            {"action": "tool", "tool": WRITE_TOOL, "arguments": {"path": "README.md"}},
            {"action": "final", "answer": "# Done", "sources": []},
        ]
    )
    async with harness_factory(llm=llm, skills=skill_stack(tmp_path, mcp_tools=mcp_tools)) as h:
        created = await h.create("which repository implements this?", workflow_type=REACT)
        body = await h.wait_status(created["task_id"], "succeeded")
        calls = await h.app.state.repo.list_tool_calls(created["run_id"])

    assert body["status"] == "succeeded"
    assert [(call.tool, call.skill, call.status, call.error_code) for call in calls] == [
        (WRITE_TOOL, None, "rejected", "UNKNOWN_TOOL")
    ]
    assert mcp_tools[WRITE_TOOL].calls == [], "the write tool must never be invoked"


async def test_a_tool_outside_the_selected_skills_is_refused(harness_factory, tmp_path):
    llm = FakeLLM(
        responses=[
            {"skills": ["web_research"], "reason": "general question"},
            {"action": "tool", "tool": "local_search", "arguments": {"query": "my notes"}},
            {"action": "final", "answer": "# Done", "sources": []},
        ]
    )
    tools = FakeToolBox()
    async with harness_factory(llm=llm, tools=tools, skills=skill_stack(tmp_path)) as h:
        created = await h.create("What is a Redis Stream?", workflow_type=REACT)
        await h.wait_status(created["task_id"], "succeeded")
        calls = await h.app.state.repo.list_tool_calls(created["run_id"])

    assert [(call.tool, call.skill, call.status, call.error_code) for call in calls] == [
        ("local_search", "local_knowledge", "rejected", "SKILL_NOT_SELECTED")
    ]
    assert tools.calls == []


async def test_the_prompt_only_offers_the_selected_skills_tools(harness_factory, tmp_path):
    """What the guard allows and what the prompt advertises must agree."""
    llm = FakeLLM(
        responses=[
            {"skills": ["web_research"], "reason": "general question"},
            {"action": "final", "answer": "# Done", "sources": []},
        ]
    )
    async with harness_factory(llm=llm, skills=skill_stack(tmp_path, mcp_tools=github_tools())) as h:
        created = await h.create("What is a Redis Stream?", workflow_type=REACT)
        await h.wait_status(created["task_id"], "succeeded")

    agent_prompt = next(system for system, _ in h.llm.calls if system.startswith("You are a research agent"))
    assert "web_search" in agent_prompt and "fetch_page" in agent_prompt
    assert "local_search" not in agent_prompt
    assert READ_TOOL not in agent_prompt and WRITE_TOOL not in agent_prompt


async def test_mcp_outage_leaves_the_other_skills_working(harness_factory, tmp_path):
    """No PAT, no server, no adapters: github_research disappears, nothing else breaks."""
    llm = FakeLLM(
        responses=[
            # The github rule matches but that skill has nothing to offer, so stage one
            # falls through to the classifier.
            {"skills": ["web_research"], "reason": "github is unavailable"},
            {"action": "tool", "tool": "web_search", "arguments": {"query": "fallback"}},
            {"action": "final", "answer": "# Done", "sources": []},
        ]
    )
    tools = FakeToolBox()
    async with harness_factory(llm=llm, tools=tools, skills=skill_stack(tmp_path, mcp_tools={})) as h:
        created = await h.create("which repository implements this?", workflow_type=REACT)
        body = await h.wait_status(created["task_id"], "succeeded")
        skills = {entry["name"]: entry for entry in (await h.client.get("/api/v1/skills", headers=AUTH)).json()["skills"]}

    assert body["status"] == "succeeded"
    assert tools.calls == [("web_search", "fallback")]
    assert skills["github_research"]["enabled"] is False and skills["github_research"]["tools"] == []
    assert skills["web_research"]["enabled"] is True


# --------------------------------------------------------------------------- secrets


async def test_the_github_token_never_leaves_the_mcp_client(harness_factory, tmp_path, monkeypatch: pytest.MonkeyPatch):
    """The PAT must not reach events, audit rows, cache keys or the API."""
    secret = "github_pat_TESTSENTINEL0000000000000000"
    monkeypatch.setenv(GITHUB_TOKEN_ENV, secret)
    mcp_tools = github_tools(result=[{"type": "text", "text": '{"html_url":"https://github.com/a/b"}'}])
    llm = FakeLLM(
        responses=[
            {"action": "tool", "tool": READ_TOOL, "arguments": {"query": "gpt-researcher"}},
            {"action": "final", "answer": "# Repo", "sources": []},
        ]
    )
    async with harness_factory(llm=llm, skills=skill_stack(tmp_path, mcp_tools=mcp_tools)) as h:
        created = await h.create("which repository implements this?", workflow_type=REACT)
        await h.wait_status(created["task_id"], "succeeded")
        calls = await h.app.state.repo.list_tool_calls(created["run_id"])
        events = await h.events(created["task_id"])
        catalog = (await h.client.get("/api/v1/skills", headers=AUTH)).text
        redis_keys = await h.redis.keys("*")
        redis_values = [str(await h.redis.type(key)) for key in redis_keys]

    haystacks = {
        "events": str(events),
        "audit": str([(call.tool, call.skill, call.arguments_hash, call.error_code) for call in calls]),
        "skills api": catalog,
        "redis keys": str(redis_keys) + str(redis_values),
        "llm prompts": str(h.llm.calls),
    }
    for where, text in haystacks.items():
        assert secret not in text, f"the PAT leaked into {where}"


async def test_the_token_is_not_read_when_mcp_is_disabled(monkeypatch: pytest.MonkeyPatch, tmp_path):
    from researchflow.skills.mcp_client import build_server_configs

    monkeypatch.setenv(GITHUB_TOKEN_ENV, "github_pat_TESTSENTINEL0000000000000000")
    assert build_server_configs(make_settings(tmp_path, MCP_ENABLED=False)) == []
    assert build_server_configs(make_settings(tmp_path, MCP_ALLOWED_SERVERS="gitlab")) == []

    monkeypatch.delenv(GITHUB_TOKEN_ENV, raising=False)
    assert build_server_configs(make_settings(tmp_path)) == [], "no token, no server config"
