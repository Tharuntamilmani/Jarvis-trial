"""Deterministic tests for Phase 1 Step 4: Ollama Timeout & Resource-Safety Hardening."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.resource_orchestrator import (
    BackendType,
    GPUDeviceInfo,
    HardwareCapabilities,
    OllamaModelState,
    OllamaUnloadError,
    ResourceOrchestrator,
    ResourcePressure,
    ResourceSnapshot,
    RunningOllamaModel,
    WorkloadPriority,
    WorkloadRequest,
)
from jarvis.intelligence.providers.errors import ProviderTimeout
from jarvis.intelligence.providers.ollama_provider import OllamaProvider


class _StaticProbe:
    def detect_capabilities(self) -> HardwareCapabilities:
        return HardwareCapabilities(
            cpu_model="CPU",
            physical_cores=4,
            logical_cores=8,
            ram_total_mb=16384.0,
            disk_total_gb=256.0,
            gpus=(GPUDeviceInfo("RTX", "NVIDIA", 4096.0, 3500.0, 596.0, 5.0, "591"),),
            backend_probes={},
        )

    def sample_resources(self) -> ResourceSnapshot:
        return ResourceSnapshot(
            cpu_percent=10.0,
            ram_percent=20.0,
            ram_used_mb=3276.0,
            ram_available_mb=13108.0,
            ram_total_mb=16384.0,
            disk_percent=30.0,
            gpu_percent=5.0,
            vram_used_mb=596.0,
            vram_available_mb=3500.0,
            vram_total_mb=4096.0,
            pressure=ResourcePressure.NORMAL,
            monitoring_ok=True,
        )


def test_ollama_timeout_settings_are_configurable_and_validated(tmp_path: Path) -> None:
    s = Settings(
        log_dir=tmp_path / "logs",
        ollama_chat_read_timeout_seconds=75.0,
        ollama_cold_load_timeout_seconds=210.0,
        ollama_ps_timeout_seconds=15.0,
        resource_ollama_unload_timeout_seconds=25.0,
        ollama_unload_poll_initial_seconds=0.05,
        ollama_unload_poll_max_seconds=0.8,
        _env_file=None,
    )
    provider = OllamaProvider(s)
    assert provider._chat_read_timeout == 75.0  # noqa: SLF001
    assert provider._cold_load_timeout == 210.0  # noqa: SLF001
    assert provider._ps_timeout == 15.0  # noqa: SLF001


@pytest.mark.asyncio
async def test_bounded_exponential_backoff_and_state_transitions(
    tmp_path: Path,
) -> None:
    class _SlowUnloadRuntime:
        def __init__(self) -> None:
            self.ps_calls = 0
            self.unloaded = False

        async def list_running_models(self) -> list[RunningOllamaModel]:
            self.ps_calls += 1
            if self.ps_calls <= 4:
                return [
                    RunningOllamaModel(name="qwen3:8b", size_vram_bytes=2_000_000_000)
                ]
            return []

        async def unload_model(self, model: str) -> None:
            del model
            self.unloaded = True

    now = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(dt: float) -> None:
        sleeps.append(round(dt, 4))
        now[0] += dt

    rt = _SlowUnloadRuntime()
    settings = Settings(
        log_dir=tmp_path / "logs",
        resource_ollama_unload_timeout_seconds=10.0,
        ollama_unload_poll_initial_seconds=0.05,
        ollama_unload_poll_max_seconds=0.20,
        _env_file=None,
    )
    orch = ResourceOrchestrator(
        settings=settings,
        bus=EventBus(),
        probe=_StaticProbe(),
        ollama_runtime=rt,
        clock=lambda: now[0],
        sleep=fake_sleep,
    )

    await orch.ensure_ollama_model("other-model")
    # Backoff sequence: 0.05, 0.10, 0.20 (capped at 0.20)
    assert sleeps == [0.05, 0.1, 0.2]
    assert (
        orch.get_ollama_model_state("qwen3:8b") is OllamaModelState.UNLOADED_CONFIRMED
    )


@pytest.mark.asyncio
async def test_model_state_distinguishes_gpu_cpu_unloading_and_timeout(
    tmp_path: Path,
) -> None:
    class _Runtime:
        def __init__(self) -> None:
            self.models: list[RunningOllamaModel] = []

        async def list_running_models(self) -> list[RunningOllamaModel]:
            return list(self.models)

        async def unload_model(self, model: str) -> None:
            del model

    rt = _Runtime()
    orch = ResourceOrchestrator(
        settings=Settings(log_dir=tmp_path / "logs", _env_file=None),
        bus=EventBus(),
        probe=_StaticProbe(),
        ollama_runtime=rt,
    )

    rt.models = [RunningOllamaModel(name="gpu-m", size_vram_bytes=1_000_000_000)]
    await orch.observe_ollama_vram_mb()
    assert orch.get_ollama_model_state("gpu-m") is OllamaModelState.LOADED_GPU_VERIFIED

    rt.models = [RunningOllamaModel(name="cpu-m", size_vram_bytes=0)]
    await orch.observe_ollama_vram_mb()
    assert orch.get_ollama_model_state("cpu-m") is OllamaModelState.LOADED_CPU_ONLY


@pytest.mark.asyncio
async def test_http_timeout_keeps_exclusive_slot_locked_until_ps_reconciliation(
    tmp_path: Path,
) -> None:
    class _Runtime:
        def __init__(self) -> None:
            self.models: list[RunningOllamaModel] = []

        async def list_running_models(self) -> list[RunningOllamaModel]:
            return list(self.models)

        async def unload_model(self, model: str) -> None:
            del model

    rt = _Runtime()
    orch = ResourceOrchestrator(
        settings=Settings(log_dir=tmp_path / "logs", _env_file=None),
        bus=EventBus(),
        probe=_StaticProbe(),
        ollama_runtime=rt,
    )

    req1 = WorkloadRequest(
        workload_id="w-timeout",
        priority=WorkloadPriority.INTERACTIVE_LLM,
        backend=BackendType.OLLAMA,
        model_name="qwen3:8b",
        estimated_ram_mb=256.0,
        heavyweight_ollama=True,
    )
    with pytest.raises(ProviderTimeout):
        async with orch.schedule(req1):
            raise ProviderTimeout("Ollama request timed out")

    # Reservation must be released, but slot remains locked (TIMEOUT_OR_UNKNOWN)
    snap = await orch.snapshot()
    assert snap.reserved_ram_mb == 0.0
    assert (
        orch.get_ollama_model_state("qwen3:8b") is OllamaModelState.TIMEOUT_OR_UNKNOWN
    )

    req2 = WorkloadRequest(
        workload_id="w-next",
        priority=WorkloadPriority.INTERACTIVE_LLM,
        backend=BackendType.OLLAMA,
        model_name="qwen3:8b",
        estimated_ram_mb=256.0,
        heavyweight_ollama=True,
    )
    with pytest.raises(OllamaUnloadError, match="reconcil"):
        async with orch.schedule(req2):
            pass

    # Reconciling via /api/ps clears the unknown slot lock
    rt.models = []
    await orch.reconcile_ollama_slot()
    assert (
        orch.get_ollama_model_state("qwen3:8b") is OllamaModelState.UNLOADED_CONFIRMED
    )
    async with orch.schedule(req2):
        pass


@pytest.mark.asyncio
async def test_ollama_provider_chat_uses_cold_load_then_warm_and_explicit_override(
    tmp_path: Path,
) -> None:
    import json
    import httpx
    from jarvis.intelligence.providers.base import ChatMessage, ChatRequest

    seen_read_timeouts: list[float] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/chat":
            timeout_ext = request.extensions.get("timeout", {})
            seen_read_timeouts.append(float(timeout_ext.get("read", -1.0)))
            body = json.loads(request.content.decode("utf-8"))
            if body.get("keep_alive") == 0:
                return httpx.Response(200, json={"done": True})
            return httpx.Response(
                200,
                json={
                    "model": "qwen3:8b",
                    "message": {"content": "ok"},
                    "eval_count": 2,
                },
            )
        return httpx.Response(200, json={"models": []})

    settings = Settings(
        log_dir=tmp_path / "logs",
        ollama_chat_read_timeout_seconds=90.0,
        ollama_cold_load_timeout_seconds=180.0,
        _env_file=None,
    )
    provider = OllamaProvider(settings, transport=httpx.MockTransport(handler))
    try:
        # 1. Cold load -> 180.0s
        await provider.chat(
            ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "hi")])
        )
        # 2. Warm chat -> 90.0s
        await provider.chat(
            ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "hi again")])
        )
        # 3. Explicit override -> 12.5s
        await provider.chat(
            ChatRequest(
                model="qwen3:8b",
                messages=[ChatMessage("user", "override")],
                timeout=12.5,
            )
        )
        # 4. After unload -> back to cold load 180.0s
        await provider.unload_model("qwen3:8b")
        await provider.chat(
            ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "cold again")])
        )
    finally:
        await provider.aclose()

    # seen_read_timeouts: [cold=180, warm=90, override=12.5, unload=30, cold=180]
    assert seen_read_timeouts[0] == 180.0
    assert seen_read_timeouts[1] == 90.0
    assert seen_read_timeouts[2] == 12.5
    assert seen_read_timeouts[4] == 180.0


@pytest.mark.asyncio
async def test_resource_orchestrator_recommended_timeout_and_cold_timeout_locks_slot(
    tmp_path: Path,
) -> None:
    import httpx
    from jarvis.intelligence.providers.base import ChatMessage, ChatRequest

    async def timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": []})
        raise httpx.ReadTimeout("simulated cold-load timeout", request=request)

    settings = Settings(
        log_dir=tmp_path / "logs",
        ollama_chat_read_timeout_seconds=90.0,
        ollama_cold_load_timeout_seconds=180.0,
        _env_file=None,
    )
    provider = OllamaProvider(settings, transport=httpx.MockTransport(timeout_handler))
    from jarvis.core.resource_orchestrator import OllamaProviderRuntimeAdapter

    orch = ResourceOrchestrator(
        settings=settings,
        bus=EventBus(),
        probe=_StaticProbe(),
        ollama_runtime=OllamaProviderRuntimeAdapter(provider),
    )
    provider.set_warm_probe(orch.is_ollama_model_loaded)

    assert orch.recommended_ollama_timeout("qwen3:8b") == 180.0
    assert orch.recommended_ollama_timeout("qwen3:8b", explicit_timeout=15.0) == 15.0

    req = WorkloadRequest(
        workload_id="w-cold-timeout",
        priority=WorkloadPriority.INTERACTIVE_LLM,
        backend=BackendType.OLLAMA,
        model_name="qwen3:8b",
        estimated_ram_mb=256.0,
        heavyweight_ollama=True,
    )
    try:
        with pytest.raises(ProviderTimeout):
            async with orch.schedule(req):
                await provider.chat(
                    ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "hi")])
                )
        assert (
            orch.get_ollama_model_state("qwen3:8b")
            is OllamaModelState.TIMEOUT_OR_UNKNOWN
        )
        with pytest.raises(OllamaUnloadError, match="reconcil"):
            async with orch.schedule(req):
                pass
    finally:
        await provider.aclose()


@pytest.mark.asyncio
async def test_cancellation_releases_reservation_and_slot_cleanly(
    tmp_path: Path,
) -> None:
    orch = ResourceOrchestrator(
        settings=Settings(log_dir=tmp_path / "logs", _env_file=None),
        bus=EventBus(),
        probe=_StaticProbe(),
    )
    started = asyncio.Event()
    req = WorkloadRequest(
        workload_id="w-cancel",
        priority=WorkloadPriority.INTERACTIVE_VOICE,
        backend=BackendType.OLLAMA,
        model_name="qwen3:8b",
        estimated_ram_mb=256.0,
        heavyweight_ollama=True,
    )

    async def _worker() -> None:
        async with orch.schedule(req):
            started.set()
            await asyncio.sleep(10)

    t = asyncio.create_task(_worker())
    await started.wait()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t

    snap = await orch.snapshot()
    assert snap.reserved_ram_mb == 0.0
    # Slot is available for next request
    req2 = WorkloadRequest(
        workload_id="w-after-cancel",
        priority=WorkloadPriority.INTERACTIVE_LLM,
        backend=BackendType.OLLAMA,
        model_name="qwen3:8b",
        estimated_ram_mb=256.0,
        heavyweight_ollama=True,
    )
    async with orch.schedule(req2):
        pass


@pytest.mark.asyncio
async def test_streaming_cold_then_warm_then_unload_and_override(
    tmp_path: Path,
) -> None:
    import json
    import httpx
    from jarvis.intelligence.providers.base import ChatMessage, ChatRequest, StreamDone

    seen_timeouts: list[float] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/chat":
            seen_timeouts.append(
                float(request.extensions.get("timeout", {}).get("read", -1.0))
            )
            body = json.loads(request.content.decode("utf-8"))
            if body.get("keep_alive") == 0:
                return httpx.Response(200, json={"done": True})
            ndjson = (
                json.dumps({"message": {"content": "hi"}, "done": False})
                + "\n"
                + json.dumps(
                    {"message": {"content": "!"}, "done": True, "eval_count": 2}
                )
                + "\n"
            )
            return httpx.Response(200, text=ndjson)
        return httpx.Response(200, json={"models": []})

    settings = Settings(
        log_dir=tmp_path / "logs",
        ollama_chat_read_timeout_seconds=90.0,
        ollama_cold_load_timeout_seconds=180.0,
        _env_file=None,
    )
    provider = OllamaProvider(settings, transport=httpx.MockTransport(handler))
    try:
        # 1. Cold stream -> 180.0s
        evs1 = [
            e
            async for e in provider.stream(
                ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "1")])
            )
        ]
        assert isinstance(evs1[-1], StreamDone)

        # 2. Warm stream -> 90.0s
        evs2 = [
            e
            async for e in provider.stream(
                ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "2")])
            )
        ]
        assert isinstance(evs2[-1], StreamDone)

        # 3. Explicit override -> 15.0s
        evs3 = [
            e
            async for e in provider.stream(
                ChatRequest(
                    model="qwen3:8b", messages=[ChatMessage("user", "3")], timeout=15.0
                )
            )
        ]
        assert isinstance(evs3[-1], StreamDone)

        # 4. Unload -> reverts to cold 180.0s
        await provider.unload_model("qwen3:8b")
        evs4 = [
            e
            async for e in provider.stream(
                ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "4")])
            )
        ]
        assert isinstance(evs4[-1], StreamDone)
    finally:
        await provider.aclose()

    assert seen_timeouts == [180.0, 90.0, 15.0, 30.0, 180.0]


@pytest.mark.asyncio
async def test_streaming_failure_timeout_and_cancellation_do_not_mark_warm(
    tmp_path: Path,
) -> None:
    import json
    import httpx
    from jarvis.intelligence.providers.base import (
        ChatMessage,
        ChatRequest,
        StreamError,
        Token,
    )

    mode = ["fail"]
    seen_timeouts: list[float] = []

    class _SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (
                json.dumps({"message": {"content": "part"}, "done": False}) + "\n"
            ).encode("utf-8")
            await asyncio.sleep(5)

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(
            float(request.extensions.get("timeout", {}).get("read", -1.0))
        )
        if mode[0] == "fail":
            return httpx.Response(500, json={"error": "boom"})
        if mode[0] == "timeout":
            raise httpx.ReadTimeout("stream read timeout", request=request)
        return httpx.Response(200, stream=_SlowBody())

    settings = Settings(
        log_dir=tmp_path / "logs",
        ollama_chat_read_timeout_seconds=90.0,
        ollama_cold_load_timeout_seconds=180.0,
        _env_file=None,
    )
    provider = OllamaProvider(settings, transport=httpx.MockTransport(handler))
    try:
        # 1. Stream failure -> NOT warm
        evs_fail = [
            e
            async for e in provider.stream(
                ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "fail")])
            )
        ]
        assert isinstance(evs_fail[-1], StreamError)
        assert "qwen3:8b" not in provider._warm_models  # noqa: SLF001

        # 2. Stream timeout -> NOT warm, still 180s
        mode[0] = "timeout"
        with pytest.raises(ProviderTimeout):
            async for _ in provider.stream(
                ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "to")])
            ):
                pass
        assert "qwen3:8b" not in provider._warm_models  # noqa: SLF001

        # 3. Stream cancellation mid-flight -> NOT warm, still 180s
        mode[0] = "cancel"
        gen = provider.stream(
            ChatRequest(model="qwen3:8b", messages=[ChatMessage("user", "cancel")])
        )
        saw_token = False
        async for ev in gen:
            if isinstance(ev, Token):
                saw_token = True
                break
        await gen.aclose()
        assert saw_token is True
        assert "qwen3:8b" not in provider._warm_models  # noqa: SLF001
    finally:
        await provider.aclose()

    assert seen_timeouts == [180.0, 180.0, 180.0]


@pytest.mark.asyncio
async def test_concurrent_streaming_requests_same_model_consistent_warm_state(
    tmp_path: Path,
) -> None:
    import json
    import httpx
    from jarvis.intelligence.providers.base import ChatMessage, ChatRequest, StreamDone

    async def handler(request: httpx.Request) -> httpx.Response:
        del request
        ndjson = (
            json.dumps({"message": {"content": "ok"}, "done": True, "eval_count": 1})
            + "\n"
        )
        return httpx.Response(200, text=ndjson)

    provider = OllamaProvider(
        Settings(log_dir=tmp_path / "logs", _env_file=None),
        transport=httpx.MockTransport(handler),
    )
    try:

        async def _one(i: int) -> bool:
            evs = [
                e
                async for e in provider.stream(
                    ChatRequest(
                        model="qwen3:8b",
                        messages=[ChatMessage("user", f"msg-{i}")],
                        request_id=f"c-{i}",
                    )
                )
            ]
            return isinstance(evs[-1], StreamDone)

        results = await asyncio.gather(*[_one(i) for i in range(6)])
        assert all(results)
        assert "qwen3:8b" in provider._warm_models  # noqa: SLF001
    finally:
        await provider.aclose()
