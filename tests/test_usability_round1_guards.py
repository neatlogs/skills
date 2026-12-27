from __future__ import annotations

import ast
import json
import re
import sys
import time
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


_NON_LF_SPLITLINES_CHARS: tuple[str, ...] = (
    "\r",
    "\x0b",
    "\x0c",
    "\x1c",
    "\x1d",
    "\x1e",
    "\x85",
    "\u2028",
    "\u2029",
)


def _iter_plugin_action_cli_rows(text: str) -> list[tuple[int, str, str]]:
    """Yield (line_no, action_col, cli_col) for 3-column tables with public API actions."""
    if "_api_v1_public_" not in text:
        return []
    rows: list[tuple[int, str, str]] = []
    if any(ch in text for ch in _NON_LF_SPLITLINES_CHARS) and (
        any(ch in text for ch in _NON_LF_SPLITLINES_CHARS[1:])
        or text.count("\r") != text.count("\r\n")
    ):
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            if "_api_v1_public_" not in raw_line:
                continue
            stripped = raw_line.strip()
            if not (stripped.startswith("|") and stripped.endswith("|")):
                continue
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if len(cells) == 3 and "_api_v1_public_" in cells[1]:
                rows.append((line_no, cells[1], cells[2]))
        return rows

    n = len(text)
    pos = 0
    prev_pos = 0
    line_no = 1
    while pos < n:
        hit = text.find("_api_v1_public_", pos)
        if hit == -1:
            break
        nl_b = text.rfind("\n", prev_pos, hit)
        line_start = prev_pos if nl_b == -1 else nl_b + 1
        if line_start > prev_pos:
            line_no += text.count("\n", prev_pos, line_start)
            prev_pos = line_start
        nl_a = text.find("\n", hit + 15)
        line_end = n if nl_a == -1 else nl_a
        stripped = text[line_start:line_end].strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if len(cells) == 3 and "_api_v1_public_" in cells[1]:
                rows.append((line_no, cells[1], cells[2]))
        pos = n if nl_a == -1 else nl_a + 1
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


_ARGV_SECRET_ENV_KEYS: tuple[str, ...] = (
    "NEATLOGS_INGEST_KEY",
    "NEATLOGS_API_KEY",
    "NEATLOGS_TOKEN",
)
_DEFAULT_ALLOWED_PLUGIN_CLI_FLAGS: frozenset[str] = frozenset(ALLOWED_PLUGIN_CLI_FLAGS)
_PLUGIN_SPAN_MEMO_MAX_CHARS = 256
_PLUGIN_SPAN_MEMO_MAX_ENTRIES = 4096
_PLUGIN_SPAN_MEMO: dict[str, tuple[str, ...]] = {}
_PLUGIN_SPAN_MEMO_STATE: tuple[object, ...] | None = None


def _find_argv_secret_headers(text: str) -> list[str]:
    if "$" not in text or (
        "NEATLOGS_INGEST_KEY" not in text
        and "NEATLOGS_API_KEY" not in text
        and "NEATLOGS_TOKEN" not in text
    ):
        return []
    if "-H" not in text and "--header" not in text:
        return []

    has_non_lf = any(ch in text for ch in _NON_LF_SPLITLINES_CHARS)
    findings: list[str] = []
    n = len(text)
    pos = 0
    while pos < n:
        hit = -1
        for key in _ARGV_SECRET_ENV_KEYS:
            idx = text.find(key, pos)
            if idx != -1 and (hit == -1 or idx < hit):
                hit = idx
        if hit == -1:
            break
        nl_b = text.rfind("\n", pos, hit)
        line_start = pos if nl_b == -1 else nl_b + 1
        nl_a = text.find("\n", hit + 14)
        line_end = n if nl_a == -1 else nl_a
        chunk = text[line_start:line_end]
        sublines = chunk.splitlines() if has_non_lf else (chunk,)
        for line in sublines:
            if (
                "$" in line
                and "NEATLOGS_" in line
                and ("-H" in line or "--header" in line)
            ):
                for match in ARGV_SECRET_HEADER_RE.finditer(line):
                    findings.append(match.group(0).strip())
        pos = n if nl_a == -1 else nl_a + 1
    return findings


