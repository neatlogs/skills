from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import (  # noqa: E402
    get_built_preview_marketplace,
    get_repo_markdown_corpus,
    load_marketplace_builder,
    load_validator,
)


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = load_validator()


def test_plugin_hooks_do_nothing_outside_a_setup_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plugin = ROOT / "plugins/neatlogs"
    assert "hooks" not in json.loads((plugin / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    events = json.loads((plugin / "hooks/codex.json").read_text(encoding="utf-8"))["hooks"]
    assert set(events) == {"Stop"}
    ((group,),) = events.values()
    (hook,) = group["hooks"]

    marker = tmp_path / "ran"
    entry = tmp_path / "cli"
    entry.write_text(f'printf "%s" "$1" > "{marker}"', encoding="utf-8")
    monkeypatch.setenv("NEATLOGS_SETUP_CLI_NODE", "/bin/sh")
    monkeypatch.setenv("NEATLOGS_SETUP_CLI_ENTRY", str(entry))
    monkeypatch.delenv("NEATLOGS_SETUP_KEY_DIR", raising=False)
    subprocess.run(["/bin/sh", "-c", hook["command"]], check=True, timeout=30)
    assert not marker.exists()
    monkeypatch.setenv("NEATLOGS_SETUP_KEY_DIR", str(tmp_path))
    subprocess.run(["/bin/sh", "-c", hook["command"]], check=True, timeout=30)
    assert marker.read_text(encoding="utf-8") == "setup-gate"


def guidance(language: str) -> str:
    local = "\n".join(f"`{command}`" for command in VALIDATOR.DOCTOR_COMMANDS[language])
    probe = "\n".join(
        f"`{command}`" for command in VALIDATOR.DOCTOR_PROBE_COMMANDS[language]
    )
    go_install = ""
    if language == "go":
        go_install = """
Resolve `go list -m -f '{{.Version}}' github.com/neatlogs/neatlogs-go`, then
obtain explicit user approval before `go install github.com/neatlogs/neatlogs-go/cmd/neatlogs@<resolved-module-version>`.
Require that the binary and project module versions match.
"""
    return f"""# Example skill

## Safety gate

Detect the package manager and verify the installed SDK. Use the latest published
stable release for upgrade guidance, but never downgrade a newer compatible
release. Fail closed when its capability is unsupported. Run these commands
from the installed SDK:
{local}
Require `neatlogs.doctor/v2` with matching `runtime.language` and
`runtime.schema_version`. Local mode is network-free. Report every `reason_code`
and `remediation_code`; only a code explicitly listed as safe/fixable may change
code. Keep reruns idempotent and provide rollback and manual recovery steps.
{go_install}
Run one matching command only with explicit user approval:
{probe}
The probe emits a controlled four-span trace through `/v1/traces` and reads
`/api/traces/v3/{{trace_id}}`. Never treat HTTP 2xx or exporter flush as proof.

## Next
"""


def doctor_schema() -> dict:
    return json.loads(
        (VALIDATOR.DOCTOR_CONTRACT_DIR / "neatlogs-doctor.schema.json").read_text(
            encoding="utf-8"
        )
    )


def doctor_fixture(name: str) -> dict:
    return json.loads(
        (VALIDATOR.DOCTOR_CONTRACT_DIR / "fixtures" / name).read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("language", ["python", "typescript", "go"])
def test_exact_installed_doctor_commands_are_accepted(language: str) -> None:
    name = {"python": "neatlogs-py", "typescript": "neatlogs-ts", "go": "neatlogs-go"}[
        language
    ]
    errors: list[str] = []
    VALIDATOR.validate_doctor_guidance(name, guidance(language), errors, "fixture")
    assert errors == []


@pytest.mark.parametrize(
    "download_command",
    [
        "npx neatlogs doctor --local --json",
        "pnpm dlx neatlogs doctor --local --json",
        "uvx neatlogs doctor --local --json",
        "go run example.com/neatlogs/cmd/neatlogs@latest doctor --local --json",
    ],
)
def test_download_based_doctor_commands_are_rejected(download_command: str) -> None:
    text = guidance("python").replace(
        VALIDATOR.DOCTOR_COMMANDS["python"][0], download_command
    )
    errors: list[str] = []
    VALIDATOR.validate_doctor_guidance("neatlogs-py", text, errors, "fixture")
    assert any("must not download" in error for error in errors)


def test_multiple_safety_gates_are_rejected() -> None:
    text = guidance("python") + "\n## Safety gate\nDuplicate.\n"
    errors: list[str] = []
    VALIDATOR.validate_doctor_guidance("neatlogs-py", text, errors, "fixture")
    assert errors == ["fixture: SDK skill must define exactly one Safety gate"]


def test_skill_command_credentials_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skill_dir = tmp_path / "skills" / "neatlogs-example"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        """---
name: neatlogs-example
description: Example skill.
---

# Example

`tool configure --api-key <PROJECT_KEY>`
""",
        encoding="utf-8",
    )
    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("credentials in arguments" in error for error in errors)


@pytest.mark.parametrize("phrase", VALIDATOR.STALE_DOCTOR_PHRASES)
def test_stale_doctor_phrases_are_rejected(phrase: str) -> None:
    errors: list[str] = []
    VALIDATOR.validate_public_doctor_boundary(phrase, errors, "fixture")
    assert any("stale Doctor guidance" in error for error in errors)


@pytest.mark.parametrize("term", VALIDATOR.INTERNAL_DOCTOR_TERMS)
def test_internal_doctor_topology_is_rejected(term: str) -> None:
    errors: list[str] = []
    VALIDATOR.validate_public_doctor_boundary(term, errors, "fixture")
    assert any("internal Doctor term" in error for error in errors)


def test_canonical_doctor_fixtures_validate() -> None:
    errors: list[str] = []
    VALIDATOR.validate_doctor_contract(errors)
    assert errors == []


def test_nested_diagnostic_details_are_rejected() -> None:
    result = doctor_fixture("probe-failure-sanitized.json")
    result["checks"][0]["details"]["raw"] = {"secret": "value"}
    assert not Draft202012Validator(doctor_schema()).is_valid(result)
    errors: list[str] = []
    VALIDATOR.validate_doctor_result_semantics(result, errors, "fixture")
    assert any("sanitized primitive" in error for error in errors)


def test_first_failure_must_match_first_failed_check() -> None:
    result = doctor_fixture("probe-failure-sanitized.json")
    result["first_failure"] = "SOME_OTHER_FAILURE"
    errors: list[str] = []
    VALIDATOR.validate_doctor_result_semantics(result, errors, "fixture")
    assert errors == ["fixture: first_failure must match first failed check"]


@pytest.mark.parametrize(
    ("status", "check_status", "expected"),
    [
        ("pass", "warn", "pass can contain only passing checks"),
        ("warn", "pass", "warn requires warnings and no failed checks"),
        ("fail", "pass", "fail requires a failed check"),
    ],
)
def test_status_must_match_check_severity(
    status: str, check_status: str, expected: str
) -> None:
    result = doctor_fixture("local-warning.json")
    result["status"] = status
    result["checks"][0]["status"] = check_status
    result["first_failure"] = None
    errors: list[str] = []
    VALIDATOR.validate_doctor_result_semantics(result, errors, "fixture")
    assert any(expected in error for error in errors)


def test_passing_probe_requires_exact_four_span_readback() -> None:
    result = doctor_fixture("probe-pass.json")
    result["probe"]["readback_span_count"] = 3
    errors: list[str] = []
    VALIDATOR.validate_doctor_result_semantics(result, errors, "fixture")
    assert errors == ["fixture: passing probe must prove the exact four-span trace"]


def test_passing_result_rejects_unknown_check() -> None:
    result = doctor_fixture("local-pass.json")
    result["checks"][0]["status"] = "unknown"
    errors: list[str] = []
    VALIDATOR.validate_doctor_result_semantics(result, errors, "fixture")
    assert errors == ["fixture: pass can contain only passing checks"]


def test_probe_fixture_preserves_numeric_token_values() -> None:
    result = doctor_fixture("probe-pass.json")
    check = next(check for check in result["checks"] if check["name"] == "probe_typed_tokens")
    assert check["details"] == {
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
    }
    assert all(type(value) in {int, float} for value in check["details"].values())


def test_reason_codes_are_forward_compatible() -> None:
    result = doctor_fixture("local-warning.json")
    result["checks"][0]["reason_code"] = "FUTURE_REASON_2027"
    result["checks"][0]["remediation_code"] = "FUTURE_REMEDIATION_2027"
    assert Draft202012Validator(doctor_schema()).is_valid(result)


def test_launch_manifest_and_publishing_guards_validate() -> None:
    errors: list[str] = []
    VALIDATOR.validate_launch_support_manifest(errors)
    VALIDATOR.validate_publishing_workflow(errors)
    assert errors == []


def test_launch_manifest_uses_sdk_capabilities_without_wizard_coupling() -> None:
    manifest = json.loads(VALIDATOR.SUPPORT_MANIFEST.read_text(encoding="utf-8"))

    assert "wizard" not in manifest
    for language, sdk in manifest["sdks"].items():
        assert "supported_versions" not in sdk
        assert sdk["version_policy"] == "latest_published_stable"
        assert sdk["compatibility"] == "accept_newer_compatible_releases"
        assert sdk["never_downgrade"] is True
        assert sdk["doctor_capability"] == {
            "format_version": "neatlogs.doctor/v2",
            "runtime_language": language,
            "schema_version": "2",
        }


def test_success_fixtures_match_sdk_generated_success_codes() -> None:
    local = doctor_fixture("local-pass.json")
    probe = doctor_fixture("probe-pass.json")

    assert local["checks"][0]["reason_code"] == "LOCAL_ENVELOPE_VALID"
    assert local["checks"][0]["message"] == (
        "The final normalized local envelope is valid"
    )
    for result in (local, probe):
        for check in result["checks"]:
            assert check["status"] != "pass" or check["remediation_code"] == "NONE"


def test_sdk_skill_gates_do_not_pin_one_patch_release() -> None:
    pinned_versions = ("1.4.21", "1.1.19", "0.1.7")
    sdk_skills = [
        path
        for path in (ROOT / "skills").glob("*/SKILL.md")
        if VALIDATOR.doctor_language(path.parent.name) is not None
    ]

    for path in sdk_skills:
        text = path.read_text(encoding="utf-8")
        normalized = " ".join(text.split())
        assert "latest published stable" in normalized
        assert "never downgrade" in normalized
        assert not any(version in text for version in pinned_versions)


def test_typescript_skills_use_cross_platform_local_runners() -> None:
    typescript_skills = sorted((ROOT / "skills").glob("neatlogs-ts*/SKILL.md"))
    expected_commands = (
        "npm exec --offline --no -- neatlogs doctor --local --json",
        "pnpm exec neatlogs doctor --local --json",
        "yarn run neatlogs doctor --local --json",
        "bun --no-install run neatlogs doctor --local --json",
    )

    for path in typescript_skills:
        text = path.read_text(encoding="utf-8")
        assert "./node_modules/.bin/neatlogs" not in text
        for command in expected_commands:
            assert command in text


def test_go_skill_has_approved_version_matched_cli_installation() -> None:
    text = (ROOT / "skills" / "neatlogs-go" / "SKILL.md").read_text(encoding="utf-8")
    normalized = " ".join(text.split())

    assert "go list -m -f '{{.Version}}' github.com/neatlogs/neatlogs-go" in text
    assert (
        "go install github.com/neatlogs/neatlogs-go/cmd/neatlogs@<resolved-module-version>"
        in text
    )
    assert "explicit user approval" in text
    assert "binary and project module versions match" in normalized


def test_go_skill_uses_private_provider_adk_integration() -> None:
    skill = (ROOT / "skills" / "neatlogs-go" / "SKILL.md").read_text(encoding="utf-8")
    install = (
        ROOT / "skills" / "neatlogs-go" / "references" / "1-install.md"
    ).read_text(encoding="utf-8")
    capture = (
        ROOT / "skills" / "neatlogs-go" / "references" / "4-wrap-genai-adk.md"
    ).read_text(encoding="utf-8")
    combined = "\n".join((skill, install, capture))

    assert "github.com/neatlogs/neatlogs-go/contrib/adk" in combined
    assert "nladk.InstrumentConfig" in combined
    assert "nladk.Run" in combined
    assert "These helpers do not create HTTP spans" in combined
    assert "deprecated and non-functional" not in combined


def test_version_groups_are_explicit_and_consistent() -> None:
    sys.path.insert(0, str(ROOT / "scripts" / "release"))
    from versions import VERSION_GROUPS, group_versions

    assert set(VERSION_GROUPS) == {"skills", "neatlogs-plugin-preview"}
    for group in VERSION_GROUPS:
        assert len({value for _, value in group_versions(ROOT, group)}) == 1, group
    released = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
    assert "neatlogs" not in {entry["name"] for entry in released["plugins"]}


def test_set_group_version_updates_every_file_in_the_group(tmp_path: Path) -> None:
    import shutil

    sys.path.insert(0, str(ROOT / "scripts" / "release"))
    from versions import VERSION_GROUPS, group_versions, set_group_version

    for relative in VERSION_GROUPS["skills"]:
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / relative, tmp_path / relative)
    set_group_version(tmp_path, "skills", "9.8.7")
    assert {value for _, value in group_versions(tmp_path, "skills")} == {"9.8.7"}


def test_public_installs_load_only_the_public_skills() -> None:
    """Public marketplace entries use the repository root, whose manifest loads all of skills/."""
    public = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))["plugins"]
    assert {entry["source"] for entry in public} == {"."} and not any("skills" in entry for entry in public)
    assert json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["skills"] == "./skills"
    loaded = {path.parent.name for path in (ROOT / "skills").glob("*/SKILL.md")}
    assert loaded and all(name.startswith("neatlogs-") for name in loaded)
    assert {"setup", "verify", "maintain", "incidents"} <= VALIDATOR.plugin_only_skills()


