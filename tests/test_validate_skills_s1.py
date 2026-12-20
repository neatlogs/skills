from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VALIDATOR = _load_module("validate_skills_s1", ROOT / "scripts" / "validate-skills.py")
SYNCER = _load_module("sync_shared_references", ROOT / "scripts" / "sync-shared-references.py")


def _write_minimal_skill(
    root: Path,
    skill_id: str = "neatlogs-example",
    *,
    description_block: str = "description: Single-line modular skill description.",
    body: str = "# Example\n\nConcise guidance.\n",
    references: dict[str, str] | None = None,
) -> Path:
    skill_dir = root / "skills" / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest = f"---\nname: {skill_id}\n{description_block}\n---\n\n{body}"
    (skill_dir / "SKILL.md").write_text(manifest, encoding="utf-8")
    if references:
        refs_dir = skill_dir / "references"
        refs_dir.mkdir(parents=True, exist_ok=True)
        for fname, content in references.items():
            (refs_dir / fname).write_text(content, encoding="utf-8")
    return skill_dir


def _minimal_doctor_safety_gate(language: str = "python") -> str:
    local = "\n".join(f"`{cmd}`" for cmd in VALIDATOR.DOCTOR_COMMANDS[language])
    probe = "\n".join(f"`{cmd}`" for cmd in VALIDATOR.DOCTOR_PROBE_COMMANDS[language])
    return f"""## Safety gate

Detect the package manager and verify the installed SDK. Use the latest published
stable release for upgrade guidance, never downgrade a newer compatible release,
and fail closed if unsupported. Run:
{local}
Require `neatlogs.doctor/v2`, `runtime.language`, and `runtime.schema_version`.
Local mode is network-free. Preserve every `reason_code` and `remediation_code`;
only safe/fixable codes may edit code. Keep reruns idempotent with rollback and
manual recovery steps. With explicit user approval run:
{probe}
Probe emits a four-span trace to `/v1/traces` and reads `/api/traces/v3/{{trace_id}}`.
Never treat HTTP 2xx or exporter flush as proof.
"""


