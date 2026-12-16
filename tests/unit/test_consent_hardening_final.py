"""Tests for Phase 1 Step 3 Final Hardening: DPAPI HMAC key persistence & fail-closed."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import CloudFallbackProposed
from jarvis.core.exceptions import CredentialStoreError
from jarvis.intelligence.cloud_payload import build_cloud_payload
from jarvis.intelligence.consent import (
    ConsentManager,
    ConsentStorageError,
    ConsentValidationError,
)
from jarvis.intelligence.prompts import JARVIS_SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION
from jarvis.intelligence.providers.base import ChatMessage, ChatRequest


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        log_dir=tmp_path / "logs",
        audit_log_path=tmp_path / "logs" / "audit.log",
        groq_model="llama-3.3-70b-versatile",
        cloud_consent_timeout_seconds=1.0,
    )


def _payload(request_id: str = "req-dpapi-1"):
    req = ChatRequest(
        model="qwen3:8b",
        messages=[ChatMessage("user", "hello")],
        request_id=request_id,
    )
    return build_cloud_payload(
        req,
        system_prompt=JARVIS_SYSTEM_PROMPT,
        model_override="llama-3.3-70b-versatile",
    )


def _proposal(payload):
    return CloudFallbackProposed(
        request_id=payload.request_id,
        reason="local down",
        provider="groq",
        model="llama-3.3-70b-versatile",
        payload_preview=payload.preview(),
        payload_fingerprint=payload.fingerprint,
        scope=payload.scope_description,
    )


async def _approve(_p: Any, _pl: Any) -> bool:
    return True


def test_dpapi_hmac_key_persists_and_is_reused_across_restarts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    settings = _settings(tmp_path)
    bus = EventBus()

    mgr1 = ConsentManager(settings, bus)
    secret_bin = tmp_path / "secrets" / "consent_hmac_key.bin"
    assert secret_bin.exists()

    mgr2 = ConsentManager(settings, bus)
    # Must reuse the exact same DPAPI-persisted key, not regenerate
    assert mgr1._hmac_key == mgr2._hmac_key  # noqa: SLF001
    key_hex = mgr1._hmac_key.hex()  # noqa: SLF001
    assert key_hex not in caplog.text
    assert key_hex not in secret_bin.read_bytes().decode("latin-1", errors="ignore")


def test_dpapi_failure_fails_closed_without_ephemeral_fallback(tmp_path: Path) -> None:
    class _BrokenStore:
        def load_secret(self, name: str) -> str | None:
            del name
            raise CredentialStoreError("DPAPI unavailable")

        def store_secret(self, name: str, value: str) -> None:
            del name, value
            raise CredentialStoreError("DPAPI unavailable")

    settings = _settings(tmp_path)
    with pytest.raises(ConsentStorageError):
        ConsentManager(settings, EventBus(), credential_store=_BrokenStore())  # type: ignore[arg-type]


def test_corrupt_existing_key_is_not_silently_replaced(tmp_path: Path) -> None:
    class _CorruptStore:
        def __init__(self) -> None:
            self.stored = False

        def load_secret(self, name: str) -> str | None:
            del name
            raise CredentialStoreError("failed to decrypt secret 'consent_hmac_key'")

        def store_secret(self, name: str, value: str) -> None:
            del name, value
            self.stored = True

    store = _CorruptStore()
    with pytest.raises(ConsentStorageError):
        ConsentManager(_settings(tmp_path), EventBus(), credential_store=store)  # type: ignore[arg-type]
    assert store.stored is False


@pytest.mark.asyncio
async def test_injected_test_key_supported_without_dpapi_and_not_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    injected = b"\xab" * 32
    now = [1000.0]
    mgr = ConsentManager(
        _settings(tmp_path),
        EventBus(),
        clock=lambda: now[0],
        hmac_key=injected,
    )
    mgr.set_responder(_approve)
    payload = _payload("req-inj-1")

    decision = await mgr.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        ttl_seconds=30.0,
    )
    assert decision.granted is True
    assert injected.hex() not in caplog.text

    # Boundary expiration (now == expires_at) must reject
    now[0] = decision.expires_at
    with pytest.raises(ConsentValidationError, match="expired"):
        mgr.consume(
            request_id=payload.request_id,
            fingerprint=payload.fingerprint,
            provider="groq",
            model="llama-3.3-70b-versatile",
            prompt_version=SYSTEM_PROMPT_VERSION,
        )
