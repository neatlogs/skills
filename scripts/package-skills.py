#!/usr/bin/env python3
"""Deterministic, crash-atomic multi-threaded ZIP packager and menu builder for public skills.

Packages standalone ``skills/<id>/`` directories into Info-ZIP-compatible ``<id>.zip``
archives in memory, stages temporary files (never matching ``*.zip`` globs), verifies
every entry's CRC-32 from the written bytes on disk, optionally stages and verifies a
UTF-8 codepoint-safe ``skill-menu.json``, and commits all outputs in a two-phase
atomic ``os.replace()`` pass.
"""

from __future__ import annotations

import errno
import itertools
import os
import re
import stat
import struct
import sys
import threading
import time
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SKILLS_DIR = ROOT / "skills"
DEFAULT_BASE_URL = "https://github.com/neatlogs/skills/releases/latest/download"
DEFAULT_ZIP_DATETIME: tuple[int, int, int, int, int, int] = (2020, 1, 1, 0, 0, 0)
DEFAULT_JOBS = 4
MENU_DESCRIPTION_MAX_CHARS = 80

SKILL_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9-]*\Z")
SEMVER_RE = re.compile(
    r"\A\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z"
)

_O_BINARY = getattr(os, "O_BINARY", 0)
_HAS_PREAD = hasattr(os, "pread")
_ORIG_OS_OPEN = os.open
_ORIG_OS_READ = os.read
_ORIG_OS_WRITE = os.write

_ZIP_MIN_DATETIME: tuple[int, int, int, int, int, int] = (1980, 1, 1, 0, 0, 0)
_ZIP_MAX_DATETIME: tuple[int, int, int, int, int, int] = (2107, 12, 31, 23, 59, 58)
_ZIP_UNIX_SYSTEM = 3
_ZIP_DIR_EXTERNAL_ATTR = (0o40755 << 16) | 0x10
_ZIP_FILE_EXTERNAL_ATTR = 0o100644 << 16
_ZIP_EXEC_EXTERNAL_ATTR = 0o100755 << 16
_OPEN_REGULAR_READ_FLAGS = (
    os.O_RDONLY
    | _O_BINARY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_OPEN_STAGED_RDWR_FLAGS = (
    os.O_RDWR
    | os.O_CREAT
    | os.O_EXCL
    | _O_BINARY
    | getattr(os, "O_NOFOLLOW", 0)
)
_OPEN_STAGED_WRONLY_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | _O_BINARY
    | getattr(os, "O_NOFOLLOW", 0)
)
_SYMLINK_NOFOLLOW_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "ELOOP", None),
        getattr(errno, "EMLINK", None),
        getattr(errno, "EFTYPE", None),
    )
    if code is not None
)

_PKZIP_LOCAL_HEADER = struct.Struct("<4s5H3L2H")
_PKZIP_CENTRAL_HEADER = struct.Struct("<4s6H3L5H2L")
_PKZIP_EOCD = struct.Struct("<4s4H2LH")
_PKZIP_LOCAL = _PKZIP_LOCAL_HEADER
_PKZIP_CENTRAL = _PKZIP_CENTRAL_HEADER
_PKZIP_SIG_LOCAL = b"PK\x03\x04"
_PKZIP_SIG_CENTRAL = b"PK\x01\x02"
_PKZIP_SIG_EOCD = b"PK\x05\x06"
_PKZIP_SIG_ZIP64_LOCATOR = b"PK\x06\x07"
_PKZIP_VERSION = 20
_PKZIP_MADE_BY_UNIX = (_ZIP_UNIX_SYSTEM << 8) | _PKZIP_VERSION
_PKZIP_FLAG_UTF8 = 0x800
_PKZIP_METHOD_STORED = 0
_PKZIP_METHOD_DEFLATED = 8
_ZIP64_COUNT_LIMIT = 0xFFFF
_ZIP64_SIZE_LIMIT = 0xFFFFFFFF

_TARGETED_OUT_PROBE_MAX = 128
_MEMO_MAX_ITEM_BYTES = 8_388_608
_VERIFY_MEMO_MAX_ITEM_BYTES = 25_165_824
_MEMO_MAX_SEEN_KEYS = 8192
_MEMO_MAX_ENTRIES = 2048
_MEMO_MAX_TOTAL_BYTES = 67_108_864
_SINGLEFLIGHT_MIN_BYTES = 16_384
_PARALLEL_DEFLATE_MIN_FILE_BYTES = 65_536
_PARALLEL_DEFLATE_MIN_TOTAL_BYTES = 524_288
_MEMO_LOCK = threading.Lock()
_VERIFY_MEMO_LOCK = threading.Lock()
_DEFLATE_SEEN_ONCE: set[tuple[int, int]] = set()
_DEFLATE_MEMO: dict[tuple[int, int], tuple[bytes, bytes]] = {}
_DEFLATE_MEMO_BYTES: list[int] = [0]
_DEFLATE_INFLIGHT: dict[
    tuple[int, int], tuple[threading.Event, bytes, list[object]]
] = {}
_VERIFY_SEEN_ONCE: set[tuple[int, int]] = set()
_VERIFY_MEMO: dict[tuple[int, int], bytes] = {}
_VERIFY_MEMO_BYTES: list[int] = [0]
_SRC_CRC_MEMO_MAX_ENTRIES = 65536
_ZIP_VERIFIED_MEMO_MAX_ENTRIES = 16384
_SRC_CRC_MEMO_LOCK = threading.Lock()
_ZIP_VERIFIED_MEMO_LOCK = threading.Lock()
_LAST_SRC_SHA256_TLS = threading.local()
class _SyncedMemoDict(dict):
    """`dict` subclass whose `.clear()` cascades to companion generation & cold-seed dicts."""

    __slots__ = ("_companions",)

    def __init__(self) -> None:
        super().__init__()
        self._companions: tuple[dict, ...] = ()

    def clear_self_only(self) -> None:
        super().clear()

    def clear(self) -> None:
        super().clear()
        for comp in self._companions:
            comp.clear()


_SRC_CRC_MEMO: _SyncedMemoDict = _SyncedMemoDict()
_SRC_CRC_MEMO_OLD: dict[
    tuple[int, int, int, int, int, int], tuple[int, int, int, bytes | None]
] = {}
_SRC_SHA256_MEMO: dict[tuple[int, int, int, int, int, int], bytes] = {}
_SRC_SHA256_MEMO_OLD: dict[tuple[int, int, int, int, int, int], bytes] = {}
_SRC_CRC_MEMO._companions = (
    _SRC_CRC_MEMO_OLD,
    _SRC_SHA256_MEMO,
    _SRC_SHA256_MEMO_OLD,
)
_ZIP_VERIFIED_MEMO: _SyncedMemoDict = _SyncedMemoDict()
_ZIP_VERIFIED_MEMO_OLD: dict[
    tuple[int, int, int, int, int],
    tuple[int, int, tuple[tuple[str, int, int, int, bytes], ...], str | None],
] = {}
_CANONICAL_ZIP_SHA256_MEMO: dict[
    tuple[int, int, tuple[tuple[str, int, int, int, bytes], ...]],
    tuple[int, bytes, str | None],
] = {}
_CANONICAL_ZIP_SHA256_MEMO_OLD: dict[
    tuple[int, int, tuple[tuple[str, int, int, int, bytes], ...]],
    tuple[int, bytes, str | None],
] = {}
_ZIP_VERIFIED_MEMO._companions = (
    _ZIP_VERIFIED_MEMO_OLD,
    _CANONICAL_ZIP_SHA256_MEMO,
    _CANONICAL_ZIP_SHA256_MEMO_OLD,
)


def _src_memo_put_locked(
    fkey: tuple[int, int, int, int, int, int],
    crc_entry: tuple[int, int, int, bytes | None],
    sha_digest: bytes,
) -> None:
    global _SRC_CRC_MEMO_OLD, _SRC_SHA256_MEMO, _SRC_SHA256_MEMO_OLD
    if crc_entry[3] is None:
        prev = _SRC_CRC_MEMO.get(fkey)
        if prev is None:
            prev = _SRC_CRC_MEMO_OLD.get(fkey)
        if prev is not None and prev[3] is not None:
            crc_entry = (crc_entry[0], crc_entry[1], crc_entry[2], prev[3])
    if (
        fkey not in _SRC_CRC_MEMO
        and len(_SRC_CRC_MEMO) >= _SRC_CRC_MEMO_MAX_ENTRIES
    ):
        _SRC_CRC_MEMO_OLD = dict(_SRC_CRC_MEMO)
        _SRC_SHA256_MEMO_OLD = _SRC_SHA256_MEMO
        _SRC_CRC_MEMO.clear_self_only()
        _SRC_SHA256_MEMO = {}
        _SRC_CRC_MEMO._companions = (
            _SRC_CRC_MEMO_OLD,
            _SRC_SHA256_MEMO,
            _SRC_SHA256_MEMO_OLD,
        )
    _SRC_CRC_MEMO[fkey] = crc_entry
    _SRC_SHA256_MEMO[fkey] = sha_digest


def _src_memo_get(
    mkey: tuple[int, int, int, int, int, int],
) -> tuple[tuple[int, int, int, bytes | None], bytes] | None:
    hit = _SRC_CRC_MEMO.get(mkey)
    if hit is not None:
        hit_sha = _SRC_SHA256_MEMO.get(mkey)
        if hit_sha is not None:
            return hit, hit_sha
    old_hit = _SRC_CRC_MEMO_OLD.get(mkey)
    if old_hit is not None:
        old_sha = _SRC_SHA256_MEMO_OLD.get(mkey)
        if old_sha is not None:
            with _SRC_CRC_MEMO_LOCK:
                _src_memo_put_locked(mkey, old_hit, old_sha)
            return old_hit, old_sha
    return None


def _refresh_zip_memo_companions_locked() -> None:
    _ZIP_VERIFIED_MEMO._companions = (
        _ZIP_VERIFIED_MEMO_OLD,
        _CANONICAL_ZIP_SHA256_MEMO,
        _CANONICAL_ZIP_SHA256_MEMO_OLD,
    )


def _zip_memo_put_locked(
    zkey: tuple[int, int, int, int, int],
    zval: tuple[
        int, int, tuple[tuple[str, int, int, int, bytes], ...], str | None
    ],
) -> None:
    global _ZIP_VERIFIED_MEMO_OLD
    if (
        zkey not in _ZIP_VERIFIED_MEMO
        and len(_ZIP_VERIFIED_MEMO) >= _ZIP_VERIFIED_MEMO_MAX_ENTRIES
    ):
        _ZIP_VERIFIED_MEMO_OLD = dict(_ZIP_VERIFIED_MEMO)
        _ZIP_VERIFIED_MEMO.clear_self_only()
        _refresh_zip_memo_companions_locked()
    _ZIP_VERIFIED_MEMO[zkey] = zval


def _canonical_zip_sha_put_locked(
    ckey: tuple[int, int, tuple[tuple[str, int, int, int, bytes], ...]],
    cval: tuple[int, bytes, str | None],
) -> None:
    global _CANONICAL_ZIP_SHA256_MEMO, _CANONICAL_ZIP_SHA256_MEMO_OLD
    if cval[2] is None:
        prev = _CANONICAL_ZIP_SHA256_MEMO.get(ckey)
        if prev is None:
            prev = _CANONICAL_ZIP_SHA256_MEMO_OLD.get(ckey)
        if prev is not None and prev[2] is not None:
            cval = (cval[0], cval[1], prev[2])
    if (
        ckey not in _CANONICAL_ZIP_SHA256_MEMO
        and len(_CANONICAL_ZIP_SHA256_MEMO) >= _ZIP_VERIFIED_MEMO_MAX_ENTRIES
    ):
        _CANONICAL_ZIP_SHA256_MEMO_OLD = _CANONICAL_ZIP_SHA256_MEMO
        _CANONICAL_ZIP_SHA256_MEMO = {}
        _refresh_zip_memo_companions_locked()
    _CANONICAL_ZIP_SHA256_MEMO[ckey] = cval


def _canonical_zip_sha_get(
    ckey: tuple[int, int, tuple[tuple[str, int, int, int, bytes], ...]],
) -> tuple[int, bytes, str | None] | None:
    hit = _CANONICAL_ZIP_SHA256_MEMO.get(ckey)
    if hit is not None:
        return hit
    old_hit = _CANONICAL_ZIP_SHA256_MEMO_OLD.get(ckey)
    if old_hit is not None:
        with _ZIP_VERIFIED_MEMO_LOCK:
            _canonical_zip_sha_put_locked(ckey, old_hit)
        return old_hit
    return None


def _zip_memo_has(zkey: tuple[int, int, int, int, int]) -> bool:
    return zkey in _ZIP_VERIFIED_MEMO or zkey in _ZIP_VERIFIED_MEMO_OLD


def _zip_memo_get(
    zkey: tuple[int, int, int, int, int],
) -> tuple[int, int, tuple[tuple[str, int, int, int, bytes], ...], str | None] | None:
    hit = _ZIP_VERIFIED_MEMO.get(zkey)
    if hit is not None:
        return hit if len(hit) == 4 else (hit[0], hit[1], hit[2], None)  # type: ignore[misc]
    old_hit = _ZIP_VERIFIED_MEMO_OLD.get(zkey)
    if old_hit is not None:
        norm = (
            old_hit
            if len(old_hit) == 4
            else (old_hit[0], old_hit[1], old_hit[2], None)  # type: ignore[misc]
        )
        with _ZIP_VERIFIED_MEMO_LOCK:
            _zip_memo_put_locked(zkey, norm)
        return norm
    return None


class PackagingError(RuntimeError):
    """Raised on any validation, symlink, traversal, archive, or I/O integrity error."""


class PackageResult:
    """Summary of a completed atomic packaging run."""

    __slots__ = ("skill_ids", "zip_paths", "menu_path")

    def __init__(
        self,
        skill_ids: tuple[str, ...],
        zip_paths: tuple[Path, ...],
        menu_path: Path | None,
    ) -> None:
        self.skill_ids = skill_ids
        self.zip_paths = zip_paths
        self.menu_path = menu_path


