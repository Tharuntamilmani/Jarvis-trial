"""Typed models and resource limits for Phase 10.2 archive operations."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ArchiveFormat(StrEnum):
    """Explicitly allowlisted archive formats."""

    ZIP = "zip"
    TAR = "tar"
    TAR_GZ = "tar.gz"
    TAR_BZ2 = "tar.bz2"
    TAR_XZ = "tar.xz"


@dataclass(frozen=True)
class ArchiveLimits:
    """Hard resource-exhaustion & archive-bomb ceilings."""

    max_input_bytes: int = 64 * 1024 * 1024
    max_entries: int = 500
    max_file_bytes: int = 16 * 1024 * 1024
    max_total_expanded_bytes: int = 128 * 1024 * 1024
    max_compression_ratio: float = 100.0
    max_depth: int = 12
    max_path_length: int = 240
    max_metadata_entries: int = 200


@dataclass(frozen=True)
class ArchiveEntryInfo:
    """Bounded, sanitized metadata for one archive entry."""

    name: str
    is_dir: bool
    declared_size: int
    compressed_size: int
    compression_method: str
    suspicious: str = ""
