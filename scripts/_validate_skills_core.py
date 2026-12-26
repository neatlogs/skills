#!/usr/bin/env python3
"""Validate public skill packages without executing skill content.

The release workflow packages every ``skills/*/SKILL.md`` directory. This
validator makes that implicit contract a PR gate: package identity, local links,
plugin metadata, and archive boundaries must be correct before publication.
"""

from __future__ import annotations

import collections
import functools
import gc
import hashlib
import json
import math
import os
import re
import sys
import types
import weakref
from collections import OrderedDict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"


_MD_INLINE_SCAN_TOKEN_RE = re.compile(r"\\[\s\S]|\[+|\]|\r?\n[ \t]*\r?\n")


def _compute_run_paren_matches(
    text: str, start: int, n: int
) -> tuple[int, dict[int, int]]:
    """Map balanced `(` -> `)` across one contiguous non-whitespace run `[start .. run_end)`."""
    stack: list[int] = []
    matches: dict[int, int] = {}
    i = start
    while i < n:
        ch = text[i]
        if ch <= " " or ch == "\x7f":
            break
        if ch == "\\" and i + 1 < n and text[i + 1] > " ":
            i += 2
            continue
        if ch == "(":
            stack.append(i)
        elif ch == ")" and stack:
            matches[stack.pop()] = i
        i += 1
    # Every unpopped `(` below the top of `stack` has at least one unclosed `(` after it
    # before `run_end`, so it provably cannot close before whitespace/EOF.
    if i == n:
        for dead_idx in stack:
            matches[dead_idx] = -1
    elif len(stack) > 1:
        for dead_idx in stack[:-1]:
            matches[dead_idx] = -1
    return i, matches


def _skip_optional_link_ws(text: str, pos: int, n: int) -> int:
    seen_nl = False
    while pos < n:
        ch = text[pos]
        if ch == " " or ch == "\t":
            pos += 1
        elif not seen_nl and ch == "\n":
            seen_nl = True
            pos += 1
        elif not seen_nl and ch == "\r":
            seen_nl = True
            pos += 2 if (pos + 1 < n and text[pos + 1] == "\n") else 1
        else:
            break
    return pos


def _parse_inline_link_target(
    text: str,
    open_paren_idx: int,
    n: int,
    state: list[object],
) -> tuple[str, int] | None:
    pos = _skip_optional_link_ws(text, open_paren_idx + 1, n)
    if pos >= n or text[pos] == ")":
        return None

    ch0 = text[pos]
    if ch0 == "<":
        i = pos + 1
        while i < n:
            c = text[i]
            if c == "\\" and i + 1 < n and text[i + 1] not in ("\r", "\n"):
                i += 2
                continue
            if c == ">":
                dest = text[pos + 1 : i]
                after_dest = i + 1
                break
            if c == "<" or c == "\r" or c == "\n":
                return None
            i += 1
        else:
            return None
    else:
        paren_run_end: int = state[0]  # type: ignore[assignment]
        paren_matches: dict[int, int] = state[1]  # type: ignore[assignment]
        if open_paren_idx < paren_run_end and pos == open_paren_idx + 1:
            cached_close = paren_matches.get(open_paren_idx)
            if cached_close is not None:
                if cached_close < 0 or cached_close == pos:
                    return None
                return (text[pos:cached_close], cached_close)
            dest = text[pos:paren_run_end]
            after_dest = paren_run_end
        else:
            i = pos
            depth = 0
            saw_nested_open = False
            while i < n:
                c = text[i]
                if c <= " " or c == "\x7f":
                    break
                if c == "\\" and i + 1 < n and text[i + 1] > " ":
                    i += 2
                    continue
                if c == "(":
                    saw_nested_open = True
                    depth += 1
                elif c == ")":
                    if depth == 0:
                        if i == pos:
                            return None
                        return (text[pos:i], i)
                    depth -= 1
                i += 1

            if depth != 0:
                if saw_nested_open and pos == open_paren_idx + 1 and i > paren_run_end:
                    run_end, matches = _compute_run_paren_matches(
                        text, open_paren_idx, n
                    )
                    state[0] = run_end
                    state[1] = matches
                    cached_close = matches.get(open_paren_idx)
                    if cached_close is not None:
                        if cached_close < 0 or cached_close == pos:
                            return None
                        return (text[pos:cached_close], cached_close)
                    dest = text[pos:run_end]
                    after_dest = run_end
                else:
                    return None
            else:
                if i == pos:
                    return None
                dest = text[pos:i]
                after_dest = i

    if after_dest < n and text[after_dest] == ")":
        return (dest, after_dest)
    if after_dest >= n or text[after_dest] not in (" ", "\t", "\r", "\n"):
        return None
    ws_after = _skip_optional_link_ws(text, after_dest, n)
    if ws_after >= n:
        return None
    if text[ws_after] == ")":
        return (dest, ws_after)

    q = text[ws_after]
    if q not in ('"', "'", "("):
        return None
    close_q = ")" if q == "(" else q
    dead_title_ends: dict[str, int] = state[2]  # type: ignore[assignment]
    if ws_after < dead_title_ends.get(q, -1):
        return None

    ti = ws_after + 1
    at_line_start_ws = False
    while ti < n:
        tc = text[ti]
        if tc == "\\" and ti + 1 < n:
            at_line_start_ws = False
            ti += 2
            continue
        if tc == close_q:
            end_ws = _skip_optional_link_ws(text, ti + 1, n)
            if end_ws < n and text[end_ws] == ")":
                return (dest, end_ws)
            return None
        if q == "(" and tc == "(":
            return None
        if tc == "\n":
            if at_line_start_ws:
                dead_title_ends[q] = ti
                return None
            at_line_start_ws = True
            ti += 1
            continue
        if tc == "\r":
            if at_line_start_ws:
                dead_title_ends[q] = ti
                return None
            at_line_start_ws = True
            ti += 2 if (ti + 1 < n and text[ti + 1] == "\n") else 1
            continue
        if tc != " " and tc != "\t":
            at_line_start_ws = False
        ti += 1

    dead_title_ends[q] = n
    return None


def _scan_inline_markdown_links(text: str) -> tuple[str, ...]:
    last_anchor = text.rfind("](")
    if last_anchor == -1:
        return ()
    n = len(text)
    results: list[str] = []
    bracket_stack: list[int] = []
    state: list[object] = [0, {}, {}]
    pos = 0
    search_tok = _MD_INLINE_SCAN_TOKEN_RE.search
    while pos <= last_anchor:
        m = search_tok(text, pos)
        if m is None:
            break
        tok = m.group(0)
        t_start = m.start()
        c0 = tok[0]
        if c0 == "[":
            t_end = m.end()
            if t_end - t_start == 1:
                bracket_stack.append(t_start)
            else:
                bracket_stack.extend(range(t_start, t_end))
            pos = t_end
            continue
        if c0 == "]":
            if not bracket_stack:
                pos = t_start + 1
                continue
            open_b = bracket_stack.pop()
            if t_start + 1 < n and text[t_start + 1] == "(":
                parsed = _parse_inline_link_target(text, t_start + 1, n, state)
                if parsed is not None:
                    dest, close_p = parsed
                    if (
                        open_b > 0
                        and text[open_b - 1] == "!"
                        and bracket_stack
                        and close_p + 2 < n
                        and text[close_p + 1] == "]"
                        and text[close_p + 2] == "("
                        and _parse_inline_link_target(text, close_p + 2, n, state)
                        is not None
                    ):
                        pos = close_p + 1
                        continue
                    results.append(dest)
                    bracket_stack.clear()
                    pos = close_p + 1
                    continue
            pos = t_start + 1
            continue
        if c0 == "\\":
            pos = m.end()
            continue
        bracket_stack.clear()
        pos = m.end()
    return tuple(results)


class _MarkdownInlineLinkScanner:
    """CommonMark-accurate O(N) inline link scanner with regex-compatible `.findall`."""

    @staticmethod
    def findall(text: str) -> list[str]:
        return list(_scan_inline_markdown_links(text))

    @staticmethod
    def search(text: str) -> str | None:
        found = _scan_inline_markdown_links(text)
        return found[0] if found else None


MARKDOWN_LINK = _MarkdownInlineLinkScanner()
MARKDOWN_REF_LINK = re.compile(
    r"(?m)^[ \t]{0,3}\[(?!\^)[^\[\]\r\n]+\]:[ \t]*<?([^\s>]+)>?"
)
VALID_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
AWS_ACCESS_KEY = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
CONTRACT_DIR = ROOT / "contracts" / "v2"
DOCTOR_CONTRACT_DIR = ROOT / "contracts" / "doctor" / "v2"
SUPPORT_MANIFEST = ROOT / "contracts" / "launch-support-manifest.json"
PLUGIN_DIR = ROOT / "plugins" / "neatlogs"
PLUGIN_SKILLS_DIR = PLUGIN_DIR / "skills"
PREVIEW_DIR = ROOT / "preview"
SCHEMA_DIR = ROOT / "contracts" / "schemas"

sys.path.insert(0, str(ROOT / "scripts" / "release"))
from versions import (  # noqa: E402
    VERSION_GROUPS,
    _values as _extract_version_values,
    group_versions,
)

_DEFAULT_GROUP_VERSIONS = group_versions

REQUIRED_SHARED_FILES = (
    "phase-0-repo-scan.md",
    "naming-6-level-contract.md",
    "cli-readability-gate.md",
)
SHARED_CONSUMING_SKILLS = (
    "neatlogs-py",
    "neatlogs-py-setup",
    "neatlogs-ts",
    "neatlogs-go",
    "neatlogs-ingest",
    "neatlogs-multi-workflow",
)
MAX_SHARED_BYTES = 4500
MAX_NON_DOCTOR_LINES = 180
MAX_NON_DOCTOR_SKILL_BYTES = 6800
MAX_COMBINED_BYTES = 13000
LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS: dict[str, int] = {
    "neatlogs-local-testing": 18000,
}
LEGACY_NON_DOCTOR_COMBINED_BYTE_CAPS: dict[str, int] = {
    "neatlogs-local-testing": 18000,
}
PREVIEW_NON_DOCTOR_SKILL_BYTE_CAPS: dict[str, int] = {
    "evaluations": 7500,
}
PREVIEW_NON_DOCTOR_COMBINED_BYTE_CAPS: dict[str, int] = {
    "verify": 16000,
}
MAX_DOCTOR_TOTAL_LINES = 260
MAX_DOCTOR_NON_SAFETY_GATE_LINES = 160
FORBIDDEN_SDK_IDENTIFIERS = re.compile(
    r"session_custom_fields|sessionCustomFields|SessionCustomFields"
)
# Exact 497 canonical commands shipped in neatlogs-cli@0.4.0
# (extracted from neatlogs-app@6f95bd771f4:cli/docs/command-reference.md)
# plus the 11 `triage` aliases of `fixes` (cli/src/commands/fixes.ts) = 508.
SHIPPED_CLI_040_CANONICAL_COMMANDS: frozenset[str] = frozenset(
    (
        "account approvals",
        "account home-digest",
        "account notifications",
        "account profile show",
        "account profile update",
        "agent check",
        "agent guide",
        "agent install",
        "agent list",
        "alerts changes",
        "alerts create",
        "alerts delete",
        "alerts disable",
        "alerts enable",
        "alerts fire-evidence",
        "alerts get",
        "alerts history",
        "alerts list",
        "alerts test",
        "alerts update",
        "analytics chart",
        "analytics compare",
        "analytics cost",
        "analytics detections",
        "analytics errors",
        "analytics export",
        "analytics facets",
        "analytics kpis",
        "analytics time",
        "analytics tools",
        "analytics views save",
        "analytics waste",
        "api",
        "api-keys create",
        "api-keys list",
        "api-keys revoke",
        "api-keys rotate",
        "auth login",
        "auth logout",
        "auth status",
        "billing credits",
        "billing plans",
        "billing subscription",
        "classifiers candidates",
        "classifiers create",
        "classifiers datasets build",
        "classifiers datasets list",
        "classifiers delete",
        "classifiers get",
        "classifiers jobs cancel",
        "classifiers jobs get",
        "classifiers labels delete",
        "classifiers labels list",
        "classifiers labels save",
        "classifiers library create",
        "classifiers library delete",
        "classifiers library examples delete",
        "classifiers library examples list",
        "classifiers library examples save",
        "classifiers library get",
        "classifiers library list",
        "classifiers library update",
        "classifiers list",
        "classifiers predict",
        "classifiers publish",
        "classifiers ready",
        "classifiers references",
        "classifiers suggest-labels",
        "classifiers synthetic",
        "classifiers training list",
        "classifiers training start",
        "classifiers unpublish",
        "classifiers update",
        "coding-tools connect",
        "coding-tools disable",
        "coding-tools disconnect",
        "coding-tools enable",
        "coding-tools list",
        "coding-tools status",
        "coding-tools update",
        "comments create",
        "comments delete",
        "comments get",
        "comments list",
        "comments resolve",
        "comments start-thread",
        "comments update",
        "completion",
        "credential-migrations cancel",
        "credential-migrations create",
        "credential-migrations cutover",
        "credential-migrations get",
        "credential-migrations legacy-compatibility",
        "credential-migrations replacement",
        "credential-migrations revoke-source",
        "credentials emergency-revoke",
        "datasets add-traces",
        "datasets captures abort",
        "datasets captures complete",
        "datasets captures get",
        "datasets captures list",
        "datasets captures start",
        "datasets case",
        "datasets cases",
        "datasets create",
        "datasets from-traces",
        "datasets get",
        "datasets list",
        "datasets publish-edits",
        "datasets retry-capture",
        "detections activity",
        "detections author",
        "detections authoring commit",
        "detections authoring context",
        "detections authoring conversations cancel",
        "detections authoring conversations show",
        "detections authoring conversations start",
        "detections authoring conversations turn",
        "detections authoring helper",
        "detections authoring prepare",
        "detections authoring retest",
        "detections authoring revise",
        "detections authoring show",
        "detections backfill",
        "detections backfills cancel",
        "detections backfills get",
        "detections classifiers catalog",
        "detections code repair",
        "detections code validate",
        "detections compare",
        "detections create",
        "detections delete",
        "detections disable",
        "detections draft",
        "detections duplicate",
        "detections enable",
        "detections generate",
        "detections get",
        "detections history",
        "detections hits",
        "detections list",
        "detections pause",
        "detections pending-suggestions accept",
        "detections pending-suggestions dismiss",
        "detections pending-suggestions generate",
        "detections pending-suggestions list",
        "detections preview",
        "detections results",
        "detections suggestion-accept",
        "detections suggestion-dismiss",
        "detections suggestions-list",
        "detections suggestions-run",
        "detections suggestions-run-cancel",
        "detections suggestions-run-status",
        "detections trace",
        "detections trace-rules validate",
        "detections trends",
        "detections trends-batch",
        "detections update",
        "evals activate",
        "evals add-ai",
        "evals add-guests",
        "evals add-members",
        "evals ai-insights",
        "evals ai-metrics",
        "evals archive",
        "evals assignments list",
        "evals assistant chat",
        "evals assistant decide",
        "evals assistant delete-session",
        "evals assistant messages",
        "evals assistant preview",
        "evals assistant sessions",
        "evals batches close",
        "evals batches cube",
        "evals batches dispatch",
        "evals batches export-report",
        "evals batches generate-report",
        "evals batches get",
        "evals batches list",
        "evals batches remind",
        "evals batches report",
        "evals batches report-status",
        "evals batches set-deadline",
        "evals batches summary",
        "evals cancel",
        "evals close",
        "evals cohort add",
        "evals cohort preview",
        "evals cohort remove",
        "evals cohorts",
        "evals compare",
        "evals create",
        "evals discard",
        "evals dispatch-ai",
        "evals export",
        "evals exports cancel",
        "evals exports create",
        "evals exports download",
        "evals exports resume",
        "evals exports status",
        "evals form example",
        "evals form generate",
        "evals form get",
        "evals form management",
        "evals form set",
        "evals gates",
        "evals generate-metadata",
        "evals get",
        "evals guest-invitations",
        "evals items get",
        "evals items list",
        "evals launch",
        "evals list",
        "evals progress",
        "evals regrade",
        "evals remove-reviewer",
        "evals response",
        "evals response-insight",
        "evals responses",
        "evals review draft",
        "evals review edit",
        "evals review get",
        "evals review submit",
        "evals reviewers",
        "evals run",
        "evals run-diagnostics",
        "evals run-trace",
        "evals schedules get",
        "evals schedules list",
        "evals schedules update",
        "evals stats",
        "evals status",
        "evals tag",
        "evals templates create",
        "evals templates delete",
        "evals templates get",
        "evals templates list",
        "evals templates update",
        "evals update",
        "evaluators archive",
        "evaluators create",
        "evaluators duplicate",
        "evaluators get",
        "evaluators list",
        "evaluators playground",
        "evaluators preview",
        "evaluators restore",
        "evaluators run",
        "evaluators run-cancel",
        "evaluators run-status",
        "evaluators runs",
        "evaluators set-skills",
        "evaluators skills",
        "evaluators update",
        "evaluators validate-code",
        "experiments checks",
        "experiments create",
        "experiments get",
        "experiments list",
        "experiments record",
        "experiments round",
        "experiments status",
        "feedback bulk",
        "feedback create",
        "feedback delete",
        "feedback get",
        "feedback list",
        "feedback span",
        "feedback span-delete",
        "feedback span-set",
        "feedback spans",
        "feedback update",
        "filters create",
        "filters delete",
        "filters get",
        "filters list",
        "filters update",
        "findings create",
        "fixes accept",
        "fixes dismiss",
        "fixes get",
        "fixes investigation",
        "fixes list",
        "fixes restore-version",
        "fixes set-status",
        "fixes steps",
        "fixes update",
        "fixes version",
        "fixes versions",
        "groups create",
        "groups delete",
        "groups get",
        "groups list",
        "groups update",
        "guest context",
        "guest submit",
        "guest-links bulk-mint",
        "guest-links bulk-revoke",
        "guest-links deliver",
        "guest-links export",
        "guest-links get",
        "guest-links list",
        "guest-links mint",
        "guest-links revoke",
        "guest-links rotate",
        "imports connections create",
        "imports connections delete",
        "imports connections get",
        "imports connections list",
        "imports connections source-projects",
        "imports connections update",
        "imports connections verify",
        "imports jobs cancel",
        "imports jobs get",
        "imports jobs list",
        "imports jobs pause",
        "imports jobs reprocess",
        "imports jobs resume",
        "imports jobs start",
        "incidents answer",
        "incidents category",
        "incidents comments",
        "incidents evidence",
        "incidents get",
        "incidents investigate",
        "incidents investigations",
        "incidents issue-occurrences",
        "incidents list",
        "incidents owner",
        "incidents publish",
        "incidents publish-review",
        "incidents status",
        "ingest-credentials create",
        "ingest-credentials list",
        "ingest-credentials revoke",
        "ingest-credentials rotate",
        "integrations connect",
        "integrations disconnect",
        "integrations issue-create",
        "integrations issue-labels",
        "integrations issue-members",
        "integrations issue-status",
        "integrations issue-targets",
        "integrations list",
        "integrations oauth-start",
        "integrations oauth-status",
        "integrations providers",
        "integrations test",
        "integrations update",
        "local connect",
        "mcp connect",
        "mcp disable",
        "mcp disconnect",
        "mcp enable",
        "mcp list",
        "mcp login",
        "mcp logout",
        "mcp proxy",
        "mcp reveal",
        "mcp status",
        "mcp update",
        "notifications preferences show",
        "notifications preferences update",
        "orgs audit export",
        "orgs audit list",
        "orgs get",
        "orgs invitations accept",
        "orgs invitations invite",
        "orgs invitations list",
        "orgs invitations resend",
        "orgs invitations revoke",
        "orgs list",
        "orgs members get",
        "orgs members list",
        "orgs members remove",
        "orgs members update-role",
        "orgs roles list",
        "ping",
        "product-feedback disable",
        "product-feedback preferences",
        "product-feedback set-preferences",
        "product-feedback submit",
        "profile delete",
        "profile list",
        "profile set",
        "profile show",
        "profile use",
        "projects access grant",
        "projects access revoke",
        "projects archive",
        "projects context",
        "projects create",
        "projects current",
        "projects delete",
        "projects deletion preview",
        "projects deletion recover",
        "projects deletion schedule",
        "projects deletion status",
        "projects list",
        "projects set-context",
        "projects unarchive",
        "projects update",
        "prompts bulk-labels",
        "prompts changelog",
        "prompts comment-create",
        "prompts comment-delete",
        "prompts comment-update",
        "prompts comments",
        "prompts compare",
        "prompts create",
        "prompts delete",
        "prompts diff",
        "prompts get",
        "prompts history",
        "prompts label",
        "prompts label-remove",
        "prompts labels",
        "prompts list",
        "prompts tag-add",
        "prompts tag-remove",
        "prompts tags",
        "runs complete",
        "runs get",
        "runs outputs",
        "runs register",
        "sandbox attach",
        "sandbox baseline",
        "sandbox candidate submit",
        "sandbox cases expect",
        "sandbox context",
        "sandbox contract submit",
        "sandbox contract validate",
        "sandbox finalize",
        "sandbox incident",
        "sandbox pr open",
        "sandbox report",
        "sandbox setup",
        "sandbox show",
        "sandbox status",
        "schema list",
        "schema search",
        "schema show",
        "service-accounts audit list",
        "service-accounts bindings add",
        "service-accounts bindings list",
        "service-accounts bindings remove",
        "service-accounts bindings set-role",
        "service-accounts create",
        "service-accounts disable",
        "service-accounts get",
        "service-accounts list",
        "service-accounts tokens list",
        "service-accounts tokens mint",
        "service-accounts tokens revoke",
        "service-accounts tokens rotate",
        "service-accounts update",
        "sessions export",
        "sessions get",
        "sessions list",
        "sharing traces get",
        "skills delete",
        "skills get",
        "skills import",
        "skills import-github",
        "skills list",
        "skills update",
        "traces compare",
        "traces context",
        "traces delete",
        "traces diagnostics",
        "traces evaluations",
        "traces export",
        "traces get",
        "traces list",
        "traces log",
        "traces payload",
        "traces raw-spans",
        "traces search",
        "traces semantic-search",
        "traces spans get",
        "traces spans list",
        "traces update-metadata",
        "usage alerts",
        "usage show",
        "version",
        "webhooks create",
        "webhooks delete",
        "webhooks deliveries",
        "webhooks disable",
        "webhooks enable",
        "webhooks get",
        "webhooks list",
        "webhooks replay",
        "webhooks test",
        "webhooks update",
        "whoami",
    )
)
SHIPPED_CLI_040_ALIASES: frozenset[str] = frozenset(
    (
        "triage accept",
        "triage dismiss",
        "triage get",
        "triage investigation",
        "triage list",
        "triage restore-version",
        "triage set-status",
        "triage steps",
        "triage update",
        "triage version",
        "triage versions",
    )
)
SHIPPED_CLI_040_SUBCOMMAND_FLAGS: frozenset[str] = frozenset(
    (
        "--account",
        "--action",
        "--after",
        "--after-id",
        "--agent",
        "--agent-name",
        "--aim",
        "--alert-rule-id",
        "--all",
        "--allow-file-credentials",
        "--app-version",
        "--approval-fingerprint",
        "--area",
        "--assign-me",
        "--assignment-id",
        "--attempt",
        "--base-version-id",
        "--baseline",
        "--baseline-from",
        "--baseline-to",
        "--batch-fields",
        "--batch-id",
        "--batch-schedule",
        "--before",
        "--before-event",
        "--before-round",
        "--binding",
        "--bio",
        "--body-stdin",
        "--cancel-execution",
        "--candidate",
        "--case",
        "--catalog-version",
        "--category",
        "--clear-batch-fields",
        "--clear-bio",
        "--clear-description",
        "--clear-timezone",
        "--client-id",
        "--code-base",
        "--code-file",
        "--code-head",
        "--commit-message",
        "--comparison-from",
        "--comparison-to",
        "--compute-key",
        "--config",
        "--confirm",
        "--content",
        "--content-stdin",
        "--conversation-id",
        "--cursor",
        "--data-only",
        "--dataset",
        "--date",
        "--description",
        "--detection",
        "--device",
        "--digest",
        "--dir",
        "--display-name",
        "--done",
        "--draft-id",
        "--email",
        "--enabled",
        "--end-time",
        "--endpoint",
        "--error-class",
        "--evaluation",
        "--evaluator-id",
        "--event-type",
        "--evidence-reasoning",
        "--execution",
        "--expected-kind",
        "--expected-role",
        "--expected-version",
        "--experiment",
        "--expires-in-days",
        "--explanations",
        "--field",
        "--file",
        "--fingerprint",
        "--folder",
        "--force",
        "--form-version-id",
        "--format",
        "--framework",
        "--from",
        "--gate",
        "--git-branch",
        "--git-sha",
        "--goal",
        "--granularity",
        "--group",
        "--hypothesis",
        "--idempotency-key",
        "--ids",
        "--impact",
        "--inactive",
        "--include-archived",
        "--include-full-document",
        "--include-glossary",
        "--include-machine-rejected",
        "--include-media",
        "--include-memories",
        "--input",
        "--intent",
        "--invite-guests",
        "--issuer",
        "--kind",
        "--label",
        "--language",
        "--limit",
        "--live",
        "--local",
        "--local-only",
        "--max-assignments",
        "--max-bytes",
        "--max-error-rate",
        "--max-glossary-terms",
        "--max-items",
        "--max-memories",
        "--max-spans",
        "--max-spans-per-trace",
        "--max-traces",
        "--membership-id",
        "--memory-cursor",
        "--memory-status",
        "--messages",
        "--metadata-json",
        "--method",
        "--min-score",
        "--mode",
        "--name",
        "--new-failures-only",
        "--no-repository",
        "--no-wait",
        "--note",
        "--offset",
        "--open",
        "--organization",
        "--original-content-type",
        "--output",
        "--param",
        "--params",
        "--path",
        "--period",
        "--priority",
        "--project-filter",
        "--project-id",
        "--project-name",
        "--query",
        "--questions-file",
        "--rate-limit",
        "--reason",
        "--recipient-email",
        "--recommended-action-md",
        "--ref",
        "--remote",
        "--repository",
        "--request-stdin",
        "--resolution-note",
        "--resolved",
        "--result",
        "--resume",
        "--review-duration",
        "--review-id",
        "--revision",
        "--role",
        "--root-cause",
        "--round",
        "--rule-type",
        "--run-id",
        "--run-now",
        "--run-on",
        "--scope",
        "--search",
        "--service-account",
        "--service-account-token",
        "--session",
        "--session-id",
        "--session-name",
        "--severity",
        "--sort-by",
        "--sort-direction",
        "--source",
        "--source-file",
        "--stage",
        "--standalone",
        "--start-baseline",
        "--start-time",
        "--started-at",
        "--state",
        "--status",
        "--stdin",
        "--step",
        "--summary",
        "--surface",
        "--tags",
        "--target-type",
        "--task",
        "--thread",
        "--threshold",
        "--timeout",
        "--timeout-seconds",
        "--timezone",
        "--title",
        "--to",
        "--token-stdin",
        "--total",
        "--trace",
        "--trace-evidence",
        "--trace-id",
        "--trace-name",
        "--traces",
        "--trained-version",
        "--triage-label",
        "--trials",
        "--type",
        "--unread-only",
        "--variables",
        "--variant",
        "--variants",
        "--version-id",
        "--version-source",
        "--wait",
        "--wait-ms",
        "--workflow",
        "--workflow-name",
        "--yes",
    )
)
SHIPPED_CLI_040_COMMANDS: frozenset[str] = (
    SHIPPED_CLI_040_CANONICAL_COMMANDS | SHIPPED_CLI_040_ALIASES
)
SHIPPED_CLI_040_GROUPS: frozenset[str] = frozenset(
    cmd.split()[0] for cmd in SHIPPED_CLI_040_COMMANDS
)
SHIPPED_CLI_040_PREFIXES: frozenset[str] = frozenset(
    " ".join(parts[:k])
    for cmd in SHIPPED_CLI_040_COMMANDS
    for parts in (cmd.split(),)
    for k in range(1, len(parts) + 1)
)
# Exact root global options registered on neatlogs-cli@0.4.0 (cli/src/cli.ts).
CLI_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset(
    (
        "--host",
        "--profile",
        "--credential-source",
        "--project",
        "--fields",
        "--output-fields",
    )
)
CLI_GLOBAL_BOOL_FLAGS: frozenset[str] = frozenset(
    (
        "--json",
        "--jsonl",
        "--allow-file-custody",
        "--dry-run",
        "--debug",
        "--no-color",
        "--help",
        "-h",
        "--version",
        "-V",
    )
)
SHIPPED_CLI_040_FLAGS: frozenset[str] = (
    CLI_GLOBAL_VALUE_FLAGS | CLI_GLOBAL_BOOL_FLAGS | SHIPPED_CLI_040_SUBCOMMAND_FLAGS
)
BUNDLED_AGENT_TARGETS: frozenset[str] = frozenset(
    ("claude-code", "cursor", "codex", "generic")
)
CLI_040_NO_DRY_RUN_GROUPS: frozenset[str] = frozenset(
    (
        "auth",
        "profile",
        "agent",
        "guest",
        "mcp",
        "schema",
        "completion",
        "version",
        "local",
    )
)
CLI_040_NO_DRY_RUN_COMMANDS: frozenset[str] = frozenset(("evals run",))
CLI_PIPE_RHS_RE = re.compile(
    r"^(?:npx\b|neatlogs(?:-cli)?\b|env\b|[A-Z_][A-Z0-9_]*=|\$BASE\b|\"?\$\{BASE\[@\]\}\"?)"
)
CLI_SHELL_FENCE_RE = re.compile(r"```([a-zA-Z0-9_-]*)\n(.*?)```", re.S)
CLI_SHELL_LANGS: frozenset[str] = frozenset(
    ("", "sh", "bash", "zsh", "shell", "console", "text", "txt", "plaintext")
)
CLI_BASE_INVOKE_RE = re.compile(
    r'(?:"\$\{BASE\[@\]\}"|\$\{BASE\[@\]\}|\$BASE)[ \t]+([^\n;|&`]+)'
)
CLI_BASE_ASSIGN_RE = re.compile(
    r"^BASE=\([ \t]*(?:npx[ \t]+(?:-y[ \t]+|--yes[ \t]+)?)?"
    r"neatlogs(?:-cli(?:@[^\s`\"']+)?)?[ \t]+([^\n)]+)\)?$"
)
CLI_DIRECT_CMD_RE = re.compile(
    r"^(?:npx[ \t]+(?:-y[ \t]+|--yes[ \t]+)?)?"
    r"neatlogs(?:-cli(?:@[^\s`\"']+)?)?[ \t]+(.+)$"
)
CLI_FLAG_TOKEN_RE = re.compile(r"^--[a-z][a-z0-9-]*$|^-[A-Za-z]$")
FRONTMATTER_FIELD_RE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$")
FRONTMATTER_DESCRIPTION_RE = re.compile(r"^description:\s*(.*)$")
FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
CLI_SHELL_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
CLI_COMMAND_TOKEN_RE = re.compile(r"[a-z][a-z0-9-]*(?:(?:/|\\?\|)[a-z][a-z0-9-]+)*")
CLI_TOKEN_ALT_SPLIT_RE = re.compile(r"/|\\?\|")
SHELL_PROMPT_RE = re.compile(r"^\$[ \t]+")
SHELL_ENV_PREFIX_RE = re.compile(
    r"^(?:env[ \t]+(?:-u[ \t]+\S+[ \t]+)*|[A-Z_][A-Z0-9_]*=(?:\"[^\"]*\"|'[^']*'|\S+)[ \t]+)+"
)
LINE_CONTINUATION_RE = re.compile(r"\\\r?\n[ \t]*")
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
CLI_SHORTHAND_TOKEN_RE = re.compile(r"[a-z][a-z0-9-]*(?:/[a-z][a-z0-9-]+)*")
SAFETY_GATE_HEADING_RE = re.compile(r"(?m)^## Safety gate\s*$")
DOCTOR_GATE_HEADING_RE = re.compile(r"(?m)^## Doctor gate\s*$")
SKILL_H1_RE = re.compile(r"(?m)^#\s+")
SAFETY_GATE_BODY_RE = re.compile(
    r"(?ms)^## Safety gate\s*$\n(?P<body>.*?)(?=^#{1,2}\s|\Z)"
)
SAFETY_GATE_SECTION = re.compile(r"(?ms)^## Safety gate\s*$\n.*?(?=^#{1,2}\s|\Z)")
YAML_BLOCK_SCALAR_HEADER = re.compile(r"^[|>][0-9+-]*(?:\s+#.*)?$")
EXPECTED_DIALECT_ORDER = [
    "native-v2",
    "neatlogs-direct",
    "otel-genai",
    "openinference",
    "provider-specific",
    "external-legacy",
    "unknown-raw",
]
DOCTOR_COMMANDS = {
    "python": ("python -m neatlogs doctor --local --json",),
    "typescript": (
        "npm exec --offline --no -- neatlogs doctor --local --json",
        "pnpm exec neatlogs doctor --local --json",
        "yarn run neatlogs doctor --local --json",
        "bun --no-install run neatlogs doctor --local --json",
    ),
    "go": ("neatlogs doctor --local --json",),
}
DOCTOR_PROBE_COMMANDS = {
    language: tuple(command.replace("--local", "--probe") for command in commands)
    for language, commands in DOCTOR_COMMANDS.items()
}
DOWNLOAD_DOCTOR_COMMAND = re.compile(
    r"(?:\bnpx\b|\bpnpm\s+dlx\b|\byarn\s+dlx\b|\bbunx\b|\buvx\b|"
    r"\bpipx\s+run\b|\bgo\s+run\b)[^\n`]*\bdoctor\b",
    re.IGNORECASE,
)
_DOWNLOAD_DOCTOR_RUNNER_RE = re.compile(
    r"\bnpx\b|\bpnpm\s+dlx\b|\byarn\s+dlx\b|\bbunx\b|\buvx\b|"
    r"\bpipx\s+run\b|\bgo\s+run\b",
    re.IGNORECASE,
)
STALE_DOCTOR_PHRASES = (
    "doctor_version: 1",
    "neatlogs.doctor/v1",
    "wizard_sdk_fixture",
    "@neatlogs/wizard@latest doctor",
    "/api/diagnostics/",
    "get_trace_context(verification_marker",
    "neatlogs.verification.marker",
    "neatlogs-verification:",
    "trace_context_contract_version",
    "candidate_offset",
)
INTERNAL_DOCTOR_TERMS = (
    "diagnostic-session",
    "diagnostic-receipt",
    "doctor_probe_stage_receipts",
    "ingestiondiagnostics",
    "kafka topic",
    "clickhouse",
    "postgresql",
    "object key",
    "consumer offset",
    "redis",
    "trace finalizer",
    "raw_durable",
    "storage_consumer",
    "raw_write_failed",
)
_STALE_DOCTOR_PHRASES_LOWER: tuple[tuple[str, str], ...] = tuple(
    (phrase, phrase.lower()) for phrase in STALE_DOCTOR_PHRASES
)
_INTERNAL_DOCTOR_TERMS_LOWER: tuple[tuple[str, str], ...] = tuple(
    (term, term.lower()) for term in INTERNAL_DOCTOR_TERMS
)
_DOCTOR_WORD_LOWER_RE = re.compile(r"\bdoctor\b")
_REQUIRED_DOCTOR_GUIDANCE: tuple[str, ...] = (
    "package manager",
    "installed SDK",
    "latest published stable",
    "never downgrade",
    "fail closed",
    "neatlogs.doctor/v2",
    "runtime.language",
    "runtime.schema_version",
    "reason_code",
    "remediation_code",
    "safe/fixable",
    "explicit user approval",
    "network-free",
    "four-span",
    "/v1/traces",
    "/api/traces/v3/{trace_id}",
    "HTTP 2xx",
    "exporter flush",
    "idempotent",
    "rollback",
    "manual recovery",
)
_REQUIRED_DOCTOR_GUIDANCE_CASEFOLDED: tuple[tuple[str, str], ...] = tuple(
    (req, req.casefold()) for req in _REQUIRED_DOCTOR_GUIDANCE
)
_REQUIRED_GO_DOCTOR_GUIDANCE: tuple[str, ...] = (
    "go list -m -f '{{.Version}}' github.com/neatlogs/neatlogs-go",
    "go install github.com/neatlogs/neatlogs-go/cmd/neatlogs@<resolved-module-version>",
    "binary and project module versions match",
)
_REQUIRED_GO_DOCTOR_GUIDANCE_CASEFOLDED: tuple[tuple[str, str], ...] = tuple(
    (req, req.casefold()) for req in _REQUIRED_GO_DOCTOR_GUIDANCE
)


