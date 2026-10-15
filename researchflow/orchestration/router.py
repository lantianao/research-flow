"""Adaptive workflow router (DESIGN §9).

Order: explicit choice -> rules -> LLM classifier -> plan_execute fallback.
Every decision records why, so routing can be audited and evaluated later.
"""
import logging
import re
from dataclasses import dataclass

from researchflow.adapters.llm import StructuredLLM
from researchflow.config import Settings
from researchflow.errors import ErrorCode, RFError

logger = logging.getLogger(__name__)

DEFAULT_WORKFLOW = "plan_execute"

CLASSIFIER_SYSTEM = """Classify a research request into a workflow.

- "react": a single fact or definition, answerable with one or two searches
- "plan_execute": needs several sub-questions, comparisons, multiple entities, or a structured report

Reply with JSON only:
{"workflow": "react" | "plan_execute", "confidence": 0.0-1.0, "reasons": ["..."]}"""

# Cheap, explainable signals; the classifier handles everything else.
_COMPARISON = re.compile(r"\b(compare|versus|vs\.?|difference|tradeoffs?|pros and cons)\b|对比|比较|区别", re.I)
_STRUCTURED = re.compile(r"\b(survey|overview|landscape|report|deep dive|analy[sz]e)\b|综述|调研|分析报告", re.I)
_SIMPLE = re.compile(r"^(what|who|when|where|which|how many|how much|is|are|does|did)\b|^什么是|^谁是", re.I)


@dataclass(frozen=True)
class RouteDecision:
    workflow: str
    reason: str
    confidence: float | None = None
    degraded_from: str | None = None


class WorkflowRouter:
    def __init__(self, settings: Settings, llm: StructuredLLM) -> None:
        self._settings = settings
        self._llm = llm

    @property
    def enabled(self) -> tuple[str, ...]:
        return self._settings.workflows()

    def validate(self, requested: str) -> None:
        """Reject an explicitly requested workflow that is not enabled (API returns 422)."""
        if requested != "auto" and requested not in self.enabled:
            raise RFError(
                422,
                ErrorCode.INVALID_REQUEST,
                f"workflow_type '{requested}' is not enabled; available: {', '.join(self.enabled)}",
            )

    async def decide(self, query: str, requested: str = "auto") -> RouteDecision:
        if requested != "auto":
            self.validate(requested)
            return RouteDecision(requested, "explicitly requested by the client")

        rule = self._rule(query)
        if rule is not None:
            return self._enable(rule)

        payload = await self._llm.json(CLASSIFIER_SYSTEM, f"Request: {query}", max_tokens=300)
        if payload is None:
            logger.info("router classifier unavailable, using default", extra={"workflow": DEFAULT_WORKFLOW})
            return self._enable(RouteDecision(DEFAULT_WORKFLOW, "classifier unavailable, default workflow"))

        workflow = payload.get("workflow")
        confidence = payload.get("confidence")
        confidence = float(confidence) if isinstance(confidence, int | float) else None
        reasons = payload.get("reasons")
        reason = "; ".join(str(r) for r in reasons[:3]) if isinstance(reasons, list) and reasons else "classifier"

        if workflow not in ("react", "plan_execute"):
            return self._enable(RouteDecision(DEFAULT_WORKFLOW, f"classifier returned an unknown workflow: {workflow}"))
        if confidence is not None and confidence < self._settings.router_confidence_threshold:
            return self._enable(
                RouteDecision(DEFAULT_WORKFLOW, f"low confidence ({confidence:.2f}) for {workflow}: {reason}", confidence)
            )
        return self._enable(RouteDecision(str(workflow), reason, confidence))

    def _rule(self, query: str) -> RouteDecision | None:
        if _COMPARISON.search(query) or _STRUCTURED.search(query):
            return RouteDecision("plan_execute", "rule: comparison or structured research requested", 1.0)
        if len(query) <= 120 and _SIMPLE.search(query.strip()):
            return RouteDecision("react", "rule: short single-fact question", 1.0)
        return None

    def _enable(self, decision: RouteDecision) -> RouteDecision:
        """Fall back to an enabled workflow instead of failing the run (DESIGN §9)."""
        if decision.workflow in self.enabled:
            return decision
        target = DEFAULT_WORKFLOW if DEFAULT_WORKFLOW in self.enabled else self.enabled[0]
        return RouteDecision(
            target,
            f"{decision.reason}; {decision.workflow} is not enabled",
            decision.confidence,
            degraded_from=decision.workflow,
        )
