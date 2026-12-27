"""Explicit version groups. Every file in a group carries one version; CI validates each group.

- skills: the published skills and legacy marketplace, released by weekly.py with skills-v* tags.
- neatlogs-plugin-preview: the unified plugin, listed only in preview/ until a compatible CLI is
  published. It is not released by weekly.py.
"""
from __future__ import annotations

import errno
import itertools
import json
import marshal
import os
import re
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_O_BINARY = getattr(os, "O_BINARY", 0)
_SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_TMP_SEQ = itertools.count(1)
_MAX_SURGICAL_SPLICE_SLOTS = 256
_MAX_PAYLOAD_SNAPSHOTS = 16
_PAYLOAD_SNAPSHOTS: dict[int, tuple[bytes, bytes]] = {}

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
GROUPS = VERSION_GROUPS


def _read_bytes_and_mode(path: Path | str) -> tuple[bytes, int]:
    fd = os.open(path, os.O_RDONLY | _O_BINARY)
    try:
        st = os.fstat(fd)
        size = st.st_size
        mode = stat.S_IMODE(st.st_mode)
        read_len = size + 1 if size > 0 else 4096
        buf = os.read(fd, read_len)
        if not buf:
            return buf, mode
        if size > 0 and len(buf) == size:
            extra = os.read(fd, 1)
            if not extra:
                return buf, mode
            chunks = [buf, extra]
        else:
            chunks = [buf]
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), mode
    finally:
        os.close(fd)


def _read(path: Path | str) -> dict:
    raw, _ = _read_bytes_and_mode(path)
    return json.loads(raw)


read_json = _read
_ORIG_READ = _read


def _values(data: object, keys: tuple[str, ...]) -> list[object]:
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


_DICT_LEN = dict.__len__


def _record_payload_snapshot(data: dict, raw: bytes) -> None:
    if len(raw) <= 4096 or type(data) is not dict:
        return
    try:
        marshaled = marshal.dumps(data)
    except (ValueError, TypeError, RecursionError):
        return
    obj_id = id(data)
    if (
        obj_id not in _PAYLOAD_SNAPSHOTS
        and len(_PAYLOAD_SNAPSHOTS) >= _MAX_PAYLOAD_SNAPSHOTS
    ):
        del _PAYLOAD_SNAPSHOTS[next(iter(_PAYLOAD_SNAPSHOTS))]
    _PAYLOAD_SNAPSHOTS[obj_id] = (raw, marshaled)


def group_versions(
    root: Path,
    group: str,
    payloads: dict[str, dict] | None = None,
) -> list[tuple[str, object]]:
    """Every (file, version) in the group, one entry per versioned value."""
    found: list[tuple[str, object]] = []
    root_str = os.fspath(root)
    use_orig_read = _read is _ORIG_READ
    last_str: str | None = None
    last_copy: str = ""
    for relative, keys in VERSION_GROUPS[group].items():
        full_path = os.path.join(root_str, relative)
        if use_orig_read:
            raw, _ = _read_bytes_and_mode(full_path)
            data = json.loads(raw)
            if payloads is not None:
                payloads[relative] = data
                _record_payload_snapshot(data, raw)
        else:
            data = _read(full_path)
            if payloads is not None:
                payloads[relative] = data
        for value in _values(data, keys):
            if payloads is not None and type(value) is str:
                if value is not last_str:
                    last_str = value
                    last_copy = value.encode("utf-8").decode("utf-8")
                found.append((relative, last_copy))
            else:
                found.append((relative, value))
    last_str = None
    return found


def _inspect_and_assign(
    data: object,
    keys: tuple[str, ...],
    version: str,
    *,
    mutate: bool,
) -> tuple[bool, int, str | None]:
    """Walk `keys` iteratively; return `(changed, slot_count, uniform_old_str)` and optionally mutate."""
    n = len(keys)
    if n == 0:
        raise IndexError("keys must not be empty")

    if n == 1:
        k0 = keys[0]
        if k0 == "*":
            if not isinstance(data, list) or not data:
                return False, 0, None
            changed = False
            first_v = data[0]
            uniform: str | None = first_v if type(first_v) is str else None
            for idx, cur_v in enumerate(data):
                if type(cur_v) is not str or cur_v != uniform:
                    uniform = None
                if type(cur_v) is not str or cur_v != version:
                    changed = True
                    if mutate:
                        data[idx] = version
            return changed, len(data), uniform

        if isinstance(data, dict):
            if k0 in data:
                cur_v = data[k0]
                if type(cur_v) is str and cur_v == version:
                    return False, 1, cur_v
                old_s = cur_v if type(cur_v) is str else None
                if mutate:
                    data[k0] = version
                return True, 1, old_s
            if mutate:
                data[k0] = version
            return True, 1, None

        if mutate:
            data[k0] = version  # type: ignore[index]
        else:
            _ = data[k0]  # type: ignore[index]
        return True, 1, None

    if n == 3 and keys[1] == "*" and keys[0] != "*" and keys[2] != "*":
        k0, k2 = keys[0], keys[2]
        seq = data[k0]  # type: ignore[index]
        if not isinstance(seq, list) or not seq:
            return False, 0, None
        changed_3 = False
        uniform_3: str | None = None
        saw_3 = False
        for item in seq:
            if type(item) is dict:
                if k2 in item:
                    cur_v = item[k2]
                    if not saw_3:
                        saw_3 = True
                        uniform_3 = cur_v if type(cur_v) is str else None
                    elif type(cur_v) is not str or cur_v != uniform_3:
                        uniform_3 = None
                    if type(cur_v) is not str or cur_v != version:
                        changed_3 = True
                        if mutate:
                            item[k2] = version
                else:
                    saw_3 = True
                    uniform_3 = None
                    changed_3 = True
                    if mutate:
                        item[k2] = version
            else:
                if mutate:
                    item[k2] = version  # type: ignore[index]
                else:
                    _ = item[k2]  # type: ignore[index]
                saw_3 = True
                uniform_3 = None
                changed_3 = True
        return changed_3, len(seq), uniform_3

    last = n - 1
    frontier: list[object] = [data]
    for idx in range(last):
        key = keys[idx]
        next_frontier: list[object] = []
        if key == "*":
            for cur in frontier:
                if isinstance(cur, list):
                    next_frontier.extend(cur)
        else:
            for cur in frontier:
                next_frontier.append(cur[key])  # type: ignore[index]
        if not next_frontier:
            return False, 0, None
        frontier = next_frontier

    last_key = keys[last]
    changed = False
    slot_count = 0
    uniform_old: str | None = None
    saw_first = False

    if last_key == "*":
        for cur in frontier:
            if isinstance(cur, list):
                for idx, cur_v in enumerate(cur):
                    slot_count += 1
                    if not saw_first:
                        saw_first = True
                        uniform_old = cur_v if type(cur_v) is str else None
                    elif type(cur_v) is not str or cur_v != uniform_old:
                        uniform_old = None
                    if type(cur_v) is not str or cur_v != version:
                        changed = True
                        if mutate:
                            cur[idx] = version
        return changed, slot_count, uniform_old

    for cur in frontier:
        slot_count += 1
        if isinstance(cur, dict):
            if last_key in cur:
                cur_v = cur[last_key]
                if not saw_first:
                    saw_first = True
                    uniform_old = cur_v if type(cur_v) is str else None
                elif type(cur_v) is not str or cur_v != uniform_old:
                    uniform_old = None
                if type(cur_v) is not str or cur_v != version:
                    changed = True
                    if mutate:
                        cur[last_key] = version
            else:
                saw_first = True
                uniform_old = None
                changed = True
                if mutate:
                    cur[last_key] = version
        else:
            if mutate:
                cur[last_key] = version  # type: ignore[index]
            else:
                _ = cur[last_key]  # type: ignore[index]
            saw_first = True
            uniform_old = None
            changed = True

    return changed, slot_count, uniform_old


