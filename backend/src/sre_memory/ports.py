"""Architecture boundary protocols for external integrations.

Concrete Hindsight, Groq, and SQLite adapters are deferred to later steps.
Unit tests and CI bind fakes conforming to these protocols with no network access.
"""

from __future__ import annotations

from typing import Literal, Protocol, runtime_checkable

ComponentState = Literal["uninitialized", "not_configured", "ready", "degraded"]


@runtime_checkable
class MemoryStore(Protocol):
    """Port for the Hindsight central memory layer."""

    def state(self) -> ComponentState:
        """Report honest readiness state of the memory backend."""
        ...


@runtime_checkable
class Reasoner(Protocol):
    """Port for the Groq LLM inference layer (never computes ranking or confidence)."""

    def state(self) -> ComponentState:
        """Report honest readiness state of the reasoning backend."""
        ...


@runtime_checkable
class OutcomeLedger(Protocol):
    """Port for the rebuildable SQLite raw-record and outcome-counting store."""

    def state(self) -> ComponentState:
        """Report honest readiness state of the local ledger store."""
        ...
