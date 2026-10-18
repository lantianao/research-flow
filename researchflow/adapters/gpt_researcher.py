from typing import Any

from researchflow.adapters.research import EmitEvent, ResearchRequest, ResearchResult

MAX_PROGRESS_CHARS = 500


class _EventSocket:
    """Duck-typed stand-in for the upstream `websocket`: upstream only calls `send_json`."""

    def __init__(self, emit: EmitEvent) -> None:
        self._emit = emit

    async def send_json(self, data: dict[str, Any]) -> None:
        message_type = data.get("type")
        output = data.get("output")
        if message_type == "report" and isinstance(output, str):
            await self._emit("report.delta", {"delta": output})
        elif message_type == "logs":
            text = output if isinstance(output, str) else str(output)
            await self._emit("research.progress", {"kind": data.get("content"), "message": text[:MAX_PROGRESS_CHARS]})
        # Other upstream message types (images, path, ...) are not part of the event contract.


class GPTResearcherAdapter:
    """Runs upstream `GPTResearcher` and maps its websocket output to ResearchFlow events.

    With `parent_query` set it researches a sub-question of a larger task, the way
    `multi_agents/agents/researcher.py:run_subtopic_research` does.
    """

    def __init__(self, parent_query: str = "", vector_store: Any | None = None) -> None:
        self._parent_query = parent_query
        self._vector_store = vector_store

    async def run(self, request: ResearchRequest, emit: EmitEvent) -> ResearchResult:
        from gpt_researcher import GPTResearcher  # heavy import; keep it out of module import time

        report_source = self._report_source(request)
        researcher = GPTResearcher(
            query=request.query,
            report_type=request.report_type,
            report_source=report_source,
            parent_query=self._parent_query,
            vector_store=self._vector_store if report_source != "web" else None,
            websocket=_EventSocket(emit),
            verbose=False,
        )
        await emit(
            "research.started",
            {"query": request.query, "report_type": request.report_type, "report_source": report_source},
        )
        await researcher.conduct_research()
        report = await researcher.write_report()
        await emit("research.completed", {"query": request.query, "report_chars": len(report)})
        return ResearchResult(
            report_markdown=report,
            source_urls=[str(url) for url in researcher.get_source_urls()],
            cost_usd=researcher.get_costs(),
        )

    def _report_source(self, request: ResearchRequest) -> str:
        """Map requested sources onto the upstream report_source values.

        "local" uses `langchain_vectorstore`, which makes upstream run its whole
        research loop on our Hybrid RAG index; "hybrid" additionally searches the web.
        """
        wants_local = "local" in request.sources and self._vector_store is not None
        wants_web = "web" in request.sources
        if wants_local and wants_web:
            return "hybrid"
        if wants_local:
            return "langchain_vectorstore"
        return request.report_source
