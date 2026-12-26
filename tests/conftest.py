"""Shared pytest helpers and singleton script loaders across test modules."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PATH = ROOT / "scripts" / "validate-skills.py"
VALIDATOR_MODULE_NAME = "validate_skills"
SYNCER_PATH = ROOT / "scripts" / "sync-shared-references.py"
SYNCER_MODULE_NAME = "sync_shared_references"
BUILDER_PATH = ROOT / "scripts" / "build-preview-marketplace.py"
BUILDER_MODULE_NAME = "build_preview_marketplace"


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