def _may_have_stale_doctor_phrase(lowered: str) -> bool:
    return (
        "wizard" in lowered
        or "trace_context" in lowered
        or "doctor_version: 1" in lowered
        or "neatlogs.doctor/v1" in lowered
        or "/api/diagnostics/" in lowered
        or "neatlogs.verification.marker" in lowered
        or "neatlogs-verification:" in lowered
        or "candidate_offset" in lowered
    )


def _may_have_internal_doctor_term(lowered: str) -> bool:
    return (
        "diagnostic-" in lowered
        or "raw_" in lowered
        or "doctor_probe_stage_receipts" in lowered
        or "ingestiondiagnostics" in lowered
        or "kafka topic" in lowered
        or "clickhouse" in lowered
        or "postgresql" in lowered
        or "object key" in lowered
        or "consumer offset" in lowered
        or "redis" in lowered
        or "trace finalizer" in lowered
        or "storage_consumer" in lowered
    )
EXPECTED_DOCTOR_FIXTURES = {
    "local-pass.json",
    "local-warning.json",
    "probe-pass.json",
    "probe-failure-sanitized.json",
}
SDK_GENERATED_LOCAL_PASS_CHECKS = (
    (
        "local_envelope",
        "LOCAL_ENVELOPE_VALID",
        "NONE",
        "The final normalized local envelope is valid",
    ),
    (
        "controlled_fixture_spans",
        "CONTROLLED_SPANS_VALID",
        "NONE",
        "Doctor captured exactly the four expected semantic spans",
    ),
    (
        "controlled_fixture_hierarchy",
        "CONTROLLED_HIERARCHY_VALID",
        "NONE",
        "Doctor captured the exact root-agent-LLM and root-tool edges",
    ),
    (
        "controlled_fixture_io",
        "CONTROLLED_IO_VALID",
        "NONE",
        "Doctor captured the deterministic non-null input and output values",
    ),
    (
        "controlled_fixture_metadata",
        "CONTROLLED_METADATA_VALID",
        "NONE",
        "Doctor captured all versioned metadata on every semantic span",
    ),
    (
        "controlled_fixture_tokens",
        "CONTROLLED_TOKENS_VALID",
        "NONE",
        "Doctor captured the exact numeric token values",
    ),
    (
        "controlled_fixture_bounds",
        "CONTROLLED_BOUNDS_VALID",
        "NONE",
        "Doctor stayed inside the bounded capture budget",
    ),
)


def _parse_frontmatter(text: str) -> dict[str, str]:
    if text.startswith("---\n"):
        close_idx = text.find("\n---\n", 4)
        if close_idx != -1 and "---" not in text[4:close_idx]:
            fields: dict[str, str] = {}
            current_key: str | None = None
            for line in text[4:close_idx].splitlines():
                if line[:1].isspace() and current_key is not None:
                    fields[current_key] = f"{fields[current_key]} {line.strip()}".strip()
                    continue
                match = FRONTMATTER_FIELD_RE.match(line)
                if match:
                    current_key, value = match.groups()
                    fields[current_key] = (
                        "" if value in {">", "|"} else value.strip("\"' ")
                    )
                elif line.strip():
                    current_key = None
            return fields

    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("missing opening YAML frontmatter delimiter")

    fields = {}
    current_key = None
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        if line[:1].isspace() and current_key is not None:
            fields[current_key] = f"{fields[current_key]} {line.strip()}".strip()
            continue
        match = FRONTMATTER_FIELD_RE.match(line)
        if match:
            current_key, value = match.groups()
            fields[current_key] = "" if value in {">", "|"} else value.strip("\"' ")
        elif line.strip():
            current_key = None

    raise ValueError("missing closing YAML frontmatter delimiter")


def frontmatter(path: Path) -> dict[str, str]:
    return _parse_frontmatter(path.read_text(encoding="utf-8"))


def _validate_single_line_description_text(
    text: str, errors: list[str], label: str
) -> None:
    if text.startswith("---\n"):
        close_idx = text.find("\n---\n", 4)
        if close_idx != -1 and "---" not in text[4:close_idx]:
            header_lines = text[4:close_idx].splitlines()
            in_description = False
            for line in header_lines:
                if in_description:
                    if not line.strip():
                        continue
                    if line[:1].isspace():
                        errors.append(
                            f"{label}: frontmatter description must be a single line (no continuation lines)"
                        )
                        return
                    in_description = False
                match = FRONTMATTER_DESCRIPTION_RE.match(line)
                if match:
                    raw_value = match.group(1).strip()
                    if not raw_value or YAML_BLOCK_SCALAR_HEADER.fullmatch(raw_value):
                        errors.append(
                            f"{label}: frontmatter description must be a single line (multiline YAML block scalars are forbidden)"
                        )
                        return
                    in_description = True
            return

    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return

    in_description = False
    for line in lines[1:]:
        if line.strip() == "---":
            return
        if in_description:
            if not line.strip():
                continue
            if line[:1].isspace():
                errors.append(
                    f"{label}: frontmatter description must be a single line (no continuation lines)"
                )
                return
            in_description = False
        match = FRONTMATTER_DESCRIPTION_RE.match(line)
        if match:
            raw_value = match.group(1).strip()
            if not raw_value or YAML_BLOCK_SCALAR_HEADER.fullmatch(raw_value):
                errors.append(
                    f"{label}: frontmatter description must be a single line (multiline YAML block scalars are forbidden)"
                )
                return
            in_description = True


def validate_single_line_description(path: Path, errors: list[str], label: str) -> None:
    _validate_single_line_description_text(
        path.read_text(encoding="utf-8"), errors, label
    )


_MAX_CACHED_MARKDOWN_CHARS = 65_536
_CacheInfo = getattr(functools, "_CacheInfo", None) or collections.namedtuple(
    "CacheInfo", ("hits", "misses", "maxsize", "currsize")
)


def _text_digest_key(text: str) -> tuple[int, bytes]:
    return (
        len(text),
        hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest(),
    )


class _DigestLRUCache:
    """Bounded OrderedDict LRU keyed by 16-byte blake2b digests instead of raw strings."""

    __slots__ = ("_fn", "_maxsize", "_key_fn", "_data", "_hits", "_misses", "__wrapped__")

    def __init__(self, fn, maxsize: int = 1024, key_fn=_text_digest_key) -> None:
        self._fn = fn
        self._maxsize = maxsize
        self._key_fn = key_fn
        self._data: OrderedDict[object, object] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self.__wrapped__ = fn

    def __call__(self, *args: object) -> object:
        return self.call_with_key(self._key_fn(*args), *args)

    def call_with_key(self, key: object, *args: object) -> object:
        data = self._data
        if key in data:
            self._hits += 1
            data.move_to_end(key)
            return data[key]
        self._misses += 1
        val = self._fn(*args)
        data[key] = val
        if len(data) > self._maxsize:
            data.popitem(last=False)
        return val

    def cache_info(self):
        return _CacheInfo(self._hits, self._misses, self._maxsize, len(self._data))

    def cache_clear(self) -> None:
        self._data.clear()
        self._hits = 0
        self._misses = 0


@functools.lru_cache(maxsize=64)
def _fence_close_re(fence_char: str, fence_len: int) -> re.Pattern[str]:
    return re.compile(
        rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*\r?\n?$"
    )


def _strip_fenced_code_blocks(text: str) -> str:
    """Remove lines inside backtick or tilde fenced code blocks."""
    if "```" not in text and "~~~" not in text:
        return text
    out: list[str] = []
    fence_char: str | None = None
    close_re: re.Pattern[str] | None = None
    for line in text.splitlines(keepends=True):
        if fence_char is None:
            if "```" in line or "~~~" in line:
                open_match = FENCE_OPEN_RE.match(line)
                if open_match:
                    marker, info = open_match.groups()
                    if marker[0] == "~" or "`" not in info:
                        fence_char = marker[0]
                        close_re = _fence_close_re(fence_char, len(marker))
                        continue
            out.append(line)
        elif close_re is not None and fence_char in line and close_re.match(line):
            fence_char = None
            close_re = None
    return "".join(out)


def _extract_markdown_links_uncached(text: str) -> tuple[str, ...]:
    inline_links = _scan_inline_markdown_links(text)
    if "]:" not in text:
        return inline_links
    outside_fences = _strip_fenced_code_blocks(text)
    return (
        *inline_links,
        *MARKDOWN_REF_LINK.findall(outside_fences),
    )


_markdown_links = _DigestLRUCache(_extract_markdown_links_uncached, maxsize=1024)


def _extract_markdown_links_with_key(
    text: str, digest_key: tuple[int, bytes] | None
) -> list[str]:
    if len(text) > _MAX_CACHED_MARKDOWN_CHARS:
        return list(_extract_markdown_links_uncached(text))
    if digest_key is not None:
        return list(_markdown_links.call_with_key(digest_key, text))  # type: ignore[arg-type]
    return list(_markdown_links(text))  # type: ignore[arg-type]


def extract_markdown_links(text: str) -> list[str]:
    """Return inline [label](target) and non-footnote reference-style [label]: target links."""
    if len(text) > _MAX_CACHED_MARKDOWN_CHARS:
        return list(_extract_markdown_links_uncached(text))
    return list(_markdown_links(text))  # type: ignore[arg-type]


def _is_cli_placeholder(token: str) -> bool:
    raw = token.strip().strip("\"'")
    if not raw or raw == "...":
        return True
    if "$" in raw:
        return True
    if (
        (raw.startswith("<") and raw.endswith(">"))
        or (raw.startswith("[") and raw.endswith("]"))
        or (raw.startswith("{") and raw.endswith("}"))
    ):
        return True
    return False


