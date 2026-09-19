"""gpt-5.6-luna must be sent without a custom temperature and with reasoning_effort.

Covers the upstream change registered in docs/researchflow/UPSTREAM_CHANGES.md.
"""
from typing import Any

import pytest

from gpt_researcher.llm_provider.generic.base import (
    NO_SUPPORT_TEMPERATURE_MODELS,
    SUPPORT_REASONING_EFFORT_MODELS,
)
from gpt_researcher.utils import llm as llm_utils

MODEL = "gpt-5.6-luna"


class _FakeProvider:
    async def get_chat_response(self, messages: list[dict[str, str]], stream: bool, websocket: Any, **kwargs: Any) -> str:
        return "ok"


def test_model_registered_in_both_lists() -> None:
    assert MODEL in NO_SUPPORT_TEMPERATURE_MODELS
    assert MODEL in SUPPORT_REASONING_EFFORT_MODELS


@pytest.mark.asyncio
async def test_create_chat_completion_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_get_llm(llm_provider: str, **kwargs: Any) -> _FakeProvider:
        captured["provider"] = llm_provider
        captured.update(kwargs)
        return _FakeProvider()

    monkeypatch.setattr(llm_utils, "get_llm", fake_get_llm)
    monkeypatch.delenv("LLM_KWARGS", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    response = await llm_utils.create_chat_completion(
        messages=[{"role": "user", "content": "hi"}],
        model=MODEL,
        temperature=0.4,
        max_tokens=1000,
        llm_provider="openai",
        reasoning_effort="high",
    )

    assert response == "ok"
    assert captured["provider"] == "openai"
    assert captured["model"] == MODEL
    assert captured["temperature"] is None
    assert captured["reasoning_effort"] == "high"
    assert captured["max_tokens"] == 1000
