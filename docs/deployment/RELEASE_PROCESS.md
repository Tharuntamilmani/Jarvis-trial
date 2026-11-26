# Release Process

Release readiness for JARVIS 1.0.0 follows four gates: database integration, hardware/OS acceptance, clean-machine packaging, and security/lint verification.

---

## 1.0.0 Release Gate Status

| Gate | Status | Evidence |
| :--- | :--- | :--- |
| **PostgreSQL `jarvis_test` Integration** | **Passed** | `562 passed, 0 failed, 2 skipped` (`tests/integration/test_groq_live.py` opt-in cloud quota tests skipped unless `JARVIS_RUN_GROQ_LIVE=1`) |
| **Static Lint** | **Passed** | `ruff check .` passed with 0 errors |
| **Windows Packaging Dry-Run** | **Passed** | `python packaging/build_windows.py --verify-only` passed |
| **Hardware & Windows 11 Probes** | **Automated Probes Passed; Manual Checklist Pending** | Live probes verified OS (`Windows-11-10.0.26200-SP0`), display (`1536x864` DPR `1.25`), 28 audio devices, 1 camera (`is_open: False` after probe), Win32 mutex, `RegisterHotKey`, and `HKCU\...\Run` |
| **PyInstaller `.exe` Build & Local Smoke** | **Passed (Dev Machine)** | `python packaging/build_windows.py` built `dist/JARVIS/JARVIS.exe`; `audit_dist_bundle` clean; normal, `--safe-mode`, and single-instance lock verified against `jarvis_test` |
| **Clean-Machine Windows 11 & Interactive Tray-Quit** | **Pending External Verification** | Separate clean Windows 11 machine/VM and interactive tray → Quit manual check required (see checklist below) |

---

## Release Checklist Commands (PowerShell)

```powershell
# 1. Lint
python -m ruff check .

# 2. Full test suite against isolated jarvis_test
$env:JARVIS_TEST_DATABASE_URL = "postgresql+asyncpg://jarvis:jarvis@127.0.0.1:5433/jarvis_test"
python -m pytest tests -v

# 3. Packaging verification & build
python packaging/build_windows.py --verify-only
python packaging/build_windows.py
```

---

## Database Deployment & Migration Strategy

`JARVIS.exe` intentionally excludes `.env`, `secrets/`, `biometrics/`, `logs/`, `database/backups/`, `alembic.ini`, and `database/migrations/` (`datas=[]` in `packaging/jarvis.spec`). Database schema creation and upgrades are **never** run automatically on executable startup; they are explicitly controlled outside the executable.

### Deployment Resource Policy

| Resource | Treatment | Rationale |
| :--- | :--- | :--- |
| `.env` | **Never bundle** | Contains machine-local configuration; must be configured per host or via `JARVIS_*` env vars |
| API keys & secrets (`secrets/`) | **Never bundle** | Stored per-user via Win32 DPAPI (`CredentialStore`) |
| Biometric data (`biometrics/`, `*.bio.bin`) | **Never bundle** | User-specific; never shipped in release artifacts |
| Logs & backups (`logs/`, `database/backups/`, `*.dump`) | **Never bundle** | Runtime/operational data |
| `.env.example` | **Optional reference** | Non-secret template for configuring `JARVIS_DATABASE_URL`, `JARVIS_LOG_DIR`, etc. |
| `alembic.ini`, `database/migrations/`, `database/init/01_extensions.sql`, `scripts/setup_db.py` | **Deployment tooling (outside `.exe`)** | Keeps schema changes explicit, auditable, and independent of application launch |

### Fresh Installation Procedure

1. **Provision PostgreSQL 16 + pgvector** (native Windows PostgreSQL or `docker compose -f database/docker-compose.yml up -d`).
2. **Initialize extensions** (if not using the Docker init script): execute `database/init/01_extensions.sql` (`CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pgcrypto;`).
3. **Set database URL** (do not hardcode credentials in source):
   ```powershell
   $env:JARVIS_DATABASE_URL = "postgresql+asyncpg://jarvis:<password>@127.0.0.1:5433/jarvis"
   ```
4. **Create database and apply Alembic migrations:**
   ```powershell
   python scripts/setup_db.py
   ```
   *(This creates the target database if absent without overwriting an existing one, then runs `alembic upgrade head`.)*
5. **Configure cloud API keys (optional):** run `python scripts/import_groq_key.py` or enter credentials in Settings (persisted via Win32 DPAPI).
6. **Launch `JARVIS.exe`** from the extracted `dist/JARVIS/` folder.

### Upgrade Procedure

1. **Shut down JARVIS** cleanly via **System Tray → Quit JARVIS**.
2. **Take a mandatory pre-upgrade backup:**
   ```powershell
   python scripts/backup_db.py
   ```
   Verify the `.dump` / `.dump.enc` artifact was written to `database/backups/` before proceeding.
3. **Apply schema migrations:**
   ```powershell
   alembic upgrade head
   ```
4. **Deploy the new `dist/JARVIS/` bundle** and launch `JARVIS.exe`.

### Backup & Recovery Procedure

- **Backup:** `python scripts/backup_db.py` creates a PostgreSQL dump in `database/backups/`.
- **Restore / Migration Failure Recovery:** If an upgrade fails, stop `JARVIS.exe`, inspect `alembic current` / `alembic history`, and restore the pre-upgrade snapshot with:
  ```powershell
  python scripts/restore_db.py --file database/backups/<backup-file>
  ```
  Then re-deploy the previous `dist/JARVIS/` release.

---

## Clean-Machine Windows 11 Manual Verification Checklist

Run these steps on a **separate Windows 11 machine or clean VM** with no Python dev environment or source checkout:

1. Copy `dist/JARVIS/` to a clean directory (e.g. `C:\Program Files\JARVIS\` or `C:\JARVIS\`).
2. Ensure PostgreSQL 16 + pgvector is reachable and initialized via the Fresh Installation Procedure above, and set `JARVIS_DATABASE_URL` (e.g. `postgresql+asyncpg://jarvis:<password>@127.0.0.1:5433/jarvis`).
3. Launch `JARVIS.exe --safe-mode`; confirm startup completes without missing DLL/Qt plugin errors.
4. Quit via **System Tray → Quit JARVIS**; confirm the process exits cleanly.
5. Launch `JARVIS.exe` normally; confirm **Workspace**, **HUD** (`Ctrl+Shift+J` or tray menu), and **Floating Assistant** (`Ctrl+Shift+F` or tray menu) render and switch cleanly.
6. Close the Workspace window; confirm the process stays alive in the system tray.
7. Launch a second `JARVIS.exe`; confirm it exits with code `1` (single-instance lock).
8. Click **System Tray → Quit JARVIS**; confirm clean exit, DB pool disposal, and successful relaunch.
9. Inspect `logs/jarvis.log` for any unexpected errors or missing-resource warnings.
