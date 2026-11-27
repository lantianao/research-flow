"""Skill layer units: manifests, registry allow-list, policy, limits, routing, execution.

Everything here runs offline against fakes. The GitHub MCP server really does
expose write tools next to the read-only ones, so the allow-list tests use the
real tool names it returns.
"""
import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import ConnectionError as RedisConnectionError

from researchflow.skills.executor import SkillExecutor, _normalize, _root_cause
from researchflow.skills.manifest import ManifestError, load_manifests, parse_manifest
from researchflow.skills.mcp_client import MCPToolProvider
from researchflow.skills.policy import SkillPolicy
from researchflow.skills.registry import SkillRegistry
from researchflow.skills.router import SkillRouter, select_mcp_tools
from tests.researchflow.conftest import FakeLLM, FakeToolBox, make_settings
from tests.researchflow.unit.fakes_skills import FakeMCPProvider, FakeMCPTool

# Names the real server returns; the write ones must never become callable.
GITHUB_READ_TOOLS = ["search_repositories", "get_file_contents", "list_commits"]
GITHUB_WRITE_TOOLS = ["delete_file", "create_or_update_file", "merge_pull_request", "issue_write", "push_files"]
ALL_GITHUB_TOOLS = GITHUB_READ_TOOLS + GITHUB_WRITE_TOOLS

VALID_MCP = {
    "name": "demo_mcp",
    "version": "1.0.0",
    "description": "demo",
    "provider": "mcp",
    "server": "github",
    "tools": [],
    "allowed_tools": ["search_repositories"],
    "permissions": {"data_access": "public", "side_effect": "read_only"},
}
VALID_BUILTIN = {
    "name": "demo_builtin",
    "version": "1.0.0",
    "description": "demo",
    "provider": "builtin",
    "tools": ["web_search"],
    "permissions": {"data_access": "public", "side_effect": "read_only"},
}


def registry_with_github(discovered: list[str] | None = None, **flags) -> SkillRegistry:
    """The shipped manifests plus whatever the fake server claims to offer."""
    registry = SkillRegistry(**flags)
    registry.set_mcp_tools("github_research", discovered if discovered is not None else ALL_GITHUB_TOOLS)
    return registry


# --------------------------------------------------------------------------- manifests


def test_shipped_manifests_load_with_derived_risk_levels():
    manifests = {manifest.name: manifest for manifest in load_manifests()}
    assert set(manifests) == {"web_research", "local_knowledge", "github_research"}
    assert manifests["web_research"].risk_level == "safe"
    # Reads the user's own documents: public/read_only would understate it.
    assert manifests["local_knowledge"].risk_level == "read_only_sensitive"
    github = manifests["github_research"]
    assert github.provider == "mcp" and github.server == "github"
    assert github.tools == ()  # discovered at runtime
    assert len(github.allowed_tools) == 15
    assert not set(github.allowed_tools) & set(GITHUB_WRITE_TOOLS)


@pytest.mark.parametrize(
    "mutate, message",
    [
        ({"name": None}, "missing required field 'name'"),
        ({"version": "1.0"}, "must look like 1.0.0"),
        ({"version": "one.two.three"}, "must look like 1.0.0"),
        ({"provider": "shell"}, "unknown provider"),
        ({"permissions": {"data_access": "secret", "side_effect": "read_only"}}, "data_access"),
        ({"permissions": {"data_access": "public", "side_effect": "launch"}}, "side_effect"),
        ({"server": None}, "must name its server"),
        ({"allowed_tools": []}, "must allow-list the tools it may call"),
    ],
)
def test_invalid_manifest_is_rejected(mutate: dict, message: str):
    raw = {**VALID_MCP, **mutate}
    with pytest.raises(ManifestError, match=message):
        parse_manifest(raw)


