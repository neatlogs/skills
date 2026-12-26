from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import load_validator  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
PLUGIN_SKILLS_DIR = ROOT / "plugins" / "neatlogs" / "skills"

VALIDATOR = load_validator()
ALLOWED_PLUGIN_CLI_FLAGS: set[str] = set(VALIDATOR.SHIPPED_CLI_040_FLAGS)
RECONCILED_PLUGIN_SKILLS: tuple[str, ...] = (
    "alerts",
    "datasets",
    "detections",
    "evaluations",
    "experiments",
    "incidents",
    "traces",
)
ARGV_SECRET_HEADER_RE = re.compile(
    r"""(?:^|[ \t])(?:-H[ \t]*|--header(?:[ \t]+|=))(?:["'][^"'\r\n]*|[^\s"']*)\$(?:\{)?(?:NEATLOGS_INGEST_KEY|NEATLOGS_API_KEY|NEATLOGS_TOKEN)\b""",
    re.MULTILINE,
)
INLINE_NEGATION_RE = re.compile(
    r"(?:\b(?:not(?:\s+a|\s+an)?|no|never)\s+(?:`[^`\n]+`\s+or\s+(?:bare\s+)?)?)$",
    re.IGNORECASE,
)
INLINE_SPAN_RE = re.compile(r"`([^`\n]+)`")
SHELL_TOK_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
SUBCMD_WORD_RE = re.compile(r"[a-z][a-z0-9-]*")
API_RUN_RE = re.compile(r"\bapi\s+run\b")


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
        commands = INLINE_SPAN_RE.findall(cli_col)
        if not commands:
            if cli_col.strip() == "—":
                continue
            errors.append(
                f"{label}:{line_no}: CLI column must contain a backticked command or '—': {cli_col!r}"
            )
            continue
        for raw_cmd in commands:
            cmd = raw_cmd.strip()
            if cmd.startswith("neatlogs "):
                cmd = cmd[len("neatlogs ") :].strip()
            tokens = SHELL_TOK_RE.findall(cmd)
            if not tokens:
                errors.append(f"{label}:{line_no}: empty CLI command")
                continue

            flags = [
                tok.split("=", 1)[0]
                for tok in tokens
                if tok.startswith("-")
                and VALIDATOR.CLI_FLAG_TOKEN_RE.fullmatch(tok.split("=", 1)[0])
            ]

            subcmd_toks: list[str] = []
            for tok in tokens:
                if tok.startswith("-") or VALIDATOR._is_cli_placeholder(tok):
                    break
                if SUBCMD_WORD_RE.fullmatch(tok):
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
    if "NEATLOGS_" not in text:
        return []
    findings: list[str] = []
    for line in text.splitlines():
        if "NEATLOGS_" in line and ("-H" in line or "--header" in line):
            for match in ARGV_SECRET_HEADER_RE.finditer(line):
                findings.append(match.group(0).strip())
    return findings


