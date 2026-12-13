"""Load, validate, and normalize a repocraft spec."""

from __future__ import annotations

import json
import keyword
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from repocraft.errors import SpecError
from repocraft.yaml_loader import (
    DuplicateKeyError,
    UnhashableKeyError,
    UniqueKeyLoader,
    expansion_exceeds,
)

SCHEMA_PATH = Path(__file__).resolve().parent / "schema" / "spec.schema.json"

_MAX_SPEC_BYTES = 16 * 1024 * 1024


def _check_expansion(data: Any) -> None:
    if expansion_exceeds(data):
        raise SpecError(
            "spec expansion exceeds the supported node limit (possible YAML alias amplification)"
        )


def load_spec(path: Path) -> dict[str, Any]:
    """Read and validate a YAML spec file."""
    try:
        with path.open("rb") as handle:
            chunks: list[bytes] = []
            remaining = _MAX_SPEC_BYTES + 1
            while remaining > 0:
                chunk = handle.read(min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
    except OSError as error:
        raise SpecError(f"cannot read spec {path}: {error}") from error
    if len(raw) > _MAX_SPEC_BYTES:
        raise SpecError(f"spec {path} exceeds {_MAX_SPEC_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise SpecError(f"cannot read spec {path}: {error}") from error
    return load_spec_text(text)


def load_spec_text(text: str) -> dict[str, Any]:
    """Parse and validate a YAML spec document."""
    try:
        data = yaml.load(text, Loader=UniqueKeyLoader)
    except DuplicateKeyError as error:
        raise SpecError(f"duplicate key {error.key!r} in spec") from error
    except UnhashableKeyError as error:
        raise SpecError(f"unhashable key {error.key!r} in spec") from error
    except yaml.YAMLError as error:
        raise SpecError(f"invalid YAML: {error}") from error
    except ValueError as error:
        raise SpecError(f"invalid YAML: {error}") from error
    except RecursionError as error:
        raise SpecError("invalid YAML: nesting exceeds the supported depth") from error
    if not isinstance(data, dict):
        raise SpecError("spec must be a mapping at the top level")
    _check_expansion(data)
    return validate_spec(data)


@lru_cache(maxsize=1)
def _spec_validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def validate_spec(data: dict[str, Any]) -> dict[str, Any]:
    """Validate against the JSON Schema, then apply semantic checks and defaults."""
    validator = _spec_validator()
    errors = sorted(validator.iter_errors(data), key=_error_sort_key)
    if errors:
        details = "; ".join(_describe(error) for error in errors)
        raise SpecError(f"invalid spec: {details}")
    normalized = normalize_spec(data)
    _check_semantics(normalized)
    return normalized


def normalize_spec(data: dict[str, Any]) -> dict[str, Any]:
    """Fill the documented defaults so rendering never reads an absent key."""
    project: dict[str, Any] = dict(data["project"])
    project.setdefault("version", "0.1.0")
    project.setdefault("python", ">=3.10")

    repository = project.get("repository")
    if isinstance(repository, dict):
        normalized_repository = dict(repository)
        normalized_repository.setdefault("private", True)
        project["repository"] = normalized_repository

    cli = project.get("cli")
    if isinstance(cli, dict):
        project["cli"] = dict(cli)

    return {"schema_version": data["schema_version"], "project": project}


def _error_sort_key(error: ValidationError) -> tuple[str, ...]:
    return tuple(str(part) for part in error.absolute_path)


def _describe(error: ValidationError) -> str:
    location = ".".join(str(part) for part in error.absolute_path) or "<root>"
    return f"{location}: {error.message}"


def _check_semantics(spec: dict[str, Any]) -> None:
    package = spec["project"]["package"]
    if keyword.iskeyword(package):
        raise SpecError(f"package {package!r} is a Python keyword and cannot be imported")
