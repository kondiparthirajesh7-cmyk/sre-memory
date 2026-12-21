"""Unit tests for the Step 1 architecture skeleton (no network calls, no real keys)."""

from __future__ import annotations

from pydantic import SecretStr

from sre_memory.config import Settings
from sre_memory.fakes import FakeMemoryStore, FakeOutcomeLedger, FakeReasoner
from sre_memory.ports import MemoryStore, OutcomeLedger, Reasoner


def test_settings_defaults_without_env_file() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.hindsight_base_url == "https://api.hindsight.ai"
    assert cfg.hindsight_api_key is None
    assert cfg.hindsight_configured is False
    assert cfg.groq_model == "openai/gpt-oss-120b"
    assert cfg.groq_api_key is None
    assert cfg.groq_configured is False
    assert cfg.healthcheck_timeout_seconds == 5.0
    assert cfg.cors_origins == ["http://localhost:5173"]


def test_settings_allow_switching_hindsight_base_url() -> None:
    cfg = Settings(
        _env_file=None,
        hindsight_base_url="http://localhost:8888",
        hindsight_api_key=SecretStr("test-placeholder"),
        groq_api_key=SecretStr("test-placeholder"),
        cors_origins="http://localhost:5173, http://127.0.0.1:5173",
    )
    assert cfg.hindsight_base_url == "http://localhost:8888"
    assert cfg.hindsight_configured is True
    assert cfg.groq_configured is True
    assert cfg.cors_origins == ["http://localhost:5173", "http://127.0.0.1:5173"]


def test_settings_reject_whitespace_only_keys() -> None:
    cfg = Settings(
        _env_file=None,
        hindsight_api_key=SecretStr("   "),
        groq_api_key=SecretStr("   "),
    )
    assert cfg.hindsight_configured is False
    assert cfg.groq_configured is False


def test_fakes_conform_to_protocols() -> None:
    memory: MemoryStore = FakeMemoryStore()
    reasoner: Reasoner = FakeReasoner()
    ledger: OutcomeLedger = FakeOutcomeLedger()

    assert isinstance(memory, MemoryStore)
    assert isinstance(reasoner, Reasoner)
    assert isinstance(ledger, OutcomeLedger)
    assert memory.state() == "uninitialized"
    assert reasoner.state() == "uninitialized"
    assert ledger.state() == "uninitialized"
