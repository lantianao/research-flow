"""Skill manifests: a versioned declaration of one capability (DESIGN §11.2).

A manifest says what the skill is, which tools it offers, what it is allowed to
touch, and what limits apply. Invalid manifests are rejected at load time so a
typo cannot silently widen permissions.
"""
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MANIFEST_DIR = Path(__file__).parent / "manifests"
PROVIDERS = ("builtin", "mcp")
DATA_ACCESS = ("public", "private")
SIDE_EFFECTS = ("read_only", "write", "dangerous")


class ManifestError(ValueError):
    """Raised for a manifest that must not be loaded."""


@dataclass(frozen=True)
class SkillManifest:
    name: str
    version: str
    description: str
    provider: str  # builtin | mcp
    tools: tuple[str, ...]  # empty for mcp skills: tools are discovered at runtime
    data_access: str
    side_effect: str
    tags: tuple[str, ...] = ()
    # mcp only: discovery returns whatever the server offers, so the tools the
    # skill may actually call are declared here. Default deny.
    allowed_tools: tuple[str, ...] = ()
    server: str | None = None  # mcp only
    cache_enabled: bool = True
    cache_ttl_seconds: int | None = None
    timeout_seconds: int = 20
    rate_limit_per_minute: int = 30

    @property
    def risk_level(self) -> str:
        """DESIGN §11.4 risk tiers, derived rather than declared twice."""
        if self.side_effect == "dangerous":
            return "dangerous"
        if self.side_effect == "write":
            return "write"
        return "read_only_sensitive" if self.data_access == "private" else "safe"

    def allows_tool(self, tool: str) -> bool:
        """Whether this skill may call `tool`.

        An MCP server can expose far more than the skill is meant to use -- the
        GitHub server offers 20 write tools next to the read-only ones -- and a
        skill declared `read_only` must never hand those to the agent. Only
        allow-listed names pass; anything new a server adds stays unavailable.
        """
        return tool in self.allowed_tools if self.provider == "mcp" else tool in self.tools

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "provider": self.provider,
            "server": self.server,
            "tools": list(self.tools),
            "allowed_tools": list(self.allowed_tools),
            "permissions": {"data_access": self.data_access, "side_effect": self.side_effect},
            "tags": list(self.tags),
            "cache": {"enabled": self.cache_enabled, "ttl_seconds": self.cache_ttl_seconds},
            "limits": {"timeout_seconds": self.timeout_seconds, "rate_limit_per_minute": self.rate_limit_per_minute},
            "risk_level": self.risk_level,
        }


def parse_manifest(raw: dict[str, Any], source: str = "<dict>") -> SkillManifest:
    def require(key: str) -> Any:
        value = raw.get(key)
        if value in (None, "", [], {}):
            raise ManifestError(f"{source}: missing required field '{key}'")
        return value

    permissions = raw.get("permissions") or {}
    if not isinstance(permissions, dict):
        raise ManifestError(f"{source}: 'permissions' must be a mapping")
    cache = raw.get("cache") or {}
    limits = raw.get("limits") or {}

    provider = require("provider")
    if provider not in PROVIDERS:
        raise ManifestError(f"{source}: unknown provider '{provider}' (expected one of {PROVIDERS})")

    data_access = permissions.get("data_access")
    side_effect = permissions.get("side_effect")
    if data_access not in DATA_ACCESS:
        raise ManifestError(f"{source}: permissions.data_access must be one of {DATA_ACCESS}")
    if side_effect not in SIDE_EFFECTS:
        raise ManifestError(f"{source}: permissions.side_effect must be one of {SIDE_EFFECTS}")

    version = str(require("version"))
    if not all(part.isdigit() for part in version.split(".")) or version.count(".") != 2:
        raise ManifestError(f"{source}: version '{version}' must look like 1.0.0")

    tools = tuple(str(tool) for tool in raw.get("tools") or ())
    allowed_tools = tuple(str(tool) for tool in raw.get("allowed_tools") or ())
    if provider == "builtin" and not tools:
        raise ManifestError(f"{source}: a builtin skill must list its tools")
    if provider == "builtin" and allowed_tools:
        raise ManifestError(f"{source}: 'allowed_tools' is for mcp skills; a builtin skill uses 'tools'")
    if provider == "mcp" and not raw.get("server"):
        raise ManifestError(f"{source}: an mcp skill must name its server")
    # Required, not optional: a missing allow-list would otherwise mean "every
    # tool the server happens to expose", including its write tools.
    if provider == "mcp" and not allowed_tools:
        raise ManifestError(f"{source}: an mcp skill must allow-list the tools it may call")

    return SkillManifest(
        name=str(require("name")),
        version=version,
        description=str(require("description")),
        provider=provider,
        tools=tools,
        data_access=data_access,
        side_effect=side_effect,
        tags=tuple(str(tag) for tag in raw.get("tags") or ()),
        allowed_tools=allowed_tools,
        server=str(raw["server"]) if raw.get("server") else None,
        cache_enabled=bool(cache.get("enabled", True)),
        cache_ttl_seconds=int(cache["ttl_seconds"]) if cache.get("ttl_seconds") else None,
        timeout_seconds=int(limits.get("timeout_seconds", 20)),
        rate_limit_per_minute=int(limits.get("rate_limit_per_minute", 30)),
    )


def load_manifests(directory: Path | None = None) -> list[SkillManifest]:
    """Load every manifest in `directory`; one bad file is skipped, not fatal."""
    import yaml  # noqa: PLC0415 - pulled in by upstream requirements

    manifests: list[SkillManifest] = []
    for path in sorted((directory or MANIFEST_DIR).glob("*.yaml")):
        try:
            manifests.append(parse_manifest(yaml.safe_load(path.read_text(encoding="utf-8")) or {}, source=path.name))
        except (ManifestError, yaml.YAMLError, OSError, TypeError, ValueError):
            logger.exception("skipping invalid skill manifest", extra={"manifest": path.name})
    return manifests
