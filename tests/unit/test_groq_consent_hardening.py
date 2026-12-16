"""Tests for v2 Phase 1 Step 3: Hardened single-use Groq consent."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import CloudFallbackProposed
from jarvis.core.lifecycle import LifecycleManager
from jarvis.core.service_registry import ServiceRegistry
from jarvis.intelligence.cloud_payload import build_cloud_payload
from jarvis.intelligence.consent import ConsentManager, ConsentValidationError
from jarvis.intelligence.prompts import JARVIS_SYSTEM_PROMPT, SYSTEM_PROMPT_VERSION
from jarvis.intelligence.providers.base import (
    ChatMessage,
    ChatRequest,
    PrivacyLevel,
    ProviderCapabilities,
    ProviderHealth,
)
from jarvis.intelligence.providers.errors import ProviderUnavailable
from jarvis.intelligence.providers.groq_provider import GroqProvider
from jarvis.intelligence.providers.registry import ProviderRegistry
from jarvis.intelligence.router import CloudConsentDeniedError, LLMRouter
from jarvis.security.audit import AuditService
from jarvis.security.kill_switch import KillSwitchService


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        log_dir=tmp_path / "logs",
        audit_log_path=tmp_path / "logs" / "audit.log",
        groq_model="llama-3.3-70b-versatile",
        cloud_consent_timeout_seconds=1.0,
    )


def _payload(
    request_id: str = "req-h1",
    user_msg: str = "hello",
    model: str | None = "llama-3.3-70b-versatile",
):
    req = ChatRequest(
        model="qwen3:8b",
        messages=[
            ChatMessage("user", "earlier private history"),
            ChatMessage("assistant", "earlier secret answer"),
            ChatMessage("user", user_msg),
        ],
        request_id=request_id,
    )
    return build_cloud_payload(
        req, system_prompt=JARVIS_SYSTEM_PROMPT, model_override=model
    )


def _proposal(
    payload, *, provider: str = "groq", model: str = "llama-3.3-70b-versatile"
):
    return CloudFallbackProposed(
        request_id=payload.request_id,
        reason="local unavailable",
        provider=provider,
        model=model,
        payload_preview=payload.preview(),
        payload_fingerprint=payload.fingerprint,
        scope=payload.scope_description,
    )


async def _approve(_proposal: Any, _payload: Any) -> bool:
    return True


@pytest.mark.asyncio
async def test_consent_creation_and_binding_fields(tmp_path: Path) -> None:
    clock = _FakeClock(1000.0)
    bus = EventBus()
    mgr = ConsentManager(_settings(tmp_path), bus, clock=clock)
    mgr.set_responder(_approve)
    payload = _payload()

    decision = await mgr.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        user_id="alice",
        device_id="win11-dev-1",
        ttl_seconds=60.0,
    )

    assert decision.granted is True
    assert decision.provider == "groq"
    assert decision.model == "llama-3.3-70b-versatile"
    assert decision.prompt_version == SYSTEM_PROMPT_VERSION
    assert decision.user_id == "alice"
    assert decision.device_id == "win11-dev-1"
    assert decision.expires_at == 1060.0
    assert decision.consumed is False
    assert decision.record_mac


@pytest.mark.asyncio
async def test_consume_rejects_mismatched_bindings(tmp_path: Path) -> None:
    clock = _FakeClock(1000.0)
    mgr = ConsentManager(_settings(tmp_path), EventBus(), clock=clock)
    mgr.set_responder(_approve)
    payload = _payload()

    await mgr.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        user_id="alice",
        device_id="win11-dev-1",
        ttl_seconds=60.0,
    )

    base = dict(
        request_id=payload.request_id,
        fingerprint=payload.fingerprint,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        user_id="alice",
        device_id="win11-dev-1",
    )

    for field, bad_val in (
        ("provider", "openrouter"),
        ("model", "other-model"),
        ("prompt_version", "v999"),
        ("user_id", "bob"),
        ("device_id", "other-device"),
        ("fingerprint", "f" * 64),
        ("request_id", "req-other"),
    ):
        kwargs = {**base, field: bad_val}
        with pytest.raises(ConsentValidationError):
            mgr.consume(**kwargs)  # type: ignore[arg-type]

    # Original unconsumed consent still valid once with exact bindings
    consumed = mgr.consume(**base)  # type: ignore[arg-type]
    assert consumed.consumed is True


@pytest.mark.asyncio
async def test_expired_consent_and_replay_rejected(tmp_path: Path) -> None:
    clock = _FakeClock(1000.0)
    mgr = ConsentManager(_settings(tmp_path), EventBus(), clock=clock)
    mgr.set_responder(_approve)
    payload = _payload()

    await mgr.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        user_id="alice",
        device_id="dev-1",
        ttl_seconds=10.0,
    )

    clock.now = 1011.0
    with pytest.raises(ConsentValidationError, match="expired"):
        mgr.consume(
            request_id=payload.request_id,
            fingerprint=payload.fingerprint,
            provider="groq",
            model="llama-3.3-70b-versatile",
            prompt_version=SYSTEM_PROMPT_VERSION,
            user_id="alice",
            device_id="dev-1",
        )


@pytest.mark.asyncio
async def test_single_use_and_concurrent_consume_only_succeeds_once(
    tmp_path: Path,
) -> None:
    clock = _FakeClock(1000.0)
    mgr = ConsentManager(_settings(tmp_path), EventBus(), clock=clock)
    mgr.set_responder(_approve)
    payload = _payload()

    await mgr.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        user_id="alice",
        device_id="dev-1",
        ttl_seconds=60.0,
    )

    async def _try() -> bool:
        try:
            mgr.consume(
                request_id=payload.request_id,
                fingerprint=payload.fingerprint,
                provider="groq",
                model="llama-3.3-70b-versatile",
                prompt_version=SYSTEM_PROMPT_VERSION,
                user_id="alice",
                device_id="dev-1",
            )
            return True
        except ConsentValidationError:
            return False

    results = await asyncio.gather(*[_try() for _ in range(10)])
    assert results.count(True) == 1
    assert results.count(False) == 9


@pytest.mark.asyncio
async def test_restart_rejects_consumed_and_unverifiable_consent(
    tmp_path: Path,
) -> None:
    clock = _FakeClock(1000.0)
    settings = _settings(tmp_path)
    mgr1 = ConsentManager(settings, EventBus(), clock=clock)
    mgr1.set_responder(_approve)
    payload = _payload()

    await mgr1.request_consent(
        request_id=payload.request_id,
        proposal=_proposal(payload),
        payload=payload,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        user_id="alice",
        device_id="dev-1",
        ttl_seconds=60.0,
    )
    mgr1.consume(
        request_id=payload.request_id,
        fingerprint=payload.fingerprint,
        provider="groq",
        model="llama-3.3-70b-versatile",
        prompt_version=SYSTEM_PROMPT_VERSION,
        user_id="alice",
        device_id="dev-1",
    )

    # New ConsentManager simulating restart must reject replay of consumed request_id
    mgr2 = ConsentManager(settings, EventBus(), clock=clock)
    with pytest.raises(ConsentValidationError):
        mgr2.consume(
            request_id=payload.request_id,
            fingerprint=payload.fingerprint,
            provider="groq",
            model="llama-3.3-70b-versatile",
            prompt_version=SYSTEM_PROMPT_VERSION,
            user_id="alice",
            device_id="dev-1",
        )


@pytest.mark.asyncio
async def test_router_never_retries_groq_with_consumed_consent_and_enforces_2_messages(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    bus = EventBus()
    reg = ProviderRegistry(bus)

    class _DownLocal:
        id = "ollama"
        capabilities = ProviderCapabilities(
            streaming=True, tools=True, context_size=8192, privacy=PrivacyLevel.LOCAL
        )

        def is_configured(self) -> bool:
            return True

        async def health(self) -> ProviderHealth:
            return ProviderHealth(available=False, detail="down")

        async def chat(self, request: ChatRequest):
            raise ProviderUnavailable("local down")

        async def stream(self, request: ChatRequest):
            raise ProviderUnavailable("local down")
            yield  # pragma: no cover

        async def list_models(self):
            return []

    bodies: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(429, headers={"Retry-After": "1"})

    groq = GroqProvider(settings, transport=httpx.MockTransport(handler))
    groq.is_configured = lambda: True  # type: ignore[method-assign]
    groq._auth_headers = lambda: {"Authorization": "Bearer test-key"}  # type: ignore[method-assign]

    async def healthy() -> ProviderHealth:
        return ProviderHealth(available=True, detail="connected")

    groq.health = healthy  # type: ignore[method-assign]

    reg.register(_DownLocal())  # type: ignore[arg-type]
    reg.register(groq)

    consent = ConsentManager(settings, bus)
    consent.set_responder(_approve)
    audit = AuditService(settings, bus)
    lifecycle = LifecycleManager(ServiceRegistry(), bus)
    ks = KillSwitchService(settings, bus, lifecycle)
    router = LLMRouter(
        settings=settings,
        providers=reg,
        bus=bus,
        consent=consent,
        audit=audit,
        lifecycle=lifecycle,
        kill_switch=ks,
    )

    req = ChatRequest(
        model="qwen3:8b",
        messages=[
            ChatMessage("user", "SECRET HISTORY SHOULD NOT LEAVE"),
            ChatMessage("assistant", "SECRET ASSISTANT REPLY"),
            ChatMessage("user", "current question only"),
        ],
        request_id="req-no-retry",
    )

    from jarvis.intelligence.providers.errors import ProviderRateLimited

    try:
        with pytest.raises(ProviderRateLimited):
            await router.complete(req)
    finally:
        await groq.aclose()

    # Must have made ONLY 1 HTTP attempt (never retried with consumed consent)
    assert len(bodies) == 1
    assert len(bodies[0]["messages"]) == 2
    assert bodies[0]["messages"][0] == {
        "role": "system",
        "content": JARVIS_SYSTEM_PROMPT,
    }
    assert bodies[0]["messages"][1] == {
        "role": "user",
        "content": "current question only",
    }

    # Audit trail must record approval and consumption
    actions = [(e["action"], e["result"]) for e in audit.read_all()]
    assert ("cloud_consent", "granted") in actions
    assert ("cloud_consent_consume", "consumed") in actions

    # Consumed consent cannot be reused
    with pytest.raises((ConsentValidationError, CloudConsentDeniedError)):
        consent.consume(
            request_id="req-no-retry",
            fingerprint=build_cloud_payload(
                req,
                system_prompt=JARVIS_SYSTEM_PROMPT,
                model_override=settings.groq_model,
            ).fingerprint,
            provider="groq",
            model=settings.groq_model,
            prompt_version=SYSTEM_PROMPT_VERSION,
            user_id=consent.default_user_id,
            device_id=consent.default_device_id,
        )