def _find_unshipped_plugin_cli_usage(text: str) -> list[str]:
    """Check plugin markdown against neatlogs-cli@0.4.0 commands, `api run`, and inline `--flag` tokens."""
    findings: list[str] = []
    seen: set[str] = set()

    def _record(detail: str) -> None:
        if detail not in seen:
            seen.add(detail)
            findings.append(detail)

    for detail in VALIDATOR.find_disallowed_cli_040_commands(text):
        _record(detail)

    for block in VALIDATOR.CLI_SHELL_FENCE_RE.finditer(text):
        if block.group(1).lower() not in VALIDATOR.CLI_SHELL_LANGS:
            continue
        for raw_line in block.group(2).splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if "api" in stripped and API_RUN_RE.search(stripped):
                _record(f"api run (in `{stripped}`)")

    stripped_text = VALIDATOR._strip_fenced_code_blocks(text)
    line_start = 0
    prev_end = 0
    prev_prev_end = 0
    last_pos = 0
    shipped_groups = VALIDATOR.SHIPPED_CLI_040_GROUPS
    shipped_prefixes = VALIDATOR.SHIPPED_CLI_040_PREFIXES
    shipped_commands = VALIDATOR.SHIPPED_CLI_040_COMMANDS
    flag_re_fullmatch = VALIDATOR.CLI_FLAG_TOKEN_RE.fullmatch

    for match in INLINE_SPAN_RE.finditer(stripped_text):
        m_start = match.start()
        m_end = match.end()
        nl = stripped_text.rfind("\n", last_pos, m_start)
        if nl != -1:
            line_start = nl + 1
            prev_end = line_start
            prev_prev_end = line_start
        window_start = max(line_start, prev_prev_end - 32)
        prev_prev_end = prev_end
        prev_end = m_end
        last_pos = m_end

        inner = match.group(1).strip()
        if not inner:
            continue

        if (
            " " not in inner
            and "\t" not in inner
            and "\r" not in inner
            and '"' not in inner
            and "'" not in inner
        ):
            is_neatlogs_span = inner in ("neatlogs", "neatlogs-cli")
            is_flag_or_cli_span = (
                is_neatlogs_span
                or inner.startswith("--")
                or inner in shipped_groups
            )
            if not is_flag_or_cli_span:
                continue
            if INLINE_NEGATION_RE.search(stripped_text, window_start, m_start):
                continue
            if inner.startswith("-"):
                flag = inner.split("=", 1)[0].rstrip(".,;)]}")
                if flag_re_fullmatch(flag) and flag not in ALLOWED_PLUGIN_CLI_FLAGS:
                    _record(f"unshipped flag {flag!r} in `{inner}`")
            continue

        cleaned = VALIDATOR._strip_shell_env_prefix(inner)
        tokens = SHELL_TOK_RE.findall(cleaned)
        if not tokens:
            continue

        has_api_run = "api" in cleaned and bool(API_RUN_RE.search(cleaned))
        tok0 = tokens[0]
        is_neatlogs_span = tok0 in ("neatlogs", "neatlogs-cli") or (
            tok0 == "npx" and len(tokens) > 1 and tokens[1].startswith("neatlogs-cli")
        )
        is_flag_or_cli_span = (
            is_neatlogs_span
            or tok0.startswith("--")
            or tok0 in shipped_groups
        )
        if not has_api_run and not is_flag_or_cli_span:
            continue

        if INLINE_NEGATION_RE.search(stripped_text, window_start, m_start):
            continue

        # Catch unshipped `api run` in prose (validator treats `run` as `<operationId>`).
        if has_api_run:
            _record(f"api run (in `{inner}`)")

        if not is_flag_or_cli_span:
            continue

        if (
            not is_neatlogs_span
            and tok0 in shipped_groups
            and len(tokens) >= 2
            and SUBCMD_WORD_RE.fullmatch(tokens[1])
        ):
            subcmd_toks: list[str] = []
            for tok in tokens:
                if tok.startswith("-") or VALIDATOR._is_cli_placeholder(tok):
                    break
                if SUBCMD_WORD_RE.fullmatch(tok):
                    subcmd_toks.append(tok)
                else:
                    break
            has_help = "--help" in tokens or "-h" in tokens
            if has_help:
                if " ".join(subcmd_toks) not in shipped_prefixes:
                    _record(
                        f"unshipped CLI command {' '.join(subcmd_toks)!r} in `{inner}`"
                    )
            else:
                matched_cmd = any(
                    " ".join(subcmd_toks[:k]) in shipped_commands
                    for k in range(len(subcmd_toks), 1, -1)
                )
                if not matched_cmd:
                    _record(
                        f"unshipped CLI command {' '.join(subcmd_toks)!r} in `{inner}`"
                    )

        for tok in tokens:
            if not tok.startswith("-"):
                continue
            flag = tok.split("=", 1)[0].rstrip(".,;)]}")
            if flag_re_fullmatch(flag) and flag not in ALLOWED_PLUGIN_CLI_FLAGS:
                _record(f"unshipped flag {flag!r} in `{inner}`")

    return findings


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
    expected_plugin_skills = set(RECONCILED_PLUGIN_SKILLS)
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
            for line_no, _action_col, cli_col in _iter_plugin_action_cli_rows(text):
                if "api --live" in cli_col:
                    errors.append(
                        f"{rel}:{line_no}: reconciled table row must not use 'api --live': {cli_col!r}"
                    )
        errors.extend(row_errors)

    assert expected_plugin_skills <= checked_skills, (
        f"Missing expected plugin action tables: {sorted(expected_plugin_skills - checked_skills)}"
    )
    assert total_rows >= 80, f"Expected >= 80 action rows across plugin skills, got {total_rows}"
    assert errors == [], "\n".join(errors)

    datasets_text = (PLUGIN_SKILLS_DIR / "datasets" / "SKILL.md").read_text(encoding="utf-8")
    assert (
        "| Stop a trace capture | `post_api_v1_public_dataset_capture_jobs_jobId_cancel` | — |"
        in datasets_text
    )
    assert "(MCP only in 0.4.0)" in datasets_text
    assert (
        "| Abort an SDK recording | `post_api_v1_public_dataset_capture_jobs_jobId_abort` | `datasets captures abort` |"
        in datasets_text
    )
    traces_text = (PLUGIN_SKILLS_DIR / "traces" / "SKILL.md").read_text(encoding="utf-8")
    assert "`sharing traces get` checks a trace's sharing status" in traces_text
    assert "(MCP only in 0.4.0)" in traces_text


