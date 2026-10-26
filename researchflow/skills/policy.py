"""Permission policy and rate limiting (DESIGN §11.3/§11.4).

Every refusal is a normal outcome with a reason, so the executor can audit it
instead of raising; nothing silently proceeds.
"""
import logging
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from researchflow.config import Settings
from researchflow.skills.manifest import SkillManifest
from researchflow.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)

ALLOWED_RISK_LEVELS = ("safe", "read_only_sensitive")  # MVP: read-only skills only


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    error_code: str | None = None


ALLOWED = Decision(allowed=True, reason="allowed")


class SkillPolicy:
    def __init__(self, registry: SkillRegistry, settings: Settings, redis: Redis | None = None) -> None:
        self._registry = registry
        self._settings = settings
        self._redis = redis

    def decide(self, tool: str, selected_skills: tuple[str, ...] = ()) -> tuple[SkillManifest | None, Decision]:
        manifest = self._registry.skill_of_tool(tool)
        if manifest is None:
            return None, Decision(False, f"tool '{tool}' is not provided by any registered skill", "UNKNOWN_TOOL")
        if not self._registry.is_enabled(manifest.name):
            return manifest, Decision(False, f"skill '{manifest.name}' is disabled", "SKILL_DISABLED")
        if manifest.risk_level not in ALLOWED_RISK_LEVELS:
            return manifest, Decision(
                False, f"skill '{manifest.name}' is {manifest.risk_level}; only read-only skills are allowed", "FORBIDDEN_SKILL"
            )
        if manifest.provider == "mcp" and manifest.server not in self._settings.mcp_servers():
            return manifest, Decision(
                False, f"MCP server '{manifest.server}' is not in MCP_ALLOWED_SERVERS", "SERVER_NOT_ALLOWED"
            )
        if selected_skills and manifest.name not in selected_skills:
            # The agent may only use the skills stage one picked for this run.
            return manifest, Decision(
                False, f"skill '{manifest.name}' was not selected for this task", "SKILL_NOT_SELECTED"
            )
        return manifest, ALLOWED

    async def check_rate_limit(self, manifest: SkillManifest, minute: int) -> Decision:
        """Per-skill, per-minute counter in Redis; a Redis outage does not block work."""
        if self._redis is None:
            return ALLOWED
        key = f"rf:{self._settings.app_env}:ratelimit:{manifest.name}:{minute}"
        try:
            used = await self._redis.incr(key)
            if used == 1:
                await self._redis.expire(key, 120)
        except RedisError:
            logger.warning("rate limit check failed; allowing the call", extra={"skill": manifest.name}, exc_info=True)
            return ALLOWED
        if used > manifest.rate_limit_per_minute:
            return Decision(
                False,
                f"skill '{manifest.name}' exceeded {manifest.rate_limit_per_minute} calls/minute",
                "RATE_LIMITED",
            )
        return ALLOWED
