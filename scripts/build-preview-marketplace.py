"""Assemble the self-contained preview marketplace for the unified neatlogs plugin.

The unified plugin is not listed in the public marketplaces until a compatible CLI is published.
Hosts copy a plugin folder without following links that leave it, so the preview bundles real
copies of the shared skills. Usage: python scripts/build-preview-marketplace.py --out DIR
"""
from __future__ import annotations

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
_COPY_CHUNK_BYTES = 1_048_576
_SEP = os.sep
_O_BINARY = getattr(os, "O_BINARY", 0)
_OPEN_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_ORIG_OS_WRITE = os.write
_ORIG_OS_READ = os.read
_ORIG_OS_OPEN = os.open
_ORIG_OS_CLOSE = os.close
_ORIG_OS_SCANDIR = os.scandir
_ORIG_OS_LSTAT = os.lstat
_ORIG_OS_STAT = os.stat
CLONE_NOFOLLOW = 0x0001
_HAS_COPY_FILE_RANGE = hasattr(os, "copy_file_range")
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
_ATTR_CMN_ACCTIME = 0x00001000
_ATTR_CMN_ACCESSMASK = 0x00020000
_ATTR_CMN_FILEID = 0x02000000
_ATTR_CMN_ERROR = 0x20000000
_ATTR_FILE_DATALENGTH = 0x00000200
_REQ_BULK_CMN = (
    _ATTR_CMN_RETURNED_ATTRS
    | _ATTR_CMN_NAME
    | _ATTR_CMN_DEVID
    | _ATTR_CMN_OBJTYPE
    | _ATTR_CMN_ERROR
    | _ATTR_CMN_MODTIME
    | _ATTR_CMN_CHGTIME
    | _ATTR_CMN_ACCTIME
    | _ATTR_CMN_ACCESSMASK
    | _ATTR_CMN_FILEID
)
_EXPECTED_BULK_CMN = _REQ_BULK_CMN & ~_ATTR_CMN_ERROR
_BULK_BUF_SIZE = 65536
_BULK_SCAN_DISABLED: list[bool] = [False]

_DARWIN_LIBSYSTEM = False
_CTYPES_GET_ERRNO = None
_CTYPES_MOD = None
_BULK_ATTRLIST: bytes = b""
_BULK_HDR_UNPACK = None
_BULK_SIZE_UNPACK = None
_BULK_TLS = None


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
        st_atime_ns: int,
    ) -> None:
        self.st_mode = st_mode
        self.st_dev = st_dev
        self.st_ino = st_ino
        self.st_size = st_size
        self.st_mtime_ns = st_mtime_ns
        self.st_ctime_ns = st_ctime_ns
        self.st_atime_ns = st_atime_ns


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
    global _BULK_ATTRLIST, _BULK_HDR_UNPACK, _BULK_SIZE_UNPACK, _BULK_TLS
    lib = _get_darwin_libsystem()
    if lib is None or _CTYPES_MOD is None:
        return None
    try:
        import struct
        import threading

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
            0,
            _ATTR_FILE_DATALENGTH,
            0,
        )
        _BULK_HDR_UNPACK = struct.Struct("=6IiIiI6qIQ").unpack_from
        _BULK_SIZE_UNPACK = struct.Struct("=q").unpack_from
        _BULK_TLS = threading.local()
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


def _getattrlistbulk_syscall(
    fd: int, attrlist_bytes: bytes, buf, buf_size: int, options: int
) -> int:
    fn = _get_darwin_getattrlistbulk()
    if fn is None:
        return -1
    return fn(fd, attrlist_bytes, buf, buf_size, options)


def _get_bulk_buffer():
    buf_pair = getattr(_BULK_TLS, "buf_pair", None)
    if buf_pair is None:
        raw_buf = _CTYPES_MOD.create_string_buffer(_BULK_BUF_SIZE)
        buf_pair = (raw_buf, memoryview(raw_buf))
        _BULK_TLS.buf_pair = buf_pair
    return buf_pair