def test_reconciled_plugin_skills_and_product_actions_cli_040_strict() -> None:
    targets = [PLUGIN_SKILLS_DIR / name / "SKILL.md" for name in RECONCILED_PLUGIN_SKILLS] + [
        PLUGIN_SKILLS_DIR / "setup" / "references" / "product-actions.md",
    ]
    errors: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(ROOT))
        for finding in _find_unshipped_plugin_cli_usage(text):
            errors.append(f"{rel}: {finding}")
        if "api run" in text:
            errors.append(f"{rel}: contains unshipped 'api run'")
        if "run_action" in text:
            errors.append(f"{rel}: contains nonexistent MCP tool 'run_action'")
        if "api --live" in text:
            errors.append(f"{rel}: contains non-bundled 'api --live'")

    assert errors == [], "\n".join(errors)

    product_actions = (
        PLUGIN_SKILLS_DIR / "setup" / "references" / "product-actions.md"
    ).read_text(encoding="utf-8")
    assert "neatlogs api <action-id>" in product_actions
    assert "neatlogs schema show <action-id>" in product_actions
    assert "Rows marked `—` have no `0.4.0` CLI path" in product_actions
    for mcp_tool in ("describe_action", "prepare_action", "run_read_action", "run_write_action"):
        assert mcp_tool in product_actions, f"product-actions.md missing MCP tool {mcp_tool!r}"

    evaluations_text = (PLUGIN_SKILLS_DIR / "evaluations" / "SKILL.md").read_text(encoding="utf-8")
    assert "neatlogs evaluators preview --request-stdin < preview.json" in evaluations_text
    assert "neatlogs evaluators create --body-stdin < evaluator.json" in evaluations_text
    assert "neatlogs schema show post_api_v1_public_evaluators_preview" in evaluations_text
    assert "evaluators preview --trace" not in evaluations_text
    assert "--code" not in evaluations_text
    assert "--pass-fail" not in evaluations_text

    alerts_text = (PLUGIN_SKILLS_DIR / "alerts" / "SKILL.md").read_text(encoding="utf-8")
    assert "`--slack-channel alerts`" not in alerts_text
    assert "`alerts create`" in alerts_text and "`alerts update`" in alerts_text
    assert "`--body-stdin`" in alerts_text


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

    split_targets = (
        SKILLS_DIR / "neatlogs-cli" / "SKILL.md",
        SKILLS_DIR / "neatlogs-local-testing" / "SKILL.md",
        PLUGIN_SKILLS_DIR / "evaluations" / "SKILL.md",
    )
    for path in split_targets:
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(ROOT))
        assert "evaluators preview/validate-code/create" not in text, (
            f"{rel}: must not mark evaluators create as OAuth-only"
        )
        assert "`evaluators create`/`update`, and `evals` authoring routes require" not in text, (
            f"{rel}: must not mark evaluators create/update as OAuth-only"
        )
        for token in (
            "evaluators preview",
            "validate-code",
            "playground",
            "run-status",
            "run-cancel",
            "evals activate",
            "classifiers",
            "experiments",
            "sandbox",
            "evaluators list",
            "datasets",
            "traces",
            "detections",
            "alerts",
            "incidents",
            "fixes list",
            "versions",
        ):
            assert token in text, f"{rel}: missing 0.4.0 OAuth/nlsa split cue {token!r}"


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
        else:
            rule = candidate

        assert rule.get("schema_version") == "trace-rules.v1", (
            f"{rel}: trace-rules.v1 example must declare schema_version"
        )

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


