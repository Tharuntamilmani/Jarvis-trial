"""Local Piper & optional Kokoro streaming TTS with KillSwitch and barge-in (Phase 5.4 + v2 Step 7)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import contextlib
from dataclasses import dataclass
import re
import threading
from typing import Any, Protocol

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import (
    AudioErrorOccurred,
    AudioLevelUpdated,
    KillSwitchTriggered,
)
from jarvis.core.resource_orchestrator import (
    BackendType,
    ExecutionTarget,
    WorkloadPriority,
    WorkloadRequest,
)
from jarvis.voice.audio_io import AudioIO, compute_rms_s16
from jarvis.voice.models import AudioError

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_DONE_SENTINEL = object()


class TTSError(AudioError):
    """Raised when local TTS synthesis or playback fails."""


@dataclass(frozen=True)
class TTSConfig:
    model_path: str = ""
    speaker_id: int | None = None
    length_scale: float = 1.0
    timeout_seconds: float = 20.0
    auto_speak: bool = False
    sample_rate: int = 22_050
    chunk_bytes: int = 8192
    max_queue_utterances: int = 16
    max_queue_chunks: int = 8
    max_buffered_bytes: int = 524_288
    playback_timeout_seconds: float = 10.0


@dataclass(frozen=True)
class KokoroConfig:
    enabled: bool = False
    model_path: str = ""
    voices_path: str = ""
    voice: str = "af_heart"
    speed: float = 1.0
    sample_rate: int = 24_000
    timeout_seconds: float = 20.0
    chunk_bytes: int = 8192


def split_sentences(text: str) -> list[str]:
    """Split response text into non-empty sentences for low-latency TTS."""
    clean = text.strip()
    if not clean:
        return []
    parts = [p.strip() for p in _SENTENCE_SPLIT.split(clean) if p.strip()]
    return parts or [clean]


def _slice_pcm_chunks(data: bytes, max_chunk_bytes: int) -> list[bytes]:
    """Slice 16-bit PCM bytes into sample-aligned bounded chunks."""
    if not data:
        return []
    limit = max(2, max_chunk_bytes - (max_chunk_bytes % 2))
    if len(data) <= limit:
        return [data]
    return [data[i : i + limit] for i in range(0, len(data), limit)]


class TTSEngine(Protocol):
    """Local TTS synthesis contract."""

    @property
    def sample_rate(self) -> int: ...

    def synthesize(self, text: str) -> AsyncIterator[bytes]: ...


class PiperTTSEngine:
    """Lazy ``piper-tts`` local incremental chunked synthesizer."""

    def __init__(self, config: TTSConfig | None = None) -> None:
        self._config = config or TTSConfig()
        self._voice: Any | None = None
        self.peak_buffered_bytes: int = 0

    @property
    def sample_rate(self) -> int:
        return self._config.sample_rate

    def _load_voice(self) -> Any:
        if self._voice is not None:
            return self._voice
        try:
            from piper import PiperVoice  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TTSError("piper-tts package is not installed") from exc
        if not self._config.model_path:
            raise TTSError("Piper TTS model_path is not configured")
        self._voice = PiperVoice.load(self._config.model_path)
        return self._voice

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        sentences = split_sentences(text)
        if not sentences:
            return
        voice = self._load_voice()
        loop = asyncio.get_running_loop()
        max_chunks = max(1, int(self._config.max_queue_chunks))
        max_bytes = max(2048, int(self._config.max_buffered_bytes))
        chunk_limit = max(512, int(self._config.chunk_bytes))

        for sentence in sentences:
            queue: asyncio.Queue[object] = asyncio.Queue(maxsize=max_chunks)
            cancel_event = threading.Event()
            buffered_lock = threading.Lock()
            buffered_bytes = 0
            space_available = threading.Condition(buffered_lock)

            def _put_sync(item: object, size: int = 0) -> bool:
                nonlocal buffered_bytes
                with space_available:
                    while (
                        size > 0
                        and buffered_bytes + size > max_bytes
                        and not cancel_event.is_set()
                    ):
                        space_available.wait(timeout=0.05)
                    if cancel_event.is_set():
                        return False
                    buffered_bytes += size
                    if buffered_bytes > self.peak_buffered_bytes:
                        self.peak_buffered_bytes = buffered_bytes

                fut = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
                while not cancel_event.is_set():
                    try:
                        fut.result(timeout=0.05)
                        return True
                    except TimeoutError:
                        continue
                    except Exception:  # noqa: BLE001
                        return False
                fut.cancel()
                return False

            def _produce(s: str = sentence) -> None:
                try:
                    for raw_chunk in voice.synthesize_stream_raw(s):
                        if cancel_event.is_set():
                            return
                        raw_bytes = bytes(raw_chunk)
                        for part in _slice_pcm_chunks(raw_bytes, chunk_limit):
                            if cancel_event.is_set():
                                return
                            if not _put_sync(part, len(part)):
                                return
                except Exception as exc:  # noqa: BLE001
                    _put_sync(TTSError(f"Piper TTS synthesis failed: {exc}"))
                finally:
                    _put_sync(_DONE_SENTINEL)

            producer_task = asyncio.create_task(asyncio.to_thread(_produce))
            try:
                async with asyncio.timeout(self._config.timeout_seconds):
                    while True:
                        item = await queue.get()
                        if item is _DONE_SENTINEL:
                            break
                        if isinstance(item, Exception):
                            raise item
                        assert isinstance(item, bytes)
                        with space_available:
                            buffered_bytes = max(0, buffered_bytes - len(item))
                            space_available.notify_all()
                        yield item
            except TimeoutError as exc:
                cancel_event.set()
                with space_available:
                    space_available.notify_all()
                raise TTSError("Piper TTS synthesis timed out") from exc
            finally:
                cancel_event.set()
                with space_available:
                    space_available.notify_all()
                with contextlib.suppress(BaseException):
                    await producer_task


def _float_audio_to_pcm_s16(samples: Any) -> bytes:
    """Convert float32 mono audio [-1.0, 1.0] to 16-bit signed little-endian PCM."""
    try:
        import numpy as np

        arr = np.asarray(samples, dtype=np.float32)
        clipped = np.clip(arr, -1.0, 1.0)
        return (clipped * 32767.0).astype("<i2").tobytes()
    except ImportError:
        import array

        pcm = array.array("h")
        for s in samples:
            clamped = max(-1.0, min(1.0, float(s)))
            pcm.append(int(clamped * 32767.0))
        return pcm.tobytes()


class KokoroTTSEngine:
    """Optional lazy-loaded Kokoro ONNX TTS adapter behind TTSEngine."""

    def __init__(
        self,
        config: KokoroConfig | None = None,
        *,
        resources: Any | None = None,
        model_loader: Callable[[str, str, ExecutionTarget], Any] | None = None,
    ) -> None:
        self._config = config or KokoroConfig(enabled=False)
        self._resources = resources
        self._model_loader = model_loader
        self._model: Any | None = None
        self._target: ExecutionTarget | None = None

    @property
    def sample_rate(self) -> int:
        return self._config.sample_rate

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def selected_target(self) -> ExecutionTarget | None:
        return self._target

    def _select_target(self) -> ExecutionTarget:
        if self._resources is not None:
            select_fn = getattr(self._resources, "select_execution_target", None)
            if callable(select_fn):
                target = select_fn(BackendType.ONNXRUNTIME)
                if target is ExecutionTarget.UNAVAILABLE:
                    raise TTSError("Kokoro TTS backend (ONNX Runtime) is unavailable")
                return target
        return ExecutionTarget.CPU

    def _ensure_loaded(self) -> Any:
        if not self._config.enabled:
            raise TTSError("Kokoro TTS is disabled (set kokoro_enabled=true to enable)")
        if self._model is not None:
            return self._model
        if not self._config.model_path:
            raise TTSError("Kokoro TTS model_path is not configured")

        target = self._select_target()
        self._target = target
        if self._model_loader is not None:
            self._model = self._model_loader(
                self._config.model_path,
                self._config.voices_path,
                target,
            )
            return self._model

        try:
            from kokoro_onnx import Kokoro  # type: ignore[import-not-found]
        except ImportError as exc:
            raise TTSError(
                "kokoro_onnx package is not installed; Piper remains default"
            ) from exc
        self._model = Kokoro(self._config.model_path, self._config.voices_path)
        return self._model

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        sentences = split_sentences(text)
        if not sentences:
            return
        model = self._ensure_loaded()
        chunk_limit = max(512, int(self._config.chunk_bytes))

        for sentence in sentences:
            try:
                async with asyncio.timeout(self._config.timeout_seconds):
                    samples, _sr = await asyncio.to_thread(
                        lambda s=sentence: model.create(
                            s,
                            voice=self._config.voice,
                            speed=self._config.speed,
                        )
                    )
            except TimeoutError as exc:
                raise TTSError("Kokoro TTS synthesis timed out") from exc
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise TTSError(f"Kokoro TTS synthesis failed: {exc}") from exc

            pcm_bytes = _float_audio_to_pcm_s16(samples)
            for chunk in _slice_pcm_chunks(pcm_bytes, chunk_limit):
                yield chunk


def create_tts_engine(
    settings: Settings,
    *,
    resources: Any | None = None,
) -> TTSEngine:
    """Build the configured local TTS engine (Piper is always the default)."""
    if settings.tts_provider == "kokoro" and settings.kokoro_enabled:
        return KokoroTTSEngine(
            KokoroConfig(
                enabled=True,
                model_path=settings.kokoro_model_path,
                voices_path=settings.kokoro_voices_path,
                voice=settings.kokoro_voice,
                timeout_seconds=float(settings.tts_timeout_seconds),
                chunk_bytes=int(settings.tts_chunk_bytes),
            ),
            resources=resources,
        )
    return PiperTTSEngine(
        TTSConfig(
            model_path=settings.tts_piper_model_path,
            timeout_seconds=float(settings.tts_timeout_seconds),
            chunk_bytes=int(settings.tts_chunk_bytes),
            max_queue_utterances=int(settings.tts_max_queue_utterances),
            max_queue_chunks=int(settings.tts_max_queue_chunks),
            max_buffered_bytes=int(settings.tts_max_buffered_bytes),
            playback_timeout_seconds=float(settings.tts_playback_timeout_seconds),
        )
    )


class SpeechSynthesizer:
    """Queued TTS playback with epoch-guarded KillSwitch and barge-in."""

    def __init__(
        self,
        engine: TTSEngine,
        audio_io: AudioIO,
        bus: EventBus,
        config: TTSConfig | None = None,
        *,
        on_speaking_changed: Callable[[bool], Any] | None = None,
        kill_switch: Any | None = None,
        resources: Any | None = None,
    ) -> None:
        self._engine = engine
        self._io = audio_io
        self._bus = bus
        self._config = config or TTSConfig()
        self._on_speaking_changed = on_speaking_changed
        self._kill_switch = kill_switch
        self._resources = resources

        self._queue: asyncio.Queue[tuple[int, str]] = asyncio.Queue(
            maxsize=max(1, int(self._config.max_queue_utterances))
        )
        self._epoch = 0
        self._muted = False
        self._speaking = False
        self._last_outcome = "idle"
        self._worker: asyncio.Task[None] | None = None
        self._current_play: asyncio.Task[None] | None = None

        self._bus.subscribe(KillSwitchTriggered, self._on_kill_switch_triggered)

    @property
    def speaking(self) -> bool:
        return self._speaking

    @property
    def muted(self) -> bool:
        return self._muted

    @property
    def last_outcome(self) -> str:
        return self._last_outcome

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)

    def _kill_switch_active(self) -> bool:
        return bool(
            self._kill_switch is not None
            and getattr(self._kill_switch, "active", False)
        )

    async def _on_kill_switch_triggered(self, event: KillSwitchTriggered) -> None:
        del event
        await self.interrupt("kill_switch")

    async def speak(self, text: str) -> bool:
        """Enqueue ``text`` for local synthesis and playback."""
        clean = text.strip()
        if not clean or self._muted or self._kill_switch_active():
            return False
        self._ensure_worker()
        await self._queue.put((self._epoch, clean))
        return True

    async def interrupt(self, reason: str = "barge_in") -> None:
        """Immediately stop current playback and clear queued utterances."""
        self._epoch += 1
        self._last_outcome = reason or "user_cancel"
        self.clear_queue()
        play = self._current_play
        self._current_play = None
        if play is not None and not play.done():
            play.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(play, return_exceptions=True)
        await self._set_speaking(False)

    def clear_queue(self) -> None:
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except asyncio.QueueEmpty:
                break

    async def close(self) -> None:
        await self.interrupt("shutdown")
        worker = self._worker
        self._worker = None
        if worker is not None and not worker.done():
            worker.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(worker, return_exceptions=True)

    def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._playback_loop())

    async def _playback_loop(self) -> None:
        while True:
            epoch, text = await self._queue.get()
            try:
                if epoch != self._epoch or self._muted or self._kill_switch_active():
                    continue
                task = asyncio.create_task(self._play_utterance(epoch, text))
                self._current_play = task
                try:
                    await task
                except asyncio.CancelledError:
                    if epoch != self._epoch:
                        continue
                    raise
                finally:
                    if self._current_play is task:
                        self._current_play = None
            finally:
                self._queue.task_done()

    async def _acquire_tts_reservation(self) -> str | None:
        if self._resources is None:
            return None
        reserve_fn = getattr(self._resources, "reserve", None)
        if not callable(reserve_fn):
            return None
        try:
            res = await reserve_fn(
                WorkloadRequest(
                    workload_id=f"tts-{self._epoch}",
                    backend=BackendType.GENERIC,
                    priority=WorkloadPriority.INTERACTIVE_VOICE,
                    model_name=type(self._engine).__name__,
                    estimated_ram_mb=128.0,
                    estimated_vram_mb=0.0,
                    prefer_gpu=isinstance(self._engine, KokoroTTSEngine),
                )
            )
            return getattr(res, "reservation_id", None)
        except Exception:  # noqa: BLE001
            return None

    def _release_tts_reservation(self, reservation_id: str | None) -> None:
        if reservation_id is None or self._resources is None:
            return
        release_fn = getattr(self._resources, "release", None)
        if callable(release_fn):
            with contextlib.suppress(Exception):
                release_fn(reservation_id)

    async def _play_utterance(self, epoch: int, text: str) -> None:
        await self._set_speaking(True)
        reservation_id = await self._acquire_tts_reservation()
        try:
            async for chunk in self._engine.synthesize(text):
                if epoch != self._epoch or self._muted or self._kill_switch_active():
                    if self._kill_switch_active():
                        self._last_outcome = "kill_switch"
                    return
                rms = compute_rms_s16(chunk)
                await self._bus.publish(
                    AudioLevelUpdated(level=rms, direction="output")
                )
                try:
                    async with asyncio.timeout(self._config.playback_timeout_seconds):
                        await asyncio.to_thread(
                            self._io.write_output,
                            chunk,
                            self._engine.sample_rate,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._last_outcome = "playback_failed"
                    await self._bus.publish(AudioErrorOccurred(detail=str(exc)))
                    return
            if epoch == self._epoch and not self._kill_switch_active():
                self._last_outcome = "completed"
        except asyncio.CancelledError:
            if self._last_outcome not in ("kill_switch", "barge_in", "shutdown"):
                self._last_outcome = "user_cancel"
            raise
        except AudioError as exc:
            self._last_outcome = "synthesis_failed"
            await self._bus.publish(AudioErrorOccurred(detail=str(exc)))
        finally:
            self._release_tts_reservation(reservation_id)
            await self._set_speaking(False)

    async def _set_speaking(self, speaking: bool) -> None:
        if self._speaking == speaking:
            return
        self._speaking = speaking
        if self._on_speaking_changed is not None:
            res = self._on_speaking_changed(speaking)
            if asyncio.iscoroutine(res):
                await res
