"""Bounded, local-only PDF, Office & text document extraction (Phase 10.3)."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat

from jarvis.system.filesystem.path_guard import revalidate_no_reparse
from jarvis.tools.models import ToolExecutionError, ToolPermissionDeniedError

TEXT_DOCUMENT_SUFFIXES = frozenset(
    {".md", ".txt", ".py", ".rst", ".json", ".toml", ".csv", ".yaml", ".yml"}
)
OFFICE_DOCUMENT_SUFFIXES = frozenset({".pdf", ".docx", ".xlsx"})
SUPPORTED_DOCUMENT_SUFFIXES = TEXT_DOCUMENT_SUFFIXES | OFFICE_DOCUMENT_SUFFIXES


@dataclass(frozen=True)
class ExtractedDocument:
    """Bounded extracted text from a local document."""

    path: str
    format: str
    text: str
    truncated: bool
    char_count: int


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _extract_pdf(
    path: Path, *, max_pages: int, max_text_bytes: int
) -> tuple[str, bool]:
    try:
        import fitz  # PyMuPDF
    except ImportError as exc:
        raise ToolExecutionError(
            "PDF extraction dependency (pymupdf) is missing"
        ) from exc

    try:
        doc = fitz.open(path)
    except Exception as exc:  # noqa: BLE001
        raise ToolExecutionError(f"Unreadable PDF document {path.name}: {exc}") from exc

    parts: list[str] = []
    truncated = False
    total_bytes = 0
    try:
        if getattr(doc, "needs_pass", False):
            raise ToolExecutionError(f"Encrypted PDF is not supported: {path.name}")
        for idx, page in enumerate(doc):
            if idx >= max_pages:
                truncated = True
                break
            chunk = page.get_text("text") or ""
            if chunk:
                parts.append(chunk)
                total_bytes += len(chunk.encode("utf-8"))
                if total_bytes >= max_text_bytes:
                    truncated = True
                    break
    except ToolExecutionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolExecutionError(f"Failed to parse PDF {path.name}: {exc}") from exc
    finally:
        doc.close()

    text, was_cut = _truncate_utf8("\n".join(parts).strip(), max_text_bytes)
    return text, truncated or was_cut


def _extract_docx(path: Path, *, max_text_bytes: int) -> tuple[str, bool]:
    try:
        import docx
    except ImportError as exc:
        raise ToolExecutionError(
            "DOCX extraction dependency (python-docx) is missing"
        ) from exc

    try:
        document = docx.Document(str(path))
    except Exception as exc:  # noqa: BLE001
        raise ToolExecutionError(
            f"Unreadable DOCX document {path.name}: {exc}"
        ) from exc

    parts: list[str] = []
    total_bytes = 0
    truncated = False
    for para in document.paragraphs:
        if para.text:
            parts.append(para.text)
            total_bytes += len(para.text.encode("utf-8"))
            if total_bytes >= max_text_bytes:
                truncated = True
                break
    if not truncated:
        for table in document.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    line = " | ".join(cells)
                    parts.append(line)
                    total_bytes += len(line.encode("utf-8"))
                    if total_bytes >= max_text_bytes:
                        truncated = True
                        break
            if truncated:
                break

    text, was_cut = _truncate_utf8("\n".join(parts).strip(), max_text_bytes)
    return text, truncated or was_cut


def _extract_xlsx(
    path: Path, *, max_rows: int, max_text_bytes: int
) -> tuple[str, bool]:
    try:
        import openpyxl
    except ImportError as exc:
        raise ToolExecutionError(
            "XLSX extraction dependency (openpyxl) is missing"
        ) from exc

    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ToolExecutionError(
            f"Unreadable XLSX workbook {path.name}: {exc}"
        ) from exc

    parts: list[str] = []
    rows_seen = 0
    total_bytes = 0
    truncated = False
    try:
        for sheet in wb.worksheets:
            parts.append(f"[Sheet: {sheet.title}]")
            for row in sheet.iter_rows(values_only=True):
                rows_seen += 1
                if rows_seen > max_rows:
                    truncated = True
                    break
                vals = [str(v) for v in row if v is not None]
                if vals:
                    line = " | ".join(vals)
                    parts.append(line)
                    total_bytes += len(line.encode("utf-8"))
                    if total_bytes >= max_text_bytes:
                        truncated = True
                        break
            if truncated:
                break
    except Exception as exc:  # noqa: BLE001
        raise ToolExecutionError(f"Failed to parse XLSX {path.name}: {exc}") from exc
    finally:
        wb.close()

    text, was_cut = _truncate_utf8("\n".join(parts).strip(), max_text_bytes)
    return text, truncated or was_cut


def _extract_text_file(path: Path, *, max_text_bytes: int) -> tuple[str, bool]:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ToolPermissionDeniedError(f"Not a regular file: {path.name}")
        raw = os.read(fd, max_text_bytes + 1)
    finally:
        os.close(fd)
    truncated = len(raw) > max_text_bytes
    if truncated:
        raw = raw[:max_text_bytes]
    return raw.decode("utf-8", errors="replace").strip(), truncated


def extract_document_text(
    path: Path,
    *,
    max_file_bytes: int = 16 * 1024 * 1024,
    max_text_bytes: int = 1_048_576,
    max_pages: int = 200,
    max_rows: int = 5000,
) -> ExtractedDocument:
    """Safely extract bounded text from a local text, PDF, or Office file."""
    revalidate_no_reparse(path)
    if not os.path.lexists(path):
        raise ToolExecutionError(f"Document does not exist: {path.name}")
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ToolPermissionDeniedError(f"Not a regular file: {path.name}")
    if st.st_size > max_file_bytes:
        raise ToolExecutionError(
            f"Document {path.name!r} exceeds max_file_bytes ({st.st_size} > {max_file_bytes})"
        )

    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_DOCUMENT_SUFFIXES:
        raise ToolExecutionError(
            f"Unsupported document format: {suffix or path.name!r}"
        )

    if suffix == ".pdf":
        text, truncated = _extract_pdf(
            path, max_pages=max_pages, max_text_bytes=max_text_bytes
        )
        fmt = "pdf"
    elif suffix == ".docx":
        text, truncated = _extract_docx(path, max_text_bytes=max_text_bytes)
        fmt = "docx"
    elif suffix == ".xlsx":
        text, truncated = _extract_xlsx(
            path, max_rows=max_rows, max_text_bytes=max_text_bytes
        )
        fmt = "xlsx"
    else:
        text, truncated = _extract_text_file(path, max_text_bytes=max_text_bytes)
        fmt = suffix.lstrip(".")

    return ExtractedDocument(
        path=str(path),
        format=fmt,
        text=text,
        truncated=truncated,
        char_count=len(text),
    )
