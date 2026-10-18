"""ReAct workflow: the model picks a tool, sees the result, and repeats until it answers.

Loop safety (DESIGN §10.1): every iteration is bounded by max_iterations, the tool
budget and the run deadline. On exhaustion the graph finalizes with whatever evidence
it has and marks the result partial -- it never loops forever and never raises.
"""
import json
import logging
from typing import Any

from langgraph.graph import END, StateGraph
from langgraph.runtime import Runtime

from researchflow.adapters.tools import TOOL_SPECS
from researchflow.orchestration.context import RunContext
from researchflow.orchestration.state import ResearchState, ToolResult

logger = logging.getLogger(__name__)

_TOOL_LINES = "\n".join(
    "- {name}({args}): {description}".format(
        name=name,
        args=", ".join(f"{arg}: {kind}" for arg, kind in spec["arguments"].items()),
        description=spec["description"],
    )
    for name, spec in TOOL_SPECS.items()
)

# str.replace, not str.format/f-string: the prompt contains JSON braces.
SYSTEM_PROMPT = """You are a research agent. Answer the user's question using the tools.

Tools:
TOOL_LIST

Reply with JSON only, no prose:
{"action": "tool", "tool": "web_search", "arguments": {"query": "..."}, "thought": "why"}
or
{"action": "final", "answer": "markdown answer with [n] citations", "sources": ["https://..."]}

Prefer finishing early. Use at most a couple of tool calls for simple questions.""".replace(
    "TOOL_LIST", _TOOL_LINES
)


def _observation_block(results: list[ToolResult]) -> str:
    if not results:
        return "No tool results yet."
    blocks = []
    for result in results:
        header = f"{result['tool']}({json.dumps(result['arguments'], ensure_ascii=False)}) -> {result['status']}"
        blocks.append(f"{header}\n{result['content']}")
    return "\n\n".join(blocks)


def _fallback_answer(state: ResearchState) -> str:
    """Compose an answer from raw tool output when the model cannot produce one."""
    results = [r for r in state.get("tool_results", []) if r["status"] == "succeeded"]
    if not results:
        return f"# {state['query']}\n\nNo evidence could be gathered before the budget ran out."
    body = "\n\n".join(f"## {r['tool']}\n\n{r['content']}" for r in results)
    return f"# {state['query']}\n\n> Partial result: the run stopped before the agent produced a final answer.\n\n{body}"


def _context(runtime: Runtime) -> RunContext:
    return runtime.context["rf"]


async def agent(state: ResearchState, runtime: Runtime) -> dict[str, Any]:
    """Decide the next action; budget exhaustion turns into a forced finish."""
    ctx = _context(runtime)
    iterations = state.get("iterations", 0)
    exhausted = ctx.budget.exhausted(iterations=iterations, tool_calls=state.get("tool_call_count", 0))
    if exhausted:
        logger.info("react budget exhausted", extra={"run_id": ctx.run_id, "budget": exhausted})
        return {"partial": True, "errors": [{"code": "BUDGET_EXHAUSTED", "detail": exhausted}]}

    async with ctx.step(f"agent-{iterations}", "agent") as step:
        decision = await ctx.llm.json(
            SYSTEM_PROMPT,
            f"Question: {state['query']}\n\nObservations so far:\n{_observation_block(state.get('tool_results', []))}",
            max_tokens=2000,
        )
        if decision is None:
            step.done("model call failed", status="failed")
            return {"partial": True, "errors": [{"code": "LLM_UNAVAILABLE", "detail": "router/agent model failed"}]}
        step.done(f"action={decision.get('action')} tool={decision.get('tool', '-')}")

    if decision.get("action") == "final":
        sources = [s for s in decision.get("sources", []) if isinstance(s, str)]
        return {"report_markdown": str(decision.get("answer", "")), "source_urls": sources, "iterations": iterations + 1}
    return {"pending_action": decision, "iterations": iterations + 1}


async def execute_tool(state: ResearchState, runtime: Runtime) -> dict[str, Any]:
    ctx = _context(runtime)
    action = state.get("pending_action") or {}
    tool = str(action.get("tool", ""))
    arguments = action.get("arguments") if isinstance(action.get("arguments"), dict) else {}

    async with ctx.step(f"tool-{state.get('iterations', 0)}", "execute_tool") as step:
        outcome = await ctx.call_tool(tool, arguments, step_id=step.step_id)
        step.done(f"{tool}: {outcome.status}", status="succeeded" if outcome.status == "succeeded" else "failed")

    result: ToolResult = {
        "tool": tool or "unknown",
        "arguments": arguments,
        "status": outcome.status,
        "content": outcome.content,
        "source_urls": outcome.source_urls,
    }
    return {"tool_results": [result], "tool_call_count": 1, "source_urls": outcome.source_urls, "pending_action": None}


async def finalize(state: ResearchState, runtime: Runtime) -> dict[str, Any]:
    ctx = _context(runtime)
    async with ctx.step("finalize", "finalize") as step:
        report = state.get("report_markdown") or _fallback_answer(state)
        step.done(f"{len(report)} chars")
    return {"report_markdown": report, "partial": state.get("partial", False) or not state.get("report_markdown")}


def _next(state: ResearchState) -> str:
    if state.get("pending_action"):
        return "execute_tool"
    return "finalize"


def build_react_graph() -> StateGraph:
    graph = StateGraph(ResearchState)
    graph.add_node("agent", agent)
    graph.add_node("execute_tool", execute_tool)
    graph.add_node("finalize", finalize)
    graph.set_entry_point("agent")
    graph.add_conditional_edges("agent", _next, {"execute_tool": "execute_tool", "finalize": "finalize"})
    graph.add_edge("execute_tool", "agent")
    graph.add_edge("finalize", END)
    return graph
