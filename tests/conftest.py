"""Shared pytest helpers and singleton validator loader across test modules."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PATH = ROOT / "scripts" / "validate-skills.py"
VALIDATOR_MODULE_NAME = "validate_skills"


def load_validator() -> ModuleType:
    """Load scripts/validate-skills.py once and share via sys.modules['validate_skills']."""
    existing = sys.modules.get(VALIDATOR_MODULE_NAME)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(VALIDATOR_MODULE_NAME, VALIDATOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[VALIDATOR_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(VALIDATOR_MODULE_NAME, None)
        raise
    return module
