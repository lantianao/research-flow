"""Assembles the skill layer: registry + policy + MCP discovery + per-run executor.

One object so the app wires it once and both the API (`GET /api/v1/skills`) and the
orchestrator see the same registry, including MCP tools discovered at startup.
"""
import logging

from redis.asyncio import Redis

from researchflow.adapters.llm import StructuredLLM
from researchflow.adapters.tools import ToolBox
from researchflow.config import Settings
from researchflow.ids import new_id, utcnow
from researchflow.skills.executor import SkillExecutor
from researchflow.skills.mcp_client import MCPToolProvider
from researchflow.skills.policy import SkillPolicy
from researchflow.skills.registry import SkillRegistry
from researchflow.skills.router import SkillRouter

logger = logging.getLogger(__name__)


class SkillStack:
    def __init__(
        self,
        settings: Settings,
        *,
        registry: SkillRegistry | None = None,
        redis: Redis | None = None,
        mcp: MCPToolProvider | None = None,
    ) -> None:
        self._settings = settings
        self.registry = registry or SkillRegistry()
        self.mcp = mcp if mcp is not None else MCPToolProvider(settings)
        self.policy = SkillPolicy(self.registry, settings, redis)

    async def discover(self) -> None:
        """Ask the MCP servers what they offer; a skill with no tools stays unusable."""
        for manifest in self.registry.all():
            if manifest.provider != "mcp":
                continue
            if manifest.server not in self._settings.mcp_servers():
                self.registry.set_mcp_tools(manifest.name, [])
                continue
            names = await self.mcp.tool_names()
            self.registry.set_mcp_tools(manifest.name, names)
            logger.info(
                "skill %s: %d tool(s) discovered, %d exposed after the manifest allow-list",
                manifest.name,
                len(names),
                len(self.registry.tools_of(manifest)),
            )

    async def sync_to_db(self, sessions) -> None:
        """Upsert manifests and read back the enable flags an operator may have changed."""
        from sqlalchemy import select  # noqa: PLC0415

        from researchflow.persistence.models import Skill  # noqa: PLC0415

        disabled: set[str] = set()
        async with sessions.begin() as session:
            existing = {
                (row.name, row.version): row
                for row in (await session.execute(select(Skill))).scalars()
            }
            for manifest in self.registry.all():
                row = existing.get((manifest.name, manifest.version))
                if row is None:
                    session.add(
                        Skill(
                            id=new_id("skl"),
                            name=manifest.name,
                            version=manifest.version,
                            provider=manifest.provider,
                            manifest=manifest.as_dict(),
                            enabled=True,
                            created_at=utcnow(),
                        )
                    )
                    continue
                row.manifest = manifest.as_dict()  # manifest on disk wins for behaviour
                if not row.enabled:
                    disabled.add(manifest.name)
        self.registry.set_disabled(disabled)

    def for_run(self, tools: ToolBox, llm: StructuredLLM) -> tuple[SkillExecutor, SkillRouter]:
        executor = SkillExecutor(
            registry=self.registry, policy=self.policy, settings=self._settings, tools=tools, mcp=self.mcp
        )
        return executor, SkillRouter(self.registry, self._settings, llm)

    async def aclose(self) -> None:
        await self.mcp.aclose()
