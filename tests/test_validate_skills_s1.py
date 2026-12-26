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


def test_escaping_reference_style_markdown_link_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skill_dir = _write_minimal_skill(
        tmp_path,
        body="# Example\n\nSee [x] for shared rules.\n\n[x]: ../a.md\n",
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("escapes its published skill directory" in err for err in errors)


def test_markdown_footnotes_and_fenced_ref_links_are_ignored_while_bad_ref_link_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    ok_skill = _write_minimal_skill(
        tmp_path,
        skill_id="neatlogs-footnote-ok",
        body=(
            "# Example\n\n"
            "See note[^1].\n\n"
            "[^1]: see notes\n\n"
            "```markdown\n"
            "[fenced]: ../outside.md\n"
            "```\n\n"
            "~~~text\n"
            "[tilde-fenced]: ../outside.md\n"
            "~~~\n"
        ),
    )
    ok_errors: list[str] = []
    VALIDATOR.validate_skill(ok_skill, ok_errors)
    assert ok_errors == []

    bad_skill = _write_minimal_skill(
        tmp_path,
        skill_id="neatlogs-ref-bad",
        body=(
            "# Example\n\n"
            "See note[^1] and [bad].\n\n"
            "[^1]: see notes\n"
            "[bad]: ../outside.md\n"
        ),
    )
    bad_errors: list[str] = []
    VALIDATOR.validate_skill(bad_skill, bad_errors)
    assert any(
        "local link '../outside.md' escapes its published skill directory" in err
        for err in bad_errors
    )
    assert not any("see" in err for err in bad_errors)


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
    "markdown_snippet",
    [
        "```bash\nneatlogs fixes delete fx_123\n```\n",
        "```bash\nneatlogs triage run\n```\n",
        "```bash\nneatlogs agent start\n```\n",
        "```bash\nneatlogs findings list --json\n```\n",
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" projects get "<project-id>" --json\n```\n',
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" --credential-source token triage run\n```\n',
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" \\\n  --credential-source profile --project "$P" \\\n  incidents delete "<id>" --json\n```\n',
        "```bash\nneatlogs-cli fixes delete fx_123\n```\n",
        "```bash\nnpx neatlogs-cli@0.4.0 findings list\n```\n",
        "```bash\nnpx -y neatlogs-cli@0.4.0 agent start\n```\n",
        "```bash\nnpx --yes neatlogs-cli@0.4.0 triage run\n```\n",
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" --project "$P" -- fixes delete fx_1\n```\n',
        '```bash\n"${BASE[@]}" fixes delete fx_1 --json\n```\n',
        '```bash\n"${BASE[@]}" triage run\n```\n',
        '```bash\n"${BASE[@]}" agent start\n```\n',
        '```bash\n"${BASE[@]}" findings list --json\n```\n',
        '```bash\n"${BASE[@]}" projects get "<project-id>" --json\n```\n',
        "```bash\n$BASE fixes delete fx_1 --json\n```\n",
        "```text\n$ neatlogs fixes delete fx_1 --json\n```\n",
        "```console\n$ neatlogs agent start\n```\n",
        "```text\n$ neatlogs --quiet ping\n```\n",
        "```bash\nneatlogs --bogus-flag sessions list --json\n```\n",
        "```bash\nneatlogs --allow-file-credentials auth login --device\n```\n",
        "```bash\nneatlogs fixes list --hallucinated-flag --json\n```\n",
        '```bash\nBASE=(neatlogs --quiet --host "$NEATLOGS_CLI_HOST")\n```\n',
        '```bash\n"${BASE[@]}" fixes list --unknown-flag\n```\n',
        "```bash\nneatlogs agent guide claude\n```\n",
        "```bash\nneatlogs agent install claude --dir .\n```\n",
        '```bash\nneatlogs agent install "claude" --dir .\n```\n',
        "```bash\nneatlogs agent install --dir . claude\n```\n",
        "```bash\nneatlogs fixes list --allow-file-credentials --json\n```\n",
        "```bash\nneatlogs auth status --allow-file-credentials\n```\n",
        "```bash\nneatlogs --dry-run auth login --device\n```\n",
        "```bash\nneatlogs auth login --device --dry-run\n```\n",
        "```bash\nneatlogs --dry-run profile list\n```\n",
        "```bash\nneatlogs --dry-run agent install claude-code --dir .\n```\n",
        "```bash\nneatlogs --dry-run guest context\n```\n",
        "```bash\nneatlogs --dry-run mcp status\n```\n",
        "```bash\nneatlogs --dry-run schema list\n```\n",
        "```bash\nneatlogs --dry-run completion\n```\n",
        "```bash\nneatlogs --dry-run version\n```\n",
        "```bash\nneatlogs --dry-run local connect\n```\n",
        "```bash\nneatlogs --dry-run evals run task.ts --dataset ds_1 --label v1\n```\n",
        "```bash\ncat x | neatlogs fixes delete\n```\n",
        "```bash\ncat x|neatlogs fixes delete\n```\n",
        "cat x | neatlogs fixes delete\n",
        "Run `cat x | neatlogs fixes delete` in the shell.\n",
    ],
)
def test_disallowed_non_040_cli_commands_and_flags_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown_snippet: str
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    direct_errors: list[str] = []
    VALIDATOR.validate_forbidden_markdown_content(
        markdown_snippet, direct_errors, "fixture"
    )
    assert any("unshipped CLI command or flag" in err for err in direct_errors)

    skill_dir = _write_minimal_skill(
        tmp_path,
        body=f"# Example\n\n{markdown_snippet}",
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("unshipped CLI command or flag" in err for err in errors)


@pytest.mark.parametrize(
    "markdown_snippet",
    [
        "```bash\nneatlogs --version\n```\n",
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" ping\n```\n',
        '```bash\nneatlogs --dry-run --host "$NEATLOGS_CLI_HOST" ping\n```\n',
        '```bash\nneatlogs --dry-run --host "$NEATLOGS_CLI_HOST" --project "$P" fixes list --status open --json\n```\n',
        '```bash\nneatlogs --debug --allow-file-custody --host "$NEATLOGS_CLI_HOST" mcp status --json\n```\n',
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" --profile "$P" auth login --device --no-wait --allow-file-credentials\n```\n',
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" --profile "$P" auth login --device --wait --timeout 120\n```\n',
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" --project "$P" triage set-status "<id>" resolved --note "ok" --idempotency-key "<uuid>" --json\n```\n',
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" --project "$P" findings create --title "t" --summary "s" --fingerprint "f" --source "agent" --idempotency-key "<uuid>" --json\n```\n',
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" --project "$P" traces log --body-stdin --idempotency-key "<uuid>" --json\n```\n',
        '```bash\ncat trace.json | neatlogs --host "$NEATLOGS_CLI_HOST" --project "$P" traces log --body-stdin --idempotency-key "<uuid>" --json\n```\n',
        '```bash\nneatlogs agent list --json\nneatlogs agent guide claude-code\nneatlogs agent guide cursor\nneatlogs agent guide codex\nneatlogs agent guide generic\nneatlogs agent guide [target]\nneatlogs agent install claude-code --dir .\nneatlogs agent install <target> --dir .\nneatlogs agent install "$TARGET" --dir .\nneatlogs agent check --dir . --json\n```\n',
        '```bash\n"${BASE[@]}" incidents list --stage Confirmed --limit 20 --json\n```\n',
        '```bash\n"${BASE[@]}" incidents get "<id>" --json\n```\n',
        '```bash\n"${BASE[@]}" alerts fire-evidence "<event-id>" --max-traces 10 --json\n```\n',
        '```bash\n"${BASE[@]}" analytics compare --baseline-from t1 --baseline-to t2 --comparison-from t3 --comparison-to t4 --json\n```\n',
        '```bash\n"${BASE[@]}" traces diagnostics "<trace-id>" --json\n```\n',
        '```bash\n"${BASE[@]}" traces compare --body-stdin --json\n```\n',
        '```bash\n"${BASE[@]}" projects context --include-memories --json\n```\n',
        '```bash\n"${BASE[@]}" projects set-context --expected-version 1 --stdin --idempotency-key "<uuid>" --json\n```\n',
        "```text\n$ neatlogs --dry-run fixes list --status open --json\n```\n",
        "```console\n$ neatlogs --host https://app.neatlogs.com ping\n```\n",
        "```bash\nneatlogs --host https://ping.example.com --project triage-bot sessions list --json\n```\n",
        '```bash\nneatlogs --host="https://ping.example.com" --project="triage" traces list --json\n```\n',
        "```bash\nneatlogs --project=fixes --host=https://agent.example.com whoami --json\n```\n",
        '```bash\nneatlogs --host "$NEATLOGS_CLI_HOST" \\\n  --profile "$NEATLOGS_CLI_PROFILE" \\\n  --credential-source profile --project "$NEATLOGS_CLI_PROJECT" \\\n  traces context "<trace-id>" --wait --json\n```\n',
        "```bash\nneatlogs doctor --local --json\n```\n",
    ],
)
def test_shipped_040_cli_commands_and_flags_have_zero_false_positives(
    markdown_snippet: str,
) -> None:
    errors: list[str] = []
    VALIDATOR.validate_forbidden_markdown_content(markdown_snippet, errors, "fixture")
    assert errors == []


def test_shipped_040_allowlist_pins_exact_commands_and_rejects_shorthand_drift() -> None:
    assert len(VALIDATOR.SHIPPED_CLI_040_CANONICAL_COMMANDS) == 497
    assert len(VALIDATOR.SHIPPED_CLI_040_ALIASES) == 11
    assert len(VALIDATOR.SHIPPED_CLI_040_COMMANDS) == 508
    assert len(VALIDATOR.SHIPPED_CLI_040_FLAGS) == 246
    for expected_cmd in (
        "ping",
        "traces log",
        "findings create",
        "fixes list",
        "fixes set-status",
        "fixes restore-version",
        "triage list",
        "triage set-status",
        "triage restore-version",
        "agent guide",
        "agent install",
        "agent list",
        "agent check",
        "incidents list",
        "incidents evidence",
        "alerts fire-evidence",
        "analytics compare",
        "projects context",
        "projects set-context",
        "traces diagnostics",
        "traces compare",
    ):
        assert expected_cmd in VALIDATOR.SHIPPED_CLI_040_COMMANDS
    for absent_cmd in (
        "fixes delete",
        "triage run",
        "findings list",
        "agent start",
        "projects get",
        "incidents delete",
    ):
        assert absent_cmd not in VALIDATOR.SHIPPED_CLI_040_COMMANDS

    for bad_markdown in (
        "Run `fixes list/get/delete` to triage.\n",
        "Run `projects list/current/get` to check scope.\n",
        "Run `$ neatlogs agent start` in the terminal.\n",
        "Use `neatlogs --quiet ping` to check reachability.\n",
    ):
        errors: list[str] = []
        VALIDATOR.validate_forbidden_markdown_content(bad_markdown, errors, "fixture")
        assert any("unshipped CLI command or flag" in err for err in errors), bad_markdown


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


def test_public_api_cli_enforces_standard_modular_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    assert "neatlogs-public-api-cli" not in VALIDATOR.LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS
    assert "neatlogs-public-api-cli" not in VALIDATOR.LEGACY_NON_DOCTOR_COMBINED_BYTE_CAPS
    body = "# Forwarding stub\n\n" + ("a" * 6800) + "\n"
    skill_dir = _write_minimal_skill(
        tmp_path, skill_id="neatlogs-public-api-cli", body=body
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("exceeds skill cap of 6800 B" in err for err in errors)


def test_legacy_combined_byte_cap_is_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    # Within 18,000 B combined cap passes.
    ok_body = "# Local testing\n\nSee [guide](references/guide.md).\n\n" + ("a" * 10000) + "\n"
    ok_dir = _write_minimal_skill(
        tmp_path,
        skill_id="neatlogs-local-testing",
        body=ok_body,
        references={"guide.md": "# Guide\n\n" + ("b" * 7000) + "\n"},
    )
    ok_errors: list[str] = []
    VALIDATOR.validate_skill(ok_dir, ok_errors)
    assert ok_errors == []

    # Exceeding 18,000 B combined cap fails even though SKILL.md alone is <= 18,000 B.
    over_dir = _write_minimal_skill(
        tmp_path,
        skill_id="neatlogs-local-testing",
        body=ok_body,
        references={"guide.md": "# Guide\n\n" + ("b" * 8200) + "\n"},
    )
    over_errors: list[str] = []
    VALIDATOR.validate_skill(over_dir, over_errors)
    assert any("exceeds 18000 B" in err for err in over_errors)


def test_doctor_skill_exact_160_vs_161_non_safety_gate_line_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    gate = _minimal_doctor_safety_gate("python")
    # Frontmatter (4 lines) + blank + H1 + blank + "## Extra" = 8 non-SG lines;
    # adding 152 note lines yields exactly 160 non-Safety-gate lines.
    base_prefix = f"# Python Skill\n\n{gate}\n## Extra\n"
    extra_160 = "\n".join(f"note {i}" for i in range(152)) + "\n"
    dir_160 = _write_minimal_skill(
        tmp_path, skill_id="neatlogs-py", body=base_prefix + extra_160
    )
    text_160 = (dir_160 / "SKILL.md").read_text(encoding="utf-8")
    sg_match = VALIDATOR.SAFETY_GATE_SECTION.search(text_160)
    assert sg_match is not None
    non_sg_160 = text_160[: sg_match.start()] + text_160[sg_match.end() :]
    assert len(non_sg_160.splitlines()) == 160
    errors_160: list[str] = []
    VALIDATOR.validate_skill(dir_160, errors_160)
    assert errors_160 == []

    extra_161 = "\n".join(f"note {i}" for i in range(153)) + "\n"
    dir_161 = _write_minimal_skill(
        tmp_path, skill_id="neatlogs-py", body=base_prefix + extra_161
    )
    text_161 = (dir_161 / "SKILL.md").read_text(encoding="utf-8")
    sg_match_161 = VALIDATOR.SAFETY_GATE_SECTION.search(text_161)
    assert sg_match_161 is not None
    non_sg_161 = text_161[: sg_match_161.start()] + text_161[sg_match_161.end() :]
    assert len(non_sg_161.splitlines()) == 161
    errors_161: list[str] = []
    VALIDATOR.validate_skill(dir_161, errors_161)
    assert any(
        "161 non-Safety-gate lines exceeds cap of 160" in err for err in errors_161
    )


def test_shared_manifest_only_stale_entry_is_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    for fname in VALIDATOR.REQUIRED_SHARED_FILES:
        (shared_dir / fname).write_text(f"# Canonical {fname}\n", encoding="utf-8")
    for skill_name in VALIDATOR.SHARED_CONSUMING_SKILLS:
        (tmp_path / "skills" / skill_name).mkdir(parents=True)

    _, init_errors = SYNCER.sync_shared_references(tmp_path, check=False)
    assert init_errors == []

    # Add a ghost entry to shared/manifest.json only (no file exists in shared/ or skills/).
    manifest_path = shared_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["synced_files"].append("ghost-stale-entry.md")
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    _, sync_check_errors = SYNCER.sync_shared_references(tmp_path, check=True)
    assert any(
        "shared/manifest.json: drifted from shared/*.md" in err
        for err in sync_check_errors
    )
    val_errors: list[str] = []
    VALIDATOR.validate_shared_references(val_errors)
    assert any(
        "shared/manifest.json: drifted from shared/*.md" in err for err in val_errors
    )

    # Re-running sync repairs shared/manifest.json cleanly.
    _, repair_errors = SYNCER.sync_shared_references(tmp_path, check=False)
    assert repair_errors == []
    _, post_sync_errors = SYNCER.sync_shared_references(tmp_path, check=True)
    assert post_sync_errors == []
    post_val_errors: list[str] = []
    VALIDATOR.validate_shared_references(post_val_errors)
    assert post_val_errors == []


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
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", tmp_path / "skills")
    for fn_name in (
        "validate_plugin_metadata",
        "validate_version_groups",
        "validate_standalone_boundaries",
        "validate_preview_plugin",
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
    src_contract_dir = ROOT / "contracts" / "v2"
    tmp_contract_dir = tmp_path / "contracts" / "v2"
    tmp_contract_dir.mkdir(parents=True)
    (tmp_contract_dir / "golden").symlink_to(src_contract_dir / "golden")
    schema_path = tmp_contract_dir / "neatlogs-telemetry.schema.json"
    manifest_path = tmp_contract_dir / "manifest.json"
    shutil.copyfile(src_contract_dir / "neatlogs-telemetry.schema.json", schema_path)
    shutil.copyfile(src_contract_dir / "manifest.json", manifest_path)
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "CONTRACT_DIR", tmp_contract_dir)

    baseline_errors: list[str] = []
    VALIDATOR.validate_contract(baseline_errors)
    assert baseline_errors == []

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


def test_plugin_only_skill_links_stay_inside_plugin_skills_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)

    pub_dir = _write_minimal_skill(tmp_path, skill_id="neatlogs-example")
    (plugin_skills / "setup").mkdir(parents=True)
    (plugin_skills / "setup" / "SKILL.md").write_text(
        "---\nname: setup\ndescription: Setup.\n---\n\n# Setup\n",
        encoding="utf-8",
    )
    (plugin_skills / "neatlogs-example").symlink_to(pub_dir)
    (tmp_path / "outside.md").write_text("# Outside\n", encoding="utf-8")

    ok_dir = plugin_skills / "verify"
    ok_dir.mkdir(parents=True)
    (ok_dir / "SKILL.md").write_text(
        "---\nname: verify\ndescription: Preview verify skill.\n---\n\n"
        "# Verify\n\nSee [setup](../setup/SKILL.md) and [pub](../neatlogs-example/SKILL.md).\n",
        encoding="utf-8",
    )
    ok_errors: list[str] = []
    VALIDATOR.validate_skill(ok_dir, ok_errors)
    assert ok_errors == []

    bad_dir = plugin_skills / "bad-preview"
    bad_dir.mkdir(parents=True)
    (bad_dir / "SKILL.md").write_text(
        "---\nname: bad-preview\ndescription: Escaping preview skill.\n---\n\n"
        "# Bad\n\nSee [escape](../../../../outside.md).\n",
        encoding="utf-8",
    )
    bad_errors: list[str] = []
    VALIDATOR.validate_skill(bad_dir, bad_errors)
    assert any(
        "escapes the unified plugin skills directory" in err for err in bad_errors
    )


def test_preview_skill_combined_cap_is_ratcheted_and_isolated_from_standalone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)

    # Plugin-only verify allows up to 16,000 B combined and rejects > 16,000 B.
    preview_verify = plugin_skills / "verify"
    (preview_verify / "references").mkdir(parents=True)
    skill_body = (
        "---\nname: verify\ndescription: Preview verify skill.\n---\n\n"
        "# Verify\n\nSee [ref](references/detail.md).\n\n" + ("a" * 6000) + "\n"
    )
    (preview_verify / "SKILL.md").write_text(skill_body, encoding="utf-8")
    (preview_verify / "references" / "detail.md").write_text(
        "# Detail\n\n" + ("b" * 9000) + "\n", encoding="utf-8"
    )
    ok_errors: list[str] = []
    VALIDATOR.validate_skill(preview_verify, ok_errors)
    assert ok_errors == []

    (preview_verify / "references" / "detail.md").write_text(
        "# Detail\n\n" + ("b" * 10200) + "\n", encoding="utf-8"
    )
    over_preview_errors: list[str] = []
    VALIDATOR.validate_skill(preview_verify, over_preview_errors)
    assert any("exceeds 16000 B" in err for err in over_preview_errors)

    # Standalone skill in skills/ never inherits the preview combined cap.
    standalone_verify = _write_minimal_skill(
        tmp_path,
        skill_id="verify",
        body="# Verify\n\nSee [ref](references/detail.md).\n\n" + ("a" * 6000) + "\n",
        references={"detail.md": "# Detail\n\n" + ("b" * 9000) + "\n"},
    )
    standalone_errors: list[str] = []
    VALIDATOR.validate_skill(standalone_verify, standalone_errors)
    assert any("exceeds 13000 B" in err for err in standalone_errors)


