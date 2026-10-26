"""MCP access built on the upstream client (ADR-017).

Upstream `gpt_researcher/mcp/client.py:MCPClientManager` already handles transports,
credential passing and tool discovery, so this module only:
  - builds the server configs from settings, honouring MCP_ALLOWED_SERVERS
  - caches the discovered tools per process (discovery is a network round trip)
  - keeps the token out of logs, events, cache keys and audit records

The PAT is read from the environment and handed to the MCP client only.
"""
import logging
import os
from typing import Any

from researchflow.config import Settings

logger = logging.getLogger(__name__)

GITHUB_SERVER = "github"
GITHUB_TOKEN_ENV = "GITHUB_PERSONAL_ACCESS_TOKEN"


def build_server_configs(settings: Settings) -> list[dict[str, Any]]:
    """Config dicts in the shape upstream expects; servers without credentials are skipped."""
    configs: list[dict[str, Any]] = []
    allowed = settings.mcp_servers()

    if GITHUB_SERVER in allowed:
        token = os.environ.get(GITHUB_TOKEN_ENV, "").strip()
        if token:
            configs.append(
                {
                    "name": GITHUB_SERVER,
                    "connection_url": settings.github_mcp_url,
                    # Upstream forwards these headers verbatim for http transports.
                    "connection_headers": {"Authorization": f"Bearer {token}"},
                }
            )
        else:
            logger.info("github MCP skipped: %s is not set", GITHUB_TOKEN_ENV)
    return configs


class MCPToolProvider:
    """Discovers MCP tools once per process and resolves them by name."""

    def __init__(self, settings: Settings, manager: Any | None = None) -> None:
        self._settings = settings
        self._manager = manager
        self._tools: dict[str, Any] | None = None

    @property
    def available(self) -> bool:
        return self._settings.mcp_enabled

    async def tools(self) -> dict[str, Any]:
        """Map of tool name -> LangChain tool. Empty when MCP is off or unreachable."""
        if self._tools is not None:
            return self._tools
        self._tools = {}
        if not self._settings.mcp_enabled:
            return self._tools

        manager = self._manager
        if manager is None:
            configs = build_server_configs(self._settings)
            if not configs:
                return self._tools
            try:
                from gpt_researcher.mcp.client import MCPClientManager  # noqa: PLC0415 - optional dependency
            except ImportError:
                logger.warning("MCP support unavailable: langchain-mcp-adapters is not installed")
                return self._tools
            manager = self._manager = MCPClientManager(configs)

        try:
            discovered = await manager.get_all_tools()
        except Exception:  # upstream already logs; never let discovery break a run
            logger.warning("MCP tool discovery failed; MCP skills will be unavailable", exc_info=True)
            return self._tools

        self._tools = {tool.name: tool for tool in discovered or [] if getattr(tool, "name", None)}
        logger.info("discovered %d MCP tool(s)", len(self._tools))
        return self._tools

    async def tool_names(self) -> list[str]:
        return sorted(await self.tools())

    async def get(self, name: str) -> Any | None:
        return (await self.tools()).get(name)

    async def aclose(self) -> None:
        if self._manager is not None and hasattr(self._manager, "close_client"):
            try:
                await self._manager.close_client()
            except Exception:
                logger.debug("MCP client close failed", exc_info=True)
        self._tools = None
