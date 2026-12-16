"""Tests for v2 Phase 1 Step 2: Audit Failure Handling & Emergency Spool."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import AuditSubsystemDegraded, AuditSubsystemRecovered
from jarvis.core.lifecycle import LifecycleManager
from jarvis.core.service_registry import ServiceRegistry
from jarvis.security.allowlist import CommandAllowlist
from jarvis.security.approval import ApprovalService
from jarvis.security.audit import (
    AuditDegradedError,
    AuditPersistenceError,
    AuditService,
)
from jarvis.security.permissions import Capability, PermissionPolicy
from jarvis.security.sandbox import ExecutionSandbox
from jarvis.tools import (
    AuditLevel,
    ReversibilityLevel,
    SandboxProfile,
    ToolCall,
    ToolExecutionError,
    ToolRegistry,
    ToolRiskLevel,
    ToolSpec,
)


class _FakeSessionCtx:
    def __init__(self, db: "_FakeAuditDB") -> None:
        self._db = db

    async def __aenter__(self) -> "_FakeAuditDB":
        return self._db

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _FakeAuditDB:
    """In-memory fake DB simulating PostgreSQL audit_log failures & recovery."""

    def __init__(self) -> None:
        self.fail_on_results: set[str] = set()
        self.fail_all: bool = False
        self.rows: list[Any] = []
        self._next_id = 1

    def session(self) -> _FakeSessionCtx:
        return _FakeSessionCtx(self)

    def add(self, row: Any) -> None:
        if self.fail_all or getattr(row, "result", "") in self.fail_on_results:
            raise RuntimeError("simulated PostgreSQL write failure")
        row.id = self._next_id
        self._next_id += 1
        self.rows.append(row)

    async def scalars(self, stmt: Any) -> Any:
        del stmt
        rows = list(reversed(self.rows))

        class _Res:
            def all(self_inner) -> list[Any]:
                return rows

        return _Res()


def _make_env(
    tmp_path: Path,
    *,
    db: _FakeAuditDB | None = None,
    require_db_audit: bool = True,
) -> tuple[Settings, EventBus, AuditService, ExecutionSandbox, ToolRegistry]:
    settings = Settings(
        log_dir=tmp_path / "logs",
        audit_log_path=tmp_path / "logs" / "audit.log",
        approval_timeout_seconds=0.5,
    )
    bus = EventBus()
    audit = AuditService(settings, bus, database=db)
    reg = ToolRegistry(strict_governance=True)
    approval = ApprovalService(settings, bus)
    approval.add_responder(lambda _ev: asyncio.sleep(0, result=True))
    policy = PermissionPolicy(
        granted_capabilities={
            Capability.FILESYSTEM_READ,
            Capability.FILESYSTEM_WRITE,
        },
        reversible_requires_approval=False,
    )
    sandbox = ExecutionSandbox(
        registry=reg,
        policy=policy,
        allowlist=CommandAllowlist(),
        approval=approval,
        audit=audit,
        lifecycle=LifecycleManager(ServiceRegistry(), bus),
        require_db_audit=require_db_audit,
        require_classified_specs=True,
    )
    return settings, bus, audit, sandbox, reg


def _register_tools(reg: ToolRegistry, counter: dict[str, int]) -> None:
    async def _write_op(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        del ctx
        counter["writes"] += 1
        if args.get("should_fail"):
            raise ToolExecutionError("simulated tool failure")
        return {"ok": True}

    async def _read_op(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        del args, ctx
        counter["reads"] += 1
        return {"ok": True}

    reg.register(
        ToolSpec(
            tool_id="test.write",
            input_schema={"should_fail": bool, "secret_token": str},
            optional_params=frozenset({"should_fail", "secret_token"}),
            output_schema={"ok": bool},
            capabilities=frozenset({Capability.FILESYSTEM_WRITE}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
        ),
        _write_op,
    )
    reg.register(
        ToolSpec(
            tool_id="test.read",
            input_schema={},
            output_schema={"ok": bool},
            capabilities=frozenset({Capability.FILESYSTEM_READ}),
            risk_level=ToolRiskLevel.READ_ONLY,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.READ_ONLY_LOCAL,
            audit_level=AuditLevel.STANDARD,
        ),
        _read_op,
    )


@pytest.mark.asyncio
async def test_pre_execution_audit_failure_blocks_execution(tmp_path: Path) -> None:
    db = _FakeAuditDB()
    db.fail_on_results.add("started")
    _, _, _, sandbox, reg = _make_env(tmp_path, db=db)
    counter = {"writes": 0, "reads": 0}
    _register_tools(reg, counter)

    with pytest.raises(AuditPersistenceError):
        await sandbox.execute(ToolCall(tool_id="test.write", arguments={}))

    assert counter["writes"] == 0


@pytest.mark.asyncio
async def test_post_execution_audit_failure_spools_and_preserves_success_outcome(
    tmp_path: Path,
) -> None:
    db = _FakeAuditDB()
    db.fail_on_results.add("completed")
    _, bus, audit, sandbox, reg = _make_env(tmp_path, db=db)
    degraded_events: list[AuditSubsystemDegraded] = []
    bus.subscribe(AuditSubsystemDegraded, degraded_events.append)  # type: ignore[arg-type]

    counter = {"writes": 0, "reads": 0}
    _register_tools(reg, counter)

    result = await sandbox.execute(
        ToolCall(tool_id="test.write", arguments={"secret_token": "super-secret-123"})
    )
    assert counter["writes"] == 1
    assert result.success is True
    assert result.audit_persisted is False
    assert result.audit_degraded is True
    assert audit.is_degraded is True
    assert audit.pending_spool_count == 1
    assert len(degraded_events) == 1

    raw_spool = audit.spool_path.read_text(encoding="utf-8")
    assert "super-secret-123" not in raw_spool
    entry = json.loads(raw_spool.splitlines()[0])
    assert entry["tool"] == "test.write"
    assert entry["result"] == "completed"
    assert entry["event_id"]


@pytest.mark.asyncio
async def test_post_execution_audit_failure_preserves_tool_failure_outcome(
    tmp_path: Path,
) -> None:
    db = _FakeAuditDB()
    db.fail_on_results.add("denied_or_rejected")
    _, _, audit, sandbox, reg = _make_env(tmp_path, db=db)
    counter = {"writes": 0, "reads": 0}
    _register_tools(reg, counter)

    with pytest.raises(ToolExecutionError, match="simulated tool failure"):
        await sandbox.execute(
            ToolCall(tool_id="test.write", arguments={"should_fail": True})
        )

    assert counter["writes"] == 1
    assert audit.is_degraded is True
    assert audit.pending_spool_count == 1


@pytest.mark.asyncio
async def test_degraded_mode_blocks_consequential_but_allows_readonly(
    tmp_path: Path,
) -> None:
    db = _FakeAuditDB()
    db.fail_on_results.add("completed")
    _, _, audit, sandbox, reg = _make_env(tmp_path, db=db)
    counter = {"writes": 0, "reads": 0}
    _register_tools(reg, counter)

    await sandbox.execute(ToolCall(tool_id="test.write", arguments={}))
    assert audit.is_degraded is True

    with pytest.raises(AuditDegradedError):
        await sandbox.execute(ToolCall(tool_id="test.write", arguments={}))
    assert counter["writes"] == 1

    read_res = await sandbox.execute(ToolCall(tool_id="test.read", arguments={}))
    assert read_res.success is True
    assert counter["reads"] == 1


@pytest.mark.asyncio
async def test_restart_preserves_degraded_state_and_reconciliation_recovers(
    tmp_path: Path,
) -> None:
    db = _FakeAuditDB()
    db.fail_on_results.add("completed")
    settings, bus, audit, sandbox, reg = _make_env(tmp_path, db=db)
    counter = {"writes": 0, "reads": 0}
    _register_tools(reg, counter)

    await sandbox.execute(ToolCall(tool_id="test.write", arguments={}))
    assert audit.is_degraded is True

    # Simulate application restart with a fresh AuditService pointing at same paths
    bus2 = EventBus()
    recovered_events: list[AuditSubsystemRecovered] = []
    bus2.subscribe(AuditSubsystemRecovered, recovered_events.append)  # type: ignore[arg-type]
    audit2 = AuditService(settings, bus2, database=db)

    assert audit2.is_degraded is True
    assert audit2.pending_spool_count == 1

    # DB still failing -> reconciliation fails and preserves spool & degraded state
    rec_fail = await audit2.reconcile()
    assert rec_fail.failed == 1
    assert audit2.is_degraded is True
    assert audit2.pending_spool_count == 1

    # Restore DB health -> reconciliation succeeds and clears degraded state
    db.fail_on_results.clear()
    rec_ok = await audit2.reconcile()
    assert rec_ok.reconciled == 1
    assert rec_ok.failed == 0
    assert audit2.is_degraded is False
    assert audit2.pending_spool_count == 0
    assert len(recovered_events) == 1

    # Replay / second reconcile is idempotent (no duplicate DB rows)
    before_rows = len(db.rows)
    rec_again = await audit2.reconcile()
    assert rec_again.reconciled == 0
    assert len(db.rows) == before_rows


@pytest.mark.asyncio
async def test_duplicate_replay_and_interrupted_reconciliation_are_idempotent(
    tmp_path: Path,
) -> None:
    db = _FakeAuditDB()
    settings, bus, audit, _, _ = _make_env(tmp_path, db=db)

    # Manually spool two records, then simulate interrupted reconciliation where
    # record 1 already landed in primary JSONL/DB before crash.
    ev1 = audit.spool_post_execution_failure(
        "test.write",
        tool="test.write",
        result="completed",
        approved_by="user",
        detail={"call_id": "c1", "correlation_id": "corr1"},
        failure_reason="db_down",
    )
    ev2 = audit.spool_post_execution_failure(
        "test.write",
        tool="test.write",
        result="completed",
        approved_by="user",
        detail={"call_id": "c2", "correlation_id": "corr2"},
        failure_reason="db_down",
    )
    assert audit.pending_spool_count == 2

    # Simulate partial prior replay of ev1 into DB
    await audit.record_async(
        "test.write",
        tool="test.write",
        result="completed",
        approved_by="user",
        detail={"call_id": "c1", "correlation_id": "corr1", "event_id": ev1},
        require_db=True,
    )
    rows_before = len(db.rows)

    summary = await audit.reconcile()
    assert summary.skipped_duplicates == 1
    assert summary.reconciled == 1
    assert len(db.rows) == rows_before + 1
    assert audit.is_degraded is False
    assert ev2 != ev1


@pytest.mark.asyncio
async def test_corrupted_spool_records_are_quarantined_and_keep_degraded(
    tmp_path: Path,
) -> None:
    db = _FakeAuditDB()
    settings, bus, audit, _, _ = _make_env(tmp_path, db=db)

    audit.spool_path.parent.mkdir(parents=True, exist_ok=True)
    audit.spool_path.write_text("{corrupted-json\n", encoding="utf-8")

    audit_restarted = AuditService(settings, bus, database=db)
    assert audit_restarted.is_degraded is True

    summary = await audit_restarted.reconcile()
    assert summary.corrupted == 1
    assert audit_restarted.is_degraded is True
    assert audit_restarted.corrupted_spool_path.exists()
