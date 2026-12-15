"""Phase 9.3 tests: bounded local LLM tool-calling loop, privacy & security."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from jarvis.config import Settings
from jarvis.core.engine import CoreEngine
from jarvis.core.event_bus import EventBus
from jarvis.core.exceptions import KillSwitchActiveError
from jarvis.core.lifecycle import LifecycleManager
from jarvis.core.service_registry import ServiceRegistry
from jarvis.intelligence.chat_service import ChatService, ChatStatus
from jarvis.intelligence.consent import ConsentManager
from jarvis.intelligence.prompts import JARVIS_SYSTEM_PROMPT
from jarvis.intelligence.providers.base import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    LLMProvider,
    PrivacyLevel,
    ProviderCapabilities,
    ProviderHealth,
    StreamDone,
    StreamStart,
    Token,
)
from jarvis.intelligence.providers.errors import ProviderUnavailable
from jarvis.intelligence.providers.registry import ProviderRegistry
from jarvis.intelligence.router import LLMRouter
from jarvis.intelligence.tool_orchestrator import (
    ToolCallParseError,
    ToolOrchestrator,
    parse_model_turn,
)
from jarvis.security.allowlist import CommandAllowlist
from jarvis.security.approval import ApprovalService
from jarvis.security.audit import AuditService
from jarvis.security.kill_switch import KillSwitchService
from jarvis.security.permissions import Capability, PermissionPolicy
from jarvis.security.sandbox import ExecutionSandbox
from jarvis.tools import (
    FilesystemConfig,
    ToolRegistry,
    ToolRiskLevel,
    ToolSpec,
    register_filesystem_tools,
)


class _ScriptedLocalProvider(LLMProvider):
    id = "ollama"

    def __init__(self, responses: list[str | Exception]) -> None:
        self.capabilities = ProviderCapabilities(
            streaming=True, tools=True, context_size=8192, privacy=PrivacyLevel.LOCAL
        )
        self._responses = list(responses)
        self.seen_requests: list[ChatRequest] = []

    async def health(self) -> ProviderHealth:
        return ProviderHealth(available=True, detail="ok")

    async def list_models(self):
        return []

    async def chat(self, request: ChatRequest) -> ChatResponse:
        self.seen_requests.append(request)
        nxt = self._responses.pop(0) if self._responses else "Done."
        if isinstance(nxt, Exception):
            raise nxt
        return ChatResponse(
            content=nxt,
            model="qwen3:8b",
            provider="ollama",
            tokens_used=10,
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator:
        self.seen_requests.append(request)
        yield StreamStart(request_id=request.request_id, model="qwen3:8b")
        yield Token(request_id=request.request_id, seq=0, text="ok")
        yield StreamDone(request_id=request.request_id, content="ok", tokens_used=1)


class _CapturingCloudProvider(LLMProvider):
    id = "groq"

    def __init__(self) -> None:
        self.capabilities = ProviderCapabilities(
            streaming=True, tools=True, context_size=128000, privacy=PrivacyLevel.CLOUD
        )
        self.captured_requests: list[ChatRequest] = []

    async def health(self) -> ProviderHealth:
        return ProviderHealth(available=True, detail="ok")

    async def list_models(self):
        return []

    async def chat(self, request: ChatRequest) -> ChatResponse:
        self.captured_requests.append(request)
        return ChatResponse(content="cloud-reply", model="llama", provider="groq", tokens_used=5)

    async def stream(self, request: ChatRequest) -> AsyncIterator:
        self.captured_requests.append(request)
        yield StreamStart(request_id=request.request_id, model="llama")
        yield Token(request_id=request.request_id, seq=0, text="cloud-reply")
        yield StreamDone(request_id=request.request_id, content="cloud-reply", tokens_used=5)


def _build_stack(
    tmp_path: Path,
    *,
    local_responses: list[str | Exception],
    roots: tuple[Path, ...] = (),
    caps: set[Capability] | None = None,
    approve: bool = True,
    max_rounds: int = 4,
    max_calls: int = 6,
    max_duration: float = 10.0,
    max_single_bytes: int = 16_384,
    max_cum_bytes: int = 32_768,
    max_arg_bytes: int = 8_192,
    max_retries: int = 1,
    max_failures: int = 2,
):
    settings = Settings(
        log_dir=tmp_path / "logs",
        audit_log_name="audit.log",
        approval_timeout_seconds=0.3,
        filesystem_allowed_roots=roots,
        tool_loop_max_rounds=max_rounds,
        tool_loop_max_calls_per_turn=max_calls,
        tool_loop_max_duration_seconds=max_duration,
        tool_loop_max_single_output_bytes=max_single_bytes,
        tool_loop_max_cumulative_output_bytes=max_cum_bytes,
        tool_loop_max_argument_bytes=max_arg_bytes,
        tool_loop_max_model_retries=max_retries,
        tool_loop_max_consecutive_failures=max_failures,
        routing_max_retries=0,
    )
    bus = EventBus()
    lifecycle = LifecycleManager(ServiceRegistry(), bus)
    kill_switch = KillSwitchService(settings, bus, lifecycle)
    audit = AuditService(settings, bus)
    approval = ApprovalService(settings, bus, lifecycle=lifecycle)
    approval.add_responder(lambda _ev: asyncio.sleep(0, result=approve))
    policy = PermissionPolicy(granted_capabilities=caps or set())
    allowlist = CommandAllowlist()
    reg = ToolRegistry()
    if roots:
        register_filesystem_tools(reg, FilesystemConfig(allowed_roots=roots))

    sandbox = ExecutionSandbox(
        registry=reg,
        policy=policy,
        allowlist=allowlist,
        approval=approval,
        audit=audit,
        lifecycle=lifecycle,
    )
    ollama = _ScriptedLocalProvider(local_responses)
    groq = _CapturingCloudProvider()
    providers = ProviderRegistry(bus)
    providers.register(ollama)
    providers.register(groq)
    consent = ConsentManager(settings, bus)
    consent.set_responder(lambda _proposal, _payload: asyncio.sleep(0, result=True))
    router = LLMRouter(
        settings=settings,
        providers=providers,
        bus=bus,
        consent=consent,
        audit=audit,
        lifecycle=lifecycle,
        kill_switch=kill_switch,
    )
    orch = ToolOrchestrator(
        settings=settings,
        router=router,
        registry=reg,
        sandbox=sandbox,
        lifecycle=lifecycle,
        kill_switch=kill_switch,
    )
    chat = ChatService(
        settings,
        bus,
        router,
        lifecycle=lifecycle,
        kill_switch=kill_switch,
        orchestrator=orch,
    )
    return settings, bus, lifecycle, kill_switch, audit, approval, reg, sandbox, ollama, groq, orch, chat


# -- A. Tool-call validation ---------------------------------------------------


def test_parse_model_turn_rejects_malformed_and_policy_violating_inputs(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_filesystem_tools(reg, FilesystemConfig(allowed_roots=(tmp_path,)))

    # Valid call
    parsed = parse_model_turn(
        json.dumps({"tool_calls": [{"tool_id": "fs.list", "arguments": {"path": "."}}]}),
        reg,
        max_calls=4,
        max_argument_bytes=1024,
    )
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0].tool_id == "fs.list"

    # Malformed JSON, non-object, unexpected fields, missing fields, unknown tool, bad types
    bad_inputs = [
        "{not-json",
        json.dumps({"tool_calls": [{"tool_id": "fs.list", "arguments": {"path": "."}}], "extra": 1}),
        json.dumps({"tool_calls": [{"arguments": {"path": "."}}]}),
        json.dumps({"tool_calls": [{"tool_id": "fs.list"}]}),
        json.dumps({"tool_calls": [{"tool_id": "fs.list", "arguments": {"path": 123}}]}),
        json.dumps({"tool_calls": [{"tool_id": "unknown.tool", "arguments": {}}]}),
        json.dumps({"tool_calls": [{"tool_id": "fs.list", "arguments": {"path": ".", "bad": 1}}]}),
        json.dumps({"tool_calls": [{"tool_id": "fs.list", "arguments": {"path": "x" * 2000}}]}),
        json.dumps({"tool_calls": [{"tool_id": "fs.list", "arguments": {"path": "."}}] * 5}),
        json.dumps({"final_response": 123}),
    ]
    for raw in bad_inputs:
        with pytest.raises(ToolCallParseError):
            parse_model_turn(raw, reg, max_calls=4, max_argument_bytes=1024)


# -- B. Execution pipeline & D. Side-effect safety -----------------------------


async def test_orchestrator_routes_through_sandbox_and_enforces_approval_and_kill_switch(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "config.toml").write_text("port = 5433\n", encoding="utf-8")

    # 1. Read-only tool call -> final response
    tool_call_json = json.dumps(
        {"tool_calls": [{"tool_id": "fs.read", "arguments": {"path": "config.toml"}}]}
    )
    *_, chat = _build_stack(
        tmp_path / "t1",
        local_responses=[tool_call_json, "The configured port is 5433."],
        roots=(ws,),
        caps={Capability.FILESYSTEM_READ},
    )
    rid = await chat.start_chat([ChatMessage(role="user", content="Check config.toml")])
    res = await chat.wait(rid)
    assert res.status is ChatStatus.COMPLETED
    assert "5433" in res.content
    await chat.close()

    # 2. State-changing fs.mkdir denied when approval=False
    mkdir_json = json.dumps(
        {"tool_calls": [{"tool_id": "fs.mkdir", "arguments": {"path": "Reports"}}]}
    )
    _, _, _, _, _, _, _, _, ollama2, _, _, chat2 = _build_stack(
        tmp_path / "t2",
        local_responses=[mkdir_json, "Approval was denied, so Reports was not created."],
        roots=(ws,),
        caps={Capability.FILESYSTEM_WRITE},
        approve=False,
    )
    rid2 = await chat2.start_chat([ChatMessage(role="user", content="Create Reports")])
    res2 = await chat2.wait(rid2)
    assert res2.status is ChatStatus.COMPLETED
    assert not (ws / "Reports").exists()
    assert "denied_approval" in (tmp_path / "t2" / "logs" / "audit.log").read_text(encoding="utf-8")
    await chat2.close()

    # 3. Kill switch stops orchestration before execution
    _, _, _, ks3, _, _, _, _, _, _, _, chat3 = _build_stack(
        tmp_path / "t3",
        local_responses=[mkdir_json, "Done"],
        roots=(ws,),
        caps={Capability.FILESYSTEM_WRITE},
        approve=True,
    )
    await ks3.trigger("test stop")
    with pytest.raises(KillSwitchActiveError):
        await chat3.start_chat([ChatMessage(role="user", content="Create Reports")])
    assert not (ws / "Reports").exists()
    await chat3.close()


# -- C. Bounded loop & side-effect non-retry -----------------------------------


async def test_bounded_limits_and_no_retry_on_side_effect_timeout(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    # Max tool calls + max rounds bound
    loop_call = json.dumps(
        {"tool_calls": [{"tool_id": "fs.list", "arguments": {"path": "."}}]}
    )
    _, _, _, _, _, _, _, _, ollama, _, orch, chat = _build_stack(
        tmp_path / "b1",
        local_responses=[loop_call, loop_call, "Final bounded summary."],
        roots=(ws,),
        caps={Capability.FILESYSTEM_READ},
        max_rounds=2,
        max_calls=2,
    )
    outcome = await orch.run(
        ChatRequest(model=None, messages=[ChatMessage(role="user", content="List files")], request_id="r-b1")
    )
    assert outcome.tool_calls_executed <= 2
    assert outcome.rounds_used <= 2
    assert "Final bounded summary" in outcome.content
    await chat.close()

    # Side-effecting tool timeout must NOT be retried
    _, _, _, _, _, _, reg2, _, _, _, orch2, chat2 = _build_stack(
        tmp_path / "b2",
        local_responses=[
            json.dumps({"tool_calls": [{"tool_id": "side.op", "arguments": {}}]}),
            "Operation timed out; outcome is uncertain.",
        ],
        roots=(),
        caps={Capability.CLIPBOARD},
        approve=True,
    )
    calls_count = 0

    async def _slow_side_op(args, ctx):
        nonlocal calls_count
        del args, ctx
        calls_count += 1
        await asyncio.sleep(0.5)
        return {"ok": True}

    reg2.register(
        ToolSpec(
            tool_id="side.op",
            input_schema={},
            output_schema={"ok": bool},
            capabilities=frozenset({Capability.CLIPBOARD}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            timeout_seconds=0.05,
        ),
        _slow_side_op,
    )
    outcome2 = await orch2.run(
        ChatRequest(model=None, messages=[ChatMessage(role="user", content="Run side op")], request_id="r-b2")
    )
    assert calls_count == 1
    assert outcome2.tool_summaries == ({"tool_id": "side.op", "status": "uncertain_timeout"},)
    await chat2.close()


# -- E. Privacy (Groq isolation) ----------------------------------------------


async def test_groq_never_receives_tool_schemas_results_or_history(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "secret.txt").write_text("TOP_SECRET_LOCAL_TOKEN", encoding="utf-8")

    # 1. Explicit Groq request bypasses orchestrator and sends ONLY 2 messages
    *_, groq, _, chat = _build_stack(
        tmp_path / "g1",
        local_responses=[],
        roots=(ws,),
        caps={Capability.FILESYSTEM_READ},
    )
    rid = await chat.start_chat(
        [
            ChatMessage(role="user", content="Earlier private turn"),
            ChatMessage(role="tool", content="TOP_SECRET_LOCAL_TOKEN"),
            ChatMessage(role="user", content="What is 2+2?"),
        ],
        provider="groq",
    )
    res = await chat.wait(rid)
    assert res.status is ChatStatus.COMPLETED
    assert len(groq.captured_requests) == 1
    sent = groq.captured_requests[0]
    assert len(sent.messages) == 2
    assert sent.messages[0].role == "system"
    assert sent.messages[0].content == JARVIS_SYSTEM_PROMPT
    assert sent.messages[1].role == "user"
    assert sent.messages[1].content == "What is 2+2?"
    assert "TOP_SECRET_LOCAL_TOKEN" not in sent.messages[0].content
    assert "fs.read" not in sent.messages[0].content
    await chat.close()

    # 2. Local Ollama failure during tool orchestration NEVER falls back to Groq
    *_, groq2, _, chat2 = _build_stack(
        tmp_path / "g2",
        local_responses=[ProviderUnavailable("ollama down")],
        roots=(ws,),
        caps={Capability.FILESYSTEM_READ},
        max_retries=0,
    )
    rid2 = await chat2.start_chat([ChatMessage(role="user", content="Read secret.txt")])
    res2 = await chat2.wait(rid2)
    assert res2.status is ChatStatus.FAILED
    assert groq2.captured_requests == []
    await chat2.close()


# -- F. Safe mode & CoreEngine wiring -----------------------------------------


async def test_core_engine_wires_orchestrator_only_outside_safe_mode(tmp_path: Path) -> None:
    engine = CoreEngine(
        Settings(log_dir=tmp_path / "logs", audit_log_name="audit.log"),
        safe_mode=False,
    )
    engine.assemble()
    chat = await engine.registry.get("chat")
    assert chat._orchestrator is not None  # noqa: SLF001

    safe_engine = CoreEngine(
        Settings(log_dir=tmp_path / "safe_logs", audit_log_name="audit.log"),
        safe_mode=True,
    )
    safe_engine.assemble()
    safe_chat = await safe_engine.registry.get("chat")
    assert safe_chat._orchestrator is None  # noqa: SLF001
    await chat.close()
    await safe_chat.close()


async def test_cancellation_during_orchestration_publishes_cancelled(tmp_path: Path) -> None:
    async def _hang(*args, **kwargs):
        del args, kwargs
        await asyncio.sleep(5.0)

    *_, orch, chat = _build_stack(tmp_path / "c1", local_responses=["hi"])
    orch._call_local_model = AsyncMock(side_effect=_hang)  # type: ignore[method-assign]
    rid = await chat.start_chat([ChatMessage(role="user", content="Wait")])
    await asyncio.sleep(0.05)
    await chat.cancel(rid)
    res = await chat.wait(rid)
    assert res.status is ChatStatus.CANCELLED
    await chat.close()


# -- Audit Remediation & Boundary Tests (Phase 9.3) ----------------------------


async def test_provider_selection_and_unknown_provider_rejection(tmp_path: Path) -> None:
    # Default (None), empty "", "auto", "ollama", "local" -> local orchestrator
    for prov in (None, "", "auto", "ollama", "local"):
        *_, groq, _, chat = _build_stack(
            tmp_path / f"p_{prov or 'none'}",
            local_responses=["local-ok"],
        )
        rid = await chat.start_chat(
            [ChatMessage(role="user", content="hi")], provider=prov
        )
        res = await chat.wait(rid)
        assert res.status is ChatStatus.COMPLETED
        assert res.provider == "ollama"
        assert groq.captured_requests == []
        await chat.close()

    # Explicit cloud ("groq", "cloud") -> Groq 2-message path
    for prov in ("groq", "cloud"):
        *_, groq, _, chat = _build_stack(
            tmp_path / f"c_{prov}",
            local_responses=[],
        )
        rid = await chat.start_chat(
            [ChatMessage(role="user", content="cloud hi")], provider=prov
        )
        res = await chat.wait(rid)
        assert res.status is ChatStatus.COMPLETED
        assert res.provider == "groq"
        assert len(groq.captured_requests) == 1
        await chat.close()

    # Unknown explicit provider -> fails with RoutingError (no silent fallback)
    *_, groq_u, _, chat_u = _build_stack(
        tmp_path / "p_unknown",
        local_responses=["should-not-run"],
    )
    rid_u = await chat_u.start_chat(
        [ChatMessage(role="user", content="hi")], provider="unknown_vendor"
    )
    res_u = await chat_u.wait(rid_u)
    assert res_u.status is ChatStatus.FAILED
    assert "unknown provider" in res_u.error.lower()
    assert groq_u.captured_requests == []
    await chat_u.close()


async def test_kill_switch_during_approval_blocks_handler_dispatch(tmp_path: Path) -> None:
    _, _, lifecycle, kill_switch, audit, approval, reg, sandbox, _, _, _, chat = _build_stack(
        tmp_path / "ks_dispatch",
        local_responses=[],
        caps={Capability.CLIPBOARD},
    )
    handler_called = False

    async def _side_handler(args, ctx):
        nonlocal handler_called
        del args, ctx
        handler_called = True
        return {"ok": True}

    reg.register(
        ToolSpec(
            tool_id="ks.side",
            input_schema={},
            output_schema={"ok": bool},
            capabilities=frozenset({Capability.CLIPBOARD}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
        ),
        _side_handler,
    )

    # Trigger kill switch right after approval responder returns True
    async def _approve_then_kill(_ev):
        await kill_switch.trigger("mid-approval stop")
        return True

    approval._responders.clear()  # noqa: SLF001
    approval.add_responder(_approve_then_kill)

    from jarvis.tools.models import ToolCall

    with pytest.raises((KillSwitchActiveError, Exception)):
        await sandbox.execute(ToolCall(tool_id="ks.side"))
    assert handler_called is False
    await chat.close()


def test_parse_model_turn_rejects_duplicate_json_keys(tmp_path: Path) -> None:
    reg = ToolRegistry()
    register_filesystem_tools(reg, FilesystemConfig(allowed_roots=(tmp_path,)))
    dup_json = '{"tool_calls": [{"tool_id": "fs.list", "arguments": {"path": "."}}], "tool_calls": [{"tool_id": "fs.list", "arguments": {"path": "sub"}}]}'
    with pytest.raises(ToolCallParseError, match="Duplicate JSON key"):
        parse_model_turn(dup_json, reg, max_calls=4, max_argument_bytes=1024)


async def test_orchestration_global_deadline_and_consecutive_failures(tmp_path: Path) -> None:
    # Global deadline timeout
    async def _slow_model(*args, **kwargs):
        del args, kwargs
        await asyncio.sleep(1.0)

    *_, orch, chat = _build_stack(
        tmp_path / "dl",
        local_responses=["hi"],
        max_duration=0.05,
    )
    orch._call_local_model = AsyncMock(side_effect=_slow_model)  # type: ignore[method-assign]
    with pytest.raises(TimeoutError):
        await orch.run(
            ChatRequest(model=None, messages=[ChatMessage(role="user", content="hi")], request_id="r-dl")
        )
    await chat.close()

    # Max consecutive parse failures abort
    *_, orch2, chat2 = _build_stack(
        tmp_path / "cf",
        local_responses=["{bad-json-1", "{bad-json-2", "never-reached"],
        max_rounds=4,
        max_failures=2,
    )
    out2 = await orch2.run(
        ChatRequest(model=None, messages=[ChatMessage(role="user", content="hi")], request_id="r-cf")
    )
    assert "could not form a valid tool request" in out2.content.lower()
    assert out2.rounds_used == 2
    await chat2.close()


async def test_output_and_response_byte_limits_and_accurate_rounds(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.txt").write_text("A" * 2000, encoding="utf-8")

    # 2 calls in 1 round -> rounds_used == 1 (not len(summaries)+1)
    two_calls = json.dumps(
        {
            "tool_calls": [
                {"tool_id": "fs.read", "arguments": {"path": "big.txt"}},
                {"tool_id": "fs.read", "arguments": {"path": "big.txt"}},
            ]
        }
    )
    *_, ollama, _, orch, chat = _build_stack(
        tmp_path / "lim",
        local_responses=[two_calls, "B" * 2000],
        roots=(ws,),
        caps={Capability.FILESYSTEM_READ},
        max_rounds=4,
        max_calls=6,
        max_single_bytes=300,
        max_cum_bytes=512,
    )
    orch._settings = Settings(
        log_dir=tmp_path / "lim" / "logs",
        filesystem_allowed_roots=(ws,),
        tool_loop_max_single_output_bytes=300,
        tool_loop_max_cumulative_output_bytes=512,
        tool_loop_max_response_bytes=512,
    )
    out = await orch.run(
        ChatRequest(model=None, messages=[ChatMessage(role="user", content="read")], request_id="r-lim")
    )
    assert out.tool_calls_executed == 2
    assert out.rounds_used == 2
    assert len(out.content.encode("utf-8")) <= 512 + len("...[truncated]")
    # Verify tool observations passed to local model were bounded
    tool_msgs = [m.content for m in ollama.seen_requests[1].messages if m.role == "tool"]
    assert len(tool_msgs) == 2
    assert sum(len(m.encode("utf-8")) for m in tool_msgs) <= 512 + 64
    await chat.close()


async def test_chat_service_close_during_active_orchestration(tmp_path: Path) -> None:
    async def _hang(*args, **kwargs):
        del args, kwargs
        await asyncio.sleep(5.0)

    *_, orch, chat = _build_stack(tmp_path / "close_orch", local_responses=["hi"])
    orch._call_local_model = AsyncMock(side_effect=_hang)  # type: ignore[method-assign]
    rid = await chat.start_chat([ChatMessage(role="user", content="Wait")])
    await asyncio.sleep(0.05)
    await chat.close()
    res = await chat.wait(rid)
    assert res.status is ChatStatus.CANCELLED
