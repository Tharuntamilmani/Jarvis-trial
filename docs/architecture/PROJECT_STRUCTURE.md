# Project Structure

Top-level layout of the JARVIS repository (verified against actual source):

```text
Jarvis/
├── main.py                         # Entry point, CLI (--safe-mode), SingleInstanceLock, qasync loop
├── pyproject.toml                  # Python >=3.12 dependencies, optional extras, pytest config
├── alembic.ini                     # Alembic migration configuration
├── .env.example                    # Safe environment configuration template
├── AGENTS.md                       # Master development & architecture rules
├── JARVIS-development-plan         # Authoritative sequential roadmap (Phases 1–16)
├── database/
│   ├── docker-compose.yml          # pgvector/pgvector:pg16 container (port 5433)
│   └── migrations/versions/        # 0001_baseline, 0002_conversation_persistence, 0003_agent_runtime
├── packaging/
│   ├── jarvis.spec                 # PyInstaller bundle specification
│   └── build_windows.py            # Windows release build & --verify-only script
├── scripts/
│   ├── setup_db.py                 # Create DB + run Alembic upgrade head
│   ├── backup_db.py                # pg_dump backup with SHA-256 manifest & optional DPAPI encryption
│   ├── restore_db.py               # Verified backup restore (--dry-run, --confirm)
│   └── import_groq_key.py          # One-time import of GROQ_API_KEY into Win32 DPAPI
├── src/jarvis/
│   ├── application.py              # JarvisApplication core wrapper
│   ├── core/                       # CoreEngine, EventBus, events, LifecycleManager, ServiceRegistry, recovery
│   ├── config/                     # Settings (JARVIS_ env) & PreferencesService (app_settings)
│   ├── database/                   # SQLAlchemy models, async DatabaseService, backup/restore
│   ├── desktop/                    # PySide6 ApplicationState, WindowManager, HUD/Workspace/Floating, tray, hotkeys
│   ├── intelligence/               # LLMRouter, OllamaClient, GroqClient, ConsentManager, CloudPayload, ChatService
│   ├── conversations/              # ConversationService, repository, durable turn reconciliation
│   ├── memory/                     # MemoryManager (6 tiers), LocalDocumentIndexer (RAG), embeddings
│   ├── agents/                     # AgentManager, TaskPlanner, TaskScheduler, built-in agents
│   ├── security/                   # DPAPI CredentialStore & BiometricStore, ApprovalService, Sandbox, AuditService
│   ├── tools/                      # ToolRegistry, ToolSpec/ToolCall, filesystem, system, clipboard, telemetry
│   ├── voice/                      # VoiceService, FasterWhisperSTT, PiperTTSEngine, EnergyVAD, OpenWakeWord
│   ├── vision/                     # VisionService, OpenCV camera, InsightFace, MediaPipe gestures
│   └── monitoring/                 # Logging setup, DiagnosticsService, StartupProfiler
├── tests/                          # Unit, Qt UI, security, and PostgreSQL integration tests
└── docs/                           # Architecture, feature, security, database, and deployment docs
```

## Planned System Operator Package (`src/jarvis/system/`, Phases 10–14)

Next-generation Windows 11 operator modules will be organized under `src/jarvis/system/` (strictly PySide6-free, registering typed `ToolSpec` + `ToolHandler` contracts in `ToolRegistry` and executing exclusively through `ExecutionSandbox`):

```text
src/jarvis/system/                  # Planned (Phases 10–14)
├── filesystem/                     # Phase 10: scoped editing, reversible trash, safe archives, PDF/RAG extraction
├── computer/                       # Phases 11–12: in-memory screen capture, local OCR/VLM, input synthesis
├── windows/                        # Phase 12: window management, UI Automation (UIA), allowlisted app control
├── developer/                      # Phase 13: project analysis, allowlisted test/build runners, Git operator
└── browser/                        # Phase 14: isolated domain-allowlisted browser automation
```

See [System Overview](SYSTEM_OVERVIEW.md), [Database Architecture](DATABASE_ARCHITECTURE.md), and [AI Architecture](AI_ARCHITECTURE.md) for subsystem details.
