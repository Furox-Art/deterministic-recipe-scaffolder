"""Free-form snippets where a model writes the code and repocraft verifies it.

The model proposes a module, its code, and a unittest file as JSON. repocraft
then runs deterministic gates on the proposal: python syntax, a check that the
tests import the module, ruff when it is installed, and the generated tests
themselves. Every gate subprocess is confined to a fresh temporary directory
and killed if it overruns its timeout; a timeout rejects the proposal. Nothing
is written until every gate passes and the user confirms.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import keyword
import os
import re
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from repocraft.errors import CraftError, IntentError
from repocraft.intent import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    chat_content,
    chat_url,
    parse_intent,
    post_chat,
)

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,49}$")
_GATE_TIMEOUT_SECONDS = 60.0
_MAX_GATE_OUTPUT_BYTES = 1024 * 1024

_GATE_RUNNER = '''import os
import sys
import unittest

suite = unittest.TestLoader().loadTestsFromName(sys.argv[1])
result = unittest.TextTestRunner(verbosity=2).run(suite)
print(
    f"REPOCRAFT_GATE tests={result.testsRun} "
    f"failures={len(result.failures)} errors={len(result.errors)} "
    f"successful={result.wasSuccessful()}",
    flush=True,
)
# os._exit skips atexit handlers, so generated code cannot print a fake
# marker after the real one during interpreter shutdown.
os._exit(0 if result.wasSuccessful() else 1)
'''
_GATE_MARKER = re.compile(
    r"REPOCRAFT_GATE tests=(\d+) failures=\d+ errors=\d+ successful=(True|False)"
)


def _top_level_imports(tree: ast.Module) -> set[str]:
    """Module names imported at module top level (not nested or dead code)."""
    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    return imported


@dataclass(frozen=True)
class CraftResult:
    """The unverified model proposal: a module name, its code, and its test."""

    name: str
    code: str
    test: str


@dataclass(frozen=True)
class VerifiedCraft:
    """A proposal that passed every deterministic gate."""

    result: CraftResult
    checks: tuple[str, ...]


def craft_prompt() -> str:
    """Describe the strict reply format for free-form snippet generation."""
    return (
        "You write single-file Python 3 snippets on request.\n"
        'Reply with JSON only: {"name": "<snake_case module name>",'
        ' "code": "<module source>", "test": "<unittest source>"}.\n'
        "The code must be self-contained, use only the standard library,"
        " and carry type hints and docstrings.\n"
        "Import abstract collection types from collections.abc, not from"
        " typing (for example: from collections.abc import Sequence).\n"
        "The test must import the module by its name, use unittest, and"
        " contain at least one meaningful test."
    )


def parse_craft(content: str) -> CraftResult:
    """Parse and shape-check the model reply; deeper checks happen in verify."""
    try:
        data = parse_intent(content)
    except IntentError as error:
        raise CraftError(str(error)) from error
    name = data.get("name")
    code = data.get("code")
    test = data.get("test")
    if (
        not isinstance(name, str)
        or not _NAME.fullmatch(name)
        or keyword.iskeyword(name)
    ):
        raise CraftError("the craft name must be a lowercase snake_case identifier")
    if (
        not isinstance(code, str)
        or not isinstance(test, str)
        or not code.strip()
        or not test.strip()
    ):
        raise CraftError("the craft reply must include non-empty code and test strings")
    return CraftResult(name=name, code=code, test=test)


def request_craft(
    request: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> CraftResult:
    """Ask the model for a snippet proposal."""
    key = api_key or os.environ.get("OPENAI_API_KEY")
    if not key:
        raise CraftError("OPENAI_API_KEY is not set; the craft command needs it")
    url = chat_url(base_url or os.environ.get("OPENAI_BASE_URL") or DEFAULT_BASE_URL)
    chosen_model = model or os.environ.get("REPOCRAFT_MODEL") or DEFAULT_MODEL
    messages = [
        {"role": "system", "content": craft_prompt()},
        {"role": "user", "content": request},
    ]
    try:
        payload = post_chat(url=url, api_key=key, model=chosen_model, messages=messages)
        content = chat_content(payload)
    except IntentError as error:
        raise CraftError(str(error)) from error
    return parse_craft(content)


def verify_craft(
    result: CraftResult,
    *,
    run_ruff: bool = True,
    timeout: float = _GATE_TIMEOUT_SECONDS,
) -> VerifiedCraft:
    """Run every deterministic gate on the proposal and report what passed.

    Each gate subprocess runs inside the proposal's temporary directory and is
    killed after ``timeout`` seconds; a timeout raises CraftError (fail-closed)
    instead of hanging. The directory confinement and the isolated interpreter
    flags keep ambient state out of the gates; they are not a security sandbox.
    """
    checks: list[str] = []
    try:
        ast.parse(result.code)
        test_tree = ast.parse(result.test)
    except (SyntaxError, ValueError) as error:
        raise CraftError(f"the generated code has a syntax error: {error}") from error
    checks.append("python syntax")
    if result.name not in _top_level_imports(test_tree):
        raise CraftError(f"the generated test must import the module {result.name!r}")
    checks.append("test imports the module")
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        module = directory / f"{result.name}.py"
        test = directory / f"test_{result.name}.py"
        try:
            module.write_text(result.code, encoding="utf-8", newline="\n")
            test.write_text(result.test, encoding="utf-8", newline="\n")
            (directory / "_gate_runner.py").write_text(
                _GATE_RUNNER, encoding="utf-8", newline="\n")
        except (OSError, UnicodeEncodeError) as error:
            raise CraftError(
                f"cannot stage the generated files for the gates: {error}") from error
        if run_ruff and _ruff_available():
            lint = _ruff(directory, timeout=timeout)
            if lint.returncode != 0:
                fixed = _ruff(directory, fix=True, timeout=timeout)
                if fixed.returncode != 0:
                    detail = (fixed.stdout + fixed.stderr).strip()[:400]
                    raise CraftError(f"ruff rejected the generated code: {detail}")
                try:
                    fixed_code = module.read_text(encoding="utf-8")
                    fixed_test = test.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as error:
                    raise CraftError(
                        f"cannot read the ruff-fixed generated files: {error}") from error
                result = CraftResult(name=result.name, code=fixed_code, test=fixed_test)
                try:
                    fixed_tree = ast.parse(result.test)
                except (SyntaxError, ValueError) as error:
                    raise CraftError(
                        f"the generated code has a syntax error: {error}") from error
                if result.name not in _top_level_imports(fixed_tree):
                    raise CraftError(
                        f"the generated test must import the module {result.name!r}")
                checks.append("ruff (auto-fixed)")
            else:
                checks.append("ruff")
        completed = _run_gate(
            [sys.executable, "-E", "-s", "-B",
             str(directory / "_gate_runner.py"), f"test_{result.name}"],
            cwd=directory,
            timeout=timeout,
        )
        summary = completed.stdout + completed.stderr
        if completed.returncode != 0:
            raise CraftError(f"the generated tests failed:\n{summary.strip()[:400]}")
        markers = _GATE_MARKER.findall(summary)
        if not markers or int(markers[-1][0]) < 1 or markers[-1][1] != "True":
            raise CraftError("the generated test file contains no tests")
        checks.append("unit tests pass")
    return VerifiedCraft(result=result, checks=tuple(checks))


def _read_tail(handle: BinaryIO) -> str:
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - _MAX_GATE_OUTPUT_BYTES))
    return handle.read(min(size, _MAX_GATE_OUTPUT_BYTES)).decode(
        "utf-8", "replace")


def _terminate_gate_process(process: subprocess.Popen[bytes]) -> None:
    """Kill the gate process group so spawned grandchildren cannot persist."""
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
    else:
        taskkill = os.path.join(
            os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe"
        )
        with contextlib.suppress(OSError):
            subprocess.run(
                [taskkill, "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        process.kill()
    process.wait()


#: Environment keys a gate subprocess may inherit. Generated (untrusted)
#: code runs under _run_gate during verification, before user approval, so
#: it must never see credentials or other ambient secrets from the caller.
_GATE_ENV_KEYS = (
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "TZ",
)


def _gate_env() -> dict[str, str]:
    return {key: os.environ[key] for key in _GATE_ENV_KEYS if key in os.environ}


def _run_gate(
    arguments: list[str], *, cwd: Path, timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run one gate command confined to the sandbox directory, with a timeout.

    Output is spooled to temporary files (never buffered whole in memory)
    and only a bounded tail is read back. On timeout the whole process
    group is killed, so grandchildren a proposal spawned cannot outlive
    the rejection; the overrun becomes a CraftError.
    """
    with tempfile.TemporaryFile(mode="w+b") as outlog, \
            tempfile.TemporaryFile(mode="w+b") as errlog:
        process = subprocess.Popen(
            arguments,
            cwd=cwd,
            env=_gate_env(),
            stdout=outlog,
            stderr=errlog,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _terminate_gate_process(process)
            # Carry the decoded spool tails on the cause, matching the
            # text shape callers of the old capture_output path relied on.
            error = subprocess.TimeoutExpired(
                arguments, timeout,
                output=_read_tail(outlog), stderr=_read_tail(errlog))
            raise CraftError(
                f"the craft gate timed out after {timeout:g} seconds and was killed;"
                " the proposal is rejected"
            ) from error
        return subprocess.CompletedProcess(
            arguments, returncode, _read_tail(outlog), _read_tail(errlog))


def _ruff_available() -> bool:
    return importlib.util.find_spec("ruff") is not None


def _ruff(
    directory: Path, *, fix: bool = False, timeout: float = _GATE_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    arguments = [
        sys.executable,
        "-m",
        "ruff",
        "check",
        *(["--fix"] if fix else []),
        str(directory),
    ]
    return _run_gate(arguments, cwd=directory, timeout=timeout)
