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
import _thread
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


class _LazyRegex:
    """Defer compiling rarely-triggered internal regexes until first match/search."""

    __slots__ = ("pattern", "flags", "_rx")

    def __init__(self, pattern, flags: int = 0) -> None:
        self.pattern = pattern
        self.flags = flags
        self._rx = None

    def _get(self):
        rx = self._rx
        if rx is None:
            rx = re.compile(self.pattern, self.flags)
            self._rx = rx
        return rx

    def search(self, *args, **kwargs):
        return self._get().search(*args, **kwargs)

    def match(self, *args, **kwargs):
        return self._get().match(*args, **kwargs)

    def fullmatch(self, *args, **kwargs):
        return self._get().fullmatch(*args, **kwargs)

    def findall(self, *args, **kwargs):
        return self._get().findall(*args, **kwargs)

    def finditer(self, *args, **kwargs):
        return self._get().finditer(*args, **kwargs)

    def split(self, *args, **kwargs):
        return self._get().split(*args, **kwargs)

    def sub(self, *args, **kwargs):
        return self._get().sub(*args, **kwargs)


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


_CLEAN_SIMPLE_LINK_DEST_RE = _LazyRegex(r"[^\x00- \x7f<>()\\]+\)")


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
    if has_bt_any and (
        "``" in out or "`" in _SIMPLE_INLINE_BT_NO_BRACKET_RE.sub("", out)
    ):
        return None
    check_para_break = False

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


_SIMPLE_INLINE_BT_NO_BRACKET_RE = re.compile(r"`[^`\[\]\r\n]+`")
_FAST_LINK_NO_BT_RE = re.compile(
    r"\[[^\[\]\r\n`\\]*+\]\(([^\x00- \x7f<>()\\`]++)\)"
)
_FAST_LINK_BT_LBL_RE = _LazyRegex(
    r"\[(?:[^\[\]\r\n`\\]*+|`[^`\[\]\r\n\\]++`)\]\(([^\x00- \x7f<>()\\`]++)\)"
)


def _try_fast_anchor_conserving_inline_links(
    out: str,
) -> tuple[str, ...] | None:
    """Anchor-count-conserving (`len(found) == out.count('](')`) C `REPEAT_ONE` inline link fastpath."""
    tot = out.count("](")
    if tot == 0:
        return ()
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
    has_bt = "`" in out
    if has_bt:
        if "``" in out or "`" in _SIMPLE_INLINE_BT_NO_BRACKET_RE.sub("", out):
            return None
    found = _FAST_LINK_NO_BT_RE.findall(out)
    if len(found) == tot:
        return tuple(found)
    if has_bt and "[`" in out:
        found_bt = _FAST_LINK_BT_LBL_RE.findall(out)
        if len(found_bt) == tot:
            return tuple(found_bt)
    return None


def _scan_inline_markdown_links(
    text: str,
    *,
    _fences_stripped: bool = False,
    _block_breaks_marked: bool = False,
) -> tuple[str, ...]:
    if not _has_inline_link_marker(text):
        return ()
    if not _fences_stripped:
        has_fences = "```" in text or "~~~" in text
        has_indent = "\t" in text or "    " in text
        has_html_blk = (
            "<" in text and _HTML_BLOCK_LINE_RE.search(text) is not None
        )
        if has_fences:
            if len(text) >= 1024 and not has_html_blk:
                fast_parts = _try_fast_lf_fence_parts(text)
                if fast_parts is not None:
                    return _extract_links_from_fast_fence_parts(
                        fast_parts, include_ref_links=False
                    )
            text = _strip_fenced_code_blocks_linewise(
                text, _mark_block_breaks=True
            )
            _block_breaks_marked = True
        elif has_html_blk or (
            has_indent
            and (
                "\t" in text
                or _has_exotic_linebreaks(text)
                or not _prose_has_no_cm44_indented_code(text)
            )
        ):
            text = _strip_fenced_code_blocks_linewise(
                text, _mark_block_breaks=True
            )
            _block_breaks_marked = True
    last_anchor = text.rfind("](")
    if last_anchor == -1:
        return ()
    fast_ac = _try_fast_anchor_conserving_inline_links(text)
    if fast_ac is not None:
        return fast_ac
    if last_anchor > 131_072:
        fast_res = _try_fast_split_inline_links(text)
        if fast_res is not None:
            return fast_res
    if not _block_breaks_marked and (
        "\n" in text or "\r" in text or _has_exotic_linebreaks(text)
    ):
        text = _strip_fenced_code_blocks_linewise(
            text, _mark_block_breaks=True
        )
        last_anchor = text.rfind("](")
        if last_anchor == -1:
            return ()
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
_SINGLE_LINE_REF_LINK_RE = _LazyRegex(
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

VERSION_GROUPS: dict[str, dict[str, tuple[str, ...]]] = {
    "skills": {
        ".claude-plugin/plugin.json": ("version",),
        ".claude-plugin/marketplace.json": ("plugins", "*", "version"),
        "contracts/launch-support-manifest.json": ("skills_version",),
    },
    "neatlogs-plugin-preview": {
        "plugins/neatlogs/.claude-plugin/plugin.json": ("version",),
        "plugins/neatlogs/plugin.json": ("version",),
        "preview/.claude-plugin/marketplace.json": ("plugins", "*", "version"),
    },
}


def _extract_version_values(data: object, keys: tuple[str, ...]) -> list[object]:
    n = len(keys)
    if n == 0:
        return [data]
    if n == 1:
        k0 = keys[0]
        if k0 == "*":
            return list(data) if isinstance(data, list) else []
        return [data.get(k0) if isinstance(data, dict) else None]
    if n == 3 and keys[1] == "*" and keys[0] != "*" and keys[2] != "*":
        seq = data.get(keys[0]) if isinstance(data, dict) else None
        if not isinstance(seq, list):
            return []
        k2 = keys[2]
        return [item.get(k2) if isinstance(item, dict) else None for item in seq]
    frontier: list[object] = [data]
    for key in keys:
        if key == "*":
            next_frontier: list[object] = []
            for cur in frontier:
                if isinstance(cur, list):
                    next_frontier.extend(cur)
            if not next_frontier:
                return []
            frontier = next_frontier
        else:
            frontier = [
                cur.get(key) if isinstance(cur, dict) else None
                for cur in frontier
            ]
    return frontier


def group_versions(
    root: Path,
    group: str,
    payloads: dict[str, dict] | None = None,
) -> list[tuple[str, object]]:
    found: list[tuple[str, object]] = []
    root_str = os.fspath(root)
    for relative, keys in VERSION_GROUPS[group].items():
        data = json.loads(_read_raw_file_bytes(os.path.join(root_str, relative)))
        if payloads is not None:
            payloads[relative] = data
        for value in _extract_version_values(data, keys):
            found.append((relative, value))
    return found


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


_LOWER_ALNUM_DASH_CHARS: frozenset[str] = frozenset(
    "abcdefghijklmnopqrstuvwxyz0123456789-"
)


def _are_cli_groups_pure_words(groups: frozenset[str]) -> bool:
    return all(
        bool(g) and all(c in _LOWER_ALNUM_DASH_CHARS for c in g)
        for g in groups
    )


def _build_char_trie_pattern(words: list[str] | tuple[str, ...]) -> str:
    trie: dict[str, dict] = {}
    for w in words:
        node = trie
        for ch in w:
            node = node.setdefault(ch, {})
        node[""] = {}

    def _render(node: dict[str, dict]) -> str:
        has_end = "" in node
        keys = sorted(k for k in node if k != "")
        if not keys:
            return ""
        if len(keys) == 1 and not has_end:
            k = keys[0]
            return re.escape(k) + _render(node[k])
        alts: list[str] = []
        singles: list[str] = []
        for k in keys:
            sub = _render(node[k])
            if sub == "":
                singles.append(re.escape(k))
            else:
                alts.append(re.escape(k) + sub)
        if singles:
            alts.append(
                singles[0] if len(singles) == 1 else "[" + "".join(singles) + "]"
            )
        body = alts[0] if len(alts) == 1 else "(?:" + "|".join(alts) + ")"
        return f"(?:{body})?" if has_end else body

    return _render(trie)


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


def _compile_raw_bt_shorthand_cand_re(
    groups: frozenset[str],
) -> re.Pattern[str] | None:
    if not groups:
        return None
    sorted_groups = sorted(g for g in groups if g)
    if not sorted_groups:
        return None
    trie_pat = _build_char_trie_pattern(sorted_groups)
    return re.compile(
        rf"`[^`\n]*?(?<![a-z])(?:{trie_pat})(?![a-z0-9-]|/[a-z][a-z0-9-])"
        rf"[^a-z`\n]+(?:[a-z][a-z0-9-]*(?![a-z0-9-]|/[a-z][a-z0-9-])[^a-z`\n]+)?"
        rf"[a-z][a-z0-9-]*/[a-z][a-z0-9-]+(?=[^`\n]*`)"
    )


(
    SHIPPED_CLI_040_GROUPS,
    SHIPPED_CLI_040_PREFIXES,
    _NON_LEAF_CLI_PREFIXES,
    _MAX_GROUP_DEPTH,
) = _build_cli_040_indices(SHIPPED_CLI_040_COMMANDS)
_CLI_GROUPS_ARE_PURE_WORDS: bool = _are_cli_groups_pure_words(
    SHIPPED_CLI_040_GROUPS
)
_CLI_GROUP_SLASH_SHORTHAND_RE: object = None
_RAW_BT_SHORTHAND_CAND_RE: object = None
_CLI_VALID_SHELL_LINE_SIEVE_RE: object = None


def _get_cli_group_slash_shorthand_re() -> re.Pattern[str] | None:
    global _CLI_GROUP_SLASH_SHORTHAND_RE
    rx = _CLI_GROUP_SLASH_SHORTHAND_RE
    if rx is None:
        if not SHIPPED_CLI_040_GROUPS:
            return None
        rx = _compile_cli_group_slash_shorthand_re(
            frozenset(SHIPPED_CLI_040_GROUPS)
        )
        object.__setattr__(_CORE_MODULE, "_CLI_GROUP_SLASH_SHORTHAND_RE", rx)
        for proxy in list(_LIVE_PROXIES):
            proxy.__dict__["_CLI_GROUP_SLASH_SHORTHAND_RE"] = rx
    return rx  # type: ignore[return-value]


def _get_raw_bt_shorthand_cand_re() -> re.Pattern[str] | None:
    global _RAW_BT_SHORTHAND_CAND_RE
    rx = _RAW_BT_SHORTHAND_CAND_RE
    if rx is None:
        if not SHIPPED_CLI_040_GROUPS:
            return None
        rx = _compile_raw_bt_shorthand_cand_re(
            frozenset(SHIPPED_CLI_040_GROUPS)
        )
        object.__setattr__(_CORE_MODULE, "_RAW_BT_SHORTHAND_CAND_RE", rx)
        for proxy in list(_LIVE_PROXIES):
            proxy.__dict__["_RAW_BT_SHORTHAND_CAND_RE"] = rx
    return rx  # type: ignore[return-value]


def _get_cli_valid_shell_line_sieve_re() -> re.Pattern[str] | None:
    global _CLI_VALID_SHELL_LINE_SIEVE_RE
    rx = _CLI_VALID_SHELL_LINE_SIEVE_RE
    if rx is None:
        safe_cmds = sorted(
            cmd
            for cmd in SHIPPED_CLI_040_COMMANDS
            if cmd not in ("agent guide", "agent install")
            and cmd not in _NON_LEAF_CLI_PREFIXES
            and all(
                part and all(ch in _LOWER_ALNUM_DASH_CHARS for ch in part)
                for part in cmd.split(" ")
            )
        )
        safe_flags = sorted(
            fl
            for fl in SHIPPED_CLI_040_FLAGS
            if fl not in ("--dry-run", "--allow-file-credentials")
            and CLI_FLAG_TOKEN_RE.fullmatch(fl)
        )
        if not safe_cmds or not safe_flags:
            return None
        cmd_trie = _build_char_trie_pattern(safe_cmds).replace(r"\ ", "[ \t]++")
        flag_trie = _build_char_trie_pattern(safe_flags)
        rx = re.compile(
            rf"\n[ \t]*+(?:\$[ \t]++)?(?:npx[ \t]++(?:-y[ \t]++|--yes[ \t]++)?)?"
            rf"neatlogs(?:-cli(?:@[A-Za-z0-9._-]++)?)?[ \t]++"
            rf"(?:{cmd_trie})(?=[ \t\n])"
            rf"(?:[ \t]++(?:(?:{flag_trie})(?=[ \t=\n])(?:=[A-Za-z0-9._:,@+-]*+)?|[A-Za-z0-9._:,@+][A-Za-z0-9._:,@+-]*+))*+"
            rf"[ \t]*+(?=\n)"
        )
        object.__setattr__(_CORE_MODULE, "_CLI_VALID_SHELL_LINE_SIEVE_RE", rx)
        for proxy in list(_LIVE_PROXIES):
            proxy.__dict__["_CLI_VALID_SHELL_LINE_SIEVE_RE"] = rx
    return rx  # type: ignore[return-value]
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
FENCE_OPEN_RE = _LazyRegex(r"^ {0,3}(`{3,}|~{3,})(.*)$")
CLI_SHELL_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
CLI_COMMAND_TOKEN_RE = re.compile(r"[a-z][a-z0-9-]*(?:(?:/|\\?\|)[a-z][a-z0-9-]+)*")
CLI_TOKEN_ALT_SPLIT_RE = _LazyRegex(r"/|\\?\|")
SHELL_PROMPT_RE = _LazyRegex(r"^\$[ \t]+")
SHELL_ENV_PREFIX_RE = re.compile(
    r"^(?:env[ \t]+(?:-u[ \t]+\S+[ \t]+)*|[A-Z_][A-Z0-9_]*=(?:\"(?:\\[\s\S]|[^\"\\])*\"|'[^']*'|\S+)[ \t]+)+"
)
LINE_CONTINUATION_RE = re.compile(r"\\\r?\n[ \t]*")
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
CLI_SHORTHAND_TOKEN_RE = re.compile(r"[a-z][a-z0-9-]*(?:/[a-z][a-z0-9-]+)*")
SAFETY_GATE_HEADING_RE = _LazyRegex(r"(?m)^## Safety gate\s*$")
DOCTOR_GATE_HEADING_RE = _LazyRegex(r"(?m)^## Doctor gate\s*$")
SKILL_H1_RE = _LazyRegex(r"(?m)^#\s+")
SAFETY_GATE_BODY_RE = _LazyRegex(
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
    r"(?:\bnpx\b|\bpnpm\s+dlx\b|\byarn\s+dlx\b|\bbunx\b|\buvx\b|"
    r"\bpipx\s+run\b|\bgo\s+run\b)[^\n`]*\bdoctor\b",
    re.IGNORECASE,
)
_DOWNLOAD_DOCTOR_RUNNER_RE = re.compile(
    r"\bnpx\b|\bpnpm\s+dlx\b|\byarn\s+dlx\b|\bbunx\b|\buvx\b|"
    r"\bpipx\s+run\b|\bgo\s+run\b",
    re.IGNORECASE,
)
_DOCTOR_WORD_CI_RE = _LazyRegex(r"\bdoctor\b", re.IGNORECASE)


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

                look_start = seg_start
                if look_start > cur and text[look_start - 1] == "\n":
                    ws_start = look_start - 1
                    while ws_start > cur and text[ws_start - 1].isspace():
                        ws_start -= 1
                    look_start = max(cur, ws_start - 5)
                    if bt_b >= look_start:
                        look_start = bt_b + 1

                if last_doc_start > look_start:
                    for rm in _DOWNLOAD_DOCTOR_RUNNER_RE.finditer(
                        text, look_start, last_doc_start
                    ):
                        if rm.end() >= seg_start and rm.start() >= seg_floor:
                            m = _RAW_DOWNLOAD_DOCTOR_COMMAND_RE.search(
                                text, rm.start(), seg_end
                            )
                            if m is not None:
                                yield m
                                seg_floor = m.end()
                                scan_pos = seg_floor
                            else:
                                seg_floor = seg_end + 1
                                scan_pos = seg_floor
                            break
                    else:
                        seg_floor = seg_end + 1
                        scan_pos = seg_floor
                else:
                    seg_floor = seg_end + 1
                    scan_pos = seg_floor
            return

        floor_pos = cur
        while cur < lim:
            dm = _DOCTOR_WORD_CI_RE.search(text, cur, lim)
            if dm is None:
                return
            doc_start = dm.start()
            doc_end = dm.end()
            nl_b = text.rfind("\n", floor_pos, doc_start)
            bt_b = text.rfind("`", floor_pos, doc_start)
            sep_b = nl_b if nl_b > bt_b else bt_b
            seg_start = floor_pos if sep_b == -1 else sep_b + 1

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

            look_start = seg_start
            if look_start > pos and text[look_start - 1] == "\n":
                ws_start = look_start - 1
                while ws_start > max(0, pos) and text[ws_start - 1].isspace():
                    ws_start -= 1
                look_start = max(0 if pos < 0 else pos, ws_start - 5)
                if bt_b >= look_start:
                    look_start = bt_b + 1

            if last_doc_start > look_start:
                for rm in _DOWNLOAD_DOCTOR_RUNNER_RE.finditer(
                    text, look_start, last_doc_start
                ):
                    if rm.end() >= seg_start and rm.start() >= floor_pos:
                        m = _RAW_DOWNLOAD_DOCTOR_COMMAND_RE.search(
                            text, rm.start(), seg_end
                        )
                        if m is not None:
                            yield m
                            floor_pos = m.end()
                            cur = floor_pos
                        else:
                            floor_pos = seg_end + 1
                            cur = floor_pos
                        break
                else:
                    floor_pos = seg_end + 1
                    cur = floor_pos
            else:
                floor_pos = seg_end + 1
                cur = floor_pos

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
        self._lock = _thread.RLock()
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
        rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*\r?\n?$"
    )


def _fence_line_start_if_indented_0_to_3(text: str, cand: int) -> int:
    """Return line start index if `cand` is preceded by 0..3 ASCII spaces since `\\n`/BOF, else -1."""
    if cand == 0 or text[cand - 1] == "\n":
        return cand
    if text[cand - 1] != " ":
        return -1
    if cand == 1 or text[cand - 2] == "\n":
        return cand - 1
    if text[cand - 2] != " ":
        return -1
    if cand == 2 or text[cand - 3] == "\n":
        return cand - 2
    if text[cand - 3] == " " and (cand == 3 or text[cand - 4] == "\n"):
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


_CM_LIST_MARKER_RE = _LazyRegex(
    r"^(?:[-+*]|\d{1,9}[.)])(?=[ \t]|\r?$|\n)"
)
_CM_BLOCK_BREAK_RE = _LazyRegex(
    r"^(?:#{1,6}(?:[ \t]|$)|(?:\*[ \t]*){3,}$|(?:-[ \t]*){3,}$|(?:_[ \t]*){3,}$)"
)
_CM_EOL_CHARS = "\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


