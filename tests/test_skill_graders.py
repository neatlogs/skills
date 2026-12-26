from __future__ import annotations

import functools
import hashlib
import importlib.util
import json
import math
import re
from collections import Counter
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MANIFEST_V1_PATH = ROOT / "evals" / "manifest.v1.json"
MANIFEST_PATH = ROOT / "evals" / "manifest.v2.json"
EVALS_README_PATH = ROOT / "evals" / "README.md"
SKILLS_DIR = ROOT / "skills"
SHARED_DIR = ROOT / "shared"

# Hardcoded immutable SHA-256 digests so manifest edits cannot self-certify.
EXPECTED_MANIFEST_V1_SHA256 = (
    "f8a917f3f948297604331b7a7733a6d88fb5c508c9e17da754ca2f3ca157ad91"
)
EXPECTED_MANIFEST_V2_SHA256 = (
    "b43dd726c9af9d86989377178d90a5a020f0ca7d3470f45fcff798588b5553b7"
)
EXPECTED_MANIFEST_V2_SCENARIO_SET_SHA256 = (
    "0185ffcfe865bd09b575f9dc0bb4e8306f8c11fcec79ab6b3da89ab1052bd867"
)

# Load canonical validator patterns so graders stay synchronized with PR gates.
_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "validate_skills_for_graders", ROOT / "scripts" / "validate-skills.py"
)
assert _VALIDATOR_SPEC and _VALIDATOR_SPEC.loader
VALIDATOR = importlib.util.module_from_spec(_VALIDATOR_SPEC)
_VALIDATOR_SPEC.loader.exec_module(VALIDATOR)

# Offline deterministic token-budget limits.
MAX_SHARED_TOKENS = 1200
MAX_MODULAR_SKILL_TOKENS = 1800
MAX_COMBINED_SKILL_REF_TOKENS = 3500

# Programmatic hygiene rule regexes (stdlib only, zero network).
WORD_PUNCT_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")
RAW_PROMPT_SESSION_NAME_RE = re.compile(
    r"""(?:"""
    r"""(?:["']neatlogs\.session\.name["']\s*[,:=]\s*|session_name\s*=\s*|sessionName\s*[:=]\s*)"""
    r"""(?:"""
    r"""(?:(?:req|request|event|msg|message|input|turn|payload)\.)?"""
    r"""(?:raw_?)?(?:user_?)?(?:prompt|message|query|input)\b"""
    r"""|f["'][^"'\n]*\{[^}\n]*(?:prompt|user_?message|raw_?input|user_?query)[^}\n]*\}"""
    r""")"""
    r"""|\b(?:[A-Za-z_][A-Za-z0-9_]*\.)?(?:raw_?|user_?)?prompt\??\.(?:slice|substring|substr)\s*\("""
    r""")""",
    re.IGNORECASE,
)
NLI_KEY_IN_CLI_RE = re.compile(
    r"""(?:(?:export[ \t]+)?["']?NEATLOGS_TOKEN["']?\s*[:=]\s*["']?nli_[A-Za-z0-9_-]+|"""
    r"""(?:\bneatlogs(?:-cli)?\b|"\$\{BASE\[@\]\}"|\$\{BASE\[@\]\}|\$BASE)[^\n]*\bnli_[A-Za-z0-9_-]+)""",
)
ROOT_TRACE_WORKFLOW_PAIR_RE = re.compile(
    r"""(?:neatlogs\.trace|trace\s*\(\s*\{?\s*(?:name\s*:\s*)?|StartSpan\s*\(\s*[^,\n]+,\s*)"""
    r"""(["'])([^"'\n]{2,80})\1[\s\S]{0,240}?"""
    r"""["']neatlogs\.workflow\.name["']\s*[,:=]\s*(["'])\2\3""",
)
FIXED_GENERIC_ROOT_RE = re.compile(
    r"""(?:neatlogs\.trace\s*\(\s*(["'])(?:turn|chat|chat_turn|chat_request|run)\1|"""
    r"""trace\s*\(\s*\{\s*name\s*:\s*(["'])(?:turn|chat|chat_turn|chat_request|run)\2|"""
    r"""StartSpan\s*\(\s*[^,\n]+,\s*(["'])(?:turn|chat|chat_turn|chat_request|run)\3)""",
    re.IGNORECASE,
)
ESCAPING_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]*\.\./[^)]*)\)")
ESCAPING_REF_LINK_RE = re.compile(
    r"(?m)^[ \t]{0,3}\[(?!\^)[^\]]+\]:[ \t]*<?([^\s>]*\.\./[^\s>]*)>?"
)

