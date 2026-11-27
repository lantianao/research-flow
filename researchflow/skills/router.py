"""Stage one of skill selection: which capability domains does this task need?

Same shape as the workflow router (DESIGN §9): cheap explainable rules first, the
LLM only for what rules cannot decide, and a safe default when the model fails.
Stage two -- picking concrete tools inside the chosen skills -- reuses upstream
`MCPToolSelector` for MCP skills (see `select_mcp_tools`).
"""
import logging
import re
from dataclasses import dataclass

from researchflow.adapters.llm import StructuredLLM
from researchflow.config import Settings
from researchflow.skills.manifest import SkillManifest
from researchflow.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)

DEFAULT_SKILL = "web_research"

SELECTOR_SYSTEM = """Pick the capability domains needed to answer a research request.

Reply with JSON only:
{"skills": ["name", ...], "reason": "..."}
Choose from the listed skills, at most MAX_SKILLS, fewest that suffice."""

# Cheap signals; anything else goes to the classifier.
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "github_research",
        re.compile(
            r"\b(repo|repository|repositories|commit|commits|pull request|issue|issues|source code|github)\b"
            r"|仓库|提交记录|源码|代码库",
            re.I,
        ),
    ),
    (
        "local_knowledge",
        re.compile(
            r"\b(my (docs?|documents?|notes?|files?)|uploaded|knowledge base|attached)\b"
            r"|我的文档|我上传|知识库|本地文档",
            re.I,
        ),
    ),
)


@dataclass(frozen=True)
class SkillSelection:
    skills: tuple[str, ...]
    reason: str


class SkillRouter:
    def __init__(self, registry: SkillRegistry, settings: Settings, llm: StructuredLLM) -> None:
        self._registry = registry
        self._settings = settings
        self._llm = llm

    async def select(self, query: str, sources: tuple[str, ...] = ("web",)) -> SkillSelection:
        available = {manifest.name for manifest in self._registry.enabled()}
        if not available:
            return SkillSelection((), "no skills are enabled")

        rule_hits = [name for name, pattern in _RULES if name in available and pattern.search(query)]
        # "local" in sources is a deliberate opt-in -- the default is web only -- so
        # it decides on its own.
        if "local" in sources and "local_knowledge" in available and "local_knowledge" not in rule_hits:
            rule_hits.append("local_knowledge")
        if rule_hits:
            # The caller asked for the web too, so web_research rides along: dropping
            # it left the agent with no way to search and reports came back
            # uncited. It never triggers the rule path by itself, or the classifier
            # would be dead code for ordinary web queries.
            if "web" in sources and DEFAULT_SKILL in available and DEFAULT_SKILL not in rule_hits:
                rule_hits.append(DEFAULT_SKILL)
            picked = self._cap(rule_hits, available)
            return SkillSelection(picked, f"rule: matched {', '.join(picked)}")

        payload = await self._llm.json(
            SELECTOR_SYSTEM.replace("MAX_SKILLS", str(self._settings.max_skills)),
            "Request: {query}\n\nSkills:\n{skills}".format(
                query=query,
                skills="\n".join(
                    f"- {manifest.name}: {manifest.description} (tags: {', '.join(manifest.tags)})"
                    for manifest in self._registry.enabled()
                ),
            ),
            max_tokens=300,
        )
        if payload is None:
            return SkillSelection(self._default(available), "selector unavailable, using the default skill")

        chosen = [str(name) for name in payload.get("skills") or [] if str(name) in available]
        if not chosen:
            return SkillSelection(self._default(available), "selector returned no usable skill, using the default")
        reason = str(payload.get("reason") or "selected by the classifier")[:200]
        return SkillSelection(self._cap(chosen, available), reason)

    def _cap(self, names: list[str], available: set[str]) -> tuple[str, ...]:
        seen: list[str] = []
        for name in names:
            if name in available and name not in seen:
                seen.append(name)
        return tuple(seen[: self._settings.max_skills]) or self._default(available)

    @staticmethod
    def _default(available: set[str]) -> tuple[str, ...]:
        return (DEFAULT_SKILL,) if DEFAULT_SKILL in available else (sorted(available)[0],)


async def select_mcp_tools(query: str, tools: list, max_tools: int) -> list:
    """Stage two for MCP skills: reuse upstream's selector (it has its own fallback)."""
    if len(tools) <= max_tools:
        return tools
    try:
        from gpt_researcher.config.config import Config  # noqa: PLC0415 - heavy import
        from gpt_researcher.mcp.tool_selector import MCPToolSelector  # noqa: PLC0415

        selected = await MCPToolSelector(Config()).select_relevant_tools(query, tools, max_tools=max_tools)
    except Exception:
        logger.warning("MCP tool selection failed; using the first %d tools", max_tools, exc_info=True)
        return tools[:max_tools]
    return selected or tools[:max_tools]
