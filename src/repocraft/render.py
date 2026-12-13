"""Render a validated spec into a deterministic file tree."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from repocraft.errors import RenderError

TEMPLATES = Path(__file__).resolve().parent / "templates"

# (template path, destination path, render as Jinja template)
_COMMON_FILES: tuple[tuple[str, str, bool], ...] = (
    ("common/pyproject.toml.j2", "pyproject.toml", True),
    ("common/README.md.j2", "README.md", True),
    ("common/SECURITY.md.j2", "SECURITY.md", True),
    ("common/CONTRIBUTING.md.j2", "CONTRIBUTING.md", True),
    ("common/gitignore.txt", ".gitignore", False),
    ("common/ci.yml.j2", ".github/workflows/ci.yml", True),
    ("common/codeql.yml.j2", ".github/workflows/codeql.yml", True),
    ("common/dependabot.yml", ".github/dependabot.yml", False),
    ("common/check_junit.py", "scripts/check_junit.py", False),
    ("common/init.py.j2", "src/{package}/__init__.py", True),
    ("common/py.typed", "src/{package}/py.typed", False),
    ("common/test_metadata.py.j2", "tests/test_metadata.py", True),
)

_LIBRARY_FILES: tuple[tuple[str, str, bool], ...] = (
    ("library/core.py.j2", "src/{package}/core.py", True),
    ("library/test_core.py.j2", "tests/test_core.py", True),
)

_CLI_FILES: tuple[tuple[str, str, bool], ...] = (
    ("cli/cli.py.j2", "src/{package}/cli.py", True),
    ("cli/main.py.j2", "src/{package}/__main__.py", True),
    ("cli/test_cli.py.j2", "tests/test_cli.py", True),
)

_PYTHON_VERSIONS = ("3.10", "3.11", "3.12", "3.13", "3.14")

# TOML basic-string escapes for the characters TOML gives a short form.
_TOML_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def toml_string(value: str) -> str:
    """Return ``value`` as a complete TOML basic string literal.

    Unlike ``tojson`` this never emits JSON surrogate pairs or raw control
    characters, so ``tomllib`` reads the rendered document back unchanged.
    A lone surrogate cannot be encoded as UTF-8 at all, so it is refused.
    """
    parts = ['"']
    for character in value:
        code = ord(character)
        if 0xD800 <= code <= 0xDFFF:
            raise RenderError(f"cannot render U+{code:04X}: a lone surrogate is not valid UTF-8")
        escape = _TOML_ESCAPES.get(character)
        if escape is not None:
            parts.append(escape)
        elif code < 0x20 or code == 0x7F:
            parts.append(f"\\u{code:04X}")
        else:
            parts.append(character)
    parts.append('"')
    return "".join(parts)


def render_project(spec: dict[str, Any], out_dir: Path, *, dry_run: bool = False) -> list[Path]:
    """Render the spec into out_dir and return the written paths.

    An existing, non-empty directory is refused rather than overwritten. With
    dry_run, nothing is written and the planned paths are returned.
    """
    if out_dir.exists():
        if not out_dir.is_dir():
            raise RenderError(f"output path {out_dir} is not a directory")
        if any(out_dir.iterdir()):
            raise RenderError(f"output directory {out_dir} is not empty")

    project: dict[str, Any] = spec["project"]
    context = _context(project)
    entries = _entries(project)
    destinations = [
        out_dir / destination_template.format(package=project["package"])
        for _, destination_template, _ in entries
    ]
    if dry_run:
        return destinations
    # Every template is rendered before anything is written, so a template
    # that refuses a value leaves no half-written output directory behind.
    rendered = [
        (destination, _render_entry(source, is_template, context))
        for (source, _, is_template), destination in zip(entries, destinations, strict=True)
    ]
    written: list[Path] = []

    def _rollback() -> None:
        for path in written:
            path.unlink(missing_ok=True)

    for destination, text in rendered:
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            _rollback()
            raise RenderError(f"cannot create directory {destination.parent}: {error}") from error
        created = False
        try:
            # Exclusive create: never follows a symlink planted at destination.
            with destination.open("x", encoding="utf-8", newline="\n") as handle:
                created = True
                handle.write(text)
        except (OSError, UnicodeEncodeError) as error:
            _rollback()
            if created:
                destination.unlink(missing_ok=True)
            raise RenderError(f"cannot write {destination}: {error}") from error
        written.append(destination)
    return destinations


def _render_entry(source: str, is_template: bool, context: dict[str, Any]) -> str:
    if is_template:
        return template_environment().get_template(source).render(**context)
    return (TEMPLATES / source).read_text(encoding="utf-8")


def _entries(project: dict[str, Any]) -> list[tuple[str, str, bool]]:
    entries = list(_COMMON_FILES)
    entries.extend(_CLI_FILES if project["type"] == "cli" else _LIBRARY_FILES)
    entries.append((f"licenses/{project['license']}.txt.j2", "LICENSE", True))
    return sorted(entries, key=lambda entry: entry[1])


def _context(project: dict[str, Any]) -> dict[str, Any]:
    minimum = str(project["python"]).removeprefix(">=")
    versions = [version for version in _PYTHON_VERSIONS if _at_least(version, minimum)]
    classifiers = [
        "Development Status :: 3 - Alpha",
        "Intended Audience :: Developers",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3 :: Only",
        *(f"Programming Language :: Python :: {version}" for version in versions),
        "Topic :: Software Development :: Code Generators",
    ]
    return {
        **project,
        "min_python": minimum,
        "classifiers": classifiers,
        "python_matrix": "[" + ", ".join(f'"{version}"' for version in versions) + "]",
        "command": project.get("cli", {}).get("command", ""),
        "repository": project.get("repository"),
    }


def _at_least(version: str, minimum: str) -> bool:
    return tuple(int(part) for part in version.split(".")) >= tuple(
        int(part) for part in minimum.split(".")
    )


@lru_cache(maxsize=1)
def template_environment() -> Environment:
    """Return the shared deterministic Jinja environment.

    Cached process-wide: building a fresh Environment per template discards
    Jinja's compiled-template cache and re-reads/reparses every template
    file on each render. The environment is only mutated at construction
    (filter registration below), so sharing it is safe.
    """
    # GitHub Actions uses ${{ ... }}; custom delimiters keep Jinja out of its way.
    environment = Environment(
        loader=FileSystemLoader(str(TEMPLATES)),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        autoescape=False,
        # Templates are packaged resources; with the process-wide cached
        # environment, auto_reload would only re-stat every template file
        # on each get_template call without ever seeing a change.
        auto_reload=False,
        variable_start_string="[[",
        variable_end_string="]]",
        block_start_string="[%",
        block_end_string="%]",
        comment_start_string="[#",
        comment_end_string="#]",
        trim_blocks=True,
        lstrip_blocks=True,
    )
    environment.filters["toml_string"] = toml_string
    return environment
