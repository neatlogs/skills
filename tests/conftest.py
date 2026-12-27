"""Shared pytest helpers, session fixtures, and singleton script loaders across test modules."""
from __future__ import annotations

import functools
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PATH = ROOT / "scripts" / "validate-skills.py"
VALIDATOR_MODULE_NAME = "validate_skills"
SYNCER_PATH = ROOT / "scripts" / "sync-shared-references.py"
SYNCER_MODULE_NAME = "sync_shared_references"
BUILDER_PATH = ROOT / "scripts" / "build-preview-marketplace.py"
BUILDER_MODULE_NAME = "build_preview_marketplace"

_CACHED_PREVIEW_MARKETPLACE: Path | None = None


def _load_singleton_module(module_name: str, script_path: Path) -> ModuleType:
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def load_validator() -> ModuleType:
    """Load scripts/validate-skills.py once and share via sys.modules['validate_skills']."""
    return _load_singleton_module(VALIDATOR_MODULE_NAME, VALIDATOR_PATH)


def load_syncer() -> ModuleType:
    """Load scripts/sync-shared-references.py once and share via sys.modules['sync_shared_references']."""
    return _load_singleton_module(SYNCER_MODULE_NAME, SYNCER_PATH)


def load_marketplace_builder() -> ModuleType:
    """Load scripts/build-preview-marketplace.py once and share via sys.modules['build_preview_marketplace']."""
    return _load_singleton_module(BUILDER_MODULE_NAME, BUILDER_PATH)


def get_built_preview_marketplace(
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    """Build the self-contained preview marketplace once per session and cache its path."""
    global _CACHED_PREVIEW_MARKETPLACE
    if _CACHED_PREVIEW_MARKETPLACE is not None and _CACHED_PREVIEW_MARKETPLACE.is_dir():
        return _CACHED_PREVIEW_MARKETPLACE
    out = tmp_path_factory.mktemp("preview_marketplace") / "preview"
    assert load_marketplace_builder().main(["--out", str(out)]) == 0
    _CACHED_PREVIEW_MARKETPLACE = out
    return out


@pytest.fixture(scope="session")
def built_preview_marketplace(
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    """Session-scoped self-contained preview marketplace directory."""
    return get_built_preview_marketplace(tmp_path_factory)


@functools.lru_cache(maxsize=1)
def get_repo_markdown_corpus() -> tuple[tuple[Path, str], ...]:
    """Read and cache ``(md_path, text)`` across ``sorted(ROOT.rglob("*.md"))`` once per session."""
    return tuple(
        (md_path, md_path.read_text(encoding="utf-8"))
        for md_path in sorted(ROOT.rglob("*.md"))
        if md_path.is_file()
    )


@pytest.fixture(scope="session")
def repo_markdown_corpus() -> tuple[tuple[Path, str], ...]:
    """Session-scoped immutable ``(path, content)`` corpus for read-only Markdown parity tests."""
    return get_repo_markdown_corpus()
