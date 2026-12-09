"""Regression tests for craft gates, intent parsing, recipes, and spec loading."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from repocraft import cli
from repocraft.craft import CraftResult, verify_craft
from repocraft.errors import CraftError, RecipeError, SpecError
from repocraft.intent import parse_intent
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
