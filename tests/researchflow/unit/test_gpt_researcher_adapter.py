from typing import Any

import pytest

from researchflow.adapters.gpt_researcher import MAX_PROGRESS_CHARS, GPTResearcherAdapter
from researchflow.adapters.research import ResearchRequest


class FakeGPTResearcher:
    instances: list["FakeGPTResearcher"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.websocket = kwargs["websocket"]
        FakeGPTResearcher.instances.append(self)

    async def conduct_research(self) -> None:
        await self.websocket.send_json({"type": "logs", "content": "starting_research", "output": "x" * 1000})
        await self.websocket.send_json({"type": "images", "content": "selected_images", "output": "[]"})

    async def write_report(self) -> str:
        await self.websocket.send_json({"type": "report", "output": "# Title\n"})
        return "# Title\nbody"

    def get_source_urls(self) -> list[str]:
        return ["https://example.com"]

    def get_costs(self) -> float:
        return 0.02


async def test_maps_upstream_output_to_events(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gpt_researcher.GPTResearcher", FakeGPTResearcher)
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        emitted.append((event_type, payload))

    result = await GPTResearcherAdapter().run(ResearchRequest("q", "research_report", "web"), emit)

    kwargs = FakeGPTResearcher.instances[-1].kwargs
    assert (kwargs["query"], kwargs["report_type"], kwargs["report_source"]) == ("q", "research_report", "web")
    assert [name for name, _ in emitted] == [
        "step.started",
        "research.progress",
        "step.completed",
        "step.started",
        "report.delta",
        "step.completed",
    ]
    progress = emitted[1][1]
    assert progress["kind"] == "starting_research"
    assert len(progress["message"]) == MAX_PROGRESS_CHARS
    assert emitted[4][1] == {"delta": "# Title\n"}
    assert result.report_markdown == "# Title\nbody"
    assert result.source_urls == ["https://example.com"]
    assert result.cost_usd == 0.02