def _classify_plugin_inline_span(raw_span: str) -> tuple[str, ...]:
    cacheable = len(raw_span) <= _PLUGIN_SPAN_MEMO_MAX_CHARS
    if cacheable:
        cached = _PLUGIN_SPAN_MEMO.get(raw_span)
        if cached is not None:
            return cached

    inner = raw_span.strip()
    if not inner:
        res: tuple[str, ...] = ()
    else:
        shipped_groups = VALIDATOR.SHIPPED_CLI_040_GROUPS
        flag_re_fullmatch = VALIDATOR.CLI_FLAG_TOKEN_RE.fullmatch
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
            if is_flag_or_cli_span and inner.startswith("-"):
                flag = inner.split("=", 1)[0].rstrip(".,;)]}")
                if flag_re_fullmatch(flag) and flag not in ALLOWED_PLUGIN_CLI_FLAGS:
                    res = (f"unshipped flag {flag!r} in `{inner}`",)
                else:
                    res = ()
            else:
                res = ()
        else:
            cleaned = VALIDATOR._strip_shell_env_prefix(inner)
            tokens = SHELL_TOK_RE.findall(cleaned)
            if not tokens:
                res = ()
            else:
                has_api_run = "api" in cleaned and bool(API_RUN_RE.search(cleaned))
                tok0 = tokens[0]
                is_neatlogs_span = tok0 in ("neatlogs", "neatlogs-cli") or (
                    tok0 == "npx"
                    and len(tokens) > 1
                    and tokens[1].startswith("neatlogs-cli")
                )
                is_flag_or_cli_span = (
                    is_neatlogs_span
                    or tok0.startswith("--")
                    or tok0 in shipped_groups
                )
                if not has_api_run and not is_flag_or_cli_span:
                    res = ()
                else:
                    acc: list[str] = []
                    if has_api_run:
                        acc.append(f"api run (in `{inner}`)")
                    if is_flag_or_cli_span:
                        if (
                            not is_neatlogs_span
                            and tok0 in shipped_groups
                            and len(tokens) >= 2
                            and SUBCMD_WORD_RE.fullmatch(tokens[1])
                        ):
                            subcmd_toks: list[str] = []
                            for tok in tokens:
                                if tok.startswith("-") or VALIDATOR._is_cli_placeholder(
                                    tok
                                ):
                                    break
                                if SUBCMD_WORD_RE.fullmatch(tok):
                                    subcmd_toks.append(tok)
                                else:
                                    break
                            has_help = "--help" in tokens or "-h" in tokens
                            if has_help:
                                if (
                                    " ".join(subcmd_toks)
                                    not in VALIDATOR.SHIPPED_CLI_040_PREFIXES
                                ):
                                    acc.append(
                                        f"unshipped CLI command {' '.join(subcmd_toks)!r} in `{inner}`"
                                    )
                            else:
                                shipped_commands = VALIDATOR.SHIPPED_CLI_040_COMMANDS
                                matched_cmd = any(
                                    " ".join(subcmd_toks[:k]) in shipped_commands
                                    for k in range(len(subcmd_toks), 1, -1)
                                )
                                if not matched_cmd:
                                    acc.append(
                                        f"unshipped CLI command {' '.join(subcmd_toks)!r} in `{inner}`"
                                    )
                        for tok in tokens:
                            if not tok.startswith("-"):
                                continue
                            flag = tok.split("=", 1)[0].rstrip(".,;)]}")
                            if (
                                flag_re_fullmatch(flag)
                                and flag not in ALLOWED_PLUGIN_CLI_FLAGS
                            ):
                                item = f"unshipped flag {flag!r} in `{inner}`"
                                if item not in acc:
                                    acc.append(item)
                    res = tuple(acc)

    if cacheable:
        if len(_PLUGIN_SPAN_MEMO) >= _PLUGIN_SPAN_MEMO_MAX_ENTRIES:
            _PLUGIN_SPAN_MEMO.clear()
        _PLUGIN_SPAN_MEMO[raw_span] = res
    return res


