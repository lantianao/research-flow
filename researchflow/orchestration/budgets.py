"""Run budgets: every loop is bounded by time, tool calls and iterations (DESIGN §8).

Exhaustion is a normal outcome, not an error: the graph finalizes with whatever
it has and marks the result partial.
"""
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from researchflow.config import Settings


@dataclass
class Budget:
    deadline_at: float  # time.monotonic() based
    max_tool_calls: int
    max_iterations: int
    max_parallel_steps: int
    max_plan_steps: int
    max_replans: int = 1

    @classmethod
    def from_settings(cls, settings: "Settings", started_at: float | None = None) -> "Budget":
        started = started_at if started_at is not None else time.monotonic()
        return cls(
            deadline_at=started + settings.max_run_seconds,
            max_tool_calls=settings.max_tool_calls,
            max_iterations=settings.max_react_iterations,
            max_parallel_steps=settings.max_parallel_steps,
            max_plan_steps=settings.max_plan_steps,
        )

    def seconds_left(self) -> float:
        return self.deadline_at - time.monotonic()

    def out_of_time(self) -> bool:
        return self.seconds_left() <= 0

    def exhausted(self, *, iterations: int = 0, tool_calls: int = 0) -> str | None:
        """Return the name of the exhausted budget, or None while there is room left."""
        if self.out_of_time():
            return "deadline"
        if iterations >= self.max_iterations:
            return "max_iterations"
        if tool_calls >= self.max_tool_calls:
            return "max_tool_calls"
        return None


@dataclass
class CostTracker:
    """Accumulates the cost reported by upstream `create_chat_completion(cost_callback=...)`."""

    total_usd: float = 0.0
    _calls: int = field(default=0)

    def __call__(self, cost: float | None) -> None:
        if cost:
            self.total_usd += float(cost)
        self._calls += 1

    @property
    def calls(self) -> int:
        return self._calls
