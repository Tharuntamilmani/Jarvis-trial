"""Windows-hardened scoped path validation & reparse/TOCTOU guards (Phase 10.1)."""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
import stat
import sys

from jarvis.system.filesystem.models import FilesystemScope
from jarvis.tools.models import ToolPermissionDeniedError

_RESERVED_WINDOWS_DEVICES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_SENSITIVE_WINDOWS_PREFIXES = (
    r"c:\windows",
    r"c:\program files",
    r"c:\program files (x86)",
    r"c:\programdata",
)

_FILE_ATTR_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_FILE_ATTR_HIDDEN = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x0002)
_FILE_ATTR_SYSTEM = getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0x0004)


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction) and is_junction(path):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTR_REPARSE)


def _is_hidden_or_system(path: Path) -> bool:
    if path.name.startswith("."):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & (_FILE_ATTR_HIDDEN | _FILE_ATTR_SYSTEM))


def _check_windows_syntax(clean: str) -> None:
    if not clean or "\x00" in clean:
        raise ToolPermissionDeniedError("Invalid empty or null-byte path")
    if clean.startswith("\\\\") or clean.startswith("//") or clean.startswith("\\??\\"):
        raise ToolPermissionDeniedError("UNC and Windows device paths are prohibited")
    if clean.startswith("\\") or (sys.platform == "win32" and clean.startswith("/")):
        raise ToolPermissionDeniedError(
            "Root-relative paths without drive are prohibited"
        )
    if len(clean) >= 2 and clean[1] == ":" and clean[0].isalpha():
        if len(clean) == 2 or clean[2] not in ("\\", "/"):
            raise ToolPermissionDeniedError("Drive-relative paths are prohibited")

    # Reject Alternate Data Streams (any ':' after the optional 'X:' drive prefix).
    colon_check = (
        clean[2:]
        if len(clean) >= 2 and clean[1] == ":" and clean[0].isalpha()
        else clean
    )
    if ":" in colon_check:
        raise ToolPermissionDeniedError("Alternate data streams (':') are prohibited")

    win_parts = PureWindowsPath(clean).parts
    if ".." in win_parts:
        raise ToolPermissionDeniedError(
            "Parent-directory traversal ('..') is prohibited"
        )

    for part in win_parts:
        stem = part.split(".", 1)[0].strip().upper()
        if stem in _RESERVED_WINDOWS_DEVICES:
            raise ToolPermissionDeniedError(
                f"Reserved Windows device name is prohibited: {part!r}"
            )


def revalidate_no_reparse(path: Path) -> None:
    """Walk all existing path segments immediately before I/O to block symlinks/junctions."""
    for segment in (path, *path.parents):
        if os.path.lexists(segment) and _is_reparse_or_symlink(segment):
            raise ToolPermissionDeniedError(
                f"Symbolic links, junctions, or reparse points are prohibited: {segment}"
            )


def validate_scoped_path(
    raw_path: str,
    scope: FilesystemScope,
    *,
    require_write: bool = False,
) -> Path:
    """Validate and resolve ``raw_path`` strictly inside ``scope.allowed_roots``."""
    if not scope.allowed_roots:
        raise ToolPermissionDeniedError("No allowed filesystem roots configured")
    if require_write and not scope.allow_write:
        raise ToolPermissionDeniedError("Filesystem scope is read-only")
    if not require_write and not scope.allow_read:
        raise ToolPermissionDeniedError("Filesystem scope does not permit reading")

    clean = raw_path.strip()
    _check_windows_syntax(clean)

    candidate = Path(clean)
    if not candidate.is_absolute():
        candidate = scope.allowed_roots[0] / candidate

    # Reject Windows drive changes outside authorized roots.
    resolved_roots = tuple(r.resolve(strict=False) for r in scope.allowed_roots)
    cand_drive = PureWindowsPath(str(candidate)).drive.lower()
    if cand_drive:
        root_drives = {PureWindowsPath(str(r)).drive.lower() for r in resolved_roots}
        if cand_drive not in root_drives:
            raise ToolPermissionDeniedError(
                f"Drive {cand_drive!r} is outside allowed filesystem roots"
            )

    revalidate_no_reparse(candidate)

    resolved = candidate.resolve(strict=False)
    norm_resolved = Path(os.path.normcase(str(resolved)))
    norm_roots = tuple(Path(os.path.normcase(str(r))) for r in resolved_roots)
    if not any(norm_resolved.is_relative_to(root) for root in norm_roots):
        raise ToolPermissionDeniedError(
            f"Path escapes allowed filesystem roots: {resolved}"
        )

    # Reject sensitive OS directories unless explicitly configured as a root itself.
    lowered = str(norm_resolved).lower()
    for sens in _SENSITIVE_WINDOWS_PREFIXES:
        if lowered == sens or lowered.startswith(sens + os.sep):
            if not any(str(r).lower().startswith(sens) for r in norm_roots):
                raise ToolPermissionDeniedError(
                    f"Access to sensitive system directory is prohibited: {resolved}"
                )

    if (
        not scope.allow_hidden
        and os.path.lexists(resolved)
        and _is_hidden_or_system(resolved)
    ):
        raise ToolPermissionDeniedError(
            f"Hidden or system entries are prohibited by scope: {resolved.name}"
        )
    return resolved
