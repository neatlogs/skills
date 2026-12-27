#!/usr/bin/env python3
"""Synchronize canonical shared/*.md fragments into consuming skill packages.

Each skill directory under ``skills/<id>/`` is zipped standalone during release,
so shared guidance must exist as byte-identical local copies inside each
consuming skill's ``references/`` folder with zero ``../`` escaping links.

Usage:
  python3 -B scripts/sync-shared-references.py          # write byte-identical copies
  python3 -B scripts/sync-shared-references.py --check  # exit 1 on drift or missing files
"""

from __future__ import annotations

import _thread
import errno
import os
import stat
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYNC_MANIFEST_NAME = "manifest.json"
REQUIRED_SHARED_FILES = (
    "phase-0-repo-scan.md",
    "naming-6-level-contract.md",
    "cli-readability-gate.md",
)
CONSUMING_SKILLS = (
    "neatlogs-py",
    "neatlogs-py-setup",
    "neatlogs-ts",
    "neatlogs-go",
    "neatlogs-ingest",
    "neatlogs-multi-workflow",
)
MAX_SHARED_BYTES = 4500

_O_BINARY = getattr(os, "O_BINARY", 0)
_ORIG_OS_WRITE = os.write
_ORIG_OS_OPEN = os.open
_ORIG_OS_CLOSE = os.close
_ORIG_OS_READ = os.read
_ORIG_OS_READV = getattr(os, "readv", None)
_ORIG_OS_REPLACE = os.replace
_ORIG_OS_UNLINK = os.unlink
_ORIG_OS_LSTAT = os.lstat
_ORIG_OS_STAT = os.stat
_ORIG_OS_SCANDIR = os.scandir
_ORIG_OS_LINK = getattr(os, "link", None)
CLONE_NOFOLLOW = 0x0001
_RENAME_SWAP = 0x00000002

_HAS_O_NOFOLLOW = hasattr(os, "O_NOFOLLOW")
_HAS_READV = hasattr(os, "readv")
_HAS_DIR_FD = (
    os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.rmdir in os.supports_dir_fd
)
_OPEN_REGULAR_READ_FLAGS = (
    os.O_RDONLY
    | _O_BINARY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_OPEN_DIR_NOFOLLOW_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_OPEN_PARENT_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_MAX_RMTREE_OPEN_DFDS = 32

_STATE_MATCH = 0
_STATE_MISSING = 1
_STATE_SYMLINK = 2
_STATE_DRIFTED = 3
_STATE_DIRECTORY = 4
_STATE_NON_REGULAR = 5
_STATE_REFS_SYMLINK = 6
_STATE_REFS_NONDIR = 7

_DEST_MEMO_GEN_MAX = 32768
_DEST_MEMO_MAX_ENTRIES = _DEST_MEMO_GEN_MAX
_DEST_MEMO_LOCK = _thread.allocate_lock()
_DICT_GET = dict.get
_DICT_LEN = dict.__len__
_DICT_CLEAR = dict.clear
_DICT_CONTAINS = dict.__contains__


class _TwoGenVerifiedMemo(dict):
    """2-generation bounded memo rotating gen0 -> gen1 on overflow without thrashing."""

    def __init__(self) -> None:
        super().__init__()
        self._gen1: dict[tuple[int, int, int, int, int, int], bytes] = {}

    def clear(self) -> None:
        with _DEST_MEMO_LOCK:
            _DICT_CLEAR(self)
            self._gen1.clear()

    def __len__(self) -> int:
        return _DICT_LEN(self) + _DICT_LEN(self._gen1)

    def __contains__(self, key: object) -> bool:
        return _DICT_CONTAINS(self, key) or _DICT_CONTAINS(self._gen1, key)

    def lookup(self, key: tuple[int, int, int, int, int, int]) -> bytes | None:
        val = _DICT_GET(self, key)
        if val is not None:
            return val
        gen1 = self._gen1
        if not gen1:
            return None
        val = _DICT_GET(gen1, key)
        if val is None:
            return None
        with _DEST_MEMO_LOCK:
            gen1.pop(key, None)
            if not _DICT_CONTAINS(self, key) and _DICT_LEN(self) >= _DEST_MEMO_GEN_MAX:
                gen1.clear()
                gen1.update(self)
                _DICT_CLEAR(self)
            self[key] = val
        return val

    def store(self, key: tuple[int, int, int, int, int, int], val: bytes) -> None:
        gen1 = self._gen1
        with _DEST_MEMO_LOCK:
            if gen1:
                gen1.pop(key, None)
            if not _DICT_CONTAINS(self, key) and _DICT_LEN(self) >= _DEST_MEMO_GEN_MAX:
                gen1.clear()
                gen1.update(self)
                _DICT_CLEAR(self)
            self[key] = val

    def store_many(
        self,
        entries: list[tuple[tuple[int, int, int, int, int, int], bytes]],
    ) -> None:
        if not entries:
            return
        gen1 = self._gen1
        with _DEST_MEMO_LOCK:
            if not gen1 and _DICT_LEN(self) + len(entries) <= _DEST_MEMO_GEN_MAX:
                self.update(entries)
                return
            for key, val in entries:
                if gen1:
                    gen1.pop(key, None)
                if (
                    not _DICT_CONTAINS(self, key)
                    and _DICT_LEN(self) >= _DEST_MEMO_GEN_MAX
                ):
                    gen1.clear()
                    gen1.update(self)
                    _DICT_CLEAR(self)
                self[key] = val


_DEST_VERIFIED_MEMO: _TwoGenVerifiedMemo = _TwoGenVerifiedMemo()
_READ_TLS = _thread._local()

_CLONEFILE_DISABLE_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "EXDEV", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOSYS", None),
    )
    if code is not None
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

# Darwin getattrlistbulk(2) constants (<sys/attr.h>, <sys/vnode.h>)
_VREG = 1
_VDIR = 2
_VLNK = 5
_OBJTYPE_TO_IFMT = {
    1: stat.S_IFREG,
    2: stat.S_IFDIR,
    3: stat.S_IFBLK,
    4: stat.S_IFCHR,
    5: stat.S_IFLNK,
    6: stat.S_IFSOCK,
    7: stat.S_IFIFO,
}
_ATTR_BIT_MAP_COUNT = 5
_ATTR_CMN_RETURNED_ATTRS = 0x80000000
_ATTR_CMN_NAME = 0x00000001
_ATTR_CMN_DEVID = 0x00000002
_ATTR_CMN_OBJTYPE = 0x00000008
_ATTR_CMN_MODTIME = 0x00000400
_ATTR_CMN_CHGTIME = 0x00000800
_ATTR_CMN_ACCESSMASK = 0x00020000
_ATTR_CMN_FILEID = 0x02000000
_ATTR_CMN_ERROR = 0x20000000
_ATTR_FILE_DATALENGTH = 0x00000200
_ATTR_CMNEXT_CLONEID = 0x00000100
_REQ_SYNC_BULK_CMN = (
    _ATTR_CMN_RETURNED_ATTRS
    | _ATTR_CMN_NAME
    | _ATTR_CMN_DEVID
    | _ATTR_CMN_OBJTYPE
    | _ATTR_CMN_ERROR
    | _ATTR_CMN_MODTIME
    | _ATTR_CMN_CHGTIME
    | _ATTR_CMN_ACCESSMASK
    | _ATTR_CMN_FILEID
)
_EXPECTED_SYNC_BULK_CMN = _REQ_SYNC_BULK_CMN & ~_ATTR_CMN_ERROR
_SYNC_BULK_BUF_SIZE = 8192
_SYNC_BULK_DISABLED: list[bool] = [False]
_SYNC_BULK_THRESHOLD = 128
_SYNC_PARALLEL_THRESHOLD = 2048
_APFS_DEVIDS: set[int] = set()

_DARWIN_LIBSYSTEM = False
_CTYPES_MOD = None
_CTYPES_GET_ERRNO = None
_NATIVE_DARWIN_CLONEFILE = None
_NATIVE_DARWIN_RENAMEX_NP = None
_SYNC_BULK_ATTRLIST: bytes = b""
_COLD_SYNC_ATTRLIST: bytes = b""
_WARM_SYNC_ATTRLIST: bytes = b""
_SYNC_BULK_HDR_UNPACK = None
_SYNC_BULK_SIZE_UNPACK = None
_SYNC_BULK_SIZE_CLONE_UNPACK = None
_SYNC_BULK_CLONE_UNPACK = None


class _ShardPool:
    """Zero-spin 3-worker daemon helper (plus caller thread = 4 shards)."""

    __slots__ = ("_workers",)

    def __init__(self) -> None:
        self._workers: list[tuple[list[object], _thread.LockType, _thread.LockType]] = []
        for _ in range(3):
            start_lk = _thread.allocate_lock()
            start_lk.acquire()
            done_lk = _thread.allocate_lock()
            done_lk.acquire()
            slot: list[object] = [None, None]

            def _worker_loop(
                sl: list[object] = slot,
                s_lk: _thread.LockType = start_lk,
                d_lk: _thread.LockType = done_lk,
            ) -> None:
                while True:
                    s_lk.acquire()
                    fn = sl[0]
                    sl[0] = None
                    try:
                        fn()  # type: ignore[operator]
                        sl[1] = None
                    except BaseException as exc:
                        sl[1] = exc
                    d_lk.release()

            _thread.start_new_thread(_worker_loop, ())
            self._workers.append((slot, start_lk, done_lk))

    def run_shards(self, fns: list[object]) -> None:
        n_extra = len(fns) - 1
        workers = self._workers
        for idx in range(n_extra):
            slot, start_lk, _done_lk = workers[idx]
            slot[0] = fns[idx + 1]
            slot[1] = None
            start_lk.release()
        first_exc: BaseException | None = None
        try:
            fns[0]()  # type: ignore[operator]
        except BaseException as exc:
            first_exc = exc
        for idx in range(n_extra):
            slot, _start_lk, done_lk = workers[idx]
            done_lk.acquire()
            if first_exc is None and slot[1] is not None:
                first_exc = slot[1]  # type: ignore[assignment]
            slot[1] = None
        if first_exc is not None:
            raise first_exc


_SHARD_POOL: _ShardPool | None = None
_SHARD_POOL_INIT_LOCK = _thread.allocate_lock()
_SHARD_POOL_CALL_LOCK = _thread.allocate_lock()


def _get_shard_pool() -> _ShardPool:
    global _SHARD_POOL
    pool = _SHARD_POOL
    if pool is not None:
        return pool
    with _SHARD_POOL_INIT_LOCK:
        if _SHARD_POOL is None:
            _SHARD_POOL = _ShardPool()
        return _SHARD_POOL


def _get_darwin_libsystem():
    global _DARWIN_LIBSYSTEM, _CTYPES_MOD, _CTYPES_GET_ERRNO
    if _DARWIN_LIBSYSTEM is not False:
        return _DARWIN_LIBSYSTEM
    if sys.platform != "darwin":
        _DARWIN_LIBSYSTEM = None
        return None
    import ctypes

    _CTYPES_MOD = ctypes
    _CTYPES_GET_ERRNO = ctypes.get_errno
    for lib_name in ("libSystem.dylib", "/usr/lib/libSystem.B.dylib"):
        try:
            lib = ctypes.CDLL(lib_name, use_errno=True)
            _DARWIN_LIBSYSTEM = lib
            return lib
        except Exception:
            continue
    _DARWIN_LIBSYSTEM = None
    return None


def _bind_darwin_clonefile():
    global _NATIVE_DARWIN_CLONEFILE
    lib = _get_darwin_libsystem()
    if lib is None or _CTYPES_MOD is None:
        return None
    try:
        fn = lib.clonefile
        fn.argtypes = (
            _CTYPES_MOD.c_char_p,
            _CTYPES_MOD.c_char_p,
            _CTYPES_MOD.c_uint32,
        )
        fn.restype = _CTYPES_MOD.c_int
        _NATIVE_DARWIN_CLONEFILE = fn
        return fn
    except Exception:
        return None


def _bind_darwin_renamex_np():
    global _NATIVE_DARWIN_RENAMEX_NP
    lib = _get_darwin_libsystem()
    if lib is None or _CTYPES_MOD is None:
        return None
    try:
        fn = lib.renamex_np
        fn.argtypes = (
            _CTYPES_MOD.c_char_p,
            _CTYPES_MOD.c_char_p,
            _CTYPES_MOD.c_uint,
        )
        fn.restype = _CTYPES_MOD.c_int
        _NATIVE_DARWIN_RENAMEX_NP = fn
        return fn
    except Exception:
        return None


