"""Plan and optionally apply the next daily Skills release."""
from __future__ import annotations

from collections import deque
import json
import os
import re
import stat
import subprocess
import sys
import zlib
from pathlib import Path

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
)
_PER_WORKTREE_REF_PREFIXES = (
    "refs/bisect/",
    "refs/worktree/",
    "refs/rewritten/",
)
_IDX_V2_MAGIC = b"\xfftOc\x00\x00\x00\x02"
_PACK_V2_MAGIC = b"PACK\x00\x00\x00\x02"
_MAX_SYMREF_HOPS = 8
_MAX_TAG_PEEL_HOPS = 8
_MAX_ANCESTOR_BFS_COMMITS = 128
_LOOSE_HEADER_READ_BYTES = 1024
_MAX_LOOSE_TREE_DECOMPRESSED_BYTES = 65536
_MAX_LOOSE_TREE_COMPRESSED_BYTES = 66560


def git(*args: str, check: bool = True, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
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
                with open(os.path.join(common_dir, "packed-refs"), "rb") as fh:
                    packed = fh.read()
            except FileNotFoundError:
                packed = b""
            except OSError:
                versions.clear()
                packed = b""
            if b" refs/tags/skills-v" in packed:
                for match in _PACKED_SKILL_TAG_RE.finditer(packed):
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
    packed: bytes,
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
                packed_oid = _lookup_packed_ref_oid(packed, cur_ref)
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


def _parse_commit_body_meta(body: bytes, is_eof: bool) -> tuple[str, tuple[str, ...]] | None:
    """Extract `(tree_oid, parent_oids)` from the top of a decompressed commit body."""
    if len(body) < 46 or not body.startswith(b"tree ") or body[45] != 10:
        return None
    tree_raw = body[5:45].lower()
    if _SHA1_HEX_BYTES_RE.fullmatch(tree_raw) is None:
        return None
    pos = 46
    parents: list[str] = []
    n = len(body)
    while pos + 7 <= n and body[pos : pos + 7] == b"parent ":
        end = pos + 48
        if end > n or body[end - 1] != 10:
            return None
        parent_raw = body[pos + 7 : end - 1].lower()
        if _SHA1_HEX_BYTES_RE.fullmatch(parent_raw) is None:
            return None
        parents.append(parent_raw.decode("ascii"))
        pos = end

    if pos + 7 <= n and body[pos : pos + 7] == b"author ":
        return tree_raw.decode("ascii"), tuple(parents)
    if is_eof and pos == n:
        return tree_raw.decode("ascii"), tuple(parents)
    return None


def _read_loose_commit_meta(common_dir: str, oid: str) -> tuple[str, tuple[str, ...]] | None:
    obj_path = os.path.join(common_dir, "objects", oid[:2], oid[2:])
    try:
        with open(obj_path, "rb") as fh:
            raw = fh.read(_LOOSE_HEADER_READ_BYTES)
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
    if nul <= 7 or not data.startswith(b"commit ") or not data[7:nul].isdigit():
        return None
    return _parse_commit_body_meta(data[nul + 1 :], dobj.eof)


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
            fd = os.open(idx_path, os.O_RDONLY)
            hdr = os.pread(fd, 1032, 0)
        except OSError:
            return None
        finally:
            if fd >= 0:
                os.close(fd)
        if len(hdr) < 1032 or hdr[:8] != _IDX_V2_MAGIC:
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
        lo = 0 if first == 0 else int.from_bytes(hdr[8 + (first - 1) * 4 : 12 + (first - 1) * 4], "big")
        hi = int.from_bytes(hdr[8 + first * 4 : 12 + first * 4], "big")
        if lo >= hi:
            continue
        total = int.from_bytes(hdr[1028:1032], "big")
        if hi > total:
            return False

        fd = -1
        pack_fd = -1
        try:
            fd = os.open(idx_path, os.O_RDONLY)
            count = hi - lo
            found_idx = -1
            if count <= 256:
                span = count * 20
                table = os.pread(fd, span, 1032 + lo * 20)
                if len(table) != span:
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
                    cand = os.pread(fd, 20, 1032 + mid * 20)
                    if len(cand) != 20:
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

            off_bytes = os.pread(fd, 4, 1032 + total * 24 + found_idx * 4)
            if len(off_bytes) != 4:
                return False
            pack_off = int.from_bytes(off_bytes, "big")
            if pack_off & 0x80000000:
                large_idx = pack_off & 0x7FFFFFFF
                off64 = os.pread(fd, 8, 1032 + total * 28 + large_idx * 8)
                if len(off64) != 8:
                    return False
                pack_off = int.from_bytes(off64, "big")
            if pack_off < 12:
                return False

            pack_path = idx_path[:-4] + ".pack"
            try:
                pack_fd = os.open(pack_path, os.O_RDONLY)
            except FileNotFoundError:
                return False
            if os.pread(pack_fd, 8, 0) != _PACK_V2_MAGIC:
                return False
            cur_off = pack_off
            for _ in range(16):
                hdr = os.pread(pack_fd, 32, cur_off)
                if not hdr:
                    return False
                b = hdr[0]
                obj_type = (b >> 4) & 7
                pos = 1
                while b & 0x80:
                    if pos >= len(hdr):
                        return False
                    b = hdr[pos]
                    pos += 1
                if obj_type == 1:  # OBJ_COMMIT
                    return True
                if obj_type == 6:  # OBJ_OFS_DELTA -> follow base offset inside same pack
                    if pos >= len(hdr):
                        return False
                    c = hdr[pos]
                    pos += 1
                    base_ofs = c & 0x7F
                    while c & 0x80:
                        if pos >= len(hdr):
                            return False
                        c = hdr[pos]
                        pos += 1
                        base_ofs = ((base_ofs + 1) << 7) | (c & 0x7F)
                    if base_ofs <= 0 or cur_off - base_ofs < 12:
                        return False
                    cur_off -= base_ofs
                    continue
                if obj_type == 7:  # OBJ_REF_DELTA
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


def _peel_oid_to_commit(
    common_dir: str,
    oid: str,
    *,
    commit_type_guaranteed: bool,
    idx_cache: list[list[tuple[str, bytes]] | None],
    known_commit: tuple[str, tuple[str, tuple[str, ...]] | None, bool] | None = None,
) -> tuple[str, tuple[str, tuple[str, ...]] | None, bool] | None:
    """Peel `oid` to `(commit_oid, loose_commit_meta, is_loose)` in `0` subprocesses."""
    cur_oid = oid
    cur_guaranteed = commit_type_guaranteed

    for _ in range(_MAX_TAG_PEEL_HOPS + 1):
        if known_commit is not None and cur_oid == known_commit[0]:
            return known_commit
        if _SHA1_HEX_RE.fullmatch(cur_oid) is None:
            return None
        obj_path = os.path.join(common_dir, "objects", cur_oid[:2], cur_oid[2:])
        try:
            with open(obj_path, "rb") as fh:
                raw = fh.read(_LOOSE_HEADER_READ_BYTES)
        except FileNotFoundError:
            if _verify_packed_commit_oid(
                common_dir,
                cur_oid,
                commit_type_guaranteed=cur_guaranteed,
                idx_cache=idx_cache,
            ):
                return cur_oid, None, False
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
            return cur_oid, _parse_commit_body_meta(body, dobj.eof), True

        if hdr.startswith(b"tag ") and hdr[4:].isdigit():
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
            cur_oid = target_raw.decode("ascii")
            if target_type == b"commit":
                cur_guaranteed = True
                continue
            if target_type == b"tag":
                cur_guaranteed = False
                continue
            return None

        return None

    return None


def _is_ancestor_loose_bfs(
    common_dir: str,
    tag_commit: str,
    head_commit: str,
    head_parents: tuple[str, ...],
) -> bool | None:
    """Bounded BFS (`<= 128` loose commits) proving ancestry (`True`) or non-ancestry (`False`)."""
    if tag_commit in head_parents:
        return True

    visited: set[str] = {head_commit}
    queue: deque[str] = deque()
    for parent in head_parents:
        if parent not in visited:
            visited.add(parent)
            queue.append(parent)

    inspected = 1
    complete_graph = True
    while queue:
        if inspected >= _MAX_ANCESTOR_BFS_COMMITS:
            complete_graph = False
            break
        curr = queue.popleft()
        meta = _read_loose_commit_meta(common_dir, curr)
        if meta is None:
            complete_graph = False
            continue
        inspected += 1
        _, parents = meta
        for parent in parents:
            if parent == tag_commit:
                return True
            if parent not in visited:
                visited.add(parent)
                queue.append(parent)

    if complete_graph and not queue:
        return False
    return None


def _can_fast_diff_release_paths(paths: tuple[str, ...]) -> bool:
    return all(
        p not in ("", ".", "..")
        and not p.startswith(":")
        and not any(ch in p for ch in "/?*[]")
        for p in paths
    )


def _read_loose_root_tree_subset(
    common_dir: str,
    tree_oid: str,
    wanted: frozenset[bytes],
) -> dict[bytes, tuple[bytes, bytes]] | None:
    """Parse a loose root Git tree (`<= 64 KiB`) into `{name: (norm_mode, 20B_oid)}`."""
    obj_path = os.path.join(common_dir, "objects", tree_oid[:2], tree_oid[2:])
    try:
        with open(obj_path, "rb") as fh:
            raw = fh.read(_MAX_LOOSE_TREE_COMPRESSED_BYTES + 1)
    except OSError:
        return None
    if not raw or len(raw) > _MAX_LOOSE_TREE_COMPRESSED_BYTES:
        return None

    try:
        dobj = zlib.decompressobj()
        data = dobj.decompress(raw, _MAX_LOOSE_TREE_DECOMPRESSED_BYTES + 64)
    except zlib.error:
        return None
    if dobj.unconsumed_tail or not dobj.eof:
        return None

    nul = data.find(b"\x00")
    if nul <= 5 or not data.startswith(b"tree ") or not data[5:nul].isdigit():
        return None
    expected_len = int(data[5:nul])
    body = data[nul + 1 :]
    if expected_len > _MAX_LOOSE_TREE_DECOMPRESSED_BYTES or len(body) != expected_len:
        return None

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


def _diff_loose_root_trees(
    common_dir: str,
    tag_tree: str,
    head_tree: str,
    release_paths: tuple[str, ...],
) -> bool | None:
    """Return `False` if unchanged, `True` if changed, or `None` to fall back to `git`."""
    if tag_tree == head_tree:
        return False
    wanted = frozenset(p.encode("utf-8") for p in release_paths)
    tag_entries = _read_loose_root_tree_subset(common_dir, tag_tree, wanted)
    if tag_entries is None:
        return None
    head_entries = _read_loose_root_tree_subset(common_dir, head_tree, wanted)
    if head_entries is None:
        return None
    return tag_entries != head_entries


def _resolve_release_tag_state(
    root: Path,
) -> tuple[tuple[int, int, int], str, bool, str | None, str | None, str | None]:
    dirs = _resolve_git_dirs(root)
    best_parts: tuple[int, int, int] | None = None
    best_tag = ""
    best_is_packed = False
    best_packed_oid = ""
    best_packed_next_pos = -1
    packed = b""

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
                        if version_fullmatch(value) and _is_entry_file(entry):
                            seen_bytes.add(name.encode("ascii"))
                            a, b, c = value.split(".")
                            parts = (int(a), int(b), int(c))
                            if best_parts is None or parts > best_parts:
                                best_parts = parts
                                best_tag = name
                                best_is_packed = False
        except FileNotFoundError:
            pass
        except OSError:
            best_parts = None
            dirs = None

        if dirs is not None:
            try:
                with open(os.path.join(common_dir, "packed-refs"), "rb") as fh:
                    packed = fh.read()
            except FileNotFoundError:
                packed = b""
            except OSError:
                best_parts = None
                dirs = None
            else:
                if b" refs/tags/skills-v" in packed:
                    best_tag_b = b""
                    best_oid_b = b""
                    for match in _PACKED_SKILL_TAG_RE.finditer(packed):
                        tag_b = match.group(1)
                        if seen_bytes and tag_b in seen_bytes:
                            continue
                        parts = (
                            int(match.group(2)),
                            int(match.group(3)),
                            int(match.group(4)),
                        )
                        if best_parts is None or parts > best_parts:
                            oid_b = _packed_line_oid_before(packed, match.start())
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
    head_commit: str | None = None
    tag_commit: str | None = None
    head_meta: tuple[str, tuple[str, ...]] | None = None
    tag_meta: tuple[str, tuple[str, ...]] | None = None
    head_is_loose = False

    if dirs is not None:
        git_dir, common_dir = dirs
        idx_cache: list[list[tuple[str, bytes]] | None] = [None]
        head_peeled = None
        head_resolved = _resolve_ref_to_oid(
            git_dir,
            common_dir,
            packed,
            os.path.join(git_dir, "HEAD"),
        )
        if head_resolved is not None:
            head_oid, head_via_heads = head_resolved
            head_peeled = _peel_oid_to_commit(
                common_dir,
                head_oid,
                commit_type_guaranteed=head_via_heads,
                idx_cache=idx_cache,
            )
            if head_peeled is not None:
                head_commit, head_meta, head_is_loose = head_peeled

        if head_peeled is not None:
            tag_peeled = None
            if best_is_packed:
                peel_ok, packed_peeled_oid = _extract_packed_peeled_at(
                    packed, best_packed_next_pos
                )
                if peel_ok:
                    if packed_peeled_oid is not None:
                        tag_peeled = _peel_oid_to_commit(
                            common_dir,
                            packed_peeled_oid,
                            commit_type_guaranteed=False,
                            idx_cache=idx_cache,
                            known_commit=head_peeled,
                        )
                    elif len(best_packed_oid) == 40:
                        tag_peeled = _peel_oid_to_commit(
                            common_dir,
                            best_packed_oid,
                            commit_type_guaranteed=False,
                            idx_cache=idx_cache,
                            known_commit=head_peeled,
                        )
            else:
                tag_resolved = _resolve_ref_to_oid(
                    git_dir,
                    common_dir,
                    packed,
                    os.path.join(common_dir, "refs", "tags", tag),
                )
                if tag_resolved is not None:
                    tag_peeled = _peel_oid_to_commit(
                        common_dir,
                        tag_resolved[0],
                        commit_type_guaranteed=False,
                        idx_cache=idx_cache,
                        known_commit=head_peeled,
                    )
            if tag_peeled is not None:
                tag_commit, tag_meta, _ = tag_peeled

    if head_commit is None or tag_commit is None:
        rev = git("rev-parse", "HEAD^{commit}", f"refs/tags/{tag}^{{commit}}", check=False)
        commits = rev.stdout.splitlines() if rev.returncode == 0 else []
        if len(commits) != 2:
            raise RuntimeError(rev.stderr.strip() or f"unable to resolve HEAD and {tag}")
        head_commit, tag_commit = commits[0], commits[1]
        head_meta = None
        tag_meta = None
        head_is_loose = False

    if head_commit == tag_commit:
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
        and head_is_loose
        and head_meta is not None
        and not os.path.exists(os.path.join(dirs[1], "shallow"))
        and not os.path.exists(os.path.join(dirs[1], "info", "grafts"))
    ):
        anc_result = _is_ancestor_loose_bfs(
            dirs[1], tag_commit, head_commit, head_meta[1]
        )

    if anc_result is False:
        raise ValueError(f"latest release tag {tag} is not an ancestor of HEAD")
    if anc_result is None:
        anc = git("merge-base", "--is-ancestor", f"refs/tags/{tag}", "HEAD", check=False)
        if anc.returncode == 1:
            raise ValueError(f"latest release tag {tag} is not an ancestor of HEAD")
        if anc.returncode != 0:
            raise RuntimeError(anc.stderr.strip() or f"git merge-base failed for {tag}")

    return (
        best_parts,
        tag,
        False,
        dirs[1] if dirs is not None else None,
        head_meta[0] if head_meta is not None else None,
        tag_meta[0] if tag_meta is not None else None,
    )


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

    previous_parts, tag, head_equals_tag, common_dir, head_tree, tag_tree = (
        _resolve_release_tag_state(ROOT)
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
            changed = _diff_loose_root_trees(
                common_dir, tag_tree, head_tree, RELEASE_PATHS
            )

        if changed is None:
            diff_cmd = (
                ("diff-tree", "--quiet")
                if _can_fast_diff_release_paths(RELEASE_PATHS)
                else ("diff-tree", "-r", "--quiet")
            )
            diff = git(*diff_cmd, f"refs/tags/{tag}", "HEAD", "--", *RELEASE_PATHS, check=False)
            if diff.returncode not in (0, 1):
                raise RuntimeError(diff.stderr)
            changed = diff.returncode == 1

        if not changed:
            return {"action": "skip", "version": current, "baseline": tag}
        target, bump = f"{current_parts[0]}.{current_parts[1]}.{current_parts[2] + 1}", True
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
    except (ValueError, RuntimeError, subprocess.SubprocessError, OSError) as error:
        print(f"daily Skills release planning failed: {error}", file=sys.stderr)
        sys.exit(1)
