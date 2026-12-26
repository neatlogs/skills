"""A Markdown link may carry a title: ``[text](path "Title")``.

``local_link_target`` stripped the fragment and the query off the raw target but never dropped the
optional CommonMark link title, so ``[setup](setup.md "Setup")`` resolved to the literal path
``setup.md "Setup"`` and the validator reported a broken local link for a link that is correct.
The same applies to a single-quoted title and to a title on a link that also carries a fragment.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "validate_skills", ROOT / "scripts" / "validate-skills.py"
)
assert SPEC and SPEC.loader
VALIDATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VALIDATOR)


def _skill(tmp_path: Path, body: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skill_dir = tmp_path / "skills" / "neatlogs-example"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"""---
name: neatlogs-example
description: Example skill.
---

# Example

{body}
"""
    )
    (skill_dir / "setup.md").write_text("# Setup\n")
    return skill_dir


def test_plain_link_to_an_existing_file_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill_dir = _skill(tmp_path, "See [setup](setup.md).", monkeypatch)

    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)

    assert errors == []


@pytest.mark.parametrize(
    "target",
    [
        'setup.md "Setup"',
        "setup.md 'Setup'",
        'setup.md#install "Setup"',
    ],
)
def test_link_title_is_not_part_of_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    skill_dir = _skill(tmp_path, f"See [setup]({target}).", monkeypatch)

    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)

    assert errors == []


def test_missing_file_is_still_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill_dir = _skill(tmp_path, 'See [setup](missing.md "Setup").', monkeypatch)

    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)

    assert any("does not exist" in error for error in errors)