def test_builtin_manifest_rules():
    assert parse_manifest(VALID_BUILTIN).tools == ("web_search",)
    with pytest.raises(ManifestError, match="must list its tools"):
        parse_manifest({**VALID_BUILTIN, "tools": []})
    # `allowed_tools` filters runtime discovery; a builtin skill has nothing to filter.
    with pytest.raises(ManifestError, match="is for mcp skills"):
        parse_manifest({**VALID_BUILTIN, "allowed_tools": ["web_search"]})


def test_one_bad_manifest_does_not_hide_the_others(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    (tmp_path / "good.yaml").write_text(
        "name: good\nversion: 1.0.0\ndescription: d\nprovider: builtin\ntools: [web_search]\n"
        "permissions:\n  data_access: public\n  side_effect: read_only\n",
        encoding="utf-8",
    )
    (tmp_path / "broken.yaml").write_text("name: broken\nversion: nope\n", encoding="utf-8")
    (tmp_path / "unparseable.yaml").write_text("name: [unclosed\n", encoding="utf-8")

    loaded = load_manifests(tmp_path)

    assert [manifest.name for manifest in loaded] == ["good"]
    assert "skipping invalid skill manifest" in caplog.text


# --------------------------------------------------------------------------- registry / allow-list


def test_discovery_is_filtered_to_the_manifest_allow_list():
    registry = registry_with_github()
    exposed = registry.tools_of(registry.get("github_research"))

    assert set(exposed) == set(GITHUB_READ_TOOLS)
    for tool in GITHUB_WRITE_TOOLS:
        assert registry.skill_of_tool(tool) is None, f"{tool} must stay unreachable"


def test_allow_list_applies_to_the_constructor_too():
    registry = SkillRegistry(mcp_tools={"github_research": ALL_GITHUB_TOOLS})
    assert set(registry.tools_of(registry.get("github_research"))) == set(GITHUB_READ_TOOLS)


def test_tools_for_an_unknown_skill_are_discarded(caplog: pytest.LogCaptureFixture):
    registry = SkillRegistry()
    registry.set_mcp_tools("not_a_skill", ["whatever"])
    assert registry.skill_of_tool("whatever") is None
    assert "unknown skill" in caplog.text


def test_enable_state():
    registry = registry_with_github()
    assert registry.is_enabled("github_research")

    registry.set_disabled({"github_research"})
    assert not registry.is_enabled("github_research")
    assert "github_research" not in {manifest.name for manifest in registry.enabled()}

    # A server that produced no usable tool leaves the skill unusable.
    fresh = registry_with_github(discovered=GITHUB_WRITE_TOOLS)
    assert not fresh.is_enabled("github_research")
    assert fresh.is_enabled("web_research")


def test_reverse_lookup_and_description():
    registry = registry_with_github()
    assert registry.skill_of_tool("web_search").name == "web_research"
    assert registry.skill_of_tool("local_search").name == "local_knowledge"
    assert registry.skill_of_tool("search_repositories").name == "github_research"
    assert registry.skill_of_tool("rm -rf") is None

    described = {entry["name"]: entry for entry in registry.describe()}
    github = described["github_research"]
    assert github["enabled"] is True
    assert github["risk_level"] == "safe"
    assert set(github["tools"]) == set(GITHUB_READ_TOOLS)
    assert "delete_file" not in github["allowed_tools"]


# --------------------------------------------------------------------------- policy


def policy_for(registry: SkillRegistry, redis=None, **settings_overrides) -> SkillPolicy:
    settings = make_settings(Path("."), **settings_overrides)
    return SkillPolicy(registry, settings, redis)


def test_allowed_call():
    policy = policy_for(registry_with_github())
    manifest, decision = policy.decide("search_repositories", ("github_research",))
    assert decision.allowed and manifest.name == "github_research"


@pytest.mark.parametrize("tool", GITHUB_WRITE_TOOLS)
def test_write_tools_are_refused_as_unknown(tool: str):
    """They exist on the server but never enter the registry, so the guard cannot
    be talked into running them."""
    policy = policy_for(registry_with_github())
    manifest, decision = policy.decide(tool, ("github_research",))
    assert not decision.allowed
    assert decision.error_code == "UNKNOWN_TOOL" and manifest is None


def test_disabled_skill_is_refused():
    registry = registry_with_github(disabled={"web_research"})
    _, decision = policy_for(registry).decide("web_search", ("web_research",))
    assert decision.error_code == "SKILL_DISABLED"


def test_a_write_skill_is_refused_by_risk_level():
    """Belt and braces: even if a manifest declared a write skill, policy stops it."""
    writable = replace(SkillRegistry().get("web_research"), name="writer", side_effect="write", tools=("web_search",))
    registry = SkillRegistry([writable])
    assert writable.risk_level == "write"
    _, decision = policy_for(registry).decide("web_search", ("writer",))
    assert decision.error_code == "FORBIDDEN_SKILL"


def test_server_outside_the_allowlist_is_refused():
    registry = registry_with_github()
    _, decision = policy_for(registry, MCP_ALLOWED_SERVERS="gitlab").decide(
        "search_repositories", ("github_research",)
    )
    assert decision.error_code == "SERVER_NOT_ALLOWED"


def test_tool_of_a_skill_stage_one_did_not_pick_is_refused():
    policy = policy_for(registry_with_github())
    _, decision = policy.decide("search_repositories", ("web_research",))
    assert decision.error_code == "SKILL_NOT_SELECTED"
    # No selection at all (non-ReAct callers) keeps the old behaviour.
    assert policy.decide("search_repositories", ())[1].allowed


async def test_rate_limit_counts_per_skill_and_minute():
    registry = SkillRegistry([replace(SkillRegistry().get("web_research"), rate_limit_per_minute=2)])
    policy = policy_for(registry, redis=FakeAsyncRedis(decode_responses=True))
    manifest = registry.get("web_research")

    assert (await policy.check_rate_limit(manifest, 100)).allowed
    assert (await policy.check_rate_limit(manifest, 100)).allowed
    third = await policy.check_rate_limit(manifest, 100)
    assert not third.allowed and third.error_code == "RATE_LIMITED"
    # A new minute is a new window.
    assert (await policy.check_rate_limit(manifest, 101)).allowed


async def test_rate_limit_degrades_open():
    class BrokenRedis(FakeAsyncRedis):
        async def incr(self, *args, **kwargs):
            raise RedisConnectionError("redis down")

    manifest = SkillRegistry().get("web_research")
    assert (await policy_for(SkillRegistry(), redis=BrokenRedis()).check_rate_limit(manifest, 1)).allowed
    assert (await policy_for(SkillRegistry()).check_rate_limit(manifest, 1)).allowed  # no redis at all


# --------------------------------------------------------------------------- stage one: skills


def router_for(registry: SkillRegistry, llm: FakeLLM | None = None, **settings_overrides) -> SkillRouter:
    return SkillRouter(registry, make_settings(Path("."), **settings_overrides), llm or FakeLLM(auto=False))


@pytest.mark.parametrize(
    "query, expected",
    [
        ("which repo implements this?", "github_research"),
        ("look at the commits in the gpt-researcher repository", "github_research"),
        ("这个功能在哪个仓库里实现的", "github_research"),
        ("帮我查一下源码的提交记录", "github_research"),
        ("summarise my documents on caching", "local_knowledge"),
        ("根据我的文档总结一下缓存设计", "local_knowledge"),
        ("在知识库里找一下本地文档", "local_knowledge"),
    ],
)
async def test_rules_decide_without_calling_the_model(query: str, expected: str):
    llm = FakeLLM(auto=False)
    selection = await router_for(registry_with_github(), llm).select(query)
    assert expected in selection.skills
    assert selection.reason.startswith("rule:")
    assert llm.calls == []


async def test_local_source_forces_the_knowledge_base():
    selection = await router_for(registry_with_github()).select("anything at all", sources=("local",))
    assert "local_knowledge" in selection.skills


async def test_classifier_decides_what_rules_cannot():
    llm = FakeLLM(responses=[{"skills": ["github_research"], "reason": "code question"}], auto=False)
    selection = await router_for(registry_with_github(), llm).select("how is retrieval augmented generation built")
    assert selection.skills == ("github_research",)
    assert selection.reason == "code question"
    assert len(llm.calls) == 1


@pytest.mark.parametrize("payload", [None, {"skills": []}, {"skills": ["made_up"]}, {}])
async def test_classifier_failures_fall_back_to_the_default_skill(payload):
    llm = FakeLLM(responses=[payload], auto=False)
    selection = await router_for(registry_with_github(), llm).select("a question with no rule hit")
    assert selection.skills == ("web_research",)


async def test_selection_is_capped_and_deduplicated():
    llm = FakeLLM(
        responses=[{"skills": ["web_research", "local_knowledge", "web_research", "github_research"]}], auto=False
    )
    selection = await router_for(registry_with_github(), llm, MAX_SKILLS=2).select("no rule hit here")
    assert selection.skills == ("web_research", "local_knowledge")


async def test_a_rule_hit_on_an_unavailable_skill_does_not_select_it():
    """MCP down: github_research has no tools, so the rule cannot resurrect it."""
    registry = registry_with_github(discovered=[])
    llm = FakeLLM(responses=[None], auto=False)
    selection = await router_for(registry, llm).select("which repo implements this?")
    assert selection.skills == ("web_research",)


async def test_no_skills_at_all():
    registry = registry_with_github(disabled={"web_research", "local_knowledge", "github_research"})
    assert (await router_for(registry).select("anything")).skills == ()


# --------------------------------------------------------------------------- stage two: tools


async def test_stage_two_skips_the_selector_when_the_set_is_small(monkeypatch: pytest.MonkeyPatch):
    def explode(*args, **kwargs):
        raise AssertionError("the upstream selector must not be called")

    monkeypatch.setattr("gpt_researcher.config.config.Config", explode)
    tools = [FakeMCPTool(name=f"t{index}") for index in range(3)]
    assert await select_mcp_tools("query", tools, 3) == tools


async def test_stage_two_falls_back_to_the_first_tools_when_the_selector_fails(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "gpt_researcher.mcp.tool_selector.MCPToolSelector",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("no LLM configured")),
    )
    tools = [FakeMCPTool(name=f"t{index}") for index in range(5)]
    assert await select_mcp_tools("query", tools, 2) == tools[:2]