def _assign(data: object, keys: tuple[str, ...], version: str) -> None:
    _inspect_and_assign(data, keys, version, mutate=True)


def _is_plain_json_str(value: str) -> bool:
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x22 or code == 0x5C:
            return False
    return True


_SPACING_FILTER_KEEP = frozenset(b' \n,:"[]{}0123456789el')
_SPACING_FILTER_DELETE = bytes(
    b for b in range(256) if b not in _SPACING_FILTER_KEEP
)
_RE_SPACING_LBRACK = re.compile(rb'\["')
_RE_SPACING_LBRACE = re.compile(rb'\{"')
_RE_SPACING_COLON = re.compile(rb':(?:\n|  |"|\[|\{)')
_RE_QUOTE_SPACE_COLON = re.compile(rb'" +:')
_RE_NL_SPACE_COLON = re.compile(rb"\n *:")
_RE_EMPTY_ML_BRACE = re.compile(rb"\{\n *\}")
_RE_EMPTY_ML_BRACK = re.compile(rb"\[\n *\]")


def _has_noncanonical_lines_no_escape(
    buf: bytes,
    *,
    check_braces: bool,
    check_bracks: bool,
    check_commas: bool,
) -> bool:
    """Inspect only lines containing `{`, `[`, or mid-line `,` outside quotes (`\\` absent)."""
    n = len(buf)
    pos = 0
    while pos < n:
        nl = buf.find(b"\n", pos)
        line_end = n if nl < 0 else nl
        line = buf[pos:line_end]
        pos = n if nl < 0 else nl + 1
        s_len = len(line) - len(line.lstrip(b" "))
        if s_len & 1:
            return True
        need_line = (
            (check_braces and b"{" in line)
            or (check_bracks and b"[" in line)
            or (
                check_commas
                and b"," in line
                and (not line.endswith(b",") or line.count(b",") > 1)
            )
        )
        if not need_line:
            continue
        in_str = False
        l_len = len(line)
        idx = s_len
        while idx < l_len:
            ch = line[idx]
            if ch == 34:  # '"'
                in_str = not in_str
                idx += 1
                continue
            if not in_str:
                if ch == 123:  # '{'
                    if idx + 1 < l_len and not (
                        (idx + 2 == l_len and line[idx + 1] == 125)
                        or (
                            idx + 3 == l_len
                            and line[idx + 1] == 125
                            and line[idx + 2] == 44
                        )
                    ):
                        return True
                elif ch == 91:  # '['
                    if idx + 1 < l_len and not (
                        (idx + 2 == l_len and line[idx + 1] == 93)
                        or (
                            idx + 3 == l_len
                            and line[idx + 1] == 93
                            and line[idx + 2] == 44
                        )
                    ):
                        return True
                elif ch == 44:  # ','
                    if idx + 1 != l_len:
                        return True
                elif ch == 58:  # ':'
                    if (
                        idx == 0
                        or line[idx - 1] != 34
                        or idx + 1 >= l_len
                        or line[idx + 1] != 32
                    ):
                        return True
            idx += 1
    return False


def _has_empty_multiline_container(buf: bytes) -> bool:
    n = len(buf)
    pos = buf.find(b"{\n")
    while pos >= 0:
        p = pos + 2
        while p < n and buf[p] == 32:
            p += 1
        if p < n and buf[p] == 125:
            return True
        pos = buf.find(b"{\n", p)
    pos = buf.find(b"[\n")
    while pos >= 0:
        p = pos + 2
        while p < n and buf[p] == 32:
            p += 1
        if p < n and buf[p] == 93:
            return True
        pos = buf.find(b"[\n", p)
    return False


def _has_noncanonical_structural_tokens_no_escape(buf: bytes) -> bool:
    """Fast C `.count` & `memmem` structural canonicality check when `\\` is absent."""
    if buf.count(b'":') != buf.count(b'": '):
        return True
    if b" :" in buf and (
        b'" :' in buf
        or _RE_QUOTE_SPACE_COLON.search(buf) is not None
        or _RE_NL_SPACE_COLON.search(buf) is not None
    ):
        return True
    if b"\n:" in buf or _has_empty_multiline_container(buf):
        return True

    check_braces = buf.count(b"{") != (buf.count(b"{\n") + buf.count(b"{}"))
    check_bracks = buf.count(b"[") != (buf.count(b"[\n") + buf.count(b"[]"))
    check_commas = buf.count(b",") != buf.count(b",\n")
    if check_braces or check_bracks or check_commas:
        return _has_noncanonical_lines_no_escape(
            buf,
            check_braces=check_braces,
            check_bracks=check_bracks,
            check_commas=check_commas,
        )
    return False


def _has_noncanonical_spacing_exact(buf: bytes) -> bool:
    if (
        b" \n" in buf
        or b" ,\n" in buf
        or b":\n" in buf
        or b":  " in buf
        or b'":"' in buf
        or b'":[' in buf
        or b'":{' in buf
        or b'\n "' in buf
        or b'\n   "' in buf
        or b'\n     "' in buf
        or b'["' in buf
        or b'{"' in buf
        or b'", "' in buf
        or b'}, "' in buf
        or b'], "' in buf
        or b"{ }" in buf
        or b"[ ]" in buf
    ):
        return True
    if b"\\" not in buf:
        return _has_noncanonical_structural_tokens_no_escape(buf)
    return False


_STRUCT_ONLY_KEEP = frozenset(b' \n,:"[]{}\r\t\\')
_STRUCT_ONLY_DELETE = bytes(
    b for b in range(256) if b not in _STRUCT_ONLY_KEEP
)
_RE_STR_SPACES = re.compile(rb'" +"')
_RE_UNQUOTED_NUM_CAND = re.compile(rb"(?:: |\n +)[-0-9]")
_DEPTH3_FIELD_SKELETON = (
    rb'      "": (?:'
    rb'""|\[\]|\{\}|'
    rb'|\[\n        (?:""|\[\]|\{\}|)(?:,\n        (?:""|\[\]|\{\}|))*+\n      \]'
    rb'|\{\n        "": (?:""|\[\]|\{\}|)(?:,\n        "": (?:""|\[\]|\{\}|))*+\n      \}'
    rb")"
)
_RE_FLAT_DEPTH3_ITEM = re.compile(
    rb"\n    \{\n"
    + _DEPTH3_FIELD_SKELETON
    + rb"(?:,\n"
    + _DEPTH3_FIELD_SKELETON
    + rb")*+\n    \},",
)
_RE_FLAT_DEPTH2_STR_ITEMS = re.compile(rb'(?:\n    "",)++')
_RE_DEPTH3_ARR_SIBLINGS = re.compile(
    rb'(\n    "": \[\n)(?:      (?:""|\[\]|\{\}|),\n)++(?=      (?:""|\[\]|\{\}|)\n    \])'
)
_RE_DEPTH3_DICT_SIBLINGS = re.compile(
    rb'(\n    "": \{\n)(?:      "": (?:""|\[\]|\{\}|),\n)++(?=      "": (?:""|\[\]|\{\}|)\n    \})'
)
_FAST_3KEY_SAFE_BYTES = bytes(
    b for b in range(256) if b == 0x0A or (b >= 0x20 and b != 0x5C)
)
_MAX_FAST_3KEY_SCHEMAS = 32
_FAST_3KEY_SCHEMA_CACHE: dict[
    tuple[tuple[str, str, tuple[str, ...]], ...], re.Pattern[bytes]
] = {}


