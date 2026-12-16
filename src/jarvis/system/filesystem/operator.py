"""Bounded, TOCTOU-hardened safe Windows filesystem operator (Phase 10.1)."""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import os
from pathlib import Path
import stat
from typing import Any
import uuid

from jarvis.system.filesystem.models import FilesystemScope
from jarvis.system.filesystem.path_guard import (
    _is_hidden_or_system,
    _is_reparse_or_symlink,
    revalidate_no_reparse,
    validate_scoped_path,
)
from jarvis.tools.models import ToolExecutionError

_FO_DELETE = 3
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040
_FOF_NOERRORUI = 0x0400


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", ctypes.c_uint),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def _send_to_recycle_bin(target: Path) -> bool:
    """Move ``target`` to the Windows Recycle Bin via SHFileOperationW."""
    if os.name != "nt":
        return False
    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = _FO_DELETE
    # SHFileOperationW requires a double-null-terminated path string.
    op.pFrom = str(target) + "\x00\x00"
    op.pTo = None
    op.fFlags = _FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_NOERRORUI | _FOF_SILENT
    op.fAnyOperationsAborted = False
    op.hNameMappings = None
    op.lpszProgressTitle = None
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return rc == 0 and not bool(op.fAnyOperationsAborted)


class SafeFilesystemOperator:
    """Scoped, non-destructive Windows filesystem operator."""

    def __init__(self, scope: FilesystemScope) -> None:
        self._scope = scope

    @property
    def scope(self) -> FilesystemScope:
        return self._scope

    async def inspect_path(self, raw_path: str) -> dict[str, Any]:
        target = validate_scoped_path(raw_path, self._scope, require_write=False)

        def _inspect() -> dict[str, Any]:
            revalidate_no_reparse(target)
            if not os.path.lexists(target):
                raise ToolExecutionError(f"Path does not exist: {target.name}")
            st = os.lstat(target)
            kind = "directory" if stat.S_ISDIR(st.st_mode) else "file"
            return {
                "path": str(target),
                "name": target.name,
                "kind": kind,
                "size_bytes": int(st.st_size) if kind == "file" else 0,
                "modified_at": datetime.fromtimestamp(
                    st.st_mtime, tz=timezone.utc
                ).isoformat(),
                "readonly": not bool(st.st_mode & stat.S_IWRITE),
                "hidden": _is_hidden_or_system(target),
            }

        return await asyncio.to_thread(_inspect)

    async def list_directory(
        self, raw_path: str, *, recursive: bool = False
    ) -> dict[str, Any]:
        if recursive and not self._scope.allow_recursive:
            raise ToolExecutionError("Recursive listing is disabled by scope")
        root = validate_scoped_path(raw_path, self._scope, require_write=False)

        def _list() -> dict[str, Any]:
            revalidate_no_reparse(root)
            if not root.is_dir():
                raise ToolExecutionError(f"Directory does not exist: {root.name}")
            entries: list[str] = []
            if not recursive:
                for p in sorted(root.iterdir(), key=lambda x: x.name.lower()):
                    if _is_reparse_or_symlink(p):
                        continue
                    if not self._scope.allow_hidden and _is_hidden_or_system(p):
                        continue
                    entries.append(p.name)
                    if len(entries) >= self._scope.max_entries:
                        break
                return {"path": str(root), "entries": entries}

            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                current = Path(dirpath)
                rel_depth = len(current.relative_to(root).parts)
                if rel_depth >= self._scope.max_depth:
                    dirnames[:] = []
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if not _is_reparse_or_symlink(current / d)
                    and (
                        self._scope.allow_hidden
                        or not _is_hidden_or_system(current / d)
                    )
                )
                for fname in sorted(filenames):
                    fpath = current / fname
                    if _is_reparse_or_symlink(fpath):
                        continue
                    if not self._scope.allow_hidden and _is_hidden_or_system(fpath):
                        continue
                    entries.append(str(fpath.relative_to(root)))
                    if len(entries) >= self._scope.max_entries:
                        return {"path": str(root), "entries": entries}
            return {"path": str(root), "entries": entries}

        return await asyncio.to_thread(_list)

    async def read_file(self, raw_path: str) -> dict[str, Any]:
        target = validate_scoped_path(raw_path, self._scope, require_write=False)

        def _read() -> dict[str, Any]:
            revalidate_no_reparse(target)
            if not target.is_file():
                raise ToolExecutionError(f"File does not exist: {target.name}")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            fd = os.open(target, flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ToolExecutionError(f"Not a regular file: {target.name}")
                if st.st_size > self._scope.max_file_bytes:
                    raise ToolExecutionError(
                        f"File exceeds max_file_bytes ({st.st_size} > {self._scope.max_file_bytes})"
                    )
                raw = os.read(fd, self._scope.max_file_bytes + 1)
            finally:
                os.close(fd)

            if len(raw) > self._scope.max_file_bytes:
                raise ToolExecutionError(
                    f"File exceeds max_file_bytes ({len(raw)} > {self._scope.max_file_bytes})"
                )
            if b"\x00" in raw:
                raise ToolExecutionError(f"Refusing to read binary file: {target.name}")
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ToolExecutionError(
                    f"File is not valid UTF-8 text (binary or unsupported encoding): {target.name}"
                ) from exc
            return {"path": str(target), "content": text}

        return await asyncio.to_thread(_read)

    async def create_directory(self, raw_path: str) -> dict[str, Any]:
        target = validate_scoped_path(raw_path, self._scope, require_write=True)

        def _mkdir() -> dict[str, Any]:
            revalidate_no_reparse(target)
            if os.path.lexists(target):
                raise ToolExecutionError(
                    f"Directory or file already exists: {target.name}"
                )
            # Create missing intermediate segments one at a time, revalidating each
            # parent against symlinks/junctions immediately before creation.
            norm_target = Path(os.path.normcase(str(target)))
            matching_root = next(
                r.resolve(strict=False)
                for r in self._scope.allowed_roots
                if norm_target.is_relative_to(
                    Path(os.path.normcase(str(r.resolve(strict=False))))
                )
            )
            rel_parts = target.relative_to(matching_root).parts
            current = matching_root
            for part in rel_parts:
                current = current / part
                revalidate_no_reparse(current)
                if os.path.lexists(current):
                    if not current.is_dir():
                        raise ToolExecutionError(
                            f"Path component is not a directory: {current.name}"
                        )
                    continue
                os.mkdir(current)
            return {"path": str(target), "created": True}

        return await asyncio.to_thread(_mkdir)

    async def create_file(self, raw_path: str, content: str) -> dict[str, Any]:
        target = validate_scoped_path(raw_path, self._scope, require_write=True)
        encoded = content.encode("utf-8")
        if len(encoded) > self._scope.max_file_bytes:
            raise ToolExecutionError(
                f"Content exceeds max_file_bytes ({len(encoded)} > {self._scope.max_file_bytes})"
            )

        def _create() -> dict[str, Any]:
            revalidate_no_reparse(target)
            if not target.parent.is_dir():
                raise ToolExecutionError(
                    f"Parent directory does not exist: {target.parent.name}"
                )
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            try:
                fd = os.open(target, flags, 0o600)
            except FileExistsError as exc:
                raise ToolExecutionError(f"File already exists: {target.name}") from exc
            try:
                os.write(fd, encoded)
                os.fsync(fd)
            finally:
                os.close(fd)
            return {"path": str(target), "created": True, "bytes_written": len(encoded)}

        return await asyncio.to_thread(_create)

    async def edit_file(
        self, raw_path: str, old_text: str, new_text: str
    ) -> dict[str, Any]:
        target = validate_scoped_path(raw_path, self._scope, require_write=True)

        def _edit() -> dict[str, Any]:
            revalidate_no_reparse(target)
            if not target.is_file():
                raise ToolExecutionError(f"File does not exist: {target.name}")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            fd = os.open(target, flags)
            try:
                st = os.fstat(fd)
                if st.st_size > self._scope.max_file_bytes:
                    raise ToolExecutionError("Target file exceeds max_file_bytes")
                raw = os.read(fd, self._scope.max_file_bytes + 1)
            finally:
                os.close(fd)

            if b"\x00" in raw:
                raise ToolExecutionError("Cannot edit binary file")
            try:
                current = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ToolExecutionError("Target file is not valid UTF-8") from exc

            if old_text not in current:
                raise ToolExecutionError("Target text to replace was not found")
            updated = current.replace(old_text, new_text, 1)
            encoded = updated.encode("utf-8")
            if len(encoded) > self._scope.max_file_bytes:
                raise ToolExecutionError("Edited file exceeds max_file_bytes")

            tmp_path = target.parent / f".jarvis_tmp_{uuid.uuid4().hex}"
            wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            wfd = os.open(tmp_path, wflags, 0o600)
            try:
                os.write(wfd, encoded)
                os.fsync(wfd)
            finally:
                os.close(wfd)
            try:
                revalidate_no_reparse(target)
                os.replace(tmp_path, target)
            except Exception:
                if tmp_path.exists():
                    tmp_path.unlink()
                raise
            return {"path": str(target), "edited": True, "bytes_written": len(encoded)}

        return await asyncio.to_thread(_edit)

    async def rename_path(self, raw_src: str, raw_dst: str) -> dict[str, Any]:
        src = validate_scoped_path(raw_src, self._scope, require_write=True)
        dst = validate_scoped_path(raw_dst, self._scope, require_write=True)

        def _rename() -> dict[str, Any]:
            revalidate_no_reparse(src)
            revalidate_no_reparse(dst)
            if not os.path.lexists(src):
                raise ToolExecutionError(f"Source does not exist: {src.name}")
            if os.path.lexists(dst):
                raise ToolExecutionError(f"Destination already exists: {dst.name}")
            if not dst.parent.is_dir():
                raise ToolExecutionError(
                    f"Destination parent directory does not exist: {dst.parent.name}"
                )
            src.rename(dst)
            return {"src": str(src), "dst": str(dst), "renamed": True}

        return await asyncio.to_thread(_rename)

    async def move_to_trash(self, raw_path: str) -> dict[str, Any]:
        target = validate_scoped_path(raw_path, self._scope, require_write=True)

        def _trash() -> dict[str, Any]:
            revalidate_no_reparse(target)
            if not os.path.lexists(target):
                raise ToolExecutionError(f"Target does not exist: {target.name}")
            if not _send_to_recycle_bin(target):
                raise ToolExecutionError(
                    f"Failed to move {target.name!r} to Windows Recycle Bin"
                )
            return {"path": str(target), "trashed": True}

        return await asyncio.to_thread(_trash)
