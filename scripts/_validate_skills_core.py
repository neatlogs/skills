#!/usr/bin/env python3
"""Validate public skill packages without executing skill content.

The release workflow packages every ``skills/*/SKILL.md`` directory. This
validator makes that implicit contract a PR gate: package identity, local links,
plugin metadata, and archive boundaries must be correct before publication.
"""

from __future__ import annotations

import collections
import functools
import hashlib
import json
import math
import os
import posixpath
import re
import stat
import sys
import threading
import time
import types
from collections import OrderedDict
from pathlib import Path

_ORIG_OS_OPEN = os.open
_ORIG_OS_READ = os.read
_ORIG_OS_SCANDIR = os.scandir
_ORIG_OS_LSTAT = os.lstat

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
_INIT_ROOT = ROOT
_INIT_SKILLS_DIR = SKILLS_DIR
_INIT_REPO_ROOT_STR = os.path.realpath(os.fspath(ROOT))
_INIT_REPO_ROOT_PREFIX = _INIT_REPO_ROOT_STR + os.sep


_MD_INLINE_SCAN_TOKEN_RE = re.compile(r"\\[\s\S]|`+|\[+|\]|\r?\n[ \t]*\r?\n")
_MD_PARA_BREAK_RE = re.compile(r"\r?\n[ \t]*\r?\n")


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


def _is_image_bracket_opener(text: str, open_b: int) -> bool:
    if open_b <= 0 or text[open_b - 1] != "!":
        return False
    bs = 0
    k = open_b - 2
    while k >= 0 and text[k] == "\\":
        bs += 1
        k -= 1
    return (bs & 1) == 0


def _has_inline_link_marker(text: str) -> bool:
    if "]" not in text or "(" not in text:
        return False
    if text.isascii():
        return "](" in text
    n_m1 = len(text) - 1
    idx = text.find("]")
    steps = 0
    while 0 <= idx < n_m1:
        if text[idx + 1] == "(":
            return True
        steps += 1
        if steps >= 32:
            return "](" in text[idx + 1 :]
        idx = text.find("]", idx + 1)
    return False


def _has_any_link_marker(text: str) -> bool:
    if "]" not in text:
        return False
    if "(" not in text and ":" not in text:
        return False
    if text.isascii():
        return "](" in text or "]:" in text
    n_m1 = len(text) - 1
    idx = text.find("]")
    steps = 0
    while 0 <= idx < n_m1:
        nxt = text[idx + 1]
        if nxt == "(" or nxt == ":":
            return True
        steps += 1
        if steps >= 32:
            tail = text[idx + 1 :]
            return "](" in tail or "]:" in tail
        idx = text.find("]", idx + 1)
    return False


_CLEAN_SIMPLE_LINK_DEST_RE = re.compile(r"[^\x00- \x7f<>()\\]+\)")


def _backticks_clean_before_link(
    seg_str: str,
    p_start: int,
    lb: int,
    lbl: str,
    check_para_break: bool,
) -> bool:
    if (
        check_para_break
        and _MD_PARA_BREAK_RE.search(seg_str, p_start, lb) is not None
    ):
        return False
    if seg_str.find("``", p_start, lb) == -1:
        if seg_str.count("`", p_start, lb) & 1:
            return False
    else:
        cur = p_start
        open_len = 0
        while True:
            bt = seg_str.find("`", cur, lb)
            if bt == -1:
                break
            run_end = bt + 1
            while run_end < lb and seg_str[run_end] == "`":
                run_end += 1
            rlen = run_end - bt
            if open_len == 0:
                open_len = rlen
            elif rlen == open_len:
                open_len = 0
            else:
                return False
            cur = run_end
        if open_len != 0:
            return False
    if "`" in lbl:
        if (
            len(lbl) >= 3
            and lbl[0] == "`"
            and lbl[-1] == "`"
            and "`" not in lbl[1:-1]
        ):
            return True
        if (
            len(lbl) >= 5
            and lbl.startswith("``")
            and lbl.endswith("``")
            and "`" not in lbl[2:-2]
        ):
            return True
        return False
    return True


def _try_fast_split_inline_links(out: str) -> tuple[str, ...] | None:
    """Fast C `split('](')` inline link extractor for oversized LF/CRLF prose (`> 131,072` chars)."""
    if "```" in out or _has_exotic_linebreaks(out):
        return None
    if "\\" in out and (
        "\\[" in out
        or "\\]" in out
        or "\\(" in out
        or "\\)" in out
        or "\\`" in out
        or "\\\\" in out
    ):
        return None
    segs = out.split("](")
    n_segs = len(segs)
    if n_segs == 1:
        return ()
    has_cr = "\r" in out
    has_bt_any = "`" in out
    check_para_break = has_bt_any and (
        "\n " in out
        or "\n\t" in out
        or "\\\n" in out
        or (has_cr and ("\\\r" in out or "\n\r\n" in out))
    )

    def _valid_left_tail(seg_str: str, start_idx: int) -> bool:
        lb = seg_str.rfind("[", start_idx)
        if lb == -1:
            return False
        p_lf = seg_str.rfind("\n\n", start_idx, lb)
        if p_lf > start_idx and seg_str[p_lf - 1] in ("\\", "\r"):
            p_lf = -1
        p_crlf = seg_str.rfind("\r\n\r\n", start_idx, lb) if has_cr else -1
        if p_crlf > start_idx and seg_str[p_crlf - 1] == "\\":
            p_crlf = -1
        if p_crlf > p_lf:
            p_start = p_crlf + 4
        elif p_lf != -1:
            p_start = p_lf + 2
        else:
            p_start = start_idx
        if seg_str.find("[", p_start, lb) != -1:
            return False
        lbl_start = lb + 1
        if (
            seg_str.find("\n", lbl_start) != -1
            or seg_str.find("]", lbl_start) != -1
        ):
            return False
        if (
            has_bt_any
            and seg_str.find("`", p_start) != -1
            and not _backticks_clean_before_link(
                seg_str, p_start, lb, seg_str[lbl_start:], check_para_break
            )
        ):
            return False
        return True

    if not _valid_left_tail(segs[0], 0):
        return None
    match_dest = _CLEAN_SIMPLE_LINK_DEST_RE.match
    mid_slice = segs[1 : n_segs - 1]
    unique_mids = set(mid_slice)
    mid_map: dict[str, str] = {}
    for seg in unique_mids:
        m = match_dest(seg)
        if m is None or not _valid_left_tail(seg, m.end()):
            return None
        mid_map[seg] = seg[: m.end() - 1]

    m_last = match_dest(segs[-1])
    if m_last is None:
        return None
    last_dest = segs[-1][: m_last.end() - 1]
    if len(mid_map) == 1 and mid_slice:
        only_dest = next(iter(mid_map.values()))
        res = [only_dest] * len(mid_slice)
        res.append(last_dest)
        return tuple(res)
    res = [mid_map[s] for s in mid_slice]
    res.append(last_dest)
    return tuple(res)


def _scan_inline_markdown_links(
    text: str, *, _fences_stripped: bool = False
) -> tuple[str, ...]:
    if not _has_inline_link_marker(text):
        return ()
    if not _fences_stripped and ("```" in text or "~~~" in text):
        if len(text) > 131_072:
            fast_parts = _try_fast_lf_fence_parts(text)
            if fast_parts is not None:
                return _extract_links_from_fast_fence_parts(
                    fast_parts, include_ref_links=False
                )
        text = _strip_fenced_code_blocks(text)
    last_anchor = text.rfind("](")
    if last_anchor == -1:
        return ()
    if last_anchor > 131_072:
        fast_res = _try_fast_split_inline_links(text)
        if fast_res is not None:
            return fast_res
    n = len(text)
    results: list[str] = []
    bracket_stack: list[int] = []
    min_non_image_open_pos = -1
    state: list[object] = [0, {}, {}]
    dead_ticks: dict[int, int] = {}
    para_end = -1
    checked_anchor = -1
    pos = 0
    has_cr_scan = "\r" in text
    search_tok = _MD_INLINE_SCAN_TOKEN_RE.search
    while pos <= last_anchor:
        if not bracket_stack and pos > checked_anchor:
            anchor = text.find("](", pos)
            if anchor == -1:
                break
            checked_anchor = anchor
            pb_lf = text.rfind("\n\n", pos, anchor)
            if pb_lf != -1 and pb_lf > 0 and text[pb_lf - 1] in ("\\", "\r"):
                pb_lf = -1
            pb_crlf = text.rfind("\r\n\r\n", pos, anchor) if has_cr_scan else -1
            if pb_crlf != -1 and pb_crlf > 0 and text[pb_crlf - 1] == "\\":
                pb_crlf = -1
            if pb_crlf > pb_lf:
                pos = pb_crlf + 4
            elif pb_lf != -1:
                pos = pb_lf + 2
            first_b = text.find("[", pos, anchor)
            p_guard = pos - 1 if pos > 0 else 0
            if first_b == -1:
                if text.find("`", pos, anchor) == -1 or (
                    text.find("``", pos, anchor) == -1
                    and text.find("\\`", p_guard, anchor) == -1
                    and (text.count("`", pos, anchor) & 1) == 0
                    and _MD_PARA_BREAK_RE.search(text, pos, anchor) is None
                ):
                    pos = anchor + 2
                    continue
            elif (
                text.find("[", first_b + 1, anchor) == -1
                and (
                    first_b == 0
                    or (text[first_b - 1] != "!" and text[first_b - 1] != "\\")
                )
                and text.find("\n", first_b + 1, anchor) == -1
                and text.find("\r", first_b + 1, anchor) == -1
                and (
                    text.find("`", pos, first_b) == -1
                    or (
                        text.find("``", pos, first_b) == -1
                        and text.find("\\`", p_guard, first_b) == -1
                        and (text.count("`", pos, first_b) & 1) == 0
                        and _MD_PARA_BREAK_RE.search(text, pos, first_b) is None
                    )
                )
            ):
                lbl_ok = (
                    text.find("`", first_b + 1, anchor) == -1
                    and text.find("]", first_b + 1, anchor) == -1
                    and (anchor == first_b + 1 or text[anchor - 1] != "\\")
                ) or (
                    anchor - first_b >= 4
                    and text[first_b + 1] == "`"
                    and text[anchor - 1] == "`"
                    and text.find("`", first_b + 2, anchor - 1) == -1
                )
                if lbl_ok:
                    parsed = _parse_inline_link_target(text, anchor + 1, n, state)
                    if parsed is not None:
                        results.append(parsed[0])
                        min_non_image_open_pos = parsed[1] + 1
                        pos = parsed[1] + 1
                        continue
                    pos = anchor + 2
                    continue

        m = search_tok(text, pos)
        if m is None:
            break
        tok = m.group(0)
        t_start = m.start()
        c0 = tok[0]
        if c0 == "`":
            t_end = m.end()
            t_len = t_end - t_start
            if t_start >= para_end:
                pm = _MD_PARA_BREAK_RE.search(text, t_end)
                para_end = pm.start() if pm is not None else n
                dead_ticks.clear()
            if t_end <= dead_ticks.get(t_len, -1):
                pos = t_end
                continue
            scan_b = t_end
            close_b = -1
            while scan_b < para_end:
                cand = text.find(tok, scan_b, para_end)
                if cand == -1:
                    break
                end_cand = cand + t_len
                if (cand == 0 or text[cand - 1] != "`") and (
                    end_cand >= n or text[end_cand] != "`"
                ):
                    close_b = end_cand
                    break
                while end_cand < n and text[end_cand] == "`":
                    end_cand += 1
                scan_b = end_cand
            if close_b != -1:
                pos = close_b
            else:
                dead_ticks[t_len] = para_end
                pos = t_end
            continue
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
            is_img = _is_image_bracket_opener(text, open_b)
            if (is_img or open_b >= min_non_image_open_pos) and (
                t_start + 1 < n and text[t_start + 1] == "("
            ):
                parsed = _parse_inline_link_target(text, t_start + 1, n, state)
                if parsed is not None:
                    dest, close_p = parsed
                    results.append(dest)
                    if not is_img:
                        min_non_image_open_pos = close_p + 1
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
_RAW_MARKDOWN_REF_LINK_RE = re.compile(
    r"(?m)^[ \t]{0,3}\[(?!\^)[^\[\]\r\n]+\]:[ \t]*<?([^\s>]+)>?"
)
_SINGLE_LINE_REF_LINK_RE = re.compile(
    r"[ \t]{0,3}\[(?!\^)[^\[\]\r\n]+\]:[ \t]*<?([^\s>]+)>?"
)


class _MarkdownRefLinkScanner:
    """Linear-time O(N) C-fastsearch wrapper for reference-style Markdown link definitions."""

    __slots__ = ("pattern", "flags")

    def __init__(self) -> None:
        self.pattern = _RAW_MARKDOWN_REF_LINK_RE.pattern
        self.flags = _RAW_MARKDOWN_REF_LINK_RE.flags

    def finditer(
        self, text: str, pos: int = 0, endpos: int = sys.maxsize
    ):
        n = len(text)
        cur = 0 if pos < 0 else pos
        lim = n if endpos > n else endpos
        if cur >= lim or text.find("]:", cur, lim) == -1:
            return
        scan_pos = cur
        while scan_pos < lim:
            colon_idx = text.find("]:", scan_pos, lim)
            if colon_idx == -1:
                return
            nl_b = text.rfind("\n", 0, colon_idx)
            line_start = 0 if nl_b == -1 else nl_b + 1
            if line_start >= cur:
                m = _SINGLE_LINE_REF_LINK_RE.match(text, line_start, lim)
                if m is not None:
                    yield m
                    nl_a = text.find("\n", m.end(), lim)
                    if nl_a == -1:
                        return
                    scan_pos = nl_a + 1
                    continue
            nl_a = text.find("\n", colon_idx + 2, lim)
            if nl_a == -1:
                return
            scan_pos = nl_a + 1

    def search(
        self, text: str, pos: int = 0, endpos: int = sys.maxsize
    ) -> re.Match[str] | None:
        for m in self.finditer(text, pos, endpos):
            return m
        return None

    def findall(
        self, text: str, pos: int = 0, endpos: int = sys.maxsize
    ) -> list[str]:
        return [m.group(1) for m in self.finditer(text, pos, endpos)]


MARKDOWN_REF_LINK = _MarkdownRefLinkScanner()
VALID_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
AWS_ACCESS_KEY = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
_DEFAULT_AWS_KEY_RE = AWS_ACCESS_KEY
_AWS_BYTES_PRE_RE = re.compile(rb"A[KS]IA[A-Z0-9]{16}")
def _aws_bytes_may_have_default_key(data: bytes) -> bool:
    if len(data) >= 16_384 and b"AKIA" not in data and b"ASIA" not in data:
        return False
    return _AWS_BYTES_PRE_RE.search(data) is not None


CONTRACT_DIR = ROOT / "contracts" / "v2"
DOCTOR_CONTRACT_DIR = ROOT / "contracts" / "doctor" / "v2"
SUPPORT_MANIFEST = ROOT / "contracts" / "launch-support-manifest.json"
PLUGIN_DIR = ROOT / "plugins" / "neatlogs"
PLUGIN_SKILLS_DIR = PLUGIN_DIR / "skills"
_INIT_PLUGIN_SKILLS_DIR = PLUGIN_SKILLS_DIR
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
_DEFAULT_FORBIDDEN_SDK_IDENTIFIERS = FORBIDDEN_SDK_IDENTIFIERS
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
def _build_cli_040_indices(
    commands: frozenset[str],
) -> tuple[frozenset[str], frozenset[str], frozenset[str], dict[str, int]]:
    groups_set: set[str] = set()
    prefixes_set: set[str] = set()
    non_leaf_set: set[str] = set()
    max_depth: dict[str, int] = {}
    for cmd in commands:
        parts = cmd.split()
        if not parts:
            continue
        g0 = parts[0]
        groups_set.add(g0)
        n = len(parts)
        if n > max_depth.get(g0, 0):
            max_depth[g0] = n
        acc = g0
        for k in range(1, n):
            prefixes_set.add(acc)
            non_leaf_set.add(acc)
            acc = f"{acc} {parts[k]}"
        prefixes_set.add(acc)
    return (
        frozenset(groups_set),
        frozenset(prefixes_set),
        frozenset(non_leaf_set),
        max_depth,
    )


def _compile_cli_group_slash_shorthand_re(
    groups: frozenset[str],
) -> re.Pattern[str] | None:
    if not groups:
        return None
    alt = "|".join(sorted((re.escape(g) for g in groups), key=len, reverse=True))
    return re.compile(
        rf"(?<![a-z])(?:{alt})(?![a-z0-9-]|/[a-z][a-z0-9-])[^a-z`\n]+"
        rf"(?:[a-z][a-z0-9-]*(?![a-z0-9-]|/[a-z][a-z0-9-])[^a-z`\n]+)?"
        rf"[a-z][a-z0-9-]*/[a-z][a-z0-9-]+"
    )


(
    SHIPPED_CLI_040_GROUPS,
    SHIPPED_CLI_040_PREFIXES,
    _NON_LEAF_CLI_PREFIXES,
    _MAX_GROUP_DEPTH,
) = _build_cli_040_indices(SHIPPED_CLI_040_COMMANDS)
_CLI_GROUP_SLASH_SHORTHAND_RE = _compile_cli_group_slash_shorthand_re(
    SHIPPED_CLI_040_GROUPS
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
_CLI_PRE_SHELL_STOPS: frozenset[str] = frozenset(
    ("|", "||", "&&", ";", ">", "<", "2>&1", "2>/dev/null", "#", ")")
)
_CLI_POST_SHELL_STOPS: frozenset[str] = _CLI_PRE_SHELL_STOPS | frozenset(("--",))
_CLI_POST_VALUE_FLAGS: frozenset[str] = CLI_GLOBAL_VALUE_FLAGS | frozenset(("--dir",))
CLI_PIPE_RHS_RE = re.compile(
    r"(?:npx\b|neatlogs(?:-cli)?\b|env\b|[A-Z_][A-Z0-9_]*=|\$BASE\b|\"?\$\{BASE\[@\]\}\"?)"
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
    r"^(?:env[ \t]+(?:-u[ \t]+\S+[ \t]+)*|[A-Z_][A-Z0-9_]*=(?:\"(?:\\[\s\S]|[^\"\\])*\"|'[^']*'|\S+)[ \t]+)+"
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
_RAW_DOWNLOAD_DOCTOR_COMMAND_RE = re.compile(
    r"(?:\bnpx\b|\bpnpm[ \t]+dlx\b|\byarn[ \t]+dlx\b|\bbunx\b|\buvx\b|"
    r"\bpipx[ \t]+run\b|\bgo[ \t]+run\b)[^\n`]*\bdoctor\b",
    re.IGNORECASE,
)
_DOWNLOAD_DOCTOR_RUNNER_RE = re.compile(
    r"\bnpx\b|\bpnpm[ \t]+dlx\b|\byarn[ \t]+dlx\b|\bbunx\b|\buvx\b|"
    r"\bpipx[ \t]+run\b|\bgo[ \t]+run\b",
    re.IGNORECASE,
)
_DOCTOR_WORD_CI_RE = re.compile(r"\bdoctor\b", re.IGNORECASE)


class _DownloadDoctorCommandScanner:
    """Linear-time O(N) regex-compatible wrapper around `_RAW_DOWNLOAD_DOCTOR_COMMAND_RE`."""

    __slots__ = ("pattern", "flags")

    def __init__(self) -> None:
        self.pattern = _RAW_DOWNLOAD_DOCTOR_COMMAND_RE.pattern
        self.flags = _RAW_DOWNLOAD_DOCTOR_COMMAND_RE.flags

    def finditer(
        self, text: str, pos: int = 0, endpos: int = sys.maxsize
    ):
        n = len(text)
        cur = 0 if pos < 0 else pos
        lim = n if endpos > n else endpos
        if cur >= lim or ("d" not in text and "D" not in text):
            return
        text_low = text.lower()
        if len(text_low) == n:
            if text_low.find("doctor", cur, lim) == -1:
                return
            seg_floor = cur
            scan_pos = cur
            while scan_pos < lim:
                idx = text_low.find("doctor", scan_pos, lim)
                if idx == -1:
                    return
                if _DOCTOR_WORD_LOWER_RE.match(text_low, idx, lim) is None:
                    scan_pos = idx + 6
                    continue
                doc_start = idx
                doc_end = idx + 6
                nl_b = text.rfind("\n", seg_floor, doc_start)
                bt_b = text.rfind("`", seg_floor, doc_start)
                sep_b = nl_b if nl_b > bt_b else bt_b
                seg_start = seg_floor if sep_b == -1 else sep_b + 1

                nl_a = text.find("\n", doc_end, lim)
                bt_a = text.find("`", doc_end, lim)
                if nl_a == -1:
                    seg_end = lim if bt_a == -1 else bt_a
                else:
                    seg_end = nl_a if (bt_a == -1 or nl_a < bt_a) else bt_a

                last_doc_start = doc_start
                scan_d = doc_end
                while scan_d < seg_end:
                    nxt = text_low.find("doctor", scan_d, seg_end)
                    if nxt == -1:
                        break
                    if _DOCTOR_WORD_LOWER_RE.match(text_low, nxt, seg_end) is not None:
                        last_doc_start = nxt
                    scan_d = nxt + 6

                if last_doc_start > seg_start:
                    rm = _DOWNLOAD_DOCTOR_RUNNER_RE.search(
                        text, seg_start, last_doc_start
                    )
                    if rm is not None:
                        m = _RAW_DOWNLOAD_DOCTOR_COMMAND_RE.search(
                            text, rm.start(), seg_end
                        )
                        if m is not None:
                            yield m
                seg_floor = seg_end + 1
                scan_pos = seg_floor
            return

        while cur < lim:
            dm = _DOCTOR_WORD_CI_RE.search(text, cur, lim)
            if dm is None:
                return
            doc_start = dm.start()
            doc_end = dm.end()
            nl_b = text.rfind("\n", cur, doc_start)
            bt_b = text.rfind("`", cur, doc_start)
            sep_b = nl_b if nl_b > bt_b else bt_b
            seg_start = cur if sep_b == -1 else sep_b + 1

            nl_a = text.find("\n", doc_end, lim)
            bt_a = text.find("`", doc_end, lim)
            if nl_a == -1:
                seg_end = lim if bt_a == -1 else bt_a
            else:
                seg_end = nl_a if (bt_a == -1 or nl_a < bt_a) else bt_a

            last_doc_start = doc_start
            last_doc_end = doc_end
            while True:
                next_dm = _DOCTOR_WORD_CI_RE.search(text, last_doc_end, seg_end)
                if next_dm is None:
                    break
                last_doc_start = next_dm.start()
                last_doc_end = next_dm.end()

            if last_doc_start > seg_start:
                rm = _DOWNLOAD_DOCTOR_RUNNER_RE.search(text, seg_start, last_doc_start)
                if rm is not None:
                    m = _RAW_DOWNLOAD_DOCTOR_COMMAND_RE.search(
                        text, rm.start(), seg_end
                    )
                    if m is not None:
                        yield m
            cur = seg_end + 1

    def search(
        self, text: str, pos: int = 0, endpos: int = sys.maxsize
    ) -> re.Match[str] | None:
        for m in self.finditer(text, pos, endpos):
            return m
        return None

    def findall(
        self, text: str, pos: int = 0, endpos: int = sys.maxsize
    ) -> list[str]:
        return [m.group(0) for m in self.finditer(text, pos, endpos)]


DOWNLOAD_DOCTOR_COMMAND = _DownloadDoctorCommandScanner()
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
_DEFAULT_STALE_DOCTOR_PHRASES = STALE_DOCTOR_PHRASES
_STALE_DOCTOR_PHRASES_SYNCED_TUPLE: tuple[str, ...] = STALE_DOCTOR_PHRASES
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
_DEFAULT_INTERNAL_DOCTOR_TERMS = INTERNAL_DOCTOR_TERMS
_STALE_DOCTOR_PHRASES_LOWER: tuple[tuple[str, str], ...] = tuple(
    (phrase, phrase.lower()) for phrase in STALE_DOCTOR_PHRASES
)
_INTERNAL_DOCTOR_TERMS_LOWER: tuple[tuple[str, str], ...] = tuple(
    (term, term.lower()) for term in INTERNAL_DOCTOR_TERMS
)
_STALE_DOCTOR_PHRASES_LOWER_BYTES: tuple[tuple[str, bytes], ...] = tuple(
    (phrase, phrase_lower.encode("ascii"))
    for phrase, phrase_lower in _STALE_DOCTOR_PHRASES_LOWER
)
_INTERNAL_DOCTOR_TERMS_LOWER_BYTES: tuple[tuple[str, bytes], ...] = tuple(
    (term, term_lower.encode("ascii"))
    for term, term_lower in _INTERNAL_DOCTOR_TERMS_LOWER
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
    if (
        STALE_DOCTOR_PHRASES is not _DEFAULT_STALE_DOCTOR_PHRASES
        and STALE_DOCTOR_PHRASES != _DEFAULT_STALE_DOCTOR_PHRASES
    ):
        return True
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
    if (
        INTERNAL_DOCTOR_TERMS is not _DEFAULT_INTERNAL_DOCTOR_TERMS
        and INTERNAL_DOCTOR_TERMS != _DEFAULT_INTERNAL_DOCTOR_TERMS
    ):
        return True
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


_STALE_DOCTOR_NEATLOGS_BYTES_RE = re.compile(
    rb"neatlogs(?:\.doctor/v1|/wizard@latest doctor|\.verification\.marker|-verification:)"
)
_STALE_DOCTOR_UNDERSCORE_BYTES_RE = re.compile(
    rb"_(?:version: 1|sdk_fixture|context|offset)"
)


def _may_have_stale_doctor_phrase_bytes(lowered_bytes: bytes) -> bool:
    if (
        STALE_DOCTOR_PHRASES is not _DEFAULT_STALE_DOCTOR_PHRASES
        and STALE_DOCTOR_PHRASES != _DEFAULT_STALE_DOCTOR_PHRASES
    ):
        return True
    return (
        b"/api/diagnostics/" in lowered_bytes
        or _STALE_DOCTOR_NEATLOGS_BYTES_RE.search(lowered_bytes) is not None
        or _STALE_DOCTOR_UNDERSCORE_BYTES_RE.search(lowered_bytes) is not None
    )


def _may_have_internal_doctor_term_bytes(lowered_bytes: bytes) -> bool:
    if (
        INTERNAL_DOCTOR_TERMS is not _DEFAULT_INTERNAL_DOCTOR_TERMS
        and INTERNAL_DOCTOR_TERMS != _DEFAULT_INTERNAL_DOCTOR_TERMS
    ):
        return True
    return (
        b"diagnostic-" in lowered_bytes
        or (
            b"_" in lowered_bytes
            and (
                b"raw_" in lowered_bytes
                or b"doctor_probe_stage_receipts" in lowered_bytes
                or b"storage_consumer" in lowered_bytes
            )
        )
        or b"ingestiondiagnostics" in lowered_bytes
        or b"kafka topic" in lowered_bytes
        or b"clickhouse" in lowered_bytes
        or b"postgresql" in lowered_bytes
        or b"object key" in lowered_bytes
        or b"consumer offset" in lowered_bytes
        or b"redis" in lowered_bytes
        or b"trace finalizer" in lowered_bytes
    )


def _find_stale_doctor_phrases_from_bytes(
    data: bytes, decoded_opt: str | None = None
) -> tuple[str, ...]:
    # Fall back to Unicode str.lower() if phrases were overridden with non-ASCII entries
    # or if U+212A KELVIN SIGN (\xe2\x84\xaa) or U+0130 ('İ', \xc4\xb0) appears in data.
    if (
        len(_STALE_DOCTOR_PHRASES_LOWER_BYTES) != len(STALE_DOCTOR_PHRASES)
        or (b"\xaa" in data and b"\xe2\x84\xaa" in data)
        or (b"\xb0" in data and b"\xc4\xb0" in data)
    ):
        text = (
            decoded_opt
            if decoded_opt is not None
            else data.decode("utf-8", errors="ignore")
        )
        lowered = text.lower()
        if not _may_have_stale_doctor_phrase(lowered):
            return ()
        return tuple(
            phrase
            for phrase, phrase_lower in _STALE_DOCTOR_PHRASES_LOWER
            if phrase_lower in lowered
        )
    low_b = data.lower()
    if not _may_have_stale_doctor_phrase_bytes(low_b):
        return ()
    return tuple(
        phrase
        for phrase, phrase_b in _STALE_DOCTOR_PHRASES_LOWER_BYTES
        if phrase_b in low_b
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


_LINEBREAK_CHARS: frozenset[str] = frozenset(
    ("\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
)


def _extract_frontmatter_header(text: str) -> tuple[bool, bool, str]:
    """Locate opening and closing YAML `---` lines in O(header_size) without splitting body."""
    if text.startswith("---\n"):
        after_open = 4
    elif text.startswith("---\r\n"):
        after_open = 5
    else:
        n = len(text)
        i = 0
        while i < n and text[i] not in _LINEBREAK_CHARS and text[i].isspace():
            i += 1
        if not text.startswith("---", i):
            return (False, False, "")
        i += 3
        while i < n and text[i] not in _LINEBREAK_CHARS and text[i].isspace():
            i += 1
        if i == n:
            return (True, False, "")
        ch = text[i]
        if ch not in _LINEBREAK_CHARS:
            return (False, False, "")
        after_open = (
            i + 2 if (ch == "\r" and i + 1 < n and text[i + 1] == "\n") else i + 1
        )

    n = len(text)
    search_pos = after_open
    while search_pos <= n:
        cand = text.find("---", search_pos)
        if cand == -1:
            return (True, False, text[after_open:])
        b = cand - 1
        while b >= after_open and text[b] not in _LINEBREAK_CHARS and text[b].isspace():
            b -= 1
        at_line_start = (b < after_open) or (text[b] in _LINEBREAK_CHARS)
        if at_line_start:
            f = cand + 3
            while f < n and text[f] not in _LINEBREAK_CHARS and text[f].isspace():
                f += 1
            if f == n or text[f] in _LINEBREAK_CHARS:
                return (True, True, text[after_open : b + 1])
        end_dash = cand + 3
        while end_dash < n and text[end_dash] == "-":
            end_dash += 1
        search_pos = end_dash
    return (True, False, text[after_open:])


def _read_frontmatter_prefix_text(path: Path) -> str:
    """Read an initial 8 KiB binary chunk and read the rest only if frontmatter exceeds 8 KiB."""
    with open(path, "rb") as fh:
        chunk = fh.read(8192)
        if len(chunk) < 8192:
            return chunk.decode("utf-8")
        nl = chunk.rfind(b"\n")
        if nl != -1:
            prefix_text = chunk[: nl + 1].decode("utf-8")
            has_open, has_close, _ = _extract_frontmatter_header(prefix_text)
            if not has_open or has_close:
                return prefix_text
        rest = fh.read()
    return (chunk + rest).decode("utf-8")


def _parse_frontmatter(text: str) -> dict[str, str]:
    has_open, has_close, header_text = _extract_frontmatter_header(text)
    if not has_open:
        raise ValueError("missing opening YAML frontmatter delimiter")
    if not has_close:
        raise ValueError("missing closing YAML frontmatter delimiter")

    fields: dict[str, str] = {}
    current_key: str | None = None
    for line in header_text.splitlines():
        if line[:1].isspace() and current_key is not None:
            fields[current_key] = f"{fields[current_key]} {line.strip()}".strip()
            continue
        match = FRONTMATTER_FIELD_RE.match(line)
        if match:
            current_key, value = match.groups()
            fields[current_key] = "" if value in {">", "|"} else value.strip("\"' ")
        elif line.strip():
            current_key = None
    return fields


def frontmatter(path: Path) -> dict[str, str]:
    return _parse_frontmatter(_read_frontmatter_prefix_text(path))


def _validate_single_line_description_text(
    text: str, errors: list[str], label: str
) -> None:
    has_open, has_close, header_text = _extract_frontmatter_header(text)
    if not has_open:
        return

    if has_close or len(header_text) <= 65_536:
        line_iter = header_text.splitlines()
    else:
        line_iter = (m.group(0) for m in re.finditer(r"[^\r\n]*", header_text))

    in_description = False
    for line in line_iter:
        if not has_close and line.strip() == "---":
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
        _read_frontmatter_prefix_text(path), errors, label
    )


_MAX_CACHED_MARKDOWN_CHARS = 65_536
_CacheInfo = getattr(functools, "_CacheInfo", None) or collections.namedtuple(
    "CacheInfo", ("hits", "misses", "maxsize", "currsize")
)


def _text_digest_key(text: str) -> tuple[int, bool, bytes]:
    n = len(text)
    raw = text.encode("utf-8", "surrogatepass")
    return (n, len(raw) == n, hashlib.sha256(raw).digest()[:16])


def _bytes_and_text_digest_key(
    data: bytes, text: str
) -> tuple[int, bool, bytes]:
    n = len(text)
    return (n, len(data) == n, hashlib.sha256(data).digest()[:16])


class _DigestLRUCache:
    """Bounded OrderedDict LRU keyed by 16-byte SHA-256 digests instead of raw strings."""

    __slots__ = (
        "_fn",
        "_maxsize",
        "_key_fn",
        "_data",
        "_hits",
        "_misses",
        "_lock",
        "__wrapped__",
    )

    def __init__(self, fn, maxsize: int = 1024, key_fn=_text_digest_key) -> None:
        self._fn = fn
        self._maxsize = maxsize
        self._key_fn = key_fn
        self._data: OrderedDict[object, object] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._lock = threading.RLock()
        self.__wrapped__ = fn

    def __call__(self, *args: object) -> object:
        return self.call_with_key(self._key_fn(*args), *args)

    def call_with_key(self, key: object, *args: object) -> object:
        data = self._data
        with self._lock:
            if key in data:
                self._hits += 1
                data.move_to_end(key)
                return data[key]
            self._misses += 1
        val = self._fn(*args)
        with self._lock:
            data[key] = val
            data.move_to_end(key)
            while len(data) > self._maxsize:
                data.popitem(last=False)
        return val

    def cache_info(self):
        with self._lock:
            return _CacheInfo(self._hits, self._misses, self._maxsize, len(self._data))

    def cache_clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._hits = 0
            self._misses = 0


@functools.lru_cache(maxsize=64)
def _fence_close_re(fence_char: str, fence_len: int) -> re.Pattern[str]:
    return re.compile(
        rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*\r?\n?$"
    )


def _fence_line_start_if_indented_0_to_3(text: str, cand: int) -> int:
    """Return line start index if `cand` is preceded by 0..3 spaces/tabs since `\\n`/BOF, else -1."""
    if cand == 0 or text[cand - 1] == "\n":
        return cand
    c1 = text[cand - 1]
    if c1 != " " and c1 != "\t":
        return -1
    if cand == 1 or text[cand - 2] == "\n":
        return cand - 1
    c2 = text[cand - 2]
    if c2 != " " and c2 != "\t":
        return -1
    if cand == 2 or text[cand - 3] == "\n":
        return cand - 2
    c3 = text[cand - 3]
    if (c3 == " " or c3 == "\t") and (cand == 3 or text[cand - 4] == "\n"):
        return cand - 3
    return -1


def _has_non_lf_linebreaks(text: str) -> bool:
    if (
        "\r" in text
        or "\x0b" in text
        or "\x0c" in text
        or "\x1c" in text
        or "\x1d" in text
        or "\x1e" in text
    ):
        return True
    return not text.isascii() and (
        "\x85" in text or "\u2028" in text or "\u2029" in text
    )


def _has_exotic_linebreaks(text: str) -> bool:
    if (
        "\x0b" in text
        or "\x0c" in text
        or "\x1c" in text
        or "\x1d" in text
        or "\x1e" in text
    ):
        return True
    if "\r" in text and text.count("\r") != text.count("\r\n"):
        return True
    return not text.isascii() and (
        "\x85" in text or "\u2028" in text or "\u2029" in text
    )


def _strip_fenced_code_blocks_linewise(text: str) -> str:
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
                        out.append("\n")
                        continue
            out.append(line)
        elif close_re is not None and fence_char in line and close_re.match(line):
            fence_char = None
            close_re = None
    return "".join(out)


_EXOTIC_FENCE_CHARS: frozenset[str] = frozenset(
    ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
)


def _try_fast_lf_fence_parts(text: str) -> list[str] | None:
    """Split oversized (`> 131,072` chars) single-fence-type LF/CRLF Markdown on column-0 3-char fences."""
    has_bt = "```" in text
    has_tl = "~~~" in text
    if has_bt == has_tl or _has_exotic_linebreaks(text):
        return None
    delim = "```" if has_bt else "~~~"
    delim4 = "````" if has_bt else "~~~~"
    if delim4 in text:
        return None
    parts = text.split(delim)
    n_p = len(parts)
    p0 = parts[0]
    if p0 and p0[-1] != "\n":
        return None
    for od in set(parts[1 : n_p - 1 : 2]):
        if not od or od[-1] != "\n":
            return None
        if has_bt and "`" in od and "`" in od[: od.find("\n")]:
            return None
    if (n_p & 1) == 0:
        last_od = parts[-1]
        if has_bt and "`" in last_od:
            nl = last_od.find("\n")
            if nl == -1 or "`" in last_od[:nl]:
                return None
    for ev in set(parts[2 : n_p - 1 : 2]):
        if (
            not ev
            or ev[-1] != "\n"
            or (ev[0] != "\n" and not ev.startswith("\r\n"))
        ):
            return None
    if n_p & 1:
        last_ev = parts[-1]
        if (
            last_ev
            and last_ev[0] != "\n"
            and not last_ev.startswith("\r\n")
        ):
            return None
    return parts


def _strip_from_fast_fence_parts(parts: list[str]) -> str:
    if len(parts) & 1:
        return "".join(parts[::2]) + ("\n" if not parts[-1] else "")
    return "".join(parts[::2]) + "\n"


def _extract_links_from_fast_fence_parts(
    parts: list[str], *, include_ref_links: bool
) -> tuple[str, ...]:
    evens = parts[::2]
    n_evens = len(evens)
    mid_evens = evens[1 : n_evens - 1] if n_evens > 2 else []
    unique_mids = set(mid_evens)
    if n_evens > 64 and len(unique_mids) * 4 > n_evens:
        combined_prose = "\n\n".join(evens)
        inline_links = (
            _scan_inline_markdown_links(combined_prose, _fences_stripped=True)
            if _has_inline_link_marker(combined_prose)
            else ()
        )
        if not include_ref_links or ":" not in combined_prose or "]:" not in combined_prose:
            return inline_links
        return (*inline_links, *MARKDOWN_REF_LINK.findall(combined_prose))

    unique_chunks = set(unique_mids)
    unique_chunks.add(evens[0])
    if n_evens > 1:
        unique_chunks.add(evens[-1])

    inline_map: dict[str, tuple[str, ...]] = {}
    ref_map: dict[str, tuple[str, ...]] = {}
    any_inline = False
    any_ref = False
    for chunk in unique_chunks:
        inl = (
            _scan_inline_markdown_links(chunk, _fences_stripped=True)
            if _has_inline_link_marker(chunk)
            else ()
        )
        inline_map[chunk] = inl
        if inl:
            any_inline = True
        if include_ref_links and ":" in chunk and "]:" in chunk:
            refs = tuple(MARKDOWN_REF_LINK.findall(chunk))
            ref_map[chunk] = refs
            if refs:
                any_ref = True
        elif include_ref_links:
            ref_map[chunk] = ()

    if not any_inline and not any_ref:
        return ()

    inline_out: list[str] = []
    if any_inline:
        inline_out.extend(inline_map[evens[0]])
        if mid_evens:
            if len(unique_mids) == 1:
                mid_inl = inline_map[mid_evens[0]]
                if mid_inl:
                    inline_out.extend(mid_inl * len(mid_evens))
            else:
                for ev in mid_evens:
                    t_inl = inline_map[ev]
                    if t_inl:
                        inline_out.extend(t_inl)
        if n_evens > 1:
            inline_out.extend(inline_map[evens[-1]])

    if not any_ref:
        return tuple(inline_out)

    for ev in evens:
        t_ref = ref_map[ev]
        if t_ref:
            inline_out.extend(t_ref)
    return tuple(inline_out)


def _strip_fenced_code_blocks(text: str) -> str:
    """Remove lines inside backtick or tilde fenced code blocks, emitting `\\n` per block."""
    has_bt = "```" in text
    has_tl = "~~~" in text
    if not has_bt and not has_tl:
        return text
    if (has_bt and has_tl) or _has_exotic_linebreaks(text):
        return _strip_fenced_code_blocks_linewise(text)
    if len(text) > 131_072 and "\r" not in text:
        fast_parts = _try_fast_lf_fence_parts(text)
        if fast_parts is not None:
            return _strip_from_fast_fence_parts(fast_parts)

    fch = "`" if has_bt else "~"
    delim3 = "```" if has_bt else "~~~"
    n = len(text)
    pos = 0
    copy_start = 0
    chunks: list[str] | None = None
    find = text.find

    while pos < n:
        cand = find(delim3, pos)
        if cand == -1:
            break
        if cand == 0 or text[cand - 1] == "\n":
            line_start = cand
        else:
            prev = text[0 if cand < 4 else cand - 4 : cand]
            if any(ch in _EXOTIC_FENCE_CHARS for ch in prev):
                return _strip_fenced_code_blocks_linewise(text)
            line_start = _fence_line_start_if_indented_0_to_3(text, cand)
            if line_start == -1:
                nl = find("\n", cand + 3)
                if nl == -1:
                    break
                pos = nl + 1
                continue

        mend = cand + 3
        if mend < n and text[mend] == fch:
            while mend < n and text[mend] == fch:
                mend += 1
        nl = find("\n", mend)
        info_end = (
            n
            if nl == -1
            else (nl - 1 if nl > mend and text[nl - 1] == "\r" else nl)
        )
        if mend < info_end:
            info = text[mend:info_end]
            if not info.isalnum():
                if any(ch in _EXOTIC_FENCE_CHARS for ch in info):
                    return _strip_fenced_code_blocks_linewise(text)
                if has_bt and "`" in info:
                    if nl == -1:
                        break
                    pos = nl + 1
                    continue

        if chunks is None:
            chunks = []
        if line_start > copy_start:
            chunks.append(text[copy_start:line_start])
        chunks.append("\n")
        if nl == -1:
            copy_start = n
            break

        flen = mend - cand
        needle = delim3 if flen == 3 else fch * flen
        close_search = nl + 1
        closed = False
        while close_search < n:
            cc = find(needle, close_search)
            if cc == -1:
                break
            if flen == 3 and text[cc - 1] == "\n":
                if cc + 3 == n:
                    copy_start = n
                    pos = copy_start
                    closed = True
                    break
                nxt_ch = text[cc + 3]
                if nxt_ch == "\n":
                    copy_start = cc + 4
                    pos = copy_start
                    closed = True
                    break
                if nxt_ch == "\r":
                    copy_start = cc + 5
                    pos = copy_start
                    closed = True
                    break
            prev_c = text[0 if cc < 4 else cc - 4 : cc]
            if any(ch in _EXOTIC_FENCE_CHARS for ch in prev_c):
                return _strip_fenced_code_blocks_linewise(text)
            c_line_start = _fence_line_start_if_indented_0_to_3(text, cc)
            nl2 = find("\n", cc + flen)
            if c_line_start != -1:
                cend = cc + flen
                while cend < n and text[cend] == fch:
                    cend += 1
                line_end2 = (
                    n
                    if nl2 == -1
                    else (nl2 - 1 if nl2 > cend and text[nl2 - 1] == "\r" else nl2)
                )
                tail = text[cend:line_end2]
                if not tail or tail.strip(" \t") == "":
                    copy_start = n if nl2 == -1 else nl2 + 1
                    pos = copy_start
                    closed = True
                    break
                if any(ch in _EXOTIC_FENCE_CHARS for ch in tail):
                    return _strip_fenced_code_blocks_linewise(text)
            if nl2 == -1:
                break
            close_search = nl2 + 1
        if not closed:
            copy_start = n
            break

    if chunks is None:
        return text
    if copy_start < n:
        chunks.append(text[copy_start:])
    return "".join(chunks)


_DEFAULT_STRIP_FENCED_CODE_BLOCKS = _strip_fenced_code_blocks


def _extract_markdown_links_uncached(text: str) -> tuple[str, ...]:
    if not _has_any_link_marker(text):
        return ()
    has_fences = "```" in text or "~~~" in text
    if (
        has_fences
        and len(text) > 131_072
        and _strip_fenced_code_blocks is _DEFAULT_STRIP_FENCED_CODE_BLOCKS
    ):
        fast_parts = _try_fast_lf_fence_parts(text)
        if fast_parts is not None:
            return _extract_links_from_fast_fence_parts(
                fast_parts, include_ref_links=True
            )
    outside_fences = _strip_fenced_code_blocks(text) if has_fences else text
    inline_links = (
        _scan_inline_markdown_links(outside_fences, _fences_stripped=True)
        if _has_inline_link_marker(outside_fences)
        else ()
    )
    if ":" not in outside_fences or "]:" not in outside_fences:
        return inline_links
    return (
        *inline_links,
        *MARKDOWN_REF_LINK.findall(outside_fences),
    )


_markdown_links = _DigestLRUCache(_extract_markdown_links_uncached, maxsize=8192)


def _extract_markdown_links_with_key(
    text: str, digest_key: tuple[int, bool, bytes] | None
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


_DEFAULT_EXTRACT_MARKDOWN_LINKS = extract_markdown_links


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


_SHELL_SEG_SEMI_AMP_RE = re.compile(r";|&&")
_SHELL_SEG_NOQUOTE_SEP_RE = re.compile(r";|&&|\|\||\|")
_SHELL_SEG_TOKEN_RE = re.compile(
    r'"(?:\\[\s\S]|[^"\\])*(?:"|\\$)?|\'[^\']*\'?|\\[\s\S]|;|&&|\|\||\|'
)


def _split_shell_segments(line: str) -> list[str]:
    """Split a shell command line on &&, ||, ;, and unquoted shell pipes |."""
    if ";" not in line and "|" not in line and "&" not in line:
        stripped = line.strip()
        return [stripped] if stripped else []
    n = len(line)
    if '"' not in line and "'" not in line and "\\" not in line:
        if "|" not in line:
            return [
                seg
                for part in _SHELL_SEG_SEMI_AMP_RE.split(line)
                if (seg := part.strip())
            ]
        segments_nq: list[str] = []
        seg_start_nq = 0
        for m in _SHELL_SEG_NOQUOTE_SEP_RE.finditer(line):
            tok = m.group(0)
            if tok == "|":
                idx = m.start()
                if not (
                    (idx > 0 and line[idx - 1].isspace())
                    or (idx + 1 < n and line[idx + 1].isspace())
                    or CLI_PIPE_RHS_RE.match(line, idx + 1)
                ):
                    continue
            seg = line[seg_start_nq : m.start()].strip()
            if seg:
                segments_nq.append(seg)
            seg_start_nq = m.end()
        tail_nq = line[seg_start_nq:].strip()
        if tail_nq:
            segments_nq.append(tail_nq)
        return segments_nq

    segments: list[str] = []
    seg_start = 0
    for m in _SHELL_SEG_TOKEN_RE.finditer(line):
        tok = m.group(0)
        c0 = tok[0]
        if c0 != ";" and c0 != "&" and c0 != "|":
            continue
        if tok == "|":
            idx = m.start()
            if not (
                (idx > 0 and line[idx - 1].isspace())
                or (idx + 1 < n and line[idx + 1].isspace())
                or CLI_PIPE_RHS_RE.match(line, idx + 1)
            ):
                continue
        seg = line[seg_start : m.start()].strip()
        if seg:
            segments.append(seg)
        seg_start = m.end()
    tail = line[seg_start:].strip()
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
        if tok in _CLI_PRE_SHELL_STOPS:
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
    while i < len(toks):
        tok = toks[i]
        if tok in _CLI_POST_SHELL_STOPS:
            break
        if tok.startswith("-"):
            raw = tok.split("=", 1)[0].rstrip(".,;)]}")
            if CLI_FLAG_TOKEN_RE.fullmatch(raw):
                post_flags.append(raw)
            if "=" not in tok and raw in _CLI_POST_VALUE_FLAGS and i + 1 < len(toks):
                next_tok = toks[i + 1]
                if not next_tok.startswith("-") and next_tok not in _CLI_POST_SHELL_STOPS:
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


def _eval_cli_040_cmd_branch(
    branch: list[str] | tuple[str, ...],
    second_word_fallback: str | None,
    has_dry_run: bool,
    has_allow_file_creds: bool,
    post_positionals: list[str] | tuple[str, ...],
) -> str | None:
    max_k = min(len(branch), _MAX_GROUP_DEPTH.get(branch[0], 0))
    matched_cmd: str | None = None
    for k in range(max_k, 0, -1):
        candidate = branch[0] if k == 1 else " ".join(branch[:k])
        if candidate in SHIPPED_CLI_040_COMMANDS:
            matched_cmd = candidate
            break
    if matched_cmd is None:
        if len(branch) >= 2:
            return f"{branch[0]} {branch[1]}"
        if second_word_fallback is not None:
            return f"{branch[0]} {second_word_fallback}"
        return branch[0]
    if has_allow_file_creds and (
        len(branch) < 2 or branch[0] != "auth" or branch[1] != "login"
    ):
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
    return None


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
    has_dry_run = "--dry-run" in global_flags or "--dry-run" in post_flags
    has_allow_file_creds = "--allow-file-credentials" in post_flags

    if not any("/" in t or "|" in t for t in toks):
        if kind == "help":
            prefix = " ".join(toks)
            if prefix not in SHIPPED_CLI_040_PREFIXES:
                return prefix
        else:
            bad = _eval_cli_040_cmd_branch(
                toks, None, has_dry_run, has_allow_file_creds, post_positionals
            )
            if bad is not None:
                return bad
    else:
        alts_list = [CLI_TOKEN_ALT_SPLIT_RE.split(t) for t in toks]
        n_toks = len(alts_list)
        if kind == "help":
            chosen_h: list[str] = []

            def _walk_help(depth: int, cur_prefix: str) -> str | None:
                if cur_prefix not in SHIPPED_CLI_040_PREFIXES:
                    if depth + 1 >= n_toks:
                        return cur_prefix
                    tail = " ".join(alts_list[j][0] for j in range(depth + 1, n_toks))
                    return f"{cur_prefix} {tail}"
                if depth + 1 >= n_toks:
                    return None
                for alt in alts_list[depth + 1]:
                    chosen_h.append(alt)
                    res = _walk_help(depth + 1, f"{cur_prefix} {alt}")
                    chosen_h.pop()
                    if res is not None:
                        return res
                return None

            for a0 in alts_list[0]:
                chosen_h.append(a0)
                bad_h = _walk_help(0, a0)
                chosen_h.pop()
                if bad_h is not None:
                    return bad_h
        else:
            first_t1 = alts_list[1][0] if n_toks >= 2 else None
            chosen_c: list[str] = []

            def _walk_cmd(depth: int, cur_prefix: str, eff_n: int) -> str | None:
                need_more = depth + 1 < eff_n and (
                    cur_prefix in _NON_LEAF_CLI_PREFIXES
                    or (
                        depth == 1
                        and cur_prefix in ("agent guide", "agent install")
                    )
                )
                if not need_more:
                    return _eval_cli_040_cmd_branch(
                        chosen_c,
                        first_t1,
                        has_dry_run,
                        has_allow_file_creds,
                        post_positionals,
                    )
                for alt in alts_list[depth + 1]:
                    chosen_c.append(alt)
                    res = _walk_cmd(depth + 1, f"{cur_prefix} {alt}", eff_n)
                    chosen_c.pop()
                    if res is not None:
                        return res
                return None

            for a0 in alts_list[0]:
                if a0 not in _MAX_GROUP_DEPTH:
                    return f"{a0} {first_t1}" if first_t1 is not None else a0
                eff_n = min(
                    n_toks,
                    max(_MAX_GROUP_DEPTH.get(a0, 1), 3 if a0 == "agent" else 0),
                )
                chosen_c.append(a0)
                bad_c = _walk_cmd(0, a0, eff_n)
                chosen_c.pop()
                if bad_c is not None:
                    return bad_c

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


_DEFAULT_FIND_DISALLOWED_CLI_040_COMMANDS = find_disallowed_cli_040_commands


def _has_neatlogs_cli_token(text: str) -> bool:
    idx = text.find("neatlogs")
    if idx == -1:
        return False
    n = len(text)
    steps = 0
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
        steps += 1
        if steps >= 4 and n - after > 512:
            tail = text[idx:]
            return (
                "neatlogs " in tail
                or "neatlogs\t" in tail
                or "neatlogs-cli" in tail
            )
        idx = text.find("neatlogs", after)
    return False


def _iter_cli_fenced_blocks(text: str):
    """Yield `(block_start, block_end, info_lang, body)` across backtick & tilde fences (all linebreaks)."""
    has_bt = "```" in text
    has_tl = "~~~" in text
    if not has_bt and not has_tl:
        return
    if _has_non_lf_linebreaks(text):
        pos_l = 0
        in_fence = False
        b_start = 0
        b_lang = ""
        body_start_l = 0
        close_re: re.Pattern[str] | None = None
        fch_cur = ""
        for line in text.splitlines(keepends=True):
            line_end_pos = pos_l + len(line)
            stripped_eol = line.rstrip("\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
            if not in_fence:
                if "```" in stripped_eol or "~~~" in stripped_eol:
                    m = FENCE_OPEN_RE.match(stripped_eol)
                    if m is not None:
                        marker, info = m.groups()
                        if marker[0] == "~" or "`" not in info:
                            in_fence = True
                            b_start = pos_l
                            info_st = info.strip(" \t")
                            b_lang = info_st.split(None, 1)[0] if info_st else ""
                            body_start_l = line_end_pos
                            fch_cur = marker[0]
                            close_re = _fence_close_re(fch_cur, len(marker))
            elif (
                close_re is not None
                and fch_cur in stripped_eol
                and close_re.match(stripped_eol)
            ):
                yield (b_start, line_end_pos, b_lang, text[body_start_l:pos_l])
                in_fence = False
                close_re = None
            pos_l = line_end_pos
        if in_fence:
            yield (b_start, len(text), b_lang, text[body_start_l:len(text)])
        return
    n = len(text)
    pos = 0
    next_bt = -2 if has_bt else -1
    next_tl = -2 if has_tl else -1
    while pos < n:
        if has_bt and not has_tl:
            cand = text.find("```", pos)
        elif has_tl and not has_bt:
            cand = text.find("~~~", pos)
        else:
            if next_bt != -1 and next_bt < pos:
                next_bt = text.find("```", pos)
            if next_tl != -1 and next_tl < pos:
                next_tl = text.find("~~~", pos)
            if next_bt == -1:
                cand = next_tl
            elif next_tl == -1:
                cand = next_bt
            else:
                cand = next_bt if next_bt < next_tl else next_tl
        if cand == -1:
            return

        line_start = _fence_line_start_if_indented_0_to_3(text, cand)
        if line_start == -1:
            nl = text.find("\n", cand + 3)
            if nl == -1:
                return
            pos = nl + 1
            continue

        fch = text[cand]
        mend = cand + 3
        while mend < n and text[mend] == fch:
            mend += 1
        nl = text.find("\n", mend)
        raw_info_end = n if nl == -1 else (nl - 1 if nl > mend and text[nl - 1] == "\r" else nl)
        if fch == "`" and text.find("`", mend, raw_info_end) != -1:
            if nl == -1:
                return
            pos = nl + 1
            continue

        info_stripped = text[mend:raw_info_end].strip(" \t")
        info_lang = info_stripped.split(None, 1)[0] if info_stripped else ""
        if nl == -1:
            yield (line_start, n, info_lang, "")
            return

        body_start = nl + 1
        flen = mend - cand
        needle = "```" if (fch == "`" and flen == 3) else ("~~~" if (fch == "~" and flen == 3) else fch * flen)
        close_search = body_start
        closed = False
        while close_search < n:
            cc = text.find(needle, close_search)
            if cc == -1:
                break
            c_line_start = _fence_line_start_if_indented_0_to_3(text, cc)
            nl2 = text.find("\n", cc + flen)
            if c_line_start != -1:
                cend = cc + flen
                while cend < n and text[cend] == fch:
                    cend += 1
                line_end2 = (
                    n
                    if nl2 == -1
                    else (nl2 - 1 if nl2 > cend and text[nl2 - 1] == "\r" else nl2)
                )
                tail_i = cend
                while tail_i < line_end2 and (
                    text[tail_i] == " " or text[tail_i] == "\t"
                ):
                    tail_i += 1
                if tail_i == line_end2:
                    block_end = n if nl2 == -1 else nl2 + 1
                    yield (line_start, block_end, info_lang, text[body_start:c_line_start])
                    pos = block_end
                    closed = True
                    break
            if nl2 == -1:
                break
            close_search = nl2 + 1
        if not closed:
            yield (line_start, n, info_lang, text[body_start:n])
            return


_CLI_MEMO_LOCK = threading.RLock()
_CLI_MEMO_MAX_CHARS = 256
_CLI_MEMO_MAX_ENTRIES = 4096
_CLI_LINE_MEMO: dict[str, tuple[str, ...]] = {}
_CLI_BODY_MEMO: dict[str, tuple[str, ...]] = {}
_CLI_SPAN_MEMO: dict[str, tuple[str, ...]] = {}


def _eval_cli_shell_segment(segment: str) -> str | None:
    if "neatlogs" not in segment and "BASE" not in segment:
        return None
    stripped_prompt = _strip_shell_prompt(segment)
    if not stripped_prompt:
        return None
    bm = CLI_BASE_ASSIGN_RE.match(stripped_prompt)
    if bm is not None:
        kind, toks, _, _, _ = _extract_cli_command_tokens(bm.group(1))
        if kind == "bad_flag" and toks:
            return f"neatlogs {toks[0]}"
        return None
    cleaned = _strip_shell_env_prefix(stripped_prompt)
    if not cleaned or cleaned.startswith("BASE="):
        return None
    dm = CLI_DIRECT_CMD_RE.match(cleaned)
    if dm is None:
        return None
    kind, toks, post_flags, global_flags, post_positionals = (
        _extract_cli_command_tokens(dm.group(1))
    )
    bad = _check_cli_040_tokens(
        kind, toks, post_flags, global_flags, post_positionals
    )
    return f"neatlogs {bad}" if bad is not None else None


_CLI_IMMEDIATE_PRE_NEATLOGS_CHARS: frozenset[str] = frozenset(
    (";", "|", "&", "(", "`", "$")
)
_CLI_PRE_NEATLOGS_WORDS: frozenset[str] = frozenset(
    ("npx", "-y", "--yes", "env", "sudo", "time", "command", "exec", "-S")
)
_CLI_ENV_IDENT_EQ_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_CLI_QUOTED_ENV_BEFORE_RE = re.compile(
    r'(?:^|[\s;|&(`$])[A-Za-z_][A-Za-z0-9_]*=(?:"(?:\\[\s\S]|[^"\\])*"|\'[^\']*\')$'
)
_ASCII_ENV_VAR_CHARS: frozenset[str] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
)


def _may_have_slash_shorthand(text: str) -> bool:
    if "/" not in text:
        return False
    rx = _CLI_GROUP_SLASH_SHORTHAND_RE
    return rx is not None and rx.search(text) is not None


def _has_plausible_shell_neatlogs_token(line: str) -> bool:
    if "BASE=(" in line:
        return True
    n = len(line)
    pos = 0
    dead_dq_floor = 0
    dead_sq_floor = 0
    while True:
        idx = line.find("neatlogs", pos)
        if idx == -1:
            return False
        after = idx + 8
        if after < n and (
            line[after] == " "
            or line[after] == "\t"
            or (line[after] == "-" and line.startswith("-cli", after))
        ):
            if idx == 0:
                return True
            prev_ch = line[idx - 1]
            if prev_ch in _CLI_IMMEDIATE_PRE_NEATLOGS_CHARS:
                return True
            if prev_ch == " " or prev_ch == "\t":
                j = idx - 2
                while j >= 0 and (line[j] == " " or line[j] == "\t"):
                    j -= 1
                if j < 0 or line[j] in _CLI_IMMEDIATE_PRE_NEATLOGS_CHARS:
                    return True
                end_ch = line[j]
                if end_ch == '"':
                    bs = 0
                    k_bs = j - 1
                    while k_bs >= 0 and line[k_bs] == "\\":
                        bs += 1
                        k_bs -= 1
                    if (bs & 1) == 0:
                        dq_start = dead_dq_floor - 1 if dead_dq_floor > 0 else 0
                        eq_idx = line.rfind('="', dq_start, j)
                        if eq_idx >= 1:
                            v_start = eq_idx
                            while (
                                v_start > 0
                                and line[v_start - 1] in _ASCII_ENV_VAR_CHARS
                            ):
                                v_start -= 1
                            if (
                                v_start < eq_idx
                                and _CLI_QUOTED_ENV_BEFORE_RE.search(
                                    line,
                                    0 if v_start == 0 else v_start - 1,
                                    j + 1,
                                )
                                is not None
                            ):
                                return True
                        dead_dq_floor = j
                elif end_ch == "'":
                    open_q = line.rfind("'", dead_sq_floor, j)
                    if open_q >= 2 and line[open_q - 1] == "=":
                        eq_idx = open_q - 1
                        v_start = eq_idx
                        while (
                            v_start > 0
                            and line[v_start - 1] in _ASCII_ENV_VAR_CHARS
                        ):
                            v_start -= 1
                        if (
                            v_start < eq_idx
                            and _CLI_QUOTED_ENV_BEFORE_RE.search(
                                line,
                                0 if v_start == 0 else v_start - 1,
                                j + 1,
                            )
                            is not None
                        ):
                            return True
                    dead_sq_floor = j
                else:
                    tok_start = j
                    while (
                        tok_start > 0
                        and line[tok_start - 1] != " "
                        and line[tok_start - 1] != "\t"
                    ):
                        tok_start -= 1
                    prev_tok = line[tok_start : j + 1].lstrip(";|(&`$")
                    if prev_tok in _CLI_PRE_NEATLOGS_WORDS:
                        return True
                    if (
                        "=" in prev_tok
                        and _CLI_ENV_IDENT_EQ_RE.match(prev_tok) is not None
                    ):
                        return True
                    if tok_start > 0:
                        k = tok_start - 1
                        while k >= 0 and (line[k] == " " or line[k] == "\t"):
                            k -= 1
                        if (
                            k >= 1
                            and line[k - 1 : k + 1] == "-u"
                            and (
                                k == 1
                                or line[k - 2] in (" ", "\t")
                                or line[k - 2] in _CLI_IMMEDIATE_PRE_NEATLOGS_CHARS
                            )
                        ):
                            return True
        pos = after


def _eval_cli_shell_segments(segments: list[str]) -> tuple[str, ...]:
    acc: list[str] = []
    for segment in segments:
        bad = _eval_cli_shell_segment(segment)
        if bad is not None and bad not in acc:
            acc.append(bad)
    return tuple(acc)


def _eval_cli_shell_line(raw_line: str) -> tuple[str, ...]:
    cacheable = len(raw_line) <= _CLI_MEMO_MAX_CHARS
    if cacheable:
        with _CLI_MEMO_LOCK:
            cached = _CLI_LINE_MEMO.get(raw_line)
            if cached is not None:
                return cached
    stripped = _strip_shell_prompt(raw_line)
    if (
        not stripped
        or stripped.startswith("#")
        or not _has_plausible_shell_neatlogs_token(stripped)
    ):
        res: tuple[str, ...] = ()
    else:
        res = _eval_cli_shell_segments(_split_shell_segments(stripped))
    if cacheable:
        with _CLI_MEMO_LOCK:
            if len(_CLI_LINE_MEMO) >= _CLI_MEMO_MAX_ENTRIES:
                _CLI_LINE_MEMO.clear()
            _CLI_LINE_MEMO[raw_line] = res
    return res


def _eval_cli_shell_body(body: str) -> tuple[str, ...]:
    cacheable = len(body) <= _CLI_MEMO_MAX_CHARS
    if cacheable:
        with _CLI_MEMO_LOCK:
            cached = _CLI_BODY_MEMO.get(body)
            if cached is not None:
                return cached
    if not _has_neatlogs_cli_token(body):
        res: tuple[str, ...] = ()
    else:
        acc: list[str] = []
        for line in body.splitlines():
            for item in _eval_cli_shell_line(line):
                if item not in acc:
                    acc.append(item)
        res = tuple(acc)
    if cacheable:
        with _CLI_MEMO_LOCK:
            if len(_CLI_BODY_MEMO) >= _CLI_MEMO_MAX_ENTRIES:
                _CLI_BODY_MEMO.clear()
            _CLI_BODY_MEMO[body] = res
    return res


def _eval_cli_inline_shorthand(inner: str) -> tuple[str, ...]:
    shorthand_toks = CLI_SHORTHAND_TOKEN_RE.findall(inner.split(" --", 1)[0])
    if (
        len(shorthand_toks) >= 2
        and shorthand_toks[0] in SHIPPED_CLI_040_GROUPS
        and any("/" in t for t in shorthand_toks[1:3])
    ):
        g0 = shorthand_toks[0]
        a1 = (
            shorthand_toks[1].split("/")
            if "/" in shorthand_toks[1]
            else [shorthand_toks[1]]
        )
        a2 = (
            (
                shorthand_toks[2].split("/")
                if "/" in shorthand_toks[2]
                else [shorthand_toks[2]]
            )
            if len(shorthand_toks) >= 3
            else None
        )
        first_p2 = f"{g0} {a1[0]}"
        first_ok = first_p2 in SHIPPED_CLI_040_PREFIXES or (
            a2 is not None and f"{first_p2} {a2[0]}" in SHIPPED_CLI_040_PREFIXES
        )
        if first_ok:
            acc: list[str] = []
            for s1 in a1:
                p2 = f"{g0} {s1}"
                if p2 not in SHIPPED_CLI_040_PREFIXES and p2 not in acc:
                    acc.append(p2)
            return tuple(acc)
    return ()


def _eval_cli_inline_span(span: str) -> tuple[str, ...]:
    if "neatlogs" not in span and not _may_have_slash_shorthand(span):
        return ()
    cacheable = len(span) <= _CLI_MEMO_MAX_CHARS
    if cacheable:
        with _CLI_MEMO_LOCK:
            cached = _CLI_SPAN_MEMO.get(span)
            if cached is not None:
                return cached
    span_has_cli = _has_neatlogs_cli_token(span)
    if not span_has_cli and not _may_have_slash_shorthand(span):
        res: tuple[str, ...] = ()
    else:
        raw_inner = _strip_shell_prompt(span)
        segs = (
            _split_shell_segments(raw_inner)
            if ("|" in raw_inner or ";" in raw_inner or "&" in raw_inner)
            else None
        )
        if segs is not None and len(segs) > 1:
            res = _eval_cli_shell_segments(segs) if span_has_cli else ()
        else:
            inner = _strip_shell_env_prefix(raw_inner)
            dm = CLI_DIRECT_CMD_RE.match(inner) if span_has_cli else None
            if dm is not None:
                kind, toks, post_flags, global_flags, post_positionals = (
                    _extract_cli_command_tokens(dm.group(1))
                )
                bad = _check_cli_040_tokens(
                    kind, toks, post_flags, global_flags, post_positionals
                )
                res = (f"neatlogs {bad}",) if bad is not None else ()
            elif _may_have_slash_shorthand(inner):
                res = _eval_cli_inline_shorthand(inner)
            else:
                res = ()
    if cacheable:
        with _CLI_MEMO_LOCK:
            if len(_CLI_SPAN_MEMO) >= _CLI_MEMO_MAX_ENTRIES:
                _CLI_SPAN_MEMO.clear()
            _CLI_SPAN_MEMO[span] = res
    return res


_BACKTICK_SLASH_SPAN_RE = re.compile(r"`[^`\n/]*+/[^`\n]*+`")


def _scan_inline_cli_spans_in_chunk(
    chunk: str,
    scan_cli: bool,
    scan_shorthand: bool,
    seen_spans: set[str],
    record_fn,
) -> None:
    n_chunk = len(chunk)
    pos = 0
    next_nl_hit = -2 if scan_cli else -1
    sh_re = _CLI_GROUP_SLASH_SHORTHAND_RE if scan_shorthand else None
    next_sh_pos = -2 if sh_re is not None else -1
    while pos < n_chunk:
        if next_nl_hit != -1 and next_nl_hit < pos:
            next_nl_hit = chunk.find("neatlogs", pos)
        if next_sh_pos != -1 and next_sh_pos < pos:
            m_sh = sh_re.search(chunk, pos)  # type: ignore[union-attr]
            next_sh_pos = m_sh.start() if m_sh is not None else -1
        if next_nl_hit == -1:
            cand = next_sh_pos
        elif next_sh_pos == -1:
            cand = next_nl_hit
        else:
            cand = next_nl_hit if next_nl_hit <= next_sh_pos else next_sh_pos
        if cand == -1:
            break
        nl_b = chunk.rfind("\n", pos, cand)
        ls = pos if nl_b == -1 else nl_b + 1
        nl_a = chunk.find("\n", cand)
        le = n_chunk if nl_a == -1 else nl_a
        pos = le + 1
        bt0 = chunk.find("`", ls, le)
        if bt0 == -1:
            continue
        last_bt = chunk.rfind("`", bt0 + 1, le)
        if last_bt == -1:
            continue
        for inline in INLINE_CODE_RE.finditer(chunk, bt0, last_bt + 1):
            span = inline.group(1)
            if span not in seen_spans:
                seen_spans.add(span)
                if (scan_cli and "neatlogs" in span) or (
                    scan_shorthand and _may_have_slash_shorthand(span)
                ):
                    for item in _eval_cli_inline_span(span):
                        record_fn(item)


def _scan_standalone_cli_lines_in_prose(
    prose: str, record_fn, fenced_spans: list[tuple[int, int]] | None = None
) -> None:
    scan_pos = 0
    span_idx = 0
    n_spans = len(fenced_spans) if fenced_spans is not None else 0
    n_prose = len(prose)
    has_base_paren = "BASE=(" in prose
    seen_lines: set[str] = set()
    while scan_pos < n_prose:
        if (
            fenced_spans is not None
            and span_idx < n_spans
            and fenced_spans[span_idx][0] <= scan_pos
        ):
            if scan_pos < fenced_spans[span_idx][1]:
                scan_pos = fenced_spans[span_idx][1]
            span_idx += 1
            continue
        hit = prose.find("neatlogs", scan_pos)
        if hit == -1:
            break
        if fenced_spans is not None:
            while span_idx < n_spans and fenced_spans[span_idx][1] <= hit:
                span_idx += 1
            if span_idx < n_spans and fenced_spans[span_idx][0] <= hit:
                scan_pos = fenced_spans[span_idx][1]
                span_idx += 1
                continue
        if not has_base_paren:
            after_hit = hit + 8
            if after_hit >= n_prose or not (
                prose[after_hit] == " "
                or prose[after_hit] == "\t"
                or (
                    prose[after_hit] == "-"
                    and prose.startswith("-cli", after_hit)
                )
            ):
                scan_pos = after_hit
                continue
            if hit > 0 and prose[hit - 1] != "\n":
                prev_c = prose[hit - 1]
                if prev_c not in _CLI_IMMEDIATE_PRE_NEATLOGS_CHARS:
                    if prev_c != " " and prev_c != "\t":
                        scan_pos = after_hit
                        continue
                    if hit >= 2 and prose[hit - 2] in (":", ",", "."):
                        scan_pos = after_hit
                        continue
        nl_b = prose.rfind("\n", 0, hit)
        line_start = 0 if nl_b == -1 else nl_b + 1
        nl_a = prose.find("\n", hit + 8)
        line_end = n_prose if nl_a == -1 else nl_a
        scan_pos = n_prose if nl_a == -1 else nl_a + 1
        if (
            fenced_spans is not None
            and span_idx < n_spans
            and fenced_spans[span_idx][0] <= line_start < fenced_spans[span_idx][1]
        ):
            continue
        raw_line = prose[line_start:line_end]
        if raw_line in seen_lines or "`" in raw_line:
            continue
        seen_lines.add(raw_line)
        stripped = raw_line.strip()
        if not stripped or stripped[0] in ("#", "-", "*", ">", "|"):
            continue
        for item in _eval_cli_shell_line(stripped):
            record_fn(item)


def _find_disallowed_cli_040_commands_uncached(text: str) -> tuple[str, ...]:
    if _has_non_lf_linebreaks(text):
        text = "\n".join(text.splitlines()) + (
            "\n" if text and text[-1] in _LINEBREAK_CHARS else ""
        )
    folded_text = (
        LINE_CONTINUATION_RE.sub(" ", text)
        if ("\\" in text and "\\\n" in text)
        else text
    )
    has_base = "BASE" in folded_text and "$" in folded_text
    has_cli_tok = _has_neatlogs_cli_token(folded_text)
    has_backtick = (
        "`" in folded_text
        if (has_cli_tok or "/" in folded_text)
        else False
    )
    if not has_base and not has_cli_tok and not has_backtick:
        return ()

    findings: list[str] = []
    seen: set[str] = set()

    def _record(detail: str) -> None:
        if detail not in seen:
            seen.add(detail)
            findings.append(detail)

    # 1. Shell-array "${BASE[@]}" / ${BASE[@]} / $BASE invocations against 0.4.0 allowlist.
    if has_base:
        for base_arg in dict.fromkeys(CLI_BASE_INVOKE_RE.findall(folded_text)):
            kind, toks, post_flags, global_flags, post_positionals = (
                _extract_cli_command_tokens(base_arg)
            )
            bad = _check_cli_040_tokens(
                kind, toks, post_flags, global_flags, post_positionals
            )
            if bad is not None:
                _record(f"$BASE {bad}")

    fast_fence_parts: list[str] | None = None
    if len(folded_text) > 131_072 and ("```" in folded_text or "~~~" in folded_text):
        fast_fence_parts = _try_fast_lf_fence_parts(folded_text)

    # 2. Direct invocations in shell, console, and text fenced blocks plus standalone lines.
    if has_cli_tok:
        if fast_fence_parts is not None:
            for od in dict.fromkeys(fast_fence_parts[1::2]):
                nl = od.find("\n")
                info_st = (od if nl == -1 else od[:nl]).strip(" \t")
                b_lang = info_st.split(None, 1)[0] if info_st else ""
                if b_lang.lower() in CLI_SHELL_LANGS and nl != -1:
                    for item in _eval_cli_shell_body(od[nl + 1 :]):
                        _record(item)
            for ev in dict.fromkeys(fast_fence_parts[::2]):
                if "neatlogs" in ev:
                    _scan_standalone_cli_lines_in_prose(ev, _record, None)
        else:
            fenced_spans: list[tuple[int, int]] = []
            if "```" in folded_text or "~~~" in folded_text:
                for b_start, b_end, b_lang, body in _iter_cli_fenced_blocks(
                    folded_text
                ):
                    fenced_spans.append((b_start, b_end))
                    if b_lang.lower() in CLI_SHELL_LANGS:
                        for item in _eval_cli_shell_body(body):
                            _record(item)
            _scan_standalone_cli_lines_in_prose(folded_text, _record, fenced_spans)

    # 3. Inline backticked invocations and slash-expanded group shorthands.
    can_have_shorthand = (
        has_backtick
        and "/" in folded_text
        and _BACKTICK_SLASH_SPAN_RE.search(folded_text) is not None
        and _may_have_slash_shorthand(folded_text)
    )
    if has_backtick and (has_cli_tok or can_have_shorthand):
        seen_spans: set[str] = set()
        if fast_fence_parts is not None:
            for part_chunk in dict.fromkeys(fast_fence_parts):
                if "`" not in part_chunk:
                    continue
                if not can_have_shorthand and "neatlogs" not in part_chunk:
                    continue
                _scan_inline_cli_spans_in_chunk(
                    part_chunk,
                    has_cli_tok,
                    can_have_shorthand,
                    seen_spans,
                    _record,
                )
        else:
            _scan_inline_cli_spans_in_chunk(
                folded_text,
                has_cli_tok,
                can_have_shorthand,
                seen_spans,
                _record,
            )

    return tuple(findings)


_find_disallowed_cli_040_commands_cached = _DigestLRUCache(
    _find_disallowed_cli_040_commands_uncached, maxsize=8192
)


def _find_stale_doctor_phrases_uncached(text: str) -> tuple[str, ...]:
    in_sync = (
        STALE_DOCTOR_PHRASES is _STALE_DOCTOR_PHRASES_SYNCED_TUPLE
        or tuple(STALE_DOCTOR_PHRASES) == _STALE_DOCTOR_PHRASES_SYNCED_TUPLE
    )
    if (
        in_sync
        and len(text) > 4096
        and "\u212a" not in text
        and "\u0130" not in text
        and len(_STALE_DOCTOR_PHRASES_LOWER_BYTES) == len(STALE_DOCTOR_PHRASES)
    ):
        return _find_stale_doctor_phrases_from_bytes(
            text.encode("utf-8", "surrogatepass"), text
        )
    lowered = text.lower()
    if not in_sync:
        return tuple(
            phrase for phrase in STALE_DOCTOR_PHRASES if phrase.lower() in lowered
        )
    if not _may_have_stale_doctor_phrase(lowered):
        return ()
    return tuple(
        phrase
        for phrase, phrase_lower in _STALE_DOCTOR_PHRASES_LOWER
        if phrase_lower in lowered
    )


_find_stale_doctor_phrases_cached = _DigestLRUCache(
    _find_stale_doctor_phrases_uncached, maxsize=8192
)


def _find_forbidden_sdk_identifiers_uncached(text: str) -> tuple[str, ...]:
    if FORBIDDEN_SDK_IDENTIFIERS is _DEFAULT_FORBIDDEN_SDK_IDENTIFIERS and (
        "ields" not in text
        or ("CustomFields" not in text and "session_custom_fields" not in text)
    ):
        return ()
    return tuple(m.group(0) for m in FORBIDDEN_SDK_IDENTIFIERS.finditer(text))


_find_forbidden_sdk_identifiers_cached = _DigestLRUCache(
    _find_forbidden_sdk_identifiers_uncached, maxsize=8192
)


def validate_forbidden_markdown_content(
    text: str,
    errors: list[str],
    label: str,
    *,
    check_cli_040: bool = True,
    _digest_key: tuple[int, bool, bytes] | None = None,
) -> None:
    over_cap = len(text) > _MAX_CACHED_MARKDOWN_CHARS
    if not over_cap and _digest_key is None:
        _digest_key = _text_digest_key(text)
    if over_cap:
        bad_sdk = _find_forbidden_sdk_identifiers_uncached(text)
    else:
        bad_sdk = _find_forbidden_sdk_identifiers_cached.call_with_key(
            _digest_key, text
        )  # type: ignore[assignment]
    for ident in bad_sdk:
        errors.append(
            f"{label}: contains non-existent SDK identifier {ident!r}"
        )
    if check_cli_040:
        if over_cap:
            bad_cli = _find_disallowed_cli_040_commands_uncached(text)
        else:
            bad_cli = _find_disallowed_cli_040_commands_cached.call_with_key(
                _digest_key, text
            )  # type: ignore[assignment]
        for detail in bad_cli:
            errors.append(
                f"{label}: references unshipped CLI command or flag {detail!r}"
            )


_DEFAULT_VALIDATE_FORBIDDEN_MARKDOWN_CONTENT = validate_forbidden_markdown_content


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
    p_str = os.fspath(path)
    if (
        ROOT == _INIT_ROOT
        and p_str.startswith(_INIT_REPO_ROOT_PREFIX)
    ):
        sub = p_str[len(_INIT_REPO_ROOT_PREFIX) :]
        if sub and ".." not in sub:
            cur = _INIT_REPO_ROOT_STR
            clean = True
            for part in sub.split(os.sep):
                if not part or part == ".":
                    continue
                cur = f"{cur}{os.sep}{part}"
                try:
                    if os.path.islink(cur):
                        clean = False
                        break
                except OSError:
                    pass
            if clean:
                return Path(cur)
    try:
        return Path(os.path.realpath(p_str))
    except OSError:
        return Path(os.path.abspath(p_str))


def _is_abs_link_target(target: str) -> bool:
    return (
        target.startswith("/")
        or os.path.isabs(target)
        or (
            len(target) >= 3
            and target[1] == ":"
            and target[0].isalpha()
            and target[2] in ("/", "\\")
        )
    )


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
        target = _CORE_MODULE.unquote(target)
    if "\\" in target:
        target = target.replace("\\", "/")
    return target or None


def _has_only_leading_parent_refs(rel_path: str) -> bool:
    seen_downward = False
    norm_rel = rel_path.replace("\\", "/") if "\\" in rel_path else rel_path
    for part in norm_rel.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if seen_downward:
                return False
        else:
            seen_downward = True
    return True


def _lexical_intra_skill_norm(
    rel_dir: str,
    clean: str,
    symlink_rel_paths: set[str] | frozenset[str],
    symlink_rel_paths_cf: set[str] | frozenset[str] | None = None,
    symlink_top_segs_cf: set[str] | frozenset[str] | None = None,
) -> str | None:
    """Normalize an intra-skill relative link step-by-step, returning None if any traversed prefix is a symlink (case-insensitively) or pops above root."""
    if _is_abs_link_target(clean):
        return None
    clean_posix = clean.replace("\\", "/") if "\\" in clean else clean
    if not symlink_rel_paths:
        joined = f"{rel_dir}/{clean_posix}" if rel_dir else clean_posix
        rel_norm = posixpath.normpath(joined)
        if rel_norm == ".." or rel_norm.startswith("../"):
            return None
        return rel_norm
    if ".." not in clean_posix and (not rel_dir or ".." not in rel_dir):
        joined = f"{rel_dir}/{clean_posix}" if rel_dir else clean_posix
        rel_norm = posixpath.normpath(joined)
        if rel_norm == ".":
            return "."
        slash_idx = rel_norm.find("/")
        top_cf = (rel_norm if slash_idx == -1 else rel_norm[:slash_idx]).casefold()
        if symlink_top_segs_cf is not None and top_cf not in symlink_top_segs_cf:
            return rel_norm
        sym_cf = (
            symlink_rel_paths_cf
            if symlink_rel_paths_cf is not None
            else {p.casefold() for p in symlink_rel_paths}
        )
        if slash_idx == -1:
            return None if top_cf in sym_cf else rel_norm
        if rel_norm.find("/", slash_idx + 1) == -1:
            return (
                None
                if (top_cf in sym_cf or rel_norm.casefold() in sym_cf)
                else rel_norm
            )
    else:
        sym_cf = (
            symlink_rel_paths_cf
            if symlink_rel_paths_cf is not None
            else {p.casefold() for p in symlink_rel_paths}
        )
    parts: list[str] = []
    if rel_dir:
        for seg in rel_dir.split("/"):
            if not seg or seg == ".":
                continue
            parts.append(seg)
            if "/".join(parts).casefold() in sym_cf:
                return None
    for seg in clean_posix.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(seg)
            if "/".join(parts).casefold() in sym_cf:
                return None
    return "/".join(parts) if parts else "."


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


_O_RDONLY_BIN: int = os.O_RDONLY | getattr(os, "O_BINARY", 0)
_VFS_CACHE_LOCK = threading.RLock()
_MAX_MANIFEST_PARSE_CACHE = 4096
_MAX_VFS_FILE_SCAN_CACHE = 16384
_MAX_VFS_SKILL_TREE_CACHE = 4096
_MAX_VFS_STAT_CACHE = 4096
_MANIFEST_PARSE_CACHE: OrderedDict[
    tuple[int, bytes],
    tuple[
        tuple[tuple[str, str], ...],
        str | None,
        str | None,
        tuple[int, int, int] | None,
    ],
] = OrderedDict()
_VFS_FILE_SCAN_CACHE: OrderedDict[
    tuple[int, bytes, int],
    tuple[bool, tuple[str, ...], tuple[str, ...]],
] = OrderedDict()
_VFS_SKILL_TREE_CACHE: OrderedDict[
    tuple[object, ...],
    tuple[str, tuple[tuple[str, str], ...], tuple[tuple[str, bool, str], ...]],
] = OrderedDict()
_VFS_STAT_CACHE: OrderedDict[
    str,
    tuple[
        tuple[tuple[str, tuple[int, int, int, int, int, int]], ...],
        "_SkillVFS",
    ],
] = OrderedDict()


def _read_raw_file_bytes(path_str: str, size_hint: int = -1) -> bytes:
    fd = os.open(path_str, _O_RDONLY_BIN)
    try:
        if size_hint >= 0:
            step = size_hint + 1 if size_hint >= 4095 else 4096
            first = os.read(fd, step)
            if not first:
                return first
            more = os.read(fd, 1 if len(first) == size_hint else 131_072)
            if not more:
                return first
        else:
            first = os.read(fd, 131_072)
            if not first:
                return first
            more = os.read(fd, 131_072)
            if not more:
                return first
        chunks = [first, more]
        while True:
            chunk = os.read(fd, 131_072)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


class _SkillVFS:
    """In-memory single-pass snapshot of one skill directory tree."""

    __slots__ = (
        "_skill_root",
        "_scan_dir",
        "manifest_bytes",
        "_manifest_text",
        "manifest_sha16",
        "manifest_desc_err",
        "manifest_line_counts",
        "frontmatter_meta",
        "frontmatter_error",
        "has_internal_symlinks",
        "all_symlinks_internal",
        "entries",
        "existing_rel_paths",
        "dir_rel_paths",
        "symlink_rel_paths",
        "symlink_rel_paths_cf",
        "symlink_top_segs_cf",
        "symlink_readlinks",
        "symlink_resolved",
        "file_bytes",
        "file_sizes",
        "file_sha16",
        "_tree_digest",
    )

    def __init__(self, skill_root: Path | None) -> None:
        self._skill_root = skill_root
        self._scan_dir: Path | None = None
        self.manifest_bytes: bytes = b""
        self._manifest_text: str | None = None
        self.manifest_sha16: bytes = b""
        self.manifest_desc_err: str | None = None
        self.manifest_line_counts: tuple[int, int, int] | None = None
        self.frontmatter_meta: dict[str, str] | None = None
        self.frontmatter_error: str | None = None
        self.has_internal_symlinks: bool = False
        self.all_symlinks_internal: bool = True
        self.entries: list[tuple[str, bool, bool]] = []
        self.existing_rel_paths: set[str] = {"", "."}
        self.dir_rel_paths: set[str] = {"", "."}
        self.symlink_rel_paths: set[str] = set()
        self.symlink_rel_paths_cf: set[str] = set()
        self.symlink_top_segs_cf: set[str] = set()
        self.symlink_readlinks: dict[str, str] = {}
        self.symlink_resolved: dict[str, tuple[Path, bool, bool]] = {}
        self.file_bytes: dict[str, bytes] = {}
        self.file_sizes: dict[str, int] = {}
        self.file_sha16: dict[str, bytes] = {}
        self._tree_digest: bytes | None = None

    @property
    def manifest_text(self) -> str:
        txt = self._manifest_text
        if txt is None:
            txt = self.manifest_bytes.decode("utf-8")
            self._manifest_text = txt
        return txt

    @manifest_text.setter
    def manifest_text(self, value: str) -> None:
        self._manifest_text = value

    @property
    def skill_root(self) -> Path | None:
        if self._skill_root is None and self._scan_dir is not None:
            self._skill_root = _safe_resolve(self._scan_dir)
        return self._skill_root

    @skill_root.setter
    def skill_root(self, value: Path | None) -> None:
        self._skill_root = value

    def get_file_sha16(self, rel_posix: str) -> bytes:
        s16 = self.file_sha16.get(rel_posix)
        if s16 is None:
            s16 = hashlib.sha256(self.file_bytes[rel_posix]).digest()[:16]
            self.file_sha16[rel_posix] = s16
        return s16

    def get_tree_digest(self) -> bytes:
        td = self._tree_digest
        if td is not None:
            return td
        h = hashlib.sha256()
        fb = self.file_bytes
        f_sha16 = self.file_sha16
        for rel_posix, _is_sym, is_f in self.entries:
            if is_f:
                data = fb[rel_posix]
                s16 = f_sha16.get(rel_posix)
                if s16 is None:
                    s16 = hashlib.sha256(data).digest()[:16]
                    f_sha16[rel_posix] = s16
                h.update(
                    f"F:{len(rel_posix)}:{rel_posix}:{len(data)}:".encode("utf-8")
                )
                h.update(s16)
            else:
                h.update(f"D:{len(rel_posix)}:{rel_posix}\n".encode("utf-8"))
        if self.symlink_readlinks:
            for s_rel, raw_link in sorted(self.symlink_readlinks.items()):
                rl_b = os.fsencode(raw_link)
                h.update(f"S:{len(s_rel)}:{s_rel}:{len(rl_b)}:".encode("utf-8"))
                h.update(rl_b)
                h.update(b"\n")
        td = h.digest()
        self._tree_digest = td
        return td


def _walk_skill_vfs(
    scan_dir: Path | str, skill_root: Path | None = None
) -> _SkillVFS | None:
    can_stat_cache = (
        os.open is _ORIG_OS_OPEN
        and os.read is _ORIG_OS_READ
        and os.scandir is _ORIG_OS_SCANDIR
        and os.lstat is _ORIG_OS_LSTAT
    )
    raw_dir_str = scan_dir if type(scan_dir) is str else os.fspath(scan_dir)
    scan_dir_str = (
        raw_dir_str if os.path.isabs(raw_dir_str) else os.path.abspath(raw_dir_str)
    )
    if can_stat_cache:
        with _VFS_CACHE_LOCK:
            cached_stat_entry = _VFS_STAT_CACHE.get(scan_dir_str)
            if cached_stat_entry is not None:
                _VFS_STAT_CACHE.move_to_end(scan_dir_str)
        if cached_stat_entry is not None:
            stat_snap, cached_vfs = cached_stat_entry
            snap_ok = True
            try:
                for p_str, exp_st in stat_snap:
                    cur_st = _ORIG_OS_LSTAT(p_str)
                    if (
                        cur_st.st_mtime_ns != exp_st[4]
                        or cur_st.st_ctime_ns != exp_st[5]
                        or cur_st.st_size != exp_st[3]
                        or cur_st.st_ino != exp_st[1]
                        or cur_st.st_mode != exp_st[2]
                        or cur_st.st_dev != exp_st[0]
                    ):
                        snap_ok = False
                        break
            except OSError:
                snap_ok = False
            if snap_ok:
                if skill_root is not None and cached_vfs._skill_root != skill_root:
                    cached_vfs._skill_root = skill_root
                return cached_vfs

    walk_start_ns = time.time_ns() if can_stat_cache else 0
    sealable = can_stat_cache
    stat_records: list[tuple[str, tuple[int, int, int, int, int, int]]] = []
    if sealable:
        try:
            root_st = _ORIG_OS_LSTAT(scan_dir_str)
        except OSError:
            return None
        if (
            stat.S_ISLNK(root_st.st_mode)
            or (root_st.st_ctime_ns % 1_000_000_000) == 0
            or walk_start_ns - root_st.st_ctime_ns < 1_000_000_000
            or walk_start_ns - root_st.st_mtime_ns < 1_000_000_000
        ):
            sealable = False
        else:
            stat_records.append(
                (
                    scan_dir_str,
                    (
                        root_st.st_dev,
                        root_st.st_ino,
                        root_st.st_mode,
                        root_st.st_size,
                        root_st.st_mtime_ns,
                        root_st.st_ctime_ns,
                    ),
                )
            )

    try:
        with os.scandir(raw_dir_str) as it:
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
    manifest_size_hint = -1
    if manifest_is_sym:
        manifest_is_file = _direntry_is_file_following(manifest_entry)
    elif can_stat_cache:
        try:
            m_st = manifest_entry.stat(follow_symlinks=False)
            manifest_is_file = stat.S_ISREG(m_st.st_mode)
            manifest_size_hint = m_st.st_size
        except OSError:
            manifest_is_file = False
    else:
        manifest_is_file = manifest_entry.is_file(follow_symlinks=False)
    if not manifest_is_file:
        return None

    vfs = _SkillVFS(skill_root)
    manifest_bytes = _read_raw_file_bytes(manifest_entry.path, manifest_size_hint)
    vfs.manifest_bytes = manifest_bytes
    manifest_sha16 = hashlib.sha256(manifest_bytes).digest()[:16]
    vfs.manifest_sha16 = manifest_sha16
    vfs.file_sha16["SKILL.md"] = manifest_sha16
    m_key = (len(manifest_bytes), manifest_sha16)
    cached_m = None
    with _VFS_CACHE_LOCK:
        if m_key in _MANIFEST_PARSE_CACHE:
            _MANIFEST_PARSE_CACHE.move_to_end(m_key)
            cached_m = _MANIFEST_PARSE_CACHE[m_key]

    if cached_m is not None:
        meta_items, fm_err, desc_err, line_counts = cached_m
        vfs.manifest_desc_err = desc_err
        vfs.manifest_line_counts = line_counts
        if fm_err is not None:
            vfs.frontmatter_error = fm_err
            return vfs
        vfs.frontmatter_meta = dict(meta_items)
    else:
        manifest_text = manifest_bytes.decode("utf-8")
        vfs._manifest_text = manifest_text
        try:
            meta = _parse_frontmatter(manifest_text)
        except ValueError as exc:
            fm_err_str = str(exc)
            vfs.frontmatter_error = fm_err_str
            with _VFS_CACHE_LOCK:
                _MANIFEST_PARSE_CACHE[m_key] = ((), fm_err_str, None, None)
                if len(_MANIFEST_PARSE_CACHE) > _MAX_MANIFEST_PARSE_CACHE:
                    _MANIFEST_PARSE_CACHE.popitem(last=False)
            return vfs
        vfs.frontmatter_meta = meta
        desc_tmp: list[str] = []
        _validate_single_line_description_text(manifest_text, desc_tmp, "L")
        desc_err_val = desc_tmp[0][3:] if desc_tmp else None
        tot_lines = _fast_line_count(manifest_text)
        sg_span = _find_safety_gate_span(manifest_text)
        if sg_span is not None:
            non_sg_txt = manifest_text[: sg_span[0]] + manifest_text[sg_span[1] :]
            non_sg_l = _fast_line_count(non_sg_txt)
            non_sg_b = len(non_sg_txt.encode("utf-8"))
        else:
            non_sg_l = tot_lines
            non_sg_b = len(manifest_bytes)
        lc_tuple = (tot_lines, non_sg_l, non_sg_b)
        vfs.manifest_desc_err = desc_err_val
        vfs.manifest_line_counts = lc_tuple
        with _VFS_CACHE_LOCK:
            _MANIFEST_PARSE_CACHE[m_key] = (
                tuple(meta.items()),
                None,
                desc_err_val,
                lc_tuple,
            )
            if len(_MANIFEST_PARSE_CACHE) > _MAX_MANIFEST_PARSE_CACHE:
                _MANIFEST_PARSE_CACHE.popitem(last=False)

    if skill_root is None:
        vfs._scan_dir = scan_dir if isinstance(scan_dir, Path) else Path(scan_dir_str)

    def _process_entries(dir_entries: list[os.DirEntry[str]], rel_prefix: str) -> None:
        nonlocal sealable
        for entry in dir_entries:
            rel_posix = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            is_sym = entry.is_symlink()
            entry_size_hint = -1
            st_no_follow: os.stat_result | None = None
            if can_stat_cache:
                try:
                    st_no_follow = entry.stat(follow_symlinks=False)
                except OSError:
                    sealable = False
                else:
                    if not is_sym:
                        entry_size_hint = st_no_follow.st_size
                    if sealable:
                        c_ns = st_no_follow.st_ctime_ns
                        m_ns = st_no_follow.st_mtime_ns
                        if (
                            (c_ns % 1_000_000_000) == 0
                            or walk_start_ns - c_ns < 1_000_000_000
                            or walk_start_ns - m_ns < 1_000_000_000
                        ):
                            sealable = False
                        else:
                            stat_records.append(
                                (
                                    entry.path,
                                    (
                                        st_no_follow.st_dev,
                                        st_no_follow.st_ino,
                                        st_no_follow.st_mode,
                                        st_no_follow.st_size,
                                        m_ns,
                                        c_ns,
                                    ),
                                )
                            )
            if is_sym:
                vfs.has_internal_symlinks = True
                vfs.symlink_rel_paths.add(rel_posix)
                vfs.symlink_rel_paths_cf.add(rel_posix.casefold())
                vfs.symlink_top_segs_cf.add(rel_posix.split("/", 1)[0].casefold())
                try:
                    raw_link = os.readlink(entry.path)
                except OSError:
                    raw_link = ""
                vfs.symlink_readlinks[rel_posix] = raw_link
                is_f = _direntry_is_file_following(entry)
                is_d_no_follow = False
                target_exists = is_f or _direntry_is_dir_following(entry)
                if target_exists:
                    vfs.existing_rel_paths.add(rel_posix)
                s_root = vfs.skill_root
                resolved_sym = _safe_resolve(Path(entry.path))
                sym_internal = (
                    s_root is not None and resolved_sym.is_relative_to(s_root)
                )
                if not sym_internal:
                    vfs.all_symlinks_internal = False
                vfs.symlink_resolved[rel_posix] = (
                    resolved_sym,
                    sym_internal,
                    target_exists,
                )
            else:
                vfs.existing_rel_paths.add(rel_posix)
                if st_no_follow is not None:
                    is_d_no_follow = stat.S_ISDIR(st_no_follow.st_mode)
                    if is_d_no_follow:
                        is_f = False
                        vfs.dir_rel_paths.add(rel_posix)
                    else:
                        is_f = stat.S_ISREG(st_no_follow.st_mode)
                else:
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
                    data = _read_raw_file_bytes(entry.path, entry_size_hint)
                vfs.file_bytes[rel_posix] = data
                vfs.file_sizes[rel_posix] = len(data)
            if is_d_no_follow:
                with os.scandir(entry.path) as sub_it:
                    sub_entries = sorted(sub_it, key=lambda e: e.name)
                _process_entries(sub_entries, rel_posix)

    _process_entries(top_entries, "")
    if sealable and vfs.frontmatter_error is None and vfs.all_symlinks_internal:
        vfs.get_tree_digest()
        with _VFS_CACHE_LOCK:
            _VFS_STAT_CACHE[scan_dir_str] = (tuple(stat_records), vfs)
            if len(_VFS_STAT_CACHE) > _MAX_VFS_STAT_CACHE:
                _VFS_STAT_CACHE.popitem(last=False)
    return vfs


class _ValidationPassContext:
    """Scoped per-main() VFS index eliminating redundant directory walks and file reads."""

    def __init__(self) -> None:
        self.repo_root: Path = ROOT.resolve()
        self.plugin_skills_root: Path | None = None
        self.skills_root: Path | None = None
        self._standalone_non_symlink_root_strs: dict[str, str] = {}
        self._standalone_root_strs_by_name: dict[str, str] = {}
        self._standalone_dir_entry_strs: list[tuple[str, str, str]] = []
        self._standalone_non_symlink_roots_cache: dict[str, Path] | None = None
        self._standalone_roots_by_name_cache: dict[str, Path] | None = None
        self._standalone_dir_entries_cache: list[tuple[str, Path, Path]] | None = None
        self._standalone_names_cache: list[str] | None = None

        self.shared_dir_exists: bool = False
        self.shared_entries: list[os.DirEntry[str]] = []
        self.shared_md_names: frozenset[str] = frozenset()

        self.plugin_only_names: set[str] = set()
        self.plugin_symlink_names: set[str] = set()
        self._plugin_symlink_target_strs: dict[str, str] = {}
        self._plugin_symlink_targets_cache: dict[str, Path] | None = None
        self._plugin_fast_entries: list[
            tuple[str, str, str, bool, bool, str, str]
        ] = []
        self._plugin_fast_by_name: dict[
            str, tuple[str, str, bool, bool, str, str]
        ] = {}
        self._plugin_iter_dirs_cache: list[Path] | None = None
        self._plugin_entry_info_cache: (
            dict[str, tuple[Path, Path, bool, bool, str]] | None
        ) = None
        self.plugin_skill_rel_prefix: dict[str, str] = {}

        self.vfs_by_root: dict[Path, _SkillVFS | None] = {}
        self.vfs_by_root_str: dict[str, _SkillVFS | None] = {}
        self.outside_md_links_by_root: dict[Path, set[str]] = {}
        self.outside_md_links_by_root_str: dict[str, set[str]] = {}
        self.bytes_by_path: dict[Path, bytes] = {}
        self.text_by_path: dict[Path, str] = {}
        self.json_by_path: dict[Path, object] = {}
        self.sha256_by_path: dict[Path, str] = {}

        self._scan_shared_dir()
        self._scan_skills_dir()
        self._scan_plugin_skills_dir()

    @property
    def standalone_non_symlink_roots(self) -> dict[str, Path]:
        c = self._standalone_non_symlink_roots_cache
        if c is None:
            c = {
                k: Path(v)
                for k, v in self._standalone_non_symlink_root_strs.items()
            }
            self._standalone_non_symlink_roots_cache = c
        return c

    @property
    def standalone_roots_by_name(self) -> dict[str, Path]:
        c = self._standalone_roots_by_name_cache
        if c is None:
            non_sym = self.standalone_non_symlink_roots
            c = {
                k: (non_sym[k] if k in non_sym else Path(v))
                for k, v in self._standalone_root_strs_by_name.items()
            }
            self._standalone_roots_by_name_cache = c
        return c

    @property
    def standalone_dir_entries(self) -> list[tuple[str, Path, Path]]:
        c = self._standalone_dir_entries_cache
        if c is None:
            roots = self.standalone_roots_by_name
            c = [
                (nm, roots[nm] if d_str == r_str else Path(d_str), roots[nm])
                for nm, d_str, r_str in self._standalone_dir_entry_strs
            ]
            self._standalone_dir_entries_cache = c
        return c

    @property
    def plugin_symlink_targets(self) -> dict[str, Path]:
        c = self._plugin_symlink_targets_cache
        if c is None:
            s_roots = self.standalone_roots_by_name
            by_str = {v: s_roots[k] for k, v in self._standalone_root_strs_by_name.items()}
            c = {
                k: (by_str[v] if v in by_str else Path(v))
                for k, v in self._plugin_symlink_target_strs.items()
            }
            self._plugin_symlink_targets_cache = c
        return c

    @property
    def plugin_iter_dirs(self) -> list[Path]:
        c = self._plugin_iter_dirs_cache
        if c is None:
            c = [Path(e[1]) for e in self._plugin_fast_entries]
            self._plugin_iter_dirs_cache = c
        return c

    @property
    def plugin_entry_info(self) -> dict[str, tuple[Path, Path, bool, bool, str]]:
        c = self._plugin_entry_info_cache
        if c is None:
            iter_dirs = self.plugin_iter_dirs
            sym_targets = self.plugin_symlink_targets
            c = {}
            for idx, (
                ename,
                _s_dir_str,
                r_str,
                is_po,
                in_b,
                rel_r,
                _rel_pref,
            ) in enumerate(self._plugin_fast_entries):
                r_path = (
                    sym_targets[ename]
                    if ename in sym_targets
                    else Path(r_str)
                )
                c[ename] = (iter_dirs[idx], r_path, is_po, in_b, rel_r)
            self._plugin_entry_info_cache = c
        return c

    def read_bytes(self, path: Path) -> bytes:
        cached = self.bytes_by_path.get(path)
        if cached is not None:
            return cached
        if os.open is _ORIG_OS_OPEN and os.read is _ORIG_OS_READ:
            data = _read_raw_file_bytes(os.fspath(path))
        else:
            data = path.read_bytes()
        self.bytes_by_path[path] = data
        return data

    def read_text(self, path: Path) -> str:
        cached = self.text_by_path.get(path)
        if cached is not None:
            return cached
        text = self.read_bytes(path).decode("utf-8")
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
        skills_dir_str = os.fspath(SKILLS_DIR)
        try:
            with os.scandir(skills_dir_str) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            if SKILLS_DIR.exists():
                self.skills_root = _safe_resolve(SKILLS_DIR)
            return
        skills_root = _safe_resolve(SKILLS_DIR)
        self.skills_root = skills_root
        skills_root_str = os.fspath(skills_root)
        sep = os.sep
        for entry in entries:
            ename = entry.name
            if not entry.is_symlink():
                if entry.is_dir(follow_symlinks=False):
                    resolved_str = f"{skills_root_str}{sep}{ename}"
                    self._standalone_non_symlink_root_strs[ename] = resolved_str
                    self._standalone_root_strs_by_name[ename] = resolved_str
                    self._standalone_dir_entry_strs.append(
                        (ename, entry.path, resolved_str)
                    )
            elif _direntry_is_dir_following(entry):
                resolved_str = os.fspath(_safe_resolve(Path(entry.path)))
                self._standalone_root_strs_by_name[ename] = resolved_str
                self._standalone_dir_entry_strs.append(
                    (ename, entry.path, resolved_str)
                )

    def _scan_plugin_skills_dir(self) -> None:
        plugin_skills_root = _safe_resolve(PLUGIN_SKILLS_DIR)
        plugin_dir_str = os.fspath(PLUGIN_SKILLS_DIR)
        with os.scandir(plugin_dir_str) as it:
            entries = sorted(it, key=lambda e: e.name)
        self.plugin_skills_root = plugin_skills_root
        plugin_root_str = os.fspath(plugin_skills_root)
        skills_root_str = (
            os.fspath(self.skills_root) if self.skills_root is not None else None
        )

        repo_root_str = os.fspath(self.repo_root)
        plugin_rel_root = os.path.relpath(plugin_root_str, repo_root_str).replace(
            os.sep, "/"
        )
        plugin_in_bundle = not plugin_rel_root.startswith("..")
        skills_rel_root: str | None = None
        skills_in_bundle = False
        if skills_root_str is not None:
            skills_rel_root = os.path.relpath(skills_root_str, repo_root_str).replace(
                os.sep, "/"
            )
            skills_in_bundle = not skills_rel_root.startswith("..")

        plugin_dir_rel_prefix: str = ""
        has_rel_prefix = False
        try:
            rel_psd = PLUGIN_SKILLS_DIR.relative_to(ROOT)
            plugin_dir_rel_prefix = (
                "" if rel_psd == Path(".") else rel_psd.as_posix()
            )
            has_rel_prefix = True
        except ValueError:
            has_rel_prefix = False

        three_up_is_skills = (
            skills_root_str is not None
            and os.path.normpath(os.path.join(plugin_root_str, "../../../skills"))
            == skills_root_str
        )
        plugin_root_prefix = plugin_root_str + os.sep
        skills_root_prefix = (
            (skills_root_str + os.sep) if skills_root_str is not None else None
        )
        sep = os.sep
        non_sym_strs = self._standalone_non_symlink_root_strs

        for entry in entries:
            ename = entry.name
            if not entry.is_symlink():
                if entry.is_dir(follow_symlinks=False):
                    resolved_str = f"{plugin_root_str}{sep}{ename}"
                    if plugin_in_bundle:
                        rel_root = (
                            ename
                            if plugin_rel_root == "."
                            else f"{plugin_rel_root}/{ename}"
                        )
                        in_bundle = True
                    else:
                        rel_root = os.path.relpath(
                            resolved_str, repo_root_str
                        ).replace(os.sep, "/")
                        in_bundle = rel_root != "." and not rel_root.startswith("..")
                    s_rel_pref = (
                        (
                            f"{plugin_dir_rel_prefix}/{ename}"
                            if plugin_dir_rel_prefix
                            else ename
                        )
                        if has_rel_prefix
                        else ""
                    )
                    self.plugin_only_names.add(ename)
                    if has_rel_prefix:
                        self.plugin_skill_rel_prefix[ename] = s_rel_pref
                    self._plugin_fast_entries.append(
                        (
                            ename,
                            entry.path,
                            resolved_str,
                            True,
                            in_bundle,
                            rel_root,
                            s_rel_pref if has_rel_prefix else "__COMPUTE__",
                        )
                    )
                    self._plugin_fast_by_name[ename] = (
                        entry.path,
                        resolved_str,
                        True,
                        in_bundle,
                        rel_root,
                        s_rel_pref if has_rel_prefix else "__COMPUTE__",
                    )
                continue

            self.plugin_symlink_names.add(ename)
            resolved_target_str: str | None = None
            is_dir = False
            matched_standalone_base: str | None = None
            if skills_root_str is not None:
                try:
                    raw_link = os.readlink(entry.path)
                except OSError:
                    raw_link = ""
                if raw_link:
                    if three_up_is_skills and raw_link.startswith("../../../skills/"):
                        t_base = raw_link[16:]
                        if (
                            t_base
                            and "/" not in t_base
                            and "\\" not in t_base
                            and t_base in non_sym_strs
                        ):
                            resolved_target_str = non_sym_strs[t_base]
                            is_dir = True
                            matched_standalone_base = t_base
                    if resolved_target_str is None:
                        candidate: str | None = None
                        if not os.path.isabs(raw_link):
                            if _has_only_leading_parent_refs(raw_link):
                                candidate = os.path.normpath(
                                    os.path.join(plugin_root_str, raw_link)
                                )
                        elif ".." not in raw_link:
                            candidate = os.path.normpath(raw_link)
                        if candidate is not None:
                            target_base = os.path.basename(candidate)
                            if (
                                os.path.dirname(candidate) == skills_root_str
                                and target_base in non_sym_strs
                            ):
                                resolved_target_str = non_sym_strs[target_base]
                                is_dir = True
                                matched_standalone_base = target_base
            if resolved_target_str is None:
                resolved_target_str = os.fspath(_safe_resolve(Path(entry.path)))
                is_dir = _direntry_is_dir_following(entry)

            self._plugin_symlink_target_strs[ename] = resolved_target_str
            if is_dir:
                if matched_standalone_base is not None and skills_rel_root is not None:
                    if skills_in_bundle:
                        rel_root = (
                            matched_standalone_base
                            if skills_rel_root == "."
                            else f"{skills_rel_root}/{matched_standalone_base}"
                        )
                        in_bundle = True
                    else:
                        rel_root = os.path.relpath(
                            resolved_target_str, repo_root_str
                        ).replace(os.sep, "/")
                        in_bundle = False
                else:
                    rel_root = os.path.relpath(
                        resolved_target_str, repo_root_str
                    ).replace(os.sep, "/")
                    in_bundle = (
                        rel_root != "."
                        and not rel_root.startswith("..")
                        and (
                            resolved_target_str == plugin_root_str
                            or resolved_target_str.startswith(plugin_root_prefix)
                            or (
                                skills_root_str is not None
                                and skills_root_prefix is not None
                                and (
                                    resolved_target_str == skills_root_str
                                    or resolved_target_str.startswith(
                                        skills_root_prefix
                                    )
                                )
                            )
                        )
                    )
                s_rel_pref = (
                    (
                        f"{plugin_dir_rel_prefix}/{ename}"
                        if plugin_dir_rel_prefix
                        else ename
                    )
                    if has_rel_prefix
                    else ""
                )
                if has_rel_prefix:
                    self.plugin_skill_rel_prefix[ename] = s_rel_pref
                self._plugin_fast_entries.append(
                    (
                        ename,
                        entry.path,
                        resolved_target_str,
                        False,
                        in_bundle,
                        rel_root,
                        s_rel_pref if has_rel_prefix else "__COMPUTE__",
                    )
                )
                self._plugin_fast_by_name[ename] = (
                    entry.path,
                    resolved_target_str,
                    False,
                    in_bundle,
                    rel_root,
                    s_rel_pref if has_rel_prefix else "__COMPUTE__",
                )

    def get_or_walk_vfs_str(self, skill_root_str: str) -> _SkillVFS | None:
        if skill_root_str in self.vfs_by_root_str:
            return self.vfs_by_root_str[skill_root_str]
        vfs = _walk_skill_vfs(skill_root_str, None)
        self.vfs_by_root_str[skill_root_str] = vfs
        if self._standalone_roots_by_name_cache is not None or self.vfs_by_root:
            self.vfs_by_root[Path(skill_root_str)] = vfs
        return vfs

    def get_or_walk_vfs(self, skill_root: Path) -> _SkillVFS | None:
        r_str = os.fspath(skill_root)
        if r_str in self.vfs_by_root_str:
            vfs = self.vfs_by_root_str[r_str]
            self.vfs_by_root[skill_root] = vfs
            return vfs
        if skill_root in self.vfs_by_root:
            return self.vfs_by_root[skill_root]
        vfs = _walk_skill_vfs(skill_root, skill_root)
        self.vfs_by_root[skill_root] = vfs
        self.vfs_by_root_str[r_str] = vfs
        return vfs

    def get_standalone_skills(self) -> list[str]:
        if self._standalone_names_cache is not None:
            return list(self._standalone_names_cache)
        names: list[str] = []
        sep = os.sep
        vfs_str_map = self.vfs_by_root_str
        vfs_path_map = self.vfs_by_root
        for name, dir_str, resolved_str in self._standalone_dir_entry_strs:
            if resolved_str in vfs_str_map:
                if vfs_str_map[resolved_str] is not None:
                    names.append(name)
            elif vfs_path_map and Path(resolved_str) in vfs_path_map:
                if vfs_path_map[Path(resolved_str)] is not None:
                    names.append(name)
            elif os.path.isfile(f"{dir_str}{sep}SKILL.md"):
                names.append(name)
        self._standalone_names_cache = names
        return list(names)


_VFS_CTX_TLS = threading.local()
_ACTIVE_VFS_CTX: _ValidationPassContext | None = None


def _get_active_vfs_ctx() -> _ValidationPassContext | None:
    ctx = getattr(_VFS_CTX_TLS, "ctx", None)
    return ctx if ctx is not None else _ACTIVE_VFS_CTX


def _set_active_vfs_ctx(ctx: _ValidationPassContext | None) -> None:
    _VFS_CTX_TLS.ctx = ctx


def _ctx_read_bytes(path: Path) -> bytes:
    ctx = _get_active_vfs_ctx()
    return ctx.read_bytes(path) if ctx is not None else path.read_bytes()


def _ctx_read_text(path: Path) -> str:
    ctx = _get_active_vfs_ctx()
    return ctx.read_text(path) if ctx is not None else path.read_text(encoding="utf-8")


def _ctx_read_json(path: Path) -> object:
    ctx = _get_active_vfs_ctx()
    return (
        ctx.read_json(path)
        if ctx is not None
        else json.loads(path.read_text(encoding="utf-8"))
    )


def _ctx_sha256_hex(path: Path) -> str:
    ctx = _get_active_vfs_ctx()
    return (
        ctx.sha256_hex(path)
        if ctx is not None
        else hashlib.sha256(path.read_bytes()).hexdigest()
    )


def _fast_line_count(text: str) -> int:
    if not text:
        return 0
    if not _has_non_lf_linebreaks(text):
        return text.count("\n") + (0 if text[-1] == "\n" else 1)
    return len(text.splitlines())


def validate_skill_size_budgets(
    name: str,
    skill_dir: Path,
    manifest_text: str | None,
    linked_ref_paths: set[Path],
    errors: list[str],
    label: str,
    *,
    is_plugin_only: bool = False,
    _vfs: _SkillVFS | None = None,
    _manifest_bytes_len: int | None = None,
    _shared_md_names: frozenset[str] | None = None,
    _linked_ref_rels: set[str] | None = None,
    _line_counts: tuple[int, int, int] | None = None,
) -> None:
    if _line_counts is not None:
        total_lines, pre_non_sg_lines, pre_non_sg_bytes = _line_counts
    else:
        assert manifest_text is not None
        total_lines = _fast_line_count(manifest_text)
        pre_non_sg_lines = -1
        pre_non_sg_bytes = -1
    skill_bytes = (
        _manifest_bytes_len
        if _manifest_bytes_len is not None
        else len((manifest_text or "").encode("utf-8"))
    )
    use_fast_vfs = (
        _vfs is not None
        and (_vfs._skill_root is not None or _vfs._scan_dir is not None)
        and _vfs.all_symlinks_internal
        and "references" not in _vfs.symlink_rel_paths_cf
    )
    if doctor_language(name) is not None:
        if total_lines > MAX_DOCTOR_TOTAL_LINES:
            errors.append(
                f"{label}: {total_lines} lines exceeds Doctor-gated skill cap of {MAX_DOCTOR_TOTAL_LINES}"
            )
        if _line_counts is not None:
            non_sg_lines = pre_non_sg_lines
            non_sg_bytes = pre_non_sg_bytes
        else:
            assert manifest_text is not None
            sg_span = _find_safety_gate_span(manifest_text)
            non_sg_text = (
                manifest_text[: sg_span[0]] + manifest_text[sg_span[1] :]
                if sg_span is not None
                else manifest_text
            )
            non_sg_lines = _fast_line_count(non_sg_text)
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
        assert _vfs is not None
        if _linked_ref_rels is not None and not linked_ref_paths:
            rel_candidates = sorted(_linked_ref_rels, key=lambda s: s.split("/"))
        else:
            skill_root = _vfs.skill_root
            assert skill_root is not None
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
                s_root = _vfs.skill_root
                assert s_root is not None
                ref_file = s_root / rel_str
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
                f"{label}: SKILL.md ({skill_bytes} B) + {ref_path.relative_to(resolved_skill_dir).as_posix()} "
                f"({ref_bytes} B) = {combined} B exceeds {max_combined_bytes} B"
            )


_DEFAULT_VALIDATE_SKILL_SIZE_BUDGETS = validate_skill_size_budgets


def _read_shared_md_names() -> frozenset[str]:
    shared_dir = ROOT / "shared"
    try:
        with os.scandir(shared_dir) as it:
            names = [
                entry.name
                for entry in it
                if entry.name.endswith(".md")
                and entry.name != ".md"
                and (
                    _direntry_is_file_following(entry)
                    if entry.is_symlink()
                    else entry.is_file(follow_symlinks=False)
                )
            ]
        return frozenset(names)
    except OSError:
        return frozenset()


def validate_shared_references(errors: list[str]) -> None:
    ctx = _get_active_vfs_ctx()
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

    consumer_index: dict[str, tuple[str, object]] | None = None

    def _get_consumer_index() -> dict[str, tuple[str, object]]:
        nonlocal consumer_index
        if consumer_index is not None:
            return consumer_index
        idx_map: dict[str, tuple[str, object]] = {}
        can_use_ctx_vfs = ctx is not None and skills_dir == SKILLS_DIR
        for skill_name in SHARED_CONSUMING_SKILLS:
            if skill_name in idx_map:
                continue
            if can_use_ctx_vfs:
                assert ctx is not None
                non_sym_str = ctx._standalone_non_symlink_root_strs.get(skill_name)
                if non_sym_str is not None:
                    candidate_vfs = ctx.vfs_by_root_str.get(non_sym_str)
                    if candidate_vfs is None and ctx.vfs_by_root:
                        candidate_vfs = ctx.vfs_by_root.get(Path(non_sym_str))
                    if (
                        candidate_vfs is not None
                        and candidate_vfs.frontmatter_error is None
                        and "references" not in candidate_vfs.symlink_rel_paths_cf
                    ):
                        idx_map[skill_name] = ("vfs", candidate_vfs)
                        continue
            refs_dir = skills_dir / skill_name / "references"
            try:
                with os.scandir(refs_dir) as ref_it:
                    entries_map = {e.name: e for e in ref_it}
                idx_map[skill_name] = ("scandir", entries_map)
            except (FileNotFoundError, NotADirectoryError):
                idx_map[skill_name] = ("missing", None)
            except OSError:
                idx_map[skill_name] = ("fallback", refs_dir)
        consumer_index = idx_map
        return idx_map

    shared_root: Path | None = None
    for entry, is_sym in shared_entries:
        src_label = f"shared/{entry.name}"
        if is_sym:
            errors.append(f"{src_label}: canonical shared file must not be a symlink")
            continue
        src_bytes = _read_raw_file_bytes(entry.path)
        if len(src_bytes) > MAX_SHARED_BYTES:
            errors.append(
                f"{src_label}: {len(src_bytes)} UTF-8 B exceeds shared cap of {MAX_SHARED_BYTES} B"
            )
        src_sha16 = hashlib.sha256(src_bytes).digest()[:16]
        shared_scan_hit = None
        if (
            validate_forbidden_markdown_content
            is _DEFAULT_VALIDATE_FORBIDDEN_MARKDOWN_CONTENT
            and _strip_fenced_code_blocks is _DEFAULT_STRIP_FENCED_CODE_BLOCKS
        ):
            with _VFS_CACHE_LOCK:
                cand_hit = _VFS_FILE_SCAN_CACHE.get((len(src_bytes), src_sha16, 2))
                if cand_hit is not None and cand_hit[0] and not cand_hit[1]:
                    _VFS_FILE_SCAN_CACHE.move_to_end((len(src_bytes), src_sha16, 2))
                    shared_scan_hit = cand_hit[2]

        if shared_scan_hit is not None:
            shared_links: list[str] | tuple[str, ...] = shared_scan_hit
        else:
            src_text = src_bytes.decode("utf-8")
            if (
                AWS_ACCESS_KEY is not _DEFAULT_AWS_KEY_RE
                or _aws_bytes_may_have_default_key(src_bytes)
            ) and AWS_ACCESS_KEY.search(src_text):
                errors.append(f"{src_label}: looks like a live AWS access key")
            if b"--api-key" in src_bytes:
                errors.append(
                    f"{src_label}: shared commands must not put project credentials in arguments"
                )
            src_digest_key: tuple[int, bool, bytes] | None = (
                (len(src_text), len(src_bytes) == len(src_text), src_sha16)
                if len(src_text) <= _MAX_CACHED_MARKDOWN_CHARS
                else None
            )
            validate_forbidden_markdown_content(
                src_text, errors, src_label, _digest_key=src_digest_key
            )
            shared_links = _extract_markdown_links_with_key(src_text, src_digest_key)

        src_path: Path | None = None
        for target in shared_links:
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

        if SHARED_CONSUMING_SKILLS:
            c_idx = _get_consumer_index()
            rel_ref = f"references/{entry.name}"
            for skill_name in SHARED_CONSUMING_SKILLS:
                dest_label = f"skills/{skill_name}/references/{entry.name}"
                mode, payload = c_idx[skill_name]
                if mode == "vfs":
                    vfs: _SkillVFS = payload  # type: ignore[assignment]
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
                elif mode == "scandir":
                    entries_map: dict[str, os.DirEntry[str]] = payload  # type: ignore[assignment]
                    ref_de = entries_map.get(entry.name)
                    if ref_de is None:
                        errors.append(
                            f"{dest_label}: missing synced copy of {src_label}; run scripts/sync-shared-references.py"
                        )
                    elif ref_de.is_symlink():
                        errors.append(
                            f"{dest_label}: synced shared reference must be a regular file, not a symlink"
                        )
                    elif not ref_de.is_file(follow_symlinks=False):
                        errors.append(
                            f"{dest_label}: missing synced copy of {src_label}; run scripts/sync-shared-references.py"
                        )
                    elif _read_raw_file_bytes(ref_de.path) != src_bytes:
                        errors.append(
                            f"{dest_label}: drifted from {src_label}; run scripts/sync-shared-references.py"
                        )
                elif mode == "missing":
                    errors.append(
                        f"{dest_label}: missing synced copy of {src_label}; run scripts/sync-shared-references.py"
                    )
                else:
                    refs_dir_fb: Path = payload  # type: ignore[assignment]
                    dest = refs_dir_fb / entry.name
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
            if stale_names and SHARED_CONSUMING_SKILLS:
                c_idx = _get_consumer_index()
                for stale_name in stale_names:
                    rel_stale = f"references/{stale_name}"
                    for skill_name in SHARED_CONSUMING_SKILLS:
                        mode, payload = c_idx[skill_name]
                        if mode == "vfs":
                            vfs_s: _SkillVFS = payload  # type: ignore[assignment]
                            has_stale = (
                                rel_stale in vfs_s.existing_rel_paths
                                or rel_stale in vfs_s.symlink_rel_paths
                            )
                        elif mode == "scandir":
                            entries_map_s: dict[str, os.DirEntry[str]] = payload  # type: ignore[assignment]
                            has_stale = stale_name in entries_map_s
                        elif mode == "missing":
                            has_stale = False
                        else:
                            refs_dir_s: Path = payload  # type: ignore[assignment]
                            stale_dest = refs_dir_s / stale_name
                            has_stale = stale_dest.exists() or stale_dest.is_symlink()
                        if has_stale:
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


_DEFAULT_DOCTOR_LANGUAGE = doctor_language


def _compute_public_doctor_boundary_from_bytes(
    data: bytes, decoded_opt: str | None = None
) -> tuple[str, ...]:
    if (
        len(_STALE_DOCTOR_PHRASES_LOWER_BYTES) != len(STALE_DOCTOR_PHRASES)
        or len(_INTERNAL_DOCTOR_TERMS_LOWER_BYTES) != len(INTERNAL_DOCTOR_TERMS)
        or (b"\xaa" in data and b"\xe2\x84\xaa" in data)
        or (b"\xb0" in data and b"\xc4\xb0" in data)
    ):
        txt = (
            decoded_opt
            if decoded_opt is not None
            else data.decode("utf-8", errors="ignore")
        )
        low_s = txt.lower()
        errs_s: list[str] = []
        if _may_have_stale_doctor_phrase(low_s):
            for phrase, phrase_lower in _STALE_DOCTOR_PHRASES_LOWER:
                if phrase_lower in low_s:
                    errs_s.append(f"contains stale Doctor guidance {phrase!r}")
        if _may_have_internal_doctor_term(low_s):
            for term, term_lower in _INTERNAL_DOCTOR_TERMS_LOWER:
                if term_lower in low_s:
                    errs_s.append(f"exposes internal Doctor term {term!r}")
        return tuple(errs_s)
    low_b = data.lower()
    errs: list[str] = []
    if _may_have_stale_doctor_phrase_bytes(low_b):
        for phrase, phrase_b in _STALE_DOCTOR_PHRASES_LOWER_BYTES:
            if phrase_b in low_b:
                errs.append(f"contains stale Doctor guidance {phrase!r}")
    if _may_have_internal_doctor_term_bytes(low_b):
        for term, term_b in _INTERNAL_DOCTOR_TERMS_LOWER_BYTES:
            if term_b in low_b:
                errs.append(f"exposes internal Doctor term {term!r}")
    return tuple(errs)


def _compute_public_doctor_boundary_error_suffixes(text: str) -> tuple[str, ...]:
    if (
        len(text) > 4096
        and "\u212a" not in text
        and "\u0130" not in text
        and len(_STALE_DOCTOR_PHRASES_LOWER_BYTES) == len(STALE_DOCTOR_PHRASES)
        and len(_INTERNAL_DOCTOR_TERMS_LOWER_BYTES) == len(INTERNAL_DOCTOR_TERMS)
    ):
        return _compute_public_doctor_boundary_from_bytes(
            text.encode("utf-8", "surrogatepass"), text
        )
    lowered = text.lower()
    errs: list[str] = []
    if _may_have_stale_doctor_phrase(lowered):
        for phrase, phrase_lower in _STALE_DOCTOR_PHRASES_LOWER:
            if phrase_lower in lowered:
                errs.append(f"contains stale Doctor guidance {phrase!r}")
    if _may_have_internal_doctor_term(lowered):
        for term, term_lower in _INTERNAL_DOCTOR_TERMS_LOWER:
            if term_lower in lowered:
                errs.append(f"exposes internal Doctor term {term!r}")
    return tuple(errs)


_public_doctor_boundary_errors_cached = _DigestLRUCache(
    _compute_public_doctor_boundary_error_suffixes, maxsize=8192
)


def validate_public_doctor_boundary(
    text: str,
    errors: list[str],
    label: str,
    *,
    _digest_key: tuple[int, bool, bytes] | None = None,
) -> None:
    if len(text) > _MAX_CACHED_MARKDOWN_CHARS:
        suffixes = _compute_public_doctor_boundary_error_suffixes(text)
    elif _digest_key is not None:
        suffixes = _public_doctor_boundary_errors_cached.call_with_key(
            _digest_key, text
        )  # type: ignore[assignment]
    else:
        suffixes = _public_doctor_boundary_errors_cached(text)  # type: ignore[assignment]
    for suffix in suffixes:
        errors.append(f"{label}: {suffix}")


_DEFAULT_VALIDATE_PUBLIC_DOCTOR_BOUNDARY = validate_public_doctor_boundary


def _segment_has_download_doctor_command(seg: str, seg_low: str) -> bool:
    if len(seg_low) != len(seg):
        return DOWNLOAD_DOCTOR_COMMAND.search(seg) is not None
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
    return _DOWNLOAD_DOCTOR_RUNNER_RE.search(seg_low, 0, last_doc_start) is not None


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


def _extract_fast_safety_gate_slice(manifest_text: str) -> tuple[bool, str] | None:
    n = len(manifest_text)
    sg_idx = manifest_text.find("## Safety gate")
    if sg_idx == -1 or (sg_idx > 0 and manifest_text[sg_idx - 1] != "\n"):
        return None
    p_eol = sg_idx + 14
    while p_eol < n and (manifest_text[p_eol] == " " or manifest_text[p_eol] == "\t"):
        p_eol += 1
    if p_eol < n and manifest_text[p_eol] == "\r":
        p_eol += 1
    if (
        p_eol >= n
        or manifest_text[p_eol] != "\n"
        or manifest_text.find("## Safety gate", p_eol + 1) != -1
        or "## Doctor gate" in manifest_text
    ):
        return None
    h1_idx = (
        0
        if manifest_text.startswith(("# ", "#\t"))
        else manifest_text.find("\n# ", 0, sg_idx)
    )
    has_h1 = (
        h1_idx != -1 or SKILL_H1_RE.search(manifest_text, 0, sg_idx) is not None
    )
    body_start = p_eol + 1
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
        cand_h2 = manifest_text.find("\n## ", body_start)
        limit = cand_h2 if cand_h2 != -1 else n
        cand_h1 = manifest_text.find("\n# ", body_start, limit)
        if cand_h1 != -1 and cand_h1 < limit:
            limit = cand_h1
        pos = body_start
        while pos < limit:
            h = manifest_text.find("\n#", pos, limit)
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
        if body_end == n and limit < n:
            body_end = limit + 1
    return (has_h1, manifest_text[body_start:body_end])


def _doctor_guidance_key(language: str, manifest_text: str) -> tuple[object, ...]:
    fast_slice = _extract_fast_safety_gate_slice(manifest_text)
    if fast_slice is not None:
        has_h1, guidance = fast_slice
        return ("gate", language, has_h1, _text_digest_key(guidance))
    return ("full", language, _text_digest_key(manifest_text))


def _compute_doctor_guidance_error_suffixes(
    language: str,
    manifest_text: str,
    _fast_slice: tuple[bool, str] | None = None,
) -> tuple[str, ...]:
    errs: list[str] = []
    fast_slice = (
        _fast_slice
        if _fast_slice is not None
        else _extract_fast_safety_gate_slice(manifest_text)
    )
    if fast_slice is not None:
        has_h1, guidance = fast_slice
        if not has_h1:
            errs.append("Safety gate must follow the skill H1")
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
    _digest_key: tuple[int, bool, bytes] | None = None,
) -> None:
    language = doctor_language(name)
    if language is None:
        return
    if len(manifest_text) > _MAX_CACHED_MARKDOWN_CHARS:
        suffixes = _compute_doctor_guidance_error_suffixes(language, manifest_text)
    else:
        fast_slice = _extract_fast_safety_gate_slice(manifest_text)
        if fast_slice is not None:
            has_h1, guidance = fast_slice
            key = ("gate", language, has_h1, _text_digest_key(guidance))
            suffixes = _doctor_guidance_errors_cached.call_with_key(
                key, language, manifest_text, fast_slice
            )  # type: ignore[assignment]
        else:
            d_key = (
                _digest_key
                if _digest_key is not None
                else _text_digest_key(manifest_text)
            )
            suffixes = _doctor_guidance_errors_cached.call_with_key(
                ("full", language, d_key), language, manifest_text, None
            )  # type: ignore[assignment]
    for suffix in suffixes:
        errors.append(f"{label}: {suffix}")


_DEFAULT_VALIDATE_DOCTOR_GUIDANCE = validate_doctor_guidance


def local_link_target(markdown: Path, raw_target: str) -> Path | None:
    target = _clean_local_link_path(raw_target)
    if target is None:
        return None
    ctx = _get_active_vfs_ctx()
    if ctx is not None and not _is_abs_link_target(target):
        md_parent = markdown.parent
        if (
            md_parent.parent == SKILLS_DIR
            and md_parent.name in ctx._standalone_non_symlink_root_strs
        ):
            s_root_str = ctx._standalone_non_symlink_root_strs[md_parent.name]
            vfs = ctx.vfs_by_root_str.get(s_root_str)
            if vfs is None and ctx.vfs_by_root:
                vfs = ctx.vfs_by_root.get(Path(s_root_str))
            if vfs is not None and vfs.all_symlinks_internal:
                rel_norm = _lexical_intra_skill_norm(
                    "",
                    target,
                    vfs.symlink_rel_paths,
                    vfs.symlink_rel_paths_cf,
                    vfs.symlink_top_segs_cf,
                )
                if rel_norm is not None:
                    s_root = Path(s_root_str)
                    return s_root if rel_norm == "." else s_root / rel_norm
    joined_str = os.path.join(os.path.dirname(os.fspath(markdown)), target)
    if (
        ROOT == _INIT_ROOT
        and joined_str.startswith(_INIT_REPO_ROOT_PREFIX)
        and ".." not in target
    ):
        sub = joined_str[len(_INIT_REPO_ROOT_PREFIX) :]
        if ".." not in sub:
            cur = _INIT_REPO_ROOT_STR
            clean = True
            for part in sub.split(os.sep):
                if not part or part == ".":
                    continue
                cur = f"{cur}{os.sep}{part}"
                try:
                    if os.path.islink(cur):
                        clean = False
                        break
                except OSError:
                    pass
            if clean:
                return Path(cur)
    try:
        return Path(os.path.realpath(joined_str))
    except OSError:
        return Path(os.path.abspath(joined_str))


_DEFAULT_LOCAL_LINK_TARGET = local_link_target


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
    clean_posix = clean_target.replace("\\", "/") if "\\" in clean_target else clean_target
    if _is_abs_link_target(clean_target) or not _has_only_leading_parent_refs(clean_posix):
        return None
    needed_ups = (rel_dir.count("/") + 2) if rel_dir else 1
    parts = [p for p in clean_posix.split("/") if p and p != "."]
    ups = 0
    while ups < len(parts) and parts[ups] == "..":
        ups += 1
    if ups != needed_ups or len(parts) <= ups:
        return None
    peer_name = parts[ups]
    peer_fast = ctx._plugin_fast_by_name.get(peer_name)
    if peer_fast is None:
        return None
    _, peer_root_str, _, peer_in_bundle, peer_rel_root, _ = peer_fast
    if not peer_in_bundle:
        return None
    peer_root = Path(peer_root_str)
    if len(parts) == ups + 1:
        return (peer_root, peer_rel_root, "", True)
    peer_vfs = (
        ctx.vfs_by_root_str[peer_root_str]
        if peer_root_str in ctx.vfs_by_root_str
        else ctx.get_or_walk_vfs_str(peer_root_str)
    )
    if (
        peer_vfs is None
        or peer_vfs.frontmatter_error is not None
        or not peer_vfs.all_symlinks_internal
    ):
        return None
    peer_rel = "/".join(parts[ups + 1 :])
    if peer_vfs.has_internal_symlinks and (
        _lexical_intra_skill_norm(
            "",
            peer_rel,
            peer_vfs.symlink_rel_paths,
            peer_vfs.symlink_rel_paths_cf,
            peer_vfs.symlink_top_segs_cf,
        )
        is None
    ):
        return None
    exists = (
        True
        if peer_rel in peer_vfs.existing_rel_paths
        else (peer_root / peer_rel).exists()
    )
    return (peer_root, peer_rel_root, peer_rel, exists)


def _scan_vfs_file_cached(
    data: bytes,
    *,
    is_markdown: bool,
    check_cli_040: bool,
    predecoded: str | None = None,
    pre_sha16: bytes | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Scan raw file bytes once and memoize `(is_valid_utf8, error_suffixes, links_tuple)`."""
    scan_mode = 0 if not is_markdown else (2 if check_cli_040 else 1)
    sha16 = pre_sha16 if pre_sha16 is not None else hashlib.sha256(data).digest()[:16]
    cache_key = (len(data), sha16, scan_mode)
    with _VFS_CACHE_LOCK:
        cached = _VFS_FILE_SCAN_CACHE.get(cache_key)
        if cached is not None:
            _VFS_FILE_SCAN_CACHE.move_to_end(cache_key)
            is_valid_utf8, err_suffixes, links_tup = cached
            if is_markdown and not is_valid_utf8:
                data.decode("utf-8")
            return (err_suffixes, links_tup)

    decoded: str | None = predecoded
    had_invalid_utf8 = False
    if is_markdown:
        if decoded is None:
            try:
                decoded = data.decode("utf-8")
            except UnicodeDecodeError:
                with _VFS_CACHE_LOCK:
                    _VFS_FILE_SCAN_CACHE[cache_key] = (False, (), ())
                    if len(_VFS_FILE_SCAN_CACHE) > _MAX_VFS_FILE_SCAN_CACHE:
                        _VFS_FILE_SCAN_CACHE.popitem(last=False)
                raise
    elif not data.isascii():
        try:
            if decoded is None:
                decoded = data.decode("utf-8")
            else:
                data.decode("utf-8")
        except UnicodeDecodeError:
            had_invalid_utf8 = True
            decoded = data.decode("utf-8", errors="ignore")

    suffixes: list[str] = []
    if (
        AWS_ACCESS_KEY is not _DEFAULT_AWS_KEY_RE
        or had_invalid_utf8
        or _aws_bytes_may_have_default_key(data)
    ):
        if decoded is None:
            decoded = data.decode("utf-8")
        if AWS_ACCESS_KEY.search(decoded):
            suffixes.append("looks like a live AWS access key")

    if not had_invalid_utf8:
        has_api_key = b"--api-key" in data
    else:
        assert decoded is not None
        has_api_key = "--api-key" in decoded
    if has_api_key:
        suffixes.append(
            "skill commands must not put project credentials in arguments"
        )

    if (
        not had_invalid_utf8
        and len(_STALE_DOCTOR_PHRASES_LOWER_BYTES) == len(STALE_DOCTOR_PHRASES)
        and (
            STALE_DOCTOR_PHRASES is _STALE_DOCTOR_PHRASES_SYNCED_TUPLE
            or tuple(STALE_DOCTOR_PHRASES) == _STALE_DOCTOR_PHRASES_SYNCED_TUPLE
        )
    ):
        stale_phrases = _find_stale_doctor_phrases_from_bytes(data, decoded)
    else:
        if decoded is None:
            decoded = data.decode("utf-8")
        stale_phrases = _find_stale_doctor_phrases_uncached(decoded)
    for phrase in stale_phrases:
        suffixes.append(f"contains stale Doctor guidance {phrase!r}")

    links_out: tuple[str, ...] = ()
    if is_markdown:
        assert decoded is not None
        if (
            FORBIDDEN_SDK_IDENTIFIERS is not _DEFAULT_FORBIDDEN_SDK_IDENTIFIERS
            or b"ields" in data
        ):
            for ident in _find_forbidden_sdk_identifiers_uncached(decoded):
                suffixes.append(f"contains non-existent SDK identifier {ident!r}")
        if check_cli_040 and (
            b"neatlogs" in data or b"`" in data or (b"BASE" in data and b"$" in data)
        ):
            for detail in _find_disallowed_cli_040_commands_uncached(decoded):
                suffixes.append(
                    f"references unshipped CLI command or flag {detail!r}"
                )
        if b"](" in data or b"]:" in data:
            links_out = _extract_markdown_links_uncached(decoded)

    err_tup = tuple(suffixes)
    with _VFS_CACHE_LOCK:
        _VFS_FILE_SCAN_CACHE[cache_key] = (True, err_tup, links_out)
        if len(_VFS_FILE_SCAN_CACHE) > _MAX_VFS_FILE_SCAN_CACHE:
            _VFS_FILE_SCAN_CACHE.popitem(last=False)
    return (err_tup, links_out)


_DIRECT_ROOTS_REAL_CACHE: list[
    tuple[
        Path,
        Path,
        Path,
        tuple[int, int, int] | None,
        tuple[int, int, int] | None,
        tuple[int, int, int],
        Path,
        Path | None,
        Path,
    ]
    | None
] = [None]


def _lstat_cache_id(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.lstat(path)
        return (st.st_dev, st.st_ino, st.st_mode)
    except OSError:
        return None


def _get_direct_resolved_roots() -> tuple[Path, Path | None, Path] | None:
    plugin_id = _lstat_cache_id(PLUGIN_SKILLS_DIR)
    if plugin_id is None or not os.path.exists(PLUGIN_SKILLS_DIR):
        return None
    root_id = _lstat_cache_id(ROOT)
    skills_id = _lstat_cache_id(SKILLS_DIR)
    cached = _DIRECT_ROOTS_REAL_CACHE[0]
    if (
        cached is not None
        and cached[0] == ROOT
        and cached[1] == SKILLS_DIR
        and cached[2] == PLUGIN_SKILLS_DIR
        and cached[3] == root_id
        and cached[4] == skills_id
        and cached[5] == plugin_id
    ):
        return (cached[6], cached[7], cached[8])
    repo_r = _safe_resolve(ROOT)
    skills_r = (
        _safe_resolve(SKILLS_DIR)
        if skills_id is not None and os.path.exists(SKILLS_DIR)
        else None
    )
    plugin_r = _safe_resolve(PLUGIN_SKILLS_DIR)
    _DIRECT_ROOTS_REAL_CACHE[0] = (
        ROOT,
        SKILLS_DIR,
        PLUGIN_SKILLS_DIR,
        root_id,
        skills_id,
        plugin_id,
        repo_r,
        skills_r,
        plugin_r,
    )
    return (repo_r, skills_r, plugin_r)


def _validate_ctx_plugin_skill_fast(
    ctx: _ValidationPassContext,
    entry_name: str,
    skill_dir_str: str,
    skill_root_str: str,
    is_plugin_only: bool,
    skill_rel_prefix_opt: str,
    errors: list[str],
) -> str | None:
    vfs = ctx.get_or_walk_vfs_str(skill_root_str)
    if vfs is None:
        return None
    if skill_rel_prefix_opt != "__COMPUTE__":
        skill_rel_prefix = skill_rel_prefix_opt
    else:
        rel_dir_to_root = Path(skill_dir_str).relative_to(ROOT)
        skill_rel_prefix = (
            "" if rel_dir_to_root == Path(".") else rel_dir_to_root.as_posix()
        )
    label = f"{skill_rel_prefix}/SKILL.md" if skill_rel_prefix else "SKILL.md"
    if vfs.frontmatter_error is not None:
        errors.append(f"{label}: {vfs.frontmatter_error}")
        return None

    metadata = vfs.frontmatter_meta
    assert metadata is not None
    name = metadata.get("name", "").strip()
    can_use_vfs_caches = (
        "unquote" not in _DELETED_LAZY_ATTRS
        and validate_skill_size_budgets is _DEFAULT_VALIDATE_SKILL_SIZE_BUDGETS
        and validate_doctor_guidance is _DEFAULT_VALIDATE_DOCTOR_GUIDANCE
        and validate_forbidden_markdown_content
        is _DEFAULT_VALIDATE_FORBIDDEN_MARKDOWN_CONTENT
        and _strip_fenced_code_blocks is _DEFAULT_STRIP_FENCED_CODE_BLOCKS
        and doctor_language is _DEFAULT_DOCTOR_LANGUAGE
        and extract_markdown_links is _DEFAULT_EXTRACT_MARKDOWN_LINKS
        and find_disallowed_cli_040_commands
        is _DEFAULT_FIND_DISALLOWED_CLI_040_COMMANDS
        and local_link_target is _DEFAULT_LOCAL_LINK_TARGET
    )
    if can_use_vfs_caches and vfs.all_symlinks_internal:
        tree_key = (
            entry_name,
            is_plugin_only,
            ctx.shared_md_names,
            vfs.get_tree_digest(),
            MAX_COMBINED_BYTES,
            MAX_NON_DOCTOR_SKILL_BYTES,
            MAX_NON_DOCTOR_LINES,
            MAX_DOCTOR_TOTAL_LINES,
            MAX_DOCTOR_NON_SAFETY_GATE_LINES,
            REQUIRED_SHARED_FILES,
            SHARED_CONSUMING_SKILLS,
            LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS.get(name),
            LEGACY_NON_DOCTOR_COMBINED_BYTE_CAPS.get(name),
            PREVIEW_NON_DOCTOR_SKILL_BYTE_CAPS.get(name),
            PREVIEW_NON_DOCTOR_COMBINED_BYTE_CAPS.get(name),
        )
        cached_tree = None
        with _VFS_CACHE_LOCK:
            if tree_key in _VFS_SKILL_TREE_CACHE:
                _VFS_SKILL_TREE_CACHE.move_to_end(tree_key)
                cached_tree = _VFS_SKILL_TREE_CACHE[tree_key]
        if cached_tree is not None:
            ret_name, rel_errors, peer_checks = cached_tree
            hit_valid = True
            hit_outside: set[str] = set()
            if peer_checks:
                if not is_plugin_only:
                    hit_valid = False
                else:
                    s_root_hit = Path(skill_root_str)
                    for p_rel_dir, p_is_dot_md, p_clean in peer_checks:
                        peer_hit = _try_resolve_plugin_peer_link(
                            ctx, p_rel_dir, p_clean
                        )
                        if peer_hit is None:
                            hit_valid = False
                            break
                        p_root, p_rel_root, p_rel, p_exists = peer_hit
                        if not p_exists:
                            hit_valid = False
                            break
                        if p_is_dot_md and p_root != s_root_hit:
                            p_out = (
                                f"{p_rel_root}/{p_rel}" if p_rel else p_rel_root
                            )
                            hit_outside.add(
                                p_out.replace("/", os.sep)
                                if os.sep != "/"
                                else p_out
                            )
            if hit_valid:
                ctx.outside_md_links_by_root_str[skill_root_str] = hit_outside
                for err_rel, err_suf in rel_errors:
                    p_lbl = (
                        f"{skill_rel_prefix}/{err_rel}"
                        if skill_rel_prefix
                        else err_rel
                    )
                    errors.append(f"{p_lbl}: {err_suf}")
                return ret_name

    return validate_skill(Path(skill_dir_str), errors)


def validate_skill(skill_dir: Path, errors: list[str]) -> str | None:
    ctx = _get_active_vfs_ctx()
    use_ctx_entry = (
        ctx is not None
        and skill_dir.parent == PLUGIN_SKILLS_DIR
        and skill_dir.name in ctx._plugin_fast_by_name
    )
    skill_root: Path | None = None
    skill_root_str_ctx: str | None = None
    if use_ctx_entry:
        assert ctx is not None
        _, skill_root_str_ctx, is_plugin_only, _, _, _ = ctx._plugin_fast_by_name[
            skill_dir.name
        ]
        plugin_skills_root = ctx.plugin_skills_root
        skills_root = ctx.skills_root
        vfs = ctx.get_or_walk_vfs_str(skill_root_str_ctx)
    else:
        vfs = _walk_skill_vfs(skill_dir)
        if vfs is None:
            return None
        if vfs.frontmatter_error is not None:
            rel_err_lbl = (skill_dir / "SKILL.md").relative_to(ROOT).as_posix()
            errors.append(f"{rel_err_lbl}: {vfs.frontmatter_error}")
            return None
        if ctx is not None:
            skill_root = vfs.skill_root
            assert skill_root is not None
            plugin_skills_root = ctx.plugin_skills_root
            skills_root = ctx.skills_root
            is_plugin_only = (
                not skill_dir.is_symlink()
                and plugin_skills_root is not None
                and skill_root.is_relative_to(plugin_skills_root)
            )
        else:
            plugin_skills_root = None
            skills_root = None
            is_sym_dir = skill_dir.is_symlink()
            if is_sym_dir:
                is_plugin_only = False
            elif (
                ROOT == _INIT_ROOT
                and SKILLS_DIR == _INIT_SKILLS_DIR
                and PLUGIN_SKILLS_DIR == _INIT_PLUGIN_SKILLS_DIR
                and skill_dir.parent in (SKILLS_DIR, PLUGIN_SKILLS_DIR)
            ):
                is_plugin_only = skill_dir.parent == PLUGIN_SKILLS_DIR
            elif (
                skill_dir.parent == SKILLS_DIR
                and SKILLS_DIR != PLUGIN_SKILLS_DIR
                and not os.path.islink(SKILLS_DIR)
                and (
                    _DIRECT_ROOTS_REAL_CACHE[0] is None
                    or _DIRECT_ROOTS_REAL_CACHE[0][:3]
                    != (ROOT, SKILLS_DIR, PLUGIN_SKILLS_DIR)
                )
                and not os.path.exists(PLUGIN_SKILLS_DIR)
            ):
                is_plugin_only = False
            else:
                direct_roots = _get_direct_resolved_roots()
                if direct_roots is not None:
                    _, skills_root, plugin_skills_root = direct_roots
                    if (
                        skill_dir.parent == PLUGIN_SKILLS_DIR
                        and SKILLS_DIR != PLUGIN_SKILLS_DIR
                    ):
                        skill_root = plugin_skills_root / skill_dir.name
                        vfs.skill_root = skill_root
                        is_plugin_only = True
                    elif (
                        skill_dir.parent == SKILLS_DIR
                        and skills_root is not None
                    ):
                        skill_root = skills_root / skill_dir.name
                        vfs.skill_root = skill_root
                        is_plugin_only = skills_root.is_relative_to(plugin_skills_root)
                    else:
                        skill_root = vfs.skill_root
                        assert skill_root is not None
                        is_plugin_only = skill_root.is_relative_to(plugin_skills_root)
                else:
                    is_plugin_only = False

    if vfs is None:
        return None
    cached_rel_prefix = (
        ctx.plugin_skill_rel_prefix.get(skill_dir.name)
        if use_ctx_entry and ctx is not None
        else None
    )
    if cached_rel_prefix is not None:
        skill_rel_prefix = cached_rel_prefix
    else:
        rel_dir_to_root = skill_dir.relative_to(ROOT)
        skill_rel_prefix = (
            "" if rel_dir_to_root == Path(".") else rel_dir_to_root.as_posix()
        )
    label = f"{skill_rel_prefix}/SKILL.md" if skill_rel_prefix else "SKILL.md"
    if vfs.frontmatter_error is not None:
        errors.append(f"{label}: {vfs.frontmatter_error}")
        return None

    def _get_skill_root() -> Path:
        nonlocal skill_root
        if skill_root is None:
            if skill_root_str_ctx is not None:
                skill_root = Path(skill_root_str_ctx)
                vfs._skill_root = skill_root
            else:
                skill_root = vfs.skill_root
                assert skill_root is not None
        return skill_root

    metadata = vfs.frontmatter_meta
    assert metadata is not None
    name = metadata.get("name", "").strip()
    is_doc_skill = doctor_language(name) is not None
    no_internal_symlinks = not vfs.has_internal_symlinks
    all_symlinks_internal = vfs.all_symlinks_internal

    can_use_vfs_caches = (
        "unquote" not in _DELETED_LAZY_ATTRS
        and validate_skill_size_budgets is _DEFAULT_VALIDATE_SKILL_SIZE_BUDGETS
        and validate_doctor_guidance is _DEFAULT_VALIDATE_DOCTOR_GUIDANCE
        and validate_forbidden_markdown_content
        is _DEFAULT_VALIDATE_FORBIDDEN_MARKDOWN_CONTENT
        and _strip_fenced_code_blocks is _DEFAULT_STRIP_FENCED_CODE_BLOCKS
        and doctor_language is _DEFAULT_DOCTOR_LANGUAGE
        and extract_markdown_links is _DEFAULT_EXTRACT_MARKDOWN_LINKS
        and find_disallowed_cli_040_commands
        is _DEFAULT_FIND_DISALLOWED_CLI_040_COMMANDS
        and local_link_target is _DEFAULT_LOCAL_LINK_TARGET
    )
    effective_shared_md_names: frozenset[str] = (
        ctx.shared_md_names
        if ctx is not None
        else (_read_shared_md_names() if is_doc_skill else frozenset())
    )

    tree_key: tuple[object, ...] | None = None
    if can_use_vfs_caches and all_symlinks_internal:
        tree_key = (
            skill_dir.name,
            is_plugin_only,
            effective_shared_md_names,
            vfs.get_tree_digest(),
            MAX_COMBINED_BYTES,
            MAX_NON_DOCTOR_SKILL_BYTES,
            MAX_NON_DOCTOR_LINES,
            MAX_DOCTOR_TOTAL_LINES,
            MAX_DOCTOR_NON_SAFETY_GATE_LINES,
            REQUIRED_SHARED_FILES,
            SHARED_CONSUMING_SKILLS,
            LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS.get(name),
            LEGACY_NON_DOCTOR_COMBINED_BYTE_CAPS.get(name),
            PREVIEW_NON_DOCTOR_SKILL_BYTE_CAPS.get(name),
            PREVIEW_NON_DOCTOR_COMBINED_BYTE_CAPS.get(name),
        )
        cached_tree = None
        with _VFS_CACHE_LOCK:
            if tree_key in _VFS_SKILL_TREE_CACHE:
                _VFS_SKILL_TREE_CACHE.move_to_end(tree_key)
                cached_tree = _VFS_SKILL_TREE_CACHE[tree_key]
        if cached_tree is not None:
            ret_name, rel_errors, peer_checks = cached_tree
            hit_valid = True
            hit_outside: set[str] = set()
            if peer_checks:
                if not (is_plugin_only and use_ctx_entry and ctx is not None):
                    hit_valid = False
                else:
                    s_root_hit = _get_skill_root()
                    for p_rel_dir, p_is_dot_md, p_clean in peer_checks:
                        peer_hit = _try_resolve_plugin_peer_link(
                            ctx, p_rel_dir, p_clean
                        )
                        if peer_hit is None:
                            hit_valid = False
                            break
                        p_root, p_rel_root, p_rel, p_exists = peer_hit
                        if not p_exists:
                            hit_valid = False
                            break
                        if p_is_dot_md and p_root != s_root_hit:
                            p_out = f"{p_rel_root}/{p_rel}" if p_rel else p_rel_root
                            hit_outside.add(
                                p_out.replace("/", os.sep) if os.sep != "/" else p_out
                            )
            if hit_valid:
                if ctx is not None:
                    r_key_str = (
                        skill_root_str_ctx
                        if skill_root_str_ctx is not None
                        else os.fspath(_get_skill_root())
                    )
                    ctx.outside_md_links_by_root_str[r_key_str] = hit_outside
                for err_rel, err_suf in rel_errors:
                    p_lbl = (
                        f"{skill_rel_prefix}/{err_rel}"
                        if skill_rel_prefix
                        else err_rel
                    )
                    errors.append(f"{p_lbl}: {err_suf}")
                return ret_name

    base_err_idx = len(errors)
    tree_cacheable = tree_key is not None
    recorded_peer_checks: list[tuple[str, bool, str]] = []

    if vfs.manifest_line_counts is not None:
        if vfs.manifest_desc_err is not None:
            errors.append(f"{label}: {vfs.manifest_desc_err}")
    else:
        _validate_single_line_description_text(vfs.manifest_text, errors, label)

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

    manifest_digest_key: tuple[int, bool, bytes] | None = None
    if is_doc_skill or not can_use_vfs_caches:
        m_txt = vfs.manifest_text
        manifest_digest_key = (
            (len(m_txt), len(vfs.manifest_bytes) == len(m_txt), vfs.manifest_sha16)
            if len(m_txt) <= _MAX_CACHED_MARKDOWN_CHARS
            else None
        )
        if is_doc_skill:
            validate_doctor_guidance(
                name, m_txt, errors, label, _digest_key=manifest_digest_key
            )

    linked_ref_paths: set[Path] = set()
    linked_ref_rels: set[str] = set()
    outside_md_links: set[str] = set()
    existing_rel_paths = vfs.existing_rel_paths
    symlink_rel_paths = vfs.symlink_rel_paths
    symlink_rel_paths_cf = vfs.symlink_rel_paths_cf
    symlink_top_segs_cf = vfs.symlink_top_segs_cf
    symlink_resolved = vfs.symlink_resolved
    resolved_memo: dict[tuple[str, str], tuple[Path, bool]] = {}

    for rel_posix, is_sym, is_f in vfs.entries:
        path_label = (
            f"{skill_rel_prefix}/{rel_posix}" if skill_rel_prefix else rel_posix
        )
        if is_sym and not all_symlinks_internal:
            tree_cacheable = False
            sym_info = symlink_resolved.get(rel_posix)
            if sym_info is not None:
                sym_ok = sym_info[1]
            else:
                sym_ok = _safe_resolve(skill_dir / rel_posix).is_relative_to(
                    _get_skill_root()
                )
            if not sym_ok:
                errors.append(
                    f"{path_label}: symlink escapes its published skill directory"
                )
        if not is_f:
            continue
        lower_name = rel_posix.lower()
        is_markdown = lower_name.endswith(".md") or lower_name.endswith(".markdown")
        is_manifest = rel_posix == "SKILL.md"
        data = vfs.manifest_bytes if is_manifest else vfs.file_bytes[rel_posix]
        file_sha16 = (
            vfs.manifest_sha16 if is_manifest else vfs.get_file_sha16(rel_posix)
        )

        if can_use_vfs_caches:
            err_suffixes, links_tup = _scan_vfs_file_cached(
                data,
                is_markdown=is_markdown,
                check_cli_040=not is_plugin_only,
                predecoded=vfs._manifest_text if is_manifest else None,
                pre_sha16=file_sha16,
            )
            for suf in err_suffixes:
                errors.append(f"{path_label}: {suf}")
            if not is_markdown or not links_tup:
                continue
            links: list[str] | tuple[str, ...] = links_tup
        else:
            had_invalid_utf8_fb = False
            if is_manifest:
                decoded = vfs.manifest_text
            elif is_markdown or data.isascii():
                decoded = data.decode("utf-8")
            else:
                try:
                    decoded = data.decode("utf-8")
                except UnicodeDecodeError:
                    had_invalid_utf8_fb = True
                    decoded = data.decode("utf-8", errors="ignore")
            if (
                AWS_ACCESS_KEY is not _DEFAULT_AWS_KEY_RE
                or had_invalid_utf8_fb
                or _aws_bytes_may_have_default_key(data)
            ) and AWS_ACCESS_KEY.search(decoded):
                errors.append(f"{path_label}: looks like a live AWS access key")
            if "--api-key" in decoded:
                errors.append(
                    f"{path_label}: skill commands must not put project credentials in arguments"
                )
            file_digest_key: tuple[int, bool, bytes] | None = (
                manifest_digest_key
                if is_manifest
                else (
                    (len(decoded), len(data) == len(decoded), file_sha16)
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

        rel_dir = posixpath.dirname(rel_posix)
        is_dot_md = rel_posix.endswith(".md")
        file_path: Path | None = None
        resolved_md_parent: Path | None = None
        rel_dir_no_sym = no_internal_symlinks or (
            all_symlinks_internal
            and (
                not rel_dir
                or _lexical_intra_skill_norm(
                    "",
                    rel_dir,
                    symlink_rel_paths,
                    symlink_rel_paths_cf,
                    symlink_top_segs_cf,
                )
                is not None
            )
        )

        for target in links:
            clean_target = _clean_local_link_path(target)
            if clean_target is None:
                continue

            rel_norm = _lexical_intra_skill_norm(
                rel_dir,
                clean_target,
                symlink_rel_paths,
                symlink_rel_paths_cf,
                symlink_top_segs_cf,
            )
            if rel_norm is not None:
                if rel_norm in existing_rel_paths:
                    if is_manifest and rel_norm.startswith("references/"):
                        if all_symlinks_internal:
                            linked_ref_rels.add(rel_norm)
                        else:
                            linked_ref_paths.add(_get_skill_root() / rel_norm)
                    continue
                tree_cacheable = False
                s_root = _get_skill_root()
                resolved_intra = s_root if rel_norm == "." else s_root / rel_norm
                if not resolved_intra.exists():
                    errors.append(
                        f"{path_label}: local link {target!r} does not exist"
                    )
                elif is_manifest and rel_norm.startswith("references/"):
                    if all_symlinks_internal:
                        linked_ref_rels.add(rel_norm)
                    else:
                        linked_ref_paths.add(resolved_intra)
                continue

            if (
                rel_dir_no_sym
                and is_plugin_only
                and use_ctx_entry
                and ctx is not None
                and not _is_abs_link_target(clean_target)
            ):
                s_root = _get_skill_root()
                peer_hit = _try_resolve_plugin_peer_link(ctx, rel_dir, clean_target)
                if peer_hit is not None:
                    peer_root, peer_rel_root, peer_rel, peer_exists = peer_hit
                    if is_dot_md and peer_root != s_root:
                        p_out = (
                            f"{peer_rel_root}/{peer_rel}"
                            if peer_rel
                            else peer_rel_root
                        )
                        outside_md_links.add(
                            p_out.replace("/", os.sep) if os.sep != "/" else p_out
                        )
                    if not peer_exists:
                        tree_cacheable = False
                        errors.append(
                            f"{path_label}: local link {target!r} does not exist"
                        )
                    else:
                        if (
                            is_manifest
                            and peer_root == s_root
                            and peer_rel.startswith("references/")
                        ):
                            tree_cacheable = False
                            linked_ref_rels.add(peer_rel)
                        else:
                            recorded_peer_checks.append(
                                (rel_dir, is_dot_md, clean_target)
                            )
                    continue

            if (
                all_symlinks_internal
                and rel_dir_no_sym
                and ".." not in clean_target
                and not _is_abs_link_target(clean_target)
            ):
                cand_rel = posixpath.normpath(
                    f"{rel_dir}/{clean_target}" if rel_dir else clean_target
                )
                cand_parent = posixpath.dirname(cand_rel)
                if cand_rel in symlink_resolved and (
                    not cand_parent
                    or _lexical_intra_skill_norm(
                        "",
                        cand_parent,
                        symlink_rel_paths,
                        symlink_rel_paths_cf,
                        symlink_top_segs_cf,
                    )
                    is not None
                ):
                    sym_res, _, sym_exists = symlink_resolved[cand_rel]
                    if not sym_exists:
                        errors.append(
                            f"{path_label}: local link {target!r} does not exist"
                        )
                    elif is_manifest:
                        linked_ref_paths.add(sym_res)
                    continue

            tree_cacheable = False
            s_root = _get_skill_root()
            if file_path is None:
                file_path = skill_dir / rel_posix
            if resolved_md_parent is None and rel_dir_no_sym:
                resolved_md_parent = s_root / rel_dir if rel_dir else s_root
            memo_key = (rel_dir, clean_target)
            cached_res = resolved_memo.get(memo_key)
            if cached_res is not None:
                resolved, res_exists = cached_res
            else:
                resolved = _safe_resolve(file_path.parent / clean_target)
                res_exists = resolved.exists()
                resolved_memo[memo_key] = (resolved, res_exists)
            if ctx is not None and is_dot_md and not resolved.is_relative_to(s_root):
                outside_md_links.add(os.path.relpath(resolved, ctx.repo_root))

            if is_plugin_only:
                if skills_root is None and ctx is None and os.path.exists(SKILLS_DIR):
                    skills_root = _safe_resolve(SKILLS_DIR)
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
                elif not res_exists:
                    errors.append(
                        f"{path_label}: local link {target!r} does not exist"
                    )
                elif is_manifest:
                    linked_ref_paths.add(resolved)
            elif not resolved.is_relative_to(s_root):
                errors.append(
                    f"{path_label}: local link {target!r} escapes its published skill directory"
                )
            elif not res_exists:
                errors.append(
                    f"{path_label}: local link {target!r} does not exist"
                )
            elif is_manifest:
                linked_ref_paths.add(resolved)

    if ctx is not None:
        s_r_obj = _get_skill_root()
        ctx.outside_md_links_by_root[s_r_obj] = outside_md_links
        ctx.outside_md_links_by_root_str[os.fspath(s_r_obj)] = outside_md_links

    if can_use_vfs_caches and vfs.manifest_line_counts is not None:
        validate_skill_size_budgets(
            name,
            skill_dir,
            vfs._manifest_text,
            linked_ref_paths,
            errors,
            label,
            is_plugin_only=is_plugin_only,
            _vfs=vfs,
            _manifest_bytes_len=len(vfs.manifest_bytes),
            _shared_md_names=effective_shared_md_names,
            _linked_ref_rels=linked_ref_rels,
            _line_counts=vfs.manifest_line_counts,
        )
    else:
        validate_skill_size_budgets(
            name,
            skill_dir,
            vfs.manifest_text,
            linked_ref_paths,
            errors,
            label,
            is_plugin_only=is_plugin_only,
            _vfs=vfs,
            _manifest_bytes_len=len(vfs.manifest_bytes),
            _shared_md_names=ctx.shared_md_names if ctx is not None else None,
            _linked_ref_rels=linked_ref_rels,
        )

    if tree_cacheable and tree_key is not None:
        prefix_strip = f"{skill_rel_prefix}/" if skill_rel_prefix else ""
        parsed_rel_errs: list[tuple[str, str]] = []
        parse_ok = True
        for emitted in errors[base_err_idx:]:
            if prefix_strip:
                if not emitted.startswith(prefix_strip):
                    parse_ok = False
                    break
                rem_e = emitted[len(prefix_strip) :]
            else:
                rem_e = emitted
            rel_p, sep_c, err_s = rem_e.partition(": ")
            if not sep_c or (rel_p != "SKILL.md" and rel_p not in existing_rel_paths):
                parse_ok = False
                break
            parsed_rel_errs.append((rel_p, err_s))
        if parse_ok:
            with _VFS_CACHE_LOCK:
                _VFS_SKILL_TREE_CACHE[tree_key] = (
                    name,
                    tuple(parsed_rel_errs),
                    tuple(recorded_peer_checks),
                )
                if len(_VFS_SKILL_TREE_CACHE) > _MAX_VFS_SKILL_TREE_CACHE:
                    _VFS_SKILL_TREE_CACHE.popitem(last=False)

    return name


_DEFAULT_VALIDATE_SKILL = validate_skill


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

    marketplace_label = str(marketplace_path.relative_to(ROOT))
    plugins = marketplace.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        errors.append(
            f"{marketplace_label}: plugins must be a non-empty array"
        )
        return

    seen: set[str] = set()
    for entry in plugins:
        if not isinstance(entry, dict):
            errors.append(
                f"{marketplace_label}: plugin entry must be an object"
            )
            continue
        raw_name = entry.get("name", "")
        name = raw_name if type(raw_name) is str else str(raw_name)
        if name in seen:
            errors.append(
                f"{marketplace_label}: duplicate plugin {name!r}"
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
                f"{marketplace_label}: plugin {name!r} has no skill directory"
            )
        raw_ver = entry.get("version", "")
        entry_ver = raw_ver if type(raw_ver) is str else str(raw_ver)
        if entry_ver != expected_version:
            errors.append(
                f"{marketplace_label}: plugin {name!r} version must equal {expected_version}"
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


_DEFAULT_VALIDATE_DOCTOR_RESULT_SEMANTICS = validate_doctor_result_semantics


# Draft 2020-12 meta-schema walks and self-contained schema/fixture validations depend
# solely on raw JSON bytes. Bounded LRU digest sets avoid repeating identical checks
# in-process while capping memory and never caching failures.
_MAX_PASSED_SCHEMA_DIGESTS = 64
_MAX_PASSED_SCHEMA_FIXTURE_DIGESTS = 16384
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
_META_BAILOUT_KEYS = frozenset(("$vocabulary",))
_OFFICIAL_202012_META_PROPS = frozenset(
    "$id $schema $ref $anchor $dynamicRef $dynamicAnchor $vocabulary $comment $defs "
    "prefixItems items contains additionalProperties properties patternProperties "
    "dependentSchemas propertyNames if then else allOf anyOf oneOf not "
    "unevaluatedItems unevaluatedProperties "
    "type const enum multipleOf maximum exclusiveMaximum minimum exclusiveMinimum "
    "maxLength minLength pattern maxItems minItems uniqueItems maxContains minContains "
    "maxProperties minProperties required dependentRequired "
    "title description default deprecated readOnly writeOnly examples "
    "format contentEncoding contentMediaType contentSchema "
    "definitions dependencies $recursiveAnchor $recursiveRef".split()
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
    "$schema $id $defs definitions $anchor $dynamicAnchor $dynamicRef "
    "$comment title description default deprecated readOnly writeOnly "
    "examples format contentEncoding contentMediaType contentSchema then else minContains "
    "maxContains $ref type const enum minimum maximum exclusiveMinimum exclusiveMaximum "
    "multipleOf minLength maxLength pattern minItems maxItems uniqueItems prefixItems items "
    "contains minProperties maxProperties required dependentRequired dependentSchemas "
    "propertyNames properties patternProperties additionalProperties "
    "unevaluatedItems unevaluatedProperties allOf anyOf oneOf not if".split()
)


_LAZY_MODULE_ATTRS: frozenset[str] = frozenset(("Draft202012Validator", "unquote"))
_DELETED_LAZY_ATTRS: set[str] = set()
_ANNOTATION_ONLY_KEYS: frozenset[str] = frozenset(
    "$comment title description default deprecated readOnly writeOnly examples "
    "format contentEncoding contentMediaType contentSchema".split()
)
_FAST_INT_FLOAT_TYPES: frozenset[type] = frozenset((int, float))
_FAST_STR_TYPES: frozenset[type] = frozenset((str,))
_FAST_BOOL_TYPES: frozenset[type] = frozenset((bool,))
_SCALAR_JSON_TYPES_SET: frozenset[type] = frozenset(_SCALAR_JSON_TYPES)


def _get_draft202012_validator():
    global _LAZY_DRAFT202012_VALIDATOR
    if "Draft202012Validator" in _CORE_MODULE.__dict__:
        return _CORE_MODULE.__dict__["Draft202012Validator"]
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
    if name in _DELETED_LAZY_ATTRS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if name == "Draft202012Validator":
        return _get_draft202012_validator()
    if name == "unquote":
        from urllib.parse import unquote as _uq

        return _uq
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_LRU_HELPER_LOCK = threading.RLock()


def _lru_contains(cache: OrderedDict, key: object) -> bool:
    with _LRU_HELPER_LOCK:
        if key not in cache:
            return False
        cache.move_to_end(key)
        return True


def _lru_record(cache: OrderedDict, key: object, maxsize: int) -> None:
    with _LRU_HELPER_LOCK:
        cache[key] = None
        cache.move_to_end(key)
        while len(cache) > maxsize:
            cache.popitem(last=False)


def _lru_get(cache: OrderedDict, key: object, default: object = _UNCOMPILED) -> object:
    with _LRU_HELPER_LOCK:
        if key not in cache:
            return default
        cache.move_to_end(key)
        return cache[key]


def _lru_put(cache: OrderedDict, key: object, value: object, maxsize: int) -> None:
    with _LRU_HELPER_LOCK:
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


def _fast_is_valid_draft202012_schema(
    schema: object,
    _depth: int = 0,
    _is_root: bool = True,
    _verified: set[int] | None = None,
) -> bool:
    """Return True only when ``schema`` is provably valid under Draft 2020-12."""
    if _depth > 128:
        return False
    if isinstance(schema, bool):
        return True
    if not isinstance(schema, dict):
        return False
    sid = id(schema)
    if _is_root:
        if "$vocabulary" in schema:
            return False
        sc = schema.get("$schema")
        if sc is not None and sc not in (
            "https://json-schema.org/draft/2020-12/schema",
            "https://json-schema.org/draft/2020-12/schema#",
        ):
            return False
        _verified = set()
    elif _verified is not None and sid in _verified:
        return True
    nd = _depth + 1
    for k, v in schema.items():
        if not isinstance(k, str):
            return False
        if k == "$vocabulary":
            if not isinstance(v, dict) or not all(
                isinstance(vk, str)
                and "://" in vk
                and not any(c.isspace() for c in vk)
                and isinstance(vv, bool)
                for vk, vv in v.items()
            ):
                return False
            continue
        if k not in _OFFICIAL_202012_META_PROPS:
            continue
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
            ok = _fast_is_valid_draft202012_schema(v, nd, False, _verified)
        elif k in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            ok = (
                isinstance(v, list)
                and bool(v)
                and all(
                    _fast_is_valid_draft202012_schema(el, nd, False, _verified)
                    for el in v
                )
            )
        elif k in ("properties", "$defs", "definitions", "dependentSchemas"):
            ok = isinstance(v, dict) and all(
                isinstance(pk, str)
                and _fast_is_valid_draft202012_schema(pv, nd, False, _verified)
                for pk, pv in v.items()
            )
        elif k == "patternProperties":
            ok = isinstance(v, dict) and all(
                isinstance(pk, str)
                and _compile_cached_regex(pk) is not None
                and _fast_is_valid_draft202012_schema(pv, nd, False, _verified)
                for pk, pv in v.items()
            )
        elif k == "dependencies":
            ok = isinstance(v, dict) and all(
                isinstance(dk, str)
                and (
                    _is_unique_str_array(dv)
                    or _fast_is_valid_draft202012_schema(dv, nd, False, _verified)
                )
                for dk, dv in v.items()
            )
        elif k == "$id":
            ok = (
                isinstance(v, str)
                and not any(ch.isspace() for ch in v)
                and _META_ID_RE.search(v) is not None
            )
        elif k == "$schema":
            ok = isinstance(v, str) and "://" in v and not any(ch.isspace() for ch in v)
        elif k in ("$ref", "$dynamicRef", "$recursiveRef"):
            ok = isinstance(v, str) and not any(ch.isspace() for ch in v)
        elif k in ("$anchor", "$dynamicAnchor", "$recursiveAnchor"):
            ok = isinstance(v, str) and _META_ANCHOR_RE.search(v) is not None
        else:
            ok = False
        if not ok:
            return False
    if _verified is not None and _depth <= 64:
        _verified.add(sid)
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
    if k in ("$ref", "$dynamicRef", "$recursiveRef"):
        return isinstance(v, str) and not any(ch.isspace() for ch in v)
    if k in ("$anchor", "$dynamicAnchor", "$recursiveAnchor"):
        return isinstance(v, str) and _META_ANCHOR_RE.search(v) is not None
    return None


def _prune_inner(node: object, depth: int = 0) -> tuple[bool, bool, object]:
    """Bottom-up O(N) Draft 2020-12 meta-schema validator returning (ok, has_bailout, pruned)."""
    if depth > 128:
        return (False, True, node)
    if isinstance(node, bool):
        return (True, False, node)
    if not isinstance(node, dict):
        return (False, False, node)
    if depth == 0 and (
        "$vocabulary" in node
        or node.get("$schema")
        not in (
            None,
            "https://json-schema.org/draft/2020-12/schema",
            "https://json-schema.org/draft/2020-12/schema#",
        )
    ):
        return (False, True, node)
    nd = depth + 1
    out: dict[object, object] = {}
    all_ok = True
    has_bailout = False
    for k, v in node.items():
        if not isinstance(k, str):
            all_ok = False
            has_bailout = True
            out[k] = v
            continue
        if k == "$vocabulary":
            ok_voc = isinstance(v, dict) and all(
                isinstance(vk, str)
                and "://" in vk
                and not any(c.isspace() for c in vk)
                and isinstance(vv, bool)
                for vk, vv in v.items()
            )
            if not ok_voc:
                all_ok = False
                if isinstance(v, dict) and all(
                    isinstance(vk, str) and isinstance(vv, bool)
                    for vk, vv in v.items()
                ):
                    has_bailout = True
                out[k] = v
            continue
        if k not in _OFFICIAL_202012_META_PROPS:
            continue
        if k in ("$anchor", "$dynamicAnchor", "$recursiveAnchor"):
            if not (isinstance(v, str) and _META_ANCHOR_RE.search(v) is not None):
                all_ok = False
                out[k] = v
            continue
        if k in ("$ref", "$dynamicRef", "$recursiveRef"):
            if not isinstance(v, str):
                all_ok = False
                out[k] = v
            elif any(ch.isspace() for ch in v):
                all_ok = False
                has_bailout = True
                out[k] = v
            continue
        if k == "pattern":
            if not (isinstance(v, str) and _compile_cached_regex(v) is not None):
                all_ok = False
                out[k] = v
            continue
        leaf_ok = _is_valid_schema_keyword_leaf(k, v)
        if leaf_ok is not None:
            if not leaf_ok:
                all_ok = False
                if (k in ("$id", "$schema") and isinstance(v, str)) or (
                    k in (*_META_NUM_KEYS, "multipleOf")
                    and isinstance(v, float)
                    and not math.isfinite(v)
                ):
                    has_bailout = True
                out[k] = v
            continue
        if k == "dependencies":
            if not isinstance(v, dict):
                all_ok = False
                out[k] = v
            else:
                bad_deps: dict[object, object] = {}
                non_str_deps = [dk for dk in v if not isinstance(dk, str)]
                for dk, dv in v.items():
                    if isinstance(dk, str) and not (
                        _is_unique_str_array(dv)
                        or _fast_is_valid_draft202012_schema(dv, nd, False)
                    ):
                        bad_deps[dk] = dv
                if bad_deps:
                    all_ok = False
                    if len(bad_deps) == 1:
                        out[k] = bad_deps
                    else:
                        first_dk = next(
                            dk for dk in set(mk for mk in v) if dk in bad_deps
                        )
                        out[k] = {first_dk: bad_deps[first_dk]}
                elif non_str_deps:
                    all_ok = False
                    has_bailout = True
                    out[k] = {dk: [] for dk in non_str_deps}
            continue
        if k == "dependentRequired":
            if not isinstance(v, dict):
                all_ok = False
                out[k] = v
            else:
                bad_dep_vals = {
                    dk: dv
                    for dk, dv in v.items()
                    if not _is_unique_str_array(dv)
                }
                non_str_dks = [dk for dk in v if not isinstance(dk, str)]
                if bad_dep_vals:
                    all_ok = False
                    if len(bad_dep_vals) == 1:
                        out[k] = bad_dep_vals
                    else:
                        first_dk = next(
                            dk for dk in set(mk for mk in v) if dk in bad_dep_vals
                        )
                        out[k] = {first_dk: bad_dep_vals[first_dk]}
                elif non_str_dks:
                    all_ok = False
                    has_bailout = True
                    out[k] = {dk: [] for dk in non_str_dks}
            continue
        if k in _META_SINGLE_SUBSCHEMA_KEYS:
            sub_ok, sub_bail, sub_pruned = _prune_inner(v, nd)
            if not sub_ok:
                all_ok = False
                if sub_bail:
                    has_bailout = True
                out[k] = sub_pruned
            continue
        if k in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            if not isinstance(v, list) or not v:
                all_ok = False
                out[k] = v
            else:
                el_results = [_prune_inner(el, nd) for el in v]
                if not all(ok for ok, _, _ in el_results):
                    all_ok = False
                    if any(bail for _, bail, _ in el_results):
                        has_bailout = True
                    out[k] = [
                        True if ok else pruned for ok, _, pruned in el_results
                    ]
            continue
        if k in ("properties", "$defs", "definitions", "dependentSchemas"):
            if not isinstance(v, dict):
                all_ok = False
                out[k] = v
            else:
                bad_map: dict[object, object] = {}
                sub_bail = False
                non_str_pks: list[object] = []
                for pk, pv in v.items():
                    pv_ok, pv_bail, pv_pruned = _prune_inner(pv, nd)
                    if not pv_ok:
                        bad_map[pk] = pv_pruned
                        if pv_bail:
                            sub_bail = True
                    elif not isinstance(pk, str):
                        non_str_pks.append(pk)
                if bad_map:
                    all_ok = False
                    if sub_bail:
                        has_bailout = True
                        out[k] = {
                            pk: (bad_map[pk] if pk in bad_map else True)
                            for pk in v
                        }
                    elif len(bad_map) == 1:
                        out[k] = bad_map
                    else:
                        first_pk = next(
                            pk for pk in set(mk for mk in v) if pk in bad_map
                        )
                        out[k] = {first_pk: bad_map[first_pk]}
                elif non_str_pks:
                    all_ok = False
                    has_bailout = True
                    out[k] = {pk: True for pk in non_str_pks}
            continue
        if k == "patternProperties":
            if not isinstance(v, dict):
                all_ok = False
                out[k] = v
            else:
                bad_pat_vals: dict[object, object] = {}
                bad_pat_keys: list[object] = []
                sub_bail = False
                for pk, pv in v.items():
                    pk_ok = (
                        isinstance(pk, str)
                        and _compile_cached_regex(pk) is not None
                    )
                    pv_ok, pv_bail, pv_pruned = _prune_inner(pv, nd)
                    if not pv_ok:
                        bad_pat_vals[pk] = pv_pruned
                        if pv_bail:
                            sub_bail = True
                    if not pk_ok:
                        bad_pat_keys.append(pk)
                        if not isinstance(pk, str):
                            sub_bail = True
                if bad_pat_vals:
                    all_ok = False
                    if sub_bail:
                        has_bailout = True
                        out[k] = {
                            pk: (
                                bad_pat_vals[pk]
                                if pk in bad_pat_vals
                                else True
                            )
                            for pk in v
                        }
                    elif len(bad_pat_vals) == 1:
                        out[k] = bad_pat_vals
                    else:
                        first_pk = next(
                            pk
                            for pk in set(mk for mk in v)
                            if pk in bad_pat_vals
                        )
                        out[k] = {first_pk: bad_pat_vals[first_pk]}
                elif bad_pat_keys:
                    all_ok = False
                    if sub_bail:
                        has_bailout = True
                        out[k] = {pk: True for pk in v}
                    else:
                        out[k] = {pk: True for pk in bad_pat_keys}
            continue
    return (all_ok, has_bailout, out)


def _prune_bottom_up(node: object, depth: int = 0) -> tuple[bool, object]:
    """Single-pass bottom-up O(N) Draft 2020-12 meta-schema validator and sibling pruner."""
    all_ok, _, pruned = _prune_inner(node, depth)
    return (all_ok, pruned)


def _collect_valid_draft202012_node_ids(
    node: object, valid_ids: set[int], _depth: int = 0
) -> bool:
    """Single-pass bottom-up O(N) meta-validator recording every valid dict subschema id."""
    if _depth > 128:
        return False
    if isinstance(node, bool):
        return True
    if not isinstance(node, dict):
        return False
    nd = _depth + 1
    all_ok = True
    for k, v in node.items():
        if not isinstance(k, str):
            all_ok = False
            continue
        if k == "$vocabulary":
            if not isinstance(v, dict) or not all(
                isinstance(vk, str)
                and "://" in vk
                and not any(c.isspace() for c in vk)
                and isinstance(vv, bool)
                for vk, vv in v.items()
            ):
                all_ok = False
            continue
        if k not in _OFFICIAL_202012_META_PROPS:
            continue
        leaf_ok = _is_valid_schema_keyword_leaf(k, v)
        if leaf_ok is not None:
            if not leaf_ok:
                all_ok = False
            continue
        if k == "dependencies":
            if not isinstance(v, dict):
                all_ok = False
            else:
                for dk, dv in v.items():
                    if isinstance(dv, dict):
                        dv_ok = _collect_valid_draft202012_node_ids(
                            dv, valid_ids, nd
                        )
                    else:
                        dv_ok = isinstance(dv, bool) or _is_unique_str_array(dv)
                    if not (isinstance(dk, str) and dv_ok):
                        all_ok = False
            continue
        if k == "dependentRequired":
            if not isinstance(v, dict) or not all(
                isinstance(dk, str) and _is_unique_str_array(dv)
                for dk, dv in v.items()
            ):
                all_ok = False
            continue
        if k in _META_SINGLE_SUBSCHEMA_KEYS:
            if not _collect_valid_draft202012_node_ids(v, valid_ids, nd):
                all_ok = False
            continue
        if k in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            if not isinstance(v, list) or not v:
                all_ok = False
            else:
                for el in v:
                    if not _collect_valid_draft202012_node_ids(el, valid_ids, nd):
                        all_ok = False
            continue
        if k in ("properties", "$defs", "definitions", "dependentSchemas"):
            if not isinstance(v, dict):
                all_ok = False
            else:
                for pk, pv in v.items():
                    pv_ok = _collect_valid_draft202012_node_ids(pv, valid_ids, nd)
                    if not (isinstance(pk, str) and pv_ok):
                        all_ok = False
            continue
        if k == "patternProperties":
            if not isinstance(v, dict):
                all_ok = False
            else:
                for pk, pv in v.items():
                    pk_ok = (
                        isinstance(pk, str)
                        and _compile_cached_regex(pk) is not None
                    )
                    pv_ok = _collect_valid_draft202012_node_ids(pv, valid_ids, nd)
                    if not (pk_ok and pv_ok):
                        all_ok = False
            continue
    if all_ok:
        valid_ids.add(id(node))
    return all_ok


def _prune_valid_subschemas(schema: dict, _depth: int = 0) -> dict:
    """Prune provably valid sibling Draft 2020-12 keywords/subschemas while preserving SchemaError parity."""
    _, has_bailout, pruned = _prune_inner(schema, _depth)
    if has_bailout:
        return schema
    return pruned  # type: ignore[return-value]


_CACHED_META_VALIDATOR_TRIPLE: tuple[object, object, object] | None = None


def _run_stock_check_schema(validator_cls, target: object) -> None:
    global _CACHED_META_VALIDATOR_TRIPLE
    chk_fn = getattr(getattr(validator_cls, "check_schema", None), "__func__", None)
    if chk_fn is not None and hasattr(validator_cls, "META_SCHEMA"):
        triple = _CACHED_META_VALIDATOR_TRIPLE
        if triple is None or triple[0] is not validator_cls or triple[1] is not chk_fn:
            from jsonschema.validators import validator_for

            v_cls = validator_for(validator_cls.META_SCHEMA, default=validator_cls)
            meta_v = v_cls(
                schema=validator_cls.META_SCHEMA,
                format_checker=v_cls.FORMAT_CHECKER,
            )
            triple = (validator_cls, chk_fn, meta_v)
            _CACHED_META_VALIDATOR_TRIPLE = triple
        from jsonschema.exceptions import SchemaError

        for error in triple[2].iter_errors(target):  # type: ignore[attr-defined]
            raise SchemaError.create_from(error)
        return
    validator_cls.check_schema(target)


def _fast_check_schema(schema: object) -> None:
    if not _fast_is_valid_draft202012_schema(schema):
        target = (
            _prune_valid_subschemas(schema) if isinstance(schema, dict) else schema
        )
        validator_cls = _get_draft202012_validator()
        _run_stock_check_schema(validator_cls, target)
        if target is not schema:
            _run_stock_check_schema(validator_cls, schema)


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
        if not x or set(map(type, x)) <= _SCALAR_JSON_TYPES_SET:
            return True
        for el in x:
            if type(el) not in _SCALAR_JSON_TYPES and not _fast_json_value(el):
                return False
        return True
    if isinstance(x, (str, bool)) or _is_json_num(x):
        return True
    if isinstance(x, dict):
        for v in x.values():
            if not _fast_json_value(v):
                return False
        return True
    if isinstance(x, list):
        for el in x:
            if not _fast_json_value(el):
                return False
        return True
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


from decimal import Decimal, InvalidOperation


def _json_equal(one: object, two: object) -> bool:
    if one is two:
        return True
    t1, t2 = type(one), type(two)
    if t1 is bool or t2 is bool:
        return t1 is t2 and one == two
    if t1 is str or t2 is str:
        return isinstance(one, str) and isinstance(two, str) and one == two
    if isinstance(one, (list, tuple)) and isinstance(two, (list, tuple)):
        return len(one) == len(two) and all(_json_equal(a, b) for a, b in zip(one, two))
    if (t1 is dict or t1 is OrderedDict) and (t2 is dict or t2 is OrderedDict):
        return (
            len(one) == len(two)  # type: ignore[arg-type]
            and one.keys() == two.keys()  # type: ignore[union-attr]
            and all(_json_equal(one[k], two[k]) for k in one)  # type: ignore[index,union-attr]
        )
    if isinstance(one, dict) and isinstance(two, dict):
        return len(one) == len(two) and all(
            k in two and _json_equal(v, two[k]) for k, v in one.items()
        )
    return not (isinstance(one, bool) or isinstance(two, bool)) and one == two


_UNBOOL_TRUE = object()
_UNBOOL_FALSE = object()
_FAST_DICT_TYPES: frozenset[type] = frozenset((dict, OrderedDict))
_SCALAR_JSON_TYPES_SET: frozenset[type] = frozenset(_SCALAR_JSON_TYPES)
_EXTENDED_UNIQ_TYPES_SET: frozenset[type] = frozenset(
    (dict, OrderedDict, list, tuple, str, int, float, Decimal, bool, type(None))
)


def _lazy_stock_uniq(seq: list) -> bool:
    from jsonschema._utils import uniq as _stock_uniq

    return _stock_uniq(seq)


def _uniq_key(val: object) -> object:
    try:
        return _strict_uniq_key(val)
    except _UniqBailout as exc:
        raise TypeError from exc


def _json_uniq(seq: list) -> bool:
    return _fast_uniq_parity(seq, _lazy_stock_uniq)


def _is_int_or_null(x: object) -> bool:
    if x is None or type(x) is int:
        return True
    return _is_json_int(x)


def _is_num_or_null(x: object) -> bool:
    tx = type(x)
    if x is None or tx is int or tx is float:
        return True
    return _is_json_num(x)


_FAST_INT_TYPES: frozenset[type] = frozenset((int,))
_FAST_NULL_TYPES: frozenset[type] = frozenset((type(None),))
_CONCRETE_JSON_TYPES_SET: frozenset[type] = frozenset(_CONCRETE_JSON_TYPES)
_DEFINITE_NON_NUM_EXACT: frozenset[type] = frozenset(
    {bool, str, list, dict, type(None), bytes, tuple, set, frozenset}
)
_DEFINITE_NON_STR_EXACT: frozenset[type] = frozenset(
    {int, float, bool, list, dict, type(None), bytes, tuple, set, frozenset}
)
_SCALAR_ITEM_ALLOWED_TYPES: dict[str, frozenset[type]] = {
    "number": _FAST_INT_FLOAT_TYPES,
    "integer": _FAST_INT_TYPES,
    "string": _FAST_STR_TYPES,
    "boolean": _FAST_BOOL_TYPES,
    "null": _FAST_NULL_TYPES,
}
_LOCALIZER_SUBRESOURCE_KEYS: frozenset[str] = frozenset(
    ("$id", "$schema", "$recursiveAnchor", "$vocabulary")
)
_LOCALIZER_DIRECT_FALLBACK_KEYS: frozenset[str] = frozenset(
    (
        "type",
        "const",
        "enum",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
        "required",
        "format",
    )
)
_FAILED_DEF_SLOT: list[object] = [None]


class _UniqBailout(Exception):
    pass


def _strict_uniq_key(val: object) -> object:
    tv = type(val)
    if tv is str:
        return ("s", val)
    if tv is int:
        return ("d", val)
    if tv is float:
        if math.isnan(val):
            raise _UniqBailout
        return ("d", val)
    if tv is bool:
        return ("b", val)
    if val is None:
        return ("n",)
    if tv is Decimal:
        if val.is_nan():
            raise _UniqBailout
        return ("d", val)
    if tv is list or tv is tuple:
        return ("a", tuple(_strict_uniq_key(el) for el in val))
    if tv is dict or tv is OrderedDict:
        for k in val:
            if type(k) is not str:
                raise _UniqBailout
        return ("o", tuple((k, _strict_uniq_key(val[k])) for k in sorted(val)))
    raise _UniqBailout


def _uniq_key_qnan(
    val: object,
    allow_dec_qnan: bool,
    live_nans: list[object],
    hit_qnan: list[bool],
) -> object:
    tv = type(val)
    if tv is str:
        return ("s", val)
    if tv is int:
        return ("d", val)
    if tv is float:
        if math.isnan(val):
            hit_qnan[0] = True
            live_nans.append(val)
            return ("q", id(val))
        return ("d", val)
    if tv is bool:
        return ("b", val)
    if val is None:
        return ("n",)
    if tv is Decimal:
        if val.is_nan():
            if not allow_dec_qnan or val.is_snan():
                raise _UniqBailout
            hit_qnan[0] = True
            live_nans.append(val)
            return ("q", id(val))
        return ("d", val)
    if tv is list or tv is tuple:
        return (
            "a",
            tuple(
                _uniq_key_qnan(el, allow_dec_qnan, live_nans, hit_qnan)
                for el in val
            ),
        )
    if tv is dict or tv is OrderedDict:
        for k in val:
            if type(k) is not str:
                raise _UniqBailout
        return (
            "o",
            tuple(
                (
                    k,
                    _uniq_key_qnan(
                        val[k], allow_dec_qnan, live_nans, hit_qnan
                    ),
                )
                for k in sorted(val)
            ),
        )
    raise _UniqBailout


def _fast_uniq_parity(seq: list, fallback_uniq) -> bool:
    n = len(seq)
    if n <= 1:
        return True
    tset = set(map(type, seq))
    if (
        tset <= _FAST_STR_TYPES
        or tset <= _FAST_INT_TYPES
        or tset <= _FAST_BOOL_TYPES
        or tset <= _FAST_NULL_TYPES
    ):
        return len(set(seq)) == n
    if tset <= _FAST_INT_FLOAT_TYPES:
        try:
            if not math.isnan(sum(seq)):
                return len(set(seq)) == n
        except OverflowError:
            pass
    if not (tset <= _EXTENDED_UNIQ_TYPES_SET):
        return fallback_uniq(seq)
    dict_mode = tset <= _FAST_DICT_TYPES
    pure_scalar_mode = tset <= _SCALAR_JSON_TYPES_SET
    try:
        seen: set[object] = set()
        for idx, item in enumerate(seq):
            key = _strict_uniq_key(item)
            if key in seen:
                if not dict_mode and not pure_scalar_mode:
                    for rem in seq[idx + 1 :]:
                        _strict_uniq_key(rem)
                return False
            seen.add(key)
        return True
    except _UniqBailout:
        pass

    live_nans: list[object] = []
    hit_qnan = [False]
    try:
        seen_q: set[object] = set()
        if dict_mode:
            for item in seq:
                key = _uniq_key_qnan(item, True, live_nans, hit_qnan)
                if key in seen_q:
                    return False
                seen_q.add(key)
            return True
        nan_elems = 0
        dup_found = False
        for item in seq:
            hit_qnan[0] = False
            key = _uniq_key_qnan(item, False, live_nans, hit_qnan)
            if hit_qnan[0]:
                nan_elems += 1
                if nan_elems >= 2 or dup_found:
                    return fallback_uniq(seq)
            if key in seen_q:
                if nan_elems >= 1:
                    return fallback_uniq(seq)
                dup_found = True
            else:
                seen_q.add(key)
        return not dup_found
    except _UniqBailout:
        return fallback_uniq(seq)


class _LocalizerCacheTLS(threading.local):
    """Per-thread container evaluation cache cleared before every yield and on exit."""

    __slots__ = ("active", "cache", "fail_idx", "current_cache", "current_fail_idx")

    def __init__(self) -> None:
        self.active: bool = False
        self.cache: dict[tuple[int, int], tuple[object, bool]] = {}
        self.fail_idx: dict[tuple[int, int], tuple[object, int]] = {}
        self.current_cache: dict[tuple[int, int], tuple[object, bool]] | None = None
        self.current_fail_idx: dict[tuple[int, int], tuple[object, int]] | None = None


def _check_num_array(x: object) -> bool:
    if not isinstance(x, list):
        return False
    if not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_INT_FLOAT_TYPES:
        return True
    if tset & _DEFINITE_NON_NUM_EXACT:
        return False
    for el in x:
        if not _is_json_num(el):
            return False
    return True


def _check_int_array(x: object) -> bool:
    if not isinstance(x, list):
        return False
    if not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_INT_TYPES:
        return True
    if tset & _DEFINITE_NON_NUM_EXACT:
        return False
    for el in x:
        if not _is_json_int(el):
            return False
    return True


def _check_str_array(x: object) -> bool:
    if not isinstance(x, list):
        return False
    if not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_STR_TYPES:
        return True
    if tset & _DEFINITE_NON_STR_EXACT:
        return False
    for el in x:
        if not isinstance(el, str):
            return False
    return True


def _check_bool_array(x: object) -> bool:
    return isinstance(x, list) and (not x or set(map(type, x)) <= _FAST_BOOL_TYPES)


def _check_num_items_only(x: object) -> bool:
    if not isinstance(x, list) or not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_INT_FLOAT_TYPES:
        return True
    if tset & _DEFINITE_NON_NUM_EXACT:
        return False
    for el in x:
        if not _is_json_num(el):
            return False
    return True


def _check_int_items_only(x: object) -> bool:
    if not isinstance(x, list) or not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_INT_TYPES:
        return True
    if tset & _DEFINITE_NON_NUM_EXACT:
        return False
    for el in x:
        if not _is_json_int(el):
            return False
    return True


def _check_str_items_only(x: object) -> bool:
    if not isinstance(x, list) or not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_STR_TYPES:
        return True
    if tset & _DEFINITE_NON_STR_EXACT:
        return False
    for el in x:
        if not isinstance(el, str):
            return False
    return True


def _check_bool_items_only(x: object) -> bool:
    return (not isinstance(x, list)) or (not x) or (set(map(type, x)) <= _FAST_BOOL_TYPES)


def _pure_simple_type_of_subschema(sub: object) -> str | None:
    if not isinstance(sub, dict) or "type" not in sub:
        return None
    tv = sub["type"]
    if not isinstance(tv, str):
        return None
    for k in sub:
        if k != "type" and k not in _ANNOTATION_ONLY_KEYS and not k.startswith("x-"):
            return None
    return tv


def _slow_multi_type_predicate(ts: list[str]):
    preds = tuple(_check_type_predicate(t) for t in ts)
    if len(preds) == 2:
        p0, p1 = preds
        return lambda x, _p0=p0, _p1=p1: _p0(x) or _p1(x)
    if len(preds) == 3:
        p0, p1, p2 = preds
        return lambda x, _p0=p0, _p1=p1, _p2=p2: _p0(x) or _p1(x) or _p2(x)

    def _multi_type(x: object, _p=preds) -> bool:
        for fn in _p:
            if fn(x):
                return True
        return False

    return _multi_type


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
    tset = frozenset(ts)
    if len(tset) == 2 and "null" in tset:
        if "string" in tset:
            return lambda x: x is None or isinstance(x, str)
        if "integer" in tset:
            return _is_int_or_null
        if "number" in tset:
            return _is_num_or_null
        if "boolean" in tset:
            return lambda x: x is None or isinstance(x, bool)
        if "object" in tset:
            return lambda x: x is None or isinstance(x, dict)
        if "array" in tset:
            return lambda x: x is None or isinstance(x, list)
    slow = _slow_multi_type_predicate(ts)
    exact: set[type] = set()
    if "string" in tset:
        exact.add(str)
    if "boolean" in tset:
        exact.add(bool)
    if "null" in tset:
        exact.add(type(None))
    if "object" in tset:
        exact.add(dict)
    if "array" in tset:
        exact.add(list)
    if "number" in tset:
        exact.add(int)
        exact.add(float)
        ok_num = frozenset(exact)

        def _tset_num(
            x: object,
            _ok: frozenset = ok_num,
            _cjs: frozenset = _CONCRETE_JSON_TYPES_SET,
            _fb=slow,
        ) -> bool:
            tx = type(x)
            if tx in _ok:
                return True
            if tx in _cjs:
                return False
            return _fb(x)

        return _tset_num
    if "integer" in tset:
        exact.add(int)
        ok_int = frozenset(exact)

        def _tset_int(
            x: object,
            _ok: frozenset = ok_int,
            _cjs: frozenset = _CONCRETE_JSON_TYPES_SET,
            _fb=slow,
        ) -> bool:
            tx = type(x)
            if tx in _ok:
                return True
            if tx is float:
                return x.is_integer()
            if tx in _cjs:
                return False
            return _fb(x)

        return _tset_int
    ok_other = frozenset(exact)

    def _tset_other(
        x: object,
        _ok: frozenset = ok_other,
        _cjs: frozenset = _CONCRETE_JSON_TYPES_SET,
        _fb=slow,
    ) -> bool:
        tx = type(x)
        if tx in _ok:
            return True
        if tx in _cjs:
            return False
        return _fb(x)

    return _tset_other


_SCALAR4_EXACT_TYPES: frozenset[type] = frozenset((str, int, float, bool))


def _unconditional_exact_types(sub: object) -> frozenset[type]:
    """Return concrete scalar Python types unconditionally valid under ``sub``."""
    if sub is True:
        return _CONCRETE_JSON_TYPES_SET
    if not isinstance(sub, dict):
        return frozenset()
    vkeys = {
        k
        for k in sub
        if k not in _ANNOTATION_ONLY_KEYS and not k.startswith("x-")
    }
    if not vkeys:
        return _CONCRETE_JSON_TYPES_SET
    if vkeys != {"type"}:
        return frozenset()
    tv = sub["type"]
    tlist = (tv,) if isinstance(tv, str) else tv
    if not isinstance(tlist, (list, tuple)):
        return frozenset()
    out: set[type] = set()
    for t in tlist:
        if t == "string":
            out.add(str)
        elif t == "integer":
            out.add(int)
        elif t == "number":
            out.update((int, float))
        elif t == "boolean":
            out.add(bool)
        elif t == "null":
            out.add(type(None))
    return frozenset(out)


def _build_c_set_prop_names_validator(pn_fn):
    """Lock-free bounded ``x.keys() <= valid_keys`` memoizer for ``propertyNames``."""
    vk_box: list[frozenset[str]] = [frozenset()]

    def _pn_check(x: object, _fn=pn_fn, _box=vk_box) -> bool:
        if type(x) is dict:
            vk = _box[0]
            if x.keys() <= vk:
                return True
            added: list[str] = []
            for k in x:
                if type(k) is str and k in vk:
                    continue
                if not _fn(k):
                    return False
                if type(k) is str and len(k) <= 256:
                    added.append(k)
            if added:
                _box[0] = (
                    frozenset(added)
                    if (len(vk) + len(added) > 4096)
                    else (vk | frozenset(added))
                )
            return True
        if not isinstance(x, dict):
            return True
        vk = _box[0]
        for k in x:
            if type(k) is str and k in vk:
                continue
            if not _fn(k):
                return False
        return True

    return _pn_check


def _scalar_bucket(val: object) -> str | None:
    for py_t, b in (
        (type(None), "null"),
        (bool, "boolean"),
        ((int, float), "number"),
        (str, "string"),
        (list, "array"),
        (dict, "object"),
    ):
        if isinstance(val, py_t):
            return b
    return None


_BUCKET_IN_PROGRESS = object()
_DISC_IN_PROGRESS = object()


def _compile_enum_matcher_info(ev: list) -> tuple[object, bool]:
    """Compile Draft 2020-12 ``enum`` list into a type-partitioned O(1) matcher + pure-JSON flag."""
    if not ev:
        return (_always_false, True)
    tset = set(map(type, ev))
    if tset == {str}:
        ss = frozenset(ev)
        return ((lambda x, _s=ss: isinstance(x, str) and x in _s), True)
    if tset == {str, type(None)}:
        ss_null = frozenset(v for v in ev if v is not None)
        return (
            (lambda x, _s=ss_null: x is None or (isinstance(x, str) and x in _s)),
            True,
        )
    if tset <= _FAST_INT_FLOAT_TYPES:
        ns_pure = frozenset(ev)

        def _num_enum(x: object, _ns: frozenset = ns_pure) -> bool:
            tx = type(x)
            if tx is int or tx is float:
                return x in _ns
            if tx is bool or not _is_json_num(x):
                return False
            try:
                return x in _ns
            except TypeError:
                return any(x == v for v in _ns)

        return (_num_enum, True)

    strs: list[str] = []
    nums: list[object] = []
    has_none = False
    has_true = False
    has_false = False
    struct_keys_list: list[object] = []
    struct_orig_list: list[object] = []
    fallback_list: list[object] = []
    all_json_items = True

    for v in ev:
        tv = type(v)
        if v is None:
            has_none = True
        elif tv is bool:
            if v:
                has_true = True
            else:
                has_false = True
        elif tv is str:
            strs.append(v)
        elif tv is int or tv is float:
            nums.append(v)
        elif tv is dict or tv is list:
            try:
                struct_keys_list.append(_strict_uniq_key(v))
                struct_orig_list.append(v)
            except _UniqBailout:
                all_json_items = False
                fallback_list.append(v)
        elif isinstance(v, str):
            strs.append(v)
        elif _is_json_num(v):
            all_json_items = False
            try:
                hash(v)
            except TypeError:
                vt_bail = tuple(ev)

                def _linear_enum(x: object, _vs=vt_bail) -> bool:
                    for item in _vs:
                        if _json_equal(x, item):
                            return True
                    return False

                return (_linear_enum, False)
            nums.append(v)
        else:
            all_json_items = False
            fallback_list.append(v)

    ss_mix = frozenset(strs)
    ns_mix = frozenset(nums)
    sk_mix = frozenset(struct_keys_list)
    so_mix = tuple(struct_orig_list)
    fb_mix = tuple(fallback_list)

    def _mixed_enum(
        x: object,
        _ss: frozenset = ss_mix,
        _ns: frozenset = ns_mix,
        _hn: bool = has_none,
        _ht: bool = has_true,
        _hf: bool = has_false,
        _sk: frozenset = sk_mix,
        _so: tuple = so_mix,
        _fb: tuple = fb_mix,
    ) -> bool:
        tx = type(x)
        if tx is str:
            return x in _ss
        if tx is int or tx is float:
            return x in _ns
        if x is None:
            return _hn
        if tx is bool:
            return _ht if x else _hf
        if tx is dict or tx is list:
            if _sk:
                try:
                    if _strict_uniq_key(x) in _sk:
                        return True
                except _UniqBailout:
                    for sv in _so:
                        if _json_equal(x, sv):
                            return True
            if _fb:
                for fv in _fb:
                    if _json_equal(x, fv):
                        return True
            return False
        if isinstance(x, str):
            return x in _ss
        if _is_json_num(x):
            if _ns:
                try:
                    if x in _ns:
                        return True
                except TypeError:
                    for nv in _ns:
                        if x == nv:
                            return True
            if _fb:
                for fv in _fb:
                    if _json_equal(x, fv):
                        return True
            return False
        if isinstance(x, (dict, list, tuple)):
            for sv in _so:
                if _json_equal(x, sv):
                    return True
        for fv in _fb:
            if _json_equal(x, fv):
                return True
        return False

    return (_mixed_enum, all_json_items)


def _compile_enum_matcher(ev: list):
    return _compile_enum_matcher_info(ev)[0]


_INVALID_JSON_PTR_TILDE_RE = re.compile(r"~(?![01])")
_PY_TYPE_TO_SCHEMA_BUCKET: dict[type, str] = {
    type(None): "null",
    bool: "boolean",
    int: "number",
    float: "number",
    str: "string",
    list: "array",
    dict: "object",
}


def _unquote_fragment(s: str) -> str:
    if "%" not in s:
        return s
    from urllib.parse import unquote as _uq

    return _uq(s)


def _subtree_has_nested_id(node: object) -> bool:
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if "$id" in cur:
                return True
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(el for el in cur if isinstance(el, (dict, list)))
    return False


def _index_schema_anchors_and_ids(
    root_schema: dict,
) -> tuple[dict[str, dict], bool]:
    """Index official Draft 2020-12 ``$anchor``/``$dynamicAnchor`` targets and detect nested ``$id``."""
    anchors: dict[str, dict] = {}
    dup_names: set[str] = set()
    has_nested_id = False
    stack: list[tuple[dict, bool]] = [(root_schema, True)]
    seen_ids: set[int] = set()
    while stack:
        d, is_root = stack.pop()
        did = id(d)
        if did in seen_ids:
            continue
        seen_ids.add(did)
        if not is_root and "$id" in d:
            has_nested_id = True
            continue
        for ak in ("$anchor", "$dynamicAnchor"):
            av = d.get(ak)
            if isinstance(av, str):
                prev = anchors.get(av)
                if prev is not None and prev is not d:
                    dup_names.add(av)
                else:
                    anchors[av] = d
        for sk in _META_SINGLE_SUBSCHEMA_KEYS:
            sv = d.get(sk)
            if isinstance(sv, dict):
                stack.append((sv, False))
        for lk in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            lv = d.get(lk)
            if isinstance(lv, list):
                for el in lv:
                    if isinstance(el, dict):
                        stack.append((el, False))
        for mk in (
            "properties",
            "$defs",
            "definitions",
            "dependentSchemas",
            "patternProperties",
        ):
            mv = d.get(mk)
            if isinstance(mv, dict):
                for el in mv.values():
                    if isinstance(el, dict):
                        stack.append((el, False))
        for k, kv in d.items():
            if isinstance(k, str) and k.startswith("x-") and isinstance(kv, (dict, list)):
                if _subtree_has_nested_id(kv):
                    has_nested_id = True
    for dn in dup_names:
        anchors.pop(dn, None)
    return anchors, has_nested_id


def _resolve_internal_ref(
    root_schema: dict,
    ref: object,
    anchors: dict[str, dict],
    has_nested_id: bool,
    *,
    is_dynamic: bool = False,
) -> dict | bool | None:
    """Resolve ``#``, ``#anchor``, or ``#/json/pointer`` safely within a single Draft 2020-12 resource."""
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None
    if is_dynamic and has_nested_id:
        return None
    if ref == "#":
        return root_schema
    frag = _unquote_fragment(ref[1:])
    if not frag.startswith("/"):
        if has_nested_id:
            return None
        return anchors.get(frag)
    cur: object = root_schema
    for raw_part in frag[1:].split("/"):
        if "~" in raw_part:
            if _INVALID_JSON_PTR_TILDE_RE.search(raw_part) is not None:
                return None
            part = raw_part.replace("~1", "/").replace("~0", "~")
        else:
            part = raw_part
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list):
            if not (
                part == "0"
                or (part.isascii() and part.isdigit() and part[0] != "0")
            ):
                return None
            p_i = int(part)
            if p_i < 0 or p_i >= len(cur):
                return None
            cur = cur[p_i]
        else:
            return None
        if isinstance(cur, dict) and cur is not root_schema and "$id" in cur:
            return None
    return cur if isinstance(cur, (dict, bool)) else None


def _lookup_ref_for_analysis(
    ref: object,
    root_defs: dict[str, object],
    resolve_ref=None,
) -> object:
    if resolve_ref is not None:
        return resolve_ref(ref)
    if (
        isinstance(ref, str)
        and ref.startswith("#/$defs/")
        and "/" not in ref[8:]
        and "~" not in ref[8:]
        and "%" not in ref[8:]
    ):
        return root_defs.get(ref[8:])
    return None


def _inferred_type_buckets(
    sub: object,
    root_defs: dict[str, object],
    depth: int = 0,
    memo: dict[int, object] | None = None,
    resolve_ref=None,
) -> set[str] | frozenset[str] | None:
    if depth > 64 or not isinstance(sub, dict):
        return None
    sid = id(sub)
    if memo is not None:
        cached = memo.get(sid, _UNCOMPILED)
        if cached is _BUCKET_IN_PROGRESS:
            return None
        if cached is not _UNCOMPILED:
            return cached  # type: ignore[return-value]
        memo[sid] = _BUCKET_IN_PROGRESS
    res: frozenset[str] | None = None
    if "type" in sub:
        tv = sub["type"]
        raw = (tv,) if isinstance(tv, str) else tv
        if (
            isinstance(raw, (tuple, list))
            and raw
            and all(isinstance(t, str) for t in raw)
        ):
            res = frozenset(
                "number" if t in ("integer", "number") else t for t in raw
            )
    if res is None and "const" in sub:
        b = _scalar_bucket(sub["const"])
        if b is not None:
            res = frozenset((b,))
    if res is None and "enum" in sub and isinstance(sub["enum"], list) and sub["enum"]:
        eb: set[str] = set()
        for ev in sub["enum"]:
            b = _scalar_bucket(ev)
            if b is None:
                eb.clear()
                break
            eb.add(b)
        if eb:
            res = frozenset(eb)
    if res is None and "$ref" in sub:
        tgt = _lookup_ref_for_analysis(sub.get("$ref"), root_defs, resolve_ref)
        if tgt is not None:
            rb = _inferred_type_buckets(
                tgt, root_defs, depth + 1, memo, resolve_ref
            )
            if rb:
                res = frozenset(rb)
    if res is None:
        a_arms = sub.get("allOf")
        if isinstance(a_arms, list) and a_arms:
            inter: set[str] | None = None
            for arm in a_arms:
                ab = _inferred_type_buckets(
                    arm, root_defs, depth + 1, memo, resolve_ref
                )
                if ab:
                    inter = set(ab) if inter is None else (inter & set(ab))
            if inter:
                res = frozenset(inter)
    if res is None:
        for comb_k in ("oneOf", "anyOf"):
            arms = sub.get(comb_k)
            if isinstance(arms, list) and arms:
                ub: set[str] = set()
                ok_arms = True
                for arm in arms:
                    ab = _inferred_type_buckets(
                        arm, root_defs, depth + 1, memo, resolve_ref
                    )
                    if not ab:
                        ok_arms = False
                        break
                    ub |= ab
                if ok_arms and ub:
                    res = frozenset(ub)
                    break
    if memo is not None:
        if depth <= 48 or res is not None:
            memo[sid] = res
        else:
            memo.pop(sid, None)
    return res


def _disc_compile_tag_key(val: object) -> object:
    tv = type(val)
    if tv is str:
        return ("s", val)
    if tv is int:
        return ("n", val)
    if tv is float:
        return ("n", val) if math.isfinite(val) else _UNCOMPILED
    if tv is bool:
        return ("b", val)
    if val is None:
        return ("z",)
    return _UNCOMPILED


def _disc_runtime_tag_key(dv: object, has_num: bool) -> object:
    tdv = type(dv)
    if tdv is str:
        return ("s", dv)
    if tdv is int:
        return ("n", dv)
    if tdv is float:
        return _UNCOMPILED if math.isnan(dv) else ("n", dv)
    if tdv is bool:
        return ("b", dv)
    if dv is None:
        return ("z",)
    if isinstance(dv, str):
        return ("s", dv)
    if has_num and _is_json_num(dv):
        if dv != dv:
            return _UNCOMPILED
        return ("n", dv)
    return _UNCOMPILED


def _extract_conjunctive_prop_tags(
    psub: object,
    root_defs: dict[str, object],
    depth: int = 0,
    resolve_ref=None,
) -> dict[object, object] | None:
    """Return finite scalar tag map ``{tag_key: raw_val}`` required by ``psub``, or None."""
    if depth > 5 or not isinstance(psub, dict):
        return None
    if depth > 0 and any(
        sk in psub for sk in ("$id", "$schema", "$recursiveAnchor", "$vocabulary")
    ):
        return None
    tags: dict[object, object] | None = None
    type_pred = None
    if "type" in psub:
        tv = psub["type"]
        if (isinstance(tv, str) and tv in _SIMPLE_SCHEMA_TYPES) or (
            isinstance(tv, list)
            and tv
            and all(isinstance(t, str) and t in _SIMPLE_SCHEMA_TYPES for t in tv)
        ):
            type_pred = _check_type_predicate(tv)
    if "const" in psub:
        cv = psub["const"]
        tk = _disc_compile_tag_key(cv)
        if tk is _UNCOMPILED:
            return None
        tags = {tk: cv}
    if "enum" in psub and isinstance(psub["enum"], list):
        etags: dict[object, object] = {}
        ok_e = True
        for ev in psub["enum"]:
            tk = _disc_compile_tag_key(ev)
            if tk is _UNCOMPILED:
                ok_e = False
                break
            etags.setdefault(tk, ev)
        if ok_e:
            tags = (
                etags
                if tags is None
                else {tk: rv for tk, rv in tags.items() if tk in etags}
            )
    if "$ref" in psub:
        rtgt = _lookup_ref_for_analysis(psub.get("$ref"), root_defs, resolve_ref)
        if rtgt is not None:
            rtags = _extract_conjunctive_prop_tags(
                rtgt, root_defs, depth + 1, resolve_ref
            )
            if rtags is not None:
                tags = (
                    dict(rtags)
                    if tags is None
                    else {tk: rv for tk, rv in tags.items() if tk in rtags}
                )
    aof = psub.get("allOf")
    if isinstance(aof, list):
        for arm in aof:
            atags = _extract_conjunctive_prop_tags(
                arm, root_defs, depth + 1, resolve_ref
            )
            if atags is not None:
                tags = (
                    dict(atags)
                    if tags is None
                    else {tk: rv for tk, rv in tags.items() if tk in atags}
                )
    if tags is not None and type_pred is not None:
        tags = {tk: rv for tk, rv in tags.items() if type_pred(rv)}
    return tags


def _extract_conjunctive_arm_shape(
    node: object,
    root_defs: dict[str, object],
    memo: dict[int, object] | None = None,
    depth: int = 0,
    resolve_ref=None,
) -> tuple[bool, frozenset[str], tuple[dict[str, object], ...]] | None:
    """Collect conjunctive ``(requires_object, required_keys, properties_dicts)`` across ``$ref``/``allOf``."""
    if depth > 6 or not isinstance(node, dict):
        return None
    if depth > 0 and any(
        sk in node
        for sk in (
            "$id",
            "$schema",
            "$recursiveAnchor",
            "$vocabulary",
        )
    ):
        return None
    nid = id(node)
    if memo is not None:
        cached = memo.get(nid, _UNCOMPILED)
        if cached is _DISC_IN_PROGRESS:
            return None
        if cached is not _UNCOMPILED:
            return cached  # type: ignore[return-value]
        memo[nid] = _DISC_IN_PROGRESS

    req_obj = node.get("type") == "object"
    raw_req = node.get("required")
    req_set: set[str] = (
        {rk for rk in raw_req if isinstance(rk, str)}
        if isinstance(raw_req, list)
        else set()
    )
    prop_dicts: list[dict[str, object]] = []
    raw_props = node.get("properties")
    if isinstance(raw_props, dict) and raw_props:
        prop_dicts.append(raw_props)

    if "$ref" in node:
        rtgt = _lookup_ref_for_analysis(node.get("$ref"), root_defs, resolve_ref)
        if rtgt is not None:
            rshape = _extract_conjunctive_arm_shape(
                rtgt, root_defs, memo, depth + 1, resolve_ref
            )
            if rshape is not None:
                req_obj = req_obj or rshape[0]
                req_set |= rshape[1]
                prop_dicts.extend(rshape[2])

    aof = node.get("allOf")
    if isinstance(aof, list):
        for arm in aof:
            ashape = _extract_conjunctive_arm_shape(
                arm, root_defs, memo, depth + 1, resolve_ref
            )
            if ashape is not None:
                req_obj = req_obj or ashape[0]
                req_set |= ashape[1]
                prop_dicts.extend(ashape[2])

    res = (req_obj, frozenset(req_set), tuple(prop_dicts))
    if memo is not None:
        if depth <= 4:
            memo[nid] = res
        else:
            memo.pop(nid, None)
    return res


def _resolve_pure_null_arm(
    sub: object, root_defs: dict[str, object], resolve_ref=None
) -> bool:
    cur = sub
    for _ in range(4):
        if (
            isinstance(cur, dict)
            and "$ref" in cur
            and cur.keys() <= _PURE_REF_ALLOWED_KEYS
        ):
            nxt = _lookup_ref_for_analysis(cur["$ref"], root_defs, resolve_ref)
            if nxt is None:
                break
            cur = nxt
        else:
            break
    return _pure_simple_type_of_subschema(cur) == "null"


def _analyze_discriminator_union(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
) -> tuple[str, dict[object, tuple[object, tuple[int, ...]]], bool, tuple[int, ...], int] | None:
    """Analyze ``oneOf``/``anyOf`` arms for a sound O(1) scalar property discriminator."""
    if len(subs) < 2:
        return None
    u_key = -id(subs)
    if disc_memo is not None and u_key in disc_memo:
        return disc_memo[u_key]  # type: ignore[return-value]
    null_indices: list[int] = []
    obj_arms: list[tuple[int, bool, frozenset[str], tuple[dict[str, object], ...]]] = []
    for idx, sub in enumerate(subs):
        if _resolve_pure_null_arm(sub, root_defs):
            null_indices.append(idx)
            continue
        shape = _extract_conjunctive_arm_shape(sub, root_defs, disc_memo)
        if shape is None or not shape[1] or not shape[2]:
            return None
        obj_arms.append((idx, shape[0], shape[1], shape[2]))
    if len(obj_arms) < 2:
        return None
    common_req = set(obj_arms[0][2])
    for _, _, rset, _ in obj_arms[1:]:
        common_req &= rset
        if not common_req:
            return None

    all_req_obj = all(ro for _, ro, _, _ in obj_arms)
    best_choice: tuple[
        str, dict[object, tuple[object, tuple[int, ...]]], bool, tuple[int, ...], int
    ] | None = None

    for disc_key in sorted(common_req):
        buckets: dict[object, tuple[object, list[int]]] = {}
        ok = True
        for arm_idx, _, _, pdicts in obj_arms:
            arm_tags: dict[object, object] | None = None
            for pd in pdicts:
                if disc_key in pd:
                    pt = _extract_conjunctive_prop_tags(pd[disc_key], root_defs)
                    if pt is not None:
                        arm_tags = (
                            dict(pt)
                            if arm_tags is None
                            else {
                                tk: rv
                                for tk, rv in arm_tags.items()
                                if tk in pt
                            }
                        )
            if arm_tags is None:
                ok = False
                break
            for tk, raw_v in arm_tags.items():
                entry = buckets.get(tk)
                if entry is None:
                    buckets[tk] = (raw_v, [arm_idx])
                else:
                    entry[1].append(arm_idx)
        if not ok or not buckets:
            continue
        max_b = max(len(entry[1]) for entry in buckets.values())
        if max_b > 1 and not (max_b <= 4 and len(obj_arms) >= 6 and max_b < len(obj_arms)):
            continue
        frozen_buckets = {
            tk: (raw_v, tuple(idxs)) for tk, (raw_v, idxs) in buckets.items()
        }
        candidate = (
            disc_key,
            frozen_buckets,
            all_req_obj,
            tuple(null_indices),
            max_b,
        )
        if max_b == 1:
            if disc_memo is not None:
                disc_memo[u_key] = candidate
            return candidate
        if best_choice is None or max_b < best_choice[4]:
            best_choice = candidate
    if disc_memo is not None:
        disc_memo[u_key] = best_choice
    return best_choice


def _eval_one_of_fns(x: object, fns: tuple) -> bool:
    m = 0
    for fn in fns:
        if fn(x):
            m += 1
            if m > 1:
                return False
    return m == 1


def _extract_2lvl_or_opt_arm_info(
    node: object,
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    shape = _extract_conjunctive_arm_shape(
        node, root_defs, disc_memo, 0, resolve_ref
    )
    if shape is None:
        return None
    req_obj, req_keys, pdicts = shape
    lvl1_tags: dict[str, dict[object, object]] = {}
    lvl2_tags: dict[tuple[str, str], tuple[bool, bool, dict[object, object]]] = {}
    lvl1_obj_flags: dict[str, bool] = {}
    lvl1_sub_reqs: dict[str, set[str]] = {}
    for pd in pdicts:
        for pk, psub in pd.items():
            pt = _extract_conjunctive_prop_tags(psub, root_defs, 0, resolve_ref)
            if pt is not None:
                lvl1_tags[pk] = (
                    dict(pt)
                    if pk not in lvl1_tags
                    else {tk: rv for tk, rv in lvl1_tags[pk].items() if tk in pt}
                )
            else:
                sub_shape = _extract_conjunctive_arm_shape(
                    psub, root_defs, disc_memo, 0, resolve_ref
                )
                if sub_shape is not None:
                    sub_ro, sub_req, sub_pds = sub_shape
                    if sub_ro:
                        lvl1_obj_flags[pk] = True
                    if sub_req:
                        lvl1_sub_reqs.setdefault(pk, set()).update(sub_req)
                    for spd in sub_pds:
                        for spk, spsub in spd.items():
                            spt = _extract_conjunctive_prop_tags(
                                spsub, root_defs, 0, resolve_ref
                            )
                            if spt is not None:
                                pair = (pk, spk)
                                prev = lvl2_tags.get(pair)
                                if prev is None:
                                    lvl2_tags[pair] = (False, False, dict(spt))
                                else:
                                    lvl2_tags[pair] = (
                                        False,
                                        False,
                                        {
                                            tk: rv
                                            for tk, rv in prev[2].items()
                                            if tk in spt
                                        },
                                    )
    for (pk, spk), (_, _, tmap) in list(lvl2_tags.items()):
        lvl2_tags[(pk, spk)] = (
            lvl1_obj_flags.get(pk, False),
            spk in lvl1_sub_reqs.get(pk, ()),
            tmap,
        )
    return (req_obj, req_keys, lvl1_tags, lvl2_tags)


def _analyze_generalized_hybrid_union(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    """Analyze hybrid type-bucket + optional/parent-required + 2-level nested discriminator union."""
    if len(subs) < 4:
        return None
    m_key = ("gen_hybrid", id(subs))
    if disc_memo is not None and m_key in disc_memo:
        return disc_memo[m_key]

    bucket_memo: dict[int, object] = {}
    by_bucket: dict[str, list[int]] = {
        b: [] for b in ("null", "boolean", "number", "string", "array", "object")
    }
    unknown_idxs: list[int] = []
    for idx, sub in enumerate(subs):
        bs = _inferred_type_buckets(sub, root_defs, 0, bucket_memo, resolve_ref)
        if not bs:
            unknown_idxs.append(idx)
        else:
            for b in bs:
                by_bucket[b].append(idx)

    if unknown_idxs:
        u_set = set(unknown_idxs)
        for b in by_bucket:
            by_bucket[b] = sorted(set(by_bucket[b]) | u_set)

    obj_idxs = by_bucket["object"]
    obj_cand_lookup = None
    if len(obj_idxs) >= 4:
        infos = []
        ok_obj = True
        for i in obj_idxs:
            inf = _extract_2lvl_or_opt_arm_info(
                subs[i], root_defs, disc_memo, resolve_ref
            )
            if inf is None:
                ok_obj = False
                break
            infos.append((i, *inf))
        if ok_obj:
            cand_k1s = set(infos[0][3].keys())
            for _, _, _, l1, _ in infos[1:]:
                cand_k1s &= l1.keys()
                if not cand_k1s:
                    break
            for dk in sorted(cand_k1s):
                buckets1: dict[object, list[int]] = {}
                not_req_idxs: list[int] = []
                for arm_i, _, rkeys, l1, _ in infos:
                    if dk not in rkeys:
                        not_req_idxs.append(arm_i)
                    for tk in l1[dk]:
                        buckets1.setdefault(tk, []).append(arm_i)
                if buckets1 and max(len(v) for v in buckets1.values()) <= 4 and max(
                    len(v) for v in buckets1.values()
                ) < len(obj_idxs):
                    has_num1 = any(tk[0] == "n" for tk in buckets1)  # type: ignore[index]
                    frz1 = {tk: tuple(v) for tk, v in buckets1.items()}
                    nreq1_t = tuple(not_req_idxs)

                    def _l1_cands(
                        d: dict,
                        _k: str = dk,
                        _b: dict = frz1,
                        _nr: tuple = nreq1_t,
                        _hn: bool = has_num1,
                    ) -> tuple[int, ...]:
                        if _k not in d:
                            return _nr
                        tk = _disc_runtime_tag_key(d[_k], _hn)
                        if tk is _UNCOMPILED:
                            return ()
                        return _b.get(tk, ())

                    obj_cand_lookup = _l1_cands
                    break

            if obj_cand_lookup is None:
                cand_k2s = set(infos[0][4].keys())
                for _, _, _, _, l2 in infos[1:]:
                    cand_k2s &= l2.keys()
                    if not cand_k2s:
                        break
                for k1, k2 in sorted(cand_k2s):
                    buckets2: dict[object, list[int]] = {}
                    k1_not_req: list[int] = []
                    k1_non_obj_ok: list[int] = []
                    k2_not_req: list[int] = []
                    for arm_i, _, rkeys, _, l2 in infos:
                        sub_ro, spk_req, tag_map = l2[(k1, k2)]
                        if k1 not in rkeys:
                            k1_not_req.append(arm_i)
                        if not sub_ro:
                            k1_non_obj_ok.append(arm_i)
                        if not spk_req:
                            k2_not_req.append(arm_i)
                        for tk in tag_map:
                            buckets2.setdefault(tk, []).append(arm_i)
                    if buckets2 and max(
                        len(v) for v in buckets2.values()
                    ) <= 4 and max(len(v) for v in buckets2.values()) < len(
                        obj_idxs
                    ):
                        has_num2 = any(tk[0] == "n" for tk in buckets2)  # type: ignore[index]
                        frz2 = {tk: tuple(v) for tk, v in buckets2.items()}
                        k1_nr_t = tuple(k1_not_req)
                        k1_no_t = tuple(k1_non_obj_ok)
                        k2_nr_t = tuple(k2_not_req)

                        def _l2_cands(
                            d: dict,
                            _k1: str = k1,
                            _k2: str = k2,
                            _b: dict = frz2,
                            _hn: bool = has_num2,
                            _k1nr: tuple = k1_nr_t,
                            _k1no: tuple = k1_no_t,
                            _k2nr: tuple = k2_nr_t,
                        ) -> tuple[int, ...]:
                            if _k1 not in d:
                                return _k1nr
                            sub_d = d[_k1]
                            if not isinstance(sub_d, dict):
                                return _k1no
                            if _k2 not in sub_d:
                                return _k2nr
                            tk = _disc_runtime_tag_key(sub_d[_k2], _hn)
                            if tk is _UNCOMPILED:
                                return ()
                            return _b.get(tk, ())

                        obj_cand_lookup = _l2_cands
                        break

    if obj_cand_lookup is None and (
        len(subs) < 6 or max(len(v) for v in by_bucket.values()) >= len(subs)
    ):
        if disc_memo is not None:
            disc_memo[m_key] = None
        return None

    res = (
        {b: tuple(idxs) for b, idxs in by_bucket.items()},
        obj_cand_lookup,
    )
    if disc_memo is not None:
        disc_memo[m_key] = res
    return res


def _build_generalized_hybrid_union(
    subs: list[object],
    fns: list[object],
    root_defs: dict[str, object],
    *,
    is_one_of: bool,
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    gen_info = _analyze_generalized_hybrid_union(
        subs, root_defs, disc_memo, resolve_ref
    )
    if gen_info is None:
        return None
    by_bucket, obj_cand_lookup = gen_info
    bucket_fns = {b: tuple(fns[i] for i in idxs) for b, idxs in by_bucket.items()}
    idx_to_fn = tuple(fns)

    def _eval_gen_union(
        x: object,
        _ptb: dict = _PY_TYPE_TO_SCHEMA_BUCKET,
        _bfns: dict = bucket_fns,
        _ocl=obj_cand_lookup,
        _ifn: tuple = idx_to_fn,
        _is_one: bool = is_one_of,
    ) -> bool:
        b = _ptb.get(type(x))
        if b is not None:
            if b == "object" and _ocl is not None:
                c_idxs = _ocl(x)
                if _is_one:
                    m = 0
                    for ci in c_idxs:
                        if _ifn[ci](x):
                            m += 1
                            if m > 1:
                                return False
                    return m == 1
                for ci in c_idxs:
                    if _ifn[ci](x):
                        return True
                return False
            cfns = _bfns[b]
            if _is_one:
                return _eval_one_of_fns(x, cfns)
            for fn in cfns:
                if fn(x):
                    return True
            return False
        if isinstance(x, dict) and _ocl is not None:
            c_idxs = _ocl(x)
            if _is_one:
                m = 0
                for ci in c_idxs:
                    if _ifn[ci](x):
                        m += 1
                        if m > 1:
                            return False
                return m == 1
            for ci in c_idxs:
                if _ifn[ci](x):
                    return True
            return False
        if _is_one:
            return _eval_one_of_fns(x, _ifn)
        for fn in _ifn:
            if fn(x):
                return True
        return False

    return _eval_gen_union


def _build_localizer_generalized_hybrid_candidates_fn(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    gen_info = _analyze_generalized_hybrid_union(
        subs, root_defs, disc_memo, resolve_ref
    )
    if gen_info is None:
        return None
    by_bucket, obj_cand_lookup = gen_info
    idx_to_pair = tuple((i, subs[i]) for i in range(len(subs)))
    bucket_pairs = {
        b: tuple(idx_to_pair[i] for i in idxs) for b, idxs in by_bucket.items()
    }

    def _lookup_gen_cands(
        subinstance: object,
        _ptb: dict = _PY_TYPE_TO_SCHEMA_BUCKET,
        _bp: dict = bucket_pairs,
        _ocl=obj_cand_lookup,
        _ip: tuple = idx_to_pair,
    ) -> tuple:
        b = _ptb.get(type(subinstance))
        if b is not None:
            if b == "object" and _ocl is not None:
                return tuple(_ip[ci] for ci in _ocl(subinstance))
            return _bp[b]
        if isinstance(subinstance, dict) and _ocl is not None:
            return tuple(_ip[ci] for ci in _ocl(subinstance))
        return _ip

    return _lookup_gen_cands


def _build_discriminator_union(
    subs: list[object],
    fns: list[object],
    root_defs: dict[str, object],
    *,
    is_one_of: bool,
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    info = _analyze_discriminator_union(subs, root_defs, disc_memo)
    if info is None:
        sc_fn = _build_scalar_const_union(
            subs, root_defs, is_one_of=is_one_of
        )
        if sc_fn is not None:
            return sc_fn
        rp_fn = _build_required_partition_union(
            subs,
            fns,
            root_defs,
            is_one_of=is_one_of,
            disc_memo=disc_memo,
        )
        if rp_fn is not None:
            return rp_fn
        return _build_generalized_hybrid_union(
            subs,
            fns,
            root_defs,
            is_one_of=is_one_of,
            disc_memo=disc_memo,
            resolve_ref=resolve_ref,
        )
    disc_key, buckets, all_req_obj, null_indices, max_b = info
    all_fns = tuple(fns)
    n_null = len(null_indices)
    has_null = n_null > 0

    def _non_dict_result(
        x: object,
        _req_obj: bool = all_req_obj,
        _is_one: bool = is_one_of,
        _n_null: int = n_null,
        _has_null: bool = has_null,
        _afns: tuple = all_fns,
    ) -> bool:
        if _req_obj:
            if x is None:
                return (_n_null == 1) if _is_one else _has_null
            return False
        if _is_one:
            return _eval_one_of_fns(x, _afns)
        for fn in _afns:
            if fn(x):
                return True
        return False

    tag_kinds = {tk[0] for tk in buckets}  # type: ignore[index]
    single_arm = max_b == 1

    if tag_kinds == {"s"}:
        if single_arm:
            str_tbl = {raw_v: fns[idxs[0]] for raw_v, idxs in buckets.values()}

            def _disc_str_single(
                x: object,
                _k: str = disc_key,
                _t: dict = str_tbl,
                _nd=_non_dict_result,
            ) -> bool:
                if type(x) is dict:
                    dv = x.get(_k)
                    if type(dv) is not str:
                        if not isinstance(dv, str) or _k not in x:
                            return False
                    fn = _t.get(dv)
                    return fn is not None and fn(x)  # type: ignore[operator]
                if not isinstance(x, dict):
                    return _nd(x)
                if _k not in x:
                    return False
                dv = x[_k]
                if not isinstance(dv, str):
                    return False
                fn = _t.get(dv)
                return fn is not None and fn(x)  # type: ignore[operator]

            return _disc_str_single

        str_multi = {
            raw_v: tuple(fns[i] for i in idxs) for raw_v, idxs in buckets.values()
        }

        def _disc_str_multi(
            x: object,
            _k: str = disc_key,
            _t: dict = str_multi,
            _is_one: bool = is_one_of,
            _nd=_non_dict_result,
        ) -> bool:
            if not isinstance(x, dict):
                return _nd(x)
            if _k not in x:
                return False
            dv = x[_k]
            if not isinstance(dv, str):
                return False
            bfns = _t.get(dv)
            if bfns is None:
                return False
            if _is_one:
                return _eval_one_of_fns(x, bfns)
            return any(fn(x) for fn in bfns)

        return _disc_str_multi

    if tag_kinds == {"n"}:
        if single_arm:
            num_tbl = {raw_v: fns[idxs[0]] for raw_v, idxs in buckets.values()}

            def _disc_num_single(
                x: object,
                _k: str = disc_key,
                _t: dict = num_tbl,
                _nd=_non_dict_result,
            ) -> bool:
                if type(x) is dict:
                    dv = x.get(_k, _UNCOMPILED)
                    if dv is _UNCOMPILED:
                        return False
                else:
                    if not isinstance(x, dict):
                        return _nd(x)
                    if _k not in x:
                        return False
                    dv = x[_k]
                tdv = type(dv)
                if tdv is int:
                    fn = _t.get(dv)
                elif tdv is float:
                    fn = None if math.isnan(dv) else _t.get(dv)
                elif tdv is bool or not _is_json_num(dv):
                    return False
                else:
                    if dv != dv:
                        return False
                    fn = _t.get(dv)
                return fn is not None and fn(x)  # type: ignore[operator]

            return _disc_num_single

        num_multi = {
            raw_v: tuple(fns[i] for i in idxs) for raw_v, idxs in buckets.values()
        }

        def _disc_num_multi(
            x: object,
            _k: str = disc_key,
            _t: dict = num_multi,
            _is_one: bool = is_one_of,
            _nd=_non_dict_result,
        ) -> bool:
            if not isinstance(x, dict):
                return _nd(x)
            if _k not in x:
                return False
            dv = x[_k]
            tdv = type(dv)
            if tdv is int:
                bfns = _t.get(dv)
            elif tdv is float:
                bfns = None if math.isnan(dv) else _t.get(dv)
            elif tdv is bool or not _is_json_num(dv):
                return False
            else:
                if dv != dv:
                    return False
                bfns = _t.get(dv)
            if bfns is None:
                return False
            if _is_one:
                return _eval_one_of_fns(x, bfns)
            return any(fn(x) for fn in bfns)

        return _disc_num_multi

    has_num_tag = "n" in tag_kinds
    if single_arm:
        mix_tbl = {tk: fns[idxs[0]] for tk, (_, idxs) in buckets.items()}

        def _disc_mix_single(
            x: object,
            _k: str = disc_key,
            _t: dict = mix_tbl,
            _hn: bool = has_num_tag,
            _nd=_non_dict_result,
        ) -> bool:
            if not isinstance(x, dict):
                return _nd(x)
            if _k not in x:
                return False
            tk = _disc_runtime_tag_key(x[_k], _hn)
            if tk is _UNCOMPILED:
                return False
            fn = _t.get(tk)
            return fn is not None and fn(x)  # type: ignore[operator]

        return _disc_mix_single

    mix_multi = {
        tk: tuple(fns[i] for i in idxs) for tk, (_, idxs) in buckets.items()
    }

    def _disc_mix_multi(
        x: object,
        _k: str = disc_key,
        _t: dict = mix_multi,
        _hn: bool = has_num_tag,
        _is_one: bool = is_one_of,
        _nd=_non_dict_result,
    ) -> bool:
        if not isinstance(x, dict):
            return _nd(x)
        if _k not in x:
            return False
        tk = _disc_runtime_tag_key(x[_k], _hn)
        if tk is _UNCOMPILED:
            return False
        bfns = _t.get(tk)
        if bfns is None:
            return False
        if _is_one:
            return _eval_one_of_fns(x, bfns)
        return any(fn(x) for fn in bfns)

    return _disc_mix_multi


def _extract_pure_scalar_const_arm(
    sub: object, root_defs: dict[str, object]
) -> tuple[bool, object]:
    cur = sub
    for _ in range(4):
        if (
            isinstance(cur, dict)
            and "$ref" in cur
            and cur.keys() <= _PURE_REF_ALLOWED_KEYS
            and isinstance(cur["$ref"], str)
            and cur["$ref"].startswith("#/$defs/")
            and "/" not in cur["$ref"][8:]
            and "~" not in cur["$ref"][8:]
            and "%" not in cur["$ref"][8:]
        ):
            cur = root_defs.get(cur["$ref"][8:])
        else:
            break
    if _pure_simple_type_of_subschema(cur) == "null":
        return (True, None)
    if not isinstance(cur, dict) or "const" not in cur:
        return (False, None)
    cv = cur["const"]
    tcv = type(cv)
    if tcv not in (str, int, float, Decimal, bool, type(None)):
        return (False, None)
    if tcv is Decimal and cv.is_snan():
        return (False, None)
    for k, kv in cur.items():
        if k == "const" or k in _ANNOTATION_ONLY_KEYS or k.startswith("x-"):
            continue
        if k == "type" and (
            (kv == "string" and tcv is str)
            or (kv == "boolean" and tcv is bool)
            or (kv == "null" and cv is None)
        ):
            continue
        return (False, None)
    return (True, cv)


def _build_scalar_const_union(
    subs: list[object],
    root_defs: dict[str, object],
    *,
    is_one_of: bool,
):
    if len(subs) < 16:
        return None
    vals: list[object] = []
    for sub in subs:
        ok, cv = _extract_pure_scalar_const_arm(sub, root_defs)
        if not ok:
            return None
        vals.append(cv)
    if not is_one_of:
        return _compile_enum_matcher(vals)

    str_counts: dict[str, int] = {}
    num_counts: dict[object, int] = {}
    nan_id_counts: dict[int, int] = {}
    nan_keep: list[object] = []
    none_count = 0
    true_count = 0
    false_count = 0
    for v in vals:
        tv = type(v)
        if v is None:
            none_count += 1
        elif tv is bool:
            if v:
                true_count += 1
            else:
                false_count += 1
        elif tv is str:
            str_counts[v] = str_counts.get(v, 0) + 1
        elif tv is float and math.isnan(v):
            nan_keep.append(v)
            vid = id(v)
            nan_id_counts[vid] = nan_id_counts.get(vid, 0) + 1
        elif tv is Decimal and v.is_qnan():
            nan_keep.append(v)
            vid = id(v)
            nan_id_counts[vid] = nan_id_counts.get(vid, 0) + 1
        else:
            num_counts[v] = num_counts.get(v, 0) + 1

    ustrs = frozenset(s for s, c in str_counts.items() if c == 1)
    unums = frozenset(nv for nv, c in num_counts.items() if c == 1)
    unans = frozenset(nid for nid, c in nan_id_counts.items() if c == 1)
    has_num = bool(num_counts or nan_id_counts)
    ok_none = none_count == 1
    ok_true = true_count == 1
    ok_false = false_count == 1

    if not has_num and not none_count and not true_count and not false_count:
        return lambda x, _s=ustrs: isinstance(x, str) and x in _s
    if not has_num and not true_count and not false_count and ok_none:
        return lambda x, _s=ustrs: x is None or (isinstance(x, str) and x in _s)
    keep_t = tuple(nan_keep)

    def _scalar_const_one_of(
        x: object,
        _us: frozenset = ustrs,
        _un: frozenset = unums,
        _uq: frozenset = unans,
        _hn: bool = has_num,
        _on: bool = ok_none,
        _ot: bool = ok_true,
        _of: bool = ok_false,
        _kp: tuple = keep_t,
    ) -> bool:
        tx = type(x)
        if tx is str:
            return x in _us
        if tx is int:
            return x in _un
        if tx is float:
            return (id(x) in _uq) if math.isnan(x) else (x in _un)
        if x is None:
            return _on
        if tx is bool:
            return _ot if x else _of
        if tx is Decimal:
            if x.is_snan():
                if _hn:
                    _ = x == 0
                return False
            if x.is_qnan():
                return id(x) in _uq
            return x in _un
        if isinstance(x, str):
            return x in _us
        if _is_json_num(x):
            if x != x:
                return id(x) in _uq
            return x in _un
        return False

    return _scalar_const_one_of


def _build_localizer_scalar_const_candidates_fn(
    subs: list[object],
    root_defs: dict[str, object],
):
    if len(subs) < 16:
        return None
    str_map: dict[str, list[tuple[int, object]]] = {}
    num_map: dict[object, list[tuple[int, object]]] = {}
    nan_map: dict[int, list[tuple[int, object]]] = {}
    nan_keep: list[object] = []
    none_list: list[tuple[int, object]] = []
    true_list: list[tuple[int, object]] = []
    false_list: list[tuple[int, object]] = []
    for idx, sub in enumerate(subs):
        ok, cv = _extract_pure_scalar_const_arm(sub, root_defs)
        if not ok:
            return None
        pair = (idx, sub)
        tcv = type(cv)
        if cv is None:
            none_list.append(pair)
        elif tcv is bool:
            if cv:
                true_list.append(pair)
            else:
                false_list.append(pair)
        elif tcv is str:
            str_map.setdefault(cv, []).append(pair)
        elif (tcv is float and math.isnan(cv)) or (
            tcv is Decimal and cv.is_qnan()
        ):
            nan_keep.append(cv)
            nan_map.setdefault(id(cv), []).append(pair)
        else:
            num_map.setdefault(cv, []).append(pair)

    s_tbl = {k: tuple(v) for k, v in str_map.items()}
    n_tbl = {k: tuple(v) for k, v in num_map.items()}
    q_tbl = {k: tuple(v) for k, v in nan_map.items()}
    has_num = bool(n_tbl or q_tbl)
    n_tup = tuple(none_list)
    t_tup = tuple(true_list)
    f_tup = tuple(false_list)
    keep_t = tuple(nan_keep)

    def _lookup_scalar_const(
        subinstance: object,
        _st: dict = s_tbl,
        _nt: dict = n_tbl,
        _qt: dict = q_tbl,
        _hn: bool = has_num,
        _none: tuple = n_tup,
        _true: tuple = t_tup,
        _false: tuple = f_tup,
        _kp: tuple = keep_t,
    ) -> tuple:
        tx = type(subinstance)
        if tx is str:
            return _st.get(subinstance, ())
        if tx is int:
            return _nt.get(subinstance, ())
        if tx is float:
            return (
                _qt.get(id(subinstance), ())
                if math.isnan(subinstance)
                else _nt.get(subinstance, ())
            )
        if subinstance is None:
            return _none
        if tx is bool:
            return _true if subinstance else _false
        if tx is Decimal:
            if subinstance.is_snan():
                if _hn:
                    _ = subinstance == 0
                return ()
            if subinstance.is_qnan():
                return _qt.get(id(subinstance), ())
            return _nt.get(subinstance, ())
        if isinstance(subinstance, str):
            return _st.get(subinstance, ())
        if _is_json_num(subinstance):
            if subinstance != subinstance:
                return _qt.get(id(subinstance), ())
            return _nt.get(subinstance, ())
        return ()

    return _lookup_scalar_const


def _analyze_required_partition_union(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
) -> tuple[dict[str, tuple[int, ...]], tuple[int, ...], bool, tuple[int, ...]] | None:
    """Partition ``>= 16`` object union arms by rarest conjunctive ``required`` key."""
    if len(subs) < 16:
        return None
    m_key = ("req_part", id(subs))
    if disc_memo is not None and m_key in disc_memo:
        return disc_memo[m_key]  # type: ignore[return-value]

    null_indices: list[int] = []
    always_indices: list[int] = []
    req_arms: list[tuple[int, bool, frozenset[str]]] = []
    for idx, sub in enumerate(subs):
        if _resolve_pure_null_arm(sub, root_defs):
            null_indices.append(idx)
            continue
        shape = _extract_conjunctive_arm_shape(sub, root_defs, disc_memo)
        if shape is None or not shape[1]:
            always_indices.append(idx)
            if len(always_indices) > 2:
                if disc_memo is not None:
                    disc_memo[m_key] = None
                return None
            continue
        req_arms.append((idx, shape[0], shape[1]))

    if len(req_arms) < 8:
        if disc_memo is not None:
            disc_memo[m_key] = None
        return None

    arm_freq: dict[str, int] = {}
    for _, _, rset in req_arms:
        for rk in rset:
            arm_freq[rk] = arm_freq.get(rk, 0) + 1

    buckets: dict[str, list[int]] = {}
    for arm_idx, _, rset in req_arms:
        sig_k = min(rset, key=lambda rk: (arm_freq[rk], rk))
        buckets.setdefault(sig_k, []).append(arm_idx)

    max_b = max(len(v) for v in buckets.values())
    if len(buckets) < 2 or max_b > (len(req_arms) >> 1):
        if disc_memo is not None:
            disc_memo[m_key] = None
        return None

    all_req_obj = (not always_indices) and all(ro for _, ro, _ in req_arms)
    res = (
        {k: tuple(idxs) for k, idxs in buckets.items()},
        tuple(always_indices),
        all_req_obj,
        tuple(null_indices),
    )
    if disc_memo is not None:
        disc_memo[m_key] = res
    return res


def _build_required_partition_union(
    subs: list[object],
    fns: list[object],
    root_defs: dict[str, object],
    *,
    is_one_of: bool,
    disc_memo: dict[int, object] | None = None,
):
    info = _analyze_required_partition_union(subs, root_defs, disc_memo)
    if info is None:
        return None
    buckets, always_indices, all_req_obj, null_indices = info
    all_fns = tuple(fns)
    n_null = len(null_indices)
    has_null = n_null > 0

    def _non_dict_result(
        x: object,
        _req_obj: bool = all_req_obj,
        _is_one: bool = is_one_of,
        _n_null: int = n_null,
        _has_null: bool = has_null,
        _afns: tuple = all_fns,
    ) -> bool:
        if _req_obj:
            if x is None:
                return (_n_null == 1) if _is_one else _has_null
            return False
        if _is_one:
            return _eval_one_of_fns(x, _afns)
        for fn in _afns:
            if fn(x):
                return True
        return False

    fn_tbl = {k: tuple(fns[i] for i in idxs) for k, idxs in buckets.items()}
    fn_tbl_items = tuple(fn_tbl.items())
    always_fns = tuple(fns[i] for i in always_indices)
    half_tbl = len(fn_tbl) >> 1

    if not is_one_of:

        def _req_part_any_of(
            x: object,
            _t: dict = fn_tbl,
            _ti: tuple = fn_tbl_items,
            _af: tuple = always_fns,
            _half: int = half_tbl,
            _nd=_non_dict_result,
        ) -> bool:
            if type(x) is dict:
                for fn in _af:
                    if fn(x):
                        return True
                if len(x) < _half:
                    for k in x:
                        bfns = _t.get(k)
                        if bfns is not None:
                            for fn in bfns:
                                if fn(x):
                                    return True
                    return False
                for k, bfns in _ti:
                    if k in x:
                        for fn in bfns:
                            if fn(x):
                                return True
                return False
            if not isinstance(x, dict):
                return _nd(x)
            for fn in _af:
                if fn(x):
                    return True
            for k, bfns in _ti:
                if k in x:
                    for fn in bfns:
                        if fn(x):
                            return True
            return False

        return _req_part_any_of

    def _req_part_one_of(
        x: object,
        _t: dict = fn_tbl,
        _ti: tuple = fn_tbl_items,
        _af: tuple = always_fns,
        _half: int = half_tbl,
        _nd=_non_dict_result,
    ) -> bool:
        if type(x) is dict:
            m = 0
            for fn in _af:
                if fn(x):
                    m += 1
                    if m > 1:
                        return False
            if len(x) < _half:
                for k in x:
                    bfns = _t.get(k)
                    if bfns is not None:
                        for fn in bfns:
                            if fn(x):
                                m += 1
                                if m > 1:
                                    return False
                return m == 1
            for k, bfns in _ti:
                if k in x:
                    for fn in bfns:
                        if fn(x):
                            m += 1
                            if m > 1:
                                return False
            return m == 1
        if not isinstance(x, dict):
            return _nd(x)
        m = 0
        for fn in _af:
            if fn(x):
                m += 1
                if m > 1:
                    return False
        for k, bfns in _ti:
            if k in x:
                for fn in bfns:
                    if fn(x):
                        m += 1
                        if m > 1:
                            return False
        return m == 1

    return _req_part_one_of


def _build_discriminator_one_of(
    one_subs: list[object],
    one_fns: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
):
    return _build_discriminator_union(
        one_subs, one_fns, root_defs, is_one_of=True, disc_memo=disc_memo
    )


def _build_localizer_union_candidates_fn(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
):
    """Build an O(1) dict->candidate ``((arm_idx, arm_subschema), ...)`` lookup for ``iter_errors``."""
    info = _analyze_discriminator_union(subs, root_defs, disc_memo)
    if info is None:
        req_info = _analyze_required_partition_union(subs, root_defs, disc_memo)
        if req_info is None:
            return None
        buckets_rp, always_idxs_rp, _, _ = req_info
        cand_tbl = {
            k: tuple((i, subs[i]) for i in idxs)
            for k, idxs in buckets_rp.items()
        }
        cand_tbl_items = tuple(cand_tbl.items())
        always_cands = tuple((i, subs[i]) for i in always_idxs_rp)
        half_cand = len(cand_tbl) >> 1

        def _lookup_req_part(
            subinstance: dict,
            _t: dict = cand_tbl,
            _ti: tuple = cand_tbl_items,
            _ac: tuple = always_cands,
            _half: int = half_cand,
        ) -> tuple | list:
            if not _ac and type(subinstance) is dict and len(subinstance) == 1:
                (only_k,) = subinstance
                return _t.get(only_k, ())
            out: list[tuple[int, object]] = list(_ac) if _ac else []
            if type(subinstance) is dict and len(subinstance) < _half:
                for k in subinstance:
                    bc = _t.get(k)
                    if bc is not None:
                        out.extend(bc)
            else:
                for k, bc in _ti:
                    if k in subinstance:
                        out.extend(bc)
            if len(out) > 1:
                out.sort(key=lambda item: item[0])
            return out

        return _lookup_req_part
    disc_key, buckets, _, _, _ = info
    tag_kinds = {tk[0] for tk in buckets}  # type: ignore[index]
    if tag_kinds == {"s"}:
        str_cands = {
            raw_v: tuple((i, subs[i]) for i in idxs)
            for raw_v, idxs in buckets.values()
        }

        def _lookup_str(
            subinstance: dict, _k: str = disc_key, _t: dict = str_cands
        ) -> tuple:
            if _k not in subinstance:
                return ()
            dv = subinstance[_k]
            if not isinstance(dv, str):
                return ()
            return _t.get(dv, ())

        return _lookup_str

    if tag_kinds == {"n"}:
        num_cands = {
            raw_v: tuple((i, subs[i]) for i in idxs)
            for raw_v, idxs in buckets.values()
        }

        def _lookup_num(
            subinstance: dict, _k: str = disc_key, _t: dict = num_cands
        ) -> tuple:
            if _k not in subinstance:
                return ()
            dv = subinstance[_k]
            tdv = type(dv)
            if tdv is int:
                return _t.get(dv, ())
            if tdv is float:
                return () if math.isnan(dv) else _t.get(dv, ())
            if tdv is bool or not _is_json_num(dv):
                return ()
            if dv != dv:
                return ()
            return _t.get(dv, ())

        return _lookup_num

    has_num_tag = "n" in tag_kinds
    mix_cands = {
        tk: tuple((i, subs[i]) for i in idxs)
        for tk, (_, idxs) in buckets.items()
    }

    def _lookup_mix(
        subinstance: dict,
        _k: str = disc_key,
        _t: dict = mix_cands,
        _hn: bool = has_num_tag,
    ) -> tuple:
        if _k not in subinstance:
            return ()
        tk = _disc_runtime_tag_key(subinstance[_k], _hn)
        if tk is _UNCOMPILED:
            return ()
        return _t.get(tk, ())

    return _lookup_mix


class _DirectKeywordValidatorStub:
    """Zero-allocation validator stub satisfying leaf Draft 2020-12 keyword functions."""

    __slots__ = ("_is_type", "_get_fb", "format_checker")

    def __init__(self, type_checker, get_fb) -> None:
        self._is_type = type_checker.is_type
        self._get_fb = get_fb
        self.format_checker = None

    def is_type(self, instance: object, type_name: str) -> bool:
        try:
            return self._is_type(instance, type_name)
        except Exception:
            return self._get_fb().is_type(instance, type_name)


def _extract_allof_if_then_disc_arm(
    sub: object,
) -> tuple[str, tuple[str, ...], object] | None:
    if not isinstance(sub, dict) or "if" not in sub or "then" not in sub or "else" in sub:
        return None
    for k in sub:
        if k not in ("if", "then") and k not in _ANNOTATION_ONLY_KEYS and not k.startswith("x-"):
            return None
    if_node = sub["if"]
    if not isinstance(if_node, dict) or "properties" not in if_node:
        return None
    for k in if_node:
        if (
            k not in ("type", "properties", "required")
            and k not in _ANNOTATION_ONLY_KEYS
            and not k.startswith("x-")
        ):
            return None
    if "type" in if_node and if_node["type"] != "object":
        return None
    props = if_node["properties"]
    if not isinstance(props, dict) or len(props) != 1:
        return None
    ((disc_key, prop_schema),) = props.items()
    if "required" in if_node and if_node["required"] != [disc_key]:
        return None
    if not isinstance(prop_schema, dict):
        return None
    for k in prop_schema:
        if (
            k not in ("type", "const", "enum")
            and k not in _ANNOTATION_ONLY_KEYS
            and not k.startswith("x-")
        ):
            return None
    if "type" in prop_schema and prop_schema["type"] != "string":
        return None
    if "const" in prop_schema and "enum" not in prop_schema and type(prop_schema["const"]) is str:
        vals: tuple[str, ...] = (prop_schema["const"],)
    elif (
        "enum" in prop_schema
        and "const" not in prop_schema
        and isinstance(prop_schema["enum"], list)
        and prop_schema["enum"]
        and all(type(v) is str for v in prop_schema["enum"])
    ):
        vals = tuple(prop_schema["enum"])
    else:
        return None
    return (disc_key, vals, sub["then"])


def _extract_allof_if_then_req_arm(
    sub: object,
) -> tuple[tuple[str, ...], bool, object] | None:
    """Extract ``(required_keys, has_type_object, then_sub)`` for pure ``if: {type?: object, required: [...]} / then``."""
    if not isinstance(sub, dict) or "if" not in sub or "then" not in sub or "else" in sub:
        return None
    for k in sub:
        if k not in ("if", "then") and k not in _ANNOTATION_ONLY_KEYS and not k.startswith("x-"):
            return None
    if_node = sub["if"]
    if not isinstance(if_node, dict) or "required" not in if_node or "properties" in if_node:
        return None
    for k in if_node:
        if (
            k not in ("type", "required")
            and k not in _ANNOTATION_ONLY_KEYS
            and not k.startswith("x-")
        ):
            return None
    has_type_obj = "type" in if_node
    if has_type_obj and if_node["type"] != "object":
        return None
    reqs = if_node["required"]
    if not isinstance(reqs, list) or not reqs or not all(isinstance(rk, str) for rk in reqs):
        return None
    return (tuple(reqs), has_type_obj, sub["then"])


_PAT_QUANT_LENGTHS: tuple[int, ...] = (16, 12, 8, 6, 4, 3, 2, 1)
_PAT_BACKREF_RE = re.compile(r"\\[1-9]")


def _compile_regex_direct(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error:
        return None


def _quantize_pat_lit_len(n_chars: int) -> int:
    for ql in _PAT_QUANT_LENGTHS:
        if n_chars >= ql:
            return ql
    return 1


def _classify_pattern_for_router(pat: str) -> tuple[str, object, bool]:
    """Classify regex ``pat`` into ``('prefix'|'suffix'|'substr'|'fallback', literal_or_lits, is_exact_prefix)``."""
    if not pat or "(?" in pat:
        return ("fallback", None, False)
    n = len(pat)
    tokens: list[tuple[str, str]] = []
    i = 0
    while i < n:
        ch = pat[i]
        if ch == "|":
            return ("fallback", None, False)
        if ch in "*+?":
            i += 1
            while i < n and pat[i] in "?+":
                i += 1
            if tokens and tokens[-1][0] == "lit":
                tokens[-1] = ("wild", "")
            elif not tokens or tokens[-1][0] != "wild":
                tokens.append(("wild", ""))
            continue
        if ch == "{":
            j = i + 1
            while j < n and pat[j] in "0123456789,":
                j += 1
            if j > i + 1 and j < n and pat[j] == "}" and pat[i + 1 : j] != ",":
                i = j + 1
                while i < n and pat[i] in "?+":
                    i += 1
                if tokens and tokens[-1][0] == "lit":
                    tokens[-1] = ("wild", "")
                elif not tokens or tokens[-1][0] != "wild":
                    tokens.append(("wild", ""))
                continue
            tokens.append(("wild", ""))
            i += 1
            continue
        if ch == "^":
            tokens.append(("anchor_start", "") if i == 0 else ("wild", ""))
            i += 1
            continue
        if ch == "$":
            tokens.append(("anchor_end", "$") if i == n - 1 else ("wild", ""))
            i += 1
            continue
        if ch == ".":
            tokens.append(("wild", ""))
            i += 1
            continue
        if ch == "[":
            i += 1
            if i < n and pat[i] == "^":
                i += 1
            if i < n and pat[i] == "]":
                i += 1
            while i < n and pat[i] != "]":
                i += 2 if pat[i] == "\\" else 1
            i += 1
            tokens.append(("wild", ""))
            continue
        if ch == "(":
            depth = 1
            i += 1
            while i < n and depth > 0:
                c2 = pat[i]
                if c2 == "\\":
                    i += 2
                    continue
                if c2 == "[":
                    i += 1
                    if i < n and pat[i] == "^":
                        i += 1
                    if i < n and pat[i] == "]":
                        i += 1
                    while i < n and pat[i] != "]":
                        i += 2 if pat[i] == "\\" else 1
                    i += 1
                    continue
                if c2 == "(":
                    depth += 1
                elif c2 == ")":
                    depth -= 1
                i += 1
            tokens.append(("wild", ""))
            continue
        if ch == "\\":
            if i + 1 >= n:
                return ("fallback", None, False)
            nxt = pat[i + 1]
            if nxt == "A" and i == 0 and not (i + 2 < n and pat[i + 2] in "*+?{"):
                tokens.append(("anchor_start", ""))
            elif nxt in ("Z", "z") and i + 2 == n:
                tokens.append(("anchor_end", nxt))
            elif nxt in "AbBdDsSwWZzafnrtv":
                tokens.append(("wild", ""))
            elif "!" <= nxt <= "~" and not nxt.isalnum():
                tokens.append(("lit", nxt))
            else:
                return ("fallback", None, False)
            i += 2
            continue
        if ch in "\n\r)":
            tokens.append(("wild", ""))
            i += 1
            continue
        tokens.append(("lit", ch))
        i += 1

    runs: list[tuple[str, str]] = []
    for kind, val in tokens:
        if kind == "lit" and runs and runs[-1][0] == "lit":
            runs[-1] = ("lit", runs[-1][1] + val)
        elif kind == "wild" and runs and runs[-1][0] == "wild":
            pass
        else:
            runs.append((kind, val))

    if not runs:
        return ("fallback", None, False)
    if runs[0][0] == "anchor_start" and len(runs) >= 2 and runs[1][0] == "lit":
        return ("prefix", runs[1][1], len(runs) == 2)
    if runs[-1][0] == "anchor_end" and len(runs) >= 2 and runs[-2][0] == "lit":
        return ("suffix", runs[-2][1], False)
    lits = tuple(val for kind, val in runs if kind == "lit" and len(val) >= 4)
    if lits:
        return ("substr", lits, False)
    return ("fallback", None, False)


def _build_indexed_pattern_tables(
    raw_entries: list[tuple[int, str, object, object]]
) -> tuple[tuple, tuple, tuple, dict[str, tuple], tuple]:
    """Partition ``(pat_idx, pat_str, search_fn, payload)`` into prefix/suffix/4-gram/fallback tables."""
    raw_prefixes: list[tuple[str, bool, tuple]] = []
    raw_suffixes: list[tuple[str, tuple]] = []
    raw_substrs: list[tuple[tuple[str, ...], tuple]] = []
    fallbacks: list[tuple] = []

    for pidx, pat_str, sfn, payload in raw_entries:
        ent = (pidx, pat_str, sfn, payload)
        kind, info, is_exact = _classify_pattern_for_router(pat_str)
        if kind == "prefix":
            raw_prefixes.append((info, is_exact, ent))  # type: ignore[arg-type]
        elif kind == "suffix":
            raw_suffixes.append((info, ent))  # type: ignore[arg-type]
        elif kind == "substr":
            raw_substrs.append((info, ent))  # type: ignore[arg-type]
        else:
            fallbacks.append(ent)

    p_lens = {len(lit) for lit, _, _ in raw_prefixes}
    quant_p = len(p_lens) > 8
    p_by_len: dict[int, dict[str, list]] = {}
    for lit, is_exact, ent in raw_prefixes:
        blen = _quantize_pat_lit_len(len(lit)) if quant_p else len(lit)
        bkey = lit if blen == len(lit) else lit[:blen]
        exact_ok = is_exact and (blen == len(lit))
        p_by_len.setdefault(blen, {}).setdefault(bkey, []).append((exact_ok, ent))
    prefix_groups = tuple(
        (plen, {bk: tuple(elist) for bk, elist in bmap.items()})
        for plen, bmap in sorted(p_by_len.items())
    )

    s_lens = {len(lit) for lit, _ in raw_suffixes}
    quant_s = len(s_lens) > 8
    s_by_len: dict[int, dict[str, list]] = {}
    for lit, ent in raw_suffixes:
        blen = _quantize_pat_lit_len(len(lit)) if quant_s else len(lit)
        bkey = lit if blen == len(lit) else lit[-blen:]
        s_by_len.setdefault(blen, {}).setdefault(bkey, []).append(ent)
    suffix_groups = tuple(
        (slen, {bk: tuple(elist) for bk, elist in bmap.items()})
        for slen, bmap in sorted(s_by_len.items())
    )

    gram_freq: dict[str, int] = {}
    for lits, _ in raw_substrs:
        seen_g: set[str] = set()
        for lit in lits:
            for j in range(len(lit) - 3):
                seen_g.add(lit[j : j + 4])
        for g in seen_g:
            gram_freq[g] = gram_freq.get(g, 0) + 1

    gram_map: dict[str, list] = {}
    for lits, ent in raw_substrs:
        best_g: str | None = None
        best_c = 1 << 30
        for lit in lits:
            for j in range(len(lit) - 3):
                g = lit[j : j + 4]
                c = gram_freq[g]
                if c < best_c:
                    best_c = c
                    best_g = g
                    if c == 1:
                        break
            if best_c == 1:
                break
        assert best_g is not None
        gram_map.setdefault(best_g, []).append(ent)
    gram_tbl = {g: tuple(ents) for g, ents in gram_map.items()}
    gram_keys = list(gram_tbl)
    prefilter_searches = tuple(
        re.compile("|".join(re.escape(g) for g in gram_keys[c : c + 200])).search
        for c in range(0, len(gram_keys), 200)
    )
    return (
        prefix_groups,
        suffix_groups,
        prefilter_searches,
        gram_tbl,
        tuple(fallbacks),
    )


def _build_pattern_key_matcher_from_tables(tables: tuple):
    pg, sg, pf, gt, fb = tables

    def _matches_any(
        k: str,
        _pg: tuple = pg,
        _sg: tuple = sg,
        _pf: tuple = pf,
        _gt: dict = gt,
        _fb: tuple = fb,
    ) -> bool:
        nk = len(k)
        for plen, ptbl in _pg:
            if nk >= plen:
                hits = ptbl.get(k[:plen])
                if hits is not None:
                    for exact_ok, (_, _, sfn, _) in hits:
                        if exact_ok or sfn(k) is not None:
                            return True
        if _sg:
            if nk and k[-1] == "\n":
                k_nl = k[:-1]
                nk_nl = nk - 1
                for slen, stbl in _sg:
                    if nk >= slen:
                        hits = stbl.get(k[-slen:])
                        if hits is not None:
                            for _, _, sfn, _ in hits:
                                if sfn(k) is not None:
                                    return True
                    if nk_nl >= slen:
                        hits2 = stbl.get(k_nl[-slen:])
                        if hits2 is not None:
                            for _, _, sfn, _ in hits2:
                                if sfn(k) is not None:
                                    return True
            else:
                for slen, stbl in _sg:
                    if nk >= slen:
                        hits = stbl.get(k[-slen:])
                        if hits is not None:
                            for _, _, sfn, _ in hits:
                                if sfn(k) is not None:
                                    return True
        if _pf and nk >= 4:
            min_s = nk
            for pfs in _pf:
                m = pfs(k)
                if m is not None:
                    ms = m.start()
                    if ms < min_s:
                        min_s = ms
                        if min_s == 0:
                            break
            if min_s <= nk - 4:
                seen_gm: set[str] | None = set() if (nk - min_s) > 4 else None
                for j in range(min_s, nk - 3):
                    g = k[j : j + 4]
                    if seen_gm is not None:
                        if g in seen_gm:
                            continue
                        seen_gm.add(g)
                    hits = _gt.get(g)
                    if hits is not None:
                        for _, _, sfn, _ in hits:
                            if sfn(k) is not None:
                                return True
        for _, _, sfn, _ in _fb:
            if sfn(k) is not None:
                return True
        return False

    return _matches_any


def _build_fused_pattern_and_ap_validator(
    all_entries: list[tuple[int, str, object, object]],
    known_keys: frozenset[str],
    ap_fn_or_false: object,
    fallback_pair: tuple,
):
    pg, sg, pf, gt, fb = _build_indexed_pattern_tables(all_entries)
    fb_pat_fn, fb_ap_fn = fallback_pair
    ap_is_false = ap_fn_or_false is False

    def _fused_pat_ap(
        x: object,
        _pg: tuple = pg,
        _sg: tuple = sg,
        _pf: tuple = pf,
        _gt: dict = gt,
        _fb: tuple = fb,
        _kk: frozenset = known_keys,
        _ap_false: bool = ap_is_false,
        _ap_fn=ap_fn_or_false,
        _fb1=fb_pat_fn,
        _fb2=fb_ap_fn,
    ) -> bool:
        if type(x) is not dict:
            if not isinstance(x, dict):
                return True
            return (_fb1 is None or _fb1(x)) and _fb2(x)
        for k, v in x.items():
            matched_any = False
            nk = len(k)
            for plen, ptbl in _pg:
                if nk >= plen:
                    hits = ptbl.get(k[:plen])
                    if hits is not None:
                        for exact_ok, (_, _, sfn, vfn) in hits:
                            if exact_ok or sfn(k) is not None:
                                matched_any = True
                                if vfn is not _always_true and not vfn(v):
                                    return False
            if _sg:
                if nk and k[-1] == "\n":
                    k_nl = k[:-1]
                    nk_nl = nk - 1
                    seen_sfx: set[int] = set()
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for pidx, _, sfn, vfn in hits:
                                    seen_sfx.add(pidx)
                                    if sfn(k) is not None:
                                        matched_any = True
                                        if vfn is not _always_true and not vfn(v):
                                            return False
                        if nk_nl >= slen:
                            hits2 = stbl.get(k_nl[-slen:])
                            if hits2 is not None:
                                for pidx, _, sfn, vfn in hits2:
                                    if pidx not in seen_sfx and sfn(k) is not None:
                                        matched_any = True
                                        if vfn is not _always_true and not vfn(v):
                                            return False
                else:
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for _, _, sfn, vfn in hits:
                                    if sfn(k) is not None:
                                        matched_any = True
                                        if vfn is not _always_true and not vfn(v):
                                            return False
            if _pf and nk >= 4:
                min_s = nk
                for pfs in _pf:
                    m = pfs(k)
                    if m is not None:
                        ms = m.start()
                        if ms < min_s:
                            min_s = ms
                            if min_s == 0:
                                break
                if min_s <= nk - 4:
                    seen_gm: set[str] | None = set() if (nk - min_s) > 4 else None
                    for j in range(min_s, nk - 3):
                        g = k[j : j + 4]
                        if seen_gm is not None:
                            if g in seen_gm:
                                continue
                            seen_gm.add(g)
                        hits = _gt.get(g)
                        if hits is not None:
                            for _, _, sfn, vfn in hits:
                                if sfn(k) is not None:
                                    matched_any = True
                                    if vfn is not _always_true and not vfn(v):
                                        return False
            for _, _, sfn, vfn in _fb:
                if sfn(k) is not None:
                    matched_any = True
                    if vfn is not _always_true and not vfn(v):
                        return False
            if not matched_any and k not in _kk:
                if _ap_false or not _ap_fn(v):  # type: ignore[operator]
                    return False
        return True

    return _fused_pat_ap


def _build_fast_pattern_props_validator(
    raw_entries: list[tuple[int, str, object, object]]
):
    pg, sg, pf, gt, fb = _build_indexed_pattern_tables(raw_entries)

    def _pat_props_indexed(
        x: object,
        _pg: tuple = pg,
        _sg: tuple = sg,
        _pf: tuple = pf,
        _gt: dict = gt,
        _fb: tuple = fb,
    ) -> bool:
        if not isinstance(x, dict):
            return True
        for k, v in x.items():
            nk = len(k)
            for plen, ptbl in _pg:
                if nk >= plen:
                    hits = ptbl.get(k[:plen])
                    if hits is not None:
                        for exact_ok, (_, _, sfn, vfn) in hits:
                            if (exact_ok or sfn(k) is not None) and not vfn(v):
                                return False
            if _sg:
                if nk and k[-1] == "\n":
                    k_nl = k[:-1]
                    nk_nl = nk - 1
                    seen_sfx: set[int] = set()
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for pidx, _, sfn, vfn in hits:
                                    seen_sfx.add(pidx)
                                    if sfn(k) is not None and not vfn(v):
                                        return False
                        if nk_nl >= slen:
                            hits2 = stbl.get(k_nl[-slen:])
                            if hits2 is not None:
                                for pidx, _, sfn, vfn in hits2:
                                    if (
                                        pidx not in seen_sfx
                                        and sfn(k) is not None
                                        and not vfn(v)
                                    ):
                                        return False
                else:
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for _, _, sfn, vfn in hits:
                                    if sfn(k) is not None and not vfn(v):
                                        return False
            if _pf and nk >= 4:
                min_s = nk
                for pfs in _pf:
                    m = pfs(k)
                    if m is not None:
                        ms = m.start()
                        if ms < min_s:
                            min_s = ms
                            if min_s == 0:
                                break
                if min_s <= nk - 4:
                    seen_gm: set[str] | None = set() if (nk - min_s) > 4 else None
                    for j in range(min_s, nk - 3):
                        g = k[j : j + 4]
                        if seen_gm is not None:
                            if g in seen_gm:
                                continue
                            seen_gm.add(g)
                        hits = _gt.get(g)
                        if hits is not None:
                            for _, _, sfn, vfn in hits:
                                if sfn(k) is not None and not vfn(v):
                                    return False
            for _, _, sfn, vfn in _fb:
                if sfn(k) is not None and not vfn(v):
                    return False
        return True

    return _pat_props_indexed


def _build_localizer_pattern_props_router(
    raw_entries: list[tuple[int, str, object, object]]
):
    pg, sg, pf, gt, fb = _build_indexed_pattern_tables(raw_entries)

    def _collect_failing(
        subinstance: dict,
        _pg: tuple = pg,
        _sg: tuple = sg,
        _pf: tuple = pf,
        _gt: dict = gt,
        _fb: tuple = fb,
    ) -> list[tuple[int, int, str, object, str, object]]:
        failing: list[tuple[int, int, str, object, str, object]] = []
        for key_idx, (prop, p_val) in enumerate(subinstance.items()):
            nk = len(prop)
            for plen, ptbl in _pg:
                if nk >= plen:
                    hits = ptbl.get(prop[:plen])
                    if hits is not None:
                        for exact_ok, (pidx, pat_str, sfn, payload) in hits:
                            if exact_ok or sfn(prop) is not None:
                                p_sub, raw_pfn = payload
                                if raw_pfn is not None:
                                    try:
                                        if raw_pfn(p_val):
                                            continue
                                    except (
                                        RecursionError,
                                        ArithmeticError,
                                        ValueError,
                                        TypeError,
                                    ):
                                        pass
                                failing.append(
                                    (pidx, key_idx, prop, p_val, pat_str, p_sub)
                                )
            if _sg:
                if nk and prop[-1] == "\n":
                    k_nl = prop[:-1]
                    nk_nl = nk - 1
                    seen_sfx: set[int] = set()
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(prop[-slen:])
                            if hits is not None:
                                for pidx, pat_str, sfn, payload in hits:
                                    seen_sfx.add(pidx)
                                    if sfn(prop) is not None:
                                        p_sub, raw_pfn = payload
                                        if raw_pfn is not None:
                                            try:
                                                if raw_pfn(p_val):
                                                    continue
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                pass
                                        failing.append(
                                            (pidx, key_idx, prop, p_val, pat_str, p_sub)
                                        )
                        if nk_nl >= slen:
                            hits2 = stbl.get(k_nl[-slen:])
                            if hits2 is not None:
                                for pidx, pat_str, sfn, payload in hits2:
                                    if pidx not in seen_sfx and sfn(prop) is not None:
                                        p_sub, raw_pfn = payload
                                        if raw_pfn is not None:
                                            try:
                                                if raw_pfn(p_val):
                                                    continue
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                pass
                                        failing.append(
                                            (pidx, key_idx, prop, p_val, pat_str, p_sub)
                                        )
                else:
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(prop[-slen:])
                            if hits is not None:
                                for pidx, pat_str, sfn, payload in hits:
                                    if sfn(prop) is not None:
                                        p_sub, raw_pfn = payload
                                        if raw_pfn is not None:
                                            try:
                                                if raw_pfn(p_val):
                                                    continue
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                pass
                                        failing.append(
                                            (pidx, key_idx, prop, p_val, pat_str, p_sub)
                                        )
            if _pf and nk >= 4 and any(pfs(prop) is not None for pfs in _pf):
                seen_gm: set[str] | None = set() if nk > 4 else None
                for j in range(nk - 3):
                    g = prop[j : j + 4]
                    if seen_gm is not None:
                        if g in seen_gm:
                            continue
                        seen_gm.add(g)
                    hits = _gt.get(g)
                    if hits is not None:
                        for pidx, pat_str, sfn, payload in hits:
                            if sfn(prop) is not None:
                                p_sub, raw_pfn = payload
                                if raw_pfn is not None:
                                    try:
                                        if raw_pfn(p_val):
                                            continue
                                    except (
                                        RecursionError,
                                        ArithmeticError,
                                        ValueError,
                                        TypeError,
                                    ):
                                        pass
                                failing.append(
                                    (pidx, key_idx, prop, p_val, pat_str, p_sub)
                                )
            for pidx, pat_str, sfn, payload in _fb:
                if sfn(prop) is not None:
                    p_sub, raw_pfn = payload
                    if raw_pfn is not None:
                        try:
                            if raw_pfn(p_val):
                                continue
                        except (
                            RecursionError,
                            ArithmeticError,
                            ValueError,
                            TypeError,
                        ):
                            pass
                    failing.append((pidx, key_idx, prop, p_val, pat_str, p_sub))
        if len(failing) > 1:
            failing.sort(key=lambda item: (item[0], item[1]))
        return failing

    return _collect_failing


def _combine_check_list(checks: list):
    n_c = len(checks)
    if n_c == 0:
        return _always_true
    if n_c == 1:
        return checks[0]
    if n_c == 2:
        c0, c1 = checks
        return lambda x, _f0=c0, _f1=c1: _f0(x) and _f1(x)
    if n_c == 3:
        c0, c1, c2 = checks
        return lambda x, _f0=c0, _f1=c1, _f2=c2: _f0(x) and _f1(x) and _f2(x)
    ct = tuple(checks)

    def _run_all(x: object, _cs=ct) -> bool:
        for fn in _cs:
            if not fn(x):
                return False
        return True

    return _run_all


_FUSED_KEY_PLAN_MISS = object()


def _build_c_fused_prop_pat_ap_validator(
    pn_fn,
    props_compiled: dict[str, tuple[object, frozenset[type]]],
    pats_compiled: list[tuple[int, str, object, object, frozenset[type]]],
    has_ap: bool,
    ap_forbid: bool,
    ap_fn,
    ap_uncond: frozenset[type],
    comb_match_fn,
    dict_subclass_fallback,
):
    """Fused C-level ``x.keys() <= all_vk`` + per-key dispatch plan cache for ``type(x) is dict``."""
    use_indexed_pats = len(pats_compiled) >= 8
    idx_tables = (
        _build_indexed_pattern_tables(
            [
                (pidx, pk, sfn, (vfn, vu))
                for pidx, pk, sfn, vfn, vu in pats_compiled
            ]
        )
        if use_indexed_pats
        else None
    )
    pats_tuple = tuple(pats_compiled)
    state_box: list[
        tuple[
            dict[str, object],
            frozenset[str],
            frozenset[str],
            frozenset[str],
            frozenset[str],
        ]
    ] = [({}, frozenset(), frozenset(), frozenset(), frozenset())]

    def _resolve_key(k: object) -> tuple[object, frozenset[type]]:
        if pn_fn is not _always_true and not pn_fn(k):
            return (False, frozenset())
        if not isinstance(k, str):
            return (False, frozenset()) if ap_forbid else (ap_fn, ap_uncond)
        fns = []
        uncond = _CONCRETE_JSON_TYPES_SET
        in_props = k in props_compiled
        if in_props:
            pfn, pu = props_compiled[k]
            uncond = uncond & pu
            if pfn is not _always_true:
                fns.append(pfn)
        if idx_tables is not None:
            pg, sg, pf, gt, fb_t = idx_tables
            nk = len(k)
            seen_pidx: set[int] = set()
            matched_hits: list[tuple[int, object, frozenset[type]]] = []
            for plen, ptbl in pg:
                if nk >= plen:
                    hits = ptbl.get(k[:plen])
                    if hits is not None:
                        for exact_ok, (pidx, _, sfn, (vfn, vu)) in hits:
                            if pidx not in seen_pidx and (
                                exact_ok or sfn(k) is not None
                            ):
                                seen_pidx.add(pidx)
                                matched_hits.append((pidx, vfn, vu))
            if sg:
                if nk and k[-1] == "\n":
                    k_nl = k[:-1]
                    nk_nl = nk - 1
                    for slen, stbl in sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for pidx, _, sfn, (vfn, vu) in hits:
                                    if pidx not in seen_pidx and sfn(k) is not None:
                                        seen_pidx.add(pidx)
                                        matched_hits.append((pidx, vfn, vu))
                        if nk_nl >= slen:
                            hits2 = stbl.get(k_nl[-slen:])
                            if hits2 is not None:
                                for pidx, _, sfn, (vfn, vu) in hits2:
                                    if pidx not in seen_pidx and sfn(k) is not None:
                                        seen_pidx.add(pidx)
                                        matched_hits.append((pidx, vfn, vu))
                else:
                    for slen, stbl in sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for pidx, _, sfn, (vfn, vu) in hits:
                                    if pidx not in seen_pidx and sfn(k) is not None:
                                        seen_pidx.add(pidx)
                                        matched_hits.append((pidx, vfn, vu))
            if pf and nk >= 4 and any(pfs(k) is not None for pfs in pf):
                for j in range(nk - 3):
                    hits = gt.get(k[j : j + 4])
                    if hits is not None:
                        for pidx, _, sfn, (vfn, vu) in hits:
                            if pidx not in seen_pidx and sfn(k) is not None:
                                seen_pidx.add(pidx)
                                matched_hits.append((pidx, vfn, vu))
            for pidx, _, sfn, (vfn, vu) in fb_t:
                if pidx not in seen_pidx and sfn(k) is not None:
                    seen_pidx.add(pidx)
                    matched_hits.append((pidx, vfn, vu))
            if len(matched_hits) > 1:
                matched_hits.sort(key=lambda item: item[0])
            for _, vfn, vu in matched_hits:
                uncond = uncond & vu
                if vfn is not _always_true:
                    fns.append(vfn)
        else:
            for _, _, sfn, vfn, vu in pats_tuple:
                if sfn(k) is not None:  # type: ignore[operator]
                    uncond = uncond & vu
                    if vfn is not _always_true:
                        fns.append(vfn)
        if has_ap and not in_props and (comb_match_fn is None or not comb_match_fn(k)):
            if ap_forbid:
                return (False, frozenset())
            uncond = uncond & ap_uncond
            if ap_fn is not _always_true:
                fns.append(ap_fn)
        if not fns:
            return (True, _CONCRETE_JSON_TYPES_SET)
        return (_combine_check_list(fns), uncond)

    def _check_fused_obj(
        x: object,
        _sbox: list = state_box,
        _rk=_resolve_key,
        _sub_fb=dict_subclass_fallback,
        _str_only: frozenset = _FAST_STR_TYPES,
        _sc4: frozenset = _SCALAR4_EXACT_TYPES,
        _miss: object = _FUSED_KEY_PLAN_MISS,
    ) -> bool:
        if type(x) is not dict:
            if not isinstance(x, dict):
                return True
            return _sub_fb(x)
        plans, all_vk, str_uk, sc4_uk, bad_vk = _sbox[0]
        xks = x.keys()
        if xks <= all_vk:
            if xks <= str_uk:
                vtypes = set(map(type, x.values()))
                if vtypes <= _str_only:
                    return True
                if xks <= sc4_uk and vtypes <= _sc4:
                    return True
            for k, v in x.items():
                p = plans[k]
                if p is not True and not p(v):  # type: ignore[operator]
                    return False
            return True

        keep_existing = len(plans) < 4096
        new_plans = dict(plans) if keep_existing else {}
        new_vk = set(all_vk) if keep_existing else set()
        new_str = set(str_uk) if keep_existing else set()
        new_sc4 = set(sc4_uk) if keep_existing else set()
        new_bad = set(bad_vk) if (keep_existing and len(bad_vk) < 1024) else set()
        changed = False
        ok_all = True
        for k, v in x.items():
            if type(k) is str and k in new_bad:
                ok_all = False
                break
            p = new_plans.get(k, _miss)
            if p is _miss:
                if type(k) is str:
                    p, unc = _rk(k)
                    if len(k) <= 256:
                        if p is False:
                            new_bad.add(k)
                        else:
                            new_plans[k] = p
                            new_vk.add(k)
                            if str in unc:
                                new_str.add(k)
                            if _sc4 <= unc:
                                new_sc4.add(k)
                        changed = True
                else:
                    p, _ = _rk(k)
            if p is False or (p is not True and not p(v)):  # type: ignore[operator]
                ok_all = False
                break
        if changed:
            _sbox[0] = (
                new_plans,
                frozenset(new_vk),
                frozenset(new_str),
                frozenset(new_sc4),
                frozenset(new_bad),
            )
        return ok_all

    return _check_fused_obj


class _SchemaMemoTLS(threading.local):
    """Per-thread generation-counted ``$defs``/``$ref`` memo state with O(1) entry/teardown and zero object retention."""

    __slots__ = ("active", "gen", "cur_gen", "cells", "pool")

    def __init__(self) -> None:
        self.active: bool = False
        self.gen: int = 0
        self.cur_gen: int = 0
        self.cells: list[list[object]] | None = None
        self.pool: list[list[object]] | None = None


def _count_internal_ref_targets(
    root_schema: dict,
    anchors: dict[str, dict],
    has_nested_id: bool,
) -> dict[int, int]:
    """Iteratively count reference multiplicities by ``id(target_node)`` without deep Python stack recursion."""
    counts: dict[int, int] = {}
    stack: list[object] = [root_schema]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            cid = id(cur)
            if cid in seen:
                continue
            seen.add(cid)
            for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
                if rk in cur:
                    tgt = _resolve_internal_ref(
                        root_schema,
                        cur[rk],
                        anchors,
                        has_nested_id,
                        is_dynamic=is_dyn,
                    )
                    if isinstance(tgt, dict):
                        tid = id(tgt)
                        counts[tid] = counts.get(tid, 0) + 1
            for k, v in cur.items():
                if k not in ("const", "enum", "default", "examples") and isinstance(
                    v, (dict, list)
                ):
                    stack.append(v)
        elif isinstance(cur, list):
            for el in cur:
                if isinstance(el, (dict, list)):
                    stack.append(el)
    return counts


def _compile_fast_draft202012(
    schema: object,
    *,
    _prevalidated: bool = False,
    _localizer_ctx: dict[str, object] | None = None,
):
    """Compile self-contained Draft 2020-12 ``schema`` into a fast bool closure."""
    partial_mode = _localizer_ctx is not None
    if not partial_mode:
        if not _prevalidated and not _fast_is_valid_draft202012_schema(schema):
            return None
        if isinstance(schema, bool):
            return _always_true if schema else _always_false
    else:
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
    if "$vocabulary" in schema or "$recursiveAnchor" in schema or "$recursiveRef" in schema:
        return None
    if not partial_mode:
        all_meta_valid = True
        valid_node_ids: set[int] | None = None
    elif _prevalidated:
        all_meta_valid = True
        valid_node_ids = None
    else:
        assert _localizer_ctx is not None
        if "valid_node_ids" in _localizer_ctx:
            valid_node_ids = _localizer_ctx["valid_node_ids"]  # type: ignore[assignment]
            all_meta_valid = bool(_localizer_ctx["all_meta_valid"])
        else:
            valid_node_ids = set()
            all_meta_valid = _collect_valid_draft202012_node_ids(
                schema, valid_node_ids
            )
            _localizer_ctx["valid_node_ids"] = valid_node_ids
            _localizer_ctx["all_meta_valid"] = all_meta_valid

    if partial_mode and "anchors" in _localizer_ctx:  # type: ignore[operator]
        anchors: dict[str, dict] = _localizer_ctx["anchors"]  # type: ignore[index,assignment]
        has_nested_id: bool = bool(_localizer_ctx["has_nested_id"])  # type: ignore[index]
    else:
        anchors, has_nested_id = _index_schema_anchors_and_ids(schema)
        if partial_mode:
            assert _localizer_ctx is not None
            _localizer_ctx["anchors"] = anchors
            _localizer_ctx["has_nested_id"] = has_nested_id

    raw_defs = schema.get("$defs")
    root_defs: dict[str, object] = raw_defs if isinstance(raw_defs, dict) else {}
    raw_definitions = schema.get("definitions")
    root_definitions: dict[str, object] = (
        raw_definitions if isinstance(raw_definitions, dict) else {}
    )
    def_name_by_id: dict[int, tuple[str, str]] = {}
    for dn, dv in root_defs.items():
        if isinstance(dv, dict):
            def_name_by_id[id(dv)] = ("$defs", dn)
    for dn, dv in root_definitions.items():
        if isinstance(dv, dict) and id(dv) not in def_name_by_id:
            def_name_by_id[id(dv)] = ("definitions", dn)

    def _resolve_static_ref(ref_str: object, *, is_dynamic: bool = False):
        return _resolve_internal_ref(
            schema, ref_str, anchors, has_nested_id, is_dynamic=is_dynamic
        )

    bucket_memo: dict[int, object] = {}
    disc_memo: dict[int, object] = (
        _localizer_ctx.setdefault("disc_memo", {})  # type: ignore[assignment]
        if partial_mode
        else {}
    )
    if partial_mode and "ref_target_counts" in _localizer_ctx:  # type: ignore[operator]
        ref_target_counts: dict[int, int] = _localizer_ctx["ref_target_counts"]  # type: ignore[index,assignment]
    else:
        ref_target_counts = _count_internal_ref_targets(
            schema, anchors, has_nested_id
        )
        if partial_mode:
            assert _localizer_ctx is not None
            _localizer_ctx["ref_target_counts"] = ref_target_counts

    root_slot: list[object] = [None]
    ref_slots: dict[int, list[object]] = {}
    pending_targets: list[tuple[dict, list[object]]] = []
    ref_stack_depth: list[int] = [0]
    inline_node_memo: dict[int, object] = {}
    eval_props_fns: dict[int, object] = {}
    eval_items_fns: dict[int, object] = {}
    memo_tls = _SchemaMemoTLS()
    memo_count: list[int] = [0]

    loc_node_fns: dict[int, object] | None = (
        _localizer_ctx["node_fns"] if partial_mode else None  # type: ignore[index,assignment]
    )
    loc_raw_fns: dict[int, object] | None = (
        _localizer_ctx["raw_fns"] if partial_mode else None  # type: ignore[index,assignment]
    )
    loc_kept: list[object] | None = (
        _localizer_ctx["kept_nodes"] if partial_mode else None  # type: ignore[index,assignment]
    )
    loc_tls: _LocalizerCacheTLS | None = (
        _localizer_ctx["tls"] if partial_mode else None  # type: ignore[index,assignment]
    )
    forbid_root_ref = bool(_localizer_ctx.get("forbid_root_ref")) if partial_mode else False  # type: ignore[union-attr]
    forbid_target_ids: frozenset[int] = (
        _localizer_ctx.get("forbid_target_ids", frozenset()) if partial_mode else frozenset()  # type: ignore[union-attr,assignment]
    )
    allow_root_ref = (not forbid_root_ref) and not any(
        k not in _SUPPORTED_COMPILE_KEYS and not k.startswith("x-") for k in schema
    )
    used_lazy_root: list[bool] = [False]
    used_lazy_targets: set[int] = set()
    failed_partial_ids: set[int] = set()

    def _is_recursive_json_value_target(tgt: dict) -> bool:
        info = def_name_by_id.get(id(tgt))
        if info is None:
            return False
        sec, dn = info
        if sec == "$defs":
            return _is_recursive_json_value_def(tgt, dn)
        core = {
            k: v
            for k, v in tgt.items()
            if k not in ("$comment", "title", "description")
        }
        comb = (
            core.get("oneOf")
            if core.keys() == {"oneOf"}
            else core.get("anyOf")
            if core.keys() == {"anyOf"}
            else None
        )
        if not isinstance(comb, list) or len(comb) != 6:
            return False
        self_ref = {"$ref": f"#/{sec}/{dn}"}
        expected = [
            {"type": "null"},
            {"type": "boolean"},
            {"type": "number"},
            {"type": "string"},
            {"type": "array", "items": self_ref},
            {"type": "object", "additionalProperties": self_ref},
        ]
        cleaned = [
            {
                k: v
                for k, v in arm.items()
                if k not in ("$comment", "title", "description")
            }
            for arm in comb
            if isinstance(arm, dict)
        ]
        return len(cleaned) == 6 and all(req in cleaned for req in expected)

    def _finalize_target_slot(tgt_node: dict, slot: list[object]) -> object:
        tid = id(tgt_node)
        c_def = _compile_node(tgt_node, is_root=False)
        if c_def is None:
            ref_slots[tid] = _FAILED_DEF_SLOT
            return None
        if c_def in (_always_true, _always_false):
            slot[0] = c_def
            return c_def
        if ref_target_counts.get(tid, 0) >= 2:
            buckets = _inferred_type_buckets(
                tgt_node, root_defs, 0, bucket_memo, _resolve_static_ref
            )
            if buckets is None or "object" in buckets or "array" in buckets:
                cell_idx = memo_count[0]
                memo_count[0] = cell_idx + 1

                def _memo_def(
                    x: object,
                    _fn=c_def,
                    _idx: int = cell_idx,
                    _tls: _SchemaMemoTLS = memo_tls,
                ) -> bool:
                    cells = _tls.cells
                    if cells is not None:
                        cell = cells[_idx]
                        g = _tls.cur_gen
                        oid = id(x)
                        if cell[0] == g and cell[1] == oid:
                            return cell[2]  # type: ignore[return-value]
                        res = _fn(x)
                        cell[0] = g
                        cell[1] = oid
                        cell[2] = res
                        return res
                    return _fn(x)

                slot[0] = _memo_def
                return _memo_def
        slot[0] = c_def
        return c_def

    def _compile_ref(ref: object, *, is_dynamic: bool = False):
        tgt = _resolve_static_ref(ref, is_dynamic=is_dynamic)
        if tgt is None:
            return None
        if isinstance(tgt, bool):
            return _always_true if tgt else _always_false
        if tgt is schema:
            if not allow_root_ref:
                return None
            if root_slot[0] is None:
                used_lazy_root[0] = True
            return root_slot[0] or (lambda x, _s=root_slot: _s[0](x))
        tid = id(tgt)
        if tid in forbid_target_ids:
            return None
        if tid in ref_slots:
            s = ref_slots[tid]
            if s is _FAILED_DEF_SLOT:
                return None
            if s[0] is None:
                used_lazy_targets.add(tid)
            return s[0] or (lambda x, _s=s: _s[0](x))
        slot: list[object] = [None]
        ref_slots[tid] = slot
        if _is_recursive_json_value_target(tgt):
            slot[0] = _fast_json_value
            if partial_mode:
                _record_partial_fn(tgt, _fast_json_value)
                _walk_partial_children(tgt)
            return _fast_json_value
        if ref_stack_depth[0] >= 32:
            used_lazy_targets.add(tid)
            pending_targets.append((tgt, slot))
            return lambda x, _s=slot: _s[0](x)
        ref_stack_depth[0] += 1
        try:
            return _finalize_target_slot(tgt, slot)
        finally:
            ref_stack_depth[0] -= 1

    def _record_partial_fn(node: dict, raw_fn: object) -> object:
        assert loc_node_fns is not None and loc_raw_fns is not None
        assert loc_kept is not None and loc_tls is not None
        nid = id(node)
        existing = loc_node_fns.get(nid)
        if existing is not None:
            return existing
        loc_kept.append(node)
        loc_raw_fns[nid] = raw_fn
        if raw_fn in (_always_true, _always_false):
            loc_node_fns[nid] = raw_fn
            return raw_fn
        tv_r = node.get("type")
        if isinstance(tv_r, str):
            if tv_r not in ("object", "array"):
                loc_node_fns[nid] = raw_fn
                return raw_fn
            if (
                tv_r == "object"
                and node.get("additionalProperties") is False
                and "patternProperties" not in node
                and len(node.get("properties", ())) < 32
            ):
                loc_node_fns[nid] = raw_fn
                return raw_fn
        elif "const" in node and type(node["const"]) not in (dict, list):
            loc_node_fns[nid] = raw_fn
            return raw_fn
        else:
            nbuckets = _inferred_type_buckets(
                node, root_defs, 0, bucket_memo, _resolve_static_ref
            )
            if (
                nbuckets is not None
                and "object" not in nbuckets
                and "array" not in nbuckets
            ):
                loc_node_fns[nid] = raw_fn
                return raw_fn
        cid = nid
        if "$ref" in node and node.keys() <= _PURE_REF_ALLOWED_KEYS:
            rtgt_c = _resolve_static_ref(node["$ref"], is_dynamic=False)
            if isinstance(rtgt_c, dict):
                cid = id(rtgt_c)

        def _cached_loc_fn(
            x: object,
            _fn=raw_fn,
            _cid: int = cid,
            _tls: _LocalizerCacheTLS = loc_tls,
        ) -> bool:
            tx = type(x)
            if (tx is list or tx is dict) and len(x) >= 32:
                c = _tls.current_cache
                if c is not None:
                    ck = (_cid, id(x))
                    hit = c.get(ck)
                    if hit is not None:
                        return hit[1]
                    res = _fn(x)  # type: ignore[operator]
                    if len(c) >= 4096:
                        c.clear()
                    c[ck] = (x, res)
                    return res
            return _fn(x)  # type: ignore[operator]

        loc_node_fns[nid] = _cached_loc_fn
        return _cached_loc_fn

    def _walk_partial_children(d: dict) -> None:
        for sk in (
            "items",
            "contains",
            "additionalProperties",
            "propertyNames",
            "not",
            "if",
            "then",
            "else",
            "unevaluatedItems",
            "unevaluatedProperties",
        ):
            sv = d.get(sk)
            if isinstance(sv, dict):
                _compile_node(sv, is_root=False)
        for lk in ("prefixItems", "allOf", "anyOf", "oneOf"):
            lv = d.get(lk)
            if isinstance(lv, list):
                for el in lv:
                    if isinstance(el, dict):
                        _compile_node(el, is_root=False)
        for mk in (
            "properties",
            "patternProperties",
            "dependentSchemas",
            "$defs",
            "definitions",
        ):
            mv = d.get(mk)
            if isinstance(mv, dict):
                for el in mv.values():
                    if isinstance(el, dict):
                        _compile_node(el, is_root=False)

    def _static_evaluated_props(
        node: object, visited: set[int] | None = None
    ) -> tuple[bool, set[str], list[re.Pattern[str]]]:
        if isinstance(node, bool):
            return (True, set(), [])
        if not isinstance(node, dict):
            return (False, set(), [])
        nid = id(node)
        if visited is not None:
            if nid in visited:
                return (False, set(), [])
            up_c = node.get("unevaluatedProperties")
            if up_c is not None and up_c is not False:
                return (False, set(), [])
            next_vis = visited | {nid}
        else:
            next_vis = {nid}
        for dyn_kw in ("anyOf", "oneOf", "if", "dependentSchemas"):
            if dyn_kw in node:
                return (False, set(), [])
        ap_c = node.get("additionalProperties")
        if ap_c is not None and ap_c is not False:
            return (False, set(), [])
        keys: set[str] = set()
        pats: list[re.Pattern[str]] = []
        pm_c = node.get("properties")
        if isinstance(pm_c, dict):
            keys.update(pm_c.keys())
        patm_c = node.get("patternProperties")
        if isinstance(patm_c, dict):
            for pk in patm_c:
                rx = _compile_cached_regex(pk)
                if rx is None:
                    return (False, set(), [])
                pats.append(rx)
        for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
            if rk in node:
                tgt = _resolve_static_ref(node[rk], is_dynamic=is_dyn)
                if tgt is None:
                    return (False, set(), [])
                ok_r, r_k, r_p = _static_evaluated_props(tgt, next_vis)
                if not ok_r:
                    return (False, set(), [])
                keys |= r_k
                pats.extend(r_p)
        if "allOf" in node:
            for arm in node["allOf"]:
                ok_a, a_k, a_p = _static_evaluated_props(arm, next_vis)
                if not ok_a:
                    return (False, set(), [])
                keys |= a_k
                pats.extend(a_p)
        return (True, keys, pats)

    def _compile_sub_for_collector(sub: object):
        if sub is schema:
            if not allow_root_ref:
                return None
            if root_slot[0] is None:
                used_lazy_root[0] = True
            return root_slot[0] or (lambda x, _s=root_slot: _s[0](x))
        return _compile_node(sub, is_root=False)

    def _build_eval_props_collector(node: object):
        if isinstance(node, bool):
            return lambda _x, _out: None
        if not isinstance(node, dict):
            return None
        nid = id(node)
        existing_c = eval_props_fns.get(nid)
        if existing_c is not None:
            return None if existing_c is False else existing_c
        box: list[object] = [None]
        fn_proxy = lambda x, out, _b=box: _b[0](x, out)
        eval_props_fns[nid] = fn_proxy

        def _fail():
            eval_props_fns[nid] = False
            return None

        steps = []
        for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
            if rk in node:
                tgt = _resolve_static_ref(node[rk], is_dynamic=is_dyn)
                if tgt is None:
                    return _fail()
                sub_c = _build_eval_props_collector(tgt)
                if sub_c is None:
                    return _fail()
                steps.append(sub_c)
        pm_c = node.get("properties")
        if isinstance(pm_c, dict) and pm_c:
            pks = frozenset(pm_c.keys())
            steps.append(
                lambda x, out, _pks=pks: out.update(_pks & x.keys())
                if type(x) is dict
                else out.update(_pks & set(x.keys()))
            )
        for kw in ("additionalProperties", "unevaluatedProperties"):
            if kw in node and node[kw] is not False:
                sub_vfn = _compile_sub_for_collector(node[kw])
                if sub_vfn is None:
                    return _fail()
                if sub_vfn is _always_true:
                    steps.append(
                        lambda x, out: out.update(x)
                        if type(x) is dict
                        else out.update(k for k, _ in x.items())
                    )
                else:
                    steps.append(
                        lambda x, out, _vf=sub_vfn: out.update(
                            k for k, v in x.items() if _vf(v)
                        )
                    )
        patm_c = node.get("patternProperties")
        if isinstance(patm_c, dict) and patm_c:
            rxs_list = []
            for pk in patm_c:
                rx = _compile_cached_regex(pk)
                if rx is None:
                    return _fail()
                rxs_list.append(rx.search)
            rxs_t = tuple(rxs_list)
            steps.append(
                lambda x, out, _rxs=rxs_t: out.update(
                    k for k in x if any(s(k) for s in _rxs)
                )
            )
        ds_c = node.get("dependentSchemas")
        if isinstance(ds_c, dict) and ds_c:
            ds_pairs = []
            for dk, dv in ds_c.items():
                dcf = _build_eval_props_collector(dv)
                if dcf is None:
                    return _fail()
                ds_pairs.append((dk, dcf))
            ds_t = tuple(ds_pairs)

            def _ds_step(x: dict, out: set, _dsc: tuple = ds_t) -> None:
                for dk, cf in _dsc:
                    if dk in x:
                        cf(x, out)

            steps.append(_ds_step)
        for comb_kw in ("allOf", "oneOf", "anyOf"):
            if comb_kw in node:
                arms_pairs = []
                for arm in node[comb_kw]:
                    avf = _compile_sub_for_collector(arm)
                    acf = _build_eval_props_collector(arm)
                    if avf is None or acf is None:
                        return _fail()
                    arms_pairs.append((avf, acf))
                arms_t = tuple(arms_pairs)

                def _comb_step(x: dict, out: set, _ac: tuple = arms_t) -> None:
                    for vf, cf in _ac:
                        if vf(x):
                            cf(x, out)

                steps.append(_comb_step)
        if "if" in node:
            if_vf = _compile_sub_for_collector(node["if"])
            if_cf = _build_eval_props_collector(node["if"])
            if if_vf is None or if_cf is None:
                return _fail()
            th_cf = None
            if "then" in node:
                th_cf = _build_eval_props_collector(node["then"])
                if th_cf is None:
                    return _fail()
            el_cf = None
            if "else" in node:
                el_cf = _build_eval_props_collector(node["else"])
                if el_cf is None:
                    return _fail()

            def _if_step(
                x: dict,
                out: set,
                _iv=if_vf,
                _ic=if_cf,
                _tc=th_cf,
                _ec=el_cf,
            ) -> None:
                if _iv(x):
                    _ic(x, out)
                    if _tc is not None:
                        _tc(x, out)
                elif _ec is not None:
                    _ec(x, out)

            steps.append(_if_step)
        st = tuple(steps)

        def _run_collect(x: dict, out: set, _st: tuple = st) -> None:
            for s in _st:
                s(x, out)

        box[0] = _run_collect
        eval_props_fns[nid] = _run_collect
        return _run_collect

    def _build_eval_items_collector(node: object):
        if isinstance(node, bool):
            return lambda _x, _out: None
        if not isinstance(node, dict):
            return None
        nid = id(node)
        existing_i = eval_items_fns.get(nid)
        if existing_i is not None:
            return None if existing_i is False else existing_i
        if "items" in node:
            fn_all = lambda x, out: out.update(range(len(x)))
            eval_items_fns[nid] = fn_all
            return fn_all
        box: list[object] = [None]
        eval_items_fns[nid] = lambda x, out, _b=box: _b[0](x, out)

        def _fail_i():
            eval_items_fns[nid] = False
            return None

        steps = []
        for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
            if rk in node:
                tgt = _resolve_static_ref(node[rk], is_dynamic=is_dyn)
                if tgt is None:
                    return _fail_i()
                sub_ic = _build_eval_items_collector(tgt)
                if sub_ic is None:
                    return _fail_i()
                steps.append(sub_ic)
        if "prefixItems" in node:
            plen_c = len(node["prefixItems"])
            steps.append(
                lambda x, out, _p=plen_c: out.update(range(min(_p, len(x))))
            )
        if "if" in node:
            if_vf = _compile_sub_for_collector(node["if"])
            if_cf = _build_eval_items_collector(node["if"])
            if if_vf is None or if_cf is None:
                return _fail_i()
            th_cf = None
            if "then" in node:
                th_cf = _build_eval_items_collector(node["then"])
                if th_cf is None:
                    return _fail_i()
            el_cf = None
            if "else" in node:
                el_cf = _build_eval_items_collector(node["else"])
                if el_cf is None:
                    return _fail_i()

            def _if_i(
                x: list,
                out: set,
                _iv=if_vf,
                _ic=if_cf,
                _tc=th_cf,
                _ec=el_cf,
            ) -> None:
                if _iv(x):
                    _ic(x, out)
                    if _tc is not None:
                        _tc(x, out)
                elif _ec is not None:
                    _ec(x, out)

            steps.append(_if_i)
        for kw in ("contains", "unevaluatedItems"):
            if kw in node and node[kw] is not False:
                cvf = _compile_sub_for_collector(node[kw])
                if cvf is None:
                    return _fail_i()
                steps.append(
                    lambda x, out, _vf=cvf: out.update(
                        i for i, el in enumerate(x) if _vf(el)
                    )
                )
        for comb_kw in ("allOf", "oneOf", "anyOf"):
            if comb_kw in node:
                arms_pairs_i = []
                for arm in node[comb_kw]:
                    avf = _compile_sub_for_collector(arm)
                    acf = _build_eval_items_collector(arm)
                    if avf is None or acf is None:
                        return _fail_i()
                    arms_pairs_i.append((avf, acf))
                arms_ti = tuple(arms_pairs_i)

                def _comb_i(x: list, out: set, _ac: tuple = arms_ti) -> None:
                    for vf, cf in _ac:
                        if vf(x):
                            cf(x, out)

                steps.append(_comb_i)
        st_i = tuple(steps)

        def _run_items(x: list, out: set, _st: tuple = st_i) -> None:
            for s in _st:
                s(x, out)

        box[0] = _run_items
        eval_items_fns[nid] = _run_items
        return _run_items

    def _compile_fused_leaf(node: dict) -> tuple[bool, object]:
        vkeys = node.keys() - _ANNOTATION_ONLY_KEYS
        if not (node.keys() <= _SUPPORTED_COMPILE_KEYS):
            vkeys = {k for k in vkeys if not k.startswith("x-")}
        if not vkeys:
            return (True, _always_true)
        if vkeys == {"type"}:
            return (True, _check_type_predicate(node["type"]))
        if vkeys == {"enum"}:
            return (True, _compile_enum_matcher(node["enum"]))
        if vkeys == {"type", "enum"}:
            ev = node["enum"]
            efn = _compile_enum_matcher(ev)
            tv_e = node["type"]
            ev_types = set(map(type, ev))
            if tv_e == "string" and ev_types <= {str}:
                return (True, efn)
            if (
                isinstance(tv_e, list)
                and len(tv_e) == 2
                and frozenset(tv_e) == frozenset(("string", "null"))
                and ev_types <= {str, type(None)}
            ):
                return (True, efn)
            tfn_e = _check_type_predicate(tv_e)
            return (True, lambda x, _t=tfn_e, _e=efn: _t(x) and _e(x))
        if "type" in vkeys:
            tv = node["type"]
            if tv == "string":
                if vkeys == {"type", "minLength"}:
                    ml = int(node["minLength"])
                    if ml <= 0:
                        return (True, lambda x: isinstance(x, str))
                    if ml == 1:
                        return (True, lambda x: isinstance(x, str) and bool(x))
                    return (True, lambda x, _n=ml: isinstance(x, str) and len(x) >= _n)
                if vkeys == {"type", "maxLength"}:
                    hi = int(node["maxLength"])
                    return (True, lambda x, _hi=hi: isinstance(x, str) and len(x) <= _hi)
                if vkeys == {"type", "minLength", "maxLength"}:
                    lo = int(node["minLength"])
                    hi = int(node["maxLength"])
                    return (
                        True,
                        lambda x, _lo=lo, _hi=hi: isinstance(x, str)
                        and _lo <= len(x) <= _hi,
                    )
                if vkeys == {"type", "pattern"}:
                    rx = _compile_cached_regex(node["pattern"])
                    if rx is None:
                        return (True, None)
                    return (
                        True,
                        lambda x, _m=rx.search: isinstance(x, str) and _m(x) is not None,
                    )
            elif tv == "integer" and vkeys == {"type", "minimum"}:
                mn = node["minimum"]

                def _int_min(x: object, _m=mn) -> bool:
                    if type(x) is int:
                        return x >= _m
                    return _is_json_int(x) and not (x < _m)

                return (True, _int_min)
            elif tv == "array" and vkeys == {"type", "items"}:
                isub = node["items"]
                if isub is True:
                    return (True, lambda x: isinstance(x, list))
                if isub is False:
                    return (True, lambda x: isinstance(x, list) and not x)
                pure_t = _pure_simple_type_of_subschema(isub)
                if pure_t in ("number", "integer", "string", "boolean"):
                    if partial_mode and isinstance(isub, dict):
                        _compile_node(isub, is_root=False)
                    if pure_t == "number":
                        return (True, _check_num_array)
                    if pure_t == "integer":
                        return (True, _check_int_array)
                    if pure_t == "string":
                        return (True, _check_str_array)
                    return (True, _check_bool_array)
                ifn = _compile_node(isub, is_root=False)
                if ifn is None:
                    return (True, None)
                if ifn is _always_true:
                    return (True, lambda x: isinstance(x, list))
                if partial_mode and isinstance(isub, dict):
                    assert loc_tls is not None
                    isub_id = id(isub)

                    def _typed_arr_loc(
                        x: object,
                        _fn=ifn,
                        _iid: int = isub_id,
                        _tls: _LocalizerCacheTLS = loc_tls,
                    ) -> bool:
                        if not isinstance(x, list):
                            return False
                        for idx, el in enumerate(x):
                            if not _fn(el):
                                if type(x) is list and len(x) >= 32:
                                    fi = _tls.current_fail_idx
                                    if fi is not None:
                                        if len(fi) >= 1024:
                                            fi.clear()
                                        fi[(_iid, id(x))] = (x, idx)
                                return False
                        return True

                    return (True, _typed_arr_loc)

                def _typed_arr(x: object, _fn=ifn) -> bool:
                    if not isinstance(x, list):
                        return False
                    for el in x:
                        if not _fn(el):
                            return False
                    return True

                return (True, _typed_arr)
            elif isinstance(tv, list) and len(tv) == 2 and "null" in tv:
                tset = frozenset(tv)
                if tset == frozenset(("integer", "null")) and vkeys == {"type", "minimum"}:
                    mn = node["minimum"]

                    def _null_int_min(x: object, _m=mn) -> bool:
                        if x is None:
                            return True
                        if type(x) is int:
                            return x >= _m
                        return _is_json_int(x) and not (x < _m)

                    return (True, _null_int_min)
                if tset == frozenset(("number", "null")) and vkeys == {"type", "minimum"}:
                    mn = node["minimum"]

                    def _null_num_min(x: object, _m=mn) -> bool:
                        if x is None:
                            return True
                        tx = type(x)
                        if tx is int or tx is float:
                            return not (x < _m)
                        return _is_json_num(x) and not (x < _m)

                    return (True, _null_num_min)
                if tset == frozenset(("string", "null")) and vkeys == {"type", "maxLength"}:
                    hi = int(node["maxLength"])
                    return (
                        True,
                        lambda x, _hi=hi: x is None
                        or (isinstance(x, str) and len(x) <= _hi),
                    )
        return (False, None)

    def _compile_node(node: object, *, is_root: bool):
        if isinstance(node, bool):
            return _always_true if node else _always_false
        if not isinstance(node, dict):
            return None
        if not partial_mode:
            if not is_root:
                nid = id(node)
                cached_in = inline_node_memo.get(nid, _UNCOMPILED)
                if cached_in is not _UNCOMPILED:
                    return cached_in
                res_in = _compile_dict_inner(node, is_root=False)
                inline_node_memo[nid] = res_in
                return res_in
            return _compile_dict_inner(node, is_root=True)
        assert loc_node_fns is not None
        if not is_root and (node.keys() & _LOCALIZER_SUBRESOURCE_KEYS):
            return None
        nid = id(node)
        cached_loc = loc_node_fns.get(nid)
        if cached_loc is not None:
            return cached_loc
        if nid in failed_partial_ids:
            return None
        if not all_meta_valid and (
            valid_node_ids is None or nid not in valid_node_ids
        ):
            failed_partial_ids.add(nid)
            _walk_partial_children(node)
            return None
        built_fn = _compile_dict_inner(node, is_root=is_root)
        if built_fn is None:
            failed_partial_ids.add(nid)
            _walk_partial_children(node)
            return None
        return _record_partial_fn(node, built_fn)

    def _compile_dict_inner(node: dict, *, is_root: bool):
        if not is_root and (
            "$id" in node
            or "$schema" in node
            or "$vocabulary" in node
            or "$recursiveAnchor" in node
            or "$recursiveRef" in node
        ):
            return None
        if not (node.keys() <= _SUPPORTED_COMPILE_KEYS) and any(
            not k.startswith("x-") for k in (node.keys() - _SUPPORTED_COMPILE_KEYS)
        ):
            return None
        if not is_root:
            matched_leaf, leaf_fn = _compile_fused_leaf(node)
            if matched_leaf:
                return leaf_fn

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
                checked_names: set[str] = set()
                for pk, pv in pm.items():
                    pf = _compile_node(pv, is_root=False)
                    if pf is None:
                        return None
                    if pf is not _always_true:
                        cps.append((pk, pf))
                        checked_names.add(pk)
                closed_obj = True
                if req_s == all_s:
                    pt = tuple(cps)
                    uk = tuple(pk for pk in pm if pk not in checked_names)
                    n_keys = len(all_s)

                    def _closed_req_obj(
                        x: object,
                        _n: int = n_keys,
                        _ks: frozenset = all_s,
                        _ps: tuple = pt,
                        _uk: tuple = uk,
                    ) -> bool:
                        if type(x) is dict:
                            if len(x) != _n:
                                return False
                            try:
                                for k in _uk:
                                    x[k]
                                for k, fn in _ps:
                                    if not fn(x[k]):
                                        return False
                            except KeyError:
                                return False
                            return True
                        if (
                            not isinstance(x, dict)
                            or len(x) != _n
                            or not all(k in x for k in _ks)
                        ):
                            return False
                        for k, fn in _ps:
                            if not fn(x[k]):
                                return False
                        return True

                    checks.append(_closed_req_obj)
                else:
                    rp = tuple((pk, fn) for pk, fn in cps if pk in req_s)
                    op = tuple((pk, fn) for pk, fn in cps if pk not in req_s)
                    if len(cps) >= 8:
                        cpd = dict(cps)
                        chalf = len(cps) >> 1

                        def _closed_opt_wide(
                            x: object,
                            _rq: frozenset = req_s,
                            _al: frozenset = all_s,
                            _rp: tuple = rp,
                            _op: tuple = op,
                            _pd: dict = cpd,
                            _half: int = chalf,
                        ) -> bool:
                            if type(x) is dict:
                                if not (_rq <= x.keys() <= _al):
                                    return False
                                if len(x) < _half:
                                    for k, v in x.items():
                                        fn = _pd.get(k)
                                        if fn is not None and not fn(v):
                                            return False
                                    return True
                            else:
                                if not isinstance(x, dict):
                                    return False
                                if not all(k in x for k in _rq) or not all(
                                    k in _al for k in x
                                ):
                                    return False
                                if len(x) < _half:
                                    for k in x:
                                        fn = _pd.get(k)
                                        if fn is not None and not fn(x[k]):
                                            return False
                                    return True
                            for k, fn in _rp:
                                if not fn(x[k]):
                                    return False
                            for k, fn in _op:
                                if k in x and not fn(x[k]):
                                    return False
                            return True

                        checks.append(_closed_opt_wide)
                    else:

                        def _closed_opt_obj(
                            x: object,
                            _rq: frozenset = req_s,
                            _al: frozenset = all_s,
                            _rp: tuple = rp,
                            _op: tuple = op,
                        ) -> bool:
                            if type(x) is dict:
                                if not (_rq <= x.keys() <= _al):
                                    return False
                            else:
                                if not isinstance(x, dict):
                                    return False
                                if not all(k in x for k in _rq) or not all(
                                    k in _al for k in x
                                ):
                                    return False
                            for k, fn in _rp:
                                if not fn(x[k]):
                                    return False
                            for k, fn in _op:
                                if k in x and not fn(x[k]):
                                    return False
                            return True

                        checks.append(_closed_opt_obj)

        if "$ref" in node:
            rf = _compile_ref(node["$ref"], is_dynamic=False)
            if rf is None:
                return None
            if rf is not _always_true:
                checks.append(rf)
        if "$dynamicRef" in node:
            drf = _compile_ref(node["$dynamicRef"], is_dynamic=True)
            if drf is None:
                return None
            if drf is not _always_true:
                checks.append(drf)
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
            elif type(cv) is int or (type(cv) is float and not math.isnan(cv)):
                checks.append(lambda x, _c=cv: _is_json_num(x) and x == _c)
            else:
                checks.append(lambda x, _c=cv: _json_equal(x, _c))
        if "enum" in node:
            checks.append(_compile_enum_matcher(node["enum"]))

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
            checks.append(
                lambda x, _m=rx.search: (not isinstance(x, str)) or _m(x) is not None
            )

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
            pft = tuple(pfs)

            def _pref_items(x: object, _pf=pft) -> bool:
                if not isinstance(x, list):
                    return True
                lim = len(_pf) if len(_pf) < len(x) else len(x)
                for idx in range(lim):
                    if not _pf[idx](x[idx]):
                        return False
                return True

            checks.append(_pref_items)
        if "items" in node:
            isub = node["items"]
            if isub is False:
                checks.append(lambda x, _p=plen: (not isinstance(x, list)) or len(x) <= _p)
            elif isub is not True:
                pure_it = _pure_simple_type_of_subschema(isub) if plen == 0 else None
                if pure_it in ("number", "integer", "string", "boolean"):
                    if partial_mode and isinstance(isub, dict):
                        _compile_node(isub, is_root=False)
                    if pure_it == "number":
                        checks.append(_check_num_items_only)
                    elif pure_it == "integer":
                        checks.append(_check_int_items_only)
                    elif pure_it == "string":
                        checks.append(_check_str_items_only)
                    else:
                        checks.append(_check_bool_items_only)
                else:
                    ifn = _compile_node(isub, is_root=False)
                    if ifn is None:
                        return None
                    if ifn is not _always_true:
                        if plen == 0:
                            if partial_mode and isinstance(isub, dict):
                                assert loc_tls is not None
                                isub_id = id(isub)

                                def _items_all_loc(
                                    x: object,
                                    _fn=ifn,
                                    _iid: int = isub_id,
                                    _tls: _LocalizerCacheTLS = loc_tls,
                                ) -> bool:
                                    if not isinstance(x, list):
                                        return True
                                    for idx, el in enumerate(x):
                                        if not _fn(el):
                                            if type(x) is list and len(x) >= 32:
                                                fi = _tls.current_fail_idx
                                                if fi is not None:
                                                    if len(fi) >= 1024:
                                                        fi.clear()
                                                    fi[(_iid, id(x))] = (x, idx)
                                            return False
                                    return True

                                checks.append(_items_all_loc)
                            else:

                                def _items_all(x: object, _fn=ifn) -> bool:
                                    if not isinstance(x, list):
                                        return True
                                    for el in x:
                                        if not _fn(el):
                                            return False
                                    return True

                                checks.append(_items_all)
                        else:

                            def _items_tail(x: object, _fn=ifn, _p: int = plen) -> bool:
                                if not isinstance(x, list):
                                    return True
                                for idx in range(_p, len(x)):
                                    if not _fn(x[idx]):
                                        return False
                                return True

                            checks.append(_items_tail)
        if "contains" in node:
            cfn = _compile_node(node["contains"], is_root=False)
            if cfn is None:
                return None
            min_c = int(node.get("minContains", 1))
            max_c = int(node["maxContains"]) if "maxContains" in node else None
            if min_c == 0 and max_c is None:
                pass
            elif max_c is not None and max_c < min_c:
                checks.append(lambda x: not isinstance(x, list))
            elif max_c is None:
                if min_c == 1:

                    def _contains_one(x: object, _fn=cfn) -> bool:
                        if not isinstance(x, list):
                            return True
                        if not x:
                            return False
                        for el in x:
                            if _fn(el):
                                return True
                        return False

                    checks.append(_contains_one)
                else:

                    def _contains_min(
                        x: object, _fn=cfn, _min: int = min_c
                    ) -> bool:
                        if not isinstance(x, list):
                            return True
                        n = len(x)
                        if n < _min:
                            return False
                        cnt = 0
                        rem_needed = _min
                        for idx, el in enumerate(x):
                            if _fn(el):
                                cnt += 1
                                if cnt >= _min:
                                    return True
                                rem_needed = _min - cnt
                            if n - 1 - idx < rem_needed:
                                return False
                        return False

                    checks.append(_contains_min)
            else:

                def _contains_min_max(
                    x: object, _fn=cfn, _min: int = min_c, _max: int = max_c
                ) -> bool:
                    if not isinstance(x, list):
                        return True
                    n = len(x)
                    if n < _min:
                        return False
                    cnt = 0
                    rem_needed = _min
                    for idx, el in enumerate(x):
                        if _fn(el):
                            cnt += 1
                            if cnt > _max:
                                return False
                            rem_needed = (_min - cnt) if cnt < _min else 0
                        if rem_needed and (n - 1 - idx < rem_needed):
                            return False
                    return cnt >= _min

                checks.append(_contains_min_max)

        if "minProperties" in node and int(node["minProperties"]) > 0:
            checks.append(
                lambda x, _n=int(node["minProperties"]): (not isinstance(x, dict)) or len(x) >= _n
            )
        if "maxProperties" in node:
            checks.append(
                lambda x, _n=int(node["maxProperties"]): (not isinstance(x, dict)) or len(x) <= _n
            )
        if not closed_obj and "required" in node and node["required"]:
            req_t = tuple(node["required"])
            n_req = len(req_t)
            if n_req == 1:
                rk0 = req_t[0]
                checks.append(
                    lambda x, _k0=rk0: (not isinstance(x, dict)) or (_k0 in x)
                )
            elif n_req == 2:
                rk0, rk1 = req_t
                checks.append(
                    lambda x, _k0=rk0, _k1=rk1: (not isinstance(x, dict))
                    or (_k0 in x and _k1 in x)
                )
            elif n_req == 3:
                rk0, rk1, rk2 = req_t
                checks.append(
                    lambda x, _k0=rk0, _k1=rk1, _k2=rk2: (not isinstance(x, dict))
                    or (_k0 in x and _k1 in x and _k2 in x)
                )
            else:
                req_fs = frozenset(req_t)

                def _req_chk(
                    x: object, _rfs: frozenset = req_fs, _rt: tuple = req_t
                ) -> bool:
                    if type(x) is dict:
                        return _rfs <= x.keys()
                    if not isinstance(x, dict):
                        return True
                    return all(k in x for k in _rt)

                checks.append(_req_chk)
        if "dependentRequired" in node:
            dr = tuple((dk, tuple(dv)) for dk, dv in node["dependentRequired"].items() if dv)
            if dr:
                if len(dr) >= 8:
                    dr_map = dict(dr)
                    dr_half = len(dr_map) >> 1

                    def _dep_req_wide(
                        x: object,
                        _dr: tuple = dr,
                        _dm: dict = dr_map,
                        _half: int = dr_half,
                    ) -> bool:
                        if type(x) is dict:
                            if len(x) < _half:
                                for k in x:
                                    deps = _dm.get(k)
                                    if deps is not None:
                                        for rk in deps:
                                            if rk not in x:
                                                return False
                                return True
                            for dk, deps in _dr:
                                if dk in x:
                                    for rk in deps:
                                        if rk not in x:
                                            return False
                            return True
                        if not isinstance(x, dict):
                            return True
                        for dk, deps in _dr:
                            if dk in x:
                                for rk in deps:
                                    if rk not in x:
                                        return False
                        return True

                    checks.append(_dep_req_wide)
                else:

                    def _dep_req(x: object, _dr=dr) -> bool:
                        if not isinstance(x, dict):
                            return True
                        for dk, deps in _dr:
                            if dk in x:
                                for rk in deps:
                                    if rk not in x:
                                        return False
                        return True

                    checks.append(_dep_req)
        if "dependentSchemas" in node:
            ds = []
            for dk, dv in node["dependentSchemas"].items():
                dfn = _compile_node(dv, is_root=False)
                if dfn is None:
                    return None
                if dfn is not _always_true:
                    ds.append((dk, dfn))
            if ds:
                dst = tuple(ds)
                if len(dst) >= 8:
                    ds_map = dict(dst)
                    ds_half = len(ds_map) >> 1

                    def _dep_sch_wide(
                        x: object,
                        _ds: tuple = dst,
                        _dm: dict = ds_map,
                        _half: int = ds_half,
                    ) -> bool:
                        if type(x) is dict:
                            if len(x) < _half:
                                for k in x:
                                    fn = _dm.get(k)
                                    if fn is not None and not fn(x):
                                        return False
                                return True
                            for dk, fn in _ds:
                                if dk in x and not fn(x):
                                    return False
                            return True
                        if not isinstance(x, dict):
                            return True
                        for dk, fn in _ds:
                            if dk in x and not fn(x):
                                return False
                        return True

                    checks.append(_dep_sch_wide)
                else:

                    def _dep_sch(x: object, _ds=dst) -> bool:
                        if not isinstance(x, dict):
                            return True
                        for dk, fn in _ds:
                            if dk in x and not fn(x):
                                return False
                        return True

                    checks.append(_dep_sch)
        pnf = _always_true
        pn_chk_fn = None
        if "propertyNames" in node:
            pnf = _compile_node(node["propertyNames"], is_root=False)
            if pnf is None:
                return None
            if pnf is not _always_true:
                pn_chk_fn = _build_c_set_prop_names_validator(pnf)
                if closed_obj or not isinstance(node.get("patternProperties"), dict) or not node.get("patternProperties"):
                    checks.append(pn_chk_fn)

        if not closed_obj:
            pm = node.get("properties")
            patm = node.get("patternProperties")
            has_patm = isinstance(patm, dict) and bool(patm)
            props_compiled_map: dict[str, tuple[object, frozenset[type]]] = {}
            open_props_fn = None
            if isinstance(pm, dict) and pm:
                pl = []
                for pk, pv in pm.items():
                    pf = _compile_node(pv, is_root=False)
                    if pf is None:
                        return None
                    if has_patm:
                        props_compiled_map[pk] = (pf, _unconditional_exact_types(pv))
                    if pf is not _always_true:
                        pl.append((pk, pf))
                if pl:
                    plt = tuple(pl)
                    if len(plt) >= 8:
                        opd = dict(plt)
                        ohalf = len(plt) >> 1

                        def _open_props_wide(
                            x: object,
                            _pt: tuple = plt,
                            _pd: dict = opd,
                            _half: int = ohalf,
                        ) -> bool:
                            if type(x) is dict:
                                if len(x) < _half:
                                    for k, v in x.items():
                                        fn = _pd.get(k)
                                        if fn is not None and not fn(v):
                                            return False
                                    return True
                            else:
                                if not isinstance(x, dict):
                                    return True
                                if len(x) < _half:
                                    for k in x:
                                        fn = _pd.get(k)
                                        if fn is not None and not fn(x[k]):
                                            return False
                                    return True
                            for k, fn in _pt:
                                if k in x and not fn(x[k]):
                                    return False
                            return True

                        open_props_fn = _open_props_wide
                    else:

                        def _open_props(x: object, _pt=plt) -> bool:
                            if not isinstance(x, dict):
                                return True
                            for k, fn in _pt:
                                if k in x and not fn(x[k]):
                                    return False
                            return True

                        open_props_fn = _open_props
                    if not has_patm:
                        checks.append(open_props_fn)

            compiled_pat_all: list[tuple[int, str, re.Pattern[str], object, frozenset[type]]] = []
            pat_check_fn = None
            if has_patm:
                assert isinstance(patm, dict)
                use_direct_rx = len(patm) > 64
                patl = []
                pat_idx_entries_valid: list[tuple[int, str, object, object]] = []
                for pidx, (pk, pv) in enumerate(patm.items()):
                    rx = (
                        _compile_regex_direct(pk)
                        if use_direct_rx
                        else _compile_cached_regex(pk)
                    )
                    pf = _compile_node(pv, is_root=False)
                    if rx is None or pf is None:
                        return None
                    compiled_pat_all.append(
                        (pidx, pk, rx, pf, _unconditional_exact_types(pv))
                    )
                    if pf is not _always_true:
                        patl.append((rx, pf))
                        pat_idx_entries_valid.append((pidx, pk, rx.search, pf))
                if patl:
                    if len(pat_idx_entries_valid) >= 8:
                        pat_check_fn = _build_fast_pattern_props_validator(
                            pat_idx_entries_valid
                        )
                    else:
                        ppt = tuple(patl)

                        def _pat_props(x: object, _pp=ppt) -> bool:
                            if not isinstance(x, dict):
                                return True
                            for rx, fn in _pp:
                                for k, v in x.items():
                                    if rx.search(k) and not fn(v):
                                        return False
                            return True

                        pat_check_fn = _pat_props

            has_ap_kw = "additionalProperties" in node
            ap = node.get("additionalProperties", True)
            ap_check_fn = None
            apf = _always_true
            comb_match_fn = None
            if has_ap_kw:
                kk = frozenset(pm.keys()) if isinstance(pm, dict) else frozenset()
                if has_patm:
                    assert isinstance(patm, dict)
                    joined_pat = "|".join(patm)
                    if joined_pat:
                        comb_rx = (
                            _compile_regex_direct(joined_pat)
                            if len(patm) > 16
                            else _compile_cached_regex(joined_pat)
                        )
                        if comb_rx is None:
                            return None
                        if (
                            len(compiled_pat_all) >= 8
                            and "(?" not in joined_pat
                            and not _PAT_BACKREF_RE.search(joined_pat)
                        ):
                            ap_tables = _build_indexed_pattern_tables(
                                [
                                    (pidx, pk, rx.search, None)
                                    for pidx, pk, rx, _, _ in compiled_pat_all
                                ]
                            )
                            comb_match_fn = _build_pattern_key_matcher_from_tables(
                                ap_tables
                            )
                        else:
                            comb_match_fn = comb_rx.search
                if ap is False:
                    if comb_match_fn is None:

                        def _ap_false(x: object, _kk: frozenset = kk) -> bool:
                            if type(x) is dict:
                                return x.keys() <= _kk
                            if not isinstance(x, dict):
                                return True
                            return all(k in _kk for k in x)

                        ap_check_fn = _ap_false
                    else:

                        def _ap_false_pat(
                            x: object, _kk=kk, _cm=comb_match_fn
                        ) -> bool:
                            if not isinstance(x, dict):
                                return True
                            for k in x:
                                if k not in _kk and not _cm(k):
                                    return False
                            return True

                        ap_check_fn = _ap_false_pat
                elif isinstance(ap, dict):
                    apf = _compile_node(ap, is_root=False)
                    if apf is None:
                        return None
                    if apf is not _always_true:
                        if comb_match_fn is None:

                            def _ap_schema(x: object, _kk=kk, _fn=apf) -> bool:
                                if type(x) is dict:
                                    for k, v in x.items():
                                        if k not in _kk and not _fn(v):
                                            return False
                                    return True
                                if not isinstance(x, dict):
                                    return True
                                for k in x:
                                    if k not in _kk and not _fn(x[k]):
                                        return False
                                return True

                            ap_check_fn = _ap_schema
                        else:

                            def _ap_schema_pat(
                                x: object, _kk=kk, _cm=comb_match_fn, _fn=apf
                            ) -> bool:
                                if type(x) is dict:
                                    for k, v in x.items():
                                        if (
                                            k not in _kk
                                            and not _cm(k)
                                            and not _fn(v)
                                        ):
                                            return False
                                    return True
                                if not isinstance(x, dict):
                                    return True
                                for k in x:
                                    if (
                                        k not in _kk
                                        and not _cm(k)
                                        and not _fn(x[k])
                                    ):
                                        return False
                                return True

                            ap_check_fn = _ap_schema_pat

            if has_patm:
                sub_checks = [
                    fn
                    for fn in (pn_chk_fn, open_props_fn, pat_check_fn, ap_check_fn)
                    if fn is not None
                ]
                if sub_checks:
                    checks.append(
                        _build_c_fused_prop_pat_ap_validator(
                            pnf,
                            props_compiled_map,
                            [
                                (pidx, pk, rx.search, pf, pu)
                                for pidx, pk, rx, pf, pu in compiled_pat_all
                            ],
                            has_ap=(has_ap_kw and ap is not True),
                            ap_forbid=(ap is False),
                            ap_fn=apf,
                            ap_uncond=_unconditional_exact_types(ap),
                            comb_match_fn=comb_match_fn,
                            dict_subclass_fallback=_combine_check_list(sub_checks),
                        )
                    )
            elif ap_check_fn is not None:
                checks.append(ap_check_fn)

        if "allOf" in node:
            asubs = node["allOf"]
            disc_groups: dict[str, list[tuple[tuple[str, ...], object, dict]]] = {}
            req_if_entries: list[tuple[tuple[str, ...], bool, object, dict]] = []
            pure_mixin_targets: list[dict] = []
            other_afns = []
            for s in asubs:
                arm = _extract_allof_if_then_disc_arm(s)
                if arm is not None:
                    dk, vals, then_sub = arm
                    tfn = _compile_node(then_sub, is_root=False)
                    if tfn is None:
                        return None
                    if partial_mode and _compile_node(s, is_root=False) is None:
                        return None
                    if tfn is not _always_true:
                        disc_groups.setdefault(dk, []).append((vals, tfn, s))
                    continue
                req_arm = _extract_allof_if_then_req_arm(s)
                if req_arm is not None:
                    req_keys, has_type_obj, then_sub_r = req_arm
                    tfn_r = _compile_node(then_sub_r, is_root=False)
                    if tfn_r is None:
                        return None
                    if partial_mode and _compile_node(s, is_root=False) is None:
                        return None
                    if tfn_r is not _always_true:
                        req_if_entries.append((req_keys, has_type_obj, tfn_r, s))
                    continue
                if not partial_mode and isinstance(s, dict):
                    cand_m: object = s
                    if "$ref" in s and s.keys() <= _PURE_REF_ALLOWED_KEYS:
                        cand_m = _resolve_static_ref(s["$ref"], is_dynamic=False)
                    if (
                        isinstance(cand_m, dict)
                        and cand_m is not schema
                        and (
                            cand_m.keys()
                            - _ANNOTATION_ONLY_KEYS
                            - {"type", "required", "properties"}
                        )
                        <= {k for k in cand_m if k.startswith("x-")}
                        and ("type" not in cand_m or cand_m["type"] == "object")
                    ):
                        pure_mixin_targets.append(cand_m)
                        continue
                fn = _compile_node(s, is_root=False)
                if fn is None:
                    return None
                if fn is not _always_true:
                    other_afns.append(fn)

            if len(pure_mixin_targets) >= 2:
                mix_req: set[str] = set()
                mix_any_obj = False
                mix_props: dict[str, list] = {}
                for mt in pure_mixin_targets:
                    if mt.get("type") == "object":
                        mix_any_obj = True
                    if "required" in mt and mt["required"]:
                        mix_req.update(mt["required"])
                    mpm = mt.get("properties")
                    if isinstance(mpm, dict):
                        for mpk, mpv in mpm.items():
                            mpf = _compile_node(mpv, is_root=False)
                            if mpf is None:
                                return None
                            if mpf is not _always_true:
                                mix_props.setdefault(mpk, []).append(mpf)
                m_rfs = frozenset(mix_req)
                m_rt = tuple(mix_req)
                m_pt = tuple(
                    (mpk, _combine_check_list(mfl))
                    for mpk, mfl in mix_props.items()
                )

                def _flat_allof_mixins(
                    x: object,
                    _ro: bool = mix_any_obj,
                    _rfs: frozenset = m_rfs,
                    _rt: tuple = m_rt,
                    _pt: tuple = m_pt,
                ) -> bool:
                    if type(x) is dict:
                        if _rfs and not (_rfs <= x.keys()):
                            return False
                        for k, fn in _pt:
                            if k in x and not fn(x[k]):
                                return False
                        return True
                    if not isinstance(x, dict):
                        return not _ro
                    if _rt and not all(k in x for k in _rt):
                        return False
                    for k, fn in _pt:
                        if k in x and not fn(x[k]):
                            return False
                    return True

                other_afns.append(_flat_allof_mixins)
            elif len(pure_mixin_targets) == 1:
                only_mfn = _compile_node(pure_mixin_targets[0], is_root=False)
                if only_mfn is None:
                    return None
                if only_mfn is not _always_true:
                    other_afns.append(only_mfn)

            final_afns = []
            for dk, entries in disc_groups.items():
                if len(entries) >= 2:
                    by_val: dict[str, list] = {}
                    orig_list = []
                    for vals, tfn, s_raw in entries:
                        for v in vals:
                            by_val.setdefault(v, []).append(tfn)
                        ofn_d = _compile_node(s_raw, is_root=False)
                        if ofn_d is None:
                            return None
                        orig_list.append(ofn_d)
                    val_table = {
                        v: _combine_check_list(flist) for v, flist in by_val.items()
                    }
                    orig_tuple = tuple(orig_list)

                    def _allof_disc(
                        x: object,
                        _k: str = dk,
                        _t: dict = val_table,
                        _orig: tuple = orig_tuple,
                    ) -> bool:
                        if not isinstance(x, dict) or _k not in x:
                            for fn in _orig:
                                if not fn(x):
                                    return False
                            return True
                        dv = x[_k]
                        if not isinstance(dv, str):
                            return True
                        tfn_hit = _t.get(dv)
                        return True if tfn_hit is None else tfn_hit(x)

                    final_afns.append(_allof_disc)
                else:
                    ofn_single = _compile_node(entries[0][2], is_root=False)
                    if ofn_single is None:
                        return None
                    if ofn_single is not _always_true:
                        final_afns.append(ofn_single)
            if len(req_if_entries) >= 8:
                rk_freq: dict[str, int] = {}
                for rks, _, _, _ in req_if_entries:
                    for rk in set(rks):
                        rk_freq[rk] = rk_freq.get(rk, 0) + 1
                by_sig: dict[str, list[tuple[tuple[str, ...], object, dict]]] = {}
                for rks, _, tfn_r, s_raw_r in req_if_entries:
                    sig_rk = min(rks, key=lambda rk: (rk_freq[rk], rk))
                    by_sig.setdefault(sig_rk, []).append((rks, tfn_r, s_raw_r))
                if len(by_sig) >= 2:
                    req_tbl_allof: dict[str, object] = {}
                    for sig_rk, g_list in by_sig.items():
                        compiled_g = []
                        for rks, tfn_r, s_raw_r in g_list:
                            if len(set(rks)) == 1:
                                compiled_g.append(tfn_r)
                            else:
                                ofn_r = _compile_node(s_raw_r, is_root=False)
                                if ofn_r is None:
                                    return None
                                compiled_g.append(ofn_r)
                        req_tbl_allof[sig_rk] = _combine_check_list(compiled_g)
                    req_items_allof = tuple(req_tbl_allof.items())
                    req_half_allof = len(req_tbl_allof) >> 1
                    nd_tfns = tuple(
                        tfn_r
                        for _, has_to, tfn_r, _ in req_if_entries
                        if not has_to
                    )

                    def _allof_req_if(
                        x: object,
                        _rt: dict = req_tbl_allof,
                        _rti: tuple = req_items_allof,
                        _half: int = req_half_allof,
                        _nd: tuple = nd_tfns,
                    ) -> bool:
                        if type(x) is dict:
                            if len(x) < _half:
                                for k in x:
                                    fn_r = _rt.get(k)
                                    if fn_r is not None and not fn_r(x):
                                        return False
                                return True
                            for k, fn_r in _rti:
                                if k in x and not fn_r(x):
                                    return False
                            return True
                        if not isinstance(x, dict):
                            for fn_r in _nd:
                                if not fn_r(x):
                                    return False
                            return True
                        for k, fn_r in _rti:
                            if k in x and not fn_r(x):
                                return False
                        return True

                    final_afns.append(_allof_req_if)
                else:
                    for _, _, _, s_raw_r in req_if_entries:
                        ofn_r = _compile_node(s_raw_r, is_root=False)
                        if ofn_r is None:
                            return None
                        if ofn_r is not _always_true:
                            final_afns.append(ofn_r)
            else:
                for _, _, _, s_raw_r in req_if_entries:
                    ofn_r = _compile_node(s_raw_r, is_root=False)
                    if ofn_r is None:
                        return None
                    if ofn_r is not _always_true:
                        final_afns.append(ofn_r)
            final_afns.extend(other_afns)
            if len(final_afns) == 1:
                checks.append(final_afns[0])
            elif final_afns:
                checks.append(_combine_check_list(final_afns))
        if "anyOf" in node:
            ysubs = node["anyOf"]
            yfns = [_compile_node(s, is_root=False) for s in ysubs]
            if any(f is None for f in yfns):
                return None
            nullable_any = False
            if len(ysubs) == 2:
                for null_idx in (0, 1):
                    if _pure_simple_type_of_subschema(ysubs[null_idx]) == "null":
                        other_idx = 1 - null_idx
                        ob = _inferred_type_buckets(
                            ysubs[other_idx],
                            root_defs,
                            0,
                            bucket_memo,
                            _resolve_static_ref,
                        )
                        if ob and "null" not in ob:
                            ofn = yfns[other_idx]
                            checks.append(
                                lambda x, _f=ofn: True if x is None else _f(x)
                            )
                            nullable_any = True
                            break
            if not nullable_any:
                seen_yb: set[str] = set()
                ytmap: dict[type, object] = {}
                ydisjoint = True
                for sub, fn in zip(ysubs, yfns):
                    bs = (
                        _inferred_type_buckets(
                            sub, root_defs, 0, bucket_memo, _resolve_static_ref
                        )
                        if ydisjoint
                        else None
                    )
                    if not bs or (bs & seen_yb):
                        ydisjoint = False
                    else:
                        seen_yb |= bs
                        for b in bs:
                            for py_t in _BUCKET_TO_TYPES[b]:
                                ytmap[py_t] = fn
                yt = tuple(yfns)
                if ydisjoint:

                    def _tmap_any_of(x: object, _tm=ytmap, _fns=yt) -> bool:
                        tx = type(x)
                        if tx in _CONCRETE_JSON_TYPES:
                            fn = _tm.get(tx)
                            return fn is not None and fn(x)  # type: ignore[operator]
                        for fn in _fns:
                            if fn(x):
                                return True
                        return False

                    checks.append(_tmap_any_of)
                else:
                    ydisc_fn = _build_discriminator_union(
                        ysubs,
                        yfns,
                        root_defs,
                        is_one_of=False,
                        disc_memo=disc_memo,
                        resolve_ref=_resolve_static_ref,
                    )
                    if ydisc_fn is not None:
                        checks.append(ydisc_fn)
                    else:

                        def _any_of(x: object, _fns=yt) -> bool:
                            for fn in _fns:
                                if fn(x):
                                    return True
                            return False

                        checks.append(_any_of)
        if "oneOf" in node:
            osubs = node["oneOf"]
            ofns = [_compile_node(s, is_root=False) for s in osubs]
            if any(f is None for f in ofns):
                return None
            nullable_one = False
            if len(osubs) == 2:
                for null_idx in (0, 1):
                    if _pure_simple_type_of_subschema(osubs[null_idx]) == "null":
                        other_idx = 1 - null_idx
                        ob = _inferred_type_buckets(
                            osubs[other_idx],
                            root_defs,
                            0,
                            bucket_memo,
                            _resolve_static_ref,
                        )
                        if ob and "null" not in ob:
                            ofn = ofns[other_idx]
                            checks.append(
                                lambda x, _f=ofn: True if x is None else _f(x)
                            )
                            nullable_one = True
                            break
            if not nullable_one:
                seen_b: set[str] = set()
                tmap: dict[type, object] = {}
                disjoint = True
                for sub, fn in zip(osubs, ofns):
                    bs = (
                        _inferred_type_buckets(
                            sub, root_defs, 0, bucket_memo, _resolve_static_ref
                        )
                        if disjoint
                        else None
                    )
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
                    disc_fn = _build_discriminator_union(
                        osubs,
                        ofns,
                        root_defs,
                        is_one_of=True,
                        disc_memo=disc_memo,
                        resolve_ref=_resolve_static_ref,
                    )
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
        if "if" in node:
            ifn = _compile_node(node["if"], is_root=False)
            if ifn is None:
                return None
            if "then" in node or "else" in node:
                tfn = _compile_node(node["then"], is_root=False) if "then" in node else _always_true
                efn = _compile_node(node["else"], is_root=False) if "else" in node else _always_true
                if tfn is None or efn is None:
                    return None
                if efn is _always_true:
                    if tfn is not _always_true:
                        checks.append(lambda x, _i=ifn, _t=tfn: (not _i(x)) or _t(x))
                elif tfn is _always_true:
                    checks.append(lambda x, _i=ifn, _e=efn: _i(x) or _e(x))
                else:
                    checks.append(lambda x, _i=ifn, _t=tfn, _e=efn: _t(x) if _i(x) else _e(x))

        if "unevaluatedProperties" in node:
            up = node["unevaluatedProperties"]
            up_fn = (
                _always_false
                if up is False
                else (_always_true if up is True else _compile_node(up, is_root=False))
            )
            if up_fn is None:
                return None
            if up_fn is not _always_true:
                is_stat, stat_keys, stat_pats = _static_evaluated_props(node)
                if is_stat and not stat_pats:
                    sk_fs = frozenset(stat_keys)
                    if up is False:

                        def _up_static_false(
                            x: object, _sk: frozenset = sk_fs
                        ) -> bool:
                            if type(x) is dict:
                                return x.keys() <= _sk
                            if not isinstance(x, dict):
                                return True
                            ev_k = _sk & set(x.keys())
                            return all(k in ev_k for k in x)

                        checks.append(_up_static_false)
                    else:

                        def _up_static_fn(
                            x: object, _sk: frozenset = sk_fs, _fn=up_fn
                        ) -> bool:
                            if type(x) is dict:
                                for k, v in x.items():
                                    if k not in _sk and not _fn(v):
                                        return False
                                return True
                            if not isinstance(x, dict):
                                return True
                            ev_k = (_sk & set(x.keys())) | {
                                k for k, v in x.items() if _fn(v)
                            }
                            return all((k in ev_k or _fn(x[k])) for k in x)

                        checks.append(_up_static_fn)
                else:
                    col_p = _build_eval_props_collector(node)
                    if col_p is None:
                        return None
                    if up is False:

                        def _up_dyn_false(x: object, _col=col_p) -> bool:
                            if not isinstance(x, dict):
                                return True
                            ev: set = set()
                            _col(x, ev)
                            return all(k in ev for k in x)

                        checks.append(_up_dyn_false)
                    else:

                        def _up_dyn_fn(
                            x: object, _col=col_p, _fn=up_fn
                        ) -> bool:
                            if not isinstance(x, dict):
                                return True
                            ev: set = set()
                            _col(x, ev)
                            return all((k in ev or _fn(x[k])) for k in x)

                        checks.append(_up_dyn_fn)

        if "unevaluatedItems" in node:
            ui = node["unevaluatedItems"]
            ui_fn = (
                _always_false
                if ui is False
                else (_always_true if ui is True else _compile_node(ui, is_root=False))
            )
            if ui_fn is None:
                return None
            if ui_fn is not _always_true and "items" not in node:
                has_dyn_items = any(
                    kw in node
                    for kw in (
                        "$ref",
                        "$dynamicRef",
                        "if",
                        "contains",
                        "allOf",
                        "oneOf",
                        "anyOf",
                    )
                )
                if not has_dyn_items:
                    if ui is False:
                        checks.append(
                            lambda x, _p=plen: (not isinstance(x, list))
                            or len(x) <= _p
                        )
                    else:
                        checks.append(
                            lambda x, _p=plen, _fn=ui_fn: (
                                not isinstance(x, list)
                            )
                            or all(_fn(x[i]) for i in range(_p, len(x)))
                        )
                else:
                    icol = _build_eval_items_collector(node)
                    if icol is None:
                        return None

                    def _ui_dyn(x: object, _ic=icol) -> bool:
                        if not isinstance(x, list):
                            return True
                        ev_i: set[int] = set()
                        _ic(x, ev_i)
                        return len(ev_i) == len(x)

                    checks.append(_ui_dyn)

        return _combine_check_list(checks)

    compiled_root = _compile_node(schema, is_root=True)
    while pending_targets:
        tgt_p, slot_p = pending_targets.pop()
        c_p = _finalize_target_slot(tgt_p, slot_p)
        if c_p is None and not partial_mode:
            return None
    if partial_mode:
        assert _localizer_ctx is not None
        for d_sec in (root_defs, root_definitions):
            for dv in d_sec.values():
                if isinstance(dv, dict) and id(dv) not in ref_slots:
                    _compile_node(dv, is_root=False)
                    while pending_targets:
                        tgt_p, slot_p = pending_targets.pop()
                        _finalize_target_slot(tgt_p, slot_p)
        root_slot[0] = compiled_root
        bad_target_ids = frozenset(
            tid
            for tid, s in ref_slots.items()
            if s is _FAILED_DEF_SLOT or s[0] is None
        )
        if (used_lazy_root[0] and compiled_root is None) or (
            used_lazy_targets & bad_target_ids
        ):
            _localizer_ctx["needs_retry"] = True
            _localizer_ctx["retry_forbid_root_ref"] = compiled_root is None
            _localizer_ctx["retry_forbid_target_ids"] = (
                forbid_target_ids | bad_target_ids
            )
        _localizer_ctx["memo_tls"] = memo_tls
        _localizer_ctx["n_memo_cells"] = memo_count[0]
        return compiled_root
    if compiled_root is None:
        return None
    root_slot[0] = compiled_root
    n_memo_cells = memo_count[0]
    if n_memo_cells == 0:
        return compiled_root

    root_req_py_t = (
        dict
        if schema.get("type") == "object"
        else (list if schema.get("type") == "array" else None)
    )

    def _entry_with_memo(
        instance: object,
        _root=compiled_root,
        _tls: _SchemaMemoTLS = memo_tls,
        _n_cells: int = n_memo_cells,
        _req_t=root_req_py_t,
    ) -> bool:
        if _req_t is not None and not isinstance(instance, _req_t):
            return False
        if _tls.active:
            prev_cells = _tls.cells
            prev_gen = _tls.cur_gen
            g = _tls.gen + 1
            _tls.gen = g
            _tls.cur_gen = g
            _tls.cells = [[0, 0, False] for _ in range(_n_cells)]
            try:
                return _root(instance)
            finally:
                _tls.cells = prev_cells
                _tls.cur_gen = prev_gen
        cur_cells = _tls.pool
        if cur_cells is None:
            cur_cells = [[0, 0, False] for _ in range(_n_cells)]
            _tls.pool = cur_cells
        g = _tls.gen + 1
        _tls.gen = g
        _tls.cur_gen = g
        _tls.active = True
        _tls.cells = cur_cells
        try:
            return _root(instance)
        finally:
            _tls.active = False
            _tls.cells = None

    return _entry_with_memo


def _compile_schema_localizer(
    root_schema: object, get_fallback, *, _prevalidated: bool = False
):
    """Compile a closure-guided sub-instance error localizer matching stock Draft202012Validator."""
    if not isinstance(root_schema, dict):
        return None
    if root_schema.get("$schema") not in (
        None,
        "https://json-schema.org/draft/2020-12/schema",
        "https://json-schema.org/draft/2020-12/schema#",
    ):
        return None
    if (
        "$vocabulary" in root_schema
        or "$recursiveAnchor" in root_schema
        or "$recursiveRef" in root_schema
    ):
        return None

    anchors_loc, has_nested_id_loc = _index_schema_anchors_and_ids(root_schema)
    ref_target_counts_loc = _count_internal_ref_targets(
        root_schema, anchors_loc, has_nested_id_loc
    )

    def _resolve_loc_ref(ref_str: object, *, is_dynamic: bool = False):
        return _resolve_internal_ref(
            root_schema,
            ref_str,
            anchors_loc,
            has_nested_id_loc,
            is_dynamic=is_dynamic,
        )

    loc_tls = _LocalizerCacheTLS()
    node_fns: dict[int, object] = {}
    raw_fns: dict[int, object] = {}
    kept_nodes: list[object] = []
    loc_disc_memo: dict[int, object] = {}
    ctx: dict[str, object] = {
        "node_fns": node_fns,
        "raw_fns": raw_fns,
        "kept_nodes": kept_nodes,
        "tls": loc_tls,
        "forbid_root_ref": False,
        "forbid_target_ids": frozenset(),
        "disc_memo": loc_disc_memo,
        "anchors": anchors_loc,
        "has_nested_id": has_nested_id_loc,
        "ref_target_counts": ref_target_counts_loc,
    }
    forbid_root_acc = False
    forbid_targets_acc: frozenset[int] = frozenset()
    max_retries = len(ref_target_counts_loc) + 3
    try:
        _compile_fast_draft202012(
            root_schema, _prevalidated=_prevalidated, _localizer_ctx=ctx
        )
        retries = 0
        while ctx.get("needs_retry") and retries < max_retries:
            retries += 1
            forbid_root_acc = forbid_root_acc or bool(
                ctx.get("retry_forbid_root_ref")
            )
            forbid_targets_acc = forbid_targets_acc | ctx.get(  # type: ignore[operator]
                "retry_forbid_target_ids", frozenset()
            )
            node_fns = {}
            raw_fns = {}
            kept_nodes = []
            prev_valid_ids = ctx.get("valid_node_ids")
            prev_all_valid = ctx.get("all_meta_valid")
            ctx = {
                "node_fns": node_fns,
                "raw_fns": raw_fns,
                "kept_nodes": kept_nodes,
                "tls": loc_tls,
                "forbid_root_ref": forbid_root_acc,
                "forbid_target_ids": forbid_targets_acc,
                "disc_memo": loc_disc_memo,
                "anchors": anchors_loc,
                "has_nested_id": has_nested_id_loc,
                "ref_target_counts": ref_target_counts_loc,
            }
            if prev_valid_ids is not None:
                ctx["valid_node_ids"] = prev_valid_ids
                ctx["all_meta_valid"] = prev_all_valid
            _compile_fast_draft202012(
                root_schema, _prevalidated=_prevalidated, _localizer_ctx=ctx
            )
    except RecursionError:
        return None

    memo_tls: _SchemaMemoTLS = ctx["memo_tls"]  # type: ignore[assignment]
    n_memo_cells: int = int(ctx["n_memo_cells"])  # type: ignore[arg-type]
    raw_defs = root_schema.get("$defs")
    root_defs: dict[str, object] = raw_defs if isinstance(raw_defs, dict) else {}
    prop_map_cache: dict[int, dict[str, tuple[int, str, object, object]]] = {}
    dep_req_map_cache: dict[int, dict[str, tuple[int, str, tuple[object, ...]]]] = {}
    dep_sch_map_cache: dict[int, dict[str, tuple[int, str, object, object]]] = {}
    pat_router_cache: dict[int, tuple[bool, object]] = {}
    ap_pat_cache: dict[int, object] = {}
    allof_part_cache: dict[int, object] = {}
    enum_info_cache: dict[int, list[object]] = {}
    req_set_cache: dict[int, frozenset[str]] = {}
    union_disc_cache: dict[int, object] = {}
    pn_valid_keys_cache: dict[int, list[frozenset[str]]] = {}

    if n_memo_cells == 0:

        def _invoke_fn(fn, x: object) -> bool:
            return bool(fn(x))

    else:

        def _invoke_fn(
            fn,
            x: object,
            _mtls: _SchemaMemoTLS = memo_tls,
            _nc: int = n_memo_cells,
        ) -> bool:
            if _mtls.cells is not None:
                return bool(fn(x))
            pcells = _mtls.pool
            if pcells is None:
                pcells = [[0, 0, False] for _ in range(_nc)]
                _mtls.pool = pcells
            g = _mtls.gen + 1
            _mtls.gen = g
            _mtls.cur_gen = g
            _mtls.active = True
            _mtls.cells = pcells
            try:
                return bool(fn(x))
            finally:
                _mtls.active = False
                _mtls.cells = None

    def _safe_check(subschema: object, subinstance: object) -> bool | None:
        if isinstance(subschema, bool):
            return subschema
        if not isinstance(subschema, dict):
            return None
        fn = node_fns.get(id(subschema))
        if fn is None:
            return None
        if fn is _always_true:
            return True
        if fn is _always_false:
            return False
        try:
            return _invoke_fn(fn, subinstance)
        except (RecursionError, ArithmeticError, ValueError, TypeError):
            return None

    def _get_union_cand_fn(arms: list) -> object:
        aid = id(arms)
        cached = union_disc_cache.get(aid, _UNCOMPILED)
        if cached is not _UNCOMPILED:
            return cached
        if len(arms) < 4 or not all(
            isinstance(a, bool) or (isinstance(a, dict) and id(a) in node_fns)
            for a in arms
        ):
            union_disc_cache[aid] = False
            return False
        built_cands = _build_localizer_union_candidates_fn(
            arms, root_defs, loc_disc_memo
        )
        if built_cands is not None:
            res: object = (True, built_cands)
        else:
            sc_cands = _build_localizer_scalar_const_candidates_fn(
                arms, root_defs
            )
            if sc_cands is not None:
                res = (False, sc_cands)
            else:
                gen_cands = _build_localizer_generalized_hybrid_candidates_fn(
                    arms, root_defs, loc_disc_memo, _resolve_loc_ref
                )
                res = False if gen_cands is None else (False, gen_cands)
        union_disc_cache[aid] = res
        return res

    def _get_pat_router(pat_dict: dict) -> tuple[bool, object]:
        vid = id(pat_dict)
        cached = pat_router_cache.get(vid)
        if cached is not None:
            return cached
        use_direct = len(pat_dict) > 64
        if len(pat_dict) >= 8:
            raw_entries: list[tuple[int, str, object, object]] = []
            for pidx, (pat, p_sub) in enumerate(pat_dict.items()):
                rx = (
                    _compile_regex_direct(pat)
                    if use_direct
                    else _compile_cached_regex(pat)
                )
                sfn = (
                    rx.search
                    if rx is not None
                    else (lambda s, _p=pat: re.search(_p, s))
                )
                raw_pfn = (
                    raw_fns.get(id(p_sub))
                    if isinstance(p_sub, dict)
                    else None
                )
                raw_entries.append((pidx, pat, sfn, (p_sub, raw_pfn)))
            res_p: tuple[bool, object] = (
                True,
                _build_localizer_pattern_props_router(raw_entries),
            )
        else:
            small_entries = []
            for pat, p_sub in pat_dict.items():
                rx = _compile_cached_regex(pat)
                sfn = (
                    rx.search
                    if rx is not None
                    else (lambda s, _p=pat: re.search(_p, s))
                )
                raw_pfn = (
                    raw_fns.get(id(p_sub))
                    if isinstance(p_sub, dict)
                    else None
                )
                small_entries.append((pat, p_sub, sfn, raw_pfn))
            res_p = (False, tuple(small_entries))
        pat_router_cache[vid] = res_p
        return res_p

    def _get_ap_pat_matcher(pat_dict: dict) -> object:
        """Return ``None`` (empty), ``False`` (invalid regex), or ``callable(str) -> bool``."""
        pid = id(pat_dict)
        cached = ap_pat_cache.get(pid, _UNCOMPILED)
        if cached is not _UNCOMPILED:
            return cached
        joined_pat = "|".join(pat_dict)
        if not joined_pat:
            ap_pat_cache[pid] = None
            return None
        comb_rx = (
            _compile_regex_direct(joined_pat)
            if len(pat_dict) > 16
            else _compile_cached_regex(joined_pat)
        )
        if comb_rx is None:
            ap_pat_cache[pid] = False
            return False
        if (
            len(pat_dict) >= 8
            and "(?" not in joined_pat
            and not _PAT_BACKREF_RE.search(joined_pat)
        ):
            use_direct = len(pat_dict) > 64
            ap_entries: list[tuple[int, str, object, object]] = []
            ok_all = True
            for pidx, pat in enumerate(pat_dict):
                rx = (
                    _compile_regex_direct(pat)
                    if use_direct
                    else _compile_cached_regex(pat)
                )
                if rx is None:
                    ok_all = False
                    break
                ap_entries.append((pidx, pat, rx.search, None))
            if ok_all:
                matcher: object = _build_pattern_key_matcher_from_tables(
                    _build_indexed_pattern_tables(ap_entries)
                )
                ap_pat_cache[pid] = matcher
                return matcher
        matcher = comb_rx.search
        ap_pat_cache[pid] = matcher
        return matcher

    def _get_allof_partition(arms: list) -> object:
        aid = id(arms)
        cached = allof_part_cache.get(aid, _UNCOMPILED)
        if cached is not _UNCOMPILED:
            return cached
        if len(arms) < 8:
            allof_part_cache[aid] = False
            return False
        req_entries: list[tuple[int, tuple[str, ...], object]] = []
        other_arms: list[tuple[int, object]] = []
        for idx, arm in enumerate(arms):
            if isinstance(arm, dict) and id(arm) in node_fns:
                r_arm = _extract_allof_if_then_req_arm(arm)
                if r_arm is not None:
                    req_entries.append((idx, r_arm[0], arm))
                    continue
            other_arms.append((idx, arm))
        if len(req_entries) < 8:
            allof_part_cache[aid] = False
            return False
        rk_freq: dict[str, int] = {}
        for _, rks, _ in req_entries:
            for rk in set(rks):
                rk_freq[rk] = rk_freq.get(rk, 0) + 1
        buckets_a: dict[str, list[tuple[int, object]]] = {}
        for idx, rks, arm in req_entries:
            sig_rk = min(rks, key=lambda rk: (rk_freq[rk], rk))
            buckets_a.setdefault(sig_rk, []).append((idx, arm))
        if len(buckets_a) < 2:
            allof_part_cache[aid] = False
            return False
        frozen_a = {k: tuple(v) for k, v in buckets_a.items()}
        res_a = (
            frozen_a,
            tuple(frozen_a.items()),
            tuple(other_arms),
            len(frozen_a) >> 1,
        )
        allof_part_cache[aid] = res_a
        return res_a

    def _localize_errors(instance: object):
        from jsonschema._utils import (
            extras_msg as _stock_extras_msg,
            find_additional_properties,
            uniq as _stock_uniq,
        )
        from jsonschema.exceptions import ValidationError

        validator_cls = _get_draft202012_validator()
        validators_map = validator_cls.VALIDATORS
        type_checker = validator_cls.TYPE_CHECKER
        fb_box: list[object] = []

        def _get_fb():
            if not fb_box:
                fb_box.append(get_fallback())
            return fb_box[0]

        direct_stub = _DirectKeywordValidatorStub(type_checker, _get_fb)

        def _eval_bool(subschema: object, subinstance: object) -> bool:
            chk = _safe_check(subschema, subinstance)
            if chk is not None:
                return chk
            return _get_fb().evolve(schema=subschema).is_valid(subinstance)

        def _descend(
            subinstance: object,
            subschema: object,
            path: str | int | None = None,
            schema_path: str | int | None = None,
            skip_safe_check: bool = False,
        ):
            if subschema is True:
                return
            if subschema is False:
                yield ValidationError(
                    f"False schema does not allow {subinstance!r}",
                    validator=None,
                    validator_value=None,
                    instance=subinstance,
                    schema=subschema,
                )
                return
            chk_res = (
                None
                if skip_safe_check
                else _safe_check(subschema, subinstance)
            )
            if chk_res is True:
                return
            if not isinstance(subschema, dict) or (
                subschema is not root_schema
                and any(sk in subschema for sk in _LOCALIZER_SUBRESOURCE_KEYS)
            ):
                yield from _get_fb().descend(
                    subinstance,
                    subschema,
                    path=path,
                    schema_path=schema_path,
                )
                return
            for error in _iter_dict_errors(
                subinstance, subschema, checked_false=(chk_res is False)
            ):
                if path is not None:
                    error.path.appendleft(path)
                if schema_path is not None:
                    error.schema_path.appendleft(schema_path)
                yield error

        def _finish_kw_error(
            error, k: str, v: object, subinstance: object, subschema: dict
        ):
            error._set(
                validator=k,
                validator_value=v,
                instance=subinstance,
                schema=subschema,
                type_checker=type_checker,
            )
            if k not in ("if", "$ref"):
                error.schema_path.appendleft(k)
            return error

        def _iter_dict_errors(
            subinstance: object, subschema: dict, checked_false: bool = False
        ):
            evolved_box: list[object] = []
            for k, v in subschema.items():
                vfn = validators_map.get(k)
                if vfn is None:
                    continue
                if k == "properties":
                    if isinstance(subinstance, dict):
                        if len(v) >= 8 and len(subinstance) < (len(v) >> 1):
                            vid = id(v)
                            p_map = prop_map_cache.get(vid)
                            if p_map is None:
                                p_map = {
                                    prop: (
                                        idx,
                                        prop,
                                        p_sub,
                                        raw_fns.get(id(p_sub))
                                        if isinstance(p_sub, dict)
                                        else None,
                                    )
                                    for idx, (prop, p_sub) in enumerate(v.items())
                                }
                                prop_map_cache[vid] = p_map
                            hits = [p_map[p] for p in subinstance if p in p_map]
                            if len(hits) > 1:
                                hits.sort(key=lambda item: item[0])
                            for _, prop, p_sub, raw_pfn in hits:
                                if prop not in subinstance:
                                    continue
                                p_val = subinstance[prop]
                                if raw_pfn is not None:
                                    try:
                                        if raw_pfn(p_val):  # type: ignore[operator]
                                            continue
                                    except (
                                        RecursionError,
                                        ArithmeticError,
                                        ValueError,
                                        TypeError,
                                    ):
                                        pass
                                for err in _descend(
                                    p_val,
                                    p_sub,
                                    path=prop,
                                    schema_path=prop,
                                ):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                        else:
                            for prop, p_sub in v.items():
                                if prop in subinstance:
                                    for err in _descend(
                                        subinstance[prop],
                                        p_sub,
                                        path=prop,
                                        schema_path=prop,
                                    ):
                                        yield _finish_kw_error(
                                            err, k, v, subinstance, subschema
                                        )
                elif k == "patternProperties":
                    if isinstance(subinstance, dict) and v:
                        is_indexed, router_obj = _get_pat_router(v)
                        if is_indexed:
                            failing_hits = router_obj(subinstance)  # type: ignore[operator]
                            for _, _, prop, p_val, pat, p_sub in failing_hits:
                                cur_val = (
                                    subinstance[prop]
                                    if (
                                        type(subinstance) is dict
                                        and prop in subinstance
                                    )
                                    else p_val
                                )
                                for err in _descend(
                                    cur_val,
                                    p_sub,
                                    path=prop,
                                    schema_path=pat,
                                ):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                        else:
                            for pat, p_sub, sfn, raw_pfn in router_obj:  # type: ignore[union-attr]
                                for prop, p_val in subinstance.items():
                                    if sfn(prop):
                                        if raw_pfn is not None:
                                            try:
                                                if raw_pfn(p_val):
                                                    continue
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                pass
                                        for err in _descend(
                                            p_val,
                                            p_sub,
                                            path=prop,
                                            schema_path=pat,
                                        ):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                elif k == "additionalProperties":
                    if isinstance(subinstance, dict):
                        pat_d = subschema.get("patternProperties")
                        ap_matcher = (
                            _get_ap_pat_matcher(pat_d)
                            if isinstance(pat_d, dict) and pat_d
                            else None
                        )
                        if v is True and ap_matcher is not False:
                            continue
                        props_d = subschema.get("properties", {})
                        if ap_matcher is None:
                            extras_list = [
                                prop for prop in subinstance if prop not in props_d
                            ]
                        elif ap_matcher is not False:
                            extras_list = [
                                prop
                                for prop in subinstance
                                if prop not in props_d and not ap_matcher(prop)  # type: ignore[operator]
                            ]
                        else:
                            extras_list = list(
                                find_additional_properties(
                                    subinstance, subschema
                                )
                            )
                        if isinstance(v, dict):
                            bad_keys = [
                                ek
                                for ek in extras_list
                                if _safe_check(v, subinstance[ek]) is not True
                            ]
                            if len(bad_keys) == 1:
                                bk = bad_keys[0]
                                for err in _descend(subinstance[bk], v, path=bk):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                            elif len(bad_keys) > 1:
                                bad_set = set(bad_keys)
                                for ek in set(extras_list):
                                    if ek in bad_set:
                                        for err in _descend(
                                            subinstance[ek], v, path=ek
                                        ):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                        elif v is False and extras_list:
                            extras_set = set(extras_list)
                            if "patternProperties" in subschema:
                                verb = "does" if len(extras_set) == 1 else "do"
                                joined_ex = ", ".join(
                                    repr(each) for each in sorted(extras_set)
                                )
                                pats_ex = ", ".join(
                                    repr(each)
                                    for each in sorted(
                                        subschema["patternProperties"]
                                    )
                                )
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{joined_ex} {verb} not match any of the regexes: {pats_ex}"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                            elif len(extras_set) == 1:
                                (only_ex,) = extras_set
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"Additional properties are not allowed ({only_ex!r} was unexpected)"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                            else:
                                yield _finish_kw_error(
                                    ValidationError(
                                        "Additional properties are not allowed (%s %s unexpected)"
                                        % _stock_extras_msg(
                                            sorted(extras_set, key=str)
                                        )
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                        elif not v and extras_list:
                            for err in vfn(direct_stub, v, subinstance, subschema) or ():
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                elif k == "propertyNames":
                    if isinstance(subinstance, dict):
                        raw_pn_fn = (
                            raw_fns.get(id(v)) if isinstance(v, dict) else None
                        )
                        if raw_pn_fn is not None:
                            vid_pn = id(v)
                            vk_box_loc = pn_valid_keys_cache.get(vid_pn)
                            if vk_box_loc is None:
                                vk_box_loc = [frozenset()]
                                pn_valid_keys_cache[vid_pn] = vk_box_loc
                            vk_cur = vk_box_loc[0]
                            if (
                                type(subinstance) is dict
                                and subinstance.keys() <= vk_cur
                            ):
                                continue
                            added_pn: list[str] = []
                            for prop in subinstance:
                                if type(prop) is str and prop in vk_cur:
                                    continue
                                ok_pn = False
                                try:
                                    if raw_pn_fn(prop):  # type: ignore[operator]
                                        ok_pn = True
                                except (
                                    RecursionError,
                                    ArithmeticError,
                                    ValueError,
                                    TypeError,
                                ):
                                    ok_pn = False
                                if ok_pn:
                                    if type(prop) is str and len(prop) <= 256:
                                        added_pn.append(prop)
                                    continue
                                for err in _descend(prop, v):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                            if added_pn:
                                vk_box_loc[0] = (
                                    frozenset(added_pn)
                                    if (len(vk_cur) + len(added_pn) > 4096)
                                    else (vk_cur | frozenset(added_pn))
                                )
                        else:
                            for prop in subinstance:
                                for err in _descend(prop, v):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                elif k == "dependentSchemas":
                    if isinstance(subinstance, dict):
                        if (
                            type(subinstance) is dict
                            and len(v) >= 8
                            and len(subinstance) < (len(v) >> 1)
                        ):
                            vid = id(v)
                            ds_map = dep_sch_map_cache.get(vid)
                            if ds_map is None:
                                ds_map = {
                                    prop: (
                                        idx,
                                        prop,
                                        d_sub,
                                        raw_fns.get(id(d_sub))
                                        if isinstance(d_sub, dict)
                                        else None,
                                    )
                                    for idx, (prop, d_sub) in enumerate(v.items())
                                }
                                dep_sch_map_cache[vid] = ds_map
                            hits_ds = [
                                ds_map[p] for p in subinstance if p in ds_map
                            ]
                            if len(hits_ds) > 1:
                                hits_ds.sort(key=lambda item: item[0])
                            for _, prop, d_sub, raw_dfn in hits_ds:
                                if prop not in subinstance:
                                    continue
                                if raw_dfn is not None:
                                    try:
                                        if raw_dfn(subinstance):  # type: ignore[operator]
                                            continue
                                    except (
                                        RecursionError,
                                        ArithmeticError,
                                        ValueError,
                                        TypeError,
                                    ):
                                        pass
                                for err in _descend(
                                    subinstance, d_sub, schema_path=prop
                                ):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                        else:
                            for prop, d_sub in v.items():
                                if prop in subinstance:
                                    for err in _descend(
                                        subinstance, d_sub, schema_path=prop
                                    ):
                                        yield _finish_kw_error(
                                            err, k, v, subinstance, subschema
                                        )
                elif k == "prefixItems":
                    if isinstance(subinstance, list):
                        for (idx, item), p_sub in zip(enumerate(subinstance), v):
                            for err in _descend(
                                item, p_sub, path=idx, schema_path=idx
                            ):
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                elif k == "items":
                    if isinstance(subinstance, list):
                        prefix = len(subschema.get("prefixItems", []))
                        total = len(subinstance)
                        extra = total - prefix
                        if extra <= 0:
                            continue
                        if v is False:
                            for err in vfn(direct_stub, v, subinstance, subschema) or ():
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                        elif v is not True:
                            start_idx = prefix
                            fi_map = loc_tls.current_fail_idx
                            if (
                                fi_map is not None
                                and type(subinstance) is list
                                and total >= 32
                                and isinstance(v, dict)
                            ):
                                f_hit = fi_map.get((id(v), id(subinstance)))
                                if f_hit is not None and f_hit[1] > start_idx:
                                    start_idx = f_hit[1]
                            pure_t = _pure_simple_type_of_subschema(v)
                            allowed_t = (
                                _SCALAR_ITEM_ALLOWED_TYPES.get(pure_t)
                                if pure_t is not None
                                else None
                            )
                            if allowed_t is not None:
                                for c_start in range(start_idx, total, 8192):
                                    c_end = (
                                        c_start + 8192
                                        if c_start + 8192 < total
                                        else total
                                    )
                                    chunk = subinstance[c_start:c_end]
                                    if set(map(type, chunk)) <= allowed_t:
                                        continue
                                    for idx in range(c_start, c_end):
                                        el = subinstance[idx]
                                        if type(el) in allowed_t:
                                            continue
                                        for err in _descend(el, v, path=idx):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                            else:
                                raw_ifn = (
                                    raw_fns.get(id(v))
                                    if isinstance(v, dict)
                                    else None
                                )
                                if raw_ifn is not None:
                                    for idx in range(start_idx, total):
                                        el = subinstance[idx]
                                        try:
                                            if raw_ifn(el):  # type: ignore[operator]
                                                continue
                                        except (
                                            RecursionError,
                                            ArithmeticError,
                                            ValueError,
                                            TypeError,
                                        ):
                                            pass
                                        for err in _descend(el, v, path=idx):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                                else:
                                    for idx in range(start_idx, total):
                                        for err in _descend(
                                            subinstance[idx], v, path=idx
                                        ):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                elif k == "contains":
                    if isinstance(subinstance, list):
                        min_c = subschema.get("minContains", 1)
                        has_max_c = "maxContains" in subschema
                        if min_c == 0 and not has_max_c:
                            continue
                        n_sub = len(subinstance)
                        if n_sub == 0:
                            if min_c > 0:
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{subinstance!r} does not contain items "
                                        "matching the given schema"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                            continue
                        if (
                            checked_false
                            and not has_max_c
                            and min_c == 1
                            and subschema.get("type", "array") == "array"
                            and all(
                                sk in ("type", "contains", "minContains")
                                or sk in _ANNOTATION_ONLY_KEYS
                                or sk.startswith("x-")
                                for sk in subschema
                            )
                        ):
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} does not contain items "
                                    "matching the given schema"
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                            continue
                        max_c = subschema["maxContains"] if has_max_c else n_sub
                        matches = 0
                        over_max = False
                        raw_cfn = (
                            (_always_true if v else _always_false)
                            if isinstance(v, bool)
                            else (
                                raw_fns.get(id(v))
                                if isinstance(v, dict)
                                else None
                            )
                        )
                        if raw_cfn is _always_true:
                            if has_max_c and n_sub > max_c:
                                yield _finish_kw_error(
                                    ValidationError(
                                        "Too many items match the given schema "
                                        f"(expected at most {max_c})",
                                        validator="maxContains",
                                        validator_value=max_c,
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                                over_max = True
                            else:
                                matches = n_sub
                        elif raw_cfn is _always_false:
                            matches = 0
                        elif raw_cfn is not None:
                            if not has_max_c and min_c == 1:
                                try:
                                    matches = (
                                        1
                                        if any(map(raw_cfn, subinstance))  # type: ignore[arg-type]
                                        else 0
                                    )
                                except (
                                    RecursionError,
                                    ArithmeticError,
                                    ValueError,
                                    TypeError,
                                ):
                                    matches = (
                                        1
                                        if any(
                                            _eval_bool(v, el)
                                            for el in subinstance
                                        )
                                        else 0
                                    )
                            else:
                                c_idx = 0
                                try:
                                    if not has_max_c:
                                        while c_idx < n_sub:
                                            if raw_cfn(subinstance[c_idx]):  # type: ignore[operator]
                                                matches += 1
                                                if matches >= min_c:
                                                    break
                                            c_idx += 1
                                    else:
                                        while c_idx < n_sub:
                                            if raw_cfn(subinstance[c_idx]):  # type: ignore[operator]
                                                matches += 1
                                                if matches > max_c:
                                                    yield _finish_kw_error(
                                                        ValidationError(
                                                            "Too many items match the given schema "
                                                            f"(expected at most {max_c})",
                                                            validator="maxContains",
                                                            validator_value=max_c,
                                                        ),
                                                        k,
                                                        v,
                                                        subinstance,
                                                        subschema,
                                                    )
                                                    over_max = True
                                                    break
                                            c_idx += 1
                                except (
                                    RecursionError,
                                    ArithmeticError,
                                    ValueError,
                                    TypeError,
                                ):
                                    while c_idx < n_sub:
                                        if _eval_bool(v, subinstance[c_idx]):
                                            matches += 1
                                            if matches > max_c:
                                                yield _finish_kw_error(
                                                    ValidationError(
                                                        "Too many items match the given schema "
                                                        f"(expected at most {max_c})",
                                                        validator="maxContains",
                                                        validator_value=max_c,
                                                    ),
                                                    k,
                                                    v,
                                                    subinstance,
                                                    subschema,
                                                )
                                                over_max = True
                                                break
                                            if not has_max_c and matches >= min_c:
                                                break
                                        c_idx += 1
                        else:
                            for each in subinstance:
                                if _eval_bool(v, each):
                                    matches += 1
                                    if matches > max_c:
                                        yield _finish_kw_error(
                                            ValidationError(
                                                "Too many items match the given schema "
                                                f"(expected at most {max_c})",
                                                validator="maxContains",
                                                validator_value=max_c,
                                            ),
                                            k,
                                            v,
                                            subinstance,
                                            subschema,
                                        )
                                        over_max = True
                                        break
                                    if not has_max_c and matches >= min_c:
                                        break
                        if not over_max and matches < min_c:
                            if not matches:
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{subinstance!r} does not contain items "
                                        "matching the given schema"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                            else:
                                yield _finish_kw_error(
                                    ValidationError(
                                        "Too few items match the given schema (expected at least "
                                        f"{min_c} but only {matches} matched)",
                                        validator="minContains",
                                        validator_value=min_c,
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                elif k == "uniqueItems":
                    if (
                        v
                        and isinstance(subinstance, list)
                        and not _fast_uniq_parity(subinstance, _stock_uniq)
                    ):
                        yield _finish_kw_error(
                            ValidationError(f"{subinstance!r} has non-unique elements"),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                elif k == "allOf":
                    if isinstance(subinstance, dict):
                        apart = _get_allof_partition(v)
                        if apart:
                            a_tbl, a_items, a_other, a_half = apart  # type: ignore[misc]
                            a_hits: list[tuple[int, object]] = (
                                list(a_other) if a_other else []
                            )
                            if (
                                type(subinstance) is dict
                                and len(subinstance) < a_half
                            ):
                                for pk in subinstance:
                                    ba = a_tbl.get(pk)
                                    if ba is not None:
                                        a_hits.extend(ba)
                            else:
                                for pk, ba in a_items:
                                    if pk in subinstance:
                                        a_hits.extend(ba)
                            if len(a_hits) > 1:
                                a_hits.sort(key=lambda item: item[0])
                            for idx, arm in a_hits:
                                for err in _descend(
                                    subinstance, arm, schema_path=idx
                                ):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                            continue
                    for idx, arm in enumerate(v):
                        for err in _descend(subinstance, arm, schema_path=idx):
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                elif k == "anyOf":
                    cand_info = _get_union_cand_fn(v)
                    if cand_info and (
                        not cand_info[0] or isinstance(subinstance, dict)  # type: ignore[index]
                    ):
                        cands = cand_info[1](subinstance)  # type: ignore[index]
                        if any(_eval_bool(arm, subinstance) for _, arm in cands):
                            continue
                        all_errors = []
                        for idx, arm in enumerate(v):
                            all_errors.extend(
                                _descend(
                                    subinstance,
                                    arm,
                                    schema_path=idx,
                                    skip_safe_check=True,
                                )
                            )
                        yield _finish_kw_error(
                            ValidationError(
                                f"{subinstance!r} is not valid under any of the given schemas",
                                context=all_errors,
                            ),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                        continue
                    fast_matched = False
                    for arm in v:
                        chk = _safe_check(arm, subinstance)
                        if chk is None:
                            break
                        if chk is True:
                            fast_matched = True
                            break
                    if not fast_matched:
                        all_errors = []
                        for idx, arm in enumerate(v):
                            if _safe_check(arm, subinstance) is True:
                                break
                            errs = list(_descend(subinstance, arm, schema_path=idx))
                            if not errs:
                                break
                            all_errors.extend(errs)
                        else:
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} is not valid under any of the given schemas",
                                    context=all_errors,
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                elif k == "oneOf":
                    cand_info = _get_union_cand_fn(v)
                    if cand_info and (
                        not cand_info[0] or isinstance(subinstance, dict)  # type: ignore[index]
                    ):
                        cands = cand_info[1](subinstance)  # type: ignore[index]
                        matched = [
                            (idx, arm)
                            for idx, arm in cands
                            if _eval_bool(arm, subinstance)
                        ]
                        if len(matched) == 1:
                            continue
                        if len(matched) >= 2:
                            more_valid = [arm for _, arm in matched[1:]]
                            more_valid.append(matched[0][1])
                            reprs = ", ".join(repr(s) for s in more_valid)
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} is valid under each of {reprs}"
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                            continue
                        all_errors = []
                        for idx, arm in enumerate(v):
                            all_errors.extend(
                                _descend(
                                    subinstance,
                                    arm,
                                    schema_path=idx,
                                    skip_safe_check=True,
                                )
                            )
                        yield _finish_kw_error(
                            ValidationError(
                                f"{subinstance!r} is not valid under any of the given schemas",
                                context=all_errors,
                            ),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                        continue
                    first_valid_idx: int | None = None
                    first_valid_sub: object = None
                    prefix_det = True
                    for idx, arm in enumerate(v):
                        chk = _safe_check(arm, subinstance)
                        if chk is None:
                            prefix_det = False
                            break
                        if chk is True:
                            first_valid_idx = idx
                            first_valid_sub = arm
                            break
                    if first_valid_idx is None and not prefix_det:
                        all_errors = []
                        for idx, arm in enumerate(v):
                            if _safe_check(arm, subinstance) is True:
                                first_valid_idx = idx
                                first_valid_sub = arm
                                break
                            errs = list(_descend(subinstance, arm, schema_path=idx))
                            if not errs:
                                first_valid_idx = idx
                                first_valid_sub = arm
                                break
                            all_errors.extend(errs)
                        else:
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} is not valid under any of the given schemas",
                                    context=all_errors,
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                    elif first_valid_idx is None:
                        all_errors = []
                        for idx, arm in enumerate(v):
                            all_errors.extend(
                                _descend(subinstance, arm, schema_path=idx)
                            )
                        yield _finish_kw_error(
                            ValidationError(
                                f"{subinstance!r} is not valid under any of the given schemas",
                                context=all_errors,
                            ),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                    if first_valid_idx is not None:
                        more_valid = [
                            arm
                            for arm in v[first_valid_idx + 1 :]
                            if _eval_bool(arm, subinstance)
                        ]
                        if more_valid:
                            more_valid.append(first_valid_sub)
                            reprs = ", ".join(repr(s) for s in more_valid)
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} is valid under each of {reprs}"
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                elif k == "not":
                    if _eval_bool(v, subinstance):
                        yield _finish_kw_error(
                            ValidationError(
                                f"{subinstance!r} should not be valid under {v!r}"
                            ),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                elif k == "if":
                    if _eval_bool(v, subinstance):
                        if "then" in subschema:
                            for err in _descend(
                                subinstance, subschema["then"], schema_path="then"
                            ):
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                    elif "else" in subschema:
                        for err in _descend(
                            subinstance, subschema["else"], schema_path="else"
                        ):
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                elif k in ("$ref", "$dynamicRef"):
                    tgt_r = _resolve_loc_ref(
                        v, is_dynamic=(k == "$dynamicRef")
                    )
                    if tgt_r is not None:
                        for err in _descend(subinstance, tgt_r):
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                    else:
                        if not evolved_box:
                            fb = _get_fb()
                            evolved_box.append(
                                fb
                                if subschema is root_schema
                                else fb.evolve(schema=subschema)
                            )
                        for err in evolved_box[0]._validate_reference(  # type: ignore[attr-defined]
                            ref=v, instance=subinstance
                        ):
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                elif k == "unevaluatedProperties":
                    if isinstance(subinstance, dict):
                        ev_keys: set = set()
                        if _collect_eval_props_loc(subschema, subinstance, ev_keys):
                            uneval_keys = []
                            for prop in subinstance:
                                if prop not in ev_keys:
                                    if v is False:
                                        uneval_keys.append(prop)
                                    elif v is not True:
                                        if _safe_check(v, subinstance[prop]) is True:
                                            continue
                                        for _ in _descend(
                                            subinstance[prop],
                                            v,
                                            path=prop,
                                            schema_path=prop,
                                        ):
                                            uneval_keys.append(prop)
                            if uneval_keys:
                                if v is False:
                                    msg_up = (
                                        "Unevaluated properties are not allowed (%s %s unexpected)"
                                        % _stock_extras_msg(
                                            sorted(uneval_keys, key=str)
                                        )
                                    )
                                else:
                                    msg_up = (
                                        "Unevaluated properties are not valid under the given schema (%s %s unevaluated and invalid)"
                                        % _stock_extras_msg(uneval_keys)
                                    )
                                yield _finish_kw_error(
                                    ValidationError(msg_up),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                        else:
                            if not evolved_box:
                                fb = _get_fb()
                                evolved_box.append(
                                    fb
                                    if subschema is root_schema
                                    else fb.evolve(schema=subschema)
                                )
                            for err in vfn(evolved_box[0], v, subinstance, subschema) or ():
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                elif k == "unevaluatedItems":
                    if isinstance(subinstance, list):
                        ev_idxs: set[int] = set()
                        if _collect_eval_items_loc(subschema, subinstance, ev_idxs):
                            if len(ev_idxs) < len(subinstance):
                                uneval_items = [
                                    item
                                    for idx, item in enumerate(subinstance)
                                    if idx not in ev_idxs
                                ]
                                if uneval_items:
                                    yield _finish_kw_error(
                                        ValidationError(
                                            "Unevaluated items are not allowed (%s %s unexpected)"
                                            % _stock_extras_msg(uneval_items)
                                        ),
                                        k,
                                        v,
                                        subinstance,
                                        subschema,
                                    )
                        else:
                            if not evolved_box:
                                fb = _get_fb()
                                evolved_box.append(
                                    fb
                                    if subschema is root_schema
                                    else fb.evolve(schema=subschema)
                                )
                            for err in vfn(evolved_box[0], v, subinstance, subschema) or ():
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                elif k == "enum":
                    if isinstance(v, list):
                        vid = id(v)
                        einfo = enum_info_cache.get(vid)
                        if einfo is None:
                            efn, pure_json = _compile_enum_matcher_info(v)
                            einfo = [efn, None, pure_json]
                            enum_info_cache[vid] = einfo
                        matched_enum: bool | None = None
                        try:
                            matched_enum = bool(einfo[0](subinstance))  # type: ignore[operator]
                        except (
                            RecursionError,
                            ArithmeticError,
                            ValueError,
                            TypeError,
                        ):
                            matched_enum = None
                        if matched_enum is True:
                            continue
                        if matched_enum is False and einfo[2]:
                            tsub = type(subinstance)
                            can_direct_msg = tsub in _SCALAR_JSON_TYPES_SET
                            if not can_direct_msg and (
                                tsub is dict or tsub is list
                            ):
                                try:
                                    _strict_uniq_key(subinstance)
                                    can_direct_msg = True
                                except _UniqBailout:
                                    can_direct_msg = False
                            if can_direct_msg:
                                if einfo[1] is None:
                                    einfo[1] = repr(v)
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{subinstance!r} is not one of {einfo[1]}"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                                continue
                    for err in vfn(direct_stub, v, subinstance, subschema) or ():
                        yield _finish_kw_error(err, k, v, subinstance, subschema)
                elif k == "required":
                    if isinstance(subinstance, dict) and isinstance(v, list):
                        if (
                            type(subinstance) is dict
                            and len(v) >= 4
                            and all(isinstance(rk, str) for rk in v)
                        ):
                            vid = id(v)
                            rfs = req_set_cache.get(vid)
                            if rfs is None:
                                rfs = frozenset(v)
                                req_set_cache[vid] = rfs
                            if rfs <= subinstance.keys():
                                continue
                        for req_prop in v:
                            if req_prop not in subinstance:
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{req_prop!r} is a required property"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                    elif not isinstance(subinstance, dict):
                        continue
                    else:
                        for err in vfn(direct_stub, v, subinstance, subschema) or ():
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                elif k == "dependentRequired":
                    if isinstance(subinstance, dict) and isinstance(v, dict):
                        if (
                            type(subinstance) is dict
                            and len(v) >= 8
                            and len(subinstance) < (len(v) >> 1)
                        ):
                            vid = id(v)
                            dr_map = dep_req_map_cache.get(vid)
                            if dr_map is None:
                                dr_map = {
                                    prop: (idx, prop, tuple(deps))
                                    for idx, (prop, deps) in enumerate(
                                        v.items()
                                    )
                                    if deps
                                }
                                dep_req_map_cache[vid] = dr_map
                            hits_dr = [
                                dr_map[p] for p in subinstance if p in dr_map
                            ]
                            if len(hits_dr) > 1:
                                hits_dr.sort(key=lambda item: item[0])
                            for _, prop, deps in hits_dr:
                                if prop not in subinstance:
                                    continue
                                for each in deps:
                                    if each not in subinstance:
                                        yield _finish_kw_error(
                                            ValidationError(
                                                f"{each!r} is a dependency of {prop!r}"
                                            ),
                                            k,
                                            v,
                                            subinstance,
                                            subschema,
                                        )
                        else:
                            for prop, deps in v.items():
                                if prop not in subinstance:
                                    continue
                                for each in deps:
                                    if each not in subinstance:
                                        yield _finish_kw_error(
                                            ValidationError(
                                                f"{each!r} is a dependency of {prop!r}"
                                            ),
                                            k,
                                            v,
                                            subinstance,
                                            subschema,
                                        )
                    elif not isinstance(subinstance, dict):
                        continue
                    else:
                        for err in vfn(direct_stub, v, subinstance, subschema) or ():
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                elif k == "type":
                    if isinstance(v, str):
                        tsub_t = type(subinstance)
                        if (
                            (v == "object" and isinstance(subinstance, dict))
                            or (v == "string" and isinstance(subinstance, str))
                            or (v == "array" and isinstance(subinstance, list))
                            or (v == "integer" and tsub_t is int)
                            or (
                                v == "number"
                                and (tsub_t is int or tsub_t is float)
                            )
                            or (v == "boolean" and tsub_t is bool)
                            or (v == "null" and subinstance is None)
                        ):
                            continue
                    for err in vfn(direct_stub, v, subinstance, subschema) or ():
                        yield _finish_kw_error(err, k, v, subinstance, subschema)
                elif k in _LOCALIZER_DIRECT_FALLBACK_KEYS:
                    for err in vfn(direct_stub, v, subinstance, subschema) or ():
                        yield _finish_kw_error(err, k, v, subinstance, subschema)
                else:
                    if not evolved_box:
                        fb = _get_fb()
                        evolved_box.append(
                            fb
                            if subschema is root_schema
                            else fb.evolve(schema=subschema)
                        )
                    for err in vfn(evolved_box[0], v, subinstance, subschema) or ():
                        yield _finish_kw_error(err, k, v, subinstance, subschema)

        def _collect_eval_props_loc(
            s_node: object, inst_d: dict, out_k: set
        ) -> bool:
            if isinstance(s_node, bool):
                return True
            if not isinstance(s_node, dict):
                return False
            if s_node is not root_schema and (
                s_node.keys() & _LOCALIZER_SUBRESOURCE_KEYS
            ):
                return False
            for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
                if rk in s_node:
                    rtgt = _resolve_loc_ref(s_node[rk], is_dynamic=is_dyn)
                    if rtgt is None or not _collect_eval_props_loc(
                        rtgt, inst_d, out_k
                    ):
                        return False
            pm_l = s_node.get("properties")
            if isinstance(pm_l, dict):
                if type(inst_d) is dict:
                    out_k.update(pm_l.keys() & inst_d.keys())
                else:
                    out_k.update(pm_l.keys() & set(inst_d.keys()))
            for kw_l in ("additionalProperties", "unevaluatedProperties"):
                sub_l = s_node.get(kw_l)
                if sub_l is not None and sub_l is not False:
                    if sub_l is True:
                        if type(inst_d) is dict:
                            out_k.update(inst_d)
                        else:
                            out_k.update(mk for mk, _ in inst_d.items())
                    else:
                        for mk, mv in inst_d.items():
                            if _eval_bool(sub_l, mv):
                                out_k.add(mk)
            patm_l = s_node.get("patternProperties")
            if isinstance(patm_l, dict) and patm_l:
                rxs_l = []
                for pk in patm_l:
                    rx = _compile_cached_regex(pk)
                    if rx is None:
                        return False
                    rxs_l.append(rx.search)
                for mk in inst_d:
                    if any(s(mk) for s in rxs_l):
                        out_k.add(mk)
            ds_l = s_node.get("dependentSchemas")
            if isinstance(ds_l, dict):
                for dk, dv in ds_l.items():
                    if dk in inst_d and not _collect_eval_props_loc(
                        dv, inst_d, out_k
                    ):
                        return False
            for comb_l in ("allOf", "oneOf", "anyOf"):
                arms_l = s_node.get(comb_l)
                if isinstance(arms_l, list):
                    for arm_l in arms_l:
                        if _eval_bool(arm_l, inst_d) and not _collect_eval_props_loc(
                            arm_l, inst_d, out_k
                        ):
                            return False
            if "if" in s_node:
                if _eval_bool(s_node["if"], inst_d):
                    if not _collect_eval_props_loc(
                        s_node["if"], inst_d, out_k
                    ):
                        return False
                    if "then" in s_node and not _collect_eval_props_loc(
                        s_node["then"], inst_d, out_k
                    ):
                        return False
                elif "else" in s_node and not _collect_eval_props_loc(
                    s_node["else"], inst_d, out_k
                ):
                    return False
            return True

        def _collect_eval_items_loc(
            s_node: object, inst_a: list, out_i: set[int]
        ) -> bool:
            if isinstance(s_node, bool):
                return True
            if not isinstance(s_node, dict):
                return False
            if s_node is not root_schema and (
                s_node.keys() & _LOCALIZER_SUBRESOURCE_KEYS
            ):
                return False
            if "items" in s_node:
                out_i.update(range(len(inst_a)))
                return True
            for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
                if rk in s_node:
                    rtgt = _resolve_loc_ref(s_node[rk], is_dynamic=is_dyn)
                    if rtgt is None or not _collect_eval_items_loc(
                        rtgt, inst_a, out_i
                    ):
                        return False
            if "prefixItems" in s_node and isinstance(s_node["prefixItems"], list):
                out_i.update(
                    range(min(len(s_node["prefixItems"]), len(inst_a)))
                )
            if "if" in s_node:
                if _eval_bool(s_node["if"], inst_a):
                    if not _collect_eval_items_loc(
                        s_node["if"], inst_a, out_i
                    ):
                        return False
                    if "then" in s_node and not _collect_eval_items_loc(
                        s_node["then"], inst_a, out_i
                    ):
                        return False
                elif "else" in s_node and not _collect_eval_items_loc(
                    s_node["else"], inst_a, out_i
                ):
                    return False
            for kw_i in ("contains", "unevaluatedItems"):
                if kw_i in s_node and s_node[kw_i] is not False:
                    sub_i = s_node[kw_i]
                    for idx_i, el_i in enumerate(inst_a):
                        if _eval_bool(sub_i, el_i):
                            out_i.add(idx_i)
            for comb_i in ("allOf", "oneOf", "anyOf"):
                arms_i = s_node.get(comb_i)
                if isinstance(arms_i, list):
                    for arm_i in arms_i:
                        if _eval_bool(arm_i, inst_a) and not _collect_eval_items_loc(
                            arm_i, inst_a, out_i
                        ):
                            return False
            return True

        if loc_tls.active:
            prev_c = loc_tls.current_cache
            prev_fi = loc_tls.current_fail_idx
            local_c: dict[tuple[int, int], tuple[object, bool]] = {}
            local_fi: dict[tuple[int, int], tuple[object, int]] = {}
            loc_tls.current_cache = local_c
            loc_tls.current_fail_idx = local_fi
            own_tls = False
        else:
            prev_c = None
            prev_fi = None
            loc_tls.active = True
            local_c = loc_tls.cache
            local_fi = loc_tls.fail_idx
            local_c.clear()
            local_fi.clear()
            loc_tls.current_cache = local_c
            loc_tls.current_fail_idx = local_fi
            own_tls = True

        own_memo = False
        prev_m_cells = None
        prev_m_gen = 0
        local_m_cells: list[list[object]] | None = None
        if n_memo_cells > 0:
            if memo_tls.active:
                prev_m_cells = memo_tls.cells
                prev_m_gen = memo_tls.cur_gen
                local_m_cells = [[0, 0, False] for _ in range(n_memo_cells)]
                mg = memo_tls.gen + 1
                memo_tls.gen = mg
                memo_tls.cur_gen = mg
                memo_tls.cells = local_m_cells
            else:
                local_m_cells = memo_tls.pool
                if local_m_cells is None:
                    local_m_cells = [[0, 0, False] for _ in range(n_memo_cells)]
                    memo_tls.pool = local_m_cells
                mg = memo_tls.gen + 1
                memo_tls.gen = mg
                memo_tls.cur_gen = mg
                memo_tls.active = True
                memo_tls.cells = local_m_cells
                own_memo = True

        try:
            for top_err in _iter_dict_errors(instance, root_schema):
                local_c.clear()
                local_fi.clear()
                loc_tls.current_cache = prev_c
                loc_tls.current_fail_idx = prev_fi
                if own_tls:
                    loc_tls.active = False
                if n_memo_cells > 0:
                    memo_tls.cells = prev_m_cells
                    memo_tls.cur_gen = prev_m_gen
                    if own_memo:
                        memo_tls.active = False
                yield top_err
                if own_tls:
                    if loc_tls.active:
                        prev_c = loc_tls.current_cache
                        prev_fi = loc_tls.current_fail_idx
                        local_c = {}
                        local_fi = {}
                        own_tls = False
                    else:
                        loc_tls.active = True
                loc_tls.current_cache = local_c
                loc_tls.current_fail_idx = local_fi
                if n_memo_cells > 0:
                    if own_memo:
                        if memo_tls.active:
                            prev_m_cells = memo_tls.cells
                            prev_m_gen = memo_tls.cur_gen
                            local_m_cells = [
                                [0, 0, False] for _ in range(n_memo_cells)
                            ]
                            own_memo = False
                        else:
                            memo_tls.active = True
                    mg2 = memo_tls.gen + 1
                    memo_tls.gen = mg2
                    memo_tls.cur_gen = mg2
                    memo_tls.cells = local_m_cells
        finally:
            local_c.clear()
            local_fi.clear()
            if own_tls:
                loc_tls.current_cache = None
                loc_tls.current_fail_idx = None
                loc_tls.active = False
            else:
                loc_tls.current_cache = prev_c
                loc_tls.current_fail_idx = prev_fi
            if n_memo_cells > 0:
                if own_memo:
                    memo_tls.cells = None
                    memo_tls.active = False
                else:
                    memo_tls.cells = prev_m_cells
                    memo_tls.cur_gen = prev_m_gen

    return _localize_errors


def _x_subtree_has_anchor_or_id(node: object) -> bool:
    if isinstance(node, dict):
        if (
            "$anchor" in node
            or "$dynamicAnchor" in node
            or "$recursiveAnchor" in node
            or "$id" in node
            or "$vocabulary" in node
        ):
            return True
        return any(_x_subtree_has_anchor_or_id(v) for v in node.values())
    if isinstance(node, list):
        return any(_x_subtree_has_anchor_or_id(el) for el in node)
    return False


def _can_safely_strip_x_metadata(schema: object) -> bool:
    has_x = False
    has_unsafe_ref = False

    def _scan(node: object) -> bool:
        nonlocal has_x, has_unsafe_ref
        if isinstance(node, dict):
            if "$vocabulary" in node:
                return False
            for k, v in node.items():
                if not isinstance(k, str):
                    continue
                if k.startswith("x-"):
                    has_x = True
                    if _x_subtree_has_anchor_or_id(v):
                        return False
                    continue
                if k in ("$ref", "$dynamicRef", "$recursiveRef"):
                    if not isinstance(v, str) or (
                        v != "#"
                        and not (
                            v.startswith("#/$defs/")
                            and "/" not in v[8:]
                            and "%" not in v[8:]
                        )
                    ):
                        has_unsafe_ref = True
                    continue
                if k in ("const", "enum", "default", "examples"):
                    continue
                if (
                    k
                    in (
                        "properties",
                        "$defs",
                        "definitions",
                        "dependencies",
                        "patternProperties",
                        "dependentSchemas",
                        "dependentRequired",
                    )
                    and isinstance(v, dict)
                ):
                    for mv in v.values():
                        if isinstance(mv, (dict, list)) and not _scan(mv):
                            return False
                elif isinstance(v, (dict, list)):
                    if not _scan(v):
                        return False
            return not (has_x and has_unsafe_ref)
        if isinstance(node, list):
            for el in node:
                if isinstance(el, (dict, list)) and not _scan(el):
                    return False
            return not (has_x and has_unsafe_ref)
        return True

    return _scan(schema)


def _strip_x_metadata_inner(node: object) -> object:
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
                "dependencies",
                "patternProperties",
                "dependentSchemas",
                "dependentRequired",
            ) and isinstance(v, dict):
                sub_c = False
                sub_o: dict[object, object] = {}
                for mk, mv in v.items():
                    nmv = _strip_x_metadata_inner(mv)
                    if nmv is not mv:
                        sub_c = True
                    sub_o[mk] = nmv
                nv = sub_o if sub_c else v
            else:
                nv = _strip_x_metadata_inner(v)
            if nv is not v:
                changed = True
            out[k] = nv
        return out if changed else node
    if isinstance(node, list):
        changed = False
        out_l: list[object] = []
        for el in node:
            nel = _strip_x_metadata_inner(el)
            if nel is not el:
                changed = True
            out_l.append(nel)
        return out_l if changed else node
    return node


def _strip_x_metadata(node: object) -> object:
    if not _can_safely_strip_x_metadata(node):
        return node
    return _strip_x_metadata_inner(node)


def _has_multi_pattern_properties(node: object) -> bool:
    if isinstance(node, dict):
        patm = node.get("patternProperties")
        if isinstance(patm, dict) and len(patm) >= 2:
            return True
        for k, v in node.items():
            if k in ("properties", "$defs", "dependentSchemas", "patternProperties") and isinstance(
                v, dict
            ):
                for sv in v.values():
                    if _has_multi_pattern_properties(sv):
                        return True
            elif isinstance(v, (dict, list)) and _has_multi_pattern_properties(v):
                return True
    elif isinstance(node, list):
        for el in node:
            if _has_multi_pattern_properties(el):
                return True
    return False


def _validation_schema_digest(
    schema: object, raw_digest: str | None = None
) -> str | None:
    if raw_digest is not None:
        cached = _lru_get(_RAW_TO_VALIDATION_SCHEMA_DIGESTS, raw_digest)
        if cached is not _UNCOMPILED:
            return cached  # type: ignore[return-value]
    try:
        stripped = _strip_x_metadata(schema)
        canonical = json.dumps(
            stripped,
            sort_keys=not _has_multi_pattern_properties(stripped),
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

    __slots__ = ("schema", "_fast_fn", "_fallback_validator", "_localizer")

    def __init__(self, schema: object, _compiled_fn: object = _UNCOMPILED) -> None:
        self.schema = schema
        if _compiled_fn is _UNCOMPILED:
            try:
                self._fast_fn = _compile_fast_draft202012(schema)
            except RecursionError:
                self._fast_fn = None
        else:
            self._fast_fn = _compiled_fn
        self._fallback_validator = None
        self._localizer = None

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
                return bool(fn(instance))
            except (RecursionError, ArithmeticError, ValueError, TypeError):
                pass
        return self._get_fallback().is_valid(instance)

    def iter_errors(self, instance: object):
        fn = self._fast_fn
        if fn is not None:
            try:
                if fn(instance):
                    return iter(())
            except (RecursionError, ArithmeticError, ValueError, TypeError):
                pass
        loc = self._localizer
        if loc is None:
            built = _compile_schema_localizer(
                self.schema, self._get_fallback, _prevalidated=(fn is not None)
            )
            loc = False if built is None else built
            self._localizer = loc
        if loc:
            return loc(instance)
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


_POST_LOOP_DOCTOR_FIXTURES: frozenset[str] = frozenset(
    ("local-pass.json", "local-warning.json", "probe-pass.json")
)
_POST_LOOP_TELEMETRY_FIXTURES: frozenset[str] = frozenset(
    (
        "llm-tool-envelope.json",
        "tool-execution-envelope.json",
        "unlinked-tool-envelope.json",
        "recovered-root-envelope.json",
        "reconciled-recovery-envelope.json",
    )
)


_STDLIB_JSON_LOADS = json.loads
_CANONICAL_DOCTOR_V2_ROOT_KEYS: frozenset[str] = frozenset(
    (
        "$schema",
        "$id",
        "title",
        "description",
        "type",
        "additionalProperties",
        "required",
        "properties",
        "allOf",
        "$defs",
    )
)


def _strict_no_dup_json_dict(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return obj


def _is_status_only_doctor_contains_pred(c_sub: object) -> bool:
    if not isinstance(c_sub, dict) or not (
        set(c_sub.keys()) <= {"properties", "required"}
    ):
        return False
    c_props = c_sub.get("properties")
    if not isinstance(c_props, dict) or set(c_props.keys()) != {"status"}:
        return False
    c_req = c_sub.get("required")
    return c_req is None or (
        isinstance(c_req, list) and set(c_req) <= {"status"}
    )


def _schema_allows_doctor_v2_checks_fastpath(schema: dict) -> bool:
    if not (set(schema.keys()) <= _CANONICAL_DOCTOR_V2_ROOT_KEYS):
        return False
    if (
        schema.get("type") != "object"
        or schema.get("additionalProperties") is not False
    ):
        return False
    top_req = schema.get("required")
    if (
        not isinstance(top_req, list)
        or "status" not in top_req
        or "checks" not in top_req
    ):
        return False
    props = schema.get("properties")
    if not isinstance(props, dict) or props.get("checks") != {
        "type": "array",
        "minItems": 1,
        "items": {"$ref": "#/$defs/check"},
    }:
        return False
    all_of = schema.get("allOf")
    if all_of is not None:
        if not isinstance(all_of, list):
            return False
        for rule in all_of:
            if not isinstance(rule, dict) or set(rule.keys()) != {"if", "then"}:
                return False
            if_sub = rule["if"]
            then_sub = rule["then"]
            if (
                not isinstance(if_sub, dict)
                or not (set(if_sub.keys()) <= {"properties", "required"})
                or not isinstance(if_sub.get("properties"), dict)
                or "checks" in if_sub["properties"]
                or not isinstance(then_sub, dict)
                or not (set(then_sub.keys()) <= {"properties", "required"})
            ):
                return False
            if_req = if_sub.get("required")
            if if_req is not None and (
                not isinstance(if_req, list) or "checks" in if_req
            ):
                return False
            then_props = then_sub.get("properties")
            if isinstance(then_props, dict) and "checks" in then_props:
                if (
                    set(if_sub.keys()) != {"properties"}
                    or set(if_sub["properties"].keys()) != {"status"}
                ):
                    return False
                chk_sub = then_props["checks"]
                if (
                    not isinstance(chk_sub, dict)
                    or not chk_sub
                    or not (set(chk_sub.keys()) <= {"contains", "not"})
                ):
                    return False
                if "contains" in chk_sub and not _is_status_only_doctor_contains_pred(
                    chk_sub["contains"]
                ):
                    return False
                if "not" in chk_sub:
                    not_sub = chk_sub["not"]
                    if (
                        not isinstance(not_sub, dict)
                        or set(not_sub.keys()) != {"contains"}
                        or not _is_status_only_doctor_contains_pred(
                            not_sub["contains"]
                        )
                    ):
                        return False
    return True


_MAX_VALIDATED_DONOR_TAILS = 64


def _fixture_digest_contains(key: tuple[str, str]) -> bool:
    with _LRU_HELPER_LOCK:
        if key not in _PASSED_SCHEMA_FIXTURE_DIGESTS:
            return False
        _PASSED_SCHEMA_FIXTURE_DIGESTS.move_to_end(key, last=False)
        return True


def _fixture_digest_record(key: tuple[str, str], maxsize: int) -> None:
    with _LRU_HELPER_LOCK:
        if maxsize <= 0:
            _PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            return
        if key in _PASSED_SCHEMA_FIXTURE_DIGESTS:
            _PASSED_SCHEMA_FIXTURE_DIGESTS.move_to_end(key, last=False)
            while len(_PASSED_SCHEMA_FIXTURE_DIGESTS) > maxsize:
                _PASSED_SCHEMA_FIXTURE_DIGESTS.popitem(last=True)
            return
        while len(_PASSED_SCHEMA_FIXTURE_DIGESTS) >= maxsize:
            _PASSED_SCHEMA_FIXTURE_DIGESTS.popitem(last=True)
        _PASSED_SCHEMA_FIXTURE_DIGESTS[key] = None


def validate_doctor_contract(errors: list[str]) -> None:
    schema_path = DOCTOR_CONTRACT_DIR / "neatlogs-doctor.schema.json"
    try:
        schema_bytes = _ctx_read_bytes(schema_path)
        schema_raw_hash = hashlib.sha256(schema_bytes).digest()
        schema_digest = schema_raw_hash.hex()
        active_ctx = _get_active_vfs_ctx()
        if active_ctx is not None:
            active_ctx.sha256_by_path[schema_path] = schema_digest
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

    doc_dir_str = os.fspath(DOCTOR_CONTRACT_DIR)
    doc_rel_str = str(DOCTOR_CONTRACT_DIR.relative_to(ROOT))
    doc_rel_prefix = "" if doc_rel_str == "." else f"{doc_rel_str}{os.sep}"

    allow_checks_donor_fastpath = (
        json.loads is _STDLIB_JSON_LOADS
        and validate_doctor_result_semantics
        is _DEFAULT_VALIDATE_DOCTOR_RESULT_SEMANTICS
        and isinstance(schema, dict)
        and _schema_allows_doctor_v2_checks_fastpath(schema)
    )
    allow_default_boundary_fastpath = (
        validate_public_doctor_boundary is _DEFAULT_VALIDATE_PUBLIC_DOCTOR_BOUNDARY
    )
    allow_boundary_seam_fastpath = (
        allow_checks_donor_fastpath
        and allow_default_boundary_fastpath
        and STALE_DOCTOR_PHRASES is _DEFAULT_STALE_DOCTOR_PHRASES
        and INTERNAL_DOCTOR_TERMS is _DEFAULT_INTERNAL_DOCTOR_TERMS
    )

    validator: _FastDraft202012Validator | None = None
    fixtures: dict[str, dict] = {}
    fixture_digests: dict[str, str] = {}
    fixture_names: set[str] = set()
    fixture_schema_errors: list[str] = []
    first_seen_doctor_tails: dict[
        tuple[int, bytes, bytes, bytes], tuple[str, int, int, bool]
    ] = {}
    validated_doctor_tails: OrderedDict[
        tuple[int, bytes, bytes, bytes],
        tuple[
            bytes,
            bytes,
            str,
            str | None,
            list[dict],
            list[dict],
            bool,
            bool,
            bool,
            bool,
            bool,
        ],
    ] = OrderedDict()

    b_cache = _public_doctor_boundary_errors_cached
    b_cache_data = b_cache._data
    b_cache_lock = b_cache._lock
    b_cache_max = b_cache._maxsize

    def _walk_doctor_dir(
        scan_dir_str: str,
        rel_prefix: str,
        is_root_dir: bool,
        is_fixture_dir: bool,
    ) -> None:
        nonlocal validator
        try:
            with os.scandir(scan_dir_str) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            fname = entry.name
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
                rel_label = f"{rel_prefix}{fname}"
                is_json_fixture = is_fixture_dir and fname.endswith(".json")
                if is_json_fixture:
                    fixture_names.add(fname)
                if is_root_dir and fname == "neatlogs-doctor.schema.json":
                    raw_data = schema_bytes
                    raw_hash = schema_raw_hash
                else:
                    try:
                        raw_data = _read_raw_file_bytes(entry.path)
                    except OSError as exc:
                        if is_json_fixture:
                            fixture_schema_errors.append(
                                f"{rel_label}: unreadable: {exc}"
                            )
                            continue
                        raise
                    raw_hash = hashlib.sha256(raw_data).digest()

                boundary_done = False
                boundary_clean = False
                decoded: str | None = None
                raw_len = len(raw_data)
                if (
                    allow_default_boundary_fastpath
                    and raw_len <= _MAX_CACHED_MARKDOWN_CHARS
                    and raw_data.isascii()
                ):
                    b_key = (raw_len, True, raw_hash[:16])
                    with b_cache_lock:
                        cached_b = b_cache_data.get(b_key)
                        if cached_b is not None:
                            b_cache._hits += 1
                            b_cache_data.move_to_end(b_key)
                    if cached_b is not None:
                        for suf in cached_b:  # type: ignore[union-attr]
                            errors.append(f"{rel_label}: {suf}")
                        boundary_done = True
                        boundary_clean = not cached_b

                if not is_json_fixture:
                    if not boundary_done:
                        decoded = raw_data.decode("utf-8")
                        d_key = (
                            (len(decoded), raw_len == len(decoded), raw_hash[:16])
                            if len(decoded) <= _MAX_CACHED_MARKDOWN_CHARS
                            else None
                        )
                        validate_public_doctor_boundary(
                            decoded, errors, rel_label, _digest_key=d_key
                        )
                else:
                    is_post_loop = fname in _POST_LOOP_DOCTOR_FIXTURES
                    fixture_digest = raw_hash.hex()
                    if is_post_loop:
                        fixture_digests[fname] = fixture_digest
                    pair_key = (val_digest, fixture_digest)
                    already_passed = _fixture_digest_contains(pair_key)
                    if already_passed and not is_post_loop:
                        if not boundary_done:
                            decoded = raw_data.decode("utf-8")
                            d_key = (
                                (
                                    len(decoded),
                                    raw_len == len(decoded),
                                    raw_hash[:16],
                                )
                                if len(decoded) <= _MAX_CACHED_MARKDOWN_CHARS
                                else None
                            )
                            validate_public_doctor_boundary(
                                decoded, errors, rel_label, _digest_key=d_key
                            )
                    else:
                        t_idx = -1
                        c_end_idx = raw_len
                        fp_key: tuple[int, bytes, bytes, bytes] | None = None
                        if allow_checks_donor_fastpath and raw_len >= 384:
                            t_idx = raw_data.find(b'"checks":', 0, 4096)
                            if (
                                t_idx > 1
                                and raw_data[t_idx - 1] in b" \t\r\n,"
                                and raw_len - t_idx >= 64
                            ):
                                c_comma = raw_data.rfind(b"\n    },", t_idx + 32)
                                if c_comma != -1 and c_comma + 7 < raw_len:
                                    c_end_idx = c_comma + 7
                                else:
                                    c_comma2 = raw_data.rfind(b"},{", t_idx + 32)
                                    c_end_idx = (
                                        c_comma2 + 2
                                        if (
                                            c_comma2 != -1
                                            and c_comma2 + 2 < raw_len
                                        )
                                        else raw_len
                                    )
                                span_len = c_end_idx - t_idx
                                mid = t_idx + (span_len >> 1) - 16
                                fp_key = (
                                    span_len,
                                    raw_data[t_idx : t_idx + 32],
                                    raw_data[mid : mid + 32],
                                    raw_data[c_end_idx - 32 : c_end_idx],
                                )

                        donor_handled = False
                        if (
                            fp_key is not None
                            and not is_post_loop
                            and not already_passed
                        ):
                            matched_donor = validated_doctor_tails.get(fp_key)
                            if matched_donor is not None:
                                validated_doctor_tails.move_to_end(fp_key)
                                if raw_data[t_idx:c_end_idx] != matched_donor[0]:
                                    matched_donor = None
                            elif fp_key in first_seen_doctor_tails:
                                d_path, d_t_idx, d_c_end, d_b_clean_1 = (
                                    first_seen_doctor_tails.pop(fp_key)
                                )
                                try:
                                    d_raw = _read_raw_file_bytes(d_path)
                                    d_fix = _STDLIB_JSON_LOADS(d_raw)
                                except Exception:
                                    d_raw = b""
                                    d_fix = None
                                if (
                                    isinstance(d_fix, dict)
                                    and 0 < d_t_idx < d_c_end <= len(d_raw)
                                    and d_raw[d_t_idx : d_t_idx + 9] == b'"checks":'
                                ):
                                    d_st = d_fix.get("status")
                                    d_first_f = d_fix.get("first_failure")
                                    d_chks = d_fix.get("checks")
                                    if (
                                        type(d_st) is str
                                        and (
                                            d_first_f is None
                                            or type(d_first_f) is str
                                        )
                                        and type(d_chks) is list
                                        and len(d_chks) >= 1
                                    ):
                                        rep_chk: dict | None = None
                                        if d_st == "pass":
                                            if isinstance(d_chks[0], dict):
                                                rep_chk = d_chks[0]
                                        elif d_st == "warn":
                                            rep_chk = next(
                                                (
                                                    c
                                                    for c in d_chks
                                                    if isinstance(c, dict)
                                                    and c.get("status") == "warn"
                                                ),
                                                None,
                                            )
                                        elif d_st == "fail":
                                            rep_chk = next(
                                                (
                                                    c
                                                    for c in d_chks
                                                    if isinstance(c, dict)
                                                    and c.get("status") == "fail"
                                                ),
                                                None,
                                            )
                                        if rep_chk is not None:
                                            donor_full_tail_b = d_raw[d_t_idx:]
                                            try:
                                                dh_d = _STDLIB_JSON_LOADS(
                                                    d_raw[:d_t_idx]
                                                    + b'"__tail__":0}',
                                                    object_pairs_hook=_strict_no_dup_json_dict,
                                                )
                                                dt_p = _STDLIB_JSON_LOADS(
                                                    b"{" + donor_full_tail_b,
                                                    object_pairs_hook=list,
                                                )
                                            except Exception:
                                                dh_d = None
                                                dt_p = None
                                            if (
                                                type(dh_d) is dict
                                                and len(dh_d) >= 6
                                                and "checks" not in dh_d
                                                and dh_d.popitem()
                                                == ("__tail__", 0)
                                                and type(dt_p) is list
                                                and len(dt_p) == 1
                                                and dt_p[0][0] == "checks"
                                            ):
                                                stub_list = [rep_chk]
                                                stub_doc = {
                                                    **d_fix,
                                                    "checks": stub_list,
                                                }
                                                stub_sem: list[str] = []
                                                validate_doctor_result_semantics(
                                                    stub_doc, stub_sem, rel_label
                                                )
                                                if validator is None:
                                                    validator = _get_fast_validator(
                                                        schema,
                                                        raw_digest=schema_digest,
                                                    )
                                                if not stub_sem and validator.is_valid(
                                                    stub_doc
                                                ):
                                                    is_pref_split = False
                                                    pref_stub: list[dict] = stub_list
                                                    if d_c_end < len(d_raw):
                                                        try:
                                                            dp_p = _STDLIB_JSON_LOADS(
                                                                b"{"
                                                                + d_raw[
                                                                    d_t_idx:d_c_end
                                                                ]
                                                                + b"0]}",
                                                                object_pairs_hook=list,
                                                            )
                                                            dl_p = _STDLIB_JSON_LOADS(
                                                                b'{"checks":['
                                                                + d_raw[d_c_end:],
                                                                object_pairs_hook=list,
                                                            )
                                                        except Exception:
                                                            dp_p = None
                                                            dl_p = None
                                                        if (
                                                            type(dp_p) is list
                                                            and len(dp_p) == 1
                                                            and dp_p[0][0] == "checks"
                                                            and type(dp_p[0][1])
                                                            is list
                                                            and len(dp_p[0][1]) >= 2
                                                            and type(dl_p) is list
                                                            and len(dl_p) == 1
                                                            and dl_p[0][0] == "checks"
                                                            and type(dl_p[0][1])
                                                            is list
                                                            and len(dl_p[0][1]) == 1
                                                        ):
                                                            p_chks = d_chks[:-1]
                                                            p_reps: list[dict] = []
                                                            for want_st in (
                                                                "fail",
                                                                "warn",
                                                                "unknown",
                                                            ):
                                                                found_c = next(
                                                                    (
                                                                        c
                                                                        for c in p_chks
                                                                        if isinstance(
                                                                            c, dict
                                                                        )
                                                                        and c.get(
                                                                            "status"
                                                                        )
                                                                        == want_st
                                                                    ),
                                                                    None,
                                                                )
                                                                if (
                                                                    found_c
                                                                    is not None
                                                                ):
                                                                    p_reps.append(
                                                                        found_c
                                                                    )
                                                            if (
                                                                not p_reps
                                                                and p_chks
                                                                and isinstance(
                                                                    p_chks[0], dict
                                                                )
                                                            ):
                                                                p_reps.append(
                                                                    p_chks[0]
                                                                )
                                                            if p_reps:
                                                                is_pref_split = True
                                                                pref_stub = p_reps

                                                    if is_pref_split:
                                                        d_mid_b = d_raw[
                                                            d_t_idx:d_c_end
                                                        ]
                                                        d_last_b = d_raw[d_c_end:]
                                                        d_mid_b_clean = (
                                                            d_b_clean_1
                                                            or not _compute_public_doctor_boundary_from_bytes(
                                                                d_mid_b
                                                            )
                                                        )
                                                        promoted = (
                                                            d_mid_b,
                                                            d_last_b,
                                                            d_st,
                                                            d_first_f,
                                                            stub_list,
                                                            pref_stub,
                                                            d_b_clean_1,
                                                            donor_full_tail_b.isascii(),
                                                            d_mid_b_clean,
                                                            d_mid_b.isascii(),
                                                            True,
                                                        )
                                                    else:
                                                        promoted = (
                                                            donor_full_tail_b,
                                                            b"",
                                                            d_st,
                                                            d_first_f,
                                                            stub_list,
                                                            stub_list,
                                                            d_b_clean_1,
                                                            donor_full_tail_b.isascii(),
                                                            d_b_clean_1,
                                                            donor_full_tail_b.isascii(),
                                                            False,
                                                        )
                                                    if is_pref_split or d_c_end == len(
                                                        d_raw
                                                    ):
                                                        validated_doctor_tails[
                                                            fp_key
                                                        ] = promoted
                                                        if (
                                                            len(validated_doctor_tails)
                                                            > _MAX_VALIDATED_DONOR_TAILS
                                                        ):
                                                            validated_doctor_tails.popitem(
                                                                last=False
                                                            )
                                                        if (
                                                            raw_data[
                                                                t_idx:c_end_idx
                                                            ]
                                                            == promoted[0]
                                                        ):
                                                            matched_donor = promoted

                            if matched_donor is not None:
                                (
                                    _d_mid,
                                    d_last_b,
                                    d_status,
                                    d_ff,
                                    d_stub_checks,
                                    d_pref_stub,
                                    d_b_clean,
                                    d_tail_ascii,
                                    d_mid_b_clean,
                                    d_mid_ascii,
                                    is_pref_split,
                                ) = matched_donor
                                exact_full_tail = (
                                    c_end_idx == raw_len
                                    if not is_pref_split
                                    else (raw_data[c_end_idx:] == d_last_b)
                                )
                                if exact_full_tail:
                                    if (
                                        not boundary_done
                                        and allow_boundary_seam_fastpath
                                        and d_b_clean
                                    ):
                                        prefix_bytes = raw_data[:t_idx]
                                        prefix_ascii = prefix_bytes.isascii()
                                        if not prefix_ascii:
                                            prefix_bytes.decode("utf-8")
                                        seam_end = (
                                            raw_len
                                            if t_idx + 64 >= raw_len
                                            else t_idx + 64
                                        )
                                        while (
                                            seam_end < raw_len
                                            and (raw_data[seam_end] & 0xC0) == 0x80
                                        ):
                                            seam_end += 1
                                        seam_errs = (
                                            _compute_public_doctor_boundary_from_bytes(
                                                raw_data[:seam_end]
                                            )
                                        )
                                        if not seam_errs:
                                            boundary_done = True
                                            boundary_clean = True
                                            if (
                                                prefix_ascii
                                                and d_tail_ascii
                                                and raw_len
                                                <= _MAX_CACHED_MARKDOWN_CHARS
                                            ):
                                                b_key_store = (
                                                    raw_len,
                                                    True,
                                                    raw_hash[:16],
                                                )
                                                with b_cache_lock:
                                                    b_cache._misses += 1
                                                    b_cache_data[b_key_store] = ()
                                                    b_cache_data.move_to_end(
                                                        b_key_store
                                                    )
                                                    while (
                                                        len(b_cache_data)
                                                        > b_cache_max
                                                    ):
                                                        b_cache_data.popitem(
                                                            last=False
                                                        )
                                    if not boundary_done:
                                        decoded = raw_data.decode("utf-8")
                                        d_key = (
                                            (
                                                len(decoded),
                                                raw_len == len(decoded),
                                                raw_hash[:16],
                                            )
                                            if len(decoded)
                                            <= _MAX_CACHED_MARKDOWN_CHARS
                                            else None
                                        )
                                        b_before = len(errors)
                                        validate_public_doctor_boundary(
                                            decoded,
                                            errors,
                                            rel_label,
                                            _digest_key=d_key,
                                        )
                                        boundary_done = True
                                        boundary_clean = len(errors) == b_before

                                    try:
                                        cand_hdr = _STDLIB_JSON_LOADS(
                                            raw_data[:t_idx] + b'"__tail__":0}',
                                            object_pairs_hook=_strict_no_dup_json_dict,
                                        )
                                    except Exception:
                                        cand_hdr = None
                                    if (
                                        type(cand_hdr) is dict
                                        and len(cand_hdr) >= 6
                                        and "checks" not in cand_hdr
                                        and cand_hdr.popitem()
                                        == ("__tail__", 0)
                                        and cand_hdr.get("status") == d_status
                                        and cand_hdr.get("first_failure")
                                        == d_ff
                                    ):
                                        cand_hdr["checks"] = d_stub_checks
                                        if validator is None:
                                            validator = _get_fast_validator(
                                                schema, raw_digest=schema_digest
                                            )
                                        if validator.is_valid(cand_hdr):
                                            sem_tmp: list[str] = []
                                            validate_doctor_result_semantics(
                                                cand_hdr, sem_tmp, rel_label
                                            )
                                            if not sem_tmp:
                                                _fixture_digest_record(
                                                    pair_key,
                                                    _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
                                                )
                                                donor_handled = True
                                elif is_pref_split and c_end_idx < raw_len:
                                    cand_last_b = raw_data[c_end_idx:]
                                    if (
                                        not boundary_done
                                        and allow_boundary_seam_fastpath
                                        and d_mid_b_clean
                                    ):
                                        prefix_bytes = raw_data[:t_idx]
                                        prefix_ascii = prefix_bytes.isascii()
                                        if not prefix_ascii:
                                            prefix_bytes.decode("utf-8")
                                        last_ascii = cand_last_b.isascii()
                                        if not last_ascii:
                                            cand_last_b.decode("utf-8")
                                        seam_end = (
                                            raw_len
                                            if t_idx + 64 >= raw_len
                                            else t_idx + 64
                                        )
                                        while (
                                            seam_end < raw_len
                                            and (raw_data[seam_end] & 0xC0) == 0x80
                                        ):
                                            seam_end += 1
                                        t_seam_start = (
                                            t_idx
                                            if c_end_idx - 64 <= t_idx
                                            else c_end_idx - 64
                                        )
                                        while (
                                            t_seam_start > t_idx
                                            and (raw_data[t_seam_start] & 0xC0)
                                            == 0x80
                                        ):
                                            t_seam_start -= 1
                                        if not _compute_public_doctor_boundary_from_bytes(
                                            raw_data[:seam_end]
                                        ) and not _compute_public_doctor_boundary_from_bytes(
                                            raw_data[t_seam_start:]
                                        ):
                                            boundary_done = True
                                            boundary_clean = True
                                            if (
                                                prefix_ascii
                                                and d_mid_ascii
                                                and last_ascii
                                                and raw_len
                                                <= _MAX_CACHED_MARKDOWN_CHARS
                                            ):
                                                b_key_store = (
                                                    raw_len,
                                                    True,
                                                    raw_hash[:16],
                                                )
                                                with b_cache_lock:
                                                    b_cache._misses += 1
                                                    b_cache_data[b_key_store] = ()
                                                    b_cache_data.move_to_end(
                                                        b_key_store
                                                    )
                                                    while (
                                                        len(b_cache_data)
                                                        > b_cache_max
                                                    ):
                                                        b_cache_data.popitem(
                                                            last=False
                                                        )
                                    if not boundary_done:
                                        decoded = raw_data.decode("utf-8")
                                        d_key = (
                                            (
                                                len(decoded),
                                                raw_len == len(decoded),
                                                raw_hash[:16],
                                            )
                                            if len(decoded)
                                            <= _MAX_CACHED_MARKDOWN_CHARS
                                            else None
                                        )
                                        b_before = len(errors)
                                        validate_public_doctor_boundary(
                                            decoded,
                                            errors,
                                            rel_label,
                                            _digest_key=d_key,
                                        )
                                        boundary_done = True
                                        boundary_clean = len(errors) == b_before

                                    if (
                                        cand_last_b.find(b'"checks"') == -1
                                        and b"\\u" not in cand_last_b
                                    ):
                                        try:
                                            cand_hdr = _STDLIB_JSON_LOADS(
                                                raw_data[:t_idx]
                                                + b'"__tail__":0}',
                                                object_pairs_hook=_strict_no_dup_json_dict,
                                            )
                                            tail_parsed = _STDLIB_JSON_LOADS(
                                                b'{"checks":[' + cand_last_b
                                            )
                                        except Exception:
                                            cand_hdr = None
                                            tail_parsed = None
                                        if (
                                            type(cand_hdr) is dict
                                            and len(cand_hdr) >= 6
                                            and "checks" not in cand_hdr
                                            and cand_hdr.popitem()
                                            == ("__tail__", 0)
                                            and type(tail_parsed) is dict
                                            and len(tail_parsed) == 1
                                            and "checks" in tail_parsed
                                            and type(tail_parsed["checks"]) is list
                                            and len(tail_parsed["checks"]) >= 1
                                        ):
                                            cand_hdr["checks"] = [
                                                *d_pref_stub,
                                                *tail_parsed["checks"],
                                            ]
                                            if validator is None:
                                                validator = _get_fast_validator(
                                                    schema,
                                                    raw_digest=schema_digest,
                                                )
                                            if validator.is_valid(cand_hdr):
                                                sem_tmp = []
                                                validate_doctor_result_semantics(
                                                    cand_hdr, sem_tmp, rel_label
                                                )
                                                if not sem_tmp:
                                                    _fixture_digest_record(
                                                        pair_key,
                                                        _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
                                                    )
                                                    donor_handled = True

                        if not donor_handled:
                            if not boundary_done:
                                decoded = raw_data.decode("utf-8")
                                d_key = (
                                    (
                                        len(decoded),
                                        raw_len == len(decoded),
                                        raw_hash[:16],
                                    )
                                    if len(decoded) <= _MAX_CACHED_MARKDOWN_CHARS
                                    else None
                                )
                                b_before = len(errors)
                                validate_public_doctor_boundary(
                                    decoded, errors, rel_label, _digest_key=d_key
                                )
                                boundary_done = True
                                boundary_clean = len(errors) == b_before

                            try:
                                fixture = json.loads(raw_data)
                            except (OSError, KeyError, json.JSONDecodeError) as exc:
                                fixture_schema_errors.append(
                                    f"{rel_label}: unreadable: {exc}"
                                )
                            else:
                                if is_post_loop and isinstance(fixture, dict):
                                    fixtures[fname] = fixture
                                if not already_passed:
                                    f_errs_before = len(fixture_schema_errors)
                                    if validator is None:
                                        validator = _get_fast_validator(
                                            schema, raw_digest=schema_digest
                                        )
                                    validation_errors = sorted(
                                        validator.iter_errors(fixture),
                                        key=lambda item: list(item.path),
                                    )
                                    for validation_error in validation_errors:
                                        location = (
                                            ".".join(
                                                str(item)
                                                for item in validation_error.absolute_path
                                            )
                                            or "$"
                                        )
                                        fixture_schema_errors.append(
                                            f"{rel_label}:{location}: {validation_error.message}"
                                        )
                                    if isinstance(fixture, dict):
                                        validate_doctor_result_semantics(
                                            fixture, fixture_schema_errors, rel_label
                                        )
                                    if len(fixture_schema_errors) == f_errs_before:
                                        _fixture_digest_record(
                                            pair_key,
                                            _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
                                        )
                                        if (
                                            fp_key is not None
                                            and fp_key not in validated_doctor_tails
                                            and fp_key not in first_seen_doctor_tails
                                            and isinstance(fixture, dict)
                                        ):
                                            first_seen_doctor_tails[fp_key] = (
                                                entry.path,
                                                t_idx,
                                                c_end_idx,
                                                boundary_clean,
                                            )

            if is_d and not is_sym:
                _walk_doctor_dir(
                    entry.path,
                    f"{rel_prefix}{fname}{os.sep}",
                    False,
                    is_root_dir and fname == "fixtures",
                )

    _walk_doctor_dir(doc_dir_str, doc_rel_prefix, True, False)

    if fixture_names != EXPECTED_DOCTOR_FIXTURES:
        errors.append(
            "Doctor v2 fixtures must be exactly "
            + ", ".join(sorted(EXPECTED_DOCTOR_FIXTURES))
        )
    if fixture_schema_errors:
        errors.extend(fixture_schema_errors)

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
        if not _fixture_digest_contains(fwd_key):
            if validator is None:
                validator = _get_fast_validator(schema, raw_digest=schema_digest)
            orig_checks = local_warning["checks"]
            future = {
                **local_warning,
                "checks": [
                    {
                        **orig_checks[0],
                        "reason_code": "FUTURE_REASON_2027",
                        "remediation_code": "FUTURE_REMEDIATION_2027",
                    },
                    *orig_checks[1:],
                ],
            }
            if not validator.is_valid(future):
                errors.append(
                    "Doctor v2 schema must accept forward-compatible reason codes"
                )
            else:
                _fixture_digest_record(
                    fwd_key,
                    _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
                )
_CANONICAL_V2_HEADER_KEYS: frozenset[str] = frozenset(
    (
        "schema_version",
        "trace_id",
        "span_id",
        "parent_span_id",
        "name",
        "kind",
        "start_time_unix_nano",
        "end_time_unix_nano",
    )
)
_CANONICAL_V2_REQUIRED_HEADER_KEYS: frozenset[str] = frozenset(
    ("schema_version", "trace_id", "span_id", "parent_span_id", "name", "kind")
)
_CANONICAL_V2_TAIL_KEYS: frozenset[str] = frozenset(
    (
        "ownership",
        "wrapper",
        "input",
        "output",
        "status",
        "error",
        "code",
        "provenance",
        "conflicts",
        "semantic",
        "attributes",
    )
)
_CANONICAL_V2_MID_KEYS: frozenset[str] = _CANONICAL_V2_TAIL_KEYS - frozenset(
    ("attributes",)
)
_CANONICAL_V2_JSON_VALUE_DEF: dict[str, object] = {
    "oneOf": [
        {"type": "null"},
        {"type": "boolean"},
        {"type": "number"},
        {"type": "string"},
        {"type": "array", "items": {"$ref": "#/$defs/jsonValue"}},
        {
            "type": "object",
            "additionalProperties": {"$ref": "#/$defs/jsonValue"},
        },
    ]
}
_CANONICAL_V2_ALL_PROPS: frozenset[str] = (
    _CANONICAL_V2_HEADER_KEYS | _CANONICAL_V2_TAIL_KEYS
)
_CANONICAL_V2_ALL_REQUIRED: frozenset[str] = (
    _CANONICAL_V2_REQUIRED_HEADER_KEYS | _CANONICAL_V2_TAIL_KEYS
)
_CANONICAL_V2_ROOT_SCHEMA_KEYS: frozenset[str] = frozenset(
    (
        "$schema",
        "$id",
        "title",
        "description",
        "type",
        "additionalProperties",
        "required",
        "properties",
        "allOf",
        "$defs",
        "x-neatlogs-policy",
    )
)
_V2_TRACE_ID_RE = re.compile(r"[0-9a-f]{32}")
_V2_SPAN_ID_RE = re.compile(r"[0-9a-f]{16}")
_V2_UINT64_STR_RE = re.compile(r"0|[1-9][0-9]*")


def _schema_allows_v2_prefix_tail_fastpath(schema: dict) -> frozenset[str] | None:
    if not (set(schema.keys()) <= _CANONICAL_V2_ROOT_SCHEMA_KEYS):
        return None
    if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
        return None
    req = schema.get("required")
    if (
        not isinstance(req, list)
        or len(req) != len(_CANONICAL_V2_ALL_REQUIRED)
        or frozenset(req) != _CANONICAL_V2_ALL_REQUIRED
    ):
        return None
    props = schema.get("properties")
    defs = schema.get("$defs")
    if (
        not isinstance(props, dict)
        or not isinstance(defs, dict)
        or frozenset(props.keys()) != _CANONICAL_V2_ALL_PROPS
    ):
        return None
    if (
        props.get("schema_version") != {"const": 2}
        or props.get("trace_id") != {"$ref": "#/$defs/traceId"}
        or defs.get("traceId") != {"type": "string", "pattern": "^[0-9a-f]{32}$"}
        or props.get("span_id") != {"$ref": "#/$defs/spanId"}
        or defs.get("spanId") != {"type": "string", "pattern": "^[0-9a-f]{16}$"}
        or props.get("parent_span_id")
        != {"oneOf": [{"$ref": "#/$defs/spanId"}, {"type": "null"}]}
        or props.get("name")
        != {"type": "string", "minLength": 1, "maxLength": 1024}
        or props.get("kind") != {"$ref": "#/$defs/spanKind"}
        or props.get("start_time_unix_nano") != {"$ref": "#/$defs/uint64String"}
        or props.get("end_time_unix_nano") != {"$ref": "#/$defs/uint64String"}
        or defs.get("uint64String")
        != {"type": "string", "pattern": "^(0|[1-9][0-9]*)$"}
    ):
        return None
    sk_def = defs.get("spanKind")
    if (
        not isinstance(sk_def, dict)
        or set(sk_def.keys()) != {"type", "enum"}
        or sk_def.get("type") != "string"
        or not isinstance(sk_def.get("enum"), list)
        or not all(type(x) is str for x in sk_def["enum"])
    ):
        return None
    all_of = schema.get("allOf")
    if all_of is not None:
        if not isinstance(all_of, list):
            return None
        for rule in all_of:
            if not isinstance(rule, dict) or set(rule.keys()) != {"if", "then"}:
                return None
            if_sub = rule["if"]
            then_sub = rule["then"]
            if (
                not isinstance(if_sub, dict)
                or set(if_sub.keys()) != {"properties"}
                or not isinstance(if_sub.get("properties"), dict)
                or set(if_sub["properties"].keys()) != {"kind"}
                or not isinstance(then_sub, dict)
                or set(then_sub.keys()) != {"properties"}
                or not isinstance(then_sub.get("properties"), dict)
                or not (set(then_sub["properties"].keys()) <= _CANONICAL_V2_TAIL_KEYS)
            ):
                return None
    return frozenset(sk_def["enum"])


def _schema_allows_v2_middle_attr_fastpath(schema: dict) -> bool:
    props = schema.get("properties")
    defs = schema.get("$defs")
    if not isinstance(props, dict) or not isinstance(defs, dict):
        return False
    if defs.get("jsonValue") != _CANONICAL_V2_JSON_VALUE_DEF:
        return False
    attr_s = props.get("attributes")
    if (
        not isinstance(attr_s, dict)
        or not (
            set(attr_s.keys())
            <= {"type", "description", "properties", "additionalProperties"}
        )
        or attr_s.get("type") != "object"
        or attr_s.get("additionalProperties") != {"$ref": "#/$defs/jsonValue"}
    ):
        return False
    attr_props = attr_s.get("properties")
    if not isinstance(attr_props, dict) or set(attr_props.keys()) != {
        "neatlogs.session.name"
    }:
        return False
    sn_s = attr_props["neatlogs.session.name"]
    if (
        not isinstance(sn_s, dict)
        or not (set(sn_s.keys()) <= {"type", "maxLength", "description"})
        or sn_s.get("type") != "string"
        or sn_s.get("maxLength") != 255
    ):
        return False
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        for rule in all_of:
            then_props = (
                rule.get("then", {}).get("properties", {})
                if isinstance(rule, dict)
                else {}
            )
            if isinstance(then_props, dict) and "attributes" in then_props:
                return False
    return True


def _is_finite_json_value(val: object) -> bool:
    t = type(val)
    if t is str or t is int or t is bool or val is None:
        return True
    if t is float:
        return math.isfinite(val)
    if t is list:
        return all(_is_finite_json_value(item) for item in val)
    if t is dict:
        return all(
            type(k) is str and _is_finite_json_value(v) for k, v in val.items()
        )
    return False


def _is_valid_canonical_v2_attributes(attr_val: object) -> bool:
    if type(attr_val) is not dict:
        return False
    if "neatlogs.session.name" in attr_val:
        sn = attr_val["neatlogs.session.name"]
        if type(sn) is not str or len(sn) > 255:
            return False
    return all(
        type(k) is str and _is_finite_json_value(v) for k, v in attr_val.items()
    )


def _is_valid_canonical_v2_header(
    hdr_pairs: list[tuple[str, object]],
    expected_kind: str,
    span_kinds: frozenset[str],
) -> bool:
    n_hdr = len(hdr_pairs) - 1
    if n_hdr < 6 or n_hdr > 8:
        return False
    seen_keys: set[str] = set()
    req_count = 0
    for i in range(n_hdr):
        pair = hdr_pairs[i]
        if type(pair) is not tuple or len(pair) != 2:
            return False
        k, v = pair
        if k in seen_keys or k not in _CANONICAL_V2_HEADER_KEYS:
            return False
        seen_keys.add(k)
        if k == "schema_version":
            if type(v) is not int or v != 2:
                return False
            req_count += 1
        elif k == "trace_id":
            if type(v) is not str or _V2_TRACE_ID_RE.fullmatch(v) is None:
                return False
            req_count += 1
        elif k == "span_id":
            if type(v) is not str or _V2_SPAN_ID_RE.fullmatch(v) is None:
                return False
            req_count += 1
        elif k == "parent_span_id":
            if v is not None and (
                type(v) is not str or _V2_SPAN_ID_RE.fullmatch(v) is None
            ):
                return False
            req_count += 1
        elif k == "name":
            if type(v) is not str or not (1 <= len(v) <= 1024):
                return False
            req_count += 1
        elif k == "kind":
            if type(v) is not str or v != expected_kind or v not in span_kinds:
                return False
            req_count += 1
        else:
            if type(v) is not str or _V2_UINT64_STR_RE.fullmatch(v) is None:
                return False
    return req_count == 6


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

    golden_dir = CONTRACT_DIR / "golden"
    try:
        with os.scandir(golden_dir) as it:
            golden_entries = sorted(
                (e for e in it if e.name.endswith(".json")),
                key=lambda e: e.name,
            )
    except OSError:
        golden_entries = []
    if not golden_entries:
        errors.append("canonical telemetry contract has no golden fixtures")
        return

    validator: _FastDraft202012Validator | None = None
    fixtures: dict[str, dict] = {}
    manifest_sv = manifest.get("schema_version")
    fast_v2_span_kinds = (
        _schema_allows_v2_prefix_tail_fastpath(schema)
        if (manifest_sv == 2 and json.loads is _STDLIB_JSON_LOADS)
        else None
    )
    allow_v2_mid_attr_fastpath = (
        fast_v2_span_kinds is not None
        and _schema_allows_v2_middle_attr_fastpath(schema)
    )
    first_seen_v2_mids: dict[
        tuple[int, bytes, bytes, bytes], tuple[str, int, int]
    ] = {}
    validated_v2_mids: OrderedDict[
        tuple[int, bytes, bytes, bytes], tuple[bytes, bytes, str, bool]
    ] = OrderedDict()

    for entry in golden_entries:
        fname = entry.name
        is_post_loop = fname in _POST_LOOP_TELEMETRY_FIXTURES
        try:
            fixture_bytes = _read_raw_file_bytes(entry.path)
        except OSError as exc:
            errors.append(f"{(golden_dir / fname).relative_to(ROOT)}: unreadable: {exc}")
            continue
        fixture_digest = hashlib.sha256(fixture_bytes).hexdigest()
        pair_key = (val_digest, fixture_digest)
        already_passed = _fixture_digest_contains(pair_key)
        if already_passed and manifest_sv == 2 and not is_post_loop:
            continue

        t_idx = -1
        a_idx = -1
        fp_key: tuple[int, bytes, bytes, bytes] | None = None
        f_len = len(fixture_bytes)
        if fast_v2_span_kinds is not None and f_len >= 1024:
            t_idx = fixture_bytes.find(b'"ownership":', 0, 2048)
            if (
                t_idx > 1
                and fixture_bytes[t_idx - 1] in b" \t\r\n,"
                and f_len - t_idx >= 96
            ):
                cand_a = fixture_bytes.rfind(b'"attributes":', t_idx + 64)
                if (
                    cand_a > t_idx + 64
                    and fixture_bytes[cand_a - 1] in b" \t\r\n,"
                ):
                    a_idx = cand_a
                else:
                    a_idx = f_len
                span_len = a_idx - t_idx
                mid = t_idx + (span_len >> 1) - 16
                fp_key = (
                    span_len,
                    fixture_bytes[t_idx : t_idx + 32],
                    fixture_bytes[mid : mid + 32],
                    fixture_bytes[a_idx - 32 : a_idx],
                )
                if not is_post_loop and not already_passed:
                    matched_v2 = validated_v2_mids.get(fp_key)
                    if matched_v2 is not None:
                        validated_v2_mids.move_to_end(fp_key)
                        if fixture_bytes[t_idx:a_idx] != matched_v2[0]:
                            matched_v2 = None
                    elif fp_key in first_seen_v2_mids:
                        d_path, d_t_idx, d_a_idx = first_seen_v2_mids.pop(fp_key)
                        try:
                            d_bytes = _read_raw_file_bytes(d_path)
                        except OSError:
                            d_bytes = b""
                        if 0 < d_t_idx < d_a_idx <= len(d_bytes):
                            try:
                                d_hdr = _STDLIB_JSON_LOADS(
                                    d_bytes[:d_t_idx] + b'"":0}',
                                    object_pairs_hook=list,
                                )
                            except Exception:
                                d_hdr = None
                            d_kind = (
                                next(
                                    (
                                        v
                                        for p in d_hdr[:-1]
                                        if type(p) is tuple
                                        and len(p) == 2
                                        and p[0] == "kind"
                                        for v in (p[1],)
                                    ),
                                    None,
                                )
                                if type(d_hdr) is list and len(d_hdr) >= 7
                                else None
                            )
                            if (
                                type(d_kind) is str
                                and type(d_hdr) is list
                                and d_hdr[-1] == ("", 0)
                                and _is_valid_canonical_v2_header(
                                    d_hdr, d_kind, fast_v2_span_kinds
                                )
                            ):
                                promoted_v2: tuple[bytes, bytes, str, bool] | None = (
                                    None
                                )
                                if d_a_idx < len(d_bytes):
                                    try:
                                        d_mid_p = _STDLIB_JSON_LOADS(
                                            b"{"
                                            + d_bytes[d_t_idx:d_a_idx]
                                            + b'"":0}',
                                            object_pairs_hook=list,
                                        )
                                        d_attr_p = _STDLIB_JSON_LOADS(
                                            b"{" + d_bytes[d_a_idx:],
                                            object_pairs_hook=list,
                                        )
                                    except Exception:
                                        d_mid_p = None
                                        d_attr_p = None
                                    if (
                                        type(d_mid_p) is list
                                        and len(d_mid_p)
                                        == len(_CANONICAL_V2_MID_KEYS) + 1
                                        and d_mid_p[-1] == ("", 0)
                                        and {k for k, _ in d_mid_p[:-1]}
                                        == _CANONICAL_V2_MID_KEYS
                                        and type(d_attr_p) is list
                                        and len(d_attr_p) == 1
                                        and d_attr_p[0][0] == "attributes"
                                    ):
                                        promoted_v2 = (
                                            d_bytes[d_t_idx:d_a_idx],
                                            d_bytes[d_a_idx:],
                                            d_kind,
                                            True,
                                        )
                                else:
                                    try:
                                        d_tail_p = _STDLIB_JSON_LOADS(
                                            b"{" + d_bytes[d_t_idx:],
                                            object_pairs_hook=list,
                                        )
                                    except Exception:
                                        d_tail_p = None
                                    if (
                                        type(d_tail_p) is list
                                        and len(d_tail_p)
                                        == len(_CANONICAL_V2_TAIL_KEYS)
                                        and {k for k, _ in d_tail_p}
                                        == _CANONICAL_V2_TAIL_KEYS
                                    ):
                                        promoted_v2 = (
                                            d_bytes[d_t_idx:],
                                            b"",
                                            d_kind,
                                            False,
                                        )
                                if promoted_v2 is not None:
                                    validated_v2_mids[fp_key] = promoted_v2
                                    if (
                                        len(validated_v2_mids)
                                        > _MAX_VALIDATED_DONOR_TAILS
                                    ):
                                        validated_v2_mids.popitem(last=False)
                                    if fixture_bytes[t_idx:a_idx] == promoted_v2[0]:
                                        matched_v2 = promoted_v2

                    if matched_v2 is not None:
                        _, d_attr_tail, matched_kind, is_mid_split = matched_v2
                        attr_ok = False
                        if not is_mid_split:
                            attr_ok = a_idx == f_len
                        elif a_idx < f_len:
                            cand_attr_tail = fixture_bytes[a_idx:]
                            if cand_attr_tail == d_attr_tail:
                                attr_ok = True
                            elif (
                                allow_v2_mid_attr_fastpath
                                and cand_attr_tail.find(b'"attributes"', 13) == -1
                                and b"\\u" not in cand_attr_tail
                            ):
                                try:
                                    attr_root = _STDLIB_JSON_LOADS(
                                        b"{" + cand_attr_tail
                                    )
                                except Exception:
                                    attr_root = None
                                attr_ok = (
                                    type(attr_root) is dict
                                    and len(attr_root) == 1
                                    and "attributes" in attr_root
                                    and _is_valid_canonical_v2_attributes(
                                        attr_root["attributes"]
                                    )
                                )
                        if attr_ok:
                            try:
                                hdr_pairs = _STDLIB_JSON_LOADS(
                                    fixture_bytes[:t_idx] + b'"":0}',
                                    object_pairs_hook=list,
                                )
                            except Exception:
                                hdr_pairs = None
                            if (
                                type(hdr_pairs) is list
                                and len(hdr_pairs) >= 7
                                and hdr_pairs[-1] == ("", 0)
                                and _is_valid_canonical_v2_header(
                                    hdr_pairs,
                                    matched_kind,
                                    fast_v2_span_kinds,
                                )
                            ):
                                _fixture_digest_record(
                                    pair_key,
                                    _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
                                )
                                continue

        try:
            fixture = json.loads(fixture_bytes)
        except json.JSONDecodeError as exc:
            errors.append(f"{(golden_dir / fname).relative_to(ROOT)}: unreadable: {exc}")
            continue
        if is_post_loop:
            fixtures[fname] = fixture
        errs_before = len(errors)
        if not already_passed:
            if validator is None:
                validator = _get_fast_validator(schema, raw_digest=actual_digest)
            validation_errors = sorted(
                validator.iter_errors(fixture), key=lambda item: list(item.path)
            )
            for validation_error in validation_errors:
                location = (
                    ".".join(str(item) for item in validation_error.absolute_path)
                    or "$"
                )
                errors.append(
                    f"{(golden_dir / fname).relative_to(ROOT)}:{location}: {validation_error.message}"
                )
        if fixture.get("schema_version") != manifest_sv:
            errors.append(f"{(golden_dir / fname).relative_to(ROOT)}: wrong schema_version")
        semantic = fixture.get("semantic")
        if isinstance(semantic, dict) and semantic.get("kind") != fixture.get("kind"):
            errors.append(
                f"{(golden_dir / fname).relative_to(ROOT)}: semantic kind differs from envelope kind"
            )
        if len(errors) == errs_before and isinstance(fixture, dict) and fixture.get("schema_version") == 2:
            if not already_passed:
                _fixture_digest_record(
                    pair_key,
                    _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
                )
            if (
                fp_key is not None
                and fp_key not in validated_v2_mids
                and fp_key not in first_seen_v2_mids
            ):
                first_seen_v2_mids[fp_key] = (entry.path, t_idx, a_idx)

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
        ctx = _get_active_vfs_ctx()
        if ctx is not None:
            support_text = ctx.read_text(SUPPORT_MANIFEST)
            support = ctx.read_json(SUPPORT_MANIFEST)
        else:
            support_text = SUPPORT_MANIFEST.read_text(encoding="utf-8")
            support = json.loads(support_text)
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
    ctx = _get_active_vfs_ctx()
    if ctx is not None:
        return set(ctx.plugin_only_names)
    with os.scandir(PLUGIN_SKILLS_DIR) as it:
        return {
            entry.name
            for entry in it
            if not entry.is_symlink() and entry.is_dir(follow_symlinks=False)
        }


_POTENTIAL_OUTSIDE_LINK_BYTES_RE = re.compile(
    rb"\.\.|%|\\|\]:|(?<![A-Za-z])[A-Za-z]:/|[\x00- (<>\x80-\xff]/"
)
_UNICODE_TO_ASCII_CF_BYTES_RE = re.compile(
    rb"\xc4[\xb0\xb1]|\xc5\xbf|\xe2\x84\xaa"
)


def _raw_md_may_have_outside_link(
    raw: bytes,
    sym_basenames_bytes: tuple[bytes, ...],
    sym_has_non_ascii: bool = False,
) -> bool:
    if sym_basenames_bytes:
        if sym_has_non_ascii or (
            not raw.isascii()
            and _UNICODE_TO_ASCII_CF_BYTES_RE.search(raw) is not None
        ):
            return True
        raw_low = raw.lower()
        for bname in sym_basenames_bytes:
            if bname in raw_low:
                return True
    if b".." in raw or b"]:" in raw or b"\\" in raw or b"%" in raw:
        return True
    if b"/" not in raw:
        return False
    if (
        b"(/" in raw
        or b" /" in raw
        or b"</" in raw
        or b"\n/" in raw
        or b"\t/" in raw
        or b"\r/" in raw
        or b">/" in raw
    ):
        return True
    if b":/" in raw or b"<" in raw or not raw.isascii():
        return _POTENTIAL_OUTSIDE_LINK_BYTES_RE.search(raw) is not None
    return False


def _links_outside_from_dir(
    abs_skill_dir: str,
    skill_dir: Path | None,
    skill_root: Path | None,
    repo_root: Path | None,
    *,
    _lazy_roots: list[Path | None] | None = None,
    _nonsym_name: str | None = None,
) -> set[str]:
    md_files: list[tuple[str, str]] = []
    symlink_rel_paths: set[str] = set()
    symlink_entries: list[tuple[str, str]] = []
    symlink_top_segs_cf: set[str] = set()

    def _scan_dir(abs_dir: str, rel_prefix: str) -> None:
        subdirs: list[tuple[str, str]] = []
        try:
            with os.scandir(abs_dir) as it:
                for entry in it:
                    rel_posix = (
                        f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                    )
                    if entry.is_symlink():
                        symlink_rel_paths.add(rel_posix)
                        symlink_entries.append((rel_posix, entry.path))
                        symlink_top_segs_cf.add(
                            rel_posix.split("/", 1)[0].casefold()
                        )
                        if entry.name.endswith(".md") and _direntry_is_file_following(
                            entry
                        ):
                            md_files.append((rel_posix, entry.path))
                    elif entry.is_dir(follow_symlinks=False):
                        subdirs.append((entry.path, rel_posix))
                    elif entry.name.endswith(".md") and entry.is_file(
                        follow_symlinks=False
                    ):
                        md_files.append((rel_posix, entry.path))
        except OSError:
            return
        for sub_abs, sub_rel in subdirs:
            _scan_dir(sub_abs, sub_rel)

    _scan_dir(abs_skill_dir, "")
    if not md_files:
        return set()

    can_byte_prefilter = (
        extract_markdown_links is _DEFAULT_EXTRACT_MARKDOWN_LINKS
        and _strip_fenced_code_blocks is _DEFAULT_STRIP_FENCED_CODE_BLOCKS
        and "unquote" not in _DELETED_LAZY_ATTRS
    )
    symlink_rel_paths_cf: set[str] = (
        {sp.casefold() for sp in symlink_rel_paths}
        if symlink_rel_paths
        else set()
    )
    escaping_symlinks: list[str] = []
    if symlink_entries:
        if skill_root is None:
            if (
                _nonsym_name is not None
                and _lazy_roots is not None
                and _lazy_roots[1] is not None
            ):
                skill_root = _lazy_roots[1] / _nonsym_name
            else:
                skill_root = _safe_resolve(
                    skill_dir if skill_dir is not None else Path(abs_skill_dir)
                )
        for sp_rel, sp_abs in symlink_entries:
            try:
                sp_real = Path(os.path.realpath(sp_abs))
                is_esc = not sp_real.is_relative_to(skill_root)
            except OSError:
                is_esc = True
            if is_esc:
                escaping_symlinks.append(sp_rel)

    sym_has_non_ascii = any(not sp.isascii() for sp in escaping_symlinks)
    sym_basenames_bytes: tuple[bytes, ...] = (
        tuple(
            {
                posixpath.basename(sp).casefold().encode("utf-8", "surrogatepass")
                for sp in escaping_symlinks
            }
        )
        if escaping_symlinks
        else ()
    )
    resolved_memo: dict[tuple[str, str], Path] = {}
    outside: set[str] = set()
    for rel_posix, abs_path in md_files:
        raw = _read_raw_file_bytes(abs_path)
        if b"](" not in raw and b"]:" not in raw:
            continue
        if (
            can_byte_prefilter
            and rel_posix not in symlink_rel_paths
            and not _raw_md_may_have_outside_link(
                raw, sym_basenames_bytes, sym_has_non_ascii
            )
        ):
            continue
        text = raw.decode("utf-8")
        dkey = (
            _bytes_and_text_digest_key(raw, text)
            if len(text) <= _MAX_CACHED_MARKDOWN_CHARS
            else None
        )
        links = _extract_markdown_links_with_key(text, dkey)
        if not links:
            continue
        rel_dir = posixpath.dirname(rel_posix)
        abs_dir_str: str | None = None
        for target in links:
            clean = _clean_local_link_path(target)
            if clean is None:
                continue
            if (
                _lexical_intra_skill_norm(
                    rel_dir,
                    clean,
                    symlink_rel_paths,
                    symlink_rel_paths_cf,
                    symlink_top_segs_cf,
                )
                is not None
            ):
                continue
            if repo_root is None:
                if _lazy_roots is not None:
                    if _lazy_roots[0] is None:
                        _lazy_roots[0] = _safe_resolve(ROOT)
                        _lazy_roots[1] = _safe_resolve(SKILLS_DIR)
                    repo_root = _lazy_roots[0]
                else:
                    repo_root = _safe_resolve(ROOT)
            if skill_root is None:
                if (
                    _nonsym_name is not None
                    and _lazy_roots is not None
                    and _lazy_roots[1] is not None
                ):
                    skill_root = _lazy_roots[1] / _nonsym_name
                else:
                    skill_root = _safe_resolve(
                        skill_dir if skill_dir is not None else Path(abs_skill_dir)
                    )
            memo_key = (rel_dir, clean)
            resolved = resolved_memo.get(memo_key)
            if resolved is None:
                if abs_dir_str is None:
                    abs_dir_str = os.path.dirname(abs_path)
                resolved = _safe_resolve(Path(os.path.join(abs_dir_str, clean)))
                resolved_memo[memo_key] = resolved
            if not resolved.is_relative_to(skill_root):
                outside.add(os.path.relpath(resolved, repo_root))
    return outside


def links_outside(skill_dir: Path) -> set[str]:
    """Local Markdown links that leave the skill's own folder."""
    ctx = _get_active_vfs_ctx()
    skill_root: Path | None = None
    repo_root: Path | None = None
    if ctx is not None:
        repo_root = ctx.repo_root
        r_str: str | None = None
        if (
            skill_dir.parent == SKILLS_DIR
            and skill_dir.name in ctx._standalone_root_strs_by_name
        ):
            r_str = ctx._standalone_root_strs_by_name[skill_dir.name]
        elif (
            skill_dir.parent == PLUGIN_SKILLS_DIR
            and skill_dir.name in ctx._plugin_fast_by_name
        ):
            r_str = ctx._plugin_fast_by_name[skill_dir.name][1]
        else:
            skill_root = _safe_resolve(skill_dir)
            r_str = os.fspath(skill_root)
        cached_s = ctx.outside_md_links_by_root_str.get(r_str)
        if cached_s is not None:
            return set(cached_s)
        if skill_root is None:
            skill_root = Path(r_str)
        cached = ctx.outside_md_links_by_root.get(skill_root)
        if cached is not None:
            return set(cached)
    return _links_outside_from_dir(
        os.fspath(skill_dir), skill_dir, skill_root, repo_root
    )


_DEFAULT_LINKS_OUTSIDE = links_outside


def standalone_skills() -> list[str]:
    """Public skill folders, published as standalone ZIPs and listed in the skill menu."""
    ctx = _get_active_vfs_ctx()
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
            if is_dir and os.path.isfile(f"{entry.path}/SKILL.md"):
                names.append(entry.name)
    names.sort()
    return names


_DEFAULT_STANDALONE_SKILLS = standalone_skills


def validate_standalone_boundaries(errors: list[str]) -> None:
    ctx = _get_active_vfs_ctx()
    if ctx is not None:
        root_strs = ctx._standalone_root_strs_by_name
        out_str_map = ctx.outside_md_links_by_root_str
        out_path_map = ctx.outside_md_links_by_root
        for name in ctx.get_standalone_skills():
            r_str = root_strs.get(name)
            cached = out_str_map.get(r_str) if r_str is not None else None
            if cached is None and out_path_map and r_str is not None:
                cached = out_path_map.get(Path(r_str))
            outside = (
                cached if cached is not None else links_outside(SKILLS_DIR / name)
            )
            if outside:
                errors.append(
                    f"skills/{name}: a standalone ZIP would omit {sorted(outside)}; bundle what it needs"
                )
        return
    if (
        links_outside is _DEFAULT_LINKS_OUTSIDE
        and standalone_skills is _DEFAULT_STANDALONE_SKILLS
    ):
        lazy_roots: list[Path | None] = [None, None]
        skill_items: list[tuple[str, str, bool]] = []
        with os.scandir(SKILLS_DIR) as it:
            for entry in it:
                is_sym = entry.is_symlink()
                is_dir = (
                    _direntry_is_dir_following(entry)
                    if is_sym
                    else entry.is_dir(follow_symlinks=False)
                )
                if is_dir and os.path.isfile(f"{entry.path}/SKILL.md"):
                    skill_items.append((entry.name, entry.path, is_sym))
        skill_items.sort(key=lambda item: item[0])
        for name, entry_path, is_sym in skill_items:
            outside = _links_outside_from_dir(
                entry_path,
                None,
                None,
                None,
                _lazy_roots=lazy_roots,
                _nonsym_name=None if is_sym else name,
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
    ctx = _get_active_vfs_ctx()
    if ctx is not None:
        public = set(ctx.get_standalone_skills())
        linked = ctx.plugin_symlink_names
        diff_pl = public ^ linked
        if diff_pl:
            for name in sorted(diff_pl):
                errors.append(f"plugins/neatlogs/skills/{name}: link exactly the skills in skills/")
        sym_target_strs = ctx._plugin_symlink_target_strs
        s_root_strs = ctx._standalone_root_strs_by_name
        bad_links = [
            name
            for name in (linked & public)
            if sym_target_strs[name] != s_root_strs[name]
        ]
        if bad_links:
            for name in sorted(bad_links):
                errors.append(f"plugins/neatlogs/skills/{name}: must link to skills/{name}")
        leaked = public & ctx.plugin_only_names
        if leaked:
            for name in sorted(leaked):
                errors.append(f"skills/{name}: a preview skill in skills/ would reach every public install")
        return

    skills_dir_str = os.fspath(SKILLS_DIR)
    public: set[str] = set()
    non_sym_public: set[str] = set()
    with os.scandir(skills_dir_str) as it:
        for entry in it:
            is_sym = entry.is_symlink()
            is_dir = (
                _direntry_is_dir_following(entry)
                if is_sym
                else entry.is_dir(follow_symlinks=False)
            )
            if is_dir and os.path.isfile(os.path.join(entry.path, "SKILL.md")):
                public.add(entry.name)
                if not is_sym:
                    non_sym_public.add(entry.name)

    plugin_dir_str = os.fspath(PLUGIN_SKILLS_DIR)
    linked: set[str] = set()
    plugin_only: set[str] = set()
    with os.scandir(plugin_dir_str) as it:
        for entry in it:
            if entry.is_symlink():
                linked.add(entry.name)
            elif entry.is_dir(follow_symlinks=False):
                plugin_only.add(entry.name)

    for name in sorted(public ^ linked):
        errors.append(f"plugins/neatlogs/skills/{name}: link exactly the skills in skills/")

    both = sorted(linked & public)
    if both:
        skills_real_str = os.fspath(_safe_resolve(SKILLS_DIR))
        plugin_real_str = os.fspath(_safe_resolve(PLUGIN_SKILLS_DIR))
        for name in both:
            expected_real = (
                os.path.join(skills_real_str, name)
                if name in non_sym_public
                else os.fspath(_safe_resolve(SKILLS_DIR / name))
            )
            link_path = os.path.join(plugin_dir_str, name)
            matched = False
            if name in non_sym_public:
                try:
                    raw_link = os.readlink(link_path)
                except OSError:
                    raw_link = ""
                if raw_link:
                    if not os.path.isabs(raw_link):
                        if (
                            _has_only_leading_parent_refs(raw_link)
                            and os.path.normpath(os.path.join(plugin_real_str, raw_link))
                            == expected_real
                        ):
                            matched = True
                    elif (
                        ".." not in raw_link
                        and os.path.normpath(raw_link) == expected_real
                    ):
                        matched = True
            if not matched and os.fspath(_safe_resolve(PLUGIN_SKILLS_DIR / name)) != expected_real:
                errors.append(f"plugins/neatlogs/skills/{name}: must link to skills/{name}")

    for name in sorted(public & plugin_only):
        errors.append(f"skills/{name}: a preview skill in skills/ would reach every public install")


_MAX_VERSION_GROUP_SUMMARY_CACHE = 256
_VERSION_GROUP_FILE_SUMMARY_CACHE: OrderedDict[
    tuple[int, bytes, tuple[str, ...]], tuple[bool, frozenset[str]]
] = OrderedDict()
_VERSION_GROUP_LSTAT_CACHE: OrderedDict[
    tuple[str, tuple[str, ...]],
    tuple[tuple[int, int, int, int, int, int], tuple[bool, frozenset[str]]],
] = OrderedDict()


def _summarize_version_values(values: list[object]) -> tuple[bool, frozenset[str]]:
    if not values:
        return (False, frozenset())
    try:
        raw_unique = set(values)
    except TypeError:
        return (True, frozenset(str(v) for v in values))
    return (
        True,
        frozenset(v if type(v) is str else str(v) for v in raw_unique),
    )


def validate_version_groups(errors: list[str]) -> None:
    ctx = _get_active_vfs_ctx()
    if group_versions is not _DEFAULT_GROUP_VERSIONS:
        for group in VERSION_GROUPS:
            try:
                found = group_versions(ROOT, group)
            except (OSError, json.JSONDecodeError, AttributeError) as exc:
                errors.append(f"version group {group!r} is unreadable: {exc}")
                continue
            has_any, versions = _summarize_version_values([v for _, v in found])
            if (
                not has_any
                or len(versions) != 1
                or not SEMVER.fullmatch(next(iter(versions)))
            ):
                sorted_found = sorted(
                    found,
                    key=lambda item: (
                        item[0],
                        "" if item[1] is None else str(item[1]),
                    ),
                )
                errors.append(
                    f"version group {group!r} must share one x.y.z version: {sorted_found}"
                )
        return

    can_cross_cache = json.loads is _STDLIB_JSON_LOADS
    can_lstat_cache = (
        can_cross_cache
        and ctx is None
        and os.open is _ORIG_OS_OPEN
        and os.read is _ORIG_OS_READ
        and os.lstat is _ORIG_OS_LSTAT
    )
    vg_start_ns = time.time_ns() if can_lstat_cache else 0
    root_fspath = os.fspath(ROOT) if can_lstat_cache else ""
    lstat_by_rel: dict[str, tuple[str, tuple[int, int, int, int, int, int], bool]] = {}
    raw_sha16_by_rel: dict[str, tuple[bytes, bytes]] = {}
    parsed_by_rel: dict[str, object] = {}
    local_summary_memo: dict[
        tuple[str, tuple[str, ...]], tuple[bool, frozenset[str]]
    ] = {}

    def _get_parsed_rel(relative: str) -> object:
        if relative in parsed_by_rel:
            return parsed_by_rel[relative]
        p = ROOT / relative
        if ctx is not None and p in ctx.json_by_path:
            obj = ctx.json_by_path[p]
            parsed_by_rel[relative] = obj
            return obj
        if relative in raw_sha16_by_rel:
            raw_b = raw_sha16_by_rel[relative][0]
        elif ctx is not None:
            raw_b = ctx.read_bytes(p)
        elif os.open is _ORIG_OS_OPEN and os.read is _ORIG_OS_READ:
            raw_b = _read_raw_file_bytes(os.fspath(p))
        else:
            raw_b = p.read_bytes()
        obj = json.loads(raw_b.decode("utf-8"))
        parsed_by_rel[relative] = obj
        if ctx is not None:
            ctx.json_by_path[p] = obj
        return obj

    for group in VERSION_GROUPS:
        group_items = VERSION_GROUPS[group]
        group_has_any = False
        group_versions_acc: set[str] = set()
        try:
            for relative, keys in group_items.items():
                m_key = (relative, keys)
                summary = local_summary_memo.get(m_key)
                if summary is None:
                    lstat_cache_key: tuple[str, tuple[str, ...]] | None = None
                    lstat_6tup: tuple[int, int, int, int, int, int] | None = None
                    lstat_sealable = False
                    if can_lstat_cache:
                        ls_info = lstat_by_rel.get(relative)
                        if ls_info is None:
                            abs_p = os.path.join(root_fspath, relative)
                            st_v = _ORIG_OS_LSTAT(abs_p)
                            c_ns = st_v.st_ctime_ns
                            m_ns = st_v.st_mtime_ns
                            s_tup = (
                                st_v.st_dev,
                                st_v.st_ino,
                                st_v.st_mode,
                                st_v.st_size,
                                m_ns,
                                c_ns,
                            )
                            s_ok = (
                                not stat.S_ISLNK(st_v.st_mode)
                                and (c_ns % 1_000_000_000) != 0
                                and vg_start_ns - c_ns >= 1_000_000_000
                                and vg_start_ns - m_ns >= 1_000_000_000
                            )
                            ls_info = (abs_p, s_tup, s_ok)
                            lstat_by_rel[relative] = ls_info
                        lstat_cache_key = (ls_info[0], keys)
                        lstat_6tup = ls_info[1]
                        lstat_sealable = ls_info[2]
                        with _VFS_CACHE_LOCK:
                            cached_ls = _VERSION_GROUP_LSTAT_CACHE.get(
                                lstat_cache_key
                            )
                            if cached_ls is not None and cached_ls[0] == lstat_6tup:
                                _VERSION_GROUP_LSTAT_CACHE.move_to_end(
                                    lstat_cache_key
                                )
                                summary = cached_ls[1]

                    cache_lookup_key: tuple[int, bytes, tuple[str, ...]] | None = None
                    if summary is None and can_cross_cache:
                        rs = raw_sha16_by_rel.get(relative)
                        if rs is None:
                            p = ROOT / relative
                            if ctx is not None:
                                raw_b = ctx.read_bytes(p)
                            elif os.open is _ORIG_OS_OPEN and os.read is _ORIG_OS_READ:
                                raw_b = _read_raw_file_bytes(
                                    os.fspath(p),
                                    lstat_6tup[3] if lstat_6tup is not None else -1,
                                )
                            else:
                                raw_b = p.read_bytes()
                            s16 = hashlib.sha256(raw_b).digest()[:16]
                            rs = (raw_b, s16)
                            raw_sha16_by_rel[relative] = rs
                        cache_lookup_key = (len(rs[0]), rs[1], keys)
                        with _VFS_CACHE_LOCK:
                            cached_sum = _VERSION_GROUP_FILE_SUMMARY_CACHE.get(
                                cache_lookup_key
                            )
                            if cached_sum is not None:
                                _VERSION_GROUP_FILE_SUMMARY_CACHE.move_to_end(
                                    cache_lookup_key
                                )
                                summary = cached_sum
                                if (
                                    lstat_sealable
                                    and lstat_cache_key is not None
                                    and lstat_6tup is not None
                                ):
                                    _VERSION_GROUP_LSTAT_CACHE[lstat_cache_key] = (
                                        lstat_6tup,
                                        summary,
                                    )
                                    if (
                                        len(_VERSION_GROUP_LSTAT_CACHE)
                                        > _MAX_VERSION_GROUP_SUMMARY_CACHE
                                    ):
                                        _VERSION_GROUP_LSTAT_CACHE.popitem(
                                            last=False
                                        )
                    if summary is None:
                        data = _get_parsed_rel(relative)
                        summary = _summarize_version_values(
                            _extract_version_values(data, keys)
                        )
                        if cache_lookup_key is not None:
                            with _VFS_CACHE_LOCK:
                                _VERSION_GROUP_FILE_SUMMARY_CACHE[
                                    cache_lookup_key
                                ] = summary
                                if (
                                    len(_VERSION_GROUP_FILE_SUMMARY_CACHE)
                                    > _MAX_VERSION_GROUP_SUMMARY_CACHE
                                ):
                                    _VERSION_GROUP_FILE_SUMMARY_CACHE.popitem(
                                        last=False
                                    )
                                if (
                                    lstat_sealable
                                    and lstat_cache_key is not None
                                    and lstat_6tup is not None
                                ):
                                    _VERSION_GROUP_LSTAT_CACHE[lstat_cache_key] = (
                                        lstat_6tup,
                                        summary,
                                    )
                                    if (
                                        len(_VERSION_GROUP_LSTAT_CACHE)
                                        > _MAX_VERSION_GROUP_SUMMARY_CACHE
                                    ):
                                        _VERSION_GROUP_LSTAT_CACHE.popitem(
                                            last=False
                                        )
                    local_summary_memo[m_key] = summary
                has_v, ver_set = summary
                if has_v:
                    group_has_any = True
                    group_versions_acc.update(ver_set)
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            errors.append(f"version group {group!r} is unreadable: {exc}")
            continue

        if (
            not group_has_any
            or len(group_versions_acc) != 1
            or not SEMVER.fullmatch(next(iter(group_versions_acc)))
        ):
            try:
                found_full: list[tuple[str, object]] = []
                for relative, keys in group_items.items():
                    data = _get_parsed_rel(relative)
                    for value in _extract_version_values(data, keys):
                        found_full.append((relative, value))
            except (OSError, json.JSONDecodeError, AttributeError) as exc:
                errors.append(f"version group {group!r} is unreadable: {exc}")
                continue
            sorted_found = sorted(
                found_full,
                key=lambda item: (item[0], "" if item[1] is None else str(item[1])),
            )
            errors.append(
                f"version group {group!r} must share one x.y.z version: {sorted_found}"
            )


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
    if sys.argv[1:] in (["-h"], ["--help"]):
        print("usage: validate-skills.py [--list-standalone]")
        return 0
    if sys.argv[1:] == ["--list-standalone"]:
        standalone = standalone_skills()
        if standalone:
            print("\n".join(standalone))
        return 0
    errors: list[str] = []
    names: list[str] = []
    ctx = _ValidationPassContext()
    _set_active_vfs_ctx(ctx)
    try:
        if validate_skill is _DEFAULT_VALIDATE_SKILL:
            for (
                ename,
                s_dir_str,
                s_root_str,
                is_po,
                _in_b,
                _rel_r,
                s_rel_pref,
            ) in ctx._plugin_fast_entries:
                name = _validate_ctx_plugin_skill_fast(
                    ctx,
                    ename,
                    s_dir_str,
                    s_root_str,
                    is_po,
                    s_rel_pref,
                    errors,
                )
                if name:
                    names.append(name)
        else:
            for skill_dir in ctx.plugin_iter_dirs:
                name = validate_skill(skill_dir, errors)
                if name:
                    names.append(name)

        skill_names_set = set(names)
        if len(skill_names_set) != len(names):
            duplicates = sorted(
                name
                for name, count in collections.Counter(names).items()
                if count > 1
            )
            for name in duplicates:
                errors.append(f"duplicate skill frontmatter name: {name}")

        validate_shared_references(errors)
        validate_plugin_metadata(skill_names_set, errors)
        validate_version_groups(errors)
        validate_standalone_boundaries(errors)
        validate_preview_plugin(skill_names_set, errors)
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
        _set_active_vfs_ctx(None)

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
_LIVE_PROXIES: object = ()


_CLI_INDEX_DERIVED_ATTRS: frozenset[str] = frozenset(
    {
        "SHIPPED_CLI_040_PREFIXES",
        "_NON_LEAF_CLI_PREFIXES",
        "_MAX_GROUP_DEPTH",
        "_CLI_GROUP_SLASH_SHORTHAND_RE",
    }
)
_DOCTOR_DERIVED_ATTRS: frozenset[str] = frozenset(
    {
        "_STALE_DOCTOR_PHRASES_LOWER",
        "_STALE_DOCTOR_PHRASES_SYNCED_TUPLE",
        "_INTERNAL_DOCTOR_TERMS_LOWER",
        "_STALE_DOCTOR_PHRASES_LOWER_BYTES",
        "_INTERNAL_DOCTOR_TERMS_LOWER_BYTES",
    }
)


def _sync_derived_policy_tables_and_caches(name: str) -> None:
    if (
        name in _PROXY_OWN_DUNDERS
        or name in _CLI_INDEX_DERIVED_ATTRS
        or name in _DOCTOR_DERIVED_ATTRS
        or name == "_ACTIVE_VFS_CTX"
    ):
        return
    if name == "SHIPPED_CLI_040_COMMANDS":
        groups, prefixes, non_leaf, max_depth = _build_cli_040_indices(
            frozenset(SHIPPED_CLI_040_COMMANDS)
        )
        group_sh_re = _compile_cli_group_slash_shorthand_re(groups)
        for d_name, d_val in (
            ("SHIPPED_CLI_040_GROUPS", groups),
            ("SHIPPED_CLI_040_PREFIXES", prefixes),
            ("_NON_LEAF_CLI_PREFIXES", non_leaf),
            ("_MAX_GROUP_DEPTH", max_depth),
            ("_CLI_GROUP_SLASH_SHORTHAND_RE", group_sh_re),
        ):
            object.__setattr__(_CORE_MODULE, d_name, d_val)
            for proxy in list(_LIVE_PROXIES):
                proxy.__dict__[d_name] = d_val
    elif name == "SHIPPED_CLI_040_GROUPS":
        group_sh_re = _compile_cli_group_slash_shorthand_re(
            frozenset(SHIPPED_CLI_040_GROUPS)
        )
        object.__setattr__(
            _CORE_MODULE, "_CLI_GROUP_SLASH_SHORTHAND_RE", group_sh_re
        )
        for proxy in list(_LIVE_PROXIES):
            proxy.__dict__["_CLI_GROUP_SLASH_SHORTHAND_RE"] = group_sh_re
    elif name == "STALE_DOCTOR_PHRASES":
        synced_tup = tuple(STALE_DOCTOR_PHRASES)
        stale_low = tuple((p, p.lower()) for p in synced_tup)
        stale_bytes: tuple[tuple[str, bytes], ...] = (
            tuple((p, pl.encode("ascii")) for p, pl in stale_low)
            if all(pl.isascii() for _, pl in stale_low)
            else ()
        )
        for d_name, d_val in (
            ("_STALE_DOCTOR_PHRASES_SYNCED_TUPLE", synced_tup),
            ("_STALE_DOCTOR_PHRASES_LOWER", stale_low),
            ("_STALE_DOCTOR_PHRASES_LOWER_BYTES", stale_bytes),
        ):
            object.__setattr__(_CORE_MODULE, d_name, d_val)
            for proxy in list(_LIVE_PROXIES):
                proxy.__dict__[d_name] = d_val
    elif name == "INTERNAL_DOCTOR_TERMS":
        terms_low = tuple((t, t.lower()) for t in INTERNAL_DOCTOR_TERMS)
        terms_bytes: tuple[tuple[str, bytes], ...] = (
            tuple((t, tl.encode("ascii")) for t, tl in terms_low)
            if all(tl.isascii() for _, tl in terms_low)
            else ()
        )
        for d_name, d_val in (
            ("_INTERNAL_DOCTOR_TERMS_LOWER", terms_low),
            ("_INTERNAL_DOCTOR_TERMS_LOWER_BYTES", terms_bytes),
        ):
            object.__setattr__(_CORE_MODULE, d_name, d_val)
            for proxy in list(_LIVE_PROXIES):
                proxy.__dict__[d_name] = d_val
    elif name == "_MAX_PASSED_SCHEMA_FIXTURE_DIGESTS":
        with _LRU_HELPER_LOCK:
            cap = _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS
            if cap <= 0:
                _PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            else:
                while len(_PASSED_SCHEMA_FIXTURE_DIGESTS) > cap:
                    _PASSED_SCHEMA_FIXTURE_DIGESTS.popitem(last=True)

    with _LRU_HELPER_LOCK:
        _PASSED_SCHEMA_DIGESTS.clear()
        _PASSED_SCHEMA_JSON.clear()
        _COMPILED_SCHEMA_CLOSURES.clear()
        _RAW_TO_VALIDATION_SCHEMA_DIGESTS.clear()
        if name != "_MAX_PASSED_SCHEMA_FIXTURE_DIGESTS":
            _PASSED_SCHEMA_FIXTURE_DIGESTS.clear()

    with _VFS_CACHE_LOCK:
        _VFS_SKILL_TREE_CACHE.clear()
        _VFS_FILE_SCAN_CACHE.clear()
        _MANIFEST_PARSE_CACHE.clear()
        _VFS_STAT_CACHE.clear()
        _VERSION_GROUP_FILE_SUMMARY_CACHE.clear()
        _VERSION_GROUP_LSTAT_CACHE.clear()
    with _CLI_MEMO_LOCK:
        _CLI_LINE_MEMO.clear()
        _CLI_BODY_MEMO.clear()
        _CLI_SPAN_MEMO.clear()
    _markdown_links.cache_clear()
    _find_disallowed_cli_040_commands_cached.cache_clear()
    _find_stale_doctor_phrases_cached.cache_clear()
    _find_forbidden_sdk_identifiers_cached.cache_clear()
    _public_doctor_boundary_errors_cached.cache_clear()
    _doctor_guidance_errors_cached.cache_clear()


class _CoreSyncModule(types.ModuleType):
    """Synchronizes direct attribute mutations on _validate_skills_core to all live proxies."""

    def __setattr__(self, name: str, value: object) -> None:
        _DELETED_LAZY_ATTRS.discard(name)
        super().__setattr__(name, value)
        if name not in _PROXY_OWN_DUNDERS:
            for proxy in list(_LIVE_PROXIES):
                proxy.__dict__[name] = value
        _sync_derived_policy_tables_and_caches(name)

    def __delattr__(self, name: str) -> None:
        in_dict = name in self.__dict__
        is_live_lazy = name in _LAZY_MODULE_ATTRS and name not in _DELETED_LAZY_ATTRS
        if not in_dict and not is_live_lazy:
            super().__delattr__(name)
            return
        if in_dict:
            super().__delattr__(name)
        if name in _LAZY_MODULE_ATTRS:
            _DELETED_LAZY_ATTRS.add(name)
        if name not in _PROXY_OWN_DUNDERS:
            for proxy in list(_LIVE_PROXIES):
                proxy.__dict__.pop(name, None)
        _sync_derived_policy_tables_and_caches(name)

    def __dir__(self) -> list[str]:
        return sorted(
            (set(super().__dir__()) | _LAZY_MODULE_ATTRS) - _DELETED_LAZY_ATTRS
        )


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
        if name in _CORE_MODULE.__dict__ or (
            name in _LAZY_MODULE_ATTRS and name not in _DELETED_LAZY_ATTRS
        ):
            delattr(_CORE_MODULE, name)
        elif name in self.__dict__:
            del self.__dict__[name]
        else:
            raise AttributeError(name)
        self.__dict__.pop(name, None)
        for proxy in list(_LIVE_PROXIES):
            proxy.__dict__.pop(name, None)

    def __dir__(self) -> list[str]:
        return sorted(
            (set(super().__dir__()) | set(dir(_CORE_MODULE))) - _DELETED_LAZY_ATTRS
        )


def _install_module_proxy(ns: dict[str, object], module_name: str) -> None:
    """Bind a dynamically loaded scripts/validate-skills.py module directly to _CORE_MODULE."""
    global _LIVE_PROXIES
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
            import gc

            for ref in gc.get_referrers(ns):
                if isinstance(ref, types.ModuleType) and ref.__dict__ is ns:
                    target_mod = ref
                    break

    if target_mod is not None:
        if type(_LIVE_PROXIES) is tuple:
            import weakref

            _LIVE_PROXIES = weakref.WeakSet()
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
