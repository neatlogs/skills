"""Assemble the self-contained preview marketplace for the unified neatlogs plugin.

The unified plugin is not listed in the public marketplaces until a compatible CLI is published.
Hosts copy a plugin folder without following links that leave it, so the preview bundles real
copies of the shared skills. Usage: python scripts/build-preview-marketplace.py --out DIR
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
PLUGIN = ROOT / "plugins" / "neatlogs"
PREVIEW = ROOT / "preview"

_MARKER_NAME = ".neatlogs-preview"
_MARKER_BYTES = b"built by scripts/build-preview-marketplace.py\n"
_MARKER_FP_MAGIC = b"#fp1\n"
_MARKER_MAX_BYTES = 16_777_216
_FP_STRUCTS = None
_COPY_CHUNK_BYTES = 1_048_576
_SEP = os.sep
_O_BINARY = getattr(os, "O_BINARY", 0)
_OPEN_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_OPEN_DIR_NOFOLLOW_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_MAX_RMTREE_OPEN_DFDS = 32

_ORIG_OS_WRITE = os.write
_ORIG_OS_READ = os.read
_ORIG_OS_OPEN = os.open
_ORIG_OS_CLOSE = os.close
_ORIG_OS_SCANDIR = os.scandir
_ORIG_OS_LSTAT = os.lstat
_ORIG_OS_STAT = os.stat
_ORIG_OS_UTIME = os.utime
_ORIG_OS_REPLACE = os.replace
_ORIG_OS_UNLINK = os.unlink
_ORIG_OS_RMDIR = os.rmdir
_ORIG_OS_CHMOD = os.chmod

CLONE_NOFOLLOW = 0x0001
_HAS_COPY_FILE_RANGE = hasattr(os, "copy_file_range")
_HAS_READV = hasattr(os, "readv")
_HAS_DIR_FD = (
    os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.rmdir in os.supports_dir_fd
)

_COPY_FILE_RANGE_FALLBACK_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "EXDEV", None),
        getattr(errno, "ENOSYS", None),
        getattr(errno, "EINVAL", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "EPERM", None),
        getattr(errno, "EACCES", None),
        getattr(errno, "EBADF", None),
    )
    if code is not None
)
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
_COPY_FILE_RANGE_DISABLE_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "EXDEV", None),
        getattr(errno, "ENOSYS", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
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
# Note: _ATTR_CMN_ACCTIME is intentionally omitted to avoid kernel pack + Python unpack overhead.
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
_ATTR_DIR_ENTRYCOUNT = 0x00000002
_ATTR_FILE_DATALENGTH = 0x00000200
_ATTR_CMNEXT_CLONEID = 0x00000100
_FSOPT_NOFOLLOW = 0x00000001
_FSOPT_ATTR_CMN_EXTENDED = 0x00000020
_REQ_BULK_CMN = (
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
_EXPECTED_BULK_CMN = _REQ_BULK_CMN & ~_ATTR_CMN_ERROR
_REQ_FILE_CLONE_CMN = (
    _ATTR_CMN_RETURNED_ATTRS
    | _ATTR_CMN_DEVID
    | _ATTR_CMN_OBJTYPE
    | _ATTR_CMN_MODTIME
    | _ATTR_CMN_ACCESSMASK
    | _ATTR_CMN_FILEID
)
_BULK_BUF_SIZE = 8192
_BULK_SCAN_DISABLED: list[bool] = [False]
_WARM_PARALLEL_SKILL_THRESHOLD = 64
_APFS_DEVIDS: set[int] = set()

_DARWIN_LIBSYSTEM = False
_CTYPES_GET_ERRNO = None
_CTYPES_MOD = None
_BULK_ATTRLIST: bytes = b""
_BULK_CLONE_ATTRLIST: bytes = b""
_FILE_CLONE_ATTRLIST: bytes = b""
_BULK_HDR_UNPACK = None
_BULK_U32_UNPACK = None
_BULK_U64_UNPACK = None
_BULK_SIZE_UNPACK = None
_BULK_SIZE_CLONE_UNPACK = None
_FILE_CLONE_UNPACK = None
_WORKER_TLS = _thread._local()

# Bounded 2-generation warm pair memo fallback when os.utime is patched or EACCES/EROFS/coarse-fs
_WARM_MEMO_GEN_MAX = 32768
_WARM_MEMO_LOCK = _thread.allocate_lock()


class _TwoGenWarmPairMemo:
    """2-generation bounded set for immutable verified warm (src, dst) stat pairs."""

    __slots__ = ("_gen0", "_gen1")

    def __init__(self) -> None:
        self._gen0: set[tuple[int, ...]] = set()
        self._gen1: set[tuple[int, ...]] = set()

    def clear(self) -> None:
        with _WARM_MEMO_LOCK:
            self._gen0.clear()
            self._gen1.clear()

    def __len__(self) -> int:
        return len(self._gen0) + len(self._gen1)

    def contains(self, key: tuple[int, ...]) -> bool:
        if key in self._gen0:
            return True
        gen1 = self._gen1
        if not gen1 or key not in gen1:
            return False
        with _WARM_MEMO_LOCK:
            gen1.discard(key)
            gen0 = self._gen0
            if key not in gen0 and len(gen0) >= _WARM_MEMO_GEN_MAX:
                gen1.clear()
                gen1.update(gen0)
                gen0.clear()
            gen0.add(key)
        return True

    def add(self, key: tuple[int, ...]) -> None:
        with _WARM_MEMO_LOCK:
            gen1 = self._gen1
            if gen1:
                gen1.discard(key)
            gen0 = self._gen0
            if key not in gen0 and len(gen0) >= _WARM_MEMO_GEN_MAX:
                gen1.clear()
                gen1.update(gen0)
                gen0.clear()
            gen0.add(key)

    def add_many(self, keys: list[tuple[int, ...]]) -> None:
        if not keys:
            return
        with _WARM_MEMO_LOCK:
            gen1 = self._gen1
            gen0 = self._gen0
            if not gen1 and len(gen0) + len(keys) <= _WARM_MEMO_GEN_MAX:
                gen0.update(keys)
                return
            for key in keys:
                if gen1:
                    gen1.discard(key)
                if key not in gen0 and len(gen0) >= _WARM_MEMO_GEN_MAX:
                    gen1.clear()
                    gen1.update(gen0)
                    gen0.clear()
                gen0.add(key)


_WARM_PAIR_MEMO = _TwoGenWarmPairMemo()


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


class _BulkStat:
    """Lightweight stat carrier for changed files discovered via getattrlistbulk."""

    __slots__ = (
        "st_mode",
        "st_dev",
        "st_ino",
        "st_size",
        "st_mtime_ns",
        "st_ctime_ns",
        "st_atime_ns",
    )

    def __init__(
        self,
        st_mode: int,
        st_dev: int,
        st_ino: int,
        st_size: int,
        st_mtime_ns: int,
        st_ctime_ns: int,
        st_atime_ns: int | None = None,
    ) -> None:
        self.st_mode = st_mode
        self.st_dev = st_dev
        self.st_ino = st_ino
        self.st_size = st_size
        self.st_mtime_ns = st_mtime_ns
        self.st_ctime_ns = st_ctime_ns
        self.st_atime_ns = st_mtime_ns if st_atime_ns is None else st_atime_ns


class _ColdTransferCtx:
    """Per-build cold transfer state decoupling cross-mount vs intra-stage_dir CoW."""

    __slots__ = (
        "stage_dev",
        "cross_clone_disabled",
        "intra_clone_disabled",
        "cross_cfr_disabled",
        "intra_cfr_disabled",
        "file_donors",
        "dir_donors",
    )

    def __init__(
        self,
        stage_dev: int | None,
        cross_clone_disabled: list[bool] | None = None,
        cross_cfr_disabled: list[bool] | None = None,
    ) -> None:
        self.stage_dev = stage_dev
        self.cross_clone_disabled = (
            cross_clone_disabled if cross_clone_disabled is not None else [False]
        )
        self.intra_clone_disabled = [False]
        self.cross_cfr_disabled = (
            cross_cfr_disabled if cross_cfr_disabled is not None else [False]
        )
        self.intra_cfr_disabled = [False]
        self.file_donors: dict[tuple[int, int, int, int, int, int], str] = {}
        # dkey -> [donor_dst_dir, descendant_src_dir_keys, cached_walk_plan_or_none]
        self.dir_donors: dict[
            tuple[int, int, int, int, int, int],
            list[object],
        ] = {}


def _get_darwin_libsystem():
    global _DARWIN_LIBSYSTEM, _CTYPES_GET_ERRNO, _CTYPES_MOD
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
        return fn
    except Exception:
        return None


def _bind_darwin_getattrlistbulk():
    global _BULK_ATTRLIST, _BULK_CLONE_ATTRLIST, _FILE_CLONE_ATTRLIST
    global _BULK_HDR_UNPACK, _BULK_U32_UNPACK, _BULK_U64_UNPACK, _BULK_SIZE_UNPACK
    global _BULK_SIZE_CLONE_UNPACK, _FILE_CLONE_UNPACK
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
        _BULK_ATTRLIST = struct.pack(
            "=HHIIIII",
            _ATTR_BIT_MAP_COUNT,
            0,
            _REQ_BULK_CMN,
            0,
            _ATTR_DIR_ENTRYCOUNT,
            _ATTR_FILE_DATALENGTH,
            _ATTR_CMNEXT_CLONEID,
        )
        _BULK_CLONE_ATTRLIST = struct.pack(
            "=HHIIIII",
            _ATTR_BIT_MAP_COUNT,
            0,
            _REQ_BULK_CMN,
            0,
            0,
            _ATTR_FILE_DATALENGTH,
            _ATTR_CMNEXT_CLONEID,
        )
        _FILE_CLONE_ATTRLIST = struct.pack(
            "=HHIIIII",
            _ATTR_BIT_MAP_COUNT,
            0,
            _REQ_FILE_CLONE_CMN,
            0,
            0,
            _ATTR_FILE_DATALENGTH,
            _ATTR_CMNEXT_CLONEID,
        )
        _BULK_HDR_UNPACK = struct.Struct("=6IiIiI4qIQ").unpack_from
        _BULK_U32_UNPACK = struct.Struct("=I").unpack_from
        _BULK_U64_UNPACK = struct.Struct("=Q").unpack_from
        _BULK_SIZE_UNPACK = struct.Struct("=q").unpack_from
        _BULK_SIZE_CLONE_UNPACK = struct.Struct("=qQ").unpack_from
        _FILE_CLONE_UNPACK = struct.Struct("=6IiI2qIQqQ").unpack_from
        return fn
    except Exception:
        return None


def _bind_darwin_getattrlist():
    lib = _get_darwin_libsystem()
    if lib is None or _CTYPES_MOD is None:
        return None
    try:
        fn = lib.getattrlist
        fn.argtypes = (
            _CTYPES_MOD.c_char_p,
            _CTYPES_MOD.c_void_p,
            _CTYPES_MOD.c_void_p,
            _CTYPES_MOD.c_size_t,
            _CTYPES_MOD.c_ulong,
        )
        fn.restype = _CTYPES_MOD.c_int
        return fn
    except Exception:
        return None


def _get_darwin_getattrlist():
    g = globals()
    if "_DARWIN_GETATTRLIST" in g:
        return g["_DARWIN_GETATTRLIST"]
    fn = _bind_darwin_getattrlist()
    g["_DARWIN_GETATTRLIST"] = fn
    return fn


def _get_darwin_clonefile():
    g = globals()
    if "_DARWIN_CLONEFILE" in g:
        return g["_DARWIN_CLONEFILE"]
    fn = _bind_darwin_clonefile()
    g["_DARWIN_CLONEFILE"] = fn
    return fn


def _get_darwin_getattrlistbulk():
    g = globals()
    if "_DARWIN_GETATTRLISTBULK" in g:
        return g["_DARWIN_GETATTRLISTBULK"]
    fn = _bind_darwin_getattrlistbulk()
    g["_DARWIN_GETATTRLISTBULK"] = fn
    return fn


def __getattr__(name: str):
    if name == "_DARWIN_CLONEFILE":
        return _get_darwin_clonefile()
    if name == "_DARWIN_GETATTRLISTBULK":
        return _get_darwin_getattrlistbulk()
    if name == "_DARWIN_GETATTRLIST":
        return _get_darwin_getattrlist()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _can_use_clonefile(clone_disabled: list[bool] | None = None) -> bool:
    return (
        (clone_disabled is None or not clone_disabled[0])
        and os.write is _ORIG_OS_WRITE
        and os.open is _ORIG_OS_OPEN
        and _get_darwin_clonefile() is not None
    )


def _clonefile_syscall(
    src_path: str, dst_path: str, flags: int = CLONE_NOFOLLOW
) -> None:
    fn = _get_darwin_clonefile()
    if fn is None:
        raise OSError(
            errno.ENOTSUP, os.strerror(errno.ENOTSUP), src_path, None, dst_path
        )
    rc = fn(os.fsencode(src_path), os.fsencode(dst_path), flags)
    if rc != 0:
        get_err = _CTYPES_GET_ERRNO
        if get_err is None:
            import ctypes

            get_err = ctypes.get_errno
        err = get_err()
        raise OSError(err, os.strerror(err), src_path, None, dst_path)


def _can_use_getattrlistbulk() -> bool:
    return (
        sys.platform == "darwin"
        and not _BULK_SCAN_DISABLED[0]
        and os.scandir is _ORIG_OS_SCANDIR
        and os.lstat is _ORIG_OS_LSTAT
        and _get_darwin_getattrlistbulk() is not None
    )


def _can_parallel_warm() -> bool:
    return (
        os.open is _ORIG_OS_OPEN
        and os.close is _ORIG_OS_CLOSE
        and os.read is _ORIG_OS_READ
        and os.write is _ORIG_OS_WRITE
        and os.scandir is _ORIG_OS_SCANDIR
        and os.lstat is _ORIG_OS_LSTAT
        and os.stat is _ORIG_OS_STAT
        and os.utime is _ORIG_OS_UTIME
        and os.replace is _ORIG_OS_REPLACE
        and os.unlink is _ORIG_OS_UNLINK
    )


def _getattrlistbulk_syscall(
    fd: int, attrlist_bytes: bytes, buf, buf_size: int, options: int
) -> int:
    fn = _get_darwin_getattrlistbulk()
    if fn is None:
        return -1
    return fn(fd, attrlist_bytes, buf, buf_size, options)


def _get_bulk_buffer():
    buf_pair = getattr(_WORKER_TLS, "buf_pair", None)
    if buf_pair is None or len(buf_pair[0]) != _BULK_BUF_SIZE:
        raw_buf = _CTYPES_MOD.create_string_buffer(_BULK_BUF_SIZE)
        buf_pair = (raw_buf, memoryview(raw_buf))
        _WORKER_TLS.buf_pair = buf_pair
    return buf_pair


def _get_compare_buffers(
    min_size: int,
) -> tuple[bytearray, memoryview, bytearray, memoryview]:
    quad = getattr(_WORKER_TLS, "cmp_quad", None)
    if quad is None or len(quad[0]) < min_size:
        cap = max(min_size, 65537)
        b1 = bytearray(cap)
        b2 = bytearray(cap)
        quad = (b1, memoryview(b1), b2, memoryview(b2))
        _WORKER_TLS.cmp_quad = quad
    return quad


def _bulk_scan_dir_darwin(
    dir_path: str,
    known_empty: bool = False,
) -> dict[bytes, tuple[int, int, int, int, int, int, int, int, int]] | None:
    """Read all directory entries + lstat metadata in bulk via Darwin getattrlistbulk(2).

    Keyed by raw C filename ``bytes`` so unchanged files perform zero ``os.fsdecode`` calls.
    Returns ``None`` on any unsupported VFS, buffer overflow, or syscall error so the
    caller seamlessly falls back to ``os.scandir``.
    """
    if known_empty:
        return {}
    try:
        fd = _ORIG_OS_OPEN(dir_path, _OPEN_DIR_FLAGS)
    except OSError:
        return None

    raw_buf, mv = _get_bulk_buffer()
    unpack_hdr = _BULK_HDR_UNPACK
    unpack_u32 = _BULK_U32_UNPACK
    unpack_u64 = _BULK_U64_UNPACK
    unpack_size = _BULK_SIZE_UNPACK
    attrlist_bytes = _BULK_ATTRLIST
    expected_cmn = _EXPECTED_BULK_CMN
    objtype_map = _OBJTYPE_TO_IFMT
    buf_limit = _BULK_BUF_SIZE
    use_clone_id = _get_darwin_clonefile() is not None
    entries: dict[bytes, tuple[int, int, int, int, int, int, int, int, int]] = {}

    try:
        while True:
            n = _getattrlistbulk_syscall(
                fd, attrlist_bytes, raw_buf, buf_limit, 0
            )
            if n < 0:
                err = _CTYPES_GET_ERRNO() if _CTYPES_GET_ERRNO is not None else 0
                if err == errno.EINTR:
                    continue
                if err == errno.ENOSYS:
                    _BULK_SCAN_DISABLED[0] = True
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
                    ret_dir,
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

                off = pos + 84
                if ret_dir & _ATTR_DIR_ENTRYCOUNT:
                    entrycnt = unpack_u32(mv, off)[0]
                    off += 4
                    apfs_proven = True
                    _APFS_DEVIDS.add(devid)
                else:
                    entrycnt = -1
                    if devid in _APFS_DEVIDS:
                        apfs_proven = True

                if ret_file & _ATTR_FILE_DATALENGTH:
                    size = unpack_size(mv, off)[0]
                    off += 8
                elif objtype == _VREG:
                    return None
                else:
                    size = 0

                if ret_fork & _ATTR_CMNEXT_CLONEID:
                    if off + 8 > rec_end:
                        return None
                    clone_id = (
                        unpack_u64(mv, off)[0]
                        if (use_clone_id and objtype == _VREG and size > 0)
                        else 0
                    )
                    off += 8
                    apfs_proven = True
                    _APFS_DEVIDS.add(devid)
                else:
                    clone_id = 0

                ns_start = pos + 24 + name_off
                ns_end = ns_start + name_len
                if name_len == 0 or ns_start < off or ns_end > rec_end:
                    return None

                ifmt = objtype_map.get(objtype)
                if ifmt is None:
                    return None

                raw_name = bytes(mv[ns_start : ns_end - 1])
                if b"\x00" in raw_name:
                    raw_name = raw_name.split(b"\x00", 1)[0]
                if raw_name != b"." and raw_name != b"..":
                    entries[raw_name] = (
                        objtype,
                        ifmt | (accessmask & 0o7777),
                        devid,
                        fileid,
                        size,
                        m_sec * 1_000_000_000 + m_nsec,
                        c_sec * 1_000_000_000 + c_nsec,
                        entrycnt,
                        clone_id,
                    )
                pos = rec_end

            if apfs_proven and (buf_limit - pos) >= 1152:
                break
    finally:
        _ORIG_OS_CLOSE(fd)

    return entries


def _bulk_scan_dir_cloneids_darwin(
    dir_path: str,
) -> dict[bytes, tuple[int, int, int, int, int, int]] | None:
    """Lazily read ATTR_CMNEXT_CLONEID for regular files in dir_path on warm ctime misses."""
    if not _can_use_getattrlistbulk():
        return None
    try:
        fd = _ORIG_OS_OPEN(dir_path, _OPEN_DIR_FLAGS)
    except OSError:
        return None

    raw_buf, mv = _get_bulk_buffer()
    unpack_hdr = _BULK_HDR_UNPACK
    unpack_size_clone = _BULK_SIZE_CLONE_UNPACK
    attrlist_bytes = _BULK_CLONE_ATTRLIST
    expected_cmn = _EXPECTED_BULK_CMN
    buf_limit = _BULK_BUF_SIZE
    clones: dict[bytes, tuple[int, int, int, int, int, int]] = {}

    try:
        while True:
            n = _getattrlistbulk_syscall(
                fd, attrlist_bytes, raw_buf, buf_limit, 0
            )
            if n < 0:
                err = _CTYPES_GET_ERRNO() if _CTYPES_GET_ERRNO is not None else 0
                if err == errno.EINTR:
                    continue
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
                    _cs,
                    _cn,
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
                if not has_clone:
                    return None
                apfs_proven = True
                _APFS_DEVIDS.add(devid)
                fixed_end = pos + (100 if has_size else 92)
                ns_start = pos + 24 + name_off
                ns_end = ns_start + name_len
                if name_len == 0 or ns_start < fixed_end or ns_end > rec_end:
                    return None

                if objtype == _VREG and has_size:
                    size, clone_id = unpack_size_clone(mv, pos + 84)
                    raw_name = bytes(mv[ns_start : ns_end - 1])
                    if b"\x00" in raw_name:
                        raw_name = raw_name.split(b"\x00", 1)[0]
                    clones[raw_name] = (
                        devid,
                        fileid,
                        stat.S_IFREG | (accessmask & 0o7777),
                        size,
                        m_sec * 1_000_000_000 + m_nsec,
                        clone_id,
                    )
                pos = rec_end

            if apfs_proven and (buf_limit - pos) >= 1152:
                break
    finally:
        _ORIG_OS_CLOSE(fd)

    return clones


def _query_single_file_clone_id_darwin(
    path: str,
    exp_dev: int,
    exp_ino: int,
    exp_mode: int,
    exp_size: int,
    exp_mtime_ns: int,
    *,
    follow_symlinks: bool,
) -> int:
    if not _can_use_getattrlistbulk():
        return 0
    fn = _get_darwin_getattrlist()
    if fn is None or _CTYPES_MOD is None or _FILE_CLONE_UNPACK is None:
        return 0
    buf = getattr(_WORKER_TLS, "fclone_buf", None)
    if buf is None:
        buf = _CTYPES_MOD.create_string_buffer(96)
        _WORKER_TLS.fclone_buf = buf
    opts = _FSOPT_ATTR_CMN_EXTENDED | (
        0 if follow_symlinks else _FSOPT_NOFOLLOW
    )
    if fn(os.fsencode(path), _FILE_CLONE_ATTRLIST, buf, 96, opts) != 0:
        return 0
    (
        rec_len,
        ret_cmn,
        _rv,
        _rd,
        ret_file,
        ret_fork,
        devid,
        objtype,
        m_sec,
        m_nsec,
        accessmask,
        fileid,
        size,
        clone_id,
    ) = _FILE_CLONE_UNPACK(buf.raw, 0)
    if (
        rec_len < 76
        or ret_cmn != _REQ_FILE_CLONE_CMN
        or not (ret_file & _ATTR_FILE_DATALENGTH)
        or not (ret_fork & _ATTR_CMNEXT_CLONEID)
        or objtype != _VREG
        or devid != exp_dev
        or fileid != exp_ino
        or (stat.S_IFREG | (accessmask & 0o7777)) != exp_mode
        or size != exp_size
        or (m_sec * 1_000_000_000 + m_nsec) != exp_mtime_ns
    ):
        return 0
    return clone_id


def _write_all(fd: int, data: bytes) -> None:
    total = len(data)
    if not total:
        return
    written = os.write(fd, data)
    if written <= 0:
        raise OSError(errno.EIO, "short write")
    if written < total:
        view = memoryview(data)
        while written < total:
            chunk_n = os.write(fd, view[written:])
            if chunk_n <= 0:
                raise OSError(errno.EIO, "short write")
            written += chunk_n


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
                reopened = os.open("..", _OPEN_DIR_FLAGS, dir_fd=curr_dfd)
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


def _open_exclusive_tmp(
    parent_dir: str, prefix: str, name: str, mode: int
) -> tuple[int, str]:
    pid = os.getpid()
    safe_name = name[:180]
    attempt = 0
    while True:
        suffix = (
            f"{pid}-{safe_name}"
            if attempt == 0
            else f"{pid}-{attempt}-{safe_name}"
        )
        tmp_path = os.path.join(parent_dir, f"{prefix}{suffix}")
        try:
            fd = os.open(
                tmp_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
                mode,
            )
            return fd, tmp_path
        except FileExistsError:
            attempt += 1


def _mkdir_exclusive_tmp(
    parent_dir: str, prefix: str, name: str, mode: int = 0o755
) -> str:
    pid = os.getpid()
    safe_name = name[:180]
    attempt = 0
    while True:
        suffix = (
            f"{pid}-{safe_name}"
            if attempt == 0
            else f"{pid}-{attempt}-{safe_name}"
        )
        tmp_dir = os.path.join(parent_dir, f"{prefix}{suffix}")
        try:
            os.mkdir(tmp_dir, mode)
            return tmp_dir
        except FileExistsError:
            attempt += 1


def _apply_mode_and_mtime(
    fd_out: int, src_mode: int, src_st, unmasked: list[int]
) -> None:
    if src_mode & ~unmasked[0]:
        if src_mode & ~0o755:
            os.fchmod(fd_out, src_mode)
        else:
            actual_mode = stat.S_IMODE(os.fstat(fd_out).st_mode)
            unmasked[0] |= actual_mode
            if actual_mode != src_mode:
                os.fchmod(fd_out, src_mode)
    os.utime(fd_out, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))


def _stream_fd_bytes(fd_in: int, fd_out: int, size_hint: int) -> None:
    read_hint = (
        size_hint + 1
        if 0 < size_hint <= _COPY_CHUNK_BYTES
        else _COPY_CHUNK_BYTES
    )
    buf = os.read(fd_in, max(read_hint, 1))
    if not buf:
        return
    _write_all(fd_out, buf)
    if 0 < size_hint <= _COPY_CHUNK_BYTES and len(buf) == size_hint:
        extra = os.read(fd_in, 1)
        if not extra:
            return
        _write_all(fd_out, extra)
    while True:
        chunk = os.read(fd_in, _COPY_CHUNK_BYTES)
        if not chunk:
            break
        _write_all(fd_out, chunk)


def _copy_fd_bytes_cold(
    fd_in: int,
    fd_out: int,
    size_hint: int,
    cfr_disabled: list[bool] | None = None,
) -> None:
    if size_hint == 0:
        buf = os.read(fd_in, 1)
        if not buf:
            return
        _write_all(fd_out, buf)
        _stream_fd_bytes(fd_in, fd_out, 0)
        return
    if (
        _HAS_COPY_FILE_RANGE
        and (cfr_disabled is None or not cfr_disabled[0])
        and size_hint > 0
        and os.write is _ORIG_OS_WRITE
        and os.open is _ORIG_OS_OPEN
    ):
        remaining = size_hint
        copied_any = False
        fallback = False
        eof_proven = False
        while True:
            step = min(remaining + 1, _COPY_CHUNK_BYTES)
            try:
                written = os.copy_file_range(fd_in, fd_out, step)
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                if exc.errno in _COPY_FILE_RANGE_FALLBACK_ERRNOS:
                    if (
                        cfr_disabled is not None
                        and exc.errno in _COPY_FILE_RANGE_DISABLE_ERRNOS
                    ):
                        cfr_disabled[0] = True
                    fallback = True
                    break
                raise
            if written == 0:
                eof_proven = copied_any
                break
            copied_any = True
            if written > remaining:
                remaining = 0
                break
            remaining -= written
        if fallback:
            _stream_fd_bytes(fd_in, fd_out, remaining)
            return
        if eof_proven:
            return
        if copied_any:
            _stream_fd_bytes(fd_in, fd_out, 0)
            return
    _stream_fd_bytes(fd_in, fd_out, size_hint)


def _try_clonefile_nofollow(
    src_path: str,
    dst_path: str,
    clone_disabled: list[bool] | None = None,
) -> bool:
    if not _can_use_clonefile(clone_disabled):
        return False
    try:
        _clonefile_syscall(src_path, dst_path, CLONE_NOFOLLOW)
        return True
    except OSError as exc:
        if clone_disabled is not None and exc.errno in _CLONEFILE_DISABLE_ERRNOS:
            clone_disabled[0] = True
        if exc.errno != errno.EEXIST:
            try:
                dst_lst = os.lstat(dst_path)
            except OSError:
                dst_lst = None
            if dst_lst is not None:
                if stat.S_ISDIR(dst_lst.st_mode):
                    _rmtree(dst_path)
                else:
                    _unlink_force(dst_path, os.path.dirname(dst_path))
        return False


def _materialize_from_intra_file_donor(
    donor_dst_path: str,
    dst_path: str,
    src_st,
    unmasked: list[int],
    cold_ctx: _ColdTransferCtx,
) -> bool:
    """Clone an already-materialized file intra-stage_dir via clonefile or copy_file_range."""
    if _try_clonefile_nofollow(
        donor_dst_path, dst_path, cold_ctx.intra_clone_disabled
    ):
        return True
    if (
        _HAS_COPY_FILE_RANGE
        and not cold_ctx.intra_cfr_disabled[0]
        and os.write is _ORIG_OS_WRITE
        and os.open is _ORIG_OS_OPEN
    ):
        try:
            fd_donor = os.open(donor_dst_path, os.O_RDONLY | _O_BINARY)
        except OSError:
            return False
        try:
            src_mode = stat.S_IMODE(src_st.st_mode)
            fd_out = os.open(
                dst_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
                src_mode,
            )
            fd_out_open = True
            try:
                _copy_fd_bytes_cold(
                    fd_donor,
                    fd_out,
                    src_st.st_size,
                    cold_ctx.intra_cfr_disabled,
                )
                _apply_mode_and_mtime(fd_out, src_mode, src_st, unmasked)
                os.close(fd_out)
                fd_out_open = False
                return True
            except BaseException:
                if fd_out_open:
                    try:
                        os.close(fd_out)
                    except OSError:
                        pass
                try:
                    os.unlink(dst_path)
                except OSError:
                    pass
                raise
        finally:
            os.close(fd_donor)
    return False


def _materialize_from_intra_dir_donor(
    donor_entry: list[object],
    dst_dir: str,
    expected_dir_imode: int,
    unmasked: list[int],
    cold_ctx: _ColdTransferCtx,
) -> bool:
    """Clone an already-materialized pure-file directory intra-stage_dir."""
    donor_dst_dir = donor_entry[0]
    assert isinstance(donor_dst_dir, str)
    if _try_clonefile_nofollow(
        donor_dst_dir, dst_dir, cold_ctx.intra_clone_disabled
    ):
        return True
    if not (
        _HAS_COPY_FILE_RANGE
        and not cold_ctx.intra_cfr_disabled[0]
        and os.write is _ORIG_OS_WRITE
        and os.open is _ORIG_OS_OPEN
    ):
        return False

    # Lazily walk donor_dst_dir inside stage_dir ONCE to build an intra-stage_dir copy plan.
    walk_plan = donor_entry[2]
    sep = _SEP
    if walk_plan is None:
        rel_dirs: list[str] = []
        rel_files: list[tuple[str, str, os.stat_result]] = []
        stack_w: list[tuple[str, str]] = [(donor_dst_dir, "")]
        while stack_w:
            curr_p, rel_p = stack_w.pop()
            with os.scandir(curr_p) as it:
                for ent in it:
                    c_rel = f"{rel_p}{sep}{ent.name}" if rel_p else ent.name
                    if ent.is_dir(follow_symlinks=False):
                        rel_dirs.append(c_rel)
                        stack_w.append((ent.path, c_rel))
                    else:
                        rel_files.append(
                            (c_rel, ent.path, ent.stat(follow_symlinks=False))
                        )
        walk_plan = (rel_dirs, rel_files)
        donor_entry[2] = walk_plan

    rel_dirs, rel_files = walk_plan  # type: ignore[misc]
    os.mkdir(dst_dir, 0o755)
    try:
        if stat.S_IMODE(os.lstat(dst_dir).st_mode) != expected_dir_imode:
            os.chmod(dst_dir, expected_dir_imode)
        for rdir in rel_dirs:
            sub_p = f"{dst_dir}{sep}{rdir}"
            os.mkdir(sub_p, 0o755)
        for rfile, donor_f_path, donor_fst in rel_files:
            target_f = f"{dst_dir}{sep}{rfile}"
            if not _materialize_from_intra_file_donor(
                donor_f_path, target_f, donor_fst, unmasked, cold_ctx
            ):
                _copy_regular_cold(
                    donor_f_path,
                    target_f,
                    donor_fst,
                    unmasked,
                    cold_ctx.intra_cfr_disabled,
                )
        return True
    except BaseException:
        _rmtree(dst_dir)
        raise


def _copy_regular_cold(
    src_path: str,
    dst_path: str,
    src_st: os.stat_result | None,
    unmasked: list[int],
    cfr_disabled: list[bool] | None = None,
    cold_ctx: _ColdTransferCtx | None = None,
) -> None:
    if cold_ctx is not None and src_st is not None:
        fkey = (
            src_st.st_dev,
            src_st.st_ino,
            src_st.st_size,
            src_st.st_mtime_ns,
            src_st.st_ctime_ns,
            src_st.st_mode,
        )
        donor_dst = cold_ctx.file_donors.get(fkey)
        if donor_dst is not None and _materialize_from_intra_file_donor(
            donor_dst, dst_path, src_st, unmasked, cold_ctx
        ):
            return
    else:
        fkey = None

    fd_in = os.open(src_path, os.O_RDONLY | _O_BINARY)
    try:
        if src_st is None:
            src_st = os.fstat(fd_in)
            if not stat.S_ISREG(src_st.st_mode):
                raise SystemExit(
                    f"unsupported non-regular entry in preview source: {src_path}"
                )
            if cold_ctx is not None:
                fkey = (
                    src_st.st_dev,
                    src_st.st_ino,
                    src_st.st_size,
                    src_st.st_mtime_ns,
                    src_st.st_ctime_ns,
                    src_st.st_mode,
                )
                if src_st.st_nlink > 1:
                    donor_dst = cold_ctx.file_donors.get(fkey)
                    if (
                        donor_dst is not None
                        and _materialize_from_intra_file_donor(
                            donor_dst, dst_path, src_st, unmasked, cold_ctx
                        )
                    ):
                        return

        eff_cfr = cfr_disabled
        if (
            cold_ctx is not None
            and cold_ctx.stage_dev is not None
            and src_st.st_dev != cold_ctx.stage_dev
        ):
            # Cross-device fd pair: copy_file_range always fails EXDEV across mounts.
            eff_cfr = [True]

        src_mode = stat.S_IMODE(src_st.st_mode)
        fd_out = os.open(
            dst_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
            src_mode,
        )
        fd_out_open = True
        try:
            _copy_fd_bytes_cold(fd_in, fd_out, src_st.st_size, eff_cfr)
            _apply_mode_and_mtime(fd_out, src_mode, src_st, unmasked)
            os.close(fd_out)
            fd_out_open = False
        except BaseException:
            if fd_out_open:
                try:
                    os.close(fd_out)
                except OSError:
                    pass
            try:
                os.unlink(dst_path)
            except OSError:
                pass
            raise
    finally:
        os.close(fd_in)

    if cold_ctx is not None and fkey is not None and fkey not in cold_ctx.file_donors:
        cold_ctx.file_donors[fkey] = dst_path


def _clone_or_copy_top_regular_cold(
    src_path: str,
    dst_path: str,
    unmasked: list[int],
    clone_disabled: list[bool] | None = None,
    cfr_disabled: list[bool] | None = None,
    cold_ctx: _ColdTransferCtx | None = None,
) -> None:
    src_lst: os.stat_result | None = None
    if _can_use_clonefile(clone_disabled):
        try:
            src_lst = os.lstat(src_path)
        except OSError:
            src_lst = None
        if src_lst is not None and stat.S_ISREG(src_lst.st_mode):
            if (
                cold_ctx is None
                or cold_ctx.stage_dev is None
                or src_lst.st_dev == cold_ctx.stage_dev
            ):
                if _try_clonefile_nofollow(src_path, dst_path, clone_disabled):
                    if cold_ctx is not None:
                        fkey = (
                            src_lst.st_dev,
                            src_lst.st_ino,
                            src_lst.st_size,
                            src_lst.st_mtime_ns,
                            src_lst.st_ctime_ns,
                            src_lst.st_mode,
                        )
                        cold_ctx.file_donors.setdefault(fkey, dst_path)
                    return
    reg_st = (
        src_lst
        if (src_lst is not None and stat.S_ISREG(src_lst.st_mode))
        else None
    )
    _copy_regular_cold(
        src_path, dst_path, reg_st, unmasked, cfr_disabled, cold_ctx
    )


def _atomic_replace_regular(
    src_path: str,
    src_st,
    dst_dir: str,
    name: str,
    dst_path: str,
    replace_existing_dir: bool,
    unmasked: list[int],
) -> None:
    src_mode = stat.S_IMODE(src_st.st_mode)
    if _can_use_clonefile():
        try:
            clone_src = os.path.realpath(src_path)
        except OSError:
            clone_src = ""
        if clone_src:
            pid = os.getpid()
            safe_name = name[:180]
            tmp_clone = os.path.join(
                dst_dir, f".neatlogs-tmp-{pid}-c-{safe_name}"
            )
            attempt_c = 0
            while os.path.lexists(tmp_clone):
                attempt_c += 1
                tmp_clone = os.path.join(
                    dst_dir, f".neatlogs-tmp-{pid}-c{attempt_c}-{safe_name}"
                )
            if _try_clonefile_nofollow(clone_src, tmp_clone):
                try:
                    tst = os.lstat(tmp_clone)
                    if not stat.S_ISREG(tst.st_mode):
                        _unlink_force(tmp_clone, dst_dir)
                    else:
                        if stat.S_IMODE(tst.st_mode) != src_mode:
                            os.chmod(tmp_clone, src_mode)
                        if tst.st_mtime_ns != src_st.st_mtime_ns:
                            os.utime(
                                tmp_clone,
                                ns=(src_st.st_atime_ns, src_st.st_mtime_ns),
                            )
                        if replace_existing_dir:
                            _rmtree(dst_path)
                        os.replace(tmp_clone, dst_path)
                        return
                except BaseException:
                    try:
                        os.unlink(tmp_clone)
                    except OSError:
                        pass
                    raise

    fd_in = os.open(src_path, os.O_RDONLY | _O_BINARY)
    try:
        fd_out, tmp_path = _open_exclusive_tmp(
            dst_dir, ".neatlogs-tmp-", name, src_mode
        )
        fd_out_open = True
        try:
            _stream_fd_bytes(fd_in, fd_out, src_st.st_size)
            _apply_mode_and_mtime(fd_out, src_mode, src_st, unmasked)
            os.close(fd_out)
            fd_out_open = False
            if replace_existing_dir:
                _rmtree(dst_path)
            os.replace(tmp_path, dst_path)
        except BaseException:
            if fd_out_open:
                try:
                    os.close(fd_out)
                except OSError:
                    pass
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    finally:
        os.close(fd_in)


def _inspect_cloneable_subtree_ext(
    src_dir: str,
    ancestors: frozenset[tuple[int, int]],
    expected_dir_imode: int,
    *,
    allow_evals: bool = False,
    allow_dir_chmod: bool = False,
) -> tuple[list[tuple[str, bool]], list[str], set[tuple[int, int]]] | None:
    s_imode = stat.S_IMODE
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG
    s_islnk = stat.S_ISLNK
    sep = _SEP
    eval_paths: list[tuple[str, bool]] = []
    chmod_dirs: list[str] = []
    descendant_keys: set[tuple[int, int]] = set()
    queue: list[tuple[str, str, frozenset[tuple[int, int]]]] = [
        (src_dir, "", ancestors)
    ]
    q_idx = 0
    while q_idx < len(queue):
        curr_dir, rel_prefix, curr_ancestors = queue[q_idx]
        q_idx += 1
        pending_subdirs: list[os.DirEntry[str]] = []
        pending_unknown_dirs: list[tuple[os.DirEntry[str], os.stat_result]] = []
        with os.scandir(curr_dir) as it:
            for entry in it:
                ename = entry.name
                if ename == "evals":
                    if not allow_evals:
                        return None
                    is_eval_dir = (
                        not entry.is_symlink()
                        and entry.is_dir(follow_symlinks=False)
                    )
                    rel_eval = (
                        f"{rel_prefix}{sep}evals" if rel_prefix else "evals"
                    )
                    eval_paths.append((rel_eval, is_eval_dir))
                    continue
                if entry.is_file(follow_symlinks=False):
                    continue
                if entry.is_symlink():
                    return None
                if entry.is_dir(follow_symlinks=False):
                    pending_subdirs.append(entry)
                else:
                    st = entry.stat(follow_symlinks=False)
                    mode = st.st_mode
                    if s_islnk(mode):
                        return None
                    if s_isreg(mode):
                        continue
                    if s_isdir(mode):
                        pending_unknown_dirs.append((entry, st))
                    else:
                        raise SystemExit(
                            f"unsupported non-regular entry in preview source: {entry.path}"
                        )

        for entry in pending_subdirs:
            st = entry.stat(follow_symlinks=False)
            key = (st.st_dev, st.st_ino)
            if key in curr_ancestors:
                raise SystemExit(
                    f"symlink cycle in preview source: {entry.path}"
                )
            descendant_keys.add(key)
            ename = entry.name
            next_rel = f"{rel_prefix}{sep}{ename}" if rel_prefix else ename
            if s_imode(st.st_mode) != expected_dir_imode:
                if not allow_dir_chmod:
                    return None
                chmod_dirs.append(next_rel)
            queue.append((entry.path, next_rel, curr_ancestors | {key}))

        for entry, st in pending_unknown_dirs:
            key = (st.st_dev, st.st_ino)
            if key in curr_ancestors:
                raise SystemExit(
                    f"symlink cycle in preview source: {entry.path}"
                )
            descendant_keys.add(key)
            ename = entry.name
            next_rel = f"{rel_prefix}{sep}{ename}" if rel_prefix else ename
            if s_imode(st.st_mode) != expected_dir_imode:
                if not allow_dir_chmod:
                    return None
                chmod_dirs.append(next_rel)
            queue.append((entry.path, next_rel, curr_ancestors | {key}))
    return (eval_paths, chmod_dirs, descendant_keys)


def _inspect_cloneable_subtree(
    src_dir: str,
    ancestors: frozenset[tuple[int, int]],
    expected_dir_imode: int,
    *,
    allow_evals: bool = False,
) -> list[tuple[str, bool]] | None:
    res = _inspect_cloneable_subtree_ext(
        src_dir,
        ancestors,
        expected_dir_imode,
        allow_evals=allow_evals,
        allow_dir_chmod=False,
    )
    return res[0] if res is not None else None


def _is_pure_cloneable_subtree(
    src_dir: str,
    ancestors: frozenset[tuple[int, int]],
    expected_dir_imode: int,
) -> bool:
    return (
        _inspect_cloneable_subtree(
            src_dir, ancestors, expected_dir_imode, allow_evals=False
        )
        is not None
    )


def _prune_cloned_evals(
    dst_root: str, evals_to_prune: list[tuple[str, bool]]
) -> None:
    sep = _SEP
    for rel_eval, is_eval_dir in evals_to_prune:
        epath = f"{dst_root}{sep}{rel_eval}"
        if is_eval_dir:
            _rmtree(epath)
        else:
            _unlink_force(epath, os.path.dirname(epath))


def _apply_post_clone_dir_chmods(
    dst_root: str,
    root_needs_chmod: bool,
    rel_dirs_to_chmod: list[str],
    expected_dir_imode: int,
) -> None:
    if root_needs_chmod:
        os.chmod(dst_root, expected_dir_imode)
    sep = _SEP
    for rel_d in rel_dirs_to_chmod:
        os.chmod(f"{dst_root}{sep}{rel_d}", expected_dir_imode)


def _try_bulk_clone_donor_dir(
    src_dir: str,
    dst_dir: str,
    sym_dirs: list[tuple[str, str, os.stat_result, frozenset[tuple[int, int]]]],
    ancestors: frozenset[tuple[int, int]],
    expected_dir_imode: int,
    evals_cache: dict[
        str, tuple[list[tuple[str, bool]], list[str], set[tuple[int, int]]] | None
    ],
    clone_disabled: list[bool] | None = None,
    cold_ctx: _ColdTransferCtx | None = None,
) -> set[str] | None:
    by_parent: dict[
        str, dict[str, tuple[os.stat_result, frozenset[tuple[int, int]]]]
    ] = {}
    readlink = os.readlink
    normpath = os.path.normpath
    isabs = os.path.isabs
    dirname = os.path.dirname
    basename = os.path.basename
    sep = _SEP
    try:
        src_dir_real = os.path.realpath(src_dir)
    except OSError:
        return None

    for name, spath, sst, next_anc in sym_dirs:
        try:
            raw_link = readlink(spath)
        except OSError:
            continue
        resolved_guess = (
            normpath(raw_link)
            if isabs(raw_link)
            else normpath(f"{src_dir_real}{sep}{raw_link}")
        )
        if basename(resolved_guess) == name:
            cand_parent = dirname(resolved_guess)
            group = by_parent.get(cand_parent)
            if group is None:
                group = {}
                by_parent[cand_parent] = group
            group[name] = (sst, next_anc)

    if not by_parent:
        return None
    raw_donor_parent, wanted = max(by_parent.items(), key=lambda kv: len(kv[1]))
    if len(wanted) < 8:
        return None

    try:
        donor_parent = os.path.realpath(raw_donor_parent)
        donor_st = os.lstat(donor_parent)
    except OSError:
        return None
    if (
        not stat.S_ISDIR(donor_st.st_mode)
        or (donor_st.st_dev, donor_st.st_ino) in ancestors
    ):
        return None
    # Upfront cross-device guard: skip entire donor subtree scan when mounts differ!
    if (
        cold_ctx is not None
        and cold_ctx.stage_dev is not None
        and donor_st.st_dev != cold_ctx.stage_dev
    ):
        return None

    max_extra = max(4, len(wanted) // 4)
    matched = 0
    extra_entries: list[tuple[str, bool]] = []
    impure_wanted: list[str] = []
    evals_to_prune: list[tuple[str, bool]] = []
    dirs_to_chmod: list[str] = []
    s_imode = stat.S_IMODE
    try:
        scandir_it = os.scandir(donor_parent)
    except OSError:
        return None

    with scandir_it as it:
        for d_entry in it:
            ename = d_entry.name
            w_info = wanted.get(ename)
            if w_info is not None:
                w_st, w_anc = w_info
                if d_entry.is_symlink() or not d_entry.is_dir(
                    follow_symlinks=False
                ):
                    return None
                d_st = d_entry.stat(follow_symlinks=False)
                if d_st.st_dev != w_st.st_dev or d_st.st_ino != w_st.st_ino:
                    return None
                sub_info = _inspect_cloneable_subtree_ext(
                    d_entry.path,
                    w_anc,
                    expected_dir_imode,
                    allow_evals=True,
                    allow_dir_chmod=True,
                )
                evals_cache[d_entry.path] = sub_info
                matched += 1
                if sub_info is None:
                    impure_wanted.append(ename)
                    if (len(wanted) - len(impure_wanted)) < 8:
                        return None
                    continue
                if s_imode(d_st.st_mode) != expected_dir_imode:
                    dirs_to_chmod.append(ename)
                sub_evals, sub_chmods, _sub_desc = sub_info
                for rel_eval, is_eval_dir in sub_evals:
                    evals_to_prune.append(
                        (f"{ename}{sep}{rel_eval}", is_eval_dir)
                    )
                for rel_ch in sub_chmods:
                    dirs_to_chmod.append(f"{ename}{sep}{rel_ch}")
            else:
                if len(extra_entries) >= max_extra:
                    return None
                is_d = d_entry.is_dir(follow_symlinks=False)
                is_f = False if is_d else d_entry.is_file(follow_symlinks=False)
                is_l = False if (is_d or is_f) else d_entry.is_symlink()
                if not (is_d or is_f or is_l):
                    return None
                extra_entries.append((ename, is_d))

    if matched != len(wanted) or (len(wanted) - len(impure_wanted)) < 8:
        return None
    if not _try_clonefile_nofollow(donor_parent, dst_dir, clone_disabled):
        return None

    try:
        if s_imode(donor_st.st_mode) != expected_dir_imode:
            os.chmod(dst_dir, expected_dir_imode)
        for ename, is_d in extra_entries:
            epath = f"{dst_dir}{sep}{ename}"
            if is_d:
                _rmtree(epath)
            else:
                _unlink_force(epath, dst_dir)
        for imp_name in impure_wanted:
            _rmtree(f"{dst_dir}{sep}{imp_name}")
        if evals_to_prune:
            _prune_cloned_evals(dst_dir, evals_to_prune)
        if dirs_to_chmod:
            _apply_post_clone_dir_chmods(
                dst_dir, False, dirs_to_chmod, expected_dir_imode
            )
    except BaseException:
        _rmtree(dst_dir)
        raise

    return set(wanted) - set(impure_wanted)


def _materialize_dir_cold(
    src_dir: str,
    dst_dir: str,
    src_dir_imode: int,
    unmasked: list[int],
    ancestors: frozenset[tuple[int, int]],
    expected_dir_imode: int,
    *,
    dst_exists: bool = False,
    clone_disabled: list[bool] | None = None,
    cfr_disabled: list[bool] | None = None,
    cold_ctx: _ColdTransferCtx | None = None,
    src_dir_st: os.stat_result | None = None,
) -> tuple[bool, set[tuple[int, int]]]:
    """Materialize src_dir into dst_dir.

    Returns ``(is_pure_no_symlinks, descendant_src_dir_keys)`` so pure-file directories
    can be cached in ``cold_ctx.dir_donors`` and cloned intra-``stage_dir`` on subsequent hits.
    """
    dkey: tuple[int, int, int, int, int, int] | None = None
    if cold_ctx is not None and src_dir_st is not None and not dst_exists:
        dkey = (
            src_dir_st.st_dev,
            src_dir_st.st_ino,
            src_dir_st.st_size,
            src_dir_st.st_mtime_ns,
            src_dir_st.st_ctime_ns,
            src_dir_st.st_mode,
        )
        cached_dir = cold_ctx.dir_donors.get(dkey)
        if cached_dir is not None:
            desc_keys = cached_dir[1]
            assert isinstance(desc_keys, frozenset)
            if desc_keys & ancestors:
                raise SystemExit(
                    f"symlink cycle in preview source: {src_dir}"
                )
            if _materialize_from_intra_dir_donor(
                cached_dir, dst_dir, expected_dir_imode, unmasked, cold_ctx
            ):
                return (True, set(desc_keys))

    sep = _SEP
    os_stat = os.stat
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG
    s_imode = stat.S_IMODE

    reg_files: list[tuple[str, str, os.stat_result | None, bool]] = []
    inline_dirs: list[
        tuple[str, str, os.stat_result, int, frozenset[tuple[int, int]]]
    ] = []
    sym_dirs: list[
        tuple[str, str, os.stat_result, frozenset[tuple[int, int]]]
    ] = []
    is_pure_subtree = True
    top_eval_is_dir: bool | None = None
    n_sym_reg = 0
    descendant_dir_keys: set[tuple[int, int]] = set()

    with os.scandir(src_dir) as it:
        for entry in it:
            name = entry.name
            if name == "evals":
                top_eval_is_dir = (
                    not entry.is_symlink()
                    and entry.is_dir(follow_symlinks=False)
                )
                continue
            if entry.is_file(follow_symlinks=False):
                reg_files.append((name, entry.path, None, False))
            elif entry.is_dir(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                key = (st.st_dev, st.st_ino)
                if key in ancestors:
                    raise SystemExit(
                        f"symlink cycle in preview source: {entry.path}"
                    )
                descendant_dir_keys.add(key)
                inline_dirs.append(
                    (name, entry.path, st, s_imode(st.st_mode), ancestors | {key})
                )
            elif entry.is_symlink():
                is_pure_subtree = False
                st = os_stat(entry.path)
                mode = st.st_mode
                if s_isdir(mode):
                    key = (st.st_dev, st.st_ino)
                    if key in ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {entry.path}"
                        )
                    sym_dirs.append((name, entry.path, st, ancestors | {key}))
                elif s_isreg(mode):
                    n_sym_reg += 1
                    reg_files.append((name, entry.path, st, True))
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {entry.path}"
                    )
            else:
                st = os_stat(entry.path)
                mode = st.st_mode
                if s_isdir(mode):
                    key = (st.st_dev, st.st_ino)
                    if key in ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {entry.path}"
                        )
                    descendant_dir_keys.add(key)
                    inline_dirs.append(
                        (name, entry.path, st, s_imode(mode), ancestors | {key})
                    )
                elif s_isreg(mode):
                    reg_files.append((name, entry.path, st, False))
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {entry.path}"
                    )

    evals_cache: dict[
        str, tuple[list[tuple[str, bool]], list[str], set[tuple[int, int]]] | None
    ] = {}
    cloned_names: set[str] | None = None
    cloned_inline_names: set[str] | None = None
    cloned_plain_reg_files = False

    can_bulk_src_clone = (
        not dst_exists
        and _can_use_clonefile(clone_disabled)
        and (
            src_dir_imode >= 0
            or (src_dir_st is not None and len(inline_dirs) >= 8)
        )
        and (
            cold_ctx is None
            or cold_ctx.stage_dev is None
            or src_dir_st is None
            or src_dir_st.st_dev == cold_ctx.stage_dev
        )
    )
    total_top_syms = len(sym_dirs) + n_sym_reg
    if can_bulk_src_clone and (
        total_top_syms == 0
        or (len(inline_dirs) >= 8 and len(inline_dirs) > total_top_syms)
    ):
        impure_inline: set[str] = set()
        inline_evals_prune: list[tuple[str, bool]] = []
        inline_chmods: list[str] = []
        inline_desc_keys: set[tuple[int, int]] = set()
        if top_eval_is_dir is not None:
            inline_evals_prune.append(("evals", top_eval_is_dir))
        abort_inline_bulk = False
        for iname, idpath, _ist, id_imode, inext_anc in inline_dirs:
            sub_info_i = _inspect_cloneable_subtree_ext(
                idpath,
                inext_anc,
                expected_dir_imode,
                allow_evals=True,
                allow_dir_chmod=True,
            )
            evals_cache[idpath] = sub_info_i
            if sub_info_i is None:
                impure_inline.add(iname)
                rem_pure = len(inline_dirs) - len(impure_inline)
                if rem_pure < 8 or rem_pure <= total_top_syms:
                    abort_inline_bulk = True
                    break
                continue
            if id_imode != expected_dir_imode:
                inline_chmods.append(iname)
            s_evals, s_chmods, s_desc = sub_info_i
            inline_desc_keys.update(s_desc)
            for r_ev, is_ev_d in s_evals:
                inline_evals_prune.append((f"{iname}{sep}{r_ev}", is_ev_d))
            for r_ch in s_chmods:
                inline_chmods.append(f"{iname}{sep}{r_ch}")

        if not abort_inline_bulk:
            eff_src_dir = (
                src_dir if src_dir_imode >= 0 else os.path.realpath(src_dir)
            )
            eff_root_imode = (
                src_dir_imode
                if src_dir_imode >= 0
                else (
                    s_imode(src_dir_st.st_mode)
                    if src_dir_st is not None
                    else expected_dir_imode
                )
            )
            if total_top_syms == 0 and not impure_inline:
                if _try_clonefile_nofollow(
                    eff_src_dir, dst_dir, clone_disabled
                ):
                    descendant_dir_keys.update(inline_desc_keys)
                    try:
                        if inline_evals_prune:
                            _prune_cloned_evals(dst_dir, inline_evals_prune)
                        if (
                            eff_root_imode != expected_dir_imode
                            or inline_chmods
                        ):
                            _apply_post_clone_dir_chmods(
                                dst_dir,
                                eff_root_imode != expected_dir_imode,
                                inline_chmods,
                                expected_dir_imode,
                            )
                    except BaseException:
                        _rmtree(dst_dir)
                        raise
                    if cold_ctx is not None and dkey is not None:
                        cold_ctx.dir_donors.setdefault(
                            dkey,
                            [dst_dir, frozenset(descendant_dir_keys), None],
                        )
                    return (True, descendant_dir_keys)
            elif (len(inline_dirs) - len(impure_inline)) >= 8 and (
                len(inline_dirs) - len(impure_inline)
            ) > total_top_syms:
                if _try_clonefile_nofollow(
                    eff_src_dir, dst_dir, clone_disabled
                ):
                    dst_exists = True
                    cloned_plain_reg_files = True
                    cloned_inline_names = {
                        iname
                        for iname, *_ in inline_dirs
                        if iname not in impure_inline
                    }
                    descendant_dir_keys.update(inline_desc_keys)
                    try:
                        if inline_evals_prune:
                            _prune_cloned_evals(dst_dir, inline_evals_prune)
                        for rname, _rfp, _rfst, r_is_sym in reg_files:
                            if r_is_sym:
                                _unlink_force(
                                    f"{dst_dir}{sep}{rname}", dst_dir
                                )
                        for sname_top, *_ in sym_dirs:
                            _unlink_force(
                                f"{dst_dir}{sep}{sname_top}", dst_dir
                            )
                        for imp_iname in impure_inline:
                            _rmtree(f"{dst_dir}{sep}{imp_iname}")
                        if (
                            eff_root_imode != expected_dir_imode
                            or inline_chmods
                        ):
                            _apply_post_clone_dir_chmods(
                                dst_dir,
                                eff_root_imode != expected_dir_imode,
                                inline_chmods,
                                expected_dir_imode,
                            )
                    except BaseException:
                        _rmtree(dst_dir)
                        raise

    if not dst_exists and _can_use_clonefile(clone_disabled) and len(sym_dirs) >= 8:
        cloned_names = _try_bulk_clone_donor_dir(
            src_dir,
            dst_dir,
            sym_dirs,
            ancestors,
            expected_dir_imode,
            evals_cache,
            clone_disabled,
            cold_ctx,
        )
        if cloned_names is not None:
            dst_exists = True

    if not dst_exists:
        os.mkdir(dst_dir, 0o755)

    copy_reg = _copy_regular_cold
    for name, fpath, fst, is_sym in reg_files:
        if cloned_plain_reg_files and not is_sym:
            continue
        dst_child = f"{dst_dir}{sep}{name}"
        if _can_use_clonefile(clone_disabled) and (
            cold_ctx is None
            or cold_ctx.stage_dev is None
            or fst is None
            or fst.st_dev == cold_ctx.stage_dev
        ):
            clone_src = os.path.realpath(fpath) if is_sym else fpath
            if _try_clonefile_nofollow(clone_src, dst_child, clone_disabled):
                if cold_ctx is not None and fst is not None:
                    fkey_c = (
                        fst.st_dev,
                        fst.st_ino,
                        fst.st_size,
                        fst.st_mtime_ns,
                        fst.st_ctime_ns,
                        fst.st_mode,
                    )
                    cold_ctx.file_donors.setdefault(fkey_c, dst_child)
                continue
        copy_reg(fpath, dst_child, fst, unmasked, cfr_disabled, cold_ctx)

    for name, dpath, dst_st_sub, d_imode, next_anc in inline_dirs:
        if cloned_inline_names is not None and name in cloned_inline_names:
            continue
        sub_pure, sub_desc = _materialize_dir_cold(
            dpath,
            f"{dst_dir}{sep}{name}",
            d_imode,
            unmasked,
            next_anc,
            expected_dir_imode,
            clone_disabled=clone_disabled,
            cfr_disabled=cfr_disabled,
            cold_ctx=cold_ctx,
            src_dir_st=dst_st_sub,
        )
        if not sub_pure:
            is_pure_subtree = False
        descendant_dir_keys.update(sub_desc)

    for name, spath, sst, next_anc in sym_dirs:
        if cloned_names is not None and name in cloned_names:
            continue
        dst_child = f"{dst_dir}{sep}{name}"
        sym_dkey: tuple[int, int, int, int, int, int] | None = None
        if cold_ctx is not None:
            sym_dkey = (
                sst.st_dev,
                sst.st_ino,
                sst.st_size,
                sst.st_mtime_ns,
                sst.st_ctime_ns,
                sst.st_mode,
            )
            cached_sym_dir = cold_ctx.dir_donors.get(sym_dkey)
            if cached_sym_dir is not None:
                desc_keys_s = cached_sym_dir[1]
                assert isinstance(desc_keys_s, frozenset)
                if desc_keys_s & next_anc:
                    raise SystemExit(
                        f"symlink cycle in preview source: {spath}"
                    )
                if _materialize_from_intra_dir_donor(
                    cached_sym_dir,
                    dst_child,
                    expected_dir_imode,
                    unmasked,
                    cold_ctx,
                ):
                    continue

        if _can_use_clonefile(clone_disabled) and (
            cold_ctx is None
            or cold_ctx.stage_dev is None
            or sst.st_dev == cold_ctx.stage_dev
        ):
            try:
                real_d = os.path.realpath(spath)
            except OSError:
                real_d = ""
            if real_d:
                if real_d in evals_cache:
                    sub_info_s = evals_cache[real_d]
                else:
                    sub_info_s = _inspect_cloneable_subtree_ext(
                        real_d,
                        next_anc,
                        expected_dir_imode,
                        allow_evals=True,
                        allow_dir_chmod=True,
                    )
                    evals_cache[real_d] = sub_info_s
                if sub_info_s is not None and _try_clonefile_nofollow(
                    real_d, dst_child, clone_disabled
                ):
                    sub_evals_s, sub_chmods_s, sub_desc_s = sub_info_s
                    sym_imode = s_imode(sst.st_mode)
                    try:
                        if sub_evals_s:
                            _prune_cloned_evals(dst_child, sub_evals_s)
                        if sym_imode != expected_dir_imode or sub_chmods_s:
                            _apply_post_clone_dir_chmods(
                                dst_child,
                                sym_imode != expected_dir_imode,
                                sub_chmods_s,
                                expected_dir_imode,
                            )
                    except BaseException:
                        _rmtree(dst_child)
                        raise
                    if cold_ctx is not None and sym_dkey is not None:
                        cold_ctx.dir_donors.setdefault(
                            sym_dkey,
                            [dst_child, frozenset(sub_desc_s), None],
                        )
                    continue

        _materialize_dir_cold(
            spath,
            dst_child,
            -1,
            unmasked,
            next_anc,
            expected_dir_imode,
            clone_disabled=clone_disabled,
            cfr_disabled=cfr_disabled,
            cold_ctx=cold_ctx,
            src_dir_st=sst,
        )

    if is_pure_subtree and cold_ctx is not None and dkey is not None:
        cold_ctx.dir_donors.setdefault(
            dkey, [dst_dir, frozenset(descendant_dir_keys), None]
        )
    return (is_pure_subtree, descendant_dir_keys)


def _copy_plugin_dir_cold(
    src_dir: str,
    dst_dir: str,
    unmasked: list[int],
    ancestors: frozenset[tuple[int, int]],
    clone_disabled: list[bool] | None = None,
    cfr_disabled: list[bool] | None = None,
    cold_ctx: _ColdTransferCtx | None = None,
) -> None:
    dst_lst = os.lstat(dst_dir)
    expected_dir_imode = stat.S_IMODE(dst_lst.st_mode)
    if cold_ctx is None:
        cold_ctx = _ColdTransferCtx(
            dst_lst.st_dev, clone_disabled, cfr_disabled
        )
    _materialize_dir_cold(
        src_dir,
        dst_dir,
        -1,
        unmasked,
        ancestors,
        expected_dir_imode,
        dst_exists=True,
        clone_disabled=cold_ctx.cross_clone_disabled,
        cfr_disabled=cold_ctx.cross_cfr_disabled,
        cold_ctx=cold_ctx,
    )


def _read_regular_unchanged_bytes(path: str, sz: int) -> bytes | None:
    fd = os.open(path, os.O_RDONLY | _O_BINARY)
    try:
        buf = os.read(fd, sz + 1)
        if len(buf) == sz:
            return buf if not os.read(fd, 1) else None
        if not buf or len(buf) > sz:
            return None
        chunks = [buf]
        total = len(buf)
        while total <= sz:
            chunk = os.read(fd, (sz + 1) - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks) if total == sz else None
    finally:
        os.close(fd)


def _read_fd_into_mv(fd: int, mv: memoryview, sz: int) -> bool:
    """Fill mv[:sz] and verify EOF at exact sz with full POSIX short-read loop."""
    target = sz + 1
    os_readv = os.readv
    total = 0
    while total < target:
        n_read = os_readv(fd, (mv[total:target],))
        if n_read == 0:
            break
        total += n_read
        if total > sz:
            return False
    return total == sz


def _bytes_match_on_disk_with_atime(
    src_path: str, dst_path: str, sz: int, need_dst_atime: bool = False
) -> tuple[bool, int | None]:
    if (
        _HAS_READV
        and os.open is _ORIG_OS_OPEN
        and os.read is _ORIG_OS_READ
        and os.close is _ORIG_OS_CLOSE
    ):
        if sz == 0 and not need_dst_atime:
            return (True, None)
        try:
            _b1, mv1, _b2, mv2 = _get_compare_buffers(sz + 1)
            if sz > 0:
                fd_src = _ORIG_OS_OPEN(src_path, os.O_RDONLY | _O_BINARY)
                try:
                    if not _read_fd_into_mv(fd_src, mv1, sz):
                        return (False, None)
                finally:
                    _ORIG_OS_CLOSE(fd_src)
            fd_dst = _ORIG_OS_OPEN(dst_path, os.O_RDONLY | _O_BINARY)
            try:
                dst_atime_ns = (
                    os.fstat(fd_dst).st_atime_ns if need_dst_atime else None
                )
                if sz == 0:
                    if os.readv(fd_dst, (mv2[:1],)) != 0:
                        return (False, None)
                    return (True, dst_atime_ns)
                if not _read_fd_into_mv(fd_dst, mv2, sz):
                    return (False, None)
            finally:
                _ORIG_OS_CLOSE(fd_dst)
            return (mv1[:sz] == mv2[:sz], dst_atime_ns)
        except OSError:
            return (False, None)

    if sz == 0:
        return (True, None)
    try:
        src_bytes = _read_regular_unchanged_bytes(src_path, sz)
        if src_bytes is None:
            return (False, None)
        dst_bytes = _read_regular_unchanged_bytes(dst_path, sz)
        return (dst_bytes is not None and src_bytes == dst_bytes, None)
    except OSError:
        return (False, None)


def _bytes_match_on_disk(src_path: str, dst_path: str, sz: int) -> bool:
    matched, _ = _bytes_match_on_disk_with_atime(src_path, dst_path, sz, False)
    return matched


def _build_warm_pair_memo_key(
    src_dev: int,
    src_ino: int,
    src_size: int,
    src_mode: int,
    src_mtime_ns: int,
    eff_src_ctime_ns: int,
    dst_dev: int,
    dst_ino: int,
    dst_size: int,
    dst_mode: int,
    dst_mtime_ns: int,
    dst_ctime_ns: int,
    now_ns: int,
) -> tuple[int, ...] | None:
    if (now_ns - src_mtime_ns) < 1_000_000_000 or dst_mtime_ns > now_ns:
        return None
    min_src_age = (
        1_000_000_000
        if (eff_src_ctime_ns % 1_000_000_000) != 0
        else 2_000_000_000
    )
    min_dst_age = (
        1_000_000_000
        if (dst_ctime_ns % 1_000_000_000) != 0
        else 2_000_000_000
    )
    if (
        (now_ns - eff_src_ctime_ns) < min_src_age
        or (now_ns - dst_ctime_ns) < min_dst_age
    ):
        return None
    return (
        src_dev,
        src_ino,
        src_size,
        src_mode,
        src_mtime_ns,
        eff_src_ctime_ns,
        dst_dev,
        dst_ino,
        dst_size,
        dst_mode,
        dst_mtime_ns,
        dst_ctime_ns,
    )


def _apply_heal_dst_ctime(
    dst_path: str,
    dst_atime_ns: int | None,
    dst_mtime_ns: int,
    pair_key: tuple[int, ...] | None,
) -> None:
    """Advance dst_ctime_ns > eff_src_ctime_ns via os.utime or fallback to _WARM_PAIR_MEMO."""
    healed_on_disk = False
    if os.utime is _ORIG_OS_UTIME:
        atime_val = dst_mtime_ns if dst_atime_ns is None else dst_atime_ns
        try:
            _ORIG_OS_UTIME(dst_path, ns=(atime_val, dst_mtime_ns))
            healed_on_disk = True
        except OSError:
            healed_on_disk = False
    if not healed_on_disk and pair_key is not None:
        _WARM_PAIR_MEMO.add(pair_key)
    elif pair_key is not None and (pair_key[11] % 1_000_000_000) == 0:
        # Coarse-second filesystems may still have dst_ctime_ns % 1e9 == 0 after utime; memoize too!
        _WARM_PAIR_MEMO.add(pair_key)


_ORIG_APPLY_HEAL_DST_CTIME = _apply_heal_dst_ctime


def _check_warm_file_pair(
    src_path: str,
    src_dev: int,
    src_ino: int,
    src_mode: int,
    src_size: int,
    src_mtime_ns: int,
    src_ctime_ns: int,
    dst_path: str,
    dst_dev: int,
    dst_ino: int,
    dst_mode: int,
    dst_size: int,
    dst_mtime_ns: int,
    dst_ctime_ns: int,
    dst_atime_ns: int | None,
    now_ns: int,
    link_ctime_ns: int,
    deferred_ops: list[tuple[object, ...]] | None = None,
    *,
    src_clone_id: int = 0,
    dst_clone_id: int = 0,
    try_single_clone_id: bool = True,
    dst_fp_ok: bool = False,
) -> bool:
    if (
        src_mtime_ns != dst_mtime_ns
        or src_size != dst_size
        or src_mode != dst_mode
    ):
        return False
    eff_src_ctime_ns = (
        link_ctime_ns if link_ctime_ns > src_ctime_ns else src_ctime_ns
    )
    if (
        (src_clone_id == 0 or dst_clone_id == 0)
        and try_single_clone_id
        and src_size > 0
        and src_dev == dst_dev
        and _get_darwin_clonefile() is not None
    ):
        if src_clone_id == 0:
            src_clone_id = _query_single_file_clone_id_darwin(
                src_path,
                src_dev,
                src_ino,
                src_mode,
                src_size,
                src_mtime_ns,
                follow_symlinks=True,
            )
        if src_clone_id > 0 and dst_clone_id == 0:
            dst_clone_id = _query_single_file_clone_id_darwin(
                dst_path,
                dst_dev,
                dst_ino,
                dst_mode,
                dst_size,
                dst_mtime_ns,
                follow_symlinks=False,
            )

    has_any_clone_id = src_clone_id > 0 or dst_clone_id > 0
    clone_matched = src_clone_id > 0 and src_clone_id == dst_clone_id

    if (
        (now_ns - src_mtime_ns) >= 1_000_000_000
        and eff_src_ctime_ns < dst_ctime_ns
        and (dst_ctime_ns % 1_000_000_000) != 0
        and (clone_matched if has_any_clone_id else dst_fp_ok)
    ):
        return True

    can_memo = os.open is _ORIG_OS_OPEN and os.read is _ORIG_OS_READ
    pair_key = (
        _build_warm_pair_memo_key(
            src_dev,
            src_ino,
            src_size,
            src_mode,
            src_mtime_ns,
            eff_src_ctime_ns,
            dst_dev,
            dst_ino,
            dst_size,
            dst_mode,
            dst_mtime_ns,
            dst_ctime_ns,
            now_ns,
        )
        if can_memo
        else None
    )
    if (
        pair_key is not None
        and (not has_any_clone_id or clone_matched)
        and len(_WARM_PAIR_MEMO) > 0
        and _WARM_PAIR_MEMO.contains(pair_key)
    ):
        return True

    can_heal = (
        (now_ns - eff_src_ctime_ns) >= 1_000_000_000
        and (now_ns - src_mtime_ns) >= 1_000_000_000
    )
    if can_memo and clone_matched:
        if can_heal:
            if deferred_ops is not None:
                deferred_ops.append(
                    ("heal", dst_path, dst_atime_ns, dst_mtime_ns, pair_key)
                )
            else:
                _apply_heal_dst_ctime(
                    dst_path, dst_atime_ns, dst_mtime_ns, pair_key
                )
        return True

    need_atime = (
        can_heal and dst_atime_ns is None and os.utime is _ORIG_OS_UTIME
    )
    matched, probed_atime = _bytes_match_on_disk_with_atime(
        src_path, dst_path, src_size, need_atime
    )
    if not matched:
        return False

    if can_heal:
        eff_atime = dst_atime_ns if dst_atime_ns is not None else probed_atime
        if deferred_ops is not None:
            deferred_ops.append(
                ("heal", dst_path, eff_atime, dst_mtime_ns, pair_key)
            )
        else:
            _apply_heal_dst_ctime(dst_path, eff_atime, dst_mtime_ns, pair_key)
    return True


def _warm_file_unchanged(
    src_path: str,
    src_st,
    dst_path: str,
    dst_st,
    now_ns: int,
    link_ctime_ns: int = 0,
    deferred_ops: list[tuple[object, ...]] | None = None,
    *,
    dst_fp_ok: bool = False,
) -> bool:
    return _check_warm_file_pair(
        src_path,
        src_st.st_dev,
        src_st.st_ino,
        src_st.st_mode,
        src_st.st_size,
        src_st.st_mtime_ns,
        src_st.st_ctime_ns,
        dst_path,
        dst_st.st_dev,
        dst_st.st_ino,
        dst_st.st_mode,
        dst_st.st_size,
        dst_st.st_mtime_ns,
        dst_st.st_ctime_ns,
        dst_st.st_atime_ns,
        now_ns,
        link_ctime_ns,
        deferred_ops,
        dst_fp_ok=dst_fp_ok,
    )


def _sync_file_entry_warm(
    src_path: str,
    src_st: os.stat_result,
    dst_dir: str,
    name: str,
    dst_entry: os.DirEntry[str] | None,
    unmasked: list[int],
    now_ns: int,
    link_ctime_ns: int = 0,
    deferred_ops: list[tuple[object, ...]] | None = None,
    *,
    rel_bytes: bytes | None = None,
    prev_fp: dict[bytes, tuple[int, int, int]] | None = None,
    fp_state: list[int] | None = None,
) -> None:
    dst_is_dir = False
    if dst_entry is not None:
        if dst_entry.is_file(follow_symlinks=False):
            dst_st = dst_entry.stat(follow_symlinks=False)
            fp_ent = (
                prev_fp.get(rel_bytes)
                if (prev_fp is not None and rel_bytes is not None)
                else None
            )
            fp_ok = (
                fp_ent is not None
                and fp_ent[0] == dst_st.st_ino
                and fp_ent[1] == dst_st.st_ctime_ns
                and fp_ent[2] == dst_st.st_size
            )
            if _warm_file_unchanged(
                src_path,
                src_st,
                dst_entry.path,
                dst_st,
                now_ns,
                link_ctime_ns,
                deferred_ops,
                dst_fp_ok=fp_ok,
            ):
                if fp_state is not None:
                    fp_state[1] += 1
                    if not fp_ok:
                        fp_state[0] = 1
                return
        elif dst_entry.is_dir(follow_symlinks=False):
            dst_is_dir = True

    if fp_state is not None:
        fp_state[0] = 1
        fp_state[1] += 1
    _atomic_replace_regular(
        src_path,
        src_st,
        dst_dir,
        name,
        f"{dst_dir}{_SEP}{name}",
        dst_is_dir,
        unmasked,
    )


def _sync_single_file_dir_warm(
    src_file: str,
    dst_dir: str,
    target_name: str,
    unmasked: list[int],
    now_ns: int,
    deferred_ops: list[tuple[object, ...]] | None = None,
    *,
    rel_bytes: bytes | None = None,
    prev_fp: dict[bytes, tuple[int, int, int]] | None = None,
    fp_state: list[int] | None = None,
) -> None:
    target_entry: os.DirEntry[str] | None = None
    stale_dirs: list[str] = []
    stale_files: list[str] = []
    with os.scandir(dst_dir) as it:
        for entry in it:
            if entry.name == target_name:
                target_entry = entry
            elif entry.is_dir(follow_symlinks=False):
                stale_dirs.append(entry.path)
            else:
                stale_files.append(entry.path)

    src_lst = os.lstat(src_file)
    if stat.S_ISLNK(src_lst.st_mode):
        link_ctime_ns = src_lst.st_ctime_ns
        src_st = os.stat(src_file)
    else:
        link_ctime_ns = 0
        src_st = src_lst
    if not stat.S_ISREG(src_st.st_mode):
        raise SystemExit(
            f"unsupported non-regular entry in preview source: {src_file}"
        )
    _sync_file_entry_warm(
        src_file,
        src_st,
        dst_dir,
        target_name,
        target_entry,
        unmasked,
        now_ns,
        link_ctime_ns,
        deferred_ops,
        rel_bytes=rel_bytes,
        prev_fp=prev_fp,
        fp_state=fp_state,
    )

    if (stale_files or stale_dirs) and fp_state is not None:
        fp_state[0] = 1
    for path in stale_files:
        _unlink_force(path, dst_dir)
    for path in stale_dirs:
        _rmtree(path)


def _diff_plugin_dir_warm_ro(
    src_dir: str,
    dst_dir: str,
    ancestors: frozenset[tuple[int, int]],
    now_ns: int,
    ops: list[tuple[object, ...]],
    *,
    parent_dev: int | None = None,
    ancestor_inos: frozenset[int] | None = None,
    dir_link_ctime_ns: int = 0,
    use_bulk: bool = True,
    src_known_empty: bool = False,
    dst_known_empty: bool = False,
    rel_prefix_b: bytes = b"",
    prev_fp: dict[bytes, tuple[int, int, int]] | None = None,
    fp_state: list[int] | None = None,
) -> None:
    """Read-only worker diff for warm skill subtrees producing deterministic main-thread ops."""
    sep = _SEP
    os_stat = _ORIG_OS_STAT
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG
    fsdecode = os.fsdecode
    fsencode = os.fsencode

    if use_bulk:
        dst_bulk = _bulk_scan_dir_darwin(dst_dir, dst_known_empty)
        src_bulk = (
            _bulk_scan_dir_darwin(src_dir, src_known_empty)
            if dst_bulk is not None
            else None
        )
        if dst_bulk is not None and src_bulk is not None:
            pop_dst_bulk = dst_bulk.pop
            subdirs_warm_b: list[
                tuple[
                    str,
                    str,
                    frozenset[tuple[int, int]],
                    int,
                    int,
                    bool,
                    bool,
                    bytes,
                ]
            ] = []
            subdirs_new_b: list[
                tuple[str, str, str, bool, frozenset[tuple[int, int]]]
            ] = []

            for raw_name, src_info in src_bulk.items():
                if raw_name == b"evals":
                    continue
                dst_info = pop_dst_bulk(raw_name, None)
                src_objtype = src_info[0]

                if src_objtype == _VREG:
                    src_mode = src_info[1]
                    src_size = src_info[4]
                    src_mtime_ns = src_info[5]
                    src_ctime_ns = src_info[6]
                    if dst_info is not None and dst_info[0] == _VREG:
                        if (
                            src_mtime_ns == dst_info[5]
                            and src_size == dst_info[4]
                            and src_mode == dst_info[1]
                        ):
                            dst_ctime_ns = dst_info[6]
                            eff_src_ctime_ns = (
                                dir_link_ctime_ns
                                if dir_link_ctime_ns > src_ctime_ns
                                else src_ctime_ns
                            )
                            if src_info[2] == dst_info[2]:
                                s_cid = src_info[8]
                                d_cid = dst_info[8]
                            else:
                                s_cid = 0
                                d_cid = 0
                            fp_ent = (
                                prev_fp.get(rel_prefix_b + raw_name)
                                if prev_fp is not None
                                else None
                            )
                            fp_ok = (
                                fp_ent is not None
                                and fp_ent[0] == dst_info[3]
                                and fp_ent[1] == dst_ctime_ns
                                and fp_ent[2] == src_size
                            )
                            has_cid = s_cid > 0 or d_cid > 0
                            cid_ok = s_cid > 0 and s_cid == d_cid
                            if (
                                (now_ns - src_mtime_ns) >= 1_000_000_000
                                and eff_src_ctime_ns < dst_ctime_ns
                                and (dst_ctime_ns % 1_000_000_000) != 0
                                and (cid_ok if has_cid else fp_ok)
                            ):
                                if fp_state is not None:
                                    fp_state[1] += 1
                                    if not fp_ok:
                                        fp_state[0] = 1
                                continue
                            name = fsdecode(raw_name)
                            if _check_warm_file_pair(
                                f"{src_dir}{sep}{name}",
                                src_info[2],
                                src_info[3],
                                src_mode,
                                src_size,
                                src_mtime_ns,
                                src_ctime_ns,
                                f"{dst_dir}{sep}{name}",
                                dst_info[2],
                                dst_info[3],
                                dst_info[1],
                                dst_info[4],
                                dst_info[5],
                                dst_ctime_ns,
                                None,
                                now_ns,
                                dir_link_ctime_ns,
                                ops,
                                src_clone_id=s_cid,
                                dst_clone_id=d_cid,
                                try_single_clone_id=False,
                                dst_fp_ok=fp_ok,
                            ):
                                if fp_state is not None:
                                    fp_state[1] += 1
                                    if not fp_ok:
                                        fp_state[0] = 1
                                continue
                            if fp_state is not None:
                                fp_state[0] = 1
                                fp_state[1] += 1
                            ops.append(
                                (
                                    "replace_file",
                                    f"{src_dir}{sep}{name}",
                                    _BulkStat(
                                        src_mode,
                                        src_info[2],
                                        src_info[3],
                                        src_size,
                                        src_mtime_ns,
                                        src_ctime_ns,
                                    ),
                                    dst_dir,
                                    name,
                                    f"{dst_dir}{sep}{name}",
                                    False,
                                )
                            )
                            continue
                    if fp_state is not None:
                        fp_state[0] = 1
                        fp_state[1] += 1
                    name = fsdecode(raw_name)
                    ops.append(
                        (
                            "replace_file",
                            f"{src_dir}{sep}{name}",
                            _BulkStat(
                                src_mode,
                                src_info[2],
                                src_info[3],
                                src_size,
                                src_mtime_ns,
                                src_ctime_ns,
                            ),
                            dst_dir,
                            name,
                            f"{dst_dir}{sep}{name}",
                            dst_info is not None and dst_info[0] == _VDIR,
                        )
                    )
                elif src_objtype == _VDIR:
                    key = (src_info[2], src_info[3])
                    if key in ancestors:
                        name = fsdecode(raw_name)
                        raise SystemExit(
                            f"symlink cycle in preview source: {src_dir}{sep}{name}"
                        )
                    if dst_info is not None and dst_info[0] == _VDIR:
                        if src_info[7] == 0 and dst_info[7] == 0:
                            continue
                        name = fsdecode(raw_name)
                        subdirs_warm_b.append(
                            (
                                f"{src_dir}{sep}{name}",
                                f"{dst_dir}{sep}{name}",
                                ancestors | {key},
                                src_info[2],
                                dir_link_ctime_ns,
                                src_info[7] == 0,
                                dst_info[7] == 0,
                                rel_prefix_b + raw_name + b"/",
                            )
                        )
                    else:
                        if fp_state is not None:
                            fp_state[0] = 1
                        name = fsdecode(raw_name)
                        subdirs_new_b.append(
                            (
                                f"{src_dir}{sep}{name}",
                                f"{dst_dir}{sep}{name}",
                                name,
                                dst_info is not None,
                                ancestors | {key},
                            )
                        )
                elif src_objtype == _VLNK:
                    name = fsdecode(raw_name)
                    src_path = f"{src_dir}{sep}{name}"
                    src_st = os_stat(src_path)
                    mode = src_st.st_mode
                    entry_link_ctime_ns = (
                        dir_link_ctime_ns
                        if dir_link_ctime_ns > src_info[6]
                        else src_info[6]
                    )
                    if s_isdir(mode):
                        key = (src_st.st_dev, src_st.st_ino)
                        if key in ancestors:
                            raise SystemExit(
                                f"symlink cycle in preview source: {src_path}"
                            )
                        next_ancestors = ancestors | {key}
                        if dst_info is not None and dst_info[0] == _VDIR:
                            subdirs_warm_b.append(
                                (
                                    src_path,
                                    f"{dst_dir}{sep}{name}",
                                    next_ancestors,
                                    src_st.st_dev,
                                    entry_link_ctime_ns,
                                    False,
                                    dst_info[7] == 0,
                                    rel_prefix_b + raw_name + b"/",
                                )
                            )
                        else:
                            if fp_state is not None:
                                fp_state[0] = 1
                            subdirs_new_b.append(
                                (
                                    src_path,
                                    f"{dst_dir}{sep}{name}",
                                    name,
                                    dst_info is not None,
                                    next_ancestors,
                                )
                            )
                    elif s_isreg(mode):
                        dst_path = f"{dst_dir}{sep}{name}"
                        if dst_info is not None and dst_info[0] == _VREG:
                            fp_ent = (
                                prev_fp.get(rel_prefix_b + raw_name)
                                if prev_fp is not None
                                else None
                            )
                            fp_ok = (
                                fp_ent is not None
                                and fp_ent[0] == dst_info[3]
                                and fp_ent[1] == dst_info[6]
                                and fp_ent[2] == dst_info[4]
                            )
                            if _check_warm_file_pair(
                                src_path,
                                src_st.st_dev,
                                src_st.st_ino,
                                mode,
                                src_st.st_size,
                                src_st.st_mtime_ns,
                                src_st.st_ctime_ns,
                                dst_path,
                                dst_info[2],
                                dst_info[3],
                                dst_info[1],
                                dst_info[4],
                                dst_info[5],
                                dst_info[6],
                                None,
                                now_ns,
                                entry_link_ctime_ns,
                                ops,
                                dst_clone_id=(
                                    dst_info[8]
                                    if src_st.st_dev == dst_info[2]
                                    else 0
                                ),
                                dst_fp_ok=fp_ok,
                            ):
                                if fp_state is not None:
                                    fp_state[1] += 1
                                    if not fp_ok:
                                        fp_state[0] = 1
                                continue
                        if fp_state is not None:
                            fp_state[0] = 1
                            fp_state[1] += 1
                        ops.append(
                            (
                                "replace_file",
                                src_path,
                                src_st,
                                dst_dir,
                                name,
                                dst_path,
                                dst_info is not None and dst_info[0] == _VDIR,
                            )
                        )
                    else:
                        raise SystemExit(
                            f"unsupported non-regular entry in preview source: {src_path}"
                        )
                else:
                    name = fsdecode(raw_name)
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {src_dir}{sep}{name}"
                    )

            for (
                child_src,
                child_dst,
                next_ancestors,
                child_dev,
                child_link_ctime_ns,
                c_src_empty,
                c_dst_empty,
                child_rel_b,
            ) in subdirs_warm_b:
                _diff_plugin_dir_warm_ro(
                    child_src,
                    child_dst,
                    next_ancestors,
                    now_ns,
                    ops,
                    parent_dev=child_dev,
                    dir_link_ctime_ns=child_link_ctime_ns,
                    use_bulk=use_bulk,
                    src_known_empty=c_src_empty,
                    dst_known_empty=c_dst_empty,
                    rel_prefix_b=child_rel_b,
                    prev_fp=prev_fp,
                    fp_state=fp_state,
                )

            for (
                child_src,
                child_dst,
                name,
                had_prev_non_dir,
                next_ancestors,
            ) in subdirs_new_b:
                if fp_state is not None:
                    fp_state[0] = 1
                ops.append(
                    (
                        "new_subdir",
                        child_src,
                        child_dst,
                        dst_dir,
                        name,
                        had_prev_non_dir,
                        next_ancestors,
                    )
                )

            if dst_bulk and fp_state is not None:
                fp_state[0] = 1
            for stale_raw, stale_info in dst_bulk.items():
                stale_name = fsdecode(stale_raw)
                stale_path = f"{dst_dir}{sep}{stale_name}"
                if stale_info[0] == _VDIR:
                    ops.append(("stale_dir", stale_path))
                else:
                    ops.append(("stale_file", stale_path, dst_dir))
            return

    if ancestor_inos is None:
        ancestor_inos = frozenset(ino for _, ino in ancestors)
    use_inode_prefilter = parent_dev is not None

    with _ORIG_OS_SCANDIR(dst_dir) as it:
        dst_entries = {entry.name: entry for entry in it}
    pop_dst = dst_entries.pop

    subdirs_warm: list[
        tuple[
            str,
            str,
            frozenset[tuple[int, int]],
            int | None,
            frozenset[int],
            int,
            bytes,
        ]
    ] = []
    subdirs_new: list[
        tuple[
            str,
            str,
            str,
            bool,
            frozenset[tuple[int, int]],
        ]
    ] = []

    with _ORIG_OS_SCANDIR(src_dir) as it:
        for src_entry in it:
            name = src_entry.name
            if name == "evals":
                continue
            dst_entry = pop_dst(name, None)
            raw_n = fsencode(name)

            if src_entry.is_file(follow_symlinks=False):
                src_st = src_entry.stat(follow_symlinks=False)
                if dst_entry is not None and dst_entry.is_file(
                    follow_symlinks=False
                ):
                    dst_st = dst_entry.stat(follow_symlinks=False)
                    fp_ent = (
                        prev_fp.get(rel_prefix_b + raw_n)
                        if prev_fp is not None
                        else None
                    )
                    fp_ok = (
                        fp_ent is not None
                        and fp_ent[0] == dst_st.st_ino
                        and fp_ent[1] == dst_st.st_ctime_ns
                        and fp_ent[2] == dst_st.st_size
                    )
                    if _warm_file_unchanged(
                        src_entry.path,
                        src_st,
                        dst_entry.path,
                        dst_st,
                        now_ns,
                        dir_link_ctime_ns,
                        ops,
                        dst_fp_ok=fp_ok,
                    ):
                        if fp_state is not None:
                            fp_state[1] += 1
                            if not fp_ok:
                                fp_state[0] = 1
                        continue
                if fp_state is not None:
                    fp_state[0] = 1
                    fp_state[1] += 1
                ops.append(
                    (
                        "replace_file",
                        src_entry.path,
                        src_st,
                        dst_dir,
                        name,
                        f"{dst_dir}{sep}{name}",
                        dst_entry is not None
                        and dst_entry.is_dir(follow_symlinks=False),
                    )
                )
            elif src_entry.is_dir(follow_symlinks=False):
                if use_inode_prefilter:
                    ino = src_entry.inode()
                    if ino in ancestor_inos:
                        src_st = src_entry.stat(follow_symlinks=False)
                        key = (src_st.st_dev, src_st.st_ino)
                        if key in ancestors:
                            raise SystemExit(
                                f"symlink cycle in preview source: {src_entry.path}"
                            )
                        child_dev: int | None = src_st.st_dev
                    else:
                        assert parent_dev is not None
                        key = (parent_dev, ino)
                        child_dev = parent_dev
                else:
                    src_st = src_entry.stat(follow_symlinks=False)
                    key = (src_st.st_dev, src_st.st_ino)
                    if key in ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {src_entry.path}"
                        )
                    child_dev = src_st.st_dev
                next_ancestors = ancestors | {key}
                next_inos = ancestor_inos | {key[1]}
                if dst_entry is not None and dst_entry.is_dir(
                    follow_symlinks=False
                ):
                    subdirs_warm.append(
                        (
                            src_entry.path,
                            dst_entry.path,
                            next_ancestors,
                            child_dev,
                            next_inos,
                            dir_link_ctime_ns,
                            rel_prefix_b + raw_n + b"/",
                        )
                    )
                else:
                    if fp_state is not None:
                        fp_state[0] = 1
                    subdirs_new.append(
                        (
                            src_entry.path,
                            f"{dst_dir}{sep}{name}",
                            name,
                            dst_entry is not None,
                            next_ancestors,
                        )
                    )
            elif src_entry.is_symlink():
                src_st = os_stat(src_entry.path)
                mode = src_st.st_mode
                raw_link_ctime = src_entry.stat(follow_symlinks=False).st_ctime_ns
                eff_link_ctime = (
                    dir_link_ctime_ns
                    if dir_link_ctime_ns > raw_link_ctime
                    else raw_link_ctime
                )
                if s_isdir(mode):
                    key = (src_st.st_dev, src_st.st_ino)
                    if key in ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {src_entry.path}"
                        )
                    next_ancestors = ancestors | {key}
                    next_inos = ancestor_inos | {key[1]}
                    if dst_entry is not None and dst_entry.is_dir(
                        follow_symlinks=False
                    ):
                        subdirs_warm.append(
                            (
                                src_entry.path,
                                dst_entry.path,
                                next_ancestors,
                                src_st.st_dev,
                                next_inos,
                                eff_link_ctime,
                                rel_prefix_b + raw_n + b"/",
                            )
                        )
                    else:
                        if fp_state is not None:
                            fp_state[0] = 1
                        subdirs_new.append(
                            (
                                src_entry.path,
                                f"{dst_dir}{sep}{name}",
                                name,
                                dst_entry is not None,
                                next_ancestors,
                            )
                        )
                elif s_isreg(mode):
                    if dst_entry is not None and dst_entry.is_file(
                        follow_symlinks=False
                    ):
                        dst_st = dst_entry.stat(follow_symlinks=False)
                        fp_ent = (
                            prev_fp.get(rel_prefix_b + raw_n)
                            if prev_fp is not None
                            else None
                        )
                        fp_ok = (
                            fp_ent is not None
                            and fp_ent[0] == dst_st.st_ino
                            and fp_ent[1] == dst_st.st_ctime_ns
                            and fp_ent[2] == dst_st.st_size
                        )
                        if _warm_file_unchanged(
                            src_entry.path,
                            src_st,
                            dst_entry.path,
                            dst_st,
                            now_ns,
                            eff_link_ctime,
                            ops,
                            dst_fp_ok=fp_ok,
                        ):
                            if fp_state is not None:
                                fp_state[1] += 1
                                if not fp_ok:
                                    fp_state[0] = 1
                            continue
                    if fp_state is not None:
                        fp_state[0] = 1
                        fp_state[1] += 1
                    ops.append(
                        (
                            "replace_file",
                            src_entry.path,
                            src_st,
                            dst_dir,
                            name,
                            f"{dst_dir}{sep}{name}",
                            dst_entry is not None
                            and dst_entry.is_dir(follow_symlinks=False),
                        )
                    )
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {src_entry.path}"
                    )
            else:
                src_st = os_stat(src_entry.path)
                mode = src_st.st_mode
                if s_isdir(mode):
                    key = (src_st.st_dev, src_st.st_ino)
                    if key in ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {src_entry.path}"
                        )
                    next_ancestors = ancestors | {key}
                    next_inos = ancestor_inos | {key[1]}
                    if dst_entry is not None and dst_entry.is_dir(
                        follow_symlinks=False
                    ):
                        subdirs_warm.append(
                            (
                                src_entry.path,
                                dst_entry.path,
                                next_ancestors,
                                src_st.st_dev,
                                next_inos,
                                dir_link_ctime_ns,
                                rel_prefix_b + raw_n + b"/",
                            )
                        )
                    else:
                        if fp_state is not None:
                            fp_state[0] = 1
                        subdirs_new.append(
                            (
                                src_entry.path,
                                f"{dst_dir}{sep}{name}",
                                name,
                                dst_entry is not None,
                                next_ancestors,
                            )
                        )
                elif s_isreg(mode):
                    if dst_entry is not None and dst_entry.is_file(
                        follow_symlinks=False
                    ):
                        dst_st = dst_entry.stat(follow_symlinks=False)
                        fp_ent = (
                            prev_fp.get(rel_prefix_b + raw_n)
                            if prev_fp is not None
                            else None
                        )
                        fp_ok = (
                            fp_ent is not None
                            and fp_ent[0] == dst_st.st_ino
                            and fp_ent[1] == dst_st.st_ctime_ns
                            and fp_ent[2] == dst_st.st_size
                        )
                        if _warm_file_unchanged(
                            src_entry.path,
                            src_st,
                            dst_entry.path,
                            dst_st,
                            now_ns,
                            dir_link_ctime_ns,
                            ops,
                            dst_fp_ok=fp_ok,
                        ):
                            if fp_state is not None:
                                fp_state[1] += 1
                                if not fp_ok:
                                    fp_state[0] = 1
                            continue
                    if fp_state is not None:
                        fp_state[0] = 1
                        fp_state[1] += 1
                    ops.append(
                        (
                            "replace_file",
                            src_entry.path,
                            src_st,
                            dst_dir,
                            name,
                            f"{dst_dir}{sep}{name}",
                            dst_entry is not None
                            and dst_entry.is_dir(follow_symlinks=False),
                        )
                    )
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {src_entry.path}"
                    )

    for (
        child_src,
        child_dst,
        next_ancestors,
        child_dev,
        next_inos,
        child_link_ctime_ns,
        child_rel_b,
    ) in subdirs_warm:
        _diff_plugin_dir_warm_ro(
            child_src,
            child_dst,
            next_ancestors,
            now_ns,
            ops,
            parent_dev=child_dev,
            ancestor_inos=next_inos,
            dir_link_ctime_ns=child_link_ctime_ns,
            use_bulk=use_bulk,
            rel_prefix_b=child_rel_b,
            prev_fp=prev_fp,
            fp_state=fp_state,
        )

    for child_src, child_dst, name, had_prev, next_ancestors in subdirs_new:
        if fp_state is not None:
            fp_state[0] = 1
        ops.append(
            (
                "new_subdir",
                child_src,
                child_dst,
                dst_dir,
                name,
                had_prev,
                next_ancestors,
            )
        )

    if dst_entries and fp_state is not None:
        fp_state[0] = 1
    for stale_entry in dst_entries.values():
        if stale_entry.is_dir(follow_symlinks=False):
            ops.append(("stale_dir", stale_entry.path))
        else:
            ops.append(("stale_file", stale_entry.path, dst_dir))


def _replay_warm_diff_ops(
    ops: list[tuple[object, ...]],
    unmasked: list[int],
    clone_disabled: list[bool] | None,
    cfr_disabled: list[bool] | None,
    deferred_heals: list[tuple[object, ...]] | None = None,
) -> None:
    if (
        deferred_heals is None
        and len(ops) >= 64
        and _apply_heal_dst_ctime is _ORIG_APPLY_HEAL_DST_CTIME
        and os.utime is _ORIG_OS_UTIME
        and all(op[0] == "heal" for op in ops)
        and _SHARD_POOL_CALL_LOCK.acquire(False)
    ):
        n_heals = len(ops)

        def _heal_shard(lo_h: int, hi_h: int) -> None:
            memo_fallback: list[tuple[int, ...]] = []
            utime_fn = _ORIG_OS_UTIME
            for idx_h in range(lo_h, hi_h):
                _k, dst_p, dst_at, dst_mt, pkey = ops[idx_h]
                at_val = dst_mt if dst_at is None else dst_at
                healed_ok = False
                try:
                    utime_fn(dst_p, ns=(at_val, dst_mt))  # type: ignore[arg-type]
                    healed_ok = True
                except OSError:
                    healed_ok = False
                if pkey is not None and (
                    not healed_ok or (pkey[11] % 1_000_000_000) == 0  # type: ignore[index]
                ):
                    memo_fallback.append(pkey)  # type: ignore[arg-type]
            if memo_fallback:
                _WARM_PAIR_MEMO.add_many(memo_fallback)

        try:
            h_fns = []
            for sh_i in range(4):
                lo_h = (n_heals * sh_i) // 4
                hi_h = (n_heals * (sh_i + 1)) // 4
                if lo_h < hi_h:
                    h_fns.append(
                        lambda a=lo_h, b=hi_h: _heal_shard(a, b)
                    )
            if len(h_fns) > 1:
                _get_shard_pool().run_shards(h_fns)
            elif h_fns:
                h_fns[0]()
        finally:
            _SHARD_POOL_CALL_LOCK.release()
        return

    for op in ops:
        kind = op[0]
        if kind == "heal":
            if deferred_heals is not None:
                deferred_heals.append(op)
            else:
                _apply_heal_dst_ctime(
                    op[1],  # type: ignore[arg-type]
                    op[2],  # type: ignore[arg-type]
                    op[3],  # type: ignore[arg-type]
                    op[4],  # type: ignore[arg-type]
                )
        elif kind == "replace_file":
            _atomic_replace_regular(
                op[1],  # type: ignore[arg-type]
                op[2],
                op[3],  # type: ignore[arg-type]
                op[4],  # type: ignore[arg-type]
                op[5],  # type: ignore[arg-type]
                op[6],  # type: ignore[arg-type]
                unmasked,
            )
        elif kind == "new_subdir":
            (
                _k,
                child_src,
                child_dst,
                parent_dst,
                name,
                had_prev_non_dir,
                next_ancestors,
            ) = op
            tmp_sub = _mkdir_exclusive_tmp(
                parent_dst, ".neatlogs-tmp-", name  # type: ignore[arg-type]
            )
            try:
                _copy_plugin_dir_cold(
                    child_src,  # type: ignore[arg-type]
                    tmp_sub,
                    unmasked,
                    next_ancestors,  # type: ignore[arg-type]
                    clone_disabled,
                    cfr_disabled,
                )
                if had_prev_non_dir:
                    _unlink_force(child_dst, parent_dst)  # type: ignore[arg-type]
                os.replace(tmp_sub, child_dst)  # type: ignore[arg-type]
            except BaseException:
                _rmtree(tmp_sub)
                raise
        elif kind == "stale_dir":
            _rmtree(op[1])  # type: ignore[arg-type]
        elif kind == "stale_file":
            _unlink_force(op[1], op[2])  # type: ignore[arg-type]


def _sync_plugin_dir_warm(
    src_dir: str,
    dst_dir: str,
    unmasked: list[int],
    ancestors: frozenset[tuple[int, int]],
    now_ns: int,
    clone_disabled: list[bool] | None = None,
    cfr_disabled: list[bool] | None = None,
    *,
    parent_dev: int | None = None,
    ancestor_inos: frozenset[int] | None = None,
    dir_link_ctime_ns: int = 0,
    deferred_ops: list[tuple[object, ...]] | None = None,
    src_known_empty: bool = False,
    dst_known_empty: bool = False,
    rel_prefix_b: bytes = b"",
    prev_fp: dict[bytes, tuple[int, int, int]] | None = None,
    fp_state: list[int] | None = None,
) -> None:
    own_deferred = deferred_ops is None
    if own_deferred:
        deferred_ops = []
    sep = _SEP
    os_stat = os.stat
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG
    fsdecode = os.fsdecode
    fsencode = os.fsencode
    use_bulk = _can_use_getattrlistbulk()

    if use_bulk:
        dst_bulk = _bulk_scan_dir_darwin(dst_dir, dst_known_empty)
        src_bulk = (
            _bulk_scan_dir_darwin(src_dir, src_known_empty)
            if dst_bulk is not None
            else None
        )
        if dst_bulk is not None and src_bulk is not None:
            pop_dst_bulk = dst_bulk.pop
            defer_vlnk = (
                len(src_bulk) >= _WARM_PARALLEL_SKILL_THRESHOLD
                and _can_parallel_warm()
            )
            subdirs_warm_b: list[
                tuple[
                    str,
                    str,
                    frozenset[tuple[int, int]],
                    int,
                    int,
                    bool,
                    bool,
                    bool,
                    str,
                    bytes,
                ]
            ] = []
            subdirs_new_b: list[
                tuple[str, str, str, bool, frozenset[tuple[int, int]]]
            ] = []

            for raw_name, src_info in src_bulk.items():
                if raw_name == b"evals":
                    continue
                dst_info = pop_dst_bulk(raw_name, None)
                src_objtype = src_info[0]

                if src_objtype == _VREG:
                    src_mode = src_info[1]
                    src_size = src_info[4]
                    src_mtime_ns = src_info[5]
                    src_ctime_ns = src_info[6]
                    if dst_info is not None and dst_info[0] == _VREG:
                        if (
                            src_mtime_ns == dst_info[5]
                            and src_size == dst_info[4]
                            and src_mode == dst_info[1]
                        ):
                            dst_ctime_ns = dst_info[6]
                            eff_src_ctime_ns = (
                                dir_link_ctime_ns
                                if dir_link_ctime_ns > src_ctime_ns
                                else src_ctime_ns
                            )
                            if src_info[2] == dst_info[2]:
                                s_cid = src_info[8]
                                d_cid = dst_info[8]
                            else:
                                s_cid = 0
                                d_cid = 0
                            fp_ent = (
                                prev_fp.get(rel_prefix_b + raw_name)
                                if prev_fp is not None
                                else None
                            )
                            fp_ok = (
                                fp_ent is not None
                                and fp_ent[0] == dst_info[3]
                                and fp_ent[1] == dst_ctime_ns
                                and fp_ent[2] == src_size
                            )
                            has_cid = s_cid > 0 or d_cid > 0
                            cid_ok = s_cid > 0 and s_cid == d_cid
                            if (
                                (now_ns - src_mtime_ns) >= 1_000_000_000
                                and eff_src_ctime_ns < dst_ctime_ns
                                and (dst_ctime_ns % 1_000_000_000) != 0
                                and (cid_ok if has_cid else fp_ok)
                            ):
                                if fp_state is not None:
                                    fp_state[1] += 1
                                    if not fp_ok:
                                        fp_state[0] = 1
                                continue
                            name = fsdecode(raw_name)
                            if _check_warm_file_pair(
                                f"{src_dir}{sep}{name}",
                                src_info[2],
                                src_info[3],
                                src_mode,
                                src_size,
                                src_mtime_ns,
                                src_ctime_ns,
                                f"{dst_dir}{sep}{name}",
                                dst_info[2],
                                dst_info[3],
                                dst_info[1],
                                dst_info[4],
                                dst_info[5],
                                dst_ctime_ns,
                                None,
                                now_ns,
                                dir_link_ctime_ns,
                                deferred_ops,
                                src_clone_id=s_cid,
                                dst_clone_id=d_cid,
                                try_single_clone_id=False,
                                dst_fp_ok=fp_ok,
                            ):
                                if fp_state is not None:
                                    fp_state[1] += 1
                                    if not fp_ok:
                                        fp_state[0] = 1
                                continue
                            if fp_state is not None:
                                fp_state[0] = 1
                                fp_state[1] += 1
                            _atomic_replace_regular(
                                f"{src_dir}{sep}{name}",
                                _BulkStat(
                                    src_mode,
                                    src_info[2],
                                    src_info[3],
                                    src_size,
                                    src_mtime_ns,
                                    src_ctime_ns,
                                ),
                                dst_dir,
                                name,
                                f"{dst_dir}{sep}{name}",
                                False,
                                unmasked,
                            )
                            continue
                    if fp_state is not None:
                        fp_state[0] = 1
                        fp_state[1] += 1
                    name = fsdecode(raw_name)
                    _atomic_replace_regular(
                        f"{src_dir}{sep}{name}",
                        _BulkStat(
                            src_mode,
                            src_info[2],
                            src_info[3],
                            src_size,
                            src_mtime_ns,
                            src_ctime_ns,
                        ),
                        dst_dir,
                        name,
                        f"{dst_dir}{sep}{name}",
                        dst_info is not None and dst_info[0] == _VDIR,
                        unmasked,
                    )
                elif src_objtype == _VDIR:
                    key = (src_info[2], src_info[3])
                    if key in ancestors:
                        name = fsdecode(raw_name)
                        raise SystemExit(
                            f"symlink cycle in preview source: {src_dir}{sep}{name}"
                        )
                    if dst_info is not None and dst_info[0] == _VDIR:
                        if src_info[7] == 0 and dst_info[7] == 0:
                            continue
                        name = fsdecode(raw_name)
                        subdirs_warm_b.append(
                            (
                                f"{src_dir}{sep}{name}",
                                f"{dst_dir}{sep}{name}",
                                ancestors | {key},
                                src_info[2],
                                dir_link_ctime_ns,
                                src_info[7] == 0,
                                dst_info[7] == 0,
                                False,
                                name,
                                rel_prefix_b + raw_name + b"/",
                            )
                        )
                    else:
                        if fp_state is not None:
                            fp_state[0] = 1
                        name = fsdecode(raw_name)
                        subdirs_new_b.append(
                            (
                                f"{src_dir}{sep}{name}",
                                f"{dst_dir}{sep}{name}",
                                name,
                                dst_info is not None,
                                ancestors | {key},
                            )
                        )
                elif src_objtype == _VLNK:
                    name = fsdecode(raw_name)
                    src_path = f"{src_dir}{sep}{name}"
                    entry_link_ctime_ns = (
                        dir_link_ctime_ns
                        if dir_link_ctime_ns > src_info[6]
                        else src_info[6]
                    )
                    if (
                        defer_vlnk
                        and dst_info is not None
                        and dst_info[0] == _VDIR
                    ):
                        subdirs_warm_b.append(
                            (
                                src_path,
                                f"{dst_dir}{sep}{name}",
                                ancestors,
                                0,
                                entry_link_ctime_ns,
                                False,
                                dst_info[7] == 0,
                                True,
                                name,
                                rel_prefix_b + raw_name + b"/",
                            )
                        )
                        continue
                    src_st = os_stat(src_path)
                    mode = src_st.st_mode
                    if s_isdir(mode):
                        key = (src_st.st_dev, src_st.st_ino)
                        if key in ancestors:
                            raise SystemExit(
                                f"symlink cycle in preview source: {src_path}"
                            )
                        next_ancestors = ancestors | {key}
                        if dst_info is not None and dst_info[0] == _VDIR:
                            subdirs_warm_b.append(
                                (
                                    src_path,
                                    f"{dst_dir}{sep}{name}",
                                    next_ancestors,
                                    src_st.st_dev,
                                    entry_link_ctime_ns,
                                    False,
                                    dst_info[7] == 0,
                                    False,
                                    name,
                                    rel_prefix_b + raw_name + b"/",
                                )
                            )
                        else:
                            if fp_state is not None:
                                fp_state[0] = 1
                            subdirs_new_b.append(
                                (
                                    src_path,
                                    f"{dst_dir}{sep}{name}",
                                    name,
                                    dst_info is not None,
                                    next_ancestors,
                                )
                            )
                    elif s_isreg(mode):
                        dst_path = f"{dst_dir}{sep}{name}"
                        if dst_info is not None and dst_info[0] == _VREG:
                            fp_ent = (
                                prev_fp.get(rel_prefix_b + raw_name)
                                if prev_fp is not None
                                else None
                            )
                            fp_ok = (
                                fp_ent is not None
                                and fp_ent[0] == dst_info[3]
                                and fp_ent[1] == dst_info[6]
                                and fp_ent[2] == dst_info[4]
                            )
                            if _check_warm_file_pair(
                                src_path,
                                src_st.st_dev,
                                src_st.st_ino,
                                mode,
                                src_st.st_size,
                                src_st.st_mtime_ns,
                                src_st.st_ctime_ns,
                                dst_path,
                                dst_info[2],
                                dst_info[3],
                                dst_info[1],
                                dst_info[4],
                                dst_info[5],
                                dst_info[6],
                                None,
                                now_ns,
                                entry_link_ctime_ns,
                                deferred_ops,
                                dst_clone_id=(
                                    dst_info[8]
                                    if src_st.st_dev == dst_info[2]
                                    else 0
                                ),
                                dst_fp_ok=fp_ok,
                            ):
                                if fp_state is not None:
                                    fp_state[1] += 1
                                    if not fp_ok:
                                        fp_state[0] = 1
                                continue
                        if fp_state is not None:
                            fp_state[0] = 1
                            fp_state[1] += 1
                        _atomic_replace_regular(
                            src_path,
                            src_st,
                            dst_dir,
                            name,
                            dst_path,
                            dst_info is not None and dst_info[0] == _VDIR,
                            unmasked,
                        )
                    else:
                        raise SystemExit(
                            f"unsupported non-regular entry in preview source: {src_path}"
                        )
                else:
                    name = fsdecode(raw_name)
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {src_dir}{sep}{name}"
                    )

            n_warm_b = len(subdirs_warm_b)
            if (
                n_warm_b >= _WARM_PARALLEL_SKILL_THRESHOLD
                and _can_parallel_warm()
                and _SHARD_POOL_CALL_LOCK.acquire(False)
            ):
                try:
                    ops_per_sub: list[list[tuple[object, ...]]] = [
                        [] for _ in range(n_warm_b)
                    ]
                    fp_per_sub: list[list[int]] = [
                        [0, 0] for _ in range(n_warm_b)
                    ]
                    exc_per_sub: list[BaseException | None] = [
                        None
                    ] * n_warm_b
                    worker_stat = _ORIG_OS_STAT

                    def _run_bulk_range(lo: int, hi: int) -> None:
                        for idx_s in range(lo, hi):
                            (
                                c_src,
                                c_dst,
                                n_anc,
                                c_dev,
                                c_lctime,
                                c_src_emp,
                                c_dst_emp,
                                c_is_vlnk,
                                c_name,
                                c_rel_b,
                            ) = subdirs_warm_b[idx_s]
                            try:
                                if c_is_vlnk:
                                    w_st = worker_stat(c_src)
                                    w_mode = w_st.st_mode
                                    if s_isdir(w_mode):
                                        w_key = (w_st.st_dev, w_st.st_ino)
                                        if w_key in n_anc:
                                            raise SystemExit(
                                                f"symlink cycle in preview source: {c_src}"
                                            )
                                        n_anc = n_anc | {w_key}
                                        c_dev = w_st.st_dev
                                    elif s_isreg(w_mode):
                                        fp_per_sub[idx_s][0] = 1
                                        fp_per_sub[idx_s][1] += 1
                                        ops_per_sub[idx_s].append(
                                            (
                                                "replace_file",
                                                c_src,
                                                w_st,
                                                dst_dir,
                                                c_name,
                                                c_dst,
                                                True,
                                            )
                                        )
                                        continue
                                    else:
                                        raise SystemExit(
                                            f"unsupported non-regular entry in preview source: {c_src}"
                                        )
                                _diff_plugin_dir_warm_ro(
                                    c_src,
                                    c_dst,
                                    n_anc,
                                    now_ns,
                                    ops_per_sub[idx_s],
                                    parent_dev=c_dev,
                                    dir_link_ctime_ns=c_lctime,
                                    use_bulk=True,
                                    src_known_empty=c_src_emp,
                                    dst_known_empty=c_dst_emp,
                                    rel_prefix_b=c_rel_b,
                                    prev_fp=prev_fp,
                                    fp_state=fp_per_sub[idx_s],
                                )
                            except BaseException as exc_s:
                                exc_per_sub[idx_s] = exc_s

                    shard_fns = []
                    for shard_id in range(4):
                        lo = (n_warm_b * shard_id) // 4
                        hi = (n_warm_b * (shard_id + 1)) // 4
                        if lo < hi:
                            shard_fns.append(
                                lambda a=lo, b=hi: _run_bulk_range(a, b)
                            )
                    _get_shard_pool().run_shards(shard_fns)
                finally:
                    _SHARD_POOL_CALL_LOCK.release()

                for idx_s in range(n_warm_b):
                    if exc_per_sub[idx_s] is not None:
                        raise exc_per_sub[idx_s]  # type: ignore[misc]
                for idx_s in range(n_warm_b):
                    if fp_state is not None:
                        fp_state[0] |= fp_per_sub[idx_s][0]
                        fp_state[1] += fp_per_sub[idx_s][1]
                    sub_ops = ops_per_sub[idx_s]
                    if sub_ops:
                        if fp_state is not None:
                            fp_state[0] = 1
                        _replay_warm_diff_ops(
                            sub_ops,
                            unmasked,
                            clone_disabled,
                            cfr_disabled,
                            deferred_ops,
                        )
            else:
                for (
                    child_src,
                    child_dst,
                    next_ancestors,
                    child_dev,
                    child_link_ctime_ns,
                    c_src_emp,
                    c_dst_emp,
                    c_is_vlnk,
                    c_name,
                    c_rel_b,
                ) in subdirs_warm_b:
                    if c_is_vlnk:
                        seq_st = os_stat(child_src)
                        seq_mode = seq_st.st_mode
                        if s_isdir(seq_mode):
                            seq_key = (seq_st.st_dev, seq_st.st_ino)
                            if seq_key in next_ancestors:
                                raise SystemExit(
                                    f"symlink cycle in preview source: {child_src}"
                                )
                            next_ancestors = next_ancestors | {seq_key}
                            child_dev = seq_st.st_dev
                        elif s_isreg(seq_mode):
                            if fp_state is not None:
                                fp_state[0] = 1
                                fp_state[1] += 1
                            _atomic_replace_regular(
                                child_src,
                                seq_st,
                                dst_dir,
                                c_name,
                                child_dst,
                                True,
                                unmasked,
                            )
                            continue
                        else:
                            raise SystemExit(
                                f"unsupported non-regular entry in preview source: {child_src}"
                            )
                    _sync_plugin_dir_warm(
                        child_src,
                        child_dst,
                        unmasked,
                        next_ancestors,
                        now_ns,
                        clone_disabled,
                        cfr_disabled,
                        parent_dev=child_dev,
                        dir_link_ctime_ns=child_link_ctime_ns,
                        deferred_ops=deferred_ops,
                        src_known_empty=c_src_emp,
                        dst_known_empty=c_dst_emp,
                        rel_prefix_b=c_rel_b,
                        prev_fp=prev_fp,
                        fp_state=fp_state,
                    )

            for (
                child_src,
                child_dst,
                name,
                had_prev_non_dir,
                next_ancestors,
            ) in subdirs_new_b:
                if fp_state is not None:
                    fp_state[0] = 1
                tmp_sub = _mkdir_exclusive_tmp(dst_dir, ".neatlogs-tmp-", name)
                try:
                    _copy_plugin_dir_cold(
                        child_src,
                        tmp_sub,
                        unmasked,
                        next_ancestors,
                        clone_disabled,
                        cfr_disabled,
                    )
                    if had_prev_non_dir:
                        _unlink_force(child_dst, dst_dir)
                    os.replace(tmp_sub, child_dst)
                except BaseException:
                    _rmtree(tmp_sub)
                    raise

            if dst_bulk and fp_state is not None:
                fp_state[0] = 1
            for stale_raw, stale_info in dst_bulk.items():
                stale_name = fsdecode(stale_raw)
                stale_path = f"{dst_dir}{sep}{stale_name}"
                if stale_info[0] == _VDIR:
                    _rmtree(stale_path)
                else:
                    _unlink_force(stale_path, dst_dir)
            if own_deferred and deferred_ops:
                if fp_state is not None:
                    fp_state[0] = 1
                _replay_warm_diff_ops(
                    deferred_ops, unmasked, clone_disabled, cfr_disabled
                )
            return

    if ancestor_inos is None:
        ancestor_inos = frozenset(ino for _, ino in ancestors)
    use_inode_prefilter = (
        parent_dev is not None and os.lstat is _ORIG_OS_LSTAT
    )

    with os.scandir(dst_dir) as it:
        dst_entries = {entry.name: entry for entry in it}
    pop_dst = dst_entries.pop
    defer_scandir_vlnk = (
        len(dst_entries) >= _WARM_PARALLEL_SKILL_THRESHOLD
        and _can_parallel_warm()
    )

    subdirs_warm: list[
        tuple[
            str,
            str,
            frozenset[tuple[int, int]],
            int | None,
            frozenset[int],
            int,
            os.DirEntry[str] | None,
            str,
            bytes,
        ]
    ] = []
    subdirs_new: list[
        tuple[
            str,
            str,
            str,
            os.DirEntry[str] | None,
            frozenset[tuple[int, int]],
        ]
    ] = []

    with os.scandir(src_dir) as it:
        for src_entry in it:
            name = src_entry.name
            if name == "evals":
                continue
            dst_entry = pop_dst(name, None)
            raw_n = fsencode(name)

            if src_entry.is_file(follow_symlinks=False):
                src_st = src_entry.stat(follow_symlinks=False)
                if dst_entry is not None and dst_entry.is_file(
                    follow_symlinks=False
                ):
                    dst_st = dst_entry.stat(follow_symlinks=False)
                    fp_ent = (
                        prev_fp.get(rel_prefix_b + raw_n)
                        if prev_fp is not None
                        else None
                    )
                    fp_ok = (
                        fp_ent is not None
                        and fp_ent[0] == dst_st.st_ino
                        and fp_ent[1] == dst_st.st_ctime_ns
                        and fp_ent[2] == dst_st.st_size
                    )
                    if _warm_file_unchanged(
                        src_entry.path,
                        src_st,
                        dst_entry.path,
                        dst_st,
                        now_ns,
                        dir_link_ctime_ns,
                        deferred_ops,
                        dst_fp_ok=fp_ok,
                    ):
                        if fp_state is not None:
                            fp_state[1] += 1
                            if not fp_ok:
                                fp_state[0] = 1
                        continue
                if fp_state is not None:
                    fp_state[0] = 1
                    fp_state[1] += 1
                _atomic_replace_regular(
                    src_entry.path,
                    src_st,
                    dst_dir,
                    name,
                    f"{dst_dir}{sep}{name}",
                    dst_entry is not None
                    and dst_entry.is_dir(follow_symlinks=False),
                    unmasked,
                )
            elif src_entry.is_dir(follow_symlinks=False):
                if use_inode_prefilter:
                    ino = src_entry.inode()
                    if ino in ancestor_inos:
                        src_st = src_entry.stat(follow_symlinks=False)
                        key = (src_st.st_dev, src_st.st_ino)
                        if key in ancestors:
                            raise SystemExit(
                                f"symlink cycle in preview source: {src_entry.path}"
                            )
                        child_dev: int | None = src_st.st_dev
                    else:
                        assert parent_dev is not None
                        key = (parent_dev, ino)
                        child_dev = parent_dev
                else:
                    src_st = src_entry.stat(follow_symlinks=False)
                    key = (src_st.st_dev, src_st.st_ino)
                    if key in ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {src_entry.path}"
                        )
                    child_dev = src_st.st_dev
                next_ancestors = ancestors | {key}
                next_inos = ancestor_inos | {key[1]}
                if dst_entry is not None and dst_entry.is_dir(
                    follow_symlinks=False
                ):
                    subdirs_warm.append(
                        (
                            src_entry.path,
                            dst_entry.path,
                            next_ancestors,
                            child_dev,
                            next_inos,
                            dir_link_ctime_ns,
                            None,
                            name,
                            rel_prefix_b + raw_n + b"/",
                        )
                    )
                else:
                    if fp_state is not None:
                        fp_state[0] = 1
                    subdirs_new.append(
                        (
                            src_entry.path,
                            f"{dst_dir}{sep}{name}",
                            name,
                            dst_entry,
                            next_ancestors,
                        )
                    )
            elif src_entry.is_symlink():
                if (
                    defer_scandir_vlnk
                    and dst_entry is not None
                    and dst_entry.is_dir(follow_symlinks=False)
                ):
                    subdirs_warm.append(
                        (
                            src_entry.path,
                            dst_entry.path,
                            ancestors,
                            None,
                            ancestor_inos,
                            dir_link_ctime_ns,
                            src_entry,
                            name,
                            rel_prefix_b + raw_n + b"/",
                        )
                    )
                    continue
                src_st = os_stat(src_entry.path)
                mode = src_st.st_mode
                raw_link_ctime = src_entry.stat(follow_symlinks=False).st_ctime_ns
                eff_link_ctime = (
                    dir_link_ctime_ns
                    if dir_link_ctime_ns > raw_link_ctime
                    else raw_link_ctime
                )
                if s_isdir(mode):
                    key = (src_st.st_dev, src_st.st_ino)
                    if key in ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {src_entry.path}"
                        )
                    next_ancestors = ancestors | {key}
                    next_inos = ancestor_inos | {key[1]}
                    if dst_entry is not None and dst_entry.is_dir(
                        follow_symlinks=False
                    ):
                        subdirs_warm.append(
                            (
                                src_entry.path,
                                dst_entry.path,
                                next_ancestors,
                                src_st.st_dev,
                                next_inos,
                                eff_link_ctime,
                                None,
                                name,
                                rel_prefix_b + raw_n + b"/",
                            )
                        )
                    else:
                        if fp_state is not None:
                            fp_state[0] = 1
                        subdirs_new.append(
                            (
                                src_entry.path,
                                f"{dst_dir}{sep}{name}",
                                name,
                                dst_entry,
                                next_ancestors,
                            )
                        )
                elif s_isreg(mode):
                    if dst_entry is not None and dst_entry.is_file(
                        follow_symlinks=False
                    ):
                        dst_st = dst_entry.stat(follow_symlinks=False)
                        fp_ent = (
                            prev_fp.get(rel_prefix_b + raw_n)
                            if prev_fp is not None
                            else None
                        )
                        fp_ok = (
                            fp_ent is not None
                            and fp_ent[0] == dst_st.st_ino
                            and fp_ent[1] == dst_st.st_ctime_ns
                            and fp_ent[2] == dst_st.st_size
                        )
                        if _warm_file_unchanged(
                            src_entry.path,
                            src_st,
                            dst_entry.path,
                            dst_st,
                            now_ns,
                            eff_link_ctime,
                            deferred_ops,
                            dst_fp_ok=fp_ok,
                        ):
                            if fp_state is not None:
                                fp_state[1] += 1
                                if not fp_ok:
                                    fp_state[0] = 1
                            continue
                    if fp_state is not None:
                        fp_state[0] = 1
                        fp_state[1] += 1
                    _atomic_replace_regular(
                        src_entry.path,
                        src_st,
                        dst_dir,
                        name,
                        f"{dst_dir}{sep}{name}",
                        dst_entry is not None
                        and dst_entry.is_dir(follow_symlinks=False),
                        unmasked,
                    )
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {src_entry.path}"
                    )
            else:
                src_st = os_stat(src_entry.path)
                mode = src_st.st_mode
                if s_isdir(mode):
                    key = (src_st.st_dev, src_st.st_ino)
                    if key in ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {src_entry.path}"
                        )
                    next_ancestors = ancestors | {key}
                    next_inos = ancestor_inos | {key[1]}
                    if dst_entry is not None and dst_entry.is_dir(
                        follow_symlinks=False
                    ):
                        subdirs_warm.append(
                            (
                                src_entry.path,
                                dst_entry.path,
                                next_ancestors,
                                src_st.st_dev,
                                next_inos,
                                dir_link_ctime_ns,
                                None,
                                name,
                                rel_prefix_b + raw_n + b"/",
                            )
                        )
                    else:
                        if fp_state is not None:
                            fp_state[0] = 1
                        subdirs_new.append(
                            (
                                src_entry.path,
                                f"{dst_dir}{sep}{name}",
                                name,
                                dst_entry,
                                next_ancestors,
                            )
                        )
                elif s_isreg(mode):
                    _sync_file_entry_warm(
                        src_entry.path,
                        src_st,
                        dst_dir,
                        name,
                        dst_entry,
                        unmasked,
                        now_ns,
                        dir_link_ctime_ns,
                        deferred_ops,
                        rel_bytes=rel_prefix_b + raw_n,
                        prev_fp=prev_fp,
                        fp_state=fp_state,
                    )
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {src_entry.path}"
                    )

    n_warm = len(subdirs_warm)
    if (
        n_warm >= _WARM_PARALLEL_SKILL_THRESHOLD
        and _can_parallel_warm()
        and _SHARD_POOL_CALL_LOCK.acquire(False)
    ):
        try:
            ops_per_sub_s: list[list[tuple[object, ...]]] = [
                [] for _ in range(n_warm)
            ]
            fp_per_sub_s: list[list[int]] = [
                [0, 0] for _ in range(n_warm)
            ]
            exc_per_sub_s: list[BaseException | None] = [None] * n_warm
            worker_stat_s = _ORIG_OS_STAT

            def _run_scandir_range(lo: int, hi: int) -> None:
                for idx_s in range(lo, hi):
                    (
                        c_src,
                        c_dst,
                        n_anc,
                        c_dev,
                        n_inos,
                        c_lctime,
                        c_sym_ent,
                        c_name,
                        c_rel_b,
                    ) = subdirs_warm[idx_s]
                    try:
                        if c_sym_ent is not None:
                            w_st = worker_stat_s(c_src)
                            raw_lc = c_sym_ent.stat(
                                follow_symlinks=False
                            ).st_ctime_ns
                            if raw_lc > c_lctime:
                                c_lctime = raw_lc
                            w_mode = w_st.st_mode
                            if s_isdir(w_mode):
                                w_key = (w_st.st_dev, w_st.st_ino)
                                if w_key in n_anc:
                                    raise SystemExit(
                                        f"symlink cycle in preview source: {c_src}"
                                    )
                                n_anc = n_anc | {w_key}
                                n_inos = n_inos | {w_key[1]}
                                c_dev = w_st.st_dev
                            elif s_isreg(w_mode):
                                fp_per_sub_s[idx_s][0] = 1
                                fp_per_sub_s[idx_s][1] += 1
                                ops_per_sub_s[idx_s].append(
                                    (
                                        "replace_file",
                                        c_src,
                                        w_st,
                                        dst_dir,
                                        c_name,
                                        c_dst,
                                        True,
                                    )
                                )
                                continue
                            else:
                                raise SystemExit(
                                    f"unsupported non-regular entry in preview source: {c_src}"
                                )
                        _diff_plugin_dir_warm_ro(
                            c_src,
                            c_dst,
                            n_anc,
                            now_ns,
                            ops_per_sub_s[idx_s],
                            parent_dev=c_dev,
                            ancestor_inos=n_inos,
                            dir_link_ctime_ns=c_lctime,
                            use_bulk=False,
                            rel_prefix_b=c_rel_b,
                            prev_fp=prev_fp,
                            fp_state=fp_per_sub_s[idx_s],
                        )
                    except BaseException as exc_s:
                        exc_per_sub_s[idx_s] = exc_s

            shard_fns_s = []
            for shard_id in range(4):
                lo = (n_warm * shard_id) // 4
                hi = (n_warm * (shard_id + 1)) // 4
                if lo < hi:
                    shard_fns_s.append(
                        lambda a=lo, b=hi: _run_scandir_range(a, b)
                    )
            _get_shard_pool().run_shards(shard_fns_s)
        finally:
            _SHARD_POOL_CALL_LOCK.release()

        for idx_s in range(n_warm):
            if exc_per_sub_s[idx_s] is not None:
                raise exc_per_sub_s[idx_s]  # type: ignore[misc]
        for idx_s in range(n_warm):
            if fp_state is not None:
                fp_state[0] |= fp_per_sub_s[idx_s][0]
                fp_state[1] += fp_per_sub_s[idx_s][1]
            sub_ops_s = ops_per_sub_s[idx_s]
            if sub_ops_s:
                if fp_state is not None:
                    fp_state[0] = 1
                _replay_warm_diff_ops(
                    sub_ops_s,
                    unmasked,
                    clone_disabled,
                    cfr_disabled,
                    deferred_ops,
                )
    else:
        for (
            child_src,
            child_dst,
            next_ancestors,
            child_dev,
            next_inos,
            child_link_ctime_ns,
            c_sym_ent,
            c_name,
            c_rel_b,
        ) in subdirs_warm:
            if c_sym_ent is not None:
                seq_st = os_stat(child_src)
                raw_lc = c_sym_ent.stat(follow_symlinks=False).st_ctime_ns
                if raw_lc > child_link_ctime_ns:
                    child_link_ctime_ns = raw_lc
                seq_mode = seq_st.st_mode
                if s_isdir(seq_mode):
                    seq_key = (seq_st.st_dev, seq_st.st_ino)
                    if seq_key in next_ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {child_src}"
                        )
                    next_ancestors = next_ancestors | {seq_key}
                    next_inos = next_inos | {seq_key[1]}
                    child_dev = seq_st.st_dev
                elif s_isreg(seq_mode):
                    if fp_state is not None:
                        fp_state[0] = 1
                        fp_state[1] += 1
                    _atomic_replace_regular(
                        child_src,
                        seq_st,
                        dst_dir,
                        c_name,
                        child_dst,
                        True,
                        unmasked,
                    )
                    continue
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {child_src}"
                    )
            _sync_plugin_dir_warm(
                child_src,
                child_dst,
                unmasked,
                next_ancestors,
                now_ns,
                clone_disabled,
                cfr_disabled,
                parent_dev=child_dev,
                ancestor_inos=next_inos,
                dir_link_ctime_ns=child_link_ctime_ns,
                deferred_ops=deferred_ops,
                rel_prefix_b=c_rel_b,
                prev_fp=prev_fp,
                fp_state=fp_state,
            )

    for child_src, child_dst, name, prev_dst_entry, next_ancestors in subdirs_new:
        if fp_state is not None:
            fp_state[0] = 1
        tmp_sub = _mkdir_exclusive_tmp(dst_dir, ".neatlogs-tmp-", name)
        try:
            _copy_plugin_dir_cold(
                child_src,
                tmp_sub,
                unmasked,
                next_ancestors,
                clone_disabled,
                cfr_disabled,
            )
            if prev_dst_entry is not None:
                _unlink_force(prev_dst_entry.path, dst_dir)
            os.replace(tmp_sub, child_dst)
        except BaseException:
            _rmtree(tmp_sub)
            raise

    if dst_entries and fp_state is not None:
        fp_state[0] = 1
    for stale_entry in dst_entries.values():
        if stale_entry.is_dir(follow_symlinks=False):
            _rmtree(stale_entry.path)
        else:
            _unlink_force(stale_entry.path, dst_dir)
    if own_deferred and deferred_ops:
        if fp_state is not None:
            fp_state[0] = 1
        _replay_warm_diff_ops(
            deferred_ops, unmasked, clone_disabled, cfr_disabled
        )


def _ensure_real_subdir(
    parent_dir: str,
    name: str,
    existing_entry: os.DirEntry[str] | None,
    fp_state: list[int] | None = None,
) -> str:
    child_dir = os.path.join(parent_dir, name)
    if existing_entry is None:
        if fp_state is not None:
            fp_state[0] = 1
        os.mkdir(child_dir, 0o755)
    elif not existing_entry.is_dir(follow_symlinks=False):
        if fp_state is not None:
            fp_state[0] = 1
        _unlink_force(existing_entry.path, parent_dir)
        os.mkdir(child_dir, 0o755)
    return child_dir


def _get_fp_structs():
    global _FP_STRUCTS
    s = _FP_STRUCTS
    if s is None:
        import struct
        import zlib

        rec_st = struct.Struct("<Qqq")
        crc_st = struct.Struct("<I")
        s = (rec_st.pack, rec_st.unpack_from, crc_st.pack, crc_st.unpack_from, zlib.crc32)
        _FP_STRUCTS = s
    return s


def _parse_marker_fingerprints(
    raw: bytes,
) -> dict[bytes, tuple[int, int, int]] | None:
    prefix = _MARKER_BYTES + _MARKER_FP_MAGIC
    min_len = len(prefix) + 4
    if len(raw) < min_len or not raw.startswith(prefix):
        return None
    _rec_pack, rec_unpack, _crc_pack, crc_unpack, crc32_fn = _get_fp_structs()
    body_end = len(raw) - 4
    if (crc32_fn(memoryview(raw)[:body_end]) & 0xFFFFFFFF) != crc_unpack(
        raw, body_end
    )[0]:
        return None
    fp: dict[bytes, tuple[int, int, int]] = {}
    pos = len(prefix)
    while pos < body_end:
        nul = raw.find(b"\x00", pos, body_end)
        if nul <= pos or nul + 25 > body_end:
            return None
        fp[raw[pos:nul]] = rec_unpack(raw, nul + 1)
        pos = nul + 25
    return fp


def _read_marker_fingerprints(
    marker_entry: os.DirEntry[str],
) -> tuple[bytes | None, dict[bytes, tuple[int, int, int]] | None]:
    try:
        mst = marker_entry.stat(follow_symlinks=False)
    except OSError:
        return (None, None)
    if (
        not stat.S_ISREG(mst.st_mode)
        or mst.st_size < len(_MARKER_BYTES)
        or mst.st_size > _MARKER_MAX_BYTES
    ):
        return (None, None)
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | _O_BINARY
    )
    try:
        fd = _ORIG_OS_OPEN(marker_entry.path, open_flags)
    except OSError:
        return (None, None)
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or fst.st_dev != mst.st_dev
            or fst.st_ino != mst.st_ino
            or fst.st_size != mst.st_size
        ):
            return (None, None)
        chunks: list[bytes] = []
        total = 0
        target_plus_one = mst.st_size + 1
        while total < target_plus_one:
            chunk = _ORIG_OS_READ(fd, min(target_plus_one - total, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total != mst.st_size:
            return (None, None)
        raw = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        return (raw, _parse_marker_fingerprints(raw))
    except OSError:
        return (None, None)
    finally:
        try:
            _ORIG_OS_CLOSE(fd)
        except OSError:
            pass


def _build_marker_bytes_for_out(root_dir_str: str) -> bytes:
    rec_pack, _rec_unpack, crc_pack, _crc_unpack, crc32_fn = _get_fp_structs()
    sep = _SEP
    fsdecode = os.fsdecode
    fsencode = os.fsencode
    use_bulk = _can_use_getattrlistbulk()
    records: list[tuple[bytes, int, int, int]] = []
    stack: list[tuple[str, bytes]] = [(root_dir_str, b"")]
    while stack:
        curr_dir, curr_prefix = stack.pop()
        if use_bulk:
            bulk = _bulk_scan_dir_darwin(curr_dir)
            if bulk is not None:
                for raw_name, info in bulk.items():
                    if not curr_prefix and raw_name == b".neatlogs-preview":
                        continue
                    objtype = info[0]
                    if objtype == _VDIR:
                        if info[7] == 0:
                            continue
                        stack.append(
                            (
                                f"{curr_dir}{sep}{fsdecode(raw_name)}",
                                curr_prefix + raw_name + b"/",
                            )
                        )
                    elif objtype == _VREG:
                        records.append(
                            (
                                curr_prefix + raw_name,
                                info[3],
                                info[6],
                                info[4],
                            )
                        )
                continue
        with _ORIG_OS_SCANDIR(curr_dir) as it:
            for entry in it:
                if not curr_prefix and entry.name == _MARKER_NAME:
                    continue
                raw_n = fsencode(entry.name)
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    stack.append((entry.path, curr_prefix + raw_n + b"/"))
                elif stat.S_ISREG(st.st_mode):
                    records.append(
                        (
                            curr_prefix + raw_n,
                            st.st_ino,
                            st.st_ctime_ns,
                            st.st_size,
                        )
                    )
    records.sort(key=lambda item: item[0])
    chunks: list[bytes] = [_MARKER_BYTES, _MARKER_FP_MAGIC]
    append = chunks.append
    for rel_b, ino, ctime_ns, sz in records:
        append(rel_b)
        append(b"\x00")
        append(rec_pack(ino, ctime_ns, sz))
    body = b"".join(chunks)
    return body + crc_pack(crc32_fn(body) & 0xFFFFFFFF)


def _write_marker_atomic(dst_dir: str, payload: bytes = _MARKER_BYTES) -> None:
    fd, tmp_path = _open_exclusive_tmp(
        dst_dir, ".neatlogs-tmp-", _MARKER_NAME, 0o644
    )
    fd_open = True
    try:
        _write_all(fd, payload)
        os.close(fd)
        fd_open = False
        os.replace(tmp_path, os.path.join(dst_dir, _MARKER_NAME))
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


def _update_marker_preserve_inode(dst_dir: str, payload: bytes) -> None:
    marker_path = os.path.join(dst_dir, _MARKER_NAME)
    open_flags = (
        os.O_WRONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | _O_BINARY
    )
    fd = -1
    try:
        fd = os.open(marker_path, open_flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            os.close(fd)
            fd = -1
        else:
            _write_all(fd, payload)
            if fst.st_size > len(payload):
                os.ftruncate(fd, len(payload))
            os.close(fd)
            return
    except OSError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    _write_marker_atomic(dst_dir, payload)


def build(out: Path) -> Path:
    out = Path(out)
    out_str = os.fspath(out)
    preview_str = os.fspath(PREVIEW)
    plugin_str = os.fspath(PLUGIN)
    unmasked = [0]
    clone_disabled: list[bool] = [False]
    cfr_disabled: list[bool] = [False]

    try:
        out_lst = os.lstat(out_str)
    except FileNotFoundError:
        out_lst = None

    root_entries: dict[str, os.DirEntry[str]] = {}
    warm_rebuild = False
    if out_lst is not None:
        if not stat.S_ISDIR(out_lst.st_mode):
            raise SystemExit(
                f"{out} is not empty and was not built by this script"
            )
        with os.scandir(out_str) as it:
            for entry in it:
                root_entries[entry.name] = entry
        if root_entries:
            marker_entry = root_entries.get(_MARKER_NAME)
            if (
                marker_entry is None
                or marker_entry.is_symlink()
                or not marker_entry.is_file(follow_symlinks=False)
            ):
                raise SystemExit(
                    f"{out} is not empty and was not built by this script"
                )
            warm_rebuild = True

    plugin_lst = os.lstat(plugin_str)
    if stat.S_ISLNK(plugin_lst.st_mode):
        plugin_link_ctime_ns = plugin_lst.st_ctime_ns
        plugin_st = os.stat(plugin_str)
    else:
        plugin_link_ctime_ns = 0
        plugin_st = plugin_lst
    if not stat.S_ISDIR(plugin_st.st_mode):
        raise SystemExit(f"preview plugin source is not a directory: {PLUGIN}")
    initial_ancestors = frozenset({(plugin_st.st_dev, plugin_st.st_ino)})
    initial_inos = frozenset({plugin_st.st_ino})

    if not warm_rebuild:
        populate_in_place = out_lst is not None
        if populate_in_place:
            stage_dir = out_str
            stage_dev = out_lst.st_dev if out_lst is not None else None
        else:
            abs_out = os.path.abspath(out_str)
            parent_dir = os.path.dirname(abs_out)
            out_name = os.path.basename(abs_out) or "preview"
            os.makedirs(parent_dir, exist_ok=True)
            stage_dir = _mkdir_exclusive_tmp(
                parent_dir, ".neatlogs-tmp-stage-", out_name
            )
            stage_dev = os.lstat(stage_dir).st_dev
        cold_ctx = _ColdTransferCtx(stage_dev, clone_disabled, cfr_disabled)
        try:
            fd_marker = os.open(
                os.path.join(stage_dir, _MARKER_NAME),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
                0o644,
            )
            try:
                _write_all(fd_marker, _MARKER_BYTES)
            finally:
                os.close(fd_marker)

            claude_dir = os.path.join(stage_dir, ".claude-plugin")
            agents_dir = os.path.join(stage_dir, ".agents")
            agents_plugins_dir = os.path.join(agents_dir, "plugins")
            plugin_dst_dir = os.path.join(stage_dir, "neatlogs")
            os.mkdir(claude_dir, 0o755)
            os.mkdir(agents_dir, 0o755)
            os.mkdir(agents_plugins_dir, 0o755)
            os.mkdir(plugin_dst_dir, 0o755)

            _clone_or_copy_top_regular_cold(
                os.path.join(preview_str, ".claude-plugin", "marketplace.json"),
                os.path.join(claude_dir, "marketplace.json"),
                unmasked,
                cold_ctx.cross_clone_disabled,
                cold_ctx.cross_cfr_disabled,
                cold_ctx,
            )
            _clone_or_copy_top_regular_cold(
                os.path.join(
                    preview_str, ".agents", "plugins", "marketplace.json"
                ),
                os.path.join(agents_plugins_dir, "marketplace.json"),
                unmasked,
                cold_ctx.cross_clone_disabled,
                cold_ctx.cross_cfr_disabled,
                cold_ctx,
            )
            _copy_plugin_dir_cold(
                plugin_str,
                plugin_dst_dir,
                unmasked,
                initial_ancestors,
                cold_ctx.cross_clone_disabled,
                cold_ctx.cross_cfr_disabled,
                cold_ctx,
            )
            _update_marker_preserve_inode(
                stage_dir, _build_marker_bytes_for_out(stage_dir)
            )
            if not populate_in_place:
                os.replace(stage_dir, abs_out)
        except BaseException:
            if populate_in_place:
                try:
                    with os.scandir(stage_dir) as cleanup_it:
                        cleanup_entries = list(cleanup_it)
                except OSError:
                    cleanup_entries = []
                for entry in cleanup_entries:
                    if entry.is_dir(follow_symlinks=False):
                        _rmtree(entry.path)
                    else:
                        _unlink_force(entry.path, stage_dir)
            else:
                _rmtree(stage_dir)
            raise
        return out

    # Warm incremental rebuild: NEVER unlink .neatlogs-preview.
    now_ns = time.time_ns()
    deferred_heals: list[tuple[object, ...]] = []
    marker_entry = root_entries.pop(_MARKER_NAME)
    raw_prev_marker, prev_fp = _read_marker_fingerprints(marker_entry)
    fp_state = [1 if prev_fp is None else 0, 0]

    claude_dir = _ensure_real_subdir(
        out_str,
        ".claude-plugin",
        root_entries.pop(".claude-plugin", None),
        fp_state,
    )
    _sync_single_file_dir_warm(
        os.path.join(preview_str, ".claude-plugin", "marketplace.json"),
        claude_dir,
        "marketplace.json",
        unmasked,
        now_ns,
        deferred_heals,
        rel_bytes=b".claude-plugin/marketplace.json",
        prev_fp=prev_fp,
        fp_state=fp_state,
    )

    agents_dir = _ensure_real_subdir(
        out_str, ".agents", root_entries.pop(".agents", None), fp_state
    )
    agents_plugins_entry: os.DirEntry[str] | None = None
    agents_stale_dirs: list[str] = []
    agents_stale_files: list[str] = []
    with os.scandir(agents_dir) as it:
        for entry in it:
            if entry.name == "plugins":
                agents_plugins_entry = entry
            elif entry.is_dir(follow_symlinks=False):
                agents_stale_dirs.append(entry.path)
            else:
                agents_stale_files.append(entry.path)

    agents_plugins_dir = _ensure_real_subdir(
        agents_dir, "plugins", agents_plugins_entry, fp_state
    )
    _sync_single_file_dir_warm(
        os.path.join(preview_str, ".agents", "plugins", "marketplace.json"),
        agents_plugins_dir,
        "marketplace.json",
        unmasked,
        now_ns,
        deferred_heals,
        rel_bytes=b".agents/plugins/marketplace.json",
        prev_fp=prev_fp,
        fp_state=fp_state,
    )
    if agents_stale_files or agents_stale_dirs:
        fp_state[0] = 1
    for path in agents_stale_files:
        _unlink_force(path, agents_dir)
    for path in agents_stale_dirs:
        _rmtree(path)

    neatlogs_entry = root_entries.pop("neatlogs", None)
    neatlogs_dir = os.path.join(out_str, "neatlogs")
    if neatlogs_entry is not None and neatlogs_entry.is_dir(
        follow_symlinks=False
    ):
        _sync_plugin_dir_warm(
            plugin_str,
            neatlogs_dir,
            unmasked,
            initial_ancestors,
            now_ns,
            clone_disabled,
            cfr_disabled,
            parent_dev=plugin_st.st_dev,
            ancestor_inos=initial_inos,
            dir_link_ctime_ns=plugin_link_ctime_ns,
            deferred_ops=deferred_heals,
            rel_prefix_b=b"neatlogs/",
            prev_fp=prev_fp,
            fp_state=fp_state,
        )
    else:
        fp_state[0] = 1
        tmp_nl = _mkdir_exclusive_tmp(out_str, ".neatlogs-tmp-", "neatlogs")
        try:
            _copy_plugin_dir_cold(
                plugin_str,
                tmp_nl,
                unmasked,
                initial_ancestors,
                clone_disabled,
                cfr_disabled,
            )
            if neatlogs_entry is not None:
                _unlink_force(neatlogs_entry.path, out_str)
            os.replace(tmp_nl, neatlogs_dir)
        except BaseException:
            _rmtree(tmp_nl)
            raise

    if root_entries:
        fp_state[0] = 1
    for stale_entry in root_entries.values():
        if stale_entry.is_dir(follow_symlinks=False):
            _rmtree(stale_entry.path)
        else:
            _unlink_force(stale_entry.path, out_str)

    if deferred_heals:
        fp_state[0] = 1
        _replay_warm_diff_ops(
            deferred_heals, unmasked, clone_disabled, cfr_disabled
        )

    if prev_fp is None or fp_state[0] != 0 or fp_state[1] != len(prev_fp):
        new_marker = _build_marker_bytes_for_out(out_str)
        if new_marker != raw_prev_marker:
            _update_marker_preserve_inode(out_str, new_marker)
    return out


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else list(argv)
    if (
        len(raw_args) == 2
        and raw_args[0] == "--out"
        and not raw_args[1].startswith("-")
    ):
        out_path = Path(raw_args[1]).resolve()
    elif (
        len(raw_args) == 1
        and raw_args[0].startswith("--out=")
        and raw_args[0][6:]
    ):
        out_path = Path(raw_args[0][6:]).resolve()
    else:
        import argparse

        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--out", required=True, type=Path)
        out_path = parser.parse_args(raw_args).out.resolve()
    print(build(out_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
