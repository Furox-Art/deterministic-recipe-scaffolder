"""Regression tests for craft gates, intent parsing, recipes, and spec loading."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from repocraft import cli
from repocraft.craft import CraftResult, verify_craft
from repocraft.errors import CraftError, IntentError, RecipeError, SpecError
from repocraft.intent import parse_intent, post_chat
from repocraft.recipe import GeneratedFile, load_recipes, select_recipe, write_files
from repocraft.spec import load_spec

GOOD_CODE = '''"""Addition utilities."""


def add(left: int, right: int) -> int:
    """Return the sum of two integers."""
    return left + right
'''


def test_parse_intent_tolerates_braces_in_surrounding_prose() -> None:
    content = 'note {draft} {"recipe": "fibonacci", "parameters": {"count": 3}} tail {x}'
    assert parse_intent(content) == {"recipe": "fibonacci", "parameters": {"count": 3}}


def test_verify_craft_rejects_dead_import() -> None:
    test = '''"""Tests."""

import unittest

if False:
    import adder


class AdderTests(unittest.TestCase):
    def test_adds(self) -> None:
        self.assertEqual(1 + 1, 2)
'''
    with pytest.raises(CraftError, match="must import the module"):
        verify_craft(CraftResult(name="adder", code=GOOD_CODE, test=test), run_ruff=False)


def test_verify_craft_rejects_printed_test_count_without_tests() -> None:
    test = '''"""No test cases, only a printed claim."""

print("Ran 9 tests in 0.000s")
'''
    # The module import gate would fail first; use a top-level import so the
    # run-count gate is the one that must reject this.
    test = 'import adder\n' + test
    with pytest.raises(CraftError):
        verify_craft(CraftResult(name="adder", code=GOOD_CODE, test=test), run_ruff=False)


def test_verify_craft_recounts_after_ruff_autofix() -> None:
    test = '''"""Tests."""

import unittest

import adder
import unusedmod


class AdderTests(unittest.TestCase):
    def test_ok(self) -> None:
        self.assertTrue(True)
'''
    with pytest.raises(CraftError, match="must import the module"):
        verify_craft(CraftResult(name="adder", code=GOOD_CODE, test=test))


def test_load_spec_rejects_invalid_utf8_as_spec_error(tmp_path: Path) -> None:
    path = tmp_path / "spec.yaml"
    path.write_bytes(b"\xff\xfe\n")
    with pytest.raises(SpecError):
        load_spec(path)


def test_write_files_leaves_nothing_on_encode_failure(tmp_path: Path) -> None:
    files = (
        GeneratedFile(name="a.py", content="x = 1\n"),
        GeneratedFile(name="b.py", content="\ud834\n"),
    )
    with pytest.raises(RecipeError):
        write_files(files, tmp_path / "out")
    assert not (tmp_path / "out" / "a.py").exists()
    assert not (tmp_path / "out" / "b.py").exists()


@pytest.mark.parametrize("text", ["fibonacci10", "fibonacci 10x", "fibonacci \u0661\u0660"])
def test_select_recipe_refuses_glued_or_non_ascii_digits(text: str) -> None:
    with pytest.raises(RecipeError, match="numbers"):
        select_recipe(text, load_recipes())


def test_recipes_json_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["recipes", "--json"]) == 0
    first = capsys.readouterr().out
    payload = json.loads(first)
    recipes = load_recipes()
    assert [entry["id"] for entry in payload["recipes"]] == [r.id for r in recipes]
    for entry, recipe in zip(payload["recipes"], recipes, strict=True):
        assert entry["version"] == recipe.version
        assert entry["description"] == recipe.description
        assert entry["triggers"] == list(recipe.triggers)
        assert entry["parameters"] == [
            {
                "name": p.name,
                "minimum": p.minimum,
                "maximum": p.maximum,
                "default": p.default,
            }
            for p in recipe.parameters
        ]
    assert cli.main(["recipes", "--json"]) == 0
    assert capsys.readouterr().out == first


CLEAN_TEST = '''"""Tests for adder."""

import unittest

import adder


class AdderTests(unittest.TestCase):
    def test_adds(self) -> None:
        self.assertEqual(adder.add(2, 3), 5)


if __name__ == "__main__":
    unittest.main()
'''

AUTOFIX_TEST = '''"""Tests."""

import unittest

import adder
import unusedmod


class AdderTests(unittest.TestCase):
    def test_ok(self) -> None:
        self.assertTrue(True)
'''


def test_verify_craft_reports_ruff_when_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.setattr("repocraft.craft._ruff_available", lambda: True)
    monkeypatch.setattr(
        "repocraft.craft._ruff",
        lambda directory, fix=False, timeout=None: subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""),
    )
    verified = verify_craft(CraftResult(name="adder", code=GOOD_CODE, test=CLEAN_TEST))
    assert "ruff" in verified.checks


def test_verify_craft_rejects_unencodable_code_at_staging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = Path.write_text

    def flaky(self: Path, *args: object, **kwargs: object) -> int:
        if self.name == "adder.py":
            raise OSError("disk gone")
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "write_text", flaky)
    with pytest.raises(CraftError, match="cannot stage"):
        verify_craft(
            CraftResult(name="adder", code=GOOD_CODE, test=CLEAN_TEST),
            run_ruff=False,
        )


def test_verify_craft_read_failure_after_ruff_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    original = Path.read_text

    def flaky(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == "test_adder.py":
            raise OSError("gone")
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", flaky)
    with pytest.raises(CraftError, match="cannot read the ruff-fixed"):
        verify_craft(CraftResult(name="adder", code=GOOD_CODE, test=AUTOFIX_TEST))


def test_verify_craft_syntax_error_after_ruff_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    import ast

    real_parse = ast.parse
    calls = {"count": 0}

    def flaky(source: object, *args: object, **kwargs: object) -> ast.Module:
        calls["count"] += 1
        if calls["count"] == 3:
            raise SyntaxError("bad", ("<test>", 1, 1, "x"))
        return real_parse(source, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ast, "parse", flaky)
    with pytest.raises(CraftError, match="syntax error"):
        verify_craft(CraftResult(name="adder", code=GOOD_CODE, test=AUTOFIX_TEST))


class _InvalidUtf8Response:
    def read(self) -> bytes:
        return b"\xff\xfe"

    def __enter__(self) -> _InvalidUtf8Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_post_chat_rejects_invalid_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout=None: _InvalidUtf8Response())
    with pytest.raises(IntentError, match="invalid UTF-8"):
        post_chat(url="https://example.invalid/v1", api_key="k", model="m", messages=[])
