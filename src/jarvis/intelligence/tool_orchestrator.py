"""Bounded local LLM tool-calling orchestrator (Phase 9.3, zero PySide6).

Implements the local-only action loop:
Understand -> Plan -> Authorize -> Execute -> Observe -> Respond.

Security invariants:
- Uses ONLY the local Ollama provider (``provider="ollama"``). Tool schemas,
  arguments, results, and observations NEVER leave the machine or reach Groq.
- Every tool execution goes exclusively through ``ExecutionSandbox.execute()``.
- Every call is strictly validated against the authoritative ``ToolRegistry``
  ``ToolSpec`` before dispatch.
- Side-effecting tools (``STATE_CHANGING`` / ``DESTRUCTIVE``) are never
  automatically retried.
- Kill-switch state is checked before orchestration, before authorization,
  immediately before each dispatch, between calls, and after async waits.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import time
from typing import TYPE_CHECKING, Any

from jarvis.config import Settings
from jarvis.core.exceptions import ApprovalDeniedError, KillSwitchActiveError
from jarvis.intelligence.providers.base import ChatMessage, ChatRequest
from jarvis.intelligence.providers.errors import ProviderError
from jarvis.monitoring.logging import get_logger
from jarvis.security.audit import redact_audit_detail
from jarvis.tools.models import (
    ToolCall,
    ToolExecutionError,
    ToolOutputLimitError,
    ToolPermissionDeniedError,
    ToolResult,
    ToolRiskLevel,
    ToolSpec,
    ToolValidationError,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from jarvis.core.lifecycle import LifecycleManager
    from jarvis.intelligence.router import LLMRouter
    from jarvis.security.kill_switch import KillSwitchService
    from jarvis.security.sandbox import ExecutionSandbox
    from jarvis.tools.registry import ToolRegistry

log = get_logger(__name__)

_MAX_ARG_NESTING_DEPTH = 4
_ALLOWED_ENVELOPE_KEYS = frozenset({"tool_calls", "final_response"})
_ALLOWED_CALL_KEYS = frozenset({"tool_id", "arguments", "call_id"})


class ToolCallParseError(ToolValidationError):
    """Model produced malformed or policy-violating tool-call JSON."""


@dataclass(frozen=True)
class ToolCallProposal:
    """Validated structured tool call proposed by the local LLM."""

    tool_id: str
    arguments: dict[str, Any]
    call_id: str = ""


@dataclass(frozen=True)
class ParsedModelTurn:
    """Result of parsing one local LLM orchestration turn."""

    tool_calls: tuple[ToolCallProposal, ...] = ()
    final_response: str = ""


@dataclass(frozen=True)
class OrchestrationOutcome:
    """Final bounded result returned to ChatService."""

    content: str
    tokens_used: int = 0
    provider: str = "ollama"
    model: str = ""
    tool_calls_executed: int = 0
    rounds_used: int = 0
    tool_summaries: tuple[dict[str, str], ...] = field(default_factory=tuple)


def _check_nesting_depth(value: Any, *, depth: int = 0) -> None:
    if depth > _MAX_ARG_NESTING_DEPTH:
        raise ToolCallParseError("Tool arguments exceed maximum nesting depth")
    if isinstance(value, dict):
        for v in value.values():
            _check_nesting_depth(v, depth=depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_nesting_depth(item, depth=depth + 1)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject JSON objects with duplicate keys (fail-closed)."""
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ToolCallParseError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """Extract a strict JSON object if the model emitted a structured envelope."""
    stripped = raw_text.strip()
    if not stripped:
        return None
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            stripped = "\n".join(lines[1:-1]).strip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ToolCallParseError("Malformed JSON in tool-call response") from exc
    if not isinstance(parsed, dict):
        raise ToolCallParseError("Tool-call response must be a JSON object")
    return parsed


