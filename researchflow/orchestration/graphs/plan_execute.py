"""Plan-and-Execute: split the question into sub-questions, research them in parallel, compose.

Each sub-question is one upstream GPTResearcher run (`subtopic_report`), mirroring
`multi_agents/agents/researcher.py:run_subtopic_research` -- upstream keeps owning
search, scraping and citation. Parallel steps only write reducer-backed state fields.
"""
import asyncio
import logging
from typing import Any

from langgraph.graph import END, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Send

from researchflow.orchestration.context import RunContext
from researchflow.orchestration.state import PlanStep, ResearchState, StepResult

logger = logging.getLogger(__name__)

PLANNER_SYSTEM = """You plan research. Split the user's question into independent sub-questions.

Reply with JSON only:
{"sub_questions": [{"objective": "...", "success_criteria": "..."}], "reason": "..."}

Rules: at most MAX_STEPS sub-questions; fewer is better; each must be answerable on its
own by a web researcher; do not repeat the original question verbatim."""

REPLAN_SYSTEM = """Some sub-questions failed. Decide whether one more is worth running.

Reply with JSON only:
{"sub_questions": [{"objective": "...", "success_criteria": "..."}], "reason": "..."}
Return an empty list when the evidence already answers the question."""


def _context(runtime: Runtime) -> RunContext:
    return runtime.context["rf"]


def _as_steps(payload: dict[str, Any] | None, max_steps: int, offset: int = 0) -> list[PlanStep]:
    items = (payload or {}).get("sub_questions")
    steps: list[PlanStep] = []
    for index, item in enumerate(items if isinstance(items, list) else [], start=offset + 1):
        objective = item.get("objective") if isinstance(item, dict) else None
        if not isinstance(objective, str) or not objective.strip():
            continue
        steps.append(
            {
                "step_id": f"step-{index}",
                "objective": objective.strip(),
                "success_criteria": str(item.get("success_criteria", ""))[:300],
                "status": "pending",
            }
        )
        if len(steps) >= max_steps:
            break
    return steps


async def planner(state: ResearchState, runtime: Runtime) -> dict[str, Any]:
    ctx = _context(runtime)
    async with ctx.step("planner", "planner") as step:
        payload = await ctx.llm.json(
            # str.replace, not str.format: the prompt contains JSON braces.
            PLANNER_SYSTEM.replace("MAX_STEPS", str(ctx.budget.max_plan_steps)),
            f"Question: {state['query']}",
            max_tokens=1000,
        )
        plan = _as_steps(payload, ctx.budget.max_plan_steps)
        if not plan:
            # Degrade to researching the original question as a single step.
            plan = [{"step_id": "step-1", "objective": state["query"], "success_criteria": "", "status": "pending"}]
            step.done("planner unavailable, using single-step plan")
        else:
            step.done(f"{len(plan)} sub-questions")
    await ctx.emit("plan.created", {"steps": [{"step_id": s["step_id"], "objective": s["objective"]} for s in plan]})
    return {"plan": plan}