def test_preview_skill_byte_cap_is_ratcheted_and_isolated_from_standalone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)

    # Plugin-only evaluations allows up to 7,500 B SKILL.md and rejects > 7,500 B.
    preview_evals = plugin_skills / "evaluations"
    preview_evals.mkdir(parents=True)
    header = "---\nname: evaluations\ndescription: Preview evaluations skill.\n---\n\n# Evaluations\n\n"
    (preview_evals / "SKILL.md").write_text(
        header + ("a" * 6950) + "\n", encoding="utf-8"
    )
    ok_errors: list[str] = []
    VALIDATOR.validate_skill(preview_evals, ok_errors)
    assert ok_errors == []

    (preview_evals / "SKILL.md").write_text(
        header + ("a" * 7500) + "\n", encoding="utf-8"
    )
    over_preview_errors: list[str] = []
    VALIDATOR.validate_skill(preview_evals, over_preview_errors)
    assert any("exceeds skill cap of 7500 B" in err for err in over_preview_errors)

    # Standalone skill in skills/ (even with the same name or accessed via plugin symlink)
    # never inherits the preview byte cap and still fails closed above 6,800 B.
    standalone_evals = _write_minimal_skill(
        tmp_path,
        skill_id="evaluations",
        body="# Evaluations\n\n" + ("a" * 6800) + "\n",
    )
    standalone_errors: list[str] = []
    VALIDATOR.validate_skill(standalone_evals, standalone_errors)
    assert any("exceeds skill cap of 6800 B" in err for err in standalone_errors)

    standalone_pub = _write_minimal_skill(
        tmp_path,
        skill_id="neatlogs-over-6800",
        body="# Over cap\n\n" + ("a" * 6800) + "\n",
    )
    symlinked_pub = plugin_skills / "neatlogs-over-6800"
    symlinked_pub.symlink_to(standalone_pub)
    symlink_errors: list[str] = []
    VALIDATOR.validate_skill(symlinked_pub, symlink_errors)
    assert any("exceeds skill cap of 6800 B" in err for err in symlink_errors)


