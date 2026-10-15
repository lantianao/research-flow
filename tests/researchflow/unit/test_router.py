"""Router order: explicit -> rules -> classifier -> default, with degradation (DESIGN §9)."""
import pytest

from researchflow.errors import RFError
from researchflow.orchestration.router import WorkflowRouter
from tests.researchflow.conftest import FakeLLM, make_settings


def _router(tmp_path, llm: FakeLLM, **overrides) -> WorkflowRouter:
    return WorkflowRouter(make_settings(tmp_path, **overrides), llm)


async def test_explicit_choice_wins_without_asking_the_model(tmp_path):
    llm = FakeLLM()
    decision = await _router(tmp_path, llm).decide("compare a and b", requested="react")
    assert decision.workflow == "react"
    assert llm.calls == []


async def test_explicit_disabled_workflow_is_rejected(tmp_path):
    router = _router(tmp_path, FakeLLM(), ENABLED_WORKFLOWS="plan_execute")
    with pytest.raises(RFError) as excinfo:
        await router.decide("q", requested="react")
    assert excinfo.value.status_code == 422
    assert "not enabled" in excinfo.value.message


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Compare Redis Streams and Kafka", "plan_execute"),
        ("对比 Qdrant 和 Milvus 的检索性能", "plan_execute"),
        ("Write a survey of agent frameworks", "plan_execute"),
        ("What is a Redis Stream?", "react"),
        ("什么是向量数据库", "react"),
    ],
)
async def test_rules_decide_obvious_cases_without_the_model(tmp_path, query, expected):
    llm = FakeLLM()
    decision = await _router(tmp_path, llm).decide(query)
    assert decision.workflow == expected
    assert decision.reason.startswith("rule:")
    assert llm.calls == []


async def test_classifier_decides_the_rest(tmp_path):
    llm = FakeLLM(responses=[{"workflow": "react", "confidence": 0.82, "reasons": ["single entity", "one lookup"]}])
    decision = await _router(tmp_path, llm).decide("Redis Streams consumer group semantics in 7.4")
    assert (decision.workflow, decision.confidence) == ("react", 0.82)
    assert decision.reason == "single entity; one lookup"


async def test_low_confidence_falls_back_to_plan_execute(tmp_path):
    llm = FakeLLM(responses=[{"workflow": "react", "confidence": 0.2, "reasons": ["unsure"]}])
    decision = await _router(tmp_path, llm).decide("Redis Streams consumer group semantics in 7.4")
    assert decision.workflow == "plan_execute"
    assert "low confidence" in decision.reason


async def test_classifier_failure_falls_back_instead_of_raising(tmp_path):
    llm = FakeLLM(responses=[None])
    decision = await _router(tmp_path, llm).decide("Redis Streams consumer group semantics in 7.4")
    assert decision.workflow == "plan_execute"
    assert "classifier unavailable" in decision.reason


async def test_unknown_workflow_from_classifier_falls_back(tmp_path):
    llm = FakeLLM(responses=[{"workflow": "reflective", "confidence": 0.99}])
    decision = await _router(tmp_path, llm).decide("Redis Streams consumer group semantics in 7.4")
    assert decision.workflow == "plan_execute"
    assert "unknown workflow" in decision.reason


async def test_disabled_target_degrades_and_is_recorded(tmp_path):
    """A rule may pick react while only plan_execute is enabled: degrade, don't fail."""
    decision = await _router(tmp_path, FakeLLM(), ENABLED_WORKFLOWS="plan_execute").decide("What is a Redis Stream?")
    assert decision.workflow == "plan_execute"
    assert decision.degraded_from == "react"
    assert "not enabled" in decision.reason
