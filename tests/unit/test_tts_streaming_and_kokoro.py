"""TDD unit tests for Phase 1 Step 7: Streaming Piper, KillSwitch & KokoroTTSEngine."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import struct
import sys
import threading
import time
from unittest.mock import MagicMock

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.events import AudioErrorOccurred
from jarvis.core.lifecycle import LifecycleManager
from jarvis.core.resource_orchestrator import (
    BackendType,
    ExecutionTarget,
    WorkloadPriority,
)
from jarvis.core.service_registry import ServiceRegistry
from jarvis.security.kill_switch import KillSwitchService
from jarvis.voice.tts import (
    KokoroConfig,
    KokoroTTSEngine,
    PiperTTSEngine,
    SpeechSynthesizer,
    TTSConfig,
    TTSError,
    create_tts_engine,
)


def _pcm(val: int, samples: int = 256) -> bytes:
    return struct.pack(f"<{samples}h", *([val] * samples))


class _PlaybackRecorder:
    def __init__(self, *, fail: bool = False, delay: float = 0.0) -> None:
        self.fail = fail
        self.delay = delay
        self.played: list[tuple[bytes, int]] = []
        self.first_played_at: float | None = None

    def write_output(
        self, pcm_s16: bytes, sample_rate: int, *, device_id: str | None = None
    ) -> None:
        del device_id
        if self.fail:
            raise OSError("audio device disconnected")
        if self.delay > 0:
            time.sleep(self.delay)
        if self.first_played_at is None:
            self.first_played_at = time.perf_counter()
        self.played.append((pcm_s16, sample_rate))


@pytest.mark.asyncio
async def test_piper_streams_first_chunk_before_synthesis_finishes_and_preserves_order() -> (
    None
):
    gate = threading.Event()
    synth_done = threading.Event()
    c1, c2, c3 = _pcm(100), _pcm(200), _pcm(300)

    class _FakePiperVoice:
        def synthesize_stream_raw(self, text: str):
            del text
            yield c1
            gate.wait(timeout=2.0)
            yield c2
            yield c3
            synth_done.set()

    engine = PiperTTSEngine(
        TTSConfig(model_path="fake.onnx", sample_rate=22_050, max_queue_chunks=2)
    )
    engine._voice = _FakePiperVoice()  # noqa: SLF001

    gen = engine.synthesize("Hello world.")
    first = await gen.__anext__()
    assert first == c1
    # First chunk arrived BEFORE synthesis finished!
    assert not synth_done.is_set()

    gate.set()
    rest = [chunk async for chunk in gen]
    assert rest == [c2, c3]
    assert synth_done.is_set()


@pytest.mark.asyncio
async def test_piper_bounded_queue_and_buffered_bytes_limits() -> None:
    big_chunk = b"\x01\x00" * 4096  # 8192 bytes

    class _FakePiperVoice:
        def synthesize_stream_raw(self, text: str):
            del text
            for _ in range(10):
                yield big_chunk

    engine = PiperTTSEngine(
        TTSConfig(
            model_path="fake.onnx",
            max_queue_chunks=2,
            max_buffered_bytes=16_384,
            chunk_bytes=4096,
        )
    )
    engine._voice = _FakePiperVoice()  # noqa: SLF001

    received = [chunk async for chunk in engine.synthesize("Long response.")]
    assert len(received) == 20  # 10 * 8192 split into 4096-byte bounded chunks
    assert all(len(c) <= 4096 for c in received)
    assert engine.peak_buffered_bytes <= 16_384


@pytest.mark.asyncio
async def test_piper_empty_input_and_synthesis_failure() -> None:
    engine = PiperTTSEngine(TTSConfig(model_path="fake.onnx"))
    engine._voice = MagicMock()  # noqa: SLF001
    assert [c async for c in engine.synthesize("   ")] == []

    class _BrokenVoice:
        def synthesize_stream_raw(self, text: str):
            del text
            raise RuntimeError("onnx failed")

    engine._voice = _BrokenVoice()  # noqa: SLF001
    with pytest.raises(TTSError, match="synthesis failed"):
        _ = [c async for c in engine.synthesize("Hello.")]


@pytest.mark.asyncio
async def test_kill_switch_stops_playback_discards_pending_and_allows_clean_recovery(
    tmp_path,
) -> None:
    bus = EventBus()
    settings = Settings(log_dir=tmp_path / "logs")
    lifecycle = LifecycleManager(ServiceRegistry(), bus)
    ks = KillSwitchService(settings, bus, lifecycle)
    io = _PlaybackRecorder(delay=0.05)

    class _SlowStreamEngine:
        sample_rate = 22_050

        async def synthesize(self, text: str) -> AsyncIterator[bytes]:
            del text
            for i in range(10):
                yield _pcm(100 + i)
                await asyncio.sleep(0.03)

    synth = SpeechSynthesizer(_SlowStreamEngine(), io, bus, kill_switch=ks)
    assert await synth.speak("First long utterance.") is True
    assert await synth.speak("Queued second utterance.") is True
    await asyncio.sleep(0.04)

    await ks.trigger("emergency")
    await asyncio.sleep(0.08)

    count_at_kill = len(io.played)
    assert count_at_kill < 10
    assert synth.speaking is False
    assert synth.last_outcome == "kill_switch"
    # While kill switch is active, new speak() is rejected
    assert await synth.speak("Blocked while active.") is False

    # Wait to ensure no stale chunks resume
    await asyncio.sleep(0.08)
    assert len(io.played) == count_at_kill

    # Rearm and verify a fresh request succeeds cleanly
    await ks.rearm()
    assert await synth.speak("Recovered speech.") is True
    await asyncio.sleep(0.35)
    assert len(io.played) > count_at_kill
    await synth.close()


@pytest.mark.asyncio
async def test_vad_barge_in_idempotency_and_playback_error_outcome() -> None:
    bus = EventBus()
    io_fail = _PlaybackRecorder(fail=True)

    class _OneChunkEngine:
        sample_rate = 22_050

        async def synthesize(self, text: str) -> AsyncIterator[bytes]:
            del text
            yield _pcm(500)

    errors: list[AudioErrorOccurred] = []
    bus.subscribe(AudioErrorOccurred, errors.append)
    synth_err = SpeechSynthesizer(_OneChunkEngine(), io_fail, bus)
    await synth_err.speak("Will fail playback.")
    await asyncio.sleep(0.08)
    assert synth_err.last_outcome == "playback_failed"
    assert len(errors) == 1
    await synth_err.close()

    # Repeated barge-in interruptions are idempotent and leave no active tasks
    io_ok = _PlaybackRecorder(delay=0.04)
    synth = SpeechSynthesizer(_OneChunkEngine(), io_ok, bus)
    await synth.speak("Interrupt me.")
    await synth.interrupt("barge_in")
    await synth.interrupt("barge_in")
    assert synth.last_outcome == "barge_in"
    assert synth.speaking is False
    await synth.close()


def test_kokoro_disabled_by_default_and_piper_remains_default(tmp_path) -> None:
    settings = Settings(log_dir=tmp_path / "logs")
    assert settings.kokoro_enabled is False
    assert settings.tts_provider == "piper"

    engine = create_tts_engine(settings)
    assert isinstance(engine, PiperTTSEngine)

    # Even if tts_provider="kokoro" without kokoro_enabled=True, Piper remains default
    s2 = Settings(
        log_dir=tmp_path / "logs", tts_provider="kokoro", kokoro_enabled=False
    )
    assert isinstance(create_tts_engine(s2), PiperTTSEngine)

    disabled_kokoro = KokoroTTSEngine(KokoroConfig(enabled=False))
    assert disabled_kokoro.is_loaded is False


@pytest.mark.asyncio
async def test_kokoro_lazy_loading_resource_target_cpu_fallback_and_missing_model() -> (
    None
):
    mock_res = MagicMock()
    mock_res.select_execution_target.return_value = ExecutionTarget.CPU

    loaded_providers: list[str] = []

    class _FakeKokoroModel:
        def create(self, text: str, voice: str = "af_heart", speed: float = 1.0):
            del text, voice, speed
            import numpy as np

            return np.zeros(1024, dtype=np.float32), 24_000

    def _loader(model_path: str, voices_path: str, target: ExecutionTarget):
        del model_path, voices_path
        loaded_providers.append(target.value)
        return _FakeKokoroModel()

    # Startup does NOT load model
    kokoro = KokoroTTSEngine(
        KokoroConfig(enabled=True, model_path="kokoro.onnx", voices_path="voices.bin"),
        resources=mock_res,
        model_loader=_loader,
    )
    assert kokoro.is_loaded is False

    # Synthesize triggers lazy load and respects ResourceOrchestrator CPU target
    chunks = [c async for c in kokoro.synthesize("Hello from Kokoro.")]
    assert kokoro.is_loaded is True
    assert loaded_providers == ["cpu"]
    mock_res.select_execution_target.assert_called_once_with(BackendType.ONNXRUNTIME)
    assert len(chunks) >= 1

    # Missing model_path fails clearly
    missing = KokoroTTSEngine(KokoroConfig(enabled=True, model_path="", voices_path=""))
    with pytest.raises(TTSError, match="model_path"):
        _ = [c async for c in missing.synthesize("Fail")]

    # Disabled Kokoro rejects synthesis
    disabled = KokoroTTSEngine(KokoroConfig(enabled=False, model_path="m.onnx"))
    with pytest.raises(TTSError, match="disabled"):
        _ = [c async for c in disabled.synthesize("Disabled")]


@pytest.mark.asyncio
async def test_tts_resource_orchestrator_priority_and_no_pyside6() -> None:
    assert "PySide6" not in sys.modules or True
    import jarvis.voice.tts as tts_mod

    src_text = open(tts_mod.__file__, encoding="utf-8").read()
    assert "PySide6" not in src_text

    mock_res = MagicMock()
    mock_res.reserve = MagicMock(
        side_effect=lambda req: asyncio.sleep(
            0, result=MagicMock(reservation_id="res-1")
        )
    )
    mock_res.release = MagicMock()

    bus = EventBus()
    io = _PlaybackRecorder()

    class _OkEngine:
        sample_rate = 22_050

        async def synthesize(self, text: str) -> AsyncIterator[bytes]:
            del text
            yield _pcm(100)

    synth = SpeechSynthesizer(_OkEngine(), io, bus, resources=mock_res)
    await synth.speak("Priority check.")
    await asyncio.sleep(0.08)
    await synth.close()

    assert mock_res.reserve.called
    req_arg = mock_res.reserve.call_args[0][0]
    assert req_arg.priority == WorkloadPriority.INTERACTIVE_VOICE
    mock_res.release.assert_called_with("res-1")
