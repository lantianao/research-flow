"""ReAct tools, both read-only and idempotent, built on upstream capabilities.

- `web_search` -> GPTResearcher.quick_search (configured retrievers)
- `fetch_page` -> upstream scrape_urls, behind the upstream SSRF guard

Tool failures are returned as ToolOutcome(status="failed"/"rejected"), never raised:
the graph records them and lets the agent try something else.
"""
import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

logger = logging.getLogger(__name__)

MAX_SEARCH_RESULTS = 5
MAX_SNIPPET_CHARS = 500
MAX_PAGE_CHARS = 4000


@dataclass(frozen=True)
class ToolOutcome:
    status: str  # succeeded | failed | rejected
    content: str
    source_urls: list[str] = field(default_factory=list)
    error_code: str | None = None


class ToolBox(Protocol):
    async def web_search(self, query: str) -> ToolOutcome: ...

    async def fetch_page(self, url: str) -> ToolOutcome: ...

    async def local_search(self, query: str) -> ToolOutcome: ...


class UpstreamToolBox:
    def __init__(self, retrieval: Any | None = None, user_id: str = "") -> None:
        """`retrieval` is a RetrievalService; without it local_search is unavailable."""
        self._retrieval = retrieval
        self._user_id = user_id

    async def local_search(self, query: str) -> ToolOutcome:
        if self._retrieval is None:
            return ToolOutcome(
                status="rejected", content="No knowledge base is configured.", error_code="LOCAL_SEARCH_UNAVAILABLE"
            )
        try:
            evidence = await self._retrieval.search(query, self._user_id)
        except Exception as exc:
            logger.warning("local_search failed", exc_info=True)
            return ToolOutcome(status="failed", content=f"{type(exc).__name__}: {exc}"[:200], error_code="TOOL_FAILED")
        if not evidence:
            return ToolOutcome(status="succeeded", content="No matching passages in the knowledge base.")
        blocks, sources = [], []
        for index, item in enumerate(evidence, 1):
            label = item.heading_path or item.title or item.document_id
            page = f", p.{item.page}" if item.page else ""
            blocks.append(f"[{index}] {label}{page}\n{item.text[:MAX_SNIPPET_CHARS]}")
            sources.append(item.source or item.document_id)
        return ToolOutcome(status="succeeded", content="\n\n".join(blocks), source_urls=sources)

    async def web_search(self, query: str) -> ToolOutcome:
        from gpt_researcher import GPTResearcher  # noqa: PLC0415

        try:
            researcher = GPTResearcher(query=query, report_type="research_report", verbose=False)
            results = await researcher.quick_search(query=query)
        except Exception as exc:
            logger.warning("web_search failed", exc_info=True)
            return ToolOutcome(status="failed", content=f"{type(exc).__name__}: {exc}"[:200], error_code="TOOL_FAILED")

        lines, urls = [], []
        for index, result in enumerate(list(results or [])[:MAX_SEARCH_RESULTS], 1):
            if not isinstance(result, dict):
                continue
            url = result.get("href") or result.get("url") or ""
            body = (result.get("body") or result.get("content") or "")[:MAX_SNIPPET_CHARS]
            lines.append(f"[{index}] {result.get('title', '')} ({url})\n{body}")
            if url:
                urls.append(url)
        if not lines:
            return ToolOutcome(status="succeeded", content="No results.", source_urls=[])
        return ToolOutcome(status="succeeded", content="\n\n".join(lines), source_urls=urls)

    async def fetch_page(self, url: str) -> ToolOutcome:
        from gpt_researcher.actions.web_scraping import scrape_urls  # noqa: PLC0415
        from gpt_researcher.config.config import Config  # noqa: PLC0415
        from gpt_researcher.utils.url_security import UnsafeURLError, validate_url  # noqa: PLC0415
        from gpt_researcher.utils.workers import WorkerPool  # noqa: PLC0415

        try:
            safe_url = validate_url(url)
        except (UnsafeURLError, ValueError) as exc:
            return ToolOutcome(status="rejected", content=str(exc)[:200], error_code="UNSAFE_URL")

        try:
            cfg = Config()
            scraped, _ = await scrape_urls([safe_url], cfg, WorkerPool(max_workers=1))
        except Exception as exc:
            logger.warning("fetch_page failed", exc_info=True)
            return ToolOutcome(status="failed", content=f"{type(exc).__name__}: {exc}"[:200], error_code="TOOL_FAILED")

        content = ""
        for item in scraped or []:
            if isinstance(item, dict):
                content = (item.get("raw_content") or item.get("content") or "")[:MAX_PAGE_CHARS]
                break
        if not content:
            return ToolOutcome(status="failed", content="Page returned no readable content.", error_code="EMPTY_PAGE")
        return ToolOutcome(status="succeeded", content=content, source_urls=[safe_url])


TOOL_SPECS: dict[str, dict[str, Any]] = {
    "web_search": {
        "description": "Search the web for a question or keyword phrase. Returns titles, snippets and URLs.",
        "arguments": {"query": "str"},
    },
    "fetch_page": {
        "description": "Fetch the readable text of one URL found via web_search. Public URLs only.",
        "arguments": {"url": "str"},
    },
    "local_search": {
        "description": "Search the user's uploaded documents (hybrid dense + BM25 retrieval).",
        "arguments": {"query": "str"},
    },
}