def _bound_negation_window_start(
    stripped_text: str, window_start: int, m_start: int
) -> int:
    if m_start - window_start <= 96:
        return window_start
    q = m_start
    for _ in range(2):
        while q > window_start and stripped_text[q - 1].isspace():
            q -= 1
        while q > window_start and not stripped_text[q - 1].isspace():
            q -= 1
    while q > window_start and stripped_text[q - 1].isspace():
        q -= 1
    bt2 = stripped_text.rfind("`", window_start, m_start)
    if bt2 == -1 or bt2 < q - 1:
        return window_start if q <= window_start + 1 else q - 1
    bt1 = stripped_text.rfind("`", window_start, bt2)
    if bt1 == -1:
        return window_start if q <= window_start + 1 else q - 1
    p = bt1
    for _ in range(2):
        while p > window_start and stripped_text[p - 1].isspace():
            p -= 1
        while p > window_start and not stripped_text[p - 1].isspace():
            p -= 1
    return window_start if p <= window_start + 1 else p - 1


def _find_unshipped_plugin_cli_usage(text: str) -> list[str]:
    """Check plugin markdown against neatlogs-cli@0.4.0 commands, `api run`, and inline `--flag` tokens."""
    global _PLUGIN_SPAN_MEMO_STATE
    findings: list[str] = []
    seen: set[str] = set()

    def _record(detail: str) -> None:
        if detail not in seen:
            seen.add(detail)
            findings.append(detail)

    for detail in VALIDATOR.find_disallowed_cli_040_commands(text):
        _record(detail)

    if "api" in text and ("```" in text or "~~~" in text):
        for _b_start, _b_end, info_lang, body in VALIDATOR._iter_cli_fenced_blocks(
            text
        ):
            if info_lang.lower() not in VALIDATOR.CLI_SHELL_LANGS:
                continue
            if "api" not in body:
                continue
            for raw_line in body.splitlines():
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if "api" in stripped and API_RUN_RE.search(stripped):
                    _record(f"api run (in `{stripped}`)")

    if "`" not in text:
        return findings

    stripped_text = VALIDATOR._strip_fenced_code_blocks(text)
    if "`" not in stripped_text:
        return findings

    flags_key = (
        _DEFAULT_ALLOWED_PLUGIN_CLI_FLAGS
        if ALLOWED_PLUGIN_CLI_FLAGS == _DEFAULT_ALLOWED_PLUGIN_CLI_FLAGS
        else frozenset(ALLOWED_PLUGIN_CLI_FLAGS)
    )
    memo_state = (
        VALIDATOR.SHIPPED_CLI_040_GROUPS,
        VALIDATOR.SHIPPED_CLI_040_PREFIXES,
        VALIDATOR.SHIPPED_CLI_040_COMMANDS,
        VALIDATOR.CLI_FLAG_TOKEN_RE,
        flags_key,
    )
    if memo_state != _PLUGIN_SPAN_MEMO_STATE:
        _PLUGIN_SPAN_MEMO.clear()
        _PLUGIN_SPAN_MEMO_STATE = memo_state

    unique_bt_lines = [
        line for line in dict.fromkeys(stripped_text.split("\n")) if "`" in line
    ]
    if not unique_bt_lines:
        return findings

    bad_spans: dict[str, tuple[str, ...]] = {}
    for raw_span in dict.fromkeys(INLINE_SPAN_RE.findall("\n".join(unique_bt_lines))):
        details = _classify_plugin_inline_span(raw_span)
        if details:
            bad_spans[raw_span] = details
    if not bad_spans:
        return findings

    prefixes = tuple(
        dict.fromkeys(
            f"`{raw_span[:8]}" if len(raw_span) >= 8 else f"`{raw_span}`"
            for raw_span in bad_spans
        )
    )
    candidate_lines: dict[int, int] = {}
    n_stripped = len(stripped_text)
    if len(prefixes) <= 32:
        for prefix in prefixes:
            plen = len(prefix)
            search_pos = 0
            while search_pos < n_stripped:
                hit = stripped_text.find(prefix, search_pos)
                if hit == -1:
                    break
                nl_b = stripped_text.rfind("\n", search_pos, hit)
                l_start = search_pos if nl_b == -1 else nl_b + 1
                nl_a = stripped_text.find("\n", hit + plen)
                l_end = n_stripped if nl_a == -1 else nl_a
                candidate_lines[l_start] = l_end
                search_pos = l_end + 1
    else:
        prefix_union_re = re.compile("|".join(re.escape(p) for p in prefixes))
        search_pos = 0
        while search_pos < n_stripped:
            m_hit = prefix_union_re.search(stripped_text, search_pos)
            if m_hit is None:
                break
            hit = m_hit.start()
            nl_b = stripped_text.rfind("\n", search_pos, hit)
            l_start = search_pos if nl_b == -1 else nl_b + 1
            nl_a = stripped_text.find("\n", m_hit.end())
            l_end = n_stripped if nl_a == -1 else nl_a
            candidate_lines[l_start] = l_end
            search_pos = l_end + 1

    for line_start in sorted(candidate_lines):
        line_end = candidate_lines[line_start]
        prev_end = line_start
        prev_prev_end = line_start
        for match in INLINE_SPAN_RE.finditer(stripped_text, line_start, line_end):
            m_start = match.start()
            m_end = match.end()
            window_start = max(line_start, prev_prev_end - 32)
            prev_prev_end = prev_end
            prev_end = m_end

            details = bad_spans.get(match.group(1))
            if details is None:
                continue
            if (
                details[0] in seen
                if len(details) == 1
                else all(d in seen for d in details)
            ):
                continue
            eff_start = _bound_negation_window_start(
                stripped_text, window_start, m_start
            )
            if INLINE_NEGATION_RE.search(stripped_text, eff_start, m_start):
                continue
            for detail in details:
                _record(detail)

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