def parse_model_turn(
    raw_text: str,
    registry: ToolRegistry,
    *,
    max_calls: int,
    max_argument_bytes: int,
) -> ParsedModelTurn:
    """Strictly parse a local model turn into validated tool calls or final text."""
    obj = _extract_json_object(raw_text)
    if obj is None:
        return ParsedModelTurn(final_response=raw_text.strip())

    unexpected = set(obj.keys()) - _ALLOWED_ENVELOPE_KEYS
    if unexpected:
        raise ToolCallParseError(
            f"Unexpected fields in tool-call envelope: {sorted(unexpected)}"
        )

    if "final_response" in obj and "tool_calls" not in obj:
        final_text = obj["final_response"]
        if not isinstance(final_text, str):
            raise ToolCallParseError("final_response must be a string")
        return ParsedModelTurn(final_response=final_text.strip())

    raw_calls = obj.get("tool_calls")
    if not isinstance(raw_calls, list) or not raw_calls:
        raise ToolCallParseError("tool_calls must be a non-empty list")
    if len(raw_calls) > max_calls:
        raise ToolCallParseError(
            f"Proposed {len(raw_calls)} tool calls exceeding limit ({max_calls})"
        )

    proposals: list[ToolCallProposal] = []
    for item in raw_calls:
        if not isinstance(item, dict):
            raise ToolCallParseError("Each tool call entry must be a JSON object")
        bad_keys = set(item.keys()) - _ALLOWED_CALL_KEYS
        if bad_keys:
            raise ToolCallParseError(
                f"Unexpected fields in tool call: {sorted(bad_keys)}"
            )
        tool_id = item.get("tool_id")
        if not isinstance(tool_id, str) or not tool_id.strip():
            raise ToolCallParseError("Tool call missing valid 'tool_id'")
        arguments = item.get("arguments")
        if not isinstance(arguments, dict):
            raise ToolCallParseError(
                f"Tool call {tool_id!r} missing dict 'arguments'"
            )
        call_id = item.get("call_id", "")
        if not isinstance(call_id, str):
            raise ToolCallParseError("call_id must be a string")

        encoded_args = json.dumps(arguments, ensure_ascii=False).encode("utf-8")
        if len(encoded_args) > max_argument_bytes:
            raise ToolCallParseError(
                f"Arguments for {tool_id!r} exceed {max_argument_bytes} bytes"
            )
        _check_nesting_depth(arguments)

        # Authoritative registry schema validation (rejects unknown tools,
        # undeclared params, missing required params, and invalid types).
        try:
            registry.validate_call(
                ToolCall(tool_id=tool_id.strip(), arguments=arguments)
            )
        except ToolExecutionError as exc:
            raise ToolCallParseError(str(exc)) from exc
        proposals.append(
            ToolCallProposal(
                tool_id=tool_id.strip(),
                arguments=arguments,
                call_id=call_id.strip(),
            )
        )

    return ParsedModelTurn(tool_calls=tuple(proposals))


def _format_tool_catalog(specs: tuple[ToolSpec, ...]) -> str:
    """Build a compact local-only tool catalog for Ollama."""
    entries = []
    for spec in specs:
        schema = {
            k: (v.__name__ if isinstance(v, type) else str(v))
            for k, v in spec.input_schema.items()
        }
        entries.append(
            {
                "tool_id": spec.tool_id,
                "description": spec.description,
                "parameters": schema,
                "optional": sorted(spec.optional_params),
                "risk": spec.risk_level.value,
            }
        )
    return json.dumps(entries, ensure_ascii=False)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore") + "...[truncated]"


