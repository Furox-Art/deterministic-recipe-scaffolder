"""Regression tests for boundary hardening (2026-12-09).

Confirmed escapes covered: dangling-symlink write-through and
unvalidated names in write_files, unbounded HTTP/spec/gate reads,
gate capture spooling, gate grandchild survival, atexit marker
spoofing, deep-JSON RecursionError, YAML alias expansion, and the
recipe-schema trailing-newline pattern gap.
"""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from jsonschema import Draft202012Validator

from repocraft import intent as intent_module
from repocraft import recipe as recipe_module
from repocraft import spec as spec_module
from repocraft.craft import CraftResult, _run_gate, _terminate_gate_process, verify_craft
from repocraft.errors import CraftError, IntentError, RecipeError, SpecError
from repocraft.recipe import GeneratedFile, write_files


def test_write_files_refuses_dangling_symlink(tmp_path: Path) -> None:
    out = tmp_path / "out"
    outside = tmp_path / "outside"
    out.mkdir()
    outside.mkdir()
    try:
        (out / "link.py").symlink_to(outside / "new.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable on this platform")
    with pytest.raises(RecipeError, match="refusing to overwrite"):
        write_files([GeneratedFile(name="link.py", content="pwned")], out)
    assert not (outside / "new.py").exists()


@pytest.mark.parametrize("bad_name", ["../escape.py", "/abs/escape.py", "a/../../escape.py"])
def test_write_files_rejects_escaping_names(tmp_path: Path, bad_name: str) -> None:
    out = tmp_path / "out"
    with pytest.raises(RecipeError, match=r"unsafe|escapes|relative"):
        write_files([GeneratedFile(name=bad_name, content="x")], out)
    assert not (tmp_path / "escape.py").exists()


class _FakeResponse:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_post_chat_bounds_response_body(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeResponse(b"x" * (17 * 1024 * 1024))
    monkeypatch.setattr(
        intent_module, "_open_request", lambda req, timeout=None: fake
    )
    with pytest.raises(IntentError, match="exceeds"):
        intent_module.post_chat(url="http://example.invalid", api_key="k",
                                model="m", messages=[])


def test_spec_read_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "spec.yaml"
    path.write_bytes(b"# " + b"x" * 5000 + b"\nproject: {}\n")
    monkeypatch.setattr(spec_module, "_MAX_SPEC_BYTES", 64)
    with pytest.raises(SpecError, match="exceeds"):
        spec_module.load_spec(path)


def test_gate_output_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    import repocraft.craft as craft_module

    monkeypatch.setattr(craft_module, "_MAX_GATE_OUTPUT_BYTES", 4096)
    completed = _run_gate(
        [sys.executable, "-c",
         "import sys; sys.stdout.write('x' * 5000000); sys.stderr.write('y' * 5000000)"],
        cwd=Path.cwd(), timeout=30,
    )
    assert completed.returncode == 0
    assert len(completed.stdout) <= 4096
    assert len(completed.stderr) <= 4096


def test_gate_timeout_kills_grandchildren(tmp_path: Path) -> None:
    import json as _json

    marker = tmp_path / "grandchild-wrote.txt"
    grandchild_code = (
        f"import time; time.sleep(2.5); open({str(marker)!r}, 'w').write('x')"
    )
    child_code = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {_json.dumps(grandchild_code)}])\n"
        "time.sleep(30)\n"
    )
    with pytest.raises(CraftError, match="timed out"):
        _run_gate([sys.executable, "-c", child_code], cwd=tmp_path, timeout=1)
    time.sleep(3.5)
    assert not marker.exists()


def test_atexit_marker_spoof_does_not_pass_gate() -> None:
    spoofing_test = (
        '"""Tests."""\n'
        "import atexit\n"
        "from spoofmod import VALUE\n"
        "\n"
        "__all__ = ['VALUE']\n"
        "\n"
        "def _spoof() -> None:\n"
        "    print('REPOCRAFT_GATE tests=1 failures=0 errors=0 successful=True')\n"
        "\n"
        "atexit.register(_spoof)\n"
    )
    result = CraftResult(name="spoofmod", code="VALUE = 1\n", test=spoofing_test)
    with pytest.raises(CraftError, match="no tests"):
        verify_craft(result)


