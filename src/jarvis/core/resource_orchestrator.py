"""Capability-aware hardware detection, VRAM/RAM budgeting & workload scheduler (v2 Phase 1 Step 4, zero PySide6)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from enum import IntEnum, StrEnum
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
import time
from typing import Any, Protocol
import uuid

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.exceptions import JarvisError
from jarvis.monitoring.logging import get_logger
from jarvis.tools.telemetry import TelemetryCollector

log = get_logger(__name__)


class ResourceAllocationError(JarvisError):
    """Raised when resource reservation fails (insufficient RAM/VRAM or duplicate)."""


class ResourcePressureError(ResourceAllocationError):
    """Raised when workload is deferred or rejected due to resource pressure."""


class OllamaUnloadError(JarvisError):
    """Raised when unloading an Ollama model cannot be verified via /api/ps."""


class OllamaModelState(StrEnum):
    """Explicit runtime lifecycle states for Ollama models."""

    LOADED_GPU_VERIFIED = "loaded_gpu_verified"
    LOADED_CPU_ONLY = "loaded_cpu_only"
    UNLOADING = "unloading"
    UNLOADED_CONFIRMED = "unloaded_confirmed"
    TIMEOUT_OR_UNKNOWN = "timeout_or_unknown"


class WorkloadPriority(IntEnum):
    """Approved 5-tier end-to-end scheduling priority (lower number = higher priority)."""

    INTERACTIVE_VOICE = 1
    INTERACTIVE_LLM = 2
    REALTIME_TRANSCRIPTION = 3
    BACKGROUND_INDEXING = 4
    SCHEDULED_MAINTENANCE = 5


class ResourcePressure(StrEnum):
    NORMAL = "normal"
    ELEVATED = "elevated"
    HIGH = "high"
    CRITICAL = "critical"
    UNKNOWN = "unknown"


class BackendType(StrEnum):
    OLLAMA = "ollama"
    CTRANSLATE2 = "ctranslate2"
    ONNXRUNTIME = "onnxruntime"
    MEDIAPIPE = "mediapipe"
    GENERIC = "generic"


class ExecutionTarget(StrEnum):
    GPU = "gpu"
    CPU = "cpu"
    DIRECTML = "directml"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class GPUDeviceInfo:
    name: str
    vendor: str
    total_vram_mb: float
    free_vram_mb: float
    used_vram_mb: float
    utilization_pct: float | None = None
    driver_version: str = ""


@dataclass(frozen=True)
class BackendCapability:
    backend: BackendType
    hardware_present: bool
    driver_installed: bool
    runtime_installed: bool
    provider_available: bool
    provider_initialized: bool
    gpu_usable: bool
    selected_device: str
    selected_provider: str
    detail: str = ""


@dataclass(frozen=True)
class HardwareCapabilities:
    cpu_model: str
    physical_cores: int
    logical_cores: int
    ram_total_mb: float
    disk_total_gb: float
    gpus: tuple[GPUDeviceInfo, ...] = ()
    backend_probes: dict[BackendType, BackendCapability] = field(default_factory=dict)


@dataclass(frozen=True)
class ResourceSnapshot:
    cpu_percent: float
    ram_percent: float
    ram_used_mb: float
    ram_available_mb: float
    ram_total_mb: float
    disk_percent: float
    gpu_percent: float | None
    vram_used_mb: float
    vram_available_mb: float
    vram_total_mb: float
    reserved_ram_mb: float = 0.0
    reserved_vram_mb: float = 0.0
    active_workloads: int = 0
    pressure: ResourcePressure = ResourcePressure.NORMAL
    monitoring_ok: bool = True
    sampled_at: float = 0.0


@dataclass(frozen=True)
class RunningOllamaModel:
    name: str
    size_vram_bytes: int = 0


@dataclass(frozen=True)
class WorkloadRequest:
    workload_id: str
    priority: WorkloadPriority
    backend: BackendType
    model_name: str
    estimated_ram_mb: float
    estimated_vram_mb: float = 0.0
    prefer_gpu: bool = True
    require_gpu: bool = False
    heavyweight_ollama: bool = False
    interactive: bool = True


@dataclass
class ResourceReservation:
    reservation_id: str
    workload_id: str
    priority: WorkloadPriority
    backend: BackendType
    model_name: str
    device: ExecutionTarget
    execution_provider: str
    reserved_ram_mb: float
    reserved_vram_mb: float
    heavyweight_ollama: bool
    created_at: float
    released: bool = False


class HardwareProbe(Protocol):
    def detect_capabilities(self) -> HardwareCapabilities: ...

    def sample_resources(self) -> ResourceSnapshot: ...


class OllamaRuntime(Protocol):
    async def list_running_models(self) -> list[RunningOllamaModel]: ...

    async def unload_model(self, model: str) -> None: ...


class OllamaProviderRuntimeAdapter:
    """Adapts ``OllamaProvider`` to ``OllamaRuntime`` protocol."""

    def __init__(self, provider: Any) -> None:
        self._provider = provider

    async def list_running_models(self) -> list[RunningOllamaModel]:
        rows = await self._provider.list_running_models()
        return [
            RunningOllamaModel(
                name=str(row.get("name", "")),
                size_vram_bytes=int(row.get("size_vram", 0) or 0),
            )
            for row in rows
        ]

    async def unload_model(self, model: str) -> None:
        await self._provider.unload_model(model)


def _probe_nvidia_gpus() -> tuple[GPUDeviceInfo, ...]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return ()
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,memory.total,memory.free,memory.used,utilization.gpu,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            shell=False,
            check=False,
        )
    except Exception:  # noqa: BLE001
        return ()
    if proc.returncode != 0 or not proc.stdout.strip():
        return ()
    gpus: list[GPUDeviceInfo] = []
    for line in proc.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        try:
            gpus.append(
                GPUDeviceInfo(
                    name=parts[0],
                    vendor="NVIDIA",
                    total_vram_mb=float(parts[1]),
                    free_vram_mb=float(parts[2]),
                    used_vram_mb=float(parts[3]),
                    utilization_pct=float(parts[4]) if parts[4] else None,
                    driver_version=parts[5],
                )
            )
        except ValueError:
            continue
    return tuple(gpus)


def _probe_ollama_capability(gpus: tuple[GPUDeviceInfo, ...]) -> BackendCapability:
    hw = len(gpus) > 0
    drv = any(bool(g.driver_version) for g in gpus)
    ollama_exe = shutil.which("ollama") is not None
    candidate = hw and drv
    return BackendCapability(
        backend=BackendType.OLLAMA,
        hardware_present=hw,
        driver_installed=drv,
        runtime_installed=ollama_exe,
        provider_available=candidate,
        provider_initialized=False,
        gpu_usable=False,
        selected_device="cpu",
        selected_provider="ollama-cpu",
        detail=(
            "unverified: awaiting Ollama /api/ps size_vram confirmation"
            if candidate
            else "Ollama CPU fallback"
        ),
    )


def _probe_ctranslate2_capability(
    gpus: tuple[GPUDeviceInfo, ...], *, eager_import: bool = False
) -> BackendCapability:
    hw = len(gpus) > 0
    drv = any(bool(g.driver_version) for g in gpus)
    spec = importlib.util.find_spec("ctranslate2")
    if spec is None:
        return BackendCapability(
            backend=BackendType.CTRANSLATE2,
            hardware_present=hw,
            driver_installed=drv,
            runtime_installed=False,
            provider_available=False,
            provider_initialized=False,
            gpu_usable=False,
            selected_device="cpu",
            selected_provider="cpu-int8",
            detail="ctranslate2 not installed",
        )
    if not eager_import:
        return BackendCapability(
            backend=BackendType.CTRANSLATE2,
            hardware_present=hw,
            driver_installed=drv,
            runtime_installed=True,
            provider_available=False,
            provider_initialized=False,
            gpu_usable=False,
            selected_device="cpu",
            selected_provider="int8",
            detail="lazy: ctranslate2 installed (not yet probed)",
        )
    try:
        import ctranslate2  # type: ignore[import-not-found]

        cuda_count = int(ctranslate2.get_cuda_device_count())
        gpu_ok = hw and drv and cuda_count > 0
        return BackendCapability(
            backend=BackendType.CTRANSLATE2,
            hardware_present=hw,
            driver_installed=drv,
            runtime_installed=True,
            provider_available=gpu_ok,
            provider_initialized=gpu_ok,
            gpu_usable=gpu_ok,
            selected_device="cuda" if gpu_ok else "cpu",
            selected_provider="float16" if gpu_ok else "int8",
            detail=f"cuda_devices={cuda_count}",
        )
    except Exception as exc:  # noqa: BLE001
        return BackendCapability(
            backend=BackendType.CTRANSLATE2,
            hardware_present=hw,
            driver_installed=drv,
            runtime_installed=True,
            provider_available=False,
            provider_initialized=False,
            gpu_usable=False,
            selected_device="cpu",
            selected_provider="int8",
            detail=f"CTranslate2 CUDA unavailable ({type(exc).__name__})",
        )


def _probe_onnxruntime_capability(
    gpus: tuple[GPUDeviceInfo, ...], *, eager_import: bool = False
) -> BackendCapability:
    hw = len(gpus) > 0
    drv = any(bool(g.driver_version) for g in gpus)
    if importlib.util.find_spec("onnxruntime") is None:
        return BackendCapability(
            backend=BackendType.ONNXRUNTIME,
            hardware_present=hw,
            driver_installed=drv,
            runtime_installed=False,
            provider_available=False,
            provider_initialized=False,
            gpu_usable=False,
            selected_device="cpu",
            selected_provider="CPUExecutionProvider",
            detail="onnxruntime not installed",
        )
    if not eager_import:
        return BackendCapability(
            backend=BackendType.ONNXRUNTIME,
            hardware_present=hw,
            driver_installed=drv,
            runtime_installed=True,
            provider_available=False,
            provider_initialized=False,
            gpu_usable=False,
            selected_device="cpu",
            selected_provider="CPUExecutionProvider",
            detail="lazy: onnxruntime installed (not yet probed)",
        )
    try:
        import onnxruntime as ort  # type: ignore[import-not-found]

        providers = list(ort.get_available_providers())
        if "CUDAExecutionProvider" in providers and hw and drv:
            return BackendCapability(
                backend=BackendType.ONNXRUNTIME,
                hardware_present=hw,
                driver_installed=drv,
                runtime_installed=True,
                provider_available=True,
                provider_initialized=True,
                gpu_usable=True,
                selected_device="gpu",
                selected_provider="CUDAExecutionProvider",
                detail=f"providers={providers}",
            )
        if "DmlExecutionProvider" in providers:
            return BackendCapability(
                backend=BackendType.ONNXRUNTIME,
                hardware_present=hw,
                driver_installed=drv,
                runtime_installed=True,
                provider_available=True,
                provider_initialized=True,
                gpu_usable=True,
                selected_device="directml",
                selected_provider="DmlExecutionProvider",
                detail=f"providers={providers}",
            )
        return BackendCapability(
            backend=BackendType.ONNXRUNTIME,
            hardware_present=hw,
            driver_installed=drv,
            runtime_installed=True,
            provider_available=False,
            provider_initialized=True,
            gpu_usable=False,
            selected_device="cpu",
            selected_provider="CPUExecutionProvider",
            detail=f"providers={providers}",
        )
    except Exception as exc:  # noqa: BLE001
        return BackendCapability(
            backend=BackendType.ONNXRUNTIME,
            hardware_present=hw,
            driver_installed=drv,
            runtime_installed=True,
            provider_available=False,
            provider_initialized=False,
            gpu_usable=False,
            selected_device="cpu",
            selected_provider="CPUExecutionProvider",
            detail=f"onnxruntime probe error ({type(exc).__name__})",
        )


def _probe_mediapipe_capability(gpus: tuple[GPUDeviceInfo, ...]) -> BackendCapability:
    hw = len(gpus) > 0
    drv = any(bool(g.driver_version) for g in gpus)
    installed = importlib.util.find_spec("mediapipe") is not None
    # MediaPipe Python GPU delegate is documented as Ubuntu-only; use CPU on Windows.
    return BackendCapability(
        backend=BackendType.MEDIAPIPE,
        hardware_present=hw,
        driver_installed=drv,
        runtime_installed=installed,
        provider_available=False,
        provider_initialized=installed,
        gpu_usable=False,
        selected_device="cpu",
        selected_provider="cpu",
        detail="MediaPipe Python GPU delegate unsupported on Windows"
        if sys.platform == "win32"
        else "CPU default",
    )


class DefaultHardwareProbe:
    """Non-blocking, capability-aware local hardware & runtime probe."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._telemetry = TelemetryCollector(
            min_interval_seconds=getattr(
                settings, "resource_monitor_min_interval_seconds", 1.0
            )
        )

    def detect_capabilities(self) -> HardwareCapabilities:
        physical = os.cpu_count() or 1
        logical = physical
        ram_total_mb = 0.0
        try:
            import psutil  # type: ignore[import-not-found]

            physical = int(psutil.cpu_count(logical=False) or physical)
            logical = int(psutil.cpu_count(logical=True) or logical)
            ram_total_mb = round(float(psutil.virtual_memory().total) / 1_048_576.0, 1)
        except Exception:  # noqa: BLE001
            snap = self._telemetry.sample()
            ram_total_mb = snap.ram_total_mb

        disk = shutil.disk_usage(".")
        disk_total_gb = round(disk.total / (1024**3), 1)
        gpus = _probe_nvidia_gpus()
        probes = {
            BackendType.OLLAMA: _probe_ollama_capability(gpus),
            BackendType.CTRANSLATE2: _probe_ctranslate2_capability(
                gpus, eager_import=False
            ),
            BackendType.ONNXRUNTIME: _probe_onnxruntime_capability(
                gpus, eager_import=False
            ),
            BackendType.MEDIAPIPE: _probe_mediapipe_capability(gpus),
        }
        return HardwareCapabilities(
            cpu_model=platform.processor() or "unknown",
            physical_cores=physical,
            logical_cores=logical,
            ram_total_mb=ram_total_mb,
            disk_total_gb=disk_total_gb,
            gpus=gpus,
            backend_probes=probes,
        )

    def probe_backend(
        self, backend: BackendType, gpus: tuple[GPUDeviceInfo, ...] | None = None
    ) -> BackendCapability:
        gpu_list = _probe_nvidia_gpus() if gpus is None else gpus
        if backend is BackendType.CTRANSLATE2:
            return _probe_ctranslate2_capability(gpu_list, eager_import=True)
        if backend is BackendType.ONNXRUNTIME:
            return _probe_onnxruntime_capability(gpu_list, eager_import=True)
        if backend is BackendType.MEDIAPIPE:
            return _probe_mediapipe_capability(gpu_list)
        return _probe_ollama_capability(gpu_list)

    def sample_resources(self) -> ResourceSnapshot:
        snap = self._telemetry.sample()
        gpus = _probe_nvidia_gpus()
        vram_total = sum(g.total_vram_mb for g in gpus)
        vram_free = sum(g.free_vram_mb for g in gpus)
        vram_used = sum(g.used_vram_mb for g in gpus)
        gpu_pct = gpus[0].utilization_pct if gpus else None
        ram_avail = max(0.0, snap.ram_total_mb - snap.ram_used_mb)
        pressure = self._classify_pressure(snap.ram_percent, vram_total, vram_used)
        return ResourceSnapshot(
            cpu_percent=snap.cpu_percent,
            ram_percent=snap.ram_percent,
            ram_used_mb=snap.ram_used_mb,
            ram_available_mb=round(ram_avail, 1),
            ram_total_mb=snap.ram_total_mb,
            disk_percent=snap.disk_percent,
            gpu_percent=gpu_pct,
            vram_used_mb=round(vram_used, 1),
            vram_available_mb=round(vram_free, 1),
            vram_total_mb=round(vram_total, 1),
            pressure=pressure,
            monitoring_ok=True,
            sampled_at=time.monotonic(),
        )

    def _classify_pressure(
        self, ram_pct: float, vram_total: float, vram_used: float
    ) -> ResourcePressure:
        vram_pct = (vram_used / vram_total * 100.0) if vram_total > 0 else 0.0
        peak = max(ram_pct, vram_pct)
        crit = getattr(self._settings, "resource_critical_pressure_pct", 95.0)
        high = getattr(self._settings, "resource_high_pressure_pct", 88.0)
        elev = getattr(self._settings, "resource_elevated_pressure_pct", 75.0)
        if peak >= crit:
            return ResourcePressure.CRITICAL
        if peak >= high:
            return ResourcePressure.HIGH
        if peak >= elev:
            return ResourcePressure.ELEVATED
        return ResourcePressure.NORMAL