class ToolOrchestrator:
    """Bounded local-only tool-calling loop using ExecutionSandbox."""

    def __init__(
        self,
        *,
        settings: Settings,
        router: LLMRouter,
        registry: ToolRegistry,
        sandbox: ExecutionSandbox,
        lifecycle: LifecycleManager | None = None,
        kill_switch: KillSwitchService | None = None,
    ) -> None:
        self._settings = settings
        self._router = router
        self._registry = registry
        self._sandbox = sandbox
        self._lifecycle = lifecycle
        self._kill_switch = kill_switch

    def _ensure_kill_switch_clear(self) -> None:
        if (
            self._kill_switch is not None and self._kill_switch.active
        ) or (
            self._lifecycle is not None and self._lifecycle.kill_switch_active
        ):
            raise KillSwitchActiveError("emergency stop is engaged")

    def _build_orchestration_messages(
        self, messages: list[ChatMessage]
    ) -> list[ChatMessage]:
        catalog = _format_tool_catalog(self._registry.list_tools())
        roots = tuple(str(r) for r in self._settings.filesystem_allowed_roots)
        roots_note = (
            f"Permitted filesystem roots: {list(roots)}."
            if roots
            else "No permitted filesystem roots are configured; do not invent paths."
        )
        system_instruction = (
            "You are JARVIS, a local desktop AI operator. "
            "You have access ONLY to the registered local tools listed below. "
            f"{roots_note} "
            "If no tool is needed, reply directly in plain natural language. "
            "If a tool is needed, respond ONLY with a JSON object of the form "
            '{"tool_calls": [{"tool_id": "<id>", "arguments": {...}}]}. '
            "Never invent tool names, never claim an action succeeded unless a "
            "tool observation confirms success, and never emit shell commands.\n"
            f"Registered tools: {catalog}"
        )
        return [ChatMessage(role="system", content=system_instruction), *messages]

    async def _call_local_model(
        self,
        messages: list[ChatMessage],
        *,
        request_id: str,
        model: str | None,
        temperature: float,
        max_tokens: int | None,
    ) -> tuple[str, int, str]:
        # Combined local model attempts are bounded by
        # (1 + tool_loop_max_model_retries) * (1 + routing_max_retries)
        # and the outer asyncio.timeout(tool_loop_max_duration_seconds).
        retries = self._settings.tool_loop_max_model_retries
        attempt = 0
        while True:
            self._ensure_kill_switch_clear()
            req = ChatRequest(
                model=model,
                messages=messages,
                request_id=request_id,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            try:
                outcome = await self._router.complete(
                    req, provider="ollama", model=model
                )
                self._ensure_kill_switch_clear()
                return (
                    outcome.response.content,
                    outcome.response.tokens_used,
                    outcome.model,
                )
            except (KillSwitchActiveError, asyncio.CancelledError):
                raise
            except ProviderError:
                if attempt >= retries:
                    raise
                attempt += 1

    def _bounded_observation(
        self,
        tool_id: str,
        status: str,
        payload: dict[str, Any],
        *,
        cumulative_bytes: int,
    ) -> tuple[str, int]:
        redacted = redact_audit_detail(payload)
        raw = json.dumps(
            {"tool_id": tool_id, "status": status, "result": redacted},
            ensure_ascii=False,
        )
        max_single = self._settings.tool_loop_max_single_output_bytes
        bounded = _truncate_utf8(raw, max_single)
        remaining = max(
            0, self._settings.tool_loop_max_cumulative_output_bytes - cumulative_bytes
        )
        if remaining <= 0:
            return (
                json.dumps(
                    {
                        "tool_id": tool_id,
                        "status": status,
                        "result": "cumulative output limit reached",
                    }
                ),
                cumulative_bytes,
            )
        bounded = _truncate_utf8(bounded, remaining)
        return bounded, cumulative_bytes + len(bounded.encode("utf-8"))

    async def run(
        self,
        request: ChatRequest,
        *,
        model_override: str | None = None,
        actor_id: str = "user",
        agent_run_id: str | None = None,
    ) -> OrchestrationOutcome:
        """Execute a bounded local tool-calling loop for one user turn."""
        self._ensure_kill_switch_clear()
        deadline = self._settings.tool_loop_max_duration_seconds
        async with asyncio.timeout(deadline):
            return await self._run_bounded(
                request,
                model_override=model_override,
                actor_id=actor_id,
                agent_run_id=agent_run_id,
            )

    async def _run_bounded(
        self,
        request: ChatRequest,
        *,
        model_override: str | None,
        actor_id: str,
        agent_run_id: str | None,
    ) -> OrchestrationOutcome:
        working_messages = self._build_orchestration_messages(list(request.messages))
        max_rounds = self._settings.tool_loop_max_rounds
        max_calls = self._settings.tool_loop_max_calls_per_turn
        max_failures = self._settings.tool_loop_max_consecutive_failures
        max_resp_bytes = self._settings.tool_loop_max_response_bytes

        total_tokens = 0
        total_calls = 0
        cumulative_output_bytes = 0
        consecutive_failures = 0
        resolved_model = model_override or self._settings.ollama_model
        summaries: list[dict[str, str]] = []
        started_at = time.monotonic()
        rounds_executed = 0

        for round_idx in range(1, max_rounds + 1):
            rounds_executed = round_idx
            self._ensure_kill_switch_clear()
            raw_reply, tokens, used_model = await self._call_local_model(
                working_messages,
                request_id=request.request_id,
                model=model_override,
                temperature=request.temperature,
                max_tokens=request.max_tokens,
            )
            total_tokens += tokens
            if used_model:
                resolved_model = used_model

            try:
                parsed = parse_model_turn(
                    raw_reply,
                    self._registry,
                    max_calls=max(1, max_calls - total_calls),
                    max_argument_bytes=self._settings.tool_loop_max_argument_bytes,
                )
            except ToolCallParseError as exc:
                consecutive_failures += 1
                log.warning(
                    "invalid local tool-call proposal for %s: %s",
                    request.request_id,
                    exc,
                )
                if consecutive_failures >= max_failures or round_idx >= max_rounds:
                    return OrchestrationOutcome(
                        content=(
                            "I could not form a valid tool request to complete "
                            "that safely. Please clarify what you would like me to do."
                        ),
                        tokens_used=total_tokens,
                        model=resolved_model,
                        tool_calls_executed=total_calls,
                        rounds_used=round_idx,
                        tool_summaries=tuple(summaries),
                    )
                working_messages.append(
                    ChatMessage(role="assistant", content=raw_reply)
                )
                working_messages.append(
                    ChatMessage(
                        role="user",
                        content=(
                            f"Invalid tool call ({exc}). Respond with plain text "
                            "or a valid JSON tool_calls object using registered tools."
                        ),
                    )
                )
                continue

            if not parsed.tool_calls:
                return OrchestrationOutcome(
                    content=_truncate_utf8(parsed.final_response, max_resp_bytes),
                    tokens_used=total_tokens,
                    model=resolved_model,
                    tool_calls_executed=total_calls,
                    rounds_used=round_idx,
                    tool_summaries=tuple(summaries),
                )

            consecutive_failures = 0
            working_messages.append(ChatMessage(role="assistant", content=raw_reply))

            for proposal in parsed.tool_calls:
                self._ensure_kill_switch_clear()
                if total_calls >= max_calls:
                    break
                total_calls += 1
                spec = self._registry.get_tool(proposal.tool_id)
                call = ToolCall(
                    tool_id=proposal.tool_id,
                    arguments=dict(proposal.arguments),
                    correlation_id=request.request_id,
                    actor_id=actor_id,
                    agent_run_id=agent_run_id,
                )
                status, obs_payload = await self._execute_one(call, spec)
                summaries.append({"tool_id": proposal.tool_id, "status": status})
                obs_text, cumulative_output_bytes = self._bounded_observation(
                    proposal.tool_id,
                    status,
                    obs_payload,
                    cumulative_bytes=cumulative_output_bytes,
                )
                working_messages.append(ChatMessage(role="tool", content=obs_text))
                self._ensure_kill_switch_clear()

            if total_calls >= max_calls:
                break
            if (
                time.monotonic() - started_at
                >= self._settings.tool_loop_max_duration_seconds
            ):
                break

        # Final synthesis turn without further tool calls
        self._ensure_kill_switch_clear()
        final_messages = [
            *working_messages,
            ChatMessage(
                role="user",
                content=(
                    "Provide your concise final answer to the user based strictly "
                    "on the tool observations above. Do not call more tools."
                ),
            ),
        ]
        raw_final, tokens, used_model = await self._call_local_model(
            final_messages,
            request_id=request.request_id,
            model=model_override,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
        )
        total_tokens += tokens
        if used_model:
            resolved_model = used_model
        final_text = raw_final.strip()
        try:
            obj = _extract_json_object(final_text)
        except ToolCallParseError:
            obj = None
        if obj is not None and "tool_calls" in obj:
            final_text = (
                "I reached the step limit for this request after completing "
                f"{total_calls} tool operation(s)."
            )
        elif obj is not None and isinstance(obj.get("final_response"), str):
            final_text = obj["final_response"].strip()
        return OrchestrationOutcome(
            content=_truncate_utf8(final_text, max_resp_bytes),
            tokens_used=total_tokens,
            model=resolved_model,
            tool_calls_executed=total_calls,
            rounds_used=rounds_executed,
            tool_summaries=tuple(summaries),
        )

    async def _execute_one(
        self, call: ToolCall, spec: ToolSpec
    ) -> tuple[str, dict[str, Any]]:
        """Execute a single ToolCall through ExecutionSandbox (no side-effect retry)."""
        self._ensure_kill_switch_clear()
        try:
            result: ToolResult = await self._sandbox.execute(call)
            self._ensure_kill_switch_clear()
            if result.success:
                return "succeeded", result.output
            return "failed", {"error": result.error or "tool execution failed"}
        except KillSwitchActiveError:
            raise
        except asyncio.CancelledError:
            raise
        except ApprovalDeniedError:
            return "denied_approval", {
                "error": "This action requires your approval and was not approved."
            }
        except ToolPermissionDeniedError as exc:
            return "denied_permission", {"error": str(exc)}
        except ToolOutputLimitError as exc:
            return "failed_output_limit", {"error": str(exc)}
        except ToolValidationError as exc:
            return "failed_validation", {"error": str(exc)}
        except ToolExecutionError as exc:
            msg = str(exc)
            if "timed out" in msg.lower():
                # Never retry side-effecting or ambiguous timed-out calls.
                if spec.risk_level in (
                    ToolRiskLevel.STATE_CHANGING,
                    ToolRiskLevel.DESTRUCTIVE,
                ):
                    return "uncertain_timeout", {
                        "error": (
                            "Operation timed out; outcome is uncertain and was not retried."
                        )
                    }
                return "timed_out", {"error": msg}
            return "failed", {"error": msg}
