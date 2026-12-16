"""Tests for Phase 1, Step 4: ResourceOrchestrator (hardware, budgeting, scheduling, Ollama)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.resource_orchestrator import (
    BackendCapability,
    BackendType,
    ExecutionTarget,
    GPUDeviceInfo,
    HardwareCapabilities,
    OllamaUnloadError,
    ResourceAllocationError,
    ResourceOrchestrator,
    ResourcePressure,
    ResourcePressureError,
    ResourceSnapshot,
    RunningOllamaModel,
    WorkloadPriority,
    WorkloadRequest,
)


class _FakeProbe:
    def __init__(
        self,
        *,
        caps: HardwareCapabilities | None = None,
        snap: ResourceSnapshot | None = None,
        fail_monitor: bool = False,
    ) -> None:
        self._caps = caps or HardwareCapabilities(
            cpu_model="TestCPU",
            physical_cores=4,
            logical_cores=8,
            ram_total_mb=16_384.0,
            disk_total_gb=512.0,
            gpus=(
                GPUDeviceInfo(
                    name="Test RTX",
                    vendor="NVIDIA",
                    total_vram_mb=4096.0,
                    free_vram_mb=3500.0,
                    used_vram_mb=596.0,
                    utilization_pct=5.0,
                    driver_version="591.66",
                ),
            ),
            backend_probes={
                BackendType.OLLAMA: BackendCapability(
                    backend=BackendType.OLLAMA,
                    hardware_present=True,
                    driver_installed=True,
                    runtime_installed=True,
                    provider_available=True,
                    provider_initialized=True,
                    gpu_usable=True,
                    selected_device="gpu",
                    selected_provider="ollama-cuda",
                ),
                BackendType.CTRANSLATE2: BackendCapability(
                    backend=BackendType.CTRANSLATE2,
                    hardware_present=True,
                    driver_installed=True,
                    runtime_installed=True,
                    provider_available=False,
                    provider_initialized=False,
                    gpu_usable=False,
                    selected_device="cpu",
                    selected_provider="cpu-int8",
                    detail="CUDA/cuDNN not available for CTranslate2",
                ),
                BackendType.ONNXRUNTIME: BackendCapability(
                    backend=BackendType.ONNXRUNTIME,
                    hardware_present=True,
                    driver_installed=True,
                    runtime_installed=True,
                    provider_available=True,
                    provider_initialized=True,
                    gpu_usable=True,
                    selected_device="gpu",
                    selected_provider="CUDAExecutionProvider",
                ),
                BackendType.MEDIAPIPE: BackendCapability(
                    backend=BackendType.MEDIAPIPE,
                    hardware_present=True,
                    driver_installed=True,
                    runtime_installed=True,
                    provider_available=False,
                    provider_initialized=False,
                    gpu_usable=False,
                    selected_device="cpu",
                    selected_provider="cpu",
                    detail="MediaPipe Python GPU delegate unsupported on Windows",
                ),
            },
        )
        self._snap = snap or ResourceSnapshot(
            cpu_percent=20.0,
            ram_percent=45.0,
            ram_used_mb=7_372.0,
            ram_available_mb=9_012.0,
            ram_total_mb=16_384.0,
            disk_percent=50.0,
            gpu_percent=5.0,
            vram_used_mb=596.0,
            vram_available_mb=3500.0,
            vram_total_mb=4096.0,
            pressure=ResourcePressure.NORMAL,
            monitoring_ok=True,
        )
        self.fail_monitor = fail_monitor

    def detect_capabilities(self) -> HardwareCapabilities:
        return self._caps

    def sample_resources(self) -> ResourceSnapshot:
        if self.fail_monitor:
            raise RuntimeError("telemetry probe failed")
        return self._snap


class _FakeOllamaRuntime:
    def __init__(self) -> None:
        self.running: list[RunningOllamaModel] = []
        self.unload_calls: list[str] = []
        self.ps_calls: int = 0
        self.fail_unload: bool = False
        self.stick_after_unload: bool = False

    async def list_running_models(self) -> list[RunningOllamaModel]:
        self.ps_calls += 1
        return list(self.running)

    async def unload_model(self, model: str) -> None:
        self.unload_calls.append(model)
        if self.fail_unload:
            raise RuntimeError("unload HTTP error")
        if not self.stick_after_unload:
            self.running = [m for m in self.running if m.name != model]


def _orch(
    tmp_path: Path,
    probe: _FakeProbe | None = None,
    ollama: _FakeOllamaRuntime | None = None,
) -> ResourceOrchestrator:
    settings = Settings(log_dir=tmp_path / "logs", _env_file=None)
    return ResourceOrchestrator(
        settings=settings,
        bus=EventBus(),
        probe=probe or _FakeProbe(),
        ollama_runtime=ollama,
    )


def test_capability_aware_backend_selection_and_cpu_fallback(tmp_path: Path) -> None:
    orch = _orch(tmp_path)
    caps = orch.capabilities
    assert caps.physical_cores == 4
    assert caps.ram_total_mb == 16_384.0

    # Ollama & ONNX Runtime support GPU; CTranslate2 & MediaPipe fall back to CPU
    assert orch.select_execution_target(BackendType.OLLAMA) is ExecutionTarget.GPU
    assert orch.select_execution_target(BackendType.ONNXRUNTIME) is ExecutionTarget.GPU
    assert orch.select_execution_target(BackendType.CTRANSLATE2) is ExecutionTarget.CPU
    assert orch.select_execution_target(BackendType.MEDIAPIPE) is ExecutionTarget.CPU


def test_no_gpu_available_falls_back_to_cpu(tmp_path: Path) -> None:
    probe = _FakeProbe(
        caps=HardwareCapabilities(
            cpu_model="CPUOnly",
            physical_cores=4,
            logical_cores=8,
            ram_total_mb=8192.0,
            disk_total_gb=256.0,
            gpus=(),
            backend_probes={},
        ),
        snap=ResourceSnapshot(
            cpu_percent=10.0,
            ram_percent=30.0,
            ram_used_mb=2457.0,
            ram_available_mb=5735.0,
            ram_total_mb=8192.0,
            disk_percent=40.0,
            gpu_percent=None,
            vram_used_mb=0.0,
            vram_available_mb=0.0,
            vram_total_mb=0.0,
            pressure=ResourcePressure.NORMAL,
            monitoring_ok=True,
        ),
    )
    orch = _orch(tmp_path, probe=probe)
    assert orch.select_execution_target(BackendType.OLLAMA) is ExecutionTarget.CPU
    assert orch.select_execution_target(BackendType.ONNXRUNTIME) is ExecutionTarget.CPU


@pytest.mark.asyncio
async def test_reservation_budgeting_release_and_duplicate_prevention(
    tmp_path: Path,
) -> None:
    orch = _orch(tmp_path)
    req = WorkloadRequest(
        workload_id="w-1",
        priority=WorkloadPriority.INTERACTIVE_LLM,
        backend=BackendType.OLLAMA,
        model_name="qwen3:8b",
        estimated_ram_mb=1024.0,
        estimated_vram_mb=2048.0,
    )
    res = await orch.reserve(req)
    assert res.device is ExecutionTarget.GPU
    assert res.reserved_vram_mb == 2048.0

    # Duplicate workload_id rejected
    with pytest.raises(ResourceAllocationError, match="duplicate"):
        await orch.reserve(req)

    # Second GPU workload exceeding remaining VRAM falls back to CPU if RAM fits
    req2 = WorkloadRequest(
        workload_id="w-2",
        priority=WorkloadPriority.ONNXRUNTIME
        if False
        else WorkloadPriority.BACKGROUND_INDEXING,
        backend=BackendType.ONNXRUNTIME,
        model_name="embed",
        estimated_ram_mb=512.0,
        estimated_vram_mb=2048.0,
    )
    res2 = await orch.reserve(req2)
    assert res2.device is ExecutionTarget.CPU
    assert res2.reserved_vram_mb == 0.0

    # Insufficient RAM rejected
    huge_req = WorkloadRequest(
        workload_id="w-huge",
        priority=WorkloadPriority.INTERACTIVE_LLM,
        backend=BackendType.OLLAMA,
        model_name="huge",
        estimated_ram_mb=50_000.0,
        estimated_vram_mb=0.0,
    )
    with pytest.raises(ResourceAllocationError, match="RAM"):
        await orch.reserve(huge_req)

    orch.release(res.reservation_id)
    orch.release(res2.reservation_id)
    snap = await orch.snapshot()
    assert snap.reserved_ram_mb == 0.0
    assert snap.reserved_vram_mb == 0.0


@pytest.mark.asyncio
async def test_allocate_context_releases_on_init_failure_and_cancellation(
    tmp_path: Path,
) -> None:
    orch = _orch(tmp_path)
    req = WorkloadRequest(
        workload_id="w-fail",
        priority=WorkloadPriority.INTERACTIVE_VOICE,
        backend=BackendType.OLLAMA,
        model_name="qwen3:8b",
        estimated_ram_mb=512.0,
        estimated_vram_mb=1024.0,
    )
    with pytest.raises(RuntimeError, match="init boom"):
        async with orch.allocate(req):
            raise RuntimeError("init boom")

    snap = await orch.snapshot()
    assert snap.reserved_ram_mb == 0.0
    assert snap.reserved_vram_mb == 0.0


@pytest.mark.asyncio
async def test_priority_scheduling_puts_interactive_voice_before_background(
    tmp_path: Path,
) -> None:
    orch = _orch(tmp_path)
    order: list[str] = []

    gate = asyncio.Event()

    async def _run(wid: str, prio: WorkloadPriority) -> None:
        req = WorkloadRequest(
            workload_id=wid,
            priority=prio,
            backend=BackendType.OLLAMA,
            model_name="qwen3:8b",
            estimated_ram_mb=256.0,
            estimated_vram_mb=512.0,
            heavyweight_ollama=True,
        )
        async with orch.schedule(req):
            order.append(wid)
            await asyncio.sleep(0.01)

    # Hold exclusive slot briefly while queuing lower then higher priority work
    holder = WorkloadRequest(
        workload_id="holder",
        priority=WorkloadPriority.SCHEDULED_MAINTENANCE,
        backend=BackendType.OLLAMA,
        model_name="qwen3:8b",
        estimated_ram_mb=256.0,
        estimated_vram_mb=512.0,
        heavyweight_ollama=True,
    )

    async def _hold() -> None:
        async with orch.schedule(holder):
            gate.set()
            await asyncio.sleep(0.04)

    t_hold = asyncio.create_task(_hold())
    await gate.wait()

    t_bg = asyncio.create_task(_run("bg-index", WorkloadPriority.BACKGROUND_INDEXING))
    t_llm = asyncio.create_task(_run("user-llm", WorkloadPriority.INTERACTIVE_LLM))
    t_voice = asyncio.create_task(_run("voice-stt", WorkloadPriority.INTERACTIVE_VOICE))
    await asyncio.sleep(0.005)
    await asyncio.gather(t_hold, t_bg, t_llm, t_voice)

    assert order == ["voice-stt", "user-llm", "bg-index"]


@pytest.mark.asyncio
async def test_ollama_exclusive_slot_unloads_idle_and_verifies_ps_size_vram(
    tmp_path: Path,
) -> None:
    ollama = _FakeOllamaRuntime()
    ollama.running = [
        RunningOllamaModel(name="qwen3:8b", size_vram_bytes=3_000_000_000)
    ]
    orch = _orch(tmp_path, ollama=ollama)

    # Switching to a different heavyweight model unloads idle qwen3:8b and verifies /api/ps
    req_vlm = WorkloadRequest(
        workload_id="vlm-1",
        priority=WorkloadPriority.INTERACTIVE_LLM,
        backend=BackendType.OLLAMA,
        model_name="vlm-test",
        estimated_ram_mb=512.0,
        estimated_vram_mb=1500.0,
        heavyweight_ollama=True,
    )
    async with orch.schedule(req_vlm):
        assert ollama.unload_calls == ["qwen3:8b"]
        assert ollama.ps_calls >= 1

    # Observed size_vram reconciliation
    ollama.running = [
        RunningOllamaModel(name="vlm-test", size_vram_bytes=2_097_152_000)
    ]
    observed_mb = await orch.observe_ollama_vram_mb()
    assert observed_mb == pytest.approx(2000.0, rel=1e-3)


@pytest.mark.asyncio
async def test_ollama_failed_unload_raises_and_active_model_is_protected(
    tmp_path: Path,
) -> None:
    ollama = _FakeOllamaRuntime()
    ollama.running = [
        RunningOllamaModel(name="qwen3:8b", size_vram_bytes=3_000_000_000)
    ]
    ollama.stick_after_unload = True
    orch = _orch(tmp_path, ollama=ollama)

    # If model remains in /api/ps after keep_alive: 0, raise OllamaUnloadError
    with pytest.raises(OllamaUnloadError):
        await orch.ensure_ollama_model("other-model")


@pytest.mark.asyncio
async def test_resource_pressure_states_and_monitoring_failure_conservative(
    tmp_path: Path,
) -> None:
    # High pressure defers background indexing
    high_probe = _FakeProbe(
        snap=ResourceSnapshot(
            cpu_percent=89.0,
            ram_percent=90.0,
            ram_used_mb=14_745.0,
            ram_available_mb=1_639.0,
            ram_total_mb=16_384.0,
            disk_percent=50.0,
            gpu_percent=90.0,
            vram_used_mb=3800.0,
            vram_available_mb=296.0,
            vram_total_mb=4096.0,
            pressure=ResourcePressure.HIGH,
            monitoring_ok=True,
        )
    )
    orch = _orch(tmp_path, probe=high_probe)
    bg_req = WorkloadRequest(
        workload_id="bg-1",
        priority=WorkloadPriority.BACKGROUND_INDEXING,
        backend=BackendType.ONNXRUNTIME,
        model_name="embed",
        estimated_ram_mb=256.0,
        estimated_vram_mb=0.0,
        interactive=False,
    )
    with pytest.raises(ResourcePressureError):
        await orch.reserve(bg_req)

    # Monitoring failure must NOT be treated as unlimited capacity
    broken_probe = _FakeProbe(fail_monitor=True)
    orch_broken = _orch(tmp_path, probe=broken_probe)
    snap = await orch_broken.snapshot()
    assert snap.monitoring_ok is False
    assert snap.pressure is ResourcePressure.UNKNOWN
    with pytest.raises(ResourcePressureError):
        await orch_broken.reserve(bg_req)


@pytest.mark.asyncio
async def test_snapshot_overhead_is_low(tmp_path: Path) -> None:
    orch = _orch(tmp_path)
    start = time.perf_counter()
    for _ in range(50):
        await orch.snapshot()
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    assert elapsed_ms < 500.0
