"""Match short requests to deterministic snippet recipes."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

import yaml
from jsonschema import Draft202012Validator

from repocraft.errors import RecipeError
from repocraft.render import template_environment
from repocraft.yaml_loader import (
    DuplicateKeyError,
    UnhashableKeyError,
    UniqueKeyLoader,
    expansion_exceeds,
)

if TYPE_CHECKING:
    from importlib.abc import Traversable

_INTEGER = re.compile(r"-?[0-9]+")
# Jinja resolves these names to its own literals, so templates could never read them.
_JINJA_LITERALS = frozenset({"false", "none", "true"})


@dataclass(frozen=True)
class Parameter:
    """One validated integer parameter of a recipe."""

    name: str
    minimum: int
    maximum: int
    default: int


@dataclass(frozen=True)
class Recipe:
    """A validated recipe with its templates already loaded."""

    id: str
    version: str
    description: str
    triggers: tuple[str, ...]
    parameters: tuple[Parameter, ...]
    code_template: str
    test_template: str


@dataclass(frozen=True)
class GeneratedFile:
    """One generated file, named relative to the output directory."""

    name: str
    content: str


def load_recipes(base: Traversable | None = None) -> tuple[Recipe, ...]:
    """Load and validate every recipe, sorted by file name."""
    root = base if base is not None else resources.files("repocraft").joinpath("recipes")
    schema = _load_schema()
    entries = sorted(root.iterdir(), key=lambda entry: entry.name)
    recipes = tuple(
        _load_recipe(root, entry, schema) for entry in entries if entry.name.endswith(".yaml")
    )
    if not recipes:
        raise RecipeError(f"no recipes found in {root}")
    return recipes


def select_recipe(request: str, recipes: Sequence[Recipe]) -> Recipe:
    """Return the single recipe matching request; never guesses between matches."""
    tokens = _normalize(request).split()
    if not tokens:
        raise RecipeError("request is empty; run 'repocraft recipes' to list available recipes")
    if any(char.isdigit() for token in tokens for char in token):
        raise RecipeError(
            "numbers in free text are not interpreted; pass --param name=value instead"
        )
    matches = [
        recipe
        for recipe in recipes
        if any(_matches(tokens, trigger) for trigger in recipe.triggers)
    ]
    if not matches:
        raise RecipeError(
            f"no recipe matches {request!r}; run 'repocraft recipes' to list available recipes"
        )
    if len(matches) > 1:
        listed = ", ".join(recipe.id for recipe in matches)
        raise RecipeError(f"request matches more than one recipe ({listed}); name exactly one")
    return matches[0]


def resolve_parameters(recipe: Recipe, overrides: Mapping[str, str]) -> dict[str, int]:
    """Return recipe defaults with validated command-line overrides applied."""
    by_name = {parameter.name: parameter for parameter in recipe.parameters}
    values = {parameter.name: parameter.default for parameter in recipe.parameters}
    for name in sorted(overrides):
        parameter = by_name.get(name)
        if parameter is None:
            raise RecipeError(f"recipe {recipe.id!r} has no parameter {name!r}")
        raw = overrides[name].strip()
        if not _INTEGER.fullmatch(raw):
            raise RecipeError(f"parameter {name!r} must be an integer")
        value = int(raw)
        if not parameter.minimum <= value <= parameter.maximum:
            raise RecipeError(
                f"parameter {name!r} must be between {parameter.minimum} and {parameter.maximum}"
            )
        values[name] = value
    return values


def render_recipe(recipe: Recipe, parameters: Mapping[str, int]) -> tuple[GeneratedFile, ...]:
    """Render the recipe's code and test files from validated parameters."""
    environment = template_environment()
    context = dict(parameters)
    return (
        GeneratedFile(
            name=f"{recipe.id}.py",
            content=environment.from_string(recipe.code_template).render(context),
        ),
        GeneratedFile(
            name=f"test_{recipe.id}.py",
            content=environment.from_string(recipe.test_template).render(context),
        ),
    )


_MAX_RECIPE_BYTES = 16 * 1024 * 1024


def _validate_generated_name(name: str) -> None:
    candidate = Path(name)
    # Path("/abs/x") is not absolute on Windows (no drive), yet it is rooted
    # and escapes the output directory there; check both path flavours so a
    # POSIX-absolute or drive-relative name is refused on every platform.
    windows_candidate = PureWindowsPath(name)
    if (
        not name
        or "\x00" in name
        or candidate.is_absolute()
        or candidate.anchor
        or PurePosixPath(name).is_absolute()
        or windows_candidate.is_absolute()
        or windows_candidate.drive
        or name.startswith(("/", "\\"))
        or ".." in candidate.parts
        or ".." in windows_candidate.parts
        or ".." in PurePosixPath(name).parts
    ):
        raise RecipeError(f"unsafe generated file name {name!r}: escapes the output directory")


