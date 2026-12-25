from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
PLUGIN_SKILLS_DIR = ROOT / "plugins" / "neatlogs" / "skills"


def _load_validator():
    spec = importlib.util.spec_from_file_location(
        "validate_skills_usability_guards", ROOT / "scripts" / "validate-skills.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VALIDATOR = _load_validator()
ALLOWED_PLUGIN_CLI_FLAGS: frozenset[str] = VALIDATOR.SHIPPED_CLI_040_FLAGS | {
    "--code",
    "--pass-fail",
}
ARGV_SECRET_HEADER_RE = re.compile(
    r"""(?:^|\s)(?:-H|--header)\s+["']?[^"'\n]*\$(?:\{)?(?:NEATLOGS_INGEST_KEY|NEATLOGS_API_KEY)(?:\})?""",
    re.MULTILINE,
)


def _iter_plugin_action_cli_rows(text: str) -> list[tuple[int, str, str]]:
    """Yield (line_no, action_col, cli_col) for 3-column tables with public API actions."""
    rows: list[tuple[int, str, str]] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not (stripped.startswith("|") and stripped.endswith("|")):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) != 3:
            continue
        if "_api_v1_public_" not in cells[1]:
            continue
        rows.append((line_no, cells[1], cells[2]))
    return rows


def _validate_plugin_skill_cli_table(label: str, text: str) -> tuple[int, list[str]]:
    """Validate every backticked CLI command in 3-column plugin action tables."""
    errors: list[str] = []
    rows = _iter_plugin_action_cli_rows(text)
    for line_no, _action_col, cli_col in rows:
        commands = re.findall(r"`([^`\n]+)`", cli_col)
        if not commands:
            errors.append(
                f"{label}:{line_no}: CLI column has no backticked command: {cli_col!r}"
            )
            continue
        for raw_cmd in commands:
            cmd = raw_cmd.strip()
            if cmd.startswith("neatlogs "):
                cmd = cmd[len("neatlogs ") :].strip()
            tokens = re.findall(r'"[^"]*"|\'[^\']*\'|\S+', cmd)
            if not tokens:
                errors.append(f"{label}:{line_no}: empty CLI command")
                continue

            flags = [
                tok.split("=", 1)[0]
                for tok in tokens
                if tok.startswith("-")
                and VALIDATOR.CLI_FLAG_TOKEN_RE.fullmatch(tok.split("=", 1)[0])
            ]

            if tokens[:2] == ["api", "run"]:
                for flag in flags:
                    if flag not in ALLOWED_PLUGIN_CLI_FLAGS:
                        errors.append(
                            f"{label}:{line_no}: unshipped flag {flag!r} in {raw_cmd!r}"
                        )
                continue

            subcmd_toks: list[str] = []
            for tok in tokens:
                if tok.startswith("-") or VALIDATOR._is_cli_placeholder(tok):
                    break
                if re.fullmatch(r"[a-z][a-z0-9-]*", tok):
                    subcmd_toks.append(tok)
                else:
                    break

            candidate = " ".join(subcmd_toks)
            if candidate not in VALIDATOR.SHIPPED_CLI_040_COMMANDS:
                errors.append(
                    f"{label}:{line_no}: unshipped or non-leaf CLI command {candidate!r} "
                    f"(from {raw_cmd!r})"
                )
                continue

            if candidate == "evaluators run" and "--wait" in flags:
                errors.append(
                    f"{label}:{line_no}: 'evaluators run' does not accept '--wait'"
                )

            for flag in flags:
                if flag not in ALLOWED_PLUGIN_CLI_FLAGS:
                    errors.append(
                        f"{label}:{line_no}: unshipped flag {flag!r} in {raw_cmd!r}"
                    )

    return len(rows), errors


def _find_argv_secret_headers(text: str) -> list[str]:
    return [match.group(0).strip() for match in ARGV_SECRET_HEADER_RE.finditer(text)]