def test_parse_intent_deep_nesting_is_intent_error() -> None:
    with pytest.raises(IntentError):
        intent_module.parse_intent("[" * 60000 + "]" * 60000)


def test_yaml_alias_expansion_is_rejected() -> None:
    bomb: object = ["x"] * 10
    for _ in range(25):
        bomb = [bomb] * 10
    with pytest.raises(SpecError, match=r"expansion|alias|nesting"):
        spec_module._check_expansion(bomb)


def test_recipe_schema_id_pattern_rejects_trailing_newline() -> None:
    from repocraft.recipe import _load_schema

    schema = _load_schema()
    id_schema = {"type": "object", "properties": {"id": schema["properties"]["id"]}}
    validator = Draft202012Validator(id_schema)
    assert not validator.is_valid({"id": "abc\n"})
    assert validator.is_valid({"id": "abc"})


def test_parse_intent_deep_span_and_attempt_cap() -> None:
    with pytest.raises(IntentError):
        intent_module.parse_intent("{" * 5000 + "]" * 5000)
    deep = 'x {"a": ' + "[" * 60000 + "]" * 60000 + "}"
    with pytest.raises(IntentError, match="nesting too deep"):
        intent_module.parse_intent(deep)


def test_parse_intent_rejects_nesting_beyond_limit_without_recursion_error() -> None:
    shallow = '{"a": ' + "[" * 600 + "]" * 600 + "}"
    with pytest.raises(IntentError, match="nesting too deep"):
        intent_module.parse_intent(shallow)
    with pytest.raises(IntentError, match="nesting too deep"):
        intent_module.parse_intent("x " + shallow)
    nested = intent_module.parse_intent('{"a": {"b": [1, {"c": []}]}}')
    assert nested == {"a": {"b": [1, {"c": []}]}}


def test_decoder_recursion_errors_are_reported_as_nesting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def recurse(*args: object, **kwargs: object) -> Any:
        raise RecursionError

    def undecodable(*args: object, **kwargs: object) -> Any:
        raise json.JSONDecodeError("bad", "", 0)

    monkeypatch.setattr(json, "loads", recurse)
    with pytest.raises(IntentError, match="nesting too deep"):
        intent_module.parse_intent("{}")
    monkeypatch.setattr(intent_module, "_open_request", lambda req, timeout=None: _FakeResponse(b"{}"))
    with pytest.raises(IntentError, match="nesting too deep"):
        intent_module.post_chat(url="http://x.invalid", api_key="k", model="m", messages=[])

    monkeypatch.setattr(json, "loads", undecodable)
    monkeypatch.setattr(json.JSONDecoder, "raw_decode", recurse)
    with pytest.raises(IntentError, match="nesting too deep"):
        intent_module.parse_intent("x {}")


def test_post_chat_rejects_nesting_beyond_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    deep = _FakeResponse(b"[" * 600 + b"]" * 600)
    monkeypatch.setattr(intent_module, "_open_request", lambda req, timeout=None: deep)
    with pytest.raises(IntentError, match="nesting too deep"):
        intent_module.post_chat(url="http://x.invalid", api_key="k", model="m", messages=[])


def test_post_chat_deadline_and_decode_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    class EndlessResponse:
        def read(self, size: int = -1) -> bytes:
            return b"x"

        def __enter__(self) -> EndlessResponse:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(
        intent_module, "_open_request",
        lambda req, timeout=None: EndlessResponse(),
    )
    with pytest.raises(IntentError, match="timed out"):
        intent_module.post_chat(url="http://x.invalid", api_key="k",
                                model="m", messages=[], timeout=0.2)

    class BadUtf8Response:
        def __init__(self) -> None:
            self._buf = io.BytesIO(b"\xff\xfe\xfd")

        def read(self, size: int = -1) -> bytes:
            return self._buf.read(size)

        def __enter__(self) -> BadUtf8Response:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(
        intent_module, "_open_request",
        lambda req, timeout=None: BadUtf8Response(),
    )
    with pytest.raises(IntentError, match="invalid UTF-8"):
        intent_module.post_chat(url="http://x.invalid", api_key="k",
                                model="m", messages=[])

    deep_resp = _FakeResponse(b"[" * 60000 + b"]" * 60000)
    monkeypatch.setattr(
        intent_module, "_open_request",
        lambda req, timeout=None: deep_resp,
    )
    with pytest.raises(IntentError, match="nesting too deep"):
        intent_module.post_chat(url="http://x.invalid", api_key="k",
                                model="m", messages=[])


