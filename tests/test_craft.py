"""Tests for the craft path; the model is mocked, the gates are real."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from repocraft.craft import (
    _GATE_TIMEOUT_SECONDS,
    CraftResult,
    craft_prompt,
    parse_craft,
    request_craft,
    verify_craft,
)
from repocraft.errors import CraftError

import repocraft.intent as intent_module

GOOD_CODE = '''"""Addition utilities."""


def add(left: int, right: int) -> int:
    """Return the sum of two integers."""
    return left + right
'''

GOOD_TEST = '''"""Tests for adder."""

import unittest

import adder


class AdderTests(unittest.TestCase):
    def test_adds(self) -> None:
        self.assertEqual(adder.add(2, 3), 5)


if __name__ == "__main__":
    unittest.main()
'''

FAILING_TEST = GOOD_TEST.replace("adder.add(2, 3), 5", "adder.add(2, 3), 6")

OTHER_IMPORT_TEST = GOOD_TEST.replace("import adder", "import json")

NO_TESTS_TEST = '''"""No tests here."""

import unittest

import adder


if __name__ == "__main__":
    unittest.main()
'''

RUNAWAY_CODE = '''"""A module that never stops running."""

import os
import time


def spin() -> None:
    """Print the process id and then loop forever."""
    print(os.getpid(), flush=True)
    while True:
        time.sleep(0.05)
'''

RUNAWAY_TEST = '''"""Tests for spinner."""

import unittest

import spinner


class SpinnerTests(unittest.TestCase):
    def test_spins(self) -> None:
        spinner.spin()


if __name__ == "__main__":
    unittest.main()
'''

SANDBOX_CODE = '''"""Sandbox probe."""


def noop() -> int:
    """Return a constant."""
    return 1
'''

SANDBOX_TEST = '''"""Tests for sandbox."""

import tempfile
import unittest
from pathlib import Path

import sandbox


class SandboxTests(unittest.TestCase):
    def test_gate_runs_inside_the_sandbox_directory(self) -> None:
        self.assertEqual(sandbox.noop(), 1)
        self.assertEqual(Path.cwd().parent, Path(tempfile.gettempdir()))
        self.assertTrue(Path.cwd().name.startswith(tempfile.gettempprefix()))
        self.assertEqual(
            sorted(entry.name for entry in Path.cwd().iterdir()),
            ["_gate_runner.py", "sandbox.py", "test_sandbox.py"],
        )


if __name__ == "__main__":
    unittest.main()
'''

TYPING_SEQUENCE_CODE = '''"""First item."""

from typing import Sequence


def first(items: Sequence[int]) -> int:
    """Return the first item."""
    return items[0]
'''

FIRSTITEM_TEST = '''"""Tests for firstitem."""

import unittest

import firstitem


class FirstitemTests(unittest.TestCase):
    def test_returns_the_first_item(self) -> None:
        self.assertEqual(firstitem.first([7, 8]), 7)


if __name__ == "__main__":
    unittest.main()
'''

UNFIXABLE_CODE = '''"""Broken code."""


def broken() -> int:
    """Return an undefined name."""
    return undefined_name
'''


class _FakeResponse:
    def __init__(self, payload: Any) -> None:
        # Production reads the body in bounded chunks; mirror the real
        # HTTPResponse.read(size) streaming semantics.
        self._pending = json.dumps(payload).encode("utf-8")

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk, self._pending = self._pending, b""
            return chunk
        chunk, self._pending = self._pending[:size], self._pending[size:]
        return chunk

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _reply(content: Any) -> dict[str, Any]:
    return {"choices": [{"message": {"content": content}}]}


def _install_urlopen(
    monkeypatch: pytest.MonkeyPatch, payload: Any, capture: dict[str, Any]
) -> None:
    def fake(request: urllib.request.Request, timeout: int) -> _FakeResponse:
        capture["url"] = request.full_url
        body = request.data
        assert isinstance(body, bytes)
        capture["body"] = json.loads(body.decode("utf-8"))
        if isinstance(payload, Exception):
            raise payload
        return _FakeResponse(payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(intent_module, "_open_request", fake)


def _craft_reply() -> str:
    return json.dumps({"name": "adder", "code": GOOD_CODE, "test": GOOD_TEST})


def test_craft_prompt_describes_the_strict_reply() -> None:
    prompt = craft_prompt()
    assert "Reply with JSON only" in prompt
    assert "unittest" in prompt
    assert "standard library" in prompt
    assert "collections.abc" in prompt


def test_parse_craft_accepts_a_well_formed_reply() -> None:
    result = parse_craft(_craft_reply())
    assert result.name == "adder"
    assert result.code == GOOD_CODE
    assert result.test == GOOD_TEST


@pytest.mark.parametrize(
    ("name", "code", "test", "fragment"),
    [
        ("Adder", GOOD_CODE, GOOD_TEST, "snake_case"),
        ("1bad", GOOD_CODE, GOOD_TEST, "snake_case"),
        ("with-dash", GOOD_CODE, GOOD_TEST, "snake_case"),
        ("class", GOOD_CODE, GOOD_TEST, "snake_case"),
        ("", GOOD_CODE, GOOD_TEST, "snake_case"),
        ("adder", "", GOOD_TEST, "non-empty code and test"),
        ("adder", GOOD_CODE, "   ", "non-empty code and test"),
        ("adder", 5, GOOD_TEST, "non-empty code and test"),
        ("adder", GOOD_CODE, None, "non-empty code and test"),
    ],
)
def test_parse_craft_rejects_malformed_replies(
    name: Any, code: Any, test: Any, fragment: str
) -> None:
    with pytest.raises(CraftError, match=fragment):
        parse_craft(json.dumps({"name": name, "code": code, "test": test}))


def test_parse_craft_wraps_intent_errors() -> None:
    with pytest.raises(CraftError, match="contains no JSON"):
        parse_craft("not json at all")


def test_verify_craft_runs_every_gate() -> None:
    verified = verify_craft(CraftResult(name="adder", code=GOOD_CODE, test=GOOD_TEST))

    assert verified.result.name == "adder"
    assert verified.checks[0] == "python syntax"
    assert "test imports the module" in verified.checks
    assert verified.checks[-1] == "unit tests pass"


def test_verify_craft_skips_ruff_when_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("repocraft.craft._ruff_available", lambda: False)

    verified = verify_craft(CraftResult(name="adder", code=GOOD_CODE, test=GOOD_TEST))

    assert "ruff" not in verified.checks


def test_verify_craft_can_disable_ruff() -> None:
    verified = verify_craft(
        CraftResult(name="adder", code=GOOD_CODE, test=GOOD_TEST), run_ruff=False
    )

    assert "ruff" not in verified.checks


@pytest.mark.parametrize(
    ("code", "test", "fragment"),
    [
        ("def broken(:", GOOD_TEST, "syntax error"),
        (GOOD_CODE, "def broken(:", "syntax error"),
        (GOOD_CODE, OTHER_IMPORT_TEST, "must import the module"),
        (GOOD_CODE, FAILING_TEST, "generated tests failed"),
        (UNFIXABLE_CODE, GOOD_TEST, "ruff rejected"),
    ],
)
def test_verify_craft_rejects_failed_gates(
    code: str, test: str, fragment: str
) -> None:
    with pytest.raises(CraftError, match=fragment):
        verify_craft(CraftResult(name="adder", code=code, test=test))


def test_verify_craft_auto_fixes_fixable_ruff_issues() -> None:
    verified = verify_craft(
        CraftResult(name="firstitem", code=TYPING_SEQUENCE_CODE, test=FIRSTITEM_TEST)
    )

    assert "ruff (auto-fixed)" in verified.checks
    assert "from collections.abc import Sequence" in verified.result.code
    assert "from typing import" not in verified.result.code
    assert verified.checks[-1] == "unit tests pass"


def test_verify_craft_rejects_test_files_without_tests() -> None:
    with pytest.raises(CraftError, match="contains no tests"):
        verify_craft(
            CraftResult(name="adder", code=GOOD_CODE, test=NO_TESTS_TEST),
            run_ruff=False,
        )


def test_request_craft_returns_the_proposal(monkeypatch: pytest.MonkeyPatch) -> None:
    capture: dict[str, Any] = {}
    _install_urlopen(monkeypatch, _reply(_craft_reply()), capture)

    result = request_craft("a small adder", api_key="secret")

    assert result == CraftResult(name="adder", code=GOOD_CODE, test=GOOD_TEST)
    assert capture["url"] == "https://api.openai.com/v1/chat/completions"
    assert capture["body"]["model"] == "gpt-4o-mini"
    assert capture["body"]["messages"][1] == {"role": "user", "content": "a small adder"}
    assert "You write single-file" in capture["body"]["messages"][0]["content"]


def test_request_craft_reads_configuration_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture: dict[str, Any] = {}
    _install_urlopen(monkeypatch, _reply(_craft_reply()), capture)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://env.example/v1")
    monkeypatch.setenv("REPOCRAFT_MODEL", "env-model")

    result = request_craft("a small adder")

    assert result.name == "adder"
    assert capture["url"] == "https://env.example/v1/chat/completions"
    assert capture["body"]["model"] == "env-model"


def test_request_craft_requires_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(CraftError, match="OPENAI_API_KEY is not set"):
        request_craft("a small adder")


@pytest.mark.parametrize(
    ("payload", "fragment"),
    [
        (urllib.error.URLError("boom"), "cannot reach the endpoint"),
        ({}, "unexpected response shape"),
        (_reply("not json"), "contains no JSON"),
        (_reply('{"name": "Adder", "code": "x = 1", "test": "import adder"}'), "snake_case"),
    ],
)
def test_request_craft_reports_failures(
    monkeypatch: pytest.MonkeyPatch, payload: Any, fragment: str
) -> None:
    capture: dict[str, Any] = {}
    _install_urlopen(monkeypatch, payload, capture)

    with pytest.raises(CraftError, match=fragment):
        request_craft("a small adder", api_key="secret")


def _process_alive(pid: int) -> bool:
    """Probe whether a gate child process is still running after the kill."""
    if sys.platform == "win32":
        listing = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return re.search(rf"\b{pid}\b", listing.stdout) is not None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_verify_craft_kills_a_runaway_test_and_fails_closed() -> None:
    started = time.monotonic()
    with pytest.raises(CraftError, match="timed out") as excinfo:
        verify_craft(
            CraftResult(name="spinner", code=RUNAWAY_CODE, test=RUNAWAY_TEST),
            run_ruff=False,
            timeout=3.0,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 30.0, "an infinite loop must fail the gate, never lock it"
    cause = excinfo.value.__cause__
    assert isinstance(cause, subprocess.TimeoutExpired)
    assert cause.timeout == 3.0
    output = cause.output
    assert isinstance(output, str)
    pid = int(output.splitlines()[0])
    assert pid > 0
    assert not _process_alive(pid), "the runaway child must be killed"


def test_gate_timeout_output_is_text_on_all_platforms() -> None:
    """Timeout output is decoded spool text, never platform-dependent bytes.

    The gate spools output to files and decodes bounded tails itself, so
    the old POSIX-bytes TimeoutExpired shape (and its decoder) no longer
    exists; the cause still carries text output/stdout/stderr.
    """
    with pytest.raises(CraftError, match="timed out") as excinfo:
        verify_craft(
            CraftResult(name="spinner", code=RUNAWAY_CODE, test=RUNAWAY_TEST),
            run_ruff=False,
            timeout=3.0,
        )
    cause = excinfo.value.__cause__
    assert isinstance(cause, subprocess.TimeoutExpired)
    assert cause.timeout == 3.0
    assert isinstance(cause.output, str)
    assert isinstance(cause.stdout, str)
    assert isinstance(cause.stderr, str)
    assert cause.output == cause.stdout
    assert cause.output.strip().isdigit()


def test_verify_craft_runs_the_test_gate_inside_a_temporary_sandbox() -> None:
    verified = verify_craft(
        CraftResult(name="sandbox", code=SANDBOX_CODE, test=SANDBOX_TEST),
        run_ruff=False,
    )

    assert verified.checks[-1] == "unit tests pass"


@pytest.mark.parametrize("timeout", [None, 7.5])
def test_gate_subprocesses_are_confined_and_timed(
    monkeypatch: pytest.MonkeyPatch, timeout: float | None
) -> None:
    calls: list[dict[str, Any]] = []
    real_popen = subprocess.Popen

    def spy(args: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        cwd = kwargs["cwd"]
        process = real_popen(args, **kwargs)
        record: dict[str, Any] = {
            "args": args,
            "timeout": None,
            "module_present": (Path(cwd) / "adder.py").exists(),
            "cwd_parent": Path(cwd).parent,
        }
        calls.append(record)
        real_wait = process.wait

        def wait_spy(timeout: float | None = None) -> int:
            record["timeout"] = timeout
            return real_wait(timeout=timeout)

        process.wait = wait_spy  # type: ignore[method-assign]
        return process

    monkeypatch.setattr("repocraft.craft.subprocess.Popen", spy)
    options: dict[str, Any] = {"run_ruff": False}
    if timeout is not None:
        options["timeout"] = timeout
    verify_craft(CraftResult(name="adder", code=GOOD_CODE, test=GOOD_TEST), **options)

    expected = _GATE_TIMEOUT_SECONDS if timeout is None else timeout
    assert len(calls) == 1
    call = calls[0]
    assert call["timeout"] == expected
    assert call["module_present"] is True
    assert call["cwd_parent"] == Path(tempfile.gettempdir())
    assert call["args"][:4] == [sys.executable, "-E", "-s", "-B"]
    assert Path(call["args"][4]).name == "_gate_runner.py"
    assert call["args"][5] == "test_adder"