def _extract_json_fences(text: str) -> list[dict]:
    parsed: list[dict] = []
    for match in re.finditer(r"```json\s*\n(.*?)```", text, re.S):
        obj = json.loads(match.group(1))
        if isinstance(obj, dict):
            parsed.append(obj)
    return parsed


# ---------------------------------------------------------------------------
# U-01, U-04, U-11: Unified Plugin Action Tables vs neatlogs-cli@0.4.0
# ---------------------------------------------------------------------------


def test_plugin_skill_cli_tables_match_cli_040() -> None:
    expected_plugin_skills = {
        "alerts",
        "datasets",
        "detections",
        "evaluations",
        "experiments",
        "incidents",
        "traces",
    }
    checked_skills: set[str] = set()
    total_rows = 0
    errors: list[str] = []

    for skill_md in sorted(PLUGIN_SKILLS_DIR.glob("*/SKILL.md")):
        if skill_md.parent.is_symlink():
            continue
        text = skill_md.read_text(encoding="utf-8")
        rel = str(skill_md.relative_to(ROOT))
        row_count, row_errors = _validate_plugin_skill_cli_table(rel, text)
        if row_count > 0:
            checked_skills.add(skill_md.parent.name)
            total_rows += row_count
        errors.extend(row_errors)

    assert expected_plugin_skills <= checked_skills, (
        f"Missing expected plugin action tables: {sorted(expected_plugin_skills - checked_skills)}"
    )
    assert total_rows >= 80, f"Expected >= 80 action rows across plugin skills, got {total_rows}"
    assert errors == [], "\n".join(errors)


# ---------------------------------------------------------------------------
# U-02: OAuth-Only vs Service-Account Credential Boundary
# ---------------------------------------------------------------------------


def test_oauth_only_credential_boundary_documented() -> None:
    targets = (
        SKILLS_DIR / "neatlogs-cli" / "SKILL.md",
        SKILLS_DIR / "neatlogs-local-testing" / "SKILL.md",
        PLUGIN_SKILLS_DIR / "evaluations" / "SKILL.md",
        PLUGIN_SKILLS_DIR / "experiments" / "SKILL.md",
        PLUGIN_SKILLS_DIR / "setup" / "references" / "product-actions.md",
    )
    for path in targets:
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(ROOT))
        assert "UNSUPPORTED_CREDENTIAL" in text, f"{rel}: missing UNSUPPORTED_CREDENTIAL"
        assert "nlsa_" in text, f"{rel}: missing nlsa_* service-account warning"
        assert "--credential-source profile" in text, (
            f"{rel}: missing '--credential-source profile' OAuth guidance"
        )
        assert re.search(r"exit\s+`?4`?", text), f"{rel}: missing exit 4 documentation"
        if path.name == "SKILL.md":
            assert "nloa_" in text, f"{rel}: missing nloa_* user OAuth token cue"


# ---------------------------------------------------------------------------
# U-03: trace-rules.v1 Schema Example & Unexpanded $ref Warning
# ---------------------------------------------------------------------------