def _key_and_newline_counts(
    data: dict,
    fast_list_key: str | None = None,
) -> tuple[int, int]:
    """Return `(total_dict_keys, canonical_indent2_newlines)` across all depths of `data`."""
    keys = len(data)
    nls = 1 + (1 + keys if keys else 0)
    dict_t = dict
    list_t = list
    float_t = float
    stack: list[object] = []
    for tk, val in data.items():
        tv = type(val)
        if tv is float_t:
            return -1, -1
        if tk == fast_list_key and tv is list_t and val:
            lm = len(val)
            last_item = val[-1]
            if (
                type(last_item) is dict_t
                and len(last_item) > 0
                and all(
                    type(iv) not in (dict_t, list_t, float_t)
                    for iv in last_item.values()
                )
            ):
                try:
                    dk = sum(map(_DICT_LEN, val))
                except TypeError:
                    pass
                else:
                    keys += dk
                    nls += (1 + lm) + lm + dk
                    continue
            elif type(last_item) not in (dict_t, list_t, float_t):
                nls += 1 + lm
                continue
        if tv is list_t and val:
            nls += 1 + len(val)
            for item in val:
                ti = type(item)
                if ti is float_t:
                    return -1, -1
                if ti is dict_t:
                    ik = len(item)
                    if ik:
                        keys += ik
                        nls += 1 + ik
                        for iv in item.values():
                            tiv = type(iv)
                            if tiv is float_t:
                                return -1, -1
                            if (tiv is dict_t or tiv is list_t) and iv:
                                stack.append(iv)
                elif ti is list_t and item:
                    stack.append(item)
        elif tv is dict_t and val:
            stack.append(val)
    while stack:
        cur = stack.pop()
        if type(cur) is dict_t:
            n = len(cur)
            if n:
                keys += n
                nls += 1 + n
                for cv in cur.values():
                    tcv = type(cv)
                    if tcv is float_t:
                        return -1, -1
                    if (tcv is dict_t or tcv is list_t) and cv:
                        stack.append(cv)
        else:
            n = len(cur)  # type: ignore[arg-type]
            if n:
                nls += 1 + n
                for cv in cur:  # type: ignore[union-attr]
                    tcv = type(cv)
                    if tcv is float_t:
                        return -1, -1
                    if (tcv is dict_t or tcv is list_t) and cv:
                        stack.append(cv)
    return keys, nls


def _has_exact_indent2_depths(
    out: bytes,
    initial_depth: int = 0,
    final_depth: int = 0,
) -> bool:
    """Verify every line in quote-emptied `out` has exact `2 * depth` leading spaces."""
    trimmed = out[:-1] if out.endswith(b"\n") else out
    if not trimmed:
        return initial_depth == final_depth
    depth = initial_depth
    for ln in trimmed.split(b"\n"):
        if not ln:
            return False
        stripped = ln.lstrip(b" ")
        if not stripped:
            return False
        sp = len(ln) - len(stripped)
        c0 = stripped[0]
        if c0 == 125 or c0 == 93:  # '}' or ']'
            depth -= 1
            if depth < 0 or sp != (depth << 1):
                return False
            if len(stripped) > 1 and stripped != (
                b"}," if c0 == 125 else b"],"
            ):
                return False
        else:
            if sp != (depth << 1):
                return False
            last_b = stripped[-1]
            if last_b == 123 or last_b == 91:  # '{' or '['
                depth += 1
    return depth == final_depth


def _unquoted_has_float_or_neg_zero(raw: bytes) -> bool:
    if _RE_UNQUOTED_NUM_CAND.search(raw) is None:
        return False
    unquoted = _strip_quoted_interiors(raw)
    if unquoted is None:
        return True
    if b"." in unquoted or b"-0" in unquoted or b"E" in unquoted:
        return True
    if b"e" in unquoted:
        no_bool = unquoted.replace(b"true", b"").replace(b"false", b"")
        if b"e" in no_bool:
            return True
    return False


def _is_clean_outside_quotes(out: bytes, raw: bytes) -> bool:
    """Validate structural tokens & whitespace on a quote-emptied (`""`) projection."""
    if b" \n" in out and (
        b'" \n' in out
        or b"} \n" in out
        or b"] \n" in out
        or b", \n" in out
        or b" \n" in raw
    ):
        return False
    colons = out.count(b":")
    return not (
        colons != out.count(b'": ')
        or b" ," in out
        or b":\n" in out
        or b":  " in out
        or b"\n:" in out
        or b"\n\n" in out
        or b"{ }" in out
        or b"[ ]" in out
        or b'\n "' in out
        or b'\n   "' in out
        or b'\n     "' in out
        or out.count(b"{") != (out.count(b"{\n") + out.count(b"{}"))
        or out.count(b"[") != (out.count(b"[\n") + out.count(b"[]"))
        or out.count(b",")
        != (out.count(b",\n") + (1 if out.endswith(b",") else 0))
    )


def _strip_quoted_interiors(buf: bytes) -> bytes | None:
    parts = buf.split(b'"')
    if not (len(parts) & 1):
        return None
    return b'""'.join(parts[::2])


def _verify_canonical_no_escape_and_unique_keys(
    raw: bytes,
    data: dict,
) -> bool:
    """Verify canonical `indent=2` spacing, no floats/escapes, and zero duplicate keys in C time."""
    if len(raw) <= 2048:
        if b"\\" in raw or b"\r" in raw or b"\t" in raw:
            return False
        if _unquoted_has_float_or_neg_zero(raw):
            return False
        out_small = _strip_quoted_interiors(raw)
        if (
            out_small is None
            or not _is_clean_outside_quotes(out_small, raw)
            or not _has_exact_indent2_depths(out_small)
        ):
            return False
        expected_keys, expected_nls = _key_and_newline_counts(data)
        if expected_keys < 0:
            return False
        return (
            out_small.count(b"\n") == expected_nls
            and out_small.count(b":") == expected_keys
        )

    if _unquoted_has_float_or_neg_zero(raw):
        return False

    s = raw.translate(None, _STRUCT_ONLY_DELETE)
    s_len = len(s)
    elim_k = 0
    elim_nl = 0
    s_rem = s
    fast_list_key: str | None = None

    lb = s.find(b"[\n", 0, 256)
    if lb >= 0:
        if s[lb + 2 : lb + 8] == b"    {\n":
            end1 = s.find(b"\n    },", lb + 8, lb + 768)
            if end1 > 0:
                pat = s[lb + 1 : end1 + 7]
                if b"\\" not in pat and b"\r" not in pat and b"\t" not in pat:
                    pat_out = _strip_quoted_interiors(pat)
                    if (
                        pat_out is not None
                        and _is_clean_outside_quotes(pat_out, pat)
                        and _has_exact_indent2_depths(
                            pat_out[1:], initial_depth=2, final_depth=2
                        )
                    ):
                        pat_len = len(pat)
                        for tk, tv in data.items():
                            if type(tv) is list and len(tv) >= 2:
                                n_rep = len(tv) - 1
                                span = n_rep * pat_len
                                if (
                                    lb + 1 + span <= s_len
                                    and s[lb + 1 : lb + 1 + span]
                                    == pat * n_rep
                                ):
                                    s_rem = s[: lb + 1] + s[lb + 1 + span :]
                                    pk = pat_out.count(b":")
                                    elim_k = n_rep * pk
                                    elim_nl = n_rep * pat_out.count(b"\n")
                                    if (
                                        pk > 0
                                        and pat_out.count(b"{") == 1
                                        and b"[" not in pat_out
                                    ):
                                        fast_list_key = tk
                                break
        elif s[lb + 2 : lb + 6] == b"    ":
            end1 = s.find(b",\n", lb + 6, lb + 384)
            if end1 > 0:
                pat = s[lb + 1 : end1 + 1]
                if b"\\" not in pat and b"\r" not in pat and b"\t" not in pat:
                    pat_out = _strip_quoted_interiors(pat)
                    if (
                        pat_out is not None
                        and _is_clean_outside_quotes(pat_out, pat)
                        and _has_exact_indent2_depths(
                            pat_out[1:], initial_depth=2, final_depth=2
                        )
                    ):
                        pat_len = len(pat)
                        for tk, tv in data.items():
                            if type(tv) is list and len(tv) >= 2:
                                n_rep = len(tv) - 1
                                span = n_rep * pat_len
                                if (
                                    lb + 1 + span <= s_len
                                    and s[lb + 1 : lb + 1 + span]
                                    == pat * n_rep
                                ):
                                    s_rem = s[: lb + 1] + s[lb + 1 + span :]
                                    elim_k = n_rep * pat_out.count(b":")
                                    elim_nl = n_rep * pat_out.count(b"\n")
                                    if (
                                        b"{" not in pat_out
                                        and b"[" not in pat_out
                                    ):
                                        fast_list_key = tk
                                break

    if b"\\" in s_rem or b"\r" in s_rem or b"\t" in s_rem:
        return False

    out_rem = _strip_quoted_interiors(s_rem)
    if out_rem is None:
        return False

    if len(out_rem) > 2048:
        c0_k = out_rem.count(b":")
        c0_nl = out_rem.count(b"\n")
        s1 = _RE_FLAT_DEPTH3_ITEM.sub(b"", out_rem)
        s2 = _RE_FLAT_DEPTH2_STR_ITEMS.sub(b"", s1)
        if len(s2) > 2048:
            s2 = _RE_DEPTH3_ARR_SIBLINGS.sub(rb"\1", s2)
            s2 = _RE_DEPTH3_DICT_SIBLINGS.sub(rb"\1", s2)
        elim_k += c0_k - s2.count(b":")
        elim_nl += c0_nl - s2.count(b"\n")
        out_rem = s2

    expected_keys, expected_nls = _key_and_newline_counts(data, fast_list_key)
    if expected_keys < 0:
        return False
    if elim_nl + out_rem.count(b"\n") != expected_nls:
        return False
    if elim_k + out_rem.count(b":") != expected_keys:
        return False
    return _is_clean_outside_quotes(out_rem, raw) and _has_exact_indent2_depths(
        out_rem
    )