# --------------------------------------------------------------------------- executor


def executor_for(registry: SkillRegistry, mcp: FakeMCPProvider | None = None, tools: FakeToolBox | None = None, **overrides):
    settings = make_settings(Path("."), **overrides)
    return SkillExecutor(
        registry=registry,
        policy=SkillPolicy(registry, settings, None),
        settings=settings,
        tools=tools or FakeToolBox(),
        mcp=mcp,
    )


async def test_builtin_tool_runs_and_reports_its_skill():
    tools = FakeToolBox()
    outcome, skill = await executor_for(registry_with_github(), tools=tools).execute(
        "web_search", {"query": "qdrant"}, ("web_research",)
    )
    assert outcome.status == "succeeded" and skill == "web_research"
    assert tools.calls == [("web_search", "qdrant")]


@pytest.mark.parametrize("arguments", [{}, {"query": "   "}, {"query": 42}, {"url": "https://a.example"}])
async def test_builtin_arguments_are_validated(arguments: dict):
    outcome, skill = await executor_for(registry_with_github()).execute("web_search", arguments, ("web_research",))
    assert outcome.status == "rejected" and outcome.error_code == "INVALID_ARGUMENTS"
    assert skill == "web_research"  # still attributed, so the audit row is useful


async def test_refusals_are_returned_not_raised():
    outcome, skill = await executor_for(registry_with_github()).execute("delete_file", {"path": "x"}, ("github_research",))
    assert outcome.status == "rejected" and outcome.error_code == "UNKNOWN_TOOL" and skill is None


