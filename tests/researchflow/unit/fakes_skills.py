"""Offline stand-ins for the MCP layer.

`FakeMCPProvider` has the same surface as `MCPToolProvider`, so the registry,
policy, executor and router can be exercised without a server, a token or a
network round trip.
"""
import asyncio
from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakeMCPTool:
    """A LangChain-style tool: a name, a description and an awaitable invoke."""

    name: str
    description: str = "fake mcp tool"
    result: Any = "ok"
    error: Exception | None = None
    delay: float = 0.0
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def ainvoke(self, arguments: dict[str, Any]) -> Any:
        self.calls.append(arguments)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


@dataclass
class FakeMCPProvider:
    mcp_tools: dict[str, FakeMCPTool] = field(default_factory=dict)
    closed: bool = False

    @classmethod
    def with_tools(cls, *names: str, **configured: FakeMCPTool) -> "FakeMCPProvider":
        tools = {name: FakeMCPTool(name=name) for name in names}
        tools.update(configured)
        return cls(mcp_tools=tools)

    async def tools(self) -> dict[str, FakeMCPTool]:
        return dict(self.mcp_tools)

    async def tool_names(self) -> list[str]:
        return sorted(self.mcp_tools)

    async def get(self, name: str) -> FakeMCPTool | None:
        return self.mcp_tools.get(name)

    async def aclose(self) -> None:
        self.closed = True