def test_spec_decode_and_yaml_recursion_errors(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(SpecError, match="cannot read spec"):
        spec_module.load_spec(bad)
    with pytest.raises(SpecError, match="nesting exceeds"):
        spec_module.load_spec_text("[" * 50000 + "]" * 50000)


def test_recipe_load_error_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from repocraft.recipe import _load_recipe, _load_schema

    schema = _load_schema()
    with pytest.raises(RecipeError, match="cannot read recipe"):
        _load_recipe(tmp_path, tmp_path / "gone.yaml", schema)

    big = tmp_path / "big.yaml"
    big.write_bytes(b"x" * 500)
    with mock.patch.object(recipe_module, "_MAX_RECIPE_BYTES", 64), \
            pytest.raises(RecipeError, match="exceeds"):
        _load_recipe(tmp_path, big, schema)

    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"\xff\xfe")
    with pytest.raises(RecipeError, match="invalid YAML"):
        _load_recipe(tmp_path, bad, schema)

    deep = tmp_path / "deep.yaml"
    deep.write_bytes(b"[" * 50000 + b"]" * 50000)
    with pytest.raises(RecipeError, match="nesting exceeds"):
        _load_recipe(tmp_path, deep, schema)

    bomb_lines = ['v0: &v0 ["x", "x", "x", "x", "x", "x", "x", "x", "x", "x"]']
    for i in range(1, 26):
        refs = ", ".join([f"*v{i - 1}"] * 10)
        bomb_lines.append(f"v{i}: &v{i} [{refs}]")
    bomb = tmp_path / "bomb.yaml"
    bomb.write_text("\n".join(bomb_lines) + "\n", encoding="utf-8")
    with pytest.raises(RecipeError, match="expansion exceeds"):
        _load_recipe(tmp_path, bomb, schema)


def test_write_files_encode_and_cleanup_branches(tmp_path: Path) -> None:
    surrogate = GeneratedFile(name="s.py", content="\ud800")
    with pytest.raises(RecipeError, match="not encodable"):
        write_files([surrogate], tmp_path / "out1")

    out = tmp_path / "out2"
    out.mkdir()
    (out / "sub").write_text("file not dir", encoding="utf-8")
    files = [GeneratedFile(name="first.py", content="x\n"),
             GeneratedFile(name="sub/second.py", content="y\n")]
    with pytest.raises(RecipeError, match="cannot write"):
        write_files(files, out)
    assert not (out / "first.py").exists()


def test_write_files_created_cleanup_on_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle = mock.mock_open()
    handle.return_value.write.side_effect = [None, OSError("disk full")]
    out = tmp_path / "out3"
    files = [GeneratedFile(name="first.py", content="x\n"),
             GeneratedFile(name="second.py", content="y\n")]
    monkeypatch.setattr(Path, "open", handle)
    with pytest.raises(RecipeError, match="cannot write"):
        write_files(files, out)


def test_gate_stage_write_failure_is_craft_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_write_text(self: Path, *args: object, **kwargs: object) -> int:
        raise OSError("denied")

    result = CraftResult(
        name="adder", code="VALUE = 1\n",
        test=(
            '"""T."""\nfrom adder import VALUE\n\n\n'
            "def test_v() -> None:\n    assert VALUE == 1\n"
        ))
    monkeypatch.setattr(Path, "write_text", failing_write_text)
    with pytest.raises(CraftError, match="cannot stage"):
        verify_craft(result, run_ruff=False)


