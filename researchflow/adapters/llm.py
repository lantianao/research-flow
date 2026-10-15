"""Structured LLM calls for the router and planner.

Wraps the upstream `create_chat_completion` the same way
`multi_agents/agents/utils/llms.py:call_model` does (temperature 0 + json_repair),
so model/provider configuration keeps coming from the upstream Config.
"""
import logging
from collections.abc import Callable
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class StructuredLLM(Protocol):
    async def json(self, system: str, user: str, *, max_tokens: int = 1000) -> dict[str, Any] | None:
        """Return the parsed JSON object, or None when the model or parsing failed."""
        ...


class UpstreamStructuredLLM:
    """Uses the upstream fast LLM; callers must treat `None` as "degrade", not as an error."""

    def __init__(self, cost_callback: Callable[[float | None], None] | None = None, use_smart_llm: bool = False) -> None:
        self._cost_callback = cost_callback
        self._use_smart_llm = use_smart_llm

    async def json(self, system: str, user: str, *, max_tokens: int = 1000) -> dict[str, Any] | None:
        import json_repair  # noqa: PLC0415 - keep import cost out of module import
        from langchain_core.utils.json import parse_json_markdown  # noqa: PLC0415

        from gpt_researcher.config.config import Config  # noqa: PLC0415
        from gpt_researcher.utils.llm import create_chat_completion  # noqa: PLC0415

        cfg = Config()
        provider = cfg.smart_llm_provider if self._use_smart_llm else cfg.fast_llm_provider
        model = cfg.smart_llm_model if self._use_smart_llm else cfg.fast_llm_model
        try:
            response = await create_chat_completion(
                model=model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                temperature=0,
                max_tokens=max_tokens,
                llm_provider=provider,
                llm_kwargs=cfg.llm_kwargs,
                cost_callback=self._cost_callback,
            )
            parsed = parse_json_markdown(response, parser=json_repair.loads)
        except Exception:
            logger.warning("structured LLM call failed", exc_info=True)
            return None
        return parsed if isinstance(parsed, dict) else None
