"""Archive format, Zip-Slip, link, collision & bomb validators (Phase 10.2)."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import stat
import tarfile
import unicodedata
import zipfile

from jarvis.system.archive.models import ArchiveFormat, ArchiveLimits
from jarvis.tools.models import ToolExecutionError, ToolPermissionDeniedError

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

_ALLOWED_ZIP_METHODS = frozenset(
    {
        zipfile.ZIP_STORED,
        zipfile.ZIP_DEFLATED,
        zipfile.ZIP_BZIP2,
        zipfile.ZIP_LZMA,
    }
)

_ZIP_METHOD_NAMES = {
    zipfile.ZIP_STORED: "stored",
    zipfile.ZIP_DEFLATED: "deflated",
    zipfile.ZIP_BZIP2: "bzip2",
    zipfile.ZIP_LZMA: "lzma",
}


def detect_archive_format(path: Path, explicit_format: str = "") -> ArchiveFormat:
    """Resolve and validate an explicitly supported archive format."""
    if explicit_format:
        norm = explicit_format.strip().lower().lstrip(".")
        alias = {"tgz": "tar.gz", "tbz2": "tar.bz2", "txz": "tar.xz"}.get(norm, norm)
        try:
            return ArchiveFormat(alias)
        except ValueError as exc:
            raise ToolExecutionError(
                f"Unsupported archive format: {explicit_format!r}"
            ) from exc

    lowered = path.name.lower()
    if lowered.endswith(".zip"):
        return ArchiveFormat.ZIP
    if lowered.endswith(".tar.gz") or lowered.endswith(".tgz"):
        return ArchiveFormat.TAR_GZ
    if lowered.endswith(".tar.bz2") or lowered.endswith(".tbz2"):
        return ArchiveFormat.TAR_BZ2
    if lowered.endswith(".tar.xz") or lowered.endswith(".txz"):
        return ArchiveFormat.TAR_XZ
    if lowered.endswith(".tar"):
        return ArchiveFormat.TAR
    raise ToolExecutionError(f"Unsupported archive format: {path.name!r}")


def normalize_entry_key(rel_posix: str) -> str:
    """Canonical key for detecting Windows case and Unicode NFC collisions."""
    return unicodedata.normalize("NFC", rel_posix).casefold()


def validate_archive_entry_name(
    raw_name: str,
    dest_root: Path,
    limits: ArchiveLimits,
) -> tuple[Path, str]:
    """Validate an untrusted archive entry name against Zip-Slip & Windows rules."""
    if not raw_name or "\x00" in raw_name:
        raise ToolPermissionDeniedError("Invalid empty or null-byte archive entry")
    if len(raw_name) > limits.max_path_length:
        raise ToolExecutionError(
            f"Archive entry exceeds max_path_length ({len(raw_name)} > {limits.max_path_length})"
        )
    if raw_name.startswith(("/", "\\")) or raw_name.startswith("//"):
        raise ToolPermissionDeniedError(
            f"Absolute or UNC archive entry path prohibited: {raw_name!r}"
        )
    if len(raw_name) >= 2 and raw_name[1] == ":" and raw_name[0].isalpha():
        raise ToolPermissionDeniedError(
            f"Windows drive path in archive entry prohibited: {raw_name!r}"
        )
    if ":" in raw_name:
        raise ToolPermissionDeniedError(
            f"Alternate data stream syntax in archive entry prohibited: {raw_name!r}"
        )

    unified = raw_name.replace("\\", "/")
    parts = [p for p in PurePosixPath(unified).parts if p not in ("", ".")]
    if not parts:
        raise ToolPermissionDeniedError(f"Empty normalized archive entry: {raw_name!r}")
    if len(parts) > limits.max_depth:
        raise ToolExecutionError(
            f"Archive entry exceeds max_depth ({len(parts)} > {limits.max_depth})"
        )

    for part in parts:
        if any(ord(ch) < 0x20 or ch in '<>:"/\\|?*' for ch in part):
            raise ToolPermissionDeniedError(
                f"Illegal Windows filename character in archive entry: {part!r}"
            )
        if part == ".." or ".." in part.split("/"):
            raise ToolPermissionDeniedError(
                f"Path traversal ('..') in archive entry prohibited: {raw_name!r}"
            )
        if part.endswith(".") or part.endswith(" "):
            raise ToolPermissionDeniedError(
                f"Trailing dot or space in archive entry prohibited: {raw_name!r}"
            )
        stem = part.split(".", 1)[0].strip().upper()
        if stem in _RESERVED_WINDOWS_DEVICES:
            raise ToolPermissionDeniedError(
                f"Reserved Windows device name in archive entry prohibited: {part!r}"
            )

    rel_posix = "/".join(parts)
    candidate = dest_root.joinpath(*parts)
    resolved_root = dest_root.resolve(strict=False)
    resolved_target = candidate.resolve(strict=False)
    norm_root = Path(os.path.normcase(str(resolved_root)))
    norm_target = Path(os.path.normcase(str(resolved_target)))
    if not norm_target.is_relative_to(norm_root):
        raise ToolPermissionDeniedError(
            f"Archive entry escapes destination root: {raw_name!r}"
        )
    return candidate, normalize_entry_key(rel_posix)


def validate_zip_entry(info: zipfile.ZipInfo, limits: ArchiveLimits) -> str:
    """Validate ZIP compression method, encryption, Unix mode, and bomb bounds."""
    if info.flag_bits & 0x1:
        raise ToolPermissionDeniedError(
            f"Encrypted ZIP entries are prohibited: {info.filename!r}"
        )
    if info.compress_type not in _ALLOWED_ZIP_METHODS:
        raise ToolExecutionError(
            f"Unsupported ZIP compression method ({info.compress_type}) for {info.filename!r}"
        )
    unix_mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(unix_mode)
    if file_type != 0 and file_type not in (stat.S_IFREG, stat.S_IFDIR):
        raise ToolPermissionDeniedError(
            f"ZIP symlink or special-file entry prohibited: {info.filename!r}"
        )
    check_size_and_ratio(info.filename, info.file_size, info.compress_size, limits)
    return _ZIP_METHOD_NAMES[info.compress_type]


def validate_tar_entry(info: tarfile.TarInfo, limits: ArchiveLimits) -> str:
    """Validate TAR entry type (regular/dir only) and bomb bounds."""
    if (
        info.issym()
        or info.islnk()
        or info.ischr()
        or info.isblk()
        or info.isfifo()
        or info.isdev()
        or info.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
    ):
        raise ToolPermissionDeniedError(
            f"TAR symlink, hardlink, or special-file entry prohibited: {info.name!r}"
        )
    if info.size < 0 or info.size > limits.max_file_bytes:
        raise ToolExecutionError(
            f"TAR entry {info.name!r} exceeds max_file_bytes ({info.size} > {limits.max_file_bytes})"
        )
    return "tar"


def check_size_and_ratio(
    name: str, declared_size: int, compressed_size: int, limits: ArchiveLimits
) -> None:
    """Enforce per-file size and compression-ratio bomb limits."""
    if declared_size < 0 or compressed_size < 0:
        raise ToolExecutionError(f"Negative size metadata in archive entry: {name!r}")
    if declared_size > limits.max_file_bytes:
        raise ToolExecutionError(
            f"Entry {name!r} exceeds max_file_bytes ({declared_size} > {limits.max_file_bytes})"
        )
    if compressed_size == 0 and declared_size > 0:
        raise ToolExecutionError(
            f"Zero compressed size with non-zero expanded size for {name!r}"
        )
    if compressed_size > 0:
        ratio = declared_size / compressed_size
        if ratio > limits.max_compression_ratio:
            raise ToolExecutionError(
                f"Entry {name!r} compression ratio ({ratio:.1f}x) exceeds limit ({limits.max_compression_ratio}x)"
            )