def _bulk_scan_dir_darwin(
    dir_path: str,
) -> dict[str, tuple[int, int, int, int, int, int, int, int]] | None:
    """Read all directory entries + lstat metadata in bulk via Darwin getattrlistbulk(2).

    Returns ``None`` on any unsupported VFS, buffer overflow, or syscall error so the
    caller seamlessly falls back to ``os.scandir``.
    """
    try:
        fd = _ORIG_OS_OPEN(dir_path, _OPEN_DIR_FLAGS)
    except OSError:
        return None

    raw_buf, mv = _get_bulk_buffer()
    unpack_hdr = _BULK_HDR_UNPACK
    unpack_size = _BULK_SIZE_UNPACK
    attrlist_bytes = _BULK_ATTRLIST
    expected_cmn = _EXPECTED_BULK_CMN
    objtype_map = _OBJTYPE_TO_IFMT
    fsdecode = os.fsdecode
    entries: dict[str, tuple[int, int, int, int, int, int, int, int]] = {}

    try:
        while True:
            n = _getattrlistbulk_syscall(
                fd, attrlist_bytes, raw_buf, _BULK_BUF_SIZE, 0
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
            for _ in range(n):
                if pos + 100 > _BULK_BUF_SIZE:
                    return None
                (
                    rec_len,
                    ret_cmn,
                    _rv,
                    _rd,
                    ret_file,
                    _rfk,
                    name_off,
                    name_len,
                    devid,
                    objtype,
                    m_sec,
                    m_nsec,
                    c_sec,
                    c_nsec,
                    a_sec,
                    a_nsec,
                    accessmask,
                    fileid,
                ) = unpack_hdr(mv, pos)
                rec_end = pos + rec_len
                if (
                    rec_len < 100
                    or rec_end > _BULK_BUF_SIZE
                    or ret_cmn != expected_cmn
                ):
                    return None

                has_size = (ret_file & _ATTR_FILE_DATALENGTH) != 0
                fixed_end = pos + (108 if has_size else 100)
                ns_start = pos + 24 + name_off
                ns_end = ns_start + name_len
                if name_len == 0 or ns_start < fixed_end or ns_end > rec_end:
                    return None

                if has_size:
                    size = unpack_size(mv, pos + 100)[0]
                elif objtype == _VREG:
                    return None
                else:
                    size = 0

                ifmt = objtype_map.get(objtype)
                if ifmt is None:
                    return None

                raw_name = bytes(mv[ns_start : ns_end - 1])
                if b"\x00" in raw_name:
                    raw_name = raw_name.split(b"\x00", 1)[0]
                name = fsdecode(raw_name)
                if name != "." and name != "..":
                    entries[name] = (
                        objtype,
                        ifmt | (accessmask & 0o7777),
                        devid,
                        fileid,
                        size,
                        m_sec * 1_000_000_000 + m_nsec,
                        c_sec * 1_000_000_000 + c_nsec,
                        a_sec * 1_000_000_000 + a_nsec,
                    )
                pos = rec_end
    finally:
        _ORIG_OS_CLOSE(fd)

    return entries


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


def _rmtree(dir_path: str) -> None:
    try:
        scandir_it = os.scandir(dir_path)
    except FileNotFoundError:
        return
    except PermissionError:
        os.chmod(dir_path, 0o700)
        try:
            scandir_it = os.scandir(dir_path)
        except FileNotFoundError:
            return

    subdirs: list[str] = []
    with scandir_it as it:
        for entry in it:
            if entry.is_dir(follow_symlinks=False):
                subdirs.append(entry.path)
            else:
                _unlink_force(entry.path, dir_path)

    for sub in subdirs:
        _rmtree(sub)

    try:
        os.rmdir(dir_path)
    except FileNotFoundError:
        return
    except PermissionError:
        parent = os.path.dirname(dir_path)
        if parent:
            os.chmod(parent, 0o700)
        os.rmdir(dir_path)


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


def _copy_regular_cold(
    src_path: str,
    dst_path: str,
    src_st: os.stat_result | None,
    unmasked: list[int],
    cfr_disabled: list[bool] | None = None,
) -> None:
    fd_in = os.open(src_path, os.O_RDONLY | _O_BINARY)
    try:
        if src_st is None:
            src_st = os.fstat(fd_in)
            if not stat.S_ISREG(src_st.st_mode):
                raise SystemExit(
                    f"unsupported non-regular entry in preview source: {src_path}"
                )
        src_mode = stat.S_IMODE(src_st.st_mode)
        fd_out = os.open(
            dst_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY,
            src_mode,
        )
        fd_out_open = True
        try:
            _copy_fd_bytes_cold(fd_in, fd_out, src_st.st_size, cfr_disabled)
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


def _clone_or_copy_top_regular_cold(
    src_path: str,
    dst_path: str,
    unmasked: list[int],
    clone_disabled: list[bool] | None = None,
    cfr_disabled: list[bool] | None = None,
) -> None:
    if _can_use_clonefile(clone_disabled):
        try:
            src_lst = os.lstat(src_path)
        except OSError:
            src_lst = None
        if src_lst is not None and stat.S_ISREG(src_lst.st_mode):
            if _try_clonefile_nofollow(src_path, dst_path, clone_disabled):
                return
    _copy_regular_cold(src_path, dst_path, None, unmasked, cfr_disabled)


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


def _inspect_cloneable_subtree(
    src_dir: str,
    ancestors: frozenset[tuple[int, int]],
    expected_dir_imode: int,
    *,
    allow_evals: bool = False,
) -> list[tuple[str, bool]] | None:
    s_imode = stat.S_IMODE
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG
    s_islnk = stat.S_ISLNK
    sep = _SEP
    eval_paths: list[tuple[str, bool]] = []
    stack: list[tuple[str, str, frozenset[tuple[int, int]]]] = [
        (src_dir, "", ancestors)
    ]
    while stack:
        curr_dir, rel_prefix, curr_ancestors = stack.pop()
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
                    rel_eval = f"{rel_prefix}{sep}evals" if rel_prefix else "evals"
                    eval_paths.append((rel_eval, is_eval_dir))
                    continue
                if entry.is_file(follow_symlinks=False):
                    continue
                if entry.is_symlink():
                    return None
                if entry.is_dir(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    key = (st.st_dev, st.st_ino)
                    if key in curr_ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {entry.path}"
                        )
                    if s_imode(st.st_mode) != expected_dir_imode:
                        return None
                    next_rel = (
                        f"{rel_prefix}{sep}{ename}" if rel_prefix else ename
                    )
                    stack.append((entry.path, next_rel, curr_ancestors | {key}))
                else:
                    st = entry.stat(follow_symlinks=False)
                    mode = st.st_mode
                    if s_islnk(mode):
                        return None
                    if s_isreg(mode):
                        continue
                    if s_isdir(mode):
                        key = (st.st_dev, st.st_ino)
                        if key in curr_ancestors:
                            raise SystemExit(
                                f"symlink cycle in preview source: {entry.path}"
                            )
                        if s_imode(mode) != expected_dir_imode:
                            return None
                        next_rel = (
                            f"{rel_prefix}{sep}{ename}" if rel_prefix else ename
                        )
                        stack.append(
                            (entry.path, next_rel, curr_ancestors | {key})
                        )
                    else:
                        raise SystemExit(
                            f"unsupported non-regular entry in preview source: {entry.path}"
                        )
    return eval_paths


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


def _try_bulk_clone_donor_dir(
    src_dir: str,
    dst_dir: str,
    sym_dirs: list[tuple[str, str, os.stat_result, frozenset[tuple[int, int]]]],
    ancestors: frozenset[tuple[int, int]],
    expected_dir_imode: int,
    evals_cache: dict[str, list[tuple[str, bool]] | None],
    clone_disabled: list[bool] | None = None,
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

    max_extra = max(4, len(wanted) // 4)
    matched = 0
    extra_entries: list[tuple[str, bool]] = []
    evals_to_prune: list[tuple[str, bool]] = []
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
                if (
                    d_st.st_dev != w_st.st_dev
                    or d_st.st_ino != w_st.st_ino
                    or s_imode(d_st.st_mode) != expected_dir_imode
                ):
                    return None
                sub_evals = _inspect_cloneable_subtree(
                    d_entry.path, w_anc, expected_dir_imode, allow_evals=True
                )
                evals_cache[d_entry.path] = sub_evals
                if sub_evals is None:
                    return None
                for rel_eval, is_eval_dir in sub_evals:
                    evals_to_prune.append(
                        (f"{ename}{sep}{rel_eval}", is_eval_dir)
                    )
                matched += 1
            else:
                if len(extra_entries) >= max_extra:
                    return None
                is_d = d_entry.is_dir(follow_symlinks=False)
                is_f = False if is_d else d_entry.is_file(follow_symlinks=False)
                is_l = False if (is_d or is_f) else d_entry.is_symlink()
                if not (is_d or is_f or is_l):
                    return None
                extra_entries.append((ename, is_d))

    if matched != len(wanted):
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
        if evals_to_prune:
            _prune_cloned_evals(dst_dir, evals_to_prune)
    except BaseException:
        _rmtree(dst_dir)
        raise

    return set(wanted)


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
) -> None:
    if (
        not dst_exists
        and _can_use_clonefile(clone_disabled)
        and src_dir_imode == expected_dir_imode
    ):
        direct_evals = _inspect_cloneable_subtree(
            src_dir, ancestors, expected_dir_imode, allow_evals=True
        )
        if direct_evals is not None and _try_clonefile_nofollow(
            src_dir, dst_dir, clone_disabled
        ):
            if direct_evals:
                try:
                    _prune_cloned_evals(dst_dir, direct_evals)
                except BaseException:
                    _rmtree(dst_dir)
                    raise
            return

    sep = _SEP
    os_stat = os.stat
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG
    s_imode = stat.S_IMODE

    reg_files: list[tuple[str, str, os.stat_result | None, bool]] = []
    inline_dirs: list[tuple[str, str, int, frozenset[tuple[int, int]]]] = []
    sym_dirs: list[
        tuple[str, str, os.stat_result, frozenset[tuple[int, int]]]
    ] = []

    with os.scandir(src_dir) as it:
        for entry in it:
            name = entry.name
            if name == "evals":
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
                inline_dirs.append(
                    (name, entry.path, s_imode(st.st_mode), ancestors | {key})
                )
            elif entry.is_symlink():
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
                    inline_dirs.append(
                        (name, entry.path, s_imode(mode), ancestors | {key})
                    )
                elif s_isreg(mode):
                    reg_files.append((name, entry.path, st, False))
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {entry.path}"
                    )

    evals_cache: dict[str, list[tuple[str, bool]] | None] = {}
    cloned_names: set[str] | None = None
    if not dst_exists and _can_use_clonefile(clone_disabled) and len(sym_dirs) >= 8:
        cloned_names = _try_bulk_clone_donor_dir(
            src_dir,
            dst_dir,
            sym_dirs,
            ancestors,
            expected_dir_imode,
            evals_cache,
            clone_disabled,
        )
        if cloned_names is not None:
            dst_exists = True

    if not dst_exists:
        os.mkdir(dst_dir, 0o755)

    copy_reg = _copy_regular_cold
    for name, fpath, fst, is_sym in reg_files:
        dst_child = f"{dst_dir}{sep}{name}"
        if _can_use_clonefile(clone_disabled):
            clone_src = os.path.realpath(fpath) if is_sym else fpath
            if _try_clonefile_nofollow(clone_src, dst_child, clone_disabled):
                continue
        copy_reg(fpath, dst_child, fst, unmasked, cfr_disabled)

    for name, dpath, d_imode, next_anc in inline_dirs:
        _materialize_dir_cold(
            dpath,
            f"{dst_dir}{sep}{name}",
            d_imode,
            unmasked,
            next_anc,
            expected_dir_imode,
            clone_disabled=clone_disabled,
            cfr_disabled=cfr_disabled,
        )

    for name, spath, sst, next_anc in sym_dirs:
        if cloned_names is not None and name in cloned_names:
            continue
        dst_child = f"{dst_dir}{sep}{name}"
        if (
            _can_use_clonefile(clone_disabled)
            and s_imode(sst.st_mode) == expected_dir_imode
        ):
            try:
                real_d = os.path.realpath(spath)
            except OSError:
                real_d = ""
            if real_d:
                if real_d in evals_cache:
                    sub_evals = evals_cache[real_d]
                else:
                    sub_evals = _inspect_cloneable_subtree(
                        real_d, next_anc, expected_dir_imode, allow_evals=True
                    )
                    evals_cache[real_d] = sub_evals
                if sub_evals is not None and _try_clonefile_nofollow(
                    real_d, dst_child, clone_disabled
                ):
                    if sub_evals:
                        try:
                            _prune_cloned_evals(dst_child, sub_evals)
                        except BaseException:
                            _rmtree(dst_child)
                            raise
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
        )


