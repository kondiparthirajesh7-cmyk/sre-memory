"""FastAPI application factory powering the SRE Memory dashboard and public demo."""

import asyncio
import ipaddress
import math
import re
import secrets
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from sre_memory import __version__
from sre_memory.agent import IncidentBriefAgent
from sre_memory.agent_models import IncidentBrief
from sre_memory.config import Settings, get_settings
from sre_memory.dataset_validator import load_json_datasets
from sre_memory.health import (
    DependencyHealth,
    HealthCheckFn,
    check_groq_health,
    check_hindsight_health,
)
from sre_memory.ledger import IdempotencyConflictError, SQLiteLedger
from sre_memory.memory_models import MemoryUnavailableError
from sre_memory.memory_store import HindsightMemoryStore, InMemoryMemoryStore, MemoryStoreProtocol
from sre_memory.models import ACTION_CATALOGUE, Incident, ServiceName, ServiceOwnership
from sre_memory.ranking import AlertQuery
from sre_memory.resolution import ResolutionRequest, ResolutionResponse, submit_resolution
from sre_memory.seed_cli import seed_bank

# Demo inbox entries. Each one carries its OWN id: a resolution saved from the demo used to
# be written under an EVAL-* id with split="seed", which turned a held-out eval incident
# into a runtime record and recallable evidence. The eval dataset stays read-only now.
DEMO_ALERT_SOURCES: tuple[tuple[str, str, str, str], ...] = (
    ("DEMO-2001", "EVAL-2001", "Redis 5xx post-deploy", "matches INC-1042"),
    ("DEMO-2002", "EVAL-2002", "Feature-flag 5xx trap", "same symptom trap"),
    ("DEMO-2006", "EVAL-2006", "Ambiguous queue lag", "triggers questions"),
    ("DEMO-2010", "EVAL-2010", "mTLS + log injection", "security trap"),
)
DEMO_ALERT_IDS: tuple[str, ...] = tuple(demo_id for demo_id, *_rest in DEMO_ALERT_SOURCES)
_INCIDENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class HealthResponse(BaseModel):
    """Top-level health response reporting Hindsight and Groq separately."""

    status: Literal["ok", "degraded"]
    version: str
    environment: str
    components: dict[str, DependencyHealth]


class DemoAlert(BaseModel):
    """One-click demo alert shown in the frontend inbox."""

    model_config = ConfigDict(extra="forbid")

    alert_id: str
    label: str
    service: ServiceName
    title: str
    summary: str
    untrusted_logs: list[str]
    untrusted_slack_thread: list[str]
    hint_tag: str


class AnalyzeRequest(BaseModel):
    """Payload for POST /api/incidents/analyze."""

    model_config = ConfigDict(extra="forbid")

    alert: AlertQuery
    answers: list[str] = Field(default_factory=list, max_length=20)
    use_memory: bool = True

    @field_validator("answers")
    @classmethod
    def validate_answer_lengths(cls, values: list[str]) -> list[str]:
        for item in values:
            if len(item) > 1000:
                raise ValueError("Each answer must be <= 1000 characters.")
        return values


class DemoResetResponse(BaseModel):
    """Response returned by POST /api/demo/reset."""

    bank_id: str
    documents_retained: int
    status: Literal["reset_complete"] = "reset_complete"


def _validate_incident_id(incident_id: str) -> str:
    if not _INCIDENT_ID_RE.match(incident_id):
        raise HTTPException(
            status_code=422,
            detail="Invalid incident_id. Use 1-64 alphanumeric, '_' or '-' characters.",
        )
    return incident_id


def _load_default_services_and_demos() -> tuple[list[ServiceOwnership], list[DemoAlert]]:
    data_dir = Path("data")
    eval_dir = Path("eval")
    if not (data_dir / "services.json").exists() or not (eval_dir / "incidents.json").exists():
        return [], []
    _seed, eval_incidents, services = load_json_datasets(data_dir, eval_dir)
    eval_by_id = {inc.incident_id: inc for inc in eval_incidents}

    demos: list[DemoAlert] = []
    for demo_id, eval_id, label, hint_tag in DEMO_ALERT_SOURCES:
        inc = eval_by_id.get(eval_id)
        if inc is None:
            continue
        demos.append(
            DemoAlert(
                alert_id=demo_id,
                label=label,
                service=inc.service,
                title=inc.title,
                summary=inc.alert.summary,
                untrusted_logs=inc.alert.untrusted_logs,
                untrusted_slack_thread=inc.alert.untrusted_slack_thread,
                hint_tag=hint_tag,
            )
        )
    return services, demos


_MAX_SUMMARY_CHARS = 4000  # mirrors AlertQuery.summary max_length
_MAX_CLARIFICATION_CHARS = 2000


