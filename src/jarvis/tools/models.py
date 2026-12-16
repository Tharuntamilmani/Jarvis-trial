"""Typed tool contracts and exceptions (Phase 7.1 + v2 Phase 1 governance, zero PySide6)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
import hashlib
import json
from typing import Any
import uuid

from jarvis.core.exceptions import JarvisError
from jarvis.security.permissions import Capability, RiskLevel

ToolCapability = Capability
TOOL_SPEC_SCHEMA_VERSION = "2.0"


class ReversibilityLevel(StrEnum):
    """Honest rollback classification for tool side effects."""

    REVERSIBLE = "reversible"
    COMPENSATABLE = "compensatable"
    IRREVERSIBLE = "irreversible"


class SandboxProfile(StrEnum):
    """Execution sandbox profile required by a registered tool."""

    READ_ONLY_LOCAL = "read_only_local"
    SCOPED_FILESYSTEM = "scoped_filesystem"
    SYSTEM_PROCESS = "system_process"
    CLIPBOARD_LOCAL = "clipboard_local"
    NETWORK_UNTRUSTED = "network_untrusted"
    ISOLATED_SUBPROCESS = "isolated_subprocess"


class AuditLevel(StrEnum):
    """Audit durability requirement for a registered tool."""

    NONE = "none"
    STANDARD = "standard"
    CONSEQUENTIAL = "consequential"
    STRICT = "strict"


@dataclass(frozen=True)
class ResourceRequirements:
    """Declared compute/memory/network footprint of a tool."""

    cpu_threads: int = 1
    memory_mb: int = 128
    requires_gpu: bool = False
    vram_mb: int = 0
    network_access: bool = False


@dataclass(frozen=True)
class InputLimits:
    """Bounded argument size constraints enforced before dispatch."""

    max_args_bytes: int = 65_536
    max_string_length: int = 32_768
    max_list_items: int = 256


class ToolRiskLevel(StrEnum):
    """Four-tier risk classification for registered tools."""

    READ_ONLY = "read_only"
    REVERSIBLE = "reversible"
    STATE_CHANGING = "state_changing"
    DESTRUCTIVE = "destructive"


def to_policy_risk(risk: ToolRiskLevel) -> RiskLevel:
    """Map four-tier tool risk level to PermissionPolicy RiskLevel."""
    if not isinstance(risk, ToolRiskLevel):
        raise ToolValidationError(f"Unknown or missing tool risk level: {risk!r}")
    if risk is ToolRiskLevel.READ_ONLY:
        return RiskLevel.SAFE
    if risk is ToolRiskLevel.REVERSIBLE:
        return RiskLevel.REVERSIBLE
    if risk is ToolRiskLevel.STATE_CHANGING:
        return RiskLevel.ELEVATED
    return RiskLevel.DANGEROUS


class ToolExecutionError(JarvisError):
    """Base error for tool registration, validation, and sandbox execution."""


class ToolRegistrationError(ToolExecutionError):
    """Raised when tool registration violates registry rules."""


class ToolValidationError(ToolExecutionError):
    """Raised when a tool call or output violates its declared schema."""


class ToolPermissionDeniedError(ToolExecutionError):
    """Raised when PermissionPolicy or CommandAllowlist blocks execution."""


class ToolOutputLimitError(ToolExecutionError):
    """Raised when tool output exceeds max_output_bytes."""


@dataclass(frozen=True)
class ToolSpec:
    """Typed declaration of a single registered tool."""

    tool_id: str
    input_schema: dict[str, type[Any] | tuple[type[Any], ...]]
    risk_level: ToolRiskLevel
    output_schema: dict[str, type[Any] | tuple[type[Any], ...]] = field(
        default_factory=dict
    )
    capabilities: frozenset[ToolCapability] = frozenset()
    version: str = "1.0.0"
    description: str = ""
    optional_params: frozenset[str] = frozenset()
    timeout_seconds: float = 10.0
    max_output_bytes: int = 65_536
    requires_approval: bool | None = None
    supports_cancellation: bool = True
    command_param: str | None = None
    schema_version: str = TOOL_SPEC_SCHEMA_VERSION
    reversibility: ReversibilityLevel | None = None
    sandbox_profile: SandboxProfile | None = None
    audit_level: AuditLevel | None = None
    resource_requirements: ResourceRequirements = field(
        default_factory=ResourceRequirements
    )
    input_limits: InputLimits = field(default_factory=InputLimits)

    def __post_init__(self) -> None:
        if not isinstance(self.risk_level, ToolRiskLevel):
            raise ToolValidationError(
                f"Tool {self.tool_id!r} has invalid or missing risk_level: {self.risk_level!r}"
            )
        if self.reversibility is not None and not isinstance(
            self.reversibility, ReversibilityLevel
        ):
            raise ToolValidationError(
                f"Tool {self.tool_id!r} has invalid reversibility: {self.reversibility!r}"
            )
        if self.sandbox_profile is not None and not isinstance(
            self.sandbox_profile, SandboxProfile
        ):
            raise ToolValidationError(
                f"Tool {self.tool_id!r} has invalid sandbox_profile: {self.sandbox_profile!r}"
            )
        if self.audit_level is not None and not isinstance(
            self.audit_level, AuditLevel
        ):
            raise ToolValidationError(
                f"Tool {self.tool_id!r} has invalid audit_level: {self.audit_level!r}"
            )

    @property
    def is_classified(self) -> bool:
        """True only when risk, reversibility, sandbox_profile, and audit_level are explicitly set."""
        return (
            isinstance(self.risk_level, ToolRiskLevel)
            and self.reversibility is not None
            and self.sandbox_profile is not None
            and self.audit_level is not None
        )

    @property
    def approval_mandatory(self) -> bool:
        if self.risk_level in (
            ToolRiskLevel.STATE_CHANGING,
            ToolRiskLevel.DESTRUCTIVE,
        ):
            return True
        if self.requires_approval is not None:
            return self.requires_approval
        return self.risk_level is ToolRiskLevel.REVERSIBLE


def migrate_legacy_tool_spec(
    spec: ToolSpec,
    *,
    reversibility: ReversibilityLevel,
    sandbox_profile: SandboxProfile,
    audit_level: AuditLevel,
    resource_requirements: ResourceRequirements | None = None,
    input_limits: InputLimits | None = None,
) -> ToolSpec:
    """Explicitly migrate a legacy v1.0 ToolSpec to v2.0 governance metadata.

    Never silently assigns low-risk defaults; callers must supply explicit
    reversibility, sandbox_profile, and audit_level.
    """
    if not isinstance(reversibility, ReversibilityLevel):
        raise ToolValidationError(
            f"Explicit ReversibilityLevel required to migrate {spec.tool_id!r}"
        )
    if not isinstance(sandbox_profile, SandboxProfile):
        raise ToolValidationError(
            f"Explicit SandboxProfile required to migrate {spec.tool_id!r}"
        )
    if not isinstance(audit_level, AuditLevel):
        raise ToolValidationError(
            f"Explicit AuditLevel required to migrate {spec.tool_id!r}"
        )
    return replace(
        spec,
        schema_version=TOOL_SPEC_SCHEMA_VERSION,
        reversibility=reversibility,
        sandbox_profile=sandbox_profile,
        audit_level=audit_level,
        resource_requirements=resource_requirements or spec.resource_requirements,
        input_limits=input_limits or spec.input_limits,
    )


@dataclass(frozen=True)
class ToolCall:
    """Typed invocation request routed exclusively through ExecutionSandbox."""

    tool_id: str
    arguments: dict[str, Any] = field(default_factory=dict)
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    correlation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    actor_id: str = "user"
    agent_run_id: str | None = None
    version: str | None = None

    def canonical_fingerprint(self, resolved_version: str = "") -> str:
        """SHA-256 fingerprint binding approval to exact call, args & actor."""
        payload = {
            "tool_id": self.tool_id,
            "version": resolved_version or self.version or "",
            "actor_id": self.actor_id,
            "agent_run_id": self.agent_run_id or "",
            "arguments": self.arguments,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ToolExecutionContext:
    """Execution context passed into a validated tool handler."""

    call_id: str
    correlation_id: str
    actor_id: str
    agent_run_id: str | None = None
    approved: bool = False
    approval_fingerprint: str = ""


@dataclass(frozen=True)
class ToolResult:
    """Typed result returned by ExecutionSandbox."""

    call_id: str
    correlation_id: str
    tool_id: str
    success: bool
    output: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    duration_ms: float = 0.0
    audit_persisted: bool = True
    audit_degraded: bool = False