def _verify_canonical_no_escape_and_unique_keys_exact(
    raw: bytes,
    expected_keys: int,
) -> bool:
    if _has_noncanonical_spacing_exact(raw):
        return False
    return raw.count(b'": ') == expected_keys


def _has_noncanonical_spacing(buf: bytes) -> bool:
    if len(buf) > 16384:
        shrunk = buf.translate(None, _SPACING_FILTER_DELETE)
        if not (
            _RE_SPACING_COLON.search(shrunk) is not None
            or _RE_SPACING_LBRACK.search(shrunk) is not None
            or _RE_SPACING_LBRACE.search(shrunk) is not None
            or b" \n" in shrunk
            or b" ,\n" in shrunk
            or b"\n:" in shrunk
            or b" :" in shrunk
            or b'\n "' in shrunk
            or b'\n   "' in shrunk
            or b'\n     "' in shrunk
            or b'", "' in shrunk
            or b'}, "' in shrunk
            or b'], "' in shrunk
            or b"{ }" in shrunk
            or b"[ ]" in shrunk
            or b"\n\n" in shrunk
            or shrunk.count(b'":') != shrunk.count(b'": ')
            or shrunk.count(b"{") != (shrunk.count(b"{\n") + shrunk.count(b"{}"))
            or shrunk.count(b"[") != (shrunk.count(b"[\n") + shrunk.count(b"[]"))
            or shrunk.count(b",") != shrunk.count(b",\n")
            or _has_empty_multiline_container(shrunk)
        ):
            return False
    return _has_noncanonical_spacing_exact(buf)


def recursive_dict_key_count(data: object) -> int:
    """Count total surviving `dict` keys across every JSON nesting depth iteratively."""
    if type(data) is not dict:
        return 0
    total = 0
    stack: list[object] = [data]
    dict_t = dict
    list_t = list
    while stack:
        cur = stack.pop()
        if type(cur) is dict_t:
            total += len(cur)
            for val in cur.values():
                tv = type(val)
                if (tv is dict_t or tv is list_t) and val:
                    stack.append(val)
        else:
            for val in cur:  # type: ignore[union-attr]
                tv = type(val)
                if (tv is dict_t or tv is list_t) and val:
                    stack.append(val)
    return total


def _dict_keys_unique_in_order(
    raw: bytes,
    obj: dict,
    pos: int,
    end_limit: int,
    indent: bytes,
    close_tail: bytes,
) -> bool:
    """Verify `raw[pos:end_limit]` partitions `obj`'s keys at `indent` in exact order."""
    total_keys = len(obj)
    if total_keys == 0:
        return False
    close_list = b"\n" + indent + b"]"
    close_dict = b"\n" + indent + b"}"
    for idx, (tk, tv) in enumerate(obj.items()):
        if type(tk) is not str or not _is_plain_json_str(tk):
            return False
        prefix = b"\n" + indent + b'"' + tk.encode("utf-8") + b'": '
        if not raw.startswith(prefix, pos):
            return False
        pos += len(prefix)
        has_next = idx + 1 < total_keys
        if isinstance(tv, list) and tv:
            if raw[pos : pos + 2] != b"[\n":
                return False
            close_pos = raw.find(close_list, pos + 1, end_limit)
            if close_pos < 0:
                return False
            pos = close_pos + len(close_list)
            if has_next:
                if raw[pos : pos + 1] != b",":
                    return False
                pos += 1
        elif isinstance(tv, dict) and tv:
            if raw[pos : pos + 2] != b"{\n":
                return False
            close_pos = raw.find(close_dict, pos + 1, end_limit)
            if close_pos < 0:
                return False
            pos = close_pos + len(close_dict)
            if has_next:
                if raw[pos : pos + 1] != b",":
                    return False
                pos += 1
        else:
            nl_pos = raw.find(b"\n", pos, end_limit)
            if nl_pos < 0:
                return False
            if has_next and raw[nl_pos - 1 : nl_pos] != b",":
                return False
            pos = nl_pos
    return pos + len(close_tail) == end_limit and raw[pos:end_limit] == close_tail


def _top_level_keys_unique_in_order(raw: bytes, data: dict) -> bool:
    """Verify `raw` partitions top-level depth-1 keys in exact `tuple(data)` order with 0 duplicates."""
    return _dict_keys_unique_in_order(raw, data, 1, len(raw), b"  ", b"\n}\n")


def _array_dicts_unique_in_order(
    raw: bytes, sec_start: int, sec_end: int, items: list[dict]
) -> bool:
    """Verify every dict item in a depth-1 array (`plugins[*]`) has canonical depth-3 key headers."""
    pos = sec_start + 1
    total_items = len(items)
    for idx, item in enumerate(items):
        if not raw.startswith(b"\n    {", pos):
            return False
        end_item = raw.find(b"\n    }", pos + 6, sec_end + 1)
        if end_item < 0:
            return False
        item_limit = end_item + 6
        if not _dict_keys_unique_in_order(
            raw, item, pos + 6, item_limit, b"      ", b"\n    }"
        ):
            return False
        pos = item_limit
        if idx + 1 < total_items:
            if raw[pos : pos + 1] != b",":
                return False
            pos += 1
    return pos == sec_end