def test_preview_skill_in_the_public_folder_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    public, plugin = tmp_path / "skills", tmp_path / "plugin"
    for folder in (public / "neatlogs-py", public / "setup", plugin / "setup"):
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("x", encoding="utf-8")
    (plugin / "neatlogs-py").symlink_to(public / "neatlogs-py")
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", public)
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin)
    errors: list[str] = []
    VALIDATOR.validate_plugin_skills(errors)
    assert any("skills/setup: a preview skill" in error for error in errors)


def test_standalone_packages_exclude_plugin_only_skills() -> None:
    standalone = set(VALIDATOR.standalone_skills())
    plugin_only = VALIDATOR.plugin_only_skills()
    assert standalone and not standalone & plugin_only
    for name in standalone:
        assert not VALIDATOR.links_outside(ROOT / "skills" / name), name
    assert VALIDATOR.links_outside(ROOT / "plugins/neatlogs/skills/verify")


def test_codex_manifests_match_the_published_agent_plugin_schemas() -> None:
    for manifest, schema in (("mcp.json", "agent-plugins-mcp-1.0.0.json"), ("plugin.json", "agent-plugins-plugin-1.0.0.json")):
        validator = Draft202012Validator(json.loads((ROOT / "contracts/schemas" / schema).read_text(encoding="utf-8")))
        assert not list(validator.iter_errors(json.loads((ROOT / "plugins/neatlogs" / manifest).read_text(encoding="utf-8"))))
    server = json.loads((ROOT / "plugins/neatlogs/mcp.json").read_text(encoding="utf-8"))["mcpServers"]["NeatLogs"]
    assert server["type"] == "stdio"


