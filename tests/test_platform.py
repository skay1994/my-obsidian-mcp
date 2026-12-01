import subprocess
import sys
from pathlib import Path

import pytest

import obsidian_vault_mcp
from obsidian_vault_mcp import ToolFailure, create_server

ROOT = Path(__file__).resolve().parents[1]


def test_server_fails_closed_without_secure_directory_operations(tmp_path, monkeypatch):
    monkeypatch.setattr(
        obsidian_vault_mcp,
        "_secure_dir_fd_available",
        lambda: False,
        raising=False,
    )

    with pytest.raises(ToolFailure, match="race-resistant directory operations"):
        create_server(str(tmp_path))


def test_cli_fails_closed_with_exit_code_two(tmp_path):
    code = (
        "import sys, obsidian_vault_mcp as m;"
        "m._secure_dir_fd_available=lambda: False;"
        "raise SystemExit(m.main(['--vault', sys.argv[1]]))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 2
    assert "race-resistant directory operations" in result.stderr
