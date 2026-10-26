"""Shared LangGraph state for every ResearchFlow workflow (DESIGN §8).

Fields written by parallel nodes MUST declare a reducer, otherwise LangGraph
raises InvalidUpdateError on concurrent updates. Counters carry *increments*,
never running totals.
"""
from operator import add
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from langgraph.graph.message import add_messages

WorkflowType = Literal["react", "plan_execute"]
StepStatus = Literal["pending", "running", "succeeded", "failed", "skipped"]


class PlanStep(TypedDict):
    step_id: str
    objective: str
    success_criteria: NotRequired[str]
    status: StepStatus


class StepResult(TypedDict):
    step_id: str
    objective: str
    status: StepStatus
    content: str
    source_urls: list[str]
    error: NotRequired[str]


class ToolResult(TypedDict):
    tool: str
    arguments: dict[str, Any]
    status: Literal["succeeded", "failed", "rejected"]
    content: str
    source_urls: NotRequired[list[str]]
    error: NotRequired[str]


class ResearchState(TypedDict, total=False):
    # Identity, written once at invocation
    task_id: str
    run_id: str
    user_id: str
    query: str
    workflow_type: WorkflowType

    # ReAct
    messages: Annotated[list, add_messages]
    tool_results: Annotated[list[ToolResult], add]
    iterations: int
    pending_action: dict[str, Any] | None  # single writer (agent), no reducer needed
    # Stage one of skill selection (DESIGN §11.3). Written once by `select_skills`;
    # the tool guard refuses anything outside this set, so a missing field would
    # silently disable that restriction.
    selected_skills: list[str]

    # Plan-and-Execute: `plan` is replaced wholesale by planner/replanner only
    plan: list[PlanStep]
    step_results: Annotated[list[StepResult], add]
    replan_count: int

    # Output
    report_markdown: str
    source_urls: Annotated[list[str], add]
    partial: bool

    # Budget accounting: nodes return increments, the reducer accumulates
    tool_call_count: Annotated[int, add]
    # Cost reported by upstream research passes (our own LLM calls are tracked by CostTracker)
    upstream_cost_usd: Annotated[float, add]
    errors: Annotated[list[dict[str, Any]], add]