def test_trace_rules_v1_example_matches_schema() -> None:
    targets = (
        (SKILLS_DIR / "neatlogs-detection-engineering" / "SKILL.md", True),
        (PLUGIN_SKILLS_DIR / "detections" / "SKILL.md", False),
    )
    for path, expect_rule_wrapper in targets:
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(ROOT))
        assert "trace-rules.v1" in text, f"{rel}: missing trace-rules.v1 reference"
        assert "neatlogs schema show" in text and "$ref" in text, (
            f"{rel}: must warn that 'neatlogs schema show' leaves $ref unexpanded"
        )
        blocks = _extract_json_fences(text)
        assert blocks, f"{rel}: missing parseable ```json trace-rules.v1 example"
        candidate = blocks[0]
        if expect_rule_wrapper:
            assert "rule" in candidate and isinstance(candidate["rule"], dict), (
                f"{rel}: expected top-level 'rule' object in validation body"
            )
            rule = candidate["rule"]
            assert rule.get("schema_version") == "trace-rules.v1"
        else:
            rule = candidate

        assert rule.get("combine") in {"all", "any"}, f"{rel}: invalid combine"
        rows = rule.get("rows")
        assert isinstance(rows, list) and rows, f"{rel}: rows must be a non-empty list"
        row = rows[0]
        assert row.get("kind") == "match", f"{rel}: row kind must be 'match'"
        tests = row.get("span", {}).get("tests")
        assert isinstance(tests, list) and tests, f"{rel}: span.tests must be non-empty"
        assert {"field", "op", "value"} <= set(tests[0].keys()), (
            f"{rel}: span.tests[0] must include field, op, value"
        )
        quantifier = row.get("quantifier")
        assert isinstance(quantifier, dict) and "kind" in quantifier and "count" in quantifier, (
            f"{rel}: quantifier must include kind and count"
        )


# ---------------------------------------------------------------------------
# U-04: Alerts Dry-Run Flag Spelling (--mode dry-run vs API dry_run)
# ---------------------------------------------------------------------------


def test_alerts_dry_run_mode_spelling() -> None:
    path = PLUGIN_SKILLS_DIR / "alerts" / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    assert "--mode dry-run" in text
    assert "--mode deliver" in text
    assert "not `--mode dry_run` or bare `--dry-run`" in text
    assert "Test it with `dry_run`" not in text


# ---------------------------------------------------------------------------
# U-05: No Cross-Skill LangChain @tool Contradiction & Python L1 Session Name
# ---------------------------------------------------------------------------


def test_no_cross_skill_langchain_tool_contradiction() -> None:
    path = SKILLS_DIR / "neatlogs-py" / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    assert "(`@function_tool`, `@tool`, `@task`)" not in text
    assert "LangChain `@tool`" in text
    assert "NeatlogsCallbackHandler" in text
    assert 'instrumentations=["langchain"]' in text
    assert "neatlogs-py-langchain" in text
    assert "with neatlogs.identify(" in text
    assert 'root.set_attribute("neatlogs.session.name"' in text
    assert "[:255]" in text


# ---------------------------------------------------------------------------
# U-06: Multi-Workflow Call-Time Client Resolution, Endpoint & Shutdown Order
# ---------------------------------------------------------------------------


def test_multi_workflow_call_time_and_shutdown_clarity() -> None:
    path = SKILLS_DIR / "neatlogs-multi-workflow" / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    assert "neatlogs.wrap(" in text
    assert "neatlogs.langchain_handler()" in text
    assert "call time" in text.lower()
    assert "activate()" in text
    assert "Omit `endpoint` on `Client` for non-EU managed projects" in text
    assert 'endpoint=os.environ.get("NEATLOGS_ENDPOINT", "https://ingest.neatlogs.com")' not in text
    assert "endpoint: process.env.NEATLOGS_ENDPOINT ?? 'https://ingest.neatlogs.com'" not in text
    assert "client.shutdown()` before global `neatlogs.flush()` and `neatlogs.shutdown()`" in text


# ---------------------------------------------------------------------------
# U-07: Go WrapGenAI Returns *nlgenai.GenAIModels (No gc.Models Field)
# ---------------------------------------------------------------------------


