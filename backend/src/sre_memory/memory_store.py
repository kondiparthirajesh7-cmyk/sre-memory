"""MemoryStore protocol, Hindsight Cloud/self-hosted adapter, and in-memory fake.

Verified installed SDK signatures (`hindsight-client==1.3.3`):
- Hindsight(base_url, api_key=..., timeout=..., max_attempts=...)
- await client.acreate_bank(bank_id=..., name=..., mission=...)
- await client.adelete_bank(bank_id=...)
- await client.aretain(bank_id=..., content=..., timestamp=..., context=...,
                       document_id=..., metadata=..., tags=...,
                       update_mode='replace', retain_async=False)
- await client.aretain_batch(bank_id=..., items=[...], retain_async=False)
- await client.arecall(bank_id=..., query=..., tags=..., tags_match=...,
                       max_tokens=..., budget=...)
- await client.areflect(bank_id=..., query=..., tags=..., tags_match=...,
                        budget=..., context=...)
- await client.alist_documents(bank_id=..., tags=..., tags_match=..., limit=...)
- await client.aclose()
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from hindsight_client import Hindsight

from sre_memory.memory_models import (
    MemoryDocument,
    MemoryUnavailableError,
    RecalledFact,
    RecalledIncidentGroup,
    ReflectResult,
    RetainVerificationResult,
    TagsMatch,
    group_facts_by_incident,
    parse_document_id,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sre_memory.config import Settings

DEFAULT_BANK_MISSION = (
    "You are SRE Memory for on-call engineers. Retain episodic incidents, "
    "semantic service ownership/dependencies, and procedural remediation outcomes."
)


def _sanitize_error(exc: Exception, secret: str | None) -> str:
    msg = str(exc).strip() or exc.__class__.__name__
    if secret:
        msg = msg.replace(secret, "[REDACTED]")
    if len(msg) > 240:
        msg = f"{msg[:237]}..."
    return f"{exc.__class__.__name__}: {msg}"


def _is_not_found_error(exc: Exception) -> bool:
    status = getattr(exc, "status", None)
    if status == 404:
        return True
    text = str(exc).lower()
    return "(404)" in text or "not found" in text


def _matches_tags(
    doc_tags: list[str], filter_tags: list[str] | None, tags_match: TagsMatch
) -> bool:
    if not filter_tags:
        return True
    doc_set = set(doc_tags)
    flt_set = set(filter_tags)
    if tags_match in ("any", "any_strict"):
        return bool(doc_set & flt_set)
    if tags_match in ("all", "all_strict"):
        return flt_set.issubset(doc_set)
    return doc_set == flt_set


@runtime_checkable
class MemoryStoreProtocol(Protocol):
    """Async interface for the central Hindsight memory layer."""

    @property
    def bank_id(self) -> str: ...

    async def ensure_bank(self, name: str | None = None, mission: str | None = None) -> None: ...

    async def reset_bank(self, name: str | None = None, mission: str | None = None) -> None: ...

    async def retain_documents(self, documents: list[MemoryDocument]) -> int: ...

    async def retain_and_verify(
        self,
        document: MemoryDocument,
        verification_query: str,
        verification_attempts: int = 3,
    ) -> RetainVerificationResult: ...

    async def recall_facts(
        self,
        query: str,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "all",
        max_tokens: int = 4096,
    ) -> list[RecalledFact]: ...

    async def recall_incidents(
        self,
        query: str,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "all",
        max_tokens: int = 4096,
    ) -> list[RecalledIncidentGroup]: ...

    async def reflect(
        self,
        query: str,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "any",
        context: str | None = None,
    ) -> ReflectResult: ...

    async def list_document_ids(
        self,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "all",
    ) -> list[str]: ...

    async def aclose(self) -> None: ...


class HindsightMemoryStore:
    """Hindsight Cloud / self-hosted implementation with timeouts and bounded retries."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        bank_id: str,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.5,
        client: Any | None = None,
    ) -> None:
        if not base_url.strip() or not api_key.strip():
            raise MemoryUnavailableError("HINDSIGHT_BASE_URL and HINDSIGHT_API_KEY are required.")
        self._bank_id = bank_id
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._retry_backoff_seconds = retry_backoff_seconds
        self._client = (
            client
            if client is not None
            else Hindsight(
                base_url=base_url,
                api_key=api_key,
                timeout=timeout_seconds,
                max_attempts=1,
            )
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> HindsightMemoryStore:
        """Construct store from application settings, raising loudly if unconfigured."""
        if not settings.hindsight_configured or settings.hindsight_api_key is None:
            raise MemoryUnavailableError(
                "Hindsight is not configured. Set HINDSIGHT_BASE_URL and HINDSIGHT_API_KEY."
            )
        return cls(
            base_url=settings.hindsight_base_url,
            api_key=settings.hindsight_api_key.get_secret_value(),
            bank_id=settings.effective_bank_id,
            timeout_seconds=settings.hindsight_timeout_seconds,
            max_retries=settings.hindsight_max_retries,
            retry_backoff_seconds=settings.hindsight_retry_backoff_seconds,
        )

    @property
    def bank_id(self) -> str:
        return self._bank_id

    async def _run_with_retry[T](self, operation: str, fn: Callable[[], Awaitable[T]]) -> T:
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                return await asyncio.wait_for(fn(), timeout=self._timeout_seconds)
            except Exception as exc:
                last_exc = exc
                if attempt < self._max_retries and self._retry_backoff_seconds > 0:
                    await asyncio.sleep(self._retry_backoff_seconds * (2**attempt))
        detail = _sanitize_error(last_exc, self._api_key) if last_exc else "unknown error"
        raise MemoryUnavailableError(
            f"Hindsight {operation} failed for bank '{self._bank_id}': {detail}"
        )

    async def ensure_bank(self, name: str | None = None, mission: str | None = None) -> None:
        bank_name = name or self._bank_id
        bank_mission = mission or DEFAULT_BANK_MISSION
        await self._run_with_retry(
            "ensure_bank",
            lambda: self._client.acreate_bank(
                bank_id=self._bank_id,
                name=bank_name,
                mission=bank_mission,
            ),
        )

    async def reset_bank(self, name: str | None = None, mission: str | None = None) -> None:
        """Idempotently delete and recreate the environment bank (retries non-404 errors)."""

        async def _delete_or_ignore_404() -> None:
            try:
                await self._client.adelete_bank(bank_id=self._bank_id)
            except Exception as exc:
                if _is_not_found_error(exc):
                    return
                raise

        await self._run_with_retry("delete_bank", _delete_or_ignore_404)
        await self.ensure_bank(name=name, mission=mission)

    async def retain_documents(self, documents: list[MemoryDocument]) -> int:
        if not documents:
            return 0
        items: list[dict[str, Any]] = [
            {
                "content": doc.content,
                "document_id": doc.document_id,
                "timestamp": doc.timestamp,
                "context": doc.context,
                "tags": doc.tags,
                "metadata": doc.metadata,
                "update_mode": "replace",
            }
            for doc in documents
        ]
        response = await self._run_with_retry(
            "retain_batch",
            lambda: self._client.aretain_batch(
                bank_id=self._bank_id,
                items=items,
                retain_async=False,
            ),
        )
        if not response.success:
            raise MemoryUnavailableError(
                f"Hindsight retain_batch returned success=False for bank '{self._bank_id}'."
            )
        return int(response.items_count)

    async def retain_and_verify(
        self,
        document: MemoryDocument,
        verification_query: str,
        verification_attempts: int = 3,
    ) -> RetainVerificationResult:
        """Synchronously retain one document, then verify it is recallable before returning."""
        response = await self._run_with_retry(
            "retain",
            lambda: self._client.aretain(
                bank_id=self._bank_id,
                content=document.content,
                document_id=document.document_id,
                timestamp=document.timestamp,
                context=document.context,
                tags=document.tags,
                metadata=document.metadata,
                update_mode="replace",
                retain_async=False,
            ),
        )
        if not response.success:
            raise MemoryUnavailableError(
                f"Hindsight retain returned success=False for document '{document.document_id}'."
            )

        recalled_count = 0
        for attempt in range(max(1, verification_attempts)):
            facts = await self.recall_facts(
                query=verification_query,
                tags=document.tags or None,
                tags_match="all",
            )
            matching = [f for f in facts if f.document_id == document.document_id]
            if matching:
                recalled_count = len(matching)
                return RetainVerificationResult(
                    bank_id=self._bank_id,
                    document_id=document.document_id,
                    items_count=int(response.items_count),
                    verified_recallable=True,
                    recalled_fact_count=recalled_count,
                )
            if attempt < verification_attempts - 1 and self._retry_backoff_seconds > 0:
                await asyncio.sleep(self._retry_backoff_seconds * (2**attempt))

        raise MemoryUnavailableError(
            f"Retained document '{document.document_id}' could not be verified via recall."
        )

    async def recall_facts(
        self,
        query: str,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "all",
        max_tokens: int = 4096,
    ) -> list[RecalledFact]:
        response = await self._run_with_retry(
            "recall",
            lambda: self._client.arecall(
                bank_id=self._bank_id,
                query=query,
                tags=tags,
                tags_match=tags_match,
                max_tokens=max_tokens,
            ),
        )
        facts: list[RecalledFact] = []
        for item in response.results:
            record_id, record_kind = parse_document_id(item.document_id)
            score = float(item.scores.final) if item.scores is not None else None
            facts.append(
                RecalledFact(
                    fact_id=item.id,
                    text=item.text,
                    document_id=item.document_id,
                    record_id=record_id,
                    record_kind=record_kind,
                    tags=list(item.tags or []),
                    occurred_start=item.occurred_start,
                    score=score,
                )
            )
        return facts

    async def recall_incidents(
        self,
        query: str,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "all",
        max_tokens: int = 4096,
    ) -> list[RecalledIncidentGroup]:
        facts = await self.recall_facts(
            query=query,
            tags=tags,
            tags_match=tags_match,
            max_tokens=max_tokens,
        )
        return group_facts_by_incident(facts)

    async def reflect(
        self,
        query: str,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "any",
        context: str | None = None,
    ) -> ReflectResult:
        response = await self._run_with_retry(
            "reflect",
            lambda: self._client.areflect(
                bank_id=self._bank_id,
                query=query,
                tags=tags,
                tags_match=tags_match,
                context=context,
            ),
        )
        return ReflectResult(text=response.text, abstained=response.abstained)

    async def list_document_ids(
        self,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "all",
    ) -> list[str]:
        doc_ids: list[str] = []
        cursor: str | None = None
        while True:
            current_cursor = cursor

            async def _fetch(cur: str | None = current_cursor) -> Any:
                return await self._client.alist_documents(
                    bank_id=self._bank_id,
                    tags=tags,
                    tags_match=tags_match,
                    limit=500,
                    cursor=cur,
                )

            response = await self._run_with_retry("list_documents", _fetch)
            doc_ids.extend(str(item.id) for item in response.items)
            next_cursor = getattr(response, "next_cursor", None)
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
        return doc_ids

    async def aclose(self) -> None:
        await self._client.aclose()


class InMemoryMemoryStore:
    """Deterministic in-memory fake for unit tests and CI (zero network calls, no keys)."""

    def __init__(self, bank_id: str = "sre-memory-dev") -> None:
        self._bank_id = bank_id
        self._banks: set[str] = set()
        self._docs: dict[str, dict[str, MemoryDocument]] = {}
        self.unavailable_error: str | None = None
        self.hide_on_verify: set[str] = set()

    @property
    def bank_id(self) -> str:
        return self._bank_id

    def _ensure_available(self) -> None:
        if self.unavailable_error is not None:
            raise MemoryUnavailableError(self.unavailable_error)

    async def ensure_bank(self, name: str | None = None, mission: str | None = None) -> None:
        del name, mission
        self._ensure_available()
        self._banks.add(self._bank_id)
        self._docs.setdefault(self._bank_id, {})

    async def reset_bank(self, name: str | None = None, mission: str | None = None) -> None:
        self._ensure_available()
        self._docs[self._bank_id] = {}
        await self.ensure_bank(name=name, mission=mission)

    async def retain_documents(self, documents: list[MemoryDocument]) -> int:
        self._ensure_available()
        bucket = self._docs.setdefault(self._bank_id, {})
        for doc in documents:
            bucket[doc.document_id] = doc
        return len(documents)

    async def retain_and_verify(
        self,
        document: MemoryDocument,
        verification_query: str,
        verification_attempts: int = 3,
    ) -> RetainVerificationResult:
        del verification_attempts
        self._ensure_available()
        await self.retain_documents([document])
        if document.document_id in self.hide_on_verify:
            raise MemoryUnavailableError(
                f"Retained document '{document.document_id}' could not be verified via recall."
            )
        facts = await self.recall_facts(
            query=verification_query,
            tags=document.tags or None,
            tags_match="all",
        )
        matching = [f for f in facts if f.document_id == document.document_id]
        if not matching:
            raise MemoryUnavailableError(
                f"Retained document '{document.document_id}' could not be verified via recall."
            )
        return RetainVerificationResult(
            bank_id=self._bank_id,
            document_id=document.document_id,
            items_count=1,
            verified_recallable=True,
            recalled_fact_count=len(matching),
        )

    async def recall_facts(
        self,
        query: str,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "all",
        max_tokens: int = 4096,
    ) -> list[RecalledFact]:
        del max_tokens
        self._ensure_available()
        bucket = self._docs.get(self._bank_id, {})
        tokens = set(re.findall(r"[a-z0-9_:-]+", query.lower()))
        facts: list[RecalledFact] = []
        for doc in bucket.values():
            if not _matches_tags(doc.tags, tags, tags_match):
                continue
            lines = [line.strip() for line in doc.content.splitlines() if line.strip()]
            doc_tokens = set(re.findall(r"[a-z0-9_:-]+", doc.content.lower()))
            overlap = len(tokens & doc_tokens)
            score = round(overlap / max(1, len(tokens)), 4) if tokens else 1.0
            for idx, line in enumerate(lines):
                facts.append(
                    RecalledFact(
                        fact_id=f"{doc.document_id}#fact-{idx}",
                        text=line,
                        document_id=doc.document_id,
                        record_id=doc.record_id,
                        record_kind=doc.kind,
                        tags=list(doc.tags),
                        occurred_start=None if doc.timestamp == "unset" else doc.timestamp,
                        score=score,
                    )
                )
        facts.sort(key=lambda f: f.score or 0.0, reverse=True)
        return facts

    async def recall_incidents(
        self,
        query: str,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "all",
        max_tokens: int = 4096,
    ) -> list[RecalledIncidentGroup]:
        facts = await self.recall_facts(
            query=query,
            tags=tags,
            tags_match=tags_match,
            max_tokens=max_tokens,
        )
        return group_facts_by_incident(facts)

    async def reflect(
        self,
        query: str,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "any",
        context: str | None = None,
    ) -> ReflectResult:
        del context
        self._ensure_available()
        facts = await self.recall_facts(query=query, tags=tags, tags_match=tags_match)
        if not facts:
            return ReflectResult(text="No relevant memories found.", abstained=True)
        return ReflectResult(text=f"Found {len(facts)} relevant fact(s).", abstained=False)

    async def list_document_ids(
        self,
        tags: list[str] | None = None,
        tags_match: TagsMatch = "all",
    ) -> list[str]:
        self._ensure_available()
        bucket = self._docs.get(self._bank_id, {})
        return sorted(
            doc_id for doc_id, doc in bucket.items() if _matches_tags(doc.tags, tags, tags_match)
        )

    async def aclose(self) -> None:
        return None