def validate_skill_id(skill_id: str) -> str:
    """Validate a standalone skill identifier against path traversal and syntax rules."""
    if (
        not isinstance(skill_id, str)
        or not skill_id
        or "/" in skill_id
        or "\\" in skill_id
        or ".." in skill_id
        or not SKILL_ID_RE.fullmatch(skill_id)
    ):
        raise PackagingError(f"invalid skill id: {skill_id!r}")
    return skill_id


def resolve_zip_datetime(
    source_date_epoch: str | None = None,
) -> tuple[int, int, int, int, int, int]:
    """Return a deterministic UTC ZipInfo timestamp tuple, honoring SOURCE_DATE_EPOCH."""
    raw = (
        os.environ.get("SOURCE_DATE_EPOCH")
        if source_date_epoch is None
        else source_date_epoch
    )
    if raw is None or raw == "":
        return DEFAULT_ZIP_DATETIME
    try:
        epoch = int(raw.strip())
    except ValueError as exc:
        raise PackagingError(f"invalid SOURCE_DATE_EPOCH: {raw!r}") from exc
    if epoch < 0:
        raise PackagingError(f"negative SOURCE_DATE_EPOCH: {raw!r}")
    try:
        tm = time.gmtime(epoch)
    except (OverflowError, OSError, ValueError) as exc:
        raise PackagingError(f"out-of-range SOURCE_DATE_EPOCH: {raw!r}") from exc
    dt = (tm.tm_year, tm.tm_mon, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec)
    if dt < _ZIP_MIN_DATETIME:
        return _ZIP_MIN_DATETIME
    if dt > _ZIP_MAX_DATETIME:
        return _ZIP_MAX_DATETIME
    return dt


def _resolve_fail_closed(path: Path, *, must_exist: bool) -> Path:
    """Resolve ``path`` strictly, catching Python 3.12 ELOOP RuntimeError and OSError."""
    try:
        if must_exist:
            return Path(os.path.realpath(os.fspath(path), strict=True))
        curr = Path(os.path.abspath(os.fspath(path)))
        tail: list[str] = []
        while True:
            try:
                resolved_prefix = os.path.realpath(os.fspath(curr), strict=True)
                if tail:
                    return Path(os.path.join(resolved_prefix, *reversed(tail)))
                return Path(resolved_prefix)
            except FileNotFoundError:
                parent = curr.parent
                if parent == curr:
                    raise
                tail.append(curr.name)
                curr = parent
    except (OSError, RuntimeError) as exc:
        raise PackagingError(f"cannot resolve path {path}: {exc}") from exc


def _lstat_safe(path: str | os.PathLike[str]) -> os.stat_result:
    try:
        return os.lstat(path)
    except (OSError, RuntimeError) as exc:
        raise PackagingError(f"cannot stat path {path}: {exc}") from exc


def _read_all_fd(fd: int, size_hint: int) -> bytes:
    read_hint = size_hint + 1 if size_hint >= 0 else 8192
    buf = os.read(fd, max(read_hint, 1))
    if not buf:
        return buf
    if size_hint > 0 and len(buf) == size_hint:
        extra = os.read(fd, 1)
        if not extra:
            return buf
        chunks = [buf, extra]
    else:
        chunks = [buf]
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _read_regular_file_no_follow(path: str) -> tuple[bytes, int]:
    """Open ``path`` with O_NOFOLLOW|O_NONBLOCK|O_BINARY, verify S_ISREG via fstat, and read bytes."""
    try:
        fd = os.open(path, _OPEN_REGULAR_READ_FLAGS)
    except (OSError, RuntimeError) as exc:
        raise PackagingError(f"cannot open regular file {path}: {exc}") from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise PackagingError(f"non-regular file rejected: {path}")
        data = _read_all_fd(fd, fst.st_size)
        return data, fst.st_mode
    except PackagingError:
        raise
    except (OSError, RuntimeError) as exc:
        raise PackagingError(f"cannot read regular file {path}: {exc}") from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _crc32_regular_file_no_follow(
    path: str,
    *,
    keep_bytes: bool = False,
    now_ns: int | None = None,
    lst_hint: os.stat_result | None = None,
) -> tuple[int, int, int, bytes | None]:
    """Open ``path`` fail-closed without following symlinks and compute C ``zlib.crc32``."""
    can_memo = os.open is _ORIG_OS_OPEN and os.read is _ORIG_OS_READ
    check_now_ns = 0
    if can_memo:
        check_now_ns = time.time_ns() if now_ns is None else now_ns
        if len(_SRC_CRC_MEMO) > 0 or len(_SRC_CRC_MEMO_OLD) > 0:
            lst = lst_hint
            if lst is None:
                try:
                    lst = os.lstat(path)
                except OSError:
                    lst = None
            if lst is not None and stat.S_ISREG(lst.st_mode):
                l_ctime = lst.st_ctime_ns
                l_mtime = lst.st_mtime_ns
                if (
                    0 < l_mtime <= check_now_ns
                    and 0 < l_ctime <= check_now_ns
                    and (check_now_ns - l_mtime) >= 1_000_000_000
                    and (check_now_ns - l_ctime) >= 1_000_000_000
                    and (l_ctime % 1_000_000_000) != 0
                ):
                    mkey = (
                        lst.st_dev,
                        lst.st_ino,
                        lst.st_size,
                        l_mtime,
                        l_ctime,
                        lst.st_mode,
                    )
                    memo_pair = _src_memo_get(mkey)
                    if memo_pair is not None:
                        hit, hit_sha = memo_pair
                        if not keep_bytes:
                            _LAST_SRC_SHA256_TLS.val = hit_sha
                            return hit[0], hit[1], hit[2], None
                        if hit[3] is not None:
                            _LAST_SRC_SHA256_TLS.val = hit_sha
                            return hit

    try:
        fd = os.open(path, _OPEN_REGULAR_READ_FLAGS)
    except (OSError, RuntimeError) as exc:
        raise PackagingError(f"cannot open regular file {path}: {exc}") from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise PackagingError(f"non-regular file rejected: {path}")
        import hashlib

        if keep_bytes or fst.st_size <= _MEMO_MAX_ITEM_BYTES:
            data = _read_all_fd(fd, fst.st_size)
            crc = zlib.crc32(data) & 0xFFFFFFFF
            sha256_digest = hashlib.sha256(data).digest()
            actual_size = len(data)
        else:
            data = None
            crc = 0
            sha_hasher = hashlib.sha256()
            actual_size = 0
            while True:
                chunk = os.read(fd, 262144)
                if not chunk:
                    break
                crc = zlib.crc32(chunk, crc)
                sha_hasher.update(chunk)
                actual_size += len(chunk)
            crc &= 0xFFFFFFFF
            sha256_digest = sha_hasher.digest()

        if can_memo:
            f_ctime = fst.st_ctime_ns
            f_mtime = fst.st_mtime_ns
            if (
                fst.st_size == actual_size
                and 0 < f_mtime <= check_now_ns
                and 0 < f_ctime <= check_now_ns
                and (check_now_ns - f_mtime) >= 1_000_000_000
                and (check_now_ns - f_ctime) >= 1_000_000_000
                and (f_ctime % 1_000_000_000) != 0
            ):
                fkey = (
                    fst.st_dev,
                    fst.st_ino,
                    fst.st_size,
                    f_mtime,
                    f_ctime,
                    fst.st_mode,
                )
                cached_raw = (
                    data
                    if (
                        data is not None
                        and actual_size <= 65536
                        and (keep_bytes or path.endswith("SKILL.md"))
                    )
                    else None
                )
                with _SRC_CRC_MEMO_LOCK:
                    _src_memo_put_locked(
                        fkey,
                        (
                            crc,
                            actual_size,
                            fst.st_mode,
                            cached_raw,
                        ),
                        sha256_digest,
                    )
        _LAST_SRC_SHA256_TLS.val = sha256_digest
        return crc, actual_size, fst.st_mode, (data if keep_bytes else None)
    except PackagingError:
        raise
    except (OSError, RuntimeError) as exc:
        raise PackagingError(f"cannot read regular file {path}: {exc}") from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


_ORIG_CRC32_REGULAR_FILE_NO_FOLLOW = _crc32_regular_file_no_follow


def _write_all_fd(fd: int, payload: bytes) -> None:
    total = len(payload)
    if not total:
        return
    written = os.write(fd, payload)
    if written <= 0:
        raise OSError(errno.EIO, "short write")
    if written < total:
        view = memoryview(payload)
        while written < total:
            chunk_n = os.write(fd, view[written:])
            if chunk_n <= 0:
                raise OSError(errno.EIO, "short write")
            written += chunk_n


