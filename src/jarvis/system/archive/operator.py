"""Bounded, Zip-Slip/bomb-hardened ZIP & TAR archive operator (Phase 10.2)."""

from __future__ import annotations

import asyncio
import bz2
from dataclasses import dataclass
import gzip
import io
import lzma
import os
from pathlib import Path
import shutil
import stat
import tarfile
import threading
from typing import Any
import uuid
import zipfile
import zlib

from jarvis.system.archive.models import (
    ArchiveEntryInfo,
    ArchiveFormat,
    ArchiveLimits,
)
from jarvis.system.archive.validators import (
    detect_archive_format,
    normalize_entry_key,
    validate_archive_entry_name,
    validate_tar_entry,
    validate_zip_entry,
)
from jarvis.system.filesystem.models import FilesystemScope
from jarvis.system.filesystem.path_guard import (
    _is_hidden_or_system,
    _is_reparse_or_symlink,
    revalidate_no_reparse,
    validate_scoped_path,
)
from jarvis.tools.models import (
    AuditLevel,
    ResourceRequirements,
    ReversibilityLevel,
    SandboxProfile,
    ToolCapability,
    ToolExecutionContext,
    ToolExecutionError,
    ToolPermissionDeniedError,
    ToolRiskLevel,
    ToolSpec,
)
from jarvis.tools.registry import ToolRegistry

_CHUNK_BYTES = 65_536

_TAR_WRITE_MODES = {
    ArchiveFormat.TAR: "w:",
    ArchiveFormat.TAR_GZ: "w:gz",
    ArchiveFormat.TAR_BZ2: "w:bz2",
    ArchiveFormat.TAR_XZ: "w:xz",
}

_ARCHIVE_INPUT_ERRORS = (
    zipfile.BadZipFile,
    tarfile.TarError,
    EOFError,
    zlib.error,
    lzma.LZMAError,
    gzip.BadGzipFile,
)


@dataclass(frozen=True)
class _SourceItem:
    path: Path
    arc_name: str
    dev: int
    ino: int
    size: int
    mtime_ns: int


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("Archive operation cancelled")