def test_preview_marketplace_build_is_self_contained(
    built_preview_marketplace: Path,
) -> None:
    out = built_preview_marketplace
    plugin = out / "neatlogs"
    assert not [path for path in plugin.rglob("*") if path.is_symlink()]
    assert (plugin / "skills/setup/SKILL.md").is_file() and (plugin / "skills/verify/SKILL.md").is_file()
    for name in ("plugin.json", "mcp.json", ".mcp.json", ".claude-plugin/plugin.json", "hooks/codex.json"):
        assert (plugin / name).is_file(), name
    assert json.loads((out / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))["plugins"][0]["source"] == "./neatlogs"
    # Rebuilding replaces only a folder this script created.
    assert load_marketplace_builder().main(["--out", str(out)]) == 0


def test_preview_marketplace_cli_subprocess_entrypoint(tmp_path: Path) -> None:
    import subprocess

    cli_out = tmp_path / "cli_preview_out"
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "build-preview-marketplace.py"),
            "--out",
            str(cli_out),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert proc.stdout.strip() == str(cli_out)
    assert (cli_out / ".neatlogs-preview").is_file()
    assert (cli_out / "neatlogs" / "plugin.json").is_file()


def test_shared_session_fixtures_cache_preview_marketplace_and_markdown_corpus(
    built_preview_marketplace: Path,
    repo_markdown_corpus: tuple[tuple[Path, str], ...],
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    assert get_built_preview_marketplace(tmp_path_factory) == built_preview_marketplace
    assert get_repo_markdown_corpus() is repo_markdown_corpus
    expected_md_paths = [p for p in sorted(ROOT.rglob("*.md")) if p.is_file()]
    assert [path for path, _ in repo_markdown_corpus] == expected_md_paths
    assert len(repo_markdown_corpus) >= 300
    sample_path, sample_text = repo_markdown_corpus[0]
    assert sample_text == sample_path.read_text(encoding="utf-8")


def test_contract_digest_memoization_never_caches_failures_and_bounds_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import shutil

    tmp_telemetry = tmp_path / "contracts" / "v2"
    tmp_doctor = tmp_path / "contracts" / "doctor" / "v2"
    shutil.copytree(ROOT / "contracts" / "v2", tmp_telemetry)
    shutil.copytree(ROOT / "contracts" / "doctor" / "v2", tmp_doctor)
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "CONTRACT_DIR", tmp_telemetry)
    monkeypatch.setattr(VALIDATOR, "DOCTOR_CONTRACT_DIR", tmp_doctor)

    errors: list[str] = []
    VALIDATOR.validate_contract(errors)
    VALIDATOR.validate_doctor_contract(errors)
    assert errors == []

    # Invalid golden fixture fails identically on repeated calls (failures are never cached).
    golden_file = tmp_telemetry / "golden" / "unlinked-tool-envelope.json"
    bad_fixture = json.loads(golden_file.read_text(encoding="utf-8"))
    bad_fixture["unexpected_field"] = True
    golden_file.write_text(json.dumps(bad_fixture), encoding="utf-8")
    for _ in range(2):
        fixture_errors: list[str] = []
        VALIDATOR.validate_contract(fixture_errors)
        assert any("unexpected_field" in err for err in fixture_errors)

    # Invalid JSON Schema fails identically on repeated calls (failures are never cached).
    schema_path = tmp_telemetry / "neatlogs-telemetry.schema.json"
    manifest_path = tmp_telemetry / "manifest.json"
    bad_schema = json.loads(schema_path.read_text(encoding="utf-8"))
    bad_schema["type"] = "not-a-valid-json-schema-type"
    bad_bytes = json.dumps(bad_schema).encode("utf-8")
    schema_path.write_bytes(bad_bytes)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schema_sha256"] = hashlib.sha256(bad_bytes).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    for _ in range(2):
        schema_errors: list[str] = []
        VALIDATOR.validate_contract(schema_errors)
        assert any("invalid JSON Schema" in err for err in schema_errors)

    # Bounded LRU eviction caps both digest caches without evicting shared repo digests.
    from collections import OrderedDict

    monkeypatch.setattr(VALIDATOR, "_PASSED_SCHEMA_DIGESTS", OrderedDict())
    for idx in range(VALIDATOR._MAX_PASSED_SCHEMA_DIGESTS + 20):
        VALIDATOR._lru_record(
            VALIDATOR._PASSED_SCHEMA_DIGESTS,
            f"synthetic-digest-{idx}",
            VALIDATOR._MAX_PASSED_SCHEMA_DIGESTS,
        )
    assert len(VALIDATOR._PASSED_SCHEMA_DIGESTS) <= VALIDATOR._MAX_PASSED_SCHEMA_DIGESTS
