"""Safe scoped Windows filesystem operator (Phase 10.1, zero PySide6)."""

from jarvis.system.filesystem.models import FilesystemScope
from jarvis.system.filesystem.operator import SafeFilesystemOperator
from jarvis.system.filesystem.path_guard import validate_scoped_path

__all__ = [
    "FilesystemScope",
    "SafeFilesystemOperator",
    "validate_scoped_path",
]
