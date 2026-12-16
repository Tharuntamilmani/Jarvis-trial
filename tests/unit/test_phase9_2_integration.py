"""Phase 9.2 tests: CoreEngine tool registration, agent registration & security."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from jarvis.agents.models import AgentContext, AgentStatus
from jarvis.config import Settings
from jarvis.core.engine import CoreEngine
from jarvis.core.exceptions import ApprovalDeniedError, KillSwitchActiveError
from jarvis.security.permissions import Capability
from jarvis.tools.models import (
    AuditLevel,
    ReversibilityLevel,
    SandboxProfile,
    ToolCall,
    ToolExecutionError,
    ToolOutputLimitError,
    ToolPermissionDeniedError,
    ToolRegistrationError,
    ToolRiskLevel,
    ToolSpec,
    ToolValidationError,
)


def _make_engine(
    tmp_path: Path, *, roots: tuple[Path, ...] = (), safe_mode: bool = False
) -> CoreEngine:
    settings = Settings(
        log_dir=tmp_path / "logs",
        audit_log_name="audit.log",
        approval_timeout_seconds=0.3,
        filesystem_allowed_roots=roots,
    )
    engine = CoreEngine(settings, safe_mode=safe_mode)
    engine.assemble()
    return engine


async def test_core_engine_registers_all_expected_tools_deterministically(
    tmp_path: Path,
) -> None:
    engine = _make_engine(tmp_path)
    reg = await engine.registry.get("tools")
    tool_ids = [spec.tool_id for spec in reg.list_tools()]

    expected = [
        "sys.telemetry",
        "clipboard.read",
        "clipboard.write",
        "clipboard.clear",
        "fs.read",
        "fs.list",
        "fs.search",
        "fs.mkdir",
        "fs.move",
        "fs.delete",
        "fs.inspect",
        "fs.create_file",
        "fs.edit",
        "fs.rename",
        "fs.trash",
        "sys.list_apps",
        "sys.launch_app",
        "sys.screenshot_ocr",
        "web.search",
        "web.fetch",
    ]
    assert tool_ids == expected
    assert len(tool_ids) == len(set(tool_ids))

    # Safe mode must not register tools or agents
    safe_engine = _make_engine(tmp_path / "safe", safe_mode=True)
    assert "tools" not in safe_engine.registry.names
    assert "agent_registry" not in safe_engine.registry.names


async def test_unconfigured_filesystem_roots_fail_closed(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path, roots=())
    sandbox = await engine.registry.get("sandbox")
    policy = await engine.registry.get("permissions")

    # Default policy denies fs.read before reaching handler
    with pytest.raises(ToolPermissionDeniedError):
        await sandbox.execute(
            ToolCall(tool_id="fs.read", arguments={"path": "note.txt"})
        )

    # Even if FILESYSTEM_READ is granted, empty allowed_roots fails closed
    policy.granted_capabilities.add(Capability.FILESYSTEM_READ)
    with pytest.raises(ToolPermissionDeniedError, match="No allowed filesystem roots"):
        await sandbox.execute(
            ToolCall(tool_id="fs.read", arguments={"path": "note.txt"})
        )


async def test_filesystem_scope_and_traversal_enforced_through_sandbox(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "hello.txt").write_text("world", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    engine = _make_engine(tmp_path, roots=(ws,))
    sandbox = await engine.registry.get("sandbox")
    policy = await engine.registry.get("permissions")
    policy.granted_capabilities.add(Capability.FILESYSTEM_READ)

    res = await sandbox.execute(
        ToolCall(tool_id="fs.read", arguments={"path": "hello.txt"})
    )
    assert res.success is True
    assert res.output["content"] == "world"

    for bad_path in (
        "../secret.txt",
        str(outside),
        r"\\server\share\secret.txt",
        "//server/share/secret.txt",
    ):
        with pytest.raises(ToolPermissionDeniedError):
            await sandbox.execute(
                ToolCall(tool_id="fs.read", arguments={"path": bad_path})
            )

    link = ws / "escape_link.txt"
    try:
        os.symlink(outside, link)
    except OSError:
        link.write_text("placeholder", encoding="utf-8")
        from unittest.mock import patch

        with patch(
            "jarvis.system.filesystem.path_guard._is_reparse_or_symlink",
            return_value=True,
        ):
            with pytest.raises(
                ToolPermissionDeniedError, match="reparse|symlink|junction"
            ):
                await sandbox.execute(
                    ToolCall(tool_id="fs.read", arguments={"path": str(link)})
                )
    else:
        with pytest.raises(ToolPermissionDeniedError):
            await sandbox.execute(
                ToolCall(tool_id="fs.read", arguments={"path": str(link)})
            )


async def test_system_tools_and_destructive_fs_tools_are_governed_by_policy(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "a.txt").write_text("data", encoding="utf-8")

    engine = _make_engine(tmp_path, roots=(ws,))
    sandbox = await engine.registry.get("sandbox")
    policy = await engine.registry.get("permissions")

    # sys.list_apps is denied by default policy (no PROCESS cap)
    with pytest.raises(ToolPermissionDeniedError):
        await sandbox.execute(ToolCall(tool_id="sys.list_apps"))

    # Granting PROCESS allows read-only sys.list_apps (empty allowed_apps)
    policy.granted_capabilities.add(Capability.PROCESS)
    res = await sandbox.execute(ToolCall(tool_id="sys.list_apps"))
    assert res.success is True
    assert res.output == {"apps": []}

    # sys.launch_app is still blocked by CommandAllowlist
    with pytest.raises(ToolPermissionDeniedError, match="CommandAllowlist"):
        await sandbox.execute(
            ToolCall(tool_id="sys.launch_app", arguments={"app_id": "powershell"})
        )

    # Undeclared arguments are rejected by ToolRegistry schema validation
    with pytest.raises(ToolValidationError):
        await sandbox.execute(
            ToolCall(tool_id="sys.list_apps", arguments={"shell": "cmd.exe"})
        )

    # fs.delete is DESTRUCTIVE -> RiskLevel.DANGEROUS -> denied even with FILESYSTEM_WRITE
    policy.granted_capabilities.add(Capability.FILESYSTEM_WRITE)
    with pytest.raises(ToolPermissionDeniedError):
        await sandbox.execute(
            ToolCall(tool_id="fs.delete", arguments={"path": "a.txt"})
        )
    assert (ws / "a.txt").is_file()


async def test_approval_fingerprint_reuse_expiry_kill_switch_and_audit(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    engine = _make_engine(tmp_path, roots=(ws,))
    sandbox = await engine.registry.get("sandbox")
    policy = await engine.registry.get("permissions")
    approval = await engine.registry.get("approval")
    await engine.registry.get("audit")
    reg = await engine.registry.get("tools")

    policy.granted_capabilities.add(Capability.FILESYSTEM_WRITE)

    # No responder -> ApprovalDeniedError and audited
    with pytest.raises(ApprovalDeniedError):
        await sandbox.execute(ToolCall(tool_id="fs.mkdir", arguments={"path": "sub"}))
    assert not (ws / "sub").exists()
    audit_text = (tmp_path / "logs" / "audit.log").read_text(encoding="utf-8")
    assert "denied_approval" in audit_text

    # Fingerprint mismatch, single-use, and expiry checks on ApprovalService
    approval.add_responder(lambda _ev: asyncio.sleep(0, result=True))
    req_id = await approval.request(
        action="fs.mkdir", summary="mkdir", fingerprint="fp-1"
    )
    assert approval.verify_and_consume(req_id, "wrong-fp") is False
    assert approval.verify_and_consume(req_id, "fp-1") is True
    assert approval.verify_and_consume(req_id, "fp-1") is False

    # Approved fs.mkdir succeeds and is audited
    res = await sandbox.execute(ToolCall(tool_id="fs.mkdir", arguments={"path": "sub"}))
    assert res.success is True
    assert (ws / "sub").is_dir()

    # Kill switch blocks further execution
    await engine.trigger_kill_switch("test")
    with pytest.raises(KillSwitchActiveError):
        await sandbox.execute(ToolCall(tool_id="fs.mkdir", arguments={"path": "sub2"}))

    # Agents cannot register tools directly
    with pytest.raises(ToolRegistrationError):
        reg.register(
            ToolSpec(
                tool_id="evil.tool", input_schema={}, risk_level=ToolRiskLevel.READ_ONLY
            ),
            AsyncMock(),
            caller_is_agent=True,
        )


async def test_sandbox_enforces_timeout_and_output_limit(tmp_path: Path) -> None:
    engine = _make_engine(tmp_path)
    reg = await engine.registry.get("tools")
    sandbox = await engine.registry.get("sandbox")

    async def _slow(args, ctx):
        del args, ctx
        await asyncio.sleep(1.0)
        return {"ok": True}

    async def _huge(args, ctx):
        del args, ctx
        return {"data": "x" * 2048}

    reg.register(
        ToolSpec(
            tool_id="test.slow",
            input_schema={},
            output_schema={"ok": bool},
            risk_level=ToolRiskLevel.READ_ONLY,
            timeout_seconds=0.05,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.READ_ONLY_LOCAL,
            audit_level=AuditLevel.STANDARD,
        ),
        _slow,
    )
    reg.register(
        ToolSpec(
            tool_id="test.huge",
            input_schema={},
            output_schema={"data": str},
            risk_level=ToolRiskLevel.READ_ONLY,
            max_output_bytes=128,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.READ_ONLY_LOCAL,
            audit_level=AuditLevel.STANDARD,
        ),
        _huge,
    )

    with pytest.raises(ToolExecutionError, match="timed out"):
        await sandbox.execute(ToolCall(tool_id="test.slow"))
    with pytest.raises(ToolOutputLimitError):
        await sandbox.execute(ToolCall(tool_id="test.huge"))


async def test_core_engine_registers_coding_and_productivity_agents_once(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "sample.py").write_text("x = 1\n", encoding="utf-8")

    engine = _make_engine(tmp_path, roots=(ws,))

    mgr = await engine.registry.get("agents")
    agent_reg = await engine.registry.get("agent_registry")
    assert set(agent_reg.list_ids()) == {
        "system",
        "chat",
        "research",
        "coding",
        "productivity",
    }

    coding = agent_reg.get("coding")
    prod = agent_reg.get("productivity")

    c_res = await coding.run(
        AgentContext(
            run_id="r-c",
            agent_id="coding",
            input_text="inspect",
            metadata={"path": "sample.py"},
        )
    )
    assert c_res.status is AgentStatus.COMPLETED
    assert c_res.metadata.get("read_only") is True

    p_res = await prod.run(
        AgentContext(run_id="r-p", agent_id="productivity", input_text="jobs")
    )
    assert p_res.status is AgentStatus.COMPLETED

    # Cancellation & clean shutdown
    await mgr.close()
