# Permissions & Approvals

Tool and system-operator execution in JARVIS is governed by a single fail-closed authorization pipeline (`src/jarvis/security/`).

---

## 1. Current Runtime Pipeline (Implemented)

1. **`ToolRegistry` (`src/jarvis/tools/registry.py`):** Validates `ToolCall` against `ToolSpec` (`input_schema`, `optional_params`, `version`) and enforces `output_schema` + `max_output_bytes`. Agents are prohibited from registering or modifying tools.
2. **`PermissionPolicy` (`src/jarvis/security/permissions.py`):** Evaluates `ToolPermission(tool, risk, capabilities)` against `granted_capabilities`, `granted_tools`, and `denied_tools`.
   - Current `RiskLevel`: `SAFE`, `ELEVATED`, `DANGEROUS` (default-deny for `DANGEROUS`).
   - Current `ToolRiskLevel` (`src/jarvis/tools/models.py`): `READ_ONLY` → `SAFE`, `STATE_CHANGING` → `ELEVATED`, `DESTRUCTIVE` → `DANGEROUS`.
   - Current `Capability`: `FILESYSTEM_READ`, `FILESYSTEM_WRITE`, `PROCESS`, `NETWORK`, `SYSTEM_SETTINGS`, `CLIPBOARD`.
   - Current default policy (`PermissionPolicy.default_policy()`): grants `CLIPBOARD` only; all other capabilities are denied by default.
3. **`CommandAllowlist` (`src/jarvis/security/allowlist.py`):** Rejects arbitrary generated shell commands; only explicitly allowlisted operations are permitted when `ToolSpec.command_param` is set.
4. **`ApprovalService` (`src/jarvis/security/approval.py`):**
   - Issues a single-use, time-limited `ApprovalGrant` (`grant_ttl_seconds = 30.0`) bound to the exact `ToolCall.canonical_fingerprint()` (SHA-256 of `tool_id`, `version`, `actor_id`, `agent_run_id`, and `arguments`).
   - Fails closed on missing responder, fingerprint mismatch, kill switch, or timeout (`approval_timeout_seconds = 30.0`).
   - Surfaced in the desktop UI via `ApprovalOverlay` (`desktop/views/approval_overlay.py`).
5. **`ExecutionSandbox` (`src/jarvis/security/sandbox.py`):** Enforces bounded concurrency (`max_concurrency = 4`), timeouts, output limits, and triggers the kill switch if infrastructure failures exceed `auto_kill_switch_threshold = 3`.
6. **`AuditService` (`src/jarvis/security/audit.py`):** Redacts sensitive fields (`redact_audit_detail`) and writes an append-only record to both PostgreSQL `audit_log` (protected against `UPDATE`/`DELETE`) and `logs/audit.log` (JSONL).

---

## 2. Proposed Permission & Capability Design (Phase 9 Target)

> [!NOTE]
> The model below documents the **Phase 9 target design**. Existing runtime enums in `permissions.py` and `tools/models.py` are preserved unchanged until Phase 9 implementation begins.

### 2.1 Four-Tier Risk Classification

To distinguish reversible operator actions from sensitive mutations and irreversible destruction, `ToolRiskLevel` will evolve to four explicit tiers mapped into `PermissionPolicy`:

| Proposed `ToolRiskLevel` | Policy `RiskLevel` | Approval Rule | Examples |
|---|---|---|---|
| `READ_ONLY` | `SAFE` | Policy-controlled (no prompt if capability granted) | `fs.read`, `fs.list`, `sys.telemetry`, `git.status`, `windows.list` |
| `REVERSIBLE` | `ELEVATED` | Configurable / session-scoped or single-use approval | `fs.mkdir`, `fs.trash` (move to recycle/staging), `windows.focus`, `clipboard.write` |
| `STATE_CHANGING` | `ELEVATED` | Mandatory fingerprint-bound approval (`approval_mandatory=True`) | `fs.patch`, `sys.launch_app`, `git.commit`, `uia.invoke`, `browser.navigate` |
| `DESTRUCTIVE` | `DANGEROUS` | Default-deny capability + mandatory explicit approval | `fs.delete` (permanent), `fs.extract_overwrite`, `git.push`, `input.control`, `system.settings` |

### 2.2 Default-Deny Operator Capabilities

All new computer-operator capabilities will be **default-deny** (excluded from `PermissionPolicy.default_policy()`, requiring explicit user opt-in in `SecurityView` + per-action or bounded approval):

- `SCREEN_CAPTURE = "screen:capture"` — In-memory screen/window capture and local OCR/VLM inspection. Raw frames are never persisted to disk and never transmitted to Groq.
- `UI_AUTOMATION = "ui:automation"` — Windows UI Automation (UIA) tree inspection and element invocation, bounded by UIPI/UAC.
- `INPUT_CONTROL = "input:control"` — Mouse and keyboard synthesis; strictly rate-limited and abortable via `KillSwitchService`.
- `BROWSER_AUTOMATION = "browser:automation"` — Isolated local browser control with domain allowlisting.

### 2.3 Migration Implications

When implementing Phase 9:
1. `to_policy_risk()` in `src/jarvis/tools/models.py` must map `REVERSIBLE` → `RiskLevel.ELEVATED` (with `ToolSpec.approval_mandatory` remaining `True` unless explicitly overridden by a `ToolSpec` or policy flag for low-impact reversible actions).
2. `SecurityView` (`src/jarvis/desktop/views/security_view.py`) renders one `QCheckBox` per `Capability` enum member; adding 4 new capabilities requires wrapping the checkbox layout (e.g., `QGridLayout` / flow layout) so the Security panel remains clean.
3. `PermissionPolicy` state (currently in-memory only) must be persisted in `app_settings` via `PreferencesService` so user grants survive restarts without silently enabling default-deny capabilities.
