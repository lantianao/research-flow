"""Run context shared by graph nodes: audit writes, events and budget in one place.

Nodes receive it through the LangGraph config (`configurable["rf"]`) rather than
through the state, because it holds live clients and is not serializable (DESIGN §8).
"""
import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from researchflow.adapters.llm import StructuredLLM
from researchflow.adapters.research import EmitEvent
from researchflow.adapters.tools import ToolBox, ToolOutcome
from researchflow.ids import utcnow
from researchflow.orchestration.budgets import Budget, CostTracker
from researchflow.persistence.repository import TaskRepository

logger = logging.getLogger(__name__)

MAX_SUMMARY_CHARS = 500


def arguments_hash(arguments: dict[str, Any]) -> str:
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class RunContext:
    task_id: str
    run_id: str
    user_id: str
    query: str
    sources: tuple[str, ...]
    repo: TaskRepository
    emit: EmitEvent
    budget: Budget
    tools: ToolBox
    llm: StructuredLLM
    # (question, parent_query, emit, sources, user_id) -> ResearchResult
    research_subquery: Callable[..., Awaitable[Any]]
    costs: CostTracker
    # Caps how many sub-questions actually run at once, independently of how many
    # the graph fans out (DESIGN §10.2).
    parallel_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(3))
    # Skill registry + policy + execution (Phase 5). None: call the tools directly.
    skills: Any | None = None
    skill_router: Any | None = None

    @asynccontextmanager
    async def step(self, step_key: str, node_name: str):
        """Record one node execution in `run_steps` and emit step.* events."""
        step_id = await self.repo.start_step(self.run_id, step_key, node_name, utcnow())
        await self.emit("step.started", {"step_key": step_key, "node": node_name})
        recorder = _StepRecorder(step_id)
        try:
            yield recorder
        except Exception as exc:
            await self.repo.finish_step(
                step_id,
                "failed",
                utcnow(),
                error_code="NODE_FAILED",
                error_message=f"{type(exc).__name__}: {exc}"[:MAX_SUMMARY_CHARS],
            )
            await self.emit("step.failed", {"step_key": step_key, "node": node_name, "error": type(exc).__name__})
            raise
        await self.repo.finish_step(
            step_id, recorder.status, utcnow(), output_summary=recorder.summary[:MAX_SUMMARY_CHARS] or None
        )
        await self.emit(
            "step.completed", {"step_key": step_key, "node": node_name, "status": recorder.status, "summary": recorder.summary[:200]}
        )

    async def call_tool(
        self,
        tool: str,
        arguments: dict[str, Any],
        step_id: str | None = None,
        selected_skills: tuple[str, ...] = (),
    ) -> ToolOutcome:
        """Guarded tool call. Routing, permissions, rate limits and execution live in
        `SkillExecutor`; this method owns the audit trail and the tool.* events, so a
        rejection is recorded exactly like a success (DESIGN §11.3)."""
        digest = arguments_hash(arguments)
        await self.emit("tool.called", {"tool": tool, "arguments_hash": digest})
        started = time.monotonic()
        if self.skills is not None:
            outcome, skill = await self.skills.execute(tool, arguments, selected_skills)
        else:  # no registry wired (older tests): keep the direct guarded path
            outcome, skill = await self._call_directly(tool, arguments), None
        latency_ms = int((time.monotonic() - started) * 1000)
        await self.repo.record_tool_call(
            self.run_id,
            tool,
            digest,
            outcome.status,
            step_id=step_id,
            latency_ms=latency_ms,
            error_code=outcome.error_code,
            skill=skill,
        )
        await self.emit(
            "tool.completed",
            {
                "tool": tool,
                "skill": skill,
                "status": outcome.status,
                "latency_ms": latency_ms,
                "error_code": outcome.error_code,
            },
        )
        return outcome

    async def _call_directly(self, tool: str, arguments: dict[str, Any]) -> ToolOutcome:
        rejected = self._validate(tool, arguments)
        if rejected is not None:
            return rejected
        try:
            if tool == "web_search":
                return await self.tools.web_search(arguments["query"])
            if tool == "local_search":
                return await self.tools.local_search(arguments["query"])
            return await self.tools.fetch_page(arguments["url"])
        except Exception as exc:  # defensive: tools are expected to return, not raise
            logger.exception("tool raised", extra={"run_id": self.run_id, "tool": tool})
            return ToolOutcome(status="failed", content=f"{type(exc).__name__}: {exc}"[:200], error_code="TOOL_FAILED")

    def _validate(self, tool: str, arguments: dict[str, Any]) -> ToolOutcome | None:
        """Return a rejection outcome, or None when the call may proceed."""
        from researchflow.adapters.tools import TOOL_SPECS  # noqa: PLC0415 - avoids a cycle at import time

        if tool not in TOOL_SPECS:
            return ToolOutcome(status="rejected", content=f"Unknown tool: {tool}", error_code="UNKNOWN_TOOL")
        required = next(iter(TOOL_SPECS[tool]["arguments"]))
        value = arguments.get(required)
        if not isinstance(value, str) or not value.strip():
            return ToolOutcome(
                status="rejected", content=f"Tool {tool} requires a non-empty '{required}'", error_code="INVALID_ARGUMENTS"
            )
        return None


class _StepRecorder:
    """Lets a node report how its step ended without returning extra plumbing."""

    def __init__(self, step_id: str) -> None:
        self.step_id = step_id
        self.status = "succeeded"
        self.summary = ""

    def done(self, summary: str = "", status: str = "succeeded") -> None:
        self.summary = summary
        self.status = status
