"""Central configuration for deterministic similarity scoring, outcomes, and confidence.

All weights, partial-outcome credits, relevance floors, and confidence thresholds live here
so behavior is transparent, auditable, and strictly free of LLM calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class SimilarityWeights:
    """Linear weights for incident similarity signals (must sum to 1.0)."""

    hindsight_rank: float = 0.25
    error_signature: float = 0.25
    symptom_overlap: float = 0.20
    service_or_dependency: float = 0.20
    recent_deploy: float = 0.10

    def __post_init__(self) -> None:
        total = (
            self.hindsight_rank
            + self.error_signature
            + self.symptom_overlap
            + self.service_or_dependency
            + self.recent_deploy
        )
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"SimilarityWeights must sum to 1.0, got {total:.6f}")


@dataclass(frozen=True, slots=True)
class ConfidenceThresholds:
    """Thresholds controlling high / medium / low confidence classification.

    Rules:
    - high:   top_score >= high_top_score
              AND root_cause_margin >= high_margin
              AND evidence_count >= high_min_evidence
    - medium: (top_score >= medium_top_score
               AND root_cause_margin >= medium_margin
               AND evidence_count >= medium_min_evidence)
              OR (top_score >= medium_single_score AND evidence_count == 1)
    - low:    all other matched cases (triggers discriminating clarifying questions)
    """

    high_top_score: float = 0.70
    high_margin: float = 0.15
    high_min_evidence: int = 2

    medium_top_score: float = 0.50
    medium_margin: float = 0.08
    medium_min_evidence: int = 2
    medium_single_score: float = 0.60


@dataclass(frozen=True, slots=True)
class ScoringConfig:
    """Aggregated deterministic scoring configuration."""

    weights: SimilarityWeights = SimilarityWeights()
    confidence: ConfidenceThresholds = ConfidenceThresholds()
    top_k: int = 3
    min_relevance_score: float = 0.30
    min_content_overlap: float = 0.01
    partial_success_weight: float = 0.5
    same_service_score: float = 1.0
    shared_dependency_score: float = 0.5


DEFAULT_SCORING_CONFIG: Final[ScoringConfig] = ScoringConfig()

# Known service dependencies used for deterministic service/dependency matching.
SERVICE_DEPENDENCIES: Final[dict[str, frozenset[str]]] = {
    "payments-api": frozenset({"redis-cache", "postgres-payments", "card-processor-mtls"}),
    "auth-service": frozenset({"redis-session-cache", "postgres-auth", "oidc-identity-gateway"}),
    "orders-worker": frozenset({"kafka-orders", "postgres-orders", "carrier-webhook-api"}),
    "search-api": frozenset({"redis-facet-cache", "postgres-catalog", "embedder-grpc"}),
}

# Logical dependency families so Redis/Postgres services can match on shared infra class.
# Each external/mTLS dependency keeps its OWN class: two services that both talk to
# "some TLS endpoint" do not share an operational dependency. Collapsing them into one
# "tls" class made every cross-service pair share {postgres, tls}, so the dependency
# signal scored a constant and carried no information (see ranking tests).
DEPENDENCY_GROUPS: Final[dict[str, str]] = {
    "redis-cache": "redis",
    "redis-session-cache": "redis",
    "redis-facet-cache": "redis",
    "postgres-payments": "postgres",
    "postgres-auth": "postgres",
    "postgres-orders": "postgres",
    "postgres-catalog": "postgres",
    "kafka-orders": "queue",
    "card-processor-mtls": "tls-card-processor",
    "oidc-identity-gateway": "tls-oidc-gateway",
    "carrier-webhook-api": "tls-carrier-webhook",
    "embedder-grpc": "tls-embedder",
}

STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "with",
        "after",
        "right",
        "during",
        "into",
        "all",
        "but",
        "not",
        "no",
        "more",
        "than",
        "seen",
        "looks",
        "like",
    }
)

DEPLOY_MARKERS: Final[tuple[str, ...]] = (
    "deploy",
    "deployed",
    "post-deploy",
    "rollout",
    "release",
    "canary",
    "config push",
    "config change",
)

# Canonical error-signature phrases extracted deterministically from logs & alert text.
# Untrusted prompt-injection text is ignored unless it matches real operational signals.
ERROR_SIGNATURE_TERMS: Final[tuple[str, ...]] = (
    "redisconnectionpoolerror",
    "redistimeouterror",
    "timeouterror",
    "pool exhausted",
    "poolexhausted",
    "socket starvation",
    "client queue full",
    "ephemeral port saturation",
    "access exclusivelock",
    "accessexclusivelock",
    "lock timeout",
    "locknotavailable",
    "deadlock",
    "sharelock",
    "seq scan",
    "sslcertverificationerror",
    "certificate has expired",
    "certificate expired",
    "bad certificate",
    "x509",
    "peer verification rejected",
    "tls handshake",
    "oomkilled",
    "exit code 137",
    "exitcode=137",
    "heap slope",
    "rss_mb",
    "consumer_lag",
    "approximateageofoldestmessage",
    "oldest message",
    "queue lag",
    "unicodedecodeerror",
    "poison",
    "decimalexception",
    "invalidoperation",
    "keyerror",
    "parseerror",
    "wire type",
    "schema mismatch",
    "500",
    "502",
    "503",
    "504",
    "5xx",
)
