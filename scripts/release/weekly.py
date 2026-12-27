"""Plan and optionally apply the next daily Skills release."""
from __future__ import annotations

import _thread
import binascii
from collections import deque
import json
import os
import re
import stat
import struct
import sys
import zlib
from pathlib import Path

TYPE_CHECKING = False
if TYPE_CHECKING:
    import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parent))
from versions import group_versions, set_group_version  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / ".claude-plugin/plugin.json"
RELEASE_PATHS = ("skills", "contracts", ".claude-plugin", "README.md", "CHANGELOG.md")
GROUP = "skills"
VERSION = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_SHA1_HEX_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA1_HEX_BYTES_RE = re.compile(rb"^[0-9a-f]{40}$")
_HEX_40_OR_64_BYTES_RE = re.compile(rb"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_PACKED_SKILL_TAG_RE = re.compile(
    rb" refs/tags/(skills-v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*))\r?(?:\n|\Z)"
)
_GIT_OVERRIDE_ENV_VARS = (
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_REPLACE_REF_BASE",
)
_PER_WORKTREE_REF_PREFIXES = (
    "refs/bisect/",
    "refs/worktree/",
    "refs/rewritten/",
)
_SAFE_GIT_V1_EXTENSIONS = frozenset(
    {
        "noop",
        "noop-v1",
        "worktreeconfig",
        "preciousobjects",
        "relativeworktrees",
    }
)
_O_BINARY = getattr(os, "O_BINARY", 0)
_HAS_PREAD = hasattr(os, "pread")
_PREAD_LOCK = _thread.allocate_lock()

_IDX_V2_MAGIC = b"\xfftOc\x00\x00\x00\x02"
_PACK_V2_MAGIC = b"PACK\x00\x00\x00\x02"
_MIDX_MAGIC = b"MIDX"
_MIDX_OIDL_LEAF_MAX_ENTRIES = 204
_SEMVER_TAG_BYTES_RE = re.compile(rb"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_OBJ_COMMIT = 1
_OBJ_TREE = 2
_OBJ_BLOB = 3
_OBJ_TAG = 4
_OBJ_OFS_DELTA = 6
_OBJ_REF_DELTA = 7

_MAX_SYMREF_HOPS = 8
_MAX_TAG_PEEL_HOPS = 8
_MAX_ANCESTOR_BFS_COMMITS = 128
_MAX_PACKED_ANCESTOR_COMMITS = 32768
_MAX_PACK_OBJECT_BYTES = 262144
_MAX_TREE_OBJECT_BYTES = 4_194_304
_MAX_DELTA_CHAIN_DEPTH = 64
_PACK_OBJ_CACHE_GEN_MAX_ENTRIES = 256
_PACK_OBJ_CACHE_GEN_MAX_BYTES = 8_388_608
_IDX_IN_MEMORY_MAX_BYTES = 16777216
_CGPH_MAGIC = b"CGPH"
_CG_PARENT_NONE = 0x70000000
_CG_EXTRA_EDGE_MASK = 0x80000000
_CG_PARENT_VALUE_MASK = 0x7FFFFFFF
_COMMIT_GRAPH_MAX_BYTES = 67108864
_COMMIT_GRAPH_MAX_CHAIN_LAYERS = 64
_UNPACK_1I = struct.Struct(">I").unpack_from
_UNPACK_2I = struct.Struct(">2I").unpack_from
_UNPACK_3I = struct.Struct(">3I").unpack_from
_ANC_HEAD_QUEUED = 1
_ANC_FROM_TAG = 2
_ANC_HEAD_EXPANDED = 4
_PACK_READAHEAD_WINDOW_BYTES = 131072
_PACK_COMMIT_HEADER_PROBE_BYTES = 512
_COMMIT_STREAM_CHUNK_BYTES = 4096
_MAX_COMMIT_HEADER_STREAM_BYTES = 65536
_LOOSE_HEADER_READ_BYTES = 1024
_MAX_LOOSE_TREE_DECOMPRESSED_BYTES = 65536
_MAX_LOOSE_TREE_COMPRESSED_BYTES = 66560
_TREE_BSEARCH_MIN_BYTES = 2048
_TREE_BSEARCH_MAX_WANTED = 32
_TREE_BSEARCH_LEAF_BYTES = 512
_TREE_STRATIFIED_BSEARCH_MIN_BYTES = 32768
_TREE_STRATIFIED_LEAF_BYTES = 256
_VALID_GIT_TREE_MODES = frozenset(
    {b"40000", b"040000", b"100644", b"100664", b"100755", b"120000", b"160000"}
)
_PACKED_REFS_BSEARCH_MIN_BYTES = 65536
_PACKED_REFS_HEADER_PROBE_BYTES = 256
_PACKED_REFS_PROBE_HALF_WINDOW = 128
_PACKED_REFS_PROBE_EXPAND_BYTES = 256
_PACKED_REFS_LEAF_SPAN_BYTES = 512
_PACKED_REFS_LEAF_EXTRA_BYTES = 512
_PACKED_REFS_MAX_LINE_SCAN_BYTES = 65536
_SKILL_TAG_PREFIX_KEY = b"refs/tags/skills-v"
_SKILL_TAG_UPPER_KEY = b"refs/tags/skills-v\xff"
_SKILL_TAG_NEEDLE = b" refs/tags/skills-v"


def __getattr__(name: str) -> object:
    if name == "subprocess":
        import subprocess as _sp

        globals()["subprocess"] = _sp
        return _sp
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _pread_fallback(fd: int, size: int, offset: int) -> bytes:
    with _PREAD_LOCK:
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, size)


def _os_pread(fd: int, size: int, offset: int) -> bytes:
    if _HAS_PREAD:
        pread_fn = getattr(os, "pread", None)
        if pread_fn is not None:
            return pread_fn(fd, size, offset)
    return _pread_fallback(fd, size, offset)