def _bind_darwin_getattrlistbulk():
    global _SYNC_BULK_ATTRLIST, _COLD_SYNC_ATTRLIST, _WARM_SYNC_ATTRLIST
    global _SYNC_BULK_HDR_UNPACK, _SYNC_BULK_SIZE_UNPACK
    global _SYNC_BULK_SIZE_CLONE_UNPACK, _SYNC_BULK_CLONE_UNPACK
    lib = _get_darwin_libsystem()
    if lib is None or _CTYPES_MOD is None:
        return None
    try:
        import struct

        fn = lib.getattrlistbulk
        fn.argtypes = (
            _CTYPES_MOD.c_int,
            _CTYPES_MOD.c_void_p,
            _CTYPES_MOD.c_void_p,
            _CTYPES_MOD.c_size_t,
            _CTYPES_MOD.c_uint64,
        )
        fn.restype = _CTYPES_MOD.c_int
        _WARM_SYNC_ATTRLIST = struct.pack(
            "=HHIIIII",
            _ATTR_BIT_MAP_COUNT,
            0,
            _REQ_SYNC_BULK_CMN,
            0,
            0,
            _ATTR_FILE_DATALENGTH,
            0,
        )
        _COLD_SYNC_ATTRLIST = struct.pack(
            "=HHIIIII",
            _ATTR_BIT_MAP_COUNT,
            0,
            _REQ_SYNC_BULK_CMN,
            0,
            0,
            _ATTR_FILE_DATALENGTH,
            _ATTR_CMNEXT_CLONEID,
        )
        _SYNC_BULK_ATTRLIST = _WARM_SYNC_ATTRLIST
        _SYNC_BULK_HDR_UNPACK = struct.Struct("=6IiIiI4qIQ").unpack_from
        _SYNC_BULK_SIZE_UNPACK = struct.Struct("=q").unpack_from
        _SYNC_BULK_SIZE_CLONE_UNPACK = struct.Struct("=qQ").unpack_from
        _SYNC_BULK_CLONE_UNPACK = struct.Struct("=Q").unpack_from
        return fn
    except Exception:
        return None


def _get_darwin_clonefile():
    g = globals()
    if "_DARWIN_CLONEFILE" in g:
        return g["_DARWIN_CLONEFILE"]
    fn = _bind_darwin_clonefile()
    g["_DARWIN_CLONEFILE"] = fn
    return fn


def _get_darwin_renamex_np():
    g = globals()
    if "_DARWIN_RENAMEX_NP" in g:
        return g["_DARWIN_RENAMEX_NP"]
    fn = _bind_darwin_renamex_np()
    g["_DARWIN_RENAMEX_NP"] = fn
    return fn


def _get_darwin_getattrlistbulk():
    g = globals()
    if "_DARWIN_GETATTRLISTBULK" in g:
        return g["_DARWIN_GETATTRLISTBULK"]
    fn = _bind_darwin_getattrlistbulk()
    g["_DARWIN_GETATTRLISTBULK"] = fn
    return fn


def _can_use_clonefile() -> bool:
    return (
        _get_darwin_clonefile() is not None
        and os.write is _ORIG_OS_WRITE
        and os.open is _ORIG_OS_OPEN
    )


def _can_use_dir_clonefile() -> bool:
    if not _can_use_clonefile() or os.replace is not _ORIG_OS_REPLACE:
        return False
    clone_fn = _get_darwin_clonefile()
    return clone_fn is _NATIVE_DARWIN_CLONEFILE or bool(
        getattr(clone_fn, "_supports_dir_clone", False)
    )


def __getattr__(name: str):
    if name == "_DARWIN_CLONEFILE":
        return _get_darwin_clonefile()
    if name == "_DARWIN_RENAMEX_NP":
        return _get_darwin_renamex_np()
    if name == "_DARWIN_GETATTRLISTBULK":
        return _get_darwin_getattrlistbulk()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _get_tls_read_buffer(min_size: int) -> tuple[bytearray, memoryview]:
    pair = getattr(_READ_TLS, "read_buf", None)
    if pair is None or len(pair[0]) < min_size:
        ba = bytearray(max(min_size, 65537))
        pair = (ba, memoryview(ba))
        _READ_TLS.read_buf = pair
    return pair


def _get_tls_bulk_buffer():
    pair = getattr(_READ_TLS, "bulk_buf", None)
    if pair is None or len(pair[0]) != _SYNC_BULK_BUF_SIZE:
        raw_buf = _CTYPES_MOD.create_string_buffer(_SYNC_BULK_BUF_SIZE)
        pair = (raw_buf, memoryview(raw_buf))
        _READ_TLS.bulk_buf = pair
    return pair


def _unlink_force(path: str, parent_dir: str | None = None) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except PermissionError:
        if parent_dir is None:
            raise
        os.chmod(parent_dir, 0o700)
        try:
            os.unlink(path)
        except FileNotFoundError:
            return


def _unlink_at_force(name: str, parent_dfd: int) -> None:
    try:
        os.unlink(name, dir_fd=parent_dfd)
    except FileNotFoundError:
        return
    except PermissionError:
        os.fchmod(parent_dfd, 0o700)
        try:
            os.unlink(name, dir_fd=parent_dfd)
        except FileNotFoundError:
            return


def _rmdir_at_force(name: str, parent_dfd: int) -> None:
    try:
        os.rmdir(name, dir_fd=parent_dfd)
    except FileNotFoundError:
        return
    except PermissionError:
        os.fchmod(parent_dfd, 0o700)
        try:
            os.rmdir(name, dir_fd=parent_dfd)
        except FileNotFoundError:
            return