def test_escaping_parent_markdown_link_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "phase-0-repo-scan.md").write_text("# Shared\n", encoding="utf-8")
    skill_dir = _write_minimal_skill(
        tmp_path,
        body="# Example\n\nSee [shared](../../shared/phase-0-repo-scan.md).\n",
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("escapes its published skill directory" in err for err in errors)


def test_escaping_nonexistent_parent_link_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skill_dir = _write_minimal_skill(
        tmp_path,
        body="# Example\n\nSee [outside](../outside.md).\n",
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("escapes its published skill directory" in err for err in errors)


@pytest.mark.parametrize(
    "description_block",
    [
        "description: >\n  Folded multiline description.",
        "description: |\n  Literal multiline description.",
        "description: >-\n  Chomped folded description.",
        "description: First line\n  indented continuation line.",
    ],
)
def test_multiline_frontmatter_description_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, description_block: str
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skill_dir = _write_minimal_skill(tmp_path, description_block=description_block)
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("frontmatter description must be a single line" in err for err in errors)


def test_drifted_shared_copy_is_rejected_by_validator_and_syncer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    for fname in VALIDATOR.REQUIRED_SHARED_FILES:
        (shared_dir / fname).write_text(f"# Canonical {fname}\n", encoding="utf-8")
    for skill_name in VALIDATOR.SHARED_CONSUMING_SKILLS:
        (tmp_path / "skills" / skill_name).mkdir(parents=True)

    # First sync cleanly and verify both pass.
    count, sync_errors = SYNCER.sync_shared_references(tmp_path, check=False)
    assert sync_errors == []
    assert count == len(VALIDATOR.REQUIRED_SHARED_FILES) * len(
        VALIDATOR.SHARED_CONSUMING_SKILLS
    )
    check_count, check_errors = SYNCER.sync_shared_references(tmp_path, check=True)
    assert check_errors == []
    assert check_count == count
    val_errors: list[str] = []
    VALIDATOR.validate_shared_references(val_errors)
    assert val_errors == []

    # Introduce drift into one synced copy and prove both tools reject it.
    drifted = tmp_path / "skills" / "neatlogs-py" / "references" / "phase-0-repo-scan.md"
    drifted.write_text("# Drifted copy\n", encoding="utf-8")

    _, drift_sync_errors = SYNCER.sync_shared_references(tmp_path, check=True)
    assert any("drifted from shared/phase-0-repo-scan.md" in err for err in drift_sync_errors)

    drift_val_errors: list[str] = []
    VALIDATOR.validate_shared_references(drift_val_errors)
    assert any("drifted from shared/phase-0-repo-scan.md" in err for err in drift_val_errors)


def test_oversized_shared_file_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    for fname in VALIDATOR.REQUIRED_SHARED_FILES:
        (shared_dir / fname).write_text(f"# Canonical {fname}\n", encoding="utf-8")
    (shared_dir / "phase-0-repo-scan.md").write_text("x" * 4501, encoding="utf-8")
    for skill_name in VALIDATOR.SHARED_CONSUMING_SKILLS:
        (tmp_path / "skills" / skill_name).mkdir(parents=True)

    _, sync_errors = SYNCER.sync_shared_references(tmp_path, check=False)
    assert any("exceeds limit 4500 B" in err for err in sync_errors)

    val_errors: list[str] = []
    VALIDATOR.validate_shared_references(val_errors)
    assert any("exceeds shared cap of 4500 B" in err for err in val_errors)


@pytest.mark.parametrize(
    "identifier",
    [
        "session_custom_fields",
        "sessionCustomFields",
        "SessionCustomFields",
    ],
)
def test_nonexistent_session_custom_fields_identifiers_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identifier: str
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skill_dir = _write_minimal_skill(
        tmp_path,
        body="# Example\n\nSee [sessions](references/sessions.md).\n",
        references={"sessions.md": f"# Sessions\n\nUse `{identifier}` here.\n"},
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any(
        "non-existent SDK identifier" in err and identifier in err for err in errors
    )


@pytest.mark.parametrize(
    "command",
    [
        "neatlogs fixes list",
        "neatlogs triage run",
        "neatlogs agent start",
        "neatlogs ping",
        "neatlogs findings create --title foo",
        "neatlogs traces log abc123",
    ],
)
def test_unshipped_040_cli_commands_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skill_dir = _write_minimal_skill(
        tmp_path,
        body=f"# Example\n\n```bash\n{command}\n```\n",
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("unshipped CLI command" in err for err in errors)


def test_over_budget_modular_non_doctor_skill_lines_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    body = "# Example\n" + "\n".join(f"line {i}" for i in range(180)) + "\n"
    skill_dir = _write_minimal_skill(tmp_path, body=body)
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("exceeds modular skill cap of 180" in err for err in errors)


def test_over_budget_modular_non_doctor_skill_bytes_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    body = "# Example\n\n" + ("a" * 6800) + "\n"
    skill_dir = _write_minimal_skill(tmp_path, body=body)
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("exceeds skill cap of 6800 B" in err for err in errors)


def test_over_budget_modular_non_doctor_combined_bytes_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    body = "# Example\n\nSee [guide](references/guide.md).\n\n" + ("a" * 6200) + "\n"
    skill_dir = _write_minimal_skill(
        tmp_path,
        body=body,
        references={"guide.md": "# Guide\n\n" + ("b" * 7000) + "\n"},
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("exceeds 13000 B" in err for err in errors)


def test_over_budget_doctor_skill_non_safety_gate_lines_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    extra_lines = "\n".join(f"note {i}" for i in range(160))
    body = f"# Python Skill\n\n{_minimal_doctor_safety_gate('python')}\n## Extra\n{extra_lines}\n"
    skill_dir = _write_minimal_skill(tmp_path, skill_id="neatlogs-py", body=body)
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("non-Safety-gate lines exceeds cap of 160" in err for err in errors)


def test_over_budget_doctor_skill_combined_shared_bytes_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    body = (
        f"# Python Skill\n\nSee [scan](references/phase-0-repo-scan.md).\n\n"
        f"{_minimal_doctor_safety_gate('python')}\n## Notes\n\n"
        + ("a" * 9200)
        + "\n"
    )
    skill_dir = _write_minimal_skill(
        tmp_path,
        skill_id="neatlogs-py",
        body=body,
        references={"phase-0-repo-scan.md": "# Scan\n\n" + ("b" * 4000) + "\n"},
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("exceeds 13000 B" in err for err in errors)


def test_telemetry_contract_v2_2_0_schema_manifest_and_session_name_bounds() -> None:
    schema_path = ROOT / "contracts" / "v2" / "neatlogs-telemetry.schema.json"
    manifest_path = ROOT / "contracts" / "v2" / "manifest.json"
    readme_path = ROOT / "contracts" / "v2" / "README.md"

    schema_bytes = schema_path.read_bytes()
    schema = json.loads(schema_bytes)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    readme = readme_path.read_text(encoding="utf-8")

    assert manifest["contract_version"] == "2.2.0"
    assert schema["x-neatlogs-policy"]["contract_version"] == "2.2.0"
    assert manifest["schema_sha256"] == hashlib.sha256(schema_bytes).hexdigest()
    assert "Contract version: `2.2.0`" in readme

    direct_compat = next(
        entry
        for entry in schema["x-neatlogs-policy"]["compatibility"]
        if entry["dialect"] == "neatlogs-direct"
    )
    assert "neatlogs.session.*" in direct_compat["patterns"]
    assert "neatlogs.end_user.*" in direct_compat["patterns"]

    validator = Draft202012Validator(schema)
    golden = json.loads(
        (ROOT / "contracts" / "v2" / "golden" / "llm-tool-envelope.json").read_text(
            encoding="utf-8"
        )
    )

    valid_copy = json.loads(json.dumps(golden))
    valid_copy["attributes"]["neatlogs.session.name"] = "s" * 255
    assert validator.is_valid(valid_copy)

    too_long = json.loads(json.dumps(golden))
    too_long["attributes"]["neatlogs.session.name"] = "s" * 256
    assert not validator.is_valid(too_long)

    wrong_type = json.loads(json.dumps(golden))
    wrong_type["attributes"]["neatlogs.session.name"] = 12345
    assert not validator.is_valid(wrong_type)


def test_over_budget_doctor_skill_total_lines_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    padded_gate = _minimal_doctor_safety_gate("python") + ("\n" + "gate line\n" * 110)
    extra_lines = "\n".join(f"note {i}" for i in range(145))
    body = f"# Python Skill\n\n{padded_gate}\n## Extra\n{extra_lines}\n"
    skill_dir = _write_minimal_skill(tmp_path, skill_id="neatlogs-py", body=body)
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("exceeds Doctor-gated skill cap of 260" in err for err in errors)


@pytest.mark.parametrize(
    ("skill_id", "limit"),
    [
        ("neatlogs-local-testing", 18000),
        ("neatlogs-public-api-cli", 8500),
    ],
)
def test_legacy_ratcheted_non_doctor_skills_reject_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, skill_id: str, limit: int
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    body = "# Ratcheted\n\n" + ("a" * limit) + "\n"
    skill_dir = _write_minimal_skill(tmp_path, skill_id=skill_id, body=body)
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any(f"exceeds skill cap of {limit} B" in err for err in errors)


def test_repo_passes_full_s1_validator_and_sync_check() -> None:
    count, sync_errors = SYNCER.sync_shared_references(ROOT, check=True)
    assert sync_errors == []
    assert count == 18
    assert VALIDATOR.main() == 0
