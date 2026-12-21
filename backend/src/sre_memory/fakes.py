"""In-memory fake implementations for unit tests and CI (zero network calls, no keys)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sre_memory.ports import ComponentState


@dataclass(frozen=True, slots=True)
class FakeMemoryStore:
    """Fake Hindsight memory port for tests and skeleton wiring."""

    component_state: ComponentState = "uninitialized"

    def state(self) -> ComponentState:
        return self.component_state


@dataclass(frozen=True, slots=True)
class FakeReasoner:
    """Fake Groq reasoning port for tests and skeleton wiring."""

    component_state: ComponentState = "uninitialized"

    def state(self) -> ComponentState:
        return self.component_state


@dataclass(frozen=True, slots=True)
class FakeOutcomeLedger:
    """Fake SQLite ledger port for tests and skeleton wiring."""

    component_state: ComponentState = "uninitialized"

    def state(self) -> ComponentState:
        return self.component_state
