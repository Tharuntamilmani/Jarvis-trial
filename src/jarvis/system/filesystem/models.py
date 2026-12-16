"""Typed scope & policy models for the safe filesystem operator (Phase 10.1)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class FilesystemScope:
    """Explicitly bounded filesystem access scope (default-deny when empty)."""

    allowed_roots: tuple[Path, ...]
    allow_read: bool = True
    allow_write: bool = False
    allow_recursive: bool = True
    allow_hidden: bool = False
    max_file_bytes: int = 262_144
    max_entries: int = 500
    max_depth: int = 8
    scope_id: str = "default"
