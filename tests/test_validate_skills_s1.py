from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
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
        "description: >2- # comment\n  Indented block scalar with comment.",
        "description: |2\n  Explicit indent indicator block scalar.",
        "description: |+ # keep\n  Keep-chomp block scalar with comment.",
        "description: First line\n  indented continuation line.",
        "description: First line\n\n  continuation line after blank line.",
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


def test_single_line_description_followed_by_blank_line_and_metadata_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skill_dir = _write_minimal_skill(
        tmp_path,
        description_block="description: Valid single-line description.\n\nmetadata:\n  author: neatlogs",
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert errors == []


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
        'neatlogs --host "$NEATLOGS_CLI_HOST" ping',
        'neatlogs --project "$NEATLOGS_CLI_PROJECT" fixes list --json',
        'neatlogs --host "$NEATLOGS_CLI_HOST" --credential-source token triage run',
        'neatlogs --host "$NEATLOGS_CLI_HOST" --credential-source token findings create --title "bug"',
        'neatlogs --host "$NEATLOGS_CLI_HOST" agent guide',
        'neatlogs --host "$NEATLOGS_CLI_HOST" \\\n  --credential-source profile --project "$P" \\\n  traces log "<id>" --json',
        "neatlogs-cli fixes list",
        "npx neatlogs-cli@0.4.0 findings create",
        "npx -y neatlogs-cli@0.4.0 findings create",
        "npx --yes neatlogs-cli@0.4.0 fixes list",
        'neatlogs --host "$NEATLOGS_CLI_HOST" --project "$P" -- fixes list',
    ],
)
def test_unshipped_040_cli_commands_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    direct_errors: list[str] = []
    VALIDATOR.validate_forbidden_markdown_content(
        f"```bash\n{command}\n```\n", direct_errors, "fixture"
    )
    assert any("unshipped CLI command" in err for err in direct_errors)

    skill_dir = _write_minimal_skill(
        tmp_path,
        body=f"# Example\n\n```bash\n{command}\n```\n",
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("unshipped CLI command" in err for err in errors)


@pytest.mark.parametrize(
    "command",
    [
        "neatlogs --version",
        'neatlogs --host "$NEATLOGS_CLI_HOST" --profile "$NEATLOGS_CLI_PROFILE" --credential-source profile --project "$NEATLOGS_CLI_PROJECT" whoami --json',
        'neatlogs --host "$NEATLOGS_CLI_HOST" --project "$NEATLOGS_CLI_PROJECT" sessions list --limit 10 --json',
        'neatlogs --host "$NEATLOGS_CLI_HOST" --project "$NEATLOGS_CLI_PROJECT" sessions get "<session-id>" --limit 20 --json',
        'neatlogs --host "$NEATLOGS_CLI_HOST" --project "$NEATLOGS_CLI_PROJECT" traces list --limit 10 --json',
        'neatlogs --host "$NEATLOGS_CLI_HOST" --project "$NEATLOGS_CLI_PROJECT" traces context "<trace-id>" --wait --json',
        'neatlogs --host "$NEATLOGS_CLI_HOST" --project "$NEATLOGS_CLI_PROJECT" incidents list --json',
        'neatlogs --host "$NEATLOGS_CLI_HOST" --project "$NEATLOGS_CLI_PROJECT" findings list --json',
        "neatlogs --host https://ping.example.com --project triage-bot sessions list --json",
        'neatlogs --host="https://ping.example.com" --project="triage" traces list --json',
        "neatlogs --project=fixes --host=https://agent.example.com whoami --json",
        'neatlogs --host "$NEATLOGS_CLI_HOST" --project "fixes" sessions list --json',
        'neatlogs --host "$NEATLOGS_CLI_HOST" \\\n  --profile "$NEATLOGS_CLI_PROFILE" \\\n  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" \\\n  traces context "<trace-id>" --wait --json',
        "neatlogs doctor --local --json",
    ],
)
def test_shipped_030_cli_commands_have_zero_false_positives(command: str) -> None:
    errors: list[str] = []
    VALIDATOR.validate_forbidden_markdown_content(
        f"```bash\n{command}\n```\n", errors, "fixture"
    )
    assert errors == []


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


def test_sync_shared_references_cleans_up_removed_shared_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    for fname in (*VALIDATOR.REQUIRED_SHARED_FILES, "obsolete-shared.md"):
        (shared_dir / fname).write_text(f"# Canonical {fname}\n", encoding="utf-8")
    for skill_name in VALIDATOR.SHARED_CONSUMING_SKILLS:
        refs = tmp_path / "skills" / skill_name / "references"
        refs.mkdir(parents=True)
    local_ref = tmp_path / "skills" / "neatlogs-py" / "references" / "local-only.md"
    local_ref.write_text("# Local skill reference\n", encoding="utf-8")

    count, errors = SYNCER.sync_shared_references(tmp_path, check=False)
    assert errors == []
    assert count == 4 * len(VALIDATOR.SHARED_CONSUMING_SKILLS)

    # Remove the extra shared file and prove --check and validator reject stale copies.
    (shared_dir / "obsolete-shared.md").unlink()
    _, stale_sync_errors = SYNCER.sync_shared_references(tmp_path, check=True)
    assert any("stale synced file" in err for err in stale_sync_errors)
    stale_val_errors: list[str] = []
    VALIDATOR.validate_shared_references(stale_val_errors)
    assert any("stale synced file" in err for err in stale_val_errors)

    # Re-running sync deletes stale synced copies while preserving skill-local files.
    new_count, resync_errors = SYNCER.sync_shared_references(tmp_path, check=False)
    assert resync_errors == []
    assert new_count == 3 * len(VALIDATOR.SHARED_CONSUMING_SKILLS)
    assert local_ref.is_file()
    for skill_name in VALIDATOR.SHARED_CONSUMING_SKILLS:
        assert not (
            tmp_path / "skills" / skill_name / "references" / "obsolete-shared.md"
        ).exists()
    _, post_check_errors = SYNCER.sync_shared_references(tmp_path, check=True)
    assert post_check_errors == []
    post_val_errors: list[str] = []
    VALIDATOR.validate_shared_references(post_val_errors)
    assert post_val_errors == []


def test_main_invokes_validate_shared_references_and_fails_on_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    for fname in VALIDATOR.REQUIRED_SHARED_FILES:
        (shared_dir / fname).write_text(f"# Canonical {fname}\n", encoding="utf-8")
    for skill_name in VALIDATOR.SHARED_CONSUMING_SKILLS:
        (tmp_path / "skills" / skill_name).mkdir(parents=True)

    _, sync_errors = SYNCER.sync_shared_references(tmp_path, check=False)
    assert sync_errors == []

    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    for fn_name in (
        "validate_plugin_metadata",
        "validate_contract",
        "validate_doctor_contract",
        "validate_launch_support_manifest",
        "validate_publishing_workflow",
    ):
        monkeypatch.setattr(VALIDATOR, fn_name, lambda *args, **kwargs: None)

    assert VALIDATOR.main() == 0
    capsys.readouterr()

    drifted = tmp_path / "skills" / "neatlogs-py" / "references" / "phase-0-repo-scan.md"
    drifted.write_text("# Drifted copy\n", encoding="utf-8")

    assert VALIDATOR.main() == 1
    captured = capsys.readouterr()
    assert "drifted from shared/phase-0-repo-scan.md" in captured.err


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    [
        ("remove_session_name", "attributes['neatlogs.session.name'] with maxLength 255"),
        ("wrong_max_length", "attributes['neatlogs.session.name'] with maxLength 255"),
        ("wrong_type", "attributes['neatlogs.session.name'] with maxLength 255"),
        ("remove_session_glob", "neatlogs.session.*"),
        ("remove_end_user_glob", "neatlogs.end_user.*"),
    ],
)
def test_validate_contract_rejects_session_name_and_compat_regressions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    expected_error: str,
) -> None:
    tmp_contract_dir = tmp_path / "contracts" / "v2"
    shutil.copytree(ROOT / "contracts" / "v2", tmp_contract_dir)
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "CONTRACT_DIR", tmp_contract_dir)

    baseline_errors: list[str] = []
    VALIDATOR.validate_contract(baseline_errors)
    assert baseline_errors == []

    schema_path = tmp_contract_dir / "neatlogs-telemetry.schema.json"
    manifest_path = tmp_contract_dir / "manifest.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    attrs = schema["properties"]["attributes"]["properties"]
    direct_compat = next(
        entry
        for entry in schema["x-neatlogs-policy"]["compatibility"]
        if entry["dialect"] == "neatlogs-direct"
    )
    if mutation == "remove_session_name":
        del attrs["neatlogs.session.name"]
    elif mutation == "wrong_max_length":
        attrs["neatlogs.session.name"]["maxLength"] = 256
    elif mutation == "wrong_type":
        attrs["neatlogs.session.name"]["type"] = "integer"
    elif mutation == "remove_session_glob":
        direct_compat["patterns"].remove("neatlogs.session.*")
    elif mutation == "remove_end_user_glob":
        direct_compat["patterns"].remove("neatlogs.end_user.*")

    mutated_bytes = (json.dumps(schema, indent=2) + "\n").encode("utf-8")
    schema_path.write_bytes(mutated_bytes)
    manifest["schema_sha256"] = hashlib.sha256(mutated_bytes).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    errors: list[str] = []
    VALIDATOR.validate_contract(errors)
    assert any(expected_error in err for err in errors)


def test_repo_passes_full_s1_validator_and_sync_check() -> None:
    count, sync_errors = SYNCER.sync_shared_references(ROOT, check=True)
    assert sync_errors == []
    assert count == 18
    assert VALIDATOR.main() == 0