def write_files(
    files: Sequence[GeneratedFile], output: Path, *, dry_run: bool = False
) -> tuple[Path, ...]:
    """Write generated files and refuse to overwrite existing paths."""
    if output.exists() and not output.is_dir():
        raise RecipeError(f"output path {output} is not a directory")
    for file in files:
        _validate_generated_name(file.name)
    targets = tuple(output / file.name for file in files)
    # lexists via is_symlink too: a dangling symlink passes exists() but a
    # plain write would follow it outside the output directory.
    existing = [target for target in targets if target.exists() or target.is_symlink()]
    if existing:
        raise RecipeError(f"refusing to overwrite {existing[0]}")
    if dry_run:
        return targets
    for file in files:
        try:
            file.content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise RecipeError(
                f"generated file {file.name!r} is not encodable as UTF-8: {error}"
            ) from error
    try:
        output.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise RecipeError(f"cannot create output directory {output}: {error}") from error
    written: list[Path] = []
    for file, target in zip(files, targets, strict=True):
        created = False
        try:
            # Exclusive create: never follows a symlink planted at target.
            with target.open("x", encoding="utf-8", newline="\n") as handle:
                created = True
                handle.write(file.content)
        except (OSError, UnicodeEncodeError) as error:
            for path in written:
                path.unlink(missing_ok=True)
            if created:
                target.unlink(missing_ok=True)
            raise RecipeError(f"cannot write {target}: {error}") from error
        written.append(target)
    return targets


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    text = (
        resources.files("repocraft")
        .joinpath("schema")
        .joinpath("recipe.schema.json")
        .read_text(encoding="utf-8")
    )
    schema: dict[str, Any] = json.loads(text)
    return schema


def _load_recipe(root: Traversable, entry: Traversable, schema: dict[str, Any]) -> Recipe:
    try:
        with entry.open("rb") as handle:
            chunks: list[bytes] = []
            remaining = _MAX_RECIPE_BYTES + 1
            while remaining > 0:
                chunk = handle.read(min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
    except OSError as error:
        raise RecipeError(f"cannot read recipe {entry.name}: {error}") from error
    if len(raw) > _MAX_RECIPE_BYTES:
        raise RecipeError(f"recipe {entry.name} exceeds {_MAX_RECIPE_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RecipeError(f"invalid YAML in recipe {entry.name}: {error}") from error
    try:
        data = yaml.load(text, Loader=UniqueKeyLoader)
    except DuplicateKeyError as error:
        raise RecipeError(f"duplicate key {error.key!r} in recipe") from error
    except UnhashableKeyError as error:
        raise RecipeError(f"unhashable key {error.key!r} in recipe") from error
    except yaml.YAMLError as error:
        raise RecipeError(f"invalid YAML in recipe {entry.name}: {error}") from error
    except ValueError as error:
        raise RecipeError(f"invalid YAML in recipe {entry.name}: {error}") from error
    except RecursionError as error:
        raise RecipeError(
            f"invalid YAML in recipe {entry.name}: nesting exceeds the supported depth"
        ) from error
    if not isinstance(data, dict):
        raise RecipeError(f"recipe {entry.name} must be a mapping at the top level")
    if expansion_exceeds(data):
        raise RecipeError(
            f"recipe {entry.name} expansion exceeds the supported node limit "
            "(possible YAML alias amplification)"
        )
    details = _format_errors(Draft202012Validator(schema), data)
    if details:
        raise RecipeError(f"invalid recipe {entry.name}: {details}")
    recipe_id: str = data["id"]
    if entry.name != f"{recipe_id}.yaml":
        raise RecipeError(f"recipe id {recipe_id!r} must match file name {entry.name!r}")
    triggers = tuple(str(trigger) for trigger in data["triggers"])
    for trigger in triggers:
        if not _normalize(trigger):
            raise RecipeError(f"recipe {recipe_id!r} has a trigger with no letters or digits")
    return Recipe(
        id=recipe_id,
        version=data["version"],
        description=data["description"],
        triggers=triggers,
        parameters=_parse_parameters(data["parameters"]),
        code_template=_template(root, recipe_id, f"{recipe_id}.py.j2"),
        test_template=_template(root, recipe_id, f"test_{recipe_id}.py.j2"),
    )


def _parse_parameters(
    raw: dict[str, dict[str, Any]],
) -> tuple[Parameter, ...]:
    parameters: list[Parameter] = []
    for name in sorted(raw):
        if name in _JINJA_LITERALS:
            raise RecipeError(f"parameter {name!r} is a Jinja literal and cannot be used as a name")
        definition = raw[name]
        minimum: int = definition["minimum"]
        maximum: int = definition["maximum"]
        default: int = definition["default"]
        if minimum > maximum:
            raise RecipeError(f"parameter {name!r} has a minimum greater than its maximum")
        if not minimum <= default <= maximum:
            raise RecipeError(f"parameter {name!r} default is outside its bounds")
        parameters.append(Parameter(name=name, minimum=minimum, maximum=maximum, default=default))
    return tuple(parameters)


def _template(root: Traversable, recipe_id: str, name: str) -> str:
    template = root.joinpath(name)
    if not template.is_file():
        raise RecipeError(f"recipe {recipe_id!r} is missing {name}")
    return template.read_text(encoding="utf-8")


def _format_errors(validator: Draft202012Validator, data: Any) -> str:
    errors = sorted(
        validator.iter_errors(data),
        key=lambda error: tuple(str(part) for part in error.absolute_path),
    )
    return "; ".join(
        f"{'.'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in errors
    )


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    unaccented = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", unaccented.casefold()))


def _matches(tokens: Sequence[str], trigger: str) -> bool:
    expected = _normalize(trigger).split()
    size = len(expected)
    if size > len(tokens):
        return False
    for start in range(len(tokens) - size + 1):
        window = tokens[start : start + size]
        if all(token.startswith(part) for token, part in zip(window, expected, strict=True)):
            return True
    return False
