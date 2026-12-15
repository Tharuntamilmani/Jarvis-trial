# JARVIS AI — MASTER DEVELOPMENT INSTRUCTIONS

## 1. PROJECT VISION

Build JARVIS, a local-first, intelligent Windows 11 AI computer operator
with natural conversation, contextual memory, visual awareness, and
controlled system autonomy.

Jarvis must be a native desktop application.

It must not be a web-based application.

## 2. STRICT ARCHITECTURE RULES

- Native Windows desktop application only.
- Use Python 3.12.
- Use PySide6 for the complete UI.
- Use Qt Widgets and custom painting.
- Use QSS for styling.
- Use QPropertyAnimation for animations.
- Use asyncio and qasync for asynchronous operations.
- Use internal Python interfaces for module communication.
- Use an asynchronous event bus.
- Keep business logic independent of the UI.

STRICTLY PROHIBITED:
- Next.js
- React
- HTML frontend
- Browser-based dashboards
- FastAPI
- Flask
- Electron
- WebView-based application interfaces

Do not introduce a web server as the internal
communication layer.

## 3. DESKTOP INTERFACE

Implement three interface modes:

A. FULL-SCREEN HUD
- Futuristic JARVIS interface.
- Animated central AI visualization.
- Voice activity visualization.
- System monitoring.
- Notifications.
- Agent activity.

B. PREMIUM WORKSPACE
- Chat interface.
- Conversation history.
- Memory management.
- Agent management.
- Settings.
- Model selection.
- Activity history.

C. FLOATING ASSISTANT
- Always-on-top compact window.
- Animated assistant orb.
- Voice activation.
- Quick text commands.
- Expand and minimize controls.

All three modes must use the same application
state and core services.

## 4. TECHNOLOGY STACK

- Python 3.12
- PySide6
- qasync
- asyncio
- SQLAlchemy
- PostgreSQL
- pgvector
- Ollama
- Qwen3 8B
- Groq
- faster-whisper
- Piper TTS
- OpenWakeWord
- OpenCV
- InsightFace
- MediaPipe
- PyInstaller

Install dependencies progressively.

## 5. CORE ARCHITECTURE

Separate modules into:

- Core engine (`src/jarvis/core/`)
- Configuration (`src/jarvis/config/`)
- Intelligence (`src/jarvis/intelligence/`)
- Conversations (`src/jarvis/conversations/`)
- Memory (`src/jarvis/memory/`)
- Agents (`src/jarvis/agents/`)
- Voice (`src/jarvis/voice/`)
- Vision (`src/jarvis/vision/`)
- Tools (`src/jarvis/tools/`)
- System operator (`src/jarvis/system/`: `filesystem/`, `computer/`, `windows/`, `developer/`, `browser/` — planned Phases 10–14)
- Security (`src/jarvis/security/`)
- Monitoring & diagnostics (`src/jarvis/monitoring/`)
- Database (`src/jarvis/database/`)
- Desktop interface (`src/jarvis/desktop/`)

Backend modules (everything outside `src/jarvis/desktop/`) must NEVER import PySide6.

The desktop interface must communicate with
core services through defined interfaces and events.

All consequential system operator actions must flow through the single
centralized execution pipeline (`ToolRegistry` → `ExecutionSandbox` →
`PermissionPolicy` → `CommandAllowlist` → `ApprovalService` →
`AuditService` → `KillSwitchService`). Never introduce duplicate
authorization, audit, or execution systems.

## 6. AI INTELLIGENCE

- Ollama is the primary local LLM provider.
- Groq is the cloud fallback provider.
- Implement a unified model interface (`LLMRouter`).
- Support model selection and streaming responses.
- Handle provider timeouts and failures.
- Groq receives ONLY `JARVIS_SYSTEM_PROMPT` and the current user message
  (2 messages total). Never transmit screen captures, private documents,
  file contents, RAG chunks, tool outputs, biometrics, or hidden context
  to Groq.
- Cloud fallback requires per-request, SHA-256 fingerprint-bound,
  expiring user consent.

## 7. MEMORY

Use PostgreSQL and pgvector.

Support:
- Working memory
- Short-term memory
- Long-term semantic memory
- Episodic memory
- Conversation history
- Semantic retrieval
- User preferences
- Opt-in local document RAG (local-only, never sent to cloud)

## 8. SECURITY

- Never hardcode API keys; use Win32 DPAPI (`CredentialStore`) and environment variables for non-secret config.
- Protect sensitive user information; no raw camera, audio, screen, or biometric persistence by default.
- Require fingerprint-bound, expiring explicit approval (`ApprovalService`) for consequential computer actions.
- Default-deny for dangerous and operator capabilities (`screen:capture`, `ui:automation`, `input:control`, `browser:automation`).
- Never execute arbitrary generated shell commands or unrestricted generated Python.
- Keep append-only audit logs (`AuditService`: PostgreSQL `audit_log` + JSONL) for execution actions.
- Support kill-switch (`KillSwitchService`) cancellation across every execution subsystem.
- Validate all tool inputs against typed `ToolSpec` schemas.
- Respect Windows UIPI and UAC boundaries; never silently elevate to administrator.
- Archive extraction and bulk filesystem operations must defend against path traversal (Zip-Slip), symlink/junction entries, and TOCTOU races.
- Never execute permanent deletion or uncontrolled mouse/keyboard automation without explicit approval.

## 9. DEVELOPMENT RULES

- Analyze before implementation.
- Implement one phase at a time per `JARVIS-development-plan`.
- Use modular, maintainable code.
- Add Python type hints.
- Write unit and integration tests (use isolated `jarvis_test` DB, never `jarvis` dev DB).
- Avoid unnecessary dependencies.
- Never rewrite working modules unnecessarily.
- Do not delete files without approval.
- Explain architectural changes before making them.
- Report changed files and test results.

## 10. CURRENT DEVELOPMENT PHASE

Phases 1–8 (`1.0.0` foundation) are implemented in code, with:
- Phases 1, 2, 3, 5, 6: Implemented and verified.
- Phase 4 (Agents): Orchestration/Planner/Scheduler implemented; tool-calling action loop pending Phase 9.
- Phase 7 (Tools & Security): `ExecutionSandbox`, `ToolRegistry`, `ApprovalService`, `AuditService`, `SecurityView`, `telemetry`, and `clipboard` wired; `filesystem`/`system` runtime registration and 4-tier permission hardening pending Phase 9.
- Phase 8 (Release & Packaging): Code and `--verify-only` complete; PyInstaller `.exe` bundle and clean-machine Windows 11 smoke test pending.

**Current Target:** Complete Phase 8 release verification and execute **Phase 9** (Release Completion, Tool-Calling Loop & Permission Model Hardening) per `JARVIS-development-plan`.

Do not begin implementing Phase 10+ operator modules until Phase 9 passes its verification gate.
