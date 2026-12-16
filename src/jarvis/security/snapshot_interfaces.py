"""Snapshot-adapter interfaces for transactional undo/rollback (v2 Phase 1, zero PySide6).

Concrete resource-specific snapshot adapters are implemented in Phase 8.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from jarvis.tools.models import ReversibilityLevel


@dataclass(frozen=True)
class SnapshotTarget:
    """Identifies a resource whose before-state may be captured prior to mutation."""

    resource_type: str
    resource_id: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SnapshotRecord:
    """Immutable metadata for a captured before-state snapshot."""

    snapshot_id: str
    resource_type: str
    resource_id: str
    sha256: str
    created_at: float
    storage_ref: str
    reversibility: ReversibilityLevel


@dataclass(frozen=True)
class SnapshotResult:
    """Outcome of a snapshot restore or verification attempt."""

    success: bool
    snapshot_id: str
    detail: str = ""


@runtime_checkable
class SnapshotAdapter(Protocol):
    """Protocol for Phase 8 resource-specific snapshot adapters."""

    @property
    def resource_type(self) -> str: ...

    def supports_reversibility(self, reversibility: ReversibilityLevel) -> bool: ...

    async def capture_before(self, target: SnapshotTarget) -> SnapshotRecord: ...

    async def verify_snapshot(self, record: SnapshotRecord) -> bool: ...

    async def restore(self, record: SnapshotRecord) -> SnapshotResult: ...
