"""Append-only execution audit sink with PostgreSQL dual-write & redaction."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import time
from typing import TYPE_CHECKING, Any
import uuid

from sqlalchemy import desc, select

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import (
    AuditRecordWritten,
    AuditSubsystemDegraded,
    AuditSubsystemRecovered,
)
from jarvis.core.exceptions import JarvisError
from jarvis.database.models import AuditLog
from jarvis.monitoring.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from jarvis.database.connection import DatabaseService

log = get_logger(__name__)

_SENSITIVE_KEY_PARTS = (
    "secret",
    "token",
    "password",
    "api_key",
    "apikey",
    "clipboard",
    "screenshot",
    "frame",
    "embedding",
    "file_content",
    "pcm",
)


class AuditPersistenceError(JarvisError):
    """Raised when required durable audit persistence fails."""


class AuditDegradedError(AuditPersistenceError):
    """Raised when consequential operations are blocked due to degraded audit."""


@dataclass(frozen=True)
class AuditReconcileSummary:
    """Outcome summary of emergency spool reconciliation."""

    reconciled: int = 0
    skipped_duplicates: int = 0
    failed: int = 0
    corrupted: int = 0


def redact_audit_detail(detail: dict[str, Any] | None) -> dict[str, Any]:
    """Return a copy of ``detail`` with sensitive/binary fields redacted."""
    if not detail:
        return {}
    clean: dict[str, Any] = {}
    for key, value in detail.items():
        lowered = str(key).lower()
        if any(part in lowered for part in _SENSITIVE_KEY_PARTS):
            clean[key] = "[REDACTED]"
        elif isinstance(value, (bytes, bytearray)):
            clean[key] = f"[BINARY:{len(value)}B]"
        elif isinstance(value, dict):
            clean[key] = redact_audit_detail(value)
        else:
            clean[key] = value
    return clean


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(attrs & reparse_flag)


def _ensure_safe_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_symlink(path.parent):
        raise AuditPersistenceError(
            f"Refusing audit write into symlink/reparse directory: {path.parent}"
        )
    if path.exists() and _is_reparse_or_symlink(path):
        raise AuditPersistenceError(
            f"Refusing audit write to symlink/reparse file: {path}"
        )


def _append_durable_jsonl(path: Path, entry: dict[str, Any]) -> None:
    _ensure_safe_parent(path)
    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        written = 0
        while written < len(line):
            written += os.write(fd, line[written:])
        os.fsync(fd)
    finally:
        os.close(fd)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


class AuditService:
    """Append-only audit trail (JSON-lines + PostgreSQL ``audit_log``)."""

    def __init__(
        self,
        settings: Settings,
        bus: EventBus,
        *,
        database: DatabaseService | None = None,
    ) -> None:
        self._settings = settings
        self._bus = bus
        self._db = database
        self._path = settings.audit_log_path
        self._spool_path = self._path.with_name("audit_emergency_spool.jsonl")
        self._corrupted_spool_path = self._path.with_name("audit_spool_corrupted.jsonl")
        self._seq = 0
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._degraded = self._has_pending_recovery()

    @property
    def spool_path(self) -> Path:
        return self._spool_path

    @property
    def corrupted_spool_path(self) -> Path:
        return self._corrupted_spool_path

    @property
    def pending_spool_count(self) -> int:
        if not self._spool_path.exists():
            return 0
        try:
            lines = self._spool_path.read_text(encoding="utf-8").splitlines()
            return sum(1 for line in lines if line.strip())
        except OSError:
            return 1

    @property
    def is_degraded(self) -> bool:
        return self._degraded or self._has_pending_recovery()

    def _has_pending_recovery(self) -> bool:
        if self.pending_spool_count > 0:
            return True
        if self._corrupted_spool_path.exists():
            try:
                return bool(
                    self._corrupted_spool_path.read_text(encoding="utf-8").strip()
                )
            except OSError:
                return True
        return False

    def attach_database(self, database: DatabaseService | None) -> None:
        self._db = database

    def record(
        self,
        action: str,
        *,
        result: str,
        approved_by: str = "n/a",
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Append one redacted audit record to the local JSONL sink."""
        self._seq += 1
        safe_detail = redact_audit_detail(detail)
        entry = {
            "seq": self._seq,
            "ts": time.time(),
            "action": action,
            "result": result,
            "approved_by": approved_by,
            "detail": safe_detail,
        }
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        log.debug("audit record %d: %s -> %s", self._seq, action, result)

    def record_in_session(
        self,
        session: Any,
        action: str,
        *,
        result: str,
        approved_by: str = "n/a",
        detail: dict[str, Any] | None = None,
        tool: str | None = None,
    ) -> dict[str, Any]:
        """Stage a redacted ``AuditLog`` row inside the caller's DB transaction."""
        safe_detail = redact_audit_detail(detail)
        session.add(
            AuditLog(
                action=action[:120],
                tool=(tool or action)[:120],
                args=safe_detail,
                approved_by=approved_by[:60],
                result=result,
            )
        )
        return safe_detail

    async def publish_committed_record(
        self,
        action: str,
        *,
        result: str,
        approved_by: str = "n/a",
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Record to JSONL and emit bus event after a shared DB transaction commits."""
        self.record(action, result=result, approved_by=approved_by, detail=detail)
        await self._bus.publish(AuditRecordWritten(action=action, result=result))

    async def record_async(
        self,
        action: str,
        *,
        result: str,
        approved_by: str = "n/a",
        detail: dict[str, Any] | None = None,
        tool: str | None = None,
        require_db: bool = False,
        event_id: str | None = None,
    ) -> str:
        """Dual-write redacted audit record to JSONL and PostgreSQL ``audit_log``."""
        stable_id = event_id or (
            str(detail.get("event_id"))
            if detail and detail.get("event_id")
            else uuid.uuid4().hex
        )
        merged = dict(detail or {})
        merged["event_id"] = stable_id
        safe_detail = redact_audit_detail(merged)
        self.record(action, result=result, approved_by=approved_by, detail=safe_detail)
        if self._db is None:
            if require_db:
                raise AuditPersistenceError(
                    "Authoritative PostgreSQL audit database is unavailable"
                )
        else:
            try:
                async with self._db.session() as session:
                    session.add(
                        AuditLog(
                            action=action[:120],
                            tool=(tool or action)[:120],
                            args=safe_detail,
                            approved_by=approved_by[:60],
                            result=result,
                        )
                    )
            except Exception as exc:
                if require_db:
                    raise AuditPersistenceError(
                        f"PostgreSQL audit write failed: {type(exc).__name__}"
                    ) from exc
                log.warning("non-fatal audit_log DB write failed: %s", exc)

        await self._bus.publish(AuditRecordWritten(action=action, result=result))
        return stable_id

    def spool_post_execution_failure(
        self,
        action: str,
        *,
        result: str,
        approved_by: str = "n/a",
        detail: dict[str, Any] | None = None,
        tool: str | None = None,
        failure_reason: str = "audit_persistence_failed",
        event_id: str | None = None,
    ) -> str:
        """Durably append an unpersisted post-execution audit record to the emergency spool."""
        stable_id = event_id or (
            str(detail.get("event_id"))
            if detail and detail.get("event_id")
            else uuid.uuid4().hex
        )
        safe_detail = redact_audit_detail(detail)
        safe_detail["event_id"] = stable_id
        entry = {
            "schema_version": 1,
            "event_id": stable_id,
            "ts": time.time(),
            "action": action[:120],
            "tool": (tool or action)[:120],
            "result": result,
            "approved_by": approved_by[:60],
            "failure_reason": failure_reason,
            "detail": safe_detail,
        }
        _append_durable_jsonl(self._spool_path, entry)
        self._degraded = True
        return stable_id

    async def notify_degraded(self, reason: str) -> None:
        """Emit UI/event-bus notification that the audit subsystem is degraded."""
        await self._bus.publish(
            AuditSubsystemDegraded(
                reason=reason,
                pending_spool_count=self.pending_spool_count,
                spool_path=str(self._spool_path),
            )
        )

    def _known_event_ids_from_jsonl(self) -> set[str]:
        known: set[str] = set()
        if not self._path.exists():
            return known
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            with contextlib.suppress(json.JSONDecodeError):
                obj = json.loads(line)
                detail = obj.get("detail") if isinstance(obj, dict) else None
                if isinstance(detail, dict) and detail.get("event_id"):
                    known.add(str(detail["event_id"]))
        return known

    async def _known_event_ids_from_db(self) -> set[str]:
        if self._db is None:
            return set()
        known: set[str] = set()
        stmt = select(AuditLog).order_by(desc(AuditLog.id)).limit(1000)
        async with self._db.session() as session:
            rows = (await session.scalars(stmt)).all()
        for row in rows:
            args = getattr(row, "args", None) or {}
            if isinstance(args, dict) and args.get("event_id"):
                known.add(str(args["event_id"]))
        return known

    def _rewrite_spool_atomic(self, remaining_lines: list[str]) -> None:
        _ensure_safe_parent(self._spool_path)
        tmp_path = self._spool_path.with_name(
            f"audit_emergency_spool.{uuid.uuid4().hex}.tmp"
        )
        content = ("\n".join(remaining_lines) + "\n") if remaining_lines else ""
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(tmp_path, flags, 0o600)
        try:
            raw = content.encode("utf-8")
            written = 0
            while written < len(raw):
                written += os.write(fd, raw[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, self._spool_path)

    async def reconcile(self) -> AuditReconcileSummary:
        """Replay emergency spool records idempotently into primary audit storage."""
        if not self._spool_path.exists():
            if not self._has_pending_recovery():
                self._degraded = False
            return AuditReconcileSummary()

        _ensure_safe_parent(self._spool_path)
        raw_lines = self._spool_path.read_text(encoding="utf-8").splitlines()
        if self._db is not None:
            known_ids = await self._known_event_ids_from_db()
        else:
            known_ids = self._known_event_ids_from_jsonl()

        reconciled = 0
        skipped_duplicates = 0
        failed = 0
        corrupted = 0
        remaining_lines: list[str] = []

        for idx, line in enumerate(raw_lines, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
                if (
                    not isinstance(rec, dict)
                    or not rec.get("event_id")
                    or not rec.get("action")
                    or not rec.get("result")
                ):
                    raise ValueError("missing required spool fields")
            except (json.JSONDecodeError, ValueError) as exc:
                corrupted += 1
                digest = hashlib.sha256(
                    stripped.encode("utf-8", errors="replace")
                ).hexdigest()
                _append_durable_jsonl(
                    self._corrupted_spool_path,
                    {
                        "ts": time.time(),
                        "line_number": idx,
                        "sha256": digest,
                        "error": type(exc).__name__,
                    },
                )
                continue

            ev_id = str(rec["event_id"])
            if ev_id in known_ids:
                skipped_duplicates += 1
                continue

            if failed > 0:
                remaining_lines.append(stripped)
                continue

            try:
                await self.record_async(
                    str(rec["action"]),
                    tool=str(rec.get("tool") or rec["action"]),
                    result=str(rec["result"]),
                    approved_by=str(rec.get("approved_by") or "n/a"),
                    detail=redact_audit_detail(
                        rec.get("detail") if isinstance(rec.get("detail"), dict) else {}
                    ),
                    require_db=self._db is not None,
                    event_id=ev_id,
                )
                known_ids.add(ev_id)
                reconciled += 1
            except AuditPersistenceError:
                failed += 1
                remaining_lines.append(stripped)

        self._rewrite_spool_atomic(remaining_lines)

        if not self._has_pending_recovery() and failed == 0 and corrupted == 0:
            self._degraded = False
            await self._bus.publish(
                AuditSubsystemRecovered(reconciled_count=reconciled)
            )
        else:
            self._degraded = True

        return AuditReconcileSummary(
            reconciled=reconciled,
            skipped_duplicates=skipped_duplicates,
            failed=failed,
            corrupted=corrupted,
        )

    async def query_db(
        self,
        *,
        tool: str | None = None,
        actor_id: str | None = None,
        risk_level: str | None = None,
        result: str | None = None,
        correlation_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Query append-only ``audit_log`` records with optional filters."""
        if self._db is None:
            return []
        stmt = select(AuditLog).order_by(desc(AuditLog.id)).limit(max(1, limit))
        if tool:
            stmt = stmt.where(AuditLog.tool == tool)
        if result:
            stmt = stmt.where(AuditLog.result == result)
        async with self._db.session() as session:
            rows = (await session.scalars(stmt)).all()
        records: list[dict[str, Any]] = []
        for row in rows:
            args = row.args or {}
            if actor_id and args.get("actor_id") != actor_id:
                continue
            if risk_level and args.get("risk_level") != risk_level:
                continue
            if correlation_id and args.get("correlation_id") != correlation_id:
                continue
            records.append(
                {
                    "id": row.id,
                    "action": row.action,
                    "tool": row.tool,
                    "args": args,
                    "approved_by": row.approved_by,
                    "result": row.result,
                    "created_at": row.created_at.isoformat() if row.created_at else "",
                }
            )
        return records

    @property
    def path(self) -> Path:
        return self._path

    def read_all(self) -> list[dict[str, Any]]:
        """Load all local JSONL audit entries."""
        if not self._path.exists():
            return []
        entries: list[dict[str, Any]] = []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(json.loads(line))
        return entries