def _try_surgical_splice(
    raw: bytes,
    data: dict,
    keys: tuple[str, ...],
    old_ver: str,
    new_ver: str,
    slot_count: int,
    *,
    verify_full_loads: bool,
) -> bytes | None:
    """Splice canonical 2-space UTF-8 JSON in C `bytes`; return `None` to fall back to `json.dumps`."""
    if (
        slot_count < 1
        or slot_count > _MAX_SURGICAL_SPLICE_SLOTS
        or type(data) is not dict
        or not _is_plain_json_str(old_ver)
        or not _is_plain_json_str(new_ver)
    ):
        return None
    for k in keys:
        if k != "*" and not _is_plain_json_str(k):
            return None

    if not (raw.startswith(b'{\n  "') and raw.endswith(b"\n}\n")):
        return None

    raw_len = len(raw)
    if not _verify_canonical_no_escape_and_unique_keys(raw, data):
        return None

    n_keys = len(keys)
    leaf_key = keys[-1]
    if leaf_key == "*":
        return None
    leaf_key_b = leaf_key.encode("utf-8")
    leaf_indent = b"  " * n_keys

    if n_keys == 1:
        sec_start = 1
        sec_end = raw_len - 2
    elif keys[0] != "*":
        if keys[0] not in data:
            return None
        k0_b = keys[0].encode("utf-8")
        open_ch = b"[" if keys[1] == "*" else b"{"
        close_seq = b"\n  ]" if keys[1] == "*" else b"\n  }"
        hdr = b'\n  "' + k0_b + b'": ' + open_ch + b"\n"
        first_hdr = raw.find(hdr)
        if first_hdr < 0:
            return None
        sec_start = first_hdr + len(hdr) - 1
        top_keys = list(data)
        idx0 = top_keys.index(keys[0])
        cand_end = raw_len - 3 - len(close_seq)
        if idx0 + 1 == len(top_keys):
            if cand_end > sec_start and raw[cand_end : raw_len - 3] == close_seq:
                sec_end = cand_end
            else:
                sec_end = raw.find(close_seq, sec_start + 1)
                if sec_end < 0:
                    return None
        else:
            next_k = top_keys[idx0 + 1]
            if type(next_k) is not str or not _is_plain_json_str(next_k):
                return None
            next_hdr = close_seq + b',\n  "' + next_k.encode("utf-8") + b'": '
            sec_end = raw.rfind(next_hdr, sec_start + 1)
            if sec_end < 0:
                sec_end = raw.find(close_seq, sec_start + 1)
                if sec_end < 0:
                    return None
        if (
            raw.find(close_seq, sec_start + 1, sec_end) >= 0
            or raw.find(hdr, sec_start, sec_end) >= 0
            or raw.find(hdr, sec_end) >= 0
        ):
            return None
    else:
        return None

    scan_end = sec_end + 1
    field_prefix = b"\n" + leaf_indent + b'"' + leaf_key_b + b'": '
    old_token = field_prefix + b'"' + old_ver.encode("utf-8") + b'"'
    new_token = field_prefix + b'"' + new_ver.encode("utf-8") + b'"'

    if slot_count == 1:
        pos1 = raw.find(field_prefix, sec_start, scan_end)
        if (
            pos1 < 0
            or raw.find(field_prefix, pos1 + len(field_prefix), scan_end) >= 0
        ):
            return None
        tok_end = pos1 + len(old_token)
        if raw[pos1:tok_end] != old_token:
            return None
        after_two = raw[tok_end : tok_end + 2]
        if not (after_two == b",\n" or after_two.startswith(b"\n")):
            return None
        spliced = raw[:pos1] + new_token + raw[tok_end:]
    else:
        p0 = raw.find(old_token, sec_start, scan_end)
        if p0 < 0:
            return None
        old_tok_len = len(old_token)
        if raw[p0 + old_tok_len : p0 + old_tok_len + 2] == b",\n":
            c_match = raw.count(old_token + b",\n", sec_start, scan_end)
            if c_match != slot_count:
                c_match += raw.count(old_token + b"\n", sec_start, scan_end)
        else:
            c_match = raw.count(old_token + b"\n", sec_start, scan_end)
            if c_match != slot_count:
                c_match += raw.count(old_token + b",\n", sec_start, scan_end)
        if c_match != slot_count:
            return None
        if raw.count(field_prefix, sec_start, scan_end) != slot_count:
            return None
        if (
            raw.find(old_token, 0, sec_start) < 0
            and raw.find(old_token, scan_end) < 0
        ):
            spliced = raw.replace(old_token, new_token)
        else:
            spliced = (
                raw[:sec_start]
                + raw[sec_start:scan_end].replace(old_token, new_token)
                + raw[scan_end:]
            )

    expected_spliced_len = raw_len + slot_count * (
        len(new_token) - len(old_token)
    )
    if len(spliced) != expected_spliced_len:
        return None

    algebraic_verified = False
    if not verify_full_loads:
        if n_keys == 1 and slot_count == 1:
            algebraic_verified = _top_level_keys_unique_in_order(raw, data)
        elif (
            n_keys == 3
            and keys[0] != "*"
            and keys[1] == "*"
            and keys[2] != "*"
            and isinstance(data.get(keys[0]), list)
            and len(data[keys[0]]) == slot_count
            and all(
                type(item) is dict and leaf_key in item
                for item in data[keys[0]]
            )
            and raw.count(b"\n    {\n", sec_start, scan_end) == slot_count
            and _top_level_keys_unique_in_order(raw, data)
            and _array_dicts_unique_in_order(
                raw, sec_start, sec_end, data[keys[0]]
            )
        ):
            algebraic_verified = True

    if verify_full_loads or not algebraic_verified:
        try:
            parsed_spliced = json.loads(spliced)
        except ValueError:
            return None
        if parsed_spliced != data or tuple(parsed_spliced) != tuple(data):
            return None
    return spliced


def _resolve_splice_section_bounds(
    raw: bytes,
    data: dict,
    keys: tuple[str, ...],
    *,
    canonical_verified: bool = False,
) -> tuple[int, int] | None:
    raw_len = len(raw)
    n_keys = len(keys)
    if n_keys == 1:
        return 1, raw_len - 2
    if keys[0] == "*" or keys[0] not in data:
        return None
    k0_b = keys[0].encode("utf-8")
    open_ch = b"[" if keys[1] == "*" else b"{"
    close_seq = b"\n  ]" if keys[1] == "*" else b"\n  }"
    hdr = b'\n  "' + k0_b + b'": ' + open_ch + b"\n"
    first_hdr = raw.find(hdr)
    if first_hdr < 0:
        return None
    sec_start = first_hdr + len(hdr) - 1
    top_keys = list(data)
    idx0 = top_keys.index(keys[0])
    cand_end = raw_len - 3 - len(close_seq)
    if idx0 + 1 == len(top_keys):
        if cand_end > sec_start and raw[cand_end : raw_len - 3] == close_seq:
            sec_end = cand_end
        else:
            sec_end = raw.find(close_seq, sec_start + 1)
            if sec_end < 0:
                return None
    else:
        next_k = top_keys[idx0 + 1]
        if type(next_k) is not str or not _is_plain_json_str(next_k):
            return None
        next_hdr = close_seq + b',\n  "' + next_k.encode("utf-8") + b'": '
        sec_end = (
            raw.find(next_hdr, sec_start + 1)
            if canonical_verified
            else raw.rfind(next_hdr, sec_start + 1)
        )
        if sec_end < 0:
            sec_end = raw.find(close_seq, sec_start + 1)
            if sec_end < 0:
                return None
    if not canonical_verified and (
        raw.find(close_seq, sec_start + 1, sec_end) >= 0
        or raw.find(hdr, sec_start, sec_end) >= 0
        or raw.find(hdr, sec_end) >= 0
    ):
        return None
    return sec_start, sec_end