def git(*args: str, check: bool = True, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    sp = globals().get("subprocess")
    if sp is None:
        import subprocess as sp

        globals()["subprocess"] = sp
    return sp.run(
        ["git", *args],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=check,
        timeout=timeout,
    )


def read_json(path: Path) -> dict:
    with open(path, "rb") as fh:
        return json.loads(fh.read())


def _strip_git_config_comment(line: str) -> str:
    in_quotes = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
        elif not in_quotes and ch in ("#", ";"):
            return line[:idx]
    return line


def _has_unsupported_git_extensions(common_dir: str) -> bool:
    cfg_path = os.path.join(common_dir, "config")
    try:
        with open(cfg_path, "rb") as fh:
            raw = fh.read(1048577)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if len(raw) > 1048576:
        return True

    low = raw.lower()
    if b"extensions" not in low:
        rfv_count = low.count(b"repositoryformatversion")
        if rfv_count == 0:
            return False
        if rfv_count == 1 and (
            b"\trepositoryformatversion = 0\n" in low
            or b" repositoryformatversion = 0\n" in low
            or b"\trepositoryformatversion = 0\r\n" in low
        ):
            return False

    try:
        text = raw.decode("utf-8", errors="replace")
    except Exception:
        return True

    section = ""
    has_subsection = False
    repo_version = 0
    has_includes = False
    extensions: list[tuple[str, str]] = []

    for raw_line in text.splitlines():
        cleaned = _strip_git_config_comment(raw_line).strip()
        if not cleaned:
            continue
        if cleaned.startswith("[") and cleaned.endswith("]"):
            inner = cleaned[1:-1].strip()
            if '"' in inner or " " in inner or "\t" in inner:
                sec_name = inner.split(None, 1)[0].split('"', 1)[0].strip().lower()
                section = sec_name
                has_subsection = True
            else:
                section = inner.lower()
                has_subsection = False
            if section in ("include", "includeif"):
                has_includes = True
            continue

        if "=" in cleaned:
            k_part, v_part = cleaned.split("=", 1)
            key = k_part.strip().lower()
            val = v_part.strip().strip('"')
        else:
            key = cleaned.lower()
            val = "true"

        if not has_subsection and section == "core" and key == "repositoryformatversion":
            try:
                repo_version = int(val)
            except ValueError:
                return True
            if repo_version < 0 or repo_version > 1:
                return True
        elif not has_subsection and section == "extensions" and key:
            extensions.append((key, val.lower()))

    if repo_version >= 1 and has_includes:
        return True

    for ext_key, ext_val in extensions:
        if ext_key in _SAFE_GIT_V1_EXTENSIONS:
            continue
        if ext_key == "objectformat" and ext_val == "sha1":
            continue
        if ext_key == "refstorage" and ext_val == "files":
            continue
        return True
    return False


def _resolve_git_dirs(root: Path) -> tuple[str, str] | None:
    env = os.environ
    for var in _GIT_OVERRIDE_ENV_VARS:
        if var in env:
            return None
    root_str = os.fspath(root)
    dot_git = os.path.join(root_str, ".git")
    try:
        st = os.stat(dot_git)
    except OSError:
        return None

    if stat.S_ISDIR(st.st_mode):
        git_dir = dot_git
    elif stat.S_ISREG(st.st_mode):
        try:
            with open(dot_git, "rb") as fh:
                raw = fh.read().strip()
        except OSError:
            return None
        if not raw.startswith(b"gitdir:"):
            return None
        git_dir = os.path.normpath(os.path.join(root_str, os.fsdecode(raw[7:].strip())))
    else:
        return None

    try:
        with open(os.path.join(git_dir, "commondir"), "rb") as fh:
            common_rel = fh.read().strip()
    except FileNotFoundError:
        common_dir = git_dir
    except OSError:
        return None
    else:
        if not common_rel:
            return None
        common_dir = os.path.normpath(os.path.join(git_dir, os.fsdecode(common_rel)))

    if (
        os.path.exists(os.path.join(common_dir, "reftable"))
        or (git_dir != common_dir and os.path.exists(os.path.join(git_dir, "reftable")))
        or os.path.exists(os.path.join(common_dir, "objects", "info", "alternates"))
        or os.path.exists(os.path.join(common_dir, "refs", "replace"))
        or os.path.exists(os.path.join(common_dir, "info", "grafts"))
        or _has_unsupported_git_extensions(common_dir)
    ):
        return None
    return git_dir, common_dir


def _resolve_git_common_dir(root: Path) -> str | None:
    dirs = _resolve_git_dirs(root)
    return dirs[1] if dirs is not None else None


def _is_entry_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file(follow_symlinks=False) or (
            entry.is_symlink() and entry.is_file()
        )
    except OSError:
        return False


def _packed_line_oid_before(packed: bytes, space_pos: int) -> bytes | None:
    if space_pos == 40 or (space_pos > 40 and packed[space_pos - 41] == 10):
        cand = packed[space_pos - 40 : space_pos].lower()
        if _SHA1_HEX_BYTES_RE.fullmatch(cand) is not None:
            return cand
    if space_pos == 64 or (space_pos > 64 and packed[space_pos - 65] == 10):
        cand = packed[space_pos - 64 : space_pos].lower()
        if _HEX_40_OR_64_BYTES_RE.fullmatch(cand) is not None:
            return cand
    return None


def _packed_skill_tags_scan_window(packed: bytes) -> tuple[int, int] | None:
    """Bound regex scanning to `[first ' refs/tags/skills-v' .. last + trailing '^' line]`."""
    first = packed.find(_SKILL_TAG_NEEDLE)
    if first < 0:
        return None
    last = packed.rfind(_SKILL_TAG_NEEDLE)
    nl = packed.find(b"\n", last + len(_SKILL_TAG_NEEDLE))
    if nl < 0:
        return first, len(packed)
    end = nl + 1
    n = len(packed)
    if end < n and packed[end] == 94:  # '^'
        peel_nl = packed.find(b"\n", end + 1)
        end = n if peel_nl < 0 else peel_nl + 1
    return first, end


def _pread_exact(fd: int, length: int, offset: int) -> bytes | None:
    if length <= 0:
        return b""
    buf = _os_pread(fd, length, offset)
    if len(buf) == length:
        return buf
    if not buf:
        return None
    chunks = [buf]
    got = len(buf)
    while got < length:
        chunk = _os_pread(fd, length - got, offset + got)
        if not chunk:
            return None
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def _packed_refs_header_end_and_sorted(head_buf: bytes) -> tuple[int, bool]:
    if not head_buf.startswith(b"# pack-refs with:"):
        return 0, False
    nl = head_buf.find(b"\n")
    if nl < 0:
        return len(head_buf), False
    traits = head_buf[17:nl].split()
    return nl + 1, (b"sorted" in traits)


def _parse_complete_packed_records(
    chunk: bytes,
    is_eof: bool,
) -> list[tuple[int, int, bytes, bytes]] | None:
    """Parse complete `<oid> <refname>` (+ trailing `^<peeled>`) logical records from `chunk`."""
    records: list[tuple[int, int, bytes, bytes]] = []
    pos = 0
    n = len(chunk)
    prev_ref: bytes | None = None
    while pos < n:
        if chunk[pos] == 94:  # unexpected '^' at record boundary
            return None
        nl = chunk.find(b"\n", pos)
        if nl < 0:
            if not is_eof:
                break
            line_end = n
            next_pos = n
        else:
            line_end = nl
            next_pos = nl + 1

        if next_pos == n and not is_eof:
            break
        incomplete_peel = False
        while next_pos < n and chunk[next_pos] == 94:
            peel_nl = chunk.find(b"\n", next_pos + 1)
            if peel_nl < 0:
                if not is_eof:
                    incomplete_peel = True
                    break
                next_pos = n
                break
            next_pos = peel_nl + 1
            if next_pos == n and not is_eof:
                incomplete_peel = True
                break
        if incomplete_peel:
            break

        line = chunk[pos:line_end]
        if line.endswith(b"\r"):
            line = line[:-1]
        sp = line.find(b" ")
        if sp not in (40, 64) or sp + 1 >= len(line):
            return None
        ref_b = line[sp + 1 :]
        if prev_ref is not None and ref_b < prev_ref:
            return None
        prev_ref = ref_b
        records.append((pos, next_pos, line[:sp], ref_b))
        pos = next_pos
    return records


def _pread_packed_record_at(
    fd: int,
    li_lo: int,
    li_hi: int,
    pos: int,
) -> tuple[int, int, bytes, bytes] | None:
    """Read the complete logical record containing `pos` inside `[li_lo, li_hi)`, snapping off `^` lines."""
    back_off = max(li_lo, pos - _PACKED_REFS_PROBE_HALF_WINDOW)
    fwd_off = min(li_hi, pos + _PACKED_REFS_PROBE_HALF_WINDOW)
    buf = _pread_exact(fd, fwd_off - back_off, back_off)
    if buf is None:
        return None

    while True:
        rel = pos - back_off
        nl_before = buf.rfind(b"\n", 0, rel)
        if nl_before < 0:
            if back_off > li_lo:
                if (pos - back_off) >= _PACKED_REFS_MAX_LINE_SCAN_BYTES:
                    return None
                new_back = max(li_lo, back_off - _PACKED_REFS_PROBE_EXPAND_BYTES)
                prefix = _pread_exact(fd, back_off - new_back, new_back)
                if prefix is None:
                    return None
                buf = prefix + buf
                back_off = new_back
                continue
            line_start_rel = 0
        else:
            line_start_rel = nl_before + 1

        while line_start_rel < len(buf) and buf[line_start_rel] == 94:
            if line_start_rel == 0:
                break
            prev_nl = buf.rfind(b"\n", 0, line_start_rel - 1)
            if prev_nl < 0:
                if back_off == li_lo:
                    return None
                line_start_rel = -1
                break
            line_start_rel = prev_nl + 1

        if line_start_rel < 0 or (
            line_start_rel < len(buf) and buf[line_start_rel] == 94
        ):
            if back_off == li_lo or (pos - back_off) >= _PACKED_REFS_MAX_LINE_SCAN_BYTES:
                return None
            new_back = max(li_lo, back_off - 512)
            prefix = _pread_exact(fd, back_off - new_back, new_back)
            if prefix is None:
                return None
            buf = prefix + buf
            back_off = new_back
            continue
        break

    while True:
        line_nl = buf.find(b"\n", line_start_rel)
        if line_nl < 0:
            if fwd_off < li_hi:
                if (fwd_off - (back_off + line_start_rel)) >= _PACKED_REFS_MAX_LINE_SCAN_BYTES:
                    return None
                new_fwd = min(li_hi, fwd_off + _PACKED_REFS_PROBE_EXPAND_BYTES)
                suffix = _pread_exact(fd, new_fwd - fwd_off, fwd_off)
                if suffix is None:
                    return None
                buf = buf + suffix
                fwd_off = new_fwd
                continue
            line_end_rel = len(buf)
            next_rel = len(buf)
            break

        line_end_rel = line_nl
        next_rel = line_nl + 1
        need_more = False
        while True:
            if next_rel == len(buf):
                if fwd_off < li_hi:
                    need_more = True
                break
            if buf[next_rel] != 94:
                break
            peel_nl = buf.find(b"\n", next_rel + 1)
            if peel_nl < 0:
                if fwd_off < li_hi:
                    need_more = True
                    break
                next_rel = len(buf)
                break
            next_rel = peel_nl + 1
        if need_more:
            if (fwd_off - (back_off + line_start_rel)) >= _PACKED_REFS_MAX_LINE_SCAN_BYTES:
                return None
            new_fwd = min(li_hi, fwd_off + 512)
            suffix = _pread_exact(fd, new_fwd - fwd_off, fwd_off)
            if suffix is None:
                return None
            buf = buf + suffix
            fwd_off = new_fwd
            continue
        break

    line = buf[line_start_rel:line_end_rel]
    if line.endswith(b"\r"):
        line = line[:-1]
    sp = line.find(b" ")
    if sp not in (40, 64) or sp + 1 >= len(line):
        return None
    rec_start = back_off + line_start_rel
    rec_end = back_off + next_rel
    if rec_start < li_lo or rec_end > li_hi or rec_end <= rec_start:
        return None
    return rec_start, rec_end, line[:sp], line[sp + 1 :]


def _bsearch_packed_refs_lower_bound(
    fd: int,
    st_size: int,
    lo: int,
    hi: int,
    target_key: bytes,
) -> tuple[int, bytes, int] | None:
    """Binary-search sorted `packed-refs` in `[lo, hi)` for first record with `ref >= target_key`."""
    while hi - lo > _PACKED_REFS_LEAF_SPAN_BYTES:
        mid = (lo + hi) >> 1
        rec = _pread_packed_record_at(fd, lo, hi, mid)
        if rec is None:
            return None
        rec_start, rec_end, _, ref_b = rec
        if ref_b < target_key:
            lo = rec_end
        else:
            hi = rec_start

    if lo >= hi:
        return lo, b"", lo

    leaf_end = min(st_size, hi + _PACKED_REFS_LEAF_EXTRA_BYTES)
    leaf_buf = _pread_exact(fd, leaf_end - lo, lo)
    if leaf_buf is None:
        return None
    recs = _parse_complete_packed_records(leaf_buf, leaf_end == st_size)
    if recs is None:
        return None
    for r_start, r_end, _, ref_b in recs:
        abs_start = lo + r_start
        if abs_start >= hi:
            return hi, leaf_buf, lo
        if ref_b >= target_key:
            return abs_start, leaf_buf, lo
        if lo + r_end >= hi:
            return hi, leaf_buf, lo

    if recs:
        lo += recs[-1][1]
    while lo < hi:
        mid = (lo + hi) >> 1
        rec = _pread_packed_record_at(fd, lo, hi, mid)
        if rec is None:
            return None
        rec_start, rec_end, _, ref_b = rec
        if ref_b < target_key:
            lo = rec_end
        else:
            hi = rec_start
    return lo, b"", lo


def _parse_strict_packed_records(
    chunk: bytes,
    is_eof: bool,
) -> list[tuple[int, int, bytes, bytes]] | None:
    """Parse complete `packed-refs` records enforcing strict ref order and 40/64-hex OIDs."""
    recs = _parse_complete_packed_records(chunk, is_eof)
    if recs is None:
        return None
    prev_ref: bytes | None = None
    for r_start, r_end, oid_b, ref_b in recs:
        if prev_ref is not None and ref_b <= prev_ref:
            return None
        prev_ref = ref_b
        if _HEX_40_OR_64_BYTES_RE.fullmatch(oid_b.lower()) is None:
            return None
        nl = chunk.find(b"\n", r_start, r_end)
        if nl >= 0 and nl + 1 < r_end:
            pos = nl + 1
            while pos < r_end:
                if chunk[pos] != 94:  # '^'
                    return None
                pnl = chunk.find(b"\n", pos + 1, r_end)
                pend = r_end if pnl < 0 else pnl
                peel_b = chunk[pos + 1 : pend].rstrip(b"\r").lower()
                if _HEX_40_OR_64_BYTES_RE.fullmatch(peel_b) is None:
                    return None
                if pnl < 0:
                    break
                pos = pnl + 1
    return recs


def _gallop_packed_refs_lower_bound_from_hi(
    fd: int,
    st_size: int,
    lo_limit: int,
    hi_start: int,
    target_key: bytes,
) -> int | None:
    """Find `lower_bound(target_key)` in `[lo_limit, hi_start)` via exponential backward gallop."""
    if hi_start <= lo_limit:
        return hi_start
    step = 2048
    cur_hi = hi_start
    cur_lo = lo_limit
    while cur_hi - cur_lo > _PACKED_REFS_LEAF_SPAN_BYTES:
        probe_pos = cur_hi - step
        if probe_pos <= lo_limit:
            cur_lo = lo_limit
            break
        rec = _pread_packed_record_at(fd, lo_limit, cur_hi, probe_pos)
        if rec is None:
            return None
        rec_start, rec_end, oid_b, ref_b = rec
        if _HEX_40_OR_64_BYTES_RE.fullmatch(oid_b.lower()) is None:
            return None
        if ref_b < target_key:
            cur_lo = rec_end
            break
        cur_hi = rec_start
        step <<= 2
    res = _bsearch_packed_refs_lower_bound(fd, st_size, cur_lo, cur_hi, target_key)
    return None if res is None else res[0]


def _read_aligned_packed_back_chunk(
    fd: int,
    lo_bound: int,
    hi_bound: int,
    chunk_bytes: int = 4096,
) -> tuple[int, bytes, list[tuple[int, int, bytes, bytes]]] | None:
    """Read up to `chunk_bytes` ending at record boundary `hi_bound`, aligned to first complete record."""
    if hi_bound <= lo_bound:
        return lo_bound, b"", []
    if hi_bound - lo_bound <= chunk_bytes:
        raw = _pread_exact(fd, hi_bound - lo_bound, lo_bound)
        if raw is None:
            return None
        recs = _parse_strict_packed_records(raw, True)
        if recs is None or not recs or recs[-1][1] != len(raw):
            return None
        return lo_bound, raw, recs

    probe_start = max(lo_bound, hi_bound - chunk_bytes)
    raw = _pread_exact(fd, hi_bound - probe_start, probe_start)
    if raw is None:
        return None
    if probe_start > lo_bound:
        nl = raw.find(b"\n")
        pos = (nl + 1) if nl >= 0 else len(raw)
        while pos < len(raw) and raw[pos] == 94:
            pnl = raw.find(b"\n", pos + 1)
            if pnl < 0:
                pos = len(raw)
                break
            pos = pnl + 1
        if pos >= len(raw):
            rec = _pread_packed_record_at(fd, lo_bound, hi_bound, hi_bound - 1)
            if rec is None:
                return None
            r_lo = rec[0]
            raw2 = _pread_exact(fd, hi_bound - r_lo, r_lo)
            if raw2 is None:
                return None
            recs2 = _parse_strict_packed_records(raw2, True)
            if recs2 is None or not recs2 or recs2[-1][1] != len(raw2):
                return None
            return r_lo, raw2, recs2
        raw = raw[pos:]
        probe_start += pos

    recs = _parse_strict_packed_records(raw, True)
    if recs is None or not recs or recs[-1][1] != len(raw):
        return None
    return probe_start, raw, recs


class _PackedRefsReader:
    """Zero-spawn `packed-refs` reader using O(log N) pread on `sorted` files >= 64 KiB."""

    __slots__ = (
        "_path",
        "_fd",
        "_st_size",
        "_data_start",
        "_is_sorted_bsearch",
        "_head_chunk",
        "_full_buf",
    )

    def __init__(self, common_dir: str) -> None:
        self._path = os.path.join(common_dir, "packed-refs")
        self._fd = -1
        self._st_size = 0
        self._data_start = 0
        self._is_sorted_bsearch = False
        self._head_chunk = b""
        self._full_buf: bytes | None = None

    def __enter__(self) -> _PackedRefsReader:
        try:
            fd = os.open(self._path, os.O_RDONLY | _O_BINARY)
        except FileNotFoundError:
            self._full_buf = b""
            return self
        try:
            st_size = os.fstat(fd).st_size
            self._st_size = st_size
            if st_size < _PACKED_REFS_BSEARCH_MIN_BYTES:
                raw = _pread_exact(fd, st_size, 0)
                os.close(fd)
                self._full_buf = raw if raw is not None else b""
                return self

            probe_len = min(st_size, _PACKED_REFS_HEADER_PROBE_BYTES)
            head_chunk = _pread_exact(fd, probe_len, 0)
            if head_chunk is None:
                os.close(fd)
                self._full_buf = b""
                return self
            data_start, is_sorted = _packed_refs_header_end_and_sorted(head_chunk)
            if not is_sorted:
                rest = _pread_exact(fd, st_size - len(head_chunk), len(head_chunk))
                os.close(fd)
                if rest is None:
                    raise OSError("truncated packed-refs during read")
                self._full_buf = head_chunk + rest
                return self

            self._fd = fd
            self._data_start = data_start
            self._head_chunk = head_chunk
            self._is_sorted_bsearch = True
            return self
        except BaseException:
            if self._fd < 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            else:
                self.close()
            raise

    def close(self) -> None:
        fd = self._fd
        if fd >= 0:
            self._fd = -1
            try:
                os.close(fd)
            except OSError:
                pass

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _fallback_full_buffer(self) -> bytes:
        if self._full_buf is not None:
            return self._full_buf
        self._is_sorted_bsearch = False
        if self._fd < 0:
            self._full_buf = b""
            return b""
        raw = _pread_exact(self._fd, self._st_size, 0)
        self.close()
        if raw is None:
            raise OSError("unable to read packed-refs")
        self._full_buf = raw
        return raw

    def has_replace_refs(self) -> bool:
        """Return True if `.git/packed-refs` contains any `refs/replace/` entry."""
        if not self._is_sorted_bsearch:
            return b" refs/replace/" in (self._full_buf or b"")
        if b" refs/replace/" in self._head_chunk:
            return True
        lb = _bsearch_packed_refs_lower_bound(
            self._fd,
            self._st_size,
            self._data_start,
            self._st_size,
            b"refs/replace/",
        )
        if lb is None:
            return b" refs/replace/" in self._fallback_full_buffer()
        pos, leaf_buf, leaf_base = lb
        if pos >= self._st_size:
            return False
        if leaf_buf and leaf_base <= pos < leaf_base + len(leaf_buf):
            recs = _parse_complete_packed_records(
                leaf_buf[pos - leaf_base :],
                (leaf_base + len(leaf_buf)) == self._st_size,
            )
            if recs:
                return recs[0][3].startswith(b"refs/replace/")
        rec = _pread_packed_record_at(self._fd, pos, self._st_size, pos)
        if rec is None:
            return True
        return rec[3].startswith(b"refs/replace/")

    def max_skill_tag_record(self, seen_bytes: set[bytes]) -> bytes | None:
        """Resolve winning `skills-v<major>.<minor>.<patch>` packed record in O(log N) preads."""
        if not self._is_sorted_bsearch:
            return None
        fd = self._fd
        st_size = self._st_size
        lb = _bsearch_packed_refs_lower_bound(
            fd, st_size, self._data_start, st_size, _SKILL_TAG_PREFIX_KEY
        )
        if lb is None:
            return None
        skills_lo, leaf_buf, leaf_base = lb
        if skills_lo >= st_size:
            return b""

        def _best_in_validated_records(
            buf: bytes,
            recs: list[tuple[int, int, bytes, bytes]],
        ) -> tuple[bool, bytes]:
            best_parts: tuple[int, int, int] | None = None
            best_rec = b""
            for r_start, r_end, _oid_b, ref_b in recs:
                if not ref_b.startswith(_SKILL_TAG_PREFIX_KEY):
                    continue
                ver_b = ref_b[18:]
                m = _SEMVER_TAG_BYTES_RE.fullmatch(ver_b)
                if m is None:
                    continue
                g1, g2, g3 = m.group(1), m.group(2), m.group(3)
                tag_b = ref_b[10:]
                if seen_bytes and tag_b in seen_bytes:
                    continue
                parts = (int(g1), int(g2), int(g3))
                if best_parts is None or parts > best_parts:
                    best_parts = parts
                    best_rec = buf[r_start:r_end]
            return True, best_rec

        if leaf_buf and leaf_base <= skills_lo < leaf_base + len(leaf_buf):
            sub = leaf_buf[skills_lo - leaf_base :]
            is_eof = (leaf_base + len(leaf_buf)) == st_size
            recs = _parse_strict_packed_records(sub, is_eof)
            if recs is None:
                return None
            for idx, (_r_start, _r_end, _oid_b, ref_b) in enumerate(recs):
                if ref_b >= _SKILL_TAG_UPPER_KEY:
                    ok_s, best_s = _best_in_validated_records(sub, recs[:idx])
                    return best_s if ok_s else None
            if is_eof and recs and recs[-1][1] == len(sub):
                ok_s, best_s = _best_in_validated_records(sub, recs)
                return best_s if ok_s else None
            search_hi_from = skills_lo + (recs[-1][1] if recs else 0)
        else:
            search_hi_from = skills_lo

        ub = _bsearch_packed_refs_lower_bound(
            fd, st_size, search_hi_from, st_size, _SKILL_TAG_UPPER_KEY
        )
        if ub is None:
            return None
        skills_hi = ub[0]
        if skills_hi <= skills_lo:
            return b""

        if skills_hi - skills_lo <= 4096:
            aligned = _read_aligned_packed_back_chunk(
                fd, skills_lo, skills_hi, 4096
            )
            if aligned is None:
                return None
            ok_s, best_s = _best_in_validated_records(aligned[1], aligned[2])
            return best_s if ok_s else None

        def _collect_distinct_dot_components(
            pfx: bytes,
            lo_off: int,
            hi_off: int,
        ) -> list[tuple[int, bytes, int, int, bool]] | None:
            """Collect distinct valid `(width, digits, c_lo, c_hi, needs_dot_lb)` in descending order."""
            by_width: dict[int, list[tuple[bytes, int, int, bool]]] = {}
            cur_hi = hi_off
            pfx_len = len(pfx)
            prev_first_ref: bytes | None = None
            while cur_hi > lo_off:
                got = _read_aligned_packed_back_chunk(fd, lo_off, cur_hi, 1024)
                if got is None:
                    return None
                chunk_lo, _raw, chunk_recs = got
                if (
                    prev_first_ref is not None
                    and chunk_recs[-1][3] >= prev_first_ref
                ):
                    return None
                prev_first_ref = chunk_recs[0][3]

                seen_local: set[bytes] = set()
                last_end_for: dict[bytes, int] = {}
                first_start_for: dict[bytes, int] = {}
                order: list[bytes] = []
                for r_start, r_end, _oid_b, ref_b in reversed(chunk_recs):
                    if not ref_b.startswith(pfx):
                        continue
                    tail = ref_b[pfx_len:]
                    dot = tail.find(b".")
                    if dot <= 0:
                        continue
                    comp = tail[:dot]
                    if not comp.isdigit():
                        continue
                    c_len = len(comp)
                    if c_len > 1 and comp[0] == 48:
                        continue
                    if comp not in seen_local:
                        seen_local.add(comp)
                        last_end_for[comp] = chunk_lo + r_end
                        order.append(comp)
                    first_start_for[comp] = chunk_lo + r_start

                boundary_comp: bytes | None = None
                first_ref = chunk_recs[0][3]
                if chunk_lo > lo_off and first_ref.startswith(pfx):
                    ftail = first_ref[pfx_len:]
                    fdot = ftail.find(b".")
                    if fdot > 0:
                        fcomp = ftail[:fdot]
                        if fcomp.isdigit():
                            boundary_comp = fcomp

                jumped = False
                for comp in order:
                    w = len(comp)
                    bucket = by_width.get(w)
                    if bucket is None:
                        bucket = []
                        by_width[w] = bucket
                    if comp == boundary_comp and chunk_lo > lo_off:
                        next_hi = _gallop_packed_refs_lower_bound_from_hi(
                            fd, st_size, lo_off, chunk_lo, pfx + comp
                        )
                        if next_hi is None or next_hi > chunk_lo:
                            return None
                        bucket.append(
                            (comp, next_hi, last_end_for[comp], True)
                        )
                        cur_hi = next_hi
                        prev_first_ref = None
                        jumped = True
                        break
                    bucket.append(
                        (comp, first_start_for[comp], last_end_for[comp], False)
                    )

                if not jumped:
                    if (
                        boundary_comp is not None
                        and len(boundary_comp) > 1
                        and boundary_comp[0] == 48
                        and chunk_lo > lo_off
                    ):
                        next_hi = _gallop_packed_refs_lower_bound_from_hi(
                            fd, st_size, lo_off, chunk_lo, pfx + boundary_comp
                        )
                        if next_hi is None or next_hi > chunk_lo:
                            return None
                        cur_hi = next_hi
                        prev_first_ref = None
                    else:
                        cur_hi = chunk_lo

            out: list[tuple[int, bytes, int, int, bool]] = []
            for w in sorted(by_width.keys(), reverse=True):
                bucket = by_width[w]
                bucket.sort(key=lambda item: item[0], reverse=True)
                for comp, c_lo, c_hi, need_lb in bucket:
                    out.append((w, comp, c_lo, c_hi, need_lb))
            return out

        def _max_patch_in_span(
            patch_pfx: bytes,
            p_lo: int,
            p_hi: int,
        ) -> tuple[bool, bytes]:
            if p_hi <= p_lo:
                return True, b""
            if p_hi - p_lo <= 4096:
                got = _read_aligned_packed_back_chunk(fd, p_lo, p_hi, 4096)
                if got is None:
                    return False, b""
                return _best_in_validated_records(got[1], got[2])

            pfx_len = len(patch_pfx)
            cur_hi = p_hi
            prev_first_ref: bytes | None = None
            best_key: tuple[int, bytes] | None = None
            best_rec = b""
            while cur_hi > p_lo:
                got = _read_aligned_packed_back_chunk(
                    fd, p_lo, cur_hi, 65536
                )
                if got is None:
                    return False, b""
                chunk_lo, raw, chunk_recs = got
                if (
                    prev_first_ref is not None
                    and chunk_recs[-1][3] >= prev_first_ref
                ):
                    return False, b""
                prev_first_ref = chunk_recs[0][3]
                for r_start, r_end, _oid_b, ref_b in reversed(chunk_recs):
                    if not ref_b.startswith(patch_pfx):
                        continue
                    tail = ref_b[pfx_len:]
                    if not tail.isdigit():
                        continue
                    t_len = len(tail)
                    if t_len > 1 and tail[0] == 48:
                        continue
                    tag_b = ref_b[10:]
                    if seen_bytes and tag_b in seen_bytes:
                        continue
                    cand_key = (t_len, tail)
                    if best_key is None or cand_key > best_key:
                        best_key = cand_key
                        best_rec = raw[r_start:r_end]
                cur_hi = chunk_lo
            return True, best_rec

        majors = _collect_distinct_dot_components(
            _SKILL_TAG_PREFIX_KEY, skills_lo, skills_hi
        )
        if majors is None:
            return None

        for _w_maj, maj_b, m_lo, m_hi, m_need_lb in majors:
            maj_pfx = _SKILL_TAG_PREFIX_KEY + maj_b + b"."
            if m_need_lb:
                lb_m = _bsearch_packed_refs_lower_bound(
                    fd, st_size, m_lo, m_hi, maj_pfx
                )
                if lb_m is None:
                    return None
                m_lo = lb_m[0]
            if m_hi <= m_lo:
                continue
            if m_hi - m_lo <= 4096:
                got_m = _read_aligned_packed_back_chunk(fd, m_lo, m_hi, 4096)
                if got_m is None:
                    return None
                ok_m, best_m = _best_in_validated_records(got_m[1], got_m[2])
                if not ok_m:
                    return None
                if best_m:
                    return best_m
                continue

            minors = _collect_distinct_dot_components(maj_pfx, m_lo, m_hi)
            if minors is None:
                return None
            for _w_min, min_b, n_lo, n_hi, n_need_lb in minors:
                min_pfx = maj_pfx + min_b + b"."
                if n_need_lb:
                    lb_n = _bsearch_packed_refs_lower_bound(
                        fd, st_size, n_lo, n_hi, min_pfx
                    )
                    if lb_n is None:
                        return None
                    n_lo = lb_n[0]
                ok_p, best_p = _max_patch_in_span(min_pfx, n_lo, n_hi)
                if not ok_p:
                    return None
                if best_p:
                    return best_p
        return b""

    def skill_tags_buffer(self) -> bytes:
        """Return either the exact `skills-v*` byte slice (`sorted` >= 64 KiB) or full buffer."""
        if not self._is_sorted_bsearch:
            return self._full_buf or b""
        fd = self._fd
        st_size = self._st_size
        lb = _bsearch_packed_refs_lower_bound(
            fd, st_size, self._data_start, st_size, _SKILL_TAG_PREFIX_KEY
        )
        if lb is None:
            return self._fallback_full_buffer()
        lo_off, leaf_buf, leaf_base = lb
        if lo_off >= st_size:
            return b""

        if leaf_buf and leaf_base <= lo_off < leaf_base + len(leaf_buf):
            sub = leaf_buf[lo_off - leaf_base :]
            is_eof = (leaf_base + len(leaf_buf)) == st_size
            recs = _parse_complete_packed_records(sub, is_eof)
            if recs is None:
                return self._fallback_full_buffer()
            for r_start, _, _, ref_b in recs:
                if ref_b >= _SKILL_TAG_UPPER_KEY:
                    return sub[:r_start]
            if is_eof and recs and recs[-1][1] == len(sub):
                return sub
            search_hi_from = lo_off + (recs[-1][1] if recs else 0)
        else:
            search_hi_from = lo_off

        ub = _bsearch_packed_refs_lower_bound(
            fd, st_size, search_hi_from, st_size, _SKILL_TAG_UPPER_KEY
        )
        if ub is None:
            return self._fallback_full_buffer()
        hi_off, _, _ = ub
        if hi_off <= lo_off:
            return b""
        sliced = _pread_exact(fd, hi_off - lo_off, lo_off)
        if sliced is None:
            return self._fallback_full_buffer()
        return sliced

    def lookup_ref_oid(self, ref_name: str) -> str | None:
        """Resolve `<40-hex-sha1>` for `ref_name` via O(log N) pread when `sorted` >= 64 KiB."""
        if not self._is_sorted_bsearch:
            return _lookup_packed_ref_oid(self._full_buf or b"", ref_name)
        try:
            target_b = ref_name.encode("utf-8")
        except UnicodeEncodeError:
            return None

        data_start = self._data_start
        st_size = self._st_size
        head_sub = self._head_chunk[data_start:]
        head_recs = _parse_complete_packed_records(
            head_sub, len(self._head_chunk) == st_size
        )
        if head_recs is None:
            return _lookup_packed_ref_oid(self._fallback_full_buffer(), ref_name)

        if head_recs:
            for _, _, oid_b, ref_b in head_recs:
                if ref_b == target_b:
                    oid_low = oid_b.lower()
                    if _SHA1_HEX_BYTES_RE.fullmatch(oid_low) is None:
                        return None
                    return oid_low.decode("ascii")
                if ref_b > target_b:
                    return None
            start_off = data_start + head_recs[-1][1]
        else:
            start_off = data_start

        if start_off >= st_size:
            return None

        lb = _bsearch_packed_refs_lower_bound(
            self._fd, st_size, start_off, st_size, target_b
        )
        if lb is None:
            return _lookup_packed_ref_oid(self._fallback_full_buffer(), ref_name)
        pos, leaf_buf, leaf_base = lb
        if pos >= st_size:
            return None

        if leaf_buf and leaf_base <= pos < leaf_base + len(leaf_buf):
            recs = _parse_complete_packed_records(
                leaf_buf[pos - leaf_base :],
                (leaf_base + len(leaf_buf)) == st_size,
            )
            if recs is None:
                return _lookup_packed_ref_oid(self._fallback_full_buffer(), ref_name)
            if recs:
                _, _, oid_b, ref_b = recs[0]
                if ref_b != target_b:
                    return None
                oid_low = oid_b.lower()
                if _SHA1_HEX_BYTES_RE.fullmatch(oid_low) is None:
                    return None
                return oid_low.decode("ascii")

        rec = _pread_packed_record_at(self._fd, pos, st_size, pos)
        if rec is None:
            return _lookup_packed_ref_oid(self._fallback_full_buffer(), ref_name)
        rec_start, _, oid_b, ref_b = rec
        if rec_start != pos or ref_b != target_b:
            return None
        oid_low = oid_b.lower()
        if _SHA1_HEX_BYTES_RE.fullmatch(oid_low) is None:
            return None
        return oid_low.decode("ascii")


def _discover_skill_tags(root: Path) -> list[tuple[tuple[int, int, int], str]]:
    common_dir = _resolve_git_common_dir(root)
    versions: list[tuple[tuple[int, int, int], str]] = []
    if common_dir is not None:
        seen: set[str] = set()
        version_fullmatch = VERSION.fullmatch
        try:
            with os.scandir(os.path.join(common_dir, "refs", "tags")) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith("skills-v"):
                        value = name[8:]
                        if version_fullmatch(value) and _is_entry_file(entry):
                            seen.add(name)
                            a, b, c = value.split(".")
                            versions.append(((int(a), int(b), int(c)), name))
        except FileNotFoundError:
            pass
        except OSError:
            versions.clear()
            common_dir = None

        if common_dir is not None:
            try:
                with _PackedRefsReader(common_dir) as packed_reader:
                    packed = packed_reader.skill_tags_buffer()
            except OSError:
                versions.clear()
                packed = b""
            bounds = _packed_skill_tags_scan_window(packed) if packed else None
            if bounds is not None:
                for match in _PACKED_SKILL_TAG_RE.finditer(packed, bounds[0], bounds[1]):
                    if _packed_line_oid_before(packed, match.start()) is None:
                        continue
                    name = match.group(1).decode("ascii")
                    if name not in seen:
                        seen.add(name)
                        versions.append(
                            (
                                (
                                    int(match.group(2)),
                                    int(match.group(3)),
                                    int(match.group(4)),
                                ),
                                name,
                            )
                        )

    if not versions:
        for tag in git("tag", "--list", "skills-v*").stdout.splitlines():
            value = tag.removeprefix("skills-v")
            if VERSION.fullmatch(value):
                a, b, c = value.split(".")
                versions.append(((int(a), int(b), int(c)), tag))
    return versions


def _packed_refs_is_fully_peeled(packed: bytes) -> bool:
    if not packed.startswith(b"# pack-refs with:"):
        return False
    nl = packed.find(b"\n")
    header = packed[:nl] if nl >= 0 else packed
    return b"fully-peeled" in header[17:].split()


def _extract_packed_peeled_at(packed: bytes, next_line_start: int) -> tuple[bool, str | None]:
    """Return `(ok, peeled_sha1)` at `next_line_start` right after a `packed-refs` tag line."""
    n = len(packed)
    if next_line_start <= 0 or next_line_start >= n or packed[next_line_start - 1] != 10:
        return True, None
    if packed[next_line_start] != 94:  # '^'
        return True, None
    peel_nl = packed.find(b"\n", next_line_start + 1)
    peel_end = n if peel_nl < 0 else peel_nl
    peel_raw = packed[next_line_start + 1 : peel_end].rstrip(b"\r").lower()
    if _SHA1_HEX_BYTES_RE.fullmatch(peel_raw) is None:
        return False, None
    return True, peel_raw.decode("ascii")


def _lookup_packed_ref_oid(packed: bytes, ref_name: str) -> str | None:
    """Find `<40-hex-sha1>` for `ref_name` inside `packed-refs` bytes."""
    if not packed:
        return None
    try:
        needle = b" " + ref_name.encode("utf-8")
    except UnicodeEncodeError:
        return None
    n = len(packed)
    needle_len = len(needle)
    start = 0
    while True:
        idx = packed.find(needle, start)
        if idx < 0:
            return None
        after = idx + needle_len
        start = after
        if after < n:
            ch = packed[after]
            if ch == 13:  # '\r'
                if after + 1 < n and packed[after + 1] != 10:
                    continue
            elif ch != 10:  # '\n'
                continue
        line_start = packed.rfind(b"\n", 0, idx) + 1
        oid_raw = packed[line_start:idx].lower()
        if _SHA1_HEX_BYTES_RE.fullmatch(oid_raw) is None:
            return None
        return oid_raw.decode("ascii")


def _resolve_ref_to_oid(
    git_dir: str,
    common_dir: str,
    packed: bytes | _PackedRefsReader,
    initial_path: str,
    *,
    initial_via_heads: bool = False,
) -> tuple[str, bool] | None:
    """Resolve `HEAD` or a loose ref across up to 8 symref hops (`0` subprocesses)."""
    cur_path = initial_path
    cur_ref: str | None = None
    via_heads = initial_via_heads

    for _ in range(_MAX_SYMREF_HOPS + 1):
        try:
            with open(cur_path, "rb") as fh:
                raw = fh.read(512).strip()
        except FileNotFoundError:
            if cur_ref is not None:
                packed_oid = (
                    packed.lookup_ref_oid(cur_ref)
                    if isinstance(packed, _PackedRefsReader)
                    else _lookup_packed_ref_oid(packed, cur_ref)
                )
                if packed_oid is not None:
                    return packed_oid, via_heads
            return None
        except OSError:
            return None

        if not raw:
            return None
        if raw.startswith(b"ref:"):
            try:
                target = raw[4:].strip().decode("utf-8")
            except UnicodeDecodeError:
                return None
            if not target.startswith("refs/") or ".." in target.split("/"):
                return None
            cur_ref = target
            via_heads = target.startswith("refs/heads/")
            base_dir = (
                git_dir
                if target.startswith(_PER_WORKTREE_REF_PREFIXES)
                else common_dir
            )
            cur_path = os.path.join(base_dir, *target.split("/"))
            continue

        oid_raw = raw.lower()
        if _SHA1_HEX_BYTES_RE.fullmatch(oid_raw) is None:
            return None
        return oid_raw.decode("ascii"), via_heads

    return None


def _parse_commit_body_parents_raw(
    body: bytes, is_eof: bool
) -> tuple[bytes, ...] | None:
    """Extract 20-byte binary `parent_oids` from the top of a decompressed commit body."""
    if len(body) < 46 or not body.startswith(b"tree ") or body[45] != 10:
        return None
    unhexlify = binascii.unhexlify
    try:
        unhexlify(body[5:45])
    except (binascii.Error, ValueError):
        return None
    pos = 46
    parents: list[bytes] = []
    n = len(body)
    while pos + 7 <= n and body[pos : pos + 7] == b"parent ":
        end = pos + 48
        if end > n or body[end - 1] != 10:
            return None
        try:
            parents.append(unhexlify(body[pos + 7 : end - 1]))
        except (binascii.Error, ValueError):
            return None
        pos = end

    if pos + 7 <= n and body[pos : pos + 7] == b"author ":
        return tuple(parents)
    if is_eof and pos == n:
        return tuple(parents)
    return None


def _parse_commit_body_meta(body: bytes, is_eof: bool) -> tuple[str, tuple[str, ...]] | None:
    """Extract `(tree_oid, parent_oids)` from the top of a decompressed commit body."""
    if len(body) < 46 or not body.startswith(b"tree ") or body[45] != 10:
        return None
    unhexlify = binascii.unhexlify
    tree_raw = body[5:45].lower()
    try:
        unhexlify(tree_raw)
    except (binascii.Error, ValueError):
        return None
    pos = 46
    parents: list[str] = []
    n = len(body)
    while pos + 7 <= n and body[pos : pos + 7] == b"parent ":
        end = pos + 48
        if end > n or body[end - 1] != 10:
            return None
        parent_raw = body[pos + 7 : end - 1].lower()
        try:
            unhexlify(parent_raw)
        except (binascii.Error, ValueError):
            return None
        parents.append(parent_raw.decode("ascii"))
        pos = end

    if pos + 7 <= n and body[pos : pos + 7] == b"author ":
        return tree_raw.decode("ascii"), tuple(parents)
    if is_eof and pos == n:
        return tree_raw.decode("ascii"), tuple(parents)
    return None


def _parse_tag_target(body: bytes) -> tuple[str, bytes] | None:
    """Extract `(target_oid, target_type)` from an annotated Git tag body."""
    if len(body) < 53 or not body.startswith(b"object ") or body[47] != 10:
        return None
    target_raw = body[7:47].lower()
    if _SHA1_HEX_BYTES_RE.fullmatch(target_raw) is None:
        return None
    if not body[48:].startswith(b"type "):
        return None
    type_nl = body.find(b"\n", 53)
    if type_nl < 0:
        return None
    target_type = body[53:type_nl]
    return target_raw.decode("ascii"), target_type


def _read_loose_commit_meta(common_dir: str, oid: str) -> tuple[str, tuple[str, ...]] | None:
    obj_path = f"{common_dir}/objects/{oid[:2]}/{oid[2:]}"
    fd = -1
    try:
        fd = os.open(obj_path, os.O_RDONLY | _O_BINARY)
        raw = os.read(fd, _LOOSE_HEADER_READ_BYTES)
        if not raw:
            return None
        dobj = zlib.decompressobj()
        data = dobj.decompress(raw, _COMMIT_STREAM_CHUNK_BYTES)
        nul = data.find(b"\x00")
        if nul <= 7 or not data.startswith(b"commit ") or not data[7:nul].isdigit():
            return None
        expected_size = int(data[7:nul])
        body = bytearray(data[nul + 1 :])
        pending = dobj.unconsumed_tail
        if dobj.eof and len(body) != expected_size:
            return None
        meta = _parse_commit_body_meta(bytes(body), dobj.eof)
        while (
            meta is None
            and not dobj.eof
            and len(body) < _MAX_COMMIT_HEADER_STREAM_BYTES
        ):
            if pending:
                feed = pending
                pending = b""
            else:
                more = os.read(fd, _COMMIT_STREAM_CHUNK_BYTES)
                if not more:
                    break
                feed = more
            part = dobj.decompress(
                feed,
                min(_COMMIT_STREAM_CHUNK_BYTES, _MAX_COMMIT_HEADER_STREAM_BYTES - len(body)),
            )
            if dobj.unconsumed_tail:
                if not part:
                    return None
                pending = dobj.unconsumed_tail
            body.extend(part)
            if dobj.eof:
                if len(body) != expected_size:
                    return None
                return _parse_commit_body_meta(bytes(body), True)
            if b"\nauthor " in body or b"\n\n" in body:
                return _parse_commit_body_meta(bytes(body), False)
        return meta
    except (OSError, zlib.error):
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_loose_typed_object(
    common_dir: str,
    oid: str,
    max_obj_bytes: int = _MAX_PACK_OBJECT_BYTES,
) -> tuple[int, bytes] | None:
    """Read a full loose Git object (`<= max_obj_bytes`) into `(obj_type_int, body_bytes)`."""
    if _SHA1_HEX_RE.fullmatch(oid) is None:
        return None
    obj_path = os.path.join(common_dir, "objects", oid[:2], oid[2:])
    max_comp_slack = 4096 if max_obj_bytes <= _MAX_PACK_OBJECT_BYTES else 65536
    try:
        with open(obj_path, "rb") as fh:
            raw = fh.read(max_obj_bytes + max_comp_slack + 1)
    except OSError:
        return None
    if not raw or len(raw) > max_obj_bytes + max_comp_slack:
        return None
    try:
        dobj = zlib.decompressobj()
        data = dobj.decompress(raw, max_obj_bytes + 64)
    except zlib.error:
        return None
    if dobj.unconsumed_tail or not dobj.eof:
        return None
    nul = data.find(b"\x00")
    if nul <= 3:
        return None
    hdr = data[:nul]
    sp = hdr.find(b" ")
    if sp <= 0 or not hdr[sp + 1 :].isdigit():
        return None
    type_name = hdr[:sp]
    expected_len = int(hdr[sp + 1 :])
    body = data[nul + 1 :]
    if expected_len > max_obj_bytes or len(body) != expected_len:
        return None
    if type_name == b"commit":
        return _OBJ_COMMIT, body
    if type_name == b"tree":
        return _OBJ_TREE, body
    if type_name == b"blob":
        return _OBJ_BLOB, body
    if type_name == b"tag":
        return _OBJ_TAG, body
    return None


def _apply_git_delta(
    base: bytes,
    delta: bytes,
    max_res_bytes: int = _MAX_PACK_OBJECT_BYTES,
) -> bytes | None:
    """Apply a Git packfile binary delta stream with strict base & result varint size checks."""
    pos = 0
    n = len(delta)
    base_size = 0
    shift = 0
    while True:
        if pos >= n or shift > 63:
            return None
        b = delta[pos]
        pos += 1
        base_size |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    if base_size != len(base):
        return None

    res_size = 0
    shift = 0
    while True:
        if pos >= n or shift > 63:
            return None
        b = delta[pos]
        pos += 1
        res_size |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    if res_size > max_res_bytes:
        return None

    chunks: list[bytes] = []
    append_chunk = chunks.append
    out_len = 0
    while pos < n:
        cmd = delta[pos]
        pos += 1
        if cmd & 0x80:
            cp_off = 0
            if cmd & 0x01:
                if pos >= n:
                    return None
                cp_off = delta[pos]
                pos += 1
            if cmd & 0x02:
                if pos >= n:
                    return None
                cp_off |= delta[pos] << 8
                pos += 1
            if cmd & 0x04:
                if pos >= n:
                    return None
                cp_off |= delta[pos] << 16
                pos += 1
            if cmd & 0x08:
                if pos >= n:
                    return None
                cp_off |= delta[pos] << 24
                pos += 1

            cp_size = 0
            if cmd & 0x10:
                if pos >= n:
                    return None
                cp_size = delta[pos]
                pos += 1
            if cmd & 0x20:
                if pos >= n:
                    return None
                cp_size |= delta[pos] << 8
                pos += 1
            if cmd & 0x40:
                if pos >= n:
                    return None
                cp_size |= delta[pos] << 16
                pos += 1
            if cp_size == 0:
                cp_size = 0x10000
            end_cp = cp_off + cp_size
            if end_cp > base_size or out_len + cp_size > res_size:
                return None
            append_chunk(base[cp_off:end_cp])
            out_len += cp_size
        elif cmd > 0:
            end_ins = pos + cmd
            if end_ins > n or out_len + cmd > res_size:
                return None
            append_chunk(delta[pos:end_ins])
            out_len += cmd
            pos = end_ins
        else:
            # Reserved delta opcode 0 is invalid in Git patch-delta.c.
            return None

    if out_len != res_size:
        return None
    return b"".join(chunks)


def _decode_pack_entry_header(buf: bytes) -> tuple[int, int, int] | None:
    """Parse `(obj_type, uncompressed_size, next_pos)` from the start of a `.pack` entry."""
    if not buf:
        return None
    b = buf[0]
    obj_type = (b >> 4) & 7
    if obj_type not in (
        _OBJ_COMMIT,
        _OBJ_TREE,
        _OBJ_BLOB,
        _OBJ_TAG,
        _OBJ_OFS_DELTA,
        _OBJ_REF_DELTA,
    ):
        return None
    size = b & 0x0F
    shift = 4
    pos = 1
    n = len(buf)
    while b & 0x80:
        if pos >= n or shift > 63:
            return None
        b = buf[pos]
        pos += 1
        size |= (b & 0x7F) << shift
        shift += 7
    return obj_type, size, pos


class _OpenPackV2:
    __slots__ = (
        "idx_path",
        "pack_path",
        "idx_fd",
        "pack_fd",
        "idx_loaded",
        "pack_opened",
        "corrupt",
        "idx_size",
        "pack_size",
        "total",
        "fanout",
        "idx_buf",
        "win_off",
        "win_buf",
    )

    def __init__(
        self,
        idx_path: str,
        pack_path: str,
        idx_size: int,
        pack_size: int,
    ) -> None:
        self.idx_path = idx_path
        self.pack_path = pack_path
        self.idx_fd = -1
        self.pack_fd = -1
        self.idx_loaded = False
        self.pack_opened = False
        self.corrupt = False
        self.idx_size = idx_size
        self.pack_size = pack_size
        self.total = 0
        self.fanout: tuple[int, ...] = ()
        self.idx_buf: bytes | None = None
        self.win_off = -1
        self.win_buf = b""

    def close(self) -> None:
        if self.pack_fd >= 0:
            fd = self.pack_fd
            self.pack_fd = -1
            try:
                os.close(fd)
            except OSError:
                pass
        if self.idx_fd >= 0:
            fd = self.idx_fd
            self.idx_fd = -1
            try:
                os.close(fd)
            except OSError:
                pass
        self.win_off = -1
        self.win_buf = b""

    def ensure_idx_loaded(self) -> bool:
        if self.idx_loaded:
            return not self.corrupt
        self.idx_loaded = True
        idx_fd = -1
        try:
            idx_fd = os.open(self.idx_path, os.O_RDONLY | _O_BINARY)
            idx_size = os.fstat(idx_fd).st_size
            self.idx_size = idx_size
            if idx_size < 1072:
                os.close(idx_fd)
                self.corrupt = True
                return False

            idx_buf: bytes | None = None
            if idx_size <= _IDX_IN_MEMORY_MAX_BYTES:
                idx_buf = _pread_exact(idx_fd, idx_size, 0)
                os.close(idx_fd)
                idx_fd = -1
                if idx_buf is None or len(idx_buf) != idx_size:
                    self.corrupt = True
                    return False
                hdr = idx_buf[:1032]
            else:
                hdr_read = _pread_exact(idx_fd, 1032, 0)
                if hdr_read is None or len(hdr_read) != 1032:
                    os.close(idx_fd)
                    idx_fd = -1
                    self.corrupt = True
                    return False
                hdr = hdr_read

            if hdr[:8] != _IDX_V2_MAGIC:
                if idx_fd >= 0:
                    os.close(idx_fd)
                self.corrupt = True
                return False
            fanout = struct.unpack_from(">256I", hdr, 8)
            prev = 0
            for count_val in fanout:
                if count_val < prev:
                    if idx_fd >= 0:
                        os.close(idx_fd)
                    self.corrupt = True
                    return False
                prev = count_val
            total = fanout[255]
            min_idx_size = 1032 + total * 28 + 40
            if idx_size < min_idx_size or ((idx_size - min_idx_size) & 7) != 0:
                if idx_fd >= 0:
                    os.close(idx_fd)
                self.corrupt = True
                return False

            self.idx_fd = idx_fd
            self.total = total
            self.fanout = fanout
            self.idx_buf = idx_buf
            return True
        except OSError:
            if idx_fd >= 0:
                try:
                    os.close(idx_fd)
                except OSError:
                    pass
            self.corrupt = True
            return False

    def ensure_pack_open(self, hint_off: int = 12) -> bool:
        if self.pack_opened:
            return not self.corrupt
        self.pack_opened = True
        pack_fd = -1
        try:
            pack_fd = os.open(self.pack_path, os.O_RDONLY | _O_BINARY)
            pack_size = os.fstat(pack_fd).st_size
            self.pack_size = pack_size
            if pack_size < 32:
                os.close(pack_fd)
                self.corrupt = True
                return False

            if hint_off < _PACK_READAHEAD_WINDOW_BYTES:
                init_len = min(_PACK_READAHEAD_WINDOW_BYTES, pack_size)
                init_buf = _pread_exact(pack_fd, init_len, 0)
                if (
                    init_buf is None
                    or len(init_buf) != init_len
                    or init_buf[:8] != _PACK_V2_MAGIC
                ):
                    os.close(pack_fd)
                    self.corrupt = True
                    return False
                self.win_off = 0
                self.win_buf = init_buf
            else:
                pack_hdr = _pread_exact(pack_fd, 12, 0)
                if pack_hdr is None or pack_hdr[:8] != _PACK_V2_MAGIC:
                    os.close(pack_fd)
                    self.corrupt = True
                    return False

            self.pack_fd = pack_fd
            return True
        except OSError:
            if pack_fd >= 0:
                try:
                    os.close(pack_fd)
                except OSError:
                    pass
            self.corrupt = True
            return False

    def read_slice(self, offset: int, length: int) -> bytes | None:
        if length <= 0:
            return b"" if length == 0 else None
        if not self.pack_opened and not self.ensure_pack_open(offset):
            return None
        pack_size = self.pack_size
        if offset < 0 or offset + length > pack_size:
            return None

        win_off = self.win_off
        win_buf = self.win_buf
        if (
            win_off >= 0
            and win_off <= offset
            and offset + length <= win_off + len(win_buf)
        ):
            rel = offset - win_off
            return win_buf[rel : rel + length]

        if length >= _PACK_READAHEAD_WINDOW_BYTES:
            return _pread_exact(self.pack_fd, length, offset)

        win_len = min(_PACK_READAHEAD_WINDOW_BYTES, pack_size)
        start = offset - ((_PACK_READAHEAD_WINDOW_BYTES - length) >> 1)
        if start < 0:
            start = 0
        elif start + win_len > pack_size:
            start = pack_size - win_len

        buf = _pread_exact(self.pack_fd, win_len, start)
        if buf is None or len(buf) != win_len:
            return None
        self.win_off = start
        self.win_buf = buf
        rel = offset - start
        return buf[rel : rel + length]

    def find_offset(self, raw_oid: bytes) -> tuple[bool, int]:
        """Return `(ok, pack_offset)` where `pack_offset == -1` means absent, `ok == False` means corrupt."""
        if not self.idx_loaded and not self.ensure_idx_loaded():
            return False, -1
        if self.corrupt:
            return False, -1

        first = raw_oid[0]
        lo = 0 if first == 0 else self.fanout[first - 1]
        hi = self.fanout[first]
        if lo >= hi:
            return True, -1
        total = self.total
        idx_buf = self.idx_buf

        if idx_buf is not None:
            start_b = 1032 + lo * 20
            end_b = 1032 + hi * 20
            pos = idx_buf.find(raw_oid, start_b, end_b)
            while pos >= 0 and (pos - start_b) % 20 != 0:
                pos = idx_buf.find(raw_oid, pos + 1, end_b)
            if pos < 0:
                return True, -1
            found_idx = lo + (pos - start_b) // 20
            off32_pos = 1032 + total * 24 + found_idx * 4
            pack_off = _UNPACK_1I(idx_buf, off32_pos)[0]
            if pack_off & 0x80000000:
                large_idx = pack_off & 0x7FFFFFFF
                off64_pos = 1032 + total * 28 + large_idx * 8
                if off64_pos + 8 > len(idx_buf) - 40:
                    return False, -1
                pack_off = struct.unpack_from(">Q", idx_buf, off64_pos)[0]
            if pack_off < 12 or pack_off >= self.pack_size - 20:
                return False, -1
            return True, pack_off

        fd = self.idx_fd
        count = hi - lo
        found_idx = -1
        if count <= 256:
            span = count * 20
            table = _pread_exact(fd, span, 1032 + lo * 20)
            if table is None or len(table) != span:
                return False, -1
            pos = table.find(raw_oid)
            while pos >= 0 and pos % 20 != 0:
                pos = table.find(raw_oid, pos + 1)
            if pos >= 0:
                found_idx = lo + pos // 20
        else:
            left, right = lo, hi - 1
            while left <= right:
                mid = (left + right) >> 1
                cand = _pread_exact(fd, 20, 1032 + mid * 20)
                if cand is None or len(cand) != 20:
                    return False, -1
                if cand == raw_oid:
                    found_idx = mid
                    break
                if cand < raw_oid:
                    left = mid + 1
                else:
                    right = mid - 1

        if found_idx < 0:
            return True, -1

        off_bytes = _pread_exact(fd, 4, 1032 + total * 24 + found_idx * 4)
        if off_bytes is None or len(off_bytes) != 4:
            return False, -1
        pack_off = struct.unpack(">I", off_bytes)[0]
        if pack_off & 0x80000000:
            large_idx = pack_off & 0x7FFFFFFF
            off64_pos = 1032 + total * 28 + large_idx * 8
            if off64_pos + 8 > self.idx_size - 40:
                return False, -1
            off64 = _pread_exact(fd, 8, off64_pos)
            if off64 is None or len(off64) != 8:
                return False, -1
            pack_off = struct.unpack(">Q", off64)[0]
        if pack_off < 12 or pack_off >= self.pack_size - 20:
            return False, -1
        return True, pack_off


class _MultiPackIndexV1:
    """In-memory (`<= 16 MiB`) or `pread` (`> 16 MiB`) Git `multi-pack-index` (`MIDX` v1, SHA-1) reader."""

    __slots__ = (
        "fd",
        "midx_buf",
        "num_packs",
        "pack_stems",
        "fanout",
        "total",
        "oidl_start",
        "ooff_start",
        "has_loff",
        "loff_start",
        "loff_end",
    )

    def __init__(
        self,
        fd: int,
        num_packs: int,
        pack_stems: tuple[str, ...],
        fanout: tuple[int, ...],
        total: int,
        oidl_start: int,
        ooff_start: int,
        has_loff: bool,
        loff_start: int,
        loff_end: int,
        midx_buf: bytes | None = None,
    ) -> None:
        self.fd = fd
        self.midx_buf = midx_buf
        self.num_packs = num_packs
        self.pack_stems = pack_stems
        self.fanout = fanout
        self.total = total
        self.oidl_start = oidl_start
        self.ooff_start = ooff_start
        self.has_loff = has_loff
        self.loff_start = loff_start
        self.loff_end = loff_end

    def close(self) -> None:
        fd = self.fd
        if fd >= 0:
            self.fd = -1
            try:
                os.close(fd)
            except OSError:
                pass

    def find_oid(self, raw_oid: bytes) -> tuple[bool, int, int]:
        """Return `(ok, pack_slot, pack_off)` where `pack_slot == -1` if absent, `ok == False` if corrupt."""
        midx_buf = self.midx_buf
        fd = self.fd
        if midx_buf is None and fd < 0:
            return False, -1, -1
        first = raw_oid[0]
        lo = 0 if first == 0 else self.fanout[first - 1]
        hi = self.fanout[first]
        if lo >= hi:
            return True, -1, -1

        oidl_start = self.oidl_start
        if midx_buf is not None:
            start_b = oidl_start + lo * 20
            end_b = oidl_start + hi * 20
            pos = midx_buf.find(raw_oid, start_b, end_b)
            while pos >= 0 and (pos - start_b) % 20 != 0:
                pos = midx_buf.find(raw_oid, pos + 1, end_b)
            if pos < 0:
                return True, -1, -1
            found_idx = lo + (pos - start_b) // 20
            pack_int_id, off32 = _UNPACK_2I(
                midx_buf, self.ooff_start + found_idx * 8
            )
            if pack_int_id >= self.num_packs:
                return False, -1, -1
            if off32 & 0x80000000:
                if not self.has_loff:
                    return False, -1, -1
                large_idx = off32 & 0x7FFFFFFF
                loff_pos = self.loff_start + large_idx * 8
                if loff_pos + 8 > self.loff_end:
                    return False, -1, -1
                pack_off = struct.unpack_from(">Q", midx_buf, loff_pos)[0]
            else:
                pack_off = off32
            if pack_off < 12:
                return False, -1, -1
            return True, pack_int_id, pack_off

        found_idx = -1
        while (hi - lo) > _MIDX_OIDL_LEAF_MAX_ENTRIES:
            mid = (lo + hi) >> 1
            cand = _pread_exact(fd, 20, oidl_start + mid * 20)
            if cand is None or len(cand) != 20 or cand[0] != first:
                return False, -1, -1
            if cand == raw_oid:
                found_idx = mid
                break
            if cand < raw_oid:
                lo = mid + 1
            else:
                hi = mid

        if found_idx < 0 and lo < hi:
            count = hi - lo
            span = count * 20
            leaf = _pread_exact(fd, span, oidl_start + lo * 20)
            if leaf is None or len(leaf) != span:
                return False, -1, -1
            if (
                leaf[0] != first
                or leaf[(count - 1) * 20] != first
                or (
                    count >= 2
                    and leaf[:20] >= leaf[(count - 1) * 20 : count * 20]
                )
            ):
                return False, -1, -1
            pos = leaf.find(raw_oid)
            while pos >= 0 and pos % 20 != 0:
                pos = leaf.find(raw_oid, pos + 1)
            if pos >= 0:
                found_idx = lo + pos // 20

        if found_idx < 0:
            return True, -1, -1

        ooff_raw = _pread_exact(fd, 8, self.ooff_start + found_idx * 8)
        if ooff_raw is None or len(ooff_raw) != 8:
            return False, -1, -1
        pack_int_id, off32 = _UNPACK_2I(ooff_raw, 0)
        if pack_int_id >= self.num_packs:
            return False, -1, -1

        if off32 & 0x80000000:
            if not self.has_loff:
                return False, -1, -1
            large_idx = off32 & 0x7FFFFFFF
            loff_pos = self.loff_start + large_idx * 8
            if loff_pos + 8 > self.loff_end:
                return False, -1, -1
            loff_raw = _pread_exact(fd, 8, loff_pos)
            if loff_raw is None or len(loff_raw) != 8:
                return False, -1, -1
            pack_off = struct.unpack(">Q", loff_raw)[0]
        else:
            pack_off = off32

        if pack_off < 12:
            return False, -1, -1
        return True, pack_int_id, pack_off


def _load_midx_v1(
    midx_path: str,
    pack_map: dict[str, str],
) -> _MultiPackIndexV1 | None:
    """Open & header/chunk-validate `objects/pack/multi-pack-index` (buffered in-memory when `<= 16 MiB`)."""
    fd = -1
    try:
        fd = os.open(midx_path, os.O_RDONLY | _O_BINARY)
        st = os.fstat(fd)
        st_size = st.st_size
        if not stat.S_ISREG(st.st_mode) or st_size < 92:
            os.close(fd)
            return None

        midx_buf: bytes | None = None
        if st_size <= _IDX_IN_MEMORY_MAX_BYTES:
            midx_buf = _pread_exact(fd, st_size, 0)
            os.close(fd)
            fd = -1
            if midx_buf is None or len(midx_buf) != st_size:
                return None
            hdr = midx_buf
        else:
            init_len = min(256, st_size)
            hdr_read = _pread_exact(fd, init_len, 0)
            if hdr_read is None:
                os.close(fd)
                return None
            hdr = hdr_read

        if len(hdr) < 72 or hdr[:4] != _MIDX_MAGIC:
            if fd >= 0:
                os.close(fd)
            return None

        version = hdr[4]
        hash_version = hdr[5]
        num_chunks = hdr[6]
        num_base_midx = hdr[7]
        num_packs = _UNPACK_1I(hdr, 8)[0]
        if (
            version != 1
            or hash_version != 1
            or num_chunks < 4
            or num_chunks > 64
            or num_base_midx != 0
            or num_packs > 1_000_000
        ):
            if fd >= 0:
                os.close(fd)
            return None

        trailer_off = st_size - 20
        table_end = 12 + (num_chunks + 1) * 12
        if table_end > trailer_off:
            if fd >= 0:
                os.close(fd)
            return None

        if table_end > len(hdr):
            hdr_full = _pread_exact(fd, table_end, 0)
            if hdr_full is None or len(hdr_full) != table_end:
                if fd >= 0:
                    os.close(fd)
                return None
            hdr = hdr_full

        table_entries: list[tuple[bytes, int]] = []
        for idx in range(num_chunks + 1):
            pos = 12 + idx * 12
            cid = hdr[pos : pos + 4]
            coff = struct.unpack_from(">Q", hdr, pos + 4)[0]
            table_entries.append((cid, coff))

        if table_entries[0][1] != table_end:
            if fd >= 0:
                os.close(fd)
            return None
        term_id, term_off = table_entries[num_chunks]
        if term_id != b"\x00\x00\x00\x00" or term_off != trailer_off:
            if fd >= 0:
                os.close(fd)
            return None

        chunks: dict[bytes, tuple[int, int]] = {}
        for idx in range(num_chunks):
            cid, c_start = table_entries[idx]
            _, c_end = table_entries[idx + 1]
            if cid == b"\x00\x00\x00\x00" or c_end < c_start or cid in chunks:
                if fd >= 0:
                    os.close(fd)
                return None
            chunks[cid] = (c_start, c_end)

        if (
            b"PNAM" not in chunks
            or b"OIDF" not in chunks
            or b"OIDL" not in chunks
            or b"OOFF" not in chunks
        ):
            if fd >= 0:
                os.close(fd)
            return None

        pnam_start, pnam_end = chunks[b"PNAM"]
        pnam_len = pnam_end - pnam_start
        if pnam_len > 16_777_216 or (num_packs > 0 and pnam_len == 0):
            if fd >= 0:
                os.close(fd)
            return None

        oidf_start, oidf_end = chunks[b"OIDF"]
        if oidf_end - oidf_start != 1024:
            if fd >= 0:
                os.close(fd)
            return None
        if midx_buf is not None:
            fanout = struct.unpack_from(">256I", midx_buf, oidf_start)
        else:
            oidf_raw = _pread_exact(fd, 1024, oidf_start)
            if oidf_raw is None or len(oidf_raw) != 1024:
                os.close(fd)
                return None
            fanout = struct.unpack_from(">256I", oidf_raw, 0)
        prev = 0
        for count_val in fanout:
            if count_val < prev:
                if fd >= 0:
                    os.close(fd)
                return None
            prev = count_val
        total = fanout[255]

        oidl_start, oidl_end = chunks[b"OIDL"]
        ooff_start, ooff_end = chunks[b"OOFF"]
        if (oidl_end - oidl_start) != total * 20 or (
            ooff_end - ooff_start
        ) != total * 8:
            if fd >= 0:
                os.close(fd)
            return None

        if midx_buf is not None and total > 0:
            b_lo = 0
            for b_first, b_hi in enumerate(fanout):
                if b_hi > b_lo:
                    sb = oidl_start + b_lo * 20
                    eb = oidl_start + b_hi * 20
                    if (
                        midx_buf[sb] != b_first
                        or midx_buf[eb - 20] != b_first
                        or (
                            (b_hi - b_lo) >= 2
                            and midx_buf[sb : sb + 20] >= midx_buf[eb - 20 : eb]
                        )
                    ):
                        return None
                    b_lo = b_hi

        has_loff = b"LOFF" in chunks
        loff_start = 0
        loff_end = 0
        if has_loff:
            loff_start, loff_end = chunks[b"LOFF"]
            if ((loff_end - loff_start) & 7) != 0:
                if fd >= 0:
                    os.close(fd)
                return None

        pack_stems: list[str] = []
        if num_packs > 0:
            if midx_buf is not None:
                pnam_raw: bytes | None = midx_buf[pnam_start:pnam_end]
            else:
                pnam_raw = _pread_exact(fd, pnam_len, pnam_start)
            if pnam_raw is None or len(pnam_raw) != pnam_len:
                if fd >= 0:
                    os.close(fd)
                return None
            pos = 0
            prev_raw_name: bytes | None = None
            for _ in range(num_packs):
                nul = pnam_raw.find(b"\x00", pos)
                if nul <= pos:
                    if fd >= 0:
                        os.close(fd)
                    return None
                raw_name = pnam_raw[pos:nul]
                if prev_raw_name is not None and raw_name <= prev_raw_name:
                    if fd >= 0:
                        os.close(fd)
                    return None
                prev_raw_name = raw_name
                pos = nul + 1
                try:
                    name_str = raw_name.decode("utf-8")
                except UnicodeDecodeError:
                    if fd >= 0:
                        os.close(fd)
                    return None
                if (
                    not name_str.endswith(".idx")
                    or len(name_str) <= 4
                    or "/" in name_str
                    or "\\" in name_str
                    or ".." in name_str
                ):
                    if fd >= 0:
                        os.close(fd)
                    return None
                stem = name_str[:-4]
                if stem not in pack_map:
                    if fd >= 0:
                        os.close(fd)
                    return None
                pack_stems.append(stem)

            tail_pad = pnam_raw[pos:]
            if len(tail_pad) >= 4 or any(b != 0 for b in tail_pad):
                if fd >= 0:
                    os.close(fd)
                return None
        elif pnam_len != 0:
            if fd >= 0:
                os.close(fd)
            return None

        return _MultiPackIndexV1(
            fd=fd,
            num_packs=num_packs,
            pack_stems=tuple(pack_stems),
            fanout=fanout,
            total=total,
            oidl_start=oidl_start,
            ooff_start=ooff_start,
            has_loff=has_loff,
            loff_start=loff_start,
            loff_end=loff_end,
            midx_buf=midx_buf,
        )
    except OSError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        return None


class _FastPackStore:
    """Lazy MRU zero-spawn Git `MIDX` v1 / `.idx` v2 + `.pack` v2 object, delta, and streaming commit reader."""

    __slots__ = (
        "_common_dir",
        "_packs",
        "_midx",
        "_extra_pack_start",
        "_mru_slot",
        "_mru_slot2",
        "_valid",
        "_initialized",
        "_obj_cache",
        "_obj_cache_old",
        "_obj_cache_bytes",
    )

    def __init__(self, common_dir: str) -> None:
        self._common_dir = common_dir
        self._packs: list[_OpenPackV2] = []
        self._midx: _MultiPackIndexV1 | None = None
        self._extra_pack_start = 0
        self._mru_slot = 0
        self._mru_slot2 = -1
        self._valid = True
        self._initialized = False
        self._obj_cache: dict[tuple[int, int], tuple[int, bytes]] = {}
        self._obj_cache_old: dict[tuple[int, int], tuple[int, bytes]] = {}
        self._obj_cache_bytes = 0

    def __enter__(self) -> _FastPackStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._midx is not None:
            self._midx.close()
            self._midx = None
        for pack in self._packs:
            pack.close()
        self._packs.clear()
        self._obj_cache.clear()
        self._obj_cache_old.clear()
        self._obj_cache_bytes = 0
        self._extra_pack_start = 0
        self._mru_slot = 0
        self._mru_slot2 = -1

    def _cache_get(self, loc: tuple[int, int]) -> tuple[int, bytes] | None:
        hit = self._obj_cache.get(loc)
        if hit is not None:
            return hit
        hit = self._obj_cache_old.get(loc)
        if hit is not None:
            self._cache_put(loc, hit)
            return hit
        return None

    def _cache_put(self, loc: tuple[int, int], val: tuple[int, bytes]) -> None:
        if loc in self._obj_cache:
            return
        val_len = len(val[1])
        if val_len > _PACK_OBJ_CACHE_GEN_MAX_BYTES:
            return
        if (
            len(self._obj_cache) >= _PACK_OBJ_CACHE_GEN_MAX_ENTRIES
            or self._obj_cache_bytes + val_len > _PACK_OBJ_CACHE_GEN_MAX_BYTES
        ):
            self._obj_cache_old = self._obj_cache
            self._obj_cache = {}
            self._obj_cache_bytes = 0
        self._obj_cache[loc] = val
        self._obj_cache_bytes += val_len

    def _ensure_loaded(self) -> bool:
        if self._initialized:
            return self._valid
        self._initialized = True
        pack_dir = os.path.join(self._common_dir, "objects", "pack")
        midx_path = ""
        idx_map: dict[str, str] = {}
        pack_map: dict[str, str] = {}
        try:
            with os.scandir(pack_dir) as entries:
                for entry in entries:
                    name = entry.name
                    if name == "multi-pack-index":
                        if not entry.is_file():
                            self._valid = False
                            return False
                        midx_path = entry.path
                    elif name.endswith(".idx") and len(name) > 4:
                        if not entry.is_file():
                            self._valid = False
                            return False
                        idx_map[name[:-4]] = entry.path
                    elif name.endswith(".pack") and len(name) > 5:
                        if entry.is_file():
                            pack_map[name[:-5]] = entry.path
        except FileNotFoundError:
            return True
        except OSError:
            self._valid = False
            return False

        # Zero-stat orphan-.idx guard BEFORE opening multi-pack-index or any .idx/.pack!
        for stem in idx_map:
            if stem not in pack_map:
                self._valid = False
                return False

        if midx_path:
            midx = _load_midx_v1(midx_path, pack_map)
            if midx is None:
                self._valid = False
                return False
            self._midx = midx
            midx_stem_set = set(midx.pack_stems)
            for stem in midx.pack_stems:
                self._packs.append(
                    _OpenPackV2(
                        idx_path=idx_map.get(stem, ""),
                        pack_path=pack_map[stem],
                        idx_size=0,
                        pack_size=0,
                    )
                )
            self._extra_pack_start = len(self._packs)
            extra_stems = [s for s in idx_map if s not in midx_stem_set]
            if extra_stems:
                extra_entries: list[tuple[int, str, str, int, str, int]] = []
                try:
                    for stem in extra_stems:
                        i_path = idx_map[stem]
                        p_path = pack_map[stem]
                        ist = os.stat(i_path)
                        pst = os.stat(p_path)
                        if (
                            not stat.S_ISREG(ist.st_mode)
                            or not stat.S_ISREG(pst.st_mode)
                            or ist.st_size < 1072
                            or pst.st_size < 32
                        ):
                            self._invalidate()
                            return False
                        extra_entries.append(
                            (
                                ist.st_mtime_ns,
                                stem,
                                i_path,
                                ist.st_size,
                                p_path,
                                pst.st_size,
                            )
                        )
                except OSError:
                    self._invalidate()
                    return False
                extra_entries.sort(key=lambda item: (-item[0], item[1]))
                for _mt, _st, i_path, i_sz, p_path, p_sz in extra_entries:
                    self._packs.append(
                        _OpenPackV2(
                            idx_path=i_path,
                            pack_path=p_path,
                            idx_size=i_sz,
                            pack_size=p_sz,
                        )
                    )
            self._mru_slot = self._extra_pack_start
            self._mru_slot2 = -1
            return True

        idx_entries: list[tuple[int, str, str, int, str, int]] = []
        try:
            for stem, i_path in idx_map.items():
                p_path = pack_map[stem]
                ist = os.stat(i_path)
                pst = os.stat(p_path)
                if (
                    not stat.S_ISREG(ist.st_mode)
                    or not stat.S_ISREG(pst.st_mode)
                    or ist.st_size < 1072
                    or pst.st_size < 32
                ):
                    self._valid = False
                    return False
                idx_entries.append(
                    (
                        ist.st_mtime_ns,
                        stem,
                        i_path,
                        ist.st_size,
                        p_path,
                        pst.st_size,
                    )
                )
        except OSError:
            self._valid = False
            return False

        idx_entries.sort(key=lambda item: (-item[0], item[1]))
        for _mtime_ns, _stem, idx_path, idx_size, pack_path, pack_size in idx_entries:
            self._packs.append(
                _OpenPackV2(
                    idx_path=idx_path,
                    pack_path=pack_path,
                    idx_size=idx_size,
                    pack_size=pack_size,
                )
            )
        return True

    def _invalidate(self, idx_fd: int = -1, pack_fd: int = -1) -> None:
        if pack_fd >= 0:
            try:
                os.close(pack_fd)
            except OSError:
                pass
        if idx_fd >= 0:
            try:
                os.close(idx_fd)
            except OSError:
                pass
        self._valid = False
        self.close()

    def _locate_oid(self, raw_oid: bytes) -> tuple[bool, int, int]:
        """Return `(ok, pack_slot, pack_off)` (`pack_slot == -1` if absent in all packs)."""
        if not self._initialized and not self._ensure_loaded():
            return False, -1, -1
        if not self._valid:
            return False, -1, -1
        packs = self._packs
        n_packs = len(packs)
        if n_packs == 0 and self._midx is None:
            return True, -1, -1

        midx = self._midx
        scan_start = 0
        if midx is not None:
            ok_m, midx_slot, midx_off = midx.find_oid(raw_oid)
            if not ok_m:
                self._invalidate()
                return False, -1, -1
            if midx_slot >= 0:
                pack = packs[midx_slot]
                if not pack.pack_opened and not pack.ensure_pack_open(midx_off):
                    self._invalidate()
                    return False, -1, -1
                if midx_off < 12 or midx_off >= pack.pack_size - 20:
                    self._invalidate()
                    return False, -1, -1
                return True, midx_slot, midx_off
            scan_start = self._extra_pack_start
            if scan_start >= n_packs:
                return True, -1, -1

        mru0 = self._mru_slot
        if scan_start <= mru0 < n_packs:
            ok, pack_off = packs[mru0].find_offset(raw_oid)
            if not ok:
                self._invalidate()
                return False, -1, -1
            if pack_off >= 12:
                return True, mru0, pack_off
        else:
            mru0 = -1

        mru1 = self._mru_slot2
        if scan_start <= mru1 < n_packs and mru1 != mru0:
            ok, pack_off = packs[mru1].find_offset(raw_oid)
            if not ok:
                self._invalidate()
                return False, -1, -1
            if pack_off >= 12:
                self._mru_slot = mru1
                self._mru_slot2 = mru0
                return True, mru1, pack_off
        else:
            mru1 = -1

        for slot in range(scan_start, n_packs):
            if slot == mru0 or slot == mru1:
                continue
            ok, pack_off = packs[slot].find_offset(raw_oid)
            if not ok:
                self._invalidate()
                return False, -1, -1
            if pack_off >= 12:
                if mru0 >= 0:
                    self._mru_slot2 = mru0
                self._mru_slot = slot
                return True, slot, pack_off
        return True, -1, -1

    def _inflate_pack_stream(
        self,
        pack: _OpenPackV2,
        pack_data_end: int,
        z_off: int,
        initial_tail: bytes,
        expected_size: int,
        max_obj_bytes: int = _MAX_PACK_OBJECT_BYTES,
    ) -> bytes | None:
        if expected_size > max_obj_bytes or z_off > pack_data_end:
            return None
        dobj = zlib.decompressobj()
        try:
            first = dobj.decompress(initial_tail, expected_size + 1)
        except zlib.error:
            return None
        if dobj.unconsumed_tail:
            return None
        if dobj.eof:
            return first if len(first) == expected_size else None

        chunks = [first]
        got = len(first)
        cur_off = z_off + len(initial_tail)
        while not dobj.eof:
            if cur_off >= pack_data_end or got > expected_size:
                return None
            want = min(
                pack_data_end - cur_off,
                max(4096, min((expected_size - got) + 256, _PACK_READAHEAD_WINDOW_BYTES)),
            )
            more = pack.read_slice(cur_off, want)
            if not more:
                if pack.corrupt:
                    self._invalidate()
                return None
            cur_off += len(more)
            try:
                part = dobj.decompress(more, expected_size + 1 - got)
            except zlib.error:
                return None
            if dobj.unconsumed_tail:
                return None
            chunks.append(part)
            got += len(part)

        if got != expected_size:
            return None
        return b"".join(chunks)

    def _stream_packed_commit_header(
        self,
        pack: _OpenPackV2,
        pack_data_end: int,
        z_off: int,
        expected_size: int,
    ) -> tuple[str, tuple[str, ...]] | None:
        """Stream non-delta `OBJ_COMMIT` headers in 4 KiB chunks without inflating >256 KiB bodies."""
        if z_off >= pack_data_end or expected_size < 46:
            return None
        dobj = zlib.decompressobj()
        buf = bytearray()
        cur_off = z_off
        pending = b""

        while len(buf) < _MAX_COMMIT_HEADER_STREAM_BYTES:
            if pending:
                feed = pending
                pending = b""
            else:
                if cur_off >= pack_data_end:
                    return None
                step = min(_COMMIT_STREAM_CHUNK_BYTES, pack_data_end - cur_off)
                chunk = pack.read_slice(cur_off, step)
                if not chunk:
                    if pack.corrupt:
                        self._invalidate()
                    return None
                cur_off += len(chunk)
                feed = chunk

            want = min(
                _COMMIT_STREAM_CHUNK_BYTES,
                _MAX_COMMIT_HEADER_STREAM_BYTES - len(buf),
            )
            try:
                part = dobj.decompress(feed, want)
            except zlib.error:
                return None
            if dobj.unconsumed_tail:
                if not part:
                    return None
                pending = dobj.unconsumed_tail

            buf.extend(part)
            if dobj.eof:
                if len(buf) != expected_size:
                    return None
                return _parse_commit_body_meta(bytes(buf), True)
            if b"\nauthor " in buf or b"\n\n" in buf:
                return _parse_commit_body_meta(bytes(buf), False)

        return None

    def _read_entry_at(
        self,
        start_slot: int,
        start_off: int,
        *,
        initial_depth: int = 0,
        max_obj_bytes: int = _MAX_PACK_OBJECT_BYTES,
    ) -> tuple[int, bytes] | None:
        """Resolve a packed base or delta chain (`<= 64` deep, `<= max_obj_bytes`) to `(obj_type, body)`."""
        cached = self._cache_get((start_slot, start_off))
        if cached is not None:
            return cached if len(cached[1]) <= max_obj_bytes else None

        cur_slot = start_slot
        cur_off = start_off
        depth = initial_depth
        deltas: list[tuple[tuple[int, int], bytes]] = []
        seen_locs: set[tuple[int, int]] = set()
        base_result: tuple[int, bytes] | None = None

        while True:
            loc = (cur_slot, cur_off)
            if loc in seen_locs:
                return None
            seen_locs.add(loc)

            hit = self._cache_get(loc)
            if hit is not None:
                if len(hit[1]) > max_obj_bytes:
                    return None
                base_result = hit
                break

            if not self._valid or cur_slot >= len(self._packs):
                return None
            pack = self._packs[cur_slot]
            if not pack.pack_opened and not pack.ensure_pack_open(cur_off):
                self._invalidate()
                return None
            pack_data_end = pack.pack_size - 20
            if cur_off < 12 or cur_off >= pack_data_end:
                return None
            probe_len = min(2048, pack_data_end - cur_off)
            probe = pack.read_slice(cur_off, probe_len)
            if probe is None:
                if pack.corrupt:
                    self._invalidate()
                return None

            parsed = _decode_pack_entry_header(probe)
            if parsed is None:
                return None
            obj_type, size, pos = parsed
            if size > max_obj_bytes:
                return None

            if obj_type in (_OBJ_COMMIT, _OBJ_TREE, _OBJ_BLOB, _OBJ_TAG):
                raw_body = self._inflate_pack_stream(
                    pack,
                    pack_data_end,
                    cur_off + pos,
                    probe[pos:],
                    size,
                    max_obj_bytes,
                )
                if raw_body is None:
                    return None
                base_result = (obj_type, raw_body)
                self._cache_put(loc, base_result)
                break

            depth += 1
            if depth > _MAX_DELTA_CHAIN_DEPTH:
                return None

            if obj_type == _OBJ_OFS_DELTA:
                if pos >= len(probe):
                    return None
                c = probe[pos]
                pos += 1
                base_dist = c & 0x7F
                shift_guard = 0
                while c & 0x80:
                    if pos >= len(probe) or shift_guard > 9:
                        return None
                    c = probe[pos]
                    pos += 1
                    base_dist = ((base_dist + 1) << 7) | (c & 0x7F)
                    shift_guard += 1
                if base_dist <= 0 or cur_off - base_dist < 12:
                    return None
                delta_stream = self._inflate_pack_stream(
                    pack,
                    pack_data_end,
                    cur_off + pos,
                    probe[pos:],
                    size,
                    max_obj_bytes,
                )
                if delta_stream is None:
                    return None
                deltas.append((loc, delta_stream))
                cur_off -= base_dist
                continue

            # OBJ_REF_DELTA: 20-byte base SHA-1 OID followed by zlib delta stream.
            if pos + 20 > len(probe):
                return None
            base_raw_oid = probe[pos : pos + 20]
            pos += 20
            delta_stream = self._inflate_pack_stream(
                pack,
                pack_data_end,
                cur_off + pos,
                probe[pos:],
                size,
                max_obj_bytes,
            )
            if delta_stream is None:
                return None
            deltas.append((loc, delta_stream))

            ok, next_slot, next_off = self._locate_oid(base_raw_oid)
            if not ok:
                return None
            if next_slot >= 0:
                cur_slot = next_slot
                cur_off = next_off
                continue

            # Base of thin/multi-source REF_DELTA lives loose in `.git/objects/xx/...`.
            loose_base = _read_loose_typed_object(
                self._common_dir,
                base_raw_oid.hex(),
                max_obj_bytes=max_obj_bytes,
            )
            if loose_base is None:
                return None
            base_result = loose_base
            break

        if base_result is None:
            return None
        res_type, cur_bytes = base_result
        while deltas:
            delta_loc, delta_bytes = deltas.pop()
            patched = _apply_git_delta(cur_bytes, delta_bytes, max_obj_bytes)
            if patched is None:
                return None
            cur_bytes = patched
            self._cache_put(delta_loc, (res_type, cur_bytes))
        return res_type, cur_bytes

    def _inflate_commit_probe(
        self,
        initial_comp: bytes,
        expected_size: int,
    ) -> tuple[bytes, bool] | None:
        """Fast single-probe 512B commit header inflate; `None` if multi-chunk streaming is needed."""
        if expected_size < 46 or not initial_comp:
            return None
        dobj = zlib.decompressobj()
        max_out = expected_size + 1 if expected_size < 512 else 512
        try:
            first = dobj.decompress(initial_comp, max_out)
        except zlib.error:
            return None
        if dobj.eof:
            return (first, True) if len(first) == expected_size else None
        if b"\nauthor " in first or b"\n\n" in first:
            return first, False
        return None

    def _read_commit_parents_raw_at(
        self,
        slot: int,
        pack_off: int,
    ) -> tuple[bytes, ...] | None:
        """Fast 20-byte binary parent extraction using single 512B probe for non-delta commits."""
        cached = self._cache_get((slot, pack_off))
        if cached is not None:
            if cached[0] != _OBJ_COMMIT:
                return None
            return _parse_commit_body_parents_raw(cached[1], True)

        if not self._valid or slot >= len(self._packs):
            return None
        pack = self._packs[slot]
        if not pack.pack_opened and not pack.ensure_pack_open(pack_off):
            self._invalidate()
            return None
        pack_data_end = pack.pack_size - 20
        if pack_off < 12 or pack_off >= pack_data_end:
            return None
        probe_len = min(_PACK_COMMIT_HEADER_PROBE_BYTES, pack_data_end - pack_off)
        probe = pack.read_slice(pack_off, probe_len)
        if probe is None:
            if pack.corrupt:
                self._invalidate()
            return None

        parsed = _decode_pack_entry_header(probe)
        if parsed is None:
            return None
        obj_type, size, pos = parsed

        if obj_type == _OBJ_COMMIT:
            fast_hdr = self._inflate_commit_probe(probe[pos:], size)
            if fast_hdr is not None:
                parents_fast = _parse_commit_body_parents_raw(
                    fast_hdr[0], fast_hdr[1]
                )
                if parents_fast is not None or fast_hdr[1]:
                    return parents_fast
            meta = self._stream_packed_commit_header(
                pack, pack_data_end, pack_off + pos, size
            )
            if meta is None:
                return None
            unhexlify = binascii.unhexlify
            return tuple(unhexlify(p) for p in meta[1])

        if size > _MAX_PACK_OBJECT_BYTES or obj_type not in (
            _OBJ_OFS_DELTA,
            _OBJ_REF_DELTA,
        ):
            return None

        full = self._read_entry_at(slot, pack_off)
        if full is None or full[0] != _OBJ_COMMIT:
            return None
        return _parse_commit_body_parents_raw(full[1], True)

    def read_commit_parents_raw(self, raw_oid: bytes) -> tuple[bytes, ...] | None:
        ok, slot, pack_off = self._locate_oid(raw_oid)
        if not ok or slot < 0:
            return None
        return self._read_commit_parents_raw_at(slot, pack_off)

    def _read_commit_meta_at(
        self,
        slot: int,
        pack_off: int,
    ) -> tuple[str, tuple[str, ...]] | None:
        """Single-probe 512B inflate (4 KiB streaming fallback) for `OBJ_COMMIT`; delta fallback otherwise."""
        cached = self._cache_get((slot, pack_off))
        if cached is not None:
            if cached[0] != _OBJ_COMMIT:
                return None
            return _parse_commit_body_meta(cached[1], True)

        if not self._valid or slot >= len(self._packs):
            return None
        pack = self._packs[slot]
        if not pack.pack_opened and not pack.ensure_pack_open(pack_off):
            self._invalidate()
            return None
        pack_data_end = pack.pack_size - 20
        if pack_off < 12 or pack_off >= pack_data_end:
            return None
        probe_len = min(_PACK_COMMIT_HEADER_PROBE_BYTES, pack_data_end - pack_off)
        probe = pack.read_slice(pack_off, probe_len)
        if probe is None:
            if pack.corrupt:
                self._invalidate()
            return None

        parsed = _decode_pack_entry_header(probe)
        if parsed is None:
            return None
        obj_type, size, pos = parsed

        if obj_type == _OBJ_COMMIT:
            fast_hdr = self._inflate_commit_probe(probe[pos:], size)
            if fast_hdr is not None:
                meta_fast = _parse_commit_body_meta(fast_hdr[0], fast_hdr[1])
                if meta_fast is not None or fast_hdr[1]:
                    return meta_fast
            return self._stream_packed_commit_header(
                pack, pack_data_end, pack_off + pos, size
            )

        if size > _MAX_PACK_OBJECT_BYTES or obj_type not in (
            _OBJ_OFS_DELTA,
            _OBJ_REF_DELTA,
        ):
            return None

        full = self._read_entry_at(slot, pack_off)
        if full is None or full[0] != _OBJ_COMMIT:
            return None
        return _parse_commit_body_meta(full[1], True)

    def read_commit_meta(self, oid: str) -> tuple[str, tuple[str, ...]] | None:
        if len(oid) != 40:
            return None
        try:
            raw_oid = binascii.unhexlify(oid)
        except (binascii.Error, ValueError):
            return None
        ok, slot, pack_off = self._locate_oid(raw_oid)
        if not ok or slot < 0:
            return None
        return self._read_commit_meta_at(slot, pack_off)

    def peel_step(
        self,
        oid: str,
    ) -> tuple[int, tuple[str, tuple[str, ...]] | bytes] | None:
        """Read a packed commit header (512B single-probe / 4 KiB streaming) or packed annotated tag body."""
        if len(oid) != 40:
            return None
        try:
            raw_oid = binascii.unhexlify(oid)
        except (binascii.Error, ValueError):
            return None
        ok, slot, pack_off = self._locate_oid(raw_oid)
        if not ok or slot < 0:
            return None

        cached = self._cache_get((slot, pack_off))
        if cached is not None:
            if cached[0] == _OBJ_COMMIT:
                meta = _parse_commit_body_meta(cached[1], True)
                return (_OBJ_COMMIT, meta) if meta is not None else None
            if cached[0] == _OBJ_TAG:
                return (_OBJ_TAG, cached[1])
            return None

        if not self._valid or slot >= len(self._packs):
            return None
        pack = self._packs[slot]
        if not pack.pack_opened and not pack.ensure_pack_open(pack_off):
            self._invalidate()
            return None
        pack_data_end = pack.pack_size - 20
        if pack_off < 12 or pack_off >= pack_data_end:
            return None
        probe_len = min(_PACK_COMMIT_HEADER_PROBE_BYTES, pack_data_end - pack_off)
        probe = pack.read_slice(pack_off, probe_len)
        if probe is None:
            if pack.corrupt:
                self._invalidate()
            return None
        parsed = _decode_pack_entry_header(probe)
        if parsed is None:
            return None
        obj_type, size, pos = parsed

        if obj_type == _OBJ_COMMIT:
            fast_hdr = self._inflate_commit_probe(probe[pos:], size)
            if fast_hdr is not None:
                meta = _parse_commit_body_meta(fast_hdr[0], fast_hdr[1])
                if meta is not None:
                    return (_OBJ_COMMIT, meta)
                if fast_hdr[1]:
                    return None
            meta = self._stream_packed_commit_header(
                pack, pack_data_end, pack_off + pos, size
            )
            return (_OBJ_COMMIT, meta) if meta is not None else None

        if size > _MAX_PACK_OBJECT_BYTES:
            return None

        if obj_type in (_OBJ_TAG, _OBJ_OFS_DELTA, _OBJ_REF_DELTA):
            full = self._read_entry_at(slot, pack_off)
            if full is None:
                return None
            if full[0] == _OBJ_COMMIT:
                meta = _parse_commit_body_meta(full[1], True)
                return (_OBJ_COMMIT, meta) if meta is not None else None
            if full[0] == _OBJ_TAG:
                return (_OBJ_TAG, full[1])
        return None

    def read_tree_body(self, tree_oid: str) -> bytes | None:
        if _SHA1_HEX_RE.fullmatch(tree_oid) is None:
            return None
        ok, slot, pack_off = self._locate_oid(bytes.fromhex(tree_oid))
        if not ok or slot < 0:
            return None
        full = self._read_entry_at(slot, pack_off, max_obj_bytes=_MAX_TREE_OBJECT_BYTES)
        if full is None or full[0] != _OBJ_TREE:
            return None
        return full[1]


def _load_pack_idx_headers(common_dir: str) -> list[tuple[str, bytes]] | None:
    pack_dir = os.path.join(common_dir, "objects", "pack")
    headers: list[tuple[str, bytes]] = []
    try:
        with os.scandir(pack_dir) as entries:
            idx_paths = [e.path for e in entries if e.name.endswith(".idx")]
    except FileNotFoundError:
        return headers
    except OSError:
        return None

    for idx_path in idx_paths:
        fd = -1
        try:
            fd = os.open(idx_path, os.O_RDONLY | _O_BINARY)
            hdr = _pread_exact(fd, 1032, 0)
        except OSError:
            return None
        finally:
            if fd >= 0:
                os.close(fd)
        if hdr is None or len(hdr) < 1032 or hdr[:8] != _IDX_V2_MAGIC:
            return None
        headers.append((idx_path, hdr))
    return headers


def _verify_packed_commit_oid(
    common_dir: str,
    oid: str,
    *,
    commit_type_guaranteed: bool,
    idx_cache: list[list[tuple[str, bytes]] | None],
) -> bool:
    """Verify packed SHA-1 existence in `.idx` v2 (and check `.pack` object type)."""
    headers = idx_cache[0]
    if headers is None:
        headers = _load_pack_idx_headers(common_dir)
        if headers is None:
            return False
        idx_cache[0] = headers
    if not headers:
        return False

    raw_oid = bytes.fromhex(oid)
    first = raw_oid[0]
    for idx_path, hdr in headers:
        lo = (
            0
            if first == 0
            else int.from_bytes(hdr[8 + (first - 1) * 4 : 12 + (first - 1) * 4], "big")
        )
        hi = int.from_bytes(hdr[8 + first * 4 : 12 + first * 4], "big")
        if lo >= hi:
            continue
        total = int.from_bytes(hdr[1028:1032], "big")
        if hi > total:
            return False

        fd = -1
        pack_fd = -1
        try:
            fd = os.open(idx_path, os.O_RDONLY | _O_BINARY)
            count = hi - lo
            found_idx = -1
            if count <= 256:
                span = count * 20
                table = _pread_exact(fd, span, 1032 + lo * 20)
                if table is None or len(table) != span:
                    return False
                left, right = 0, count - 1
                while left <= right:
                    mid = (left + right) >> 1
                    off = mid * 20
                    cand = table[off : off + 20]
                    if cand == raw_oid:
                        found_idx = lo + mid
                        break
                    if cand < raw_oid:
                        left = mid + 1
                    else:
                        right = mid - 1
            else:
                left, right = lo, hi - 1
                while left <= right:
                    mid = (left + right) >> 1
                    cand = _pread_exact(fd, 20, 1032 + mid * 20)
                    if cand is None or len(cand) != 20:
                        return False
                    if cand == raw_oid:
                        found_idx = mid
                        break
                    if cand < raw_oid:
                        left = mid + 1
                    else:
                        right = mid - 1

            if found_idx < 0:
                continue

            off_bytes = _pread_exact(fd, 4, 1032 + total * 24 + found_idx * 4)
            if off_bytes is None or len(off_bytes) != 4:
                return False
            pack_off = int.from_bytes(off_bytes, "big")
            if pack_off & 0x80000000:
                large_idx = pack_off & 0x7FFFFFFF
                off64 = _pread_exact(fd, 8, 1032 + total * 28 + large_idx * 8)
                if off64 is None or len(off64) != 8:
                    return False
                pack_off = int.from_bytes(off64, "big")
            if pack_off < 12:
                return False

            pack_path = idx_path[:-4] + ".pack"
            try:
                pack_fd = os.open(pack_path, os.O_RDONLY | _O_BINARY)
            except FileNotFoundError:
                return False
            if _pread_exact(pack_fd, 8, 0) != _PACK_V2_MAGIC:
                return False
            cur_off = pack_off
            for _ in range(_MAX_DELTA_CHAIN_DEPTH + 1):
                entry_hdr = _os_pread(pack_fd, 32, cur_off)
                if not entry_hdr:
                    return False
                b = entry_hdr[0]
                obj_type = (b >> 4) & 7
                pos = 1
                while b & 0x80:
                    if pos >= len(entry_hdr):
                        return False
                    b = entry_hdr[pos]
                    pos += 1
                if obj_type == _OBJ_COMMIT:
                    return True
                if obj_type == _OBJ_OFS_DELTA:
                    if pos >= len(entry_hdr):
                        return False
                    c = entry_hdr[pos]
                    pos += 1
                    base_ofs = c & 0x7F
                    while c & 0x80:
                        if pos >= len(entry_hdr):
                            return False
                        c = entry_hdr[pos]
                        pos += 1
                        base_ofs = ((base_ofs + 1) << 7) | (c & 0x7F)
                    if base_ofs <= 0 or cur_off - base_ofs < 12:
                        return False
                    cur_off -= base_ofs
                    continue
                if obj_type == _OBJ_REF_DELTA:
                    return commit_type_guaranteed
                return False
            return False
        except OSError:
            return False
        finally:
            if pack_fd >= 0:
                os.close(pack_fd)
            if fd >= 0:
                os.close(fd)

    return False


class _CommitGraphLayer:
    __slots__ = (
        "buf",
        "base_start_idx",
        "local_total",
        "end_idx",
        "fanout",
        "oidl_start",
        "cdat_start",
        "edge_start",
        "edge_end",
    )

    def __init__(
        self,
        buf: bytes,
        base_start_idx: int,
        local_total: int,
        fanout: tuple[int, ...],
        oidl_start: int,
        cdat_start: int,
        edge_start: int,
        edge_end: int,
    ) -> None:
        self.buf = buf
        self.base_start_idx = base_start_idx
        self.local_total = local_total
        self.end_idx = base_start_idx + local_total
        self.fanout = fanout
        self.oidl_start = oidl_start
        self.cdat_start = cdat_start
        self.edge_start = edge_start
        self.edge_end = edge_end


class _CommitGraphV1:
    """Zero-spawn verified Git `CGPH` v1 (`SHA-1`) monolithic & split `commit-graph-chain` reader."""

    __slots__ = (
        "_layers",
        "_end_indices",
        "buf",
        "total",
        "fanout",
        "oidl_start",
        "cdat_start",
        "edge_start",
        "edge_end",
    )

    def __init__(self, layers: tuple[_CommitGraphLayer, ...]) -> None:
        self._layers = layers
        self._end_indices = tuple(layer.end_idx for layer in layers)
        tip = layers[-1]
        self.total = tip.end_idx
        self.buf = tip.buf
        self.fanout = tip.fanout
        self.oidl_start = tip.oidl_start
        self.cdat_start = tip.cdat_start
        if len(layers) == 1:
            self.edge_start = tip.edge_start
            self.edge_end = tip.edge_end
        else:
            self.edge_start = 0
            self.edge_end = sum(
                layer.edge_end - layer.edge_start for layer in layers
            )

    def _layer_for_idx(self, g_idx: int) -> _CommitGraphLayer:
        layers = self._layers
        if len(layers) == 1:
            return layers[0]
        ends = self._end_indices
        lo = 0
        hi = len(layers) - 1
        while lo < hi:
            mid = (lo + hi) >> 1
            if g_idx < ends[mid]:
                hi = mid
            else:
                lo = mid + 1
        return layers[lo]

    def find_oid_index(self, raw_oid: bytes) -> int:
        first = raw_oid[0]
        layers = self._layers
        for l_idx in range(len(layers) - 1, -1, -1):
            layer = layers[l_idx]
            fanout = layer.fanout
            lo = 0 if first == 0 else fanout[first - 1]
            hi = fanout[first]
            if lo >= hi:
                continue
            start_b = layer.oidl_start + lo * 20
            end_b = layer.oidl_start + hi * 20
            buf = layer.buf
            pos = buf.find(raw_oid, start_b, end_b)
            while pos >= 0 and (pos - start_b) % 20 != 0:
                pos = buf.find(raw_oid, pos + 1, end_b)
            if pos >= 0:
                return layer.base_start_idx + lo + (pos - start_b) // 20
        return -1

    def lookup_oid(self, oid_hex: str) -> int:
        if len(oid_hex) != 40:
            return -1
        try:
            raw_oid = binascii.unhexlify(oid_hex)
        except (binascii.Error, ValueError):
            return -1
        return self.find_oid_index(raw_oid)

    def _oid_raw_at(self, g_idx: int) -> bytes:
        layer = self._layer_for_idx(g_idx)
        pos = layer.oidl_start + (g_idx - layer.base_start_idx) * 20
        return layer.buf[pos : pos + 20]

    def _oid_hex_at(self, g_idx: int) -> str:
        return self._oid_raw_at(g_idx).hex()

    def parent_indices(self, idx: int) -> tuple[int, ...] | None:
        if idx < 0 or idx >= self.total:
            return None
        layer = self._layer_for_idx(idx)
        local_idx = idx - layer.base_start_idx
        layer_end = layer.end_idx
        buf = layer.buf
        p1, p2 = _UNPACK_2I(buf, layer.cdat_start + local_idx * 36 + 20)
        if p1 == _CG_PARENT_NONE:
            return () if p2 == _CG_PARENT_NONE else None
        if p1 >= layer_end:
            return None
        if p2 == _CG_PARENT_NONE:
            return (p1,)
        if (p2 & _CG_EXTRA_EDGE_MASK) == 0:
            return (p1, p2) if p2 < layer_end else None

        edge_start = layer.edge_start
        edge_end = layer.edge_end
        if edge_end <= edge_start:
            return None
        pos = edge_start + (p2 & _CG_PARENT_VALUE_MASK) * 4
        if pos < edge_start or pos + 4 > edge_end:
            return None
        parents = [p1]
        unpack_1i = _UNPACK_1I
        while pos + 4 <= edge_end:
            word = unpack_1i(buf, pos)[0]
            pos += 4
            ep = word & _CG_PARENT_VALUE_MASK
            if ep >= layer_end:
                return None
            parents.append(ep)
            if word & _CG_EXTRA_EDGE_MASK:
                return tuple(parents)
        return None

    def parent_raw_oids_by_raw(self, raw_oid: bytes) -> tuple[bytes, ...] | None:
        idx = self.find_oid_index(raw_oid)
        if idx < 0:
            return None
        p_idxs = self.parent_indices(idx)
        if p_idxs is None:
            return None
        if len(self._layers) == 1:
            layer = self._layers[0]
            buf = layer.buf
            oidl_off = layer.oidl_start
            return tuple(
                buf[oidl_off + p * 20 : oidl_off + (p + 1) * 20]
                for p in p_idxs
            )
        return tuple(self._oid_raw_at(p) for p in p_idxs)

    def commit_meta_by_oid(self, oid_hex: str) -> tuple[str, tuple[str, ...]] | None:
        idx = self.lookup_oid(oid_hex)
        if idx < 0:
            return None
        p_idxs = self.parent_indices(idx)
        if p_idxs is None:
            return None
        layer = self._layer_for_idx(idx)
        rec_off = layer.cdat_start + (idx - layer.base_start_idx) * 36
        tree_hex = layer.buf[rec_off : rec_off + 20].hex()
        if len(self._layers) == 1:
            buf = layer.buf
            oidl_off = layer.oidl_start
            parents = tuple(
                buf[oidl_off + p * 20 : oidl_off + (p + 1) * 20].hex()
                for p in p_idxs
            )
        else:
            parents = tuple(self._oid_hex_at(p) for p in p_idxs)
        return tree_hex, parents

    def is_ancestor_idx(self, tag_idx: int, head_idx: int) -> bool | None:
        total = self.total
        if tag_idx < 0 or tag_idx >= total or head_idx < 0 or head_idx >= total:
            return None
        if tag_idx == head_idx:
            return True

        unpack_1i = _UNPACK_1I
        unpack_3i = _UNPACK_3I
        t_layer = self._layer_for_idx(tag_idx)
        h_layer = self._layer_for_idx(head_idx)
        t_gen = (
            unpack_1i(
                t_layer.buf,
                t_layer.cdat_start + (tag_idx - t_layer.base_start_idx) * 36 + 28,
            )[0]
            >> 2
        )
        h_gen = (
            unpack_1i(
                h_layer.buf,
                h_layer.cdat_start + (head_idx - h_layer.base_start_idx) * 36 + 28,
            )[0]
            >> 2
        )
        if t_gen > 0 and h_gen > 0 and h_gen < t_gen:
            return False

        visited = bytearray(total)
        visited[head_idx] = 1
        stack: list[int] = []
        cur = head_idx
        cur_layer = h_layer
        cur_buf = cur_layer.buf
        cur_cdat = cur_layer.cdat_start
        cur_base = cur_layer.base_start_idx
        cur_end = cur_layer.end_idx
        layer_for_idx = self._layer_for_idx

        while True:
            while True:
                if not (cur_base <= cur < cur_end):
                    cur_layer = layer_for_idx(cur)
                    cur_buf = cur_layer.buf
                    cur_cdat = cur_layer.cdat_start
                    cur_base = cur_layer.base_start_idx
                    cur_end = cur_layer.end_idx

                p1, p2, gen_word = unpack_3i(
                    cur_buf, cur_cdat + (cur - cur_base) * 36 + 20
                )
                if t_gen > 0 and 0 < (gen_word >> 2) < t_gen:
                    break
                if p1 == _CG_PARENT_NONE:
                    if p2 != _CG_PARENT_NONE:
                        return None
                    break
                if p1 >= cur_end:
                    return None
                if p1 == tag_idx:
                    return True

                if p2 == _CG_PARENT_NONE:
                    if visited[p1]:
                        break
                    visited[p1] = 1
                    cur = p1
                    continue

                if (p2 & _CG_EXTRA_EDGE_MASK) == 0:
                    if p2 >= cur_end:
                        return None
                    if p2 == tag_idx:
                        return True
                    if not visited[p2]:
                        visited[p2] = 1
                        stack.append(p2)
                    if visited[p1]:
                        break
                    visited[p1] = 1
                    cur = p1
                    continue

                edge_start = cur_layer.edge_start
                edge_end = cur_layer.edge_end
                if edge_end <= edge_start:
                    return None
                pos = edge_start + (p2 & _CG_PARENT_VALUE_MASK) * 4
                if pos < edge_start or pos + 4 > edge_end:
                    return None
                octo_start = len(stack)
                terminated = False
                found_tag = False
                while pos + 4 <= edge_end:
                    word = unpack_1i(cur_buf, pos)[0]
                    pos += 4
                    ep = word & _CG_PARENT_VALUE_MASK
                    if ep >= cur_end:
                        return None
                    if ep == tag_idx:
                        found_tag = True
                    elif not visited[ep]:
                        visited[ep] = 1
                        stack.append(ep)
                    if word & _CG_EXTRA_EDGE_MASK:
                        terminated = True
                        break
                if not terminated:
                    return None
                if found_tag:
                    return True
                if len(stack) - octo_start > 1:
                    stack[octo_start:] = stack[octo_start:][::-1]
                if visited[p1]:
                    break
                visited[p1] = 1
                cur = p1

            if not stack:
                return False
            cur = stack.pop()

    def is_ancestor(self, tag_commit: str, head_commit: str) -> bool | None:
        t_idx = self.lookup_oid(tag_commit)
        if t_idx < 0:
            return None
        h_idx = self.lookup_oid(head_commit)
        if h_idx < 0:
            return None
        return self.is_ancestor_idx(t_idx, h_idx)


def _parse_commit_graph_layer(
    cg_path: str,
    expected_base_graphs: int,
    expected_base_oids: bytes,
    expected_trailer_oid: bytes | None,
    base_start_idx: int,
) -> tuple[_CommitGraphLayer, bytes] | None:
    """Read, validate, and SHA-1-verify one monolithic or split `CGPH` v1 layer."""
    fd = -1
    try:
        fd = os.open(cg_path, os.O_RDONLY | _O_BINARY)
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_size < 64
            or st.st_size > _COMMIT_GRAPH_MAX_BYTES
        ):
            return None
        buf = _pread_exact(fd, st.st_size, 0)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if buf is None or len(buf) < 64 or buf[:4] != _CGPH_MAGIC:
        return None
    version = buf[4]
    hash_version = buf[5]
    num_chunks = buf[6]
    base_graphs = buf[7]
    if (
        version != 1
        or hash_version != 1
        or num_chunks < 3
        or base_graphs != expected_base_graphs
    ):
        return None

    trailer_off = len(buf) - 20
    table_end = 8 + (num_chunks + 1) * 12
    if table_end > trailer_off:
        return None

    table_entries: list[tuple[bytes, int]] = []
    for idx in range(num_chunks + 1):
        pos = 8 + idx * 12
        cid = buf[pos : pos + 4]
        coff = struct.unpack_from(">Q", buf, pos + 4)[0]
        table_entries.append((cid, coff))

    if table_entries[0][1] < table_end:
        return None
    term_id, term_off = table_entries[num_chunks]
    if term_id != b"\x00\x00\x00\x00" or term_off != trailer_off:
        return None

    chunks: dict[bytes, tuple[int, int]] = {}
    for idx in range(num_chunks):
        cid, c_start = table_entries[idx]
        _, c_end = table_entries[idx + 1]
        if cid == b"\x00\x00\x00\x00" or c_end < c_start or cid in chunks:
            return None
        chunks[cid] = (c_start, c_end)

    if b"OIDF" not in chunks or b"OIDL" not in chunks or b"CDAT" not in chunks:
        return None

    if expected_base_graphs == 0:
        if b"BASE" in chunks:
            return None
    else:
        if b"BASE" not in chunks:
            return None
        b_start, b_end = chunks[b"BASE"]
        if (b_end - b_start) != expected_base_graphs * 20:
            return None
        if buf[b_start:b_end] != expected_base_oids:
            return None

    oidf_start, oidf_end = chunks[b"OIDF"]
    if oidf_end - oidf_start != 1024:
        return None
    fanout = struct.unpack_from(">256I", buf, oidf_start)
    prev = 0
    for count_val in fanout:
        if count_val < prev:
            return None
        prev = count_val
    local_total = fanout[255]
    if base_start_idx + local_total >= _CG_PARENT_NONE:
        return None

    oidl_start, oidl_end = chunks[b"OIDL"]
    cdat_start, cdat_end = chunks[b"CDAT"]
    if (oidl_end - oidl_start) != local_total * 20 or (
        cdat_end - cdat_start
    ) != local_total * 36:
        return None

    edge_start = 0
    edge_end = 0
    if b"EDGE" in chunks:
        edge_start, edge_end = chunks[b"EDGE"]
        if ((edge_end - edge_start) & 3) != 0:
            return None

    import hashlib

    trailer = buf[trailer_off:]
    if expected_trailer_oid is not None and trailer != expected_trailer_oid:
        return None
    if hashlib.sha1(memoryview(buf)[:trailer_off]).digest() != trailer:
        return None

    return (
        _CommitGraphLayer(
            buf=buf,
            base_start_idx=base_start_idx,
            local_total=local_total,
            fanout=fanout,
            oidl_start=oidl_start,
            cdat_start=cdat_start,
            edge_start=edge_start,
            edge_end=edge_end,
        ),
        trailer,
    )