async def test_mcp_result_is_normalized_with_its_sources():
    mcp = FakeMCPProvider.with_tools(
        search_repositories=FakeMCPTool(
            name="search_repositories",
            result=[{"type": "text", "text": '{"html_url":"https://github.com/a/b"}'}],
        )
    )
    outcome, skill = await executor_for(registry_with_github(GITHUB_READ_TOOLS), mcp).execute(
        "search_repositories", {"query": "gpt-researcher"}, ("github_research",)
    )
    assert outcome.status == "succeeded" and skill == "github_research"
    assert "github.com/a/b" in outcome.content
    assert mcp.mcp_tools["search_repositories"].calls == [{"query": "gpt-researcher"}]


async def test_mcp_failure_becomes_an_outcome():
    mcp = FakeMCPProvider.with_tools(
        search_repositories=FakeMCPTool(name="search_repositories", error=RuntimeError("connection reset"))
    )
    outcome, _ = await executor_for(registry_with_github(GITHUB_READ_TOOLS), mcp).execute(
        "search_repositories", {"query": "x"}, ("github_research",)
    )
    assert outcome.status == "failed" and outcome.error_code == "TOOL_FAILED"
    assert "connection reset" in outcome.content


async def test_a_wrapped_failure_is_reported_by_its_root_cause():
    """MCP calls run inside a TaskGroup, so real errors arrive wrapped; the audit
    must show the cause, not "unhandled errors in a TaskGroup"."""
    nested = ExceptionGroup("outer", [ExceptionGroup("inner", [ConnectionError("getaddrinfo failed")])])
    mcp = FakeMCPProvider.with_tools(search_repositories=FakeMCPTool(name="search_repositories", error=nested))
    outcome, _ = await executor_for(registry_with_github(GITHUB_READ_TOOLS), mcp).execute(
        "search_repositories", {"query": "x"}, ("github_research",)
    )
    assert outcome.error_code == "TOOL_FAILED"
    assert outcome.content == "ConnectionError: getaddrinfo failed"