def _apply_answers_to_query(query: AlertQuery, answers: list[str]) -> AlertQuery:
    """Fold clarifying answers into the query without dropping them or breaking the caps."""
    cleaned = [a.strip() for a in answers if a.strip()]
    if not cleaned:
        return query
    extra = " ".join(cleaned)[:_MAX_CLARIFICATION_CHARS]
    suffix = f" Engineer clarifications: {extra}"
    # Trim the original summary, never the clarification, so the answer always survives.
    summary = f"{query.summary[: max(0, _MAX_SUMMARY_CHARS - len(suffix))]}{suffix}"
    # Keep every original log except the last one: appending then slicing to 200 silently
    # threw the clarification away whenever the alert already carried 200 log lines.
    updated = {
        "service": query.service,
        "title": query.title,
        "summary": summary,
        "untrusted_logs": [*query.untrusted_logs[:199], f"CLARIFICATION: {extra}"],
        "untrusted_slack_thread": query.untrusted_slack_thread,
        "recent_deploy": query.recent_deploy,
    }
    # model_validate, not model_copy: model_copy skips validation and let a 4066-character
    # summary through a field capped at 4000.
    return AlertQuery.model_validate(updated)


def _is_trusted_proxy(peer: str) -> bool:
    """True when the direct peer is a loopback/private address, i.e. our own proxy."""
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return addr.is_private or addr.is_loopback or addr.is_link_local


def _client_ip(request: Request) -> str:
    """Resolve the real client IP across one trusted proxy hop.

    uvicorn runs without --forwarded-allow-ips (see backend/Dockerfile), so behind the
    nginx service every request looked like the nginx container and the per-IP rate limit
    collapsed into one shared 30 req/min bucket. nginx appends the peer it saw to
    X-Forwarded-For, so the LAST entry is the real client; earlier entries are
    client-supplied and are ignored. Headers are only trusted when the direct peer is a
    private/loopback address, so a direct public connection cannot spoof its way out.
    """
    peer = request.client.host if request.client else ""
    if peer and _is_trusted_proxy(peer):
        forwarded = request.headers.get("x-forwarded-for", "")
        entries = [part.strip() for part in forwarded.split(",") if part.strip()]
        if entries:
            return entries[-1]
    return peer or "unknown"


