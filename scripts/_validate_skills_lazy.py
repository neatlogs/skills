"""Cold-rare lazy helpers for `_validate_skills_core` (slow CommonMark link fallback, >=64-item Lean loop-JIT, and 500-fixture contract donor matchers)."""

from __future__ import annotations

import json
import math
import re
import sys
from collections import OrderedDict

_core = sys.modules.get("_validate_skills_core")
if _core is None:
    import _validate_skills_core as _core  # type: ignore[no-redef]


def _bind_core_module(mod) -> None:
    global _core
    _core = mod


# ---------------------------------------------------------------------------
# 1. Slow / oversized (>131 KiB) CommonMark inline link scanner fallbacks
# ---------------------------------------------------------------------------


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


def _backticks_clean_before_link(
    seg_str: str,
    p_start: int,
    lb: int,
    lbl: str,
    check_para_break: bool,
) -> bool:
    if (
        check_para_break
        and _core._MD_PARA_BREAK_RE.search(seg_str, p_start, lb) is not None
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
    if "<" in out or "```" in out or "~~~" in out or _core._has_exotic_linebreaks(out):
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
        "``" in out or "`" in _core._SIMPLE_INLINE_BT_NO_BRACKET_RE.sub("", out)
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
    match_dest = _core._CLEAN_SIMPLE_LINK_DEST_RE.match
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


def _scan_inline_markdown_links_slow(
    text: str,
    last_anchor: int,
    *,
    _block_breaks_marked: bool,
) -> tuple[str, ...]:
    if last_anchor > 131_072:
        fast_res = _core._try_fast_split_inline_links(text)
        if fast_res is not None:
            return fast_res
    if not _block_breaks_marked and (
        "\n" in text or "\r" in text or _core._has_exotic_linebreaks(text)
    ):
        text = _core._strip_fenced_code_blocks_linewise(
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
    search_tok = _core._MD_INLINE_SCAN_TOKEN_RE.search
    para_break_re = _core._MD_PARA_BREAK_RE
    parse_target_fn = _core._parse_inline_link_target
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
                    and text.find("<", pos, anchor) == -1
                    and text.find("\\`", p_guard, anchor) == -1
                    and (text.count("`", pos, anchor) & 1) == 0
                    and para_break_re.search(text, pos, anchor) is None
                ):
                    pos = anchor + 2
                    continue
            elif (
                text.find("[", first_b + 1, anchor) == -1
                and text.find("<", pos, anchor) == -1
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
                        and para_break_re.search(text, pos, first_b) is None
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
                    parsed = parse_target_fn(text, anchor + 1, n, state)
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
                pm = para_break_re.search(text, t_end)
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
                parsed = parse_target_fn(text, t_start + 1, n, state)
                if parsed is not None:
                    dest, close_p = parsed
                    results.append(dest)
                    if not is_img:
                        min_non_image_open_pos = close_p + 1
                    pos = close_p + 1
                    continue
            pos = t_start + 1
            continue
        if c0 == "\\" or c0 == "<":
            pos = m.end()
            continue
        bracket_stack.clear()
        pos = m.end()
    return tuple(results)


# ---------------------------------------------------------------------------
# 2. Lean Draft 2020-12 >= 64-item / >= 64-call `exec` loop-JIT emitter
# ---------------------------------------------------------------------------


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
    if fallback_fn is _core._lean_check_json_value:
        env["_jv"] = _core._lean_check_json_value
        env["_SCALARS"] = _core._LEAN_SCALAR_EXACT_TYPES
        return [
            f"{ind}if type({var}) not in _SCALARS and not _jv({var}):",
            f"{ind}    return False",
        ]
    cur = _core._resolve_lean_ref(pnode, root_defs)
    active = _core._lean_active_dict(cur)
    akeys = set(active.keys())
    uid = idx_box[0]
    idx_box[0] += 1

    if akeys == {"oneOf"} and len(active["oneOf"]) == 2:
        a0, a1 = active["oneOf"]
        r0 = _core._lean_active_dict(_core._resolve_lean_ref(a0, root_defs))
        r1 = _core._lean_active_dict(_core._resolve_lean_ref(a1, root_defs))
        other_s = None
        t0 = _core._infer_lean_py_types(a0, root_defs)
        t1 = _core._infer_lean_py_types(a1, root_defs)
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
        and _core._lean_active_dict(active["propertyNames"]).keys() == {"pattern"}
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
        env[ok_n] = _core._lean_true_or_unsupported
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
        arm_types = [_core._infer_lean_py_types(s, root_defs) for s in arms]
        seen_t: set[type] = set()
        if all(t is not None for t in arm_types) and all(
            not (set(t) & seen_t) and (seen_t.update(t) or True)  # type: ignore[arg-type]
            for t in arm_types
        ):
            unconstrained: list[type] = []
            str_max = None
            other_ok = True
            for s in arms:
                ra = _core._lean_active_dict(_core._resolve_lean_ref(s, root_defs))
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


def _build_lean_closed_obj_jit(
    pm: dict,
    root_defs: dict,
    req_pairs: tuple,
    opt_pairs: tuple,
    n_req: int,
    n_max: int,
    allof_fn,
    *,
    for_array: bool = False,
):
    env: dict[str, object] = {
        "_dict": dict,
        "_list": list,
        "_str": str,
        "_int": int,
        "_float": float,
        "_bool": bool,
        "_len": len,
        "_KeyError": KeyError,
        "_MISSING": _core._LEAN_MISSING,
        "_fail": _core._lean_fail_or_unsupported,
        "_EXACT": _core._LEAN_EXACT_JSON_TYPES_SET,
        "_Unsupported": _core._LeanUnsupportedInstance,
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
            lines.append(f"{ind}    val = x.get({okn}, _MISSING)")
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
        lines.append(f"{ind}                raise _Unsupported")
        lines.append(f"{ind}        return False")
    if allof_fn is not None:
        env["_allof"] = allof_fn
        lines.append(f"{ind}if not _allof(x):")
        lines.append(f"{ind}    return False")
    lines.append("    return True")
    src = "\n".join(lines)
    exec(compile(src, "<lean_jit>", "exec"), env)
    return env["_jit_arr" if for_array else "_jit_obj"]


# ---------------------------------------------------------------------------
# 3. 500-Fixture Doctor v2 & Telemetry v2 donor matchers (with QR10-F3 fix)
# ---------------------------------------------------------------------------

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


def _build_doctor_donor_status_reps(chks: list) -> list[dict]:
    """Return one representative check per distinct `status` in `chks` (`fail` first for `first_failure`)."""
    reps: list[dict] = []
    seen_statuses: list[object] = []
    for want_st in ("fail", "warn", "unknown", "pass"):
        found_c = next(
            (
                c
                for c in chks
                if isinstance(c, dict) and c.get("status") == want_st
            ),
            None,
        )
        if found_c is not None:
            reps.append(found_c)
            seen_statuses.append(want_st)
    for c in chks:
        if isinstance(c, dict):
            c_st = c.get("status")
            if c_st not in seen_statuses:
                seen_statuses.append(c_st)
                reps.append(c)
    return reps


def _try_doctor_donor_fastpath(
    *,
    fp_key: tuple[int, bytes, bytes, bytes],
    raw_data: bytes,
    raw_len: int,
    raw_hash: bytes,
    t_idx: int,
    c_end_idx: int,
    rel_label: str,
    pair_key: tuple[str, str],
    schema: object,
    schema_digest: str,
    validator_box: list,
    validated_doctor_tails: OrderedDict,
    first_seen_doctor_tails: dict,
    boundary_done: bool,
    boundary_clean: bool,
    allow_boundary_seam_fastpath: bool,
    run_boundary_fn,
    b_cache,
) -> tuple[bool, bool, bool]:
    """Promote/match Doctor v2 donor tail/prefix; returns `(donor_handled, boundary_done, boundary_clean)`."""
    matched_donor = validated_doctor_tails.get(fp_key)
    if matched_donor is not None:
        validated_doctor_tails.move_to_end(fp_key)
        if raw_data[t_idx:c_end_idx] != matched_donor[0]:
            matched_donor = None
    elif fp_key in first_seen_doctor_tails:
        d_path, d_t_idx, d_c_end, d_b_clean_1 = first_seen_doctor_tails.pop(
            fp_key
        )
        try:
            d_raw = _core._read_raw_file_bytes(d_path)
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
                and (d_first_f is None or type(d_first_f) is str)
                and type(d_chks) is list
                and len(d_chks) >= 1
            ):
                stub_list = _build_doctor_donor_status_reps(d_chks)
                if stub_list:
                    donor_full_tail_b = d_raw[d_t_idx:]
                    try:
                        dh_d = _STDLIB_JSON_LOADS(
                            d_raw[:d_t_idx] + b'"__tail__":0}',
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
                        and dh_d.popitem() == ("__tail__", 0)
                        and type(dt_p) is list
                        and len(dt_p) == 1
                        and dt_p[0][0] == "checks"
                    ):
                        stub_doc = {**d_fix, "checks": stub_list}
                        stub_sem: list[str] = []
                        _core.validate_doctor_result_semantics(
                            stub_doc, stub_sem, rel_label
                        )
                        if validator_box[0] is None:
                            validator_box[0] = _core._get_fast_validator(
                                schema, raw_digest=schema_digest
                            )
                        if not stub_sem and validator_box[0].is_valid(stub_doc):
                            is_pref_split = False
                            pref_stub: list[dict] = stub_list
                            if d_c_end < len(d_raw):
                                try:
                                    dp_p = _STDLIB_JSON_LOADS(
                                        b"{"
                                        + d_raw[d_t_idx:d_c_end]
                                        + b"0]}",
                                        object_pairs_hook=list,
                                    )
                                    dl_p = _STDLIB_JSON_LOADS(
                                        b'{"checks":[' + d_raw[d_c_end:],
                                        object_pairs_hook=list,
                                    )
                                except Exception:
                                    dp_p = None
                                    dl_p = None
                                if (
                                    type(dp_p) is list
                                    and len(dp_p) == 1
                                    and dp_p[0][0] == "checks"
                                    and type(dp_p[0][1]) is list
                                    and len(dp_p[0][1]) >= 2
                                    and type(dl_p) is list
                                    and len(dl_p) == 1
                                    and dl_p[0][0] == "checks"
                                    and type(dl_p[0][1]) is list
                                    and len(dl_p[0][1]) == 1
                                ):
                                    p_chks = d_chks[:-1]
                                    p_reps = _build_doctor_donor_status_reps(
                                        p_chks
                                    )
                                    if p_reps:
                                        is_pref_split = True
                                        pref_stub = p_reps

                            if is_pref_split:
                                d_mid_b = d_raw[d_t_idx:d_c_end]
                                d_last_b = d_raw[d_c_end:]
                                d_mid_b_clean = (
                                    d_b_clean_1
                                    or not _core._compute_public_doctor_boundary_from_bytes(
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
                            if is_pref_split or d_c_end == len(d_raw):
                                validated_doctor_tails[fp_key] = promoted
                                if (
                                    len(validated_doctor_tails)
                                    > _core._MAX_VALIDATED_DONOR_TAILS
                                ):
                                    validated_doctor_tails.popitem(last=False)
                                if raw_data[t_idx:c_end_idx] == promoted[0]:
                                    matched_donor = promoted

    if matched_donor is None:
        return (False, boundary_done, boundary_clean)

    b_cache_data = b_cache._data
    b_cache_lock = b_cache._lock
    b_cache_max = b_cache._maxsize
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
    donor_handled = False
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
            seam_end = raw_len if t_idx + 64 >= raw_len else t_idx + 64
            while seam_end < raw_len and (raw_data[seam_end] & 0xC0) == 0x80:
                seam_end += 1
            seam_errs = _core._compute_public_doctor_boundary_from_bytes(
                raw_data[:seam_end]
            )
            if not seam_errs:
                boundary_done = True
                boundary_clean = True
                if (
                    prefix_ascii
                    and d_tail_ascii
                    and raw_len <= _core._MAX_CACHED_MARKDOWN_CHARS
                ):
                    b_key_store = (raw_len, True, raw_hash[:16])
                    with b_cache_lock:
                        b_cache._misses += 1
                        b_cache_data[b_key_store] = ()
                        b_cache_data.move_to_end(b_key_store)
                        while len(b_cache_data) > b_cache_max:
                            b_cache_data.popitem(last=False)
        if not boundary_done:
            boundary_clean = run_boundary_fn(
                raw_data, raw_len, raw_hash, rel_label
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
            and cand_hdr.popitem() == ("__tail__", 0)
            and cand_hdr.get("status") == d_status
            and cand_hdr.get("first_failure") == d_ff
        ):
            cand_hdr["checks"] = d_stub_checks
            if validator_box[0] is None:
                validator_box[0] = _core._get_fast_validator(
                    schema, raw_digest=schema_digest
                )
            if validator_box[0].is_valid(cand_hdr):
                sem_tmp: list[str] = []
                _core.validate_doctor_result_semantics(
                    cand_hdr, sem_tmp, rel_label
                )
                if not sem_tmp:
                    _core._fixture_digest_record(
                        pair_key, _core._MAX_PASSED_SCHEMA_FIXTURE_DIGESTS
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
            seam_end = raw_len if t_idx + 64 >= raw_len else t_idx + 64
            while seam_end < raw_len and (raw_data[seam_end] & 0xC0) == 0x80:
                seam_end += 1
            t_seam_start = t_idx if c_end_idx - 64 <= t_idx else c_end_idx - 64
            while (
                t_seam_start > t_idx
                and (raw_data[t_seam_start] & 0xC0) == 0x80
            ):
                t_seam_start -= 1
            if not _core._compute_public_doctor_boundary_from_bytes(
                raw_data[:seam_end]
            ) and not _core._compute_public_doctor_boundary_from_bytes(
                raw_data[t_seam_start:]
            ):
                boundary_done = True
                boundary_clean = True
                if (
                    prefix_ascii
                    and d_mid_ascii
                    and last_ascii
                    and raw_len <= _core._MAX_CACHED_MARKDOWN_CHARS
                ):
                    b_key_store = (raw_len, True, raw_hash[:16])
                    with b_cache_lock:
                        b_cache._misses += 1
                        b_cache_data[b_key_store] = ()
                        b_cache_data.move_to_end(b_key_store)
                        while len(b_cache_data) > b_cache_max:
                            b_cache_data.popitem(last=False)
        if not boundary_done:
            boundary_clean = run_boundary_fn(
                raw_data, raw_len, raw_hash, rel_label
            )
            boundary_done = True

        if cand_last_b.find(b'"checks"') == -1 and b"\\u" not in cand_last_b:
            try:
                cand_hdr = _STDLIB_JSON_LOADS(
                    raw_data[:t_idx] + b'"__tail__":0}',
                    object_pairs_hook=_strict_no_dup_json_dict,
                )
                tail_parsed = _STDLIB_JSON_LOADS(b'{"checks":[' + cand_last_b)
            except Exception:
                cand_hdr = None
                tail_parsed = None
            if (
                type(cand_hdr) is dict
                and len(cand_hdr) >= 6
                and "checks" not in cand_hdr
                and cand_hdr.popitem() == ("__tail__", 0)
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
                if validator_box[0] is None:
                    validator_box[0] = _core._get_fast_validator(
                        schema, raw_digest=schema_digest
                    )
                if validator_box[0].is_valid(cand_hdr):
                    sem_tmp = []
                    _core.validate_doctor_result_semantics(
                        cand_hdr, sem_tmp, rel_label
                    )
                    if not sem_tmp:
                        _core._fixture_digest_record(
                            pair_key, _core._MAX_PASSED_SCHEMA_FIXTURE_DIGESTS
                        )
                        donor_handled = True

    return (donor_handled, boundary_done, boundary_clean)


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


def _schema_allows_v2_prefix_tail_fastpath(
    schema: dict,
) -> frozenset[str] | None:
    if not (set(schema.keys()) <= _CANONICAL_V2_ROOT_SCHEMA_KEYS):
        return None
    if (
        schema.get("type") != "object"
        or schema.get("additionalProperties") is not False
    ):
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
                or not (
                    set(then_sub["properties"].keys()) <= _CANONICAL_V2_TAIL_KEYS
                )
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


def _try_v2_donor_fastpath(
    *,
    fp_key: tuple[int, bytes, bytes, bytes],
    fixture_bytes: bytes,
    f_len: int,
    t_idx: int,
    a_idx: int,
    pair_key: tuple[str, str],
    fast_v2_span_kinds: frozenset[str],
    allow_v2_mid_attr_fastpath: bool,
    validated_v2_mids: OrderedDict,
    first_seen_v2_mids: dict,
) -> bool:
    matched_v2 = validated_v2_mids.get(fp_key)
    if matched_v2 is not None:
        validated_v2_mids.move_to_end(fp_key)
        if fixture_bytes[t_idx:a_idx] != matched_v2[0]:
            matched_v2 = None
    elif fp_key in first_seen_v2_mids:
        d_path, d_t_idx, d_a_idx = first_seen_v2_mids.pop(fp_key)
        try:
            d_bytes = _core._read_raw_file_bytes(d_path)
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
                promoted_v2: tuple[bytes, bytes, str, bool] | None = None
                if d_a_idx < len(d_bytes):
                    try:
                        d_mid_p = _STDLIB_JSON_LOADS(
                            b"{" + d_bytes[d_t_idx:d_a_idx] + b'"":0}',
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
                        and len(d_mid_p) == len(_CANONICAL_V2_MID_KEYS) + 1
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
                        and len(d_tail_p) == len(_CANONICAL_V2_TAIL_KEYS)
                        and {k for k, _ in d_tail_p} == _CANONICAL_V2_TAIL_KEYS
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
                        > _core._MAX_VALIDATED_DONOR_TAILS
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
                    attr_root = _STDLIB_JSON_LOADS(b"{" + cand_attr_tail)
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
                    hdr_pairs, matched_kind, fast_v2_span_kinds
                )
            ):
                _core._fixture_digest_record(
                    pair_key, _core._MAX_PASSED_SCHEMA_FIXTURE_DIGESTS
                )
                return True
    return False
