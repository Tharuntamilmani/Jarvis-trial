"""Tests for Phase 1 Step 4 Final Hardening: lazy probes, Ollama GPU verification, and fairness."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import time

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.resource_orchestrator import (
    BackendType,
    DefaultHardwareProbe,
    ExecutionTarget,
    GPUDeviceInfo,
    HardwareCapabilities,
    ResourceOrchestrator,
    ResourcePressure,
    ResourceSnapshot,
    RunningOllamaModel,
    WorkloadPriority,
    WorkloadRequest,
)


def test_detect_capabilities_is_fast_and_does_not_eagerly_import_ml_libs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ensure ctranslate2/onnxruntime are not imported by detect_capabilities()
    for mod in ("ctranslate2", "onnxruntime"):
        monkeypatch.delitem(sys.modules, mod, raising=False)

    probe = DefaultHardwareProbe(Settings(log_dir=tmp_path / "logs", _env_file=None))
    t0 = time.perf_counter()
    caps = probe.detect_capabilities()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 2500.0
    assert "ctranslate2" not in sys.modules
    assert "onnxruntime" not in sys.modules
    assert BackendType.OLLAMA in caps.backend_probes


@pytest.mark.asyncio
async def test_background_capability_warming_is_non_blocking(tmp_path: Path) -> None:
    probe = DefaultHardwareProbe(Settings(log_dir=tmp_path / "logs", _env_file=None))
    orch = ResourceOrchestrator(
        settings=Settings(log_dir=tmp_path / "logs", _env_file=None),
        bus=EventBus(),
        probe=probe,
    )
    task = orch.start_background_capability_warm()
    assert isinstance(task, asyncio.Task)
    caps = await task
    assert caps.physical_cores >= 1


@pytest.mark.asyncio
async def test_ollama_gpu_not_inferred_without_ps_size_vram_verification(
    tmp_path: Path,
) -> None:
    class _Runtime:
        def __init__(self, models: list[RunningOllamaModel]) -> None:
            self.models = models

        async def list_running_models(self) -> list[RunningOllamaModel]:
            return list(self.models)

        async def unload_model(self, model: str) -> None:
            self.models = [m for m in self.models if m.name != model]

    probe = DefaultHardwareProbe(Settings(log_dir=tmp_path / "logs", _env_file=None))
    orch = ResourceOrchestrator(
        settings=Settings(log_dir=tmp_path / "logs", _env_file=None),
        bus=EventBus(),
        probe=probe,
    )
    # Before runtime verification, Ollama GPU is NOT assumed usable
    assert orch.select_execution_target(BackendType.OLLAMA) is ExecutionTarget.CPU

    # If /api/ps reports size_vram == 0 (CPU-only), still CPU
    orch.attach_ollama_runtime(
        _Runtime([RunningOllamaModel(name="qwen3:8b", size_vram_bytes=0)])
    )
    await orch.observe_ollama_vram_mb()
    assert orch.select_execution_target(BackendType.OLLAMA) is ExecutionTarget.CPU

    # Once /api/ps confirms size_vram > 0, Ollama GPU is verified usable
    orch.attach_ollama_runtime(
        _Runtime([RunningOllamaModel(name="qwen3:8b", size_vram_bytes=2_000_000_000)])
    )
    await orch.observe_ollama_vram_mb()
    assert orch.select_execution_target(BackendType.OLLAMA) is ExecutionTarget.GPU


@pytest.mark.asyncio
async def test_scheduler_protects_active_work_and_prevents_starvation_via_aging(
    tmp_path: Path,
) -> None:
    class _StaticProbe:
        def detect_capabilities(self) -> HardwareCapabilities:
            return HardwareCapabilities(
                cpu_model="CPU",
                physical_cores=4,
                logical_cores=8,
                ram_total_mb=16384.0,
                disk_total_gb=256.0,
                gpus=(
                    GPUDeviceInfo("RTX", "NVIDIA", 4096.0, 3500.0, 596.0, 5.0, "591"),
                ),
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

    now = [100.0]
    orch = ResourceOrchestrator(
        settings=Settings(log_dir=tmp_path / "logs", _env_file=None),
        bus=EventBus(),
        probe=_StaticProbe(),
        clock=lambda: now[0],
        aging_interval_seconds=1.0,
    )

    events: list[str] = []
    started_bg = asyncio.Event()
    release_bg = asyncio.Event()

    async def _active_bg() -> None:
        req = WorkloadRequest(
            workload_id="active-bg",
            priority=WorkloadPriority.BACKGROUND_INDEXING,
            backend=BackendType.OLLAMA,
            model_name="qwen3:8b",
            estimated_ram_mb=128.0,
            heavyweight_ollama=True,
        )
        async with orch.schedule(req):
            events.append("active-bg-start")
            started_bg.set()
            await release_bg.wait()
            events.append("active-bg-end")

    async def _queued(wid: str, prio: WorkloadPriority) -> None:
        req = WorkloadRequest(
            workload_id=wid,
            priority=prio,
            backend=BackendType.OLLAMA,
            model_name="qwen3:8b",
            estimated_ram_mb=128.0,
            heavyweight_ollama=True,
        )
        async with orch.schedule(req):
            events.append(wid)

    t_active = asyncio.create_task(_active_bg())
    await started_bg.wait()

    # Queue a low-priority task first, let it age 5 seconds (effective priority -> 1)
    t_old_bg = asyncio.create_task(
        _queued("old-bg", WorkloadPriority.SCHEDULED_MAINTENANCE)
    )
    await asyncio.sleep(0.01)
    now[0] += 5.0

    # Now queue a fresh Priority 2 task; aged old-bg should NOT starve behind fresh P2
    t_fresh_llm = asyncio.create_task(
        _queued("fresh-llm", WorkloadPriority.INTERACTIVE_LLM)
    )
    await asyncio.sleep(0.01)

    # Release active background task (it must have completed without being killed!)
    release_bg.set()
    await asyncio.gather(t_active, t_old_bg, t_fresh_llm)

    assert events[0] == "active-bg-start"
    assert events[1] == "active-bg-end"
    assert events[2:] == ["old-bg", "fresh-llm"]


def test_ollama_provider_disables_proxy_env_for_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis.intelligence.providers.ollama_provider import OllamaProvider

    monkeypatch.setenv("http_proxy", "http://127.0.0.1:55858")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:55858")
    provider = OllamaProvider(
        Settings(
            log_dir=tmp_path / "logs",
            ollama_host="http://localhost:11434",
            _env_file=None,
        )
    )
    assert provider._client._trust_env is False  # noqa: SLF001


@pytest.mark.asyncio
async def test_ollama_error_or_empty_ps_keeps_gpu_unverified(tmp_path: Path) -> None:
    class _FailingRuntime:
        async def list_running_models(self) -> list[RunningOllamaModel]:
            raise RuntimeError("HTTP 403")

        async def unload_model(self, model: str) -> None:
            del model

    orch = ResourceOrchestrator(
        settings=Settings(log_dir=tmp_path / "logs", _env_file=None),
        bus=EventBus(),
        probe=DefaultHardwareProbe(Settings(log_dir=tmp_path / "logs", _env_file=None)),
        ollama_runtime=_FailingRuntime(),
    )
    with pytest.raises(RuntimeError, match="HTTP 403"):
        await orch.observe_ollama_vram_mb()
    assert orch.select_execution_target(BackendType.OLLAMA) is ExecutionTarget.CPU