def test_root_cause_leaves_ordinary_exceptions_alone():
    error = RuntimeError("plain")
    assert _root_cause(error) is error
    assert _root_cause(ExceptionGroup("empty-ish", [error])) is error


async def test_a_slow_mcp_tool_times_out_instead_of_hanging():
    registry = SkillRegistry([replace(SkillRegistry().get("github_research"), timeout_seconds=0)])
    registry.set_mcp_tools("github_research", GITHUB_READ_TOOLS)
    mcp = FakeMCPProvider.with_tools(
        search_repositories=FakeMCPTool(name="search_repositories", delay=5)
    )
    outcome, _ = await executor_for(registry, mcp).execute("search_repositories", {"query": "x"}, ("github_research",))
    assert outcome.status == "failed" and outcome.error_code == "TIMEOUT"


async def test_mcp_without_a_provider_degrades():
    outcome, _ = await executor_for(registry_with_github(GITHUB_READ_TOOLS), mcp=None).execute(
        "search_repositories", {"query": "x"}, ("github_research",)
    )
    assert outcome.status == "rejected" and outcome.error_code == "MCP_UNAVAILABLE"


def test_normalize_handles_whatever_mcp_returns():
    assert _normalize("t", None).error_code == "EMPTY_RESULT"
    assert _normalize("t", "plain text").content == "plain text"
    nested = _normalize("t", {"items": [{"url": "https://a.example"}, {"url": "not a url"}]})
    assert nested.source_urls == ["https://a.example"]
    assert _normalize("t", "x" * 10_000).content.endswith("x") and len(_normalize("t", "x" * 10_000).content) == 4000


async def test_prompt_catalog_lists_only_selected_and_allow_listed_tools():
    mcp = FakeMCPProvider.with_tools(*ALL_GITHUB_TOOLS)
    executor = executor_for(registry_with_github(), mcp, MCP_MAX_TOOLS=10)

    builtin_only = await executor.tool_catalog(("web_research",), "anything")
    assert "web_search" in builtin_only and "fetch_page" in builtin_only
    assert "local_search" not in builtin_only and "search_repositories" not in builtin_only

    with_github = await executor.tool_catalog(("web_research", "github_research"), "anything")
    assert "search_repositories" in with_github
    for tool in GITHUB_WRITE_TOOLS:
        assert tool not in with_github, f"{tool} must never reach the prompt"


