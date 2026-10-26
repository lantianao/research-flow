"""Picks a workflow, builds its graph and runs it. The only entry point the service uses."""
import asyncio
import logging
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver

from researchflow.adapters.llm import StructuredLLM, UpstreamStructuredLLM
from researchflow.adapters.research import EmitEvent, ResearchRequest, ResearchResult
from researchflow.adapters.tools import ToolBox, UpstreamToolBox
from researchflow.config import Settings
from researchflow.orchestration.budgets import Budget, CostTracker
from researchflow.orchestration.context import RunContext
from researchflow.orchestration.graphs.plan_execute import build_plan_execute_graph
from researchflow.orchestration.graphs.react import build_react_graph
from researchflow.orchestration.router import WorkflowRouter
from researchflow.persistence.repository import TaskRepository

logger = logging.getLogger(__name__)

GRAPH_BUILDERS = {"react": build_react_graph, "plan_execute": build_plan_execute_graph}


class SubQuestionResearcher:
    """Runs one sub-question as an upstream research pass (reuses the MVP-0 adapter)."""

    def __init__(self, report_type: str = "subtopic_report", retrieval: Any | None = None) -> None:
        self._report_type = report_type
        self._retrieval = retrieval

    async def __call__(
        self, question: str, parent_query: str, emit: EmitEvent, sources: tuple[str, ...] = ("web",), user_id: str = ""
    ) -> ResearchResult:
        from researchflow.adapters.gpt_researcher import GPTResearcherAdapter  # noqa: PLC0415

        vector_store = None
        if "local" in sources and self._retrieval is not None:
            from researchflow.adapters.vector_store import HybridVectorStore  # noqa: PLC0415

            vector_store = HybridVectorStore(self._retrieval, user_id)
        adapter = GPTResearcherAdapter(parent_query=parent_query, vector_store=vector_store)
        return await adapter.run(
            ResearchRequest(query=question, report_type=self._report_type, report_source="web", sources=sources), emit
        )


