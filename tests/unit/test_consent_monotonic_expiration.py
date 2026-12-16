"""Tests for Phase 1 Step 3 Final Security Check: Monotonic Consent Expiration."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import CloudFallbackProposed
from jarvis.intelligence.cloud_payload import build_cloud_payload
from jarvis.intelligence.consent import ConsentManager, ConsentValidationError
from jarvis.intelligence.prompts import JARVIS_SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION
from jarvis.intelligence.providers.base import ChatMessage, ChatRequest


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        log_dir=tmp_path / "logs",
        audit_log_path=tmp_path / "logs" / "audit.log",
        groq_model="llama-3.3-70b-versatile",
        cloud_consent_timeout_seconds=1.0,
    )


def _payload(request_id: str = "req-mono-1"):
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


def _proposal(payload, *, expires_at: float = 0.0, monotonic_deadline: float = 0.0):
    return CloudFallbackProposed(
        request_id=payload.request_id,
        reason="local down",
        provider="groq",
        model="llama-3.3-70b-versatile",
        payload_preview=payload.preview(),
        payload_fingerprint=payload.fingerprint,
        scope=payload.scope_description,
        expires_at=expires_at,
        ttl_seconds=30.0,
        monotonic_deadline=monotonic_deadline,
    )


async def _approve(_p: Any, _pl: Any) -> bool:
    return True


@pytest.mark.asyncio
async def test_wall_clock_moving_backwards_cannot_extend_monotonic_ttl(
    tmp_path: Path,
) -> None:
    wall_now = [1_700_000_000.0]
    mono_now = [500.0]
    mgr = ConsentManager(
        _settings(tmp_path),
        EventBus(),
        clock=lambda: wall_now[0],
        monotonic_clock=lambda: mono_now[0],
        hmac_key=b"\x11" * 32,
    )
    mgr.set_responder(_approve)
    payload = _payload("req-back-1")

    decision = await mgr.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        ttl_seconds=30.0,
    )
    assert decision.monotonic_deadline == 530.0
    assert decision.expires_at == 1_700_000_030.0

    # User/NTP moves Windows wall clock BACKWARDS by 1 hour, while monotonic advances 31s
    wall_now[0] -= 3600.0
    mono_now[0] = 531.0

    with pytest.raises(ConsentValidationError, match="expired"):
        mgr.consume(
            request_id=payload.request_id,
            fingerprint=payload.fingerprint,
            provider="groq",
            model="llama-3.3-70b-versatile",
            prompt_version=SYSTEM_PROMPT_VERSION,
        )


@pytest.mark.asyncio
async def test_wall_clock_moving_forwards_does_not_corrupt_monotonic_ttl(
    tmp_path: Path,
) -> None:
    wall_now = [1_700_000_000.0]
    mono_now = [500.0]
    mgr = ConsentManager(
        _settings(tmp_path),
        EventBus(),
        clock=lambda: wall_now[0],
        monotonic_clock=lambda: mono_now[0],
        hmac_key=b"\x22" * 32,
    )
    mgr.set_responder(_approve)
    payload = _payload("req-fwd-1")

    await mgr.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        ttl_seconds=30.0,
    )

    # Wall clock jumps forward, but monotonic time only advanced 5s (still within 30s TTL)
    wall_now[0] += 3600.0
    mono_now[0] = 505.0

    consumed = mgr.consume(
        request_id=payload.request_id,
        fingerprint=payload.fingerprint,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
    )
    assert consumed.consumed is True

    # Replay still rejected
    with pytest.raises(ConsentValidationError, match="already consumed"):
        mgr.consume(
            request_id=payload.request_id,
            fingerprint=payload.fingerprint,
            provider="groq",
            model="llama-3.3-70b-versatile",
            prompt_version=SYSTEM_PROMPT_VERSION,
        )


@pytest.mark.asyncio
async def test_concurrent_consume_with_monotonic_ttl_allows_only_one(
    tmp_path: Path,
) -> None:
    mono_now = [100.0]
    mgr = ConsentManager(
        _settings(tmp_path),
        EventBus(),
        clock=lambda: 1000.0,
        monotonic_clock=lambda: mono_now[0],
        hmac_key=b"\x33" * 32,
    )
    mgr.set_responder(_approve)
    payload = _payload("req-conc-mono")

    await mgr.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        ttl_seconds=30.0,
    )

    async def _try() -> bool:
        try:
            mgr.consume(
                request_id=payload.request_id,
                fingerprint=payload.fingerprint,
                provider="groq",
                model="llama-3.3-70b-versatile",
                prompt_version=SYSTEM_PROMPT_VERSION,
            )
            return True
        except ConsentValidationError:
            return False

    results = await asyncio.gather(*[_try() for _ in range(8)])
    assert results.count(True) == 1
    assert results.count(False) == 7


@pytest.mark.asyncio
async def test_restarted_manager_fails_closed_for_prior_process_consent(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    key = b"\x44" * 32
    mgr1 = ConsentManager(
        settings,
        EventBus(),
        clock=lambda: 1000.0,
        monotonic_clock=lambda: 200.0,
        hmac_key=key,
    )
    mgr1.set_responder(_approve)
    payload = _payload("req-restart-mono")

    decision = await mgr1.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        ttl_seconds=30.0,
    )

    # New manager simulating process restart: even with same HMAC key,
    # prior process's unconsumed decision is not valid in the new process.
    mgr2 = ConsentManager(
        settings,
        EventBus(),
        clock=lambda: 1005.0,
        monotonic_clock=lambda: 10.0,
        hmac_key=key,
    )
    # Injecting old decision into mgr2 must still fail closed (process domain mismatch)
    mgr2._decisions[payload.request_id] = decision  # noqa: SLF001
    with pytest.raises(ConsentValidationError):
        mgr2.consume(
            request_id=payload.request_id,
            fingerprint=payload.fingerprint,
            provider="groq",
            model="llama-3.3-70b-versatile",
            prompt_version=SYSTEM_PROMPT_VERSION,
        )
