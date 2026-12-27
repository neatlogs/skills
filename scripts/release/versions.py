"""Explicit version groups. Every file in a group carries one version; CI validates each group.

- skills: the published skills and legacy marketplace, released by weekly.py with skills-v* tags.
- neatlogs-plugin-preview: the unified plugin, listed only in preview/ until a compatible CLI is
  published. It is not released by weekly.py.
"""
from __future__ import annotations

import errno
import itertools
import json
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


def group_versions(
    root: Path,
    group: str,
    payloads: dict[str, dict] | None = None,
) -> list[tuple[str, object]]:
    """Every (file, version) in the group, one entry per versioned value."""
    found: list[tuple[str, object]] = []
    root_str = os.fspath(root)
    for relative, keys in VERSION_GROUPS[group].items():
        data = _read(os.path.join(root_str, relative))
        if payloads is not None:
            payloads[relative] = data
        for value in _values(data, keys):
            found.append((relative, value))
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


def _has_noncanonical_spacing_exact(buf: bytes) -> bool:
    return (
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
    )


def _has_noncanonical_spacing(buf: bytes) -> bool:
    if len(buf) > 16384:
        shrunk = buf.translate(None, _SPACING_FILTER_DELETE)
        if not (
            _RE_SPACING_COLON.search(shrunk) is not None
            or _RE_SPACING_LBRACK.search(shrunk) is not None
            or _RE_SPACING_LBRACE.search(shrunk) is not None
            or b" \n" in shrunk
            or b" ,\n" in shrunk
            or b'\n "' in shrunk
            or b'\n   "' in shrunk
            or b'\n     "' in shrunk
            or b'", "' in shrunk
            or b'}, "' in shrunk
            or b'], "' in shrunk
        ):
            return False
    return _has_noncanonical_spacing_exact(buf)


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

    if not (
        raw.startswith(b'{\n  "')
        and raw.endswith(b"\n}\n")
        and b"\r" not in raw
        and b"\t" not in raw
        and b"\\" not in raw
    ):
        return None

    raw_len = len(raw)
    if _has_noncanonical_spacing(raw):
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
    pending_writes: list[tuple[str, bytes, int | None]] = []

    for relative, keys in group_spec.items():
        dst_path = os.path.join(root_str, relative)
        if payloads is not None and relative in payloads:
            data = payloads[relative]
            changed, slot_count, uniform_old = _inspect_and_assign(
                data, keys, version, mutate=False
            )
            if not changed and os.path.isfile(dst_path):
                continue

            raw: bytes | None = None
            existing_mode: int | None = None
            try:
                raw, existing_mode = _read_bytes_and_mode(dst_path)
            except FileNotFoundError:
                pass

            if changed:
                _inspect_and_assign(data, keys, version, mutate=True)

            out_bytes: bytes | None = None
            if raw is not None and uniform_old is not None:
                if not changed and json.loads(raw) == data:
                    continue
                out_bytes = _try_surgical_splice(
                    raw,
                    data,
                    keys,
                    uniform_old,
                    version,
                    slot_count,
                    verify_full_loads=True,
                )
            if out_bytes is None:
                out_bytes = (
                    json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                ).encode("utf-8")
                if raw is not None and out_bytes == raw:
                    continue
            pending_writes.append((dst_path, out_bytes, existing_mode))
        else:
            raw_disk, disk_mode = _read_bytes_and_mode(dst_path)
            data = json.loads(raw_disk)
            if payloads is not None:
                payloads[relative] = data
            changed, slot_count, uniform_old = _inspect_and_assign(
                data, keys, version, mutate=True
            )
            if not changed:
                continue

            out_bytes = None
            if uniform_old is not None:
                out_bytes = _try_surgical_splice(
                    raw_disk,
                    data,
                    keys,
                    uniform_old,
                    version,
                    slot_count,
                    verify_full_loads=(len(raw_disk) <= 65536),
                )
            if out_bytes is None:
                out_bytes = (
                    json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                ).encode("utf-8")
            if out_bytes == raw_disk:
                continue
            pending_writes.append((dst_path, out_bytes, disk_mode))

    if not pending_writes:
        return

    pid = os.getpid()
    staged: list[tuple[str, str]] = []
    try:
        for dst_path, out_bytes, existing_mode in pending_writes:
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
            staged.append((tmp_path, dst_path))
            try:
                _write_all_bytes(fd, out_bytes)
            finally:
                os.close(fd)
            if existing_mode is not None:
                os.chmod(tmp_path, existing_mode)

        while staged:
            tmp_path, dst_path = staged[0]
            os.replace(tmp_path, dst_path)
            staged.pop(0)
    except BaseException:
        for tmp_path, _ in staged:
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