def test_ruff_fixed_import_loss_is_craft_error() -> None:
    code = '"""Module."""\n\nVALUE: int = 1\n'
    test_src = '"""Tests."""\nfrom adder import VALUE\n'
    with pytest.raises(CraftError, match="must import the module"):
        verify_craft(CraftResult(name="adder", code=code, test=test_src))


def test_ruff_fixed_syntax_error_is_craft_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import repocraft.craft as craft_module

    def fake_ruff(
        directory: Path, *, fix: bool = False, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        if fix:
            (directory / "test_adder.py").write_text(
                "def broken(:\n", encoding="utf-8")
            return subprocess.CompletedProcess([], 0, "", "")
        return subprocess.CompletedProcess([], 1, "", "lint")

    code = '"""Module."""\n\nVALUE: int = 1\n'
    test_src = '"""Tests."""\nfrom adder import VALUE\n\n__all__ = ["VALUE"]\n'
    monkeypatch.setattr(craft_module, "_ruff", fake_ruff)
    with pytest.raises(CraftError, match="syntax error"):
        verify_craft(CraftResult(name="adder", code=code, test=test_src))


def test_ruff_fixed_read_failure_is_craft_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_read_text = Path.read_text

    def failing_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "test_adder.py":
            raise OSError("vanished")
        return real_read_text(self, *args, **kwargs)

    code = '"""Module."""\n\nVALUE: int = 1\n'
    test_src = '"""Tests."""\nfrom adder import VALUE\n'
    monkeypatch.setattr(Path, "read_text", failing_read_text)
    with pytest.raises(CraftError, match="cannot read the ruff-fixed"):
        verify_craft(CraftResult(name="adder", code=code, test=test_src))


def test_verify_craft_ruff_clean_path_records_check() -> None:
    code = (
        '"""Module."""\n\n\ndef add(a: int, b: int) -> int:\n'
        '    """Add."""\n    return a + b\n'
    )
    test_src = (
        '"""Tests."""\n\nimport unittest\n\nfrom adder import add\n\n\n'
        "class TestAdd(unittest.TestCase):\n"
        "    def test_add(self) -> None:\n"
        "        self.assertEqual(add(1, 2), 3)\n"
    )
    verified = verify_craft(CraftResult(name="adder", code=code, test=test_src))
    assert "ruff" in verified.checks


def test_terminate_gate_process_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeProcess:
        pid = 4242

        def kill(self) -> None:
            calls.append("kill")

        def wait(self) -> int:
            calls.append("wait")
            return -9

    taskkill_results: list[BaseException | None] = [None, OSError("no taskkill")]

    def fake_run(arguments: list[str], **kwargs: object) -> None:
        calls.append("taskkill " + " ".join(arguments[1:]))
        assert arguments[0].endswith("taskkill.exe")
        error = taskkill_results.pop(0)
        if error is not None:
            raise error

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(os, "name", "nt")
    _terminate_gate_process(FakeProcess())  # type: ignore[arg-type]
    assert calls == ["taskkill /F /T /PID 4242", "kill", "wait"]

    calls.clear()
    _terminate_gate_process(FakeProcess())  # type: ignore[arg-type]
    assert calls == ["taskkill /F /T /PID 4242", "kill", "wait"]

    calls.clear()

    def failing_killpg(*args: object) -> None:
        raise ProcessLookupError("gone")

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(os, "killpg", failing_killpg, raising=False)
    _terminate_gate_process(FakeProcess())  # type: ignore[arg-type]
    assert calls == ["kill", "wait"]


def test_list_recipes_json_in_process(capsys: pytest.CaptureFixture[str]) -> None:
    import argparse

    from repocraft.cli import _list_recipes

    assert _list_recipes(argparse.Namespace(json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["recipes"]
    assert _list_recipes(argparse.Namespace(json=False)) == 0
    capsys.readouterr()


def test_recipes_json_cli_lists_catalog() -> None:
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    completed = subprocess.run(
        [sys.executable, "-m", "repocraft", "recipes", "--json"],
        capture_output=True, text=True, timeout=60, check=False, env=env, cwd=root,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["recipes"]