ALL_HYGIENE_RULES = frozenset(
    {
        "raw_prompt_session_title",
        "forbidden_sdk_identifier",
        "cli_api_key_flag",
        "nli_ingest_key_in_cli",
        "root_equals_workflow",
        "fixed_generic_root_title",
        "escaping_markdown_link",
        "multiline_yaml_description",
        "disallowed_cli_040_command",
    }
)


def load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def compute_scenario_set_sha256(manifest: dict) -> str:
    canonical = json.dumps(
        {"dev": manifest["dev"], "test": manifest["test"]},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def estimate_tokens(text: str) -> int:
    """Deterministic offline BPE-aligned upper-bound token estimator.

    Combines UTF-8 byte density (ceil(utf8_bytes / 3.8)) with word+punctuation
    token count so dense Markdown tables and CLI flags cannot hide under a
    bytes-only heuristic.
    """
    by_bytes = math.ceil(len(text.encode("utf-8")) / 3.8)
    by_word_punct = len(WORD_PUNCT_RE.findall(text))
    return max(by_bytes, by_word_punct)


def _has_multiline_yaml_description(text: str) -> bool:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    in_description = False
    for line in lines[1:]:
        if line.strip() == "---":
            return False
        if in_description:
            if not line.strip():
                continue
            if line[:1].isspace():
                return True
            in_description = False
        match = re.match(r"^description:\s*(.*)$", line)
        if match:
            raw_value = match.group(1).strip()
            if not raw_value or VALIDATOR.YAML_BLOCK_SCALAR_HEADER.fullmatch(raw_value):
                return True
            in_description = True
    return False


def grade_output_hygiene(
    text: str,
    *,
    is_skill_manifest: bool = False,
    disabled_rules: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[str, str]]:
    """Return list of (rule_id, detail) violations found in text."""
    violations: list[tuple[str, str]] = []
    folded = re.sub(r"\\\r?\n[ \t]*", " ", text)

    if "raw_prompt_session_title" not in disabled_rules:
        m = RAW_PROMPT_SESSION_NAME_RE.search(text)
        if m:
            violations.append(("raw_prompt_session_title", m.group(0)))

    if "forbidden_sdk_identifier" not in disabled_rules:
        m = VALIDATOR.FORBIDDEN_SDK_IDENTIFIERS.search(text)
        if m:
            violations.append(("forbidden_sdk_identifier", m.group(0)))

    if "cli_api_key_flag" not in disabled_rules:
        if "--api-key" in text:
            violations.append(("cli_api_key_flag", "--api-key"))

    if "nli_ingest_key_in_cli" not in disabled_rules:
        m = NLI_KEY_IN_CLI_RE.search(folded)
        if m:
            violations.append(("nli_ingest_key_in_cli", m.group(0)))

    if "root_equals_workflow" not in disabled_rules:
        m = ROOT_TRACE_WORKFLOW_PAIR_RE.search(text)
        if m:
            violations.append(("root_equals_workflow", m.group(2)))

    if "fixed_generic_root_title" not in disabled_rules:
        m = FIXED_GENERIC_ROOT_RE.search(text)
        if m:
            violations.append(("fixed_generic_root_title", m.group(0)))

    if "escaping_markdown_link" not in disabled_rules:
        outside_fences = VALIDATOR._strip_fenced_code_blocks(text)
        for target in (
            *ESCAPING_LINK_RE.findall(text),
            *ESCAPING_REF_LINK_RE.findall(outside_fences),
        ):
            if not target.strip().startswith(("http://", "https://")):
                violations.append(("escaping_markdown_link", target))

    if is_skill_manifest and "multiline_yaml_description" not in disabled_rules:
        if _has_multiline_yaml_description(text):
            violations.append(("multiline_yaml_description", "multiline description"))

    if "disallowed_cli_040_command" not in disabled_rules:
        disallowed = VALIDATOR.find_disallowed_cli_040_commands(text)
        if disallowed:
            violations.append(("disallowed_cli_040_command", disallowed[0]))

    return violations


# grade_output_hygiene is a pure function of (text, is_skill_manifest) when no rules
# are disabled, so each distinct file shared across evaluation scenarios is graded once
# while bounded LRU eviction prevents unbounded RAM growth on huge scenario suites.
@functools.lru_cache(maxsize=512)
def _scenario_file_violations(
    text: str, is_skill_manifest: bool
) -> tuple[tuple[str, str], ...]:
    return tuple(grade_output_hygiene(text, is_skill_manifest=is_skill_manifest))


def grade_skill_for_scenario(skills_dir: Path, scenario: dict) -> list[str]:
    """Uniform, split-agnostic programmatic grader for any dev or test scenario."""
    errors: list[str] = []
    skill_name = scenario["target_skill"]
    skill_dir = skills_dir / skill_name
    manifest_path = skill_dir / "SKILL.md"
    if not manifest_path.is_file():
        return [f"{scenario['id']}: missing target skill {skill_name}"]

    manifest_text = manifest_path.read_text(encoding="utf-8")
    for rule, detail in _scenario_file_violations(manifest_text, True):
        errors.append(f"{scenario['id']}: {skill_name}/SKILL.md failed {rule}: {detail}")

    linked_rel_paths = set()
    skill_root = skill_dir.resolve()
    for raw_target in VALIDATOR.extract_markdown_links(manifest_text):
        resolved = VALIDATOR.local_link_target(manifest_path, raw_target)
        if resolved is None:
            continue
        if not resolved.is_relative_to(skill_root):
            errors.append(
                f"{scenario['id']}: {skill_name}/SKILL.md has escaping link {raw_target!r}"
            )
            continue
        if resolved.is_file():
            linked_rel_paths.add(resolved.relative_to(skill_root).as_posix())
    # Pre-existing SDK skills also cite local references via backticked relative paths.
    for inline_ref in re.findall(r"`(references/[A-Za-z0-9._/-]+\.md)`", manifest_text):
        candidate = (skill_dir / inline_ref).resolve()
        if candidate.is_relative_to(skill_root) and candidate.is_file():
            linked_rel_paths.add(candidate.relative_to(skill_root).as_posix())

    corpus_parts = [manifest_text]
    required_refs = scenario.get("required_references", [])
    refs_dir = skill_dir / "references"
    if required_refs:
        for ref_name in required_refs:
            ref_path = refs_dir / ref_name
            if ref_path.is_symlink() or not ref_path.is_file():
                errors.append(
                    f"{scenario['id']}: missing regular reference {skill_name}/references/{ref_name}"
                )
                continue
            expected_rel = f"references/{ref_name}"
            if expected_rel not in linked_rel_paths:
                errors.append(
                    f"{scenario['id']}: {skill_name}/SKILL.md does not link {expected_rel}"
                )
            ref_text = ref_path.read_text(encoding="utf-8")
            for rule, detail in _scenario_file_violations(ref_text, False):
                errors.append(
                    f"{scenario['id']}: {skill_name}/{expected_rel} failed {rule}: {detail}"
                )
            corpus_parts.append(ref_text)
    elif refs_dir.is_dir():
        for ref_path in sorted(refs_dir.glob("*.md")):
            corpus_parts.append(ref_path.read_text(encoding="utf-8"))

    corpus = "\n\n".join(corpus_parts)
    corpus_lower = corpus.casefold()
    for concept in scenario["required_concepts"]:
        if concept.casefold() not in corpus_lower:
            errors.append(
                f"{scenario['id']}: {skill_name} missing required domain concept {concept!r}"
            )

    for forbidden in scenario.get("forbidden_patterns", []):
        if forbidden.casefold() in corpus_lower:
            errors.append(
                f"{scenario['id']}: {skill_name} contains forbidden pattern {forbidden!r}"
            )

    return errors


# ---------------------------------------------------------------------------
# 1. Frozen Eval Manifest Structure, Stratification & Hardcoded Digest Locks
# ---------------------------------------------------------------------------


def test_historical_manifest_v1_remains_byte_identical() -> None:
    v1_sha256 = hashlib.sha256(MANIFEST_V1_PATH.read_bytes()).hexdigest()
    assert v1_sha256 == EXPECTED_MANIFEST_V1_SHA256
    readme = EVALS_README_PATH.read_text(encoding="utf-8")
    assert EXPECTED_MANIFEST_V1_SHA256 in readme


def test_frozen_eval_manifest_structure_stratification_and_sha256() -> None:
    # Hardcoded file-level SHA-256 prevents self-referential manifest tampering.
    v2_file_sha256 = hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest()
    assert v2_file_sha256 == EXPECTED_MANIFEST_V2_SHA256

    readme = EVALS_README_PATH.read_text(encoding="utf-8")
    assert EXPECTED_MANIFEST_V2_SHA256 in readme
    assert EXPECTED_MANIFEST_V2_SCENARIO_SET_SHA256 in readme

    manifest = load_manifest()
    assert manifest["schema_version"] == "2.0.0"
    assert manifest["cli_version"] == "0.4.0"
    assert manifest["split_policy"] == "frozen_holdout_no_test_tuning"
    assert manifest["dev_count"] == 30
    assert manifest["test_count"] == 60

    dev = manifest["dev"]
    test = manifest["test"]
    assert len(dev) == 30
    assert len(test) == 60

    # Verify both self-consistency and hardcoded expected canonical SHA-256.
    computed = compute_scenario_set_sha256(manifest)
    assert manifest["scenario_set_sha256"] == computed
    assert computed == EXPECTED_MANIFEST_V2_SCENARIO_SET_SHA256

    # Verify ID prefixes, split labels, and strict dev/test disjointness.
    dev_ids = [item["id"] for item in dev]
    test_ids = [item["id"] for item in test]
    assert len(set(dev_ids)) == 30
    assert len(set(test_ids)) == 60
    assert set(dev_ids).isdisjoint(test_ids)
    assert all(item["split"] == "dev" and item["id"].startswith("DEV-") for item in dev)
    assert all(item["split"] == "test" and item["id"].startswith("TEST-") for item in test)

    dev_prompts = {" ".join(item["prompt"].lower().split()) for item in dev}
    test_prompts = {" ".join(item["prompt"].lower().split()) for item in test}
    assert len(dev_prompts) == 30
    assert len(test_prompts) == 60
    assert dev_prompts.isdisjoint(test_prompts)

    # Verify Plane A (32 = 8 x 4) and Plane B (28 = 7 x 4) test stratification.
    plane_a = [item for item in test if item["plane"] == "A"]
    plane_b = [item for item in test if item["plane"] == "B"]
    assert len(plane_a) == 32
    assert len(plane_b) == 28
    plane_a_cats = Counter(item["category"] for item in plane_a)
    plane_b_cats = Counter(item["category"] for item in plane_b)
    assert len(plane_a_cats) == 8
    assert all(count == 4 for count in plane_a_cats.values())
    assert len(plane_b_cats) == 7
    assert all(count == 4 for count in plane_b_cats.values())

    # Verify negative controls coverage.
    controls = manifest["negative_controls"]
    assert len(controls) >= 25
    assert len({item["id"] for item in controls}) == len(controls)
    covered_rules = {item["expected_rule"] for item in controls}
    assert covered_rules == ALL_HYGIENE_RULES


# ---------------------------------------------------------------------------
# 2. Deterministic Offline Token Budgets Across All Public Skills & Shared Files
# ---------------------------------------------------------------------------


def test_offline_token_budgets_across_shared_and_modular_skills() -> None:
    for shared_file in sorted(SHARED_DIR.glob("*.md")):
        tokens = estimate_tokens(shared_file.read_text(encoding="utf-8"))
        assert tokens <= MAX_SHARED_TOKENS, (
            f"shared/{shared_file.name}: {tokens} est. tokens exceeds {MAX_SHARED_TOKENS}"
        )

    skill_dirs = sorted(
        p for p in SKILLS_DIR.iterdir() if p.is_dir() and (p / "SKILL.md").is_file()
    )
    assert len(skill_dirs) == 28

    for skill_dir in skill_dirs:
        name = skill_dir.name
        manifest_path = skill_dir / "SKILL.md"
        manifest_text = manifest_path.read_text(encoding="utf-8")

        if VALIDATOR.doctor_language(name) is not None:
            # Doctor-gated skills: check non-Safety-gate SKILL.md + each synced shared ref <= 3,500 tokens.
            sg_match = VALIDATOR.SAFETY_GATE_SECTION.search(manifest_text)
            non_sg = (
                manifest_text[: sg_match.start()] + manifest_text[sg_match.end() :]
                if sg_match is not None
                else manifest_text
            )
            refs_dir = skill_dir / "references"
            for shared_name in VALIDATOR.REQUIRED_SHARED_FILES:
                ref_path = refs_dir / shared_name
                if ref_path.is_file():
                    combined_tokens = estimate_tokens(
                        non_sg + "\n" + ref_path.read_text(encoding="utf-8")
                    )
                    assert combined_tokens <= MAX_COMBINED_SKILL_REF_TOKENS, (
                        f"{name} non-SG + {shared_name}: {combined_tokens} est. tokens "
                        f"exceeds {MAX_COMBINED_SKILL_REF_TOKENS}"
                    )
            continue

        if name in VALIDATOR.LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS:
            # Legacy ratcheted skill remains bounded by validate-skills.py byte cap.
            assert (
                len(manifest_text.encode("utf-8"))
                <= VALIDATOR.LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS[name]
            )
            continue

        skill_tokens = estimate_tokens(manifest_text)
        assert skill_tokens <= MAX_MODULAR_SKILL_TOKENS, (
            f"{name}/SKILL.md: {skill_tokens} est. tokens exceeds {MAX_MODULAR_SKILL_TOKENS}"
        )

        skill_root = skill_dir.resolve()
        refs_root = (skill_dir / "references").resolve()
        for raw_target in VALIDATOR.extract_markdown_links(manifest_text):
            resolved = VALIDATOR.local_link_target(manifest_path, raw_target)
            if (
                resolved is None
                or not resolved.is_file()
                or not resolved.is_relative_to(refs_root)
            ):
                continue
            combined_tokens = estimate_tokens(
                manifest_text + "\n" + resolved.read_text(encoding="utf-8")
            )
            assert combined_tokens <= MAX_COMBINED_SKILL_REF_TOKENS, (
                f"{name}: SKILL.md + {resolved.relative_to(skill_root)} = "
                f"{combined_tokens} est. tokens exceeds {MAX_COMBINED_SKILL_REF_TOKENS}"
            )


# ---------------------------------------------------------------------------
# 3. Split-Agnostic Evaluation of All 30 Dev & 60 Held-Out Test Scenarios
# ---------------------------------------------------------------------------


def test_all_dev_scenarios_pass_programmatic_grader() -> None:
    manifest = load_manifest()
    failures: list[str] = []
    for scenario in manifest["dev"]:
        failures.extend(grade_skill_for_scenario(SKILLS_DIR, scenario))
    assert failures == [], "\n".join(failures)


def test_all_heldout_test_scenarios_pass_programmatic_grader() -> None:
    manifest = load_manifest()
    failures: list[str] = []
    for scenario in manifest["test"]:
        failures.extend(grade_skill_for_scenario(SKILLS_DIR, scenario))
    assert failures == [], "\n".join(failures)


# ---------------------------------------------------------------------------
# 4. 100% Negative-Control Rejection & Able-to-Fail Mutation Proofs
# ---------------------------------------------------------------------------


def test_all_negative_controls_are_rejected_with_expected_rule() -> None:
    manifest = load_manifest()
    for control in manifest["negative_controls"]:
        violations = grade_output_hygiene(
            control["sample_output"],
            is_skill_manifest=bool(control.get("is_skill_manifest", False)),
        )
        matched_rules = {rule for rule, _ in violations}
        assert control["expected_rule"] in matched_rules, (
            f"{control['id']} ({control['description']}) was NOT rejected by "
            f"{control['expected_rule']!r}; got {violations!r}"
        )


@pytest.mark.parametrize("rule_to_weaken", sorted(ALL_HYGIENE_RULES))
def test_able_to_fail_mutation_proves_each_hygiene_rule_is_load_bearing(
    rule_to_weaken: str,
) -> None:
    manifest = load_manifest()
    targeted = [
        c for c in manifest["negative_controls"] if c["expected_rule"] == rule_to_weaken
    ]
    assert targeted, f"no negative control exercises rule {rule_to_weaken!r}"
    # Disabling only `rule_to_weaken` must let its targeted negative controls pass
    # (proving the rule itself—not an incidental fallback—causes rejection).
    for control in targeted:
        violations = grade_output_hygiene(
            control["sample_output"],
            is_skill_manifest=bool(control.get("is_skill_manifest", False)),
            disabled_rules={rule_to_weaken},
        )
        assert violations == [], (
            f"mutating out {rule_to_weaken!r} did not release {control['id']}: {violations!r}"
        )


def test_able_to_fail_mutation_on_real_skill_triggers_scenario_and_token_failures(
    tmp_path: Path,
) -> None:
    manifest = load_manifest()
    sample_scenario = manifest["dev"][0]  # DEV-01 (neatlogs-py)
    skill_name = sample_scenario["target_skill"]
    mutated_skills = tmp_path / "skills"
    target_dir = mutated_skills / skill_name
    target_dir.mkdir(parents=True)
    # Minimal skill missing required concepts and containing a forbidden identifier must fail.
    (target_dir / "SKILL.md").write_text(
        "---\nname: neatlogs-py\ndescription: Broken mutated skill.\n---\n\n"
        "# Broken\n\nUse `session_custom_fields` here.\n",
        encoding="utf-8",
    )
    errors = grade_skill_for_scenario(mutated_skills, sample_scenario)
    assert any("forbidden_sdk_identifier" in err for err in errors)
    assert any("missing required domain concept" in err for err in errors)

    # Token estimator must reject an over-budget modular skill.
    oversized = "word " * 1900
    assert estimate_tokens(oversized) > MAX_MODULAR_SKILL_TOKENS


@pytest.mark.parametrize(
    ("label", "sample", "expected_rule"),
    [
        (
            "payload_prompt_slice",
            "const title = payload.prompt.slice(0, 60);\n",
            "raw_prompt_session_title",
        ),
        (
            "turn_prompt_slice",
            "const title = turn.prompt.slice(0, 60);\n",
            "raw_prompt_session_title",
        ),
        (
            "bare_prompt_slice",
            "const title = prompt.slice(0, 60);\n",
            "raw_prompt_session_title",
        ),
        (
            "prompt_substring",
            "const title = prompt.substring(0, 60);\n",
            "raw_prompt_session_title",
        ),
        (
            "python_fstring_prompt_session_name",
            'with neatlogs.identify(session_id=sid, session_name=f"Task: {prompt[:40]}"):\n    run()\n',
            "raw_prompt_session_title",
        ),
        (
            "standalone_nli_neatlogs_token_env",
            "NEATLOGS_TOKEN=nli_synthetic_ingest_key_999\n",
            "nli_ingest_key_in_cli",
        ),
        (
            "yaml_nli_neatlogs_token_mapping",
            "env:\n  NEATLOGS_TOKEN: nli_synthetic_ingest_key_998\n",
            "nli_ingest_key_in_cli",
        ),
        (
            "reference_style_escaping_link",
            "See [x] for shared rules.\n\n[x]: ../a.md\n",
            "escaping_markdown_link",
        ),
        (
            "shell_array_hallucinated_fixes_delete",
            '"${BASE[@]}" fixes delete fx_synthetic_01 --json\n',
            "disallowed_cli_040_command",
        ),
        (
            "text_fence_dollar_prompt_hallucinated_command",
            "```text\n$ neatlogs agent start\n```\n",
            "disallowed_cli_040_command",
        ),
        (
            "console_fence_dollar_prompt_disallowed_flag",
            "```console\n$ neatlogs --quiet ping\n```\n",
            "disallowed_cli_040_command",
        ),
        (
            "invalid_agent_install_target_claude",
            "neatlogs agent install claude --dir .\n",
            "disallowed_cli_040_command",
        ),
        (
            "piped_hallucinated_fixes_delete",
            "cat x | neatlogs fixes delete\n",
            "disallowed_cli_040_command",
        ),
        (
            "post_command_allow_file_credentials_outside_auth_login",
            "neatlogs fixes list --allow-file-credentials --json\n",
            "disallowed_cli_040_command",
        ),
        (
            "dry_run_on_disallowed_auth_command",
            "neatlogs --dry-run auth login --device\n",
            "disallowed_cli_040_command",
        ),
    ],
)
def test_hardened_hygiene_patterns_have_able_to_fail_proof(
    label: str, sample: str, expected_rule: str
) -> None:
    violations = grade_output_hygiene(sample)
    assert any(rule == expected_rule for rule, _ in violations), (
        f"{label}: expected {expected_rule!r}, got {violations!r}"
    )
    released = grade_output_hygiene(sample, disabled_rules={expected_rule})
    assert released == [], f"{label}: disabling {expected_rule!r} left {released!r}"


def test_footnote_and_fenced_ref_definitions_do_not_trigger_escaping_link_rule() -> None:
    sample = (
        "See note[^1].\n\n"
        "[^1]: see ../notes for context\n\n"
        "```markdown\n"
        "[example]: ../outside.md\n"
        "```\n"
    )
    assert grade_output_hygiene(sample) == []


def test_scenario_file_violations_cache_is_bounded() -> None:
    assert _scenario_file_violations.cache_info().maxsize == 512
    for idx in range(600):
        assert _scenario_file_violations(f"# Synthetic clean doc {idx}\n", False) == ()
    assert _scenario_file_violations.cache_info().currsize <= 512
