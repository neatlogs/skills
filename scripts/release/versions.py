"""Explicit version groups. Every file in a group carries one version; CI validates each group.

- skills: the published skills and legacy marketplace, released by weekly.py with skills-v* tags.
- neatlogs-plugin-preview: the unified plugin, listed only in preview/ until a compatible CLI is
  published. It is not released by weekly.py.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

VERSION_GROUPS: dict[str, dict[str, tuple[str, ...]]] = {
    "skills": {
        ".claude-plugin/plugin.json": ("version",),
        ".claude-plugin/marketplace.json": ("plugins", "*", "version"),
        "contracts/launch-support-manifest.json": ("skills_version",),
    },
    "neatlogs-plugin-preview": {
        "plugins/neatlogs/.claude-plugin/plugin.json": ("version",),
        "plugins/neatlogs/plugin.json": ("version",),
        "preview/.claude-plugin/marketplace.json": ("plugins", "*", "version"),
    },
}


def _read(path: Path | str) -> dict:
    with open(path, "rb") as fh:
        return json.loads(fh.read())


def _values(data: object, keys: tuple[str, ...]) -> list[object]:
    if not keys:
        return [data]
    key, rest = keys[0], keys[1:]
    if key == "*":
        return [value for item in (data if isinstance(data, list) else []) for value in _values(item, rest)]
    return _values(data.get(key) if isinstance(data, dict) else None, rest)


def group_versions(
    root: Path,
    group: str,
    payloads: dict[str, dict] | None = None,
) -> list[tuple[str, object]]:
    """Every (file, version) in the group, one entry per versioned value."""
    found: list[tuple[str, object]] = []
    root_str = os.fspath(root)
    for relative, keys in VERSION_GROUPS[group].items():
        data = _read(os.path.join(root_str, relative))
        if payloads is not None:
            payloads[relative] = data
        for value in _values(data, keys):
            found.append((relative, value))
    return found


def _assign(data: object, keys: tuple[str, ...], version: str) -> None:
    key, rest = keys[0], keys[1:]
    if key == "*":
        for item in data if isinstance(data, list) else []:
            _assign(item, rest, version)
    elif rest:
        _assign(data[key], rest, version)
    else:
        data[key] = version


def set_group_version(
    root: Path,
    group: str,
    version: str,
    payloads: dict[str, dict] | None = None,
) -> None:
    for relative, keys in VERSION_GROUPS[group].items():
        path = root / relative
        data = payloads[relative] if payloads is not None and relative in payloads else _read(path)
        _assign(data, keys, version)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
