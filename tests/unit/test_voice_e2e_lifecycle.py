"""Deterministic E2E voice lifecycle & interruption tests (Phase 1 Step 8)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import struct
import threading
import time

import pytest

from jarvis.config import Settings
from jarvis.core.event_bus import EventBus
from jarvis.core.lifecycle import LifecycleManager
from jarvis.core.resource_orchestrator import ResourceOrchestrator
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
)
from jarvis.intelligence.providers.registry import ProviderRegistry
from jarvis.intelligence.router import LLMRouter
from jarvis.security.kill_switch import KillSwitchService
from jarvis.voice import (
    AudioDeviceManager,
    EnergyVAD,
    PiperTTSEngine,
    SpeechSynthesizer,
    SpeechTranscriber,
    TTSConfig,
    TranscriptResult,
    VoiceService,
)

_PCM = struct.pack("<256h", *([300] * 256))


class _SimAudioIO:
    def __init__(self, *, fail_write: bool = False, write_delay: float = 0.005) -> None:
        self.fail_write = fail_write
        self.write_delay = write_delay
        self.played: list[tuple[bytes, int]] = []
        self.first_played_at: float | None = None

    def list_devices(self):
        return []

    def open_input(self, cfg) -> None:
        del cfg

    def close_input(self) -> None:
        return None

    def read_frame(self):
        return None

    def write_output(
        self, pcm_s16: bytes, sample_rate: int, *, device_id: str | None = None
    ) -> None:
        del device_id
        if self.fail_write:
            raise OSError("speaker disconnected")
        if self.write_delay > 0:
            time.sleep(self.write_delay)
        if self.first_played_at is None:
            self.first_played_at = time.perf_counter()
        self.played.append((pcm_s16, sample_rate))

    def close(self) -> None:
        return None


class _SimSTT:
    async def transcribe(
        self, pcm_bytes: bytes, sample_rate: int, language: str | None = None
    ) -> TranscriptResult:
        del pcm_bytes, sample_rate
        return TranscriptResult(
            text="What is the system status?",
            language=language or "en",
            confidence=0.96,
        )


class _SimWake:
    def detect(self, frame) -> bool:
        del frame
        return False


class _SimOllama(LLMProvider):
    id = "ollama"
    _default_model = "qwen3:8b"
    capabilities = ProviderCapabilities(
        streaming=False, tools=True, context_size=8192, privacy=PrivacyLevel.LOCAL
    )

    def is_configured(self) -> bool:
        return True

    async def health(self) -> ProviderHealth:
        return ProviderHealth(available=True, detail="ok")

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id="qwen3:8b", name="qwen3:8b")]

    async def chat(self, request: ChatRequest) -> ChatResponse:
        del request
        return ChatResponse(
            content="First sentence. Second sentence.",
            model="qwen3:8b",
            provider="ollama",
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[object]:
        del request
        yield None  # pragma: no cover


class _SimPiperVoice:
    def __init__(
        self,
        *,
        chunks: int = 4,
        delay: float = 0.005,
        fail_after: int | None = None,
    ) -> None:
        self.chunks = chunks
        self.delay = delay
        self.fail_after = fail_after

    def synthesize_stream_raw(self, text: str):
        del text
        for idx in range(self.chunks):
            if self.fail_after is not None and idx >= self.fail_after:
                raise RuntimeError("simulated piper failure")
            if self.delay > 0:
                time.sleep(self.delay)
            yield _PCM


async def _wait_until(pred, *, timeout: float = 1.5) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() >= deadline:
            raise TimeoutError("condition not met before deadline")
        await asyncio.sleep(0.005)


def _build_env(tmp_path, *, io=None, voice_model=None):
    bus = EventBus()
    settings = Settings(log_dir=tmp_path / "logs")
    lifecycle = LifecycleManager(ServiceRegistry(), bus)
    ks = KillSwitchService(settings, bus, lifecycle)
    resources = ResourceOrchestrator(settings=settings, bus=bus)
    io = io or _SimAudioIO()
    piper = PiperTTSEngine(TTSConfig(model_path="sim.onnx", max_queue_chunks=4))
    piper._voice = voice_model or _SimPiperVoice()  # noqa: SLF001
    synth = SpeechSynthesizer(piper, io, bus, kill_switch=ks, resources=resources)
    voice = VoiceService(
        audio_io=io,
        device_manager=AudioDeviceManager(io, bus),
        vad=EnergyVAD(),
        transcriber=SpeechTranscriber(_SimSTT(), bus),
        bus=bus,
        wake_word=_SimWake(),
        synthesizer=synth,
        lifecycle=lifecycle,
    )
    return bus, settings, lifecycle, ks, resources, io, piper, synth, voice


@pytest.mark.asyncio
async def test_e2e_normal_stt_llm_streaming_tts_and_metrics(tmp_path) -> None:
    bus, settings, lifecycle, ks, resources, io, piper, synth, voice = _build_env(
        tmp_path
    )
    reg = ProviderRegistry(bus)
    reg.register(_SimOllama())
    consent = ConsentManager(settings, bus, hmac_key=b"k" * 32)
    fp = FastPathRouter(settings=settings, providers=reg, bus=bus)
    router = LLMRouter(
        settings=settings,
        providers=reg,
        bus=bus,
        consent=consent,
        kill_switch=ks,
        fast_path=fp,
    )
    fp.attach_router(router)

    t0 = time.perf_counter()
    tr = await asyncio.wait_for(
        voice._transcriber.finalize_utterance(_PCM, 16_000),
        timeout=1.5,  # noqa: SLF001
    )
    out = await asyncio.wait_for(
        fp.complete(
            ChatRequest(
                model="qwen3:8b",
                request_id="e2e-normal",
                messages=[ChatMessage(role="user", content=tr.text)],
            )
        ),
        timeout=1.5,
    )
    assert out.provider == "ollama"
    assert await synth.speak(out.response.content) is True
    await _wait_until(lambda: synth.last_outcome == "completed")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(io.played) == 8
    assert io.first_played_at is not None
    assert elapsed_ms < 1500.0
    assert len(resources._reservations) == 0  # noqa: SLF001
    await asyncio.wait_for(voice.close(), timeout=1.5)
    pending = [
        t
        for t in asyncio.all_tasks()
        if not t.done() and t is not asyncio.current_task()
    ]
    assert pending == []


@pytest.mark.asyncio
async def test_e2e_vad_barge_in_and_kill_switch_and_recovery(tmp_path) -> None:
    _, _, _, ks, resources, io, _, synth, voice = _build_env(
        tmp_path,
        io=_SimAudioIO(write_delay=0.02),
        voice_model=_SimPiperVoice(chunks=12, delay=0.01),
    )

    # Scenario 2: VAD interruption during playback
    await synth.speak("Long utterance for VAD barge in.")
    await _wait_until(lambda: len(io.played) >= 1)
    await asyncio.wait_for(voice.interrupt_speech("barge_in"), timeout=1.5)
    assert synth.last_outcome == "barge_in"
    assert synth.speaking is False
    count_after_barge = len(io.played)
    await asyncio.sleep(0.03)
    assert len(io.played) == count_after_barge  # no stale audio
    assert len(resources._reservations) == 0  # noqa: SLF001

    # Scenario 3 & 10 & 12: KillSwitch activation during playback + recovery
    await synth.speak("Long utterance for kill switch.")
    await _wait_until(lambda: len(io.played) > count_after_barge)
    await asyncio.wait_for(ks.trigger("e2e-kill"), timeout=1.5)
    await _wait_until(lambda: not synth.speaking)
    assert synth.last_outcome == "kill_switch"
    assert await synth.speak("Blocked while active.") is False
    count_after_ks = len(io.played)
    await asyncio.sleep(0.03)
    assert len(io.played) == count_after_ks
    assert len(resources._reservations) == 0  # noqa: SLF001

    await asyncio.wait_for(ks.rearm(), timeout=1.5)
    assert await synth.speak("Recovered speech.") is True
    await _wait_until(lambda: synth.last_outcome == "completed")
    assert len(io.played) > count_after_ks
    assert len(resources._reservations) == 0  # noqa: SLF001
    await asyncio.wait_for(voice.close(), timeout=1.5)


@pytest.mark.asyncio
async def test_e2e_cancellation_during_synthesis_and_playback_and_repeated_interrupts(
    tmp_path,
) -> None:
    gate = threading.Event()

    class _BlockedSynthVoice:
        def synthesize_stream_raw(self, text: str):
            del text
            gate.wait(timeout=1.5)
            yield _PCM

    _, _, _, _, resources, io, _, synth, voice = _build_env(
        tmp_path, voice_model=_BlockedSynthVoice()
    )

    # Scenario 4: Cancellation during synthesis
    await synth.speak("Blocked in synthesis.")
    await asyncio.sleep(0.02)
    await asyncio.wait_for(synth.interrupt("user_cancel"), timeout=1.5)
    gate.set()
    assert synth.last_outcome == "user_cancel"
    assert synth.speaking is False
    assert len(resources._reservations) == 0  # noqa: SLF001

    # Scenario 5 & 8: Cancellation during playback + repeated interruption idempotency
    synth._engine._voice = _SimPiperVoice(chunks=10, delay=0.01)  # type: ignore[attr-defined]  # noqa: SLF001
    await synth.speak("Cancel during playback.")
    await _wait_until(lambda: len(io.played) >= 1)
    await asyncio.wait_for(synth.interrupt("user_cancel"), timeout=1.5)
    await asyncio.wait_for(synth.interrupt("user_cancel"), timeout=1.5)
    await asyncio.wait_for(synth.interrupt("barge_in"), timeout=1.5)
    assert synth.speaking is False
    assert len(resources._reservations) == 0  # noqa: SLF001
    await asyncio.wait_for(voice.close(), timeout=1.5)


@pytest.mark.asyncio
async def test_e2e_producer_failure_playback_failure_and_shutdown_with_queued_work(
    tmp_path,
) -> None:
    # Scenario 6: Producer failure while consumer is waiting
    _, _, _, _, res1, _, _, synth1, voice1 = _build_env(
        tmp_path, voice_model=_SimPiperVoice(chunks=5, fail_after=1)
    )
    await synth1.speak("Will fail synthesis.")
    await _wait_until(lambda: synth1.last_outcome == "synthesis_failed")
    assert len(res1._reservations) == 0  # noqa: SLF001
    await asyncio.wait_for(voice1.close(), timeout=1.5)

    # Scenario 7: Playback device failure
    _, _, _, _, res2, _, _, synth2, voice2 = _build_env(
        tmp_path, io=_SimAudioIO(fail_write=True)
    )
    await synth2.speak("Will fail playback.")
    await _wait_until(lambda: synth2.last_outcome == "playback_failed")
    assert len(res2._reservations) == 0  # noqa: SLF001
    await asyncio.wait_for(voice2.close(), timeout=1.5)

    # Scenario 9 & 11: Shutdown while work is queued
    _, _, _, _, res3, _, _, synth3, voice3 = _build_env(
        tmp_path,
        io=_SimAudioIO(write_delay=0.02),
        voice_model=_SimPiperVoice(chunks=8, delay=0.01),
    )
    await synth3.speak("First queued.")
    await synth3.speak("Second queued.")
    await synth3.speak("Third queued.")
    await asyncio.sleep(0.02)
    await asyncio.wait_for(voice3.close(), timeout=1.5)
    assert synth3.speaking is False
    assert len(res3._reservations) == 0  # noqa: SLF001