def _load_commit_graph_v1(common_dir: str) -> _CommitGraphV1 | None:
    """Parse & SHA-1-verify monolithic `commit-graph` or split `commit-graph-chain`; `None` fail-closed."""
    cg_path = os.path.join(common_dir, "objects", "info", "commit-graph")
    try:
        cg_st = os.lstat(cg_path)
    except FileNotFoundError:
        cg_st = None
    except OSError:
        return None

    if cg_st is not None:
        if not stat.S_ISREG(cg_st.st_mode):
            return None
        mono = _parse_commit_graph_layer(cg_path, 0, b"", None, 0)
        if mono is None:
            return None
        return _CommitGraphV1((mono[0],))

    chains_dir = os.path.join(common_dir, "objects", "info", "commit-graphs")
    chain_file = os.path.join(chains_dir, "commit-graph-chain")
    fd = -1
    try:
        fd = os.open(chain_file, os.O_RDONLY | _O_BINARY)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > 65536:
            return None
        raw_chain = _pread_exact(fd, st.st_size, 0)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if not raw_chain:
        return None
    try:
        chain_text = raw_chain.decode("ascii")
    except UnicodeDecodeError:
        return None

    if chain_text.endswith("\n"):
        chain_text = chain_text[:-1]
    if not chain_text:
        return None
    raw_lines = chain_text.split("\n")
    if not (1 <= len(raw_lines) <= _COMMIT_GRAPH_MAX_CHAIN_LAYERS):
        return None

    layers: list[_CommitGraphLayer] = []
    cum_base_oids = bytearray()
    seen_hashes: set[bytes] = set()
    cum_commits = 0
    cum_bytes = 0

    for layer_idx, raw_line in enumerate(raw_lines):
        hex_oid = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if _SHA1_HEX_RE.fullmatch(hex_oid) is None:
            return None
        raw_oid = bytes.fromhex(hex_oid)
        if raw_oid in seen_hashes:
            return None
        seen_hashes.add(raw_oid)

        layer_path = os.path.join(chains_dir, f"graph-{hex_oid}.graph")
        try:
            lst = os.lstat(layer_path)
        except OSError:
            return None
        if not stat.S_ISREG(lst.st_mode):
            return None
        cum_bytes += lst.st_size
        if cum_bytes > _COMMIT_GRAPH_MAX_BYTES * 2:
            return None

        parsed = _parse_commit_graph_layer(
            layer_path,
            layer_idx,
            bytes(cum_base_oids),
            raw_oid,
            cum_commits,
        )
        if parsed is None:
            return None
        layer_obj, _ = parsed
        layers.append(layer_obj)
        cum_base_oids.extend(raw_oid)
        cum_commits = layer_obj.end_idx

    return _CommitGraphV1(tuple(layers))