class Orchestrator:
    def __init__(
        self,
        *,
        settings: Settings,
        repo: TaskRepository,
        llm: StructuredLLM | None = None,
        tools: ToolBox | None = None,
        research_subquery: Any | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        retrieval: Any | None = None,
        cache: Any | None = None,
        skills: Any | None = None,  # SkillStack: registry + policy + executor factory
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._costs = CostTracker()
        self._cache = cache
        self._skills = skills
        self._llm = llm or self._cached_llm(UpstreamStructuredLLM(cost_callback=self._costs), settings)
        self._retrieval = retrieval
        self._tools = tools  # None: a per-run toolbox is built so local_search knows the user
        self._research_subquery = research_subquery or SubQuestionResearcher(retrieval=retrieval)
        self._checkpointer = checkpointer
        self.router = WorkflowRouter(settings, self._llm)

    @property
    def can_resume(self) -> bool:
        return self._checkpointer is not None

    async def has_checkpoint(self, run_id: str) -> bool:
        if self._checkpointer is None:
            return False
        try:
            tuple_ = await self._checkpointer.aget_tuple({"configurable": {"thread_id": run_id}})
        except Exception:
            logger.warning("checkpoint lookup failed", extra={"run_id": run_id}, exc_info=True)
            return False
        return tuple_ is not None

    async def run(
        self,
        *,
        task_id: str,
        run_id: str,
        user_id: str,
        query: str,
        requested_workflow: str,
        emit: EmitEvent,
        sources: tuple[str, ...] = ("web",),
    ) -> ResearchResult:
        decision = await self.router.decide(query, requested_workflow)
        await self._repo.update_route(run_id, decision.workflow, decision.reason, decision.confidence, decision.degraded_from)
        await emit(
            "workflow.selected",
            {
                "workflow": decision.workflow,
                "reason": decision.reason,
                "confidence": decision.confidence,
                "degraded_from": decision.degraded_from,
            },
        )

        context = self._context(task_id, run_id, user_id, query, emit, sources)

        graph = GRAPH_BUILDERS[decision.workflow]().compile(checkpointer=self._checkpointer)
        state = await graph.ainvoke(
            {"task_id": task_id, "run_id": run_id, "user_id": user_id, "query": query, "workflow_type": decision.workflow},
            config={"configurable": {"thread_id": run_id}, "recursion_limit": self._recursion_limit()},
            context={"rf": context},
            **self._durability(),
        )

        await self._repo.set_iterations(run_id, int(state.get("iterations", 0)))
        return self._result(state)

    async def resume(
        self,
        *,
        run_id: str,
        emit: EmitEvent,
        workflow: str,
        query: str,
        task_id: str,
        user_id: str,
        sources: tuple[str, ...] = ("web",),
    ) -> ResearchResult:
        """Continue a run from its last checkpoint; completed steps are not re-executed."""
        if self._checkpointer is None:
            raise RuntimeError("resume requires a checkpointer")
        context = self._context(task_id, run_id, user_id, query, emit, sources)
        graph = GRAPH_BUILDERS[workflow]().compile(checkpointer=self._checkpointer)
        state = await graph.ainvoke(
            None,  # None resumes from the stored checkpoint for this thread_id
            config={"configurable": {"thread_id": run_id}, "recursion_limit": self._recursion_limit()},
            context={"rf": context},
            **self._durability(),
        )
        return self._result(state)

    def _context(
        self, task_id: str, run_id: str, user_id: str, query: str, emit: EmitEvent, sources: tuple[str, ...]
    ) -> RunContext:
        tools = self._tools or self._cached_tools(UpstreamToolBox(retrieval=self._retrieval, user_id=user_id), user_id)
        executor, router = (None, None)
        if self._skills is not None:
            executor, router = self._skills.for_run(tools, self._llm)
        return RunContext(
            task_id=task_id,
            run_id=run_id,
            user_id=user_id,
            query=query,
            sources=sources,
            repo=self._repo,
            emit=emit,
            budget=Budget.from_settings(self._settings),
            tools=tools,
            llm=self._llm,
            research_subquery=self._research_subquery,
            costs=self._costs,
            parallel_slots=asyncio.Semaphore(self._settings.max_parallel_steps),
            skills=executor,
            skill_router=router,
        )

    def _cached_llm(self, llm: Any, settings: Settings) -> Any:
        if self._cache is None:
            return llm
        import os  # noqa: PLC0415

        from researchflow.cache.llm_cache import CachedStructuredLLM  # noqa: PLC0415

        return CachedStructuredLLM(llm, self._cache, settings, model=os.environ.get("FAST_LLM", "unknown"))

    def _cached_tools(self, tools: Any, user_id: str) -> Any:
        if self._cache is None:
            return tools
        from researchflow.cache.tool_cache import CachedToolBox  # noqa: PLC0415

        return CachedToolBox(tools, self._cache, self._settings, user_id=user_id)

    def _durability(self) -> dict[str, Any]:
        """Persist each task's writes as it finishes, so a kill mid-superstep does not
        lose completed sub-questions (the default "async" mode can)."""
        return {"durability": "sync"} if self._checkpointer is not None else {}

    def _result(self, state: dict[str, Any]) -> ResearchResult:
        """A run with no usable evidence is a failure, not an empty success."""
        step_results = state.get("step_results", [])
        if step_results and not any(r["status"] == "succeeded" for r in step_results):
            reasons = "; ".join(r.get("error", "no result") for r in step_results)[:300]
            raise RuntimeError(f"every sub-question failed: {reasons}")
        report = state.get("report_markdown", "")
        if not report.strip():
            raise RuntimeError("workflow produced no report")
        # Total cost = our orchestration calls (router/planner/agent) + what the
        # upstream research passes reported for each sub-question.
        total_cost = self._costs.total_usd + float(state.get("upstream_cost_usd", 0.0))
        return ResearchResult(
            report_markdown=report,
            source_urls=sorted(set(state.get("source_urls", []))),
            cost_usd=total_cost or None,
        )

    def _recursion_limit(self) -> int:
        # Each ReAct turn costs two supersteps (agent + tool); leave room for finalize.
        return max(10, self._settings.max_react_iterations * 2 + 6)
