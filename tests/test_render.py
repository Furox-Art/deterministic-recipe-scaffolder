"""Tests for deterministic rendering."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from repocraft.errors import RenderError
from repocraft.render import render_project
from repocraft.spec import load_spec, validate_spec

TESTS = Path(__file__).resolve().parent
FIXTURES = TESTS / "fixtures"
GOLDEN = TESTS / "golden"

# A non-BMP character, a quote, a backslash, DEL, and control characters
# that TOML forbids raw inside a basic string.
_HOSTILE_DESCRIPTION = (
    'A \U0001d11e clef, a "quote", a \\ backslash, \x00\x01\x08\t\n\x0b\x0c\r\x1f\x7f and more.'
)
_HOSTILE_AUTHOR = 'Ada "\U0001d11e" \\ \x7f\x1f'

# The exact TOML basic strings the renderer must emit. Asserting the literal
# keeps this test runnable on Python 3.10, which has no tomllib.
_EXPECTED_DESCRIPTION = (
    '"A \U0001d11e clef, a \\"quote\\", a \\\\ backslash, '
    '\\u0000\\u0001\\b\\t\\n\\u000B\\f\\r\\u001F\\u007F and more."'
)
_EXPECTED_AUTHOR = '"Ada \\"\U0001d11e\\" \\\\ \\u007F\\u001F"'


def _relative_files(root: Path) -> list[str]:
    return sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )


def _spec(**overrides: object) -> dict[str, Any]:
    project: dict[str, Any] = {
        "name": "floor-test",
        "package": "floor_test",
        "description": "A project used to test the Python floor.",
        "type": "library",
        "license": "MIT",
        "author": "Test Author",
    }
    project.update(overrides)
    return validate_spec({"schema_version": 1, "project": project})


def test_private_repository_is_noted_in_readme(tmp_path: Path) -> None:
    spec = _spec(repository={"owner": "owner", "name": "repo", "private": True})
    output = tmp_path / "project"
    render_project(spec, output)
    assert "This repository is private." in (output / "README.md").read_text(encoding="utf-8")
    public = _spec(repository={"owner": "owner", "name": "repo", "private": False})
    public_output = tmp_path / "public-project"
    render_project(public, public_output)
    assert "This repository is private." not in (public_output / "README.md").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("name", ["library", "cli"])
def test_render_matches_golden_snapshot(tmp_path: Path, name: str) -> None:
    spec = load_spec(FIXTURES / f"{name}.yaml")
    output = tmp_path / "project"
    render_project(spec, output)

    expected_root = GOLDEN / name
    expected = _relative_files(expected_root)
    assert _relative_files(output) == expected
    for relative in expected:
        assert (output / relative).read_bytes() == (expected_root / relative).read_bytes(), relative


@pytest.mark.parametrize("name", ["library", "cli"])
def test_render_is_byte_identical_across_runs(tmp_path: Path, name: str) -> None:
    spec = load_spec(FIXTURES / f"{name}.yaml")
    first = tmp_path / "first"
    second = tmp_path / "second"
    render_project(spec, first)
    render_project(spec, second)

    files = _relative_files(first)
    assert files == _relative_files(second)
    for relative in files:
        content = (first / relative).read_bytes()
        assert content == (second / relative).read_bytes()
        assert b"\r\n" not in content
        if content:
            assert content.endswith(b"\n"), relative


def test_dry_run_plans_without_writing(tmp_path: Path) -> None:
    spec = load_spec(FIXTURES / "library.yaml")
    planned_root = tmp_path / "planned"
    planned = render_project(spec, planned_root, dry_run=True)

    actual_root = tmp_path / "actual"
    written = render_project(spec, actual_root)
    assert [path.relative_to(planned_root) for path in planned] == [
        path.relative_to(actual_root) for path in written
    ]
    assert not planned_root.exists()


def test_existing_empty_directory_is_allowed(tmp_path: Path) -> None:
    output = tmp_path / "empty"
    output.mkdir()
    assert render_project(load_spec(FIXTURES / "library.yaml"), output)


def test_non_empty_directory_is_refused(tmp_path: Path) -> None:
    output = tmp_path / "busy"
    output.mkdir()
    keep = output / "keep.txt"
    keep.write_text("keep", encoding="utf-8")

    with pytest.raises(RenderError, match="not empty"):
        render_project(load_spec(FIXTURES / "library.yaml"), output)
    assert keep.read_text(encoding="utf-8") == "keep"


def test_file_output_path_is_refused(tmp_path: Path) -> None:
    output = tmp_path / "file"
    output.write_text("content", encoding="utf-8")

    with pytest.raises(RenderError, match="not a directory"):
        render_project(load_spec(FIXTURES / "library.yaml"), output)


def test_output_blocked_by_a_file_is_reported(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("content", encoding="utf-8")

    with pytest.raises(RenderError, match="cannot create directory"):
        render_project(load_spec(FIXTURES / "library.yaml"), blocker / "project")


def test_write_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_open = Path.open

    def fail(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if isinstance(mode, str) and mode.startswith("x"):
            raise OSError("denied")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail)

    with pytest.raises(RenderError, match="cannot write"):
        render_project(load_spec(FIXTURES / "library.yaml"), tmp_path / "project")


def test_later_write_failure_rolls_back_earlier_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = Path.open
    calls = {"count": 0}

    def fail_second(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if isinstance(mode, str) and mode.startswith("x"):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("denied on second file")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_second)
    output = tmp_path / "project"
    with pytest.raises(RenderError, match="cannot write"):
        render_project(load_spec(FIXTURES / "library.yaml"), output)
    assert _relative_files(output) == []


def test_failed_write_removes_partially_created_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = Path.open

    class FailingHandle:
        def write(self, text: str) -> None:
            raise OSError("disk full")

        def __enter__(self) -> FailingHandle:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fail_write(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if isinstance(mode, str) and mode.startswith("x"):
            real_open(self, mode, *args, **kwargs).close()
            return FailingHandle()
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_write)
    spec = load_spec(FIXTURES / "library.yaml")
    planned = render_project(spec, tmp_path / "planned", dry_run=True)
    output = tmp_path / "project"
    with pytest.raises(RenderError, match="cannot write"):
        render_project(spec, output)
    first = planned[0].relative_to(tmp_path / "planned")
    assert not (output / first).exists()


def test_python_floor_controls_classifiers_and_target(tmp_path: Path) -> None:
    output = tmp_path / "project"
    render_project(_spec(python=">=3.13"), output)

    pyproject = (output / "pyproject.toml").read_text(encoding="utf-8")
    workflow = (output / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.13"' in pyproject
    assert 'target-version = "py313"' in pyproject
    assert '"Programming Language :: Python :: 3.13"' in pyproject
    assert '"Programming Language :: Python :: 3.12"' not in pyproject
    assert 'python-version: ["3.13", "3.14"]' in workflow


def test_pyproject_toml_escapes_hostile_metadata(tmp_path: Path) -> None:
    output = tmp_path / "project"
    render_project(_spec(description=_HOSTILE_DESCRIPTION, author=_HOSTILE_AUTHOR), output)

    text = (output / "pyproject.toml").read_text(encoding="utf-8")
    assert f"description = {_EXPECTED_DESCRIPTION}" in text
    assert f"authors = [{{ name = {_EXPECTED_AUTHOR} }}]" in text
    assert "\U0001d11e" in text
    assert "ud834" not in text


def test_lone_surrogate_is_refused_before_anything_is_written(
    tmp_path: Path,
) -> None:
    output = tmp_path / "project"

    with pytest.raises(RenderError, match="surrogate"):
        render_project(_spec(description="A lone \ud834 surrogate in the description."), output)
    assert not output.exists()