def _copy_plugin_dir_cold(
    src_dir: str,
    dst_dir: str,
    unmasked: list[int],
    ancestors: frozenset[tuple[int, int]],
    clone_disabled: list[bool] | None = None,
    cfr_disabled: list[bool] | None = None,
) -> None:
    expected_dir_imode = stat.S_IMODE(os.lstat(dst_dir).st_mode)
    _materialize_dir_cold(
        src_dir,
        dst_dir,
        -1,
        unmasked,
        ancestors,
        expected_dir_imode,
        dst_exists=True,
        clone_disabled=clone_disabled,
        cfr_disabled=cfr_disabled,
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


def _bytes_match_on_disk(src_path: str, dst_path: str, sz: int) -> bool:
    if sz == 0:
        return True
    try:
        src_bytes = _read_regular_unchanged_bytes(src_path, sz)
        if src_bytes is None:
            return False
        dst_bytes = _read_regular_unchanged_bytes(dst_path, sz)
        return dst_bytes is not None and src_bytes == dst_bytes
    except OSError:
        return False


def _warm_file_unchanged(
    src_path: str,
    src_st,
    dst_path: str,
    dst_st,
    now_ns: int,
    link_ctime_ns: int = 0,
) -> bool:
    src_mtime_ns = src_st.st_mtime_ns
    if (
        src_mtime_ns != dst_st.st_mtime_ns
        or src_st.st_size != dst_st.st_size
        or src_st.st_mode != dst_st.st_mode
    ):
        return False
    dst_ctime_ns = dst_st.st_ctime_ns
    eff_src_ctime_ns = (
        link_ctime_ns
        if link_ctime_ns > src_st.st_ctime_ns
        else src_st.st_ctime_ns
    )
    if (
        (now_ns - src_mtime_ns) >= 1_000_000_000
        and eff_src_ctime_ns < dst_ctime_ns
        and (dst_ctime_ns % 1_000_000_000) != 0
    ):
        return True
    return _bytes_match_on_disk(src_path, dst_path, src_st.st_size)


def _sync_file_entry_warm(
    src_path: str,
    src_st: os.stat_result,
    dst_dir: str,
    name: str,
    dst_entry: os.DirEntry[str] | None,
    unmasked: list[int],
    now_ns: int,
    link_ctime_ns: int = 0,
) -> None:
    dst_is_dir = False
    if dst_entry is not None:
        if dst_entry.is_file(follow_symlinks=False):
            dst_st = dst_entry.stat(follow_symlinks=False)
            if _warm_file_unchanged(
                src_path, src_st, dst_entry.path, dst_st, now_ns, link_ctime_ns
            ):
                return
        elif dst_entry.is_dir(follow_symlinks=False):
            dst_is_dir = True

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
    )

    for path in stale_files:
        _unlink_force(path, dst_dir)
    for path in stale_dirs:
        _rmtree(path)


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
) -> None:
    sep = _SEP
    os_stat = os.stat
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG

    if _can_use_getattrlistbulk():
        dst_bulk = _bulk_scan_dir_darwin(dst_dir)
        src_bulk = (
            _bulk_scan_dir_darwin(src_dir) if dst_bulk is not None else None
        )
        if dst_bulk is not None and src_bulk is not None:
            pop_dst_bulk = dst_bulk.pop
            subdirs_warm_b: list[
                tuple[str, str, frozenset[tuple[int, int]], int, int]
            ] = []
            subdirs_new_b: list[
                tuple[str, str, str, bool, frozenset[tuple[int, int]]]
            ] = []

            for name, src_info in src_bulk.items():
                if name == "evals":
                    continue
                dst_info = pop_dst_bulk(name, None)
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
                            if (
                                (now_ns - src_mtime_ns) >= 1_000_000_000
                                and eff_src_ctime_ns < dst_ctime_ns
                                and (dst_ctime_ns % 1_000_000_000) != 0
                            ):
                                continue
                            if _bytes_match_on_disk(
                                f"{src_dir}{sep}{name}",
                                f"{dst_dir}{sep}{name}",
                                src_size,
                            ):
                                continue
                    _atomic_replace_regular(
                        f"{src_dir}{sep}{name}",
                        _BulkStat(
                            src_mode,
                            src_info[2],
                            src_info[3],
                            src_size,
                            src_mtime_ns,
                            src_ctime_ns,
                            src_info[7],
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
                        raise SystemExit(
                            f"symlink cycle in preview source: {src_dir}{sep}{name}"
                        )
                    next_ancestors = ancestors | {key}
                    if dst_info is not None and dst_info[0] == _VDIR:
                        subdirs_warm_b.append(
                            (
                                f"{src_dir}{sep}{name}",
                                f"{dst_dir}{sep}{name}",
                                next_ancestors,
                                src_info[2],
                                dir_link_ctime_ns,
                            )
                        )
                    else:
                        subdirs_new_b.append(
                            (
                                f"{src_dir}{sep}{name}",
                                f"{dst_dir}{sep}{name}",
                                name,
                                dst_info is not None,
                                next_ancestors,
                            )
                        )
                elif src_objtype == _VLNK:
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
                                )
                            )
                        else:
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
                        if dst_info is not None and dst_info[0] == _VREG:
                            src_mtime_ns = src_st.st_mtime_ns
                            if (
                                src_mtime_ns == dst_info[5]
                                and src_st.st_size == dst_info[4]
                                and mode == dst_info[1]
                            ):
                                dst_ctime_ns = dst_info[6]
                                eff_src_ctime_ns = (
                                    entry_link_ctime_ns
                                    if entry_link_ctime_ns > src_st.st_ctime_ns
                                    else src_st.st_ctime_ns
                                )
                                if (
                                    (now_ns - src_mtime_ns) >= 1_000_000_000
                                    and eff_src_ctime_ns < dst_ctime_ns
                                    and (dst_ctime_ns % 1_000_000_000) != 0
                                ):
                                    continue
                                if _bytes_match_on_disk(
                                    src_path,
                                    f"{dst_dir}{sep}{name}",
                                    src_st.st_size,
                                ):
                                    continue
                        _atomic_replace_regular(
                            src_path,
                            src_st,
                            dst_dir,
                            name,
                            f"{dst_dir}{sep}{name}",
                            dst_info is not None and dst_info[0] == _VDIR,
                            unmasked,
                        )
                    else:
                        raise SystemExit(
                            f"unsupported non-regular entry in preview source: {src_path}"
                        )
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {src_dir}{sep}{name}"
                    )

            for (
                child_src,
                child_dst,
                next_ancestors,
                child_dev,
                child_link_ctime_ns,
            ) in subdirs_warm_b:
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
                )

            for (
                child_src,
                child_dst,
                name,
                had_prev_non_dir,
                next_ancestors,
            ) in subdirs_new_b:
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

            for stale_name, stale_info in dst_bulk.items():
                stale_path = f"{dst_dir}{sep}{stale_name}"
                if stale_info[0] == _VDIR:
                    _rmtree(stale_path)
                else:
                    _unlink_force(stale_path, dst_dir)
            return

    if ancestor_inos is None:
        ancestor_inos = frozenset(ino for _, ino in ancestors)
    use_inode_prefilter = (
        parent_dev is not None and os.lstat is _ORIG_OS_LSTAT
    )

    with os.scandir(dst_dir) as it:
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

            if src_entry.is_file(follow_symlinks=False):
                src_st = src_entry.stat(follow_symlinks=False)
                if dst_entry is not None and dst_entry.is_file(
                    follow_symlinks=False
                ):
                    dst_st = dst_entry.stat(follow_symlinks=False)
                    if _warm_file_unchanged(
                        src_entry.path,
                        src_st,
                        dst_entry.path,
                        dst_st,
                        now_ns,
                        dir_link_ctime_ns,
                    ):
                        continue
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
                        )
                    )
                else:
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
                            )
                        )
                    else:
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
                        if _warm_file_unchanged(
                            src_entry.path,
                            src_st,
                            dst_entry.path,
                            dst_st,
                            now_ns,
                            eff_link_ctime,
                        ):
                            continue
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
                            )
                        )
                    else:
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
    ) in subdirs_warm:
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
        )

    for child_src, child_dst, name, prev_dst_entry, next_ancestors in subdirs_new:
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

    for stale_entry in dst_entries.values():
        if stale_entry.is_dir(follow_symlinks=False):
            _rmtree(stale_entry.path)
        else:
            _unlink_force(stale_entry.path, dst_dir)


