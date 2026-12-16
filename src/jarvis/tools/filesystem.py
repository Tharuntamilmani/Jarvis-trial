"""Safe workspace-scoped filesystem tools (Phase 7.3, zero PySide6)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from jarvis.system.filesystem.models import FilesystemScope
from jarvis.system.filesystem.operator import SafeFilesystemOperator
from jarvis.system.filesystem.path_guard import (
    _is_reparse_or_symlink as _has_reparse_or_symlink,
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


@dataclass(frozen=True)
class FilesystemConfig:
    """Strict root and size bounds for filesystem tools."""

    allowed_roots: tuple[Path, ...]
    max_read_bytes: int = 262_144
    max_search_results: int = 100
    max_depth: int = 8


def resolve_safe_path(raw_path: str, allowed_roots: tuple[Path, ...]) -> Path:
    """Validate and resolve ``raw_path`` strictly inside ``allowed_roots``."""
    scope = FilesystemScope(
        allowed_roots=allowed_roots,
        allow_read=True,
        allow_write=True,
        allow_hidden=True,
    )
    return validate_scoped_path(raw_path, scope, require_write=False)


def register_filesystem_tools(registry: ToolRegistry, config: FilesystemConfig) -> None:
    """Register typed read/list/search/mkdir/move/delete & Phase 10.1 tools."""
    roots = tuple(config.allowed_roots)
    op = SafeFilesystemOperator(
        FilesystemScope(
            allowed_roots=roots,
            allow_read=True,
            allow_write=True,
            allow_hidden=True,
            max_file_bytes=config.max_read_bytes,
            max_depth=config.max_depth,
        )
    )

    async def _fs_read(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        try:
            return await op.read_file(args["path"])
        except ToolExecutionError as exc:
            msg = str(exc)
            if "max_file_bytes" in msg:
                raise ToolExecutionError(
                    msg.replace("max_file_bytes", "max_read_bytes")
                ) from exc
            raise

    async def _fs_list(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        return await op.list_directory(args["path"], recursive=False)

    async def _fs_search(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        root = resolve_safe_path(args["path"], roots)
        pattern = str(args["pattern"]).lower()
        if not root.is_dir():
            raise ToolExecutionError(f"Directory does not exist: {root.name}")
        matches: list[str] = []

        def _walk() -> None:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                current = Path(dirpath)
                rel_depth = len(current.relative_to(root).parts)
                if rel_depth >= config.max_depth:
                    dirnames[:] = []
                dirnames[:] = [
                    d for d in dirnames if not _has_reparse_or_symlink(current / d)
                ]
                for fname in filenames:
                    if pattern in fname.lower():
                        matches.append(str(current / fname))
                        if len(matches) >= config.max_search_results:
                            return

        await asyncio.to_thread(_walk)
        return {"matches": matches}

    async def _fs_mkdir(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        return await op.create_directory(args["path"])

    async def _fs_move(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        res = await op.rename_path(args["src"], args["dst"])
        return {"src": res["src"], "dst": res["dst"], "moved": True}

    async def _fs_delete(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        resolve_safe_path(args["path"], roots)
        raise ToolExecutionError(
            "Permanent deletion is disabled in Phase 10.1; use fs.trash instead"
        )

    registry.register(
        ToolSpec(
            tool_id="fs.read",
            input_schema={"path": str},
            output_schema={"path": str, "content": str},
            capabilities=frozenset({ToolCapability.FILESYSTEM_READ}),
            risk_level=ToolRiskLevel.READ_ONLY,
            max_output_bytes=config.max_read_bytes + 4096,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.STANDARD,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_read,
    )
    registry.register(
        ToolSpec(
            tool_id="fs.list",
            input_schema={"path": str},
            output_schema={"path": str, "entries": list},
            capabilities=frozenset({ToolCapability.FILESYSTEM_READ}),
            risk_level=ToolRiskLevel.READ_ONLY,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.STANDARD,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_list,
    )
    registry.register(
        ToolSpec(
            tool_id="fs.search",
            input_schema={"path": str, "pattern": str},
            output_schema={"matches": list},
            capabilities=frozenset({ToolCapability.FILESYSTEM_READ}),
            risk_level=ToolRiskLevel.READ_ONLY,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.STANDARD,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_search,
    )
    registry.register(
        ToolSpec(
            tool_id="fs.mkdir",
            input_schema={"path": str},
            output_schema={"path": str, "created": bool},
            capabilities=frozenset({ToolCapability.FILESYSTEM_WRITE}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_mkdir,
    )
    registry.register(
        ToolSpec(
            tool_id="fs.move",
            input_schema={"src": str, "dst": str},
            output_schema={"src": str, "dst": str, "moved": bool},
            capabilities=frozenset({ToolCapability.FILESYSTEM_WRITE}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_move,
    )
    registry.register(
        ToolSpec(
            tool_id="fs.delete",
            input_schema={"path": str},
            output_schema={"path": str, "deleted": bool},
            capabilities=frozenset(
                {ToolCapability.FILESYSTEM_WRITE, ToolCapability.DANGEROUS}
            ),
            risk_level=ToolRiskLevel.DESTRUCTIVE,
            reversibility=ReversibilityLevel.IRREVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.STRICT,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_delete,
    )

    async def _fs_inspect(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        return await op.inspect_path(args["path"])

    async def _fs_create_file(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        return await op.create_file(args["path"], args["content"])

    async def _fs_edit(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        return await op.edit_file(args["path"], args["old_text"], args["new_text"])

    async def _fs_rename(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        return await op.rename_path(args["src"], args["dst"])

    async def _fs_trash(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        return await op.move_to_trash(args["path"])

    registry.register(
        ToolSpec(
            tool_id="fs.inspect",
            input_schema={"path": str},
            output_schema={"path": str, "name": str, "kind": str, "size_bytes": int},
            capabilities=frozenset({ToolCapability.FILESYSTEM_READ}),
            risk_level=ToolRiskLevel.READ_ONLY,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.STANDARD,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_inspect,
    )
    registry.register(
        ToolSpec(
            tool_id="fs.create_file",
            input_schema={"path": str, "content": str},
            output_schema={"path": str, "created": bool, "bytes_written": int},
            capabilities=frozenset({ToolCapability.FILESYSTEM_WRITE}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_create_file,
    )
    registry.register(
        ToolSpec(
            tool_id="fs.edit",
            input_schema={"path": str, "old_text": str, "new_text": str},
            output_schema={"path": str, "edited": bool, "bytes_written": int},
            capabilities=frozenset({ToolCapability.FILESYSTEM_WRITE}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            reversibility=ReversibilityLevel.COMPENSATABLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_edit,
    )
    registry.register(
        ToolSpec(
            tool_id="fs.rename",
            input_schema={"src": str, "dst": str},
            output_schema={"src": str, "dst": str, "renamed": bool},
            capabilities=frozenset({ToolCapability.FILESYSTEM_WRITE}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_rename,
    )
    registry.register(
        ToolSpec(
            tool_id="fs.trash",
            input_schema={"path": str},
            output_schema={"path": str, "trashed": bool},
            capabilities=frozenset({ToolCapability.FILESYSTEM_WRITE}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=64),
        ),
        _fs_trash,
    )