def _compile_fast_3key_schema_re(
    item0_obj: dict,
) -> re.Pattern[bytes] | None:
    """Compile & cache a literal-key possessive `*+` C regex for canonical `marketplace.json` items."""
    if not item0_obj:
        return None
    sig_parts: list[tuple[str, str, tuple[str, ...]]] = []
    for fk, fv in item0_obj.items():
        if type(fk) is not str or not _is_plain_json_str(fk):
            return None
        tfv = type(fv)
        if tfv is str:
            sig_parts.append((fk, "str", ()))
        elif tfv is list:
            if not fv:
                sig_parts.append((fk, "empty_list", ()))
            elif all(type(elem) is str for elem in fv):
                sig_parts.append((fk, "str_list", ()))
            else:
                return None
        elif tfv is dict:
            if not fv:
                sig_parts.append((fk, "empty_dict", ()))
            elif all(
                type(sk) is str and _is_plain_json_str(sk) and type(sv) is str
                for sk, sv in fv.items()
            ):
                sig_parts.append((fk, "str_dict", tuple(fv.keys())))
            else:
                return None
        else:
            return None

    schema_sig = tuple(sig_parts)
    cached = _FAST_3KEY_SCHEMA_CACHE.get(schema_sig)
    if cached is not None:
        return cached

    field_pats: list[bytes] = []
    total_fields = len(schema_sig)
    for idx, (fk, kind, subkeys) in enumerate(schema_sig):
        comma = b"," if idx + 1 < total_fields else b""
        fk_esc = re.escape(fk.encode("utf-8"))
        if kind == "str":
            field_pats.append(
                b'      "' + fk_esc + b'": "[^"]*+"' + comma + b"\\n"
            )
        elif kind == "empty_list":
            field_pats.append(
                b'      "' + fk_esc + b'": \\[\\]' + comma + b"\\n"
            )
        elif kind == "str_list":
            field_pats.append(
                b'      "'
                + fk_esc
                + b'": \\[\\n        "[^"]*+"(?:,\\n        "[^"]*+")*+\\n      \\]'
                + comma
                + b"\\n"
            )
        elif kind == "empty_dict":
            field_pats.append(
                b'      "' + fk_esc + b'": \\{\\}' + comma + b"\\n"
            )
        else:
            sub_lines: list[bytes] = []
            total_sub = len(subkeys)
            for s_idx, sk in enumerate(subkeys):
                s_comma = b"," if s_idx + 1 < total_sub else b""
                sub_lines.append(
                    b'        "'
                    + re.escape(sk.encode("utf-8"))
                    + b'": "[^"]*+"'
                    + s_comma
                    + b"\\n"
                )
            field_pats.append(
                b'      "'
                + fk_esc
                + b'": \\{\\n'
                + b"".join(sub_lines)
                + b"      \\}"
                + comma
                + b"\\n"
            )

    item_pat = b"    \\{\\n" + b"".join(field_pats) + b"    \\}"
    compiled = re.compile(
        b"\\n" + item_pat + b"(?:,\\n" + item_pat + b")*+\\Z"
    )
    if len(_FAST_3KEY_SCHEMA_CACHE) >= _MAX_FAST_3KEY_SCHEMAS:
        del _FAST_3KEY_SCHEMA_CACHE[next(iter(_FAST_3KEY_SCHEMA_CACHE))]
    _FAST_3KEY_SCHEMA_CACHE[schema_sig] = compiled
    return compiled


def _encode_plain_canonical_json(
    obj: object,
    indent: bytes = b"",
) -> bytes | None:
    """Serialize escape-free, float-free Python JSON structures to canonical `indent=2` UTF-8 bytes."""
    t = type(obj)
    if t is str:
        if not _is_plain_json_str(obj):
            return None
        return b'"' + obj.encode("utf-8") + b'"'
    if t is bool:
        return b"true" if obj else b"false"
    if obj is None:
        return b"null"
    if t is int:
        return str(obj).encode("ascii")
    if t is list:
        if not obj:
            return b"[]"
        child_indent = indent + b"  "
        enc_items: list[bytes] = []
        for elem in obj:
            enc_el = _encode_plain_canonical_json(elem, child_indent)
            if enc_el is None:
                return None
            enc_items.append(child_indent + enc_el)
        return b"[\n" + b",\n".join(enc_items) + b"\n" + indent + b"]"
    if t is dict:
        if not obj:
            return b"{}"
        child_indent = indent + b"  "
        enc_pairs: list[bytes] = []
        for dk, dv in obj.items():
            if type(dk) is not str or not _is_plain_json_str(dk):
                return None
            enc_v = _encode_plain_canonical_json(dv, child_indent)
            if enc_v is None:
                return None
            enc_pairs.append(
                child_indent + b'"' + dk.encode("utf-8") + b'": ' + enc_v
            )
        return b"{\n" + b",\n".join(enc_pairs) + b"\n" + indent + b"}"
    return None


def _fast_probe_3key(
    raw: bytes,
    keys: tuple[str, ...],
    *,
    known_data: dict | None = None,
    expected_old_ver: str | None = None,
) -> tuple[int, int, int, str, bytes, dict] | None:
    """Verify canonical 3-key `(k0, '*', k2)` UTF-8 manifest in C without full `json.loads`."""
    if (
        len(keys) != 3
        or keys[0] == "*"
        or keys[1] != "*"
        or keys[2] == "*"
        or len(raw) <= 512
        or not (raw.startswith(b'{\n  "') and raw.endswith(b"\n}\n"))
    ):
        return None
    k0, _, k2 = keys
    if not _is_plain_json_str(k0) or not _is_plain_json_str(k2):
        return None

    # Reject `\r`, `\\`, and control chars `0x00..0x09, 0x0b..0x1f` in one zero-alloc C pass.
    if raw.translate(None, _FAST_3KEY_SAFE_BYTES):
        return None

    hdr = b'\n  "' + k0.encode("utf-8") + b'": [\n'
    first_hdr = raw.find(hdr)
    if first_hdr < 0:
        return None
    sec_s = first_hdr + len(hdr) - 1
    if raw[sec_s : sec_s + 7] != b"\n    {\n":
        return None
    end0 = raw.find(b"\n    }", sec_s + 7)
    if end0 < 0:
        return None
    item0_end = end0 + 6
    sec_e = raw.find(b"\n  ]", item0_end)
    if sec_e < 0:
        return None
    after_arr = sec_e + 4
    if not (
        (after_arr + 3 == len(raw) and raw[after_arr:] == b"\n}\n")
        or raw[after_arr : after_arr + 5] == b',\n  "'
    ):
        return None

    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return None

    shell_raw = raw[:item0_end] + raw[sec_e:]
    if known_data is not None:
        if expected_old_ver is None or not _is_plain_json_str(expected_old_ver):
            return None
        known_seq = known_data.get(k0)
        if (
            type(known_seq) is not list
            or not known_seq
            or type(known_seq[0]) is not dict
            or k2 not in known_seq[0]
        ):
            return None
        item0_obj = {
            fk: (expected_old_ver if fk == k2 else fv)
            for fk, fv in known_seq[0].items()
        }
        shell_data = {
            tk: ([item0_obj] if tk == k0 else tv)
            for tk, tv in known_data.items()
        }
        enc_shell = _encode_plain_canonical_json(shell_data)
        if enc_shell is None or (enc_shell + b"\n") != shell_raw:
            return None
        old_ver = expected_old_ver
    else:
        try:
            shell_data = json.loads(shell_raw)
        except ValueError:
            return None
        if (
            type(shell_data) is not dict
            or not _verify_canonical_no_escape_and_unique_keys(
                shell_raw, shell_data
            )
        ):
            return None
        seq0 = shell_data.get(k0)
        if type(seq0) is not list or len(seq0) != 1 or type(seq0[0]) is not dict:
            return None
        item0_obj = seq0[0]
        if k2 not in item0_obj:
            return None
        old_ver = item0_obj[k2]
        if type(old_ver) is not str or not _is_plain_json_str(old_ver):
            return None

    schema_re = _compile_fast_3key_schema_re(item0_obj)
    if schema_re is None:
        return None
    m = schema_re.match(raw, sec_s, sec_e)
    if m is None or m.end() != sec_e:
        return None

    slot_count = raw.count(b"\n    {\n", sec_s, sec_e)
    if slot_count < 1:
        return None

    item0_raw = raw[sec_s + 1 : item0_end]
    if 2 * raw.count(b"\n", sec_s, sec_e) - raw.count(
        b'"', sec_s, sec_e
    ) != slot_count * (
        2 * (1 + item0_raw.count(b"\n")) - item0_raw.count(b'"')
    ):
        return None

    k2_suffix = b"\n" if tuple(item0_obj.keys())[-1] == k2 else b",\n"
    old_token_term = (
        b'\n      "'
        + k2.encode("utf-8")
        + b'": "'
        + old_ver.encode("utf-8")
        + b'"'
        + k2_suffix
    )
    if raw.count(old_token_term, sec_s, sec_e + 1) != slot_count:
        return None

    return sec_s, sec_e, slot_count, old_ver, k2_suffix, shell_data