def test_py_tool_decorator_contradiction_resolved() -> None:
    path = SKILLS_DIR / "neatlogs-py" / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    assert "(`@function_tool`, `@tool`, `@task`)" not in text
    assert "(`@function_tool`, `@task`)" not in text
    assert "@app.post(...)" in text
    assert "@cli.command()" in text
    assert "@celery.task" in text

    placement_idx = text.index("Place `@neatlogs.span()` **below**")
    exclusion_idx = text.index("Never add `@neatlogs.span()` to framework-traced tool/task callables:")
    assert placement_idx < exclusion_idx
    placement_clause = text[placement_idx:exclusion_idx]
    exclusion_clause = text[exclusion_idx : text.index("\n", exclusion_idx)]

    assert "@function_tool" not in placement_clause
    assert "@function_tool" in exclusion_clause
    assert "LangChain `@tool`" in exclusion_clause
    assert "neatlogs.langchain_handler()" in exclusion_clause
    assert "NeatlogsCallbackHandler" in exclusion_clause
    assert 'instrumentations=["langchain"]' in exclusion_clause
    assert "neatlogs-py-langchain" in exclusion_clause
    assert "neatlogs-py-openai-agents" in exclusion_clause
    assert "neatlogs-py-crewai" in exclusion_clause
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
    assert "import { Client, trace, flush, shutdown } from 'neatlogs';" in text
    assert "try/finally" in text and "Promise.allSettled" in text

    py_match = re.search(r"```python\s*\n(.*?)```", text, re.S)
    assert py_match is not None, "neatlogs-multi-workflow/SKILL.md missing Python fenced block"
    py_code = py_match.group(1)
    assert "try:" in py_code and "finally:" in py_code, (
        "Python multi-workflow snippet must use explicit try/finally for shutdown"
    )
    for raw_line in py_code.splitlines():
        if "if copilot:" in raw_line:
            assert "; neatlogs.flush()" not in raw_line, (
                f"Python snippet must not chain '; neatlogs.flush()' on 'if copilot:' line: {raw_line!r}"
            )
    py_tree = ast.parse(py_code)
    try_nodes = [node for node in py_tree.body if isinstance(node, ast.Try)]
    assert try_nodes, "Python multi-workflow snippet must contain a top-level try/finally block"
    final_src = ast.unparse(try_nodes[-1].finalbody)
    assert "neatlogs.flush()" in final_src and "neatlogs.shutdown()" in final_src, (
        f"finally block must call neatlogs.flush() and neatlogs.shutdown(), got: {final_src!r}"
    )

    go_match = re.search(r"```go\s*\n(.*?)```", text, re.S)
    assert go_match is not None, "neatlogs-multi-workflow/SKILL.md missing Go fenced block"
    go_code = go_match.group(1)
    assert "// at startup:" in go_code
    assert go_code.index("// at startup:") < go_code.index("copilot, err := neatlogs.NewClient(")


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
    span_match = re.search(r"interface SpanOptions\s*\{(.*?)\}", ts_ref, re.S)
    assert span_match is not None, "interface SpanOptions block not found"
    span_body = span_match.group(1)
    for field in ("sessionId", "parentSessionId", "endUserId", "endUserMetadata"):
        assert f"{field}?:" in span_body, f"SpanOptions missing optional field {field!r}"

    trace_match = re.search(r"interface TraceOptions\s*\{(.*?)\}", ts_ref, re.S)
    assert trace_match is not None, "interface TraceOptions block not found"
    trace_body = trace_match.group(1)
    for field in ("sessionId", "parentSessionId", "endUserId", "endUserMetadata"):
        assert f"{field}?:" in trace_body, f"TraceOptions missing optional field {field!r}"
    assert "parentContext" not in ts_ref, "decorators-and-traces.md must not document nonexistent parentContext"

    ts_skill = (SKILLS_DIR / "neatlogs-ts" / "SKILL.md").read_text(encoding="utf-8")
    assert "parentContext" not in ts_skill, "neatlogs-ts/SKILL.md must not reference nonexistent parentContext"
    assert "Array.from(" in ts_skill
    assert "255" in ts_skill
    assert "'neatlogs.session.name'" in ts_skill
    assert "extractTraceContext(headers, () => trace(" in ts_skill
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
        assert "both set to different values" in text, (
            f"{label}: must clarify mixed-env error occurs when both are set to different values"
        )
        assert "--credential-source profile" in text and "--credential-source token" in text, (
            f"{label}: missing explicit --credential-source choices"
        )
        assert "env -u NEATLOGS_PROJECT_ID" in text, (
            f"{label}: missing env -u NEATLOGS_PROJECT_ID before projects list"
        )
    assert "$NEATLOGS_HOST" not in cli_skill, "neatlogs-cli/SKILL.md must not reference undefined $NEATLOGS_HOST"
    assert '--host "$NEATLOGS_CLI_HOST"' in cli_skill
    assert "--host <url>" in cli_skill
    assert 'NEATLOGS_CLI_HOST="https://app.neatlogs.com"' in cli_skill
    assert 'NEATLOGS_CLI_PROFILE="default"' in cli_skill
    assert 'NEATLOGS_CLI_PROJECT="<project-uuid>"' in cli_skill
    assert "# After browser approval:" in cli_skill
    assert "never invent commands outside 0.4.0" in cli_skill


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
        "| Unbundled | `get_api_v1_public_end_users` | `api run` |\n"
        "| No CLI | `get_api_v1_public_slack_channels` | — |\n"
        "| Empty | `post_api_v1_public_traces_archive` |  |\n"
        "| Bare text | `get_api_v1_public_traces` | traces list |\n"
    )
    rows, errs = _validate_plugin_skill_cli_table("synthetic.md", bad_table)
    assert rows == 7
    assert any("traces explain" in e for e in errs)
    assert any("traces spans" in e for e in errs)
    assert any("evaluators run" in e and "--wait" in e for e in errs)
    assert any("api run" in e for e in errs), "Must reject unshipped 'api run' in CLI tables"
    assert not any("synthetic.md:7:" in e for e in errs), "Must accept explicit '—' no-CLI marker"
    assert any("synthetic.md:8:" in e for e in errs), "Must reject empty CLI cell"
    assert any("synthetic.md:9:" in e for e in errs), "Must reject unbackticked CLI cell"

    assert _find_unshipped_plugin_cli_usage("Use `traces explain <id>` to inspect a run."), (
        "Must reject unshipped bare '<group> <subcmd>' command in prose"
    )
    assert _find_unshipped_plugin_cli_usage("Run `traces spans` to list spans."), (
        "Must reject non-leaf bare '<group> <subcmd>' command in prose"
    )
    assert (
        _find_unshipped_plugin_cli_usage(
            "Start with `traces diagnostics` (not `traces inspect` or `traces explain`)."
        )
        == []
    ), "Must allow explicitly negated unshipped commands in prose"

    assert _find_unshipped_plugin_cli_usage("The CLI takes the name: `--slack-channel alerts`."), (
        "Must reject unshipped inline --slack-channel flag"
    )
    assert _find_unshipped_plugin_cli_usage(
        '```sh\nneatlogs alerts create --slack-channel alerts\n```\n'
    ), "Must reject unshipped --slack-channel on neatlogs command"
    assert _find_unshipped_plugin_cli_usage(
        '```sh\nneatlogs evaluators create --pass-fail "Names a time limit"\n```\n'
    ), "Must reject unshipped --pass-fail on neatlogs command"
    assert _find_unshipped_plugin_cli_usage("Use the `--pass-fail` label in lower case."), (
        "Must reject unshipped inline --pass-fail flag"
    )
    assert _find_unshipped_plugin_cli_usage("Use `neatlogs api run <action-id> --body-stdin`."), (
        "Must reject unshipped 'api run' in prose"
    )
    assert _find_unshipped_plugin_cli_usage(
        "```sh\nneatlogs api run get_api_v1_public_end_users\n```\n"
    ), "Must reject unshipped 'api run' in shell fence"

    for bad_curl in (
        'curl -X POST "$NEATLOGS_INGEST_URL/v1/trace" -H "x-api-key: $NEATLOGS_INGEST_KEY" -d \'{}\'',
        'curl -X POST "$NEATLOGS_INGEST_URL/v1/trace" -H"x-api-key: $NEATLOGS_INGEST_KEY" -d \'{}\'',
        'curl -X POST "$NEATLOGS_INGEST_URL/v1/trace" --header="Authorization: Bearer $NEATLOGS_TOKEN" -d \'{}\'',
        "curl -X POST \"$NEATLOGS_INGEST_URL/v1/trace\" --header 'x-api-key: ${NEATLOGS_API_KEY}' -d '{}'",
    ):
        assert _find_argv_secret_headers(bad_curl), f"Must catch argv secret leak: {bad_curl}"


