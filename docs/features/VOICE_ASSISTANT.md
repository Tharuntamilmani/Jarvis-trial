# Voice Assistant

The voice subsystem (`src/jarvis/voice/`) is **optional** (`pip install -e ".[voice]"`) and processes all audio locally on Windows 11.

---

## Pipeline Components

| Component | Implementation | Role |
| :--- | :--- | :--- |
| **Audio I/O** | `SoundDeviceAudioIO` (`sounddevice`) | Live microphone capture, speaker playback, device selection |
| **VAD** | `EnergyVAD` | Speech-start and speech-end detection |
| **STT** | `FasterWhisperSTT` (`faster-whisper`) | Local speech-to-text transcription |
| **Wake Word** | `OpenWakeWordEngine` (`openwakeword`) | Offline wake-word detection |
| **TTS** | `PiperTTSEngine` (`piper-tts`) & `SpeechSynthesizer` | Local speech synthesis |
| **Recovery & Diagnostics** | `VoiceRecoveryManager`, `VoiceDiagnostics` | Device disconnect handling and health reporting |

---

## Controls & Safety

- **Barge-In:** User speech during active TTS playback interrupts speech output immediately, discards queued utterances/chunks, and releases playback resources.
- **KillSwitch Integration:** `SpeechSynthesizer` subscribes to `KillSwitchTriggered` and checks `KillSwitchService.active`, immediately stopping playback, cancelling active synthesis, preventing new `speak()` calls while engaged, and distinguishing `kill_switch`, `barge_in`, `user_cancel`, `shutdown`, `completed`, `synthesis_failed`, and `playback_failed` outcomes.
- **Streaming Chunked Piper Playback:** `PiperTTSEngine` bridges `synthesize_stream_raw()` into a bounded `asyncio.Queue` (`tts_max_queue_chunks=8`, `tts_max_buffered_bytes=524_288`, `tts_chunk_bytes=8192`) so playback begins as soon as the first chunk is yielded. *Limitation:* `piper-tts` synthesizes per-sentence/clause rather than LLM-token-by-token.
- **Optional Kokoro Adapter (`kokoro_enabled = false`):** `KokoroTTSEngine` (`kokoro_onnx`) is disabled by default so Piper remains the default local TTS provider and no Kokoro model is loaded or downloaded at startup. When explicitly enabled (`tts_provider = "kokoro"`, `kokoro_enabled = true`, with local `kokoro_model_path`), it lazy-loads on first synthesis and queries `ResourceOrchestrator.select_execution_target(BackendType.ONNXRUNTIME)` (falling back to CPU when GPU execution is not verified).
- **Modes:** Supports push-to-talk, mute, and wake-word activation via `voice_controls.py` in HUD, Workspace, and Floating views.
- **Shutdown:** Cleanly releases audio streams and worker threads on `ShutdownRequested`.
- **Privacy:** Raw audio buffers are processed locally and are not logged or transmitted to cloud AI providers.