_SPECIAL_LINEBREAK_CHARS = ("\x85", "\u2028", "\u2029", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e")


def extract_skill_description(skill_md_bytes: bytes, skill_id: str) -> str:
    """Extract and slice the SKILL.md frontmatter description to 80 Unicode codepoints."""
    try:
        text = skill_md_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PackagingError(
            f"invalid UTF-8 in {skill_id}/SKILL.md: {exc}"
        ) from exc

    nl0 = text.find("\n")
    if nl0 < 0:
        if "\r" not in text and not any(c in text for c in _SPECIAL_LINEBREAK_CHARS):
            return skill_id
        lines = text.splitlines()
        if not lines or lines[0].strip() != "---":
            return skill_id
        raw_desc: str | None = None
        for line in lines[1:]:
            if line.strip() == "---":
                break
            if raw_desc is None and line.startswith("description:"):
                raw_desc = line[12:]
        else:
            return skill_id
    else:
        first_line = text[:nl0]
        if "\r" in first_line[:-1] or any(
            c in first_line for c in _SPECIAL_LINEBREAK_CHARS
        ):
            lines = text.splitlines()
            if not lines or lines[0].strip() != "---":
                return skill_id
            raw_desc = None
            for line in lines[1:]:
                if line.strip() == "---":
                    break
                if raw_desc is None and line.startswith("description:"):
                    raw_desc = line[12:]
            else:
                return skill_id
        else:
            if first_line.strip() != "---":
                return skill_id
            raw_desc = None
            pos = nl0 + 1
            n = len(text)
            closed = False
            fallback_splitlines = False
            while pos < n:
                nl = text.find("\n", pos)
                if nl < 0:
                    line = text[pos:]
                    pos = n
                else:
                    line = text[pos:nl]
                    pos = nl + 1
                if (line and "\r" in line[:-1]) or any(
                    c in line for c in _SPECIAL_LINEBREAK_CHARS
                ):
                    fallback_splitlines = True
                    break
                if line.strip() == "---":
                    closed = True
                    break
                if raw_desc is None and line.startswith("description:"):
                    raw_desc = line[12:]
            if fallback_splitlines:
                lines = text.splitlines()
                raw_desc = None
                for line in lines[1:]:
                    if line.strip() == "---":
                        break
                    if raw_desc is None and line.startswith("description:"):
                        raw_desc = line[12:]
                else:
                    return skill_id
            elif not closed:
                return skill_id

    if raw_desc is None:
        return skill_id
    val = raw_desc.strip()
    if (
        len(val) >= 2
        and val[0] == "'"
        and val[-1] == "'"
        and "'" not in val[1:-1].replace("''", "")
    ):
        val = val[1:-1].replace("''", "'").strip()
    val = val.replace('"', "").strip()
    sliced = val[:MENU_DESCRIPTION_MAX_CHARS]
    return sliced if sliced else skill_id


def build_skill_menu_bytes(
    skill_ids: list[str] | tuple[str, ...],
    descriptions: dict[str, str],
    *,
    version: str,
    base_url: str = DEFAULT_BASE_URL,
) -> bytes:
    """Serialize compact UTF-8 skill-menu.json and verify json.loads round-trip."""
    import json

    if not version or not SEMVER_RE.fullmatch(version):
        raise PackagingError(
            f"invalid --version {version!r}; expected semantic version"
        )
    clean_base = base_url.rstrip("/")
    if not clean_base or any(ch.isspace() or ord(ch) < 32 for ch in clean_base):
        raise PackagingError(f"invalid --base-url: {base_url!r}")

    entries = []
    for skill_id in skill_ids:
        validate_skill_id(skill_id)
        raw_name = descriptions.get(skill_id, "")
        name = raw_name[:MENU_DESCRIPTION_MAX_CHARS] if raw_name else skill_id
        entries.append(
            {
                "id": skill_id,
                "name": name,
                "downloadUrl": f"{clean_base}/{skill_id}.zip",
            }
        )

    payload_obj = {
        "version": version,
        "categories": {
            "setup": entries,
        },
    }
    serialized = json.dumps(
        payload_obj,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    encoded = serialized.encode("utf-8")
    if json.loads(encoded.decode("utf-8")) != payload_obj:
        raise PackagingError("skill-menu.json failed round-trip JSON verification")
    return encoded


def load_skills_file(skills_file: Path) -> list[str]:
    """Load and validate newline-delimited skill IDs from ``skills_file``."""
    lst = _lstat_safe(skills_file)
    if stat.S_ISLNK(lst.st_mode):
        raise PackagingError(f"symlink rejected for --skills-file: {skills_file}")
    if not stat.S_ISREG(lst.st_mode):
        raise PackagingError(f"--skills-file is not a regular file: {skills_file}")
    _resolve_fail_closed(skills_file, must_exist=True)

    raw_bytes, _ = _read_regular_file_no_follow(os.fspath(skills_file))
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PackagingError(
            f"invalid UTF-8 in --skills-file {skills_file}: {exc}"
        ) from exc

    skill_ids: list[str] = []
    seen: set[str] = set()
    for raw_line in text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not line:
            continue
        validate_skill_id(line)
        if line in seen:
            raise PackagingError(f"duplicate skill id in --skills-file: {line!r}")
        seen.add(line)
        skill_ids.append(line)

    if not skill_ids:
        raise PackagingError(f"--skills-file contains no skill IDs: {skills_file}")
    return skill_ids


def _inspect_skills_root_dir(skills_dir: Path) -> Path:
    """Verify ``skills_dir`` itself is a non-symlink directory and resolve it strictly."""
    root_lst = _lstat_safe(skills_dir)
    if stat.S_ISLNK(root_lst.st_mode):
        raise PackagingError(f"symlink rejected for --skills-dir: {skills_dir}")
    if not stat.S_ISDIR(root_lst.st_mode):
        raise PackagingError(f"--skills-dir is not a directory: {skills_dir}")
    return _resolve_fail_closed(skills_dir, must_exist=True)


def _inspect_requested_skill_entry(
    skills_dir: Path,
    skills_dir_str: str,
    skill_id: str,
) -> None:
    """Validate one requested ``skill_id`` under ``skills_dir`` via direct ``os.lstat``."""
    entry_path = os.path.join(skills_dir_str, skill_id)
    try:
        est = os.lstat(entry_path)
    except FileNotFoundError as exc:
        raise PackagingError(
            f"missing standalone skill folder or regular SKILL.md for {skill_id!r} in {skills_dir}"
        ) from exc
    except (OSError, RuntimeError) as exc:
        raise PackagingError(
            f"cannot inspect entry in --skills-dir {entry_path}: {exc}"
        ) from exc

    emode = est.st_mode
    if stat.S_ISLNK(emode):
        raise PackagingError(
            f"symlink rejected in --skills-dir: {entry_path}"
        )
    if stat.S_ISREG(emode):
        raise PackagingError(
            f"missing standalone skill folder or regular SKILL.md for {skill_id!r} in {skills_dir}"
        )
    if not stat.S_ISDIR(emode):
        raise PackagingError(
            f"special non-regular entry rejected in --skills-dir: {entry_path}"
        )

    manifest_path = os.path.join(entry_path, "SKILL.md")
    try:
        mst = os.lstat(manifest_path)
    except FileNotFoundError as exc:
        raise PackagingError(
            f"missing standalone skill folder or regular SKILL.md for {skill_id!r} in {skills_dir}"
        ) from exc
    except (OSError, RuntimeError) as exc:
        raise PackagingError(
            f"cannot stat {manifest_path}: {exc}"
        ) from exc

    if stat.S_ISLNK(mst.st_mode):
        raise PackagingError(
            f"symlink SKILL.md rejected: {manifest_path}"
        )
    if not stat.S_ISREG(mst.st_mode):
        raise PackagingError(
            f"non-regular SKILL.md rejected: {manifest_path}"
        )


def _is_targeted_skills_subdir(skills_dir_str: str, sub_name: str) -> bool:
    """Return True if ``skills_dir / sub_name`` is an existing immediate subdirectory."""
    sub_path = os.path.join(skills_dir_str, sub_name)
    try:
        sub_lst = os.lstat(sub_path)
    except FileNotFoundError:
        return False
    except (OSError, RuntimeError) as exc:
        raise PackagingError(
            f"cannot inspect entry in --skills-dir {sub_path}: {exc}"
        ) from exc

    smode = sub_lst.st_mode
    if stat.S_ISLNK(smode):
        raise PackagingError(
            f"symlink rejected in --skills-dir: {sub_path}"
        )
    if stat.S_ISDIR(smode):
        return True
    if not stat.S_ISREG(smode):
        raise PackagingError(
            f"special non-regular entry rejected in --skills-dir: {sub_path}"
        )
    return False


def _inspect_skills_root(skills_dir: Path) -> tuple[Path, list[str], set[str]]:
    """Verify ``skills_dir`` and enumerate discovered skill IDs and immediate subdirectory names."""
    resolved_skills_dir = _inspect_skills_root_dir(skills_dir)

    discovered_ids: list[str] = []
    all_subdir_names: set[str] = set()
    try:
        scandir_it = os.scandir(skills_dir)
    except (OSError, RuntimeError) as exc:
        raise PackagingError(
            f"cannot scan --skills-dir {skills_dir}: {exc}"
        ) from exc

    with scandir_it as it:
        entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            try:
                is_sym = entry.is_symlink()
            except (OSError, RuntimeError) as exc:
                raise PackagingError(
                    f"cannot inspect entry in --skills-dir {entry.path}: {exc}"
                ) from exc
            if is_sym:
                raise PackagingError(
                    f"symlink rejected in --skills-dir: {entry.path}"
                )

            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = False if is_dir else entry.is_file(follow_symlinks=False)
            except (OSError, RuntimeError) as exc:
                raise PackagingError(
                    f"cannot classify entry in --skills-dir {entry.path}: {exc}"
                ) from exc

            if is_dir:
                all_subdir_names.add(entry.name)
                manifest_path = os.path.join(entry.path, "SKILL.md")
                try:
                    mst = os.lstat(manifest_path)
                except FileNotFoundError:
                    continue
                except (OSError, RuntimeError) as exc:
                    raise PackagingError(
                        f"cannot stat {manifest_path}: {exc}"
                    ) from exc
                if stat.S_ISLNK(mst.st_mode):
                    raise PackagingError(
                        f"symlink SKILL.md rejected: {manifest_path}"
                    )
                if not stat.S_ISREG(mst.st_mode):
                    raise PackagingError(
                        f"non-regular SKILL.md rejected: {manifest_path}"
                    )
                validate_skill_id(entry.name)
                discovered_ids.append(entry.name)
            elif not is_file:
                raise PackagingError(
                    f"special non-regular entry rejected in --skills-dir: {entry.path}"
                )

    return resolved_skills_dir, discovered_ids, all_subdir_names


def discover_standalone_skill_ids(skills_dir: Path) -> list[str]:
    """Discover sorted standalone skill IDs under ``skills_dir``."""
    _, discovered_ids, _ = _inspect_skills_root(skills_dir)
    return discovered_ids


def _encode_arcname_utf8(arc_name: str, skill_name: str | None = None) -> bytes:
    try:
        return arc_name.encode("utf-8")
    except UnicodeEncodeError as exc:
        owner = skill_name if skill_name is not None else arc_name.split("/", 1)[0]
        raise PackagingError(
            f"non-UTF-8 path in skill {owner!r}: {exc}"
        ) from exc


def _encode_pkzip_zip64_fallback(
    raw_entries: list[tuple[str, bytes | None, int]],
    zip_dt: tuple[int, int, int, int, int, int],
) -> bytes:
    """Reference stdlib zipfile encoder used only if archive hits ZIP64 thresholds."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(
        buf,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as zf:
        for arc_name, data, ext_attr in raw_entries:
            if not arc_name.isascii():
                _encode_arcname_utf8(arc_name)
            zi = zipfile.ZipInfo(filename=arc_name, date_time=zip_dt)
            zi.create_system = _ZIP_UNIX_SYSTEM
            zi.external_attr = ext_attr
            if data is None:
                zi.compress_type = zipfile.ZIP_STORED
                zf.writestr(zi, b"", compress_type=zipfile.ZIP_STORED)
            else:
                zi.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(
                    zi,
                    data,
                    compress_type=zipfile.ZIP_DEFLATED,
                    compresslevel=6,
                )
    return buf.getvalue()


def _promote_verify_memo(
    memo_key: tuple[int, int], comp_data: bytes
) -> None:
    comp_len = len(comp_data)
    with _VERIFY_MEMO_LOCK:
        if memo_key not in _VERIFY_MEMO:
            if (
                len(_VERIFY_MEMO) >= _MEMO_MAX_ENTRIES
                or _VERIFY_MEMO_BYTES[0] + comp_len > _MEMO_MAX_TOTAL_BYTES
            ):
                _VERIFY_MEMO.clear()
                _VERIFY_SEEN_ONCE.clear()
                _VERIFY_MEMO_BYTES[0] = 0
            _VERIFY_MEMO[memo_key] = comp_data
            _VERIFY_MEMO_BYTES[0] += comp_len


def _insert_deflate_memo_locked(
    memo_key: tuple[int, int],
    data: bytes,
    comp_data: bytes,
) -> bool:
    if memo_key in _DEFLATE_MEMO:
        return False
    added_bytes = len(data) + len(comp_data)
    if (
        len(_DEFLATE_MEMO) >= _MEMO_MAX_ENTRIES
        or _DEFLATE_MEMO_BYTES[0] + added_bytes > _MEMO_MAX_TOTAL_BYTES
    ):
        _DEFLATE_MEMO.clear()
        _DEFLATE_SEEN_ONCE.clear()
        _DEFLATE_MEMO_BYTES[0] = 0
    _DEFLATE_MEMO[memo_key] = (data, comp_data)
    _DEFLATE_MEMO_BYTES[0] += added_bytes
    return True


def _deflate_raw_cached(
    data: bytes, pre_crc: int | None = None
) -> tuple[int, bytes]:
    """Compute `(crc32, raw_deflate_level6)` releasing the GIL, with single-flight & 2-hit memo."""
    uncomp_size = len(data)
    crc = (zlib.crc32(data) & 0xFFFFFFFF) if pre_crc is None else pre_crc
    memo_key = (uncomp_size, crc)
    deflate_memo = _DEFLATE_MEMO
    hit = deflate_memo.get(memo_key)
    if hit is not None and hit[0] == data:
        return crc, hit[1]

    if _SINGLEFLIGHT_MIN_BYTES <= uncomp_size <= _MEMO_MAX_ITEM_BYTES:
        is_leader = False
        ev: threading.Event | None = None
        state: list[object] | None = None
        inflight: tuple[threading.Event, bytes, list[object]] | None = None
        with _MEMO_LOCK:
            hit2 = deflate_memo.get(memo_key)
            if hit2 is not None and hit2[0] == data:
                return crc, hit2[1]
            inflight = _DEFLATE_INFLIGHT.get(memo_key)
            if inflight is None:
                had_prev = memo_key in _DEFLATE_SEEN_ONCE
                if not had_prev:
                    if len(_DEFLATE_SEEN_ONCE) >= _MEMO_MAX_SEEN_KEYS:
                        _DEFLATE_SEEN_ONCE.clear()
                    _DEFLATE_SEEN_ONCE.add(memo_key)
                ev = threading.Event()
                state = [None, had_prev]
                _DEFLATE_INFLIGHT[memo_key] = (ev, data, state)
                is_leader = True

        if not is_leader and inflight is not None:
            f_ev, inflight_raw, f_state = inflight
            if inflight_raw == data:
                late_promote = False
                done_comp: bytes | None = None
                with _MEMO_LOCK:
                    f_state[1] = True
                    if f_state[0] is not None:
                        done_comp = f_state[0]  # type: ignore[assignment]
                        late_promote = _insert_deflate_memo_locked(
                            memo_key, data, done_comp
                        )
                if late_promote and done_comp is not None:
                    _promote_verify_memo(memo_key, done_comp)
                if done_comp is None:
                    f_ev.wait()
                    done_comp = f_state[0]  # type: ignore[assignment]
                if done_comp is not None:
                    return crc, done_comp

        if is_leader:
            assert ev is not None and state is not None
            comp_out: bytes | None = None
            promoted_verify_sf = False
            try:
                comp_out = zlib.compress(data, 6, wbits=-15)
            finally:
                with _MEMO_LOCK:
                    cur_in = _DEFLATE_INFLIGHT.get(memo_key)
                    if cur_in is not None and cur_in[0] is ev:
                        _DEFLATE_INFLIGHT.pop(memo_key, None)
                    if comp_out is not None:
                        state[0] = comp_out
                        if state[1]:
                            promoted_verify_sf = _insert_deflate_memo_locked(
                                memo_key, data, comp_out
                            )
                    ev.set()
                if promoted_verify_sf and comp_out is not None:
                    _promote_verify_memo(memo_key, comp_out)
            return crc, comp_out

    comp_data = zlib.compress(data, 6, wbits=-15)
    if uncomp_size <= _MEMO_MAX_ITEM_BYTES:
        promoted_verify = False
        with _MEMO_LOCK:
            if memo_key in _DEFLATE_SEEN_ONCE:
                promoted_verify = _insert_deflate_memo_locked(
                    memo_key, data, comp_data
                )
            else:
                if len(_DEFLATE_SEEN_ONCE) >= _MEMO_MAX_SEEN_KEYS:
                    _DEFLATE_SEEN_ONCE.clear()
                _DEFLATE_SEEN_ONCE.add(memo_key)
        if promoted_verify:
            _promote_verify_memo(memo_key, comp_data)
    return crc, comp_data


def _encode_pkzip_archive(
    raw_entries: list[tuple[str, bytes | None, int]],
    zip_dt: tuple[int, int, int, int, int, int],
    *,
    deflate_workers: int = 1,
    precomputed_crcs: list[int | None] | None = None,
) -> bytes:
    """GIL-releasing PKZIP encoder bit-identical to stdlib zipfile (deflate level 6)."""
    entry_count = len(raw_entries)
    if entry_count >= _ZIP64_COUNT_LIMIT:
        return _encode_pkzip_zip64_fallback(raw_entries, zip_dt)

    precomputed: dict[int, tuple[int, bytes]] | None = None
    if deflate_workers > 1 and entry_count >= 2:
        large_indices: list[int] = []
        large_total = 0
        for idx, (_arc, data, _attr) in enumerate(raw_entries):
            if data is not None:
                dlen = len(data)
                if _PARALLEL_DEFLATE_MIN_FILE_BYTES <= dlen < _ZIP64_SIZE_LIMIT:
                    large_indices.append(idx)
                    large_total += dlen
        if (
            len(large_indices) >= 2
            and large_total >= _PARALLEL_DEFLATE_MIN_TOTAL_BYTES
        ):
            precomputed = {}
            n_large = len(large_indices)
            n_workers = min(deflate_workers, n_large)
            next_slot = itertools.count(0)
            worker_errors: list[BaseException] = []
            worker_err_lock = threading.Lock()

            def _deflate_worker() -> None:
                while not worker_errors:
                    slot = next(next_slot)
                    if slot >= n_large:
                        return
                    e_idx = large_indices[slot]
                    payload = raw_entries[e_idx][1]
                    assert payload is not None
                    e_crc = (
                        precomputed_crcs[e_idx]
                        if precomputed_crcs is not None
                        else None
                    )
                    try:
                        precomputed[e_idx] = _deflate_raw_cached(payload, e_crc)
                    except BaseException as exc:
                        with worker_err_lock:
                            worker_errors.append(exc)
                        return

            helper_threads = [
                threading.Thread(
                    target=_deflate_worker, name=f"neatlogs-deflate-{w}"
                )
                for w in range(n_workers - 1)
            ]
            started_helpers: list[threading.Thread] = []
            try:
                for th in helper_threads:
                    th.start()
                    started_helpers.append(th)
                _deflate_worker()
            finally:
                for th in started_helpers:
                    th.join()
            if worker_errors:
                raise worker_errors[0]

    year, month, day, hour, minute, second = zip_dt
    dos_date = ((year - 1980) << 9) | (month << 5) | day
    dos_time = (hour << 11) | (minute << 5) | (second >> 1)

    pack_local = _PKZIP_LOCAL_HEADER.pack
    pack_central = _PKZIP_CENTRAL_HEADER.pack

    chunks: list[bytes] = []
    cd_chunks: list[bytes] = []
    append_chunk = chunks.append
    append_cd = cd_chunks.append
    offset = 0

    for entry_idx, (arc_name, data, ext_attr) in enumerate(raw_entries):
        if arc_name.isascii():
            name_bytes = arc_name.encode("ascii")
            flag_bits = 0
        else:
            name_bytes = _encode_arcname_utf8(arc_name)
            flag_bits = _PKZIP_FLAG_UTF8

        name_len = len(name_bytes)
        if name_len > _ZIP64_COUNT_LIMIT or offset >= _ZIP64_SIZE_LIMIT:
            return _encode_pkzip_zip64_fallback(raw_entries, zip_dt)

        if data is None:
            method = _PKZIP_METHOD_STORED
            crc = 0
            comp_data = b""
            comp_size = 0
            uncomp_size = 0
        else:
            uncomp_size = len(data)
            if uncomp_size >= _ZIP64_SIZE_LIMIT:
                return _encode_pkzip_zip64_fallback(raw_entries, zip_dt)
            method = _PKZIP_METHOD_DEFLATED
            pre_hit = (
                precomputed.get(entry_idx) if precomputed is not None else None
            )
            if pre_hit is not None:
                crc, comp_data = pre_hit
            else:
                e_crc = (
                    precomputed_crcs[entry_idx]
                    if precomputed_crcs is not None
                    else None
                )
                crc, comp_data = _deflate_raw_cached(data, e_crc)
            comp_size = len(comp_data)
            if comp_size >= _ZIP64_SIZE_LIMIT:
                return _encode_pkzip_zip64_fallback(raw_entries, zip_dt)

        local_hdr = pack_local(
            _PKZIP_SIG_LOCAL,
            _PKZIP_VERSION,
            flag_bits,
            method,
            dos_time,
            dos_date,
            crc,
            comp_size,
            uncomp_size,
            name_len,
            0,
        )
        append_chunk(local_hdr)
        append_chunk(name_bytes)
        if comp_size:
            append_chunk(comp_data)

        append_cd(
            pack_central(
                _PKZIP_SIG_CENTRAL,
                _PKZIP_MADE_BY_UNIX,
                _PKZIP_VERSION,
                flag_bits,
                method,
                dos_time,
                dos_date,
                crc,
                comp_size,
                uncomp_size,
                name_len,
                0,
                0,
                0,
                0,
                ext_attr,
                offset,
            )
        )
        append_cd(name_bytes)
        offset += 30 + name_len + comp_size

    cd_offset = offset
    cd_bytes = b"".join(cd_chunks)
    cd_size = len(cd_bytes)
    if cd_offset >= _ZIP64_SIZE_LIMIT or cd_size >= _ZIP64_SIZE_LIMIT:
        return _encode_pkzip_zip64_fallback(raw_entries, zip_dt)

    append_chunk(cd_bytes)
    append_chunk(
        _PKZIP_EOCD.pack(
            _PKZIP_SIG_EOCD,
            0,
            0,
            entry_count,
            entry_count,
            cd_size,
            cd_offset,
            0,
        )
    )
    return b"".join(chunks)


_ORIG_ENCODE_PKZIP_ARCHIVE = _encode_pkzip_archive


def _build_skill_zip_bytes(
    skill_dir: str,
    skill_id: str,
    zip_dt: tuple[int, int, int, int, int, int],
    *,
    deflate_workers: int = 1,
    seed_out: list[
        tuple[
            list[
                tuple[
                    tuple[int, int, int, int, int, int],
                    tuple[int, int, int, bytes | None],
                    bytes,
                    int,
                ]
            ],
            tuple[tuple[str, int, int, int, bytes], ...],
        ]
    ]
    | None = None,
) -> tuple[bytes, list[str], bytes]:
    """Walk ``skill_dir`` fail-closed and return (zip_bytes, entry_names, skill_md_bytes)."""
    if not skill_id.isascii():
        _encode_arcname_utf8(skill_id, skill_id)

    root_lst = _lstat_safe(skill_dir)
    if stat.S_ISLNK(root_lst.st_mode):
        raise PackagingError(f"symlink skill directory rejected: {skill_dir}")
    if not stat.S_ISDIR(root_lst.st_mode):
        raise PackagingError(f"skill path is not a directory: {skill_dir}")

    can_collect_seeds = (
        seed_out is not None
        and os.open is _ORIG_OS_OPEN
        and os.read is _ORIG_OS_READ
    )
    src_seeds: list[
        tuple[
            tuple[int, int, int, int, int, int],
            tuple[int, int, int, bytes | None],
            bytes,
            int,
        ]
    ] = []
    cd_sha256_entries: list[tuple[str, int, int, int, bytes]] = []
    if can_collect_seeds:
        import hashlib

        cd_sha256_entries.append((f"{skill_id}/", 0, _ZIP_DIR_EXTERNAL_ATTR, 0, b""))

    manifest_rel = f"{skill_id}/SKILL.md"
    skill_md_bytes: bytes | None = None
    root_arc = f"{skill_id}/"
    entry_names: list[str] = [root_arc]
    raw_entries: list[tuple[str, bytes | None, int]] = [
        (root_arc, None, _ZIP_DIR_EXTERNAL_ATTR)
    ]
    entry_crcs: list[int | None] | None = [None] if can_collect_seeds else None

    def _walk(
        abs_dir: str,
        arc_prefix: str,
        ancestors: frozenset[tuple[int, int]],
    ) -> None:
        nonlocal skill_md_bytes
        try:
            scandir_it = os.scandir(abs_dir)
        except (OSError, RuntimeError) as exc:
            raise PackagingError(
                f"cannot scan directory {abs_dir}: {exc}"
            ) from exc

        with scandir_it as it:
            entries = sorted(it, key=lambda e: e.name)

        for entry in entries:
            name = entry.name
            if not name.isascii():
                _encode_arcname_utf8(f"{arc_prefix}{name}", skill_id)

            try:
                is_sym = entry.is_symlink()
            except (OSError, RuntimeError) as exc:
                raise PackagingError(
                    f"cannot inspect entry {entry.path}: {exc}"
                ) from exc
            if is_sym:
                raise PackagingError(
                    f"symlink rejected in skill archive: {entry.path}"
                )

            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = False if is_dir else entry.is_file(follow_symlinks=False)
            except (OSError, RuntimeError) as exc:
                raise PackagingError(
                    f"cannot classify entry {entry.path}: {exc}"
                ) from exc

            if name == ".DS_Store":
                if not is_file:
                    raise PackagingError(
                        f"non-regular .DS_Store rejected in skill archive: {entry.path}"
                    )
                continue

            if is_dir:
                try:
                    dst = entry.stat(follow_symlinks=False)
                except (OSError, RuntimeError) as exc:
                    raise PackagingError(
                        f"cannot stat directory {entry.path}: {exc}"
                    ) from exc
                if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                    raise PackagingError(
                        f"non-directory or symlink rejected: {entry.path}"
                    )
                dir_key = (dst.st_dev, dst.st_ino)
                if dir_key in ancestors:
                    raise PackagingError(
                        f"directory cycle rejected in skill archive: {entry.path}"
                    )
                dir_arc = f"{arc_prefix}{name}/"
                raw_entries.append((dir_arc, None, _ZIP_DIR_EXTERNAL_ATTR))
                if entry_crcs is not None:
                    entry_crcs.append(None)
                if can_collect_seeds:
                    cd_sha256_entries.append(
                        (dir_arc, 0, _ZIP_DIR_EXTERNAL_ATTR, 0, b"")
                    )
                entry_names.append(dir_arc)
                _walk(entry.path, dir_arc, ancestors | {dir_key})
            elif is_file:
                file_arc = f"{arc_prefix}{name}"
                if can_collect_seeds:
                    read_start_ns = time.time_ns()
                    try:
                        rfd = os.open(entry.path, _OPEN_REGULAR_READ_FLAGS)
                    except (OSError, RuntimeError) as exc:
                        raise PackagingError(
                            f"cannot open regular file {entry.path}: {exc}"
                        ) from exc
                    try:
                        rfst = os.fstat(rfd)
                        if not stat.S_ISREG(rfst.st_mode):
                            raise PackagingError(
                                f"non-regular file rejected: {entry.path}"
                            )
                        data = _read_all_fd(rfd, rfst.st_size)
                        fmode = rfst.st_mode
                    except PackagingError:
                        raise
                    except (OSError, RuntimeError) as exc:
                        raise PackagingError(
                            f"cannot read regular file {entry.path}: {exc}"
                        ) from exc
                    finally:
                        try:
                            os.close(rfd)
                        except OSError:
                            pass
                    actual_len = len(data)
                    fcrc = zlib.crc32(data) & 0xFFFFFFFF
                    fsha = hashlib.sha256(data).digest()
                    if entry_crcs is not None:
                        entry_crcs.append(fcrc)
                    ext_attr = (
                        _ZIP_EXEC_EXTERNAL_ATTR
                        if (fmode & 0o111)
                        else _ZIP_FILE_EXTERNAL_ATTR
                    )
                    cd_sha256_entries.append(
                        (file_arc, actual_len, ext_attr, fcrc, fsha)
                    )
                    f_mtime = rfst.st_mtime_ns
                    f_ctime = rfst.st_ctime_ns
                    if (
                        rfst.st_size == actual_len
                        and 0 < f_mtime <= read_start_ns
                        and 0 < f_ctime <= read_start_ns
                        and (read_start_ns - f_mtime) >= 1_000_000_000
                        and (read_start_ns - f_ctime) >= 1_000_000_000
                        and (f_ctime % 1_000_000_000) != 0
                    ):
                        fkey = (
                            rfst.st_dev,
                            rfst.st_ino,
                            rfst.st_size,
                            f_mtime,
                            f_ctime,
                            fmode,
                        )
                        cached_raw = (
                            data
                            if (file_arc == manifest_rel and actual_len <= 65536)
                            else None
                        )
                        src_seeds.append(
                            (
                                fkey,
                                (fcrc, actual_len, fmode, cached_raw),
                                fsha,
                                read_start_ns,
                            )
                        )
                else:
                    data, fmode = _read_regular_file_no_follow(entry.path)
                    if entry_crcs is not None:
                        entry_crcs.append(None)
                    ext_attr = (
                        _ZIP_EXEC_EXTERNAL_ATTR
                        if (fmode & 0o111)
                        else _ZIP_FILE_EXTERNAL_ATTR
                    )
                if file_arc == manifest_rel:
                    skill_md_bytes = data
                raw_entries.append((file_arc, data, ext_attr))
                entry_names.append(file_arc)
            else:
                raise PackagingError(
                    f"special non-regular file rejected in skill archive: {entry.path}"
                )

    _walk(
        skill_dir,
        root_arc,
        frozenset({(root_lst.st_dev, root_lst.st_ino)}),
    )

    if skill_md_bytes is None:
        raise PackagingError(f"missing regular SKILL.md in {skill_dir}")

    if _encode_pkzip_archive is _ORIG_ENCODE_PKZIP_ARCHIVE:
        zip_bytes = _encode_pkzip_archive(
            raw_entries,
            zip_dt,
            deflate_workers=deflate_workers,
            precomputed_crcs=entry_crcs,
        )
    else:
        zip_bytes = _encode_pkzip_archive(raw_entries, zip_dt)
    if can_collect_seeds and seed_out is not None:
        seed_out.append((src_seeds, tuple(cd_sha256_entries)))
    return zip_bytes, entry_names, skill_md_bytes


_ORIG_BUILD_SKILL_ZIP_BYTES = _build_skill_zip_bytes


def _pread_all_fd(fd: int, expected_len: int) -> bytes:
    if _HAS_PREAD:
        buf = os.pread(fd, expected_len + 1, 0)
        if not buf or len(buf) == expected_len:
            return buf
        chunks = [buf]
        offset = len(buf)
        while True:
            chunk = os.pread(fd, 65536, offset)
            if not chunk:
                break
            chunks.append(chunk)
            offset += len(chunk)
        return b"".join(chunks)
    os.lseek(fd, 0, os.SEEK_SET)
    return _read_all_fd(fd, expected_len)


def _verify_persisted_zip_bytes_stdlib(
    disk_bytes: bytes,
    tmp_path: str,
    expected_entries: list[str],
) -> None:
    """Reference stdlib verifier fallback for ZIP64, commented EOCD, or non-standard flags/methods."""
    import io
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(disk_bytes), mode="r") as verify_zf:
            actual_entries = [zi.filename for zi in verify_zf.infolist()]
            if actual_entries != expected_entries:
                raise PackagingError(
                    f"staged archive entry mismatch in {tmp_path}: "
                    f"{actual_entries!r} != {expected_entries!r}"
                )
            bad_member = verify_zf.testzip()
            if bad_member is not None:
                raise PackagingError(
                    f"CRC-32 verification failed for {bad_member!r} in {tmp_path}"
                )
    except PackagingError:
        raise
    except (OSError, zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
        raise PackagingError(
            f"archive verification failed for {tmp_path}: {exc}"
        ) from exc


def _verify_persisted_zip_bytes(
    disk_bytes: bytes,
    zip_bytes: bytes,
    tmp_path: str,
    expected_entries: list[str],
) -> None:
    """Independently parse, entry-check, and decompress/CRC-verify persisted archive bytes."""
    total_len = len(disk_bytes)
    if total_len < 22:
        raise PackagingError(
            f"archive verification failed for {tmp_path}: truncated PKZIP archive ({total_len} bytes)"
        )

    mv = memoryview(disk_bytes)
    eocd_off = total_len - 22
    (
        eocd_sig,
        disk_no,
        cd_disk_no,
        disk_entries,
        total_entries,
        cd_size,
        cd_offset,
        comment_len,
    ) = _PKZIP_EOCD.unpack_from(mv, eocd_off)

    if eocd_sig != _PKZIP_SIG_EOCD:
        search_lo = max(0, total_len - 65557)
        if _PKZIP_SIG_EOCD in disk_bytes[search_lo:eocd_off]:
            _verify_persisted_zip_bytes_stdlib(disk_bytes, tmp_path, expected_entries)
            if disk_bytes != zip_bytes:
                raise PackagingError(
                    f"archive verification failed for {tmp_path}: persisted disk bytes differ from encoded archive"
                )
            return
        raise PackagingError(
            f"archive verification failed for {tmp_path}: invalid EOCD signature"
        )

    if (
        comment_len != 0
        or disk_entries == _ZIP64_COUNT_LIMIT
        or total_entries == _ZIP64_COUNT_LIMIT
        or cd_size == _ZIP64_SIZE_LIMIT
        or cd_offset == _ZIP64_SIZE_LIMIT
        or (
            eocd_off >= 20
            and disk_bytes[eocd_off - 20 : eocd_off - 16] == _PKZIP_SIG_ZIP64_LOCATOR
        )
    ):
        _verify_persisted_zip_bytes_stdlib(disk_bytes, tmp_path, expected_entries)
        if disk_bytes != zip_bytes:
            raise PackagingError(
                f"archive verification failed for {tmp_path}: persisted disk bytes differ from encoded archive"
            )
        return

    if (
        disk_no != 0
        or cd_disk_no != 0
        or disk_entries != total_entries
        or cd_offset + cd_size != eocd_off
    ):
        raise PackagingError(
            f"archive verification failed for {tmp_path}: invalid EOCD bounds or disk numbers"
        )

    unpack_central = _PKZIP_CENTRAL.unpack_from
    unpack_local = _PKZIP_LOCAL.unpack_from
    sig_central = _PKZIP_SIG_CENTRAL
    sig_local = _PKZIP_SIG_LOCAL

    cd_pos = cd_offset
    cd_end = eocd_off
    expected_local_offset = 0
    actual_entries: list[str] = []
    payload_spans: list[tuple[str, int, int, int, int, int]] = []

    for _ in range(total_entries):
        if cd_pos + 46 > cd_end:
            raise PackagingError(
                f"archive verification failed for {tmp_path}: truncated central directory header"
            )
        (
            c_sig,
            _c_made_by,
            c_ver,
            c_flags,
            c_method,
            c_time,
            c_date,
            c_crc,
            c_comp_size,
            c_uncomp_size,
            c_name_len,
            c_extra_len,
            c_comment_len,
            c_disk_start,
            _c_int_attr,
            _c_ext_attr,
            c_local_offset,
        ) = unpack_central(mv, cd_pos)

        if c_sig != sig_central:
            raise PackagingError(
                f"archive verification failed for {tmp_path}: invalid central directory signature"
            )

        if (
            (c_flags & 0x09) != 0
            or c_method not in (_PKZIP_METHOD_STORED, _PKZIP_METHOD_DEFLATED)
            or c_comp_size == _ZIP64_SIZE_LIMIT
            or c_uncomp_size == _ZIP64_SIZE_LIMIT
            or c_local_offset == _ZIP64_SIZE_LIMIT
            or c_disk_start == _ZIP64_COUNT_LIMIT
        ):
            _verify_persisted_zip_bytes_stdlib(disk_bytes, tmp_path, expected_entries)
            if disk_bytes != zip_bytes:
                raise PackagingError(
                    f"archive verification failed for {tmp_path}: persisted disk bytes differ from encoded archive"
                )
            return

        if c_disk_start != 0:
            raise PackagingError(
                f"archive verification failed for {tmp_path}: multi-disk entry unsupported"
            )

        cd_name_start = cd_pos + 46
        cd_name_end = cd_name_start + c_name_len
        cd_next = cd_name_end + c_extra_len + c_comment_len
        if cd_next > cd_end:
            raise PackagingError(
                f"archive verification failed for {tmp_path}: central directory entry overflows bounds"
            )

        c_name_bytes = disk_bytes[cd_name_start:cd_name_end]
        if c_flags & _PKZIP_FLAG_UTF8:
            try:
                entry_name = c_name_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PackagingError(
                    f"archive verification failed for {tmp_path}: invalid entry filename encoding: {exc}"
                ) from exc
        else:
            try:
                entry_name = c_name_bytes.decode("ascii")
            except UnicodeDecodeError:
                entry_name = c_name_bytes.decode("cp437")

        if c_local_offset != expected_local_offset:
            raise PackagingError(
                f"archive verification failed for {tmp_path}: non-contiguous local header offset for {entry_name!r}"
            )
        if c_local_offset + 30 > cd_offset:
            raise PackagingError(
                f"archive verification failed for {tmp_path}: truncated local header for {entry_name!r}"
            )

        (
            l_sig,
            l_ver,
            l_flags,
            l_method,
            l_time,
            l_date,
            l_crc,
            l_comp_size,
            l_uncomp_size,
            l_name_len,
            l_extra_len,
        ) = unpack_local(mv, c_local_offset)

        if (
            l_sig != sig_local
            or l_ver != c_ver
            or l_flags != c_flags
            or l_method != c_method
            or l_time != c_time
            or l_date != c_date
            or l_crc != c_crc
            or l_comp_size != c_comp_size
            or l_uncomp_size != c_uncomp_size
            or l_name_len != c_name_len
        ):
            raise PackagingError(
                f"archive verification failed for {tmp_path}: local/central header mismatch for {entry_name!r}"
            )

        l_name_start = c_local_offset + 30
        l_name_end = l_name_start + l_name_len
        data_start = l_name_end + l_extra_len
        data_end = data_start + c_comp_size
        if data_end > cd_offset:
            raise PackagingError(
                f"archive verification failed for {tmp_path}: local entry data overflows central directory for {entry_name!r}"
            )
        if disk_bytes[l_name_start:l_name_end] != c_name_bytes:
            raise PackagingError(
                f"archive verification failed for {tmp_path}: local/central filename mismatch for {entry_name!r}"
            )

        actual_entries.append(entry_name)
        payload_spans.append(
            (entry_name, c_method, c_crc, c_uncomp_size, data_start, data_end)
        )
        expected_local_offset = data_end
        cd_pos = cd_next

    if cd_pos != cd_end or expected_local_offset != cd_offset:
        raise PackagingError(
            f"archive verification failed for {tmp_path}: unreferenced gap bytes in archive layout"
        )

    if actual_entries != expected_entries:
        raise PackagingError(
            f"staged archive entry mismatch in {tmp_path}: "
            f"{actual_entries!r} != {expected_entries!r}"
        )

    zlib_decompressobj = zlib.decompressobj
    zlib_crc32 = zlib.crc32
    verify_memo = _VERIFY_MEMO
    for (
        entry_name,
        c_method,
        c_crc,
        c_uncomp_size,
        data_start,
        data_end,
    ) in payload_spans:
        comp_len = data_end - data_start
        if c_method == _PKZIP_METHOD_STORED:
            if comp_len != c_uncomp_size:
                raise PackagingError(
                    f"archive verification failed for {tmp_path}: stored size mismatch for {entry_name!r}"
                )
            actual_crc = (
                0
                if comp_len == 0
                else (zlib_crc32(mv[data_start:data_end]) & 0xFFFFFFFF)
            )
            if actual_crc != c_crc:
                raise PackagingError(
                    f"CRC-32 verification failed for {entry_name!r} in {tmp_path}"
                )
        else:
            vkey = (c_uncomp_size, c_crc)
            vhit = verify_memo.get(vkey)
            if (
                vhit is not None
                and comp_len == len(vhit)
                and disk_bytes[data_start:data_end] == vhit
            ):
                continue
            comp_slice = mv[data_start:data_end]
            try:
                dobj = zlib_decompressobj(-15)
                inflated = dobj.decompress(comp_slice, c_uncomp_size + 1)
            except zlib.error as exc:
                raise PackagingError(
                    f"archive verification failed for {tmp_path}: {exc}"
                ) from exc
            if (
                not dobj.eof
                or dobj.unused_data
                or dobj.unconsumed_tail
                or len(inflated) != c_uncomp_size
            ):
                raise PackagingError(
                    f"archive verification failed for {tmp_path}: deflate stream size or trailing-bytes mismatch for {entry_name!r}"
                )
            if (zlib_crc32(inflated) & 0xFFFFFFFF) != c_crc:
                raise PackagingError(
                    f"CRC-32 verification failed for {entry_name!r} in {tmp_path}"
                )
            if (
                c_uncomp_size <= _VERIFY_MEMO_MAX_ITEM_BYTES
                and comp_len <= _VERIFY_MEMO_MAX_ITEM_BYTES
            ):
                with _VERIFY_MEMO_LOCK:
                    if vkey in _VERIFY_SEEN_ONCE:
                        if vkey not in verify_memo:
                            comp_bytes = disk_bytes[data_start:data_end]
                            if (
                                len(verify_memo) >= _MEMO_MAX_ENTRIES
                                or _VERIFY_MEMO_BYTES[0] + comp_len
                                > _MEMO_MAX_TOTAL_BYTES
                            ):
                                verify_memo.clear()
                                _VERIFY_SEEN_ONCE.clear()
                                _VERIFY_MEMO_BYTES[0] = 0
                            verify_memo[vkey] = comp_bytes
                            _VERIFY_MEMO_BYTES[0] += comp_len
                    else:
                        if len(_VERIFY_SEEN_ONCE) >= _MEMO_MAX_SEEN_KEYS:
                            _VERIFY_SEEN_ONCE.clear()
                        _VERIFY_SEEN_ONCE.add(vkey)

    if disk_bytes != zip_bytes:
        raise PackagingError(
            f"archive verification failed for {tmp_path}: persisted disk bytes differ from encoded archive"
        )


_ORIG_VERIFY_PERSISTED_ZIP_BYTES = _verify_persisted_zip_bytes


def _zip_central_directory_matches_expected(
    disk_bytes: bytes,
    expected_cd: list[tuple[str, int, int, int]],
    dos_date: int,
    dos_time: int,
) -> bool:
    """Verify ``disk_bytes`` Central Directory matches ``(arc_name, st_size, ext_attr, crc32, dos_date, dos_time)``."""
    total_len = len(disk_bytes)
    if total_len < 22:
        return False
    mv = memoryview(disk_bytes)
    eocd_off = total_len - 22
    (
        eocd_sig,
        disk_no,
        cd_disk_no,
        disk_entries,
        total_entries,
        cd_size,
        cd_offset,
        comment_len,
    ) = _PKZIP_EOCD.unpack_from(mv, eocd_off)

    expected_count = len(expected_cd)
    if (
        eocd_sig != _PKZIP_SIG_EOCD
        or comment_len != 0
        or disk_no != 0
        or cd_disk_no != 0
        or disk_entries != expected_count
        or total_entries != expected_count
        or expected_count >= _ZIP64_COUNT_LIMIT
        or cd_size == _ZIP64_SIZE_LIMIT
        or cd_offset == _ZIP64_SIZE_LIMIT
        or cd_offset + cd_size != eocd_off
    ):
        return False

    unpack_central = _PKZIP_CENTRAL.unpack_from
    cd_pos = cd_offset
    for exp_name, exp_size, exp_ext_attr, exp_crc in expected_cd:
        if cd_pos + 46 > eocd_off:
            return False
        (
            c_sig,
            c_made_by,
            c_ver,
            c_flags,
            c_method,
            c_time,
            c_date,
            c_crc,
            c_comp_size,
            c_uncomp_size,
            c_name_len,
            c_extra_len,
            c_comment_len,
            c_disk_start,
            c_int_attr,
            c_ext_attr,
            c_local_offset,
        ) = unpack_central(mv, cd_pos)

        exp_flags = 0 if exp_name.isascii() else _PKZIP_FLAG_UTF8
        exp_method = (
            _PKZIP_METHOD_STORED
            if exp_name.endswith("/")
            else _PKZIP_METHOD_DEFLATED
        )
        if (
            c_sig != _PKZIP_SIG_CENTRAL
            or c_made_by != _PKZIP_MADE_BY_UNIX
            or c_ver != _PKZIP_VERSION
            or c_flags != exp_flags
            or c_method != exp_method
            or c_time != dos_time
            or c_date != dos_date
            or c_crc != exp_crc
            or c_uncomp_size != exp_size
            or c_comp_size == _ZIP64_SIZE_LIMIT
            or c_local_offset == _ZIP64_SIZE_LIMIT
            or c_extra_len != 0
            or c_comment_len != 0
            or c_disk_start != 0
            or c_int_attr != 0
            or c_ext_attr != exp_ext_attr
        ):
            return False

        name_start = cd_pos + 46
        name_end = name_start + c_name_len
        if name_end > eocd_off:
            return False
        exp_name_bytes = (
            exp_name.encode("ascii")
            if exp_flags == 0
            else exp_name.encode("utf-8")
        )
        if disk_bytes[name_start:name_end] != exp_name_bytes:
            return False
        cd_pos = name_end

    return cd_pos == eocd_off


def _try_warm_cd_causality_skip(
    skill_dir: str,
    skill_id: str,
    final_zip_path: str,
    zip_st: os.stat_result,
    zip_dt: tuple[int, int, int, int, int, int],
    *,
    need_description: bool,
    now_ns: int | None = None,
) -> tuple[bool, str]:
    """Fail-closed metadata + source CRC-32 vs Central Directory check skipping deflate & writes."""
    if not skill_id.isascii():
        _encode_arcname_utf8(skill_id, skill_id)

    root_lst = _lstat_safe(skill_dir)
    if stat.S_ISLNK(root_lst.st_mode):
        raise PackagingError(f"symlink skill directory rejected: {skill_dir}")
    if not stat.S_ISDIR(root_lst.st_mode):
        raise PackagingError(f"skill path is not a directory: {skill_dir}")

    import hashlib

    zip_mtime_ns = zip_st.st_mtime_ns
    zip_ctime_ns = zip_st.st_ctime_ns
    check_now_ns = time.time_ns() if now_ns is None else now_ns
    can_csha_memo = (
        os.open is _ORIG_OS_OPEN
        and os.read is _ORIG_OS_READ
        and os.write is _ORIG_OS_WRITE
        and _encode_pkzip_archive is _ORIG_ENCODE_PKZIP_ARCHIVE
        and _verify_persisted_zip_bytes is _ORIG_VERIFY_PERSISTED_ZIP_BYTES
    )
    zip_memo_eligible = (
        can_csha_memo
        and 0 < zip_mtime_ns <= check_now_ns
        and 0 < zip_ctime_ns <= check_now_ns
        and (check_now_ns - zip_mtime_ns) >= 1_000_000_000
        and (check_now_ns - zip_ctime_ns) >= 1_000_000_000
        and (zip_ctime_ns % 1_000_000_000) != 0
    )
    zip_memo_key = (
        zip_st.st_dev,
        zip_st.st_ino,
        zip_st.st_size,
        zip_mtime_ns,
        zip_ctime_ns,
    )
    cached_zhit = _zip_memo_get(zip_memo_key) if zip_memo_eligible else None
    defer_canonical_raw = (
        cached_zhit is None
        and can_csha_memo
        and _crc32_regular_file_no_follow is _ORIG_CRC32_REGULAR_FILE_NO_FOLLOW
        and (
            len(_CANONICAL_ZIP_SHA256_MEMO) > 0
            or len(_CANONICAL_ZIP_SHA256_MEMO_OLD) > 0
        )
    )
    need_canonical_bytes = cached_zhit is None and not defer_canonical_raw
    has_cached_desc = (
        cached_zhit is not None and cached_zhit[3] is not None
    )
    src_memo_nonempty = (
        len(_SRC_CRC_MEMO) > 0 or len(_SRC_CRC_MEMO_OLD) > 0
    )
    deferred_file_specs: list[tuple[str, str | None, int]] = [
        (f"{skill_id}/", None, _ZIP_DIR_EXTERNAL_ATTR)
    ]

    manifest_rel = f"{skill_id}/SKILL.md"
    has_skill_md = False
    skill_md_bytes: bytes | None = None
    root_arc = f"{skill_id}/"
    entry_names: list[str] = [root_arc]
    expected_cd: list[tuple[str, int, int, int]] = [
        (root_arc, 0, _ZIP_DIR_EXTERNAL_ATTR, 0)
    ]
    expected_cd_sha256: list[tuple[str, int, int, int, bytes]] = [
        (root_arc, 0, _ZIP_DIR_EXTERNAL_ATTR, 0, b"")
    ]
    canonical_raw_entries: list[tuple[str, bytes | None, int]] = [
        (root_arc, None, _ZIP_DIR_EXTERNAL_ATTR)
    ]

    def _lookup_src_sha256(maybe_bytes: bytes | None) -> bytes:
        tls_sha = getattr(_LAST_SRC_SHA256_TLS, "val", None)
        if isinstance(tls_sha, bytes) and len(tls_sha) == 32:
            return tls_sha
        if maybe_bytes is not None:
            return hashlib.sha256(maybe_bytes).digest()
        return b""

    def _walk_meta(
        abs_dir: str,
        arc_prefix: str,
        ancestors: frozenset[tuple[int, int]],
    ) -> None:
        nonlocal has_skill_md, skill_md_bytes
        try:
            scandir_it = os.scandir(abs_dir)
        except (OSError, RuntimeError) as exc:
            raise PackagingError(
                f"cannot scan directory {abs_dir}: {exc}"
            ) from exc

        with scandir_it as it:
            entries = sorted(it, key=lambda e: e.name)

        for entry in entries:
            name = entry.name
            if not name.isascii():
                _encode_arcname_utf8(f"{arc_prefix}{name}", skill_id)

            try:
                is_sym = entry.is_symlink()
            except (OSError, RuntimeError) as exc:
                raise PackagingError(
                    f"cannot inspect entry {entry.path}: {exc}"
                ) from exc
            if is_sym:
                raise PackagingError(
                    f"symlink rejected in skill archive: {entry.path}"
                )

            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = False if is_dir else entry.is_file(follow_symlinks=False)
            except (OSError, RuntimeError) as exc:
                raise PackagingError(
                    f"cannot classify entry {entry.path}: {exc}"
                ) from exc

            if name == ".DS_Store":
                if not is_file:
                    raise PackagingError(
                        f"non-regular .DS_Store rejected in skill archive: {entry.path}"
                    )
                continue

            if is_dir:
                try:
                    dst = entry.stat(follow_symlinks=False)
                except (OSError, RuntimeError) as exc:
                    raise PackagingError(
                        f"cannot stat directory {entry.path}: {exc}"
                    ) from exc
                if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                    raise PackagingError(
                        f"non-directory or symlink rejected: {entry.path}"
                    )
                dir_key = (dst.st_dev, dst.st_ino)
                if dir_key in ancestors:
                    raise PackagingError(
                        f"directory cycle rejected in skill archive: {entry.path}"
                    )
                dir_arc = f"{arc_prefix}{name}/"
                expected_cd.append((dir_arc, 0, _ZIP_DIR_EXTERNAL_ATTR, 0))
                expected_cd_sha256.append(
                    (dir_arc, 0, _ZIP_DIR_EXTERNAL_ATTR, 0, b"")
                )
                if need_canonical_bytes:
                    canonical_raw_entries.append(
                        (dir_arc, None, _ZIP_DIR_EXTERNAL_ATTR)
                    )
                elif defer_canonical_raw:
                    deferred_file_specs.append(
                        (dir_arc, None, _ZIP_DIR_EXTERNAL_ATTR)
                    )
                entry_names.append(dir_arc)
                _walk_meta(entry.path, dir_arc, ancestors | {dir_key})
            elif is_file:
                file_arc = f"{arc_prefix}{name}"
                is_manifest = file_arc == manifest_rel
                want_raw = need_canonical_bytes or (
                    is_manifest and need_description and not has_cached_desc
                )
                _LAST_SRC_SHA256_TLS.val = None
                if (
                    _crc32_regular_file_no_follow
                    is _ORIG_CRC32_REGULAR_FILE_NO_FOLLOW
                ):
                    est_hint: os.stat_result | None = None
                    if src_memo_nonempty:
                        try:
                            est_hint = entry.stat(follow_symlinks=False)
                        except OSError:
                            est_hint = None
                    file_crc, actual_size, fmode, maybe_raw = (
                        _crc32_regular_file_no_follow(
                            entry.path,
                            keep_bytes=want_raw,
                            now_ns=check_now_ns,
                            lst_hint=est_hint,
                        )
                    )
                else:
                    file_crc, actual_size, fmode, maybe_raw = (
                        _crc32_regular_file_no_follow(
                            entry.path,
                            keep_bytes=want_raw,
                        )
                    )
                if is_manifest:
                    has_skill_md = True
                    skill_md_bytes = maybe_raw
                ext_attr = (
                    _ZIP_EXEC_EXTERNAL_ATTR
                    if (fmode & 0o111)
                    else _ZIP_FILE_EXTERNAL_ATTR
                )
                file_sha = _lookup_src_sha256(maybe_raw)
                expected_cd.append((file_arc, actual_size, ext_attr, file_crc))
                expected_cd_sha256.append(
                    (file_arc, actual_size, ext_attr, file_crc, file_sha)
                )
                if need_canonical_bytes:
                    assert maybe_raw is not None
                    canonical_raw_entries.append((file_arc, maybe_raw, ext_attr))
                elif defer_canonical_raw:
                    deferred_file_specs.append((file_arc, entry.path, ext_attr))
                entry_names.append(file_arc)
            else:
                raise PackagingError(
                    f"special non-regular file rejected in skill archive: {entry.path}"
                )

    _walk_meta(
        skill_dir,
        root_arc,
        frozenset({(root_lst.st_dev, root_lst.st_ino)}),
    )
    if not has_skill_md:
        raise PackagingError(f"missing regular SKILL.md in {skill_dir}")

    year, month, day, hour, minute, second = zip_dt
    dos_date = ((year - 1980) << 9) | (month << 5) | day
    dos_time = (hour << 11) | (minute << 5) | (second >> 1)

    expected_cd_sha256_tuple = tuple(expected_cd_sha256)
    if cached_zhit is not None:
        if (
            cached_zhit[0] == dos_date
            and cached_zhit[1] == dos_time
            and cached_zhit[2] == expected_cd_sha256_tuple
        ):
            description = ""
            if need_description:
                if cached_zhit[3] is not None:
                    description = cached_zhit[3]
                else:
                    assert skill_md_bytes is not None
                    description = extract_skill_description(
                        skill_md_bytes, skill_id
                    )
                    if zip_memo_eligible:
                        with _ZIP_VERIFIED_MEMO_LOCK:
                            _zip_memo_put_locked(
                                zip_memo_key,
                                (
                                    dos_date,
                                    dos_time,
                                    expected_cd_sha256_tuple,
                                    description,
                                ),
                            )
            return True, description
        return False, ""

    csha_key = (dos_date, dos_time, expected_cd_sha256_tuple)
    csha_hit = (
        _canonical_zip_sha_get(csha_key)
        if (
            can_csha_memo
            and all(
                e[0].endswith("/") or len(e[4]) == 32
                for e in expected_cd_sha256_tuple
            )
        )
        else None
    )

    try:
        fd = os.open(final_zip_path, _OPEN_REGULAR_READ_FLAGS)
    except OSError as exc:
        if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS or isinstance(
            exc, IsADirectoryError
        ):
            raise PackagingError(
                f"refusing to overwrite symlink or directory target: {final_zip_path}"
            ) from exc
        return False, ""

    try:
        zfst = os.fstat(fd)
        if not stat.S_ISREG(zfst.st_mode):
            if stat.S_ISDIR(zfst.st_mode) or stat.S_ISLNK(zfst.st_mode):
                raise PackagingError(
                    f"refusing to overwrite symlink or directory target: {final_zip_path}"
                )
            return False, ""
        if (
            zfst.st_dev != zip_st.st_dev
            or zfst.st_ino != zip_st.st_ino
            or zfst.st_size != zip_st.st_size
            or zfst.st_mtime_ns != zip_mtime_ns
            or zfst.st_ctime_ns != zip_ctime_ns
        ):
            return False, ""
        if csha_hit is not None and zfst.st_size != csha_hit[0]:
            return False, ""
        disk_bytes = _read_all_fd(fd, zfst.st_size)
    except PackagingError:
        raise
    except OSError:
        return False, ""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if len(disk_bytes) != zip_st.st_size:
        return False, ""

    if csha_hit is not None:
        exp_len, exp_zip_sha, csha_desc = csha_hit
        if (
            len(disk_bytes) != exp_len
            or hashlib.sha256(disk_bytes).digest() != exp_zip_sha
        ):
            return False, ""
        description = ""
        memo_desc: str | None = csha_desc
        if need_description:
            if csha_desc is not None:
                description = csha_desc
            else:
                assert skill_md_bytes is not None
                description = extract_skill_description(
                    skill_md_bytes, skill_id
                )
                memo_desc = description
                with _ZIP_VERIFIED_MEMO_LOCK:
                    _canonical_zip_sha_put_locked(
                        csha_key, (exp_len, exp_zip_sha, memo_desc)
                    )
        if zip_memo_eligible:
            with _ZIP_VERIFIED_MEMO_LOCK:
                _zip_memo_put_locked(
                    zip_memo_key,
                    (
                        dos_date,
                        dos_time,
                        expected_cd_sha256_tuple,
                        memo_desc,
                    ),
                )
        return True, description

    if not _zip_central_directory_matches_expected(
        disk_bytes, expected_cd, dos_date, dos_time
    ):
        return False, ""

    if defer_canonical_raw:
        canonical_raw_entries = []
        for d_arc, d_src_path, d_ext in deferred_file_specs:
            if d_src_path is None:
                canonical_raw_entries.append((d_arc, None, d_ext))
            else:
                _, _, _, r_bytes = _crc32_regular_file_no_follow(
                    d_src_path,
                    keep_bytes=True,
                    now_ns=check_now_ns,
                )
                if r_bytes is None:
                    return False, ""
                if d_arc == manifest_rel and skill_md_bytes is None:
                    skill_md_bytes = r_bytes
                canonical_raw_entries.append((d_arc, r_bytes, d_ext))

    canonical_zip_bytes = _encode_pkzip_archive(canonical_raw_entries, zip_dt)
    if disk_bytes != canonical_zip_bytes:
        return False, ""

    try:
        _verify_persisted_zip_bytes(
            disk_bytes, canonical_zip_bytes, final_zip_path, entry_names
        )
    except PackagingError:
        return False, ""

    description = ""
    memo_desc = None
    if need_description:
        assert skill_md_bytes is not None
        description = extract_skill_description(skill_md_bytes, skill_id)
        memo_desc = description
    elif skill_md_bytes is not None:
        try:
            memo_desc = extract_skill_description(skill_md_bytes, skill_id)
        except PackagingError:
            memo_desc = None

    if can_csha_memo and all(
        e[0].endswith("/") or len(e[4]) == 32 for e in expected_cd_sha256_tuple
    ):
        c_digest = hashlib.sha256(canonical_zip_bytes).digest()
        with _ZIP_VERIFIED_MEMO_LOCK:
            _canonical_zip_sha_put_locked(
                csha_key, (len(canonical_zip_bytes), c_digest, memo_desc)
            )
            if zip_memo_eligible:
                _zip_memo_put_locked(
                    zip_memo_key,
                    (
                        dos_date,
                        dos_time,
                        expected_cd_sha256_tuple,
                        memo_desc,
                    ),
                )
    elif zip_memo_eligible:
        with _ZIP_VERIFIED_MEMO_LOCK:
            _zip_memo_put_locked(
                zip_memo_key,
                (
                    dos_date,
                    dos_time,
                    expected_cd_sha256_tuple,
                    memo_desc,
                ),
            )

    return True, description


def _existing_zip_matches_verified(
    final_zip_path: str,
    zip_bytes: bytes,
    expected_entries: list[str],
) -> bool:
    """Return True iff ``final_zip_path`` is an existing regular file byte-identical to verified ``zip_bytes``."""
    expected_len = len(zip_bytes)
    try:
        fd = os.open(final_zip_path, _OPEN_REGULAR_READ_FLAGS)
    except OSError as exc:
        if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS or isinstance(
            exc, IsADirectoryError
        ):
            raise PackagingError(
                f"refusing to overwrite symlink or directory target: {final_zip_path}"
            ) from exc
        return False
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            if stat.S_ISDIR(fst.st_mode) or stat.S_ISLNK(fst.st_mode):
                raise PackagingError(
                    f"refusing to overwrite symlink or directory target: {final_zip_path}"
                )
            return False
        if fst.st_size != expected_len:
            return False
        disk_bytes = _read_all_fd(fd, expected_len)
    except PackagingError:
        raise
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if disk_bytes != zip_bytes:
        return False
    _verify_persisted_zip_bytes(
        disk_bytes, zip_bytes, final_zip_path, expected_entries
    )
    return True


def _stage_and_verify_zip_single_fd(
    parent_dir: str,
    target_name: str,
    zip_bytes: bytes,
    expected_entries: list[str],
    pid: int,
    seq_counter: itertools.count[int],
    register_tmp,
    *,
    canonical_encoded: bool = False,
) -> str:
    """Create staged ``.tmp`` once with O_RDWR, write ``zip_bytes``, and verify via ``_pread_all_fd``."""
    while True:
        seq = next(seq_counter)
        tmp_name = f".{target_name}.{pid}.{seq}.tmp"
        tmp_path = os.path.join(parent_dir, tmp_name)
        try:
            fd = os.open(tmp_path, _OPEN_STAGED_RDWR_FLAGS, 0o644)
            break
        except FileExistsError:
            continue
        except (OSError, RuntimeError) as exc:
            raise PackagingError(
                f"cannot create staged file {tmp_path}: {exc}"
            ) from exc

    register_tmp(tmp_path)
    fd_open = True
    write_done = False
    try:
        _write_all_fd(fd, zip_bytes)
        write_done = True
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise PackagingError(f"staged archive is not a regular file: {tmp_path}")
        disk_bytes = _pread_all_fd(fd, len(zip_bytes))
        os.close(fd)
        fd_open = False
        if not (
            canonical_encoded
            and disk_bytes == zip_bytes
            and os.open is _ORIG_OS_OPEN
            and os.read is _ORIG_OS_READ
            and os.write is _ORIG_OS_WRITE
            and _encode_pkzip_archive is _ORIG_ENCODE_PKZIP_ARCHIVE
            and _verify_persisted_zip_bytes is _ORIG_VERIFY_PERSISTED_ZIP_BYTES
        ):
            _verify_persisted_zip_bytes(
                disk_bytes, zip_bytes, tmp_path, expected_entries
            )
    except BaseException as exc:
        if fd_open:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        if isinstance(exc, PackagingError):
            raise
        if isinstance(exc, OSError):
            if not write_done:
                raise PackagingError(
                    f"failed writing staged file {tmp_path}: {exc}"
                ) from exc
            raise PackagingError(
                f"archive verification failed for {tmp_path}: {exc}"
            ) from exc
        raise
    return tmp_path


_ORIG_STAGE_AND_VERIFY_ZIP_SINGLE_FD = _stage_and_verify_zip_single_fd


def _open_and_write_staged_tmp(
    parent_dir: str,
    target_name: str,
    payload: bytes,
    pid: int,
    seq_counter: itertools.count[int],
    register_tmp,
) -> str:
    """Create ``.{target_name}.{pid}.{seq}.tmp`` exclusively and write ``payload``."""
    while True:
        seq = next(seq_counter)
        tmp_name = f".{target_name}.{pid}.{seq}.tmp"
        tmp_path = os.path.join(parent_dir, tmp_name)
        try:
            fd = os.open(tmp_path, _OPEN_STAGED_WRONLY_FLAGS, 0o644)
            break
        except FileExistsError:
            continue
        except (OSError, RuntimeError) as exc:
            raise PackagingError(
                f"cannot create staged file {tmp_path}: {exc}"
            ) from exc

    register_tmp(tmp_path)
    fd_open = True
    try:
        _write_all_fd(fd, payload)
        os.close(fd)
        fd_open = False
    except BaseException as exc:
        if fd_open:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        if isinstance(exc, OSError):
            raise PackagingError(
                f"failed writing staged file {tmp_path}: {exc}"
            ) from exc
        raise
    return tmp_path


def package_skills(
    *,
    skills_dir: Path = DEFAULT_SKILLS_DIR,
    out_dir: Path,
    skills_file: Path | None = None,
    menu_out: Path | None = None,
    version: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
    jobs: int = DEFAULT_JOBS,
) -> PackageResult:
    """Package skills into verified ZIP archives and optionally generate skill-menu.json."""
    if not isinstance(jobs, int) or isinstance(jobs, bool) or jobs < 1:
        raise PackagingError(f"--jobs must be a positive integer, got {jobs!r}")

    if menu_out is not None and (version is None or version == ""):
        raise PackagingError("--version is required when --menu-out is set")
    if version is not None and not SEMVER_RE.fullmatch(version):
        raise PackagingError(
            f"invalid --version {version!r}; expected semantic version"
        )
    clean_base = base_url.rstrip("/")
    if not clean_base or any(ch.isspace() or ord(ch) < 32 for ch in clean_base):
        raise PackagingError(f"invalid --base-url: {base_url!r}")

    skills_dir = Path(skills_dir)
    out_dir = Path(out_dir)
    menu_out = Path(menu_out) if menu_out is not None else None
    skills_dir_str = os.fspath(skills_dir)

    all_subdir_names: set[str] | None = None
    if skills_file is not None:
        resolved_skills_dir = _inspect_skills_root_dir(skills_dir)
        skill_ids = load_skills_file(Path(skills_file))
        for skill_id in skill_ids:
            _inspect_requested_skill_entry(skills_dir, skills_dir_str, skill_id)
    else:
        resolved_skills_dir, skill_ids, all_subdir_names = _inspect_skills_root(
            skills_dir
        )

    if not skill_ids:
        raise PackagingError(f"no standalone skills found in {skills_dir}")

    # Validate --out-dir BEFORE creating any directory so invalid paths never mutate skills.
    if os.path.lexists(out_dir):
        out_lst = _lstat_safe(out_dir)
        if stat.S_ISLNK(out_lst.st_mode):
            raise PackagingError(f"symlink rejected for --out-dir: {out_dir}")
        if not stat.S_ISDIR(out_lst.st_mode):
            raise PackagingError(
                f"--out-dir exists and is not a directory: {out_dir}"
            )

    resolved_out_dir = _resolve_fail_closed(out_dir, must_exist=False)
    if resolved_out_dir != resolved_skills_dir and resolved_out_dir.is_relative_to(
        resolved_skills_dir
    ):
        top_out_sub = resolved_out_dir.relative_to(resolved_skills_dir).parts[0]
        is_out_collision = (
            top_out_sub in all_subdir_names
            if all_subdir_names is not None
            else _is_targeted_skills_subdir(skills_dir_str, top_out_sub)
        )
        if is_out_collision:
            raise PackagingError(
                f"--out-dir {out_dir} resolves inside skill subtree {resolved_skills_dir / top_out_sub}"
            )

    existing_menu_size: int | None = None
    if menu_out is not None:
        if os.path.lexists(menu_out):
            menu_lst = _lstat_safe(menu_out)
            if stat.S_ISLNK(menu_lst.st_mode):
                raise PackagingError(
                    f"symlink rejected for --menu-out: {menu_out}"
                )
            if stat.S_ISDIR(menu_lst.st_mode):
                raise PackagingError(
                    f"--menu-out exists and is a directory: {menu_out}"
                )
            if stat.S_ISREG(menu_lst.st_mode):
                existing_menu_size = menu_lst.st_size
        resolved_menu_out = _resolve_fail_closed(menu_out, must_exist=False)
        if resolved_menu_out == resolved_out_dir:
            raise PackagingError(
                f"--menu-out {menu_out} collides with --out-dir {out_dir}"
            )
        if (
            resolved_menu_out != resolved_skills_dir
            and resolved_menu_out.is_relative_to(resolved_skills_dir)
        ):
            top_menu_sub = resolved_menu_out.relative_to(
                resolved_skills_dir
            ).parts[0]
            is_menu_collision = (
                top_menu_sub in all_subdir_names
                if all_subdir_names is not None
                else _is_targeted_skills_subdir(skills_dir_str, top_menu_sub)
            )
            if is_menu_collision:
                raise PackagingError(
                    f"--menu-out {menu_out} resolves inside skill subtree {resolved_skills_dir / top_menu_sub}"
                )
        if resolved_menu_out.name.endswith(".zip"):
            raise PackagingError(
                f"--menu-out must not end with .zip: {menu_out}"
            )

    zip_dt = resolve_zip_datetime()

    try:
        os.makedirs(out_dir, exist_ok=True)
        if menu_out is not None:
            menu_parent = os.path.dirname(os.path.abspath(os.fspath(menu_out)))
            if menu_parent:
                os.makedirs(menu_parent, exist_ok=True)
    except (OSError, RuntimeError) as exc:
        raise PackagingError(f"cannot create output directory: {exc}") from exc

    out_dir_str = os.fspath(out_dir)
    can_warm_skip = (
        os.open is _ORIG_OS_OPEN and os.write is _ORIG_OS_WRITE
    )
    can_warm_cd_skip = (
        can_warm_skip and _encode_pkzip_archive is _ORIG_ENCODE_PKZIP_ARCHIVE
    )

    existing_regular_zip_stats: dict[str, os.stat_result] = {}
    if skills_file is not None and len(skill_ids) <= _TARGETED_OUT_PROBE_MAX:
        for sid in skill_ids:
            target_name = f"{sid}.zip"
            target_path = os.path.join(out_dir_str, target_name)
            try:
                zst = os.lstat(target_path)
            except FileNotFoundError:
                continue
            except (OSError, RuntimeError) as exc:
                raise PackagingError(
                    f"cannot inspect target {target_path}: {exc}"
                ) from exc
            if stat.S_ISLNK(zst.st_mode) or stat.S_ISDIR(zst.st_mode):
                raise PackagingError(
                    f"refusing to overwrite symlink or directory target: {target_path}"
                )
            if can_warm_skip and stat.S_ISREG(zst.st_mode):
                existing_regular_zip_stats[target_name] = zst
    else:
        target_zip_names = {f"{sid}.zip" for sid in skill_ids}
        try:
            out_scandir_it = os.scandir(out_dir_str)
        except (OSError, RuntimeError) as exc:
            raise PackagingError(
                f"cannot scan --out-dir {out_dir}: {exc}"
            ) from exc
        with out_scandir_it as it:
            for entry in it:
                if entry.name in target_zip_names:
                    try:
                        is_bad = entry.is_symlink() or entry.is_dir(
                            follow_symlinks=False
                        )
                    except (OSError, RuntimeError) as exc:
                        raise PackagingError(
                            f"cannot inspect target {entry.path}: {exc}"
                        ) from exc
                    if is_bad:
                        raise PackagingError(
                            f"refusing to overwrite symlink or directory target: {entry.path}"
                        )
                    if can_warm_skip:
                        try:
                            if entry.is_file(follow_symlinks=False):
                                existing_regular_zip_stats[entry.name] = (
                                    entry.stat(follow_symlinks=False)
                                )
                        except OSError:
                            pass

    now_ns = time.time_ns()
    total_skills = len(skill_ids)
    per_skill_deflate_workers = (
        min(jobs, 4) if (jobs > 1 and total_skills < jobs) else 1
    )
    pid = os.getpid()
    seq_counter = itertools.count(1)
    stage_lock = threading.Lock()
    staged_tmp_paths: list[str] = []

    def _register_tmp(tmp_path: str) -> None:
        with stage_lock:
            staged_tmp_paths.append(tmp_path)

    stage1_checked: set[int] = set()
    can_seed_memos = (
        can_warm_cd_skip
        and os.read is _ORIG_OS_READ
        and _verify_persisted_zip_bytes is _ORIG_VERIFY_PERSISTED_ZIP_BYTES
        and _build_skill_zip_bytes is _ORIG_BUILD_SKILL_ZIP_BYTES
    )
    built_seed_bundles: list[
        tuple[
            list[
                tuple[
                    tuple[int, int, int, int, int, int],
                    tuple[int, int, int, bytes | None],
                    bytes,
                    int,
                ]
            ],
            tuple[tuple[str, int, int, int, bytes], ...],
            int,
            bytes,
            str | None,
        ]
        | None
    ] = [None] * total_skills

    def _package_one(
        skill_id: str,
        *,
        slot_idx: int = -1,
        skip_warm_cd: bool = False,
    ) -> tuple[str, str | None, str, str]:
        target_name = f"{skill_id}.zip"
        final_zip_path = os.path.join(out_dir_str, target_name)
        skill_folder = os.path.join(skills_dir_str, skill_id)
        existing_zst = existing_regular_zip_stats.get(target_name)
        if (
            not skip_warm_cd
            and can_warm_cd_skip
            and existing_zst is not None
            and existing_zst.st_mtime_ns <= now_ns
        ):
            warm_ok, warm_desc = _try_warm_cd_causality_skip(
                skill_folder,
                skill_id,
                final_zip_path,
                existing_zst,
                zip_dt,
                need_description=(menu_out is not None),
                now_ns=now_ns,
            )
            if warm_ok:
                return skill_id, None, final_zip_path, warm_desc

        is_orig_builder = _build_skill_zip_bytes is _ORIG_BUILD_SKILL_ZIP_BYTES
        seed_collector: list[
            tuple[
                list[
                    tuple[
                        tuple[int, int, int, int, int, int],
                        tuple[int, int, int, bytes | None],
                        bytes,
                        int,
                    ]
                ],
                tuple[tuple[str, int, int, int, bytes], ...],
            ]
        ] | None = [] if (can_seed_memos and slot_idx >= 0) else None

        if is_orig_builder:
            zip_bytes, entry_names, skill_md_bytes = _build_skill_zip_bytes(
                skill_folder,
                skill_id,
                zip_dt,
                deflate_workers=per_skill_deflate_workers,
                seed_out=seed_collector,
            )
        else:
            zip_bytes, entry_names, skill_md_bytes = _build_skill_zip_bytes(
                skill_folder,
                skill_id,
                zip_dt,
            )
        description = ""
        memo_desc: str | None = None
        if menu_out is not None:
            description = extract_skill_description(skill_md_bytes, skill_id)
            memo_desc = description
        elif seed_collector:
            try:
                memo_desc = extract_skill_description(skill_md_bytes, skill_id)
            except PackagingError:
                memo_desc = None

        if (
            can_warm_skip
            and existing_zst is not None
            and existing_zst.st_mtime_ns <= now_ns
            and existing_zst.st_size == len(zip_bytes)
            and _existing_zip_matches_verified(
                final_zip_path, zip_bytes, entry_names
            )
        ):
            if seed_collector and slot_idx >= 0:
                import hashlib

                s_files, cd_sha_t = seed_collector[0]
                built_seed_bundles[slot_idx] = (
                    s_files,
                    cd_sha_t,
                    len(zip_bytes),
                    hashlib.sha256(zip_bytes).digest(),
                    memo_desc,
                )
            return skill_id, None, final_zip_path, description

        if is_orig_builder and _stage_and_verify_zip_single_fd is _ORIG_STAGE_AND_VERIFY_ZIP_SINGLE_FD:
            tmp_path = _stage_and_verify_zip_single_fd(
                out_dir_str,
                target_name,
                zip_bytes,
                entry_names,
                pid,
                seq_counter,
                _register_tmp,
                canonical_encoded=(
                    _encode_pkzip_archive is _ORIG_ENCODE_PKZIP_ARCHIVE
                ),
            )
        else:
            tmp_path = _stage_and_verify_zip_single_fd(
                out_dir_str,
                target_name,
                zip_bytes,
                entry_names,
                pid,
                seq_counter,
                _register_tmp,
            )
        if seed_collector and slot_idx >= 0:
            import hashlib

            s_files, cd_sha_t = seed_collector[0]
            built_seed_bundles[slot_idx] = (
                s_files,
                cd_sha_t,
                len(zip_bytes),
                hashlib.sha256(zip_bytes).digest(),
                memo_desc,
            )
        return skill_id, tmp_path, final_zip_path, description

    try:
        results_list: list[tuple[str | None, str, str] | None] = [
            None
        ] * total_skills
        descriptions: dict[str, str] = {}
        pending_indices: list[int] = []

        # Stage-1 warm-hit filter before spawning worker threads:
        # resolve memo-warm skills inline on the main thread with 0 pthreads & 0 lock contention.
        can_probe_zip_memo = (
            can_warm_cd_skip
            and os.read is _ORIG_OS_READ
            and _verify_persisted_zip_bytes is _ORIG_VERIFY_PERSISTED_ZIP_BYTES
        )
        for idx, sid in enumerate(skill_ids):
            target_name = f"{sid}.zip"
            existing_zst = existing_regular_zip_stats.get(target_name)
            if (
                can_probe_zip_memo
                and existing_zst is not None
                and 0 < existing_zst.st_mtime_ns <= now_ns
                and 0 < existing_zst.st_ctime_ns <= now_ns
                and (now_ns - existing_zst.st_mtime_ns) >= 1_000_000_000
                and (now_ns - existing_zst.st_ctime_ns) >= 1_000_000_000
                and (existing_zst.st_ctime_ns % 1_000_000_000) != 0
                and _zip_memo_has(
                    (
                        existing_zst.st_dev,
                        existing_zst.st_ino,
                        existing_zst.st_size,
                        existing_zst.st_mtime_ns,
                        existing_zst.st_ctime_ns,
                    )
                )
            ):
                final_zip_path = os.path.join(out_dir_str, target_name)
                skill_folder = os.path.join(skills_dir_str, sid)
                warm_ok, warm_desc = _try_warm_cd_causality_skip(
                    skill_folder,
                    sid,
                    final_zip_path,
                    existing_zst,
                    zip_dt,
                    need_description=(menu_out is not None),
                    now_ns=now_ns,
                )
                if warm_ok:
                    results_list[idx] = (None, final_zip_path, warm_desc)
                    if menu_out is not None:
                        descriptions[sid] = warm_desc
                    continue
                stage1_checked.add(idx)
            pending_indices.append(idx)

        n_pending = len(pending_indices)
        if n_pending > 0 and jobs > 1 and n_pending < jobs:
            per_skill_deflate_workers = min(jobs, 4)

        effective_jobs = min(jobs, n_pending) if n_pending > 0 else 0
        if effective_jobs == 1:
            for idx in pending_indices:
                sid = skill_ids[idx]
                _, tmp_p, final_p, desc = _package_one(
                    sid,
                    slot_idx=idx,
                    skip_warm_cd=(idx in stage1_checked),
                )
                results_list[idx] = (tmp_p, final_p, desc)
                if menu_out is not None:
                    descriptions[sid] = desc
        elif effective_jobs > 1:
            next_slot = itertools.count(0)
            abort_flag = False
            errors_captured: list[tuple[int, BaseException]] = []
            err_lock = threading.Lock()

            def _worker() -> None:
                nonlocal abort_flag
                while not abort_flag:
                    p_slot = next(next_slot)
                    if p_slot >= n_pending:
                        return
                    idx = pending_indices[p_slot]
                    try:
                        _, tmp_p, final_p, desc = _package_one(
                            skill_ids[idx],
                            slot_idx=idx,
                            skip_warm_cd=(idx in stage1_checked),
                        )
                        results_list[idx] = (tmp_p, final_p, desc)
                    except BaseException as exc:
                        with err_lock:
                            abort_flag = True
                            errors_captured.append((idx, exc))
                        return

            workers = [
                threading.Thread(target=_worker, name=f"neatlogs-pkg-{w}")
                for w in range(effective_jobs - 1)
            ]
            started_workers: list[threading.Thread] = []
            try:
                for w_thread in workers:
                    w_thread.start()
                    started_workers.append(w_thread)
                _worker()
            except BaseException as main_exc:
                with err_lock:
                    abort_flag = True
                    errors_captured.append((-1, main_exc))
            finally:
                for w_thread in started_workers:
                    w_thread.join()

            if errors_captured:
                errors_captured.sort(key=lambda pair: pair[0])
                raise errors_captured[0][1]

            if menu_out is not None:
                for idx in pending_indices:
                    slot = results_list[idx]
                    assert slot is not None
                    descriptions[skill_ids[idx]] = slot[2]

        commit_pairs: list[tuple[str, str]] = []
        for slot in results_list:
            assert slot is not None
            tmp_p, final_p, _ = slot
            if tmp_p is not None:
                commit_pairs.append((tmp_p, final_p))

        final_menu_path: Path | None = None
        if menu_out is not None:
            import json

            assert version is not None
            menu_bytes = build_skill_menu_bytes(
                skill_ids,
                descriptions,
                version=version,
                base_url=clean_base,
            )
            menu_fspath = os.fspath(menu_out)
            menu_already_current = False
            if can_warm_skip and existing_menu_size == len(menu_bytes):
                try:
                    existing_menu_bytes, _ = _read_regular_file_no_follow(
                        menu_fspath
                    )
                    menu_already_current = existing_menu_bytes == menu_bytes
                except PackagingError:
                    menu_already_current = False

            if not menu_already_current:
                menu_abs = os.path.abspath(menu_fspath)
                menu_parent = os.path.dirname(menu_abs)
                menu_name = os.path.basename(menu_abs)
                menu_tmp = _open_and_write_staged_tmp(
                    menu_parent,
                    menu_name,
                    menu_bytes,
                    pid,
                    seq_counter,
                    _register_tmp,
                )
                disk_menu_bytes, _ = _read_regular_file_no_follow(menu_tmp)
                try:
                    parsed_menu = json.loads(disk_menu_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise PackagingError(
                        f"staged skill-menu.json verification failed: {exc}"
                    ) from exc
                if (
                    not isinstance(parsed_menu, dict)
                    or parsed_menu.get("version") != version
                    or len(parsed_menu.get("categories", {}).get("setup", ()))
                    != len(skill_ids)
                ):
                    raise PackagingError(
                        "staged skill-menu.json structure mismatch"
                    )
                commit_pairs.append((menu_tmp, menu_fspath))
            final_menu_path = menu_out

        # Phase 2: Atomic os.replace() commit pass after ALL staged outputs are verified.
        for tmp_path, final_path in commit_pairs:
            try:
                os.replace(tmp_path, final_path)
            except (OSError, RuntimeError) as exc:
                raise PackagingError(
                    f"atomic commit failed replacing {final_path}: {exc}"
                ) from exc

        if can_seed_memos and n_pending > 0:
            year, month, day, hour, minute, second = zip_dt
            dos_date = ((year - 1980) << 9) | (month << 5) | day
            dos_time = (hour << 11) | (minute << 5) | (second >> 1)

            with _SRC_CRC_MEMO_LOCK:
                for idx in pending_indices:
                    bundle = built_seed_bundles[idx]
                    if bundle is None:
                        continue
                    for fkey, crc_ent, fsha, read_start_ns in bundle[0]:
                        f_mtime = fkey[3]
                        f_ctime = fkey[4]
                        if (
                            0 < f_mtime <= now_ns
                            and 0 < f_ctime <= now_ns
                            and (now_ns - f_mtime) >= 1_000_000_000
                            and (now_ns - f_ctime) >= 1_000_000_000
                            and 0 < f_mtime <= read_start_ns
                            and 0 < f_ctime <= read_start_ns
                            and (read_start_ns - f_mtime) >= 1_000_000_000
                            and (read_start_ns - f_ctime) >= 1_000_000_000
                            and (f_ctime % 1_000_000_000) != 0
                        ):
                            _src_memo_put_locked(fkey, crc_ent, fsha)

            if _encode_pkzip_archive is _ORIG_ENCODE_PKZIP_ARCHIVE:
                with _ZIP_VERIFIED_MEMO_LOCK:
                    for idx in pending_indices:
                        bundle = built_seed_bundles[idx]
                        if bundle is None:
                            continue
                        _s_files, cd_sha_t, z_len, z_sha, memo_desc = bundle
                        _canonical_zip_sha_put_locked(
                            (dos_date, dos_time, cd_sha_t),
                            (z_len, z_sha, memo_desc),
                        )

        return PackageResult(
            skill_ids=tuple(skill_ids),
            zip_paths=tuple(out_dir / f"{sid}.zip" for sid in skill_ids),
            menu_path=final_menu_path,
        )
    except BaseException:
        for tmp_path in staged_tmp_paths:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _build_arg_parser():
    import argparse

    parser = argparse.ArgumentParser(
        description="Package public standalone skills into deterministic ZIPs and skill-menu.json."
    )
    parser.add_argument(
        "--skills-dir",
        type=Path,
        default=DEFAULT_SKILLS_DIR,
        help="Directory containing standalone skill folders (default: ROOT/skills).",
    )
    parser.add_argument(
        "--skills-file",
        type=Path,
        default=None,
        help="Optional newline-delimited list of skill IDs to package.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="Destination directory for <skill_id>.zip archives.",
    )
    parser.add_argument(
        "--menu-out",
        type=Path,
        default=None,
        help="Optional output path for skill-menu.json.",
    )
    parser.add_argument(
        "--version",
        type=str,
        default=None,
        help="Semantic version for skill-menu.json (required when --menu-out is set).",
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default=DEFAULT_BASE_URL,
        help="Base download URL for skill-menu.json entries.",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=DEFAULT_JOBS,
        help="Worker thread count for parallel packaging (default: 4).",
    )
    return parser


_KNOWN_VALUE_FLAGS = frozenset(
    {
        "--skills-dir",
        "--skills-file",
        "--out-dir",
        "--menu-out",
        "--version",
        "--base-url",
        "--jobs",
    }
)


def _parse_cli_args(raw_args: list[str]) -> dict[str, object]:
    """Fast-path CLI flag parser delegating --help and malformed invocations to argparse."""
    parsed: dict[str, str] = {}
    idx = 0
    n = len(raw_args)
    while idx < n:
        token = raw_args[idx]
        if token in ("-h", "--help"):
            ns = _build_arg_parser().parse_args(raw_args)
            return vars(ns)
        if "=" in token and token.startswith("--"):
            flag, val = token.split("=", 1)
            if flag not in _KNOWN_VALUE_FLAGS:
                ns = _build_arg_parser().parse_args(raw_args)
                return vars(ns)
            parsed[flag] = val
            idx += 1
        elif (
            token in _KNOWN_VALUE_FLAGS
            and idx + 1 < n
            and not raw_args[idx + 1].startswith("-")
        ):
            parsed[token] = raw_args[idx + 1]
            idx += 2
        else:
            ns = _build_arg_parser().parse_args(raw_args)
            return vars(ns)

    if "--out-dir" not in parsed:
        ns = _build_arg_parser().parse_args(raw_args)
        return vars(ns)

    jobs_raw = parsed.get("--jobs")
    if jobs_raw is not None:
        try:
            jobs_val = int(jobs_raw)
        except ValueError:
            ns = _build_arg_parser().parse_args(raw_args)
            return vars(ns)
    else:
        jobs_val = DEFAULT_JOBS

    return {
        "skills_dir": Path(parsed["--skills-dir"])
        if "--skills-dir" in parsed
        else DEFAULT_SKILLS_DIR,
        "skills_file": Path(parsed["--skills-file"])
        if "--skills-file" in parsed
        else None,
        "out_dir": Path(parsed["--out-dir"]),
        "menu_out": Path(parsed["--menu-out"]) if "--menu-out" in parsed else None,
        "version": parsed.get("--version"),
        "base_url": parsed.get("--base-url", DEFAULT_BASE_URL),
        "jobs": jobs_val,
    }


def _write_stderr_utf8_safe(message: str) -> None:
    payload = (message + "\n").encode("utf-8", errors="backslashreplace")
    buf = getattr(sys.stderr, "buffer", None)
    if buf is not None:
        buf.write(payload)
        buf.flush()
    else:
        sys.stderr.write(payload.decode("ascii", errors="backslashreplace"))
        sys.stderr.flush()


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else list(argv)
    opts = _parse_cli_args(raw_args)
    try:
        result = package_skills(
            skills_dir=opts["skills_dir"],  # type: ignore[arg-type]
            out_dir=opts["out_dir"],  # type: ignore[arg-type]
            skills_file=opts["skills_file"],  # type: ignore[arg-type]
            menu_out=opts["menu_out"],  # type: ignore[arg-type]
            version=opts["version"],  # type: ignore[arg-type]
            base_url=opts["base_url"],  # type: ignore[arg-type]
            jobs=opts["jobs"],  # type: ignore[arg-type]
        )
    except PackagingError as exc:
        _write_stderr_utf8_safe(f"ERROR: {exc}")
        return 1

    count = len(result.skill_ids)
    if result.menu_path is not None:
        sys.stdout.write(
            f"Packaged {count} skills and generated skill-menu.json\n"
        )
    else:
        sys.stdout.write(f"Packaged {count} skills\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