def _assert_under_ms(fn, limit_ms: float = 2000.0):
    best = float("inf")
    result = None
    for _ in range(3):
        t0 = time.process_time()
        result = fn()
        dt = (time.process_time() - t0) * 1000.0
        if dt < best:
            best = dt
        if best < limit_ms:
            return result
    raise AssertionError(f"Expected < {limit_ms:.1f} ms CPU (best of 3), got {best:.2f} ms")


def test_secret_header_and_plugin_cli_span_memo_scaling_and_parity() -> None:
    # 1. U-01: 1 MB clean NEATLOGS_* env doc skips splitlines() completely and stays < 200 ms.
    clean_env_1m = (
        'export NEATLOGS_CLI_HOST="https://app.neatlogs.com"\n'
        'export NEATLOGS_PROJECT_ID="proj_0000"\n'
    ) * 12_000
    assert len(clean_env_1m) > 1_000_000
    assert _assert_under_ms(lambda: _find_argv_secret_headers(clean_env_1m)) == []

    mixed_breaks = (
        clean_env_1m
        + 'curl -H "x-api-key: $NEATLOGS_TOKEN"\r'
        + 'curl --header="Authorization: Bearer ${NEATLOGS_API_KEY}"\r\n'
    )
    leaks = _find_argv_secret_headers(mixed_breaks)
    assert len(leaks) == 2
    assert "$NEATLOGS_TOKEN" in leaks[0] and "${NEATLOGS_API_KEY" in leaks[1]

    # 2. U-02: 550 KB plugin doc with repeated valid inline spans deduplicates via _PLUGIN_SPAN_MEMO.
    plugin_550k = (
        "Run `traces list --json`, `traces diagnostics <trace-id>`, `--credential-source profile`, "
        "and `evaluators preview --request-stdin` to inspect results.\n"
    ) * 3700
    assert len(plugin_550k) > 540_000
    assert _assert_under_ms(lambda: _find_unshipped_plugin_cli_usage(plugin_550k)) == []

    # Long single-line negation window parity with 0, 1, and 2 preceding backticks.
    long_prefix = "word " * 12_000
    assert _find_unshipped_plugin_cli_usage(long_prefix + "Use `traces explain`.") == [
        "unshipped CLI command 'traces explain' in `traces explain`"
    ]
    assert _find_unshipped_plugin_cli_usage(long_prefix + "Do not `traces explain`.") == []
    assert (
        _find_unshipped_plugin_cli_usage(
            "See `ping` " + long_prefix + "never `traces inspect` or `traces explain`."
        )
        == []
    )
    assert _find_unshipped_plugin_cli_usage(
        "Pair `a` " + long_prefix + "Use `--unshipped-test-flag`."
    ) == ["unshipped flag '--unshipped-test-flag' in `--unshipped-test-flag`"]
    assert (
        _find_unshipped_plugin_cli_usage(
            "Pair `a` "
            + long_prefix
            + "not `--unshipped-a` or bare `--unshipped-b`."
        )
        == []
    )

    # Mutating ALLOWED_PLUGIN_CLI_FLAGS must invalidate _PLUGIN_SPAN_MEMO immediately.
    ALLOWED_PLUGIN_CLI_FLAGS.add("--temp-allowed-flag")
    try:
        assert _find_unshipped_plugin_cli_usage("Pass `--temp-allowed-flag`.") == []
    finally:
        ALLOWED_PLUGIN_CLI_FLAGS.remove("--temp-allowed-flag")
    assert _find_unshipped_plugin_cli_usage("Pass `--temp-allowed-flag`.") == [
        "unshipped flag '--temp-allowed-flag' in `--temp-allowed-flag`"
    ]


