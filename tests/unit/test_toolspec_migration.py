"""Tests for v2 Phase 1 Step 1: ToolSpec governance migration & SnapshotAdapter interfaces."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.lifecycle import LifecycleManager
from jarvis.core.service_registry import ServiceRegistry
from jarvis.security.allowlist import CommandAllowlist
from jarvis.security.approval import ApprovalService
from jarvis.security.audit import AuditService
from jarvis.security.permissions import Capability, PermissionPolicy
from jarvis.security.sandbox import ExecutionSandbox
from jarvis.security.snapshot_interfaces import (
    SnapshotAdapter,
    SnapshotRecord,
    SnapshotResult,
    SnapshotTarget,
)
from jarvis.system.archive import ArchiveLimits, register_archive_tools
from jarvis.system.filesystem import FilesystemScope
from jarvis.system.filesystem.rag_tools import register_document_rag_tools
from jarvis.tools import (
    AuditLevel,
    FilesystemConfig,
    InputLimits,
    ResourceRequirements,
    ReversibilityLevel,
    SandboxProfile,
    SystemToolsConfig,
    TOOL_SPEC_SCHEMA_VERSION,
    ToolCall,
    ToolPermissionDeniedError,
    ToolRegistrationError,
    ToolRegistry,
    ToolRiskLevel,
    ToolSpec,
    ToolValidationError,
    migrate_legacy_tool_spec,
    register_clipboard_tools,
    register_filesystem_tools,
    register_system_tools,
    register_telemetry_tools,
)


async def _noop_handler(args: dict, ctx) -> dict:
    del args, ctx
    return {"ok": True}


def test_all_builtin_tools_are_explicitly_classified_v2(tmp_path: Path) -> None:
    reg = ToolRegistry(strict_governance=True)
    register_telemetry_tools(reg)
    register_clipboard_tools(reg)
    register_filesystem_tools(reg, FilesystemConfig(allowed_roots=(tmp_path,)))
    register_system_tools(reg, SystemToolsConfig())
    register_archive_tools(
        reg, FilesystemScope(allowed_roots=(tmp_path,)), limits=ArchiveLimits()
    )
    register_document_rag_tools(reg, FilesystemScope(allowed_roots=(tmp_path,)))

    specs = reg.list_tools()
    assert len(specs) == 24
    for spec in specs:
        assert spec.schema_version == TOOL_SPEC_SCHEMA_VERSION
        assert spec.is_classified, f"Tool {spec.tool_id!r} is not explicitly classified"
        assert isinstance(spec.reversibility, ReversibilityLevel)
        assert isinstance(spec.sandbox_profile, SandboxProfile)
        assert isinstance(spec.audit_level, AuditLevel)
        assert isinstance(spec.resource_requirements, ResourceRequirements)
        assert isinstance(spec.input_limits, InputLimits)


def test_strict_registry_rejects_unclassified_tool() -> None:
    reg = ToolRegistry(strict_governance=True)
    legacy = ToolSpec(
        tool_id="legacy.unclassified",
        input_schema={},
        risk_level=ToolRiskLevel.READ_ONLY,
    )
    assert not legacy.is_classified
    with pytest.raises(
        ToolRegistrationError, match="lacks explicit v2.0 classification"
    ):
        reg.register(legacy, _noop_handler)


@pytest.mark.asyncio
async def test_sandbox_denies_unclassified_tool_when_strict(tmp_path: Path) -> None:
    bus = EventBus()
    settings = Settings(
        log_dir=tmp_path / "logs",
        audit_log_path=tmp_path / "logs" / "audit.log",
    )
    reg = ToolRegistry(strict_governance=False)
    legacy = ToolSpec(
        tool_id="legacy.read",
        input_schema={},
        risk_level=ToolRiskLevel.READ_ONLY,
    )
    reg.register(legacy, _noop_handler)

    sandbox = ExecutionSandbox(
        registry=reg,
        policy=PermissionPolicy(),
        allowlist=CommandAllowlist(),
        approval=ApprovalService(settings, bus),
        audit=AuditService(settings, bus),
        lifecycle=LifecycleManager(ServiceRegistry(), bus),
        require_classified_specs=True,
    )
    with pytest.raises(ToolPermissionDeniedError, match="unclassified"):
        await sandbox.execute(ToolCall(tool_id="legacy.read", arguments={}))


def test_migrate_legacy_tool_spec_requires_explicit_metadata() -> None:
    legacy = ToolSpec(
        tool_id="legacy.op",
        input_schema={"target": str},
        capabilities=frozenset({Capability.FILESYSTEM_WRITE}),
        risk_level=ToolRiskLevel.DESTRUCTIVE,
        schema_version="1.0",
    )
    with pytest.raises(ToolValidationError):
        migrate_legacy_tool_spec(
            legacy,
            reversibility="invalid",  # type: ignore[arg-type]
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.STRICT,
        )

    migrated = migrate_legacy_tool_spec(
        legacy,
        reversibility=ReversibilityLevel.IRREVERSIBLE,
        sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
        audit_level=AuditLevel.STRICT,
    )
    assert migrated.schema_version == "2.0"
    assert migrated.is_classified
    assert migrated.risk_level is ToolRiskLevel.DESTRUCTIVE
    assert migrated.capabilities == frozenset({Capability.FILESYSTEM_WRITE})


def test_input_limits_enforced_by_registry() -> None:
    reg = ToolRegistry(strict_governance=True)
    spec = ToolSpec(
        tool_id="bounded.tool",
        input_schema={"text": str, "items": list},
        optional_params=frozenset({"items"}),
        risk_level=ToolRiskLevel.READ_ONLY,
        reversibility=ReversibilityLevel.REVERSIBLE,
        sandbox_profile=SandboxProfile.READ_ONLY_LOCAL,
        audit_level=AuditLevel.STANDARD,
        input_limits=InputLimits(
            max_args_bytes=128, max_string_length=16, max_list_items=2
        ),
    )
    reg.register(spec, _noop_handler)

    with pytest.raises(ToolValidationError, match="max_string_length"):
        reg.validate_call(
            ToolCall(tool_id="bounded.tool", arguments={"text": "x" * 17})
        )

    with pytest.raises(ToolValidationError, match="max_list_items"):
        reg.validate_call(
            ToolCall(
                tool_id="bounded.tool", arguments={"text": "ok", "items": [1, 2, 3]}
            )
        )


def test_snapshot_adapter_protocol_contract() -> None:
    class _DummyAdapter:
        @property
        def resource_type(self) -> str:
            return "file"

        def supports_reversibility(self, reversibility: ReversibilityLevel) -> bool:
            return reversibility is ReversibilityLevel.REVERSIBLE

        async def capture_before(self, target: SnapshotTarget) -> SnapshotRecord:
            return SnapshotRecord(
                snapshot_id="snap-1",
                resource_type=target.resource_type,
                resource_id=target.resource_id,
                sha256="0" * 64,
                created_at=1.0,
                storage_ref="mem://1",
                reversibility=ReversibilityLevel.REVERSIBLE,
            )

        async def verify_snapshot(self, record: SnapshotRecord) -> bool:
            return len(record.sha256) == 64

        async def restore(self, record: SnapshotRecord) -> SnapshotResult:
            return SnapshotResult(success=True, snapshot_id=record.snapshot_id)

    adapter = _DummyAdapter()
    assert isinstance(adapter, SnapshotAdapter)
    rec = asyncio.run(adapter.capture_before(SnapshotTarget("file", "a.txt")))
    assert asyncio.run(adapter.verify_snapshot(rec)) is True
    assert asyncio.run(adapter.restore(rec)).success is True
    assert not any(
        "PySide6" in m
        for m in sys.modules
        if m.startswith("jarvis.security.snapshot_interfaces")
    )
