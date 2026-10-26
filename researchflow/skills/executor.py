"""Skill execution pipeline (DESIGN §11.3).

    Registry -> Policy -> Argument validation -> Rate limit -> Cache -> Execute
             -> Normalize -> (audit happens in RunContext.call_tool)

Returns a `ToolOutcome` for every path, including refusals, so the caller audits
rejections the same way it audits successes.
"""
import asyncio
import json
import logging
import time
from typing import Any

from researchflow.adapters.tools import TOOL_SPECS, ToolBox, ToolOutcome
from researchflow.config import Settings
from researchflow.skills.manifest import SkillManifest
from researchflow.skills.mcp_client import MCPToolProvider
from researchflow.skills.policy import SkillPolicy
from researchflow.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)

MAX_RESULT_CHARS = 4000


class SkillExecutor:
    def __init__(
        self,
        *,
        registry: SkillRegistry,
        policy: SkillPolicy,
        settings: Settings,
        tools: ToolBox,
        mcp: MCPToolProvider | None = None,
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._settings = settings
        self._tools = tools
        self._mcp = mcp

    async def tool_catalog(self, selected_skills: tuple[str, ...], query: str) -> str:
        """Prompt lines for the tools the selected skills expose.

        MCP skills can expose dozens of tools, so stage two narrows them with the
        upstream selector before they reach the prompt.
        """
        from researchflow.orchestration.graphs.react import _builtin_tool_lines  # noqa: PLC0415 - avoids a cycle
        from researchflow.skills.router import select_mcp_tools  # noqa: PLC0415

        lines: list[str] = []
        for name in selected_skills:
            manifest = self._registry.get(name)
            if manifest is None or not self._registry.is_enabled(name):
                continue
            if manifest.provider == "builtin":
                builtin = _builtin_tool_lines(self._registry.tools_of(manifest))
                if builtin:
                    lines.append(builtin)
                continue
            if self._mcp is None:
                continue
            # Registry, not the raw discovery map: only allow-listed tools may be prompted.
            allowed = set(self._registry.tools_of(manifest))
            tools = [tool for name, tool in (await self._mcp.tools()).items() if name in allowed]
            for tool in await select_mcp_tools(query, tools, self._settings.mcp_max_tools):
                description = (getattr(tool, "description", "") or "").strip().splitlines()
                lines.append(f"- {tool.name}(<json arguments>): {description[0] if description else 'MCP tool'}"[:300])
        return "\n".join(lines)

    async def execute(
        self, tool: str, arguments: dict[str, Any], selected_skills: tuple[str, ...] = ()
    ) -> tuple[ToolOutcome, str | None]:
        """Run one tool call. Returns the outcome and the skill that owns the tool."""
        manifest, decision = self._policy.decide(tool, selected_skills)
        skill_name = manifest.name if manifest else None
        if not decision.allowed:
            return ToolOutcome(status="rejected", content=decision.reason, error_code=decision.error_code), skill_name

        invalid = self._validate(manifest, tool, arguments)
        if invalid is not None:
            return invalid, skill_name

        limit = await self._policy.check_rate_limit(manifest, int(time.time() // 60))
        if not limit.allowed:
            return ToolOutcome(status="rejected", content=limit.reason, error_code=limit.error_code), skill_name

        try:
            async with asyncio.timeout(manifest.timeout_seconds):
                outcome = await self._run(manifest, tool, arguments)
        except TimeoutError:
            return (
                ToolOutcome(
                    status="failed", content=f"{tool} exceeded {manifest.timeout_seconds}s", error_code="TIMEOUT"
                ),
                skill_name,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("skill tool raised", extra={"skill": manifest.name, "tool": tool}, exc_info=True)
            cause = _root_cause(exc)
            return (
                ToolOutcome(status="failed", content=f"{type(cause).__name__}: {cause}"[:200], error_code="TOOL_FAILED"),
                skill_name,
            )
        return outcome, skill_name

    def _validate(self, manifest: SkillManifest, tool: str, arguments: dict[str, Any]) -> ToolOutcome | None:
        """Builtin tools have a declared argument; MCP tools must get a JSON object."""
        if manifest.provider == "builtin":
            required = next(iter(TOOL_SPECS[tool]["arguments"]))
            value = arguments.get(required)
            if not isinstance(value, str) or not value.strip():
                return ToolOutcome(
                    status="rejected",
                    content=f"tool {tool} requires a non-empty '{required}'",
                    error_code="INVALID_ARGUMENTS",
                )
            return None
        if not isinstance(arguments, dict):
            return ToolOutcome(status="rejected", content="MCP arguments must be an object", error_code="INVALID_ARGUMENTS")
        return None

    async def _run(self, manifest: SkillManifest, tool: str, arguments: dict[str, Any]) -> ToolOutcome:
        if manifest.provider == "builtin":
            if tool == "web_search":
                return await self._tools.web_search(arguments["query"])
            if tool == "local_search":
                return await self._tools.local_search(arguments["query"])
            return await self._tools.fetch_page(arguments["url"])

        if self._mcp is None:
            return ToolOutcome(status="rejected", content="MCP is not configured", error_code="MCP_UNAVAILABLE")
        mcp_tool = await self._mcp.get(tool)
        if mcp_tool is None:
            return ToolOutcome(status="rejected", content=f"MCP tool '{tool}' is not available", error_code="UNKNOWN_TOOL")
        result = await mcp_tool.ainvoke(arguments)
        return _normalize(tool, result)


def _root_cause(exc: BaseException) -> BaseException:
    """Unwrap ExceptionGroups so the audit records the real failure.

    MCP calls run inside a TaskGroup, so a connection error arrives wrapped and
    `str()` of the group only says "unhandled errors in a TaskGroup (1 sub-exception)".
    Groups can nest, hence the loop.
    """
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def _normalize(tool: str, result: Any) -> ToolOutcome:
    """MCP tools return strings, dicts or lists; flatten to text plus any URLs."""
    if result is None:
        return ToolOutcome(status="failed", content=f"{tool} returned nothing", error_code="EMPTY_RESULT")
    if isinstance(result, str):
        text = result
    else:
        try:
            text = json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(result)
    urls = sorted({value for value in _walk_urls(result)})[:10]
    return ToolOutcome(status="succeeded", content=text[:MAX_RESULT_CHARS], source_urls=urls)


def _walk_urls(value: Any) -> list[str]:
    """Collect http(s) links so citations survive MCP results."""
    if isinstance(value, str):
        return [value] if value.startswith(("http://", "https://")) else []
    if isinstance(value, dict):
        return [url for item in value.values() for url in _walk_urls(item)]
    if isinstance(value, list | tuple):
        return [url for item in value for url in _walk_urls(item)]
    return []