class ResourceOrchestrator:
    """Hardware-aware resource detection, budgeting, scheduling & Ollama GPU coordination."""

    def __init__(
        self,
        *,
        settings: Settings,
        bus: EventBus,
        probe: HardwareProbe | None = None,
        ollama_runtime: OllamaRuntime | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        aging_interval_seconds: float = 5.0,
    ) -> None:
        self._settings = settings
        self._bus = bus
        self._probe = probe or DefaultHardwareProbe(settings)
        self._ollama = ollama_runtime
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._aging_interval = max(0.01, float(aging_interval_seconds))
        self._capabilities: HardwareCapabilities | None = None

        self._reservations: dict[str, ResourceReservation] = {}
        self._workload_to_res: dict[str, str] = {}
        self._active_ollama_counts: dict[str, int] = {}
        self._loaded_ollama_models: set[str] = set()
        self._ollama_model_states: dict[str, OllamaModelState] = {}
        self._observed_ollama_vram_mb: float = 0.0

        self._heavy_slot_busy = False
        self._heavy_slot_unknown = False
        self._waiters: list[tuple[int, int, float, asyncio.Future[None]]] = []
        self._waiter_seq = 0
        self._lock = asyncio.Lock()
        self._warm_task: asyncio.Task[HardwareCapabilities] | None = None

    def get_ollama_model_state(self, model_name: str) -> OllamaModelState:
        return self._ollama_model_states.get(
            model_name, OllamaModelState.TIMEOUT_OR_UNKNOWN
        )

    def is_ollama_model_loaded(self, model_name: str) -> bool:
        """True when ``model_name`` is confirmed resident via /api/ps."""
        return self.get_ollama_model_state(model_name) in (
            OllamaModelState.LOADED_GPU_VERIFIED,
            OllamaModelState.LOADED_CPU_ONLY,
        )

    def recommended_ollama_timeout(
        self, model_name: str, *, explicit_timeout: float | None = None
    ) -> float:
        """Select explicit override, warm chat timeout (90s), or cold-load timeout (180s)."""
        if explicit_timeout is not None:
            return float(explicit_timeout)
        if self.is_ollama_model_loaded(model_name):
            return float(
                getattr(self._settings, "ollama_chat_read_timeout_seconds", 90.0)
            )
        return float(getattr(self._settings, "ollama_cold_load_timeout_seconds", 180.0))

    def attach_ollama_runtime(self, runtime: OllamaRuntime) -> None:
        self._ollama = runtime

    @property
    def capabilities(self) -> HardwareCapabilities:
        if self._capabilities is None:
            self._capabilities = self._probe.detect_capabilities()
        return self._capabilities

    async def detect_capabilities_async(
        self, *, include_ml_backends: bool = False
    ) -> HardwareCapabilities:
        caps = await asyncio.to_thread(self._probe.detect_capabilities)
        if include_ml_backends and hasattr(self._probe, "probe_backend"):
            updated = dict(caps.backend_probes)
            for b in (BackendType.CTRANSLATE2, BackendType.ONNXRUNTIME):
                updated[b] = await asyncio.to_thread(
                    self._probe.probe_backend, b, caps.gpus
                )
            caps = replace(caps, backend_probes=updated)
        self._capabilities = caps
        return caps

    def start_background_capability_warm(
        self, *, include_ml_backends: bool = False
    ) -> asyncio.Task[HardwareCapabilities]:
        if self._warm_task is not None and not self._warm_task.done():
            return self._warm_task
        self._warm_task = asyncio.create_task(
            self.detect_capabilities_async(include_ml_backends=include_ml_backends)
        )
        return self._warm_task

    def select_execution_target(self, backend: BackendType) -> ExecutionTarget:
        cap = self.capabilities.backend_probes.get(backend)
        if cap is None or not cap.gpu_usable:
            return ExecutionTarget.CPU
        if cap.selected_device == "directml":
            return ExecutionTarget.DIRECTML
        return ExecutionTarget.GPU

    async def snapshot(self) -> ResourceSnapshot:
        try:
            raw = await asyncio.to_thread(self._probe.sample_resources)
        except Exception as exc:  # noqa: BLE001
            log.warning("resource monitoring failed: %s", exc)
            return ResourceSnapshot(
                cpu_percent=0.0,
                ram_percent=100.0,
                ram_used_mb=0.0,
                ram_available_mb=0.0,
                ram_total_mb=0.0,
                disk_percent=0.0,
                gpu_percent=None,
                vram_used_mb=0.0,
                vram_available_mb=0.0,
                vram_total_mb=0.0,
                reserved_ram_mb=self._total_reserved_ram(),
                reserved_vram_mb=self._total_reserved_vram(),
                active_workloads=len(self._reservations),
                pressure=ResourcePressure.UNKNOWN,
                monitoring_ok=False,
                sampled_at=time.monotonic(),
            )
        return ResourceSnapshot(
            cpu_percent=raw.cpu_percent,
            ram_percent=raw.ram_percent,
            ram_used_mb=raw.ram_used_mb,
            ram_available_mb=raw.ram_available_mb,
            ram_total_mb=raw.ram_total_mb,
            disk_percent=raw.disk_percent,
            gpu_percent=raw.gpu_percent,
            vram_used_mb=raw.vram_used_mb,
            vram_available_mb=raw.vram_available_mb,
            vram_total_mb=raw.vram_total_mb,
            reserved_ram_mb=self._total_reserved_ram(),
            reserved_vram_mb=self._total_reserved_vram(),
            active_workloads=len(self._reservations),
            pressure=raw.pressure,
            monitoring_ok=raw.monitoring_ok,
            sampled_at=raw.sampled_at,
        )

    def _total_reserved_ram(self) -> float:
        return sum(
            r.reserved_ram_mb for r in self._reservations.values() if not r.released
        )

    def _total_reserved_vram(self) -> float:
        return sum(
            r.reserved_vram_mb for r in self._reservations.values() if not r.released
        )

    async def reserve(self, request: WorkloadRequest) -> ResourceReservation:
        if request.workload_id in self._workload_to_res:
            raise ResourceAllocationError(
                f"duplicate workload reservation for {request.workload_id!r}"
            )
        snap = await self.snapshot()
        if not snap.monitoring_ok or snap.pressure is ResourcePressure.UNKNOWN:
            raise ResourcePressureError(
                "resource monitoring unavailable; refusing unverified workload allocation"
            )
        if (
            snap.pressure in (ResourcePressure.HIGH, ResourcePressure.CRITICAL)
            and request.priority >= WorkloadPriority.BACKGROUND_INDEXING
        ):
            raise ResourcePressureError(
                f"deferring priority-{int(request.priority)} workload under {snap.pressure.value} pressure"
            )
        if snap.pressure is ResourcePressure.CRITICAL and request.heavyweight_ollama:
            raise ResourcePressureError(
                "critical resource pressure; refusing new heavyweight model load"
            )

        ram_headroom = max(
            0.0,
            snap.ram_available_mb
            - self._total_reserved_ram()
            - getattr(self._settings, "resource_ram_reserve_mb", 1024.0),
        )
        if request.estimated_ram_mb > ram_headroom:
            raise ResourceAllocationError(
                f"insufficient RAM for {request.workload_id!r}: need {request.estimated_ram_mb} MB"
            )

        target = (
            self.select_execution_target(request.backend)
            if request.prefer_gpu
            else ExecutionTarget.CPU
        )
        cap = self.capabilities.backend_probes.get(request.backend)
        provider = cap.selected_provider if cap else "cpu"
        reserved_vram = 0.0

        if target in (ExecutionTarget.GPU, ExecutionTarget.DIRECTML):
            avail_vram = snap.vram_available_mb - self._total_reserved_vram()
            if request.estimated_vram_mb <= avail_vram:
                reserved_vram = request.estimated_vram_mb
            elif request.require_gpu:
                raise ResourceAllocationError(
                    f"insufficient VRAM for GPU-required workload {request.workload_id!r}"
                )
            else:
                target = ExecutionTarget.CPU
                provider = "cpu"
        elif request.require_gpu:
            raise ResourceAllocationError(
                f"GPU unsupported or unavailable for {request.backend.value}"
            )

        res = ResourceReservation(
            reservation_id=uuid.uuid4().hex,
            workload_id=request.workload_id,
            priority=request.priority,
            backend=request.backend,
            model_name=request.model_name,
            device=target,
            execution_provider=provider,
            reserved_ram_mb=request.estimated_ram_mb,
            reserved_vram_mb=reserved_vram,
            heavyweight_ollama=request.heavyweight_ollama,
            created_at=time.monotonic(),
        )
        self._reservations[res.reservation_id] = res
        self._workload_to_res[request.workload_id] = res.reservation_id
        return res

    def release(self, reservation_id: str) -> None:
        res = self._reservations.pop(reservation_id, None)
        if res is None:
            return
        res.released = True
        self._workload_to_res.pop(res.workload_id, None)

    @asynccontextmanager
    async def allocate(
        self, request: WorkloadRequest
    ) -> AsyncIterator[ResourceReservation]:
        res = await self.reserve(request)
        try:
            yield res
        finally:
            self.release(res.reservation_id)

    async def observe_ollama_vram_mb(self) -> float:
        if self._ollama is None:
            return 0.0
        running = await self._ollama.list_running_models()
        total_bytes = sum(m.size_vram_bytes for m in running)
        total_mb = total_bytes / 1_048_576.0
        self._observed_ollama_vram_mb = round(total_mb, 2)
        prev_loaded = set(self._loaded_ollama_models)
        current_loaded = {m.name for m in running if m.name}
        self._loaded_ollama_models = current_loaded

        for gone in prev_loaded - current_loaded:
            self._ollama_model_states[gone] = OllamaModelState.UNLOADED_CONFIRMED
        for m in running:
            if not m.name:
                continue
            self._ollama_model_states[m.name] = (
                OllamaModelState.LOADED_GPU_VERIFIED
                if m.size_vram_bytes > 0
                else OllamaModelState.LOADED_CPU_ONLY
            )

        caps = self.capabilities
        prev = caps.backend_probes.get(BackendType.OLLAMA)
        if prev is not None and running:
            updated = dict(caps.backend_probes)
            if total_bytes > 0:
                updated[BackendType.OLLAMA] = replace(
                    prev,
                    provider_available=True,
                    provider_initialized=True,
                    gpu_usable=True,
                    selected_device="gpu",
                    selected_provider="ollama-gpu",
                    detail=f"verified via /api/ps (size_vram={total_bytes}B)",
                )
            else:
                updated[BackendType.OLLAMA] = replace(
                    prev,
                    provider_initialized=True,
                    gpu_usable=False,
                    selected_device="cpu",
                    selected_provider="ollama-cpu",
                    detail="verified via /api/ps: CPU-only (size_vram=0)",
                )
            self._capabilities = replace(caps, backend_probes=updated)
        return self._observed_ollama_vram_mb

    async def reconcile_ollama_slot(self) -> list[RunningOllamaModel]:
        """Reconcile Ollama runtime state via /api/ps and clear unknown slot lock."""
        if self._ollama is None:
            self._heavy_slot_unknown = False
            await self._release_heavy_slot()
            return []
        running = await self._ollama.list_running_models()
        await self.observe_ollama_vram_mb()
        running_names = {m.name for m in running if m.name}
        for name, state in list(self._ollama_model_states.items()):
            if (
                state
                in (
                    OllamaModelState.TIMEOUT_OR_UNKNOWN,
                    OllamaModelState.UNLOADING,
                )
                and name not in running_names
            ):
                self._ollama_model_states[name] = OllamaModelState.UNLOADED_CONFIRMED
        self._heavy_slot_unknown = False
        if not self._active_ollama_counts:
            await self._release_heavy_slot()
        return running

    async def ensure_ollama_model(self, model_name: str) -> None:
        """Unload idle competing Ollama models (keep_alive: 0) & verify via /api/ps."""
        if self._ollama is None:
            return
        running = await self._ollama.list_running_models()
        to_unload = [
            m.name
            for m in running
            if m.name
            and m.name != model_name
            and self._active_ollama_counts.get(m.name, 0) == 0
        ]
        timeout = float(
            getattr(self._settings, "resource_ollama_unload_timeout_seconds", 30.0)
        )
        initial_poll = float(
            getattr(self._settings, "ollama_unload_poll_initial_seconds", 0.05)
        )
        max_poll = float(getattr(self._settings, "ollama_unload_poll_max_seconds", 1.0))
        for old_model in to_unload:
            self._ollama_model_states[old_model] = OllamaModelState.UNLOADING
            try:
                await self._ollama.unload_model(old_model)
            except Exception as exc:  # noqa: BLE001
                self._ollama_model_states[old_model] = (
                    OllamaModelState.TIMEOUT_OR_UNKNOWN
                )
                self._heavy_slot_unknown = True
                raise OllamaUnloadError(
                    f"failed to unload Ollama model {old_model!r}: {exc}"
                ) from exc

            deadline = self._clock() + timeout
            delay = initial_poll
            while True:
                after = await self._ollama.list_running_models()
                if not any(m.name == old_model for m in after):
                    self._ollama_model_states[old_model] = (
                        OllamaModelState.UNLOADED_CONFIRMED
                    )
                    break
                now = self._clock()
                if now >= deadline:
                    self._ollama_model_states[old_model] = (
                        OllamaModelState.TIMEOUT_OR_UNKNOWN
                    )
                    self._heavy_slot_unknown = True
                    raise OllamaUnloadError(
                        f"Ollama model {old_model!r} still present in /api/ps after keep_alive=0"
                    )
                sleep_for = min(delay, max(0.0, deadline - now))
                await self._sleep(sleep_for)
                delay = min(max_poll, delay * 2.0)

        await self.observe_ollama_vram_mb()

    async def _acquire_heavy_slot(self, priority: WorkloadPriority) -> None:
        while True:
            async with self._lock:
                if not self._heavy_slot_busy:
                    self._heavy_slot_busy = True
                    return
                loop = asyncio.get_running_loop()
                fut: asyncio.Future[None] = loop.create_future()
                self._waiter_seq += 1
                self._waiters.append(
                    (self._waiter_seq, int(priority), self._clock(), fut)
                )
            try:
                await fut
                return
            except asyncio.CancelledError:
                if not fut.done():
                    fut.cancel()
                raise

    async def _release_heavy_slot(self) -> None:
        async with self._lock:
            now = self._clock()
            while self._waiters:
                best_idx = min(
                    range(len(self._waiters)),
                    key=lambda idx: (
                        max(
                            1,
                            self._waiters[idx][1]
                            - int(
                                max(0.0, now - self._waiters[idx][2])
                                // self._aging_interval
                            ),
                        ),
                        self._waiters[idx][2],
                        self._waiters[idx][0],
                    ),
                )
                _, _, _, fut = self._waiters.pop(best_idx)
                if not fut.done():
                    fut.set_result(None)
                    return
            self._heavy_slot_busy = False

    @asynccontextmanager
    async def schedule(
        self, request: WorkloadRequest
    ) -> AsyncIterator[ResourceReservation]:
        """Priority-scheduled, budget-checked execution slot (exclusive for heavyweight Ollama)."""
        if request.heavyweight_ollama and self._heavy_slot_unknown:
            raise OllamaUnloadError(
                "exclusive Ollama GPU slot locked in timeout/unknown state pending /api/ps reconciliation"
            )
        if request.heavyweight_ollama:
            await self._acquire_heavy_slot(request.priority)
        keep_slot_locked = False
        try:
            async with self.allocate(request) as res:
                if request.heavyweight_ollama:
                    await self.ensure_ollama_model(request.model_name)
                    self._active_ollama_counts[request.model_name] = (
                        self._active_ollama_counts.get(request.model_name, 0) + 1
                    )
                try:
                    yield res
                except BaseException as exc:
                    if request.heavyweight_ollama and (
                        isinstance(exc, TimeoutError)
                        or type(exc).__name__ == "ProviderTimeout"
                    ):
                        self._ollama_model_states[request.model_name] = (
                            OllamaModelState.TIMEOUT_OR_UNKNOWN
                        )
                        self._heavy_slot_unknown = True
                        keep_slot_locked = True
                    raise
                finally:
                    if request.heavyweight_ollama:
                        cnt = self._active_ollama_counts.get(request.model_name, 1) - 1
                        if cnt <= 0:
                            self._active_ollama_counts.pop(request.model_name, None)
                        else:
                            self._active_ollama_counts[request.model_name] = cnt
        finally:
            if request.heavyweight_ollama and not (
                keep_slot_locked or self._heavy_slot_unknown
            ):
                await self._release_heavy_slot()