def test_argv_secret_header_and_inline_negation_guards_run_in_linear_time() -> None:
    import time

    # 1. 60 KB repeated -H flags without and with NEATLOGS_ line (previously O(N^2) ~4,965 ms).
    inp_argv = "-H a " * 12000
    assert len(inp_argv) == 60000
    best_argv_ms = min(
        (
            lambda t0=time.perf_counter(): (
                _find_argv_secret_headers(inp_argv),
                (time.perf_counter() - t0) * 1000.0,
            )[1]
        )()
        for _ in range(3)
    )
    assert _find_argv_secret_headers(inp_argv) == []
    assert best_argv_ms < 15.0, f"_find_argv_secret_headers took {best_argv_ms:.2f} ms"

    inp_argv_with_env = inp_argv + "\necho $NEATLOGS_TOKEN"
    best_argv_env_ms = min(
        (
            lambda t0=time.perf_counter(): (
                _find_argv_secret_headers(inp_argv_with_env),
                (time.perf_counter() - t0) * 1000.0,
            )[1]
        )()
        for _ in range(3)
    )
    assert _find_argv_secret_headers(inp_argv_with_env) == []
    assert best_argv_env_ms < 15.0
    assert _find_argv_secret_headers(
        inp_argv + '\ncurl -H "x-api-key: $NEATLOGS_INGEST_KEY"'
    ) == ['-H "x-api-key: $NEATLOGS_INGEST_KEY']

    # 2. 87 KB single-line document with 3,000 backtick spans (previously O(K^2) ~2,288 ms).
    inp_spans = "not `some_identifier_token`  " * 3000
    assert len(inp_spans) == 87000
    best_spans_ms = min(
        (
            lambda t0=time.perf_counter(): (
                _find_unshipped_plugin_cli_usage(inp_spans),
                (time.perf_counter() - t0) * 1000.0,
            )[1]
        )()
        for _ in range(3)
    )
    assert _find_unshipped_plugin_cli_usage(inp_spans) == []
    assert best_spans_ms < 15.0, (
        f"_find_unshipped_plugin_cli_usage took {best_spans_ms:.2f} ms"
    )
    assert _find_unshipped_plugin_cli_usage(
        inp_spans + " and `--bogus-unshipped-flag`"
    ) == ["unshipped flag '--bogus-unshipped-flag' in `--bogus-unshipped-flag`"]
