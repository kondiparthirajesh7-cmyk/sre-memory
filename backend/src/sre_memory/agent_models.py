"""Pydantic models and strict JSON schema for the two-phase Groq IncidentBrief agent."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sre_memory.models import FailureFamily, ServiceName, ServiceOwnership, Severity
from sre_memory.ranking import ConfidenceLevel, SignalBreakdown

MemoryStatus = Literal["ok", "unavailable", "no_match"]


class ToolCallTrace(BaseModel):
    """Observability record for one tool invocation during Phase A."""

    model_config = ConfigDict(extra="forbid")

    tool_name: str
    valid: bool
    latency_ms: float
    error: str | None = None


class AgentTrace(BaseModel):
    """Per-request telemetry logged and attached to every IncidentBrief."""

    model_config = ConfigDict(extra="forbid")

    trace_id: str
    model: str
    total_latency_ms: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    retries: int = 0
    tool_calls: list[ToolCallTrace] = Field(default_factory=list)


class BriefSimilarIncident(BaseModel):
    """Past incident match with deterministic score and breakdown from Step 4."""

    model_config = ConfigDict(extra="forbid")

    incident_id: str
    title: str
    service: ServiceName
    root_cause_family: FailureFamily
    score: float
    signals: SignalBreakdown
    reasons: list[str]


class RootCauseHypothesis(BaseModel):
    """Grounded hypothesis citing real retrieved incident IDs."""

    model_config = ConfigDict(extra="forbid")

    family: FailureFamily
    explanation: str
    evidence_ids: list[str]


class BriefRemediationStep(BaseModel):
    """Deterministically ranked remediation step merged with an optional LLM rationale."""

    model_config = ConfigDict(extra="forbid")

    action_id: str
    description: str
    smoothed_success_rate: float
    weighted_score: float
    raw_count_label: str
    worked_count: int
    partial_count: int
    failed_count: int
    not_tried_count: int
    attempts: int
    supporting_incident_ids: list[str]
    rationale: str


class BriefFailedStep(BaseModel):
    """Historical runbook step that failed in similar incidents."""

    model_config = ConfigDict(extra="forbid")

    action_id: str
    failed_count: int
    attempts: int
    raw_count_label: str
    warning: str
    supporting_incident_ids: list[str]


class IncidentBrief(BaseModel):
    """Final safety-checked incident brief returned to the engineer.

    All ranking numbers, success rates, raw counts, and confidence come deterministically
    from Step 4. The LLM contributes explanations only. Remediation is strictly human-only.
    """

    model_config = ConfigDict(extra="forbid")

    likely_service: ServiceName
    severity: Severity
    summary: str
    similar_incidents: list[BriefSimilarIncident]
    root_cause_hypotheses: list[RootCauseHypothesis]
    ranked_remediation: list[BriefRemediationStep]
    failed_runbook_steps: list[BriefFailedStep]
    owner: ServiceOwnership | None = None
    confidence: ConfidenceLevel
    confidence_reason: str
    questions: list[str]
    evidence_ids: list[str]
    human_approval_required: Literal[True] = True
    memory_status: MemoryStatus
    degraded: bool = False
    degraded_reason: str | None = None
    trace: AgentTrace


class LLMHypothesisDraft(BaseModel):
    """Hypothesis text emitted by Groq in Phase B."""

    model_config = ConfigDict(extra="forbid")

    family: FailureFamily
    explanation: str = Field(min_length=1)
    evidence_ids: list[str]


class LLMActionRationale(BaseModel):
    """Per-action explanation emitted by Groq (never changes score or order)."""

    model_config = ConfigDict(extra="forbid")

    action_id: str = Field(min_length=1)
    rationale: str = Field(min_length=1)


class LLMFailedStepWarning(BaseModel):
    """Per-failed-action caution emitted by Groq."""

    model_config = ConfigDict(extra="forbid")

    action_id: str = Field(min_length=1)
    warning: str = Field(min_length=1)


class LLMExplanationPayload(BaseModel):
    """Strict Phase B JSON schema produced by Groq (no tools, no numbers/ranking fields)."""

    model_config = ConfigDict(extra="forbid")

    severity: Severity
    summary: str = Field(min_length=1)
    root_cause_hypotheses: list[LLMHypothesisDraft]
    remediation_rationales: list[LLMActionRationale]
    failed_step_warnings: list[LLMFailedStepWarning]
    questions: list[str]
    evidence_ids: list[str]


def build_strict_explanation_schema() -> dict[str, Any]:
    """Return a Groq strict-mode compliant JSON schema for LLMExplanationPayload."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "incident_brief_explanation",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["SEV1", "SEV2", "SEV3"]},
                    "summary": {"type": "string"},
                    "root_cause_hypotheses": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "family": {
                                    "type": "string",
                                    "enum": [
                                        "redis_pool_exhaustion",
                                        "bad_deploy",
                                        "db_lock_contention",
                                        "expired_certificate",
                                        "queue_backlog",
                                        "memory_leak",
                                    ],
                                },
                                "explanation": {"type": "string"},
                                "evidence_ids": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["family", "explanation", "evidence_ids"],
                            "additionalProperties": False,
                        },
                    },
                    "remediation_rationales": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "action_id": {"type": "string"},
                                "rationale": {"type": "string"},
                            },
                            "required": ["action_id", "rationale"],
                            "additionalProperties": False,
                        },
                    },
                    "failed_step_warnings": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "action_id": {"type": "string"},
                                "warning": {"type": "string"},
                            },
                            "required": ["action_id", "warning"],
                            "additionalProperties": False,
                        },
                    },
                    "questions": {"type": "array", "items": {"type": "string"}},
                    "evidence_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": [
                    "severity",
                    "summary",
                    "root_cause_hypotheses",
                    "remediation_rationales",
                    "failed_step_warnings",
                    "questions",
                    "evidence_ids",
                ],
                "additionalProperties": False,
            },
        },
    }