def _ensure_real_subdir(
    parent_dir: str, name: str, existing_entry: os.DirEntry[str] | None
) -> str:
    child_dir = os.path.join(parent_dir, name)
    if existing_entry is None:
        os.mkdir(child_dir, 0o755)
    elif not existing_entry.is_dir(follow_symlinks=False):
        _unlink_force(existing_entry.path, parent_dir)
        os.mkdir(child_dir, 0o755)
    return child_dir


def _marker_matches_expected_bytes(marker_entry: os.DirEntry[str]) -> bool:
    try:
        mst = marker_entry.stat(follow_symlinks=False)
    except OSError:
        return False
    if not stat.S_ISREG(mst.st_mode) or mst.st_size != len(_MARKER_BYTES):
        return False
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | _O_BINARY
    )
    try:
        fd = _ORIG_OS_OPEN(marker_entry.path, open_flags)
    except OSError:
        return False
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or fst.st_dev != mst.st_dev
            or fst.st_ino != mst.st_ino
            or fst.st_size != len(_MARKER_BYTES)
        ):
            return False
        chunks: list[bytes] = []
        total = 0
        target_plus_one = len(_MARKER_BYTES) + 1
        while total < target_plus_one:
            chunk = _ORIG_OS_READ(fd, target_plus_one - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks) == _MARKER_BYTES
    except OSError:
        return False
    finally:
        try:
            _ORIG_OS_CLOSE(fd)
        except OSError:
            pass