def _peel_oid_to_commit(
    common_dir: str,
    oid: str,
    *,
    pack_store: _FastPackStore,
    known_commit: tuple[str, tuple[str, tuple[str, ...]]] | None = None,
    commit_graph: _CommitGraphV1 | None = None,
) -> tuple[str, tuple[str, tuple[str, ...]]] | None:
    """Peel loose or packed `oid` across up to 8 tag hops to `(commit_oid, (tree_oid, parents))`."""
    cur_oid = oid

    for _ in range(_MAX_TAG_PEEL_HOPS + 1):
        if known_commit is not None and cur_oid == known_commit[0]:
            return known_commit
        if _SHA1_HEX_RE.fullmatch(cur_oid) is None:
            return None

        obj_path = os.path.join(common_dir, "objects", cur_oid[:2], cur_oid[2:])
        raw: bytes | None = None
        try:
            with open(obj_path, "rb") as fh:
                raw = fh.read(_LOOSE_HEADER_READ_BYTES)
        except FileNotFoundError:
            if commit_graph is not None:
                cg_meta = commit_graph.commit_meta_by_oid(cur_oid)
                if cg_meta is not None:
                    return cur_oid, cg_meta
            step = pack_store.peel_step(cur_oid)
            if step is None:
                return None
            step_type, payload = step
            if step_type == _OBJ_COMMIT:
                return cur_oid, payload  # type: ignore[return-value]
            if step_type == _OBJ_TAG:
                parsed_tag = _parse_tag_target(payload)  # type: ignore[arg-type]
                if parsed_tag is None:
                    return None
                next_oid, target_type = parsed_tag
                if target_type in (b"commit", b"tag"):
                    cur_oid = next_oid
                    continue
            return None
        except OSError:
            return None

        if not raw:
            return None
        try:
            dobj = zlib.decompressobj()
            data = dobj.decompress(raw, _LOOSE_HEADER_READ_BYTES)
        except zlib.error:
            return None

        nul = data.find(b"\x00")
        if nul < 0:
            return None
        hdr = data[:nul]
        body = data[nul + 1 :]

        if hdr.startswith(b"commit ") and hdr[7:].isdigit():
            expected_len = int(hdr[7:])
            if dobj.eof and len(body) != expected_len:
                return None
            meta = _parse_commit_body_meta(body, dobj.eof)
            if meta is None and not dobj.eof:
                meta = _read_loose_commit_meta(common_dir, cur_oid)
            if meta is None:
                return None
            return cur_oid, meta

        if hdr.startswith(b"tag ") and hdr[4:].isdigit():
            if int(hdr[4:]) > _MAX_PACK_OBJECT_BYTES:
                return None
            parsed_tag = _parse_tag_target(body)
            if parsed_tag is None:
                return None
            next_oid, target_type = parsed_tag
            if target_type in (b"commit", b"tag"):
                cur_oid = next_oid
                continue
            return None

        return None

    return None


