"""Assemble the self-contained preview marketplace for the unified neatlogs plugin.

The unified plugin is not listed in the public marketplaces until a compatible CLI is published.
Hosts copy a plugin folder without following links that leave it, so the preview bundles real
copies of the shared skills. Usage: python scripts/build-preview-marketplace.py --out DIR
"""
from __future__ import annotations

import ctypes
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
_ORIG_OS_WRITE = os.write
_ORIG_OS_OPEN = os.open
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


def _bind_darwin_clonefile():
    if sys.platform != "darwin":
        return None
    for lib_name in ("libSystem.dylib", "/usr/lib/libSystem.B.dylib"):
        try:
            lib = ctypes.CDLL(lib_name, use_errno=True)
            fn = lib.clonefile
            fn.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
            fn.restype = ctypes.c_int
            return fn
        except Exception:
            continue
    return None


_DARWIN_CLONEFILE = _bind_darwin_clonefile()


def _can_use_clonefile(clone_disabled: list[bool] | None = None) -> bool:
    return (
        (clone_disabled is None or not clone_disabled[0])
        and _DARWIN_CLONEFILE is not None
        and os.write is _ORIG_OS_WRITE
        and os.open is _ORIG_OS_OPEN
    )


def _clonefile_syscall(src_path: str, dst_path: str, flags: int = CLONE_NOFOLLOW) -> None:
    rc = _DARWIN_CLONEFILE(os.fsencode(src_path), os.fsencode(dst_path), flags)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), src_path, None, dst_path)


def _write_all(fd: int, data: bytes) -> None:
    total = len(data)
    if not total:
        return
    written = os.write(fd, data)
    if written < total:
        view = memoryview(data)
        while written < total:
            written += os.write(fd, view[written:])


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


def _open_exclusive_tmp(parent_dir: str, prefix: str, name: str, mode: int) -> tuple[int, str]:
    pid = os.getpid()
    safe_name = name[:180]
    attempt = 0
    while True:
        suffix = f"{pid}-{safe_name}" if attempt == 0 else f"{pid}-{attempt}-{safe_name}"
        tmp_path = os.path.join(parent_dir, f"{prefix}{suffix}")
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            return fd, tmp_path
        except FileExistsError:
            attempt += 1


def _mkdir_exclusive_tmp(parent_dir: str, prefix: str, name: str, mode: int = 0o755) -> str:
    pid = os.getpid()
    safe_name = name[:180]
    attempt = 0
    while True:
        suffix = f"{pid}-{safe_name}" if attempt == 0 else f"{pid}-{attempt}-{safe_name}"
        tmp_dir = os.path.join(parent_dir, f"{prefix}{suffix}")
        try:
            os.mkdir(tmp_dir, mode)
            return tmp_dir
        except FileExistsError:
            attempt += 1


def _apply_mode_and_mtime(
    fd_out: int, src_mode: int, src_st: os.stat_result, unmasked: list[int]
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
    read_hint = size_hint + 1 if size_hint <= _COPY_CHUNK_BYTES else _COPY_CHUNK_BYTES
    buf = os.read(fd_in, max(read_hint, 1))
    if buf:
        _write_all(fd_out, buf)
        if size_hint <= 0 or len(buf) != size_hint:
            while True:
                chunk = os.read(fd_in, _COPY_CHUNK_BYTES)
                if not chunk:
                    break
                _write_all(fd_out, chunk)


def _copy_fd_bytes_cold(fd_in: int, fd_out: int, size_hint: int) -> None:
    if size_hint == 0:
        buf = os.read(fd_in, 1)
        if not buf:
            return
        _write_all(fd_out, buf)
        _stream_fd_bytes(fd_in, fd_out, 0)
        return
    if (
        _HAS_COPY_FILE_RANGE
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
            if remaining == 0 and written < step:
                eof_proven = True
                break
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
    src_path: str, dst_path: str, src_st: os.stat_result | None, unmasked: list[int]
) -> None:
    fd_in = os.open(src_path, os.O_RDONLY)
    try:
        if src_st is None:
            src_st = os.fstat(fd_in)
            if not stat.S_ISREG(src_st.st_mode):
                raise SystemExit(f"unsupported non-regular entry in preview source: {src_path}")
        src_mode = stat.S_IMODE(src_st.st_mode)
        fd_out = os.open(dst_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, src_mode)
        fd_out_open = True
        try:
            _copy_fd_bytes_cold(fd_in, fd_out, src_st.st_size)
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
) -> None:
    if _can_use_clonefile(clone_disabled):
        try:
            src_lst = os.lstat(src_path)
        except OSError:
            src_lst = None
        if src_lst is not None and stat.S_ISREG(src_lst.st_mode):
            if _try_clonefile_nofollow(src_path, dst_path, clone_disabled):
                return
    _copy_regular_cold(src_path, dst_path, None, unmasked)