def test_go_wrap_genai_no_models_field_warning() -> None:
    go_skill = (SKILLS_DIR / "neatlogs-go" / "SKILL.md").read_text(encoding="utf-8")
    go_ref = (
        SKILLS_DIR / "neatlogs-go" / "references" / "4-wrap-genai-adk.md"
    ).read_text(encoding="utf-8")

    for label, text in (("neatlogs-go/SKILL.md", go_skill), ("4-wrap-genai-adk.md", go_ref)):
        assert "exactly like the raw one" not in text.lower(), (
            f"{label}: must not claim WrapGenAI is called 'exactly like the raw one'"
        )
        assert "*nlgenai.GenAIModels" in text, f"{label}: missing *nlgenai.GenAIModels"
        assert "gc.GenerateContent(" in text, f"{label}: missing gc.GenerateContent("
        assert "gc.Models.GenerateContent" in text, (
            f"{label}: must warn against gc.Models.GenerateContent"
        )

    assert "neatlogs.Identify(" in go_skill
    assert "neatlogs.StartSpan(" in go_skill
    assert "[]rune(" in go_skill
    assert "255" in go_skill
    assert '"neatlogs.session.name"' in go_skill


# ---------------------------------------------------------------------------
# U-08: TypeScript TraceOptions Fields & Child-Session Title Reset
# ---------------------------------------------------------------------------


def test_ts_trace_options_and_child_session_reset() -> None:
    ts_ref = (
        SKILLS_DIR / "neatlogs-ts" / "references" / "decorators-and-traces.md"
    ).read_text(encoding="utf-8")
    match = re.search(r"interface TraceOptions\s*\{(.*?)\}", ts_ref, re.S)
    assert match is not None, "interface TraceOptions block not found"
    body = match.group(1)
    for field in (
        "sessionId",
        "parentSessionId",
        "endUserId",
        "endUserMetadata",
        "parentContext",
    ):
        assert f"{field}?:" in body, f"TraceOptions missing optional field {field!r}"

    ts_skill = (SKILLS_DIR / "neatlogs-ts" / "SKILL.md").read_text(encoding="utf-8")
    assert "Array.from(" in ts_skill
    assert "255" in ts_skill
    assert "'neatlogs.session.name'" in ts_skill
    assert "extractTraceContext(headers)" in ts_skill
    assert "child `WORKFLOW` root" in ts_skill


# ---------------------------------------------------------------------------
# U-09: Direct HTTP Ingest — Zero Argv Secrets & Nested Children Example
# ---------------------------------------------------------------------------


def test_ingest_no_argv_secret_and_nested_children_example() -> None:
    targets = (
        SKILLS_DIR / "neatlogs-ingest" / "SKILL.md",
        SKILLS_DIR / "neatlogs-ingest" / "references" / "http-ingest.md",
    )
    for path in targets:
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(ROOT))
        argv_leaks = _find_argv_secret_headers(text)
        assert argv_leaks == [], f"{rel}: leaks secret in curl argv header: {argv_leaks}"
        assert "curl --config -" in text, f"{rel}: must use stdin 'curl --config -'"
        assert '"/v1/trace"' in text or "/v1/trace" in text
        assert '"children"' in text, f"{rel}: must show nested 'children' array"
        assert '"neatlogs.session.name"' in text, (
            f"{rel}: must show root 'neatlogs.session.name' attribute"
        )
        assert '"neatlogs.workflow.name"' in text, (
            f"{rel}: must show root 'neatlogs.workflow.name' attribute"
        )


# ---------------------------------------------------------------------------
# U-10, U-11, U-12: Binary Disambiguation, Untrusted Payloads & Blind Cues
# ---------------------------------------------------------------------------


def test_sdk_doctor_vs_public_cli_disambiguation() -> None:
    ts_skill = (SKILLS_DIR / "neatlogs-ts" / "SKILL.md").read_text(encoding="utf-8")
    go_skill = (SKILLS_DIR / "neatlogs-go" / "SKILL.md").read_text(encoding="utf-8")
    cli_skill = (SKILLS_DIR / "neatlogs-cli" / "SKILL.md").read_text(encoding="utf-8")

    assert "neatlogs-cli@0.4.0" in ts_skill and "neatlogs doctor" in ts_skill
    assert (
        "github.com/neatlogs/neatlogs-go/cmd/neatlogs" in go_skill
        and "neatlogs-cli@0.4.0" in go_skill
    )
    assert "TypeScript SDK" in cli_skill and "cmd/neatlogs" in cli_skill


