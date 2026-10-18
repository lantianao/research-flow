from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

EmitEvent = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class ResearchRequest:
    query: str
    report_type: str
    report_source: str
    sources: tuple[str, ...] = ("web",)  # "web", "local" or both (Phase 3)


@dataclass(frozen=True)
class ResearchResult:
    report_markdown: str
    source_urls: list[str] = field(default_factory=list)
    cost_usd: float | None = None


class ResearchAdapter(Protocol):
    async def run(self, request: ResearchRequest, emit: EmitEvent) -> ResearchResult:
        """Run research end to end. Must propagate asyncio.CancelledError."""
        ...