async def test_prompt_catalog_skips_skills_that_are_not_usable():
    executor = executor_for(registry_with_github(discovered=[]), FakeMCPProvider())
    assert await executor.tool_catalog(("github_research",), "anything") == ""


async def test_concurrent_calls_do_not_interfere():
    """The executor holds no per-call state; a run fans tools out in parallel."""
    mcp = FakeMCPProvider.with_tools(*GITHUB_READ_TOOLS)
    executor = executor_for(registry_with_github(GITHUB_READ_TOOLS), mcp)
    outcomes = await asyncio.gather(
        *(executor.execute(tool, {"query": tool}, ("github_research",)) for tool in GITHUB_READ_TOOLS)
    )
    assert [skill for _, skill in outcomes] == ["github_research"] * 3
    assert all(outcome.status == "succeeded" for outcome, _ in outcomes)


# --------------------------------------------------------------------------- MCP boundary


class FakeManager:
    """Stands in for the upstream MCPClientManager."""

    def __init__(self, tools: list | None = None, error: Exception | None = None) -> None:
        self._tools = tools or []
        self._error = error
        self.discoveries = 0
        self.closed = False

    async def get_all_tools(self) -> list:
        self.discoveries += 1
        if self._error is not None:
            raise self._error
        return self._tools

    async def close_client(self) -> None:
        self.closed = True


def provider_for(manager, **overrides) -> MCPToolProvider:
    return MCPToolProvider(make_settings(Path("."), **overrides), manager=manager)


async def test_discovery_happens_once_per_process():
    manager = FakeManager([FakeMCPTool(name="search_repositories"), FakeMCPTool(name="delete_file")])
    provider = provider_for(manager)

    assert await provider.tool_names() == ["delete_file", "search_repositories"]
    assert (await provider.get("search_repositories")).name == "search_repositories"
    assert manager.discoveries == 1, "the tool list is cached; discovery is a network round trip"

    await provider.aclose()
    assert manager.closed


async def test_discovery_failure_leaves_the_provider_empty(caplog: pytest.LogCaptureFixture):
    manager = FakeManager(error=RuntimeError("401 Unauthorized"))
    provider = provider_for(manager)

    assert await provider.tools() == {}
    assert await provider.get("search_repositories") is None
    assert "MCP tool discovery failed" in caplog.text


async def test_mcp_can_be_switched_off():
    manager = FakeManager([FakeMCPTool(name="search_repositories")])
    assert await provider_for(manager, MCP_ENABLED=False).tools() == {}
    assert manager.discoveries == 0, "a disabled client must not reach the network"


async def test_tools_without_a_name_are_ignored():
    """Defensive: a malformed tool must not become an unnamed registry entry."""
    nameless = FakeMCPTool(name="")
    provider = provider_for(FakeManager([nameless, FakeMCPTool(name="search_repositories")]))
    assert await provider.tool_names() == ["search_repositories"]


async def test_requesting_both_sources_keeps_both_skills():
    """sources=["web","local"] used to return local_knowledge alone, so the agent
    had no way to search and reports came back with no citations."""
    selection = await router_for(registry_with_github()).select("a question with no rule hit", sources=("web", "local"))
    assert set(selection.skills) == {"local_knowledge", "web_research"}


async def test_a_rule_hit_still_leaves_room_for_the_web():
    selection = await router_for(registry_with_github()).select("which repository implements this?", sources=("web",))
    assert selection.skills == ("github_research", "web_research")


async def test_the_web_source_alone_does_not_bypass_the_classifier():
    """Otherwise the classifier would be dead code: "web" is the default source."""
    llm = FakeLLM(responses=[{"skills": ["web_research"], "reason": "general"}], auto=False)
    selection = await router_for(registry_with_github(), llm).select("a question with no rule hit", sources=("web",))
    assert selection.reason == "general" and len(llm.calls) == 1