def _read_commit_meta(
    common_dir: str,
    pack_store: _FastPackStore,
    oid: str,
) -> tuple[str, tuple[str, ...]] | None:
    if pack_store._initialized and pack_store._valid and pack_store._packs:
        packed_meta = pack_store.read_commit_meta(oid)
        if packed_meta is not None:
            return packed_meta
    meta = _read_loose_commit_meta(common_dir, oid)
    if meta is not None:
        return meta
    return pack_store.read_commit_meta(oid)


def _is_ancestor_packed_bidirectional(
    common_dir: str,
    pack_store: _FastPackStore,
    tag_commit: str,
    head_commit: str,
    head_parents: tuple[str, ...],
    *,
    commit_graph: _CommitGraphV1 | None = None,
) -> bool | None:
    """First-parent-first + Bidirectional `FROM_TAG` 20B binary OID DAG walk (`<= 32,768` commits)."""
    unhexlify = binascii.unhexlify
    try:
        tag_raw = unhexlify(tag_commit)
        head_raw = unhexlify(head_commit)
        head_parents_raw = tuple(unhexlify(p) for p in head_parents)
    except (binascii.Error, ValueError):
        return None
    if len(tag_raw) != 20 or len(head_raw) != 20:
        return None

    tag_cg_idx = (
        commit_graph.find_oid_index(tag_raw) if commit_graph is not None else -1
    )
    marks: dict[bytes, int] = {
        head_raw: _ANC_HEAD_EXPANDED,
        tag_raw: _ANC_FROM_TAG,
    }
    parents_cache: dict[bytes, tuple[bytes, ...]] = {head_raw: head_parents_raw}
    head_stack: list[bytes] = []
    tag_queue: deque[bytes] = deque() if tag_cg_idx >= 0 else deque([tag_raw])
    active_head = 0

    for parent_raw in reversed(head_parents_raw):
        if parent_raw == tag_raw:
            return True
        if commit_graph is not None and tag_cg_idx >= 0:
            p_cg_idx = commit_graph.find_oid_index(parent_raw)
            if p_cg_idx >= 0:
                cg_res = commit_graph.is_ancestor_idx(tag_cg_idx, p_cg_idx)
                if cg_res is True:
                    return True
                if cg_res is False:
                    marks[parent_raw] = _ANC_HEAD_EXPANDED
                    parents_cache[parent_raw] = ()
                    continue
        p_st = marks.get(parent_raw, 0)
        if p_st & (_ANC_FROM_TAG | _ANC_HEAD_QUEUED | _ANC_HEAD_EXPANDED):
            continue
        marks[parent_raw] = p_st | _ANC_HEAD_QUEUED
        head_stack.append(parent_raw)
        active_head += 1

    prefer_pack = not os.path.exists(
        f"{common_dir}/objects/{head_commit[:2]}/{head_commit[2:]}"
    )

    def _read_loose_parents_raw(raw_oid: bytes) -> tuple[bytes, ...] | None:
        meta = _read_loose_commit_meta(common_dir, raw_oid.hex())
        if meta is None:
            return None
        return tuple(unhexlify(p) for p in meta[1])

    def _read_parents(raw_oid: bytes) -> tuple[bytes, ...] | None:
        nonlocal prefer_pack
        if commit_graph is not None:
            cg_parents = commit_graph.parent_raw_oids_by_raw(raw_oid)
            if cg_parents is not None:
                return cg_parents
        if prefer_pack:
            parents = pack_store.read_commit_parents_raw(raw_oid)
            if parents is None:
                parents = _read_loose_parents_raw(raw_oid)
        else:
            parents = _read_loose_parents_raw(raw_oid)
            if parents is None:
                parents = pack_store.read_commit_parents_raw(raw_oid)
                if parents is not None:
                    prefer_pack = True
        return parents

    def _paint_from_tag(start_raw: bytes) -> None:
        nonlocal active_head
        paint_stack = [start_raw]
        while paint_stack:
            cur_t = paint_stack.pop()
            st = marks.get(cur_t, 0)
            if st & _ANC_FROM_TAG:
                continue
            if st & _ANC_HEAD_QUEUED:
                active_head -= 1
            marks[cur_t] = st | _ANC_FROM_TAG
            if st & _ANC_HEAD_EXPANDED:
                for gp in parents_cache.get(cur_t, ()):
                    if not (marks.get(gp, 0) & _ANC_FROM_TAG):
                        paint_stack.append(gp)
            else:
                tag_queue.append(cur_t)

    head_inspected = 1
    tag_inspected = 0
    complete_graph = True

    while active_head > 0 and head_stack:
        if head_inspected >= _MAX_PACKED_ANCESTOR_COMMITS:
            complete_graph = False
            break

        curr_h: bytes | None = None
        while head_stack:
            cand_h = head_stack.pop()
            st_h = marks[cand_h]
            if st_h & _ANC_FROM_TAG:
                marks[cand_h] = st_h & ~_ANC_HEAD_QUEUED
                continue
            active_head -= 1
            marks[cand_h] = (st_h & ~_ANC_HEAD_QUEUED) | _ANC_HEAD_EXPANDED
            curr_h = cand_h
            break

        if curr_h is None:
            break

        if commit_graph is not None and tag_cg_idx >= 0:
            c_cg_idx = commit_graph.find_oid_index(curr_h)
            if c_cg_idx >= 0:
                cg_res = commit_graph.is_ancestor_idx(tag_cg_idx, c_cg_idx)
                if cg_res is True:
                    return True
                if cg_res is False:
                    parents_cache[curr_h] = ()
                    continue

        h_parents = _read_parents(curr_h)
        if h_parents is None:
            marks[curr_h] &= ~_ANC_HEAD_EXPANDED
            complete_graph = False
            continue

        head_inspected += 1
        parents_cache[curr_h] = h_parents
        for parent_raw in reversed(h_parents):
            if parent_raw == tag_raw:
                return True
            if commit_graph is not None and tag_cg_idx >= 0:
                p_cg_idx = commit_graph.find_oid_index(parent_raw)
                if p_cg_idx >= 0:
                    cg_res = commit_graph.is_ancestor_idx(tag_cg_idx, p_cg_idx)
                    if cg_res is True:
                        return True
                    if cg_res is False:
                        marks[parent_raw] = (
                            marks.get(parent_raw, 0) | _ANC_HEAD_EXPANDED
                        )
                        parents_cache[parent_raw] = ()
                        continue
            p_st = marks.get(parent_raw, 0)
            if p_st & (_ANC_FROM_TAG | _ANC_HEAD_QUEUED | _ANC_HEAD_EXPANDED):
                continue
            marks[parent_raw] = p_st | _ANC_HEAD_QUEUED
            head_stack.append(parent_raw)
            active_head += 1

        # Interleave FROM_TAG stale-painting (1:1 for first 256 tag ancestors, 1:8 thereafter).
        if (
            active_head > 0
            and tag_queue
            and (tag_inspected < 256 or (head_inspected & 7) == 0)
        ):
            curr_t = tag_queue.popleft()
            t_parents = parents_cache.get(curr_t)
            if t_parents is None:
                t_parents = _read_parents(curr_t)
                if t_parents is not None:
                    tag_inspected += 1
            if t_parents is not None:
                for tp in t_parents:
                    if not (marks.get(tp, 0) & _ANC_FROM_TAG):
                        _paint_from_tag(tp)

    if complete_graph and active_head == 0:
        return False
    return None


