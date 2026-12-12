"""Gate subprocesses must not inherit ambient secrets (C-01 regression)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from repocraft.craft import _gate_env, _run_gate


def test_gate_env_excludes_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPOCRAFT_TEST_SECRET", "hunter2")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    env = _gate_env()
    assert "REPOCRAFT_TEST_SECRET" not in env
    assert "OPENAI_API_KEY" not in env


def test_gate_child_cannot_see_secret_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("REPOCRAFT_TEST_SECRET", "hunter2")
    code = (
        "import os; print('LEAKED' if os.environ.get('REPOCRAFT_TEST_SECRET') "
        "else 'CLEAN')"
    )
    completed = _run_gate(
        [sys.executable, "-c", code], cwd=tmp_path, timeout=30
    )
    assert completed.returncode == 0
    assert "CLEAN" in completed.stdout
    assert "hunter2" not in completed.stdout
    assert os.environ["REPOCRAFT_TEST_SECRET"] == "hunter2"