class _BoundedTarStream(io.RawIOBase):
    """Streaming decompressor wrapper enforcing decompressed byte & ratio limits."""

    def __init__(
        self,
        raw_stream: Any,
        *,
        compressed_size: int,
        is_compressed: bool,
        limits: ArchiveLimits,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self._stream = raw_stream
        self._compressed_size = max(0, compressed_size)
        self._is_compressed = is_compressed
        self._limits = limits
        self._cancel_event = cancel_event
        self.decompressed_bytes = 0
        # Allow bounded TAR header/PAX overhead on top of expanded payload ceiling.
        overhead = min(limits.max_entries * 1024, 512 * 1024) + 4096
        self._max_stream_bytes = limits.max_total_expanded_bytes + overhead
        self._max_ratio_bytes = (
            max(16_384, int(self._compressed_size * limits.max_compression_ratio))
            if is_compressed
            else self._max_stream_bytes
        )

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        _check_cancelled(self._cancel_event)
        try:
            chunk = self._stream.read(size)
        except OSError as exc:
            if self._is_compressed:
                raise ToolExecutionError(
                    f"Invalid compressed TAR stream: {exc}"
                ) from exc
            raise
        if not chunk:
            return b""
        self.decompressed_bytes += len(chunk)
        if self.decompressed_bytes > self._max_stream_bytes:
            raise ToolExecutionError(
                "TAR decompressed stream exceeds max_total_expanded_bytes"
            )
        if self._is_compressed and self.decompressed_bytes > self._max_ratio_bytes:
            raise ToolExecutionError(
                "Compressed TAR stream exceeds max_compression_ratio"
            )
        return chunk

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n


def _open_tar_decompressor(archive_path: Path, fmt: ArchiveFormat) -> Any:
    if fmt is ArchiveFormat.TAR:
        return open(archive_path, "rb")
    if fmt is ArchiveFormat.TAR_GZ:
        return gzip.open(archive_path, "rb")
    if fmt is ArchiveFormat.TAR_BZ2:
        return bz2.open(archive_path, "rb")
    if fmt is ArchiveFormat.TAR_XZ:
        return lzma.open(archive_path, "rb")
    raise ToolExecutionError(f"Unsupported TAR format: {fmt.value!r}")


class SafeArchiveOperator:
    """Scoped, streaming, non-overwriting ZIP and TAR operator."""

    def __init__(
        self,
        scope: FilesystemScope,
        *,
        limits: ArchiveLimits | None = None,
    ) -> None:
        self._scope = scope
        self._limits = limits or ArchiveLimits()

    async def inspect_archive(
        self,
        raw_path: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        archive_path = validate_scoped_path(raw_path, self._scope, require_write=False)
        eff_cancel = cancel_event or threading.Event()

        def _inspect() -> dict[str, Any]:
            _check_cancelled(eff_cancel)
            revalidate_no_reparse(archive_path)
            if not archive_path.is_file():
                raise ToolExecutionError(f"Archive does not exist: {archive_path.name}")
            size = archive_path.stat().st_size
            if size > self._limits.max_input_bytes:
                raise ToolExecutionError(
                    f"Archive exceeds max_input_bytes ({size} > {self._limits.max_input_bytes})"
                )
            fmt = detect_archive_format(archive_path)
            try:
                entries, suspicious, total_expanded = self._read_metadata(
                    archive_path, fmt, input_size=size, cancel_event=eff_cancel
                )
            except (ToolPermissionDeniedError, ToolExecutionError):
                raise
            except _ARCHIVE_INPUT_ERRORS as exc:
                raise ToolExecutionError(
                    f"Invalid or unreadable archive {archive_path.name}: {exc}"
                ) from exc

            bounded = [
                {
                    "name": e.name,
                    "is_dir": e.is_dir,
                    "declared_size": e.declared_size,
                    "compressed_size": e.compressed_size,
                    "compression_method": e.compression_method,
                    "suspicious": e.suspicious,
                }
                for e in entries[: self._limits.max_metadata_entries]
            ]
            return {
                "path": str(archive_path),
                "format": fmt.value,
                "entry_count": len(entries),
                "estimated_expanded_bytes": total_expanded,
                "suspicious_entries": suspicious[: self._limits.max_metadata_entries],
                "entries": bounded,
                "truncated": len(entries) > self._limits.max_metadata_entries,
            }

        try:
            return await asyncio.to_thread(_inspect)
        except asyncio.CancelledError:
            eff_cancel.set()
            raise

    def _read_metadata(
        self,
        archive_path: Path,
        fmt: ArchiveFormat,
        *,
        input_size: int,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[ArchiveEntryInfo], list[str], int]:
        entries: list[ArchiveEntryInfo] = []
        suspicious: list[str] = []
        seen_keys: set[str] = set()
        total_expanded = 0
        dummy_root = archive_path.parent

        if fmt is ArchiveFormat.ZIP:
            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > self._limits.max_entries:
                    raise ToolExecutionError(
                        f"Archive entry count ({len(infos)}) exceeds max_entries ({self._limits.max_entries})"
                    )
                for zi in infos:
                    _check_cancelled(cancel_event)
                    note = ""
                    method = str(zi.compress_type)
                    try:
                        method = validate_zip_entry(zi, self._limits)
                        _, key = validate_archive_entry_name(
                            zi.filename, dummy_root, self._limits
                        )
                        if key in seen_keys:
                            raise ToolExecutionError(
                                f"Duplicate or colliding entry: {zi.filename!r}"
                            )
                        seen_keys.add(key)
                    except (ToolPermissionDeniedError, ToolExecutionError) as exc:
                        note = str(exc)
                        suspicious.append(f"{zi.filename}: {note}")
                    total_expanded += max(0, zi.file_size)
                    entries.append(
                        ArchiveEntryInfo(
                            name=zi.filename,
                            is_dir=zi.is_dir(),
                            declared_size=zi.file_size,
                            compressed_size=zi.compress_size,
                            compression_method=method,
                            suspicious=note,
                        )
                    )
        else:
            with _open_tar_decompressor(archive_path, fmt) as raw_dec:
                bounded = _BoundedTarStream(
                    raw_dec,
                    compressed_size=input_size,
                    is_compressed=fmt is not ArchiveFormat.TAR,
                    limits=self._limits,
                    cancel_event=cancel_event,
                )
                with tarfile.open(fileobj=bounded, mode="r|") as tf:
                    for ti in tf:
                        _check_cancelled(cancel_event)
                        if len(entries) >= self._limits.max_entries:
                            raise ToolExecutionError(
                                f"Archive entry count exceeds max_entries ({self._limits.max_entries})"
                            )
                        note = ""
                        method = "tar"
                        try:
                            method = validate_tar_entry(ti, self._limits)
                            _, key = validate_archive_entry_name(
                                ti.name, dummy_root, self._limits
                            )
                            if key in seen_keys:
                                raise ToolExecutionError(
                                    f"Duplicate or colliding entry: {ti.name!r}"
                                )
                            seen_keys.add(key)
                        except (ToolPermissionDeniedError, ToolExecutionError) as exc:
                            note = str(exc)
                            suspicious.append(f"{ti.name}: {note}")
                        total_expanded += max(0, ti.size)
                        if total_expanded > self._limits.max_total_expanded_bytes:
                            raise ToolExecutionError(
                                "Archive declared expanded size exceeds max_total_expanded_bytes"
                            )
                        entries.append(
                            ArchiveEntryInfo(
                                name=ti.name,
                                is_dir=ti.isdir(),
                                declared_size=ti.size,
                                compressed_size=ti.size,
                                compression_method=method,
                                suspicious=note,
                            )
                        )
        return entries, suspicious, total_expanded

    async def extract_archive(
        self,
        raw_archive_path: str,
        raw_destination: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        archive_path = validate_scoped_path(
            raw_archive_path, self._scope, require_write=False
        )
        dest_dir = validate_scoped_path(
            raw_destination, self._scope, require_write=True
        )
        eff_cancel = cancel_event or threading.Event()

        def _extract() -> dict[str, Any]:
            _check_cancelled(eff_cancel)
            revalidate_no_reparse(archive_path)
            revalidate_no_reparse(dest_dir)
            if not archive_path.is_file():
                raise ToolExecutionError(f"Archive does not exist: {archive_path.name}")
            if os.path.lexists(dest_dir):
                raise ToolExecutionError(
                    f"Extraction destination already exists: {dest_dir.name}"
                )
            if not dest_dir.parent.is_dir():
                raise ToolExecutionError(
                    f"Destination parent directory does not exist: {dest_dir.parent.name}"
                )
            size = archive_path.stat().st_size
            if size > self._limits.max_input_bytes:
                raise ToolExecutionError(
                    f"Archive exceeds max_input_bytes ({size} > {self._limits.max_input_bytes})"
                )

            fmt = detect_archive_format(archive_path)
            stage_dir = dest_dir.parent / f".jarvis_stage_{uuid.uuid4().hex}"
            os.mkdir(stage_dir)
            try:
                files_written, bytes_written = self._stream_extract(
                    archive_path,
                    fmt,
                    stage_dir,
                    input_size=size,
                    cancel_event=eff_cancel,
                )
                _check_cancelled(eff_cancel)
                revalidate_no_reparse(dest_dir)
                if os.path.lexists(dest_dir):
                    raise ToolExecutionError(
                        f"Extraction destination already exists: {dest_dir.name}"
                    )
                stage_dir.rename(dest_dir)
            except BaseException as exc:
                self._cleanup_staging(stage_dir)
                if isinstance(
                    exc,
                    (
                        asyncio.CancelledError,
                        ToolPermissionDeniedError,
                        ToolExecutionError,
                    ),
                ):
                    raise
                if isinstance(exc, _ARCHIVE_INPUT_ERRORS):
                    raise ToolExecutionError(
                        f"Invalid or unreadable archive {archive_path.name}: {exc}"
                    ) from exc
                raise
            return {
                "archive_path": str(archive_path),
                "destination": str(dest_dir),
                "format": fmt.value,
                "files_extracted": files_written,
                "bytes_extracted": bytes_written,
            }

        try:
            return await asyncio.to_thread(_extract)
        except asyncio.CancelledError:
            eff_cancel.set()
            raise

    def _cleanup_staging(self, stage_dir: Path) -> None:
        if not os.path.lexists(stage_dir):
            return
        try:
            revalidate_no_reparse(stage_dir)
            shutil.rmtree(stage_dir)
        except Exception as exc:  # noqa: BLE001
            raise ToolExecutionError(
                f"Failed to clean up archive staging directory {stage_dir.name}: {exc}"
            ) from exc

    def _stream_extract(
        self,
        archive_path: Path,
        fmt: ArchiveFormat,
        stage_dir: Path,
        *,
        input_size: int,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, int]:
        seen_keys: set[str] = set()
        total_bytes = 0
        total_declared = 0
        files_written = 0

        if fmt is ArchiveFormat.ZIP:
            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > self._limits.max_entries:
                    raise ToolExecutionError(
                        f"Archive entry count ({len(infos)}) exceeds max_entries ({self._limits.max_entries})"
                    )
                validated: list[tuple[zipfile.ZipInfo, Path]] = []
                for zi in infos:
                    _check_cancelled(cancel_event)
                    validate_zip_entry(zi, self._limits)
                    target, key = validate_archive_entry_name(
                        zi.filename, stage_dir, self._limits
                    )
                    if key in seen_keys:
                        raise ToolExecutionError(
                            f"Duplicate or colliding entry in archive: {zi.filename!r}"
                        )
                    seen_keys.add(key)
                    total_declared += zi.file_size
                    if total_declared > self._limits.max_total_expanded_bytes:
                        raise ToolExecutionError(
                            "Archive declared expanded size exceeds max_total_expanded_bytes"
                        )
                    validated.append((zi, target))

                for zi, target in validated:
                    _check_cancelled(cancel_event)
                    if zi.is_dir():
                        self._ensure_stage_dir(stage_dir, target)
                        continue
                    self._ensure_stage_dir(stage_dir, target.parent)
                    with zf.open(zi, "r") as src_stream:
                        written = self._write_bounded_file(
                            src_stream, target, cancel_event=cancel_event
                        )
                    total_bytes += written
                    if total_bytes > self._limits.max_total_expanded_bytes:
                        raise ToolExecutionError(
                            "Actual extracted size exceeds max_total_expanded_bytes"
                        )
                    files_written += 1
        else:
            with _open_tar_decompressor(archive_path, fmt) as raw_dec:
                bounded = _BoundedTarStream(
                    raw_dec,
                    compressed_size=input_size,
                    is_compressed=fmt is not ArchiveFormat.TAR,
                    limits=self._limits,
                    cancel_event=cancel_event,
                )
                with tarfile.open(fileobj=bounded, mode="r|") as tf:
                    entry_count = 0
                    for ti in tf:
                        _check_cancelled(cancel_event)
                        entry_count += 1
                        if entry_count > self._limits.max_entries:
                            raise ToolExecutionError(
                                f"Archive entry count exceeds max_entries ({self._limits.max_entries})"
                            )
                        validate_tar_entry(ti, self._limits)
                        target, key = validate_archive_entry_name(
                            ti.name, stage_dir, self._limits
                        )
                        if key in seen_keys:
                            raise ToolExecutionError(
                                f"Duplicate or colliding entry in archive: {ti.name!r}"
                            )
                        seen_keys.add(key)
                        total_declared += max(0, ti.size)
                        if total_declared > self._limits.max_total_expanded_bytes:
                            raise ToolExecutionError(
                                "Archive declared expanded size exceeds max_total_expanded_bytes"
                            )
                        if ti.isdir():
                            self._ensure_stage_dir(stage_dir, target)
                            continue
                        self._ensure_stage_dir(stage_dir, target.parent)
                        src_stream = tf.extractfile(ti)
                        if src_stream is None:
                            raise ToolExecutionError(
                                f"Cannot read TAR entry: {ti.name!r}"
                            )
                        with src_stream:
                            written = self._write_bounded_file(
                                src_stream, target, cancel_event=cancel_event
                            )
                        total_bytes += written
                        if total_bytes > self._limits.max_total_expanded_bytes:
                            raise ToolExecutionError(
                                "Actual extracted size exceeds max_total_expanded_bytes"
                            )
                        files_written += 1

        return files_written, total_bytes

    def _ensure_stage_dir(self, stage_dir: Path, target_dir: Path) -> None:
        rel_parts = target_dir.relative_to(stage_dir).parts
        cur = stage_dir
        for part in rel_parts:
            cur = cur / part
            revalidate_no_reparse(cur)
            if os.path.lexists(cur):
                if not cur.is_dir():
                    raise ToolExecutionError(f"Path conflict at {cur.name!r}")
                continue
            os.mkdir(cur)

    def _write_bounded_file(
        self,
        src_stream: Any,
        target: Path,
        *,
        cancel_event: threading.Event | None = None,
    ) -> int:
        revalidate_no_reparse(target)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(target, flags, 0o600)
        except FileExistsError as exc:
            raise ToolExecutionError(
                f"Destination file conflict: {target.name}"
            ) from exc
        written = 0
        try:
            while True:
                _check_cancelled(cancel_event)
                chunk = src_stream.read(_CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if written > self._limits.max_file_bytes:
                    raise ToolExecutionError(
                        f"Actual extracted file {target.name!r} exceeds max_file_bytes"
                    )
                os.write(fd, chunk)
            os.fsync(fd)
        finally:
            os.close(fd)
        return written

    async def create_archive(
        self,
        raw_sources: list[str],
        raw_destination: str,
        explicit_format: str = "",
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if not raw_sources:
            raise ToolExecutionError("At least one source path is required")
        dest_archive = validate_scoped_path(
            raw_destination, self._scope, require_write=True
        )
        src_paths = [
            validate_scoped_path(s, self._scope, require_write=False)
            for s in raw_sources
        ]
        eff_cancel = cancel_event or threading.Event()

        def _create() -> dict[str, Any]:
            _check_cancelled(eff_cancel)
            revalidate_no_reparse(dest_archive)
            if os.path.lexists(dest_archive):
                raise ToolExecutionError(
                    f"Archive destination already exists: {dest_archive.name}"
                )
            if not dest_archive.parent.is_dir():
                raise ToolExecutionError(
                    f"Destination parent directory does not exist: {dest_archive.parent.name}"
                )
            fmt = detect_archive_format(dest_archive, explicit_format)

            items = self._collect_sources(src_paths, cancel_event=eff_cancel)
            tmp_archive = dest_archive.parent / f".jarvis_arc_{uuid.uuid4().hex}"
            try:
                total_bytes = self._write_archive(
                    tmp_archive, fmt, items, cancel_event=eff_cancel
                )
                _check_cancelled(eff_cancel)
                revalidate_no_reparse(dest_archive)
                if os.path.lexists(dest_archive):
                    raise ToolExecutionError(
                        f"Archive destination already exists: {dest_archive.name}"
                    )
                tmp_archive.rename(dest_archive)
            except BaseException:
                if os.path.lexists(tmp_archive):
                    tmp_archive.unlink()
                raise
            return {
                "destination": str(dest_archive),
                "format": fmt.value,
                "files_archived": len(items),
                "input_bytes": total_bytes,
            }

        try:
            return await asyncio.to_thread(_create)
        except asyncio.CancelledError:
            eff_cancel.set()
            raise

    def _collect_sources(
        self,
        src_paths: list[Path],
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[_SourceItem]:
        items: list[_SourceItem] = []
        seen_keys: set[str] = set()
        total_size = 0

        def _add_file(fpath: Path, arc_name: str) -> None:
            nonlocal total_size
            _check_cancelled(cancel_event)
            revalidate_no_reparse(fpath)
            if not self._scope.allow_hidden and _is_hidden_or_system(fpath):
                return
            st = os.lstat(fpath)
            if not stat.S_ISREG(st.st_mode):
                raise ToolPermissionDeniedError(
                    f"Unsupported non-regular source file: {fpath.name}"
                )
            if st.st_size > self._limits.max_file_bytes:
                raise ToolExecutionError(
                    f"Source file {fpath.name!r} exceeds max_file_bytes"
                )
            total_size += st.st_size
            if total_size > self._limits.max_total_expanded_bytes:
                raise ToolExecutionError(
                    "Aggregate source size exceeds max_total_expanded_bytes"
                )
            if len(items) >= self._limits.max_entries:
                raise ToolExecutionError(
                    f"Source file count exceeds max_entries ({self._limits.max_entries})"
                )
            key = normalize_entry_key(arc_name)
            if key in seen_keys:
                raise ToolExecutionError(
                    f"Duplicate or colliding archive entry name: {arc_name!r}"
                )
            seen_keys.add(key)
            items.append(
                _SourceItem(
                    path=fpath,
                    arc_name=arc_name,
                    dev=st.st_dev,
                    ino=st.st_ino,
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                )
            )

        for src in src_paths:
            _check_cancelled(cancel_event)
            revalidate_no_reparse(src)
            if not os.path.lexists(src):
                raise ToolExecutionError(f"Source path does not exist: {src.name}")
            if _is_reparse_or_symlink(src):
                raise ToolPermissionDeniedError(
                    f"Symlink or junction source prohibited: {src.name}"
                )
            if src.is_file():
                _add_file(src, src.name)
            elif src.is_dir():
                base_parent = src.parent
                for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
                    _check_cancelled(cancel_event)
                    cur = Path(dirpath)
                    dirnames[:] = sorted(
                        d
                        for d in dirnames
                        if not _is_reparse_or_symlink(cur / d)
                        and (
                            self._scope.allow_hidden
                            or not _is_hidden_or_system(cur / d)
                        )
                    )
                    for fname in sorted(filenames):
                        fpath = cur / fname
                        if _is_reparse_or_symlink(fpath):
                            continue
                        rel = fpath.relative_to(base_parent).as_posix()
                        _add_file(fpath, rel)
            else:
                raise ToolPermissionDeniedError(
                    f"Unsupported source entry type: {src.name}"
                )
        return items

    @staticmethod
    def _verify_fd_identity(item: _SourceItem, st: os.stat_result) -> None:
        if not stat.S_ISREG(st.st_mode):
            raise ToolPermissionDeniedError(
                f"Source mutated to non-regular file: {item.path.name}"
            )
        if item.ino and st.st_ino and (st.st_dev != item.dev or st.st_ino != item.ino):
            raise ToolExecutionError(
                f"Source file identity changed during archiving: {item.path.name!r}"
            )
        if st.st_size != item.size or st.st_mtime_ns != item.mtime_ns:
            raise ToolExecutionError(
                f"Source file {item.path.name!r} was modified during archiving"
            )

    def _write_archive(
        self,
        tmp_archive: Path,
        fmt: ArchiveFormat,
        items: list[_SourceItem],
        *,
        cancel_event: threading.Event | None = None,
    ) -> int:
        total_bytes = 0
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)

        if fmt is ArchiveFormat.ZIP:
            with zipfile.ZipFile(
                tmp_archive, "w", compression=zipfile.ZIP_DEFLATED
            ) as zf:
                for item in items:
                    _check_cancelled(cancel_event)
                    revalidate_no_reparse(item.path)
                    fd = os.open(item.path, flags)
                    try:
                        st_before = os.fstat(fd)
                        self._verify_fd_identity(item, st_before)
                        if st_before.st_size > self._limits.max_file_bytes:
                            raise ToolExecutionError(
                                f"Source file {item.path.name!r} exceeds max_file_bytes"
                            )
                        if (
                            total_bytes + st_before.st_size
                            > self._limits.max_total_expanded_bytes
                        ):
                            raise ToolExecutionError(
                                "Aggregate source size exceeds max_total_expanded_bytes"
                            )
                        zi = zipfile.ZipInfo(item.arc_name)
                        zi.compress_type = zipfile.ZIP_DEFLATED
                        written = 0
                        with zf.open(zi, "w") as dst_fh:
                            while True:
                                _check_cancelled(cancel_event)
                                chunk = os.read(fd, _CHUNK_BYTES)
                                if not chunk:
                                    break
                                written += len(chunk)
                                if written > self._limits.max_file_bytes:
                                    raise ToolExecutionError(
                                        f"Source file {item.path.name!r} grew past max_file_bytes"
                                    )
                                if (
                                    total_bytes + written
                                    > self._limits.max_total_expanded_bytes
                                ):
                                    raise ToolExecutionError(
                                        "Aggregate source size exceeds max_total_expanded_bytes"
                                    )
                                dst_fh.write(chunk)
                        st_after = os.fstat(fd)
                        self._verify_fd_identity(item, st_after)
                        if written != st_before.st_size:
                            raise ToolExecutionError(
                                f"Source file {item.path.name!r} size changed while reading"
                            )
                        total_bytes += written
                    finally:
                        os.close(fd)
        else:
            mode = _TAR_WRITE_MODES[fmt]
            with tarfile.open(tmp_archive, mode) as tf:
                for item in items:
                    _check_cancelled(cancel_event)
                    revalidate_no_reparse(item.path)
                    fd = os.open(item.path, flags)
                    try:
                        st_before = os.fstat(fd)
                        self._verify_fd_identity(item, st_before)
                        if st_before.st_size > self._limits.max_file_bytes:
                            raise ToolExecutionError(
                                f"Source file {item.path.name!r} exceeds max_file_bytes"
                            )
                        if (
                            total_bytes + st_before.st_size
                            > self._limits.max_total_expanded_bytes
                        ):
                            raise ToolExecutionError(
                                "Aggregate source size exceeds max_total_expanded_bytes"
                            )
                        ti = tarfile.TarInfo(name=item.arc_name)
                        ti.size = st_before.st_size
                        ti.mode = 0o644
                        ti.uid = 0
                        ti.gid = 0
                        ti.uname = ""
                        ti.gname = ""
                        with os.fdopen(fd, "rb", closefd=False) as fh:
                            tf.addfile(ti, fileobj=fh)
                        st_after = os.fstat(fd)
                        self._verify_fd_identity(item, st_after)
                        total_bytes += st_before.st_size
                    finally:
                        os.close(fd)
        return total_bytes


def register_archive_tools(
    registry: ToolRegistry,
    scope: FilesystemScope,
    *,
    limits: ArchiveLimits | None = None,
) -> None:
    """Register typed ``archive.inspect``, ``archive.extract``, and ``archive.create``."""
    op = SafeArchiveOperator(scope, limits=limits)

    async def _inspect(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        return await op.inspect_archive(args["path"])

    async def _extract(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        return await op.extract_archive(args["archive_path"], args["destination"])

    async def _create(
        args: dict[str, Any], ctx: ToolExecutionContext
    ) -> dict[str, Any]:
        del ctx
        sources = [str(s) for s in args["sources"]]
        fmt = str(args.get("format", ""))
        return await op.create_archive(sources, args["destination"], fmt)

    registry.register(
        ToolSpec(
            tool_id="archive.inspect",
            input_schema={"path": str},
            output_schema={
                "path": str,
                "format": str,
                "entry_count": int,
                "entries": list,
            },
            capabilities=frozenset({ToolCapability.FILESYSTEM_READ}),
            risk_level=ToolRiskLevel.READ_ONLY,
            reversibility=ReversibilityLevel.REVERSIBLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.STANDARD,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=128),
        ),
        _inspect,
    )
    registry.register(
        ToolSpec(
            tool_id="archive.extract",
            input_schema={"archive_path": str, "destination": str},
            output_schema={
                "archive_path": str,
                "destination": str,
                "files_extracted": int,
                "bytes_extracted": int,
            },
            capabilities=frozenset({ToolCapability.FILESYSTEM_WRITE}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            reversibility=ReversibilityLevel.COMPENSATABLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=256),
        ),
        _extract,
    )
    registry.register(
        ToolSpec(
            tool_id="archive.create",
            input_schema={"sources": list, "destination": str, "format": str},
            output_schema={
                "destination": str,
                "format": str,
                "files_archived": int,
                "input_bytes": int,
            },
            optional_params=frozenset({"format"}),
            capabilities=frozenset({ToolCapability.FILESYSTEM_WRITE}),
            risk_level=ToolRiskLevel.STATE_CHANGING,
            reversibility=ReversibilityLevel.COMPENSATABLE,
            sandbox_profile=SandboxProfile.SCOPED_FILESYSTEM,
            audit_level=AuditLevel.CONSEQUENTIAL,
            resource_requirements=ResourceRequirements(cpu_threads=1, memory_mb=256),
        ),
        _create,
    )
