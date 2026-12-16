# JARVIS Phase-Based GitHub Workflow

This document defines the branching, verification, publication, and CI/CD workflow for **JARVIS** (`https://github.com/Tharuntamilmani/Jarvis-trial`).

---

## 1. Branching Strategy

- `main`: Protected branch containing accepted, CI-verified JARVIS implementations.
- `phase/phase-01-core-foundations`: Phase 1 — Core Speed, Web & Governance Foundations
- `phase/phase-02-extensibility-context`: Phase 2 — Extensibility & Context
- `phase/phase-03-desktop-automation`: Phase 3 — Windows Desktop & Developer Automation
- `phase/phase-04-multimodal-intelligence`: Phase 4 — Multimodal Intelligence
- `phase/phase-05-mobile-connectivity`: Phase 5 — Mobile & Remote Connectivity
- `phase/phase-06-contextual-interface`: Phase 6 — Dynamic Island & Contextual Interface
- `phase/phase-07-autonomy-productivity`: Phase 7 — Autonomy & Productivity
- `phase/phase-08-recovery-release`: Phase 8 — Recovery, Release & Final Hardening

### Branching Rules

1. Never overwrite existing branches or force-push (`--force` / `--force-with-lease` on shared history).
2. Never rewrite existing Git history (`rebase`, `reset --hard`, `clean -fd`).
3. Never commit `.env`, DPAPI credentials, keys, database dumps, local model weights, recordings, or screenshots.
4. Never commit or push a phase without explicit user approval.

---

## 2. Phase Completion & Publication Lifecycle

1. **Stage A — Implementation:** Complete all components of the authorized phase locally. Do not publish partial components.
2. **Stage B — Verification:** Run Ruff lint, Ruff format check, `tests/unit`, `tests/ui`, `tests/security`, and `tests/integration` (isolated `jarvis_test` DB) and confirm documentation updates.
3. **Stage C — Phase Completion Report:** Present changed files, exact test results, security verification, and known limitations. Wait for explicit acceptance and publication approval.
4. **Stage D — GitHub Publication (after explicit approval):**
   - Inspect `git status` and `git diff` to verify only phase-scoped, secret-free files are staged.
   - Create or switch safely to `phase/phase-NN-<name>`.
   - Commit using:
     `feat(phase-N): complete <phase-name> implementation`
   - Push the phase branch to `origin` and open a Pull Request targeting `main`.
5. **Stage E — CI Verification:** Confirm the remote branch, pushed commit SHA, and GitHub Actions check status. Never auto-merge; wait for explicit approval before merging into `main`.

---

## 3. GitHub Actions CI Checks (`.github/workflows/ci.yml`)

Triggered on `pull_request` (`main`), `push` (`main`, `phase/**`), and `workflow_dispatch` with `permissions: contents: read` and pinned action SHAs:

1. **`windows-desktop-and-unit` (`windows-latest`, Python 3.12):**
   - `python -m ruff check .`
   - `python -m ruff format --check src tests`
   - `python -m pytest tests/unit tests/ui tests/security -q --tb=short` (with `QT_QPA_PLATFORM=offscreen`)
   - `python -m pytest tests/integration/test_windows_context_live.py -v --tb=short` (real Win32 `SetWinEventHook` / probe verification)
2. **`postgres-integration` (`ubuntu-latest` + `pgvector/pgvector:pg16` service on port `5433`):**
   - Verifies `pg_isready`, `current_database() == 'jarvis_test'`, `vector` extension, and `alembic` migration to `head`.
   - Runs `python -m pytest tests/integration --ignore=tests/integration/test_windows_context_live.py -v --tb=short` against isolated `jarvis_test` (only opt-in live external service tests `test_groq_live.py` and `test_ollama_live.py` skip).

---

## 4. Required Repository Settings (`main` Branch Protection)

Configure in GitHub **Settings → Branches → Branch protection rules** for `main`:

- Require a pull request before merging.
- Require status checks to pass before merging:
  - `Windows Desktop, Lint, Unit, UI & Security`
  - `PostgreSQL 16 + pgvector Integration`
- Require branches to be up to date before merging.
- Disallow force pushes and branch deletions.

---

## 5. Troubleshooting Failed CI Runs

1. Inspect the failing job log in GitHub Actions or via `gh run view <run-id> --log-failed`.
2. Reproduce locally using the exact CI command (`ruff`, `pytest tests/unit tests/ui tests/security`, or `pytest tests/integration` against `jarvis_test`).
3. Fix the defect on the phase branch, re-run local verification, commit, and push cleanly.

---

## 6. Recovering From a Failed Push Without Losing Local Work

- **Auth / network failure:** Your local commit and working tree remain intact. Refresh `gh auth status` or credentials and re-run `git push -u origin <phase-branch>`.
- **Remote branch ahead:** Never force-push. Inspect `git fetch origin` and `git log --oneline --graph --decorate -n 10` before deciding on a non-destructive merge.
- **Uncommitted work:** Never run `git reset --hard` or `git clean -fd`. Use `git status` and `git diff` to inspect changes safely.