async def execute_step(state: dict[str, Any], runtime: Runtime) -> dict[str, Any]:
    """Runs one sub-question. Invoked via Send, so `state` is the payload, not the graph state."""
    ctx = _context(runtime)
    step_def: PlanStep = state["step"]
    parent_query: str = state["parent_query"]

    if ctx.budget.out_of_time():
        skipped: StepResult = {
            "step_id": step_def["step_id"],
            "objective": step_def["objective"],
            "status": "skipped",
            "content": "",
            "source_urls": [],
            "error": "deadline",
        }
        return {"step_results": [skipped], "errors": [{"code": "BUDGET_EXHAUSTED", "detail": "deadline"}]}

    async with ctx.step(step_def["step_id"], "execute_step") as step, ctx.parallel_slots:
        try:
            result = await ctx.research_subquery(
                step_def["objective"], parent_query, ctx.emit, ctx.sources, ctx.user_id
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("sub-question failed", extra={"run_id": ctx.run_id, "step": step_def["step_id"]}, exc_info=True)
            step.done(f"{type(exc).__name__}", status="failed")
            failed: StepResult = {
                "step_id": step_def["step_id"],
                "objective": step_def["objective"],
                "status": "failed",
                "content": "",
                "source_urls": [],
                "error": f"{type(exc).__name__}: {exc}"[:200],
            }
            return {"step_results": [failed], "errors": [{"code": "STEP_FAILED", "detail": step_def["step_id"]}]}
        step.done(f"{len(result.report_markdown)} chars, {len(result.source_urls)} sources")

    succeeded: StepResult = {
        "step_id": step_def["step_id"],
        "objective": step_def["objective"],
        "status": "succeeded",
        "content": result.report_markdown,
        "source_urls": result.source_urls,
    }
    return {
        "step_results": [succeeded],
        "source_urls": result.source_urls,
        "upstream_cost_usd": result.cost_usd or 0.0,
    }


async def replanner(state: ResearchState, runtime: Runtime) -> dict[str, Any]:
    """At most one extra round, and only for sub-questions that failed."""
    ctx = _context(runtime)
    failed = [r for r in state.get("step_results", []) if r["status"] != "succeeded"]
    async with ctx.step(f"replanner-{state.get('replan_count', 0)}", "replanner") as step:
        payload = await ctx.llm.json(
            REPLAN_SYSTEM,
            "Question: {q}\n\nFailed sub-questions:\n{f}\n\nEvidence so far:\n{e}".format(
                q=state["query"],
                f="\n".join(f"- {r['objective']}: {r.get('error', 'no result')}" for r in failed),
                e="\n".join(f"- {r['objective']}" for r in state.get("step_results", []) if r["status"] == "succeeded")
                or "none",
            ),
            max_tokens=800,
        )
        extra = _as_steps(payload, max(0, ctx.budget.max_plan_steps - len(state.get("plan", []))), offset=len(state.get("plan", [])))
        step.done(f"{len(extra)} additional sub-questions")
    return {"plan": list(state.get("plan", [])) + extra, "replan_count": state.get("replan_count", 0) + 1}


async def finalize(state: ResearchState, runtime: Runtime) -> dict[str, Any]:
    ctx = _context(runtime)
    results = [r for r in state.get("step_results", []) if r["status"] == "succeeded" and r["content"]]
    async with ctx.step("finalize", "finalize") as step:
        sections = "\n\n".join(f"## {r['objective']}\n\n{r['content']}" for r in results)
        sources = sorted({url for r in state.get("step_results", []) for url in r["source_urls"]})
        if not results:
            report = f"# {state['query']}\n\nNo sub-question produced evidence."
        else:
            citations = "\n".join(f"- {url}" for url in sources)
            report = f"# {state['query']}\n\n{sections}\n\n## Sources\n\n{citations}"
        step.done(f"{len(results)}/{len(state.get('step_results', []))} sub-questions, {len(report)} chars")
    partial = len(results) < len(state.get("step_results", [])) or not results
    return {"report_markdown": report, "partial": partial}


def _fan_out(state: ResearchState) -> list[Send] | str:
    """Dispatch pending steps in parallel, capped by max_parallel_steps."""
    pending = [s for s in state.get("plan", []) if s["status"] == "pending"]
    done = {r["step_id"] for r in state.get("step_results", [])}
    pending = [s for s in pending if s["step_id"] not in done]
    if not pending:
        return "collect"
    return [Send("execute_step", {"step": step, "parent_query": state["query"]}) for step in pending]


def _after_collect(state: ResearchState) -> str:
    results = state.get("step_results", [])
    failed = [r for r in results if r["status"] != "succeeded"]
    succeeded = [r for r in results if r["status"] == "succeeded"]
    can_replan = state.get("replan_count", 0) < 1 and failed and not succeeded
    return "replanner" if can_replan else "finalize"


async def collect(state: ResearchState, runtime: Runtime) -> dict[str, Any]:
    """Join point after the parallel fan-out; copies each executed step's real status."""
    executed = {r["step_id"]: r["status"] for r in state.get("step_results", [])}
    plan = [{**s, "status": executed.get(s["step_id"], s["status"])} for s in state.get("plan", [])]
    return {"plan": plan}


def build_plan_execute_graph() -> StateGraph:
    graph = StateGraph(ResearchState)
    graph.add_node("planner", planner)
    graph.add_node("execute_step", execute_step)
    graph.add_node("collect", collect)
    graph.add_node("replanner", replanner)
    graph.add_node("finalize", finalize)
    graph.set_entry_point("planner")
    graph.add_conditional_edges("planner", _fan_out, ["execute_step", "collect"])
    graph.add_edge("execute_step", "collect")
    graph.add_conditional_edges("collect", _after_collect, {"replanner": "replanner", "finalize": "finalize"})
    graph.add_conditional_edges("replanner", _fan_out, ["execute_step", "collect"])
    graph.add_edge("finalize", END)
    return graph