def _splice_verified_3key_section(
    raw: bytes,
    k2: str,
    old_ver: str,
    new_ver: str,
    sec_s: int,
    sec_e: int,
    slot_count: int,
    k2_suffix: bytes,
) -> bytes | None:
    field_prefix = b'\n      "' + k2.encode("utf-8") + b'": "'
    old_tok = field_prefix + old_ver.encode("utf-8") + b'"' + k2_suffix
    new_tok = field_prefix + new_ver.encode("utf-8") + b'"' + k2_suffix
    scan_end = sec_e + 1
    raw_len = len(raw)
    if (
        raw.find(old_tok, 0, sec_s) < 0
        and raw.find(old_tok, scan_end) < 0
    ):
        spliced = raw.replace(old_tok, new_tok)
    else:
        spliced = (
            raw[:sec_s]
            + raw[sec_s:scan_end].replace(old_tok, new_tok)
            + raw[scan_end:]
        )
    expected_len = raw_len + slot_count * (len(new_tok) - len(old_tok))
    if len(spliced) != expected_len:
        return None
    return spliced


def _try_snapshot_verified_splice(
    raw: bytes,
    data: dict,
    keys: tuple[str, ...],
    old_ver: str,
    new_ver: str,
    slot_count: int,
    *,
    _uniform_verified: bool = False,
) -> bytes | None:
    """Unlimited-slot 2-scan C splice when `data` is snapshot-verified against `raw`."""
    if (
        slot_count < 1
        or type(data) is not dict
        or not _is_plain_json_str(old_ver)
        or not _is_plain_json_str(new_ver)
    ):
        return None
    for k in keys:
        if k != "*" and not _is_plain_json_str(k):
            return None

    leaf_key = keys[-1]
    if leaf_key == "*":
        return None

    if not (raw.startswith(b'{\n  "') and raw.endswith(b"\n}\n")):
        return None

    if (
        slot_count >= 2
        and len(keys) == 3
        and keys[0] != "*"
        and keys[1] == "*"
        and keys[2] != "*"
    ):
        probed = _fast_probe_3key(
            raw, keys, known_data=data, expected_old_ver=old_ver
        )
        if probed is not None:
            p_sec_s, p_sec_e, p_slots, p_old_ver, p_suffix, _p_shell = probed
            k0 = keys[0]
            data_seq = data.get(k0)
            if (
                p_slots == slot_count
                and p_old_ver == old_ver
                and type(data_seq) is list
                and len(data_seq) == slot_count
            ):
                return _splice_verified_3key_section(
                    raw,
                    leaf_key,
                    old_ver,
                    new_ver,
                    p_sec_s,
                    p_sec_e,
                    slot_count,
                    p_suffix,
                )

    if not _verify_canonical_no_escape_and_unique_keys(raw, data):
        return None

    sec_bounds = _resolve_splice_section_bounds(
        raw,
        data,
        keys,
        canonical_verified=True,
    )
    if sec_bounds is None:
        return None
    sec_start, sec_end = sec_bounds
    scan_end = sec_end + 1

    n_keys = len(keys)
    leaf_indent = b"  " * n_keys
    field_prefix = b"\n" + leaf_indent + b'"' + leaf_key.encode("utf-8") + b'": '
    old_token = field_prefix + b'"' + old_ver.encode("utf-8") + b'"'
    new_token = field_prefix + b'"' + new_ver.encode("utf-8") + b'"'

    if slot_count == 1:
        pos1 = raw.find(field_prefix, sec_start, scan_end)
        if (
            pos1 < 0
            or raw.find(field_prefix, pos1 + len(field_prefix), scan_end) >= 0
        ):
            return None
        tok_end = pos1 + len(old_token)
        if raw[pos1:tok_end] != old_token:
            return None
        after_two = raw[tok_end : tok_end + 2]
        if not (after_two == b",\n" or after_two.startswith(b"\n")):
            return None
        return raw[:pos1] + new_token + raw[tok_end:]

    if raw.count(field_prefix, sec_start, scan_end) != slot_count:
        return None
    if (
        not _uniform_verified
        and len(new_token) == len(old_token)
        and raw.count(old_token, sec_start, scan_end) != slot_count
    ):
        return None

    raw_len = len(raw)
    if (
        sec_start <= 128
        and raw_len - scan_end <= 128
        and raw.find(old_token, 0, sec_start) < 0
        and raw.find(old_token, scan_end) < 0
    ):
        spliced = raw.replace(old_token, new_token)
    else:
        spliced = (
            raw[:sec_start]
            + raw[sec_start:scan_end].replace(old_token, new_token)
            + raw[scan_end:]
        )
    expected_spliced_len = raw_len + slot_count * (
        len(new_token) - len(old_token)
    )
    if len(spliced) != expected_spliced_len:
        return None
    return spliced