def _atomic_replace_regular(
    src_path: str,
    src_st: os.stat_result,
    dst_dir: str,
    name: str,
    dst_path: str,
    replace_existing_dir: bool,
    unmasked: list[int],
) -> None:
    src_mode = stat.S_IMODE(src_st.st_mode)
    fd_in = os.open(src_path, os.O_RDONLY)
    try:
        fd_out, tmp_path = _open_exclusive_tmp(dst_dir, ".neatlogs-tmp-", name, src_mode)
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


def _is_pure_cloneable_subtree(
    src_dir: str,
    ancestors: frozenset[tuple[int, int]],
    expected_dir_imode: int,
) -> bool:
    s_imode = stat.S_IMODE
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG
    s_islnk = stat.S_ISLNK
    stack: list[tuple[str, frozenset[tuple[int, int]]]] = [(src_dir, ancestors)]
    while stack:
        curr_dir, curr_ancestors = stack.pop()
        with os.scandir(curr_dir) as it:
            for entry in it:
                if entry.name == "evals":
                    return False
                if entry.is_file(follow_symlinks=False):
                    continue
                if entry.is_symlink():
                    return False
                if entry.is_dir(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    key = (st.st_dev, st.st_ino)
                    if key in curr_ancestors:
                        raise SystemExit(
                            f"symlink cycle in preview source: {entry.path}"
                        )
                    if s_imode(st.st_mode) != expected_dir_imode:
                        return False
                    stack.append((entry.path, curr_ancestors | {key}))
                else:
                    st = entry.stat(follow_symlinks=False)
                    mode = st.st_mode
                    if s_islnk(mode):
                        return False
                    if s_isreg(mode):
                        continue
                    if s_isdir(mode):
                        key = (st.st_dev, st.st_ino)
                        if key in curr_ancestors:
                            raise SystemExit(
                                f"symlink cycle in preview source: {entry.path}"
                            )
                        if s_imode(mode) != expected_dir_imode:
                            return False
                        stack.append((entry.path, curr_ancestors | {key}))
                    else:
                        raise SystemExit(
                            f"unsupported non-regular entry in preview source: {entry.path}"
                        )
    return True


def _try_bulk_clone_donor_dir(
    src_dir: str,
    dst_dir: str,
    sym_dirs: list[tuple[str, str, os.stat_result, frozenset[tuple[int, int]]]],
    ancestors: frozenset[tuple[int, int]],
    expected_dir_imode: int,
    pure_cache: dict[str, bool],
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
    if not stat.S_ISDIR(donor_st.st_mode) or (donor_st.st_dev, donor_st.st_ino) in ancestors:
        return None

    max_extra = max(4, len(wanted) // 4)
    matched = 0
    extra_entries: list[tuple[str, bool]] = []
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
                if d_entry.is_symlink() or not d_entry.is_dir(follow_symlinks=False):
                    return None
                d_st = d_entry.stat(follow_symlinks=False)
                if (
                    d_st.st_dev != w_st.st_dev
                    or d_st.st_ino != w_st.st_ino
                    or s_imode(d_st.st_mode) != expected_dir_imode
                ):
                    return None
                is_pure = _is_pure_cloneable_subtree(
                    d_entry.path, w_anc, expected_dir_imode
                )
                pure_cache[d_entry.path] = is_pure
                if not is_pure:
                    return None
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
) -> None:
    if (
        not dst_exists
        and _can_use_clonefile(clone_disabled)
        and src_dir_imode == expected_dir_imode
        and _is_pure_cloneable_subtree(src_dir, ancestors, expected_dir_imode)
        and _try_clonefile_nofollow(src_dir, dst_dir, clone_disabled)
    ):
        return

    sep = _SEP
    os_stat = os.stat
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG
    s_imode = stat.S_IMODE

    reg_files: list[tuple[str, str, os.stat_result | None, bool]] = []
    inline_dirs: list[tuple[str, str, int, frozenset[tuple[int, int]]]] = []
    sym_dirs: list[tuple[str, str, os.stat_result, frozenset[tuple[int, int]]]] = []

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
                    raise SystemExit(f"symlink cycle in preview source: {entry.path}")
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

    pure_cache: dict[str, bool] = {}
    cloned_names: set[str] | None = None
    if not dst_exists and _can_use_clonefile(clone_disabled) and len(sym_dirs) >= 8:
        cloned_names = _try_bulk_clone_donor_dir(
            src_dir,
            dst_dir,
            sym_dirs,
            ancestors,
            expected_dir_imode,
            pure_cache,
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
        copy_reg(fpath, dst_child, fst, unmasked)

    for name, dpath, d_imode, next_anc in inline_dirs:
        _materialize_dir_cold(
            dpath,
            f"{dst_dir}{sep}{name}",
            d_imode,
            unmasked,
            next_anc,
            expected_dir_imode,
            clone_disabled=clone_disabled,
        )

    for name, spath, sst, next_anc in sym_dirs:
        if cloned_names is not None and name in cloned_names:
            continue
        dst_child = f"{dst_dir}{sep}{name}"
        if _can_use_clonefile(clone_disabled) and s_imode(sst.st_mode) == expected_dir_imode:
            try:
                real_d = os.path.realpath(spath)
            except OSError:
                real_d = ""
            if real_d:
                is_pure = pure_cache.get(real_d)
                if is_pure is None:
                    is_pure = _is_pure_cloneable_subtree(
                        real_d, next_anc, expected_dir_imode
                    )
                    pure_cache[real_d] = is_pure
                if is_pure and _try_clonefile_nofollow(real_d, dst_child, clone_disabled):
                    continue
        _materialize_dir_cold(
            spath,
            dst_child,
            -1,
            unmasked,
            next_anc,
            expected_dir_imode,
            clone_disabled=clone_disabled,
        )


def _copy_plugin_dir_cold(
    src_dir: str,
    dst_dir: str,
    unmasked: list[int],
    ancestors: frozenset[tuple[int, int]],
    clone_disabled: list[bool] | None = None,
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
    )


def _read_regular_unchanged_bytes(path: str, sz: int) -> bytes | None:
    fd = os.open(path, os.O_RDONLY)
    try:
        buf = os.read(fd, sz + 1)
        if len(buf) == sz:
            return buf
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


def _warm_file_unchanged(
    src_path: str,
    src_st: os.stat_result,
    dst_path: str,
    dst_st: os.stat_result,
    now_ns: int,
) -> bool:
    if (
        src_st.st_mtime_ns != dst_st.st_mtime_ns
        or src_st.st_size != dst_st.st_size
        or src_st.st_mode != dst_st.st_mode
    ):
        return False
    if (
        abs(now_ns - src_st.st_mtime_ns) < 1_000_000_000
        or (src_st.st_mtime_ns % 1_000_000_000) == 0
    ):
        sz = src_st.st_size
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
    return True


def _sync_file_entry_warm(
    src_path: str,
    src_st: os.stat_result,
    dst_dir: str,
    name: str,
    dst_entry: os.DirEntry[str] | None,
    unmasked: list[int],
    now_ns: int,
) -> None:
    dst_is_dir = False
    if dst_entry is not None:
        if dst_entry.is_file(follow_symlinks=False):
            dst_st = dst_entry.stat(follow_symlinks=False)
            if _warm_file_unchanged(src_path, src_st, dst_entry.path, dst_st, now_ns):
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

    src_st = os.stat(src_file)
    if not stat.S_ISREG(src_st.st_mode):
        raise SystemExit(f"unsupported non-regular entry in preview source: {src_file}")
    _sync_file_entry_warm(
        src_file, src_st, dst_dir, target_name, target_entry, unmasked, now_ns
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
) -> None:
    sep = _SEP
    os_stat = os.stat
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG

    with os.scandir(dst_dir) as it:
        dst_entries = {entry.name: entry for entry in it}
    pop_dst = dst_entries.pop

    subdirs_warm: list[tuple[str, str, frozenset[tuple[int, int]]]] = []
    subdirs_new: list[
        tuple[str, str, str, os.DirEntry[str] | None, frozenset[tuple[int, int]]]
    ] = []

    with os.scandir(src_dir) as it:
        for src_entry in it:
            name = src_entry.name
            if name == "evals":
                continue
            dst_entry = pop_dst(name, None)

            if src_entry.is_file(follow_symlinks=False):
                src_st = src_entry.stat(follow_symlinks=False)
                if dst_entry is not None and dst_entry.is_file(follow_symlinks=False):
                    dst_st = dst_entry.stat(follow_symlinks=False)
                    if _warm_file_unchanged(
                        src_entry.path, src_st, dst_entry.path, dst_st, now_ns
                    ):
                        continue
                _atomic_replace_regular(
                    src_entry.path,
                    src_st,
                    dst_dir,
                    name,
                    f"{dst_dir}{sep}{name}",
                    dst_entry is not None and dst_entry.is_dir(follow_symlinks=False),
                    unmasked,
                )
            elif src_entry.is_dir(follow_symlinks=False):
                src_st = src_entry.stat(follow_symlinks=False)
                key = (src_st.st_dev, src_st.st_ino)
                if key in ancestors:
                    raise SystemExit(f"symlink cycle in preview source: {src_entry.path}")
                next_ancestors = ancestors | {key}
                if dst_entry is not None and dst_entry.is_dir(follow_symlinks=False):
                    subdirs_warm.append((src_entry.path, dst_entry.path, next_ancestors))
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
                if s_isdir(mode):
                    key = (src_st.st_dev, src_st.st_ino)
                    if key in ancestors:
                        raise SystemExit(f"symlink cycle in preview source: {src_entry.path}")
                    next_ancestors = ancestors | {key}
                    if dst_entry is not None and dst_entry.is_dir(follow_symlinks=False):
                        subdirs_warm.append((src_entry.path, dst_entry.path, next_ancestors))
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
                    if dst_entry is not None and dst_entry.is_file(follow_symlinks=False):
                        dst_st = dst_entry.stat(follow_symlinks=False)
                        if _warm_file_unchanged(
                            src_entry.path, src_st, dst_entry.path, dst_st, now_ns
                        ):
                            continue
                    _atomic_replace_regular(
                        src_entry.path,
                        src_st,
                        dst_dir,
                        name,
                        f"{dst_dir}{sep}{name}",
                        dst_entry is not None and dst_entry.is_dir(follow_symlinks=False),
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
                        raise SystemExit(f"symlink cycle in preview source: {src_entry.path}")
                    next_ancestors = ancestors | {key}
                    if dst_entry is not None and dst_entry.is_dir(follow_symlinks=False):
                        subdirs_warm.append((src_entry.path, dst_entry.path, next_ancestors))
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
                    )
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {src_entry.path}"
                    )

    for child_src, child_dst, next_ancestors in subdirs_warm:
        _sync_plugin_dir_warm(
            child_src, child_dst, unmasked, next_ancestors, now_ns, clone_disabled
        )

    for child_src, child_dst, name, prev_dst_entry, next_ancestors in subdirs_new:
        tmp_sub = _mkdir_exclusive_tmp(dst_dir, ".neatlogs-tmp-", name)
        try:
            _copy_plugin_dir_cold(
                child_src, tmp_sub, unmasked, next_ancestors, clone_disabled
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


def _write_marker_atomic(dst_dir: str) -> None:
    fd, tmp_path = _open_exclusive_tmp(dst_dir, ".neatlogs-tmp-", _MARKER_NAME, 0o644)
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

    try:
        out_lst = os.lstat(out_str)
    except FileNotFoundError:
        out_lst = None

    root_entries: dict[str, os.DirEntry[str]] = {}
    warm_rebuild = False
    if out_lst is not None:
        if not stat.S_ISDIR(out_lst.st_mode):
            raise SystemExit(f"{out} is not empty and was not built by this script")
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
                raise SystemExit(f"{out} is not empty and was not built by this script")
            warm_rebuild = True

    plugin_st = os.stat(plugin_str)
    if not stat.S_ISDIR(plugin_st.st_mode):
        raise SystemExit(f"preview plugin source is not a directory: {PLUGIN}")
    initial_ancestors = frozenset({(plugin_st.st_dev, plugin_st.st_ino)})

    if not warm_rebuild:
        populate_in_place = out_lst is not None
        if populate_in_place:
            stage_dir = out_str
        else:
            abs_out = os.path.abspath(out_str)
            parent_dir = os.path.dirname(abs_out)
            out_name = os.path.basename(abs_out) or "preview"
            os.makedirs(parent_dir, exist_ok=True)
            stage_dir = _mkdir_exclusive_tmp(parent_dir, ".neatlogs-tmp-stage-", out_name)
        try:
            fd_marker = os.open(
                os.path.join(stage_dir, _MARKER_NAME),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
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
            )
            _clone_or_copy_top_regular_cold(
                os.path.join(preview_str, ".agents", "plugins", "marketplace.json"),
                os.path.join(agents_plugins_dir, "marketplace.json"),
                unmasked,
                clone_disabled,
            )
            _copy_plugin_dir_cold(
                plugin_str, plugin_dst_dir, unmasked, initial_ancestors, clone_disabled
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
    if marker_entry.stat(follow_symlinks=False).st_size != len(_MARKER_BYTES):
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

    agents_plugins_dir = _ensure_real_subdir(agents_dir, "plugins", agents_plugins_entry)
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
    if neatlogs_entry is not None and neatlogs_entry.is_dir(follow_symlinks=False):
        _sync_plugin_dir_warm(
            plugin_str, neatlogs_dir, unmasked, initial_ancestors, now_ns, clone_disabled
        )
    else:
        tmp_nl = _mkdir_exclusive_tmp(out_str, ".neatlogs-tmp-", "neatlogs")
        try:
            _copy_plugin_dir_cold(
                plugin_str, tmp_nl, unmasked, initial_ancestors, clone_disabled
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
    if len(raw_args) == 2 and raw_args[0] == "--out" and not raw_args[1].startswith("-"):
        out_path = Path(raw_args[1]).resolve()
    elif len(raw_args) == 1 and raw_args[0].startswith("--out=") and raw_args[0][6:]:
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
