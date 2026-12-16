"""TDD unit, security, concurrency & benchmark tests for Phase 1 Step 5: FastPathRouter."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import time
from unittest.mock import MagicMock

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import ProviderHealthChanged
from jarvis.core.exceptions import KillSwitchActiveError
from jarvis.core.lifecycle import LifecycleManager
from jarvis.core.resource_orchestrator import OllamaModelState
from jarvis.core.service_registry import ServiceRegistry
from jarvis.intelligence.consent import ConsentManager
from jarvis.intelligence.fast_path_router import FastPathRouter
from jarvis.intelligence.providers.base import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    LLMProvider,
    ModelInfo,
    PrivacyLevel,
    ProviderCapabilities,
    ProviderHealth,
    StreamDone,
    StreamStart,
    Token,
)
from jarvis.intelligence.providers.errors import (
    ProviderUnavailable,
)
from jarvis.intelligence.providers.health import (
    ProviderHealthTracker,
    TaskCapability,
)
from jarvis.intelligence.providers.registry import ProviderRegistry
from jarvis.intelligence.router import (
    CloudConsentDeniedError,
    LLMRouter,
    RoutingError,
    StreamRouted,
)
from jarvis.security.kill_switch import KillSwitchService


class _StubProvider(LLMProvider):
    def __init__(
        self,
        pid: str,
        privacy: PrivacyLevel,
        *,
        configured: bool = True,
        fail: Exception | None = None,
        tools: bool = False,
        context_size: int = 8192,
    ) -> None:
        self.id = pid
        self._configured = configured
        self._fail = fail
        self._default_model = f"{pid}-default"
        self.calls: list[ChatRequest] = []
        self.config_checks = 0
        self.capabilities = ProviderCapabilities(
            streaming=True,
            tools=tools,
            context_size=context_size,
            privacy=privacy,
        )

    def is_configured(self) -> bool:
        self.config_checks += 1
        return self._configured

    async def health(self) -> ProviderHealth:
        return ProviderHealth(available=self._fail is None, detail="ok")

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id=self._default_model, name=self._default_model)]

    async def chat(self, request: ChatRequest) -> ChatResponse:
        self.calls.append(request)
        if self._fail is not None:
            raise self._fail
        return ChatResponse(
            content=f"from:{self.id}",
            model=request.model or self._default_model,
            provider=self.id,
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[object]:
        self.calls.append(request)
        if self._fail is not None:
            raise self._fail
        yield StreamStart(request_id=request.request_id, model=self._default_model)
        yield Token(request_id=request.request_id, seq=0, text=f"from:{self.id}")
        yield StreamDone(request_id=request.request_id, content=f"from:{self.id}")


def _build_stack(
    tmp_path,
    *,
    local_fail: Exception | None = None,
    approve_cloud: bool = True,
    resources: object | None = None,
    kill_switch: KillSwitchService | None = None,
):
    bus = EventBus()
    settings = Settings(
        log_dir=tmp_path / "logs",
        cloud_degraded_error_threshold=1,
    )
    tracker = ProviderHealthTracker(degraded_error_threshold=1)
    registry = ProviderRegistry(bus, health_tracker=tracker)
    ollama = _StubProvider("ollama", PrivacyLevel.LOCAL, fail=local_fail, tools=True)
    groq = _StubProvider("groq", PrivacyLevel.CLOUD)
    mistral = _StubProvider("mistral", PrivacyLevel.CLOUD)
    registry.register(ollama)
    registry.register(groq)
    registry.register(mistral)

    consent = ConsentManager(settings, bus)

    async def _respond(_prop, _payload) -> bool:
        return approve_cloud

    consent.set_responder(_respond)

    fast_path = FastPathRouter(
        settings=settings,
        providers=registry,
        bus=bus,
        resources=resources,
    )
    router = LLMRouter(
        settings=settings,
        providers=registry,
        bus=bus,
        consent=consent,
        kill_switch=kill_switch,
        fast_path=fast_path,
    )
    fast_path.attach_router(router)
    return (
        fast_path,
        router,
        registry,
        tracker,
        consent,
        bus,
        {
            "ollama": ollama,
            "groq": groq,
            "mistral": mistral,
        },
    )


def _req(req_id: str = "req-fp-1", text: str = "hello") -> ChatRequest:
    return ChatRequest(
        model=None,
        request_id=req_id,
        messages=[ChatMessage(role="user", content=text)],
    )


@pytest.mark.asyncio
async def test_fast_path_reuses_provider_and_caches_metadata(tmp_path) -> None:
    fast_path, _router, _reg, _tracker, _consent, _bus, provs = _build_stack(tmp_path)

    out1 = await fast_path.complete(_req("req-1"))
    out2 = await fast_path.complete(_req("req-2"))
    out3 = await fast_path.complete(_req("req-3"))

    assert out1.provider == "ollama"
    assert out2.provider == "ollama"
    assert out3.provider == "ollama"
    assert len(provs["ollama"].calls) == 3
    # Provider metadata (is_configured) was cached after warm-up rather than re-probed every call.
    assert provs["ollama"].config_checks == 1
    snap = fast_path.metrics_snapshot()
    assert snap["cache_hits"] >= 2
    assert snap["cache_misses"] >= 1


@pytest.mark.asyncio
async def test_fast_path_invalidates_on_health_change_and_config_change(
    tmp_path,
) -> None:
    fast_path, _router, registry, tracker, _consent, bus, provs = _build_stack(tmp_path)

    cands1 = fast_path.select_cloud_candidates(TaskCapability.GENERAL)
    assert cands1 == ["groq", "mistral"]
    # Second call is a cache hit
    cands2 = fast_path.select_cloud_candidates(TaskCapability.GENERAL)
    assert cands2 == ["groq", "mistral"]
    assert fast_path.metrics_snapshot()["candidate_cache_hits"] >= 1

    # Health degrades groq -> publish ProviderHealthChanged -> cache invalidates immediately
    tracker.record_failure("groq", ProviderUnavailable("503"))
    await bus.publish(
        ProviderHealthChanged(provider="groq", available=False, detail="503")
    )
    cands3 = fast_path.select_cloud_candidates(TaskCapability.GENERAL)
    assert cands3 == ["mistral", "groq"]

    # Explicit config / provider change invalidation
    provs["groq"]._configured = False
    fast_path.invalidate_provider("groq")
    meta = fast_path.get_provider_metadata("groq")
    assert meta.configured is False

    # Newly registered provider invalidates registry epoch
    gemini = _StubProvider("gemini", PrivacyLevel.CLOUD)
    registry.register(gemini)
    fast_path.invalidate()
    assert fast_path.get_provider_metadata("gemini").provider is gemini


@pytest.mark.asyncio
async def test_fast_path_respects_ttl_expiration_and_bounded_cache(tmp_path) -> None:
    now = [100.0]
    bus = EventBus()
    settings = Settings(log_dir=tmp_path / "logs")
    registry = ProviderRegistry(bus)
    ollama = _StubProvider("ollama", PrivacyLevel.LOCAL)
    registry.register(ollama)

    fp = FastPathRouter(
        settings=settings,
        providers=registry,
        bus=bus,
        clock=lambda: now[0],
        metadata_ttl_seconds=5.0,
        health_ttl_seconds=2.0,
        max_cache_entries=2,
    )

    m1 = fp.get_provider_metadata("ollama")
    assert m1.configured is True
    assert ollama.config_checks == 1

    # Within TTL -> hit
    now[0] += 1.0
    fp.get_provider_metadata("ollama")
    assert ollama.config_checks == 1

    # Past TTL -> refreshed
    now[0] += 10.0
    fp.get_provider_metadata("ollama")
    assert ollama.config_checks == 2

    # Bounded cache capacity enforced
    for i in range(5):
        p = _StubProvider(f"extra-{i}", PrivacyLevel.CLOUD)
        registry.register(p)
        fp.get_provider_metadata(f"extra-{i}")
    assert fp.cache_size <= 2


@pytest.mark.asyncio
async def test_fast_path_preserves_groq_single_use_consent_and_two_message_invariant(
    tmp_path,
) -> None:
    fast_path, _router, _reg, _tracker, _consent, _bus, provs = _build_stack(
        tmp_path, local_fail=ProviderUnavailable("ollama down"), approve_cloud=True
    )

    req = ChatRequest(
        model=None,
        request_id="req-groq-fp-1",
        messages=[
            ChatMessage(role="system", content="secret rag context should never go"),
            ChatMessage(role="assistant", content="old history should never go"),
            ChatMessage(role="user", content="what is 2+2?"),
        ],
    )
    out = await fast_path.complete(req, capability=TaskCapability.GENERAL)
    assert out.provider == "groq"
    assert len(provs["groq"].calls) == 1
    assert len(provs["groq"].calls[0].messages) == 2
    assert provs["groq"].calls[0].messages[1].content == "what is 2+2?"

    # Reusing the same request_id must be rejected (no cached consent!)
    with pytest.raises(CloudConsentDeniedError):
        await fast_path.complete(req, provider="groq")


@pytest.mark.asyncio
async def test_fast_path_denies_cloud_when_consent_rejected_or_private_capability(
    tmp_path,
) -> None:
    fast_path, _router, _reg, _tracker, _consent, _bus, provs = _build_stack(
        tmp_path, local_fail=ProviderUnavailable("down"), approve_cloud=False
    )

    with pytest.raises(CloudConsentDeniedError):
        await fast_path.complete(_req("req-deny-1"), capability=TaskCapability.GENERAL)
    assert provs["groq"].calls == []

    with pytest.raises(RoutingError):
        await fast_path.complete(
            _req("req-priv-1"), provider="groq", capability=TaskCapability.PRIVATE
        )


@pytest.mark.asyncio
async def test_fast_path_streaming_cancellation_timeout_and_kill_switch(
    tmp_path,
) -> None:
    bus = EventBus()
    settings = Settings(log_dir=tmp_path / "logs")
    ks = KillSwitchService(settings, bus, LifecycleManager(ServiceRegistry(), bus))
    fast_path, _router, _reg, _tracker, _consent, _bus, provs = _build_stack(
        tmp_path, kill_switch=ks
    )

    # Streaming preserves StreamRouted -> StreamStart -> Token -> StreamDone
    events = [ev async for ev in fast_path.stream_chat(_req("req-s-1"))]
    assert isinstance(events[0], StreamRouted)
    assert events[0].provider == "ollama"
    assert isinstance(events[1], StreamStart)
    assert isinstance(events[-1], StreamDone)

    # KillSwitch blocks fast-path routing
    await ks.trigger("test")
    with pytest.raises(KillSwitchActiveError):
        await fast_path.complete(_req("req-ks-1"))
    await ks.rearm()

    # Cancellation propagates without fallback
    async def _slow_chat(_req_arg):
        await asyncio.sleep(5)
        return ChatResponse(content="late", model="m", provider="ollama")

    provs["ollama"].chat = _slow_chat  # type: ignore[method-assign]
    task = asyncio.create_task(fast_path.complete(_req("req-cancel-1")))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_fast_path_resource_orchestrator_integration_and_concurrency(
    tmp_path,
) -> None:
    mock_resources = MagicMock()
    mock_resources.get_ollama_model_state.return_value = (
        OllamaModelState.LOADED_GPU_VERIFIED
    )
    mock_resources.is_ollama_model_loaded.return_value = True

    fast_path, _router, _reg, _tracker, _consent, _bus, _provs = _build_stack(
        tmp_path, resources=mock_resources
    )

    hint = fast_path.local_resource_hint("qwen3:8b")
    assert hint.ollama_loaded is True
    assert hint.ollama_state is OllamaModelState.LOADED_GPU_VERIFIED

    # Concurrent routing requests succeed without race or torn cache state
    results = await asyncio.gather(
        *[fast_path.complete(_req(f"req-conc-{i}")) for i in range(25)]
    )
    assert len(results) == 25
    assert all(r.provider == "ollama" for r in results)


def test_fast_path_benchmark_warm_p95_under_50ms(tmp_path) -> None:
    """Measure warm-process FastPathRouter route selection latency (target p95 < 50 ms)."""
    bus = EventBus()
    settings = Settings(log_dir=tmp_path / "logs")
    registry = ProviderRegistry(bus)
    registry.register(_StubProvider("ollama", PrivacyLevel.LOCAL))
    registry.register(_StubProvider("groq", PrivacyLevel.CLOUD))
    registry.register(_StubProvider("mistral", PrivacyLevel.CLOUD))

    fp = FastPathRouter(settings=settings, providers=registry, bus=bus)

    # Warm-up
    for _ in range(20):
        fp.resolve_local_route()
        fp.select_cloud_candidates(TaskCapability.GENERAL)

    latencies_ms: list[float] = []
    iterations = 500
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        route = fp.resolve_local_route()
        cands = fp.select_cloud_candidates(TaskCapability.GENERAL)
        t1 = time.perf_counter_ns()
        assert route is not None and route[0] == "ollama"
        assert cands == ["groq", "mistral"]
        latencies_ms.append((t1 - t0) / 1_000_000.0)

    latencies_ms.sort()
    p95 = latencies_ms[int(0.95 * len(latencies_ms)) - 1]
    assert p95 < 50.0, f"FastPathRouter warm p95 {p95:.3f} ms exceeded 50 ms target"


class _DPAPICloudProvider(_StubProvider):
    """Cloud provider backed by real DPAPI CredentialStore (zero HTTP)."""

    def __init__(self, pid: str, creds, secret_name: str) -> None:
        super().__init__(pid, PrivacyLevel.CLOUD)
        self._creds = creds
        self._secret_name = secret_name

    def is_configured(self) -> bool:
        try:
            val = self._creds.load_secret(self._secret_name)
        except Exception:
            return False
        return bool(val and val.strip())


def test_credential_revocation_replacement_dpapi_failure_and_recovery(tmp_path) -> None:
    from jarvis.security.credentials import CredentialStore

    bus = EventBus()
    settings = Settings(log_dir=tmp_path / "logs")
    creds = CredentialStore(settings)
    creds.store_secret("groq_api_key", "gsk-initial-key")

    registry = ProviderRegistry(bus)
    registry.register(_StubProvider("ollama", PrivacyLevel.LOCAL))
    registry.register(_DPAPICloudProvider("groq", creds, "groq_api_key"))

    fp = FastPathRouter(
        settings=settings,
        providers=registry,
        bus=bus,
        metadata_ttl_seconds=60.0,
        health_ttl_seconds=60.0,
    )

    # 1. Initially configured -> cached and eligible
    assert fp.get_provider_metadata("groq").configured is True
    assert fp.select_cloud_candidates(TaskCapability.GENERAL) == ["groq"]

    # 2. Credential replaced while registered -> cache invalidates immediately
    creds.store_secret("groq_api_key", "gsk-rotated-key")
    assert fp.get_provider_metadata("groq").configured is True

    # 3. Credential revoked -> must immediately become unconfigured & ineligible
    assert creds.delete_secret("groq_api_key") is True
    assert fp.get_provider_metadata("groq").configured is False
    assert fp.select_cloud_candidates(TaskCapability.GENERAL) == []

    # 4. Valid credential restored -> recovers immediately
    creds.store_secret("groq_api_key", "gsk-restored-key")
    assert fp.get_provider_metadata("groq").configured is True
    assert fp.select_cloud_candidates(TaskCapability.GENERAL) == ["groq"]

    # 5. DPAPI decryption failure after a previously successful read -> fails closed
    blob_path = creds._dir / "groq_api_key.bin"  # noqa: SLF001
    blob_path.write_bytes(b"corrupted-not-dpapi")
    fp.invalidate_provider("groq")
    assert fp.get_provider_metadata("groq").configured is False
    assert fp.select_cloud_candidates(TaskCapability.GENERAL) == []

    # Secret values must never appear in cache snapshots or metrics
    assert "gsk-restored-key" not in repr(fp.get_provider_metadata("groq"))
    assert "gsk-restored-key" not in repr(fp.metrics_snapshot())


@pytest.mark.asyncio
async def test_concurrent_credential_updates_and_candidate_selection(tmp_path) -> None:
    from jarvis.security.credentials import CredentialStore

    bus = EventBus()
    settings = Settings(log_dir=tmp_path / "logs")
    creds = CredentialStore(settings)
    creds.store_secret("groq_api_key", "gsk-conc-1")

    registry = ProviderRegistry(bus)
    registry.register(_DPAPICloudProvider("groq", creds, "groq_api_key"))
    fp = FastPathRouter(
        settings=settings,
        providers=registry,
        bus=bus,
        metadata_ttl_seconds=60.0,
        health_ttl_seconds=60.0,
    )
    assert fp.select_cloud_candidates(TaskCapability.GENERAL) == ["groq"]

    async def _reader() -> list[list[str]]:
        out: list[list[str]] = []
        for _ in range(30):
            out.append(fp.select_cloud_candidates(TaskCapability.GENERAL))
            await asyncio.sleep(0)
        return out

    async def _mutator() -> None:
        creds.delete_secret("groq_api_key")
        await asyncio.sleep(0)
        creds.store_secret("groq_api_key", "gsk-conc-2")

    r1, r2, _ = await asyncio.gather(_reader(), _reader(), _mutator())
    # Every result must be a valid state ([] or ["groq"]), never torn/corrupted.
    for item in r1 + r2:
        assert item in ([], ["groq"])
    # After mutator restored the key, final selection must see groq again.
    assert fp.select_cloud_candidates(TaskCapability.GENERAL) == ["groq"]


@pytest.mark.asyncio
async def test_snapshot_concurrency_provider_replacement_health_and_ttl(
    tmp_path,
) -> None:
    now = [100.0]
    bus = EventBus()
    settings = Settings(log_dir=tmp_path / "logs", cloud_degraded_error_threshold=1)
    tracker = ProviderHealthTracker(degraded_error_threshold=1)
    registry = ProviderRegistry(bus, health_tracker=tracker)
    p1 = _StubProvider("ollama", PrivacyLevel.LOCAL)
    groq1 = _StubProvider("groq", PrivacyLevel.CLOUD)
    mistral = _StubProvider("mistral", PrivacyLevel.CLOUD)
    registry.register(p1)
    registry.register(groq1)
    registry.register(mistral)

    fp = FastPathRouter(
        settings=settings,
        providers=registry,
        bus=bus,
        clock=lambda: now[0],
        metadata_ttl_seconds=5.0,
        health_ttl_seconds=5.0,
    )

    # Hold an older snapshot reference before replacement/expiration
    old_meta = fp.get_provider_metadata("ollama")
    assert old_meta.provider is p1

    # Replace provider in ProviderRegistry -> old snapshot stays immutable, new reads see p2
    p2 = _StubProvider("ollama", PrivacyLevel.LOCAL)
    registry.register(p2)
    assert old_meta.provider is p1
    new_meta = fp.get_provider_metadata("ollama")
    assert new_meta.provider is p2
    assert fp.resolve_local_route() == ("ollama", p2)

    # Concurrent health updates + TTL expiration + candidate selection
    async def _select_loop() -> list[list[str]]:
        res: list[list[str]] = []
        for _ in range(25):
            res.append(fp.select_cloud_candidates(TaskCapability.GENERAL))
            await asyncio.sleep(0)
        return res

    async def _mutate_health_and_time() -> None:
        tracker.record_failure("groq", ProviderUnavailable("503"))
        await asyncio.sleep(0)
        now[0] += 6.0  # force TTL expiry during concurrent reads
        await asyncio.sleep(0)
        tracker.record_success("groq", 10.0)

    s1, s2, _ = await asyncio.gather(
        _select_loop(), _select_loop(), _mutate_health_and_time()
    )
    for cands in s1 + s2:
        assert set(cands) == {"groq", "mistral"}
    assert fp.select_cloud_candidates(TaskCapability.GENERAL) == ["groq", "mistral"]