def _is_ancestor_bfs(
    common_dir: str,
    pack_store: _FastPackStore,
    tag_commit: str,
    head_commit: str,
    head_parents: tuple[str, ...],
    *,
    commit_graph: _CommitGraphV1 | None = None,
) -> bool | None:
    """Bounded ancestry walk (`<= 128` loose or `<= 32,768` packed bidirectional DAG walk)."""
    if tag_commit in head_parents:
        return True

    has_packs = pack_store._ensure_loaded() and bool(pack_store._packs)
    if has_packs and _MAX_ANCESTOR_BFS_COMMITS == 128:
        return _is_ancestor_packed_bidirectional(
            common_dir,
            pack_store,
            tag_commit,
            head_commit,
            head_parents,
            commit_graph=commit_graph,
        )

    tag_cg_idx = (
        commit_graph.lookup_oid(tag_commit)
        if (commit_graph is not None and _MAX_ANCESTOR_BFS_COMMITS == 128)
        else -1
    )
    visited: set[str] = {head_commit}
    queue: deque[str] = deque()
    for parent in head_parents:
        if parent not in visited:
            if commit_graph is not None and tag_cg_idx >= 0:
                p_cg_idx = commit_graph.lookup_oid(parent)
                if p_cg_idx >= 0:
                    cg_res = commit_graph.is_ancestor_idx(tag_cg_idx, p_cg_idx)
                    if cg_res is True:
                        return True
                    if cg_res is False:
                        visited.add(parent)
                        continue
            visited.add(parent)
            queue.append(parent)

    inspected = 1
    complete_graph = True
    prefer_pack = has_packs and not os.path.exists(
        f"{common_dir}/objects/{head_commit[:2]}/{head_commit[2:]}"
    )
    while queue:
        if inspected >= _MAX_ANCESTOR_BFS_COMMITS:
            complete_graph = False
            break
        curr = queue.popleft()
        if prefer_pack:
            meta = pack_store.read_commit_meta(curr)
            if meta is None:
                meta = _read_loose_commit_meta(common_dir, curr)
        else:
            meta = _read_loose_commit_meta(common_dir, curr)
            if meta is None:
                meta = pack_store.read_commit_meta(curr)
                if meta is not None:
                    prefer_pack = True
        if meta is None:
            complete_graph = False
            continue
        inspected += 1
        _, parents = meta
        for parent in parents:
            if parent == tag_commit:
                return True
            if parent not in visited:
                if commit_graph is not None and tag_cg_idx >= 0:
                    p_cg_idx = commit_graph.lookup_oid(parent)
                    if p_cg_idx >= 0:
                        cg_res = commit_graph.is_ancestor_idx(tag_cg_idx, p_cg_idx)
                        if cg_res is True:
                            return True
                        if cg_res is False:
                            visited.add(parent)
                            continue
                visited.add(parent)
                queue.append(parent)

    if complete_graph and not queue:
        return False
    return None