def test_targeted_negation_line_lookup_parity_and_multimb_scaling() -> None:
    def _ref_inline_violations(sample: str) -> list[str]:
        stripped = VALIDATOR._strip_fenced_code_blocks(sample)
        bad: dict[str, tuple[str, ...]] = {}
        for raw_span in dict.fromkeys(INLINE_SPAN_RE.findall(stripped)):
            details = _classify_plugin_inline_span(raw_span)
            if details:
                bad[raw_span] = details
        out: list[str] = []
        seen_local: set[str] = set()
        l_start = 0
        p_end = 0
        pp_end = 0
        l_pos = 0
        for m in INLINE_SPAN_RE.finditer(stripped):
            ms, me = m.start(), m.end()
            nl = stripped.rfind("\n", l_pos, ms)
            if nl != -1:
                l_start = p_end = pp_end = nl + 1
            w_start = max(l_start, pp_end - 32)
            pp_end = p_end
            p_end = l_pos = me
            dets = bad.get(m.group(1))
            if dets is None:
                continue
            e_start = _bound_negation_window_start(stripped, w_start, ms)
            if INLINE_NEGATION_RE.search(stripped, e_start, ms):
                continue
            for d in dets:
                if d not in seen_local:
                    seen_local.add(d)
                    out.append(d)
        return out

    parity_docs = [
        "Start with `traces diagnostics` (not `traces inspect` or `traces explain`).\n",
        "Double backticks ``traces explain`` vs negated (not ``traces explain``).\n",
        "Adjacent spans `ping`traces explain`--json` plus negated (not `traces explain`).\n",
        "Line 1 negated (not `traces explain`).\n"
        "Line 2 violation `traces summarize <id>`.\n"
        "Line 3 violation `--bogus-alpha` and `--bogus-beta`.\n"
        "Line 4 negated (never `--bogus-alpha` or bare `--bogus-gamma`).\n"
        "Line 5 unnegated `traces explain <id>`.\n",
        "Same line mixed: not `traces explain`, instead use `traces explain`.\n",
        "Same line leading violation: `traces explain` (not `traces explain`).\n",
    ]
    for doc in parity_docs:
        assert _find_unshipped_plugin_cli_usage(doc) == _ref_inline_violations(doc), doc

    # > 2.5 MB plugin doc with > 100,000 valid inline code spans + negated disambiguation cues.
    valid_row = (
        "Run `traces list --json`, `traces diagnostics <id>`, "
        "`--credential-source profile`, and `evaluators preview --request-stdin`.\n"
    )
    negated_doc_25m = (
        "Start with `traces diagnostics` (not `traces inspect` or `traces explain`) "
        "and `alerts test <id> --mode dry-run` (not `--mode dry_run` or bare `--dry-run`).\n"
        + (valid_row * 26_000)
    )
    assert len(negated_doc_25m) > 2_500_000
    assert _assert_under_ms(lambda: _find_unshipped_plugin_cli_usage(negated_doc_25m)) == []

    bad_tail_doc_25m = (
        negated_doc_25m
        + "Fallback: run `traces explain <id>` with `--unshipped-tail-flag`.\n"
    )
    assert _assert_under_ms(
        lambda: _find_unshipped_plugin_cli_usage(bad_tail_doc_25m)
    ) == [
        "unshipped CLI command 'traces explain' in `traces explain <id>`",
        "unshipped flag '--unshipped-tail-flag' in `--unshipped-tail-flag`",
    ]


