"""Safe YAML loading that rejects duplicate mapping keys."""

from __future__ import annotations

from typing import Any

import yaml

from repocraft.errors import RepocraftError


class DuplicateKeyError(RepocraftError):
    """A YAML mapping repeats a key; the key is available on ``.key``."""

    def __init__(self, key: Any) -> None:
        super().__init__(f"duplicate key {key!r}")
        self.key = key


class UnhashableKeyError(RepocraftError):
    """A YAML mapping uses a key that cannot be hashed; the key is on ``.key``."""

    def __init__(self, key: Any) -> None:
        super().__init__(f"unhashable key {key!r}")
        self.key = key


class UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of keeping the last."""


def _construct_mapping(loader: Any, node: Any, deep: bool = False) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as error:
            raise UnhashableKeyError(key) from error
        if duplicate:
            raise DuplicateKeyError(key)
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping,
)

#: Cap on container visits when walking a loaded document. YAML aliases
#: build a shared DAG cheaply, but schema validation traverses it expanded;
#: a small document can otherwise encode exponential traversal work.
MAX_EXPANSION_NODES = 1_000_000


def expansion_exceeds(data: Any, limit: int = MAX_EXPANSION_NODES) -> bool:
    """Return True when expanded traversal of ``data`` exceeds ``limit`` visits."""
    count = 0
    stack: list[Any] = [data]
    while stack:
        count += 1
        if count > limit:
            return True
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False