def _can_fast_diff_release_paths(paths: tuple[str, ...]) -> bool:
    if not paths:
        return False
    for p in paths:
        if (
            not p
            or p.startswith(("/", ":"))
            or p.endswith("/")
            or "\\" in p
            or "\x00" in p
            or any(ch in p for ch in "?*[]")
        ):
            return False
        if any(seg in ("", ".", "..") for seg in p.split("/")):
            return False
    return True


def _parse_tree_body_subset(
    body: bytes,
    wanted: frozenset[bytes],
) -> dict[bytes, tuple[bytes, bytes]] | None:
    found: dict[bytes, tuple[bytes, bytes]] = {}
    pos = 0
    n = len(body)
    while pos < n:
        sp = body.find(b" ", pos)
        if sp <= pos:
            return None
        nul_pos = body.find(b"\x00", sp + 1)
        if nul_pos <= sp + 1:
            return None
        oid_end = nul_pos + 21
        if oid_end > n:
            return None
        name = body[sp + 1 : nul_pos]
        if name in wanted:
            mode_norm = body[pos:sp].lstrip(b"0") or b"0"
            found[name] = (mode_norm, body[nul_pos + 1 : oid_end])
        pos = oid_end
    return found


def _parse_tree_record_at(
    body: bytes,
    n: int,
    pos: int,
) -> tuple[int, bytes, bytes, bytes, bytes] | None:
    sp = body.find(b" ", pos, min(n, pos + 7))
    if sp <= pos:
        return None
    raw_mode = body[pos:sp]
    if raw_mode not in _VALID_GIT_TREE_MODES:
        return None
    nul = body.find(b"\x00", sp + 1)
    if nul <= sp + 1:
        return None
    end = nul + 21
    if end > n:
        return None
    name = body[sp + 1 : nul]
    if b"/" in name:
        return None
    is_dir = raw_mode in (b"40000", b"040000")
    mode_norm = _TREE_MODE_DIR if is_dir else raw_mode
    sort_key = (name + b"/") if is_dir else name
    return end, name, mode_norm, body[nul + 1 : end], sort_key


_TREE_RECORDS_RE = re.compile(
    rb"(?:[^ \x00]+ [^\x00/]+\x00.{20})*+",
    re.DOTALL,
)


def _bsearch_sorted_tree_body_subset(
    body: bytes,
    n: int,
    rec0: tuple[int, bytes, bytes, bytes, bytes],
    wanted: frozenset[bytes],
) -> dict[bytes, tuple[bytes, bytes]] | None:
    """Stratified 16-anchor `O(log N)` binary search on `>= 32 KiB` sorted Git trees (`None` = fallback)."""
    for w_chk in wanted:
        if not w_chk or b"\x00" in w_chk or b"/" in w_chk:
            return None

    def _sync_4_records(
        scan_from: int,
        hi_limit: int,
    ) -> tuple[int, int, bytes, bytes, int, bytes, int] | None:
        cur_scan = scan_from
        nul_bound = hi_limit - 21
        for _ in range(8):
            if cur_scan >= nul_bound:
                return None
            nul = body.find(b"\x00", cur_scan, nul_bound)
            if nul < 0:
                return None
            cand = nul + 21
            cur_scan = nul + 1
            r0 = _parse_tree_record_at(body, n, cand)
            if r0 is None or r0[0] > hi_limit:
                continue
            r1 = _parse_tree_record_at(body, n, r0[0])
            if r1 is None or r1[0] > hi_limit or not (r0[4] < r1[4]):
                continue
            r2 = _parse_tree_record_at(body, n, r1[0])
            if r2 is None or r2[0] > hi_limit or not (r1[4] < r2[4]):
                continue
            r3 = _parse_tree_record_at(body, n, r2[0])
            if r3 is None or r3[0] > hi_limit or not (r2[4] < r3[4]):
                continue
            return r1[0], r2[0], r2[4], r0[4], cand, r3[4], r3[0]
        return None

    anchors: list[tuple[int, int, bytes]] = []
    prev_end = rec0[0]
    prev_key = rec0[4]
    for k in range(1, 17):
        probe = (k * n) // 17
        if probe < prev_end:
            probe = prev_end
        got = _sync_4_records(probe, n)
        if got is None:
            return None
        r2_start, r2_end, r2_key, r0_key, _r0_start, r3_key, r3_end = got
        if not (prev_key < r0_key):
            return None
        anchors.append((r2_start, r2_end, r2_key))
        prev_end = r3_end
        prev_key = r3_key

    found: dict[bytes, tuple[bytes, bytes]] = {}
    if rec0[1] in wanted:
        found[rec0[1]] = (rec0[2], rec0[3])

    def _search_target_key(
        target_key: bytes,
        init_lo: int,
        init_lo_key: bytes | None,
    ) -> tuple[bool, int, bytes, int, bytes | None]:
        lo = init_lo
        lo_key = init_lo_key
        hi = n
        hi_key: bytes | None = None

        a_lo = 0
        a_hi = 15
        while a_lo <= a_hi:
            a_mid = (a_lo + a_hi) >> 1
            anc_start, anc_end, anc_key = anchors[a_mid]
            if anc_key < target_key:
                if anc_end > lo:
                    lo = anc_end
                    lo_key = anc_key
                a_lo = a_mid + 1
            else:
                if anc_start < hi and anc_start >= lo:
                    hi = anc_start
                    hi_key = anc_key
                a_hi = a_mid - 1

        while hi - lo > _TREE_STRATIFIED_LEAF_BYTES:
            mid = (lo + hi) >> 1
            got = _sync_4_records(mid, hi)
            if got is None:
                got = _sync_4_records((lo + mid) >> 1, hi)
                if got is None:
                    if hi - lo <= 1024:
                        break
                    return False, 0, b"", 0, None
            r2_start, r2_end, r2_key, r0_key, _r0_start, r3_key, _r3_end = got
            if lo_key is not None and not (lo_key < r0_key):
                return False, 0, b"", 0, None
            if hi_key is not None and not (r3_key < hi_key):
                return False, 0, b"", 0, None
            if r2_key < target_key:
                lo = r2_end
                lo_key = r2_key
            else:
                hi = r2_start
                hi_key = r2_key

        pos = lo
        cur_prev_key = lo_key
        while pos < hi:
            rec = _parse_tree_record_at(body, n, pos)
            if rec is None:
                return False, 0, b"", 0, None
            r_end, r_name, r_mode, r_oid, r_key = rec
            if r_end > hi:
                return False, 0, b"", 0, None
            if cur_prev_key is not None and not (cur_prev_key < r_key):
                return False, 0, b"", 0, None
            if r_name in wanted:
                found[r_name] = (r_mode, r_oid)
            cur_prev_key = r_key
            pos = r_end

        if pos != hi:
            return False, 0, b"", 0, None

        if hi < n:
            rec_hi = _parse_tree_record_at(body, n, hi)
            if rec_hi is None:
                return False, 0, b"", 0, None
            r_end, r_name, r_mode, r_oid, r_key = rec_hi
            if cur_prev_key is not None and not (cur_prev_key < r_key):
                return False, 0, b"", 0, None
            if hi_key is not None and r_key > hi_key:
                return False, 0, b"", 0, None
            if r_name in wanted:
                found[r_name] = (r_mode, r_oid)
            cur_prev_key = r_key
            pos = r_end

        return (
            True,
            pos,
            (cur_prev_key if cur_prev_key is not None else b""),
            lo,
            lo_key,
        )

    prefix_end = rec0[0]
    prefix_max_key = rec0[4]
    carry_lo = prefix_end
    carry_lo_key: bytes | None = prefix_max_key
    for w_name in sorted(wanted):
        dir_key = w_name + b"/"
        if dir_key <= prefix_max_key:
            continue
        if carry_lo_key is not None and not (carry_lo_key < w_name):
            carry_lo = prefix_end if prefix_max_key < w_name else 0
            carry_lo_key = prefix_max_key if carry_lo > 0 else None
        ok, reached_pos, last_key, used_lo, used_lo_key = _search_target_key(
            w_name, carry_lo, carry_lo_key
        )
        if not ok:
            return None
        if used_lo <= prefix_end and reached_pos > prefix_end:
            prefix_end = reached_pos
            prefix_max_key = last_key
        if used_lo_key is not None:
            carry_lo = used_lo
            carry_lo_key = used_lo_key
        if reached_pos < n and last_key < dir_key:
            ok2, reached2, last2, used2, _ = _search_target_key(
                dir_key, reached_pos, last_key
            )
            if not ok2:
                return None
            if used2 <= prefix_end and reached2 > prefix_end:
                prefix_end = reached2
                prefix_max_key = last2
            carry_lo = reached_pos
            carry_lo_key = last_key

    return found