def test_preview_cli_flags_isolated_from_standalone_040_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)

    preview_cli_snippet = (
        "```sh\n"
        'neatlogs evaluators preview --code check.py --pass-fail "Names a time limit" --trace <trace-id>\n'
        'neatlogs evaluators create --name "Names a time limit" --code check.py --pass-fail "Names a time limit"\n'
        "```\n"
    )

    # Plugin-only preview skills target the unreleased preview CLI, so preview CLI flags pass.
    preview_evals = plugin_skills / "evaluations"
    preview_evals.mkdir(parents=True)
    (preview_evals / "SKILL.md").write_text(
        "---\nname: evaluations\ndescription: Preview evaluations skill.\n---\n\n"
        f"# Evaluations\n\n{preview_cli_snippet}",
        encoding="utf-8",
    )
    preview_errors: list[str] = []
    VALIDATOR.validate_skill(preview_evals, preview_errors)
    assert preview_errors == []

    # Plugin-only preview skills still fail closed on non-existent SDK identifiers.
    (preview_evals / "SKILL.md").write_text(
        "---\nname: evaluations\ndescription: Preview evaluations skill.\n---\n\n"
        "# Evaluations\n\nAvoid `session_custom_fields`.\n",
        encoding="utf-8",
    )
    sdk_errors: list[str] = []
    VALIDATOR.validate_skill(preview_evals, sdk_errors)
    assert any("non-existent SDK identifier" in err for err in sdk_errors)

    # Standalone skills (direct or via plugin symlink) still fail closed against neatlogs-cli@0.4.0.
    standalone_pub = _write_minimal_skill(
        tmp_path,
        skill_id="neatlogs-eval-test",
        body=f"# Standalone\n\n{preview_cli_snippet}",
    )
    standalone_errors: list[str] = []
    VALIDATOR.validate_skill(standalone_pub, standalone_errors)
    assert any("unshipped CLI command or flag" in err for err in standalone_errors)

    symlinked_pub = plugin_skills / "neatlogs-eval-test"
    symlinked_pub.symlink_to(standalone_pub)
    symlink_errors: list[str] = []
    VALIDATOR.validate_skill(symlinked_pub, symlink_errors)
    assert any("unshipped CLI command or flag" in err for err in symlink_errors)


def test_repo_passes_full_s1_validator_and_sync_check() -> None:
    count, sync_errors = SYNCER.sync_shared_references(ROOT, check=True)
    assert sync_errors == []
    assert count == 18
    assert VALIDATOR.main() == 0
