# Tools & Automation

JARVIS exposes local system capabilities through `ToolRegistry` (`src/jarvis/tools/registry.py`) and enforces strict permission, allowlist, approval, and sandbox controls before execution.

---

## Built-In Tool Modules (`src/jarvis/tools/`)

| Module | Capability |
| :--- | :--- |
| `filesystem.py` | Scoped file reading/inspection tools |
| `system.py` | Safe system inspection & allowlisted actions |
| `clipboard.py` | Clipboard read/write helpers |
| `telemetry.py` | CPU/RAM/system telemetry (enhanced when `psutil` extra is installed) |
| `web.py` | SSRF-hardened `web.search` (DuckDuckGo / optional SearXNG) and `web.fetch` (`trafilatura`) |

---

## Web Tools (`web.search` and `web.fetch`)

- **Classification & Governance:** Both `web.search` and `web.fetch` are classified as `ToolRiskLevel.READ_ONLY`, `Capability.NETWORK`, `SandboxProfile.NETWORK_UNTRUSTED`, `AuditLevel.STANDARD` (`schema_version = "2.0"`), registered by `CoreEngine._build_tools()`, and executed through `ExecutionSandbox`.
- **Search Providers:** DuckDuckGo (`ddgs`) is the default out-of-the-box search provider (`web_search_provider = "duckduckgo"`). SearXNG is preferred when `web_searxng_url` is explicitly configured (`http://` or `https://`, no embedded credentials). Unavailability raises a clear tool error rather than silently switching providers.
- **Fetch & Extraction:** `web.fetch` uses `httpx` with strict timeouts (`web_fetch_timeout_seconds = 10.0`), response size limits (`web_fetch_max_bytes = 1_048_576`), extracted character limits (`web_fetch_max_text_chars = 20_000`), allowed web content types only, and `trafilatura` extraction.
- **SSRF Protections:** `web.fetch` allows only `http`/`https`, rejects embedded credentials and `localhost`/`.local` hostnames, blocks private/loopback/link-local/multicast/reserved IPs, validates DNS before connecting, pins the resolved IP to prevent DNS rebinding, disables proxies (`trust_env=False`), and revalidates every redirect hop.
- **Untrusted Content & Privacy:** All search results and fetched pages carry `provenance.untrusted = True` and `untrusted_content_warning`. Optional summarization in `web.search` runs only through a local provider (`ollama`) and never sends web content to Groq or any cloud LLM.

---

## Execution Pipeline

1. **Tool Input Validation:** Inputs are validated against typed `models.py` schemas.
2. **Permission & Allowlist Check:** `PermissionPolicy` (`RiskLevel`, `Capability`) and `CommandAllowlist` evaluate the requested action.
3. **Fail-Closed Approval:** Sensitive or high-risk actions require a single-use `ApprovalGrant` from `ApprovalService` (`src/jarvis/security/approval.py`), bound by SHA-256 fingerprint (`approval_timeout_seconds=30.0`).
4. **Sandboxed Execution:** `ExecutionSandbox` (`src/jarvis/security/sandbox.py`) enforces bounded execution and an `auto_kill_switch_threshold`.
5. **Append-Only Audit:** Every execution decision and outcome is redacted and recorded by `AuditService`.

See [Permissions & Approvals](../security/PERMISSIONS_AND_APPROVALS.md) for security details.
