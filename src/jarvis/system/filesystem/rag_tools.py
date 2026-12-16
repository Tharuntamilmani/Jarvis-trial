"""Scoped document extraction & local-only RAG search tools (Phase 10.3)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from jarvis.system.filesystem.documents import extract_document_text
from jarvis.system.filesystem.models import FilesystemScope
from jarvis.system.filesystem.path_guard import (
    revalidate_no_reparse,
    validate_scoped_path,
)
from jarvis.tools.models import (
    AuditLevel,
    ResourceRequirements,
    ReversibilityLevel,
    SandboxProfile,
    ToolCapability,
    ToolExecutionContext,
    ToolExecutionError,
    ToolRiskLevel,
    ToolSpec,
)
from jarvis.tools.registry import ToolRegistry


def register_document_rag_tools(
    registry: ToolRegistry,
    scope: FilesystemScope,
    *,
    rag_provider: Callable[[], Awaitable[Any]] | None = None,
    max_file_bytes: int = 16 * 1024 * 1024,
    max_text_bytes: int = 32_768,
) -> None:
    """Register ``fs.extract_document``, ``rag.search``, and ``rag.index_document``."""

    async def _extract_document(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        target = validate_scoped_path(args["path"], scope, require_write=False)
        req_chars = int(args.get("max_chars", max_text_bytes))
        bounded_bytes = min(max(64, req_chars), max_text_bytes)
        extracted = await asyncio.to_thread(
            extract_document_text,
            target,
            max_file_bytes=max_file_bytes,
            max_text_bytes=bounded_bytes,
        )
        return {
            "path": extracted.path,
            "format": extracted.format,
            "text": extracted.text,
            "truncated": extracted.truncated,
            "char_count": extracted.char_count,
        }

    async def _resolve_rag() -> Any:
        if rag_provider is None:
            raise ToolExecutionError("Local RAG indexer is not configured")
        obj = await rag_provider()
        if obj is None:
            raise ToolExecutionError("Local RAG indexer is unavailable")
        return getattr(obj, "rag", obj)

    async def _rag_search(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        indexer = await _resolve_rag()
        query = str(args["query"]).strip()
        if not query:
            raise ToolExecutionError("RAG search query must be non-empty")
        limit = min(max(1, int(args.get("limit", 4))), 10)
        chunks = await indexer.query(query, limit=limit)
        return {
            "query": query,
            "chunks": list(chunks),
            "count": len(chunks),
        }

    async def _rag_index(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        target = validate_scoped_path(args["path"], scope, require_write=False)
        revalidate_no_reparse(target)
        indexer = await _resolve_rag()
        records = await indexer.index_file(target)
        return {
            "path": str(target),
            "chunks_indexed": len(records),
        }

    registry.register(
        ToolSpec(
            tool_id="fs.extract_document",
            input_schema={"path": str, "max_chars": int},
            output_schema={
                "path": str,
                "format": str,
                "text": str,
                "truncated": bool,
                "char_count": int,
            },
            optional_params=frozenset({"max_chars"}),
            capabilities=frozenset({ToolCapability.FILESYSTEM_READ}),
            risk_level=ToolRiskLevel.READ_ONLY,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.STANDARD,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=128),
        ),
        _extract_document,
    )
    registry.register(
        ToolSpec(
            tool_id="rag.search",
            input_schema={"query": str, "limit": int},
            output_schema={"query": str, "chunks": list, "count": int},
            optional_params=frozenset({"limit"}),
            capabilities=frozenset({ToolCapability.FILESYSTEM_READ}),
            risk_level=ToolRiskLevel.READ_ONLY,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.STANDARD,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=128),
        ),
        _rag_search,
    )
    registry.register(
        ToolSpec(
            tool_id="rag.index_document",
            input_schema={"path": str},
            output_schema={"path": str, "chunks_indexed": int},
            capabilities=frozenset({ToolCapability.FILESYSTEM_READ}),
            risk_level=ToolRiskLevel.REVERSIBLE,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
            resource_requirements=ResourceRequirements(cpu_threads=2, memory_mb=256),
        ),
        _rag_index,
    )
