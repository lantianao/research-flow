"""Skill registry: which skills exist, which are enabled, and which tool belongs where."""
import logging
from pathlib import Path

from researchflow.skills.manifest import SkillManifest, load_manifests

logger = logging.getLogger(__name__)


class SkillRegistry:
    """Manifests from disk, with enable flags that the database can override.

    MCP skills report the tools discovered from their server at runtime, so the
    registry takes a callable rather than caching a list that may go stale.
    """

    def __init__(
        self,
        manifests: list[SkillManifest] | None = None,
        *,
        directory: Path | None = None,
        disabled: set[str] | None = None,
        mcp_tools: dict[str, list[str]] | None = None,
    ) -> None:
        loaded = manifests if manifests is not None else load_manifests(directory)
        self._manifests = {manifest.name: manifest for manifest in loaded}
        self._disabled = set(disabled or ())
        self._mcp_tools: dict[str, list[str]] = {}
        for skill, tools in (mcp_tools or {}).items():
            self.set_mcp_tools(skill, list(tools))  # same filtering as runtime discovery

    def set_disabled(self, names: set[str]) -> None:
        self._disabled = set(names)

    def set_mcp_tools(self, skill: str, tools: list[str]) -> None:
        """Record the discovered tools an MCP skill is allowed to use.

        Discovery reports everything the server offers, which for GitHub includes
        20 write tools. Only names the manifest allow-lists are registered, so the
        rest are never prompted, never callable, and refused as `UNKNOWN_TOOL`
        by `skill_of_tool`. An empty result leaves the skill unusable.
        """
        manifest = self._manifests.get(skill)
        if manifest is None:
            logger.warning("discarding tools for unknown skill", extra={"skill": skill})
            return
        allowed = [name for name in tools if manifest.allows_tool(name)]
        if len(allowed) != len(tools):
            logger.info(
                "skill %s: %d of %d discovered tool(s) allowed by its manifest",
                skill,
                len(allowed),
                len(tools),
            )
        self._mcp_tools[skill] = allowed

    def all(self) -> list[SkillManifest]:
        return list(self._manifests.values())

    def get(self, name: str) -> SkillManifest | None:
        return self._manifests.get(name)

    def is_enabled(self, name: str) -> bool:
        if name in self._disabled or name not in self._manifests:
            return False
        manifest = self._manifests[name]
        # An MCP skill whose server produced no tools cannot serve anything.
        return bool(self.tools_of(manifest)) if manifest.provider == "mcp" else True

    def enabled(self) -> list[SkillManifest]:
        return [manifest for manifest in self._manifests.values() if self.is_enabled(manifest.name)]

    def tools_of(self, manifest: SkillManifest) -> list[str]:
        if manifest.provider == "mcp":
            return list(self._mcp_tools.get(manifest.name, ()))
        return list(manifest.tools)

    def skill_of_tool(self, tool: str) -> SkillManifest | None:
        """Reverse lookup used by the guard: an unmapped tool is never executed."""
        for manifest in self._manifests.values():
            if tool in self.tools_of(manifest):
                return manifest
        return None

    def describe(self) -> list[dict]:
        """Payload for GET /api/v1/skills."""
        return [
            {**manifest.as_dict(), "tools": self.tools_of(manifest), "enabled": self.is_enabled(manifest.name)}
            for manifest in self._manifests.values()
        ]
