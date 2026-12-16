"""PostgreSQL backup & restore round-trip test strictly against jarvis_test."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from sqlalchemy.engine import make_url

from jarvis.database.backup import create_backup, restore_backup

pytestmark = pytest.mark.usefixtures("migrated_database")

_TEST_DB_URL = os.environ.get(
    "JARVIS_TEST_DATABASE_URL",
    "postgresql+asyncpg://jarvis:jarvis@localhost:5433/jarvis_test",
)


def _assert_jarvis_test_target(cmd: list[str]) -> tuple[str, str]:
    url = make_url(_TEST_DB_URL)
    if url.database != "jarvis_test":
        raise RuntimeError(f"Refusing non-test database: {url.database!r}")
    tool = cmd[0]
    if tool == "pg_dump":
        db_name = cmd[-1]
    elif tool == "pg_restore":
        db_name = cmd[cmd.index("--dbname") + 1]
    else:
        raise RuntimeError(f"Unsupported pg runner tool: {tool!r}")
    if db_name != "jarvis_test":
        raise RuntimeError(f"Refusing non-test database argument: {db_name!r}")
    return tool, db_name


def _docker_container_running(name: str = "jarvis-db") -> bool:
    if shutil.which("docker") is None:
        return False
    proc = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", name],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip().lower() == "true"


def _emit_sanitized_pg_output(
    tool: str, proc: subprocess.CompletedProcess[bytes], env: dict[str, str]
) -> None:
    """Write sanitized stdout/stderr on non-zero pg_dump/pg_restore exit."""
    secret = env.get("PGPASSWORD", "")

    def _scrub(raw: bytes | str | None) -> str:
        if not raw:
            return ""
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        if secret:
            text = text.replace(secret, "***")
        return text.strip()

    out = _scrub(proc.stdout)
    err = _scrub(proc.stderr)
    if out:
        print(f"[{tool} stdout]\n{out}", file=sys.stderr)
    if err:
        print(f"[{tool} stderr]\n{err}", file=sys.stderr)


def _docker_pg_runner(
    cmd: list[str],
    env: dict[str, str],
    *,
    use_docker: bool | None = None,
) -> int:
    """Run pg_dump/pg_restore via local jarvis-db container or host tools in CI."""
    tool, db_name = _assert_jarvis_test_target(cmd)
    docker_mode = (
        _docker_container_running("jarvis-db") if use_docker is None else use_docker
    )
    if not docker_mode:
        if shutil.which(tool) is None:
            raise RuntimeError(f"Required PostgreSQL client tool not found: {tool}")
        proc = subprocess.run(cmd, env=env, capture_output=True, check=False)
        if proc.returncode != 0:
            _emit_sanitized_pg_output(tool, proc, env)
        return int(proc.returncode)

    if tool == "pg_dump":
        file_idx = cmd.index("--file") + 1
        host_file = Path(cmd[file_idx])
        proc = subprocess.run(
            [
                "docker",
                "exec",
                "jarvis-db",
                "pg_dump",
                "-U",
                "jarvis",
                "--format",
                "custom",
                db_name,
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            _emit_sanitized_pg_output(tool, proc, env)
            return proc.returncode
        host_file.write_bytes(proc.stdout)
        return 0

    host_file = Path(cmd[-1])
    proc = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "jarvis-db",
            "pg_restore",
            "-U",
            "jarvis",
            "--clean",
            "--if-exists",
            "--dbname",
            db_name,
        ],
        input=host_file.read_bytes(),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        _emit_sanitized_pg_output(tool, proc, env)
    return int(proc.returncode)


async def test_backup_and_restore_round_trip_jarvis_test_only(
    db_service, tmp_path: Path
) -> None:
    url = make_url(_TEST_DB_URL)
    assert url.database == "jarvis_test"

    backup_dir = tmp_path / "backups"
    result = create_backup(
        database_url=_TEST_DB_URL,
        output_dir=backup_dir,
        retention=5,
        schema_revision="0003_agent_runtime",
        encrypt=False,
        runner=_docker_pg_runner,
    )
    assert result.backup_path.exists()
    assert result.size_bytes > 0

    restored = restore_backup(
        backup_path=result.backup_path,
        target_database_url=_TEST_DB_URL,
        confirm=True,
        expected_schema_revision="0003_agent_runtime",
        runner=_docker_pg_runner,
    )
    assert restored["target_database"] == "jarvis_test"
    assert restored["restored"] is True
    assert await db_service.health_check() is True


def test_docker_pg_runner_docker_mode_uses_jarvis_db_and_validates_db(
    monkeypatch, tmp_path: Path
) -> None:
    recorded: list[list[str]] = []
    out_file = tmp_path / "dump.bak"

    def _fake_run(cmd: list[str], **_kwargs):
        recorded.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"PGDMP_BYTES", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    rc = _docker_pg_runner(
        ["pg_dump", "--file", str(out_file), "jarvis_test"],
        {"PGPASSWORD": "jarvis"},
        use_docker=True,
    )
    assert rc == 0
    assert out_file.read_bytes() == b"PGDMP_BYTES"
    assert recorded[0][:4] == ["docker", "exec", "jarvis-db", "pg_dump"]

    with pytest.raises(RuntimeError, match="non-test database"):
        _docker_pg_runner(
            ["pg_dump", "--file", str(out_file), "jarvis"],
            {"PGPASSWORD": "jarvis"},
            use_docker=True,
        )


def test_docker_pg_runner_host_mode_uses_pg_tools_and_validates_db(
    monkeypatch, tmp_path: Path
) -> None:
    recorded: list[tuple[list[str], dict[str, str] | None]] = []
    dump_file = tmp_path / "ci.bak"
    dump_file.write_bytes(b"DATA")

    monkeypatch.setattr(shutil, "which", lambda tool: f"/usr/bin/{tool}")

    def _fake_run(cmd: list[str], **kwargs):
        recorded.append((cmd, kwargs.get("env")))
        assert "shell" not in kwargs or kwargs["shell"] is False
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    rc = _docker_pg_runner(
        ["pg_restore", "--dbname", "jarvis_test", str(dump_file)],
        {"PGPASSWORD": "jarvis"},
        use_docker=False,
    )
    assert rc == 0
    assert recorded[0][0] == ["pg_restore", "--dbname", "jarvis_test", str(dump_file)]
    assert recorded[0][1] == {"PGPASSWORD": "jarvis"}

    monkeypatch.setattr(shutil, "which", lambda _tool: None)
    with pytest.raises(RuntimeError, match="not found"):
        _docker_pg_runner(
            ["pg_dump", "--file", str(dump_file), "jarvis_test"],
            {"PGPASSWORD": "jarvis"},
            use_docker=False,
        )