def _lookup_tree_body_subset(
    body: bytes,
    wanted: frozenset[bytes],
) -> dict[bytes, tuple[bytes, bytes]] | None:
    """Lookup `wanted` entries via stratified `O(log N)` binary search (`>= 32 KiB`) or C record alignment."""
    n = len(body)
    if (
        n < _TREE_BSEARCH_MIN_BYTES
        or not wanted
        or len(wanted) > _TREE_BSEARCH_MAX_WANTED
    ):
        return _parse_tree_body_subset(body, wanted)
    if body[n - 21] != 0:
        return _parse_tree_body_subset(body, wanted)
    rec0 = _parse_tree_record_at(body, n, 0)
    if rec0 is None:
        return _parse_tree_body_subset(body, wanted)

    if n >= _TREE_STRATIFIED_BSEARCH_MIN_BYTES:
        bsearch_res = _bsearch_sorted_tree_body_subset(body, n, rec0, wanted)
        if bsearch_res is not None:
            return bsearch_res
        return _parse_tree_body_subset(body, wanted)

    cands: list[tuple[int, int, bytes, bytes, bytes]] = []
    for w_chk in wanted:
        if not w_chk or b"\x00" in w_chk or b"/" in w_chk:
            return _parse_tree_body_subset(body, wanted)
        needle = b" " + w_chk + b"\x00"
        w_len = len(w_chk)
        pos = 0
        while True:
            sp = body.find(needle, pos)
            if sp < 0:
                break
            pos = sp + 1
            end = sp + 2 + w_len + 20
            if end > n:
                continue
            for mode_len in (6, 5):
                m_start = sp - mode_len
                if m_start < 0 or (m_start != 0 and body[m_start - 21] != 0):
                    continue
                raw_mode = body[m_start:sp]
                if raw_mode in _VALID_GIT_TREE_MODES:
                    norm_mode = (
                        _TREE_MODE_DIR
                        if raw_mode in (b"40000", b"040000")
                        else raw_mode
                    )
                    cands.append(
                        (
                            m_start,
                            end,
                            norm_mode,
                            w_chk,
                            body[sp + 2 + w_len : end],
                        )
                    )

    cands.sort(key=lambda item: item[0])
    found: dict[bytes, tuple[bytes, bytes]] = {}
    aligned_pos = 0
    for cand_start, cand_end, norm_mode, w_name, oid_b in cands:
        if cand_start < aligned_pos:
            continue
        while aligned_pos < cand_start:
            m = _TREE_RECORDS_RE.match(body, aligned_pos, cand_start)
            if m is None:
                return _parse_tree_body_subset(body, wanted)
            cur = m.end()
            if cur == cand_start:
                aligned_pos = cur
                break
            rec_skip = _parse_tree_record_at(body, n, cur)
            if rec_skip is None:
                return _parse_tree_body_subset(body, wanted)
            aligned_pos = rec_skip[0]
        if aligned_pos == cand_start:
            found[w_name] = (norm_mode, oid_b)
            aligned_pos = cand_end

    m_tail = _TREE_RECORDS_RE.match(body, aligned_pos, n)
    if m_tail is None or m_tail.end() != n:
        return _parse_tree_body_subset(body, wanted)
    return found


def _read_loose_root_tree_subset(
    common_dir: str,
    tree_oid: str,
    wanted: frozenset[bytes],
    max_obj_bytes: int = _MAX_TREE_OBJECT_BYTES,
) -> dict[bytes, tuple[bytes, bytes]] | None:
    """Parse a loose Git tree (`<= max_obj_bytes`, default `4 MiB`) into `{name: (norm_mode, 20B_oid)}`."""
    if _SHA1_HEX_RE.fullmatch(tree_oid) is None:
        return None
    obj_path = os.path.join(common_dir, "objects", tree_oid[:2], tree_oid[2:])
    max_comp_bytes = max_obj_bytes + 65536
    try:
        with open(obj_path, "rb") as fh:
            raw = fh.read(max_comp_bytes + 1)
    except OSError:
        return None
    if not raw or len(raw) > max_comp_bytes:
        return None

    try:
        dobj = zlib.decompressobj()
        data = dobj.decompress(raw, max_obj_bytes + 64)
    except zlib.error:
        return None
    if dobj.unconsumed_tail or not dobj.eof:
        return None

    nul = data.find(b"\x00")
    if nul <= 5 or not data.startswith(b"tree ") or not data[5:nul].isdigit():
        return None
    expected_len = int(data[5:nul])
    body = data[nul + 1 :]
    if expected_len > max_obj_bytes or len(body) != expected_len:
        return None
    return _lookup_tree_body_subset(body, wanted)


def _read_root_tree_subset(
    common_dir: str,
    pack_store: _FastPackStore,
    tree_oid: str,
    wanted: frozenset[bytes],
) -> dict[bytes, tuple[bytes, bytes]] | None:
    loose = _read_loose_root_tree_subset(
        common_dir, tree_oid, wanted, max_obj_bytes=_MAX_TREE_OBJECT_BYTES
    )
    if loose is not None:
        return loose
    packed_body = pack_store.read_tree_body(tree_oid)
    if packed_body is None:
        return None
    return _lookup_tree_body_subset(packed_body, wanted)


_TREE_MODE_DIR = b"40000"


def _build_release_paths_trie(
    release_paths: tuple[str, ...],
) -> dict[bytes, object]:
    """Build a POSIX byte-segment path trie (`None` = terminal watched entry/subtree)."""
    trie: dict[bytes, object] = {}
    for path_str in release_paths:
        segs = [seg.encode("utf-8") for seg in path_str.split("/")]
        cur: dict[bytes, object] = trie
        subsumed = False
        for seg in segs[:-1]:
            existing = cur.get(seg)
            if existing is None and seg in cur:
                subsumed = True
                break
            if isinstance(existing, dict):
                cur = existing
            else:
                nxt: dict[bytes, object] = {}
                cur[seg] = nxt
                cur = nxt
        if not subsumed:
            cur[segs[-1]] = None
    return trie


def _diff_tree_trie(
    common_dir: str,
    pack_store: _FastPackStore,
    tree_a: str | None,
    tree_b: str | None,
    trie: dict[bytes, object],
    depth: int = 0,
) -> bool | None:
    """Recursively diff two Merkle tree OIDs (`None` = empty virtual tree) across `trie`."""
    if tree_a == tree_b:
        return False
    if depth > 64:
        return None
    wanted = frozenset(trie)
    if tree_a is None:
        entries_a: dict[bytes, tuple[bytes, bytes]] | None = {}
    else:
        entries_a = _read_root_tree_subset(common_dir, pack_store, tree_a, wanted)
        if entries_a is None:
            return None

    if tree_b is None:
        entries_b: dict[bytes, tuple[bytes, bytes]] | None = {}
    else:
        entries_b = _read_root_tree_subset(common_dir, pack_store, tree_b, wanted)
        if entries_b is None:
            return None

    for name_b, sub_trie in trie.items():
        ent_a = entries_a.get(name_b)
        ent_b = entries_b.get(name_b)
        if ent_a == ent_b:
            continue
        if sub_trie is None:
            return True
        if (ent_a is not None and ent_a[0] != _TREE_MODE_DIR) or (
            ent_b is not None and ent_b[0] != _TREE_MODE_DIR
        ):
            return None
        child_a = ent_a[1].hex() if ent_a is not None else None
        child_b = ent_b[1].hex() if ent_b is not None else None
        sub_changed = _diff_tree_trie(
            common_dir,
            pack_store,
            child_a,
            child_b,
            sub_trie,  # type: ignore[arg-type]
            depth + 1,
        )
        if sub_changed is None:
            return None
        if sub_changed:
            return True
    return False


def _diff_root_trees(
    common_dir: str,
    pack_store: _FastPackStore,
    tag_tree: str,
    head_tree: str,
    release_paths: tuple[str, ...],
) -> bool | None:
    """Return `False` if unchanged, `True` if changed, or `None` to fall back to `git`."""
    if tag_tree == head_tree:
        return False
    if all("/" not in p for p in release_paths):
        wanted = frozenset(p.encode("utf-8") for p in release_paths)
        tag_entries = _read_root_tree_subset(common_dir, pack_store, tag_tree, wanted)
        if tag_entries is None:
            return None
        head_entries = _read_root_tree_subset(common_dir, pack_store, head_tree, wanted)
        if head_entries is None:
            return None
        return tag_entries != head_entries
    trie = _build_release_paths_trie(release_paths)
    return _diff_tree_trie(common_dir, pack_store, tag_tree, head_tree, trie)


def _resolve_release_tag_state(
    root: Path,
    pack_store_out: list[_FastPackStore | None] | None = None,
) -> tuple[tuple[int, int, int], str, bool, str | None, str | None, str | None]:
    dirs = _resolve_git_dirs(root)
    best_parts: tuple[int, int, int] | None = None
    best_tag = ""
    best_is_packed = False
    best_packed_oid = ""
    best_packed_next_pos = -1
    packed_tags_buf = b""
    head_commit: str | None = None
    tag_commit: str | None = None
    head_meta: tuple[str, tuple[str, ...]] | None = None
    tag_meta: tuple[str, tuple[str, ...]] | None = None
    pack_store: _FastPackStore | None = None

    try:
        if dirs is not None:
            git_dir, common_dir = dirs
            seen_bytes: set[bytes] = set()
            version_fullmatch = VERSION.fullmatch
            try:
                with os.scandir(os.path.join(common_dir, "refs", "tags")) as entries:
                    for entry in entries:
                        name = entry.name
                        if name.startswith("skills-v"):
                            value = name[8:]
                            if version_fullmatch(value):
                                a, b, c = value.split(".")
                                parts = (int(a), int(b), int(c))
                                if (
                                    best_parts is None or parts > best_parts
                                ) and _is_entry_file(entry):
                                    seen_bytes.add(name.encode("ascii"))
                                    best_parts = parts
                                    best_tag = name
                                    best_is_packed = False
            except FileNotFoundError:
                pass
            except OSError:
                best_parts = None
                dirs = None

            if dirs is not None:
                pack_store = _FastPackStore(common_dir)
                has_history_overrides = os.path.exists(
                    os.path.join(common_dir, "shallow")
                ) or os.path.exists(os.path.join(common_dir, "info", "grafts"))
                commit_graph: _CommitGraphV1 | None = None
                if not has_history_overrides and pack_store._ensure_loaded():
                    commit_graph = _load_commit_graph_v1(common_dir)
                try:
                    with _PackedRefsReader(common_dir) as packed_reader:
                        if packed_reader.has_replace_refs():
                            raise OSError("packed refs/replace active")
                        max_packed_rec = packed_reader.max_skill_tag_record(
                            seen_bytes
                        )
                        if max_packed_rec is not None:
                            packed_tags_buf = max_packed_rec
                        elif packed_reader._is_sorted_bsearch:
                            packed_tags_buf = packed_reader._fallback_full_buffer()
                        else:
                            packed_tags_buf = packed_reader.skill_tags_buffer()
                        bounds = (
                            _packed_skill_tags_scan_window(packed_tags_buf)
                            if packed_tags_buf
                            else None
                        )
                        if bounds is not None:
                            best_tag_b = b""
                            best_oid_b = b""
                            for match in _PACKED_SKILL_TAG_RE.finditer(
                                packed_tags_buf, bounds[0], bounds[1]
                            ):
                                tag_b = match.group(1)
                                if seen_bytes and tag_b in seen_bytes:
                                    continue
                                parts = (
                                    int(match.group(2)),
                                    int(match.group(3)),
                                    int(match.group(4)),
                                )
                                if best_parts is None or parts > best_parts:
                                    oid_b = _packed_line_oid_before(
                                        packed_tags_buf, match.start()
                                    )
                                    if oid_b is None:
                                        continue
                                    best_parts = parts
                                    best_tag_b = tag_b
                                    best_oid_b = oid_b
                                    best_packed_next_pos = match.end()
                                    best_is_packed = True
                            if best_is_packed:
                                best_tag = best_tag_b.decode("ascii")
                                best_packed_oid = best_oid_b.decode("ascii")

                        if best_parts is not None:
                            head_peeled = None
                            head_resolved = _resolve_ref_to_oid(
                                git_dir,
                                common_dir,
                                packed_reader,
                                os.path.join(git_dir, "HEAD"),
                            )
                            if head_resolved is not None:
                                head_peeled = _peel_oid_to_commit(
                                    common_dir,
                                    head_resolved[0],
                                    pack_store=pack_store,
                                    commit_graph=commit_graph,
                                )
                                if head_peeled is not None:
                                    head_commit, head_meta = head_peeled

                            if head_peeled is not None:
                                tag_peeled = None
                                if best_is_packed:
                                    peel_ok, packed_peeled_oid = _extract_packed_peeled_at(
                                        packed_tags_buf, best_packed_next_pos
                                    )
                                    if peel_ok:
                                        if packed_peeled_oid is not None:
                                            tag_peeled = _peel_oid_to_commit(
                                                common_dir,
                                                packed_peeled_oid,
                                                pack_store=pack_store,
                                                known_commit=head_peeled,
                                                commit_graph=commit_graph,
                                            )
                                        elif len(best_packed_oid) == 40:
                                            tag_peeled = _peel_oid_to_commit(
                                                common_dir,
                                                best_packed_oid,
                                                pack_store=pack_store,
                                                known_commit=head_peeled,
                                                commit_graph=commit_graph,
                                            )
                                else:
                                    tag_resolved = _resolve_ref_to_oid(
                                        git_dir,
                                        common_dir,
                                        packed_reader,
                                        os.path.join(common_dir, "refs", "tags", best_tag),
                                    )
                                    if tag_resolved is not None:
                                        tag_peeled = _peel_oid_to_commit(
                                            common_dir,
                                            tag_resolved[0],
                                            pack_store=pack_store,
                                            known_commit=head_peeled,
                                            commit_graph=commit_graph,
                                        )
                                if tag_peeled is not None:
                                    tag_commit, tag_meta = tag_peeled
                except OSError:
                    best_parts = None
                    dirs = None
                    head_commit = None
                    tag_commit = None
                    head_meta = None
                    tag_meta = None
                    commit_graph = None

        if best_parts is None:
            versions: list[tuple[tuple[int, int, int], str]] = []
            for candidate in git("tag", "--list", "skills-v*").stdout.splitlines():
                value = candidate.removeprefix("skills-v")
                if VERSION.fullmatch(value):
                    a, b, c = value.split(".")
                    versions.append(((int(a), int(b), int(c)), candidate))
            if not versions:
                raise ValueError("No previous Skills release tag")
            best_parts, best_tag = max(versions)
            dirs = None

        tag = best_tag

        if head_commit is None or tag_commit is None:
            rev = git("rev-parse", "HEAD^{commit}", f"refs/tags/{tag}^{{commit}}", check=False)
            commits = rev.stdout.splitlines() if rev.returncode == 0 else []
            if len(commits) != 2:
                raise RuntimeError(rev.stderr.strip() or f"unable to resolve HEAD and {tag}")
            head_commit, tag_commit = commits[0], commits[1]
            head_meta = None
            tag_meta = None

        if head_commit == tag_commit:
            if pack_store_out is not None and pack_store is not None:
                pack_store_out[0] = pack_store
                pack_store = None
            return (
                best_parts,
                tag,
                True,
                dirs[1] if dirs is not None else None,
                head_meta[0] if head_meta is not None else None,
                tag_meta[0] if tag_meta is not None else None,
            )

        anc_result: bool | None = None
        if (
            dirs is not None
            and pack_store is not None
            and head_meta is not None
            and not os.path.exists(os.path.join(dirs[1], "shallow"))
            and not os.path.exists(os.path.join(dirs[1], "info", "grafts"))
        ):
            active_cg = commit_graph if _MAX_ANCESTOR_BFS_COMMITS == 128 else None
            if active_cg is not None:
                anc_result = active_cg.is_ancestor(tag_commit, head_commit)
            if anc_result is None:
                anc_result = _is_ancestor_bfs(
                    dirs[1],
                    pack_store,
                    tag_commit,
                    head_commit,
                    head_meta[1],
                    commit_graph=active_cg,
                )

        if anc_result is False:
            raise ValueError(f"latest release tag {tag} is not an ancestor of HEAD")
        if anc_result is None:
            anc = git("merge-base", "--is-ancestor", f"refs/tags/{tag}", "HEAD", check=False)
            if anc.returncode == 1:
                raise ValueError(f"latest release tag {tag} is not an ancestor of HEAD")
            if anc.returncode != 0:
                raise RuntimeError(anc.stderr.strip() or f"git merge-base failed for {tag}")

        if pack_store_out is not None and pack_store is not None:
            pack_store_out[0] = pack_store
            pack_store = None

        return (
            best_parts,
            tag,
            False,
            dirs[1] if dirs is not None else None,
            head_meta[0] if head_meta is not None else None,
            tag_meta[0] if tag_meta is not None else None,
        )
    finally:
        if pack_store is not None:
            pack_store.close()


def _latest_tag_state() -> tuple[tuple[int, int, int], str, bool]:
    parts, tag, head_equals_tag, _, _, _ = _resolve_release_tag_state(ROOT)
    return parts, tag, head_equals_tag


def latest_tag() -> tuple[str, str]:
    parts, tag, _ = _latest_tag_state()
    return f"{parts[0]}.{parts[1]}.{parts[2]}", tag


def plan(apply: bool) -> dict:
    payloads: dict[str, dict] = {}
    entries = group_versions(ROOT, GROUP, payloads)
    plugin_data = payloads.get(".claude-plugin/plugin.json")
    if not isinstance(plugin_data, dict) or "version" not in plugin_data:
        raise KeyError("version")
    current = plugin_data["version"]
    if not isinstance(current, str) or not VERSION.fullmatch(current):
        raise ValueError("plugin version must be major.minor.patch")
    for path, version in entries:
        if version != current:
            raise ValueError(f"{path} version {version!r} differs from the plugin version {current}")

    pack_store_box: list[_FastPackStore | None] = [None]
    try:
        previous_parts, tag, head_equals_tag, common_dir, head_tree, tag_tree = (
            _resolve_release_tag_state(ROOT, pack_store_box)
        )
        a, b, c = current.split(".")
        current_parts = (int(a), int(b), int(c))
        if current_parts < previous_parts:
            previous = f"{previous_parts[0]}.{previous_parts[1]}.{previous_parts[2]}"
            raise ValueError(f"source {current} is behind published {previous}")
        if current_parts > previous_parts:
            target, bump = current, False
        elif head_equals_tag:
            return {"action": "skip", "version": current, "baseline": tag}
        else:
            changed: bool | None = None
            if (
                common_dir is not None
                and head_tree is not None
                and tag_tree is not None
                and _can_fast_diff_release_paths(RELEASE_PATHS)
            ):
                store = pack_store_box[0]
                if store is None:
                    store = _FastPackStore(common_dir)
                    pack_store_box[0] = store
                changed = _diff_root_trees(
                    common_dir, store, tag_tree, head_tree, RELEASE_PATHS
                )

            if changed is None:
                diff_cmd = (
                    ("diff-tree", "--quiet")
                    if (
                        _can_fast_diff_release_paths(RELEASE_PATHS)
                        and all("/" not in p for p in RELEASE_PATHS)
                    )
                    else ("diff-tree", "-r", "--quiet")
                )
                diff = git(
                    *diff_cmd,
                    f"refs/tags/{tag}",
                    "HEAD",
                    "--",
                    *RELEASE_PATHS,
                    check=False,
                )
                if diff.returncode not in (0, 1):
                    raise RuntimeError(diff.stderr)
                changed = diff.returncode == 1

            if not changed:
                return {"action": "skip", "version": current, "baseline": tag}
            target, bump = (
                f"{current_parts[0]}.{current_parts[1]}.{current_parts[2] + 1}",
                True,
            )
    finally:
        if pack_store_box[0] is not None:
            pack_store_box[0].close()

    if apply and bump:
        set_group_version(ROOT, GROUP, target, payloads)
    return {"action": "publish", "version": target, "bump": bump, "commit": bump, "baseline": tag}


if __name__ == "__main__":
    try:
        argv = sys.argv[1:]
        if argv == []:
            apply_flag = False
        elif argv == ["--apply"]:
            apply_flag = True
        else:
            import argparse

            parser = argparse.ArgumentParser(description=__doc__)
            parser.add_argument("--apply", action="store_true")
            apply_flag = parser.parse_args(argv).apply
        print(json.dumps(plan(apply_flag), sort_keys=True))
    except Exception as error:
        _sp_mod = globals().get("subprocess")
        _sp_err = (_sp_mod.SubprocessError,) if _sp_mod is not None else ()
        if isinstance(error, (ValueError, RuntimeError, OSError, *_sp_err)):
            print(f"daily Skills release planning failed: {error}", file=sys.stderr)
            sys.exit(1)
        raise