def _split_shell_segments(line: str) -> list[str]:
    """Split a shell command line on &&, ||, ;, and unquoted shell pipes |."""
    if ";" not in line and "|" not in line and "&" not in line:
        stripped = line.strip()
        return [stripped] if stripped else []
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(line[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(line[i + 1])
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";" or (ch == "&" and i + 1 < n and line[i + 1] == "&"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            i += 2 if ch == "&" else 1
            continue
        if ch == "|":
            if i + 1 < n and line[i + 1] == "|":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
            prev_ws = i > 0 and line[i - 1].isspace()
            next_ws = i + 1 < n and line[i + 1].isspace()
            if prev_ws or next_ws or CLI_PIPE_RHS_RE.match(line[i + 1 :]):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _extract_cli_command_tokens(
    rest: str,
) -> tuple[str, list[str], list[str], list[str], list[str]]:
    """Parse global CLI flags, command tokens, post-command flags, and post-command positionals.

    Returns ``(kind, command_tokens, post_flags, global_flags, post_positionals)``.
    """
    toks = CLI_SHELL_TOKEN_RE.findall(rest)
    global_flags: list[str] = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok in ("|", "||", "&&", ";", ">", "<", "2>&1", "2>/dev/null", "#", ")"):
            return ("empty", [], [], global_flags, [])
        if tok == "...":
            i += 1
            continue
        if tok == "--":
            i += 1
            break
        if tok in ("--help", "-h", "--version", "-V"):
            return ("meta", [tok], [], global_flags, [])
        if tok.startswith("-"):
            flag = tok.split("=", 1)[0]
            if flag in CLI_GLOBAL_VALUE_FLAGS:
                global_flags.append(flag)
                i += 1 if "=" in tok else 2
            elif flag in CLI_GLOBAL_BOOL_FLAGS and "=" not in tok:
                global_flags.append(flag)
                i += 1
            else:
                return ("bad_flag", [flag], [], global_flags, [])
            continue
        break

    cmd_toks: list[str] = []
    while i < len(toks) and len(cmd_toks) < 4:
        tok = toks[i]
        if tok in ("--help", "-h"):
            return (
                ("help", cmd_toks, [], global_flags, [])
                if cmd_toks
                else ("meta", [tok], [], global_flags, [])
            )
        if CLI_COMMAND_TOKEN_RE.fullmatch(tok):
            cmd_toks.append(tok)
            i += 1
        else:
            break
    if i < len(toks) and toks[i] in ("--help", "-h") and cmd_toks:
        return ("help", cmd_toks, [], global_flags, [])

    post_flags: list[str] = []
    post_positionals: list[str] = []
    value_flags = CLI_GLOBAL_VALUE_FLAGS | {"--dir"}
    shell_stops = ("|", "||", "&&", ";", ">", "<", "2>&1", "2>/dev/null", "#", ")", "--")
    while i < len(toks):
        tok = toks[i]
        if tok in shell_stops:
            break
        if tok.startswith("-"):
            raw = tok.split("=", 1)[0].rstrip(".,;)]}")
            if CLI_FLAG_TOKEN_RE.fullmatch(raw):
                post_flags.append(raw)
            if "=" not in tok and raw in value_flags and i + 1 < len(toks):
                next_tok = toks[i + 1]
                if not next_tok.startswith("-") and next_tok not in shell_stops:
                    i += 2
                    continue
        else:
            post_positionals.append(tok)
        i += 1

    return ("cmd", cmd_toks, post_flags, global_flags, post_positionals)


def _expand_cli_token_branches(toks: list[str]) -> list[list[str]]:
    branches: list[list[str]] = [[]]
    for tok in toks:
        alts = CLI_TOKEN_ALT_SPLIT_RE.split(tok)
        branches = [branch + [alt] for branch in branches for alt in alts]
    return branches


def _check_cli_040_tokens(
    kind: str,
    toks: list[str],
    post_flags: list[str] = (),
    global_flags: list[str] = (),
    post_positionals: list[str] = (),
) -> str | None:
    if kind == "bad_flag":
        return toks[0] if toks else None
    if kind in ("empty", "meta") or not toks:
        return None
    if toks[0] == "doctor":
        return None
    all_flags = (*global_flags, *post_flags)
    has_dry_run = "--dry-run" in all_flags
    has_allow_file_creds = "--allow-file-credentials" in post_flags
    for branch in _expand_cli_token_branches(toks):
        if kind == "help":
            prefix = " ".join(branch)
            if prefix not in SHIPPED_CLI_040_PREFIXES:
                return prefix
            continue
        matched_cmd: str | None = None
        for k in range(len(branch), 0, -1):
            candidate = " ".join(branch[:k])
            if candidate in SHIPPED_CLI_040_COMMANDS:
                matched_cmd = candidate
                break
        if matched_cmd is None:
            return " ".join(branch[:2])
        if has_allow_file_creds and branch[:2] != ["auth", "login"]:
            return f"{matched_cmd} --allow-file-credentials"
        if has_dry_run and (
            branch[0] in CLI_040_NO_DRY_RUN_GROUPS
            or matched_cmd in CLI_040_NO_DRY_RUN_COMMANDS
        ):
            return f"{matched_cmd} --dry-run"
        if matched_cmd in ("agent guide", "agent install"):
            target_raw: str | None = None
            if len(branch) > 2:
                target_raw = branch[2]
            elif post_positionals:
                target_raw = post_positionals[0]
            if target_raw is not None and not _is_cli_placeholder(target_raw):
                target = target_raw.strip().strip("\"'")
                if target not in BUNDLED_AGENT_TARGETS:
                    return f"{matched_cmd} {target}"
    for flag in post_flags:
        if flag not in SHIPPED_CLI_040_FLAGS:
            return f"{' '.join(toks[:2])} {flag}"
    return None


def _strip_shell_prompt(segment: str) -> str:
    stripped = segment.strip()
    if stripped.startswith(("$ ", "$\t")):
        return SHELL_PROMPT_RE.sub("", stripped)
    return stripped


def _strip_shell_env_prefix(segment: str) -> str:
    stripped = _strip_shell_prompt(segment)
    if "=" in stripped or stripped.startswith(("env ", "env\t")):
        return SHELL_ENV_PREFIX_RE.sub("", stripped)
    return stripped


def find_disallowed_cli_040_commands(text: str) -> list[str]:
    """Return all unsupported / non-0.4.0 CLI commands or flags found in text."""
    if len(text) > _MAX_CACHED_MARKDOWN_CHARS:
        res = _find_disallowed_cli_040_commands_uncached(text)
    else:
        res = _find_disallowed_cli_040_commands_cached(text)  # type: ignore[assignment]
    return list(res) if res else []


def _has_neatlogs_cli_token(text: str) -> bool:
    idx = text.find("neatlogs")
    n = len(text)
    while idx != -1:
        after = idx + 8
        if after < n:
            ch = text[after]
            if (
                ch == " "
                or ch == "\t"
                or (ch == "-" and text.startswith("-cli", after))
            ):
                return True
        idx = text.find("neatlogs", after)
    return False


def _find_disallowed_cli_040_commands_uncached(text: str) -> tuple[str, ...]:
    folded_text = (
        LINE_CONTINUATION_RE.sub(" ", text)
        if ("\\\n" in text or "\\\r\n" in text)
        else text
    )
    has_base = "BASE" in folded_text
    has_cli_tok = _has_neatlogs_cli_token(folded_text)
    has_backtick = "`" in folded_text
    if not has_base and not has_cli_tok and not (has_backtick and "/" in folded_text):
        return ()

    findings: list[str] = []
    seen: set[str] = set()

    def _record(detail: str) -> None:
        if detail not in seen:
            seen.add(detail)
            findings.append(detail)

    # 1. Shell-array "${BASE[@]}" / ${BASE[@]} / $BASE invocations against 0.4.0 allowlist.
    if has_base:
        for match in CLI_BASE_INVOKE_RE.finditer(folded_text):
            kind, toks, post_flags, global_flags, post_positionals = (
                _extract_cli_command_tokens(match.group(1))
            )
            bad = _check_cli_040_tokens(
                kind, toks, post_flags, global_flags, post_positionals
            )
            if bad is not None:
                _record(f"$BASE {bad}")

    def _check_shell_segment(segment: str) -> None:
        stripped_prompt = _strip_shell_prompt(segment)
        if not stripped_prompt:
            return
        bm = CLI_BASE_ASSIGN_RE.match(stripped_prompt)
        if bm is not None:
            kind, toks, _, _, _ = _extract_cli_command_tokens(bm.group(1))
            if kind == "bad_flag" and toks:
                _record(f"neatlogs {toks[0]}")
            return
        cleaned = _strip_shell_env_prefix(stripped_prompt)
        if not cleaned or cleaned.startswith("BASE="):
            return
        dm = CLI_DIRECT_CMD_RE.match(cleaned)
        if dm is None:
            return
        kind, toks, post_flags, global_flags, post_positionals = (
            _extract_cli_command_tokens(dm.group(1))
        )
        bad = _check_cli_040_tokens(
            kind, toks, post_flags, global_flags, post_positionals
        )
        if bad is not None:
            _record(f"neatlogs {bad}")

    def _check_shell_line(raw_line: str) -> None:
        stripped = _strip_shell_prompt(raw_line)
        if not stripped or stripped.startswith("#"):
            return
        # Both CLI_BASE_ASSIGN_RE and CLI_DIRECT_CMD_RE require "neatlogs" followed
        # immediately by horizontal whitespace or "-cli".
        if not _has_neatlogs_cli_token(stripped):
            return
        for segment in _split_shell_segments(stripped):
            _check_shell_segment(segment)

    # 2. Direct invocations in shell, console, and text fenced blocks plus standalone lines.
    if has_cli_tok:
        fenced_spans: list[tuple[int, int]] = []
        if "```" in folded_text:
            for block in CLI_SHELL_FENCE_RE.finditer(folded_text):
                fenced_spans.append((block.start(), block.end()))
                if block.group(1).lower() in CLI_SHELL_LANGS:
                    body = block.group(2)
                    if _has_neatlogs_cli_token(body):
                        for line in body.splitlines():
                            _check_shell_line(line)

        pos = 0
        span_idx = 0
        n_spans = len(fenced_spans)
        for line in folded_text.splitlines(keepends=True):
            line_start = pos
            pos += len(line)
            while span_idx < n_spans and fenced_spans[span_idx][1] <= line_start:
                span_idx += 1
            if span_idx < n_spans and fenced_spans[span_idx][0] <= line_start:
                continue
            if "neatlogs" not in line or "`" in line:
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "-", "*", ">", "|")):
                continue
            _check_shell_line(stripped)

    # 3. Inline backticked invocations and slash-expanded group shorthands.
    if has_backtick and (has_cli_tok or "/" in folded_text):
        for inline in INLINE_CODE_RE.finditer(folded_text):
            span = inline.group(1)
            span_has_cli = has_cli_tok and _has_neatlogs_cli_token(span)
            if not span_has_cli and "/" not in span:
                continue
            raw_inner = _strip_shell_prompt(span)
            if (
                "|" in raw_inner or ";" in raw_inner or "&" in raw_inner
            ) and len(_split_shell_segments(raw_inner)) > 1:
                if span_has_cli:
                    _check_shell_line(raw_inner)
                continue
            inner = _strip_shell_env_prefix(raw_inner)
            dm = CLI_DIRECT_CMD_RE.match(inner) if span_has_cli else None
            if dm is not None:
                kind, toks, post_flags, global_flags, post_positionals = (
                    _extract_cli_command_tokens(dm.group(1))
                )
                bad = _check_cli_040_tokens(
                    kind, toks, post_flags, global_flags, post_positionals
                )
                if bad is not None:
                    _record(f"neatlogs {bad}")
                continue
            if "/" not in inner:
                continue
            # Slash-expanded group shorthand (e.g. `projects list/current/context` or `fixes list/get/accept`).
            shorthand_toks = CLI_SHORTHAND_TOKEN_RE.findall(inner.split(" --", 1)[0])
            if (
                len(shorthand_toks) >= 2
                and shorthand_toks[0] in SHIPPED_CLI_040_GROUPS
                and any("/" in t for t in shorthand_toks[1:3])
            ):
                branches = _expand_cli_token_branches(shorthand_toks[:3])
                if any(
                    " ".join(branches[0][:k]) in SHIPPED_CLI_040_PREFIXES
                    for k in range(2, len(branches[0]) + 1)
                ):
                    for branch in branches:
                        if not any(
                            " ".join(branch[:k]) in SHIPPED_CLI_040_PREFIXES
                            for k in range(2, len(branch) + 1)
                        ):
                            _record(" ".join(branch[:2]))

    return tuple(findings)


_find_disallowed_cli_040_commands_cached = _DigestLRUCache(
    _find_disallowed_cli_040_commands_uncached, maxsize=1024
)


def _find_stale_doctor_phrases_uncached(text: str) -> tuple[str, ...]:
    lowered = text.lower()
    if not _may_have_stale_doctor_phrase(lowered):
        return ()
    return tuple(
        phrase
        for phrase, phrase_lower in _STALE_DOCTOR_PHRASES_LOWER
        if phrase_lower in lowered
    )


_find_stale_doctor_phrases_cached = _DigestLRUCache(
    _find_stale_doctor_phrases_uncached, maxsize=1024
)


def _find_forbidden_sdk_identifiers_uncached(text: str) -> tuple[str, ...]:
    if "CustomFields" not in text and "session_custom_fields" not in text:
        return ()
    return tuple(m.group(0) for m in FORBIDDEN_SDK_IDENTIFIERS.finditer(text))


_find_forbidden_sdk_identifiers_cached = _DigestLRUCache(
    _find_forbidden_sdk_identifiers_uncached, maxsize=1024
)


def validate_forbidden_markdown_content(
    text: str,
    errors: list[str],
    label: str,
    *,
    check_cli_040: bool = True,
    _digest_key: tuple[int, bytes] | None = None,
) -> None:
    if len(text) > _MAX_CACHED_MARKDOWN_CHARS:
        bad_sdk = _find_forbidden_sdk_identifiers_uncached(text)
    elif _digest_key is not None:
        bad_sdk = _find_forbidden_sdk_identifiers_cached.call_with_key(
            _digest_key, text
        )  # type: ignore[assignment]
    else:
        bad_sdk = _find_forbidden_sdk_identifiers_cached(text)  # type: ignore[assignment]
    for ident in bad_sdk:
        errors.append(
            f"{label}: contains non-existent SDK identifier {ident!r}"
        )
    if check_cli_040:
        if len(text) > _MAX_CACHED_MARKDOWN_CHARS:
            bad_cli = _find_disallowed_cli_040_commands_uncached(text)
        elif _digest_key is not None:
            bad_cli = _find_disallowed_cli_040_commands_cached.call_with_key(
                _digest_key, text
            )  # type: ignore[assignment]
        else:
            bad_cli = _find_disallowed_cli_040_commands_cached(text)  # type: ignore[assignment]
        for detail in bad_cli:
            errors.append(
                f"{label}: references unshipped CLI command or flag {detail!r}"
            )


def _direntry_is_file_following(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file(follow_symlinks=True)
    except OSError:
        return False


def _direntry_is_dir_following(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir(follow_symlinks=True)
    except OSError:
        return False


def _safe_resolve(path: Path) -> Path:
    """Resolve ``path`` without raising Python 3.12 ``RuntimeError`` on symlink loops."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        try:
            return Path(os.path.realpath(path))
        except OSError:
            return Path(os.path.abspath(path))


def _clean_local_link_path(raw_target: str) -> str | None:
    target = raw_target.strip().strip("<>")
    if not target or target.startswith(
        ("#", "http://", "https://", "mailto:", "app://")
    ):
        return None
    if "#" in target:
        target = target.split("#", 1)[0]
    if "?" in target:
        target = target.split("?", 1)[0]
    if "%" in target:
        from urllib.parse import unquote

        target = unquote(target)
    return target or None


def _has_only_leading_parent_refs(rel_path: str) -> bool:
    seen_downward = False
    for part in rel_path.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if seen_downward:
                return False
        else:
            seen_downward = True
    return True


def _find_safety_gate_span(text: str) -> tuple[int, int] | None:
    n = len(text)
    pos = 0
    sg_start = -1
    after_header_nl = -1
    while pos < n:
        idx = text.find("## Safety gate", pos)
        if idx == -1:
            return None
        if idx == 0 or text[idx - 1] == "\n":
            nl = text.find("\n", idx + 14)
            if nl == -1:
                return None
            tail = text[idx + 14 : nl]
            if not tail or tail.isspace():
                sg_start = idx
                after_header_nl = nl
                break
        pos = idx + 14
    if sg_start == -1:
        return None

    h = after_header_nl
    while True:
        h = text.find("\n#", h)
        if h == -1:
            return (sg_start, n)
        p2 = h + 2
        if p2 < n:
            c2 = text[p2]
            if c2.isspace():
                return (sg_start, h + 1)
            if c2 == "#" and p2 + 1 < n and text[p2 + 1].isspace():
                return (sg_start, h + 1)
        h += 2


class _SkillVFS:
    """In-memory single-pass snapshot of one skill directory tree."""

    __slots__ = (
        "skill_root",
        "manifest_bytes",
        "manifest_text",
        "frontmatter_meta",
        "frontmatter_error",
        "has_internal_symlinks",
        "entries",
        "existing_rel_paths",
        "dir_rel_paths",
        "symlink_rel_paths",
        "file_bytes",
        "file_sizes",
    )

    def __init__(self, skill_root: Path | None) -> None:
        self.skill_root = skill_root
        self.manifest_bytes: bytes = b""
        self.manifest_text: str = ""
        self.frontmatter_meta: dict[str, str] | None = None
        self.frontmatter_error: str | None = None
        self.has_internal_symlinks: bool = False
        self.entries: list[tuple[str, bool, bool]] = []
        self.existing_rel_paths: set[str] = {"", "."}
        self.dir_rel_paths: set[str] = {"", "."}
        self.symlink_rel_paths: set[str] = set()
        self.file_bytes: dict[str, bytes] = {}
        self.file_sizes: dict[str, int] = {}


def _walk_skill_vfs(scan_dir: Path, skill_root: Path | None = None) -> _SkillVFS | None:
    try:
        with os.scandir(scan_dir) as it:
            top_entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return None

    manifest_entry: os.DirEntry[str] | None = None
    for entry in top_entries:
        if entry.name == "SKILL.md":
            manifest_entry = entry
            break
    if manifest_entry is None:
        return None
    manifest_is_sym = manifest_entry.is_symlink()
    manifest_is_file = (
        _direntry_is_file_following(manifest_entry)
        if manifest_is_sym
        else manifest_entry.is_file(follow_symlinks=False)
    )
    if not manifest_is_file:
        return None

    vfs = _SkillVFS(skill_root)
    with open(manifest_entry.path, "rb") as fh:
        manifest_bytes = fh.read()
    vfs.manifest_bytes = manifest_bytes
    vfs.manifest_text = manifest_bytes.decode("utf-8")
    try:
        vfs.frontmatter_meta = _parse_frontmatter(vfs.manifest_text)
    except ValueError as exc:
        vfs.frontmatter_error = str(exc)
        return vfs

    if skill_root is None:
        vfs.skill_root = _safe_resolve(scan_dir)

    def _process_entries(dir_entries: list[os.DirEntry[str]], rel_prefix: str) -> None:
        for entry in dir_entries:
            rel_posix = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            is_sym = entry.is_symlink()
            if is_sym:
                vfs.has_internal_symlinks = True
                vfs.symlink_rel_paths.add(rel_posix)
                is_f = _direntry_is_file_following(entry)
                is_d_no_follow = False
                if is_f or _direntry_is_dir_following(entry):
                    vfs.existing_rel_paths.add(rel_posix)
            else:
                vfs.existing_rel_paths.add(rel_posix)
                is_d_no_follow = entry.is_dir(follow_symlinks=False)
                if is_d_no_follow:
                    is_f = False
                    vfs.dir_rel_paths.add(rel_posix)
                else:
                    is_f = entry.is_file(follow_symlinks=False)

            vfs.entries.append((rel_posix, is_sym, is_f))
            if is_f:
                if rel_posix == "SKILL.md":
                    data = manifest_bytes
                else:
                    with open(entry.path, "rb") as fh:
                        data = fh.read()
                vfs.file_bytes[rel_posix] = data
                vfs.file_sizes[rel_posix] = len(data)
            if is_d_no_follow:
                with os.scandir(entry.path) as sub_it:
                    sub_entries = sorted(sub_it, key=lambda e: e.name)
                _process_entries(sub_entries, rel_posix)

    _process_entries(top_entries, "")
    return vfs


class _ValidationPassContext:
    """Scoped per-main() VFS index eliminating redundant directory walks and file reads."""

    def __init__(self) -> None:
        self.repo_root: Path = ROOT.resolve()
        self.plugin_skills_root: Path | None = None
        self.skills_root: Path | None = None
        self.standalone_non_symlink_roots: dict[str, Path] = {}
        self.standalone_roots_by_name: dict[str, Path] = {}
        self.standalone_dir_entries: list[tuple[str, Path, Path]] = []
        self._standalone_names_cache: list[str] | None = None

        self.shared_dir_exists: bool = False
        self.shared_entries: list[os.DirEntry[str]] = []
        self.shared_md_names: frozenset[str] = frozenset()

        self.plugin_only_names: set[str] = set()
        self.plugin_symlink_names: set[str] = set()
        self.plugin_symlink_targets: dict[str, Path] = {}
        self.plugin_iter_dirs: list[Path] = []
        self.plugin_entry_info: dict[str, tuple[Path, Path, bool, bool, str]] = {}

        self.vfs_by_root: dict[Path, _SkillVFS | None] = {}
        self.outside_md_links_by_root: dict[Path, set[str]] = {}
        self.bytes_by_path: dict[Path, bytes] = {}
        self.text_by_path: dict[Path, str] = {}
        self.json_by_path: dict[Path, object] = {}
        self.sha256_by_path: dict[Path, str] = {}

        self._scan_shared_dir()
        self._scan_skills_dir()
        self._scan_plugin_skills_dir()

    def read_bytes(self, path: Path) -> bytes:
        cached = self.bytes_by_path.get(path)
        if cached is not None:
            return cached
        data = path.read_bytes()
        self.bytes_by_path[path] = data
        return data

    def read_text(self, path: Path) -> str:
        cached = self.text_by_path.get(path)
        if cached is not None:
            return cached
        raw = self.bytes_by_path.get(path)
        text = (
            raw.decode("utf-8")
            if raw is not None
            else path.read_text(encoding="utf-8")
        )
        self.text_by_path[path] = text
        return text

    def read_json(self, path: Path) -> object:
        if path in self.json_by_path:
            return self.json_by_path[path]
        obj = json.loads(self.read_text(path))
        self.json_by_path[path] = obj
        return obj

    def sha256_hex(self, path: Path) -> str:
        cached = self.sha256_by_path.get(path)
        if cached is not None:
            return cached
        digest = hashlib.sha256(self.read_bytes(path)).hexdigest()
        self.sha256_by_path[path] = digest
        return digest

    def _scan_shared_dir(self) -> None:
        shared_dir = ROOT / "shared"
        try:
            with os.scandir(shared_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        self.shared_dir_exists = True
        self.shared_entries = entries
        md_names: list[str] = []
        for entry in entries:
            if entry.name.endswith(".md") and entry.name != ".md":
                is_f = (
                    _direntry_is_file_following(entry)
                    if entry.is_symlink()
                    else entry.is_file(follow_symlinks=False)
                )
                if is_f:
                    md_names.append(entry.name)
        self.shared_md_names = frozenset(md_names)

    def _scan_skills_dir(self) -> None:
        try:
            with os.scandir(SKILLS_DIR) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            if SKILLS_DIR.exists():
                self.skills_root = _safe_resolve(SKILLS_DIR)
            return
        skills_root = _safe_resolve(SKILLS_DIR)
        self.skills_root = skills_root
        for entry in entries:
            if not entry.is_symlink():
                if entry.is_dir(follow_symlinks=False):
                    resolved = skills_root / entry.name
                    self.standalone_non_symlink_roots[entry.name] = resolved
                    self.standalone_roots_by_name[entry.name] = resolved
                    self.standalone_dir_entries.append(
                        (entry.name, SKILLS_DIR / entry.name, resolved)
                    )
            elif _direntry_is_dir_following(entry):
                dir_path = SKILLS_DIR / entry.name
                resolved = _safe_resolve(dir_path)
                self.standalone_roots_by_name[entry.name] = resolved
                self.standalone_dir_entries.append((entry.name, dir_path, resolved))

    def _scan_plugin_skills_dir(self) -> None:
        plugin_skills_root = _safe_resolve(PLUGIN_SKILLS_DIR)
        with os.scandir(PLUGIN_SKILLS_DIR) as it:
            entries = sorted(it, key=lambda e: e.name)
        self.plugin_skills_root = plugin_skills_root
        plugin_root_str = str(plugin_skills_root)
        skills_root_str = str(self.skills_root) if self.skills_root is not None else None

        repo_root_str = str(self.repo_root)
        for entry in entries:
            skill_dir = PLUGIN_SKILLS_DIR / entry.name
            if not entry.is_symlink():
                if entry.is_dir(follow_symlinks=False):
                    resolved = plugin_skills_root / entry.name
                    rel_root = os.path.relpath(resolved, repo_root_str)
                    in_bundle = rel_root != "." and not rel_root.startswith("..")
                    self.plugin_only_names.add(entry.name)
                    self.plugin_iter_dirs.append(skill_dir)
                    self.plugin_entry_info[entry.name] = (
                        skill_dir,
                        resolved,
                        True,
                        in_bundle,
                        rel_root,
                    )
                continue

            self.plugin_symlink_names.add(entry.name)
            resolved_target: Path | None = None
            is_dir = False
            if skills_root_str is not None:
                try:
                    raw_link = os.readlink(entry.path)
                except OSError:
                    raw_link = ""
                if (
                    raw_link
                    and not os.path.isabs(raw_link)
                    and _has_only_leading_parent_refs(raw_link)
                ):
                    candidate = os.path.normpath(
                        os.path.join(plugin_root_str, raw_link)
                    )
                    target_base = os.path.basename(candidate)
                    if (
                        os.path.dirname(candidate) == skills_root_str
                        and target_base in self.standalone_non_symlink_roots
                    ):
                        resolved_target = self.standalone_non_symlink_roots[target_base]
                        is_dir = True
            if resolved_target is None:
                resolved_target = _safe_resolve(skill_dir)
                is_dir = _direntry_is_dir_following(entry)

            self.plugin_symlink_targets[entry.name] = resolved_target
            if is_dir:
                rel_root = os.path.relpath(resolved_target, repo_root_str)
                in_bundle = (
                    rel_root != "."
                    and not rel_root.startswith("..")
                    and (
                        resolved_target.is_relative_to(plugin_skills_root)
                        or (
                            self.skills_root is not None
                            and resolved_target.is_relative_to(self.skills_root)
                        )
                    )
                )
                self.plugin_iter_dirs.append(skill_dir)
                self.plugin_entry_info[entry.name] = (
                    skill_dir,
                    resolved_target,
                    False,
                    in_bundle,
                    rel_root,
                )

    def get_or_walk_vfs(self, skill_root: Path) -> _SkillVFS | None:
        if skill_root in self.vfs_by_root:
            return self.vfs_by_root[skill_root]
        vfs = _walk_skill_vfs(skill_root, skill_root)
        self.vfs_by_root[skill_root] = vfs
        return vfs

    def get_standalone_skills(self) -> list[str]:
        if self._standalone_names_cache is not None:
            return list(self._standalone_names_cache)
        names: list[str] = []
        for name, dir_path, resolved_root in self.standalone_dir_entries:
            if resolved_root in self.vfs_by_root:
                if self.vfs_by_root[resolved_root] is not None:
                    names.append(name)
            elif (dir_path / "SKILL.md").is_file():
                names.append(name)
        self._standalone_names_cache = names
        return list(names)


_ACTIVE_VFS_CTX: _ValidationPassContext | None = None


def _ctx_read_bytes(path: Path) -> bytes:
    ctx = _ACTIVE_VFS_CTX
    return ctx.read_bytes(path) if ctx is not None else path.read_bytes()


def _ctx_read_text(path: Path) -> str:
    ctx = _ACTIVE_VFS_CTX
    return ctx.read_text(path) if ctx is not None else path.read_text(encoding="utf-8")


def _ctx_read_json(path: Path) -> object:
    ctx = _ACTIVE_VFS_CTX
    return (
        ctx.read_json(path)
        if ctx is not None
        else json.loads(path.read_text(encoding="utf-8"))
    )


def _ctx_sha256_hex(path: Path) -> str:
    ctx = _ACTIVE_VFS_CTX
    return (
        ctx.sha256_hex(path)
        if ctx is not None
        else hashlib.sha256(path.read_bytes()).hexdigest()
    )


def validate_skill_size_budgets(
    name: str,
    skill_dir: Path,
    manifest_text: str,
    linked_ref_paths: set[Path],
    errors: list[str],
    label: str,
    *,
    is_plugin_only: bool = False,
    _vfs: _SkillVFS | None = None,
    _manifest_bytes_len: int | None = None,
    _shared_md_names: frozenset[str] | None = None,
    _linked_ref_rels: set[str] | None = None,
) -> None:
    total_lines = len(manifest_text.splitlines())
    skill_bytes = (
        _manifest_bytes_len
        if _manifest_bytes_len is not None
        else len(manifest_text.encode("utf-8"))
    )
    use_fast_vfs = (
        _vfs is not None
        and _vfs.skill_root is not None
        and not _vfs.has_internal_symlinks
    )
    if doctor_language(name) is not None:
        if total_lines > MAX_DOCTOR_TOTAL_LINES:
            errors.append(
                f"{label}: {total_lines} lines exceeds Doctor-gated skill cap of {MAX_DOCTOR_TOTAL_LINES}"
            )
        sg_span = _find_safety_gate_span(manifest_text)
        non_sg_text = (
            manifest_text[: sg_span[0]] + manifest_text[sg_span[1] :]
            if sg_span is not None
            else manifest_text
        )
        non_sg_lines = len(non_sg_text.splitlines())
        non_sg_bytes = len(non_sg_text.encode("utf-8"))
        if non_sg_lines > MAX_DOCTOR_NON_SAFETY_GATE_LINES:
            errors.append(
                f"{label}: {non_sg_lines} non-Safety-gate lines exceeds cap of {MAX_DOCTOR_NON_SAFETY_GATE_LINES}"
            )
        shared_names = set(REQUIRED_SHARED_FILES)
        if _shared_md_names is not None:
            shared_names.update(_shared_md_names)
        else:
            shared_dir = ROOT / "shared"
            try:
                with os.scandir(shared_dir) as it:
                    for entry in it:
                        if entry.name.endswith(".md") and entry.name != ".md":
                            is_f = (
                                _direntry_is_file_following(entry)
                                if entry.is_symlink()
                                else entry.is_file(follow_symlinks=False)
                            )
                            if is_f:
                                shared_names.add(entry.name)
            except OSError:
                pass
        if use_fast_vfs:
            assert _vfs is not None
            if "references" in _vfs.dir_rel_paths and (
                name in SHARED_CONSUMING_SKILLS
                or any(f"references/{fname}" in _vfs.file_sizes for fname in shared_names)
            ):
                for fname in sorted(shared_names):
                    rel_ref = f"references/{fname}"
                    ref_bytes = _vfs.file_sizes.get(rel_ref)
                    if ref_bytes is None:
                        continue
                    combined = non_sg_bytes + ref_bytes
                    if combined > MAX_COMBINED_BYTES:
                        errors.append(
                            f"{label}: non-Safety-gate SKILL.md ({non_sg_bytes} B) + references/{fname} "
                            f"({ref_bytes} B) = {combined} B exceeds {MAX_COMBINED_BYTES} B"
                        )
        else:
            refs_dir = skill_dir / "references"
            if refs_dir.is_dir() and (
                name in SHARED_CONSUMING_SKILLS
                or any((refs_dir / fname).is_file() for fname in shared_names)
            ):
                for fname in sorted(shared_names):
                    ref_path = refs_dir / fname
                    if not ref_path.is_file():
                        continue
                    ref_bytes = len(ref_path.read_bytes())
                    combined = non_sg_bytes + ref_bytes
                    if combined > MAX_COMBINED_BYTES:
                        errors.append(
                            f"{label}: non-Safety-gate SKILL.md ({non_sg_bytes} B) + references/{fname} "
                            f"({ref_bytes} B) = {combined} B exceeds {MAX_COMBINED_BYTES} B"
                        )
        return

    max_skill_bytes = LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS.get(
        name,
        PREVIEW_NON_DOCTOR_SKILL_BYTE_CAPS.get(name, MAX_NON_DOCTOR_SKILL_BYTES)
        if is_plugin_only
        else MAX_NON_DOCTOR_SKILL_BYTES,
    )
    max_combined_bytes = LEGACY_NON_DOCTOR_COMBINED_BYTE_CAPS.get(
        name,
        PREVIEW_NON_DOCTOR_COMBINED_BYTE_CAPS.get(name, MAX_COMBINED_BYTES)
        if is_plugin_only
        else MAX_COMBINED_BYTES,
    )
    if total_lines > MAX_NON_DOCTOR_LINES:
        errors.append(
            f"{label}: {total_lines} lines exceeds modular skill cap of {MAX_NON_DOCTOR_LINES}"
        )
    if skill_bytes > max_skill_bytes:
        errors.append(
            f"{label}: {skill_bytes} UTF-8 B exceeds skill cap of {max_skill_bytes} B"
        )
    if not linked_ref_paths and not _linked_ref_rels:
        return
    if use_fast_vfs:
        assert _vfs is not None and _vfs.skill_root is not None
        if _linked_ref_rels is not None and not linked_ref_paths:
            rel_candidates = sorted(_linked_ref_rels, key=lambda s: s.split("/"))
        else:
            skill_root = _vfs.skill_root
            refs_root = skill_root / "references"
            merged_rels = set(_linked_ref_rels) if _linked_ref_rels else set()
            for ref_path in linked_ref_paths:
                if ref_path.is_relative_to(refs_root):
                    merged_rels.add(ref_path.relative_to(skill_root).as_posix())
            rel_candidates = sorted(merged_rels, key=lambda s: s.split("/"))
        for rel_str in rel_candidates:
            ref_bytes = _vfs.file_sizes.get(rel_str)
            if ref_bytes is None:
                if rel_str in _vfs.dir_rel_paths:
                    continue
                ref_file = _vfs.skill_root / rel_str
                if not ref_file.is_file():
                    continue
                ref_bytes = len(ref_file.read_bytes())
            combined = skill_bytes + ref_bytes
            if combined > max_combined_bytes:
                errors.append(
                    f"{label}: SKILL.md ({skill_bytes} B) + {rel_str} "
                    f"({ref_bytes} B) = {combined} B exceeds {max_combined_bytes} B"
                )
        return

    refs_root = _safe_resolve(skill_dir / "references")
    resolved_skill_dir: Path | None = None
    for ref_path in sorted(linked_ref_paths):
        if not ref_path.is_file() or not ref_path.is_relative_to(refs_root):
            continue
        ref_bytes = len(ref_path.read_bytes())
        combined = skill_bytes + ref_bytes
        if combined > max_combined_bytes:
            if resolved_skill_dir is None:
                resolved_skill_dir = _safe_resolve(skill_dir)
            errors.append(
                f"{label}: SKILL.md ({skill_bytes} B) + {ref_path.relative_to(resolved_skill_dir)} "
                f"({ref_bytes} B) = {combined} B exceeds {max_combined_bytes} B"
            )


def validate_shared_references(errors: list[str]) -> None:
    ctx = _ACTIVE_VFS_CTX
    shared_dir = ROOT / "shared"
    skills_dir = ROOT / "skills"
    if ctx is not None:
        if not ctx.shared_dir_exists:
            errors.append("shared/: canonical shared directory is missing")
            return
        entries = ctx.shared_entries
    else:
        try:
            with os.scandir(shared_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            errors.append("shared/: canonical shared directory is missing")
            return

    shared_entries: list[tuple[os.DirEntry[str], bool]] = []
    manifest_entry: os.DirEntry[str] | None = None
    for entry in entries:
        if entry.name == "manifest.json":
            manifest_entry = entry
        elif entry.name.endswith(".md") and entry.name != ".md":
            is_sym = entry.is_symlink()
            is_f = (
                _direntry_is_file_following(entry)
                if is_sym
                else entry.is_file(follow_symlinks=False)
            )
            if is_f:
                shared_entries.append((entry, is_sym))

    found_names = {entry.name for entry, _ in shared_entries}
    for required in REQUIRED_SHARED_FILES:
        if required not in found_names:
            errors.append(f"shared/{required}: canonical shared file is missing")

    shared_root: Path | None = None
    for entry, is_sym in shared_entries:
        src_label = f"shared/{entry.name}"
        if is_sym:
            errors.append(f"{src_label}: canonical shared file must not be a symlink")
            continue
        with open(entry.path, "rb") as fh:
            src_bytes = fh.read()
        if len(src_bytes) > MAX_SHARED_BYTES:
            errors.append(
                f"{src_label}: {len(src_bytes)} UTF-8 B exceeds shared cap of {MAX_SHARED_BYTES} B"
            )
        src_text = src_bytes.decode("utf-8")
        if ("AKIA" in src_text or "ASIA" in src_text) and AWS_ACCESS_KEY.search(
            src_text
        ):
            errors.append(f"{src_label}: looks like a live AWS access key")
        if "--api-key" in src_text:
            errors.append(
                f"{src_label}: shared commands must not put project credentials in arguments"
            )
        src_digest_key: tuple[int, bytes] | None = (
            (len(src_text), hashlib.blake2b(src_bytes, digest_size=16).digest())
            if len(src_text) <= _MAX_CACHED_MARKDOWN_CHARS
            else None
        )
        validate_forbidden_markdown_content(
            src_text, errors, src_label, _digest_key=src_digest_key
        )
        src_path: Path | None = None
        for target in _extract_markdown_links_with_key(src_text, src_digest_key):
            if src_path is None:
                src_path = shared_dir / entry.name
            resolved = local_link_target(src_path, target)
            if resolved is None:
                continue
            if shared_root is None:
                shared_root = _safe_resolve(shared_dir)
            if not resolved.is_relative_to(shared_root):
                errors.append(
                    f"{src_label}: local link {target!r} escapes shared directory"
                )
            elif not resolved.exists():
                errors.append(f"{src_label}: local link {target!r} does not exist")

        rel_ref = f"references/{entry.name}"
        for skill_name in SHARED_CONSUMING_SKILLS:
            dest_label = f"skills/{skill_name}/references/{entry.name}"
            vfs: _SkillVFS | None = None
            if ctx is not None:
                non_sym_root = ctx.standalone_non_symlink_roots.get(skill_name)
                if non_sym_root is not None:
                    candidate_vfs = ctx.vfs_by_root.get(non_sym_root)
                    if (
                        candidate_vfs is not None
                        and candidate_vfs.frontmatter_error is None
                        and "references" not in candidate_vfs.symlink_rel_paths
                    ):
                        vfs = candidate_vfs
            if vfs is not None:
                if rel_ref in vfs.symlink_rel_paths:
                    errors.append(
                        f"{dest_label}: synced shared reference must be a regular file, not a symlink"
                    )
                elif rel_ref not in vfs.file_bytes:
                    errors.append(
                        f"{dest_label}: missing synced copy of {src_label}; run scripts/sync-shared-references.py"
                    )
                elif vfs.file_bytes[rel_ref] != src_bytes:
                    errors.append(
                        f"{dest_label}: drifted from {src_label}; run scripts/sync-shared-references.py"
                    )
            else:
                dest = skills_dir / skill_name / "references" / entry.name
                if dest.is_symlink():
                    errors.append(
                        f"{dest_label}: synced shared reference must be a regular file, not a symlink"
                    )
                elif not dest.is_file():
                    errors.append(
                        f"{dest_label}: missing synced copy of {src_label}; run scripts/sync-shared-references.py"
                    )
                elif dest.read_bytes() != src_bytes:
                    errors.append(
                        f"{dest_label}: drifted from {src_label}; run scripts/sync-shared-references.py"
                    )

    if manifest_entry is not None:
        if manifest_entry.is_symlink():
            errors.append("shared/manifest.json: sync manifest must not be a symlink")
        elif manifest_entry.is_file(follow_symlinks=False):
            try:
                with open(manifest_entry.path, "r", encoding="utf-8") as fh:
                    manifest_data = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"shared/manifest.json: unreadable: {exc}")
                return
            synced_files = (
                manifest_data.get("synced_files")
                if isinstance(manifest_data, dict)
                else None
            )
            if not isinstance(synced_files, list) or not all(
                isinstance(item, str)
                and Path(item).name == item
                and item.endswith(".md")
                for item in synced_files
            ):
                errors.append(
                    "shared/manifest.json: synced_files must be a list of .md filenames"
                )
                return
            current_names = sorted(found_names)
            stale_names = sorted(set(synced_files) - found_names)
            for stale_name in stale_names:
                for skill_name in SHARED_CONSUMING_SKILLS:
                    stale_dest = skills_dir / skill_name / "references" / stale_name
                    if stale_dest.exists() or stale_dest.is_symlink():
                        errors.append(
                            f"skills/{skill_name}/references/{stale_name}: stale synced file removed from shared/; run scripts/sync-shared-references.py"
                        )
            if sorted(synced_files) != current_names:
                errors.append(
                    "shared/manifest.json: drifted from shared/*.md; run scripts/sync-shared-references.py"
                )


def doctor_language(name: str) -> str | None:
    if name == "neatlogs-go":
        return "go"
    if name == "neatlogs-py" or name.startswith("neatlogs-py-"):
        return "python"
    if name == "neatlogs-ts" or name.startswith("neatlogs-ts-"):
        return "typescript"
    return None


def _append_public_doctor_boundary_errors_lowered(
    lowered: str, errors: list[str], label: str
) -> None:
    if _may_have_stale_doctor_phrase(lowered):
        for phrase, phrase_lower in _STALE_DOCTOR_PHRASES_LOWER:
            if phrase_lower in lowered:
                errors.append(f"{label}: contains stale Doctor guidance {phrase!r}")
    if _may_have_internal_doctor_term(lowered):
        for term, term_lower in _INTERNAL_DOCTOR_TERMS_LOWER:
            if term_lower in lowered:
                errors.append(f"{label}: exposes internal Doctor term {term!r}")


def validate_public_doctor_boundary(text: str, errors: list[str], label: str) -> None:
    _append_public_doctor_boundary_errors_lowered(text.lower(), errors, label)


def _segment_has_download_doctor_command(seg: str, seg_low: str) -> bool:
    pos = len(seg_low)
    last_doc_start = -1
    while True:
        idx = seg_low.rfind("doctor", 0, pos)
        if idx == -1:
            break
        if _DOCTOR_WORD_LOWER_RE.match(seg_low, idx) is not None:
            last_doc_start = idx
            break
        pos = idx
    if last_doc_start <= 0:
        return False
    return _DOWNLOAD_DOCTOR_RUNNER_RE.search(seg, 0, last_doc_start) is not None


def _guidance_has_download_doctor_command(guidance: str, guidance_low: str) -> bool:
    if "doctor" not in guidance_low:
        return False
    for line in guidance.split("\n"):
        if "`" in line:
            for seg in line.split("`"):
                seg_low = seg.lower()
                if "doctor" in seg_low and _segment_has_download_doctor_command(
                    seg, seg_low
                ):
                    return True
        else:
            seg_low = line.lower()
            if "doctor" in seg_low and _segment_has_download_doctor_command(
                line, seg_low
            ):
                return True
    return False


def _doctor_guidance_key(language: str, manifest_text: str) -> tuple[str, int, bytes]:
    return (
        language,
        len(manifest_text),
        hashlib.blake2b(manifest_text.encode("utf-8"), digest_size=16).digest(),
    )


def _compute_doctor_guidance_error_suffixes(
    language: str, manifest_text: str
) -> tuple[str, ...]:
    errs: list[str] = []
    n = len(manifest_text)
    sg_idx = manifest_text.find("## Safety gate")
    use_fast = (
        sg_idx != -1
        and (sg_idx == 0 or manifest_text[sg_idx - 1] == "\n")
        and sg_idx + 14 < n
        and manifest_text[sg_idx + 14] == "\n"
        and manifest_text.find("## Safety gate", sg_idx + 15) == -1
        and "## Doctor gate" not in manifest_text
    )
    if use_fast:
        h1_idx = (
            0
            if manifest_text.startswith(("# ", "#\t"))
            else manifest_text.find("\n# ", 0, sg_idx)
        )
        if h1_idx == -1 and SKILL_H1_RE.search(manifest_text, 0, sg_idx) is None:
            errs.append("Safety gate must follow the skill H1")
        body_start = sg_idx + 15
        body_end = n
        if body_start < n and manifest_text[body_start] == "#":
            p1 = body_start + 1
            if p1 < n and (
                manifest_text[p1].isspace()
                or (
                    manifest_text[p1] == "#"
                    and p1 + 1 < n
                    and manifest_text[p1 + 1].isspace()
                )
            ):
                body_end = body_start
        if body_end == n:
            pos = body_start
            while True:
                h = manifest_text.find("\n#", pos)
                if h == -1:
                    break
                p2 = h + 2
                if p2 < n:
                    c2 = manifest_text[p2]
                    if c2.isspace() or (
                        c2 == "#" and p2 + 1 < n and manifest_text[p2 + 1].isspace()
                    ):
                        body_end = h + 1
                        break
                pos = p2
        guidance = manifest_text[body_start:body_end]
    else:
        gates = list(SAFETY_GATE_HEADING_RE.finditer(manifest_text))
        if len(gates) != 1:
            return ("SDK skill must define exactly one Safety gate",)
        if DOCTOR_GATE_HEADING_RE.search(manifest_text):
            errs.append("superseded Doctor gate heading must be removed")
        first_h1 = SKILL_H1_RE.search(manifest_text)
        if first_h1 is None or first_h1.start() > gates[0].start():
            errs.append("Safety gate must follow the skill H1")
        body_match = SAFETY_GATE_BODY_RE.search(manifest_text)
        if body_match is None:
            errs.append("Safety gate body is unreadable")
            return tuple(errs)
        guidance = body_match.group("body")

    for command in (*DOCTOR_COMMANDS[language], *DOCTOR_PROBE_COMMANDS[language]):
        if command not in guidance:
            errs.append(f"Doctor guidance must use installed command {command!r}")
    guidance_low = guidance.lower()
    if _guidance_has_download_doctor_command(guidance, guidance_low):
        errs.append("Doctor guidance must not download or execute a remote CLI")
    normalized_guidance = " ".join(guidance.split()).casefold()
    for required, required_cf in _REQUIRED_DOCTOR_GUIDANCE_CASEFOLDED:
        if required_cf not in normalized_guidance:
            errs.append(f"Doctor guidance must include {required!r}")
    if language == "go":
        for required, required_cf in _REQUIRED_GO_DOCTOR_GUIDANCE_CASEFOLDED:
            if required_cf not in normalized_guidance:
                errs.append(f"Go Doctor guidance must include {required!r}")
    if "--api-key" in guidance:
        errs.append("Doctor guidance must not put credentials in arguments")
    if _may_have_stale_doctor_phrase(guidance_low):
        for phrase, phrase_lower in _STALE_DOCTOR_PHRASES_LOWER:
            if phrase_lower in guidance_low:
                errs.append(f"contains stale Doctor guidance {phrase!r}")
    if _may_have_internal_doctor_term(guidance_low):
        for term, term_lower in _INTERNAL_DOCTOR_TERMS_LOWER:
            if term_lower in guidance_low:
                errs.append(f"exposes internal Doctor term {term!r}")
    return tuple(errs)


_doctor_guidance_errors_cached = _DigestLRUCache(
    _compute_doctor_guidance_error_suffixes,
    maxsize=256,
    key_fn=_doctor_guidance_key,
)


def validate_doctor_guidance(
    name: str,
    manifest_text: str,
    errors: list[str],
    label: str,
    *,
    _digest_key: tuple[int, bytes] | None = None,
) -> None:
    language = doctor_language(name)
    if language is None:
        return
    if len(manifest_text) > _MAX_CACHED_MARKDOWN_CHARS:
        suffixes = _compute_doctor_guidance_error_suffixes(language, manifest_text)
    elif _digest_key is not None:
        suffixes = _doctor_guidance_errors_cached.call_with_key(
            (language, _digest_key[0], _digest_key[1]), language, manifest_text
        )  # type: ignore[assignment]
    else:
        suffixes = _doctor_guidance_errors_cached(language, manifest_text)  # type: ignore[assignment]
    for suffix in suffixes:
        errors.append(f"{label}: {suffix}")


def local_link_target(markdown: Path, raw_target: str) -> Path | None:
    target = _clean_local_link_path(raw_target)
    if target is None:
        return None
    return _safe_resolve(markdown.parent / target)


def _link_stays_in_plugin_skills(
    markdown: Path,
    raw_target: str,
    resolved: Path,
    *,
    plugin_skills_root: Path | None = None,
    skills_root: Path | None = None,
    _resolved_markdown_parent: Path | None = None,
) -> bool:
    target = _clean_local_link_path(raw_target)
    if target is None:
        return True
    if plugin_skills_root is None:
        plugin_skills_root = _safe_resolve(PLUGIN_SKILLS_DIR)
    md_parent = (
        _resolved_markdown_parent
        if _resolved_markdown_parent is not None
        else _safe_resolve(markdown.parent)
    )
    normalized = Path(os.path.normpath(str(md_parent / target)))
    if not normalized.is_relative_to(plugin_skills_root):
        return False
    if resolved.is_relative_to(plugin_skills_root):
        return True
    if skills_root is None:
        return SKILLS_DIR.exists() and resolved.is_relative_to(_safe_resolve(SKILLS_DIR))
    return resolved.is_relative_to(skills_root)


def _try_resolve_plugin_peer_link(
    ctx: _ValidationPassContext,
    rel_dir: str,
    clean_target: str,
) -> tuple[Path, str, str, bool] | None:
    """Fast-resolve clean ../<peer>/<rel> links inside plugin-only skills with 0 lstat syscalls."""
    if os.path.isabs(clean_target) or not _has_only_leading_parent_refs(clean_target):
        return None
    needed_ups = (rel_dir.count("/") + 2) if rel_dir else 1
    parts = [p for p in clean_target.split("/") if p and p != "."]
    ups = 0
    while ups < len(parts) and parts[ups] == "..":
        ups += 1
    if ups != needed_ups or len(parts) <= ups:
        return None
    peer_name = parts[ups]
    peer_info = ctx.plugin_entry_info.get(peer_name)
    if peer_info is None:
        return None
    _, peer_root, _, peer_in_bundle, peer_rel_root = peer_info
    if not peer_in_bundle:
        return None
    if len(parts) == ups + 1:
        return (peer_root, peer_rel_root, "", True)
    peer_vfs = (
        ctx.vfs_by_root[peer_root]
        if peer_root in ctx.vfs_by_root
        else ctx.get_or_walk_vfs(peer_root)
    )
    if (
        peer_vfs is None
        or peer_vfs.frontmatter_error is not None
        or peer_vfs.has_internal_symlinks
    ):
        return None
    peer_rel = "/".join(parts[ups + 1 :])
    exists = (
        True
        if peer_rel in peer_vfs.existing_rel_paths
        else (peer_root / peer_rel).exists()
    )
    return (peer_root, peer_rel_root, peer_rel, exists)


def validate_skill(skill_dir: Path, errors: list[str]) -> str | None:
    ctx = _ACTIVE_VFS_CTX
    use_ctx_entry = (
        ctx is not None
        and skill_dir.parent == PLUGIN_SKILLS_DIR
        and skill_dir.name in ctx.plugin_entry_info
    )
    if use_ctx_entry:
        assert ctx is not None
        _, skill_root, is_plugin_only, _, _ = ctx.plugin_entry_info[skill_dir.name]
        plugin_skills_root = ctx.plugin_skills_root
        skills_root = ctx.skills_root
        vfs = ctx.get_or_walk_vfs(skill_root)
    else:
        vfs = _walk_skill_vfs(skill_dir)
        if vfs is None:
            return None
        if vfs.frontmatter_error is not None:
            errors.append(f"{(skill_dir / 'SKILL.md').relative_to(ROOT)}: {vfs.frontmatter_error}")
            return None
        assert vfs.skill_root is not None
        skill_root = vfs.skill_root
        if ctx is not None:
            plugin_skills_root = ctx.plugin_skills_root
            skills_root = ctx.skills_root
        else:
            plugin_skills_root = (
                _safe_resolve(PLUGIN_SKILLS_DIR) if PLUGIN_SKILLS_DIR.exists() else None
            )
            skills_root = _safe_resolve(SKILLS_DIR) if SKILLS_DIR.exists() else None
        is_plugin_only = (
            not skill_dir.is_symlink()
            and plugin_skills_root is not None
            and skill_root.is_relative_to(plugin_skills_root)
        )

    if vfs is None:
        return None
    rel_dir_to_root = skill_dir.relative_to(ROOT)
    skill_rel_prefix = "" if rel_dir_to_root == Path(".") else str(rel_dir_to_root)
    label = f"{skill_rel_prefix}/SKILL.md" if skill_rel_prefix else "SKILL.md"
    if vfs.frontmatter_error is not None:
        errors.append(f"{label}: {vfs.frontmatter_error}")
        return None

    manifest_text = vfs.manifest_text
    metadata = vfs.frontmatter_meta
    assert metadata is not None
    _validate_single_line_description_text(manifest_text, errors, label)
    name = metadata.get("name", "").strip()
    description = metadata.get("description", "").strip()
    if name != skill_dir.name:
        errors.append(
            f"{label}: frontmatter name {name!r} must match directory {skill_dir.name!r}"
        )
    if not VALID_NAME.fullmatch(name):
        errors.append(f"{label}: invalid skill name {name!r}")
    if not description or description in {">", "|"}:
        errors.append(f"{label}: description is required")
    elif len(description) > 1024:
        errors.append(f"{label}: description exceeds 1024 characters")

    manifest_digest_key: tuple[int, bytes] | None = (
        (
            len(manifest_text),
            hashlib.blake2b(vfs.manifest_bytes, digest_size=16).digest(),
        )
        if len(manifest_text) <= _MAX_CACHED_MARKDOWN_CHARS
        else None
    )
    validate_doctor_guidance(
        name, manifest_text, errors, label, _digest_key=manifest_digest_key
    )
    linked_ref_paths: set[Path] = set()
    linked_ref_rels: set[str] = set()
    outside_md_links: set[str] = set()
    no_internal_symlinks = not vfs.has_internal_symlinks
    existing_rel_paths = vfs.existing_rel_paths

    for rel_posix, is_sym, is_f in vfs.entries:
        path_label = (
            f"{skill_rel_prefix}/{rel_posix}" if skill_rel_prefix else rel_posix
        )
        if is_sym:
            resolved_sym = _safe_resolve(skill_dir / rel_posix)
            if not resolved_sym.is_relative_to(skill_root):
                errors.append(
                    f"{path_label}: symlink escapes its published skill directory"
                )
        if not is_f:
            continue
        lower_name = rel_posix.lower()
        is_markdown = lower_name.endswith(".md") or lower_name.endswith(".markdown")
        is_manifest = rel_posix == "SKILL.md"
        if is_manifest:
            data = vfs.manifest_bytes
            decoded = manifest_text
        else:
            data = vfs.file_bytes[rel_posix]
            decoded = (
                data.decode("utf-8")
                if is_markdown
                else data.decode("utf-8", errors="ignore")
            )
        if ("AKIA" in decoded or "ASIA" in decoded) and AWS_ACCESS_KEY.search(decoded):
            errors.append(f"{path_label}: looks like a live AWS access key")
        if "--api-key" in decoded:
            errors.append(
                f"{path_label}: skill commands must not put project credentials in arguments"
            )
        file_digest_key: tuple[int, bytes] | None = (
            manifest_digest_key
            if is_manifest
            else (
                (len(decoded), hashlib.blake2b(data, digest_size=16).digest())
                if is_markdown and len(decoded) <= _MAX_CACHED_MARKDOWN_CHARS
                else None
            )
        )
        if file_digest_key is not None:
            stale_phrases = _find_stale_doctor_phrases_cached.call_with_key(
                file_digest_key, decoded
            )  # type: ignore[assignment]
        else:
            stale_phrases = _find_stale_doctor_phrases_uncached(decoded)
        for phrase in stale_phrases:
            errors.append(
                f"{path_label}: contains stale Doctor guidance {phrase!r}"
            )
        if not is_markdown:
            continue

        validate_forbidden_markdown_content(
            decoded,
            errors,
            path_label,
            check_cli_040=not is_plugin_only,
            _digest_key=file_digest_key,
        )
        links = _extract_markdown_links_with_key(decoded, file_digest_key)
        if not links:
            continue
        rel_dir = os.path.dirname(rel_posix)
        is_dot_md = rel_posix.endswith(".md")
        file_path: Path | None = None
        resolved_md_parent: Path | None = None

        for target in links:
            clean_target = _clean_local_link_path(target)
            if clean_target is None:
                continue

            if no_internal_symlinks and not os.path.isabs(clean_target):
                joined = f"{rel_dir}/{clean_target}" if rel_dir else clean_target
                rel_norm = os.path.normpath(joined)
                if rel_norm != ".." and not rel_norm.startswith("../"):
                    if rel_norm in existing_rel_paths:
                        if is_manifest and rel_norm.startswith("references/"):
                            linked_ref_rels.add(rel_norm)
                        continue
                    resolved_intra = (
                        skill_root if rel_norm == "." else skill_root / rel_norm
                    )
                    if not resolved_intra.exists():
                        errors.append(
                            f"{path_label}: local link {target!r} does not exist"
                        )
                    elif is_manifest and rel_norm.startswith("references/"):
                        linked_ref_rels.add(rel_norm)
                    continue

                if is_plugin_only and use_ctx_entry and ctx is not None:
                    peer_hit = _try_resolve_plugin_peer_link(ctx, rel_dir, clean_target)
                    if peer_hit is not None:
                        peer_root, peer_rel_root, peer_rel, peer_exists = peer_hit
                        if is_dot_md and peer_root != skill_root:
                            outside_md_links.add(
                                f"{peer_rel_root}/{peer_rel}"
                                if peer_rel
                                else peer_rel_root
                            )
                        if not peer_exists:
                            errors.append(
                                f"{path_label}: local link {target!r} does not exist"
                            )
                        elif (
                            is_manifest
                            and peer_root == skill_root
                            and peer_rel.startswith("references/")
                        ):
                            linked_ref_rels.add(peer_rel)
                        continue

            if file_path is None:
                file_path = skill_dir / rel_posix
            if resolved_md_parent is None and no_internal_symlinks:
                resolved_md_parent = skill_root / rel_dir if rel_dir else skill_root
            resolved = _safe_resolve(file_path.parent / clean_target)
            if ctx is not None and is_dot_md and not resolved.is_relative_to(skill_root):
                outside_md_links.add(os.path.relpath(resolved, ctx.repo_root))

            if is_plugin_only:
                if not _link_stays_in_plugin_skills(
                    file_path,
                    target,
                    resolved,
                    plugin_skills_root=plugin_skills_root,
                    skills_root=skills_root,
                    _resolved_markdown_parent=resolved_md_parent,
                ):
                    errors.append(
                        f"{path_label}: local link {target!r} escapes the unified plugin skills directory"
                    )
                elif not resolved.exists():
                    errors.append(
                        f"{path_label}: local link {target!r} does not exist"
                    )
                elif is_manifest:
                    linked_ref_paths.add(resolved)
            elif not resolved.is_relative_to(skill_root):
                errors.append(
                    f"{path_label}: local link {target!r} escapes its published skill directory"
                )
            elif not resolved.exists():
                errors.append(
                    f"{path_label}: local link {target!r} does not exist"
                )
            elif is_manifest:
                linked_ref_paths.add(resolved)

    if ctx is not None:
        ctx.outside_md_links_by_root[skill_root] = outside_md_links

    validate_skill_size_budgets(
        name,
        skill_dir,
        manifest_text,
        linked_ref_paths,
        errors,
        label,
        is_plugin_only=is_plugin_only,
        _vfs=vfs,
        _manifest_bytes_len=len(vfs.manifest_bytes),
        _shared_md_names=ctx.shared_md_names if ctx is not None else None,
        _linked_ref_rels=linked_ref_rels,
    )

    return name


def validate_plugin_metadata(skill_names: set[str], errors: list[str]) -> None:
    plugin_path = ROOT / ".claude-plugin" / "plugin.json"
    marketplace_path = ROOT / ".claude-plugin" / "marketplace.json"
    try:
        plugin = _ctx_read_json(plugin_path)
        marketplace = _ctx_read_json(marketplace_path)
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"plugin metadata is unreadable: {exc}")
        return
    assert isinstance(plugin, dict) and isinstance(marketplace, dict)

    version = str(plugin.get("version", ""))
    if not SEMVER.fullmatch(version):
        errors.append(
            f"{plugin_path.relative_to(ROOT)}: version {version!r} is not x.y.z"
        )

    plugins = marketplace.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        errors.append(
            f"{marketplace_path.relative_to(ROOT)}: plugins must be a non-empty array"
        )
        return

    seen: set[str] = set()
    for entry in plugins:
        if not isinstance(entry, dict):
            errors.append(
                f"{marketplace_path.relative_to(ROOT)}: plugin entry must be an object"
            )
            continue
        name = str(entry.get("name", ""))
        if name in seen:
            errors.append(
                f"{marketplace_path.relative_to(ROOT)}: duplicate plugin {name!r}"
            )
        seen.add(name)
        expected_version = version
        if name == "neatlogs":
            source = ROOT / "plugins" / "neatlogs"
            manifest_path = source / ".claude-plugin" / "plugin.json"
            try:
                manifest = _ctx_read_json(manifest_path)
                assert isinstance(manifest, dict)
                expected_version = str(manifest.get("version", ""))
            except (OSError, json.JSONDecodeError) as exc:
                errors.append(f"neatlogs plugin manifest is unreadable: {exc}")
                continue
            if not SEMVER.fullmatch(expected_version):
                errors.append(f"neatlogs plugin version {expected_version!r} is not x.y.z")
            if (
                entry.get("source") != "./plugins/neatlogs"
                or not {"setup", "verify"} <= skill_names
                or not (source / ".mcp.json").is_file()
            ):
                errors.append("neatlogs plugin must bundle the shared skills, setup, verify and MCP")
        elif name not in skill_names:
            errors.append(
                f"{marketplace_path.relative_to(ROOT)}: plugin {name!r} has no skill directory"
            )
        if str(entry.get("version", "")) != expected_version:
            errors.append(
                f"{marketplace_path.relative_to(ROOT)}: plugin {name!r} version must equal {expected_version}"
            )


def validate_doctor_result_semantics(
    result: dict, errors: list[str], label: str
) -> None:
    checks = result.get("checks", [])
    failed = [
        check
        for check in checks
        if isinstance(check, dict) and check.get("status") == "fail"
    ]
    warned = [
        check
        for check in checks
        if isinstance(check, dict) and check.get("status") == "warn"
    ]
    unknown = [
        check
        for check in checks
        if isinstance(check, dict) and check.get("status") == "unknown"
    ]
    expected_failure = failed[0].get("reason_code") if failed else None
    if result.get("first_failure") != expected_failure:
        errors.append(f"{label}: first_failure must match first failed check")
    status = result.get("status")
    if status == "pass" and (failed or warned or unknown):
        errors.append(f"{label}: pass can contain only passing checks")
    elif status == "warn" and (failed or not warned):
        errors.append(f"{label}: warn requires warnings and no failed checks")
    elif status == "fail" and not failed:
        errors.append(f"{label}: fail requires a failed check")
    for check in checks:
        details = check.get("details") if isinstance(check, dict) else None
        if details is not None and (
            not isinstance(details, dict)
            or any(
                value is not None
                and (
                    not isinstance(value, (str, int, float, bool))
                    or (
                        isinstance(value, float)
                        and not math.isfinite(value)
                    )
                )
                for value in details.values()
            )
        ):
            errors.append(
                f"{label}: check details must contain sanitized primitive values only"
            )
    if result.get("mode") == "probe" and status == "pass":
        probe = result.get("probe", {})
        capture = result.get("capture", {})
        required_true = (
            "visible",
            "finalized",
            "hierarchy_valid",
            "attributes_valid",
            "input_output_valid",
            "metadata_valid",
            "typed_tokens_valid",
        )
        if (
            capture.get("span_count") != 4
            or probe.get("readback_span_count") != 4
            or probe.get("meaningful_root_count") != 1
            or probe.get("duplicate_span_count") != 0
            or probe.get("readback_trace_id") != capture.get("trace_id")
            or any(probe.get(field) is not True for field in required_true)
        ):
            errors.append(
                f"{label}: passing probe must prove the exact four-span trace"
            )


# Draft 2020-12 meta-schema walks and self-contained schema/fixture validations depend
# solely on raw JSON bytes. Bounded LRU digest sets avoid repeating identical checks
# in-process while capping memory and never caching failures.
_MAX_PASSED_SCHEMA_DIGESTS = 64
_MAX_PASSED_SCHEMA_FIXTURE_DIGESTS = 256
_MAX_COMPILED_SCHEMA_CLOSURES = 16
_PASSED_SCHEMA_DIGESTS: OrderedDict[str, None] = OrderedDict()
_TELEMETRY_SCHEMA_DIGESTS_PASSED = _PASSED_SCHEMA_DIGESTS
_PASSED_SCHEMA_FIXTURE_DIGESTS: OrderedDict[tuple[str, str], None] = OrderedDict()
_COMPILED_SCHEMA_CLOSURES: OrderedDict[str, object] = OrderedDict()
_RAW_TO_VALIDATION_SCHEMA_DIGESTS: OrderedDict[str, str] = OrderedDict()
_PASSED_SCHEMA_JSON: OrderedDict[str, dict] = OrderedDict()

_LAZY_DRAFT202012_VALIDATOR = None
_LAZY_OFFLINE_REGISTRY = None
_UNCOMPILED = object()
_SIMPLE_SCHEMA_TYPES = frozenset("array boolean integer null number object string".split())
_CONCRETE_JSON_TYPES = (dict, list, str, int, float, bool, type(None))
_SCALAR_JSON_TYPES = (str, int, float, bool, type(None))
_STD_JSON_NON_NUM = (bool, str, list, dict, type(None))
_BUCKET_TO_TYPES = {
    "null": (type(None),),
    "boolean": (bool,),
    "number": (int, float),
    "string": (str,),
    "array": (list,),
    "object": (dict,),
}
_META_ID_RE = re.compile(r"^[^#]*#?$")
_META_ANCHOR_RE = re.compile(r"^[A-Za-z_][-A-Za-z0-9._]*$")
_META_BAILOUT_KEYS = frozenset(
    "$vocabulary $dynamicAnchor $dynamicRef $recursiveAnchor $recursiveRef dependencies".split()
)
_META_SINGLE_SUBSCHEMA_KEYS = frozenset(
    "items contains additionalProperties propertyNames if then else not "
    "unevaluatedItems unevaluatedProperties contentSchema".split()
)
_META_NONEMPTY_SCHEMA_ARRAY_KEYS = frozenset("allOf anyOf oneOf prefixItems".split())
_META_NONNEG_INT_KEYS = frozenset(
    "maxLength minLength maxItems minItems maxContains minContains maxProperties minProperties".split()
)
_META_NUM_KEYS = frozenset("maximum exclusiveMaximum minimum exclusiveMinimum".split())
_META_BOOL_KEYS = frozenset("uniqueItems deprecated readOnly writeOnly".split())
_META_STR_KEYS = frozenset(
    "$comment title description format contentEncoding contentMediaType".split()
)
_PURE_REF_ALLOWED_KEYS = frozenset("$ref $comment title description".split())
_SUPPORTED_COMPILE_KEYS = frozenset(
    "$schema $id $defs $comment title description default deprecated readOnly writeOnly "
    "examples format contentEncoding contentMediaType contentSchema then else minContains "
    "maxContains $ref type const enum minimum maximum exclusiveMinimum exclusiveMaximum "
    "multipleOf minLength maxLength pattern minItems maxItems uniqueItems prefixItems items "
    "contains minProperties maxProperties required dependentRequired dependentSchemas "
    "propertyNames properties patternProperties additionalProperties allOf anyOf oneOf not if".split()
)


def _get_draft202012_validator():
    global _LAZY_DRAFT202012_VALIDATOR
    if _LAZY_DRAFT202012_VALIDATOR is None:
        from jsonschema import Draft202012Validator as _V

        _LAZY_DRAFT202012_VALIDATOR = _V
    return _LAZY_DRAFT202012_VALIDATOR


def _get_offline_registry():
    global _LAZY_OFFLINE_REGISTRY
    if _LAZY_OFFLINE_REGISTRY is None:
        import referencing

        _LAZY_OFFLINE_REGISTRY = referencing.Registry()
    return _LAZY_OFFLINE_REGISTRY


def __getattr__(name: str):
    if name == "Draft202012Validator":
        return _get_draft202012_validator()
    if name == "unquote":
        from urllib.parse import unquote as _uq

        return _uq
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _lru_contains(cache: OrderedDict, key: object) -> bool:
    if key not in cache:
        return False
    cache.move_to_end(key)
    return True


def _lru_record(cache: OrderedDict, key: object, maxsize: int) -> None:
    cache[key] = None
    cache.move_to_end(key)
    while len(cache) > maxsize:
        cache.popitem(last=False)


def _lru_get(cache: OrderedDict, key: object, default: object = _UNCOMPILED) -> object:
    if key not in cache:
        return default
    cache.move_to_end(key)
    return cache[key]


def _lru_put(cache: OrderedDict, key: object, value: object, maxsize: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > maxsize:
        cache.popitem(last=False)


@functools.lru_cache(maxsize=512)
def _compile_cached_regex(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error:
        return None


def _is_json_int(x: object) -> bool:
    tx = type(x)
    if tx is int:
        return True
    if tx is float:
        return x.is_integer()
    return not isinstance(x, bool) and (
        isinstance(x, int) or (isinstance(x, float) and x.is_integer())
    )


def _is_json_num(x: object) -> bool:
    tx = type(x)
    if tx is int or tx is float:
        return True
    if isinstance(x, _STD_JSON_NON_NUM):
        return False
    import numbers

    return isinstance(x, numbers.Number)


def _is_finite_schema_num(val: object) -> bool:
    return not isinstance(val, bool) and (
        isinstance(val, int) or (isinstance(val, float) and math.isfinite(val))
    )


def _is_non_neg_schema_int(val: object) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return val >= 0
    return isinstance(val, float) and math.isfinite(val) and val.is_integer() and val >= 0


def _is_unique_str_array(val: object) -> bool:
    return (
        isinstance(val, list)
        and all(isinstance(item, str) for item in val)
        and len(set(val)) == len(val)
    )


def _fast_is_valid_draft202012_schema(schema: object, _depth: int = 0) -> bool:
    """Return True only when ``schema`` is provably valid under Draft 2020-12."""
    if _depth > 128:
        return False
    if isinstance(schema, bool):
        return True
    if not isinstance(schema, dict):
        return False
    nd = _depth + 1
    for k, v in schema.items():
        if not isinstance(k, str) or k in _META_BAILOUT_KEYS:
            return False
        if k in _META_STR_KEYS:
            ok = isinstance(v, str)
        elif k in _META_BOOL_KEYS:
            ok = isinstance(v, bool)
        elif k in _META_NONNEG_INT_KEYS:
            ok = _is_non_neg_schema_int(v)
        elif k in _META_NUM_KEYS:
            ok = _is_finite_schema_num(v)
        elif k == "multipleOf":
            ok = _is_finite_schema_num(v) and v > 0
        elif k == "type":
            ok = (v in _SIMPLE_SCHEMA_TYPES if isinstance(v, str) else False) or (
                isinstance(v, list)
                and bool(v)
                and all(isinstance(t, str) and t in _SIMPLE_SCHEMA_TYPES for t in v)
                and len(set(v)) == len(v)
            )
        elif k == "pattern":
            ok = isinstance(v, str) and _compile_cached_regex(v) is not None
        elif k == "required":
            ok = _is_unique_str_array(v)
        elif k == "dependentRequired":
            ok = isinstance(v, dict) and all(
                isinstance(dk, str) and _is_unique_str_array(dv) for dk, dv in v.items()
            )
        elif k in ("const", "default"):
            ok = True
        elif k in ("enum", "examples"):
            ok = isinstance(v, list)
        elif k in _META_SINGLE_SUBSCHEMA_KEYS:
            ok = _fast_is_valid_draft202012_schema(v, nd)
        elif k in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            ok = (
                isinstance(v, list)
                and bool(v)
                and all(_fast_is_valid_draft202012_schema(el, nd) for el in v)
            )
        elif k in ("properties", "$defs", "definitions", "dependentSchemas"):
            ok = isinstance(v, dict) and all(
                isinstance(pk, str) and _fast_is_valid_draft202012_schema(pv, nd)
                for pk, pv in v.items()
            )
        elif k == "patternProperties":
            ok = isinstance(v, dict) and all(
                isinstance(pk, str)
                and _compile_cached_regex(pk) is not None
                and _fast_is_valid_draft202012_schema(pv, nd)
                for pk, pv in v.items()
            )
        elif k == "$id":
            ok = (
                isinstance(v, str)
                and not any(ch.isspace() for ch in v)
                and _META_ID_RE.search(v) is not None
            )
        elif k == "$schema":
            ok = isinstance(v, str) and "://" in v and not any(ch.isspace() for ch in v)
        elif k == "$ref":
            ok = isinstance(v, str) and not any(ch.isspace() for ch in v)
        elif k == "$anchor":
            ok = (
                isinstance(v, str)
                and "\n" not in v
                and _META_ANCHOR_RE.search(v) is not None
            )
        else:
            ok = k.startswith("x-")
        if not ok:
            return False
    return True


def _is_valid_schema_keyword_leaf(k: str, v: object) -> bool | None:
    """Return True/False for non-recursive Draft 2020-12 keywords, or None if recursive/unknown."""
    if k in _META_STR_KEYS:
        return isinstance(v, str)
    if k in _META_BOOL_KEYS:
        return isinstance(v, bool)
    if k in _META_NONNEG_INT_KEYS:
        return _is_non_neg_schema_int(v)
    if k in _META_NUM_KEYS:
        return _is_finite_schema_num(v)
    if k == "multipleOf":
        return _is_finite_schema_num(v) and v > 0  # type: ignore[operator]
    if k == "type":
        return (v in _SIMPLE_SCHEMA_TYPES if isinstance(v, str) else False) or (
            isinstance(v, list)
            and bool(v)
            and all(isinstance(t, str) and t in _SIMPLE_SCHEMA_TYPES for t in v)
            and len(set(v)) == len(v)
        )
    if k == "pattern":
        return isinstance(v, str) and _compile_cached_regex(v) is not None
    if k == "required":
        return _is_unique_str_array(v)
    if k in ("const", "default"):
        return True
    if k in ("enum", "examples"):
        return isinstance(v, list)
    if k == "$id":
        return (
            isinstance(v, str)
            and not any(ch.isspace() for ch in v)
            and _META_ID_RE.search(v) is not None
        )
    if k == "$schema":
        return isinstance(v, str) and "://" in v and not any(ch.isspace() for ch in v)
    if k == "$ref":
        return isinstance(v, str) and not any(ch.isspace() for ch in v)
    if k == "$anchor":
        return (
            isinstance(v, str)
            and "\n" not in v
            and _META_ANCHOR_RE.search(v) is not None
        )
    return None


def _prune_valid_subschemas(schema: dict, _depth: int = 0) -> dict:
    """Prune provably valid sibling Draft 2020-12 keywords/subschemas while preserving SchemaError parity."""
    if _depth > 128:
        return schema
    nd = _depth + 1
    out: dict[object, object] = {}
    for k, v in schema.items():
        if not isinstance(k, str) or k in _META_BAILOUT_KEYS:
            out[k] = v
            continue
        leaf_ok = _is_valid_schema_keyword_leaf(k, v)
        if leaf_ok is not None:
            if not leaf_ok:
                out[k] = v
            continue
        if k == "dependentRequired":
            if not isinstance(v, dict):
                out[k] = v
            else:
                bad_dep = {
                    dk: dv
                    for dk, dv in v.items()
                    if not (isinstance(dk, str) and _is_unique_str_array(dv))
                }
                if len(bad_dep) == 1:
                    out[k] = bad_dep
                elif len(bad_dep) >= 2:
                    out[k] = {
                        dk: (bad_dep[dk] if dk in bad_dep else []) for dk in v
                    }
            continue
        if k in _META_SINGLE_SUBSCHEMA_KEYS:
            if not _fast_is_valid_draft202012_schema(v, nd):
                out[k] = _prune_valid_subschemas(v, nd) if isinstance(v, dict) else v
            continue
        if k in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            if not isinstance(v, list) or not v:
                out[k] = v
            else:
                el_valid = [_fast_is_valid_draft202012_schema(el, nd) for el in v]
                if not all(el_valid):
                    out[k] = [
                        True
                        if ok
                        else (
                            _prune_valid_subschemas(el, nd)
                            if isinstance(el, dict)
                            else el
                        )
                        for el, ok in zip(v, el_valid)
                    ]
            continue
        if k in ("properties", "$defs", "definitions", "dependentSchemas"):
            if not isinstance(v, dict):
                out[k] = v
            else:
                bad_map: dict[object, object] = {}
                for pk, pv in v.items():
                    if isinstance(pk, str) and _fast_is_valid_draft202012_schema(
                        pv, nd
                    ):
                        continue
                    bad_map[pk] = (
                        _prune_valid_subschemas(pv, nd) if isinstance(pv, dict) else pv
                    )
                if len(bad_map) == 1:
                    out[k] = bad_map
                elif len(bad_map) >= 2:
                    out[k] = {
                        pk: (bad_map[pk] if pk in bad_map else True) for pk in v
                    }
            continue
        if k == "patternProperties":
            if not isinstance(v, dict):
                out[k] = v
            else:
                bad_pat: dict[object, object] = {}
                for pk, pv in v.items():
                    pk_ok = (
                        isinstance(pk, str) and _compile_cached_regex(pk) is not None
                    )
                    pv_ok = _fast_is_valid_draft202012_schema(pv, nd)
                    if pk_ok and pv_ok:
                        continue
                    if pv_ok:
                        bad_pat[pk] = True
                    else:
                        bad_pat[pk] = (
                            _prune_valid_subschemas(pv, nd)
                            if isinstance(pv, dict)
                            else pv
                        )
                if len(bad_pat) == 1:
                    out[k] = bad_pat
                elif len(bad_pat) >= 2:
                    out[k] = {
                        pk: (bad_pat[pk] if pk in bad_pat else True) for pk in v
                    }
            continue
        if not k.startswith("x-"):
            out[k] = v
    return out


def _fast_check_schema(schema: object) -> None:
    if not _fast_is_valid_draft202012_schema(schema):
        target = (
            _prune_valid_subschemas(schema) if isinstance(schema, dict) else schema
        )
        _get_draft202012_validator().check_schema(target)


def _always_true(_x: object) -> bool:
    return True


def _always_false(_x: object) -> bool:
    return False


def _fast_json_value(x: object) -> bool:
    tx = type(x)
    if tx in _SCALAR_JSON_TYPES:
        return True
    if tx is dict:
        for v in x.values():
            if type(v) not in _SCALAR_JSON_TYPES and not _fast_json_value(v):
                return False
        return True
    if tx is list:
        for el in x:
            if type(el) not in _SCALAR_JSON_TYPES and not _fast_json_value(el):
                return False
        return True
    if isinstance(x, (str, bool)) or _is_json_num(x):
        return True
    if isinstance(x, dict):
        return all(_fast_json_value(v) for v in x.values())
    if isinstance(x, list):
        return all(_fast_json_value(el) for el in x)
    return False


def _is_recursive_json_value_def(node: object, def_name: str) -> bool:
    if not isinstance(node, dict):
        return False
    core = {k: v for k, v in node.items() if k not in ("$comment", "title", "description")}
    comb = core.get("oneOf") if core.keys() == {"oneOf"} else core.get("anyOf") if core.keys() == {"anyOf"} else None
    if not isinstance(comb, list) or len(comb) != 6:
        return False
    self_ref = {"$ref": f"#/$defs/{def_name}"}
    expected = [
        {"type": "null"},
        {"type": "boolean"},
        {"type": "number"},
        {"type": "string"},
        {"type": "array", "items": self_ref},
        {"type": "object", "additionalProperties": self_ref},
    ]
    cleaned = [
        {k: v for k, v in arm.items() if k not in ("$comment", "title", "description")}
        for arm in comb
        if isinstance(arm, dict)
    ]
    return len(cleaned) == 6 and all(req in cleaned for req in expected)


def _json_equal(one: object, two: object) -> bool:
    if one is two:
        return True
    t1, t2 = type(one), type(two)
    if t1 is bool or t2 is bool:
        return t1 is t2 and one == two
    if t1 is str or t2 is str:
        return isinstance(one, str) and isinstance(two, str) and one == two
    if isinstance(one, list) and isinstance(two, list):
        return len(one) == len(two) and all(_json_equal(a, b) for a, b in zip(one, two))
    if isinstance(one, dict) and isinstance(two, dict):
        return (
            len(one) == len(two)
            and one.keys() == two.keys()
            and all(_json_equal(one[k], two[k]) for k in one)
        )
    return not (isinstance(one, bool) or isinstance(two, bool)) and one == two


def _uniq_key(val: object) -> object:
    if val is None:
        return ("n", None)
    if isinstance(val, bool):
        return ("b", val)
    if isinstance(val, (int, float)):
        return ("nan", id(val)) if (isinstance(val, float) and math.isnan(val)) else ("d", val)
    if isinstance(val, str):
        return ("s", val)
    if isinstance(val, list):
        return ("a", tuple(_uniq_key(el) for el in val))
    if isinstance(val, dict) and all(isinstance(k, str) for k in val):
        return ("o", tuple((k, _uniq_key(val[k])) for k in sorted(val)))
    raise TypeError


def _json_uniq(seq: list) -> bool:
    if len(seq) <= 1:
        return True
    try:
        seen = set()
        for item in seq:
            key = _uniq_key(item)
            if key in seen:
                return False
            seen.add(key)
        return True
    except TypeError:
        prior: list[object] = []
        for item in seq:
            if any(_json_equal(prev, item) for prev in prior):
                return False
            prior.append(item)
        return True


def _check_type_predicate(ts: str | list[str]):
    if isinstance(ts, str):
        if ts == "string":
            return lambda x: isinstance(x, str)
        if ts == "object":
            return lambda x: isinstance(x, dict)
        if ts == "array":
            return lambda x: isinstance(x, list)
        if ts == "boolean":
            return lambda x: isinstance(x, bool)
        if ts == "null":
            return lambda x: x is None
        return _is_json_int if ts == "integer" else _is_json_num
    preds = tuple(_check_type_predicate(t) for t in ts)
    return lambda x, _p=preds: any(fn(x) for fn in _p)


def _inferred_type_buckets(
    sub: object, root_defs: dict[str, object], depth: int = 0
) -> set[str] | None:
    if depth > 8 or not isinstance(sub, dict):
        return None
    if "type" in sub:
        tv = sub["type"]
        raw = {tv} if isinstance(tv, str) else set(tv)
        return {"number" if t in ("integer", "number") else t for t in raw}
    if "const" in sub:
        c = sub["const"]
        for py_t, b in (
            (type(None), "null"),
            (bool, "boolean"),
            ((int, float), "number"),
            (str, "string"),
            (list, "array"),
            (dict, "object"),
        ):
            if isinstance(c, py_t):
                return {b}
    ref = sub.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/") and ref[8:] in root_defs:
        return _inferred_type_buckets(root_defs[ref[8:]], root_defs, depth + 1)
    return None


def _build_discriminator_one_of(
    one_subs: list[object], one_fns: list[object], root_defs: dict[str, object]
):
    resolved: list[dict[str, object]] = []
    for sub in one_subs:
        cur = sub
        for _ in range(4):
            if (
                isinstance(cur, dict)
                and "$ref" in cur
                and cur.keys() <= _PURE_REF_ALLOWED_KEYS
                and isinstance(cur["$ref"], str)
                and cur["$ref"].startswith("#/$defs/")
            ):
                cur = root_defs.get(cur["$ref"][8:])
            else:
                break
        if (
            not isinstance(cur, dict)
            or cur.get("type") != "object"
            or not isinstance(cur.get("required"), list)
            or not isinstance(cur.get("properties"), dict)
        ):
            return None
        resolved.append(cur)
    if not resolved:
        return None
    common = set(resolved[0]["required"]) & set(resolved[0]["properties"].keys())  # type: ignore[index]
    for r in resolved[1:]:
        common &= set(r["required"]) & set(r["properties"].keys())  # type: ignore[index]
    for disc_key in sorted(common):
        table: dict[str, object] = {}
        ok = True
        for r, fn in zip(resolved, one_fns):
            prop = r["properties"].get(disc_key)  # type: ignore[union-attr]
            if not isinstance(prop, dict):
                ok = False
                break
            if "const" in prop and type(prop["const"]) is str:
                vals = (prop["const"],)
            elif "enum" in prop and prop["enum"] and all(type(v) is str for v in prop["enum"]):
                vals = tuple(prop["enum"])
            else:
                ok = False
                break
            if any(v in table for v in vals):
                ok = False
                break
            for v in vals:
                table[v] = fn
        if ok and table:

            def _disc_check(x: object, _k: str = disc_key, _t: dict = table) -> bool:
                if not isinstance(x, dict):
                    return False
                dv = x.get(_k)
                if not isinstance(dv, str):
                    return False
                fn = _t.get(dv)
                return fn is not None and fn(x)  # type: ignore[operator]

            return _disc_check
    return None


def _compile_fast_draft202012(schema: object, *, _prevalidated: bool = False):
    """Compile self-contained Draft 2020-12 ``schema`` into a fast bool closure."""
    if not _prevalidated and not _fast_is_valid_draft202012_schema(schema):
        return None
    if isinstance(schema, bool):
        return _always_true if schema else _always_false
    if not isinstance(schema, dict):
        return None
    if schema.get("$schema") not in (
        None,
        "https://json-schema.org/draft/2020-12/schema",
        "https://json-schema.org/draft/2020-12/schema#",
    ):
        return None
    raw_defs = schema.get("$defs")
    root_defs: dict[str, object] = raw_defs if isinstance(raw_defs, dict) else {}
    root_slot: list[object] = [None]
    def_slots: dict[str, list[object]] = {}

    def _compile_ref(ref: str):
        if ref == "#":
            return root_slot[0] or (lambda x, _s=root_slot: _s[0](x))
        if not ref.startswith("#/$defs/"):
            return None
        dn = ref[8:]
        if "/" in dn or "~" in dn or "%" in dn or dn not in root_defs:
            return None
        if dn in def_slots:
            s = def_slots[dn]
            return s[0] or (lambda x, _s=s: _s[0](x))
        slot: list[object] = [None]
        def_slots[dn] = slot
        if _is_recursive_json_value_def(root_defs[dn], dn):
            slot[0] = _fast_json_value
            return _fast_json_value
        c_def = _compile_node(root_defs[dn], is_root=False)
        if c_def is None:
            return None
        slot[0] = c_def
        return c_def

    def _compile_node(node: object, *, is_root: bool):
        if isinstance(node, bool):
            return _always_true if node else _always_false
        if not isinstance(node, dict):
            return None
        if not is_root and ("$id" in node or "$schema" in node or "$defs" in node):
            return None
        if any(k not in _SUPPORTED_COMPILE_KEYS and not k.startswith("x-") for k in node):
            return None

        checks = []
        closed_obj = False
        if (
            node.get("type") == "object"
            and node.get("additionalProperties") is False
            and "patternProperties" not in node
        ):
            pm = node.get("properties", {})
            req_s = frozenset(node.get("required", ()))
            all_s = frozenset(pm.keys())
            if req_s <= all_s:
                cps = []
                for pk, pv in pm.items():
                    pf = _compile_node(pv, is_root=False)
                    if pf is None:
                        return None
                    if pf is not _always_true:
                        cps.append((pk, pf))
                closed_obj = True
                if req_s == all_s:
                    pt = tuple(cps)
                    checks.append(
                        lambda x, _ks=all_s, _ps=pt: isinstance(x, dict)
                        and x.keys() == _ks
                        and all(fn(x[k]) for k, fn in _ps)
                    )
                else:
                    rp = tuple((pk, fn) for pk, fn in cps if pk in req_s)
                    op = tuple((pk, fn) for pk, fn in cps if pk not in req_s)
                    checks.append(
                        lambda x, _rq=req_s, _al=all_s, _rp=rp, _op=op: isinstance(x, dict)
                        and (_rq <= x.keys() <= _al)
                        and all(fn(x[k]) for k, fn in _rp)
                        and all(fn(x[k]) for k, fn in _op if k in x)
                    )

        if "$ref" in node:
            rf = _compile_ref(node["$ref"])
            if rf is None:
                return None
            if rf is not _always_true:
                checks.append(rf)
        if not closed_obj and "type" in node:
            checks.append(_check_type_predicate(node["type"]))
        if "const" in node:
            cv = node["const"]
            if cv is None:
                checks.append(lambda x: x is None)
            elif isinstance(cv, bool):
                checks.append(lambda x, _c=cv: isinstance(x, bool) and x == _c)
            elif isinstance(cv, str):
                checks.append(lambda x, _c=cv: isinstance(x, str) and x == _c)
            elif type(cv) in (int, float):
                checks.append(lambda x, _c=cv: _is_json_num(x) and x == _c)
            else:
                checks.append(lambda x, _c=cv: _json_equal(x, _c))
        if "enum" in node:
            ev = node["enum"]
            if ev and all(type(v) is str for v in ev):
                ss = frozenset(ev)
                checks.append(lambda x, _s=ss: isinstance(x, str) and x in _s)
            else:
                vt = tuple(ev)
                checks.append(lambda x, _vs=vt: any(_json_equal(x, v) for v in _vs))

        if "minimum" in node:
            checks.append(lambda x, _m=node["minimum"]: (not _is_json_num(x)) or not (x < _m))
        if "maximum" in node:
            checks.append(lambda x, _m=node["maximum"]: (not _is_json_num(x)) or not (x > _m))
        if "exclusiveMinimum" in node:
            checks.append(
                lambda x, _m=node["exclusiveMinimum"]: (not _is_json_num(x)) or not (x <= _m)
            )
        if "exclusiveMaximum" in node:
            checks.append(
                lambda x, _m=node["exclusiveMaximum"]: (not _is_json_num(x)) or not (x >= _m)
            )
        if "multipleOf" in node:
            div = node["multipleOf"]
            if isinstance(div, float):

                def _mult_f(x: object, _d: float = div) -> bool:
                    if not _is_json_num(x):
                        return True
                    q = x / _d
                    return int(q) == q

                checks.append(_mult_f)
            else:
                checks.append(lambda x, _d=div: (not _is_json_num(x)) or (x % _d) == 0)

        if "minLength" in node and int(node["minLength"]) > 0:
            checks.append(
                lambda x, _n=int(node["minLength"]): (not isinstance(x, str)) or len(x) >= _n
            )
        if "maxLength" in node:
            checks.append(
                lambda x, _n=int(node["maxLength"]): (not isinstance(x, str)) or len(x) <= _n
            )
        if "pattern" in node:
            rx = _compile_cached_regex(node["pattern"])
            if rx is None:
                return None
            checks.append(lambda x, _rx=rx: (not isinstance(x, str)) or _rx.search(x) is not None)

        if "minItems" in node and int(node["minItems"]) > 0:
            checks.append(
                lambda x, _n=int(node["minItems"]): (not isinstance(x, list)) or len(x) >= _n
            )
        if "maxItems" in node:
            checks.append(
                lambda x, _n=int(node["maxItems"]): (not isinstance(x, list)) or len(x) <= _n
            )
        if node.get("uniqueItems") is True:
            checks.append(lambda x: (not isinstance(x, list)) or _json_uniq(x))

        plen = 0
        if "prefixItems" in node:
            pfs = [_compile_node(ps, is_root=False) for ps in node["prefixItems"]]
            if any(f is None for f in pfs):
                return None
            plen = len(pfs)
            checks.append(
                lambda x, _pf=tuple(pfs): (not isinstance(x, list))
                or all(fn(el) for fn, el in zip(_pf, x))
            )
        if "items" in node:
            isub = node["items"]
            if isub is False:
                checks.append(lambda x, _p=plen: (not isinstance(x, list)) or len(x) <= _p)
            elif isub is not True:
                ifn = _compile_node(isub, is_root=False)
                if ifn is None:
                    return None
                if ifn is not _always_true:
                    checks.append(
                        (lambda x, _fn=ifn: (not isinstance(x, list)) or all(_fn(el) for el in x))
                        if plen == 0
                        else (
                            lambda x, _fn=ifn, _p=plen: (not isinstance(x, list))
                            or all(_fn(x[i]) for i in range(_p, len(x)))
                        )
                    )
        if "contains" in node:
            cfn = _compile_node(node["contains"], is_root=False)
            if cfn is None:
                return None
            min_c = int(node.get("minContains", 1))
            max_c = int(node["maxContains"]) if "maxContains" in node else None

            def _contains_fn(x: object, _fn=cfn, _min=min_c, _max=max_c) -> bool:
                if not isinstance(x, list):
                    return True
                cnt = 0
                for el in x:
                    if _fn(el):
                        cnt += 1
                        if _max is not None and cnt > _max:
                            return False
                        if _max is None and cnt >= _min:
                            return True
                return cnt >= _min and (_max is None or cnt <= _max)

            checks.append(_contains_fn)

        if "minProperties" in node and int(node["minProperties"]) > 0:
            checks.append(
                lambda x, _n=int(node["minProperties"]): (not isinstance(x, dict)) or len(x) >= _n
            )
        if "maxProperties" in node:
            checks.append(
                lambda x, _n=int(node["maxProperties"]): (not isinstance(x, dict)) or len(x) <= _n
            )
        if not closed_obj and "required" in node and node["required"]:
            checks.append(
                lambda x, _r=tuple(node["required"]): (not isinstance(x, dict))
                or all(k in x for k in _r)
            )
        if "dependentRequired" in node:
            dr = tuple((dk, tuple(dv)) for dk, dv in node["dependentRequired"].items() if dv)
            if dr:
                checks.append(
                    lambda x, _dr=dr: (not isinstance(x, dict))
                    or all(all(rk in x for rk in deps) for dk, deps in _dr if dk in x)
                )
        if "dependentSchemas" in node:
            ds = []
            for dk, dv in node["dependentSchemas"].items():
                dfn = _compile_node(dv, is_root=False)
                if dfn is None:
                    return None
                if dfn is not _always_true:
                    ds.append((dk, dfn))
            if ds:
                checks.append(
                    lambda x, _ds=tuple(ds): (not isinstance(x, dict))
                    or all(fn(x) for dk, fn in _ds if dk in x)
                )
        if "propertyNames" in node:
            pnf = _compile_node(node["propertyNames"], is_root=False)
            if pnf is None:
                return None
            if pnf is not _always_true:
                checks.append(lambda x, _fn=pnf: (not isinstance(x, dict)) or all(_fn(k) for k in x))

        if not closed_obj:
            pm = node.get("properties")
            if isinstance(pm, dict) and pm:
                pl = []
                for pk, pv in pm.items():
                    pf = _compile_node(pv, is_root=False)
                    if pf is None:
                        return None
                    if pf is not _always_true:
                        pl.append((pk, pf))
                if pl:
                    checks.append(
                        lambda x, _pt=tuple(pl): (not isinstance(x, dict))
                        or all(fn(x[k]) for k, fn in _pt if k in x)
                    )
            patm = node.get("patternProperties")
            prxs: tuple[re.Pattern[str], ...] = ()
            if isinstance(patm, dict) and patm:
                patl, rxl = [], []
                for pk, pv in patm.items():
                    rx = _compile_cached_regex(pk)
                    pf = _compile_node(pv, is_root=False)
                    if rx is None or pf is None:
                        return None
                    rxl.append(rx)
                    if pf is not _always_true:
                        patl.append((rx, pf))
                prxs = tuple(rxl)
                if patl:
                    checks.append(
                        lambda x, _pp=tuple(patl): (not isinstance(x, dict))
                        or all(fn(v) for rx, fn in _pp for k, v in x.items() if rx.search(k))
                    )
            if "additionalProperties" in node:
                ap = node["additionalProperties"]
                kk = frozenset(pm.keys()) if isinstance(pm, dict) else frozenset()
                if ap is False:
                    checks.append(
                        (lambda x, _kk=kk: (not isinstance(x, dict)) or x.keys() <= _kk)
                        if not prxs
                        else (
                            lambda x, _kk=kk, _rxs=prxs: (not isinstance(x, dict))
                            or all(k in _kk or any(rx.search(k) for rx in _rxs) for k in x)
                        )
                    )
                elif isinstance(ap, dict):
                    apf = _compile_node(ap, is_root=False)
                    if apf is None:
                        return None
                    if apf is not _always_true:
                        checks.append(
                            (
                                lambda x, _kk=kk, _fn=apf: (not isinstance(x, dict))
                                or all(_fn(v) for k, v in x.items() if k not in _kk)
                            )
                            if not prxs
                            else (
                                lambda x, _kk=kk, _rxs=prxs, _fn=apf: (not isinstance(x, dict))
                                or all(
                                    _fn(v)
                                    for k, v in x.items()
                                    if k not in _kk and not any(rx.search(k) for rx in _rxs)
                                )
                            )
                        )

        if "allOf" in node:
            afns = [_compile_node(s, is_root=False) for s in node["allOf"]]
            if any(f is None for f in afns):
                return None
            afns = [f for f in afns if f is not _always_true]
            if len(afns) == 1:
                checks.append(afns[0])
            elif afns:
                checks.append(lambda x, _fns=tuple(afns): all(fn(x) for fn in _fns))
        if "anyOf" in node:
            yfns = [_compile_node(s, is_root=False) for s in node["anyOf"]]
            if any(f is None for f in yfns):
                return None
            checks.append(lambda x, _fns=tuple(yfns): any(fn(x) for fn in _fns))
        if "oneOf" in node:
            osubs = node["oneOf"]
            ofns = [_compile_node(s, is_root=False) for s in osubs]
            if any(f is None for f in ofns):
                return None
            seen_b: set[str] = set()
            tmap: dict[type, object] = {}
            disjoint = True
            for sub, fn in zip(osubs, ofns):
                bs = _inferred_type_buckets(sub, root_defs) if disjoint else None
                if not bs or (bs & seen_b):
                    disjoint = False
                else:
                    seen_b |= bs
                    for b in bs:
                        for py_t in _BUCKET_TO_TYPES[b]:
                            tmap[py_t] = fn
            ot = tuple(ofns)
            if disjoint:

                def _tmap_one_of(x: object, _tm=tmap, _fns=ot) -> bool:
                    tx = type(x)
                    if tx in _CONCRETE_JSON_TYPES:
                        fn = _tm.get(tx)
                        return fn is not None and fn(x)  # type: ignore[operator]
                    m = 0
                    for fn in _fns:
                        if fn(x):
                            m += 1
                            if m > 1:
                                return False
                    return m == 1

                checks.append(_tmap_one_of)
            else:
                disc_fn = _build_discriminator_one_of(osubs, ofns, root_defs)
                if disc_fn is not None:
                    checks.append(disc_fn)
                else:

                    def _gen_one_of(x: object, _fns=ot) -> bool:
                        m = 0
                        for fn in _fns:
                            if fn(x):
                                m += 1
                                if m > 1:
                                    return False
                        return m == 1

                    checks.append(_gen_one_of)
        if "not" in node:
            nfn = _compile_node(node["not"], is_root=False)
            if nfn is None:
                return None
            checks.append(lambda x, _fn=nfn: not _fn(x))
        if "if" in node and ("then" in node or "else" in node):
            ifn = _compile_node(node["if"], is_root=False)
            tfn = _compile_node(node["then"], is_root=False) if "then" in node else _always_true
            efn = _compile_node(node["else"], is_root=False) if "else" in node else _always_true
            if ifn is None or tfn is None or efn is None:
                return None
            if efn is _always_true:
                checks.append(lambda x, _i=ifn, _t=tfn: (not _i(x)) or _t(x))
            elif tfn is _always_true:
                checks.append(lambda x, _i=ifn, _e=efn: _i(x) or _e(x))
            else:
                checks.append(lambda x, _i=ifn, _t=tfn, _e=efn: _t(x) if _i(x) else _e(x))

        if not checks:
            return _always_true
        return checks[0] if len(checks) == 1 else (lambda x, _cs=tuple(checks): all(fn(x) for fn in _cs))

    compiled_root = _compile_node(schema, is_root=True)
    if compiled_root is None:
        return None
    root_slot[0] = compiled_root
    return compiled_root


def _strip_x_metadata(node: object) -> object:
    if isinstance(node, dict):
        if "$vocabulary" in node:
            return node
        changed = False
        out: dict[object, object] = {}
        for k, v in node.items():
            if isinstance(k, str) and k.startswith("x-"):
                changed = True
                continue
            if k in ("const", "enum", "default", "examples"):
                nv = v
            elif k in (
                "properties",
                "$defs",
                "definitions",
                "patternProperties",
                "dependentSchemas",
                "dependentRequired",
            ) and isinstance(v, dict):
                sub_c = False
                sub_o: dict[object, object] = {}
                for mk, mv in v.items():
                    nmv = _strip_x_metadata(mv)
                    if nmv is not mv:
                        sub_c = True
                    sub_o[mk] = nmv
                nv = sub_o if sub_c else v
            else:
                nv = _strip_x_metadata(v)
            if nv is not v:
                changed = True
            out[k] = nv
        return out if changed else node
    if isinstance(node, list):
        changed = False
        out_l: list[object] = []
        for el in node:
            nel = _strip_x_metadata(el)
            if nel is not el:
                changed = True
            out_l.append(nel)
        return out_l if changed else node
    return node


def _validation_schema_digest(
    schema: object, raw_digest: str | None = None
) -> str | None:
    if raw_digest is not None:
        cached = _lru_get(_RAW_TO_VALIDATION_SCHEMA_DIGESTS, raw_digest)
        if cached is not _UNCOMPILED:
            return cached  # type: ignore[return-value]
    try:
        canonical = json.dumps(
            _strip_x_metadata(schema),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    digest = hashlib.sha256(canonical).hexdigest()
    if raw_digest is not None:
        _lru_put(_RAW_TO_VALIDATION_SCHEMA_DIGESTS, raw_digest, digest, _MAX_PASSED_SCHEMA_DIGESTS)
    return digest


class _FastDraft202012Validator:
    """Fast local Draft 2020-12 validator with offline ``jsonschema`` fallback."""

    __slots__ = ("schema", "_fast_fn", "_fallback_validator")

    def __init__(self, schema: object, _compiled_fn: object = _UNCOMPILED) -> None:
        self.schema = schema
        self._fast_fn = (
            _compile_fast_draft202012(schema) if _compiled_fn is _UNCOMPILED else _compiled_fn
        )
        self._fallback_validator = None

    @classmethod
    def check_schema(cls, schema: object) -> None:
        _fast_check_schema(schema)

    def _get_fallback(self):
        if self._fallback_validator is None:
            self._fallback_validator = _get_draft202012_validator()(
                self.schema,
                registry=_get_offline_registry(),
            )
        return self._fallback_validator

    def is_valid(self, instance: object) -> bool:
        fn = self._fast_fn
        if fn is not None:
            try:
                if fn(instance):
                    return True
            except (RecursionError, OverflowError):
                pass
        return self._get_fallback().is_valid(instance)

    def iter_errors(self, instance: object):
        fn = self._fast_fn
        if fn is not None:
            try:
                if fn(instance):
                    return iter(())
            except (RecursionError, OverflowError):
                pass
        return self._get_fallback().iter_errors(instance)

    def validate(self, instance: object) -> None:
        for error in self.iter_errors(instance):
            raise error


def _get_fast_validator(
    schema: object, raw_digest: str | None = None
) -> _FastDraft202012Validator:
    val_digest = _validation_schema_digest(schema, raw_digest=raw_digest)
    if val_digest is None:
        return _FastDraft202012Validator(schema)
    cached_fn = _lru_get(_COMPILED_SCHEMA_CLOSURES, val_digest)
    if cached_fn is _UNCOMPILED:
        cached_fn = _compile_fast_draft202012(
            schema,
            _prevalidated=(
                raw_digest is not None and raw_digest in _PASSED_SCHEMA_DIGESTS
            ),
        )
        _lru_put(
            _COMPILED_SCHEMA_CLOSURES,
            val_digest,
            cached_fn,
            _MAX_COMPILED_SCHEMA_CLOSURES,
        )
    return _FastDraft202012Validator(schema, _compiled_fn=cached_fn)


def validate_doctor_contract(errors: list[str]) -> None:
    schema_path = DOCTOR_CONTRACT_DIR / "neatlogs-doctor.schema.json"
    fixture_dir = DOCTOR_CONTRACT_DIR / "fixtures"
    try:
        schema_bytes = _ctx_read_bytes(schema_path)
        schema_digest = hashlib.sha256(schema_bytes).hexdigest()
        if _ACTIVE_VFS_CTX is not None:
            _ACTIVE_VFS_CTX.sha256_by_path[schema_path] = schema_digest
        cached_schema = _lru_get(_PASSED_SCHEMA_JSON, schema_digest)
        schema = (
            cached_schema
            if cached_schema is not _UNCOMPILED
            else json.loads(schema_bytes)
        )
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"Doctor v2 schema is unreadable: {exc}")
        return
    if not _lru_contains(_PASSED_SCHEMA_DIGESTS, schema_digest):
        try:
            _fast_check_schema(schema)
        except Exception as exc:
            errors.append(f"{schema_path.relative_to(ROOT)}: invalid JSON Schema: {exc}")
            return
        _lru_record(_PASSED_SCHEMA_DIGESTS, schema_digest, _MAX_PASSED_SCHEMA_DIGESTS)
        if isinstance(schema, dict):
            _lru_put(
                _PASSED_SCHEMA_JSON,
                schema_digest,
                schema,
                _MAX_COMPILED_SCHEMA_CLOSURES,
            )
    val_digest = _validation_schema_digest(schema, raw_digest=schema_digest) or schema_digest

    fixture_bytes_by_path: dict[Path, bytes] = {}
    fixture_paths: list[Path] = []

    def _walk_doctor_dir(scan_dir: Path) -> None:
        try:
            with os.scandir(scan_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            entry_path = scan_dir / entry.name
            is_sym = entry.is_symlink()
            is_d = (
                _direntry_is_dir_following(entry)
                if is_sym
                else entry.is_dir(follow_symlinks=False)
            )
            is_f = (
                _direntry_is_file_following(entry)
                if is_sym
                else (False if is_d else entry.is_file(follow_symlinks=False))
            )
            if is_f:
                raw_data = (
                    schema_bytes
                    if entry_path == schema_path
                    else entry_path.read_bytes()
                )
                if scan_dir == fixture_dir and entry.name.endswith(".json"):
                    fixture_paths.append(entry_path)
                    fixture_bytes_by_path[entry_path] = raw_data
                validate_public_doctor_boundary(
                    raw_data.decode("utf-8"),
                    errors,
                    str(entry_path.relative_to(ROOT)),
                )
            if is_d and not is_sym:
                _walk_doctor_dir(entry_path)

    _walk_doctor_dir(DOCTOR_CONTRACT_DIR)

    names = {path.name for path in fixture_paths}
    if names != EXPECTED_DOCTOR_FIXTURES:
        errors.append(
            "Doctor v2 fixtures must be exactly "
            + ", ".join(sorted(EXPECTED_DOCTOR_FIXTURES))
        )
    validator: _FastDraft202012Validator | None = None
    fixtures: dict[str, dict] = {}
    fixture_digests: dict[str, str] = {}
    for path in fixture_paths:
        try:
            fixture_bytes = fixture_bytes_by_path[path]
            fixture = json.loads(fixture_bytes)
        except (OSError, KeyError, json.JSONDecodeError) as exc:
            errors.append(f"{path.relative_to(ROOT)}: unreadable: {exc}")
            continue
        fixtures[path.name] = fixture
        fixture_digest = hashlib.sha256(fixture_bytes).hexdigest()
        fixture_digests[path.name] = fixture_digest
        pair_key = (val_digest, fixture_digest)
        if not _lru_contains(_PASSED_SCHEMA_FIXTURE_DIGESTS, pair_key):
            if validator is None:
                validator = _get_fast_validator(schema, raw_digest=schema_digest)
            validation_errors = sorted(
                validator.iter_errors(fixture), key=lambda item: list(item.path)
            )
            if validation_errors:
                for validation_error in validation_errors:
                    location = (
                        ".".join(str(item) for item in validation_error.absolute_path)
                        or "$"
                    )
                    errors.append(
                        f"{path.relative_to(ROOT)}:{location}: {validation_error.message}"
                    )
            else:
                _lru_record(
                    _PASSED_SCHEMA_FIXTURE_DIGESTS,
                    pair_key,
                    _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
                )
        validate_doctor_result_semantics(fixture, errors, str(path.relative_to(ROOT)))

    local_pass = fixtures.get("local-pass.json", {})
    if local_pass.get("mode") != "local" or local_pass.get("status") != "pass":
        errors.append("local-pass Doctor fixture must be a passing local result")
    emitted_checks = tuple(
        (
            check.get("name"),
            check.get("reason_code"),
            check.get("remediation_code"),
            check.get("message"),
        )
        for check in local_pass.get("checks", [])
    )
    if emitted_checks != SDK_GENERATED_LOCAL_PASS_CHECKS:
        errors.append(
            "local-pass Doctor fixture must match the SDK-generated success checks"
        )
    local_warning = fixtures.get("local-warning.json", {})
    if (
        local_warning.get("status") != "warn"
        or local_warning.get("first_failure") is not None
    ):
        errors.append("local-warning Doctor fixture must warn without first_failure")
    probe_pass = fixtures.get("probe-pass.json", {})
    probe = probe_pass.get("probe", {})
    capture = probe_pass.get("capture", {})
    if (
        probe_pass.get("mode") != "probe"
        or probe_pass.get("status") != "pass"
        or capture.get("span_count") != 4
        or probe.get("readback_span_count") != 4
        or probe.get("meaningful_root_count") != 1
        or probe.get("duplicate_span_count") != 0
        or probe.get("readback_trace_id") != capture.get("trace_id")
    ):
        errors.append("probe-pass Doctor fixture must prove the exact four-span trace")
    for fixture_name in ("local-pass.json", "probe-pass.json"):
        for check in fixtures.get(fixture_name, {}).get("checks", []):
            if (
                check.get("status") == "pass"
                and check.get("remediation_code") != "NONE"
            ):
                errors.append(
                    f"{fixture_name}: passing SDK checks must use remediation NONE"
                )
    token_check = next(
        (
            check
            for check in probe_pass.get("checks", [])
            if check.get("name") == "probe_typed_tokens"
        ),
        {},
    )
    token_details = token_check.get("details", {})
    if token_details != {
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
    } or any(isinstance(value, bool) for value in token_details.values()):
        errors.append("probe-pass Doctor fixture must preserve numeric 11/7/18 tokens")
    # Reason/remediation codes are open for forward-compatible SDK additions.
    if local_warning.get("checks"):
        fwd_key = (
            val_digest,
            f"fwd:{fixture_digests.get('local-warning.json', '')}",
        )
        if not _lru_contains(_PASSED_SCHEMA_FIXTURE_DIGESTS, fwd_key):
            if validator is None:
                validator = _get_fast_validator(schema, raw_digest=schema_digest)
            future = json.loads(json.dumps(local_warning))
            future["checks"][0]["reason_code"] = "FUTURE_REASON_2027"
            future["checks"][0]["remediation_code"] = "FUTURE_REMEDIATION_2027"
            if not validator.is_valid(future):
                errors.append(
                    "Doctor v2 schema must accept forward-compatible reason codes"
                )
            else:
                _lru_record(
                    _PASSED_SCHEMA_FIXTURE_DIGESTS,
                    fwd_key,
                    _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
                )


def validate_contract(errors: list[str]) -> None:
    schema_path = CONTRACT_DIR / "neatlogs-telemetry.schema.json"
    manifest_path = CONTRACT_DIR / "manifest.json"
    try:
        schema_bytes = _ctx_read_bytes(schema_path)
        actual_digest = hashlib.sha256(schema_bytes).hexdigest()
        cached_schema = _lru_get(_PASSED_SCHEMA_JSON, actual_digest)
        schema = (
            cached_schema
            if cached_schema is not _UNCOMPILED
            else json.loads(schema_bytes)
        )
        manifest = _ctx_read_json(manifest_path)
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"canonical telemetry contract is unreadable: {exc}")
        return
    assert isinstance(schema, dict) and isinstance(manifest, dict)

    if manifest.get("schema_sha256") != actual_digest:
        errors.append(
            f"{manifest_path.relative_to(ROOT)}: schema_sha256 must equal {actual_digest}"
        )
    if manifest.get("schema_version") != 2:
        errors.append(f"{manifest_path.relative_to(ROOT)}: schema_version must be 2")
    if schema.get("$id") != manifest.get("schema_id"):
        errors.append(
            f"{manifest_path.relative_to(ROOT)}: schema_id must equal schema $id"
        )

    if not _lru_contains(_PASSED_SCHEMA_DIGESTS, actual_digest):
        try:
            _fast_check_schema(schema)
        except Exception as exc:  # jsonschema includes the failing schema path.
            errors.append(f"{schema_path.relative_to(ROOT)}: invalid JSON Schema: {exc}")
            return
        _lru_record(_PASSED_SCHEMA_DIGESTS, actual_digest, _MAX_PASSED_SCHEMA_DIGESTS)
        _lru_put(
            _PASSED_SCHEMA_JSON,
            actual_digest,
            schema,
            _MAX_COMPILED_SCHEMA_CLOSURES,
        )
    val_digest = _validation_schema_digest(schema, raw_digest=actual_digest) or actual_digest

    policy = schema.get("x-neatlogs-policy", {})
    if policy.get("contract_version") != manifest.get("contract_version"):
        errors.append("contract version differs between schema policy and manifest")
    if policy.get("conflict_precedence") != EXPECTED_DIALECT_ORDER:
        errors.append(
            "canonical conflict precedence changed without a v2 contract update"
        )
    tool_policy = policy.get("tool_calls", {})
    required_tool_policy = {
        "assistant_requests_live_in_assistant_message": True,
        "execution_is_separate_tool_span": True,
        "retain_unlinked_execution": True,
        "forbid_name_timing_merge": True,
    }
    for key, expected in required_tool_policy.items():
        if tool_policy.get(key) is not expected:
            errors.append(f"tool-call policy {key} must remain {expected!r}")

    root_policy = policy.get("root_finalization", {})
    if root_policy.get("launch_sdk_auto_workflow_roots") is not True:
        errors.append("launch contract must retain automatic SDK workflow roots")
    if root_policy.get("launch_completion_markers") is not True:
        errors.append("launch contract must retain completion markers")
    if root_policy.get("recovered_root_status_must_not_be_fabricated_ok") is not True:
        errors.append("recovery contract must forbid fabricated OK status")

    session_name_schema = (
        schema.get("properties", {})
        .get("attributes", {})
        .get("properties", {})
        .get("neatlogs.session.name", {})
    )
    if (
        session_name_schema.get("type") != "string"
        or session_name_schema.get("maxLength") != 255
    ):
        errors.append(
            "telemetry v2 schema must define optional string attributes['neatlogs.session.name'] with maxLength 255"
        )
    direct_compat = next(
        (
            entry
            for entry in policy.get("compatibility", [])
            if isinstance(entry, dict) and entry.get("dialect") == "neatlogs-direct"
        ),
        {},
    )
    direct_patterns = set(direct_compat.get("patterns", []))
    for required_pattern in ("neatlogs.session.*", "neatlogs.end_user.*"):
        if required_pattern not in direct_patterns:
            errors.append(
                f"telemetry v2 neatlogs-direct compatibility must include {required_pattern!r}"
            )

    golden_paths = sorted((CONTRACT_DIR / "golden").glob("*.json"))
    if not golden_paths:
        errors.append("canonical telemetry contract has no golden fixtures")
        return

    validator: _FastDraft202012Validator | None = None
    fixtures: dict[str, dict] = {}
    for fixture_path in golden_paths:
        try:
            fixture_bytes = fixture_path.read_bytes()
            fixture = json.loads(fixture_bytes)
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{fixture_path.relative_to(ROOT)}: unreadable: {exc}")
            continue
        fixtures[fixture_path.name] = fixture
        fixture_digest = hashlib.sha256(fixture_bytes).hexdigest()
        pair_key = (val_digest, fixture_digest)
        if not _lru_contains(_PASSED_SCHEMA_FIXTURE_DIGESTS, pair_key):
            if validator is None:
                validator = _get_fast_validator(schema, raw_digest=actual_digest)
            validation_errors = sorted(
                validator.iter_errors(fixture), key=lambda item: list(item.path)
            )
            if validation_errors:
                for validation_error in validation_errors:
                    location = (
                        ".".join(str(item) for item in validation_error.absolute_path)
                        or "$"
                    )
                    errors.append(
                        f"{fixture_path.relative_to(ROOT)}:{location}: {validation_error.message}"
                    )
            else:
                _lru_record(
                    _PASSED_SCHEMA_FIXTURE_DIGESTS,
                    pair_key,
                    _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
                )
        if fixture.get("schema_version") != manifest.get("schema_version"):
            errors.append(f"{fixture_path.relative_to(ROOT)}: wrong schema_version")
        semantic = fixture.get("semantic")
        if isinstance(semantic, dict) and semantic.get("kind") != fixture.get("kind"):
            errors.append(
                f"{fixture_path.relative_to(ROOT)}: semantic kind differs from envelope kind"
            )

    llm = fixtures.get("llm-tool-envelope.json", {})
    choices = llm.get("semantic", {}).get("response", {}).get("choices", [])
    if [choice.get("choice_index") for choice in choices] != [0, 1]:
        errors.append("LLM golden fixture must preserve its two indexed choices")
    tool_calls = choices[0].get("message", {}).get("tool_calls", []) if choices else []
    if not tool_calls or tool_calls[0].get("id_origin") != "neatlogs-direct":
        errors.append(
            "LLM golden fixture must prove direct NeatLogs tool-call ID precedence"
        )

    execution = fixtures.get("tool-execution-envelope.json", {})
    if execution.get("kind") != "TOOL" or execution.get("semantic", {}).get(
        "requesting_span_id"
    ) != llm.get("span_id"):
        errors.append(
            "tool execution golden fixture must be a separate linked TOOL span"
        )
    expected_call_id = tool_calls[0].get("id") if tool_calls else None
    if execution.get("semantic", {}).get("call", {}).get("id") != expected_call_id:
        errors.append(
            "assistant tool request and execution must retain the same call ID"
        )

    unlinked = fixtures.get("unlinked-tool-envelope.json", {})
    if (
        unlinked.get("kind") != "TOOL"
        or unlinked.get("semantic", {}).get("requesting_span_id") is not None
    ):
        errors.append(
            "unlinked TOOL fixture must remain standalone and explicitly unlinked"
        )

    recovered = fixtures.get("recovered-root-envelope.json", {})
    recovery = recovered.get("semantic", {}).get("recovery", {})
    if recovered.get("status", {}).get("code") == "OK":
        errors.append("recovered root golden fixture must not fabricate OK")
    if (
        recovery.get("synthetic") is not True
        or recovery.get("genuine_root_span_id") is not None
    ):
        errors.append(
            "recovered root golden fixture must preserve explicit recovery identity"
        )

    reconciled = fixtures.get("reconciled-recovery-envelope.json", {})
    reconciliation = reconciled.get("semantic", {}).get("recovery", {})
    if (
        reconciliation.get("reconciled") is not True
        or not reconciliation.get("genuine_root_span_id")
        or reconciled.get("status", {}).get("code") == "OK"
    ):
        errors.append(
            "reconciled recovery fixture must reference the late genuine root without fabricating OK"
        )


def validate_launch_support_manifest(errors: list[str]) -> None:
    try:
        support_text = _ctx_read_text(SUPPORT_MANIFEST)
        support = _ctx_read_json(SUPPORT_MANIFEST)
        plugin = _ctx_read_json(ROOT / ".claude-plugin" / "plugin.json")
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"launch support manifest is unreadable: {exc}")
        return
    assert isinstance(support, dict) and isinstance(plugin, dict)
    if support.get("format_version") != "neatlogs.launch-support/v1":
        errors.append("launch support manifest has an unsupported format_version")
    if support.get("skills_version") != plugin.get("version"):
        errors.append("launch support manifest skills version is stale")
    if support.get("doctor_contract") != "neatlogs.doctor/v2":
        errors.append("launch support manifest must pin Doctor v2")
    validate_public_doctor_boundary(
        support_text,
        errors,
        str(SUPPORT_MANIFEST.relative_to(ROOT)),
    )
    schema_path = ROOT / "contracts" / str(support.get("doctor_schema", ""))
    if not schema_path.is_file():
        errors.append("launch support manifest Doctor schema path is invalid")
    elif support.get("doctor_schema_sha256") != _ctx_sha256_hex(schema_path):
        errors.append("launch support manifest Doctor schema digest is stale")
    if "wizard" in support:
        errors.append("launch support manifest must not depend on Wizard")
    if support.get("doctor_transport") != {
        "ingest_route": "/v1/traces",
        "read_route": "/api/traces/v3/{trace_id}",
        "marker_header": "x-neatlogs-doctor",
        "marker_value": "v1",
    }:
        errors.append("launch support manifest has a stale public Doctor transport")
    if support.get("integration_classes") != [
        "automatic",
        "wrapper",
        "unsupported",
    ]:
        errors.append("launch support manifest integration classes changed")
    expected_packages = {
        "python": "neatlogs",
        "typescript": "neatlogs",
        "go": "github.com/neatlogs/neatlogs-go",
    }
    sdks = support.get("sdks", {})
    if set(sdks) != set(expected_packages):
        errors.append("launch support manifest SDK language set changed")
    for language in expected_packages:
        sdk = support.get("sdks", {}).get(language, {})
        if sdk.get("package") != expected_packages[language]:
            errors.append(f"launch support manifest has the wrong {language} package")
        if "supported_versions" in sdk:
            errors.append(
                f"launch support manifest must not pin {language} patch versions"
            )
        if sdk.get("version_policy") != "latest_published_stable":
            errors.append(
                f"launch support manifest has the wrong {language} version policy"
            )
        if sdk.get("compatibility") != "accept_newer_compatible_releases":
            errors.append(
                f"launch support manifest must accept newer compatible {language} releases"
            )
        if sdk.get("never_downgrade") is not True:
            errors.append(
                f"launch support manifest must never downgrade {language}"
            )
        if sdk.get("doctor_capability") != {
            "format_version": "neatlogs.doctor/v2",
            "runtime_language": language,
            "schema_version": "2",
        }:
            errors.append(
                f"launch support manifest has the wrong {language} Doctor capability"
            )
        if sdk.get("transport") != "otlp_http_protobuf":
            errors.append(f"launch support manifest has the wrong {language} transport")
    if support.get("unsupported_version_behavior") != {
        "mode": "fail_closed",
        "action": "upgrade_to_latest_published_stable_and_rerun_local_doctor",
        "when_latest_lacks_capability": "manual_or_support_remediation",
        "preserve_newer_compatible_versions": True,
    }:
        errors.append("launch support manifest must fail closed for unsupported versions")


def validate_publishing_workflow(errors: list[str]) -> None:
    path = ROOT / ".github" / "workflows" / "publish-skills.yml"
    try:
        workflow = path.read_text(encoding="utf-8")
    except OSError as exc:
        errors.append(f"publishing workflow is unreadable: {exc}")
        return
    for required in (
        "git rev-parse --verify",
        "Existing ${tag} points to another commit",
        "gh release view",
        "python scripts/validate-skills.py",
        "python -m pytest -q",
        "python scripts/validate-skills.py --list-standalone",
    ):
        if required not in workflow:
            errors.append(f"publishing workflow lacks protection {required!r}")


def plugin_only_skills() -> set[str]:
    """Skills that ship only inside the unified plugin.

    They live in the plugin's own folder. Every public marketplace entry loads the whole root
    skills/ folder, so a preview skill placed there would reach existing installs.
    """
    ctx = _ACTIVE_VFS_CTX
    if ctx is not None:
        return set(ctx.plugin_only_names)
    with os.scandir(PLUGIN_SKILLS_DIR) as it:
        return {
            entry.name
            for entry in it
            if not entry.is_symlink() and entry.is_dir(follow_symlinks=False)
        }


def links_outside(skill_dir: Path) -> set[str]:
    """Local Markdown links that leave the skill's own folder."""
    ctx = _ACTIVE_VFS_CTX
    if ctx is not None:
        repo_root = ctx.repo_root
        if (
            skill_dir.parent == SKILLS_DIR
            and skill_dir.name in ctx.standalone_roots_by_name
        ):
            skill_root = ctx.standalone_roots_by_name[skill_dir.name]
        elif (
            skill_dir.parent == PLUGIN_SKILLS_DIR
            and skill_dir.name in ctx.plugin_entry_info
        ):
            skill_root = ctx.plugin_entry_info[skill_dir.name][1]
        else:
            skill_root = _safe_resolve(skill_dir)
        cached = ctx.outside_md_links_by_root.get(skill_root)
        if cached is not None:
            return set(cached)
    else:
        skill_root = _safe_resolve(skill_dir)
        repo_root = _safe_resolve(ROOT)

    md_files: list[tuple[str, str]] = []
    has_internal_symlinks = False

    def _scan_dir(abs_dir: str, rel_prefix: str) -> None:
        nonlocal has_internal_symlinks
        try:
            with os.scandir(abs_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            rel_posix = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            is_sym = entry.is_symlink()
            if is_sym:
                has_internal_symlinks = True
                if entry.name.endswith(".md") and _direntry_is_file_following(entry):
                    md_files.append((rel_posix, entry.path))
            elif entry.is_dir(follow_symlinks=False):
                _scan_dir(entry.path, rel_posix)
            elif entry.name.endswith(".md") and entry.is_file(follow_symlinks=False):
                md_files.append((rel_posix, entry.path))

    _scan_dir(str(skill_dir), "")
    outside: set[str] = set()
    for rel_posix, abs_path in md_files:
        rel_dir = os.path.dirname(rel_posix)
        with open(abs_path, "r", encoding="utf-8") as fh:
            text = fh.read()
        for target in extract_markdown_links(text):
            clean = _clean_local_link_path(target)
            if clean is None:
                continue
            if not has_internal_symlinks and not os.path.isabs(clean):
                joined = f"{rel_dir}/{clean}" if rel_dir else clean
                rel_norm = os.path.normpath(joined)
                if rel_norm != ".." and not rel_norm.startswith("../"):
                    continue
            resolved = _safe_resolve(Path(abs_path).parent / clean)
            if not resolved.is_relative_to(skill_root):
                outside.add(os.path.relpath(resolved, repo_root))
    return outside


def standalone_skills() -> list[str]:
    """Public skill folders, published as standalone ZIPs and listed in the skill menu."""
    ctx = _ACTIVE_VFS_CTX
    if ctx is not None:
        return ctx.get_standalone_skills()
    names: list[str] = []
    with os.scandir(SKILLS_DIR) as it:
        for entry in it:
            is_dir = (
                entry.is_dir(follow_symlinks=False)
                if not entry.is_symlink()
                else _direntry_is_dir_following(entry)
            )
            if is_dir and (SKILLS_DIR / entry.name / "SKILL.md").is_file():
                names.append(entry.name)
    names.sort()
    return names


def validate_standalone_boundaries(errors: list[str]) -> None:
    ctx = _ACTIVE_VFS_CTX
    if ctx is not None:
        for name in ctx.get_standalone_skills():
            skill_root = ctx.standalone_roots_by_name.get(name)
            cached = (
                ctx.outside_md_links_by_root.get(skill_root)
                if skill_root is not None
                else None
            )
            outside = (
                cached if cached is not None else links_outside(SKILLS_DIR / name)
            )
            if outside:
                errors.append(
                    f"skills/{name}: a standalone ZIP would omit {sorted(outside)}; bundle what it needs"
                )
        return
    for name in standalone_skills():
        outside = links_outside(SKILLS_DIR / name)
        if outside:
            errors.append(f"skills/{name}: a standalone ZIP would omit {sorted(outside)}; bundle what it needs")


def validate_plugin_skills(errors: list[str]) -> None:
    """The plugin holds its own skills plus a link to every public one, and none of its own are public."""
    ctx = _ACTIVE_VFS_CTX
    public = set(standalone_skills())
    if ctx is not None:
        linked = ctx.plugin_symlink_names
        for name in sorted(public ^ linked):
            errors.append(f"plugins/neatlogs/skills/{name}: link exactly the skills in skills/")
        for name in sorted(linked & public):
            if ctx.plugin_symlink_targets[name] != ctx.standalone_roots_by_name[name]:
                errors.append(f"plugins/neatlogs/skills/{name}: must link to skills/{name}")
        for name in sorted(public & ctx.plugin_only_names):
            errors.append(f"skills/{name}: a preview skill in skills/ would reach every public install")
        return

    linked = {path.name for path in PLUGIN_SKILLS_DIR.iterdir() if path.is_symlink()}
    for name in sorted(public ^ linked):
        errors.append(f"plugins/neatlogs/skills/{name}: link exactly the skills in skills/")
    for name in sorted(linked & public):
        if _safe_resolve(PLUGIN_SKILLS_DIR / name) != _safe_resolve(SKILLS_DIR / name):
            errors.append(f"plugins/neatlogs/skills/{name}: must link to skills/{name}")
    for name in sorted(public & plugin_only_skills()):
        errors.append(f"skills/{name}: a preview skill in skills/ would reach every public install")


def validate_version_groups(errors: list[str]) -> None:
    ctx = _ACTIVE_VFS_CTX
    use_ctx_fast = ctx is not None and group_versions is _DEFAULT_GROUP_VERSIONS
    for group in VERSION_GROUPS:
        try:
            if use_ctx_fast:
                assert ctx is not None
                found: list[tuple[str, object]] = []
                for relative, keys in VERSION_GROUPS[group].items():
                    data = ctx.read_json(ROOT / relative)
                    for value in _extract_version_values(data, keys):
                        found.append((relative, value))
            else:
                found = group_versions(ROOT, group)
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            errors.append(f"version group {group!r} is unreadable: {exc}")
            continue
        versions = {str(value) for _, value in found}
        if not found or len(versions) != 1 or not SEMVER.fullmatch(next(iter(versions))):
            errors.append(f"version group {group!r} must share one x.y.z version: {sorted(found)}")


def validate_preview_plugin(skill_names: set[str], errors: list[str]) -> None:
    """The unified plugin is listed only in preview/ until a compatible CLI is published."""
    public = _ctx_read_json(ROOT / ".claude-plugin" / "marketplace.json")
    assert isinstance(public, dict)
    if any(entry.get("name") == "neatlogs" and entry.get("source") != "." for entry in public.get("plugins", [])):
        errors.append(".claude-plugin/marketplace.json: the unified plugin must stay in preview/ until a compatible CLI is published")
    if (ROOT / ".agents").exists():
        errors.append(".agents: the Codex listing of the unified plugin must stay in preview/")
    preview = _ctx_read_json(PREVIEW_DIR / ".claude-plugin" / "marketplace.json")
    codex = _ctx_read_json(PREVIEW_DIR / ".agents" / "plugins" / "marketplace.json")
    assert isinstance(preview, dict) and isinstance(codex, dict)
    if [entry.get("source") for entry in preview.get("plugins", [])] != ["./neatlogs"] or \
            [entry.get("source") for entry in codex.get("plugins", [])] != [{"source": "local", "path": "./neatlogs"}]:
        errors.append("preview marketplaces must each list only ./neatlogs")
    validate_plugin_skills(errors)
    if not {"setup", "verify"} <= skill_names:
        errors.append("the unified plugin needs the setup and verify skills")
    claude = _ctx_read_json(PLUGIN_DIR / ".claude-plugin" / "plugin.json")
    codex_plugin = _ctx_read_json(PLUGIN_DIR / "plugin.json")
    assert isinstance(claude, dict) and isinstance(codex_plugin, dict)
    codex_hooks = PLUGIN_DIR / str(codex_plugin.get("extensions", {}).get("com.openai", {}).get("hooks", ""))
    if "hooks" in claude:
        errors.append("plugins/neatlogs: Claude Code hooks run in every project; the CLI adds them to the sessions it opens")
    if not codex_hooks.is_file():
        errors.append("plugins/neatlogs: the codex hooks manifest is missing")
    else:
        hooks_obj = _ctx_read_json(codex_hooks)
        assert isinstance(hooks_obj, dict)
        if set(hooks_obj["hooks"]) != {"Stop"}:
            errors.append("plugins/neatlogs: Codex hooks run in every project; keep only the end-of-turn setup gate")
    if (PLUGIN_DIR / "hooks" / "hooks.json").exists():
        errors.append("plugins/neatlogs/hooks/hooks.json would load in both hosts; keep per-host hook files")
    if not (PLUGIN_DIR / ".mcp.json").is_file():
        errors.append("plugins/neatlogs/.mcp.json is required for Claude Code")
    for manifest, schema in (("mcp.json", "agent-plugins-mcp-1.0.0.json"), ("plugin.json", "agent-plugins-plugin-1.0.0.json")):
        schema_path = SCHEMA_DIR / schema
        try:
            schema_bytes = _ctx_read_bytes(schema_path)
            raw_digest = hashlib.sha256(schema_bytes).hexdigest()
            cached_schema = _lru_get(_PASSED_SCHEMA_JSON, raw_digest)
            parsed_schema = (
                cached_schema
                if cached_schema is not _UNCOMPILED
                else json.loads(schema_bytes)
            )
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"contracts/schemas/{schema}: unreadable JSON Schema: {exc}")
            continue
        if not _lru_contains(_PASSED_SCHEMA_DIGESTS, raw_digest):
            try:
                _fast_check_schema(parsed_schema)
            except Exception as exc:
                errors.append(f"contracts/schemas/{schema}: invalid JSON Schema: {exc}")
                continue
            _lru_record(_PASSED_SCHEMA_DIGESTS, raw_digest, _MAX_PASSED_SCHEMA_DIGESTS)
            if isinstance(parsed_schema, dict):
                _lru_put(
                    _PASSED_SCHEMA_JSON,
                    raw_digest,
                    parsed_schema,
                    _MAX_COMPILED_SCHEMA_CLOSURES,
                )
        validator = _get_fast_validator(parsed_schema, raw_digest=raw_digest)
        manifest_obj = (
            codex_plugin
            if manifest == "plugin.json"
            else _ctx_read_json(PLUGIN_DIR / manifest)
        )
        for problem in validator.iter_errors(manifest_obj):
            errors.append(f"plugins/neatlogs/{manifest}: {problem.message}")


def main() -> int:
    global _ACTIVE_VFS_CTX
    if sys.argv[1:] == ["--list-standalone"]:
        print("\n".join(standalone_skills()))
        return 0
    errors: list[str] = []
    names: list[str] = []
    ctx = _ValidationPassContext()
    _ACTIVE_VFS_CTX = ctx
    try:
        for skill_dir in ctx.plugin_iter_dirs:
            name = validate_skill(skill_dir, errors)
            if name:
                names.append(name)

        duplicates = sorted(
            name for name, count in collections.Counter(names).items() if count > 1
        )
        for name in duplicates:
            errors.append(f"duplicate skill frontmatter name: {name}")

        validate_shared_references(errors)
        validate_plugin_metadata(set(names), errors)
        validate_version_groups(errors)
        validate_standalone_boundaries(errors)
        validate_preview_plugin(set(names), errors)
        validate_contract(errors)
        validate_doctor_contract(errors)
        validate_launch_support_manifest(errors)
        validate_publishing_workflow(errors)

        if errors:
            for error in errors:
                print(f"ERROR: {error}", file=sys.stderr)
            return 1

        standalone_count = len(standalone_skills())
    finally:
        _ACTIVE_VFS_CTX = None

    print(
        f"Validated {len(names)} skills ({standalone_count} standalone packages), "
        "version groups, the preview plugin, telemetry v2, and Doctor v2"
    )
    return 0


_PROXY_OWN_DUNDERS: frozenset[str] = frozenset(
    {
        "__class__",
        "__dict__",
        "__name__",
        "__doc__",
        "__package__",
        "__loader__",
        "__spec__",
        "__file__",
        "__cached__",
        "__builtins__",
    }
)
_CORE_MODULE = sys.modules[__name__]
_LIVE_PROXIES: weakref.WeakSet[types.ModuleType] = weakref.WeakSet()


class _CoreSyncModule(types.ModuleType):
    """Synchronizes direct attribute mutations on _validate_skills_core to all live proxies."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name not in _PROXY_OWN_DUNDERS:
            for proxy in list(_LIVE_PROXIES):
                proxy.__dict__[name] = value

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        if name not in _PROXY_OWN_DUNDERS:
            for proxy in list(_LIVE_PROXIES):
                proxy.__dict__.pop(name, None)


_CORE_MODULE.__class__ = _CoreSyncModule


class _CoreProxyModule(types.ModuleType):
    """Module proxy exposing real __dict__ attributes for pytest 9+ getattr_static & C-speed reads."""

    def __getattr__(self, name: str) -> object:
        return getattr(_CORE_MODULE, name)

    def __setattr__(self, name: str, value: object) -> None:
        if name in _PROXY_OWN_DUNDERS:
            super().__setattr__(name, value)
            return
        setattr(_CORE_MODULE, name, value)
        self.__dict__[name] = value
        for proxy in list(_LIVE_PROXIES):
            proxy.__dict__[name] = value

    def __delattr__(self, name: str) -> None:
        if name in _PROXY_OWN_DUNDERS:
            super().__delattr__(name)
            return
        if name in _CORE_MODULE.__dict__:
            delattr(_CORE_MODULE, name)
        elif name in self.__dict__:
            del self.__dict__[name]
        else:
            raise AttributeError(name)
        self.__dict__.pop(name, None)
        for proxy in list(_LIVE_PROXIES):
            proxy.__dict__.pop(name, None)

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | set(dir(_CORE_MODULE)))


def _install_module_proxy(ns: dict[str, object], module_name: str) -> None:
    """Bind a dynamically loaded scripts/validate-skills.py module directly to _CORE_MODULE."""
    target_mod: types.ModuleType | None = None
    registered = sys.modules.get(module_name)
    if isinstance(registered, types.ModuleType) and registered.__dict__ is ns:
        target_mod = registered
    else:
        frame = sys._getframe(1)
        while frame is not None:
            for val in frame.f_locals.values():
                if isinstance(val, types.ModuleType) and val.__dict__ is ns:
                    target_mod = val
                    break
            if target_mod is not None:
                break
            frame = frame.f_back
        if target_mod is None:
            for ref in gc.get_referrers(ns):
                if isinstance(ref, types.ModuleType) and ref.__dict__ is ns:
                    target_mod = ref
                    break

    if target_mod is not None:
        for key in list(ns):
            if key not in _PROXY_OWN_DUNDERS:
                del ns[key]
        for key, val in _CORE_MODULE.__dict__.items():
            if key not in _PROXY_OWN_DUNDERS:
                ns[key] = val
        ns["__doc__"] = _CORE_MODULE.__doc__
        target_mod.__class__ = _CoreProxyModule
        _LIVE_PROXIES.add(target_mod)
    else:
        for key, val in _CORE_MODULE.__dict__.items():
            if not key.startswith("__"):
                ns[key] = val


if __name__ == "__main__":
    raise SystemExit(main())
