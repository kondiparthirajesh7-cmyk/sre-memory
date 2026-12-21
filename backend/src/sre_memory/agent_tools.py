"""Phase A tool schemas, argument validation, and safe dispatcher for the Groq agent."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sre_memory.agent_models import ToolCallTrace
from sre_memory.models import ServiceName, ServiceOwnership
from sre_memory.ranking import AlertQuery, AnalysisResult, analyze_incident

if TYPE_CHECKING:
    from sre_memory.ledger import SQLiteLedger
    from sre_memory.memory_store import MemoryStoreProtocol

TOOL_NAMES: tuple[str, ...] = (
    "search_similar_incidents",
    "get_remediation_history",
    "get_service_owner",
    "reflect_on_pattern",
)

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_similar_incidents",
            "description": (
                "Search Hindsight using Step 4 dual-pass recall and deterministic scoring."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {
                        "type": "string",
                        "enum": [
                            "payments-api",
                            "auth-service",
                            "orders-worker",
                            "search-api",
                        ],
                    },
                    "query": {"type": "string"},
                },
                "required": ["service", "query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_remediation_history",
            "description": (
                "Return deterministic remediation rankings and raw outcome counts "
                "for the matched incidents."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "incident_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    }
                },
                "required": ["incident_ids"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_service_owner",
            "description": "Look up team ownership, Slack channel, and on-call rotation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {
                        "type": "string",
                        "enum": [
                            "payments-api",
                            "auth-service",
                            "orders-worker",
                            "search-api",
                        ],
                    }
                },
                "required": ["service"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reflect_on_pattern",
            "description": "Ask Hindsight reflect to summarize recurring patterns for a service.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {
                        "type": "string",
                        "enum": [
                            "payments-api",
                            "auth-service",
                            "orders-worker",
                            "search-api",
                        ],
                    },
                    "question": {"type": "string"},
                },
                "required": ["service", "question"],
                "additionalProperties": False,
            },
        },
    },
]


class SearchSimilarArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service: ServiceName
    query: str = Field(min_length=1)


class RemediationHistoryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    incident_ids: list[str]


class ServiceOwnerArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service: ServiceName


class ReflectPatternArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service: ServiceName
    question: str = Field(min_length=1)


class AgentToolRunner:
    """Executes allow-listed read-only tools with strict argument validation."""

    def __init__(
        self,
        store: MemoryStoreProtocol,
        ledger: SQLiteLedger,
        services: list[ServiceOwnership],
        base_query: AlertQuery,
        base_analysis: AnalysisResult,
        secret_to_redact: str | None = None,
    ) -> None:
        self._store = store
        self._ledger = ledger
        self._services = {svc.service: svc for svc in services}
        self._base_query = base_query
        self._base_analysis = base_analysis
        self._secret = secret_to_redact
        self.tool_traces: list[ToolCallTrace] = []

    async def execute(self, name: str, raw_arguments: str) -> tuple[str, bool]:
        """Validate and run one tool call. Returns `(json_content, is_valid)`."""
        start = time.perf_counter()
        if name not in TOOL_NAMES:
            latency = round((time.perf_counter() - start) * 1000.0, 2)
            err = f"Unknown tool '{name}'. Allowed tools: {', '.join(TOOL_NAMES)}."
            self.tool_traces.append(
                ToolCallTrace(tool_name=name, valid=False, latency_ms=latency, error=err)
            )
            return json.dumps({"error": err}), False

        try:
            parsed = json.loads(raw_arguments)
            if not isinstance(parsed, dict):
                raise ValueError("Tool arguments must be a JSON object.")
        except Exception as exc:
            latency = round((time.perf_counter() - start) * 1000.0, 2)
            err = f"Invalid JSON arguments for '{name}': {exc}"
            self.tool_traces.append(
                ToolCallTrace(tool_name=name, valid=False, latency_ms=latency, error=err)
            )
            return json.dumps({"error": err}), False

        try:
            if name == "search_similar_incidents":
                args_search = SearchSimilarArgs.model_validate(parsed)
                query = AlertQuery(
                    service=args_search.service,
                    title=self._base_query.title,
                    summary=args_search.query,
                    untrusted_logs=self._base_query.untrusted_logs,
                    untrusted_slack_thread=self._base_query.untrusted_slack_thread,
                )
                analysis = await analyze_incident(query, self._store, self._ledger)
                payload: dict[str, Any] = {
                    "status": analysis.status,
                    "confidence": analysis.confidence,
                    "matches": [
                        {
                            "incident_id": m.incident_id,
                            "title": m.title,
                            "root_cause_family": m.root_cause_family,
                            "score": m.score,
                            "reasons": m.reasons,
                        }
                        for m in analysis.matches
                    ],
                }
            elif name == "get_remediation_history":
                args_hist = RemediationHistoryArgs.model_validate(parsed)
                allowed_ids = {m.incident_id for m in self._base_analysis.matches}
                requested = set(args_hist.incident_ids) if args_hist.incident_ids else allowed_ids
                recs = [
                    {
                        "action_id": r.action_id,
                        "raw_count_label": r.raw_count_label,
                        "smoothed_success_rate": r.smoothed_success_rate,
                        "weighted_score": r.weighted_score,
                        "supporting_incident_ids": r.supporting_incident_ids,
                    }
                    for r in self._base_analysis.recommendations
                    if not requested or (set(r.supporting_incident_ids) & requested)
                ]
                payload = {"recommendations": recs}
            elif name == "get_service_owner":
                args_owner = ServiceOwnerArgs.model_validate(parsed)
                owner = self._services.get(args_owner.service)
                payload = {"owner": owner.model_dump(mode="json") if owner else None}
            else:
                args_reflect = ReflectPatternArgs.model_validate(parsed)
                ref = await self._store.reflect(
                    query=args_reflect.question,
                    tags=[f"service:{args_reflect.service}"],
                    tags_match="all",
                )
                payload = {"text": ref.text, "abstained": ref.abstained}

            latency = round((time.perf_counter() - start) * 1000.0, 2)
            self.tool_traces.append(ToolCallTrace(tool_name=name, valid=True, latency_ms=latency))
            return json.dumps(payload), True
        except ValidationError as exc:
            latency = round((time.perf_counter() - start) * 1000.0, 2)
            err = f"Invalid arguments for '{name}': {exc.error_count()} validation error(s)."
            self.tool_traces.append(
                ToolCallTrace(tool_name=name, valid=False, latency_ms=latency, error=err)
            )
            return json.dumps({"error": err}), False
        except Exception as exc:
            latency = round((time.perf_counter() - start) * 1000.0, 2)
            msg = str(exc)
            if self._secret:
                msg = msg.replace(self._secret, "[REDACTED]")
            err = f"Tool '{name}' failed: {exc.__class__.__name__}: {msg}"
            self.tool_traces.append(
                ToolCallTrace(tool_name=name, valid=False, latency_ms=latency, error=err)
            )
            return json.dumps({"error": err}), False