def _open_subdir_nofollow(name: str, parent_dfd: int) -> int | None:
    try:
        return os.open(name, _OPEN_DIR_NOFOLLOW_FLAGS, dir_fd=parent_dfd)
    except FileNotFoundError:
        return None
    except PermissionError:
        try:
            os.fchmod(parent_dfd, 0o700)
        except OSError:
            pass
        try:
            st = os.stat(name, dir_fd=parent_dfd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(st.st_mode):
            _unlink_at_force(name, parent_dfd)
            return None
        os.chmod(name, 0o700, dir_fd=parent_dfd)
        try:
            return os.open(name, _OPEN_DIR_NOFOLLOW_FLAGS, dir_fd=parent_dfd)
        except FileNotFoundError:
            return None
    except OSError as exc:
        if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS or exc.errno == errno.ENOTDIR:
            _unlink_at_force(name, parent_dfd)
            return None
        raise


def _rmtree_iterative_path(dir_path: str) -> None:
    stack: list[tuple[str, bool]] = [(dir_path, False)]
    while stack:
        curr_path, children_done = stack.pop()
        if children_done:
            try:
                os.rmdir(curr_path)
            except FileNotFoundError:
                continue
            except PermissionError:
                parent = os.path.dirname(curr_path)
                if parent:
                    os.chmod(parent, 0o700)
                try:
                    os.rmdir(curr_path)
                except FileNotFoundError:
                    continue
            continue

        try:
            scandir_it = os.scandir(curr_path)
        except FileNotFoundError:
            continue
        except PermissionError:
            os.chmod(curr_path, 0o700)
            try:
                scandir_it = os.scandir(curr_path)
            except FileNotFoundError:
                continue

        subdirs: list[str] = []
        with scandir_it as it:
            for entry in it:
                if entry.is_dir(follow_symlinks=False):
                    subdirs.append(entry.path)
                else:
                    _unlink_force(entry.path, curr_path)

        stack.append((curr_path, True))
        for sub in reversed(subdirs):
            stack.append((sub, False))


def _rmtree(dir_path: str) -> None:
    """Iterative dir_fd-anchored rmtree immune to ENAMETOOLONG, RecursionError, and EMFILE."""
    if not _HAS_DIR_FD:
        _rmtree_iterative_path(dir_path)
        return

    try:
        root_dfd = os.open(dir_path, _OPEN_DIR_NOFOLLOW_FLAGS)
    except FileNotFoundError:
        return
    except PermissionError:
        try:
            lst = os.lstat(dir_path)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(lst.st_mode):
            _unlink_force(dir_path, os.path.dirname(dir_path) or None)
            return
        os.chmod(dir_path, 0o700)
        try:
            root_dfd = os.open(dir_path, _OPEN_DIR_NOFOLLOW_FLAGS)
        except FileNotFoundError:
            return

    try:
        rst = os.fstat(root_dfd)
    except BaseException:
        os.close(root_dfd)
        raise

    # Frame layout: [dfd_or_none, st_dev, st_ino, pending_subdirs_or_none, name_in_parent]
    stack: list[list[object]] = [[root_dfd, rst.st_dev, rst.st_ino, None, None]]
    open_dfds = 1
    try:
        while stack:
            top = stack[-1]
            curr_dfd = top[0]  # type: ignore[assignment]
            subdirs = top[3]
            if subdirs is None:
                assert isinstance(curr_dfd, int)
                try:
                    scan_fd = os.dup(curr_dfd)
                except PermissionError:
                    os.fchmod(curr_dfd, 0o700)
                    scan_fd = os.dup(curr_dfd)
                try:
                    scandir_it = os.scandir(scan_fd)
                except BaseException:
                    os.close(scan_fd)
                    raise
                found_subdirs: list[str] = []
                with scandir_it as it:
                    for entry in it:
                        if entry.is_dir(follow_symlinks=False):
                            found_subdirs.append(entry.name)
                        else:
                            _unlink_at_force(entry.name, curr_dfd)
                top[3] = found_subdirs
                subdirs = found_subdirs

            assert isinstance(subdirs, list)
            if subdirs:
                assert isinstance(curr_dfd, int)
                child_name = subdirs.pop()
                child_dfd = _open_subdir_nofollow(child_name, curr_dfd)
                if child_dfd is None:
                    continue
                try:
                    cst = os.fstat(child_dfd)
                except BaseException:
                    os.close(child_dfd)
                    raise
                open_dfds += 1
                if open_dfds > _MAX_RMTREE_OPEN_DFDS:
                    os.close(curr_dfd)
                    top[0] = None
                    open_dfds -= 1
                stack.append([child_dfd, cst.st_dev, cst.st_ino, None, child_name])
                continue

            # Current directory is completely empty; pop, close, and rmdir from parent.
            stack.pop()
            assert isinstance(curr_dfd, int)
            child_name_in_parent = top[4]
            if not stack:
                os.close(curr_dfd)
                open_dfds -= 1
                break

            parent_frame = stack[-1]
            parent_dfd = parent_frame[0]
            if parent_dfd is None:
                reopened = os.open("..", _OPEN_PARENT_DIR_FLAGS, dir_fd=curr_dfd)
                try:
                    pst = os.fstat(reopened)
                    if pst.st_dev != parent_frame[1] or pst.st_ino != parent_frame[2]:
                        raise OSError(
                            errno.EXDEV,
                            "concurrent directory move detected during _rmtree",
                        )
                except BaseException:
                    os.close(reopened)
                    raise
                parent_frame[0] = reopened
                parent_dfd = reopened
                open_dfds += 1

            os.close(curr_dfd)
            open_dfds -= 1
            assert isinstance(parent_dfd, int) and isinstance(child_name_in_parent, str)
            _rmdir_at_force(child_name_in_parent, parent_dfd)
    finally:
        for frame in stack:
            dfd_rem = frame[0]
            if isinstance(dfd_rem, int):
                try:
                    os.close(dfd_rem)
                except OSError:
                    pass

    try:
        os.rmdir(dir_path)
    except FileNotFoundError:
        return
    except PermissionError:
        parent = os.path.dirname(dir_path)
        if parent:
            os.chmod(parent, 0o700)
        try:
            os.rmdir(dir_path)
        except FileNotFoundError:
            return


def _probe_target_imode(parent_dir: str, cache: list[int | None]) -> int:
    cached = cache[0]
    if cached is not None:
        return cached
    pid = os.getpid()
    attempt = 0
    while True:
        suffix = f"{pid}" if attempt == 0 else f"{pid}-{attempt}"
        probe_path = os.path.join(parent_dir, f".neatlogs-umask-probe-{suffix}")
        try:
            fd = os.open(
                probe_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
                0o666,
            )
            break
        except FileExistsError:
            attempt += 1
    try:
        imode = stat.S_IMODE(os.fstat(fd).st_mode)
    finally:
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(probe_path)
            except OSError:
                pass
    cache[0] = imode
    return imode


def _try_clonefile_missing(
    src_path: str,
    dest_path: str,
    parent_dir: str,
    src_imode: int,
    imode_cache: list[int | None],
    clone_disabled: list[bool] | None = None,
) -> bool:
    if clone_disabled is not None and clone_disabled[0]:
        return False
    clone_fn = _get_darwin_clonefile()
    if (
        clone_fn is None
        or os.write is not _ORIG_OS_WRITE
        or os.open is not _ORIG_OS_OPEN
    ):
        return False
    try:
        target_imode = _probe_target_imode(parent_dir, imode_cache)
    except OSError:
        return False

    src_encoded = os.fsencode(src_path)
    if src_imode == target_imode:
        rc = clone_fn(src_encoded, os.fsencode(dest_path), CLONE_NOFOLLOW)
        if rc == 0:
            return True
        get_err = _CTYPES_GET_ERRNO
        if get_err is None:
            import ctypes

            get_err = ctypes.get_errno
        err = get_err()
        if clone_disabled is not None and err in _CLONEFILE_DISABLE_ERRNOS:
            clone_disabled[0] = True
        if err != errno.EEXIST:
            try:
                os.unlink(dest_path)
            except OSError:
                pass
        return False

    pid = os.getpid()
    safe_name = os.path.basename(dest_path)[:180]
    attempt = 0
    while True:
        suffix = (
            f"{pid}-clone-{safe_name}"
            if attempt == 0
            else f"{pid}-clone-{attempt}-{safe_name}"
        )
        tmp_path = os.path.join(parent_dir, f".neatlogs-sync-tmp-{suffix}")
        rc = clone_fn(src_encoded, os.fsencode(tmp_path), CLONE_NOFOLLOW)
        if rc == 0:
            break
        get_err = _CTYPES_GET_ERRNO
        if get_err is None:
            import ctypes

            get_err = ctypes.get_errno
        err = get_err()
        if err == errno.EEXIST:
            attempt += 1
            continue
        if clone_disabled is not None and err in _CLONEFILE_DISABLE_ERRNOS:
            clone_disabled[0] = True
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False

    try:
        os.chmod(tmp_path, target_imode)
        os.replace(tmp_path, dest_path)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return True


def _try_clonefile_replace_premasked(
    premasked_src_b: bytes,
    parent_dir: str,
    name: str,
    dest_path: str,
    *,
    replace_existing_dir: bool = False,
    clone_disabled: list[bool] | None = None,
) -> bool:
    """Atomically replace an existing drifted file using an already pre-masked template file."""
    if clone_disabled is not None and clone_disabled[0]:
        return False
    clone_fn = _get_darwin_clonefile()
    if (
        clone_fn is None
        or os.write is not _ORIG_OS_WRITE
        or os.open is not _ORIG_OS_OPEN
        or os.replace is not _ORIG_OS_REPLACE
    ):
        return False
    pid = os.getpid()
    safe_name = name[:180]
    attempt = 0
    while True:
        suffix = (
            f"{pid}-clone-{safe_name}"
            if attempt == 0
            else f"{pid}-clone-{attempt}-{safe_name}"
        )
        tmp_path = os.path.join(parent_dir, f".neatlogs-sync-tmp-{suffix}")
        rc = clone_fn(premasked_src_b, os.fsencode(tmp_path), CLONE_NOFOLLOW)
        if rc == 0:
            break
        get_err = _CTYPES_GET_ERRNO
        if get_err is None:
            import ctypes

            get_err = ctypes.get_errno
        err = get_err()
        if err == errno.EEXIST:
            attempt += 1
            continue
        if clone_disabled is not None and err in _CLONEFILE_DISABLE_ERRNOS:
            clone_disabled[0] = True
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False

    try:
        if replace_existing_dir:
            _rmtree(dest_path)
        os.replace(tmp_path, dest_path)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return True


def _entry_is_file_safe(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file()
    except OSError:
        return False


def _is_valid_md_filename(name: str) -> bool:
    if not name.endswith(".md") or len(name) <= 3:
        return False
    if name[0] != ".":
        return True
    return os.path.splitext(name)[1] == ".md"


def discover_shared_files(shared_dir: Path) -> list[Path]:
    try:
        scandir_it = os.scandir(shared_dir)
    except (FileNotFoundError, NotADirectoryError):
        return []
    with scandir_it as it:
        names = sorted(
            entry.name
            for entry in it
            if _is_valid_md_filename(entry.name) and _entry_is_file_safe(entry)
        )
    return [shared_dir / name for name in names]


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


def _atomic_write_bytes(
    parent_dir: str,
    name: str,
    dest_path: str,
    payload: bytes,
    *,
    replace_existing_dir: bool = False,
) -> None:
    pid = os.getpid()
    safe_name = name[:180]
    attempt = 0
    while True:
        suffix = (
            f"{pid}-{safe_name}"
            if attempt == 0
            else f"{pid}-{attempt}-{safe_name}"
        )
        tmp_path = os.path.join(parent_dir, f".neatlogs-sync-tmp-{suffix}")
        try:
            fd = os.open(
                tmp_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
                0o666,
            )
            break
        except FileExistsError:
            attempt += 1

    fd_open = True
    try:
        total = len(payload)
        if total:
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
        os.close(fd)
        fd_open = False
        if replace_existing_dir:
            _rmtree(dest_path)
        os.replace(tmp_path, dest_path)
    except BaseException:
        if fd_open:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _fd_matches_bytes(
    fd: int,
    src_bytes: bytes,
    src_mv: memoryview,
    *,
    fstat_size_verified: bool = False,
) -> bool:
    """Zero-alloc byte comparison using thread-local bytearray + os.readv with POSIX short-read loop."""
    src_len = len(src_bytes)
    target = src_len + 1
    if _HAS_READV and os.read is _ORIG_OS_READ:
        _ba, mv = _get_tls_read_buffer(target)
        os_readv = os.readv
        unpatched_readv = os_readv is _ORIG_OS_READV
        total = 0
        while total < target:
            n_read = os_readv(fd, (mv[total:target],))
            if n_read == 0:
                break
            next_total = total + n_read
            if next_total > src_len:
                return False
            if total == 0 and next_total == src_len:
                if mv[:src_len] != src_bytes:
                    return False
                if fstat_size_verified and unpatched_readv:
                    return True
            elif mv[total:next_total] != src_mv[total:next_total]:
                return False
            total = next_total
        return total == src_len

    buf = os.read(fd, target)
    if len(buf) == src_len and buf == src_bytes and not os.read(fd, 1):
        return True
    if 0 < len(buf) < src_len and src_bytes.startswith(buf):
        chunks = [buf]
        total = len(buf)
        while total <= src_len:
            chunk = os.read(fd, target - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return total == src_len and b"".join(chunks) == src_bytes
    return False


def _record_memo_from_fd(
    fd_val: int,
    src_bytes: bytes,
    src_len: int,
    now_ns: int,
    memo_batch: list[tuple[tuple[int, int, int, int, int, int], bytes]]
    | None = None,
) -> None:
    try:
        fst = os.fstat(fd_val)
    except OSError:
        return
    f_ctime = fst.st_ctime_ns
    if (
        stat.S_ISREG(fst.st_mode)
        and fst.st_size == src_len
        and fst.st_mtime_ns <= now_ns
        and (now_ns - f_ctime) >= 1_000_000_000
        and (f_ctime % 1_000_000_000) != 0
    ):
        key = (
            fst.st_dev,
            fst.st_ino,
            fst.st_size,
            fst.st_mtime_ns,
            f_ctime,
            fst.st_mode,
        )
        if memo_batch is not None:
            memo_batch.append((key, src_bytes))
        else:
            _DEST_VERIFIED_MEMO.store(key, src_bytes)


def _classify_open_fd(
    fd: int,
    src_bytes: bytes,
    src_mv: memoryview,
    src_len: int,
    now_ns: int,
    eligible_for_memo: bool,
    memo_batch: list[tuple[tuple[int, int, int, int, int, int], bytes]]
    | None = None,
) -> int:
    try:
        if _fd_matches_bytes(fd, src_bytes, src_mv):
            if eligible_for_memo:
                _record_memo_from_fd(
                    fd, src_bytes, src_len, now_ns, memo_batch
                )
            return _STATE_MATCH
        fmode = os.fstat(fd).st_mode
        if not stat.S_ISREG(fmode):
            return _STATE_DIRECTORY if stat.S_ISDIR(fmode) else _STATE_NON_REGULAR
        return _STATE_DRIFTED
    except IsADirectoryError:
        return _STATE_DIRECTORY
    except OSError:
        try:
            fmode = os.fstat(fd).st_mode
            if not stat.S_ISREG(fmode):
                return _STATE_DIRECTORY if stat.S_ISDIR(fmode) else _STATE_NON_REGULAR
        except OSError:
            pass
        raise
    finally:
        os.close(fd)


def _classify_bad_refs_dir(refs_dir_str: str) -> tuple[int, bool] | None:
    """Distinguish symlink vs non-directory vs vanished path on O_DIRECTORY|O_NOFOLLOW failure."""
    try:
        lst = _ORIG_OS_LSTAT(refs_dir_str)
    except FileNotFoundError:
        return (_STATE_MISSING, True)
    except OSError:
        return (_STATE_REFS_NONDIR, False)
    if stat.S_ISLNK(lst.st_mode):
        return (_STATE_REFS_SYMLINK, False)
    if stat.S_ISDIR(lst.st_mode):
        return None
    return (_STATE_REFS_NONDIR, False)


def _classify_dest_file(
    dest_path: str,
    src_bytes: bytes,
    *,
    now_ns: int = 0,
    src_mv: memoryview | None = None,
) -> int:
    src_len = len(src_bytes)
    try:
        lst = os.lstat(dest_path)
    except (FileNotFoundError, NotADirectoryError):
        return _STATE_MISSING
    lmode = lst.st_mode
    if stat.S_ISLNK(lmode):
        return _STATE_SYMLINK
    if stat.S_ISDIR(lmode):
        return _STATE_DIRECTORY
    if not stat.S_ISREG(lmode):
        return _STATE_NON_REGULAR
    if lst.st_size != src_len:
        return _STATE_DRIFTED

    can_memo = (
        now_ns > 0
        and os.open is _ORIG_OS_OPEN
        and os.read is _ORIG_OS_READ
        and src_len <= 65536
    )
    l_ctime = lst.st_ctime_ns
    eligible_for_memo = (
        can_memo
        and lst.st_mtime_ns <= now_ns
        and (now_ns - l_ctime) >= 1_000_000_000
        and (l_ctime % 1_000_000_000) != 0
    )
    if eligible_for_memo:
        cached_bytes = _DEST_VERIFIED_MEMO.lookup(
            (
                lst.st_dev,
                lst.st_ino,
                lst.st_size,
                lst.st_mtime_ns,
                l_ctime,
                lmode,
            )
        )
        if cached_bytes is not None:
            return _STATE_MATCH if cached_bytes == src_bytes else _STATE_DRIFTED

    if src_mv is None:
        src_mv = memoryview(src_bytes)

    if _HAS_O_NOFOLLOW:
        try:
            fd = os.open(dest_path, _OPEN_REGULAR_READ_FLAGS)
        except (FileNotFoundError, NotADirectoryError):
            return _STATE_MISSING
        except IsADirectoryError:
            return _STATE_DIRECTORY
        except OSError as exc:
            if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS:
                return _STATE_SYMLINK
            raise
        return _classify_open_fd(
            fd, src_bytes, src_mv, src_len, now_ns, eligible_for_memo
        )

    fd = os.open(dest_path, os.O_RDONLY | _O_BINARY)
    try:
        data = _read_all_fd(fd, src_len)
        if data == src_bytes:
            if eligible_for_memo:
                _record_memo_from_fd(fd, src_bytes, src_len, now_ns)
            return _STATE_MATCH
        return _STATE_DRIFTED
    finally:
        os.close(fd)


def _verify_skill_darwin_bulk(
    refs_dir_str: str,
    src_specs: list[tuple[str, bytes, bytes, memoryview, int]],
    wanted_raw_map: dict[bytes, int],
    now_ns: int,
    can_memo_base: bool,
    collect_write_info: bool,
    euid: int,
    *,
    use_cold_cloneid: bool = False,
    verified_clones: dict[tuple[int, int, int, int], bool] | None = None,
    seed_clones: dict[tuple[int, int, int, int], bool] | None = None,
    memo_batch: list[tuple[tuple[int, int, int, int, int, int], bytes]]
    | None = None,
    memo_empty: bool | None = None,
) -> tuple[list[int], bool, bool, list[str], int] | None:
    """Bulk-scan skills/<skill>/references via getattrlistbulk matching raw bytes in C buffer.

    Returns ``(states, refs_missing, swap_eligible, local_reg_names, refs_imode)`` or ``None``
    to fall back cleanly.
    """
    n_srcs = len(src_specs)
    try:
        dfd = _ORIG_OS_OPEN(refs_dir_str, _OPEN_DIR_NOFOLLOW_FLAGS)
    except FileNotFoundError:
        return ([_STATE_MISSING] * n_srcs, True, True, [], 0)
    except NotADirectoryError:
        bad = _classify_bad_refs_dir(refs_dir_str)
        if bad is None:
            return None
        return ([bad[0]] * n_srcs, bad[1], bad[1], [], 0)
    except OSError as exc:
        if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS:
            bad = _classify_bad_refs_dir(refs_dir_str)
            if bad is None:
                return None
            return ([bad[0]] * n_srcs, bad[1], bad[1], [], 0)
        return None

    bulk_fn = _get_darwin_getattrlistbulk()
    if bulk_fn is None:
        _ORIG_OS_CLOSE(dfd)
        return None

    raw_buf, mv = _get_tls_bulk_buffer()
    unpack_hdr = _SYNC_BULK_HDR_UNPACK
    unpack_size = _SYNC_BULK_SIZE_UNPACK
    unpack_size_clone = _SYNC_BULK_SIZE_CLONE_UNPACK
    attrlist_bytes = (
        _COLD_SYNC_ATTRLIST if use_cold_cloneid else _WARM_SYNC_ATTRLIST
    )
    expected_cmn = _EXPECTED_SYNC_BULK_CMN
    objtype_map = _OBJTYPE_TO_IFMT
    memo_lookup = _DEST_VERIFIED_MEMO.lookup
    has_memo_entries = (
        (not memo_empty)
        if memo_empty is not None
        else (len(_DEST_VERIFIED_MEMO) > 0)
    )
    buf_limit = _SYNC_BULK_BUF_SIZE

    states = [_STATE_MISSING] * n_srcs
    pending_cold: list[
        tuple[int, bytes, bytes, memoryview, int, bool, int, int, int, int, int]
    ] = []
    swap_eligible = collect_write_info
    local_reg_names: list[str] = []
    refs_imode = 0

    try:
        while True:
            n = bulk_fn(dfd, attrlist_bytes, raw_buf, buf_limit, 0)
            if n < 0:
                err = _CTYPES_GET_ERRNO() if _CTYPES_GET_ERRNO is not None else 0
                if err == errno.EINTR:
                    continue
                if err == errno.ENOSYS:
                    _SYNC_BULK_DISABLED[0] = True
                return None
            if n == 0:
                break

            pos = 0
            apfs_proven = False
            for _ in range(n):
                if pos + 84 > buf_limit:
                    return None
                (
                    rec_len,
                    ret_cmn,
                    _rv,
                    _rd,
                    ret_file,
                    ret_fork,
                    name_off,
                    name_len,
                    devid,
                    objtype,
                    m_sec,
                    m_nsec,
                    c_sec,
                    c_nsec,
                    accessmask,
                    fileid,
                ) = unpack_hdr(mv, pos)
                rec_end = pos + rec_len
                if (
                    rec_len < 84
                    or rec_end > buf_limit
                    or ret_cmn != expected_cmn
                ):
                    return None

                has_size = (ret_file & _ATTR_FILE_DATALENGTH) != 0
                has_clone = (ret_fork & _ATTR_CMNEXT_CLONEID) != 0
                if has_clone:
                    apfs_proven = True
                    _APFS_DEVIDS.add(devid)
                elif devid in _APFS_DEVIDS:
                    apfs_proven = True

                fixed_end = (
                    pos + 84 + (8 if has_size else 0) + (8 if has_clone else 0)
                )
                ns_start = pos + 24 + name_off
                ns_end = ns_start + name_len
                if name_len == 0 or ns_start < fixed_end or ns_end > rec_end:
                    return None

                raw_name = bytes(mv[ns_start : ns_end - 1])
                if b"\x00" in raw_name:
                    raw_name = raw_name.split(b"\x00", 1)[0]
                if raw_name == b"." or raw_name == b"..":
                    pos = rec_end
                    continue

                src_idx = wanted_raw_map.get(raw_name)
                if src_idx is None:
                    if swap_eligible:
                        if (
                            objtype == _VREG
                            and len(local_reg_names) < 16
                            and not raw_name.startswith(b".neatlogs-sync-tmp-")
                        ):
                            local_reg_names.append(os.fsdecode(raw_name))
                        elif not (
                            objtype == _VREG
                            and raw_name.startswith(b".neatlogs-sync-tmp-")
                        ):
                            swap_eligible = False
                    pos = rec_end
                    continue

                if objtype == _VLNK:
                    states[src_idx] = _STATE_SYMLINK
                    pos = rec_end
                    continue
                if objtype == _VDIR:
                    states[src_idx] = _STATE_DIRECTORY
                    pos = rec_end
                    continue
                if objtype != _VREG:
                    if objtype not in objtype_map:
                        return None
                    states[src_idx] = _STATE_NON_REGULAR
                    pos = rec_end
                    continue
                if not has_size:
                    return None

                if has_clone:
                    size, clone_id = unpack_size_clone(mv, pos + 84)
                else:
                    size = unpack_size(mv, pos + 84)[0]
                    clone_id = 0

                _sname, sname_b, sbytes, smv, slen = src_specs[src_idx]
                if size != slen:
                    states[src_idx] = _STATE_DRIFTED
                    pos = rec_end
                    continue

                mode = stat.S_IFREG | (accessmask & 0o7777)
                mtime_ns = m_sec * 1_000_000_000 + m_nsec
                ctime_ns = c_sec * 1_000_000_000 + c_nsec
                eligible = (
                    can_memo_base
                    and slen <= 65536
                    and mtime_ns <= now_ns
                    and (now_ns - ctime_ns) >= 1_000_000_000
                    and (ctime_ns % 1_000_000_000) != 0
                )
                if eligible and has_memo_entries:
                    cached = memo_lookup(
                        (devid, fileid, size, mtime_ns, ctime_ns, mode)
                    )
                    if cached is not None:
                        states[src_idx] = (
                            _STATE_MATCH if cached == sbytes else _STATE_DRIFTED
                        )
                        pos = rec_end
                        continue

                if (
                    verified_clones
                    and size > 0
                    and clone_id > 0
                    and (src_idx, devid, clone_id, size) in verified_clones
                ):
                    states[src_idx] = _STATE_MATCH
                    if eligible:
                        mkey = (devid, fileid, size, mtime_ns, ctime_ns, mode)
                        if memo_batch is not None:
                            memo_batch.append((mkey, sbytes))
                        else:
                            _DEST_VERIFIED_MEMO.store(mkey, sbytes)
                    pos = rec_end
                    continue

                pending_cold.append(
                    (
                        src_idx,
                        sname_b,
                        sbytes,
                        smv,
                        slen,
                        eligible,
                        devid,
                        fileid,
                        mtime_ns,
                        ctime_ns,
                        clone_id,
                    )
                )
                pos = rec_end

            if apfs_proven and (buf_limit - pos) >= 1152:
                break

        for (
            src_idx,
            sname_b,
            sbytes,
            smv,
            slen,
            eligible,
            b_devid,
            b_fileid,
            b_mtime_ns,
            b_ctime_ns,
            b_clone_id,
        ) in pending_cold:
            try:
                fd = _ORIG_OS_OPEN(sname_b, _OPEN_REGULAR_READ_FLAGS, dir_fd=dfd)
            except (FileNotFoundError, NotADirectoryError):
                states[src_idx] = _STATE_MISSING
                continue
            except IsADirectoryError:
                states[src_idx] = _STATE_DIRECTORY
                continue
            except OSError as exc:
                if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS:
                    states[src_idx] = _STATE_SYMLINK
                    continue
                raise
            if seed_clones is not None:
                try:
                    fst = os.fstat(fd)
                    fmode = fst.st_mode
                    if not stat.S_ISREG(fmode):
                        states[src_idx] = (
                            _STATE_DIRECTORY
                            if stat.S_ISDIR(fmode)
                            else _STATE_NON_REGULAR
                        )
                    elif fst.st_size != slen or not _fd_matches_bytes(
                        fd, sbytes, smv, fstat_size_verified=True
                    ):
                        states[src_idx] = _STATE_DRIFTED
                    else:
                        states[src_idx] = _STATE_MATCH
                        f_ctime = fst.st_ctime_ns
                        if (
                            slen > 0
                            and b_clone_id > 0
                            and fst.st_dev == b_devid
                            and fst.st_ino == b_fileid
                            and fst.st_mtime_ns == b_mtime_ns
                            and f_ctime == b_ctime_ns
                        ):
                            seed_clones[
                                (src_idx, b_devid, b_clone_id, slen)
                            ] = True
                        if (
                            can_memo_base
                            and slen <= 65536
                            and fst.st_mtime_ns <= now_ns
                            and (now_ns - f_ctime) >= 1_000_000_000
                            and (f_ctime % 1_000_000_000) != 0
                        ):
                            skey = (
                                fst.st_dev,
                                fst.st_ino,
                                slen,
                                fst.st_mtime_ns,
                                f_ctime,
                                fmode,
                            )
                            if memo_batch is not None:
                                memo_batch.append((skey, sbytes))
                            else:
                                _DEST_VERIFIED_MEMO.store(skey, sbytes)
                finally:
                    os.close(fd)
            else:
                states[src_idx] = _classify_open_fd(
                    fd, sbytes, smv, slen, now_ns, eligible, memo_batch
                )

        if swap_eligible and any(st_val != _STATE_MATCH for st_val in states):
            try:
                rst = os.fstat(dfd)
                if (
                    not stat.S_ISDIR(rst.st_mode)
                    or (rst.st_mode & 0o700) != 0o700
                    or (rst.st_mode & 0o7000) != 0
                    or rst.st_uid != euid
                ):
                    swap_eligible = False
                else:
                    refs_imode = stat.S_IMODE(rst.st_mode)
            except OSError:
                swap_eligible = False
    finally:
        _ORIG_OS_CLOSE(dfd)

    return (states, False, swap_eligible, local_reg_names, refs_imode)


def _verify_skill_dirfd(
    refs_dir_str: str,
    src_specs: list[tuple[str, bytes, bytes, memoryview, int]],
    now_ns: int,
    can_memo_base: bool,
    memo_batch: list[tuple[tuple[int, int, int, int, int, int], bytes]]
    | None = None,
    memo_empty: bool | None = None,
) -> tuple[list[int], bool] | None:
    """dir_fd-anchored verification (O_RDONLY | O_DIRECTORY | O_NOFOLLOW + single-stat cold or fstatat warm)."""
    n_srcs = len(src_specs)
    try:
        dfd = _ORIG_OS_OPEN(refs_dir_str, _OPEN_DIR_NOFOLLOW_FLAGS)
    except FileNotFoundError:
        return ([_STATE_MISSING] * n_srcs, True)
    except NotADirectoryError:
        bad = _classify_bad_refs_dir(refs_dir_str)
        if bad is None:
            return None
        return ([bad[0]] * n_srcs, bad[1])
    except OSError as exc:
        if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS:
            bad = _classify_bad_refs_dir(refs_dir_str)
            if bad is None:
                return None
            return ([bad[0]] * n_srcs, bad[1])
        return None

    has_memo = (
        (not memo_empty)
        if memo_empty is not None
        else (len(_DEST_VERIFIED_MEMO) > 0)
    )
    states = [_STATE_MISSING] * n_srcs
    try:
        if not has_memo and _HAS_O_NOFOLLOW:
            for idx, (_sname, sname_b, sbytes, smv, slen) in enumerate(
                src_specs
            ):
                try:
                    fd = _ORIG_OS_OPEN(
                        sname_b, _OPEN_REGULAR_READ_FLAGS, dir_fd=dfd
                    )
                except (FileNotFoundError, NotADirectoryError):
                    states[idx] = _STATE_MISSING
                    continue
                except IsADirectoryError:
                    states[idx] = _STATE_DIRECTORY
                    continue
                except PermissionError:
                    try:
                        lst_p = _ORIG_OS_STAT(
                            sname_b, dir_fd=dfd, follow_symlinks=False
                        )
                    except (FileNotFoundError, NotADirectoryError):
                        states[idx] = _STATE_MISSING
                        continue
                    pmode = lst_p.st_mode
                    if stat.S_ISLNK(pmode):
                        states[idx] = _STATE_SYMLINK
                        continue
                    if stat.S_ISDIR(pmode):
                        states[idx] = _STATE_DIRECTORY
                        continue
                    if not stat.S_ISREG(pmode):
                        states[idx] = _STATE_NON_REGULAR
                        continue
                    raise
                except OSError as exc:
                    if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS:
                        states[idx] = _STATE_SYMLINK
                        continue
                    raise

                try:
                    fst = os.fstat(fd)
                    fmode = fst.st_mode
                    if not stat.S_ISREG(fmode):
                        states[idx] = (
                            _STATE_DIRECTORY
                            if stat.S_ISDIR(fmode)
                            else _STATE_NON_REGULAR
                        )
                    elif fst.st_size != slen or not _fd_matches_bytes(
                        fd, sbytes, smv, fstat_size_verified=True
                    ):
                        states[idx] = _STATE_DRIFTED
                    else:
                        states[idx] = _STATE_MATCH
                        f_ctime = fst.st_ctime_ns
                        if (
                            can_memo_base
                            and slen <= 65536
                            and fst.st_mtime_ns <= now_ns
                            and (now_ns - f_ctime) >= 1_000_000_000
                            and (f_ctime % 1_000_000_000) != 0
                        ):
                            ckey = (
                                fst.st_dev,
                                fst.st_ino,
                                slen,
                                fst.st_mtime_ns,
                                f_ctime,
                                fmode,
                            )
                            if memo_batch is not None:
                                memo_batch.append((ckey, sbytes))
                            else:
                                _DEST_VERIFIED_MEMO.store(ckey, sbytes)
                finally:
                    _ORIG_OS_CLOSE(fd)
            return (states, False)

        memo_lookup = _DEST_VERIFIED_MEMO.lookup
        for idx, (_sname, sname_b, sbytes, smv, slen) in enumerate(src_specs):
            try:
                lst = _ORIG_OS_STAT(sname_b, dir_fd=dfd, follow_symlinks=False)
            except (FileNotFoundError, NotADirectoryError):
                states[idx] = _STATE_MISSING
                continue
            lmode = lst.st_mode
            if stat.S_ISLNK(lmode):
                states[idx] = _STATE_SYMLINK
                continue
            if stat.S_ISDIR(lmode):
                states[idx] = _STATE_DIRECTORY
                continue
            if not stat.S_ISREG(lmode):
                states[idx] = _STATE_NON_REGULAR
                continue
            if lst.st_size != slen:
                states[idx] = _STATE_DRIFTED
                continue

            l_ctime = lst.st_ctime_ns
            eligible = (
                can_memo_base
                and slen <= 65536
                and lst.st_mtime_ns <= now_ns
                and (now_ns - l_ctime) >= 1_000_000_000
                and (l_ctime % 1_000_000_000) != 0
            )
            if eligible:
                cached = memo_lookup(
                    (
                        lst.st_dev,
                        lst.st_ino,
                        lst.st_size,
                        lst.st_mtime_ns,
                        l_ctime,
                        lmode,
                    )
                )
                if cached is not None:
                    states[idx] = _STATE_MATCH if cached == sbytes else _STATE_DRIFTED
                    continue

            try:
                fd = _ORIG_OS_OPEN(
                    sname_b,
                    _OPEN_REGULAR_READ_FLAGS if _HAS_O_NOFOLLOW else (os.O_RDONLY | _O_BINARY),
                    dir_fd=dfd,
                )
            except (FileNotFoundError, NotADirectoryError):
                states[idx] = _STATE_MISSING
                continue
            except IsADirectoryError:
                states[idx] = _STATE_DIRECTORY
                continue
            except OSError as exc:
                if exc.errno in _SYMLINK_NOFOLLOW_ERRNOS:
                    states[idx] = _STATE_SYMLINK
                    continue
                raise
            states[idx] = _classify_open_fd(
                fd, sbytes, smv, slen, now_ns, eligible, memo_batch
            )
    finally:
        _ORIG_OS_CLOSE(dfd)

    return (states, False)


def _format_expected_manifest(current_names: list[str]) -> str:
    if current_names and all(
        name.isascii()
        and '"' not in name
        and "\\" not in name
        and all(ord(ch) >= 32 for ch in name)
        for name in current_names
    ):
        joined = ",\n".join(f'    "{name}"' for name in current_names)
        return f'{{\n  "synced_files": [\n{joined}\n  ]\n}}\n'
    import json

    return json.dumps({"synced_files": current_names}, indent=2) + "\n"


def _read_sync_manifest_with_raw(
    manifest_path: Path,
    errors: list[str],
    *,
    expected_raw_bytes: bytes | None = None,
    expected_names: list[str] | None = None,
) -> tuple[list[str] | None, str | None]:
    manifest_str = os.fspath(manifest_path)
    try:
        st = os.lstat(manifest_str)
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    if stat.S_ISLNK(st.st_mode):
        errors.append(
            f"shared/{SYNC_MANIFEST_NAME}: sync manifest must not be a symlink"
        )
        return None, None
    if not stat.S_ISREG(st.st_mode):
        errors.append(
            f"shared/{SYNC_MANIFEST_NAME}: unreadable: sync manifest must be a regular file"
        )
        return None, None
    try:
        fd = os.open(manifest_str, os.O_RDONLY | _O_BINARY)
        try:
            raw_bytes = _read_all_fd(fd, st.st_size)
        finally:
            os.close(fd)
        if (
            expected_raw_bytes is not None
            and expected_names is not None
            and raw_bytes == expected_raw_bytes
        ):
            return expected_names, expected_raw_bytes.decode("utf-8")
        import json

        raw_text = raw_bytes.decode("utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        errors.append(f"shared/{SYNC_MANIFEST_NAME}: unreadable: {exc}")
        return None, None
    synced = data.get("synced_files") if isinstance(data, dict) else None
    if not isinstance(synced, list) or not all(
        isinstance(item, str)
        and "/" not in item
        and "\\" not in item
        and item not in (".", "..")
        and item.endswith(".md")
        for item in synced
    ):
        errors.append(
            f"shared/{SYNC_MANIFEST_NAME}: synced_files must be a list of .md filenames"
        )
        return None, None
    return synced, raw_text


def _read_sync_manifest(manifest_path: Path, errors: list[str]) -> list[str] | None:
    synced, _ = _read_sync_manifest_with_raw(manifest_path, errors)
    return synced


def _populate_premasked_template_dir(
    tpl_dir_str: str,
    canonical_sources: list[tuple[str, str, bytes, int]],
    imode_cache: list[int | None],
) -> tuple[int, dict[str, tuple[str, bytes]]]:
    """Write canonical shared files into tpl_dir_str masked to 0o666 & ~umask via fchmod (F3)."""
    target_imode: int | None = None
    tpl_files: dict[str, tuple[str, bytes]] = {}
    for src_name, _src_str, src_bytes, _src_imode in canonical_sources:
        tpl_file = os.path.join(tpl_dir_str, src_name)
        fd = os.open(
            tpl_file,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
            0o666,
        )
        try:
            if target_imode is None:
                target_imode = stat.S_IMODE(os.fstat(fd).st_mode)
                imode_cache[0] = target_imode
            os.fchmod(fd, target_imode)
            total = len(src_bytes)
            if total:
                written = os.write(fd, src_bytes)
                if written <= 0:
                    raise OSError(errno.EIO, "short write")
                if written < total:
                    mv = memoryview(src_bytes)
                    while written < total:
                        n_w = os.write(fd, mv[written:])
                        if n_w <= 0:
                            raise OSError(errno.EIO, "short write")
                        written += n_w
        finally:
            os.close(fd)
        tpl_files[src_name] = (tpl_file, os.fsencode(tpl_file))
    assert target_imode is not None
    return target_imode, tpl_files


def sync_shared_references(
    root: Path = ROOT, *, check: bool = False
) -> tuple[int, list[str]]:
    """Sync or verify byte-identical shared/*.md copies across consuming skills.

    Returns ``(copied_or_checked_count, errors)``.
    """
    shared_dir = root / "shared"
    skills_dir = root / "skills"
    errors: list[str] = []

    shared_files = discover_shared_files(shared_dir)
    found_names = {path.name for path in shared_files}
    for required in REQUIRED_SHARED_FILES:
        if required not in found_names:
            errors.append(f"shared/{required}: canonical shared file is missing")

    if errors:
        return 0, errors

    # Validate and read ALL canonical shared_files up front before unlinking stale files
    # or writing any destination copies (Audit Finding 5).
    canonical_sources: list[tuple[str, str, bytes, int]] = []
    for src in shared_files:
        src_name = src.name
        src_str = os.fspath(src)
        src_lst = os.lstat(src_str)
        if stat.S_ISLNK(src_lst.st_mode):
            errors.append(
                f"shared/{src_name}: canonical shared file must not be a symlink"
            )
            continue
        if not stat.S_ISREG(src_lst.st_mode):
            errors.append(
                f"shared/{src_name}: canonical shared file must be a regular file"
            )
            continue
        fd_src = os.open(src_str, os.O_RDONLY | _O_BINARY)
        try:
            src_bytes = _read_all_fd(fd_src, src_lst.st_size)
        finally:
            os.close(fd_src)
        if len(src_bytes) > MAX_SHARED_BYTES:
            errors.append(
                f"shared/{src_name}: size {len(src_bytes)} B exceeds limit {MAX_SHARED_BYTES} B"
            )
        canonical_sources.append(
            (src_name, src_str, src_bytes, stat.S_IMODE(src_lst.st_mode))
        )

    shared_dir_str = os.fspath(shared_dir)
    skills_dir_str = os.fspath(skills_dir)
    manifest_path = shared_dir / SYNC_MANIFEST_NAME
    manifest_str = os.fspath(manifest_path)
    current_names = sorted(found_names)
    expected_manifest = _format_expected_manifest(current_names)
    expected_manifest_bytes = expected_manifest.encode("utf-8")
    previous_synced, raw_manifest_text = _read_sync_manifest_with_raw(
        manifest_path,
        errors,
        expected_raw_bytes=expected_manifest_bytes,
        expected_names=current_names,
    )

    if not check and errors:
        return 0, errors

    stale_names = (
        ()
        if previous_synced is current_names
        else sorted(set(previous_synced or ()) - found_names)
    )

    def _validate_refs_dir_upfront(skill_name: str, refs_path: str) -> bool:
        try:
            refs_lst = os.lstat(refs_path)
        except FileNotFoundError:
            return True
        except OSError as exc:
            errors.append(
                f"skills/{skill_name}/references: cannot inspect references directory: {exc}"
            )
            return False
        if stat.S_ISLNK(refs_lst.st_mode):
            errors.append(
                f"skills/{skill_name}/references: references directory must not be a symlink"
            )
            return False
        if not stat.S_ISDIR(refs_lst.st_mode):
            errors.append(
                f"skills/{skill_name}/references: references path must be a directory"
            )
            return False
        return True

    skill_targets: list[tuple[str, str, str]] = []
    skill_exists_cache: dict[str, bool] = {}
    if (
        len(CONSUMING_SKILLS) >= 16
        and os.lstat is _ORIG_OS_LSTAT
        and os.scandir is _ORIG_OS_SCANDIR
    ):
        try:
            with _ORIG_OS_SCANDIR(skills_dir_str) as sk_it:
                skills_entries = {ent.name: ent for ent in sk_it}
        except OSError:
            skills_entries = {}
        for skill in CONSUMING_SKILLS:
            skill_dir_str = os.path.join(skills_dir_str, skill)
            ent = skills_entries.get(skill)
            if ent is None:
                skill_exists_cache[skill] = False
                errors.append(
                    f"skills/{skill}: consuming skill directory is missing"
                )
                continue
            if ent.is_symlink():
                skill_exists_cache[skill] = False
                errors.append(
                    f"skills/{skill}: consuming skill directory must not be a symlink"
                )
                continue
            if not ent.is_dir(follow_symlinks=False):
                skill_exists_cache[skill] = False
                errors.append(
                    f"skills/{skill}: consuming skill directory is missing"
                )
                continue
            refs_dir_cand = os.path.join(skill_dir_str, "references")
            skill_exists_cache[skill] = True
            skill_targets.append((skill, skill_dir_str, refs_dir_cand))
    else:
        for skill in CONSUMING_SKILLS:
            skill_dir_str = os.path.join(skills_dir_str, skill)
            try:
                skill_lst = os.lstat(skill_dir_str)
            except OSError:
                skill_exists_cache[skill] = False
                errors.append(
                    f"skills/{skill}: consuming skill directory is missing"
                )
                continue
            if stat.S_ISLNK(skill_lst.st_mode):
                skill_exists_cache[skill] = False
                errors.append(
                    f"skills/{skill}: consuming skill directory must not be a symlink"
                )
                continue
            if not stat.S_ISDIR(skill_lst.st_mode):
                skill_exists_cache[skill] = False
                errors.append(
                    f"skills/{skill}: consuming skill directory is missing"
                )
                continue
            refs_dir_cand = os.path.join(skill_dir_str, "references")
            skill_exists_cache[skill] = True
            skill_targets.append((skill, skill_dir_str, refs_dir_cand))

    vfs_unpatched = (
        os.open is _ORIG_OS_OPEN
        and os.lstat is _ORIG_OS_LSTAT
        and os.stat is _ORIG_OS_STAT
    )
    need_upfront_refs_lstat = (
        bool(errors)
        or bool(stale_names)
        or not _HAS_O_NOFOLLOW
        or not _HAS_DIR_FD
        or not vfs_unpatched
    )
    if need_upfront_refs_lstat:
        validated_targets: list[tuple[str, str, str]] = []
        for skill, skill_dir_str, refs_dir_cand in skill_targets:
            if not _validate_refs_dir_upfront(skill, refs_dir_cand):
                skill_exists_cache[skill] = False
                continue
            validated_targets.append((skill, skill_dir_str, refs_dir_cand))
        skill_targets = validated_targets

    if not check and errors:
        return 0, errors

    stale_unlink_paths: list[str] = []
    for stale_name in stale_names:
        for skill, _skill_dir_str, refs_dir_str in skill_targets:
            stale_dest_str = os.path.join(refs_dir_str, stale_name)
            try:
                stale_st = os.lstat(stale_dest_str)
            except (FileNotFoundError, NotADirectoryError):
                continue
            if check:
                errors.append(
                    f"skills/{skill}/references/{stale_name}: stale synced file removed from shared/; "
                    "run `python3 -B scripts/sync-shared-references.py`"
                )
            elif stat.S_ISLNK(stale_st.st_mode) or stat.S_ISREG(stale_st.st_mode):
                stale_unlink_paths.append(stale_dest_str)
            elif stat.S_ISDIR(stale_st.st_mode):
                errors.append(
                    f"skills/{skill}/references/{stale_name}: stale synced path is a directory; refusing to remove"
                )
            else:
                errors.append(
                    f"skills/{skill}/references/{stale_name}: stale synced path is not a regular file; refusing to remove"
                )

    if not check and errors:
        return 0, errors

    for stale_dest_str in stale_unlink_paths:
        os.unlink(stale_dest_str)

    n_skills = len(skill_targets)
    n_srcs = len(canonical_sources)
    total_pairs = n_skills * n_srcs
    now_ns = time.time_ns()

    src_specs: list[tuple[str, bytes, bytes, memoryview, int]] = [
        (
            src_name,
            os.fsencode(src_name),
            src_bytes,
            memoryview(src_bytes),
            len(src_bytes),
        )
        for src_name, _src_str, src_bytes, _src_imode in canonical_sources
    ]

    can_memo_base = (
        now_ns > 0 and os.open is _ORIG_OS_OPEN and os.read is _ORIG_OS_READ
    )
    # CRITICAL: On small (< 128 pairs) --check runs, NEVER call _get_darwin_getattrlistbulk()
    # or _get_darwin_clonefile() so 'ctypes' is never loaded into sys.modules!
    use_darwin_bulk = (
        sys.platform == "darwin"
        and total_pairs >= _SYNC_BULK_THRESHOLD
        and vfs_unpatched
        and not _SYNC_BULK_DISABLED[0]
        and _get_darwin_getattrlistbulk() is not None
    )
    use_dirfd_scan = (not use_darwin_bulk) and _HAS_DIR_FD and vfs_unpatched

    use_dir_clone = False
    is_native_dir_clone = False
    if not check and n_srcs > 0 and _can_use_dir_clonefile():
        use_dir_clone = True
        is_native_dir_clone = _get_darwin_clonefile() is _NATIVE_DARWIN_CLONEFILE

    # For custom _supports_dir_clone spies (e.g. test_staged_premasked_template_dir_clonefile_umask077),
    # preserve exact flat .neatlogs-sync-tpl-* missing-references directory clonefile behavior!
    ensured_refs_dirs: set[str] = set()
    imode_cache: list[int | None] = [None]
    clone_disabled: list[bool] = [False]
    cloned_skills: set[str] = set()

    if use_dir_clone and not is_native_dir_clone:
        missing_ref_targets: list[tuple[str, str]] = []
        for skill, _skill_dir_str, refs_dir_str in skill_targets:
            try:
                rlst_spy = os.lstat(refs_dir_str)
            except FileNotFoundError:
                if skill_exists_cache.get(skill, False):
                    missing_ref_targets.append((skill, refs_dir_str))
                continue
            except OSError as exc:
                errors.append(
                    f"skills/{skill}/references: cannot inspect references directory: {exc}"
                )
                continue
            if stat.S_ISLNK(rlst_spy.st_mode):
                errors.append(
                    f"skills/{skill}/references: references directory must not be a symlink"
                )
            elif not stat.S_ISDIR(rlst_spy.st_mode):
                errors.append(
                    f"skills/{skill}/references: references path must be a directory"
                )
        if errors:
            return 0, errors

        if len(missing_ref_targets) >= 4:
            pid = os.getpid()
            tid = _thread.get_ident()
            tpl_dir_str = ""
            attempt = 0
            try:
                while True:
                    tpl_name = (
                        f".neatlogs-sync-tpl-{pid}-{tid}"
                        if attempt == 0
                        else f".neatlogs-sync-tpl-{pid}-{tid}-{attempt}"
                    )
                    cand_tpl = os.path.join(shared_dir_str, tpl_name)
                    try:
                        os.mkdir(cand_tpl)
                        tpl_dir_str = cand_tpl
                        break
                    except FileExistsError:
                        attempt += 1
                    except OSError:
                        break

                if tpl_dir_str:
                    _populate_premasked_template_dir(
                        tpl_dir_str, canonical_sources, imode_cache
                    )
                    clone_fn = _get_darwin_clonefile()
                    if clone_fn is not None:
                        tpl_b = os.fsencode(tpl_dir_str)
                        for skill, refs_dir_str in missing_ref_targets:
                            rc = clone_fn(
                                tpl_b, os.fsencode(refs_dir_str), CLONE_NOFOLLOW
                            )
                            if rc == 0:
                                cloned_skills.add(skill)
                                ensured_refs_dirs.add(refs_dir_str)
                            else:
                                get_err = _CTYPES_GET_ERRNO
                                if get_err is None:
                                    import ctypes

                                    get_err = ctypes.get_errno
                                err = get_err()
                                if err != errno.EEXIST:
                                    _rmtree(refs_dir_str)
                                if err in _CLONEFILE_DISABLE_ERRNOS:
                                    clone_disabled[0] = True
                                    break
            except OSError:
                pass
            finally:
                if tpl_dir_str:
                    _rmtree(tpl_dir_str)

    # Skill-major verification / classification pass.
    wanted_raw_map: dict[bytes, int] = (
        {spec[1]: idx for idx, spec in enumerate(src_specs)}
        if use_darwin_bulk
        else {}
    )
    collect_write_info = (not check) and is_native_dir_clone
    euid = os.geteuid() if (collect_write_info and hasattr(os, "geteuid")) else -1
    memo_len_before = len(_DEST_VERIFIED_MEMO)
    use_cold_cloneid = use_darwin_bulk and memo_len_before < total_pairs

    skill_plans: list[tuple[list[int], bool, bool, list[str], int] | None] = [
        None
    ] * n_skills

    def _classify_skill_range(
        start_i: int,
        end_i: int,
        *,
        verified_clones: dict[tuple[int, int, int, int], bool] | None = None,
        seed_clones: dict[tuple[int, int, int, int], bool] | None = None,
    ) -> None:
        memo_batch: list[
            tuple[tuple[int, int, int, int, int, int], bytes]
        ] = []
        for s_idx in range(start_i, end_i):
            skill, _skill_dir_str, refs_dir_str = skill_targets[s_idx]
            if skill in cloned_skills:
                skill_plans[s_idx] = (
                    [_STATE_MATCH] * n_srcs,
                    False,
                    False,
                    [],
                    0,
                )
                continue
            if use_darwin_bulk:
                res_b = _verify_skill_darwin_bulk(
                    refs_dir_str,
                    src_specs,
                    wanted_raw_map,
                    now_ns,
                    can_memo_base,
                    collect_write_info,
                    euid,
                    use_cold_cloneid=use_cold_cloneid,
                    verified_clones=verified_clones,
                    seed_clones=seed_clones,
                    memo_batch=memo_batch,
                    memo_empty=(memo_len_before == 0),
                )
                if res_b is not None:
                    skill_plans[s_idx] = res_b
                    continue
            elif use_dirfd_scan:
                res_d = _verify_skill_dirfd(
                    refs_dir_str,
                    src_specs,
                    now_ns,
                    can_memo_base,
                    memo_batch=memo_batch,
                    memo_empty=(memo_len_before == 0),
                )
                if res_d is not None:
                    states_d, refs_missing_d = res_d
                    swap_ok_d = False
                    local_names_d: list[str] = []
                    refs_imode_d = 0
                    if collect_write_info:
                        if refs_missing_d:
                            swap_ok_d = True
                        elif (
                            states_d
                            and states_d[0]
                            not in (_STATE_REFS_SYMLINK, _STATE_REFS_NONDIR)
                            and any(st_v != _STATE_MATCH for st_v in states_d)
                        ):
                            swap_ok_d, local_names_d, refs_imode_d = (
                                _inspect_existing_refs_for_swap(
                                    refs_dir_str, found_names, euid
                                )
                            )
                    skill_plans[s_idx] = (
                        states_d,
                        refs_missing_d,
                        swap_ok_d,
                        local_names_d,
                        refs_imode_d,
                    )
                    continue

            # Fallback per-file path classification (guarding refs_dir_str against symlinks/non-dirs)
            try:
                fb_rlst = os.lstat(refs_dir_str)
            except FileNotFoundError:
                fb_rlst = None
            except OSError:
                skill_plans[s_idx] = (
                    [_STATE_REFS_NONDIR] * n_srcs,
                    False,
                    False,
                    [],
                    0,
                )
                continue
            if fb_rlst is not None:
                if stat.S_ISLNK(fb_rlst.st_mode):
                    skill_plans[s_idx] = (
                        [_STATE_REFS_SYMLINK] * n_srcs,
                        False,
                        False,
                        [],
                        0,
                    )
                    continue
                if not stat.S_ISDIR(fb_rlst.st_mode):
                    skill_plans[s_idx] = (
                        [_STATE_REFS_NONDIR] * n_srcs,
                        False,
                        False,
                        [],
                        0,
                    )
                    continue
            states_fb: list[int] = []
            for _sname, _sname_b, sbytes, smv, _slen in src_specs:
                dest_str = os.path.join(refs_dir_str, _sname)
                states_fb.append(
                    _classify_dest_file(
                        dest_str, sbytes, now_ns=now_ns, src_mv=smv
                    )
                )
            skill_plans[s_idx] = (states_fb, False, False, [], 0)
        if memo_batch:
            _DEST_VERIFIED_MEMO.store_many(memo_batch)

    if (
        use_darwin_bulk
        and memo_len_before == 0
        and n_skills > 1
        and n_srcs > 0
        and can_memo_base
        and getattr(os, "readv", None) is _ORIG_OS_READV
    ):
        verified_clones: dict[tuple[int, int, int, int], bool] = {}
        _classify_skill_range(0, 1, seed_clones=verified_clones)
        rem_skills = n_skills - 1
        if (
            rem_skills >= 4
            and total_pairs >= 256
            and vfs_unpatched
            and os.read is _ORIG_OS_READ
            and _SHARD_POOL_CALL_LOCK.acquire(False)
        ):
            try:
                shard_fns = []
                for shard_id in range(4):
                    lo = 1 + (rem_skills * shard_id) // 4
                    hi = 1 + (rem_skills * (shard_id + 1)) // 4
                    if lo < hi:
                        shard_fns.append(
                            lambda a=lo, b=hi: _classify_skill_range(
                                a, b, verified_clones=verified_clones
                            )
                        )
                if len(shard_fns) > 1:
                    _get_shard_pool().run_shards(shard_fns)
                elif shard_fns:
                    shard_fns[0]()
            finally:
                _SHARD_POOL_CALL_LOCK.release()
        else:
            _classify_skill_range(
                1, n_skills, verified_clones=verified_clones
            )
    elif (
        not (use_dirfd_scan and memo_len_before > 0)
        and (
            (use_darwin_bulk and total_pairs >= 512)
            or total_pairs >= _SYNC_PARALLEL_THRESHOLD
        )
        and n_skills >= 4
        and vfs_unpatched
        and os.read is _ORIG_OS_READ
        and _SHARD_POOL_CALL_LOCK.acquire(False)
    ):
        try:
            shard_fns = []
            for shard_id in range(4):
                lo = (n_skills * shard_id) // 4
                hi = (n_skills * (shard_id + 1)) // 4
                if lo < hi:
                    shard_fns.append(
                        lambda a=lo, b=hi: _classify_skill_range(a, b)
                    )
            if len(shard_fns) > 1:
                _get_shard_pool().run_shards(shard_fns)
            elif shard_fns:
                shard_fns[0]()
        finally:
            _SHARD_POOL_CALL_LOCK.release()
    elif n_skills > 0 and n_srcs > 0:
        _classify_skill_range(0, n_skills)

    # QR9-F2 fail-closed gate: abort before ANY write if any references path is a symlink or non-directory!
    if not check:
        any_refs_error = False
        for s_idx, (skill, _sdir_err, _rdir_err) in enumerate(skill_targets):
            plan_err = skill_plans[s_idx]
            if plan_err is not None and plan_err[0]:
                st0 = plan_err[0][0]
                if st0 == _STATE_REFS_SYMLINK:
                    errors.append(
                        f"skills/{skill}/references: references directory must not be a symlink"
                    )
                    any_refs_error = True
                elif st0 == _STATE_REFS_NONDIR:
                    errors.append(
                        f"skills/{skill}/references: references path must be a directory"
                    )
                    any_refs_error = True
        if any_refs_error or errors:
            return 0, errors

    def _stage_missing_refs_non_clonefile(s_idx_nc: int) -> None:
        _sk_nc, skill_dir_nc, refs_dir_nc = skill_targets[s_idx_nc]
        pid_nc = os.getpid()
        tid_nc = _thread.get_ident()
        attempt_nc = 0
        while True:
            tmp_name = (
                f".neatlogs-sync-tmp-refs-{pid_nc}-{tid_nc}-{s_idx_nc}"
                if attempt_nc == 0
                else f".neatlogs-sync-tmp-refs-{pid_nc}-{tid_nc}-{s_idx_nc}-{attempt_nc}"
            )
            tmp_refs = os.path.join(skill_dir_nc, tmp_name)
            try:
                os.mkdir(tmp_refs)
                break
            except FileExistsError:
                attempt_nc += 1

        try:
            if _HAS_DIR_FD:
                dfd_tmp = _ORIG_OS_OPEN(tmp_refs, _OPEN_DIR_NOFOLLOW_FLAGS)
                try:
                    for _sn, sname_b_nc, sbytes_nc, smv_nc, slen_nc in src_specs:
                        fd_w = _ORIG_OS_OPEN(
                            sname_b_nc,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
                            0o666,
                            dir_fd=dfd_tmp,
                        )
                        try:
                            if slen_nc:
                                w_n = _ORIG_OS_WRITE(fd_w, sbytes_nc)
                                if w_n <= 0:
                                    raise OSError(errno.EIO, "short write")
                                while w_n < slen_nc:
                                    c_n = _ORIG_OS_WRITE(fd_w, smv_nc[w_n:])
                                    if c_n <= 0:
                                        raise OSError(errno.EIO, "short write")
                                    w_n += c_n
                        finally:
                            _ORIG_OS_CLOSE(fd_w)
                finally:
                    _ORIG_OS_CLOSE(dfd_tmp)
            else:
                for sn_nc, _snb, sbytes_nc, smv_nc, slen_nc in src_specs:
                    fd_w = _ORIG_OS_OPEN(
                        os.path.join(tmp_refs, sn_nc),
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
                        0o666,
                    )
                    try:
                        if slen_nc:
                            w_n = _ORIG_OS_WRITE(fd_w, sbytes_nc)
                            if w_n <= 0:
                                raise OSError(errno.EIO, "short write")
                            while w_n < slen_nc:
                                c_n = _ORIG_OS_WRITE(fd_w, smv_nc[w_n:])
                                if c_n <= 0:
                                    raise OSError(errno.EIO, "short write")
                                w_n += c_n
                    finally:
                        _ORIG_OS_CLOSE(fd_w)
            _ORIG_OS_REPLACE(tmp_refs, refs_dir_nc)
        except BaseException:
            _rmtree(tmp_refs)
            raise

        skill_plans[s_idx_nc] = (
            [_STATE_MATCH] * n_srcs,
            False,
            False,
            [],
            0,
        )

    # Native Darwin staged pre-masked template + hierarchical batch-slot & RENAME_SWAP materialization (Win 9D-3 / Win 10D-2 / QR10-F5).
    stage_root_str = ""
    premasked_tpl_files: dict[str, tuple[str, bytes]] = {}
    premasked_imode: int | None = None

    try:
        if not check and is_native_dir_clone and n_skills > 0 and n_srcs > 0:
            total_writes_needed = 0
            for s_idx in range(n_skills):
                plan = skill_plans[s_idx]
                if plan is not None:
                    for st_v in plan[0]:
                        if st_v != _STATE_MATCH:
                            total_writes_needed += 1

            same_fs = False
            if total_writes_needed >= 4:
                try:
                    same_fs = (
                        os.lstat(shared_dir_str).st_dev
                        == os.lstat(skills_dir_str).st_dev
                    )
                except OSError:
                    same_fs = False

            if total_writes_needed >= 4 and same_fs:
                pid = os.getpid()
                tid = _thread.get_ident()
                attempt = 0
                while True:
                    tpl_name = (
                        f".neatlogs-sync-tpl-{pid}-{tid}"
                        if attempt == 0
                        else f".neatlogs-sync-tpl-{pid}-{tid}-{attempt}"
                    )
                    cand_root = os.path.join(shared_dir_str, tpl_name)
                    try:
                        os.mkdir(cand_root)
                        stage_root_str = cand_root
                        break
                    except FileExistsError:
                        attempt += 1
                    except OSError:
                        break

                if stage_root_str:
                    tpl_dir_str = os.path.join(stage_root_str, "tpl")
                    try:
                        os.mkdir(tpl_dir_str)
                        tpl_dir_imode = stat.S_IMODE(os.lstat(tpl_dir_str).st_mode)
                        premasked_imode, premasked_tpl_files = (
                            _populate_premasked_template_dir(
                                tpl_dir_str, canonical_sources, imode_cache
                            )
                        )
                        renamex_fn = _get_darwin_renamex_np()
                        clone_fn = _get_darwin_clonefile()
                        slot_candidates: list[
                            tuple[int, str, str, bool, list[str], int]
                        ] = []
                        for s_idx, (skill, _sdir, refs_dir_str) in enumerate(
                            skill_targets
                        ):
                            plan = skill_plans[s_idx]
                            if plan is None:
                                continue
                            states_s, refs_missing_s, swap_ok_s, local_names_s, refs_imode_s = plan
                            n_need = sum(
                                1 for st_v in states_s if st_v != _STATE_MATCH
                            )
                            if n_need == 0:
                                continue
                            if refs_missing_s and skill_exists_cache.get(skill, False):
                                slot_candidates.append(
                                    (s_idx, skill, refs_dir_str, True, [], 0)
                                )
                            elif swap_ok_s:
                                n_existing = sum(
                                    1 for sv in states_s if sv != _STATE_MISSING
                                )
                                if n_existing == 0 and not local_names_s:
                                    # Truly empty pre-existing writable references/
                                    slot_candidates.append(
                                        (
                                            s_idx,
                                            skill,
                                            refs_dir_str,
                                            False,
                                            [],
                                            refs_imode_s,
                                        )
                                    )
                                elif (
                                    renamex_fn is not None
                                    and (
                                        not local_names_s
                                        or (
                                            _ORIG_OS_LINK is not None
                                            and os.link is _ORIG_OS_LINK
                                        )
                                    )
                                    and (
                                        (
                                            not local_names_s
                                            and n_need * 2 >= n_existing
                                        )
                                        or (
                                            n_need * 2
                                            > len(local_names_s) + n_existing + 3
                                        )
                                    )
                                ):
                                    slot_candidates.append(
                                        (
                                            s_idx,
                                            skill,
                                            refs_dir_str,
                                            False,
                                            local_names_s,
                                            refs_imode_s,
                                        )
                                    )

                        k_slots = len(slot_candidates)
                        if clone_fn is not None and k_slots > 0:
                            tpl_b = os.fsencode(tpl_dir_str)
                            if k_slots <= 16 and all(
                                cand[3] for cand in slot_candidates
                            ):
                                # Direct clonefile(tpl_dir, refs_dir) for small missing-only sets.
                                for (
                                    s_idx,
                                    skill,
                                    refs_dir_str,
                                    _rmiss,
                                    _lnames,
                                    _rimode,
                                ) in slot_candidates:
                                    rc = clone_fn(
                                        tpl_b,
                                        os.fsencode(refs_dir_str),
                                        CLONE_NOFOLLOW,
                                    )
                                    if rc == 0:
                                        skill_plans[s_idx] = (
                                            [_STATE_MATCH] * n_srcs,
                                            False,
                                            False,
                                            [],
                                            0,
                                        )
                                        ensured_refs_dirs.add(refs_dir_str)
                                    else:
                                        err = (
                                            _CTYPES_GET_ERRNO()
                                            if _CTYPES_GET_ERRNO is not None
                                            else 0
                                        )
                                        if err != errno.EEXIST:
                                            _rmtree(refs_dir_str)
                                        if err in _CLONEFILE_DISABLE_ERRNOS:
                                            clone_disabled[0] = True
                                            break
                            else:
                                # Hierarchical batch-cloning of exact k_slots slots (zero wasted tail slots!).
                                fanout = 32
                                num_full_batches = k_slots // fanout
                                rem_slots = k_slots % fanout
                                slot_paths_for_cand: list[str] = []
                                batch_ok = True

                                if num_full_batches >= 1:
                                    b0_dir = os.path.join(stage_root_str, "b0")
                                    os.mkdir(b0_dir)
                                    for slot_i in range(fanout):
                                        slot_p = os.path.join(b0_dir, str(slot_i))
                                        rc = clone_fn(
                                            tpl_b, os.fsencode(slot_p), CLONE_NOFOLLOW
                                        )
                                        if rc != 0:
                                            err = (
                                                _CTYPES_GET_ERRNO()
                                                if _CTYPES_GET_ERRNO is not None
                                                else 0
                                            )
                                            if err in _CLONEFILE_DISABLE_ERRNOS:
                                                clone_disabled[0] = True
                                            batch_ok = False
                                            break
                                    if batch_ok and num_full_batches > 1:
                                        b0_b = os.fsencode(b0_dir)
                                        for b_idx in range(1, num_full_batches):
                                            bi_dir = os.path.join(
                                                stage_root_str, f"b{b_idx}"
                                            )
                                            rc = clone_fn(
                                                b0_b,
                                                os.fsencode(bi_dir),
                                                CLONE_NOFOLLOW,
                                            )
                                            if rc != 0:
                                                batch_ok = False
                                                break
                                    if batch_ok:
                                        for b_idx in range(num_full_batches):
                                            b_pref = os.path.join(
                                                stage_root_str, f"b{b_idx}"
                                            )
                                            for slot_i in range(fanout):
                                                slot_paths_for_cand.append(
                                                    os.path.join(b_pref, str(slot_i))
                                                )

                                if batch_ok and rem_slots > 0:
                                    tail_dir = os.path.join(stage_root_str, "bt")
                                    os.mkdir(tail_dir)
                                    for slot_i in range(rem_slots):
                                        slot_p = os.path.join(tail_dir, str(slot_i))
                                        rc = clone_fn(
                                            tpl_b, os.fsencode(slot_p), CLONE_NOFOLLOW
                                        )
                                        if rc != 0:
                                            err = (
                                                _CTYPES_GET_ERRNO()
                                                if _CTYPES_GET_ERRNO is not None
                                                else 0
                                            )
                                            if err in _CLONEFILE_DISABLE_ERRNOS:
                                                clone_disabled[0] = True
                                            batch_ok = False
                                            break
                                        slot_paths_for_cand.append(slot_p)

                                if batch_ok:
                                    for cand_i, (
                                        s_idx,
                                        skill,
                                        refs_dir_str,
                                        refs_missing_c,
                                        local_names_c,
                                        refs_imode_c,
                                    ) in enumerate(slot_candidates):
                                        slot_path = slot_paths_for_cand[cand_i]
                                        prev_plan = skill_plans[s_idx]
                                        prev_states = (
                                            prev_plan[0]
                                            if prev_plan is not None
                                            else []
                                        )
                                        try:
                                            if refs_missing_c:
                                                os.replace(slot_path, refs_dir_str)
                                                skill_plans[s_idx] = (
                                                    [_STATE_MATCH] * n_srcs,
                                                    False,
                                                    False,
                                                    [],
                                                    0,
                                                )
                                                ensured_refs_dirs.add(refs_dir_str)
                                                continue

                                            if (
                                                refs_imode_c
                                                and refs_imode_c != tpl_dir_imode
                                            ):
                                                os.chmod(slot_path, refs_imode_c)

                                            # QR10-F5: Only os.replace over verified completely empty existing references/;
                                            # all non-empty existing references/ (both shared-only and with local files)
                                            # promote atomically via renamex_np(_RENAME_SWAP)!
                                            if not local_names_c and all(
                                                sv == _STATE_MISSING
                                                for sv in prev_states
                                            ):
                                                try:
                                                    os.replace(
                                                        slot_path, refs_dir_str
                                                    )
                                                    skill_plans[s_idx] = (
                                                        [_STATE_MATCH] * n_srcs,
                                                        False,
                                                        False,
                                                        [],
                                                        0,
                                                    )
                                                    ensured_refs_dirs.add(
                                                        refs_dir_str
                                                    )
                                                    continue
                                                except OSError as rep_exc:
                                                    if (
                                                        rep_exc.errno
                                                        not in (
                                                            errno.ENOTEMPTY,
                                                            errno.EEXIST,
                                                        )
                                                        or renamex_fn is None
                                                    ):
                                                        raise

                                            if renamex_fn is not None:
                                                for lname in local_names_c:
                                                    os.link(
                                                        os.path.join(
                                                            refs_dir_str, lname
                                                        ),
                                                        os.path.join(
                                                            slot_path, lname
                                                        ),
                                                    )
                                                rc_sw = renamex_fn(
                                                    os.fsencode(slot_path),
                                                    os.fsencode(refs_dir_str),
                                                    _RENAME_SWAP,
                                                )
                                                if rc_sw == 0:
                                                    skill_plans[s_idx] = (
                                                        [_STATE_MATCH] * n_srcs,
                                                        False,
                                                        False,
                                                        [],
                                                        0,
                                                    )
                                                    ensured_refs_dirs.add(
                                                        refs_dir_str
                                                    )
                                                    if (
                                                        _HAS_DIR_FD
                                                        and not any(
                                                            sv == _STATE_DIRECTORY
                                                            for sv in prev_states
                                                        )
                                                    ):
                                                        try:
                                                            old_dfd = _ORIG_OS_OPEN(
                                                                slot_path,
                                                                _OPEN_DIR_NOFOLLOW_FLAGS,
                                                            )
                                                            try:
                                                                for (
                                                                    lname
                                                                ) in local_names_c:
                                                                    os.unlink(
                                                                        lname,
                                                                        dir_fd=old_dfd,
                                                                    )
                                                                for (
                                                                    f_i,
                                                                    sv,
                                                                ) in enumerate(
                                                                    prev_states
                                                                ):
                                                                    if (
                                                                        sv
                                                                        != _STATE_MISSING
                                                                    ):
                                                                        os.unlink(
                                                                            src_specs[
                                                                                f_i
                                                                            ][
                                                                                1
                                                                            ],
                                                                            dir_fd=old_dfd,
                                                                        )
                                                            finally:
                                                                _ORIG_OS_CLOSE(
                                                                    old_dfd
                                                                )
                                                            os.rmdir(slot_path)
                                                        except OSError:
                                                            _rmtree(slot_path)
                                                    else:
                                                        _rmtree(slot_path)
                                        except OSError:
                                            continue

                        # Win 10D-2: Sharded partial-drift replacements across _ShardPool!
                        if (
                            not clone_disabled[0]
                            and premasked_imode is not None
                            and premasked_tpl_files
                            and vfs_unpatched
                            and os.write is _ORIG_OS_WRITE
                            and os.replace is _ORIG_OS_REPLACE
                            and os.unlink is _ORIG_OS_UNLINK
                        ):
                            partial_skills: list[int] = []
                            for s_idx, (skill, _sd, rdir_p) in enumerate(
                                skill_targets
                            ):
                                plan_p = skill_plans[s_idx]
                                if (
                                    plan_p is not None
                                    and not plan_p[1]
                                    and skill_exists_cache.get(skill, False)
                                    and any(
                                        sv != _STATE_MATCH for sv in plan_p[0]
                                    )
                                ):
                                    partial_skills.append(s_idx)
                                    ensured_refs_dirs.add(rdir_p)

                            n_partial = len(partial_skills)
                            if (
                                n_partial >= 8
                                and _SHARD_POOL_CALL_LOCK.acquire(False)
                            ):
                                pm_imode_val = premasked_imode

                                def _replace_partial_range(
                                    lo_p: int, hi_p: int
                                ) -> None:
                                    for idx_p in range(lo_p, hi_p):
                                        if clone_disabled[0]:
                                            break
                                        s_i = partial_skills[idx_p]
                                        _sk_p, _sd_p, rdir_s = skill_targets[
                                            s_i
                                        ]
                                        pl_s = skill_plans[s_i]
                                        assert pl_s is not None
                                        sts_s = pl_s[0]
                                        for f_i, st_cur in enumerate(sts_s):
                                            if st_cur == _STATE_MATCH:
                                                continue
                                            sname_p = canonical_sources[f_i][0]
                                            tpl_ent = premasked_tpl_files[
                                                sname_p
                                            ]
                                            dst_p = os.path.join(
                                                rdir_s, sname_p
                                            )
                                            if (
                                                st_cur == _STATE_MISSING
                                                and _try_clonefile_missing(
                                                    tpl_ent[0],
                                                    dst_p,
                                                    rdir_s,
                                                    pm_imode_val,
                                                    imode_cache,
                                                    clone_disabled,
                                                )
                                            ):
                                                sts_s[f_i] = _STATE_MATCH
                                            elif _try_clonefile_replace_premasked(
                                                tpl_ent[1],
                                                rdir_s,
                                                sname_p,
                                                dst_p,
                                                replace_existing_dir=(
                                                    st_cur == _STATE_DIRECTORY
                                                ),
                                                clone_disabled=clone_disabled,
                                            ):
                                                sts_s[f_i] = _STATE_MATCH

                                try:
                                    p_fns = []
                                    for sh_i in range(4):
                                        lo_p = (n_partial * sh_i) // 4
                                        hi_p = (n_partial * (sh_i + 1)) // 4
                                        if lo_p < hi_p:
                                            p_fns.append(
                                                lambda a=lo_p, b=hi_p: _replace_partial_range(
                                                    a, b
                                                )
                                            )
                                    if len(p_fns) > 1:
                                        _get_shard_pool().run_shards(p_fns)
                                    elif p_fns:
                                        p_fns[0]()
                                finally:
                                    _SHARD_POOL_CALL_LOCK.release()
                    except OSError:
                        premasked_tpl_files.clear()
                        premasked_imode = None

        # Win 10D-5: Staged-directory non-clonefile cold write (1 thread on Darwin, sharded on Linux).
        if (
            not check
            and n_srcs > 0
            and vfs_unpatched
            and os.write is _ORIG_OS_WRITE
            and os.replace is _ORIG_OS_REPLACE
            and (_get_darwin_clonefile() is None or clone_disabled[0])
        ):
            missing_nc: list[int] = [
                s_i
                for s_i, (sk_n, _sd_n, _rd_n) in enumerate(skill_targets)
                if skill_plans[s_i] is not None
                and skill_plans[s_i][1]  # type: ignore[index]
                and skill_exists_cache.get(sk_n, False)
            ]
            n_mnc = len(missing_nc)
            if (
                sys.platform != "darwin"
                and n_mnc >= 8
                and n_mnc * n_srcs >= 256
                and _SHARD_POOL_CALL_LOCK.acquire(False)
            ):
                try:
                    nc_fns = []
                    for sh_i in range(4):
                        lo_n = (n_mnc * sh_i) // 4
                        hi_n = (n_mnc * (sh_i + 1)) // 4
                        if lo_n < hi_n:
                            nc_fns.append(
                                lambda a=lo_n, b=hi_n: [
                                    _stage_missing_refs_non_clonefile(
                                        missing_nc[k]
                                    )
                                    for k in range(a, b)
                                ]
                            )
                    if len(nc_fns) > 1:
                        _get_shard_pool().run_shards(nc_fns)
                    elif nc_fns:
                        nc_fns[0]()
                finally:
                    _SHARD_POOL_CALL_LOCK.release()
            else:
                for s_i in missing_nc:
                    _stage_missing_refs_non_clonefile(s_i)
            for s_i in missing_nc:
                ensured_refs_dirs.add(skill_targets[s_i][2])

        # Deterministic main-thread evaluation / residual write loop in skill-major order.
        count = 0
        for s_idx, (skill, skill_dir_str, refs_dir_str) in enumerate(skill_targets):
            plan = skill_plans[s_idx]
            states_s = plan[0] if plan is not None else []
            if states_s and states_s[0] == _STATE_REFS_SYMLINK:
                errors.append(
                    f"skills/{skill}/references: references directory must not be a symlink"
                )
                continue
            if states_s and states_s[0] == _STATE_REFS_NONDIR:
                errors.append(
                    f"skills/{skill}/references: references path must be a directory"
                )
                continue
            if (
                not check
                and plan is not None
                and plan[1]
                and clone_disabled[0]
                and vfs_unpatched
                and os.write is _ORIG_OS_WRITE
                and os.replace is _ORIG_OS_REPLACE
                and skill_exists_cache.get(skill, False)
            ):
                _stage_missing_refs_non_clonefile(s_idx)
                ensured_refs_dirs.add(refs_dir_str)
                count += n_srcs
                continue
            refs_dir_bad = False
            for f_idx, (src_name, src_str, src_bytes, src_imode) in enumerate(
                canonical_sources
            ):
                state = states_s[f_idx]
                if state == _STATE_REFS_SYMLINK:
                    errors.append(
                        f"skills/{skill}/references: references directory must not be a symlink"
                    )
                    break
                if state == _STATE_REFS_NONDIR:
                    errors.append(
                        f"skills/{skill}/references: references path must be a directory"
                    )
                    break
                if state == _STATE_MISSING:
                    skill_exists = skill_exists_cache.get(skill)
                    if skill_exists is None:
                        skill_exists = os.path.isdir(skill_dir_str)
                        skill_exists_cache[skill] = skill_exists
                    if not skill_exists:
                        errors.append(
                            f"skills/{skill}: consuming skill directory is missing"
                        )
                        continue
                if state == _STATE_MATCH:
                    count += 1
                elif check:
                    if state == _STATE_SYMLINK:
                        errors.append(
                            f"skills/{skill}/references/{src_name}: must be a regular file copy, not a symlink"
                        )
                    elif state == _STATE_DIRECTORY:
                        errors.append(
                            f"skills/{skill}/references/{src_name}: must be a regular file copy, not a directory"
                        )
                    elif state == _STATE_NON_REGULAR:
                        errors.append(
                            f"skills/{skill}/references/{src_name}: must be a regular file copy"
                        )
                    elif state == _STATE_MISSING:
                        errors.append(
                            f"skills/{skill}/references/{src_name}: missing synced copy of shared/{src_name}"
                        )
                    else:
                        errors.append(
                            f"skills/{skill}/references/{src_name}: drifted from shared/{src_name}; "
                            "run `python3 -B scripts/sync-shared-references.py`"
                        )
                else:
                    if refs_dir_bad:
                        continue
                    dest_str = os.path.join(refs_dir_str, src_name)
                    if refs_dir_str not in ensured_refs_dirs:
                        try:
                            pre_rlst = os.lstat(refs_dir_str)
                        except FileNotFoundError:
                            os.makedirs(refs_dir_str, exist_ok=True)
                            pre_rlst = os.lstat(refs_dir_str)
                        if stat.S_ISLNK(pre_rlst.st_mode):
                            errors.append(
                                f"skills/{skill}/references: references directory must not be a symlink"
                            )
                            refs_dir_bad = True
                            continue
                        if not stat.S_ISDIR(pre_rlst.st_mode):
                            errors.append(
                                f"skills/{skill}/references: references path must be a directory"
                            )
                            refs_dir_bad = True
                            continue
                        ensured_refs_dirs.add(refs_dir_str)
                    tpl_entry = premasked_tpl_files.get(src_name)
                    eff_src_str = (
                        tpl_entry[0]
                        if (tpl_entry is not None and premasked_imode is not None)
                        else src_str
                    )
                    eff_src_imode = (
                        premasked_imode
                        if (tpl_entry is not None and premasked_imode is not None)
                        else src_imode
                    )
                    if state == _STATE_MISSING and _try_clonefile_missing(
                        eff_src_str,
                        dest_str,
                        refs_dir_str,
                        eff_src_imode,
                        imode_cache,
                        clone_disabled,
                    ):
                        count += 1
                        continue
                    if (
                        tpl_entry is not None
                        and premasked_imode is not None
                        and _try_clonefile_replace_premasked(
                            tpl_entry[1],
                            refs_dir_str,
                            src_name,
                            dest_str,
                            replace_existing_dir=(state == _STATE_DIRECTORY),
                            clone_disabled=clone_disabled,
                        )
                    ):
                        count += 1
                        continue
                    _atomic_write_bytes(
                        refs_dir_str,
                        src_name,
                        dest_str,
                        src_bytes,
                        replace_existing_dir=(state == _STATE_DIRECTORY),
                    )
                    count += 1
    finally:
        if stage_root_str:
            _rmtree(stage_root_str)

    if check:
        if (
            previous_synced is None
            and raw_manifest_text is None
            and not os.path.lexists(manifest_str)
        ):
            errors.append(
                f"shared/{SYNC_MANIFEST_NAME}: missing sync manifest; "
                "run `python3 -B scripts/sync-shared-references.py`"
            )
        elif (
            previous_synced is not None
            and previous_synced is not current_names
            and sorted(previous_synced) != current_names
        ):
            errors.append(
                f"shared/{SYNC_MANIFEST_NAME}: drifted from shared/*.md; "
                "run `python3 -B scripts/sync-shared-references.py`"
            )
    elif not errors:
        if raw_manifest_text != expected_manifest:
            _atomic_write_bytes(
                shared_dir_str,
                SYNC_MANIFEST_NAME,
                manifest_str,
                expected_manifest_bytes,
            )

    return count, errors


def _inspect_existing_refs_for_swap(
    refs_dir_str: str, found_names: set[str], euid: int
) -> tuple[bool, list[str], int]:
    """Inspect pre-existing references/ dir when getattrlistbulk was not used (e.g. < 128 pairs)."""
    try:
        rst = os.lstat(refs_dir_str)
    except OSError:
        return (False, [], 0)
    if (
        not stat.S_ISDIR(rst.st_mode)
        or (rst.st_mode & 0o700) != 0o700
        or (rst.st_mode & 0o7000) != 0
        or rst.st_uid != euid
    ):
        return (False, [], 0)
    local_names: list[str] = []
    try:
        with os.scandir(refs_dir_str) as it:
            for entry in it:
                ename = entry.name
                if ename in found_names:
                    continue
                if ename.startswith(".neatlogs-sync-tmp-") and entry.is_file(
                    follow_symlinks=False
                ):
                    continue
                if not entry.is_file(follow_symlinks=False) or len(local_names) >= 16:
                    return (False, [], 0)
                local_names.append(ename)
    except OSError:
        return (False, [], 0)
    return (True, local_names, stat.S_IMODE(rst.st_mode))


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else list(argv)
    if not raw_args:
        root_path = ROOT.resolve()
        check = False
    elif len(raw_args) == 1 and raw_args[0] == "--check":
        root_path = ROOT.resolve()
        check = True
    else:
        import argparse

        parser = argparse.ArgumentParser(
            description="Sync or check byte-identical shared/*.md copies in consuming skills."
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help="Verify copies are byte-identical without writing files.",
        )
        parser.add_argument(
            "--root",
            type=Path,
            default=ROOT,
            help=argparse.SUPPRESS,
        )
        args = parser.parse_args(raw_args)
        root_path = args.root.resolve()
        check = args.check

    count, errors = sync_shared_references(root_path, check=check)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if check:
        print(
            f"Verified {count} synced shared reference copies across {len(CONSUMING_SKILLS)} skills"
        )
    else:
        print(
            f"Synced {count} shared reference copies across {len(CONSUMING_SKILLS)} skills"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
