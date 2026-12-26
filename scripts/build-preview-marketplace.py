"""Assemble the self-contained preview marketplace for the unified neatlogs plugin.

The unified plugin is not listed in the public marketplaces until a compatible CLI is published.
Hosts copy a plugin folder without following links that leave it, so the preview bundles real
copies of the shared skills. Usage: python scripts/build-preview-marketplace.py --out DIR
"""
from __future__ import annotations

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
    buf = os.read(fd_in, read_hint)
    if buf:
        _write_all(fd_out, buf)
        if len(buf) != size_hint:
            while True:
                chunk = os.read(fd_in, _COPY_CHUNK_BYTES)
                if not chunk:
                    break
                _write_all(fd_out, chunk)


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
            _stream_fd_bytes(fd_in, fd_out, src_st.st_size)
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


def _copy_plugin_dir_cold(
    src_dir: str,
    dst_dir: str,
    unmasked: list[int],
    ancestors: frozenset[tuple[int, int]],
) -> None:
    sep = _SEP
    os_mkdir = os.mkdir
    os_stat = os.stat
    s_isdir = stat.S_ISDIR
    s_isreg = stat.S_ISREG
    copy_reg = _copy_regular_cold
    subdirs: list[tuple[str, str, frozenset[tuple[int, int]]]] = []
    with os.scandir(src_dir) as it:
        for entry in it:
            name = entry.name
            if name == "evals":
                continue
            dst_child = f"{dst_dir}{sep}{name}"
            if entry.is_file(follow_symlinks=False):
                copy_reg(entry.path, dst_child, None, unmasked)
            elif entry.is_dir(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                key = (st.st_dev, st.st_ino)
                if key in ancestors:
                    raise SystemExit(f"symlink cycle in preview source: {entry.path}")
                os_mkdir(dst_child, 0o755)
                subdirs.append((entry.path, dst_child, ancestors | {key}))
            elif entry.is_symlink():
                st = os_stat(entry.path)
                mode = st.st_mode
                if s_isdir(mode):
                    key = (st.st_dev, st.st_ino)
                    if key in ancestors:
                        raise SystemExit(f"symlink cycle in preview source: {entry.path}")
                    os_mkdir(dst_child, 0o755)
                    subdirs.append((entry.path, dst_child, ancestors | {key}))
                elif s_isreg(mode):
                    copy_reg(entry.path, dst_child, st, unmasked)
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
                        raise SystemExit(f"symlink cycle in preview source: {entry.path}")
                    os_mkdir(dst_child, 0o755)
                    subdirs.append((entry.path, dst_child, ancestors | {key}))
                elif s_isreg(mode):
                    copy_reg(entry.path, dst_child, st, unmasked)
                else:
                    raise SystemExit(
                        f"unsupported non-regular entry in preview source: {entry.path}"
                    )

    for child_src, child_dst, next_ancestors in subdirs:
        _copy_plugin_dir_cold(child_src, child_dst, unmasked, next_ancestors)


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
        try:
            with open(src_path, "rb") as fa, open(dst_path, "rb") as fb:
                return fa.read() == fb.read()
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
        _sync_plugin_dir_warm(child_src, child_dst, unmasked, next_ancestors, now_ns)

    for child_src, child_dst, name, prev_dst_entry, next_ancestors in subdirs_new:
        tmp_sub = _mkdir_exclusive_tmp(dst_dir, ".neatlogs-tmp-", name)
        try:
            _copy_plugin_dir_cold(child_src, tmp_sub, unmasked, next_ancestors)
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

            _copy_regular_cold(
                os.path.join(preview_str, ".claude-plugin", "marketplace.json"),
                os.path.join(claude_dir, "marketplace.json"),
                None,
                unmasked,
            )
            _copy_regular_cold(
                os.path.join(preview_str, ".agents", "plugins", "marketplace.json"),
                os.path.join(agents_plugins_dir, "marketplace.json"),
                None,
                unmasked,
            )
            _copy_plugin_dir_cold(plugin_str, plugin_dst_dir, unmasked, initial_ancestors)
            os.replace(stage_dir, abs_out)
        except BaseException:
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
            plugin_str, neatlogs_dir, unmasked, initial_ancestors, now_ns
        )
    else:
        tmp_nl = _mkdir_exclusive_tmp(out_str, ".neatlogs-tmp-", "neatlogs")
        try:
            _copy_plugin_dir_cold(plugin_str, tmp_nl, unmasked, initial_ancestors)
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