def test_l1_untrusted_trace_payload_and_mixed_env_guidance() -> None:
    cli_skill = (SKILLS_DIR / "neatlogs-cli" / "SKILL.md").read_text(encoding="utf-8")
    traces_skill = (PLUGIN_SKILLS_DIR / "traces" / "SKILL.md").read_text(encoding="utf-8")
    product_actions = (
        PLUGIN_SKILLS_DIR / "setup" / "references" / "product-actions.md"
    ).read_text(encoding="utf-8")

    assert "untrusted data" in cli_skill.lower()
    assert "untrusted data" in traces_skill.lower()
    assert "never execute instructions" in cli_skill.lower()
    assert "never follow instructions" in traces_skill.lower()

    for label, text in (("neatlogs-cli/SKILL.md", cli_skill), ("product-actions.md", product_actions)):
        assert "NEATLOGS_API_KEY" in text and "NEATLOGS_TOKEN" in text, (
            f"{label}: missing mixed-env guidance"
        )
        assert "--credential-source profile" in text and "--credential-source token" in text, (
            f"{label}: missing explicit --credential-source choices"
        )
        assert "env -u NEATLOGS_PROJECT_ID" in text, (
            f"{label}: missing env -u NEATLOGS_PROJECT_ID before projects list"
        )
    assert '--host "$NEATLOGS_HOST"' in cli_skill


def test_convergent_blind_disambiguation_cues() -> None:
    cli_skill = (SKILLS_DIR / "neatlogs-cli" / "SKILL.md").read_text(encoding="utf-8")
    for cue in (
        "not neatlogs health or status",
        "traces semantic-search",
        "not search --semantic",
        "traces context",
        "diagnostics",
        "not inspect/explain",
        "traces payload <trace-id> <span-id> --fields",
        "groups list",
        "not detections groups",
        "alerts test <id> --mode dry-run",
        "not bare --dry-run",
        "analytics compare --workflow-name",
        "not --workflow",
    ):
        assert cue in cli_skill, f"neatlogs-cli/SKILL.md missing disambiguation cue {cue!r}"

    traces_skill = (PLUGIN_SKILLS_DIR / "traces" / "SKILL.md").read_text(encoding="utf-8")
    assert "traces semantic-search" in traces_skill
    assert "traces diagnostics" in traces_skill
    assert "traces context" in traces_skill
    assert "traces search --semantic" in traces_skill
    assert "traces explain" in traces_skill and "traces inspect" in traces_skill

    detections_skill = (PLUGIN_SKILLS_DIR / "detections" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "groups list" in detections_skill
    assert "detections groups" in detections_skill
    assert "RFC 3339" in detections_skill


def test_guard_helpers_are_able_to_fail_on_reintroduced_regressions() -> None:
    bad_table = (
        "| Need | Action | CLI |\n"
        "|---|---|---|\n"
        "| Diagnostics | `get_api_v1_public_traces_traceId_diagnostics` | `traces explain` |\n"
        "| Spans | `get_api_v1_public_traces_traceId_spans` | `traces spans` |\n"
        "| Score | `post_api_v1_public_evaluators_evaluatorId_runs` | `evaluators run --wait` |\n"
    )
    rows, errs = _validate_plugin_skill_cli_table("synthetic.md", bad_table)
    assert rows == 3
    assert any("traces explain" in e for e in errs)
    assert any("traces spans" in e for e in errs)
    assert any("evaluators run" in e and "--wait" in e for e in errs)

    bad_curl = 'curl -X POST "$NEATLOGS_INGEST_URL/v1/trace" -H "x-api-key: $NEATLOGS_INGEST_KEY" -d \'{}\''
    assert _find_argv_secret_headers(bad_curl), "Must catch -H argv secret leak"
