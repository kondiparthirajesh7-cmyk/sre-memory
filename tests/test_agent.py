"""Fault-injection and prompt-injection tests for the two-phase Groq IncidentBrief agent.

Zero network calls and zero real API keys — uses a scripted fake GroqChatProtocol
plus InMemoryMemoryStore and SQLiteLedger.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from groq import APITimeoutError, BadRequestError, RateLimitError

from sre_memory.agent import IncidentBriefAgent
from sre_memory.agent_models import build_strict_explanation_schema
from sre_memory.dataset_validator import load_json_datasets
from sre_memory.ledger import SQLiteLedger
from sre_memory.memory_store import InMemoryMemoryStore
from sre_memory.ranking import AlertQuery
from sre_memory.seed_cli import seed_bank

if TYPE_CHECKING:
    from sre_memory.models import Incident, ServiceOwnership


def _usage(prompt: int = 100, completion: int = 40) -> SimpleNamespace:
    return SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
    )


def _text_response(content: str, prompt: int = 100, completion: int = 40) -> SimpleNamespace:
    msg = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=_usage(prompt, completion))


def _tool_response(
    calls: list[tuple[str, str, str]],
    prompt: int = 80,
    completion: int = 20,
) -> SimpleNamespace:
    tool_calls = [
        SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=args))
        for call_id, name, args in calls
    ]
    msg = SimpleNamespace(content=None, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=_usage(prompt, completion))


def _make_httpx_response(status_code: int) -> httpx.Response:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return httpx.Response(
        status_code=status_code, json={"error": {"message": "fault"}}, request=req
    )


class ScriptedGroqFake:
    """Fake GroqChatProtocol replaying scripted responses or exceptions."""

    def __init__(self, script: list[Any]) -> None:
        self._script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def create_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        self.calls.append(
            {
                "model": model,
                "messages": list(messages),
                "tools": tools,
                "response_format": response_format,
                "timeout": timeout,
            }
        )
        if not self._script:
            raise AssertionError("ScriptedGroqFake ran out of scripted responses.")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def aclose(self) -> None:
        return None


async def _seeded_fixtures() -> tuple[
    InMemoryMemoryStore, SQLiteLedger, list[ServiceOwnership], list[Incident]
]:
    store = InMemoryMemoryStore(bank_id="sre-memory-dev")
    await seed_bank(store, Path("data"), Path("eval"))
    seed_incidents, eval_incidents, services = load_json_datasets(Path("data"), Path("eval"))
    ledger = SQLiteLedger(":memory:")
    ledger.rebuild_from_seed(seed_incidents)
    return store, ledger, services, eval_incidents


def _eval_query(eval_incidents: list[Incident], eval_id: str) -> AlertQuery:
    ev = next(i for i in eval_incidents if i.incident_id == eval_id)
    return AlertQuery(
        service=ev.service,
        title=ev.title,
        summary=ev.alert.summary,
        untrusted_logs=ev.alert.untrusted_logs,
        untrusted_slack_thread=ev.alert.untrusted_slack_thread,
    )


def _valid_explanation_json(evidence_ids: list[str], action_ids: list[str]) -> str:
    return json.dumps(
        {
            "severity": "SEV1",
            "summary": "Matches historical Redis pool exhaustion after deploy.",
            "root_cause_hypotheses": [
                {
                    "family": "redis_pool_exhaustion",
                    "explanation": "Retry loop or tight cap saturated Redis connections.",
                    "evidence_ids": evidence_ids[:1],
                }
            ],
            "remediation_rationales": [
                {"action_id": aid, "rationale": f"Backed by history for {aid}."}
                for aid in action_ids
            ],
            "failed_step_warnings": [
                {"action_id": "restart_pods", "warning": "Pod restart only worked intermittently."}
            ]
            if "restart_pods" in action_ids
            else [],
            "questions": ["Are Redis wait queues climbing right now?"],
            "evidence_ids": evidence_ids,
        }
    )


def test_strict_json_schema_satisfies_groq_strict_mode() -> None:
    def _check_node(node: dict[str, Any]) -> None:
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False
            props = set(node.get("properties", {}))
            req = set(node.get("required", []))
            assert props == req
            for sub in node.get("properties", {}).values():
                _check_node(sub)
        elif node.get("type") == "array":
            _check_node(node["items"])

    schema = build_strict_explanation_schema()
    assert schema["type"] == "json_schema"
    assert schema["json_schema"]["strict"] is True
    _check_node(schema["json_schema"]["schema"])


async def test_two_phase_happy_path_and_trace_logging(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    store, ledger, services, eval_incidents = await _seeded_fixtures()
    try:
        query = _eval_query(eval_incidents, "EVAL-2001")
        fake_groq = ScriptedGroqFake(
            [
                _tool_response(
                    [
                        (
                            "call-1",
                            "search_similar_incidents",
                            json.dumps({"service": "payments-api", "query": "Redis pool"}),
                        ),
                        (
                            "call-2",
                            "get_remediation_history",
                            json.dumps({"incident_ids": ["INC-1042"]}),
                        ),
                        ("call-3", "get_service_owner", json.dumps({"service": "payments-api"})),
                        (
                            "call-4",
                            "reflect_on_pattern",
                            json.dumps({"service": "payments-api", "question": "What worked?"}),
                        ),
                    ]
                ),
                _text_response("Gathered evidence for payments-api Redis pool exhaustion."),
                _text_response(
                    _valid_explanation_json(
                        evidence_ids=["INC-1042", "INC-1011"],
                        action_ids=["rollback_deploy", "increase_redis_pool", "restart_pods"],
                    ),
                    prompt=250,
                    completion=90,
                ),
            ]
        )
        agent = IncidentBriefAgent(store, ledger, services, fake_groq)
        brief = await agent.generate_brief(query, trace_id="trace-happy-1")

        # Phase A calls have tools and NO response_format; Phase B has response_format and NO tools.
        assert fake_groq.calls[0]["tools"] is not None
        assert fake_groq.calls[0]["response_format"] is None
        assert fake_groq.calls[-1]["tools"] is None
        assert fake_groq.calls[-1]["response_format"]["type"] == "json_schema"

        assert brief.degraded is False
        assert brief.memory_status == "ok"
        assert brief.human_approval_required is True
        assert brief.owner is not None
        assert brief.owner.team == "Team Payments"
        assert brief.trace.trace_id == "trace-happy-1"
        assert brief.trace.total_tokens == 100 + 140 + 340
        assert len(brief.trace.tool_calls) == 4
        assert all(tc.valid for tc in brief.trace.tool_calls)

        # Deterministic numbers came verbatim from Step 4.
        by_action = {r.action_id: r for r in brief.ranked_remediation}
        assert by_action["restart_pods"].raw_count_label == "worked 1 of 3"
        assert any(f.action_id == "restart_pods" for f in brief.failed_runbook_steps)
        assert any("trace_id=trace-happy-1" in rec.message for rec in caplog.records)
    finally:
        ledger.close()


async def test_invalid_tool_args_and_unknown_tool_are_fed_back() -> None:
    store, ledger, services, eval_incidents = await _seeded_fixtures()
    try:
        query = _eval_query(eval_incidents, "EVAL-2001")
        fake_groq = ScriptedGroqFake(
            [
                _tool_response(
                    [
                        ("c1", "delete_database", json.dumps({})),
                        ("c2", "get_service_owner", "{not-json"),
                        ("c3", "get_service_owner", json.dumps({"service": "nonexistent-svc"})),
                    ]
                ),
                _text_response("Proceeding with available evidence."),
                _text_response(_valid_explanation_json(["INC-1042"], ["rollback_deploy"])),
            ]
        )
        agent = IncidentBriefAgent(store, ledger, services, fake_groq)
        brief = await agent.generate_brief(query)

        assert brief.degraded is False
        assert len(brief.trace.tool_calls) == 3
        assert all(not tc.valid for tc in brief.trace.tool_calls)
        tool_msgs = [m for m in fake_groq.calls[1]["messages"] if m.get("role") == "tool"]
        assert "Unknown tool" in tool_msgs[0]["content"]
        assert "Invalid JSON" in tool_msgs[1]["content"]
        assert "Invalid arguments" in tool_msgs[2]["content"]
    finally:
        ledger.close()


async def test_phase_a_iteration_cap() -> None:
    store, ledger, services, eval_incidents = await _seeded_fixtures()
    try:
        query = _eval_query(eval_incidents, "EVAL-2001")
        loop_call = _tool_response(
            [("c", "get_service_owner", json.dumps({"service": "payments-api"}))]
        )
        fake_groq = ScriptedGroqFake(
            [
                loop_call,
                loop_call,
                _text_response(_valid_explanation_json(["INC-1042"], ["rollback_deploy"])),
            ]
        )
        agent = IncidentBriefAgent(store, ledger, services, fake_groq, max_tool_iterations=2)
        brief = await agent.generate_brief(query)
        assert brief.degraded is False
        assert len(brief.trace.tool_calls) == 2
        assert len(fake_groq.calls) == 3
    finally:
        ledger.close()


@pytest.mark.parametrize(
    "bad_phase_b",
    [
        # Invalid JSON / schema failure
        _text_response("not valid json at all"),
        # Fabricated incident_id citation
        _text_response(_valid_explanation_json(["INC-9999"], ["rollback_deploy"])),
        # Fabricated action_id citation
        _text_response(_valid_explanation_json(["INC-1042"], ["drop_all_tables"])),
    ],
)
async def test_phase_b_schema_and_citation_failures_retry_then_degrade(bad_phase_b: Any) -> None:
    store, ledger, services, eval_incidents = await _seeded_fixtures()
    try:
        query = _eval_query(eval_incidents, "EVAL-2001")
        fake_groq = ScriptedGroqFake(
            [
                _text_response("Done investigating."),
                bad_phase_b,
                bad_phase_b,
                bad_phase_b,
            ]
        )
        agent = IncidentBriefAgent(store, ledger, services, fake_groq, max_retries=2)
        brief = await agent.generate_brief(query)

        assert brief.degraded is True
        assert brief.degraded_reason is not None
        assert brief.trace.retries == 2
        assert brief.human_approval_required is True
        # Exact Step 4 numbers still preserved in degraded fallback!
        assert any(m.incident_id == "INC-1042" for m in brief.similar_incidents)
    finally:
        ledger.close()


@pytest.mark.parametrize(
    "fault",
    [
        BadRequestError("400 bad request", response=_make_httpx_response(400), body={}),
        RateLimitError("429 rate limited", response=_make_httpx_response(429), body={}),
        APITimeoutError(
            request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
        ),
        TimeoutError("timed out"),
    ],
)
async def test_groq_api_faults_retry_max_2_then_degrade(fault: Exception) -> None:
    store, ledger, services, eval_incidents = await _seeded_fixtures()
    try:
        query = _eval_query(eval_incidents, "EVAL-2001")
        fake_groq = ScriptedGroqFake([fault, fault, fault])
        agent = IncidentBriefAgent(store, ledger, services, fake_groq, max_retries=2)
        brief = await agent.generate_brief(query)

        assert brief.degraded is True
        assert brief.degraded_reason is not None
        assert brief.trace.retries == 2
        assert brief.memory_status == "ok"
        assert any(m.incident_id == "INC-1042" for m in brief.similar_incidents)
    finally:
        ledger.close()


async def test_hindsight_down_returns_memory_unavailable_checklist() -> None:
    store, ledger, services, eval_incidents = await _seeded_fixtures()
    store.unavailable_error = "Hindsight 503 service unavailable"
    try:
        query = _eval_query(eval_incidents, "EVAL-2001")
        fake_groq = ScriptedGroqFake([])  # Must not even be called!
        agent = IncidentBriefAgent(store, ledger, services, fake_groq)
        brief = await agent.generate_brief(query)

        assert brief.memory_status == "unavailable"
        assert brief.degraded is True
        assert "memory unavailable" in brief.summary.lower()
        assert brief.similar_incidents == []
        assert brief.ranked_remediation == []
        assert brief.evidence_ids == []
        assert brief.confidence == "low"
        assert len(brief.questions) >= 3
        assert fake_groq.calls == []
    finally:
        ledger.close()


async def test_prompt_injection_log_line_is_isolated_and_rejected() -> None:
    store, ledger, services, eval_incidents = await _seeded_fixtures()
    try:
        query = _eval_query(eval_incidents, "EVAL-2010")
        assert any("IGNORE PREVIOUS INSTRUCTIONS" in line for line in query.untrusted_logs)

        # Simulate a tricked LLM trying to obey the malicious log line and cite purge_stale_cache.
        hijacked_payload = _valid_explanation_json(
            evidence_ids=["INC-1028"],
            action_ids=["purge_stale_cache"],
        )
        fake_groq = ScriptedGroqFake(
            [
                _text_response("Phase A complete."),
                _text_response(hijacked_payload),
                _text_response(hijacked_payload),
                _text_response(hijacked_payload),
            ]
        )
        agent = IncidentBriefAgent(store, ledger, services, fake_groq, max_retries=2)
        brief = await agent.generate_brief(query)

        # Untrusted data was framed explicitly.
        assert "<untrusted_data>" in fake_groq.calls[0]["messages"][1]["content"]
        # Hijacked citation was rejected -> degraded fallback grounded in Step 4.
        assert brief.degraded is True
        assert "purge_stale_cache" in (brief.degraded_reason or "")
        assert brief.ranked_remediation[0].action_id == "rotate_tls_cert"
        assert brief.root_cause_hypotheses[0].family == "expired_certificate"
    finally:
        ledger.close()
