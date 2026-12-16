"""Tool permission policy primitives (Phase 1 + Phase 9.4 four-tier hardening)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class RiskLevel(StrEnum):
    SAFE = "safe"
    REVERSIBLE = "reversible"
    ELEVATED = "elevated"
    DANGEROUS = "dangerous"


class Capability(StrEnum):
    """System capabilities a tool may require."""

    FILESYSTEM_READ = "filesystem:read"
    FILESYSTEM_WRITE = "filesystem:write"
    PROCESS = "process"
    NETWORK = "network"
    SYSTEM_SETTINGS = "system:settings"
    CLIPBOARD = "clipboard"
    DANGEROUS = "dangerous"


@dataclass(frozen=True)
class ToolPermission:
    """Declaration of what a tool is and needs."""

    tool: str
    risk: RiskLevel
    capabilities: frozenset[Capability]


@dataclass
class PermissionPolicy:
    """Per-capability, per-tool, and four-tier risk permission decisions."""

    granted_capabilities: set[Capability] = field(default_factory=set)
    granted_tools: set[str] = field(default_factory=set)
    denied_tools: set[str] = field(default_factory=set)
    reversible_requires_approval: bool = True

    @classmethod
    def default_policy(cls) -> "PermissionPolicy":
        """Default-deny policy: only safe local clipboard cap, reversible approval on."""
        return cls(
            granted_capabilities={
                Capability.CLIPBOARD,
            },
            reversible_requires_approval=True,
        )

    def requires_approval(self, risk: RiskLevel) -> bool:
        """Four-tier approval policy: STATE_CHANGING and DANGEROUS are always mandatory."""
        if risk in (RiskLevel.ELEVATED, RiskLevel.DANGEROUS):
            return True
        if risk is RiskLevel.REVERSIBLE:
            return bool(self.reversible_requires_approval)
        return False

    def apply_from(self, other: "PermissionPolicy") -> None:
        """Atomically update live policy fields in place."""
        self.granted_capabilities = set(other.granted_capabilities)
        self.granted_tools = set(other.granted_tools)
        self.denied_tools = set(other.denied_tools)
        self.reversible_requires_approval = bool(other.reversible_requires_approval)

    def is_allowed(self, permission: ToolPermission) -> bool:
        """Evaluate a tool request. Deny by default, especially dangerous."""
        if not isinstance(permission.risk, RiskLevel):
            return False
        if permission.tool in self.denied_tools:
            return False
        if permission.tool in self.granted_tools:
            return all(
                cap in self.granted_capabilities for cap in permission.capabilities
            )
        if permission.risk is RiskLevel.DANGEROUS:
            return False
        return all(cap in self.granted_capabilities for cap in permission.capabilities)
