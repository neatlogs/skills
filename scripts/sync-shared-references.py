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
_ORIG_OS_READ = os.read
_ORIG_OS_REPLACE = os.replace
CLONE_NOFOLLOW = 0x0001
_DEST_MEMO_MAX_ENTRIES = 4096
_DEST_MEMO_LOCK = _thread.allocate_lock()
_DEST_VERIFIED_MEMO: dict[tuple[int, int, int, int, int, int], bytes] = {}
_HAS_O_NOFOLLOW = hasattr(os, "O_NOFOLLOW")
_OPEN_REGULAR_READ_FLAGS = (
    os.O_RDONLY
    | _O_BINARY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_STATE_MATCH = 0
_STATE_MISSING = 1
_STATE_SYMLINK = 2
_STATE_DRIFTED = 3
_STATE_DIRECTORY = 4
_STATE_NON_REGULAR = 5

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

_CTYPES_GET_ERRNO = None
_NATIVE_DARWIN_CLONEFILE = None


def _bind_darwin_clonefile():
    global _CTYPES_GET_ERRNO, _NATIVE_DARWIN_CLONEFILE
    if sys.platform != "darwin":
        return None
    import ctypes

    _CTYPES_GET_ERRNO = ctypes.get_errno
    for lib_name in ("libSystem.dylib", "/usr/lib/libSystem.B.dylib"):
        try:
            lib = ctypes.CDLL(lib_name, use_errno=True)
            fn = lib.clonefile
            fn.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
            fn.restype = ctypes.c_int
            _NATIVE_DARWIN_CLONEFILE = fn
            return fn
        except Exception:
            continue
    return None


def _get_darwin_clonefile():
    g = globals()
    if "_DARWIN_CLONEFILE" in g:
        return g["_DARWIN_CLONEFILE"]
    fn = _bind_darwin_clonefile()
    g["_DARWIN_CLONEFILE"] = fn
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
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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


_SYMLINK_NOFOLLOW_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "ELOOP", None),
        getattr(errno, "EMLINK", None),
        getattr(errno, "EFTYPE", None),
    )
    if code is not None
)


def _classify_dest_file(
    dest_path: str,
    src_bytes: bytes,
    *,
    now_ns: int = 0,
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
    if (
        can_memo
        and lst.st_mtime_ns <= now_ns
        and (now_ns - l_ctime) >= 1_000_000_000
        and (l_ctime % 1_000_000_000) != 0
    ):
        memo_key = (
            lst.st_dev,
            lst.st_ino,
            lst.st_size,
            lst.st_mtime_ns,
            l_ctime,
            lmode,
        )
        cached_bytes = _DEST_VERIFIED_MEMO.get(memo_key)
        if cached_bytes is not None:
            return _STATE_MATCH if cached_bytes == src_bytes else _STATE_DRIFTED

    def _record_memo_from_fd(fd_val: int) -> None:
        if not can_memo:
            return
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
            fkey = (
                fst.st_dev,
                fst.st_ino,
                fst.st_size,
                fst.st_mtime_ns,
                f_ctime,
                fst.st_mode,
            )
            with _DEST_MEMO_LOCK:
                if len(_DEST_VERIFIED_MEMO) >= _DEST_MEMO_MAX_ENTRIES:
                    _DEST_VERIFIED_MEMO.clear()
                _DEST_VERIFIED_MEMO[fkey] = src_bytes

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
        try:
            buf = os.read(fd, src_len + 1)
            if len(buf) == src_len and buf == src_bytes and not os.read(fd, 1):
                _record_memo_from_fd(fd)
                return _STATE_MATCH
            if 0 < len(buf) < src_len and src_bytes.startswith(buf):
                chunks = [buf]
                total = len(buf)
                while total <= src_len:
                    chunk = os.read(fd, (src_len + 1) - total)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total == src_len and b"".join(chunks) == src_bytes:
                    _record_memo_from_fd(fd)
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
                    return (
                        _STATE_DIRECTORY
                        if stat.S_ISDIR(fmode)
                        else _STATE_NON_REGULAR
                    )
            except OSError:
                pass
            raise
        finally:
            os.close(fd)

    fd = os.open(dest_path, os.O_RDONLY | _O_BINARY)
    try:
        data = _read_all_fd(fd, src_len)
        if data == src_bytes:
            _record_memo_from_fd(fd)
            return _STATE_MATCH
        return _STATE_DRIFTED
    finally:
        os.close(fd)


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

    skill_targets: list[tuple[str, str, str]] = []
    skill_exists_cache: dict[str, bool] = {}
    for skill in CONSUMING_SKILLS:
        skill_dir_str = os.path.join(skills_dir_str, skill)
        try:
            skill_lst = os.lstat(skill_dir_str)
        except OSError:
            skill_exists_cache[skill] = False
            errors.append(f"skills/{skill}: consuming skill directory is missing")
            continue
        if stat.S_ISLNK(skill_lst.st_mode):
            skill_exists_cache[skill] = False
            errors.append(
                f"skills/{skill}: consuming skill directory must not be a symlink"
            )
            continue
        if not stat.S_ISDIR(skill_lst.st_mode):
            skill_exists_cache[skill] = False
            errors.append(f"skills/{skill}: consuming skill directory is missing")
            continue
        skill_exists_cache[skill] = True
        skill_targets.append(
            (
                skill,
                skill_dir_str,
                os.path.join(skill_dir_str, "references"),
            )
        )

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

    ensured_refs_dirs: set[str] = set()
    imode_cache: list[int | None] = [None]
    clone_disabled: list[bool] = [False]
    cloned_skills: set[str] = set()

    if not check and canonical_sources and _can_use_dir_clonefile():
        missing_ref_targets: list[tuple[str, str]] = []
        for skill, skill_dir_str, refs_dir_str in skill_targets:
            try:
                os.lstat(refs_dir_str)
            except FileNotFoundError:
                if skill_exists_cache.get(skill, False):
                    missing_ref_targets.append((skill, refs_dir_str))
            except OSError:
                pass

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
                    target_imode: int | None = None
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

    now_ns = time.time_ns()
    count = 0
    for src_name, src_str, src_bytes, src_imode in canonical_sources:
        for skill, skill_dir_str, refs_dir_str in skill_targets:
            if skill in cloned_skills:
                count += 1
                continue
            dest_str = os.path.join(refs_dir_str, src_name)
            state = _classify_dest_file(dest_str, src_bytes, now_ns=now_ns)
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
                if refs_dir_str not in ensured_refs_dirs:
                    os.makedirs(refs_dir_str, exist_ok=True)
                    ensured_refs_dirs.add(refs_dir_str)
                if not (
                    state == _STATE_MISSING
                    and _try_clonefile_missing(
                        src_str,
                        dest_str,
                        refs_dir_str,
                        src_imode,
                        imode_cache,
                        clone_disabled,
                    )
                ):
                    _atomic_write_bytes(
                        refs_dir_str,
                        src_name,
                        dest_str,
                        src_bytes,
                        replace_existing_dir=(state == _STATE_DIRECTORY),
                    )
                count += 1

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
