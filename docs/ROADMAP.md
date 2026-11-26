# JARVIS — Development Roadmap

Rules that apply to every phase:

- One phase at a time; no early implementation of future-phase features.
- Tests written with the code they cover; all tests must pass before a phase
  is considered done.
- Architectural changes are explained before they are made.
- Working modules are never rewritten without need.

See [JARVIS-development-plan](../JARVIS-development-plan) for full step-level
tables, dependency graphs, and verification gates.

---

## Foundation Phases (1.0.0)

- **Phase 1 — Native Desktop Foundation:** ✅ **Implemented**
  (`main.py`, `core/`, `config/`, `database/` `0001_baseline`, `security/`
  primitives, `desktop/` HUD/Workspace/Floating/Tray).
- **Phase 2 — Intelligence & Durable Conversations (Stages 2.1–2.8):** ✅ **Implemented**
  (`LLMRouter`, Ollama, Groq, `ConsentManager`, `CloudPayload`, `ChatService`,
  `ConversationService` `0002_conversation_persistence`, `ChatController`,
  `HistoryView`).
- **Phase 3 — Six-Tier Memory & Local RAG:** ✅ **Implemented**
  (`WorkingMemory`, `ShortTermMemory`, `ConversationMemory`, `LongTermMemoryStore`
  with `pgvector` HNSW, `OllamaEmbeddingProvider`, `LocalDocumentIndexer`,
  `MemoryView`). PDF/Office ingestion & RAG tool exposure deferred to Phase 10.
- **Phase 4 — Autonomous Agents, Planner & Scheduler:** ⚠️ **Partially Implemented**
  (`AgentManager`, `AgentRunStore` `0003_agent_runtime`, `TaskPlanner`,
  `TaskScheduler`, built-in agents, `AgentsView`). `coding`/`productivity`
  registration in `CoreEngine` and `ExecutionSandbox` tool-calling loop
  deferred to Phase 9.
- **Phase 5 — Voice & Audio Interaction:** ✅ **Implemented**
  (`SoundDeviceAudioIO`, `EnergyVAD`, `FasterWhisperSTT`, `OpenWakeWordEngine`,
  `PiperTTSEngine`, `VoiceService`, `VoiceController`, `OrbWidget`).
- **Phase 6 — Vision, Local Biometrics & Gestures:** ✅ **Implemented**
  (`OpenCVCameraIO`, `InsightFaceRecognizer`, `MediaPipeGestureEngine`,
  `VisionService`, DPAPI `BiometricStore`, `VisionController`). Opt-in,
  disabled by default.
- **Phase 7 — Tools, Execution Sandbox & Security UI:** ⚠️ **Partially Implemented**
  (`ToolRegistry`, `ExecutionSandbox`, `ApprovalService`, `AuditService`,
  `SecurityController`, `SecurityView`, `ApprovalOverlay`, `telemetry`,
  `clipboard`, `filesystem`, `system`). `filesystem`/`system` runtime
  registration in `CoreEngine`, default Windows screenshot/OCR backend,
  persisted `PermissionPolicy`, and 4-tier risk model deferred to Phase 9/11.
- **Phase 8 — Settings, Windows Integration, Backups & Packaging:** ⚠️ **Partially Implemented**
  (`SettingsView`, `GlobalHotkeyManager`, `TrayService`, `WindowsIntegration`,
  `SingleInstanceLock`, `CrashRecoveryManager`, `DiagnosticsService`,
  `backup_db.py`, `restore_db.py`, `packaging/build_windows.py --verify-only`).
  Full PyInstaller `.exe` bundle and clean-machine Windows 11 smoke test
  pending.

---

## Next-Generation Computer Operator Roadmap (Phases 9–16)

- **Phase 9 — Release Completion, Tool-Calling Loop & Permission Model Hardening** *(Current Target)*
  Complete Phase 8 `.exe` smoke test; wire `filesystem`/`system` tools and
  `coding`/`productivity` agents into `CoreEngine`; connect `ChatService` and
  `AgentManager` to `ExecutionSandbox`; upgrade to 4-tier risk model and
  default-deny operator capabilities with persisted `PermissionPolicy`.
- **Phase 10 — Safe Filesystem Operator (`src/jarvis/system/filesystem/`)**
  Scoped editing/patching, reversible trash/staging, safe archive extraction
  (Zip-Slip/symlink/TOCTOU defenses), and PDF/Office RAG ingestion.
- **Phase 11 — Screen Awareness & Local VLM/OCR (`src/jarvis/system/computer/`)**
  In-memory Windows screen capture (`screen:capture`, default-deny), local
  OCR + Ollama VLM screen inspection, active window metadata, zero cloud leakage.
- **Phase 12 — Windows Application & Desktop Automation (`src/jarvis/system/windows/` & `computer/`)**
  Window management, Windows UI Automation (UIA) tree inspection/invoke
  (`ui:automation`), and default-deny mouse/keyboard synthesis (`input:control`)
  respecting UIPI/UAC boundaries.
- **Phase 13 — Developer Operator Workflows (`src/jarvis/system/developer/`)**
  Project analysis, allowlisted test/lint/build runners, and approval-gated
  Git workflows.
- **Phase 14 — Controlled Browser & External Integrations (`src/jarvis/system/browser/`)**
  Isolated local browser automation (`browser:automation`, default-deny) with
  domain allowlists and zero unapproved cloud leakage.
- **Phase 15 — Multi-Step Operator Planning, Verification & Proactive Assistance**
  Plan-act-verify-recover loops across `TaskPlanner` and `ExecutionSandbox`,
  plus rule-based proactive Windows notifications.
- **Phase 16 — Unified Cinematic Native Desktop Experience**
  HUD live operator telemetry & action feed, Workspace operator inspector, and
  Floating quick-operator bar.
