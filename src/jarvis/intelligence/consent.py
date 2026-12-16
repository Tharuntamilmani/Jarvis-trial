"""Cloud consent manager (Stage 2.4 + v2 Phase 1 Step 3 hardening).

Every dispatch to a cloud provider requires an explicit, single-use,
request-specific consent decision bound to:
- authenticated local user identity & device identity,
- provider identity & exact model identifier,
- prompt version,
- unique request ID & sanitized ``CloudPayload.fingerprint``,
- expiration timestamp & single-use consumption state,
- local HMAC integrity tag.

Fail-closed semantics:
- Default decision is DENIED.
- Missing responder, timeout, rejection, expiry, replay, and any binding
  mismatch all deny.
- A consent decision is consumed at most once immediately before dispatch and
  is never restored even if the cloud request fails or times out.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass, replace
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import socket
import threading
import time
from typing import TYPE_CHECKING, Any
import uuid

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import CloudConsentDecided, CloudFallbackProposed
from jarvis.core.exceptions import JarvisError
from jarvis.intelligence.prompts import SYSTEM_PROMPT_VERSION
from jarvis.monitoring.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from jarvis.intelligence.cloud_payload import CloudPayload

log = get_logger(__name__)

_MAX_KEPT_DECISIONS = 256
_DEFAULT_CONSENT_TTL_SECONDS = 60.0

ConsentResponder = Callable[["CloudFallbackProposed", "CloudPayload"], Awaitable[bool]]


class ConsentValidationError(JarvisError):
    """Raised when cloud consent is missing, expired, replayed, or mismatched."""


class ConsentStorageError(ConsentValidationError):
    """Raised when DPAPI-protected consent key storage fails (fail closed)."""


def _default_user_id() -> str:
    try:
        return getpass.getuser() or "local-user"
    except Exception:  # noqa: BLE001
        return "local-user"


def _default_device_id() -> str:
    try:
        return socket.gethostname() or "local-device"
    except Exception:  # noqa: BLE001
        return "local-device"


@dataclass(frozen=True)
class ConsentDecision:
    """Outcome of one consent request, bound to request, payload & identities."""

    request_id: str
    granted: bool
    fingerprint: str
    decided_by: str  # user | timeout | fail_closed
    provider: str = ""
    model: str = ""
    prompt_version: str = SYSTEM_PROMPT_VERSION
    user_id: str = ""
    device_id: str = ""
    created_at: float = 0.0
    expires_at: float = 0.0
    consumed: bool = False
    consumed_at: float | None = None
    record_mac: str = ""
    monotonic_deadline: float | None = None
    process_instance_id: str = ""


@dataclass
class _PendingConsent:
    future: asyncio.Future[bool]
    fingerprint: str
    responder_failed: bool = False


class ConsentManager:
    """Explicit, single-use, cryptographically bound cloud consent manager."""

    def __init__(
        self,
        settings: Settings,
        bus: EventBus,
        *,
        clock: Callable[[], float] | None = None,
        monotonic_clock: Callable[[], float] | None = None,
        user_id: str | None = None,
        device_id: str | None = None,
        credential_store: Any | None = None,
        hmac_key: bytes | None = None,
    ) -> None:
        self._settings = settings
        self._bus = bus
        self._clock = clock or time.time
        self._monotonic_clock = monotonic_clock or (
            clock if clock is not None else time.monotonic
        )
        self._process_instance_id = uuid.uuid4().hex
        self._default_user_id = user_id or _default_user_id()
        self._default_device_id = device_id or _default_device_id()
        self._timeout = getattr(settings, "cloud_consent_timeout_seconds", 30.0)
        self._default_ttl = float(
            getattr(settings, "cloud_consent_ttl_seconds", _DEFAULT_CONSENT_TTL_SECONDS)
        )
        self._responder: ConsentResponder | None = None
        self._pending: dict[str, _PendingConsent] = {}
        self._decisions: dict[str, ConsentDecision] = {}
        self._consumed_ids: set[str] = set()
        self._lock = threading.Lock()
        self._hmac_key = self._load_or_create_hmac_key(
            settings, credential_store=credential_store, hmac_key=hmac_key
        )
        self._store_path = Path(settings.log_dir) / "consent_consumed.jsonl"
        self._load_consumed_ids()

    @property
    def default_user_id(self) -> str:
        return self._default_user_id

    @property
    def default_device_id(self) -> str:
        return self._default_device_id

    def _load_or_create_hmac_key(
        self,
        settings: Settings,
        *,
        credential_store: Any | None = None,
        hmac_key: bytes | None = None,
    ) -> bytes:
        if hmac_key is not None:
            if not isinstance(hmac_key, (bytes, bytearray)) or len(hmac_key) < 32:
                raise ConsentStorageError(
                    "Injected consent HMAC key must be at least 32 bytes"
                )
            return bytes(hmac_key)

        try:
            if credential_store is None:
                from jarvis.security.credentials import CredentialStore

                store = CredentialStore(settings)
            else:
                store = credential_store
            existing = store.load_secret("consent_hmac_key")
        except Exception as exc:
            raise ConsentStorageError(
                f"DPAPI consent HMAC key unavailable ({type(exc).__name__}); failing closed"
            ) from exc

        if existing is not None:
            try:
                decoded = bytes.fromhex(existing)
            except ValueError as exc:
                raise ConsentStorageError(
                    "Stored consent HMAC key is malformed; failing closed without overwriting"
                ) from exc
            if len(decoded) < 32:
                raise ConsentStorageError(
                    "Stored consent HMAC key length invalid; failing closed"
                )
            return decoded

        key = os.urandom(32)
        try:
            store.store_secret("consent_hmac_key", key.hex())
        except Exception as exc:
            raise ConsentStorageError(
                f"Failed to persist DPAPI consent HMAC key ({type(exc).__name__}); failing closed"
            ) from exc
        return key

    def _load_consumed_ids(self) -> None:
        if not self._store_path.exists():
            return
        with contextlib.suppress(OSError):
            for line in self._store_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    obj = json.loads(line)
                    if (
                        isinstance(obj, dict)
                        and obj.get("consumed")
                        and obj.get("request_id")
                    ):
                        self._consumed_ids.add(str(obj["request_id"]))

    def _persist_consumed(self, decision: ConsentDecision) -> None:
        with contextlib.suppress(OSError):
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "request_id": decision.request_id,
                "fingerprint": decision.fingerprint,
                "provider": decision.provider,
                "model": decision.model,
                "prompt_version": decision.prompt_version,
                "user_id": decision.user_id,
                "device_id": decision.device_id,
                "expires_at": decision.expires_at,
                "consumed": decision.consumed,
                "consumed_at": decision.consumed_at,
                "record_mac": decision.record_mac,
            }
            with self._store_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True) + "\n")

    def _compute_mac(self, decision: ConsentDecision) -> str:
        canonical = json.dumps(
            {
                "request_id": decision.request_id,
                "granted": decision.granted,
                "fingerprint": decision.fingerprint,
                "decided_by": decision.decided_by,
                "provider": decision.provider,
                "model": decision.model,
                "prompt_version": decision.prompt_version,
                "user_id": decision.user_id,
                "device_id": decision.device_id,
                "created_at": decision.created_at,
                "expires_at": decision.expires_at,
                "monotonic_deadline": decision.monotonic_deadline,
                "process_instance_id": decision.process_instance_id,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hmac.new(self._hmac_key, canonical, hashlib.sha256).hexdigest()

    # -- Responder wiring ------------------------------------------------------

    def set_responder(self, responder: ConsentResponder) -> None:
        self._responder = responder

    def clear_responder(self) -> None:
        self._responder = None

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    # -- Request flow ----------------------------------------------------------

    async def request_consent(
        self,
        *,
        request_id: str,
        proposal: CloudFallbackProposed,
        payload: "CloudPayload",
        timeout: float | None = None,
        provider: str | None = None,
        model: str | None = None,
        prompt_version: str = SYSTEM_PROMPT_VERSION,
        user_id: str | None = None,
        device_id: str | None = None,
        ttl_seconds: float | None = None,
    ) -> ConsentDecision:
        """Ask for cloud consent; DENY on rejection, timeout, error, or missing responder."""
        fingerprint = payload.fingerprint
        eff_provider = provider if provider is not None else proposal.provider
        eff_model = (
            model if model is not None else (payload.model or proposal.model or "")
        )
        eff_user = user_id if user_id is not None else self._default_user_id
        eff_device = device_id if device_id is not None else self._default_device_id
        eff_ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)

        if not request_id or request_id in self._consumed_ids:
            return await self._finalize(
                request_id,
                fingerprint,
                False,
                "fail_closed",
                provider=eff_provider,
                model=eff_model,
                prompt_version=prompt_version,
                user_id=eff_user,
                device_id=eff_device,
                ttl_seconds=eff_ttl,
            )
        if request_id in self._pending:
            log.warning("duplicate consent request id %s; denying", request_id)
            return await self._finalize(
                request_id,
                fingerprint,
                False,
                "fail_closed",
                provider=eff_provider,
                model=eff_model,
                prompt_version=prompt_version,
                user_id=eff_user,
                device_id=eff_device,
                ttl_seconds=eff_ttl,
            )

        responder = self._responder
        if responder is None:
            return await self._finalize(
                request_id,
                fingerprint,
                False,
                "fail_closed",
                provider=eff_provider,
                model=eff_model,
                prompt_version=prompt_version,
                user_id=eff_user,
                device_id=eff_device,
                ttl_seconds=eff_ttl,
            )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        pending = _PendingConsent(future=future, fingerprint=fingerprint)
        self._pending[request_id] = pending
        task = asyncio.ensure_future(responder(proposal, payload))
        task.add_done_callback(self._on_responder_done(pending))

        effective_timeout = self._timeout if timeout is None else timeout
        granted = False
        decided_by = "timeout"
        try:
            granted = await asyncio.wait_for(future, timeout=effective_timeout)
            decided_by = "fail_closed" if pending.responder_failed else "user"
        except asyncio.TimeoutError:
            granted = False
            decided_by = "timeout"
        finally:
            self._pending.pop(request_id, None)
            if not task.done():
                task.cancel()

        return await self._finalize(
            request_id,
            fingerprint,
            granted,
            decided_by,
            provider=eff_provider,
            model=eff_model,
            prompt_version=prompt_version,
            user_id=eff_user,
            device_id=eff_device,
            ttl_seconds=eff_ttl,
        )

    def _on_responder_done(self, pending: _PendingConsent):
        def _callback(task: asyncio.Task[bool]) -> None:
            if pending.future.done():
                return
            try:
                granted = bool(task.result())
            except asyncio.CancelledError:
                pending.responder_failed = True
                granted = False
            except Exception:  # noqa: BLE001 - responder failure denies
                log.warning("consent responder failed; denying", exc_info=True)
                pending.responder_failed = True
                granted = False
            if not pending.future.done():
                pending.future.set_result(granted)

        return _callback

    # -- Out-of-band resolution ------------------------------------------------

    def resolve(self, request_id: str, granted: bool, fingerprint: str) -> bool:
        """Deliver a UI decision for a pending request."""
        pending = self._pending.get(request_id)
        if pending is None or pending.future.done():
            return False
        if fingerprint != pending.fingerprint:
            log.warning("consent fingerprint mismatch for %s; rejected", request_id)
            return False
        pending.future.set_result(granted)
        return True

    def get_decision(self, request_id: str) -> ConsentDecision | None:
        return self._decisions.get(request_id)

    # -- Single-use atomic consumption -----------------------------------------

    def consume(
        self,
        *,
        request_id: str,
        fingerprint: str,
        provider: str,
        model: str,
        prompt_version: str = SYSTEM_PROMPT_VERSION,
        user_id: str | None = None,
        device_id: str | None = None,
    ) -> ConsentDecision:
        """Atomically verify and consume a granted single-use consent decision."""
        eff_user = user_id if user_id is not None else self._default_user_id
        eff_device = device_id if device_id is not None else self._default_device_id
        now = self._clock()
        mono_now = self._monotonic_clock()

        with self._lock:
            if not request_id:
                raise ConsentValidationError("consent request_id is required")
            if request_id in self._consumed_ids:
                raise ConsentValidationError(
                    f"consent for request {request_id!r} was already consumed (replay rejected)"
                )
            decision = self._decisions.get(request_id)
            if decision is None:
                raise ConsentValidationError(
                    f"no consent decision found for request {request_id!r}"
                )
            if not decision.granted:
                raise ConsentValidationError(
                    f"consent for request {request_id!r} was not granted"
                )
            if decision.consumed:
                raise ConsentValidationError(
                    f"consent for request {request_id!r} was already consumed"
                )
            if decision.process_instance_id != self._process_instance_id:
                raise ConsentValidationError(
                    f"consent for request {request_id!r} belongs to another process instance"
                )
            expected_mac = self._compute_mac(decision)
            if not decision.record_mac or not hmac.compare_digest(
                decision.record_mac, expected_mac
            ):
                raise ConsentValidationError(
                    f"consent integrity check failed for request {request_id!r}"
                )
            if decision.monotonic_deadline is None:
                raise ConsentValidationError(
                    f"consent for request {request_id!r} lacks a monotonic deadline"
                )
            if mono_now >= decision.monotonic_deadline:
                raise ConsentValidationError(
                    f"consent for request {request_id!r} has expired"
                )
            if decision.fingerprint != fingerprint:
                raise ConsentValidationError("consent payload fingerprint mismatch")
            if decision.provider != provider:
                raise ConsentValidationError("consent provider mismatch")
            if decision.model != model:
                raise ConsentValidationError("consent model mismatch")
            if decision.prompt_version != prompt_version:
                raise ConsentValidationError("consent prompt_version mismatch")
            if decision.user_id != eff_user:
                raise ConsentValidationError("consent user_id mismatch")
            if decision.device_id != eff_device:
                raise ConsentValidationError("consent device_id mismatch")

            consumed_decision = replace(decision, consumed=True, consumed_at=now)
            self._decisions[request_id] = consumed_decision
            self._consumed_ids.add(request_id)
            self._persist_consumed(consumed_decision)
            return consumed_decision

    # -- Internals -------------------------------------------------------------

    async def _finalize(
        self,
        request_id: str,
        fingerprint: str,
        granted: bool,
        decided_by: str,
        *,
        provider: str = "",
        model: str = "",
        prompt_version: str = SYSTEM_PROMPT_VERSION,
        user_id: str = "",
        device_id: str = "",
        ttl_seconds: float = _DEFAULT_CONSENT_TTL_SECONDS,
    ) -> ConsentDecision:
        now = self._clock()
        mono_now = self._monotonic_clock()
        ttl = max(0.0, ttl_seconds)
        base = ConsentDecision(
            request_id=request_id,
            granted=granted,
            fingerprint=fingerprint,
            decided_by=decided_by,
            provider=provider,
            model=model,
            prompt_version=prompt_version,
            user_id=user_id or self._default_user_id,
            device_id=device_id or self._default_device_id,
            created_at=now,
            expires_at=now + ttl,
            consumed=False,
            consumed_at=None,
            monotonic_deadline=mono_now + ttl,
            process_instance_id=self._process_instance_id,
        )
        decision = replace(base, record_mac=self._compute_mac(base))
        with self._lock:
            self._decisions[request_id] = decision
            while len(self._decisions) > _MAX_KEPT_DECISIONS:
                self._decisions.pop(next(iter(self._decisions)))
        await self._bus.publish(
            CloudConsentDecided(
                request_id=request_id,
                granted=granted,
                decided_by=decided_by,
                fingerprint=fingerprint,
            )
        )
        return decision
