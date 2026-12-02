"""Tests for the package metadata."""

import json
from importlib.metadata import version
from pathlib import Path

from repocraft import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_version_matches_installed_distribution() -> None:
    assert __version__ == version("deterministic-recipe-scaffolder")


def test_npm_wrapper_probes_the_published_distribution() -> None:
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    wrapper = (ROOT / "npm" / "bin" / "repocraft.cjs").read_text(encoding="utf-8")
    python_package = package["name"]
    assert python_package == "deterministic-recipe-scaffolder"
    assert f"const pythonPackage = '{python_package}';" in wrapper