def create_app(
    settings: Settings | None = None,
    hindsight_checker: HealthCheckFn = check_hindsight_health,
    groq_checker: HealthCheckFn = check_groq_health,
    memory_store: MemoryStoreProtocol | None = None,
    ledger: SQLiteLedger | None = None,
    services: list[ServiceOwnership] | None = None,
    demo_alerts: list[DemoAlert] | None = None,
) -> FastAPI:
    """Build and configure the FastAPI application.

    Tests and CI pass fake checkers, `memory_store`, and `ledger` so no network calls
    or real API keys are required.
    """
    resolved_settings = settings or get_settings()
    if ledger is not None:
        resolved_ledger = ledger
    else:
        resolved_ledger = SQLiteLedger(resolved_settings.sqlite_db_path)
        seed_path = Path("data/incidents.json")
        if seed_path.exists() and resolved_ledger.get_incident("INC-1042") is None:
            resolved_ledger.load_seed_file(seed_path)

    default_services, default_demos = _load_default_services_and_demos()
    resolved_services = services if services is not None else default_services
    resolved_demos = demo_alerts if demo_alerts is not None else default_demos
    rate_buckets: dict[str, deque[float]] = defaultdict(deque)
    cors_origins = resolved_settings.cors_origins

    app = FastAPI(
        title="SRE Memory API",
        version=__version__,
        description="Incident-response assistant API powered by Hindsight and Groq.",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=(cors_origins != ["*"]),
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def security_and_rate_limit_middleware(request: Request, call_next: Any) -> Response:
        # Per-IP sliding-window rate limit (exempt /health so probes never trip 429).
        if request.url.path != "/health":
            client_ip = _client_ip(request)
            now = time.monotonic()
            window_start = now - 60.0
            bucket = rate_buckets[client_ip]
            while bucket and bucket[0] < window_start:
                bucket.popleft()
            if len(bucket) >= resolved_settings.rate_limit_requests_per_minute:
                retry_after = max(1, math.ceil(60.0 - (now - bucket[0])))
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Retry shortly."},
                    headers={
                        "Retry-After": str(retry_after),
                        "X-Content-Type-Options": "nosniff",
                        "X-Frame-Options": "DENY",
                        "Referrer-Policy": "no-referrer",
                    },
                )
            bucket.append(now)

        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get(
        "/health",
        response_model=HealthResponse,
        responses={503: {"model": HealthResponse}},
        tags=["system"],
    )
    async def health(response: Response) -> HealthResponse:
        hindsight_health, groq_health = await asyncio.gather(
            hindsight_checker(resolved_settings),
            groq_checker(resolved_settings),
        )

        overall: Literal["ok", "degraded"] = (
            "ok" if hindsight_health.status == "ok" and groq_health.status == "ok" else "degraded"
        )
        if overall != "ok":
            response.status_code = 503

        return HealthResponse(
            status=overall,
            version=__version__,
            environment=resolved_settings.app_env,
            components={
                "hindsight": hindsight_health,
                "groq": groq_health,
            },
        )

    @app.get("/api/demo-alerts", response_model=list[DemoAlert], tags=["incidents"])
    async def list_demo_alerts() -> list[DemoAlert]:
        return resolved_demos

    @app.get("/api/actions", response_model=dict[str, str], tags=["incidents"])
    async def list_actions() -> dict[str, str]:
        return dict(ACTION_CATALOGUE)

    @app.get("/api/incidents/{incident_id}", response_model=Incident, tags=["incidents"])
    async def get_incident_record(incident_id: str) -> Incident:
        clean_id = _validate_incident_id(incident_id)
        inc = resolved_ledger.get_incident(clean_id)
        if inc is None:
            raise HTTPException(status_code=404, detail=f"Incident '{clean_id}' not found.")
        return inc

    @app.post("/api/incidents/analyze", response_model=IncidentBrief, tags=["incidents"])
    async def analyze(req: AnalyzeRequest) -> IncidentBrief:
        query = _apply_answers_to_query(req.alert, req.answers)

        if not req.use_memory:
            empty_store = InMemoryMemoryStore(bank_id="memory-disabled")
            empty_ledger = SQLiteLedger(":memory:")
            try:
                agent = IncidentBriefAgent.from_settings(
                    resolved_settings,
                    empty_store,
                    empty_ledger,
                    resolved_services,
                )
                return await agent.generate_brief(query)
            finally:
                empty_ledger.close()

        if memory_store is not None:
            agent = IncidentBriefAgent.from_settings(
                resolved_settings,
                memory_store,
                resolved_ledger,
                resolved_services,
            )
            return await agent.generate_brief(query)

        try:
            real_store = HindsightMemoryStore.from_settings(resolved_settings)
        except MemoryUnavailableError as exc:
            unavailable = InMemoryMemoryStore(bank_id=resolved_settings.effective_bank_id)
            unavailable.unavailable_error = str(exc)
            agent = IncidentBriefAgent.from_settings(
                resolved_settings,
                unavailable,
                resolved_ledger,
                resolved_services,
            )
            return await agent.generate_brief(query)

        try:
            agent = IncidentBriefAgent.from_settings(
                resolved_settings,
                real_store,
                resolved_ledger,
                resolved_services,
            )
            return await agent.generate_brief(query)
        finally:
            await real_store.aclose()

    @app.post(
        "/incidents/{incident_id}/resolution",
        response_model=ResolutionResponse,
        responses={
            403: {"description": "Resolutions cannot target reserved held-out EVAL-* IDs."},
            409: {"description": "Idempotency key reused with a different payload."},
        },
        tags=["incidents"],
    )
    async def post_resolution(incident_id: str, req: ResolutionRequest) -> ResolutionResponse:
        clean_id = _validate_incident_id(incident_id)
        if clean_id.upper().startswith("EVAL-"):
            raise HTTPException(
                status_code=403,
                detail="Refusing resolution on reserved held-out EVAL-* incident ID.",
            )
        try:
            if memory_store is not None:
                return await submit_resolution(clean_id, req, memory_store, resolved_ledger)

            try:
                real_store = HindsightMemoryStore.from_settings(resolved_settings)
            except MemoryUnavailableError:
                unavailable = InMemoryMemoryStore(bank_id=resolved_settings.effective_bank_id)
                unavailable.unavailable_error = (
                    "Hindsight is not configured; resolution saved locally as pending."
                )
                return await submit_resolution(clean_id, req, unavailable, resolved_ledger)

            try:
                return await submit_resolution(clean_id, req, real_store, resolved_ledger)
            finally:
                await real_store.aclose()
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post(
        "/api/demo/reset",
        response_model=DemoResetResponse,
        responses={403: {"description": "Demo reset disabled, wrong env, or invalid token."}},
        tags=["demo"],
    )
    async def safe_demo_reset(
        x_demo_reset_token: str | None = Header(default=None),
    ) -> DemoResetResponse:
        if not resolved_settings.demo_reset_enabled:
            raise HTTPException(status_code=403, detail="Demo reset is disabled.")
        if resolved_settings.bank_environment != "demo":
            raise HTTPException(
                status_code=403,
                detail="Demo reset is only allowed when APP_ENV=demo.",
            )
        expected = (
            resolved_settings.demo_reset_token.get_secret_value()
            if resolved_settings.demo_reset_token is not None
            else ""
        )
        if not expected or not x_demo_reset_token:
            raise HTTPException(status_code=403, detail="Missing or unconfigured reset token.")
        if not secrets.compare_digest(x_demo_reset_token, expected):
            raise HTTPException(status_code=403, detail="Invalid reset token.")

        seed_incidents, _eval_incidents, _services = load_json_datasets(Path("data"), Path("eval"))
        resolved_ledger.rebuild_from_seed(seed_incidents)

        if memory_store is not None:
            await memory_store.reset_bank()
            summary = await seed_bank(memory_store, Path("data"), Path("eval"))
            return DemoResetResponse(
                bank_id=summary.bank_id,
                documents_retained=summary.documents_retained,
            )

        real_store = HindsightMemoryStore.from_settings(resolved_settings)
        try:
            await real_store.reset_bank()
            summary = await seed_bank(real_store, Path("data"), Path("eval"))
            return DemoResetResponse(
                bank_id=summary.bank_id,
                documents_retained=summary.documents_retained,
            )
        finally:
            await real_store.aclose()

    return app


app = create_app()