def _leading_cm_columns(line: str) -> tuple[int, int]:
    """Return ``(expanded_columns, first_non_ws_index)`` expanding ``\\t`` to 4-column tab stops."""
    col = 0
    idx = 0
    n_ln = len(line)
    while idx < n_ln:
        ch = line[idx]
        if ch == " ":
            col += 1
            idx += 1
        elif ch == "\t":
            col = (col // 4 + 1) * 4
            idx += 1
        else:
            break
    return col, idx


_CM_HTML_TYPE1_START_RE = _LazyRegex(
    r"^<(?:pre|script|style|textarea)(?:[ \t>]|$)", re.IGNORECASE
)
_CM_HTML_TYPE1_END_RE = _LazyRegex(
    r"</(?:pre|script|style|textarea)>", re.IGNORECASE
)
_CM_HTML_TYPE6_START_RE = _LazyRegex(
    r"^</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|"
    r"col|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|"
    r"footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li|"
    r"link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|search|"
    r"section|summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul)"
    r"(?:[ \t/>]|$)",
    re.IGNORECASE,
)
_CM_HTML_TYPE7_START_RE = _LazyRegex(
    r"^(?:<[A-Za-z][A-Za-z0-9-]*(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*"
    r"(?:[ \t]*=[ \t]*(?:[^\s\"'=<>`]+|'[^']*'|\"[^\"]*\"))?)*[ \t]*/?>|"
    r"</[A-Za-z][A-Za-z0-9-]*[ \t]*>)[ \t]*$"
)
_HTML_BLOCK_LINE_RE = _LazyRegex(r"(?m)^ {0,3}<[A-Za-z!?/]")


def _peel_cm_blockquotes_and_columns(line: str) -> tuple[int, int, int]:
    """Peel leading CommonMark §5.1 `>` markers (each at 0..3 cols) and return `(quote_depth, inner_col, first_non_ws_idx)`."""
    qdepth = 0
    idx = 0
    n_ln = len(line)
    while True:
        col = 0
        while idx < n_ln:
            ch = line[idx]
            if ch == " ":
                col += 1
                idx += 1
            elif ch == "\t":
                col = (col // 4 + 1) * 4
                idx += 1
            else:
                break
        if col <= 3 and idx < n_ln and line[idx] == ">":
            qdepth += 1
            idx += 1
            if idx < n_ln:
                if line[idx] == " ":
                    idx += 1
                elif line[idx] == "\t":
                    # Tab after `>` expands to tab stop (4 cols from `>` col+1, minus 1 optional space).
                    rem_spaces = ((col + 1) // 4 + 1) * 4 - (col + 2)
                    idx += 1
                    inner_col = rem_spaces
                    while idx < n_ln:
                        ch2 = line[idx]
                        if ch2 == " ":
                            inner_col += 1
                            idx += 1
                        elif ch2 == "\t":
                            inner_col = (inner_col // 4 + 1) * 4
                            idx += 1
                        else:
                            break
                    if inner_col <= 3 and idx < n_ln and line[idx] == ">":
                        continue
                    return qdepth, inner_col, idx
            continue
        return qdepth, col, idx


def _match_cm_html_block_start(
    stripped_body: str, in_paragraph: bool
) -> str | None:
    """Return HTML block end condition ('type1', '-->', '?>', '>', ']]>', or 'blank') per CommonMark §4.6, or None."""
    if _CM_HTML_TYPE1_START_RE.match(stripped_body) is not None:
        return "type1"
    if stripped_body.startswith("<!--"):
        return "-->"
    if stripped_body.startswith("<?"):
        return "?>"
    if stripped_body.startswith("<![CDATA["):
        return "]]>"
    if (
        len(stripped_body) >= 3
        and stripped_body.startswith("<!")
        and stripped_body[2].isalpha()
    ):
        return ">"
    if _CM_HTML_TYPE6_START_RE.match(stripped_body) is not None:
        return "blank"
    if (
        not in_paragraph
        and _CM_HTML_TYPE7_START_RE.match(stripped_body) is not None
    ):
        return "blank"
    return None


def _html_block_closes_on_line(stripped_body: str, end_kind: str) -> bool:
    if end_kind == "type1":
        return _CM_HTML_TYPE1_END_RE.search(stripped_body) is not None
    if end_kind == "blank":
        return False
    return end_kind in stripped_body


def _line_interrupts_cm_paragraph(
    stripped_body: str,
    line: str,
    idx: int,
    col: int,
    eff_base: int,
    unmatched_container: bool,
) -> bool:
    """Return True iff `line` at `col` interrupts an open CommonMark paragraph at `eff_base`."""
    if col > eff_base + 3:
        return False
    c0 = stripped_body[0]
    if c0 == ">":
        return True
    if c0 in ("`", "~") and (
        stripped_body.startswith("```") or stripped_body.startswith("~~~")
    ):
        k = 3
        n_sb = len(stripped_body)
        while k < n_sb and stripped_body[k] == c0:
            k += 1
        return c0 == "~" or "`" not in stripped_body[k:]
    if (
        c0 == "<"
        and _match_cm_html_block_start(
            stripped_body, not unmatched_container
        )
        is not None
    ):
        return True
    if _CM_BLOCK_BREAK_RE.match(stripped_body) is not None:
        return True
    if (
        unmatched_container
        and c0 == "["
        and "]:" in stripped_body
        and _CM_SINGLE_LINE_REF_DEF_RE.match(stripped_body)
    ):
        return True
    lm = _CM_LIST_MARKER_RE.match(stripped_body)
    if lm is not None:
        if unmatched_container:
            return True
        marker_str = lm.group(0)
        after_m = line[idx + lm.end() :].lstrip(" \t").rstrip(_CM_EOL_CHARS)
        if not after_m:
            return False
        if marker_str[0].isdigit() and marker_str[:-1] != "1":
            return False
        return True
    return False


def _strip_fenced_code_blocks_linewise(
    text: str, *, _mark_block_breaks: bool = False
) -> str:
    """Strip CommonMark §4.5 fenced code blocks (0..3 cols), §4.4 indented code blocks (>=4 cols), and track §4.6/§5 containers."""
    out: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    fence_quote_depth = 0
    fence_base_col = 0
    fence_max_col = 3
    html_end_kind: str | None = None
    html_quote_depth = 0
    html_base_col = 0
    in_paragraph = False
    para_qdepth = 0
    # Each entry is [qdepth, item_indent, has_content (0 or 1)]
    list_stack: list[list[int]] = []

    for line in text.splitlines(keepends=True):
        qdepth, col, idx = _peel_cm_blockquotes_and_columns(line)
        stripped_body = line[idx:].rstrip(_CM_EOL_CHARS)

        if fence_char is not None:
            if qdepth < fence_quote_depth or (
                stripped_body and col < fence_base_col
            ):
                fence_char = None
                fence_len = 0
                in_paragraph = False
                if _mark_block_breaks:
                    out.append("\n\n")
            else:
                if (
                    qdepth == fence_quote_depth
                    and col <= fence_max_col
                    and stripped_body.startswith(fence_char * fence_len)
                ):
                    k = fence_len
                    n_sb = len(stripped_body)
                    while k < n_sb and stripped_body[k] == fence_char:
                        k += 1
                    if stripped_body[k:].strip(" \t") == "":
                        fence_char = None
                        fence_len = 0
                        in_paragraph = False
                        if _mark_block_breaks:
                            out.append("\n\n")
                continue

        if html_end_kind is not None:
            if qdepth < html_quote_depth or (
                stripped_body and col < html_base_col
            ):
                html_end_kind = None
                in_paragraph = False
                if _mark_block_breaks:
                    out.append("\n\n")
            elif html_end_kind == "blank" and not stripped_body:
                html_end_kind = None
                in_paragraph = False
                out.append("\n\n" if _mark_block_breaks else line)
                continue
            else:
                if _mark_block_breaks:
                    out.append("\n\n")
                elif stripped_body.startswith("```") or stripped_body.startswith(
                    "~~~"
                ):
                    out.append("\n")
                else:
                    out.append(line)
                if _html_block_closes_on_line(stripped_body, html_end_kind):
                    html_end_kind = None
                    in_paragraph = False
                    if _mark_block_breaks:
                        out.append("\n\n")
                continue

        if not stripped_body:
            while list_stack and list_stack[-1][0] > qdepth:
                list_stack.pop()
            if (
                list_stack
                and list_stack[-1][0] == qdepth
                and list_stack[-1][2] == 0
            ):
                list_stack.pop()
            in_paragraph = False
            out.append("\n\n" if _mark_block_breaks else line)
            continue

        if in_paragraph and qdepth > para_qdepth:
            in_paragraph = False
            if _mark_block_breaks:
                out.append("\n\n")

        if qdepth > 0 and list_stack:
            outer_col, _ = _leading_cm_columns(line)
            cut_idx = len(list_stack)
            for ls_i, ent in enumerate(list_stack):
                if ent[0] == 0 and outer_col < ent[1]:
                    cut_idx = ls_i
                    break
            if cut_idx < len(list_stack):
                del list_stack[cut_idx:]

        if not in_paragraph:
            while list_stack and list_stack[-1][0] > qdepth:
                list_stack.pop()
            while (
                list_stack
                and list_stack[-1][0] == qdepth
                and col < list_stack[-1][1]
            ):
                list_stack.pop()
        else:
            # Check if this line interrupts the open paragraph rather than continuing lazily.
            surviving_idx = len(list_stack) - 1
            while surviving_idx >= 0 and (
                list_stack[surviving_idx][0] > qdepth
                or (
                    list_stack[surviving_idx][0] == qdepth
                    and col < list_stack[surviving_idx][1]
                )
            ):
                surviving_idx -= 1
            eff_base = (
                list_stack[surviving_idx][1]
                if (
                    surviving_idx >= 0
                    and list_stack[surviving_idx][0] == qdepth
                )
                else 0
            )
            unmatched_container = (qdepth < para_qdepth) or any(
                ent[0] > qdepth or (ent[0] == qdepth and col < ent[1])
                for ent in list_stack
            )
            if (
                qdepth == para_qdepth
                and eff_base == (
                    list_stack[-1][1]
                    if (list_stack and list_stack[-1][0] == qdepth)
                    else 0
                )
                and eff_base <= col <= eff_base + 3
                and stripped_body[0] in ("=", "-")
                and stripped_body.rstrip(" \t")
                == stripped_body[0] * len(stripped_body.rstrip(" \t"))
            ):
                # Setext heading underline on current paragraph container
                pass
            elif _line_interrupts_cm_paragraph(
                stripped_body,
                line,
                idx,
                col,
                eff_base,
                unmatched_container,
            ):
                while len(list_stack) - 1 > surviving_idx:
                    list_stack.pop()
                in_paragraph = False
                if _mark_block_breaks:
                    out.append("\n\n")

        base_col = (
            list_stack[-1][1]
            if (list_stack and list_stack[-1][0] == qdepth)
            else 0
        )
        if list_stack and list_stack[-1][0] == qdepth and col >= base_col:
            list_stack[-1][2] = 1
        code_thresh = base_col + 4

        if not in_paragraph and col >= code_thresh:
            out.append("\n\n" if _mark_block_breaks else "\n")
            continue

        if (
            in_paragraph
            and qdepth == para_qdepth
            and base_col <= col <= base_col + 3
            and stripped_body[0] in ("=", "-")
        ):
            sb_r = stripped_body.rstrip(" \t")
            if sb_r == stripped_body[0] * len(sb_r):
                in_paragraph = False
                out.append(line)
                if _mark_block_breaks:
                    out.append("\n\n")
                continue

        if col <= base_col + 3:
            if stripped_body.startswith("```") or stripped_body.startswith(
                "~~~"
            ):
                fch = stripped_body[0]
                k = 3
                n_sb = len(stripped_body)
                while k < n_sb and stripped_body[k] == fch:
                    k += 1
                info = stripped_body[k:]
                if fch == "~" or "`" not in info:
                    fence_char = fch
                    fence_len = k
                    fence_quote_depth = qdepth
                    fence_base_col = base_col
                    fence_max_col = base_col + 3
                    in_paragraph = False
                    out.append("\n\n" if _mark_block_breaks else "\n")
                    continue

            if stripped_body.startswith("<"):
                h_kind = _match_cm_html_block_start(stripped_body, in_paragraph)
                if h_kind is not None:
                    in_paragraph = False
                    if _mark_block_breaks:
                        out.append("\n\n")
                    else:
                        out.append(line)
                    if not _html_block_closes_on_line(stripped_body, h_kind):
                        html_end_kind = h_kind
                        html_quote_depth = qdepth
                        html_base_col = base_col
                    continue

        if col <= base_col + 3:
            lm = _CM_LIST_MARKER_RE.match(stripped_body)
            if lm is not None and (
                not in_paragraph
                or _line_interrupts_cm_paragraph(
                    stripped_body, line, idx, col, base_col, False
                )
            ):
                if _mark_block_breaks:
                    out.append("\n\n")
                m_end_idx = idx + lm.end()
                m_col = col + lm.end()
                ws_col = m_col
                j = m_end_idx
                n_ln = len(line)
                while j < n_ln:
                    c_ws = line[j]
                    if c_ws == " ":
                        ws_col += 1
                        j += 1
                    elif c_ws == "\t":
                        ws_col = (ws_col // 4 + 1) * 4
                        j += 1
                    else:
                        break
                after_marker = line[j:].rstrip(_CM_EOL_CHARS)
                if not after_marker or (ws_col - m_col) > 4:
                    item_indent = m_col + 1
                else:
                    item_indent = ws_col
                has_init_content = 1 if after_marker else 0
                list_stack.append([qdepth, item_indent, has_init_content])
                is_atx_or_hr = bool(after_marker) and bool(
                    _CM_BLOCK_BREAK_RE.match(after_marker)
                )
                in_paragraph = bool(after_marker) and not is_atx_or_hr
                if in_paragraph:
                    para_qdepth = qdepth
                out.append(line)
                if is_atx_or_hr and _mark_block_breaks:
                    out.append("\n\n")
                continue

        if col <= base_col + 3 and _CM_BLOCK_BREAK_RE.match(stripped_body):
            if _mark_block_breaks:
                out.append("\n\n")
            in_paragraph = False
            out.append(line)
            if _mark_block_breaks:
                out.append("\n\n")
            continue

        if (
            not in_paragraph
            and col <= base_col + 3
            and stripped_body[0] == "["
            and "]:" in stripped_body
            and _CM_SINGLE_LINE_REF_DEF_RE.match(stripped_body)
        ):
            if _mark_block_breaks:
                out.append("\n\n")
            in_paragraph = False
            out.append(line)
            if _mark_block_breaks:
                out.append("\n\n")
            continue

        if not in_paragraph:
            in_paragraph = True
            para_qdepth = qdepth
        out.append(line)
    return "".join(out)


_CM_SINGLE_LINE_REF_DEF_RE = _LazyRegex(
    r'^\[(?:[^\[\]\\]|\\.)+\]:[ \t]*(?:<[^<>\r\n]*>|\S+)(?:[ \t]+(?:"[^"\r\n]*"|\'[^\'\r\n]*\'|\([^()\r\n]*\)))?[ \t]*$'
)
_EXOTIC_FENCE_CHARS: frozenset[str] = frozenset(
    ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
)


def _prev_line_guarantees_in_paragraph(prev_line: str) -> bool:
    s = prev_line.strip(" \r")
    if not s:
        return False
    c0 = s[0]
    if c0 in ("#", ">", "<", "`", "~", "[", "="):
        return False
    if c0 == "_":
        return not (s.count("_") >= 3 and s.strip("_ ") == "")
    if c0 in ("-", "+", "*"):
        if len(s) < 3 or s[1] != " " or s[1:].startswith("     "):
            return False
        after = s[2:].lstrip(" ")
        return bool(after) and after[0] not in (
            "#",
            ">",
            "<",
            "*",
            "-",
            "_",
            "`",
            "~",
        )
    if "0" <= c0 <= "9":
        k = 1
        ns = len(s)
        while k < ns and "0" <= s[k] <= "9":
            k += 1
        if k <= 9 and k < ns and s[k] in (".", ")"):
            if k + 1 >= ns or s[k + 1] != " " or s[k + 1 :].startswith("     "):
                return False
            after = s[k + 2 :].lstrip(" ")
            return bool(after) and after[0] not in (
                "#",
                ">",
                "<",
                "*",
                "-",
                "_",
                "`",
                "~",
            )
    return True


def _prose_has_no_cm44_indented_code(prose: str) -> bool:
    """Prove in C via `split('\\n    ')` that tab-free LF/CRLF prose contains zero CommonMark §4.4 indented code blocks."""
    if "\t" in prose:
        return False
    if "    " not in prose:
        return True
    if ">" in prose or prose.startswith("    "):
        return False
    if "\n    " not in prose:
        return True
    segs = prose.split("\n    ")
    for i in range(len(segs) - 1):
        seg = segs[i]
        nl = seg.rfind("\n")
        if nl != -1:
            pline = seg[nl + 1 :]
        elif i == 0:
            pline = seg
        else:
            pline = "    " + seg
        if not _prev_line_guarantees_in_paragraph(pline):
            return False
    return True


def _try_fast_lf_fence_parts(
    text: str, *, _already_lf_clean: bool = False
) -> list[str] | None:
    """Split single-fence-type LF/CRLF Markdown on column-0 3-char fences while allowing tabs/4-space indents inside code blocks."""
    has_bt = "```" in text
    has_tl = "~~~" in text
    if has_bt == has_tl or (
        not _already_lf_clean and _has_exotic_linebreaks(text)
    ):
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
        if has_bt and "`" in od and od.find("`", 0, od.find("\n")) != -1:
            return None
    if (n_p & 1) == 0:
        last_od = parts[-1]
        if has_bt and "`" in last_od:
            nl = last_od.find("\n")
            if nl == -1 or last_od.find("`", 0, nl) != -1:
                return None
    unique_evens = set(parts[2 : n_p - 1 : 2])
    for ev in unique_evens:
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
        if last_ev:
            unique_evens.add(last_ev)
    if p0:
        unique_evens.add(p0)
    if len(unique_evens) <= 16:
        for ev in unique_evens:
            if "<" in ev and _HTML_BLOCK_LINE_RE.search(ev) is not None:
                return None
            if not _prose_has_no_cm44_indented_code(ev):
                return None
    else:
        combined_ev = "\n\n".join(parts[::2])
        if (
            "<" in combined_ev
            and _HTML_BLOCK_LINE_RE.search(combined_ev) is not None
        ):
            return None
        if not _prose_has_no_cm44_indented_code(combined_ev):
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
    if n_evens > 16 and len(unique_mids) * 4 > n_evens:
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
    """Remove lines inside CommonMark fenced (0..3 cols) or indented (>=4 cols) code blocks."""
    has_bt = "```" in text
    has_tl = "~~~" in text
    has_indent = "\t" in text or "    " in text
    if not has_bt and not has_tl:
        if not has_indent:
            return text
        if (
            "\t" not in text
            and not _has_exotic_linebreaks(text)
            and _prose_has_no_cm44_indented_code(text)
        ):
            return text
        return _strip_fenced_code_blocks_linewise(text)
    if (has_bt and has_tl) or _has_exotic_linebreaks(text):
        return _strip_fenced_code_blocks_linewise(text)
    if "\r" not in text and (has_indent or len(text) >= 1024):
        fast_parts = _try_fast_lf_fence_parts(text)
        if fast_parts is not None:
            return _strip_from_fast_fence_parts(fast_parts)
    if (
        has_indent
        or ">" in text
        or ("<" in text and _HTML_BLOCK_LINE_RE.search(text) is not None)
        or "\n " in text
        or text.startswith(" ")
    ):
        return _strip_fenced_code_blocks_linewise(text)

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
    has_indent = "\t" in text or "    " in text
    use_default_strip = (
        _strip_fenced_code_blocks is _DEFAULT_STRIP_FENCED_CODE_BLOCKS
    )
    has_html_blk = (
        use_default_strip
        and "<" in text
        and _HTML_BLOCK_LINE_RE.search(text) is not None
    )
    if (
        has_fences
        and not has_html_blk
        and len(text) >= 1024
        and use_default_strip
    ):
        fast_parts = _try_fast_lf_fence_parts(text)
        if fast_parts is not None:
            return _extract_links_from_fast_fence_parts(
                fast_parts, include_ref_links=True
            )
    block_breaks_marked = False
    if has_fences:
        if use_default_strip:
            outside_fences = _strip_fenced_code_blocks_linewise(
                text, _mark_block_breaks=True
            )
            block_breaks_marked = True
        else:
            outside_fences = _strip_fenced_code_blocks(text)
    elif has_html_blk:
        outside_fences = _strip_fenced_code_blocks_linewise(
            text, _mark_block_breaks=True
        )
        block_breaks_marked = True
    elif has_indent:
        if (
            use_default_strip
            and "\t" not in text
            and not _has_exotic_linebreaks(text)
            and _prose_has_no_cm44_indented_code(text)
        ):
            outside_fences = text
        elif use_default_strip:
            outside_fences = _strip_fenced_code_blocks_linewise(
                text, _mark_block_breaks=True
            )
            block_breaks_marked = True
        else:
            outside_fences = _strip_fenced_code_blocks(text)
    else:
        outside_fences = text
    inline_links = (
        _scan_inline_markdown_links(
            outside_fences,
            _fences_stripped=True,
            _block_breaks_marked=block_breaks_marked,
        )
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
_SHELL_SEG_NOQUOTE_SEP_RE = _LazyRegex(r";|&&|\|\||\|")
_SHELL_SEG_TOKEN_RE = _LazyRegex(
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


_DEFAULT_EXTRACT_CLI_COMMAND_TOKENS = _extract_cli_command_tokens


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


_DEFAULT_CHECK_CLI_040_TOKENS = _check_cli_040_tokens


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


def _iter_cli_fenced_blocks(
    text: str, *, _shell_langs: frozenset[str] | None = None
):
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
                want_b = (
                    _shell_langs is None or b_lang.lower() in _shell_langs
                )
                yield (
                    b_start,
                    line_end_pos,
                    b_lang,
                    text[body_start_l:pos_l] if want_b else "",
                )
                in_fence = False
                close_re = None
            pos_l = line_end_pos
        if in_fence:
            want_b = _shell_langs is None or b_lang.lower() in _shell_langs
            yield (
                b_start,
                len(text),
                b_lang,
                text[body_start_l:len(text)] if want_b else "",
            )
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

        want_body = (
            _shell_langs is None or info_lang.lower() in _shell_langs
        )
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
                    yield (
                        line_start,
                        block_end,
                        info_lang,
                        text[body_start:c_line_start] if want_body else "",
                    )
                    pos = block_end
                    closed = True
                    break
            if nl2 == -1:
                break
            close_search = nl2 + 1
        if not closed:
            yield (
                line_start,
                n,
                info_lang,
                text[body_start:n] if want_body else "",
            )
            return


_CLI_MEMO_LOCK = _thread.RLock()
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
_CLI_ENV_IDENT_EQ_RE = _LazyRegex(r"^[A-Za-z_][A-Za-z0-9_]*=")
_CLI_QUOTED_ENV_BEFORE_RE = _LazyRegex(
    r'(?:^|[\s;|&(`$])[A-Za-z_][A-Za-z0-9_]*=(?:"(?:\\[\s\S]|[^"\\])*"|\'[^\']*\')$'
)
_ASCII_ENV_VAR_CHARS: frozenset[str] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
)


def _may_have_slash_shorthand(text: str) -> bool:
    if "/" not in text or not SHIPPED_CLI_040_GROUPS:
        return False
    n = len(text)
    if not _CLI_GROUPS_ARE_PURE_WORDS:
        rx_fb = _get_cli_group_slash_shorthand_re()
        return rx_fb is not None and rx_fb.search(text) is not None
    cur = 0
    rx: re.Pattern[str] | None = None
    while cur < n:
        s_idx = text.find("/", cur)
        if s_idx == -1 or s_idx + 2 >= n:
            return False
        if (
            s_idx < 2
            or text[s_idx - 1] not in _LOWER_ALNUM_DASH_CHARS
            or not ("a" <= text[s_idx + 1] <= "z")
            or text[s_idx + 2] not in _LOWER_ALNUM_DASH_CHARS
        ):
            cur = s_idx + 1
            continue
        tok_start = s_idx - 1
        while tok_start > 0 and text[tok_start - 1] in _LOWER_ALNUM_DASH_CHARS:
            tok_start -= 1
        if not ("a" <= text[tok_start] <= "z"):
            cur = s_idx + 1
            continue
        nl_b = text.rfind("\n", 0, tok_start)
        seg_floor = 0 if nl_b == -1 else nl_b + 1
        bt_b = text.rfind("`", seg_floor, tok_start)
        seg_start = bt_b + 1 if bt_b != -1 else seg_floor
        if tok_start < seg_start + 2:
            cur = s_idx + 1
            continue
        prefix_slice = text[seg_start:tok_start]
        if " " not in prefix_slice and "\t" not in prefix_slice:
            all_path = True
            for k, ch in enumerate(prefix_slice):
                if ch == "/":
                    p_after = seg_start + k + 1
                    if (
                        p_after + 1 >= n
                        or not ("a" <= text[p_after] <= "z")
                        or text[p_after + 1] not in _LOWER_ALNUM_DASH_CHARS
                    ):
                        all_path = False
                        break
                elif ch not in _LOWER_ALNUM_DASH_CHARS:
                    all_path = False
                    break
            if all_path:
                cur = s_idx + 1
                continue
        nl_a = text.find("\n", s_idx + 3)
        lim_a = n if nl_a == -1 else nl_a
        bt_a = text.find("`", s_idx + 3, lim_a)
        seg_end = bt_a if bt_a != -1 else lim_a
        if rx is None:
            rx = _get_cli_group_slash_shorthand_re()
            if rx is None:
                return False
        if rx.search(text, seg_start, seg_end) is not None:
            return True
        cur = seg_end + 1
    return False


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


_DEFAULT_EVAL_CLI_SHELL_LINE = _eval_cli_shell_line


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
        scan_body = body
        if (
            len(body) > 2048
            and body.count("\n") >= 16
            and _eval_cli_shell_line is _DEFAULT_EVAL_CLI_SHELL_LINE
            and _check_cli_040_tokens is _DEFAULT_CHECK_CLI_040_TOKENS
            and _extract_cli_command_tokens is _DEFAULT_EXTRACT_CLI_COMMAND_TOKENS
        ):
            sieve_re = _get_cli_valid_shell_line_sieve_re()
            if sieve_re is not None:
                scan_body = sieve_re.sub("", f"\n{body}\n")
                if not _has_neatlogs_cli_token(scan_body):
                    scan_body = ""
        if not scan_body:
            res = ()
        else:
            acc: list[str] = []
            for line in dict.fromkeys(scan_body.splitlines()):
                if line:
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


def _next_plausible_bt_slash_pos(chunk: str, pos: int) -> int:
    cand_re = _get_raw_bt_shorthand_cand_re()
    if cand_re is None:
        return -1
    cur = pos
    n = len(chunk)
    while cur < n:
        m = cand_re.search(chunk, cur)
        if m is None:
            return -1
        m_start = m.start()
        nl_b = chunk.rfind("\n", 0, m_start)
        ls = 0 if nl_b == -1 else nl_b + 1
        nl_a = chunk.find("\n", m_start)
        le = n if nl_a == -1 else nl_a
        bt0 = chunk.find("`", ls, le)
        last_bt = chunk.rfind("`", bt0 + 1, le) if bt0 != -1 else -1
        if last_bt != -1:
            for inline in INLINE_CODE_RE.finditer(chunk, bt0, last_bt + 1):
                if inline.end() > pos and _may_have_slash_shorthand(
                    inline.group(1)
                ):
                    return inline.start()
        cur = le + 1
    return -1


def _next_plausible_cli_tok_pos(chunk: str, pos: int) -> int:
    n = len(chunk)
    cur = pos
    while cur < n:
        idx = chunk.find("neatlogs", cur)
        if idx == -1:
            return -1
        after = idx + 8
        if after < n and (
            chunk[after] == " "
            or chunk[after] == "\t"
            or (chunk[after] == "-" and chunk.startswith("-cli", after))
        ):
            return idx
        cur = after
    return -1


def _scan_inline_cli_spans_in_chunk(
    chunk: str,
    scan_cli: bool,
    scan_shorthand: bool,
    seen_spans: set[str],
    record_fn,
    _initial_sh_pos: int = -2,
) -> None:
    n_chunk = len(chunk)
    pos = 0
    next_nl_hit = -2 if scan_cli else -1
    use_sh = scan_shorthand and bool(SHIPPED_CLI_040_GROUPS)
    next_sh_pos = (_initial_sh_pos if use_sh else -1)
    while pos < n_chunk:
        if next_nl_hit != -1 and next_nl_hit < pos:
            next_nl_hit = _next_plausible_cli_tok_pos(chunk, pos)
        if next_sh_pos != -1 and next_sh_pos < pos:
            next_sh_pos = _next_plausible_bt_slash_pos(chunk, pos)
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
                        nl_p = prose.rfind("\n", 0, hit)
                        ls_p = 0 if nl_p == -1 else nl_p + 1
                        if prose.find("=", ls_p, hit - 1) == -1:
                            tok_s = hit - 2
                            while tok_s > ls_p and prose[tok_s - 1] not in (
                                " ",
                                "\t",
                            ):
                                tok_s -= 1
                            u_end = tok_s
                            while u_end > ls_p and prose[u_end - 1] in (
                                " ",
                                "\t",
                            ):
                                u_end -= 1
                            has_env_u = (
                                u_end >= ls_p + 2
                                and prose[u_end - 2 : u_end] == "-u"
                                and (
                                    u_end == ls_p + 2
                                    or prose[u_end - 3] in (" ", "\t")
                                    or prose[u_end - 3]
                                    in _CLI_IMMEDIATE_PRE_NEATLOGS_CHARS
                                )
                            )
                            if not has_env_u:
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
    has_base = "$" in folded_text and (
        "$BASE" in folded_text or "${BASE" in folded_text
    )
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
    if len(folded_text) >= 2048 and ("```" in folded_text or "~~~" in folded_text):
        fast_fence_parts = _try_fast_lf_fence_parts(
            folded_text, _already_lf_clean=True
        )

    # 2. Direct invocations in shell, console, and text fenced blocks plus standalone lines.
    if has_cli_tok:
        if fast_fence_parts is not None:
            seen_shell_ods: set[str] = set()
            for od in fast_fence_parts[1::2]:
                nl = od.find("\n")
                if nl == -1:
                    continue
                info_st = od[:nl].strip(" \t")
                b_lang = info_st.split(None, 1)[0].lower() if info_st else ""
                if b_lang in CLI_SHELL_LANGS and od not in seen_shell_ods:
                    seen_shell_ods.add(od)
                    for item in _eval_cli_shell_body(od[nl + 1 :]):
                        _record(item)
            for ev in dict.fromkeys(fast_fence_parts[::2]):
                if _has_neatlogs_cli_token(ev):
                    _scan_standalone_cli_lines_in_prose(ev, _record, None)
        else:
            fenced_spans: list[tuple[int, int]] = []
            if "```" in folded_text or "~~~" in folded_text:
                for b_start, b_end, b_lang, body in _iter_cli_fenced_blocks(
                    folded_text, _shell_langs=CLI_SHELL_LANGS
                ):
                    fenced_spans.append((b_start, b_end))
                    if b_lang.lower() in CLI_SHELL_LANGS:
                        for item in _eval_cli_shell_body(body):
                            _record(item)
            _scan_standalone_cli_lines_in_prose(folded_text, _record, fenced_spans)

    # 3. Inline backticked invocations and slash-expanded group shorthands.
    if has_backtick:
        seen_spans: set[str] = set()
        if fast_fence_parts is not None:
            seen_bt_parts: set[str] = set()
            for part_chunk in fast_fence_parts:
                if "`" not in part_chunk or part_chunk in seen_bt_parts:
                    continue
                seen_bt_parts.add(part_chunk)
                chunk_sh_pos = (
                    _next_plausible_bt_slash_pos(part_chunk, 0)
                    if "/" in part_chunk
                    else -1
                )
                chunk_has_cli = (
                    has_cli_tok and _has_neatlogs_cli_token(part_chunk)
                )
                if not chunk_has_cli and chunk_sh_pos == -1:
                    continue
                _scan_inline_cli_spans_in_chunk(
                    part_chunk,
                    chunk_has_cli,
                    chunk_sh_pos != -1,
                    seen_spans,
                    _record,
                    _initial_sh_pos=chunk_sh_pos,
                )
        else:
            first_bt_sh_pos = (
                _next_plausible_bt_slash_pos(folded_text, 0)
                if "/" in folded_text
                else -1
            )
            can_have_shorthand = first_bt_sh_pos != -1
            if has_cli_tok or can_have_shorthand:
                _scan_inline_cli_spans_in_chunk(
                    folded_text,
                    has_cli_tok,
                    can_have_shorthand,
                    seen_spans,
                    _record,
                    _initial_sh_pos=first_bt_sh_pos,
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
_VFS_CACHE_LOCK = _thread.RLock()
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


def _is_regular_file_no_follow(path: str | os.PathLike[str]) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


class _SkillVFS:
    """In-memory single-pass snapshot of one skill directory tree."""

    __slots__ = (
        "_skill_root",
        "_scan_dir",
        "manifest_is_symlink",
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
        self.manifest_is_symlink: bool = False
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
    if manifest_is_sym:
        vfs = _SkillVFS(skill_root)
        vfs._scan_dir = Path(raw_dir_str)
        vfs.manifest_is_symlink = True
        vfs.frontmatter_error = "SKILL.md must be a regular file, not a symlink"
        return vfs
    manifest_size_hint = -1
    if can_stat_cache:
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
        self.standalone_symlink_names: list[str] = []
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
            if entry.is_symlink():
                self.standalone_symlink_names.append(ename)
            elif entry.is_dir(follow_symlinks=False):
                resolved_str = f"{skills_root_str}{sep}{ename}"
                self._standalone_non_symlink_root_strs[ename] = resolved_str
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
                v_hit = vfs_str_map[resolved_str]
                if v_hit is not None and not v_hit.manifest_is_symlink:
                    names.append(name)
            elif vfs_path_map and Path(resolved_str) in vfs_path_map:
                v_hit = vfs_path_map[Path(resolved_str)]
                if v_hit is not None and not v_hit.manifest_is_symlink:
                    names.append(name)
            elif _is_regular_file_no_follow(f"{dir_str}{sep}SKILL.md"):
                names.append(name)
        self._standalone_names_cache = names
        return list(names)


_VFS_CTX_TLS = _thread._local()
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
    if len(data) > 131_072:
        n_d = len(data)
        mv = memoryview(data)
        pos_c = 0
        saw_stale = False
        saw_internal = False
        while pos_c < n_d:
            end_c = pos_c + 65536 + 64
            chunk_low = bytes(mv[pos_c : n_d if end_c > n_d else end_c]).lower()
            if not saw_stale and _may_have_stale_doctor_phrase_bytes(chunk_low):
                saw_stale = True
            if not saw_internal and _may_have_internal_doctor_term_bytes(
                chunk_low
            ):
                saw_internal = True
            if saw_stale and saw_internal:
                break
            pos_c += 65536
        if not saw_stale and not saw_internal:
            return ()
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
    return DOWNLOAD_DOCTOR_COMMAND.search(guidance) is not None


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


_LEAN_DETAIL_FAST_OK_TYPES: frozenset[type] = frozenset(
    (str, int, bool, type(None))
)


def validate_doctor_result_semantics(
    result: dict, errors: list[str], label: str
) -> None:
    checks = result.get("checks", [])
    has_fail = False
    has_warn = False
    has_unknown = False
    expected_failure: object = None
    bad_details_count = 0
    isfinite = math.isfinite
    fast_ok = _LEAN_DETAIL_FAST_OK_TYPES
    for check in checks:
        if type(check) is dict or isinstance(check, dict):
            st = check.get("status")
            if st != "pass":
                if st == "fail":
                    if not has_fail:
                        has_fail = True
                        expected_failure = check.get("reason_code")
                elif st == "warn":
                    has_warn = True
                elif st == "unknown":
                    has_unknown = True
            details = check.get("details")
            if details is not None:
                if type(details) is not dict and not isinstance(details, dict):
                    bad_details_count += 1
                else:
                    for value in details.values():
                        tv = type(value)
                        if tv in fast_ok:
                            continue
                        if tv is float:
                            if isfinite(value):
                                continue
                            bad_details_count += 1
                            break
                        if not isinstance(value, (str, int, float, bool)) or (
                            isinstance(value, float) and not isfinite(value)
                        ):
                            bad_details_count += 1
                            break
    if result.get("first_failure") != expected_failure:
        errors.append(f"{label}: first_failure must match first failed check")
    status = result.get("status")
    if status == "pass" and (has_fail or has_warn or has_unknown):
        errors.append(f"{label}: pass can contain only passing checks")
    elif status == "warn" and (has_fail or not has_warn):
        errors.append(f"{label}: warn requires warnings and no failed checks")
    elif status == "fail" and not has_fail:
        errors.append(f"{label}: fail requires a failed check")
    if bad_details_count:
        msg = f"{label}: check details must contain sanitized primitive values only"
        if bad_details_count == 1:
            errors.append(msg)
        else:
            errors.extend([msg] * bad_details_count)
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
_LEAN_VALIDATED_SCHEMA_X_INFO: OrderedDict[str, bool] = OrderedDict()

_LAZY_DRAFT202012_VALIDATOR = None
_LAZY_OFFLINE_REGISTRY = None
_SCHEMA_EXT_MOD = None
_UNCOMPILED = object()

_SCHEMA_EXT_LAZY_ATTRS: frozenset[str] = frozenset(
    (
        '_ANNOTATION_ONLY_KEYS',
        '_BUCKET_IN_PROGRESS',
        '_BUCKET_TO_TYPES',
        '_CACHED_META_VALIDATOR_TRIPLE',
        '_CONCRETE_JSON_TYPES',
        '_CONCRETE_JSON_TYPES_SET',
        '_DEFINITE_NON_NUM_EXACT',
        '_DEFINITE_NON_STR_EXACT',
        '_DISC_IN_PROGRESS',
        '_DirectKeywordValidatorStub',
        '_EXTENDED_UNIQ_TYPES_SET',
        '_FAILED_DEF_SLOT',
        '_FAST_BOOL_TYPES',
        '_FAST_DICT_TYPES',
        '_FAST_INT_FLOAT_TYPES',
        '_FAST_INT_TYPES',
        '_FAST_NULL_TYPES',
        '_FAST_STR_TYPES',
        '_FUSED_KEY_PLAN_MISS',
        '_INVALID_JSON_PTR_TILDE_RE',
        '_LOCALIZER_DIRECT_FALLBACK_KEYS',
        '_LOCALIZER_SUBRESOURCE_KEYS',
        '_LocalizerCacheTLS',
        '_META_ANCHOR_RE',
        '_META_BAILOUT_KEYS',
        '_META_BOOL_KEYS',
        '_META_ID_RE',
        '_META_NONEMPTY_SCHEMA_ARRAY_KEYS',
        '_META_NONNEG_INT_KEYS',
        '_META_NUM_KEYS',
        '_META_SINGLE_SUBSCHEMA_KEYS',
        '_META_STR_KEYS',
        '_OFFICIAL_202012_META_PROPS',
        '_PAT_BACKREF_RE',
        '_PAT_QUANT_LENGTHS',
        '_PURE_REF_ALLOWED_KEYS',
        '_PY_TYPE_TO_SCHEMA_BUCKET',
        '_SCALAR4_EXACT_TYPES',
        '_SCALAR_ITEM_ALLOWED_TYPES',
        '_SCALAR_JSON_TYPES',
        '_SCALAR_JSON_TYPES_SET',
        '_SIMPLE_SCHEMA_TYPES',
        '_STD_JSON_NON_NUM',
        '_SUPPORTED_COMPILE_KEYS',
        '_SchemaMemoTLS',
        '_UNBOOL_FALSE',
        '_UNBOOL_TRUE',
        '_UniqBailout',
        '_always_false',
        '_always_true',
        '_analyze_discriminator_union',
        '_analyze_generalized_hybrid_union',
        '_analyze_required_partition_union',
        '_build_c_fused_prop_pat_ap_validator',
        '_build_c_set_prop_names_validator',
        '_build_discriminator_one_of',
        '_build_discriminator_union',
        '_build_fast_pattern_props_validator',
        '_build_fused_pattern_and_ap_validator',
        '_build_generalized_hybrid_union',
        '_build_indexed_pattern_tables',
        '_build_localizer_generalized_hybrid_candidates_fn',
        '_build_localizer_pattern_props_router',
        '_build_localizer_scalar_const_candidates_fn',
        '_build_localizer_union_candidates_fn',
        '_build_pattern_key_matcher_from_tables',
        '_build_required_partition_union',
        '_build_scalar_const_union',
        '_check_bool_array',
        '_check_bool_items_only',
        '_check_int_array',
        '_check_int_items_only',
        '_check_num_items_only',
        '_check_str_array',
        '_check_str_items_only',
        '_check_type_predicate',
        '_collect_valid_draft202012_node_ids',
        '_combine_check_list',
        '_compile_cached_regex',
        '_compile_enum_matcher',
        '_compile_enum_matcher_info',
        '_compile_regex_direct',
        '_count_internal_ref_targets',
        '_disc_compile_tag_key',
        '_disc_runtime_tag_key',
        '_eval_one_of_fns',
        '_extract_2lvl_or_opt_arm_info',
        '_extract_allof_if_then_disc_arm',
        '_extract_allof_if_then_req_arm',
        '_extract_conjunctive_arm_shape',
        '_extract_conjunctive_prop_tags',
        '_extract_pure_scalar_const_arm',
        '_fast_json_value',
        '_fast_uniq_parity',
        '_has_multi_pattern_properties',
        '_index_schema_anchors_and_ids',
        '_inferred_type_buckets',
        '_is_finite_schema_num',
        '_is_int_or_null',
        '_is_json_int',
        '_is_json_num',
        '_is_non_neg_schema_int',
        '_is_num_or_null',
        '_is_recursive_json_value_def',
        '_is_unique_str_array',
        '_is_valid_schema_keyword_leaf',
        '_json_equal',
        '_json_uniq',
        '_lazy_stock_uniq',
        '_lookup_ref_for_analysis',
        '_prune_bottom_up',
        '_prune_inner',
        '_pure_simple_type_of_subschema',
        '_quantize_pat_lit_len',
        '_resolve_internal_ref',
        '_resolve_pure_null_arm',
        '_scalar_bucket',
        '_slow_multi_type_predicate',
        '_strict_uniq_key',
        '_subtree_has_nested_id',
        '_unconditional_exact_types',
        '_uniq_key',
        '_uniq_key_qnan',
        '_unquote_fragment',
        '_x_subtree_has_anchor_or_id',
    )
)
_LAZY_MODULE_ATTRS: frozenset[str] = (
    frozenset(("Draft202012Validator", "unquote")) | _SCHEMA_EXT_LAZY_ATTRS
)
_DELETED_LAZY_ATTRS: set[str] = set()


def _load_schema_ext():
    global _SCHEMA_EXT_MOD
    if _SCHEMA_EXT_MOD is None:
        if (
            __name__ != "_validate_skills_core"
            and "_validate_skills_core" not in sys.modules
        ):
            sys.modules["_validate_skills_core"] = _CORE_MODULE
        _scripts_dir = os.path.dirname(os.path.realpath(__file__))
        _ext = sys.modules.get("_fast_schema_ext")
        if _ext is None or os.path.dirname(
            os.path.realpath(getattr(_ext, "__file__", ""))
        ) != _scripts_dir:
            if _scripts_dir in sys.path and _ext is None:
                import _fast_schema_ext as _ext
            else:
                import importlib.util

                _ext_path = os.path.join(_scripts_dir, "_fast_schema_ext.py")
                _ext_name = (
                    "_fast_schema_ext"
                    if __name__ == "_validate_skills_core"
                    else f"{__name__}__fast_schema_ext"
                )
                _spec = importlib.util.spec_from_file_location(_ext_name, _ext_path)
                assert _spec is not None and _spec.loader is not None
                _ext = importlib.util.module_from_spec(_spec)
                sys.modules[_ext_name] = _ext
                _spec.loader.exec_module(_ext)
        _ext._bind_core_module(_CORE_MODULE)
        _SCHEMA_EXT_MOD = _ext
    return _SCHEMA_EXT_MOD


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
    if name in _SCHEMA_EXT_LAZY_ATTRS:
        return getattr(_load_schema_ext(), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_LRU_HELPER_LOCK = _thread.RLock()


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


def _fast_is_valid_draft202012_schema(*args, **kwargs) -> bool:
    return _load_schema_ext()._fast_is_valid_draft202012_schema(*args, **kwargs)


_DEFAULT_FAST_IS_VALID_DRAFT202012_SCHEMA = _fast_is_valid_draft202012_schema


def _prune_valid_subschemas(*args, **kwargs) -> dict:
    return _load_schema_ext()._prune_valid_subschemas(*args, **kwargs)


_DEFAULT_PRUNE_VALID_SUBSCHEMAS = _prune_valid_subschemas


def _run_stock_check_schema(*args, **kwargs) -> None:
    _load_schema_ext()._run_stock_check_schema(*args, **kwargs)


_DEFAULT_RUN_STOCK_CHECK_SCHEMA = _run_stock_check_schema


_LEAN_SIMPLE_TYPES: frozenset[str] = frozenset(
    ("object", "array", "string", "integer", "number", "boolean", "null")
)
_LEAN_EXACT_JSON_TYPES: tuple[type, ...] = (
    dict,
    list,
    str,
    int,
    float,
    bool,
    type(None),
)
_LEAN_SUBSCHEMA_KEYS: frozenset[str] = frozenset(
    (
        "$ref",
        "title",
        "description",
        "type",
        "const",
        "enum",
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "minItems",
        "items",
        "maxProperties",
        "propertyNames",
        "properties",
        "required",
        "additionalProperties",
        "allOf",
        "if",
        "then",
        "oneOf",
        "not",
        "contains",
    )
)
_LEAN_ROOT_ONLY_KEYS: frozenset[str] = frozenset(("$schema", "$id", "$defs"))


class _LeanUnsupportedInstance(Exception):
    """Raised when an instance contains non-JSON types (e.g. Decimal or dict subclasses)."""


def _lean_x_has_anchor_or_id(node: object) -> bool:
    if type(node) is dict:
        for k, v in node.items():
            if k in ("$id", "$anchor", "$dynamicAnchor", "$recursiveAnchor"):
                return True
            if _lean_x_has_anchor_or_id(v):
                return True
    elif type(node) is list:
        for el in node:
            if _lean_x_has_anchor_or_id(el):
                return True
    return False


def _lean_has_no_nan(val: object) -> bool:
    tv = type(val)
    if tv is float:
        return math.isfinite(val)
    if tv in (str, int, bool, type(None)):
        return True
    if tv is list:
        return all(_lean_has_no_nan(el) for el in val)
    if tv is dict:
        return all(type(k) is str and _lean_has_no_nan(v) for k, v in val.items())
    return False


_LEAN_ACCEPTED_META_SCHEMAS: tuple[str, str] = (
    "https://json-schema.org/draft/2020-12/schema",
    "https://json-schema.org/draft/2020-12/schema#",
)


def _try_lean_is_valid_schema(
    node: object,
    *,
    is_root: bool = True,
    root_defs: dict | None = None,
    depth: int = 0,
    _has_x_out: list[bool] | None = None,
) -> bool:
    """Fast Draft 2020-12 meta-schema proof for compact repo schemas; returns False to delegate."""
    if depth > 128 or type(node) is not dict:
        return False
    if is_root:
        raw_defs = node.get("$defs")
        if raw_defs is not None:
            if type(raw_defs) is not dict or len(raw_defs) > 64:
                return False
            root_defs = raw_defs
        else:
            root_defs = {}
        if "then" in node and "if" not in node:
            return False
    else:
        if "then" in node and "if" not in node:
            return False

    assert root_defs is not None
    next_depth = depth + 1
    for k, v in node.items():
        if type(k) is not str:
            return False
        if k.startswith("x-"):
            if _has_x_out is not None:
                _has_x_out[0] = True
            if _lean_x_has_anchor_or_id(v):
                return False
            continue
        if k in _LEAN_ROOT_ONLY_KEYS:
            if not is_root:
                return False
            if k == "$schema":
                if v not in _LEAN_ACCEPTED_META_SCHEMAS:
                    return False
            elif k == "$id":
                if type(v) is not str or (
                    "#" in v and not (v.endswith("#") and v.count("#") == 1)
                ):
                    return False
            elif k == "$defs":
                for dk, dv in v.items():
                    if type(dk) is not str or not _try_lean_is_valid_schema(
                        dv,
                        is_root=False,
                        root_defs=root_defs,
                        depth=next_depth,
                        _has_x_out=_has_x_out,
                    ):
                        return False
            continue
        if k not in _LEAN_SUBSCHEMA_KEYS:
            return False
        if k in ("title", "description"):
            if type(v) is not str:
                return False
        elif k == "$ref":
            if (
                type(v) is not str
                or not v.startswith("#/$defs/")
                or len(v) <= 8
                or "/" in v[8:]
                or "%" in v[8:]
                or "~" in v[8:]
                or v[8:] not in root_defs
            ):
                return False
        elif k == "type":
            if type(v) is str:
                if v not in _LEAN_SIMPLE_TYPES:
                    return False
            elif (
                type(v) is list
                and 0 < len(v) <= 7
                and all(type(t) is str and t in _LEAN_SIMPLE_TYPES for t in v)
                and len(set(v)) == len(v)
            ):
                pass
            else:
                return False
        elif k == "const":
            if not _lean_has_no_nan(v):
                return False
        elif k == "enum":
            if type(v) is not list or not (0 < len(v) <= 64) or not _lean_has_no_nan(v):
                return False
        elif k == "pattern":
            if type(v) is not str:
                return False
            try:
                re.compile(v)
            except re.error:
                return False
        elif k in ("minLength", "maxLength", "minItems", "maxProperties"):
            if type(v) is not int or v < 0:
                return False
        elif k in ("minimum", "maximum"):
            if type(v) is int:
                pass
            elif type(v) is float:
                if not math.isfinite(v):
                    return False
            else:
                return False
        elif k == "required":
            if (
                type(v) is not list
                or not all(type(s) is str for s in v)
                or len(set(v)) != len(v)
            ):
                return False
        elif k == "properties":
            if type(v) is not dict or len(v) > 64:
                return False
            for pk, pv in v.items():
                if type(pk) is not str or not _try_lean_is_valid_schema(
                    pv,
                    is_root=False,
                    root_defs=root_defs,
                    depth=next_depth,
                    _has_x_out=_has_x_out,
                ):
                    return False
        elif k == "additionalProperties":
            if type(v) is bool:
                pass
            elif not _try_lean_is_valid_schema(
                v,
                is_root=False,
                root_defs=root_defs,
                depth=next_depth,
                _has_x_out=_has_x_out,
            ):
                return False
        elif k in ("items", "propertyNames", "if", "then", "not", "contains"):
            if not _try_lean_is_valid_schema(
                v,
                is_root=False,
                root_defs=root_defs,
                depth=next_depth,
                _has_x_out=_has_x_out,
            ):
                return False
        elif k in ("allOf", "oneOf"):
            if type(v) is not list or not (0 < len(v) <= 16):
                return False
            for sub in v:
                if not _try_lean_is_valid_schema(
                    sub,
                    is_root=False,
                    root_defs=root_defs,
                    depth=next_depth,
                    _has_x_out=_has_x_out,
                ):
                    return False
    return True


def _lean_strip_x(node: object) -> object:
    if type(node) is dict:
        out: dict[str, object] = {}
        changed = False
        for k, v in node.items():
            if k.startswith("x-"):
                changed = True
                continue
            if k in ("const", "enum", "required"):
                nv = v
            elif k in ("properties", "$defs") and type(v) is dict:
                sub_o: dict[str, object] = {}
                sub_c = False
                for sk, sv in v.items():
                    nsv = _lean_strip_x(sv)
                    if nsv is not sv:
                        sub_c = True
                    sub_o[sk] = nsv
                nv = sub_o if sub_c else v
            else:
                nv = _lean_strip_x(v)
            if nv is not v:
                changed = True
            out[k] = nv
        return out if changed else node
    if type(node) is list:
        out_l = [_lean_strip_x(el) for el in node]
        return out_l if any(a is not b for a, b in zip(out_l, node)) else node
    return node


def _lean_json_equal(a: object, b: object) -> bool:
    ta = type(a)
    tb = type(b)
    if ta not in _LEAN_EXACT_JSON_TYPES:
        raise _LeanUnsupportedInstance
    if ta is bool or tb is bool:
        return ta is tb and a is b
    if ta in (int, float) and tb in (int, float):
        return a == b
    if ta is not tb:
        return False
    if ta is list:
        return len(a) == len(b) and all(  # type: ignore[arg-type]
            _lean_json_equal(x, y) for x, y in zip(a, b)  # type: ignore[arg-type]
        )
    if ta is dict:
        return a.keys() == b.keys() and all(  # type: ignore[union-attr]
            _lean_json_equal(a[k], b[k]) for k in b  # type: ignore[index,union-attr]
        )
    return a == b


def _lean_matches_single_type(x: object, tx: type, tname: str) -> bool:
    if tname == "object":
        return tx is dict
    if tname == "array":
        return tx is list
    if tname == "string":
        return tx is str
    if tname == "boolean":
        return tx is bool
    if tname == "null":
        return x is None
    if tname == "integer":
        return tx is int or (tx is float and x.is_integer())  # type: ignore[union-attr]
    return tx is int or tx is float


_DEFAULT_LEAN_MATCHES_SINGLE_TYPE = _lean_matches_single_type
_LEAN_EXACT_JSON_TYPES_SET: frozenset[type] = frozenset(_LEAN_EXACT_JSON_TYPES)
_LEAN_SCALAR_EXACT_TYPES: frozenset[type] = frozenset(
    (str, int, float, bool, type(None))
)
_LEAN_MISSING = object()
_LEAN_ANNO_KEYS: frozenset[str] = frozenset(
    ("$schema", "$id", "$defs", "title", "description")
)
_LEAN_TYPE_NAME_TO_PY_TYPES: dict[str, tuple[type, ...]] = {
    "null": (type(None),),
    "boolean": (bool,),
    "string": (str,),
    "integer": (int, float),
    "number": (int, float),
    "array": (list,),
    "object": (dict,),
}


def _lean_fail_or_unsupported(x: object) -> bool:
    if type(x) not in _LEAN_EXACT_JSON_TYPES_SET:
        raise _LeanUnsupportedInstance
    return False


def _lean_true_or_unsupported(x: object) -> bool:
    if type(x) not in _LEAN_EXACT_JSON_TYPES_SET:
        raise _LeanUnsupportedInstance
    return True


def _lean_check_json_value(x: object) -> bool:
    tx = type(x)
    if tx in _LEAN_SCALAR_EXACT_TYPES:
        return True
    if tx is dict:
        for k, v in x.items():
            if type(k) is not str:
                raise _LeanUnsupportedInstance
            if (
                type(v) not in _LEAN_SCALAR_EXACT_TYPES
                and not _lean_check_json_value(v)
            ):
                return False
        return True
    if tx is list:
        for el in x:
            if (
                type(el) not in _LEAN_SCALAR_EXACT_TYPES
                and not _lean_check_json_value(el)
            ):
                return False
        return True
    raise _LeanUnsupportedInstance


def _lean_active_dict(node: dict) -> dict:
    return {
        k: v
        for k, v in node.items()
        if k not in _LEAN_ANNO_KEYS and not k.startswith("x-")
    }


def _is_lean_canonical_json_value_def(node: object, def_name: str) -> bool:
    if type(node) is not dict:
        return False
    active = _lean_active_dict(node)
    if list(active.keys()) != ["oneOf"]:
        return False
    arms = active["oneOf"]
    if type(arms) is not list or len(arms) != 6:
        return False
    self_ref = {"$ref": f"#/$defs/{def_name}"}
    cleaned = [_lean_active_dict(arm) for arm in arms if type(arm) is dict]
    expected = (
        {"type": "null"},
        {"type": "boolean"},
        {"type": "number"},
        {"type": "string"},
        {"type": "array", "items": self_ref},
        {"type": "object", "additionalProperties": self_ref},
    )
    return len(cleaned) == 6 and all(req in cleaned for req in expected)


def _resolve_lean_ref(node: dict, root_defs: dict) -> dict:
    cur = node
    seen: set[str] = set()
    while (
        type(cur) is dict
        and "$ref" in cur
        and all(
            k == "$ref" or k in _LEAN_ANNO_KEYS or k.startswith("x-")
            for k in cur
        )
    ):
        dn = cur["$ref"][8:]
        if dn in seen or dn not in root_defs:
            break
        seen.add(dn)
        cur = root_defs[dn]
    return cur


def _infer_lean_py_types(node: dict, root_defs: dict) -> tuple[type, ...] | None:
    cur = _resolve_lean_ref(node, root_defs)
    if "type" in cur:
        tv = cur["type"]
        if type(tv) is str:
            return _LEAN_TYPE_NAME_TO_PY_TYPES.get(tv)
        if type(tv) is list:
            acc: list[type] = []
            for t in tv:
                pts = _LEAN_TYPE_NAME_TO_PY_TYPES.get(t)
                if pts is None:
                    return None
                for pt in pts:
                    if pt not in acc:
                        acc.append(pt)
            return tuple(acc)
    if "const" in cur:
        cv = cur["const"]
        if cv is None:
            return (type(None),)
        if type(cv) is bool:
            return (bool,)
        if type(cv) is str:
            return (str,)
        if type(cv) in (int, float):
            return (int, float)
    if "enum" in cur:
        ev = cur["enum"]
        if ev and all(type(e) is str for e in ev):
            return (str,)
    return None


def _extract_lean_disc_tags(
    node: dict, root_defs: dict
) -> tuple[dict[str, frozenset[str]], dict] | None:
    cur = _resolve_lean_ref(node, root_defs)
    if cur.get("type") != "object":
        return None
    req = cur.get("required")
    props = cur.get("properties")
    if type(req) is not list or type(props) is not dict:
        return None
    req_set = set(req)
    out: dict[str, frozenset[str]] = {}
    for pk, pv in props.items():
        if pk not in req_set or type(pv) is not dict:
            continue
        rpv = _resolve_lean_ref(pv, root_defs)
        if "const" in rpv and type(rpv["const"]) is str:
            out[pk] = frozenset((rpv["const"],))
        elif (
            "enum" in rpv
            and rpv["enum"]
            and all(type(e) is str for e in rpv["enum"])
        ):
            out[pk] = frozenset(rpv["enum"])
    return (out, cur) if out else None


def _emit_lean_jit_check(
    pnode: dict,
    root_defs: dict,
    fallback_fn,
    env: dict[str, object],
    idx_box: list[int],
    ind: str,
    var: str = "val",
) -> list[str]:
    """Emit zero-interpolation Python lines checking `var`; all keys/enums/regexes are bound in `env`."""
    if fallback_fn is _lean_check_json_value:
        env["_jv"] = _lean_check_json_value
        env["_SCALARS"] = _LEAN_SCALAR_EXACT_TYPES
        return [
            f"{ind}if type({var}) not in _SCALARS and not _jv({var}):",
            f"{ind}    return False",
        ]
    cur = _resolve_lean_ref(pnode, root_defs)
    active = _lean_active_dict(cur)
    akeys = set(active.keys())
    uid = idx_box[0]
    idx_box[0] += 1

    if akeys == {"oneOf"} and len(active["oneOf"]) == 2:
        a0, a1 = active["oneOf"]
        r0 = _lean_active_dict(_resolve_lean_ref(a0, root_defs))
        r1 = _lean_active_dict(_resolve_lean_ref(a1, root_defs))
        other_s = None
        t0 = _infer_lean_py_types(a0, root_defs)
        t1 = _infer_lean_py_types(a1, root_defs)
        if r1 == {"type": "null"} and t0 is not None and type(None) not in t0:
            other_s = a0
        elif r0 == {"type": "null"} and t1 is not None and type(None) not in t1:
            other_s = a1
        if other_s is not None:
            sub_fn = getattr(fallback_fn, "_non_null_fn", None)
            if sub_fn is not None:
                inner = _emit_lean_jit_check(
                    other_s, root_defs, sub_fn, env, idx_box, ind + "    ", var
                )
                return [f"{ind}if {var} is not None:", *inner]

    if akeys == {"type"} and active["type"] == "string":
        return [f"{ind}if type({var}) is not _str:", f"{ind}    return _fail({var})"]
    if akeys == {"type"} and active["type"] == "boolean":
        return [f"{ind}if type({var}) is not _bool:", f"{ind}    return _fail({var})"]
    if akeys == {"type"} and active["type"] == "null":
        return [f"{ind}if {var} is not None:", f"{ind}    return _fail({var})"]
    if akeys == {"type"} and active["type"] in (
        ["string", "null"],
        ["null", "string"],
    ):
        return [
            f"{ind}if {var} is not None and type({var}) is not _str:",
            f"{ind}    return _fail({var})",
        ]
    if (
        akeys <= {"type", "const"}
        and "const" in akeys
        and type(active["const"]) is str
        and active.get("type", "string") == "string"
    ):
        cn = f"_c{uid}"
        env[cn] = active["const"]
        return [
            f"{ind}if type({var}) is not _str or {var} != {cn}:",
            f"{ind}    return _fail({var})",
        ]
    if (
        akeys <= {"type", "const"}
        and "const" in akeys
        and type(active["const"]) is int
        and active.get("type", "integer") in ("integer", "number")
    ):
        cn = f"_c{uid}"
        env[cn] = active["const"]
        return [
            f"{ind}if (type({var}) is not _int and type({var}) is not _float) or {var} != {cn}:",
            f"{ind}    return _fail({var})",
        ]
    if (
        akeys <= {"type", "enum"}
        and "enum" in akeys
        and all(type(e) is str for e in active["enum"])
        and active.get("type", "string") == "string"
    ):
        esn = f"_es{uid}"
        env[esn] = frozenset(active["enum"])
        return [
            f"{ind}if type({var}) is not _str or {var} not in {esn}:",
            f"{ind}    return _fail({var})",
        ]
    if akeys <= {"type", "minLength", "maxLength"} and active.get("type") == "string":
        lo = active.get("minLength")
        hi = active.get("maxLength")
        conds = [f"type({var}) is not _str"]
        if lo is not None:
            lon = f"_lo{uid}"
            env[lon] = lo
            conds.append(f"_len({var}) < {lon}")
        if hi is not None:
            hin = f"_hi{uid}"
            env[hin] = hi
            conds.append(f"_len({var}) > {hin}")
        return [f"{ind}if {' or '.join(conds)}:", f"{ind}    return _fail({var})"]
    if akeys <= {"type", "minLength", "maxLength"} and active.get("type") in (
        ["string", "null"],
        ["null", "string"],
    ):
        lo = active.get("minLength")
        hi = active.get("maxLength")
        lconds = []
        if lo is not None:
            lon = f"_lo{uid}"
            env[lon] = lo
            lconds.append(f"_len({var}) < {lon}")
        if hi is not None:
            hin = f"_hi{uid}"
            env[hin] = hi
            lconds.append(f"_len({var}) > {hin}")
        if not lconds:
            return [
                f"{ind}if {var} is not None and type({var}) is not _str:",
                f"{ind}    return _fail({var})",
            ]
        return [
            f"{ind}if {var} is not None:",
            f"{ind}    if type({var}) is not _str or {' or '.join(lconds)}:",
            f"{ind}        return _fail({var})",
        ]
    if akeys == {"type", "pattern"} and active["type"] == "string":
        mn = f"_m{uid}"
        rsn = f"_rs{uid}"
        env[mn] = set()
        env[rsn] = re.compile(active["pattern"]).search
        return [
            f"{ind}if type({var}) is not _str:",
            f"{ind}    return _fail({var})",
            f"{ind}if {var} not in {mn}:",
            f"{ind}    if {rsn}({var}) is None:",
            f"{ind}        return False",
            f"{ind}    if _len({mn}) >= 512:",
            f"{ind}        {mn}.clear()",
            f"{ind}    {mn}.add({var})",
        ]
    if akeys <= {"type", "minimum", "maximum"} and active.get("type") == "integer":
        lo = active.get("minimum")
        hi = active.get("maximum")
        bchecks = []
        if lo is not None:
            lon = f"_lo{uid}"
            env[lon] = lo
            bchecks.append(f"{var} < {lon}")
        if hi is not None:
            hin = f"_hi{uid}"
            env[hin] = hi
            bchecks.append(f"{var} > {hin}")
        tail = f" or {' or '.join(bchecks)}" if bchecks else ""
        return [
            f"{ind}_tv = type({var})",
            f"{ind}if not (_tv is _int or (_tv is _float and {var}.is_integer())){tail}:",
            f"{ind}    return _fail({var})",
        ]
    if akeys <= {"type", "minimum", "maximum"} and active.get("type") in (
        ["integer", "null"],
        ["null", "integer"],
    ):
        lo = active.get("minimum")
        hi = active.get("maximum")
        bchecks = []
        if lo is not None:
            lon = f"_lo{uid}"
            env[lon] = lo
            bchecks.append(f"{var} < {lon}")
        if hi is not None:
            hin = f"_hi{uid}"
            env[hin] = hi
            bchecks.append(f"{var} > {hin}")
        tail = f" or {' or '.join(bchecks)}" if bchecks else ""
        return [
            f"{ind}if {var} is not None:",
            f"{ind}    _tv = type({var})",
            f"{ind}    if not (_tv is _int or (_tv is _float and {var}.is_integer())){tail}:",
            f"{ind}        return _fail({var})",
        ]
    if akeys <= {"type", "minimum", "maximum"} and active.get("type") in (
        ["number", "null"],
        ["null", "number"],
    ):
        lo = active.get("minimum")
        hi = active.get("maximum")
        bchecks = []
        if lo is not None:
            lon = f"_lo{uid}"
            env[lon] = lo
            bchecks.append(f"{var} < {lon}")
        if hi is not None:
            hin = f"_hi{uid}"
            env[hin] = hi
            bchecks.append(f"{var} > {hin}")
        tail = f" or {' or '.join(bchecks)}" if bchecks else ""
        return [
            f"{ind}if {var} is not None:",
            f"{ind}    _tv = type({var})",
            f"{ind}    if (_tv is not _int and _tv is not _float){tail}:",
            f"{ind}        return _fail({var})",
        ]
    if (
        akeys <= {"type", "minItems", "items"}
        and active.get("type") == "array"
        and "items" in active
        and active.get("minItems", 0) == 0
    ):
        fnn = f"_afn{uid}"
        env[fnn] = fallback_fn
        return [
            f"{ind}if type({var}) is not _list:",
            f"{ind}    return _fail({var})",
            f"{ind}if {var} and not {fnn}({var}):",
            f"{ind}    return False",
        ]
    if (
        akeys == {"type", "maxProperties", "propertyNames", "additionalProperties"}
        and active["type"] == "object"
        and type(active["propertyNames"]) is dict
        and _lean_active_dict(active["propertyNames"]).keys() == {"pattern"}
        and type(active["additionalProperties"]) is dict
    ):
        mp_n = f"_mp{uid}"
        km_n = f"_km{uid}"
        krs_n = f"_krs{uid}"
        ok_n = "_ok_unsup"
        ap_s = active["additionalProperties"]
        env[mp_n] = active["maxProperties"]
        env[km_n] = set()
        env[krs_n] = re.compile(active["propertyNames"]["pattern"]).search
        env[ok_n] = _lean_true_or_unsupported
        v_lines = _emit_lean_jit_check(
            ap_s,
            root_defs,
            getattr(fallback_fn, "_ap_fn", fallback_fn),
            env,
            idx_box,
            ind + "    ",
            "_dv",
        )
        return [
            f"{ind}if type({var}) is not _dict:",
            f"{ind}    return _fail({var})",
            f"{ind}if _len({var}) > {mp_n}:",
            f"{ind}    return False",
            f"{ind}for _dk, _dv in {var}.items():",
            f"{ind}    if type(_dk) is _str:",
            f"{ind}        if _dk not in {km_n}:",
            f"{ind}            if {krs_n}(_dk) is None:",
            f"{ind}                return False",
            f"{ind}            if _len({km_n}) >= 512:",
            f"{ind}                {km_n}.clear()",
            f"{ind}            {km_n}.add(_dk)",
            f"{ind}    else:",
            f"{ind}        {ok_n}(_dk)",
            *v_lines,
        ]
    if akeys == {"oneOf"}:
        arms = active["oneOf"]
        arm_types = [_infer_lean_py_types(s, root_defs) for s in arms]
        seen_t: set[type] = set()
        if all(t is not None for t in arm_types) and all(
            not (set(t) & seen_t) and (seen_t.update(t) or True)  # type: ignore[arg-type]
            for t in arm_types
        ):
            unconstrained: list[type] = []
            str_max = None
            other_ok = True
            for s in arms:
                ra = _lean_active_dict(_resolve_lean_ref(s, root_defs))
                if ra == {"type": "null"}:
                    unconstrained.append(type(None))
                elif ra == {"type": "boolean"}:
                    unconstrained.append(bool)
                elif ra == {"type": "number"}:
                    unconstrained.extend((int, float))
                elif ra == {"type": "string"}:
                    unconstrained.append(str)
                elif (
                    set(ra.keys()) == {"type", "maxLength"}
                    and ra["type"] == "string"
                    and str_max is None
                ):
                    str_max = ra["maxLength"]
                else:
                    other_ok = False
                    break
            if other_ok and unconstrained:
                utn = f"_ut{uid}"
                env[utn] = frozenset(unconstrained)
                if str_max is None:
                    return [
                        f"{ind}if type({var}) not in {utn}:",
                        f"{ind}    return _fail({var})",
                    ]
                mxn = f"_mx{uid}"
                env[mxn] = str_max
                return [
                    f"{ind}if type({var}) not in {utn}:",
                    f"{ind}    if type({var}) is not _str or _len({var}) > {mxn}:",
                    f"{ind}        return _fail({var})",
                ]

    if (
        akeys <= {"type", "additionalProperties", "properties", "required"}
        and active.get("type") == "object"
        and active.get("additionalProperties") is False
        and isinstance(active.get("properties"), dict)
        and isinstance(active.get("required"), list)
        and len(active["properties"]) == len(active["required"])
        and 1 <= len(active["required"]) <= 8
        and set(active["required"]) == set(active["properties"].keys())
        and ind.count(" ") <= 8
    ):
        sub_pm = active["properties"]
        sub_req = active["required"]
        sub_p_fns = getattr(fallback_fn, "_p_fns", None)
        if sub_p_fns is not None:
            sub_lines = [
                f"{ind}if type({var}) is not _dict:",
                f"{ind}    return _fail({var})",
                f"{ind}if _len({var}) != {len(sub_req)}:",
                f"{ind}    return False",
                f"{ind}try:",
            ]
            for sri, srk in enumerate(sub_req):
                skn = f"_sk{uid}_{sri}"
                env[skn] = srk
                sub_lines.append(f"{ind}    _sv{uid}_{sri} = {var}[{skn}]")
            sub_lines.append(f"{ind}except _KeyError:")
            sub_lines.append(f"{ind}    return False")
            for sri, srk in enumerate(sub_req):
                sub_lines.extend(
                    _emit_lean_jit_check(
                        sub_pm[srk],
                        root_defs,
                        sub_p_fns[srk],
                        env,
                        idx_box,
                        ind,
                        f"_sv{uid}_{sri}",
                    )
                )
            return sub_lines

    jbox = getattr(fallback_fn, "_jit_state", None)
    if jbox is not None:
        jbn = f"_jb{uid}"
        fnn = f"_fn{uid}"
        env[jbn] = jbox
        env[fnn] = fallback_fn
        return [
            f"{ind}_jf = {jbn}[1]",
            f"{ind}if not (_jf({var}) if _jf is not None else {fnn}({var})):",
            f"{ind}    return False",
        ]
    fnn = f"_fn{uid}"
    env[fnn] = fallback_fn
    return [f"{ind}if not {fnn}({var}):", f"{ind}    return False"]


def _lean_type_permits_string(node: dict) -> bool:
    tv = node.get("type", "string")
    return tv == "string" or (type(tv) is list and "string" in tv)


def _compile_lean_allof_rules(
    rules: list[dict],
    compile_sub_fn,
    root_defs: dict,
    req_prop_fns: dict | None = None,
):
    by_prop: dict[str, list[tuple[frozenset[str], bool, bool, object]]] = {}
    other_fns = []
    for rule in rules:
        ar = _lean_active_dict(rule)
        if set(ar.keys()) == {"if", "then"} and type(ar["if"]) is dict:
            aif = _lean_active_dict(ar["if"])
            if (
                set(aif.keys()) <= {"type", "properties", "required"}
                and aif.get("type") in (None, "object")
                and type(aif.get("properties")) is dict
                and len(aif["properties"]) == 1
            ):
                if_obj_only = aif.get("type") == "object"
                dk, dpv = next(iter(aif["properties"].items()))
                if_req = aif.get("required")
                if (if_req is None or if_req == [dk]) and type(dpv) is dict:
                    rdpv = _lean_active_dict(_resolve_lean_ref(dpv, root_defs))
                    tags: frozenset[str] | None = None
                    if (
                        set(rdpv.keys()) <= {"type", "const"}
                        and "const" in rdpv
                        and type(rdpv["const"]) is str
                        and _lean_type_permits_string(rdpv)
                    ):
                        tags = frozenset((rdpv["const"],))
                    elif (
                        set(rdpv.keys()) <= {"type", "enum"}
                        and "enum" in rdpv
                        and all(type(e) is str for e in rdpv["enum"])
                        and _lean_type_permits_string(rdpv)
                    ):
                        tags = frozenset(rdpv["enum"])
                    if tags is not None:
                        th_s = ar["then"]
                        th_fn = None
                        if req_prop_fns and type(th_s) is dict:
                            ath = _lean_active_dict(th_s)
                            if (
                                set(ath.keys()) == {"properties"}
                                and type(ath["properties"]) is dict
                                and len(ath["properties"]) == 1
                            ):
                                tpk, tpv = next(iter(ath["properties"].items()))
                                if (
                                    tpk in req_prop_fns
                                    and type(tpv) is dict
                                    and set(_lean_active_dict(tpv).keys())
                                    == {"$ref"}
                                ):
                                    dinfo = getattr(
                                        req_prop_fns[tpk], "_disc_info", None
                                    )
                                    if (
                                        dinfo is not None
                                        and tpv["$ref"] in dinfo[1]
                                    ):
                                        sub_dk = dinfo[0]
                                        exp_t = dinfo[1][tpv["$ref"]]
                                        th_fn = (
                                            lambda x, _p=tpk, _sdk=sub_dk, _et=exp_t: (
                                                _lean_true_or_unsupported(x)
                                                if type(x) is not dict
                                                else (
                                                    (_p not in x)
                                                    or (
                                                        type(sv := x[_p]) is dict
                                                        and type(
                                                            tg := sv.get(_sdk)
                                                        )
                                                        is str
                                                        and tg in _et
                                                    )
                                                )
                                            )
                                        )
                        if th_fn is None:
                            th_fn = compile_sub_fn(th_s)
                        by_prop.setdefault(dk, []).append(
                            (tags, if_req == [dk], if_obj_only, th_fn)
                        )
                        continue
        other_fns.append(compile_sub_fn(rule))

    check_fns = list(other_fns)
    for dk, entries in by_prop.items():
        tag_map: dict[str, object] = {}
        all_no_req = all(not rq for _, rq, _, _ in entries)
        all_no_obj_only = all(not obj_o for _, _, obj_o, _ in entries)
        disjoint = True
        for tset, _, _, tfn in entries:
            if any(t in tag_map for t in tset):
                disjoint = False
                break
            for t in tset:
                tag_map[t] = tfn
        if disjoint and all_no_req and all_no_obj_only:
            all_thens = tuple(tfn for _, _, _, tfn in entries)

            def _switch_no_req(
                x: object, _dk=dk, _tm=tag_map, _at=all_thens
            ) -> bool:
                if type(x) is not dict:
                    if type(x) not in _LEAN_EXACT_JSON_TYPES_SET:
                        raise _LeanUnsupportedInstance
                    for tf in _at:
                        if not tf(x):  # type: ignore[misc]
                            return False
                    return True
                v = x.get(_dk, _LEAN_MISSING)
                if v is _LEAN_MISSING:
                    for tf in _at:
                        if not tf(x):  # type: ignore[misc]
                            return False
                    return True
                if type(v) is str:
                    tf = _tm.get(v)
                    return True if tf is None else tf(x)  # type: ignore[misc]
                if type(v) not in _LEAN_EXACT_JSON_TYPES_SET:
                    raise _LeanUnsupportedInstance
                return True

            check_fns.append(_switch_no_req)
        else:
            for tset, rq, obj_o, tfn in entries:
                if rq:

                    def _chk_if_req(
                        x: object,
                        _dk=dk,
                        _ts=tset,
                        _oo=obj_o,
                        _tf=tfn,
                    ) -> bool:
                        if type(x) is not dict:
                            if type(x) not in _LEAN_EXACT_JSON_TYPES_SET:
                                raise _LeanUnsupportedInstance
                            return True if _oo else _tf(x)  # type: ignore[misc]
                        v = x.get(_dk, _LEAN_MISSING)
                        if v is _LEAN_MISSING:
                            return True
                        if type(v) is str:
                            return (v not in _ts) or _tf(x)  # type: ignore[misc]
                        if type(v) not in _LEAN_EXACT_JSON_TYPES_SET:
                            raise _LeanUnsupportedInstance
                        return True

                    check_fns.append(_chk_if_req)
                else:

                    def _chk_if_opt(
                        x: object,
                        _dk=dk,
                        _ts=tset,
                        _oo=obj_o,
                        _tf=tfn,
                    ) -> bool:
                        if type(x) is not dict:
                            if type(x) not in _LEAN_EXACT_JSON_TYPES_SET:
                                raise _LeanUnsupportedInstance
                            return True if _oo else _tf(x)  # type: ignore[misc]
                        v = x.get(_dk, _LEAN_MISSING)
                        if v is _LEAN_MISSING:
                            return _tf(x)  # type: ignore[misc]
                        if type(v) is str:
                            return (v not in _ts) or _tf(x)  # type: ignore[misc]
                        if type(v) not in _LEAN_EXACT_JSON_TYPES_SET:
                            raise _LeanUnsupportedInstance
                        return True

                    check_fns.append(_chk_if_opt)

    if len(check_fns) == 1:
        return check_fns[0]
    cf_tup = tuple(check_fns)

    def _run_all(x: object, _cf=cf_tup) -> bool:
        for f in _cf:
            if not f(x):
                return False
        return True

    return _run_all


def _compile_lean_core_body(schema: dict, *, allow_specialize: bool):
    raw_defs = schema.get("$defs")
    root_defs = raw_defs if isinstance(raw_defs, dict) else {}
    def_slots: dict[str, list] = {dn: [None] for dn in root_defs}

    def _compile_sub(node: dict):
        if allow_specialize:
            active = _lean_active_dict(node)
            if not active:
                return _lean_true_or_unsupported
            akeys = set(active.keys())

            if akeys == {"$ref"}:
                slot = def_slots[active["$ref"][8:]]
                if slot[0] is not None:
                    return slot[0]
                return lambda x, _s=slot: _s[0](x)

            if akeys == {"type"}:
                tv = active["type"]
                if tv == "string":
                    return (
                        lambda x: True
                        if type(x) is str
                        else _lean_fail_or_unsupported(x)
                    )
                if tv == "boolean":
                    return (
                        lambda x: True
                        if type(x) is bool
                        else _lean_fail_or_unsupported(x)
                    )
                if tv == "null":
                    return (
                        lambda x: True
                        if x is None
                        else _lean_fail_or_unsupported(x)
                    )
                if tv == "object":
                    return (
                        lambda x: True
                        if type(x) is dict
                        else _lean_fail_or_unsupported(x)
                    )
                if tv == "array":
                    return (
                        lambda x: True
                        if type(x) is list
                        else _lean_fail_or_unsupported(x)
                    )
                if tv == "number":
                    return (
                        lambda x: True
                        if (type(x) is int or type(x) is float)
                        else _lean_fail_or_unsupported(x)
                    )
                if tv == "integer":
                    return (
                        lambda x: True
                        if (
                            type(x) is int
                            or (type(x) is float and x.is_integer())
                        )
                        else _lean_fail_or_unsupported(x)
                    )
                if tv in (["string", "null"], ["null", "string"]):
                    return (
                        lambda x: True
                        if (x is None or type(x) is str)
                        else _lean_fail_or_unsupported(x)
                    )
                if tv in (["number", "null"], ["null", "number"]):
                    return (
                        lambda x: True
                        if (x is None or type(x) is int or type(x) is float)
                        else _lean_fail_or_unsupported(x)
                    )
                if tv in (["integer", "null"], ["null", "integer"]):
                    return (
                        lambda x: True
                        if (
                            x is None
                            or type(x) is int
                            or (type(x) is float and x.is_integer())
                        )
                        else _lean_fail_or_unsupported(x)
                    )

            if akeys <= {"type", "const"} and "const" in akeys:
                cv = active["const"]
                t_opt = active.get("type")
                if type(cv) is str and (t_opt is None or t_opt == "string"):
                    return (
                        lambda x, _c=cv: True
                        if (type(x) is str and x == _c)
                        else _lean_fail_or_unsupported(x)
                    )
                if cv is None and (t_opt is None or t_opt == "null"):
                    return (
                        lambda x: True
                        if x is None
                        else _lean_fail_or_unsupported(x)
                    )
                if type(cv) is bool and (t_opt is None or t_opt == "boolean"):
                    return (
                        lambda x, _c=cv: True
                        if x is _c
                        else _lean_fail_or_unsupported(x)
                    )
                if type(cv) is int and (
                    t_opt is None or t_opt in ("integer", "number")
                ):
                    return (
                        lambda x, _c=cv: (x == _c)
                        if (type(x) is int or type(x) is float)
                        else _lean_fail_or_unsupported(x)
                    )

            if akeys <= {"type", "enum"} and "enum" in akeys:
                ev = tuple(active["enum"])
                t_opt = active.get("type")
                if all(type(e) is str for e in ev) and (
                    t_opt is None or t_opt == "string"
                ):
                    eset = frozenset(ev)
                    return (
                        lambda x, _es=eset: (x in _es)
                        if type(x) is str
                        else _lean_fail_or_unsupported(x)
                    )

            if (
                akeys <= {"type", "minLength", "maxLength"}
                and active.get("type") == "string"
            ):
                lo = active.get("minLength", 0)
                hi = active.get("maxLength")
                if hi is None:
                    return (
                        lambda x, _lo=lo: (len(x) >= _lo)
                        if type(x) is str
                        else _lean_fail_or_unsupported(x)
                    )
                return (
                    lambda x, _lo=lo, _hi=hi: (_lo <= len(x) <= _hi)
                    if type(x) is str
                    else _lean_fail_or_unsupported(x)
                )

            if (
                akeys <= {"type", "pattern", "minLength", "maxLength"}
                and "pattern" in akeys
                and active.get("type") in (None, "string")
            ):
                req_str = active.get("type") == "string"
                rx_s = re.compile(active["pattern"]).search
                lo = active.get("minLength", 0)
                hi = active.get("maxLength")
                memo: dict[str, bool] = {}

                def _pat_leaf(
                    x: object,
                    _m=memo,
                    _rs=rx_s,
                    _lo=lo,
                    _hi=hi,
                    _req=req_str,
                ) -> bool:
                    if type(x) is not str:
                        if type(x) not in _LEAN_EXACT_JSON_TYPES_SET:
                            raise _LeanUnsupportedInstance
                        return not _req
                    hit = _m.get(x)
                    if hit is not None:
                        return hit
                    lx = len(x)
                    ok = (
                        lx >= _lo
                        and (_hi is None or lx <= _hi)
                        and (_rs(x) is not None)
                    )
                    if len(_m) >= 512:
                        _m.clear()
                    _m[x] = ok
                    return ok

                return _pat_leaf

            if akeys <= {"type", "minimum", "maximum"} and active.get(
                "type"
            ) in ("integer", "number"):
                is_int = active["type"] == "integer"
                lo = active.get("minimum")
                hi = active.get("maximum")

                def _num_leaf(
                    x: object, _int=is_int, _lo=lo, _hi=hi
                ) -> bool:
                    tx = type(x)
                    if tx is int:
                        pass
                    elif tx is float:
                        if _int and not x.is_integer():
                            return False
                    else:
                        if tx not in _LEAN_EXACT_JSON_TYPES_SET:
                            raise _LeanUnsupportedInstance
                        return False
                    if _lo is not None and x < _lo:
                        return False
                    if _hi is not None and x > _hi:
                        return False
                    return True

                return _num_leaf

            if akeys == {"oneOf"}:
                arms = active["oneOf"]
                ofns = tuple(_compile_sub(s) for s in arms)
                type_map: dict[type, object] = {}
                disjoint_ok = True
                for arm_s, arm_fn in zip(arms, ofns):
                    pts = _infer_lean_py_types(arm_s, root_defs)
                    if pts is None or any(pt in type_map for pt in pts):
                        disjoint_ok = False
                        break
                    for pt in pts:
                        type_map[pt] = arm_fn
                if disjoint_ok:
                    if len(arms) == 2 and type(None) in type_map:
                        resolved_arm0 = _lean_active_dict(
                            _resolve_lean_ref(arms[0], root_defs)
                        )
                        resolved_arm1 = _lean_active_dict(
                            _resolve_lean_ref(arms[1], root_defs)
                        )
                        if resolved_arm1 == {"type": "null"}:
                            non_null = ofns[0]
                        elif resolved_arm0 == {"type": "null"}:
                            non_null = ofns[1]
                        else:
                            non_null = None
                        if non_null is not None:

                            def _oneof_nullable(
                                x: object, _nn=non_null
                            ) -> bool:
                                return True if x is None else _nn(x)

                            _oneof_nullable._non_null_fn = non_null  # type: ignore[attr-defined]
                            return _oneof_nullable

                    def _oneof_pytype(x: object, _tm=type_map) -> bool:
                        fn = _tm.get(type(x))
                        if fn is not None:
                            return fn(x)  # type: ignore[misc]
                        return _lean_fail_or_unsupported(x)

                    return _oneof_pytype

                arm_infos = [_extract_lean_disc_tags(s, root_defs) for s in arms]
                if all(info is not None for info in arm_infos):
                    common_keys = set(arm_infos[0][0].keys())  # type: ignore[index]
                    for info in arm_infos[1:]:
                        common_keys &= set(info[0].keys())  # type: ignore[index]
                    for dk in sorted(common_keys):
                        tag_map: dict[str, object] = {}
                        tags_disjoint = True
                        for info, arm_fn in zip(arm_infos, ofns):
                            tset = info[0][dk]  # type: ignore[index]
                            if any(t in tag_map for t in tset):
                                tags_disjoint = False
                                break
                            for t in tset:
                                tag_map[t] = arm_fn
                        if tags_disjoint:

                            def _oneof_disc(
                                x: object, _dk=dk, _tm=tag_map
                            ) -> bool:
                                if type(x) is not dict:
                                    return _lean_fail_or_unsupported(x)
                                tag = x.get(_dk)
                                if type(tag) is str:
                                    fn = _tm.get(tag)
                                    if fn is not None:
                                        return fn(x)  # type: ignore[misc]
                                elif (
                                    tag is not None
                                    and type(tag) not in _LEAN_EXACT_JSON_TYPES_SET
                                ):
                                    raise _LeanUnsupportedInstance
                                return False

                            ref_tags = {}
                            for arm_s, info in zip(arms, arm_infos):
                                if type(arm_s) is dict and set(
                                    _lean_active_dict(arm_s).keys()
                                ) == {"$ref"}:
                                    ref_tags[arm_s["$ref"]] = info[0][dk]  # type: ignore[index]
                            _oneof_disc._disc_info = (dk, ref_tags)  # type: ignore[attr-defined]
                            return _oneof_disc

            if (
                active.get("type") == "object"
                and isinstance(active.get("additionalProperties"), dict)
                and akeys
                <= {
                    "type",
                    "maxProperties",
                    "propertyNames",
                    "properties",
                    "required",
                    "additionalProperties",
                }
            ):
                mp_lim = active.get("maxProperties")
                pn_fn = (
                    _compile_sub(active["propertyNames"])
                    if "propertyNames" in active
                    else None
                )
                ap_fn = _compile_sub(active["additionalProperties"])
                pm_map = active.get("properties") or {}
                p_compiled = {pk: _compile_sub(pv) for pk, pv in pm_map.items()}
                req_t = tuple(active.get("required") or ())

                if (
                    mp_lim is None
                    and pn_fn is None
                    and not req_t
                    and ap_fn is _lean_check_json_value
                    and len(p_compiled) == 1
                ):
                    pk0, pfn0 = next(iter(p_compiled.items()))

                    def _attr_map_obj(
                        x: object,
                        _pk0=pk0,
                        _pf0=pfn0,
                        _sc=_LEAN_SCALAR_EXACT_TYPES,
                        _jv=_lean_check_json_value,
                    ) -> bool:
                        if type(x) is not dict:
                            return _lean_fail_or_unsupported(x)
                        v0 = x.get(_pk0, _LEAN_MISSING)
                        if v0 is not _LEAN_MISSING and not _pf0(v0):
                            return False
                        for k, v in x.items():
                            if type(k) is not str:
                                raise _LeanUnsupportedInstance
                            if type(v) not in _sc and not _jv(v):
                                return False
                        return True

                    return _attr_map_obj

                def _map_obj(
                    x: object,
                    _mp=mp_lim,
                    _pn=pn_fn,
                    _ap=ap_fn,
                    _pc=p_compiled,
                    _rt=req_t,
                ) -> bool:
                    if type(x) is not dict:
                        return _lean_fail_or_unsupported(x)
                    if _mp is not None and len(x) > _mp:
                        return False
                    for rk in _rt:
                        if rk not in x:
                            return False
                    for k, v in x.items():
                        if _pn is not None:
                            if not _pn(k):
                                return False
                        elif type(k) is not str:
                            raise _LeanUnsupportedInstance
                        pfn = _pc.get(k)
                        if pfn is not None:
                            if not pfn(v):
                                return False
                        elif not _ap(v):
                            return False
                    return True

                _map_obj._ap_fn = ap_fn  # type: ignore[attr-defined]
                return _map_obj

            if (
                active.get("type") == "object"
                and active.get("additionalProperties") is False
                and isinstance(active.get("properties"), dict)
                and akeys
                <= {
                    "type",
                    "additionalProperties",
                    "properties",
                    "required",
                    "maxProperties",
                    "allOf",
                }
            ):
                pm = active["properties"]
                req_list = active.get("required") or []
                req_set = set(req_list)
                if not (req_set <= set(pm.keys())):
                    return _lean_fail_or_unsupported
                p_fns = {pk: _compile_sub(pv) for pk, pv in pm.items()}
                req_pairs = tuple((rk, p_fns[rk]) for rk in req_list)
                opt_pairs = tuple(
                    (ok, p_fns[ok]) for ok in pm if ok not in req_set
                )
                n_req = len(req_pairs)
                n_max = (
                    min(len(pm), active["maxProperties"])
                    if "maxProperties" in active
                    else len(pm)
                )
                allof_fn = (
                    _compile_lean_allof_rules(
                        active["allOf"],
                        _compile_sub,
                        root_defs,
                        {rk: p_fns[rk] for rk in req_list},
                    )
                    if "allOf" in active
                    else None
                )
                jit_state: list[object] = [0, None]

                def _build_closed_obj_jit(for_array: bool = False):
                    env: dict[str, object] = {
                        "_dict": dict,
                        "_list": list,
                        "_str": str,
                        "_int": int,
                        "_float": float,
                        "_bool": bool,
                        "_len": len,
                        "_KeyError": KeyError,
                        "_MISSING": _LEAN_MISSING,
                        "_fail": _lean_fail_or_unsupported,
                        "_EXACT": _LEAN_EXACT_JSON_TYPES_SET,
                        "_Unsupported": _LeanUnsupportedInstance,
                    }
                    idx_box = [0]
                    lines: list[str] = []
                    if for_array:
                        lines.append("def _jit_arr(arr):")
                        lines.append("    for x in arr:")
                        ind = "        "
                    else:
                        lines.append("def _jit_obj(x):")
                        ind = "    "
                    lines.append(f"{ind}if type(x) is not _dict:")
                    lines.append(f"{ind}    return _fail(x)")
                    lines.append(f"{ind}_nx = _len(x)")
                    if not opt_pairs and n_max == n_req:
                        lines.append(f"{ind}if _nx != {n_req}:")
                        lines.append(f"{ind}    return False")
                    else:
                        lines.append(f"{ind}if _nx < {n_req} or _nx > {n_max}:")
                        lines.append(f"{ind}    return False")
                    if req_pairs:
                        lines.append(f"{ind}try:")
                        tind = ind + "    "
                        for ri, (rk, _rfn) in enumerate(req_pairs):
                            kn = f"_rk{ri}"
                            env[kn] = rk
                            lines.append(f"{tind}_v{ri} = x[{kn}]")
                        lines.append(f"{ind}except _KeyError:")
                        lines.append(f"{ind}    return False")
                        for ri, (rk, rfn) in enumerate(req_pairs):
                            lines.extend(
                                _emit_lean_jit_check(
                                    pm[rk],
                                    root_defs,
                                    rfn,
                                    env,
                                    idx_box,
                                    ind,
                                    f"_v{ri}",
                                )
                            )
                    if opt_pairs:
                        lines.append(f"{ind}_m = {n_req}")
                        lines.append(f"{ind}if _nx > _m:")
                        for oi, (ok, ofn) in enumerate(opt_pairs):
                            okn = f"_ok{oi}"
                            env[okn] = ok
                            lines.append(
                                f"{ind}    val = x.get({okn}, _MISSING)"
                            )
                            lines.append(f"{ind}    if val is not _MISSING:")
                            lines.extend(
                                _emit_lean_jit_check(
                                    pm[ok],
                                    root_defs,
                                    ofn,
                                    env,
                                    idx_box,
                                    ind + "        ",
                                    "val",
                                )
                            )
                            lines.append(f"{ind}        _m += 1")
                        lines.append(f"{ind}    if _m != _nx:")
                        lines.append(f"{ind}        for _k in x:")
                        lines.append(f"{ind}            if type(_k) is not _str:")
                        lines.append(
                            f"{ind}                raise _Unsupported"
                        )
                        lines.append(f"{ind}        return False")
                    if allof_fn is not None:
                        env["_allof"] = allof_fn
                        lines.append(f"{ind}if not _allof(x):")
                        lines.append(f"{ind}    return False")
                    lines.append("    return True")
                    src = "\n".join(lines)
                    exec(compile(src, "<lean_jit>", "exec"), env)
                    return env["_jit_arr" if for_array else "_jit_obj"]

                def _closed_obj(
                    x: object,
                    _rp=req_pairs,
                    _op=opt_pairs,
                    _nr=n_req,
                    _nm=n_max,
                    _af=allof_fn,
                    _js=jit_state,
                ) -> bool:
                    jfn = _js[1]
                    if jfn is not None:
                        return jfn(x)  # type: ignore[misc]
                    cnt = _js[0] + 1  # type: ignore[operator]
                    _js[0] = cnt
                    if cnt >= 64:
                        jfn = _build_closed_obj_jit(for_array=False)
                        _js[1] = jfn
                        return jfn(x)  # type: ignore[misc]
                    if type(x) is not dict:
                        return _lean_fail_or_unsupported(x)
                    nx = len(x)
                    if nx < _nr or nx > _nm:
                        return False
                    for rk, rfn in _rp:
                        val = x.get(rk, _LEAN_MISSING)
                        if val is _LEAN_MISSING or not rfn(val):
                            return False
                    if nx > _nr:
                        matched = _nr
                        for ok, ofn in _op:
                            val = x.get(ok, _LEAN_MISSING)
                            if val is not _LEAN_MISSING:
                                if not ofn(val):
                                    return False
                                matched += 1
                                if matched == nx:
                                    break
                        if matched != nx:
                            for k in x:
                                if type(k) is not str:
                                    raise _LeanUnsupportedInstance
                            return False
                    if _af is not None and not _af(x):
                        return False
                    return True

                _closed_obj._build_array_jit = lambda: _build_closed_obj_jit(  # type: ignore[attr-defined]
                    for_array=True
                )
                _closed_obj._p_fns = p_fns  # type: ignore[attr-defined]
                _closed_obj._jit_state = jit_state  # type: ignore[attr-defined]
                return _closed_obj

            if (
                akeys <= {"type", "minItems", "items"}
                and active.get("type") == "array"
                and "items" in active
            ):
                mi = active.get("minItems", 0)
                ifn = _compile_sub(active["items"])
                arr_jit_box: list[object] = [None]
                build_arr_jit = getattr(ifn, "_build_array_jit", None)

                def _arr_fn(
                    x: object,
                    _mi=mi,
                    _ifn=ifn,
                    _jb=arr_jit_box,
                    _baj=build_arr_jit,
                ) -> bool:
                    if type(x) is not list:
                        return _lean_fail_or_unsupported(x)
                    nx = len(x)
                    if nx < _mi:
                        return False
                    if _baj is not None and nx >= 64:
                        aj = _jb[0]
                        if aj is None:
                            aj = _baj()
                            _jb[0] = aj
                        return aj(x)  # type: ignore[misc]
                    for el in x:
                        if not _ifn(el):
                            return False
                    return True

                _arr_fn._item_fn = ifn  # type: ignore[attr-defined]
                return _arr_fn

            if akeys == {"properties"} and len(active["properties"]) == 1:
                pk0, pv0 = next(iter(active["properties"].items()))
                pfn0 = _compile_sub(pv0)

                def _single_prop(x: object, _k=pk0, _f=pfn0) -> bool:
                    if type(x) is not dict:
                        return _lean_true_or_unsupported(x)
                    v = x.get(_k, _LEAN_MISSING)
                    return True if v is _LEAN_MISSING else _f(v)

                return _single_prop

        checks = []
        if "$ref" in node:
            slot = def_slots[node["$ref"][8:]]
            checks.append(
                slot[0]
                if (allow_specialize and slot[0] is not None)
                else (lambda x, _s=slot: _s[0](x))
            )
        if "type" in node:
            tv = node["type"]
            if type(tv) is str:
                checks.append(
                    lambda x, _t=tv: _lean_matches_single_type(x, type(x), _t)
                )
            else:
                tt = tuple(tv)
                checks.append(
                    lambda x, _tt=tt: any(
                        _lean_matches_single_type(x, type(x), t) for t in _tt
                    )
                )
        if "const" in node:
            cv = node["const"]
            if type(cv) is str:
                checks.append(lambda x, _c=cv: type(x) is str and x == _c)
            elif cv is None:
                checks.append(lambda x: x is None)
            elif type(cv) is bool:
                checks.append(lambda x, _c=cv: x is _c)
            else:
                checks.append(lambda x, _c=cv: _lean_json_equal(x, _c))
        if "enum" in node:
            ev = tuple(node["enum"])
            if all(type(e) is str for e in ev):
                eset = frozenset(ev)
                checks.append(lambda x, _es=eset: type(x) is str and x in _es)
            else:
                checks.append(
                    lambda x, _ev=ev: any(_lean_json_equal(x, e) for e in _ev)
                )
        if "pattern" in node:
            rx_s = re.compile(node["pattern"]).search
            checks.append(
                lambda x, _rs=rx_s: (type(x) is not str) or (_rs(x) is not None)
            )
        if "minLength" in node:
            ml = node["minLength"]
            checks.append(lambda x, _n=ml: (type(x) is not str) or len(x) >= _n)
        if "maxLength" in node:
            xl = node["maxLength"]
            checks.append(lambda x, _n=xl: (type(x) is not str) or len(x) <= _n)
        if "minimum" in node:
            lo = node["minimum"]
            checks.append(
                lambda x, _lo=lo: (type(x) not in (int, float))
                or not (x < _lo)
            )
        if "maximum" in node:
            hi = node["maximum"]
            checks.append(
                lambda x, _hi=hi: (type(x) not in (int, float))
                or not (x > _hi)
            )
        if "minItems" in node:
            mi = node["minItems"]
            checks.append(lambda x, _n=mi: (type(x) is not list) or len(x) >= _n)
        if "items" in node:
            ifn = _compile_sub(node["items"])
            checks.append(
                lambda x, _ifn=ifn: (type(x) is not list)
                or all(_ifn(el) for el in x)
            )
        if "contains" in node:
            c_sub = _lean_active_dict(node["contains"]) if type(node["contains"]) is dict else node["contains"]
            c_props = c_sub.get("properties") if type(c_sub) is dict else None
            c_req = c_sub.get("required") if type(c_sub) is dict else None
            if (
                allow_specialize
                and type(c_sub) is dict
                and c_sub.get("type") == "object"
                and set(c_sub.keys()) <= {"type", "properties", "required"}
                and type(c_props) is dict
                and len(c_props) == 1
                and c_req == list(c_props.keys())
            ):
                ck, cpv = next(iter(c_props.items()))
                cpv_act = _lean_active_dict(cpv) if type(cpv) is dict else cpv
                if (
                    type(cpv_act) is dict
                    and _lean_type_permits_string(cpv_act)
                    and (
                        (
                            "const" in cpv_act
                            and type(cpv_act["const"]) is str
                            and set(cpv_act.keys()) <= {"type", "const"}
                        )
                        or (
                            "enum" in cpv_act
                            and all(type(e) is str for e in cpv_act["enum"])
                            and set(cpv_act.keys()) <= {"type", "enum"}
                        )
                    )
                ):
                    c_set = (
                        frozenset((cpv_act["const"],))
                        if "const" in cpv_act
                        else frozenset(cpv_act["enum"])
                    )

                    def _chk_cont(x: object, _k=ck, _cs=c_set) -> bool:
                        if type(x) is not list:
                            if type(x) not in _LEAN_EXACT_JSON_TYPES_SET:
                                raise _LeanUnsupportedInstance
                            return True
                        matched = False
                        for el in x:
                            tel = type(el)
                            if tel not in _LEAN_EXACT_JSON_TYPES_SET:
                                raise _LeanUnsupportedInstance
                            if tel is dict:
                                v = el.get(_k, _LEAN_MISSING)
                                if v is not _LEAN_MISSING:
                                    if type(v) is str:
                                        if v in _cs:
                                            matched = True
                                    elif type(v) not in _LEAN_EXACT_JSON_TYPES_SET:
                                        raise _LeanUnsupportedInstance
                        return matched

                    checks.append(_chk_cont)
                else:
                    cfn = _compile_sub(node["contains"])
                    checks.append(
                        lambda x, _cfn=cfn: (type(x) is not list)
                        or any(_cfn(el) for el in x)
                    )
            else:
                cfn = _compile_sub(node["contains"])
                checks.append(
                    lambda x, _cfn=cfn: (type(x) is not list)
                    or any(_cfn(el) for el in x)
                )
        if "maxProperties" in node:
            mp = node["maxProperties"]
            checks.append(lambda x, _n=mp: (type(x) is not dict) or len(x) <= _n)
        if "propertyNames" in node:
            pn_fn = _compile_sub(node["propertyNames"])
            checks.append(
                lambda x, _pf=pn_fn: (type(x) is not dict)
                or all(_pf(k) for k in x)
            )
        if "required" in node:
            req_t = tuple(node["required"])
            checks.append(
                lambda x, _rt=req_t: (type(x) is not dict)
                or all(rk in x for rk in _rt)
            )
        pm = node.get("properties")
        ap = node.get("additionalProperties", True)
        if isinstance(pm, dict) and pm:
            p_pairs = tuple((pk, _compile_sub(pv)) for pk, pv in pm.items())
            p_keys = frozenset(pm.keys())

            def _chk_props(x: object, _pp=p_pairs) -> bool:
                if type(x) is not dict:
                    return True
                for pk, pfn in _pp:
                    if pk in x and not pfn(x[pk]):
                        return False
                return True

            checks.append(_chk_props)
        else:
            p_keys = frozenset()
        if ap is False:
            checks.append(
                lambda x, _pk=p_keys: (type(x) is not dict) or (x.keys() <= _pk)
            )
        elif isinstance(ap, dict):
            ap_fn = _compile_sub(ap)
            checks.append(
                lambda x, _pk=p_keys, _af=ap_fn: (type(x) is not dict)
                or all(_af(v) for k, v in x.items() if k not in _pk)
            )
        if "allOf" in node:
            if allow_specialize:
                checks.append(
                    _compile_lean_allof_rules(
                        node["allOf"], _compile_sub, root_defs
                    )
                )
            else:
                afns = tuple(_compile_sub(s) for s in node["allOf"])
                checks.append(lambda x, _af=afns: all(f(x) for f in _af))
        if "if" in node and "then" in node:
            if_fn = _compile_sub(node["if"])
            th_fn = _compile_sub(node["then"])
            checks.append(
                lambda x, _i=if_fn, _t=th_fn: (not _i(x)) or _t(x)
            )
        if "oneOf" in node:
            ofns = tuple(_compile_sub(s) for s in node["oneOf"])

            def _chk_oneof(x: object, _of=ofns) -> bool:
                hits = 0
                for f in _of:
                    if f(x):
                        hits += 1
                        if hits > 1:
                            return False
                return hits == 1

            checks.append(_chk_oneof)
        if "not" in node:
            nfn = _compile_sub(node["not"])
            checks.append(lambda x, _nf=nfn: not _nf(x))

        ct = tuple(checks)

        def _node_fn(x: object, _ct=ct) -> bool:
            if type(x) not in _LEAN_EXACT_JSON_TYPES_SET:
                raise _LeanUnsupportedInstance
            for fn in _ct:
                if not fn(x):
                    return False
            return True

        return _node_fn

    if allow_specialize:
        for dn, dnode in root_defs.items():
            if _is_lean_canonical_json_value_def(dnode, dn):
                def_slots[dn][0] = _lean_check_json_value
    for dn, dnode in root_defs.items():
        if def_slots[dn][0] is None:
            def_slots[dn][0] = _compile_sub(dnode)
    return _compile_sub(schema)


def _try_compile_lean_core_schema(
    schema: object, *, _raw_digest: str | None = None
):
    """Compile a compact Draft 2020-12 schema into a real validator closure without loading _fast_schema_ext."""
    prevalidated = (
        _raw_digest is not None
        and _lru_get(_LEAN_VALIDATED_SCHEMA_X_INFO, _raw_digest)
        is not _UNCOMPILED
    )
    if not prevalidated:
        has_x_out = [False]
        if not _try_lean_is_valid_schema(
            schema, is_root=True, _has_x_out=has_x_out
        ):
            return None
        if _raw_digest is not None:
            _lru_put(
                _LEAN_VALIDATED_SCHEMA_X_INFO,
                _raw_digest,
                has_x_out[0],
                _MAX_PASSED_SCHEMA_DIGESTS,
            )
    assert isinstance(schema, dict)
    allow_specialize = (
        _lean_matches_single_type is _DEFAULT_LEAN_MATCHES_SINGLE_TYPE
    )
    fast_root = _compile_lean_core_body(
        schema, allow_specialize=allow_specialize
    )
    if not allow_specialize:
        fast_root._is_lean_core = True  # type: ignore[attr-defined]
        return fast_root

    unspec_box: list[object] = [None]

    def _root_entry(x: object, _fr=fast_root, _ub=unspec_box) -> bool:
        if _lean_matches_single_type is _DEFAULT_LEAN_MATCHES_SINGLE_TYPE:
            return _fr(x)
        fb = _ub[0]
        if fb is None:
            fb = _compile_lean_core_body(schema, allow_specialize=False)
            _ub[0] = fb
        return fb(x)  # type: ignore[misc]

    _root_entry._is_lean_core = True  # type: ignore[attr-defined]
    return _root_entry


def _can_use_lean_schema_fastpath() -> bool:
    return (
        _SCHEMA_EXT_MOD is None
        and _fast_is_valid_draft202012_schema
        is _DEFAULT_FAST_IS_VALID_DRAFT202012_SCHEMA
        and _prune_valid_subschemas is _DEFAULT_PRUNE_VALID_SUBSCHEMAS
        and _run_stock_check_schema is _DEFAULT_RUN_STOCK_CHECK_SCHEMA
        and _strip_x_metadata is _DEFAULT_STRIP_X_METADATA
        and _compile_fast_draft202012 is _DEFAULT_COMPILE_FAST_DRAFT202012
        and "Draft202012Validator" not in _CORE_MODULE.__dict__
    )


def _fast_check_schema(
    schema: object, *, _raw_digest: str | None = None
) -> None:
    if _can_use_lean_schema_fastpath():
        has_x_out = [False]
        if _try_lean_is_valid_schema(
            schema, is_root=True, _has_x_out=has_x_out
        ):
            if _raw_digest is not None:
                _lru_put(
                    _LEAN_VALIDATED_SCHEMA_X_INFO,
                    _raw_digest,
                    has_x_out[0],
                    _MAX_PASSED_SCHEMA_DIGESTS,
                )
            return
    _load_schema_ext()._fast_check_schema(schema)


_DEFAULT_FAST_CHECK_SCHEMA = _fast_check_schema


def _check_num_array(x: object) -> bool:
    return _load_schema_ext()._check_num_array(x)


def _classify_pattern_for_router(pat: str) -> tuple[str, object, bool]:
    return _load_schema_ext()._classify_pattern_for_router(pat)


def _compile_fast_draft202012(*args, **kwargs):
    return _load_schema_ext()._compile_fast_draft202012(*args, **kwargs)


_DEFAULT_COMPILE_FAST_DRAFT202012 = _compile_fast_draft202012


def _compile_schema_localizer(*args, **kwargs):
    return _load_schema_ext()._compile_schema_localizer(*args, **kwargs)


def _can_safely_strip_x_metadata(schema: object) -> bool:
    return _load_schema_ext()._can_safely_strip_x_metadata(schema)


def _strip_x_metadata_inner(node: object) -> object:
    return _load_schema_ext()._strip_x_metadata_inner(node)


def _strip_x_metadata(node: object) -> object:
    return _load_schema_ext()._strip_x_metadata(node)


_DEFAULT_STRIP_X_METADATA = _strip_x_metadata


def _validation_schema_digest(
    schema: object, raw_digest: str | None = None
) -> str | None:
    if raw_digest is not None:
        cached = _lru_get(_RAW_TO_VALIDATION_SCHEMA_DIGESTS, raw_digest)
        if cached is not _UNCOMPILED:
            return cached  # type: ignore[return-value]
    if _can_use_lean_schema_fastpath():
        cached_x = (
            _lru_get(_LEAN_VALIDATED_SCHEMA_X_INFO, raw_digest)
            if raw_digest is not None
            else _UNCOMPILED
        )
        if cached_x is not _UNCOMPILED:
            has_x_keys = bool(cached_x)
            lean_ok = True
        else:
            has_x_out = [False]
            lean_ok = _try_lean_is_valid_schema(
                schema, is_root=True, _has_x_out=has_x_out
            )
            has_x_keys = has_x_out[0]
            if lean_ok and raw_digest is not None:
                _lru_put(
                    _LEAN_VALIDATED_SCHEMA_X_INFO,
                    raw_digest,
                    has_x_keys,
                    _MAX_PASSED_SCHEMA_DIGESTS,
                )
        if lean_ok:
            stripped = _lean_strip_x(schema) if has_x_keys else schema
            canonical = json.dumps(
                stripped,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            digest = hashlib.sha256(canonical).hexdigest()
            if raw_digest is not None:
                _lru_put(
                    _RAW_TO_VALIDATION_SCHEMA_DIGESTS,
                    raw_digest,
                    digest,
                    _MAX_PASSED_SCHEMA_DIGESTS,
                )
            return digest
    return _load_schema_ext()._compute_validation_schema_digest(
        schema, raw_digest=raw_digest
    )


class _FastDraft202012Validator:
    """Fast local Draft 2020-12 validator with offline ``jsonschema`` fallback."""

    __slots__ = ("schema", "_fast_fn", "_fallback_validator", "_localizer")

    def __init__(self, schema: object, _compiled_fn: object = _UNCOMPILED) -> None:
        self.schema = schema
        if _compiled_fn is _UNCOMPILED:
            try:
                lean_fn = (
                    _try_compile_lean_core_schema(schema)
                    if _can_use_lean_schema_fastpath()
                    else None
                )
                self._fast_fn = (
                    lean_fn
                    if lean_fn is not None
                    else _compile_fast_draft202012(schema)
                )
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
            except _LeanUnsupportedInstance:
                try:
                    fn = _compile_fast_draft202012(self.schema)
                except RecursionError:
                    fn = None
                self._fast_fn = fn
                if fn is not None:
                    try:
                        return bool(fn(instance))
                    except (RecursionError, ArithmeticError, ValueError, TypeError):
                        pass
            except (RecursionError, ArithmeticError, ValueError, TypeError):
                pass
        return self._get_fallback().is_valid(instance)

    def iter_errors(self, instance: object):
        fn = self._fast_fn
        if fn is not None:
            try:
                if fn(instance):
                    return iter(())
            except _LeanUnsupportedInstance:
                try:
                    fn = _compile_fast_draft202012(self.schema)
                except RecursionError:
                    fn = None
                self._fast_fn = fn
                if fn is not None:
                    try:
                        if fn(instance):
                            return iter(())
                    except (RecursionError, ArithmeticError, ValueError, TypeError):
                        pass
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
        lean_fn = (
            _try_compile_lean_core_schema(schema, _raw_digest=raw_digest)
            if _can_use_lean_schema_fastpath()
            else None
        )
        if lean_fn is not None:
            cached_fn = lean_fn
        else:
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
    schema: object = _UNCOMPILED
    try:
        schema_bytes = _ctx_read_bytes(schema_path)
        schema_raw_hash = hashlib.sha256(schema_bytes).digest()
        schema_digest = schema_raw_hash.hex()
        active_ctx = _get_active_vfs_ctx()
        if active_ctx is not None:
            active_ctx.sha256_by_path[schema_path] = schema_digest
        schema_prepassed = (
            json.loads is _STDLIB_JSON_LOADS
            and _lru_contains(_PASSED_SCHEMA_DIGESTS, schema_digest)
        )
        cached_val_d = (
            _lru_get(_RAW_TO_VALIDATION_SCHEMA_DIGESTS, schema_digest)
            if schema_prepassed
            else _UNCOMPILED
        )
        if not schema_prepassed or cached_val_d is _UNCOMPILED:
            cached_schema = (
                _lru_get(_PASSED_SCHEMA_JSON, schema_digest)
                if json.loads is _STDLIB_JSON_LOADS
                else _UNCOMPILED
            )
            schema = (
                cached_schema
                if cached_schema is not _UNCOMPILED
                else json.loads(schema_bytes)
            )
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"Doctor v2 schema is unreadable: {exc}")
        return
    if not schema_prepassed:
        if not _lru_contains(_PASSED_SCHEMA_DIGESTS, schema_digest):
            try:
                if _fast_check_schema is _DEFAULT_FAST_CHECK_SCHEMA:
                    _fast_check_schema(schema, _raw_digest=schema_digest)
                else:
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
    elif cached_val_d is not _UNCOMPILED:
        val_digest = str(cached_val_d)
    else:
        val_digest = _validation_schema_digest(schema, raw_digest=schema_digest) or schema_digest

    doc_dir_str = os.fspath(DOCTOR_CONTRACT_DIR)
    doc_rel_str = str(DOCTOR_CONTRACT_DIR.relative_to(ROOT))
    doc_rel_prefix = "" if doc_rel_str == "." else f"{doc_rel_str}{os.sep}"

    allow_default_boundary_fastpath = (
        validate_public_doctor_boundary is _DEFAULT_VALIDATE_PUBLIC_DOCTOR_BOUNDARY
    )
    allow_checks_donor_fastpath = False
    allow_boundary_seam_fastpath = False
    doctor_schema_ready = False

    def _ensure_doctor_schema() -> object:
        nonlocal schema, doctor_schema_ready, allow_checks_donor_fastpath, allow_boundary_seam_fastpath
        if not doctor_schema_ready:
            if schema is _UNCOMPILED:
                cached_s = (
                    _lru_get(_PASSED_SCHEMA_JSON, schema_digest)
                    if json.loads is _STDLIB_JSON_LOADS
                    else _UNCOMPILED
                )
                schema = (
                    cached_s
                    if cached_s is not _UNCOMPILED
                    else json.loads(schema_bytes)
                )
            allow_checks_donor_fastpath = (
                json.loads is _STDLIB_JSON_LOADS
                and validate_doctor_result_semantics
                is _DEFAULT_VALIDATE_DOCTOR_RESULT_SEMANTICS
                and isinstance(schema, dict)
                and _schema_allows_doctor_v2_checks_fastpath(schema)
            )
            allow_boundary_seam_fastpath = (
                allow_checks_donor_fastpath
                and allow_default_boundary_fastpath
                and STALE_DOCTOR_PHRASES is _DEFAULT_STALE_DOCTOR_PHRASES
                and INTERNAL_DOCTOR_TERMS is _DEFAULT_INTERNAL_DOCTOR_TERMS
            )
            doctor_schema_ready = True
        return schema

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

    def _run_doctor_boundary_on_raw(
        raw_data: bytes, raw_len: int, raw_hash: bytes, rel_label: str
    ) -> bool:
        b_before = len(errors)
        if (
            allow_default_boundary_fastpath
            and STALE_DOCTOR_PHRASES is _DEFAULT_STALE_DOCTOR_PHRASES
            and INTERNAL_DOCTOR_TERMS is _DEFAULT_INTERNAL_DOCTOR_TERMS
        ):
            if raw_data.isascii():
                sufs = _compute_public_doctor_boundary_from_bytes(raw_data)
                if raw_len <= _MAX_CACHED_MARKDOWN_CHARS:
                    b_key_store = (raw_len, True, raw_hash[:16])
                    with b_cache_lock:
                        b_cache._misses += 1
                        b_cache_data[b_key_store] = sufs
                        b_cache_data.move_to_end(b_key_store)
                        while len(b_cache_data) > b_cache_max:
                            b_cache_data.popitem(last=False)
                for suf in sufs:
                    errors.append(f"{rel_label}: {suf}")
                return len(errors) == b_before
            dec_large: str | None = None
            if (
                raw_len > _MAX_CACHED_MARKDOWN_CHARS * 4
                and (b"\xaa" not in raw_data or b"\xe2\x84\xaa" not in raw_data)
                and (b"\xb0" not in raw_data or b"\xc4\xb0" not in raw_data)
            ):
                mv_u = memoryview(raw_data)
                pos_u = 0
                while pos_u < raw_len:
                    end_u = pos_u + 65536
                    if end_u >= raw_len:
                        end_u = raw_len
                    else:
                        while end_u < raw_len and (raw_data[end_u] & 0xC0) == 0x80:
                            end_u += 1
                    bytes(mv_u[pos_u:end_u]).decode("utf-8")
                    pos_u = end_u
                sufs = _compute_public_doctor_boundary_from_bytes(raw_data)
                for suf in sufs:
                    errors.append(f"{rel_label}: {suf}")
                return len(errors) == b_before
            dec = raw_data.decode("utf-8") if dec_large is None else dec_large
            if len(dec) > _MAX_CACHED_MARKDOWN_CHARS:
                sufs = _compute_public_doctor_boundary_from_bytes(raw_data, dec)
                del dec
                for suf in sufs:
                    errors.append(f"{rel_label}: {suf}")
                return len(errors) == b_before
            d_key_na = (len(dec), raw_len == len(dec), raw_hash[:16])
            validate_public_doctor_boundary(
                dec, errors, rel_label, _digest_key=d_key_na
            )
            return len(errors) == b_before
        dec_fb = raw_data.decode("utf-8")
        d_key_fb = (
            (len(dec_fb), raw_len == len(dec_fb), raw_hash[:16])
            if len(dec_fb) <= _MAX_CACHED_MARKDOWN_CHARS
            else None
        )
        validate_public_doctor_boundary(
            dec_fb, errors, rel_label, _digest_key=d_key_fb
        )
        return len(errors) == b_before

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
                        _run_doctor_boundary_on_raw(
                            raw_data, raw_len, raw_hash, rel_label
                        )
                else:
                    is_post_loop = fname in _POST_LOOP_DOCTOR_FIXTURES
                    fixture_digest = raw_hash.hex()
                    if is_post_loop:
                        fixture_digests[fname] = fixture_digest
                    pair_key = (val_digest, fixture_digest)
                    already_passed = (
                        json.loads is _STDLIB_JSON_LOADS
                        and validate_doctor_result_semantics
                        is _DEFAULT_VALIDATE_DOCTOR_RESULT_SEMANTICS
                        and _fixture_digest_contains(pair_key)
                    )
                    if already_passed and not is_post_loop:
                        if not boundary_done:
                            _run_doctor_boundary_on_raw(
                                raw_data, raw_len, raw_hash, rel_label
                            )
                    else:
                        t_idx = -1
                        c_end_idx = raw_len
                        fp_key: tuple[int, bytes, bytes, bytes] | None = None
                        if (
                            not already_passed
                            and not is_post_loop
                            and raw_len >= 384
                        ):
                            _ensure_doctor_schema()
                            if allow_checks_donor_fastpath:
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
                                        boundary_clean = (
                                            _run_doctor_boundary_on_raw(
                                                raw_data,
                                                raw_len,
                                                raw_hash,
                                                rel_label,
                                            )
                                        )
                                        boundary_done = True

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
                                        boundary_clean = (
                                            _run_doctor_boundary_on_raw(
                                                raw_data,
                                                raw_len,
                                                raw_hash,
                                                rel_label,
                                            )
                                        )
                                        boundary_done = True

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
                                boundary_clean = _run_doctor_boundary_on_raw(
                                    raw_data, raw_len, raw_hash, rel_label
                                )
                                boundary_done = True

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
                                            _ensure_doctor_schema(),
                                            raw_digest=schema_digest,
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
        if not (
            json.loads is _STDLIB_JSON_LOADS
            and _fixture_digest_contains(fwd_key)
        ):
            if validator is None:
                validator = _get_fast_validator(
                    _ensure_doctor_schema(), raw_digest=schema_digest
                )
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
_V2_TRACE_ID_RE = _LazyRegex(r"[0-9a-f]{32}")
_V2_SPAN_ID_RE = _LazyRegex(r"[0-9a-f]{16}")
_V2_UINT64_STR_RE = _LazyRegex(r"0|[1-9][0-9]*")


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
        cached_schema = (
            _lru_get(_PASSED_SCHEMA_JSON, actual_digest)
            if json.loads is _STDLIB_JSON_LOADS
            else _UNCOMPILED
        )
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
            if _fast_check_schema is _DEFAULT_FAST_CHECK_SCHEMA:
                _fast_check_schema(schema, _raw_digest=actual_digest)
            else:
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
    fast_v2_span_kinds: frozenset[str] | None = None
    allow_v2_mid_attr_fastpath = False
    v2_donor_flags_ready = False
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
        already_passed = (
            json.loads is _STDLIB_JSON_LOADS
            and _fixture_digest_contains(pair_key)
        )
        if already_passed and manifest_sv == 2 and not is_post_loop:
            continue

        t_idx = -1
        a_idx = -1
        fp_key: tuple[int, bytes, bytes, bytes] | None = None
        f_len = len(fixture_bytes)
        if not already_passed and f_len >= 1024 and not v2_donor_flags_ready:
            fast_v2_span_kinds = (
                _schema_allows_v2_prefix_tail_fastpath(schema)
                if (manifest_sv == 2 and json.loads is _STDLIB_JSON_LOADS)
                else None
            )
            allow_v2_mid_attr_fastpath = (
                fast_v2_span_kinds is not None
                and _schema_allows_v2_middle_attr_fastpath(schema)
            )
            v2_donor_flags_ready = True
        if not already_passed and fast_v2_span_kinds is not None and f_len >= 1024:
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


_POTENTIAL_OUTSIDE_LINK_BYTES_RE = _LazyRegex(
    rb"\.\.|%|\\|\]:|(?<![A-Za-z])[A-Za-z]:/|[\x00- (<>\x80-\xff]/"
)
_UNICODE_TO_ASCII_CF_BYTES_RE = _LazyRegex(
    rb"\xc4[\xb0\xb1]|\xc5\xbf|\xe2\x84\xaa"
)
_INLINE_ABS_WS_OR_DRV_BYTES_RE = re.compile(
    rb"\]\((?:[ \t]*+(?:\r\n?|\n)[ \t]*+|[ \t]++)?<?(?:/|[A-Za-z]:/)"
)
_INLINE_ABS_WS_DRV_OR_BS_BYTES_RE = re.compile(
    rb"\]\((?:[ \t]*+(?:\r\n?|\n)[ \t]*+|[ \t]++)?(?:<?(?:/|[A-Za-z]:/)|[^\x00- \x7f\\]*+\\)"
)


@functools.lru_cache(maxsize=32)
def _slash_dd_chain_bytes_re(extra_slashes: int) -> re.Pattern[bytes]:
    pat = rb"/\.\.(?=[/)#?\x00- \x7f]|$)"
    if extra_slashes > 1:
        step = rb"[^\x00- \x7f]*/\.\.(?=[/)#?\x00- \x7f]|$)"
        if extra_slashes <= 8:
            pat += step * (extra_slashes - 1)
        else:
            pat += (
                rb"(?:"
                + step
                + rb"){"
                + str(extra_slashes - 1).encode("ascii")
                + rb"}"
            )
    return re.compile(pat)


@functools.lru_cache(maxsize=32)
def _inline_dotdot_depth_bytes_re(need: int) -> re.Pattern[bytes]:
    seg_not_dd = rb"(?!\.\.(?:[/)#?\x00- \x7f]|$))[^\x00- \x7f/]*+"
    base = (
        rb"\]\([ \t]*+(?:(?:\r\n?|\n)[ \t]*+)?"
        rb"(?:" + seg_not_dd + rb"/)*+\.\.(?=[/)#?\x00- \x7f]|$)"
    )
    if need <= 1:
        return re.compile(base)
    return re.compile(
        base
        + rb"(?:(?:/"
        + seg_not_dd
        + rb")*+/\.\.(?=[/)#?\x00- \x7f]|$)){"
        + str(need - 1).encode("ascii")
        + rb"}"
    )


def _raw_md_may_have_outside_link(
    raw: bytes,
    sym_basenames_bytes: tuple[bytes, ...] = (),
    sym_has_non_ascii: bool = False,
    *,
    depth: int = 0,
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
    if b"%" in raw:
        return True
    has_colon = b":" in raw
    if has_colon and b"]:" in raw:
        return True
    has_dd = b".." in raw
    has_bs = b"\\" in raw
    if b"<" in raw and (has_dd or has_bs or has_colon or b"</" in raw):
        return True
    if has_bs:
        if _INLINE_ABS_WS_DRV_OR_BS_BYTES_RE.search(raw) is not None:
            return True
    elif (has_colon or b"/" in raw) and (
        _INLINE_ABS_WS_OR_DRV_BYTES_RE.search(raw) is not None
    ):
        return True
    if has_dd:
        need = depth + 1
        if need <= 1:
            if _inline_dotdot_depth_bytes_re(1).search(raw) is not None:
                return True
        elif (
            _slash_dd_chain_bytes_re(need - 1).search(raw) is not None
            and _inline_dotdot_depth_bytes_re(need).search(raw) is not None
        ):
            return True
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
                raw,
                sym_basenames_bytes,
                sym_has_non_ascii,
                depth=0 if symlink_rel_paths else rel_posix.count("/"),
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
            if (
                not entry.is_symlink()
                and entry.is_dir(follow_symlinks=False)
                and _is_regular_file_no_follow(f"{entry.path}/SKILL.md")
            ):
                names.append(entry.name)
    names.sort()
    return names


_DEFAULT_STANDALONE_SKILLS = standalone_skills


def validate_standalone_boundaries(errors: list[str]) -> None:
    ctx = _get_active_vfs_ctx()
    if ctx is not None:
        for sym_name in ctx.standalone_symlink_names:
            errors.append(
                f"skills/{sym_name}: standalone skill entries under skills/ must not be symlinks"
            )
        sep = os.sep
        vfs_str_map = ctx.vfs_by_root_str
        for s_name, dir_str, resolved_str in ctx._standalone_dir_entry_strs:
            v_hit = vfs_str_map.get(resolved_str)
            if v_hit is not None:
                if v_hit.manifest_is_symlink:
                    errors.append(
                        f"skills/{s_name}/SKILL.md: SKILL.md must be a regular file, not a symlink"
                    )
            else:
                m_path = f"{dir_str}{sep}SKILL.md"
                try:
                    m_lst = os.lstat(m_path)
                except OSError:
                    m_lst = None
                if m_lst is not None and stat.S_ISLNK(m_lst.st_mode):
                    errors.append(
                        f"skills/{s_name}/SKILL.md: SKILL.md must be a regular file, not a symlink"
                    )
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
    sym_entries: list[str] = []
    sym_manifests: list[str] = []
    skill_items: list[tuple[str, str]] = []
    try:
        with os.scandir(SKILLS_DIR) as it:
            for entry in it:
                if entry.is_symlink():
                    sym_entries.append(entry.name)
                elif entry.is_dir(follow_symlinks=False):
                    m_path = f"{entry.path}/SKILL.md"
                    try:
                        m_lst = os.lstat(m_path)
                    except OSError:
                        m_lst = None
                    if m_lst is not None:
                        if stat.S_ISLNK(m_lst.st_mode):
                            sym_manifests.append(entry.name)
                        elif stat.S_ISREG(m_lst.st_mode):
                            skill_items.append((entry.name, entry.path))
    except OSError:
        pass
    for sym_name in sorted(sym_entries):
        errors.append(
            f"skills/{sym_name}: standalone skill entries under skills/ must not be symlinks"
        )
    for sym_m_name in sorted(sym_manifests):
        errors.append(
            f"skills/{sym_m_name}/SKILL.md: SKILL.md must be a regular file, not a symlink"
        )
    if (
        links_outside is _DEFAULT_LINKS_OUTSIDE
        and standalone_skills is _DEFAULT_STANDALONE_SKILLS
    ):
        lazy_roots: list[Path | None] = [None, None]
        skill_items.sort(key=lambda item: item[0])
        for name, entry_path in skill_items:
            outside = _links_outside_from_dir(
                entry_path,
                None,
                None,
                None,
                _lazy_roots=lazy_roots,
                _nonsym_name=name,
            )
            if outside:
                errors.append(
                    f"skills/{name}: a standalone ZIP would omit {sorted(outside)}; bundle what it needs"
                )
        return
    for name in standalone_skills():
        outside = links_outside(SKILLS_DIR / name)
        if outside:
            errors.append(
                f"skills/{name}: a standalone ZIP would omit {sorted(outside)}; bundle what it needs"
            )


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
            if is_dir and _is_regular_file_no_follow(
                os.path.join(entry.path, "SKILL.md")
            ):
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
        manifest_path = PLUGIN_DIR / manifest
        try:
            schema_bytes = _ctx_read_bytes(schema_path)
            raw_digest = hashlib.sha256(schema_bytes).hexdigest()
        except OSError as exc:
            errors.append(f"contracts/schemas/{schema}: unreadable JSON Schema: {exc}")
            continue
        if json.loads is _STDLIB_JSON_LOADS and _lru_contains(
            _PASSED_SCHEMA_DIGESTS, raw_digest
        ):
            cached_val_d = _lru_get(_RAW_TO_VALIDATION_SCHEMA_DIGESTS, raw_digest)
            if cached_val_d is not _UNCOMPILED:
                manifest_bytes_fast = _ctx_read_bytes(manifest_path)
                pair_key_p = (
                    str(cached_val_d),
                    hashlib.sha256(manifest_bytes_fast).hexdigest(),
                )
                if _fixture_digest_contains(pair_key_p):
                    continue
        try:
            cached_schema = (
                _lru_get(_PASSED_SCHEMA_JSON, raw_digest)
                if json.loads is _STDLIB_JSON_LOADS
                else _UNCOMPILED
            )
            parsed_schema = (
                cached_schema
                if cached_schema is not _UNCOMPILED
                else json.loads(schema_bytes)
            )
        except json.JSONDecodeError as exc:
            errors.append(f"contracts/schemas/{schema}: unreadable JSON Schema: {exc}")
            continue
        if not _lru_contains(_PASSED_SCHEMA_DIGESTS, raw_digest):
            try:
                if _fast_check_schema is _DEFAULT_FAST_CHECK_SCHEMA:
                    _fast_check_schema(parsed_schema, _raw_digest=raw_digest)
                else:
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
            else _ctx_read_json(manifest_path)
        )
        p_errs_before = len(errors)
        for problem in validator.iter_errors(manifest_obj):
            errors.append(f"plugins/neatlogs/{manifest}: {problem.message}")
        if len(errors) == p_errs_before and json.loads is _STDLIB_JSON_LOADS:
            val_d_p = (
                _validation_schema_digest(parsed_schema, raw_digest=raw_digest)
                or raw_digest
            )
            _fixture_digest_record(
                (val_d_p, hashlib.sha256(_ctx_read_bytes(manifest_path)).hexdigest()),
                _MAX_PASSED_SCHEMA_FIXTURE_DIGESTS,
            )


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
        "_RAW_BT_SHORTHAND_CAND_RE",
        "_CLI_VALID_SHELL_LINE_SIEVE_RE",
        "_CLI_GROUPS_ARE_PURE_WORDS",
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
        pure_words = _are_cli_groups_pure_words(groups)
        for d_name, d_val in (
            ("SHIPPED_CLI_040_GROUPS", groups),
            ("SHIPPED_CLI_040_PREFIXES", prefixes),
            ("_NON_LEAF_CLI_PREFIXES", non_leaf),
            ("_MAX_GROUP_DEPTH", max_depth),
            ("_CLI_GROUPS_ARE_PURE_WORDS", pure_words),
            ("_CLI_GROUP_SLASH_SHORTHAND_RE", None),
            ("_RAW_BT_SHORTHAND_CAND_RE", None),
            ("_CLI_VALID_SHELL_LINE_SIEVE_RE", None),
        ):
            object.__setattr__(_CORE_MODULE, d_name, d_val)
            for proxy in list(_LIVE_PROXIES):
                proxy.__dict__[d_name] = d_val
    elif name == "SHIPPED_CLI_040_GROUPS":
        groups_f = frozenset(SHIPPED_CLI_040_GROUPS)
        pure_words = _are_cli_groups_pure_words(groups_f)
        for d_name, d_val in (
            ("_CLI_GROUPS_ARE_PURE_WORDS", pure_words),
            ("_CLI_GROUP_SLASH_SHORTHAND_RE", None),
            ("_RAW_BT_SHORTHAND_CAND_RE", None),
        ):
            object.__setattr__(_CORE_MODULE, d_name, d_val)
            for proxy in list(_LIVE_PROXIES):
                proxy.__dict__[d_name] = d_val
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
        _LEAN_VALIDATED_SCHEMA_X_INFO.clear()
        if name != "_MAX_PASSED_SCHEMA_FIXTURE_DIGESTS":
            _PASSED_SCHEMA_FIXTURE_DIGESTS.clear()

    if _CLI_VALID_SHELL_LINE_SIEVE_RE is not None:
        object.__setattr__(_CORE_MODULE, "_CLI_VALID_SHELL_LINE_SIEVE_RE", None)
        for proxy in list(_LIVE_PROXIES):
            proxy.__dict__["_CLI_VALID_SHELL_LINE_SIEVE_RE"] = None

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