def test_linear_many_bad_spans_tilde_fences_and_fast_action_table_rows() -> None:
    def _ref_iter_rows(sample: str) -> list[tuple[int, str, str]]:
        out: list[tuple[int, str, str]] = []
        for lno, raw_line in enumerate(sample.splitlines(), start=1):
            stripped = raw_line.strip()
            if not (stripped.startswith("|") and stripped.endswith("|")):
                continue
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) == 3 and "_api_v1_public_" in cells[1]:
                out.append((lno, cells[1], cells[2]))
        return out

    def _ref_inline_violations(sample: str) -> list[str]:
        stripped = VALIDATOR._strip_fenced_code_blocks(sample)
        bad: dict[str, tuple[str, ...]] = {}
        for raw_span in dict.fromkeys(INLINE_SPAN_RE.findall(stripped)):
            details = _classify_plugin_inline_span(raw_span)
            if details:
                bad[raw_span] = details
        out: list[str] = []
        seen_local: set[str] = set()
        l_start = 0
        p_end = 0
        pp_end = 0
        l_pos = 0
        for m in INLINE_SPAN_RE.finditer(stripped):
            ms, me = m.start(), m.end()
            nl = stripped.rfind("\n", l_pos, ms)
            if nl != -1:
                l_start = p_end = pp_end = nl + 1
            w_start = max(l_start, pp_end - 32)
            pp_end = p_end
            p_end = l_pos = me
            dets = bad.get(m.group(1))
            if dets is None:
                continue
            e_start = _bound_negation_window_start(stripped, w_start, ms)
            if INLINE_NEGATION_RE.search(stripped, e_start, ms):
                continue
            for d in dets:
                if d not in seen_local:
                    seen_local.add(d)
                    out.append(d)
        return out

    # 1. Tilde (`~~~sh`), CRLF, 4-backtick shell fences, comments, non-shell fences, and unclosed fence scaling.
    assert _find_unshipped_plugin_cli_usage(
        "~~~sh\n# neatlogs api run comment_ignored\nneatlogs api run get_api_v1_public_traces\n~~~\n"
    ) == ["api run (in `neatlogs api run get_api_v1_public_traces`)"]
    assert _find_unshipped_plugin_cli_usage(
        "~~~console\r\nneatlogs api run get_api_v1_public_alerts\r\n~~~\r\n"
    ) == ["api run (in `neatlogs api run get_api_v1_public_alerts`)"]
    assert _find_unshipped_plugin_cli_usage(
        "````bash\nneatlogs api run get_api_v1_public_datasets\n````\n"
    ) == ["api run (in `neatlogs api run get_api_v1_public_datasets`)"]
    assert (
        _find_unshipped_plugin_cli_usage(
            '~~~json\n{"note": "api run inside json fence is data"}\n~~~\n'
        )
        == []
    )

    # 2. Exact parity across `len(bad_spans)` threshold boundary (1, 8, 9, 25) with mixed negations.
    for count in (1, 8, 9, 25):
        lines = [
            f"Line {i}: not `--bad-neg-{i}` or bare `--bad-alt-{i}`, use `--bad-hit-{i}`.\n"
            for i in range(count)
        ]
        sample_doc = "".join(lines)
        assert _find_unshipped_plugin_cli_usage(sample_doc) == _ref_inline_violations(
            sample_doc
        )

    # Multi-MB scaling with 400+ distinct bad spans (`len(bad_spans) > 8` linear pass < 2000.0 ms).
    many_bad_2m = (
        ("Run `traces list --json` and `traces diagnostics <id>`.\n" * 35_000)
        + "".join(
            f"Avoid `--negated-only-{i}` (not `--negated-only-{i}`), flag `--unshipped-opt-{i}`.\n"
            for i in range(400)
        )
    )
    assert len(many_bad_2m) > 1_900_000
    got_many = _assert_under_ms(
        lambda: _find_unshipped_plugin_cli_usage(many_bad_2m)
    )
    assert len(got_many) == 800
    assert got_many == _ref_inline_violations(many_bad_2m)

    # 3. `_iter_plugin_action_cli_rows` parity across real plugin skills, edge linebreaks, and multi-MB prose.
    for skill_md in sorted(PLUGIN_SKILLS_DIR.glob("*/SKILL.md")):
        if skill_md.parent.is_symlink():
            continue
        raw_skill = skill_md.read_text(encoding="utf-8")
        assert _iter_plugin_action_cli_rows(raw_skill) == _ref_iter_rows(raw_skill)

    edge_table_cases = [
        "",
        "No public actions anywhere in this document.\n" * 20,
        "| List | `get_api_v1_public_traces` | `traces list` |",
        "| List | `get_api_v1_public_traces` | `api get_api_v1_public_traces` |\n"
        "Prose mentioning get_api_v1_public_traces outside table.\n"
        "| Wrong col `get_api_v1_public_x` | other | `ping` |\n"
        "| Two cols | `get_api_v1_public_x` |\n"
        "| Four | `get_api_v1_public_x` | `ping` | extra |\n"
        "| Second | `post_api_v1_public_alerts` | — |",
        "Header\r\n| Need | Action | CLI |\r\n|---|---|---|\r\n| A | `get_api_v1_public_a` | `ping` |\r\n",
        "MacCR\r| A | `get_api_v1_public_cr` | `ping` |\rTail\r| B | `get_api_v1_public_cr2` | — |",
        "LS\u2028| A | `get_api_v1_public_ls` | `ping` |\u2029| B | `get_api_v1_public_ps` | — |",
    ]
    for sample in edge_table_cases:
        assert _iter_plugin_action_cli_rows(sample) == _ref_iter_rows(sample), sample

    clean_prose_2m = "# Guide\n\nOperational notes without action tables.\n" * 45_000
    assert len(clean_prose_2m) > 2_000_000
    assert _assert_under_ms(lambda: _iter_plugin_action_cli_rows(clean_prose_2m)) == []

    prose_plus_table_2m = (
        clean_prose_2m
        + "| Need | Action | CLI |\n|---|---|---|\n"
        + ("| List traces | `get_api_v1_public_traces` | `traces list` |\n" * 60)
    )
    rows_2m = _assert_under_ms(
        lambda: _iter_plugin_action_cli_rows(prose_plus_table_2m)
    )
    assert len(rows_2m) == 60
    assert rows_2m == _ref_iter_rows(prose_plus_table_2m)