def _write_all_bytes(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    total = len(payload)
    written = 0
    while written < total:
        chunk_n = os.write(fd, view[written:])
        if chunk_n <= 0:
            raise OSError(errno.EIO, "short write while staging version manifest")
        written += chunk_n


def set_group_version(
    root: Path,
    group: str,
    version: str,
    payloads: dict[str, dict] | None = None,
) -> None:
    group_spec = VERSION_GROUPS[group]
    root_str = os.fspath(root)
    stored_ver = sys.intern(version) if len(version) <= 64 else version
    pending_writes: list[tuple[str, bytes, int | None, dict | None]] = []

    for relative, keys in group_spec.items():
        dst_path = os.path.join(root_str, relative)
        if payloads is not None and relative in payloads:
            data = payloads[relative]
            raw: bytes | None = None
            existing_mode: int | None = None
            try:
                raw, existing_mode = _read_bytes_and_mode(dst_path)
            except FileNotFoundError:
                pass

            unmutated = False
            if raw is not None and type(data) is dict:
                snap = _PAYLOAD_SNAPSHOTS.get(id(data))
                if snap is not None and snap[0] == raw:
                    try:
                        unmutated = marshal.dumps(data) == snap[1]
                    except (ValueError, TypeError, RecursionError):
                        unmutated = False

            changed, slot_count, uniform_old = _inspect_and_assign(
                data, keys, stored_ver, mutate=False
            )

            if not changed and unmutated:
                uniform_old = None
                continue

            if changed:
                _PAYLOAD_SNAPSHOTS.pop(id(data), None)
                _inspect_and_assign(data, keys, stored_ver, mutate=True)

            out_bytes: bytes | None = None
            if raw is not None and uniform_old is not None:
                if not changed:
                    parsed_raw = json.loads(raw)
                    if parsed_raw == data and (
                        type(parsed_raw) is not dict
                        or type(data) is not dict
                        or tuple(parsed_raw) == tuple(data)
                    ):
                        uniform_old = None
                        continue
                elif unmutated:
                    out_bytes = _try_snapshot_verified_splice(
                        raw,
                        data,
                        keys,
                        uniform_old,
                        stored_ver,
                        slot_count,
                        _uniform_verified=True,
                    )
                else:
                    out_bytes = _try_surgical_splice(
                        raw,
                        data,
                        keys,
                        uniform_old,
                        stored_ver,
                        slot_count,
                        verify_full_loads=True,
                    )
            uniform_old = None
            if out_bytes is None:
                out_bytes = (
                    json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                ).encode("utf-8")
                if raw is not None and out_bytes == raw:
                    continue
            pending_writes.append(
                (dst_path, out_bytes, existing_mode, data if type(data) is dict else None)
            )
        else:
            raw_disk, disk_mode = _read_bytes_and_mode(dst_path)
            if (
                payloads is None
                and len(keys) == 3
                and keys[0] != "*"
                and keys[1] == "*"
                and keys[2] != "*"
                and _is_plain_json_str(stored_ver)
            ):
                probed_disk = _fast_probe_3key(raw_disk, keys)
                if probed_disk is not None:
                    (
                        d_sec_s,
                        d_sec_e,
                        d_slots,
                        d_old_ver,
                        d_suffix,
                        _d_shell,
                    ) = probed_disk
                    if d_old_ver == stored_ver:
                        continue
                    fast_out = _splice_verified_3key_section(
                        raw_disk,
                        keys[2],
                        d_old_ver,
                        stored_ver,
                        d_sec_s,
                        d_sec_e,
                        d_slots,
                        d_suffix,
                    )
                    if fast_out is not None:
                        if fast_out != raw_disk:
                            pending_writes.append(
                                (dst_path, fast_out, disk_mode, None)
                            )
                        continue

            data = json.loads(raw_disk)
            if payloads is not None:
                payloads[relative] = data
            changed, slot_count, uniform_old = _inspect_and_assign(
                data, keys, stored_ver, mutate=True
            )
            if not changed:
                uniform_old = None
                if payloads is not None and type(data) is dict:
                    _record_payload_snapshot(data, raw_disk)
                continue

            out_bytes = None
            if uniform_old is not None:
                out_bytes = _try_snapshot_verified_splice(
                    raw_disk,
                    data,
                    keys,
                    uniform_old,
                    stored_ver,
                    slot_count,
                    _uniform_verified=True,
                )
            uniform_old = None
            if out_bytes is None:
                out_bytes = (
                    json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                ).encode("utf-8")
            if out_bytes == raw_disk:
                if payloads is not None and type(data) is dict:
                    _record_payload_snapshot(data, raw_disk)
                continue
            pending_writes.append(
                (
                    dst_path,
                    out_bytes,
                    disk_mode,
                    data if (payloads is not None and type(data) is dict) else None,
                )
            )

    if not pending_writes:
        return

    pid = os.getpid()
    staged: list[tuple[str, str, bytes, dict | None]] = []
    try:
        for dst_path, out_bytes, existing_mode, snap_dict in pending_writes:
            parent_dir, base_name = os.path.split(dst_path)
            tmp_path = os.path.join(
                parent_dir,
                f".{base_name}.versions-tmp-{pid}-{next(_TMP_SEQ)}",
            )
            fd = os.open(
                tmp_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
                0o666,
            )
            staged.append((tmp_path, dst_path, out_bytes, snap_dict))
            try:
                _write_all_bytes(fd, out_bytes)
            finally:
                os.close(fd)
            if existing_mode is not None:
                os.chmod(tmp_path, existing_mode)

        while staged:
            tmp_path, dst_path, committed_bytes, snap_dict = staged[0]
            os.replace(tmp_path, dst_path)
            staged.pop(0)
            if snap_dict is not None:
                _record_payload_snapshot(snap_dict, committed_bytes)
    except BaseException:
        for tmp_path, _, _, _ in staged:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _check_groups(root: Path, groups: tuple[str, ...]) -> dict[str, str]:
    summary: dict[str, str] = {}
    for group in groups:
        if group not in VERSION_GROUPS:
            raise ValueError(f"unknown version group: {group!r}")
        found = group_versions(root, group)
        distinct = {str(v) for _, v in found}
        if not found or len(distinct) != 1:
            raise ValueError(
                f"version group {group!r} must share one x.y.z version: {sorted(found)}"
            )
        ver = next(iter(distinct))
        if _SEMVER_RE.fullmatch(ver) is None:
            raise ValueError(
                f"version group {group!r} must share one x.y.z version: {sorted(found)}"
            )
        summary[group] = ver
    return summary


def main(argv: list[str] | tuple[str, ...] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    target_root = ROOT
    group_arg: str | None = None
    set_ver: str | None = None

    # Fast-path common CLI flags without importing `argparse`.
    if args == [] or args == ["--check"]:
        pass
    elif (
        len(args) == 2
        and args[0] == "--group"
        and args[1] in VERSION_GROUPS
    ):
        group_arg = args[1]
    elif (
        len(args) == 3
        and "--check" in args
        and "--group" in args
        and args.index("--group") + 1 < 3
        and args[args.index("--group") + 1] != "--check"
        and args[args.index("--group") + 1] in VERSION_GROUPS
    ):
        group_arg = args[args.index("--group") + 1]
    elif (
        len(args) == 4
        and "--group" in args
        and "--set" in args
        and args.index("--group") in (0, 2)
        and args.index("--set") in (0, 2)
        and args[args.index("--group") + 1] in VERSION_GROUPS
    ):
        group_arg = args[args.index("--group") + 1]
        set_ver = args[args.index("--set") + 1]
    else:
        import argparse

        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument(
            "--check",
            action="store_true",
            help="Verify that every file in the selected version group(s) shares one x.y.z version.",
        )
        parser.add_argument(
            "--group",
            choices=tuple(VERSION_GROUPS),
            default=None,
            help="Target version group name.",
        )
        parser.add_argument(
            "--set",
            dest="set_version",
            metavar="VERSION",
            default=None,
            help="Set every file in --group to VERSION (major.minor.patch).",
        )
        parser.add_argument(
            "--root",
            type=Path,
            default=ROOT,
            help="Repository root path.",
        )
        ns = parser.parse_args(args)
        if ns.set_version is not None and ns.group is None:
            parser.error("--set requires --group")
        target_root = ns.root
        group_arg = ns.group
        set_ver = ns.set_version

    try:
        if set_ver is not None:
            assert group_arg is not None
            if _SEMVER_RE.fullmatch(set_ver) is None:
                raise ValueError(f"version must be major.minor.patch: {set_ver!r}")
            set_group_version(target_root, group_arg, set_ver)
            print(json.dumps({"group": group_arg, "version": set_ver}, sort_keys=True))
            return 0

        selected = (group_arg,) if group_arg is not None else tuple(VERSION_GROUPS)
        summary = _check_groups(target_root, selected)
        print(json.dumps(summary, sort_keys=True))
        return 0
    except (ValueError, KeyError, OSError) as exc:
        print(f"version group check failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