def _write_marker_atomic(dst_dir: str) -> None:
    fd, tmp_path = _open_exclusive_tmp(
        dst_dir, ".neatlogs-tmp-", _MARKER_NAME, 0o644
    )
    fd_open = True
    try:
        _write_all(fd, _MARKER_BYTES)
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
        else:
            abs_out = os.path.abspath(out_str)
            parent_dir = os.path.dirname(abs_out)
            out_name = os.path.basename(abs_out) or "preview"
            os.makedirs(parent_dir, exist_ok=True)
            stage_dir = _mkdir_exclusive_tmp(
                parent_dir, ".neatlogs-tmp-stage-", out_name
            )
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
                clone_disabled,
                cfr_disabled,
            )
            _clone_or_copy_top_regular_cold(
                os.path.join(
                    preview_str, ".agents", "plugins", "marketplace.json"
                ),
                os.path.join(agents_plugins_dir, "marketplace.json"),
                unmasked,
                clone_disabled,
                cfr_disabled,
            )
            _copy_plugin_dir_cold(
                plugin_str,
                plugin_dst_dir,
                unmasked,
                initial_ancestors,
                clone_disabled,
                cfr_disabled,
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
    marker_entry = root_entries.pop(_MARKER_NAME)
    if not _marker_matches_expected_bytes(marker_entry):
        _write_marker_atomic(out_str)

    claude_dir = _ensure_real_subdir(
        out_str, ".claude-plugin", root_entries.pop(".claude-plugin", None)
    )
    _sync_single_file_dir_warm(
        os.path.join(preview_str, ".claude-plugin", "marketplace.json"),
        claude_dir,
        "marketplace.json",
        unmasked,
        now_ns,
    )

    agents_dir = _ensure_real_subdir(
        out_str, ".agents", root_entries.pop(".agents", None)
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
        agents_dir, "plugins", agents_plugins_entry
    )
    _sync_single_file_dir_warm(
        os.path.join(preview_str, ".agents", "plugins", "marketplace.json"),
        agents_plugins_dir,
        "marketplace.json",
        unmasked,
        now_ns,
    )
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
        )
    else:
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

    for stale_entry in root_entries.values():
        if stale_entry.is_dir(follow_symlinks=False):
            _rmtree(stale_entry.path)
        else:
            _unlink_force(stale_entry.path, out_str)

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