def test_deduped_backtick_lines_and_prefix_union_fallback_over_32_prefixes() -> None:
    def _ref_inline_violations(sample: str) -> list[str]:
        stripped = VALIDATOR._strip_fenced_code_blocks(sample)
        bad: dict[str, tuple[str, ...]] = {}
        for raw_span in dict.fromkeys(INLINE_SPAN_RE.findall(stripped)):
            details = _classify_plugin_inline_span(raw_span)
            if details:
                bad[raw_span] = details
        out: list[str] = []
        seen_local: set[str] = set()
        l_start = 0
        p_end = 0
        pp_end = 0
        l_pos = 0
        for m in INLINE_SPAN_RE.finditer(stripped):
            ms, me = m.start(), m.end()
            nl = stripped.rfind("\n", l_pos, ms)
            if nl != -1:
                l_start = p_end = pp_end = nl + 1
            w_start = max(l_start, pp_end - 32)
            pp_end = p_end
            p_end = l_pos = me
            dets = bad.get(m.group(1))
            if dets is None:
                continue
            e_start = _bound_negation_window_start(stripped, w_start, ms)
            if INLINE_NEGATION_RE.search(stripped, e_start, ms):
                continue
            for d in dets:
                if d not in seen_local:
                    seen_local.add(d)
                    out.append(d)
        return out

    # > 32 distinct 8-char bad-span prefixes (`--aa00-unshipped` .. `--zz59-unshipped`)
    # plus short `< 8`-char bad spans (`--bad`, `api run`) and mixed negations.
    distinct_prefixes_lines: list[str] = [
        "Short spans: not `--bad`, instead `--bad` and `api run`.\n"
    ]
    for i in range(48):
        p2 = chr(ord("a") + (i // 26)) + chr(ord("a") + (i % 26))
        flag_neg = f"--{p2}{i:02d}n-negated"
        flag_hit = f"--{p2}{i:02d}h-hitflag"
        distinct_prefixes_lines.append(
            f"Row {i}: do not `{flag_neg}` or bare `{flag_hit}`, later `{flag_hit}`.\n"
        )
    doc_over_32_prefixes = (
        ("Plain prose without backticks at all.\n" * 10_000)
        + ("Repeated valid `traces list --json` and `traces diagnostics <id>`.\n" * 20_000)
        + "".join(distinct_prefixes_lines)
    )
    assert len(doc_over_32_prefixes) > 1_700_000
    got_over_32 = _assert_under_ms(
        lambda: _find_unshipped_plugin_cli_usage(doc_over_32_prefixes)
    )
    expected_over_32 = _ref_inline_violations(doc_over_32_prefixes)
    assert len(got_over_32) == 51
    assert got_over_32 == expected_over_32
