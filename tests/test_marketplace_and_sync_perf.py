from __future__ import annotations

import errno
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import load_marketplace_builder, load_syncer  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BUILDER = load_marketplace_builder()
SYNCER = load_syncer()


def _best_of_ms(fn, *, repeats: int = 3) -> float:
    import time

    best = float("inf")
    for _ in range(repeats):
        t0 = time.process_time()
        fn()
        elapsed = (time.process_time() - t0) * 1000.0
        if elapsed < best:
            best = elapsed
    return best


def _snapshot_tree_with_inodes(
    root: Path,
) -> tuple[dict[tuple[str, str], object], dict[str, int]]:
    snap: dict[tuple[str, str], object] = {}
    inodes: dict[str, int] = {}
    sep = os.sep
    o_bin = getattr(os, "O_BINARY", 0)
    stack: list[tuple[str, str]] = [(os.fspath(root), "")]
    while stack:
        curr_dir, rel_prefix = stack.pop()
        with os.scandir(curr_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
        subdirs: list[tuple[str, str]] = []
        for entry in entries:
            assert not entry.is_symlink(), f"unexpected symlink: {entry.path}"
            rel = f"{rel_prefix}{sep}{entry.name}" if rel_prefix else entry.name
            st = entry.stat(follow_symlinks=False)
            assert not stat.S_ISLNK(st.st_mode), f"unexpected symlink: {entry.path}"
            if stat.S_ISDIR(st.st_mode):
                snap[("dir", rel)] = stat.S_IMODE(st.st_mode)
                subdirs.append((entry.path, rel))
            else:
                fd = os.open(entry.path, os.O_RDONLY | o_bin)
                try:
                    payload = os.read(fd, st.st_size + 1)
                    if len(payload) < st.st_size:
                        chunks = [payload]
                        while True:
                            chunk = os.read(fd, 65536)
                            if not chunk:
                                break
                            chunks.append(chunk)
                        payload = b"".join(chunks)
                finally:
                    os.close(fd)
                mtime = None if rel == ".neatlogs-preview" else st.st_mtime_ns
                snap[("file", rel)] = (payload, stat.S_IMODE(st.st_mode), mtime)
                inodes[rel] = st.st_ino
        for sub in reversed(subdirs):
            stack.append(sub)
    return snap, inodes


def _snapshot_tree(root: Path) -> dict[tuple[str, str], object]:
    snap, _ = _snapshot_tree_with_inodes(root)
    return snap


def _make_synthetic_marketplace_sources(base: Path) -> tuple[Path, Path, Path]:
    preview = base / "preview"
    (preview / ".claude-plugin").mkdir(parents=True)
    (preview / ".agents" / "plugins").mkdir(parents=True)
    (preview / ".claude-plugin" / "marketplace.json").write_text(
        '{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8"
    )
    (preview / ".agents" / "plugins" / "marketplace.json").write_text(
        '{"name":"neatlogs-preview"}\n', encoding="utf-8"
    )

    shared_skills = base / "skills"
    (shared_skills / "linked-skill" / "references").mkdir(parents=True)
    (shared_skills / "linked-skill" / "scripts").mkdir(parents=True)
    (shared_skills / "linked-skill" / "evals").mkdir(parents=True)
    (shared_skills / "linked-skill" / "evals" / "ignored.md").write_text(
        "must be ignored\n", encoding="utf-8"
    )
    (shared_skills / "linked-skill" / "SKILL.md").write_text(
        "# Linked Skill\n", encoding="utf-8"
    )
    (shared_skills / "linked-skill" / "references" / "guide.md").write_text(
        "Guide content\n", encoding="utf-8"
    )
    helper_sh = shared_skills / "linked-skill" / "scripts" / "run.sh"
    helper_sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(helper_sh, 0o755)

    external_file = base / "external-doc.md"
    external_file.write_text("External file symlink target\n", encoding="utf-8")
    os.chmod(external_file, 0o640)

    plugin = base / "plugins" / "neatlogs"
    (plugin / "skills" / "inline-skill").mkdir(parents=True)
    (plugin / "evals" / "case-1").mkdir(parents=True)
    (plugin / "evals" / "case-1" / "prompt.md").write_text(
        "top-level eval ignored\n", encoding="utf-8"
    )
    (plugin / "plugin.json").write_text('{"name":"neatlogs"}\n', encoding="utf-8")
    (plugin / "skills" / "inline-skill" / "SKILL.md").write_text(
        "# Inline Skill\n", encoding="utf-8"
    )
    group_writable = plugin / "skills" / "inline-skill" / "notes.md"
    group_writable.write_text("Group writable mode test\n", encoding="utf-8")
    os.chmod(group_writable, 0o664)

    os.symlink(
        shared_skills / "linked-skill",
        plugin / "skills" / "linked-skill",
    )
    os.symlink(
        external_file,
        plugin / "skills" / "inline-skill" / "linked-doc.md",
    )
    return preview, plugin, shared_skills


def _make_shared_sync_repo(root: Path, extra_shared: tuple[str, ...] = ()) -> None:
    shared_dir = root / "shared"
    shared_dir.mkdir(parents=True, exist_ok=True)
    for idx, fname in enumerate((*SYNCER.REQUIRED_SHARED_FILES, *extra_shared)):
        (shared_dir / fname).write_text(
            f"# Canonical {fname} v{idx}\nShared body.\n", encoding="utf-8"
        )
    for skill in SYNCER.CONSUMING_SKILLS:
        (root / "skills" / skill).mkdir(parents=True, exist_ok=True)


def test_cold_and_warm_build_parity_on_real_plugin_and_zero_write_clean_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cold_out = tmp_path / "cold"
    empty_preexisting_out = tmp_path / "empty_preexisting"
    empty_preexisting_out.mkdir()

    assert BUILDER.build(cold_out) == cold_out
    assert BUILDER.build(empty_preexisting_out) == empty_preexisting_out

    cold_snap, file_inodes_before = _snapshot_tree_with_inodes(cold_out)
    assert cold_snap == _snapshot_tree(empty_preexisting_out)
    assert len([k for k in cold_snap if k[0] == "file"]) >= 269

    marker_path = cold_out / ".neatlogs-preview"
    marker_ino_before = file_inodes_before[".neatlogs-preview"]

    open_calls: list[str] = []
    write_calls: list[int] = []
    unlink_calls: list[str] = []
    chmod_calls: list[object] = []
    replace_calls: list[tuple[str, str]] = []
    real_open = os.open
    real_write = os.write
    real_unlink = os.unlink
    real_chmod = os.chmod
    real_fchmod = os.fchmod
    real_replace = os.replace

    monkeypatch.setattr(
        os, "open", lambda p, *a, **kw: (open_calls.append(str(p)), real_open(p, *a, **kw))[1]
    )
    monkeypatch.setattr(
        os, "write", lambda fd, data: (write_calls.append(fd), real_write(fd, data))[1]
    )
    monkeypatch.setattr(
        os, "unlink", lambda p, *a, **kw: (unlink_calls.append(str(p)), real_unlink(p, *a, **kw))[1]
    )
    monkeypatch.setattr(
        os, "chmod", lambda p, *a, **kw: (chmod_calls.append(p), real_chmod(p, *a, **kw))[1]
    )
    monkeypatch.setattr(
        os, "fchmod", lambda fd, mode: (chmod_calls.append(fd), real_fchmod(fd, mode))[1]
    )
    monkeypatch.setattr(
        os,
        "replace",
        lambda s, d, *a, **kw: (replace_calls.append((str(s), str(d))), real_replace(s, d, *a, **kw))[1],
    )

    assert BUILDER.build(cold_out) == cold_out
    assert open_calls == []
    assert write_calls == []
    assert unlink_calls == []
    assert chmod_calls == []
    assert replace_calls == []
    monkeypatch.undo()

    warm_snap, file_inodes_after = _snapshot_tree_with_inodes(cold_out)
    assert os.lstat(marker_path).st_ino == marker_ino_before
    assert warm_snap == cold_snap
    assert file_inodes_after == file_inodes_before


def test_warm_incremental_updates_modes_mtimes_and_matches_fresh_cold_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview, plugin, shared_skills = _make_synthetic_marketplace_sources(tmp_path / "src")
    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    warm_out = tmp_path / "warm_out"
    BUILDER.build(warm_out)

    marker_ino = os.lstat(warm_out / ".neatlogs-preview").st_ino
    untouched_ino = os.lstat(
        warm_out / "neatlogs" / "skills" / "inline-skill" / "SKILL.md"
    ).st_ino

    # 1. Edit content of one symlinked skill file
    guide = shared_skills / "linked-skill" / "references" / "guide.md"
    guide.write_text("Updated guide content with extra details\n", encoding="utf-8")
    # 2. Change mode only (without changing content) on executable script
    helper_sh = shared_skills / "linked-skill" / "scripts" / "run.sh"
    st_before = os.stat(helper_sh)
    os.chmod(helper_sh, 0o644)
    os.utime(helper_sh, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    # 3. Change mtime only (same size & mode) on plugin.json
    plugin_json = plugin / "plugin.json"
    pj_st = os.stat(plugin_json)
    os.utime(plugin_json, ns=(pj_st.st_atime_ns, pj_st.st_mtime_ns + 5_000_000))
    # 4. Add a brand-new skill subdirectory
    new_skill = plugin / "skills" / "brand-new"
    new_skill.mkdir()
    (new_skill / "SKILL.md").write_text("# Brand New\n", encoding="utf-8")

    BUILDER.build(warm_out)

    fresh_cold_out = tmp_path / "fresh_cold_out"
    BUILDER.build(fresh_cold_out)

    assert _snapshot_tree(warm_out) == _snapshot_tree(fresh_cold_out)
    assert not (warm_out / "neatlogs" / "evals").exists()
    assert not (warm_out / "neatlogs" / "skills" / "linked-skill" / "evals").exists()
    assert os.lstat(warm_out / ".neatlogs-preview").st_ino == marker_ino
    assert (
        os.lstat(warm_out / "neatlogs" / "skills" / "inline-skill" / "SKILL.md").st_ino
        == untouched_ino
    )


def test_warm_rebuild_prunes_stale_entries_tmp_files_and_rogue_symlinks_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview, plugin, _ = _make_synthetic_marketplace_sources(tmp_path / "src")
    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    out = tmp_path / "out"
    BUILDER.build(out)
    expected_snap = _snapshot_tree(out)

    external_protected_dir = tmp_path / "external_protected"
    external_protected_dir.mkdir()
    protected_file = external_protected_dir / "keep.txt"
    protected_file.write_text("do not touch\n", encoding="utf-8")

    # Inject stale files, stale dirs, leftover .neatlogs-tmp-* files, and rogue symlinks at every level.
    for level_dir in (
        out,
        out / ".claude-plugin",
        out / ".agents",
        out / ".agents" / "plugins",
        out / "neatlogs",
        out / "neatlogs" / "skills" / "linked-skill",
    ):
        (level_dir / "stale.txt").write_text("stale\n", encoding="utf-8")
        stale_sub = level_dir / "stale_dir"
        stale_sub.mkdir()
        (stale_sub / "nested.txt").write_text("nested stale\n", encoding="utf-8")
        (level_dir / ".neatlogs-tmp-99999-leftover").write_text("crash leftover\n", encoding="utf-8")
        os.symlink(external_protected_dir, level_dir / "rogue_dir_link")
        os.symlink(tmp_path / "nonexistent-target", level_dir / "dangling_link")

    # Replace expected files and directories with rogue symlinks and wrong entry types.
    (out / ".claude-plugin" / "marketplace.json").unlink()
    os.symlink(protected_file, out / ".claude-plugin" / "marketplace.json")

    target_skill_md = out / "neatlogs" / "skills" / "inline-skill" / "SKILL.md"
    target_skill_md.unlink()
    os.symlink(external_protected_dir, target_skill_md)

    # Replace expected directory with a rogue symlink to external_protected_dir.
    linked_skill_out = out / "neatlogs" / "skills" / "linked-skill"
    BUILDER._rmtree(str(linked_skill_out))
    os.symlink(external_protected_dir, linked_skill_out)

    BUILDER.build(out)

    assert _snapshot_tree(out) == expected_snap
    # Protected external directory and file must remain completely untouched.
    assert protected_file.read_text(encoding="utf-8") == "do not touch\n"

    # Also replace top-level subtrees (.claude-plugin, .agents, neatlogs) with rogue symlinks/files.
    BUILDER._rmtree(str(out / ".claude-plugin"))
    os.symlink(external_protected_dir, out / ".claude-plugin")
    BUILDER._rmtree(str(out / ".agents"))
    (out / ".agents").write_text("rogue file instead of dir\n", encoding="utf-8")
    BUILDER._rmtree(str(out / "neatlogs"))
    os.symlink(external_protected_dir, out / "neatlogs")

    BUILDER.build(out)
    assert _snapshot_tree(out) == expected_snap
    assert protected_file.read_text(encoding="utf-8") == "do not touch\n"


def test_special_files_and_symlink_cycles_are_rejected_without_corrupting_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview, plugin, _ = _make_synthetic_marketplace_sources(tmp_path / "src")
    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    fifo_path = plugin / "skills" / "inline-skill" / "rogue.fifo"
    os.mkfifo(fifo_path)
    cold_out = tmp_path / "cold_fifo_out"
    with pytest.raises(SystemExit, match="unsupported non-regular entry"):
        BUILDER.build(cold_out)
    assert not cold_out.exists()
    fifo_path.unlink()

    # Build cleanly, then introduce a symlink cycle and verify warm build rejects it.
    BUILDER.build(cold_out)
    os.symlink(plugin, plugin / "skills" / "cycle-back")
    with pytest.raises(SystemExit, match="symlink cycle"):
        BUILDER.build(cold_out)


def test_foreign_non_empty_directory_and_spoofed_marker_rejected(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    user_file = foreign / "important.txt"
    user_file.write_text("keep me\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="is not empty and was not built by this script"):
        BUILDER.build(foreign)
    assert user_file.read_text(encoding="utf-8") == "keep me\n"

    # Spoofed symlink .neatlogs-preview in foreign directory must also be rejected.
    real_marker = tmp_path / "elsewhere-marker"
    real_marker.write_text("built by scripts/build-preview-marketplace.py\n", encoding="utf-8")
    os.symlink(real_marker, foreign / ".neatlogs-preview")
    with pytest.raises(SystemExit, match="is not empty and was not built by this script"):
        BUILDER.build(foreign)
    assert user_file.read_text(encoding="utf-8") == "keep me\n"

    # Regular file passed as `out` must also be rejected cleanly.
    file_out = tmp_path / "not_a_dir"
    file_out.write_text("plain file\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="is not empty and was not built by this script"):
        BUILDER.build(file_out)
    assert file_out.read_text(encoding="utf-8") == "plain file\n"


def test_enospc_mid_write_atomicity_for_cold_warm_and_sync_shared_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview, plugin, shared_skills = _make_synthetic_marketplace_sources(tmp_path / "src")
    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    real_write = os.write

    # 1. Cold build ENOSPC when `out` does not exist: `out` stays absent, zero leftover stage dirs.
    cold_out = tmp_path / "workspace" / "cold_out"
    calls = 0

    def fail_on_third_write(fd: int, data: bytes) -> int:
        nonlocal calls
        calls += 1
        if calls >= 3:
            raise OSError(errno.ENOSPC, "Simulated ENOSPC during cold stage")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", fail_on_third_write)
    with pytest.raises(OSError) as exc_info:
        BUILDER.build(cold_out)
    assert exc_info.value.errno == errno.ENOSPC
    assert not cold_out.exists()
    assert list(cold_out.parent.iterdir()) == []

    # Recover once disk space returns.
    monkeypatch.setattr(os, "write", real_write)
    BUILDER.build(cold_out)
    baseline_snap = _snapshot_tree(cold_out)

    # 2. Warm build ENOSPC mid-update: `.neatlogs-preview` intact, target file NOT truncated, zero `.neatlogs-tmp-*`.
    guide_src = shared_skills / "linked-skill" / "references" / "guide.md"
    guide_dst = cold_out / "neatlogs" / "skills" / "linked-skill" / "references" / "guide.md"
    original_guide_bytes = guide_dst.read_bytes()
    assert len(original_guide_bytes) > 0
    guide_src.write_text("New content that hits ENOSPC mid-write\n" * 20, encoding="utf-8")

    def fail_immediately(fd: int, data: bytes) -> int:
        raise OSError(errno.ENOSPC, "Simulated ENOSPC during warm file replace")

    monkeypatch.setattr(os, "write", fail_immediately)
    with pytest.raises(OSError) as warm_exc:
        BUILDER.build(cold_out)
    assert warm_exc.value.errno == errno.ENOSPC
    assert (cold_out / ".neatlogs-preview").is_file()
    assert guide_dst.read_bytes() == original_guide_bytes
    assert not [p for p in cold_out.rglob(".neatlogs-tmp-*")]
    assert _snapshot_tree(cold_out) == baseline_snap

    # Warm build succeeds atomically once space recovers (never bricked!).
    monkeypatch.setattr(os, "write", real_write)
    BUILDER.build(cold_out)
    assert guide_dst.read_bytes() == guide_src.read_bytes()

    # 3. sync-shared-references ENOSPC mid-write: never zero-truncates existing reference files!
    sync_root = tmp_path / "sync_repo"
    _make_shared_sync_repo(sync_root)
    count, errors = SYNCER.sync_shared_references(sync_root, check=False)
    assert errors == [] and count == 18

    target_ref = (
        sync_root / "skills" / "neatlogs-py" / "references" / "phase-0-repo-scan.md"
    )
    prior_ref_bytes = target_ref.read_bytes()
    assert len(prior_ref_bytes) > 0

    (sync_root / "shared" / "phase-0-repo-scan.md").write_text(
        "# Updated canonical phase-0 content\n", encoding="utf-8"
    )
    monkeypatch.setattr(os, "write", fail_immediately)
    with pytest.raises(OSError) as sync_exc:
        SYNCER.sync_shared_references(sync_root, check=False)
    assert sync_exc.value.errno == errno.ENOSPC
    assert target_ref.read_bytes() == prior_ref_bytes
    assert not list((sync_root / "skills" / "neatlogs-py" / "references").glob(".neatlogs-sync-tmp-*"))

    monkeypatch.setattr(os, "write", real_write)
    count2, errors2 = SYNCER.sync_shared_references(sync_root, check=False)
    assert errors2 == [] and count2 == 18
    assert target_ref.read_bytes() == (sync_root / "shared" / "phase-0-repo-scan.md").read_bytes()


def test_sync_shared_references_zero_mtime_churn_and_readonly_directory_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_shared_sync_repo(tmp_path)
    count, errors = SYNCER.sync_shared_references(tmp_path, check=False)
    assert errors == []
    assert count == len(SYNCER.REQUIRED_SHARED_FILES) * len(SYNCER.CONSUMING_SKILLS)

    tracked_paths = [tmp_path / "shared" / "manifest.json"] + [
        tmp_path / "skills" / skill / "references" / fname
        for skill in SYNCER.CONSUMING_SKILLS
        for fname in SYNCER.REQUIRED_SHARED_FILES
    ]
    before_stats = {
        p: (os.lstat(p).st_mtime_ns, os.lstat(p).st_ino) for p in tracked_paths
    }

    # Clean write-mode re-run must do 0 writes and cause 0 mtime/inode churn.
    writes: list[int] = []
    real_write = os.write
    monkeypatch.setattr(
        os, "write", lambda fd, data: (writes.append(fd), real_write(fd, data))[1]
    )
    count_clean, errors_clean = SYNCER.sync_shared_references(tmp_path, check=False)
    assert errors_clean == [] and count_clean == count
    assert writes == []
    after_stats = {
        p: (os.lstat(p).st_mtime_ns, os.lstat(p).st_ino) for p in tracked_paths
    }
    assert after_stats == before_stats
    monkeypatch.setattr(os, "write", real_write)

    # Read-only synced files (0o444) inside read-only synced directories (0o555):
    # both check=True and check=False succeed cleanly when already in sync!
    ro_dirs = [tmp_path / "shared"] + [
        tmp_path / "skills" / skill / "references" for skill in SYNCER.CONSUMING_SKILLS
    ]
    try:
        for p in tracked_paths:
            os.chmod(p, 0o444)
        for d in ro_dirs:
            os.chmod(d, 0o555)

        ro_check_count, ro_check_errors = SYNCER.sync_shared_references(tmp_path, check=True)
        assert ro_check_errors == [] and ro_check_count == count

        ro_write_count, ro_write_errors = SYNCER.sync_shared_references(tmp_path, check=False)
        assert ro_write_errors == [] and ro_write_count == count

        # Unlock `shared/` only to introduce canonical drift while keeping skill `references/` 0o555.
        os.chmod(tmp_path / "shared", 0o755)
        os.chmod(tmp_path / "shared" / "phase-0-repo-scan.md", 0o644)
        (tmp_path / "shared" / "phase-0-repo-scan.md").write_text(
            "# Canonical drift while references dir is read-only\n", encoding="utf-8"
        )

        _, drift_errors = SYNCER.sync_shared_references(tmp_path, check=True)
        assert len(drift_errors) == len(SYNCER.CONSUMING_SKILLS)

        with pytest.raises(PermissionError):
            SYNCER.sync_shared_references(tmp_path, check=False)

        # Unlock `references/` dirs (0o755) while keeping synced files 0o444: atomic os.replace repairs 0o444 files!
        for d in ro_dirs:
            os.chmod(d, 0o755)
        repaired_count, repaired_errors = SYNCER.sync_shared_references(tmp_path, check=False)
        assert repaired_errors == [] and repaired_count == count
    finally:
        for d in ro_dirs:
            if d.exists():
                os.chmod(d, 0o755)
        for p in tracked_paths:
            if p.exists():
                os.chmod(p, 0o644)


def test_cli_fast_paths_skip_argparse_and_preserve_help_and_error_parity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. build-preview-marketplace CLI parity & lazy argparse/shutil avoidance
    cli_preview_src, cli_plugin_src, _ = _make_synthetic_marketplace_sources(
        tmp_path / "cli_src"
    )
    monkeypatch.setattr(BUILDER, "PREVIEW", cli_preview_src)
    monkeypatch.setattr(BUILDER, "PLUGIN", cli_plugin_src)

    out_dir = tmp_path / "cli_preview"
    assert BUILDER.main(["--out", str(out_dir)]) == 0
    printed = capsys.readouterr().out.strip()
    assert Path(printed) == out_dir.resolve()
    assert (out_dir / ".neatlogs-preview").is_file()

    assert BUILDER.main([f"--out={out_dir}"]) == 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as help_exc:
        BUILDER.main(["--help"])
    assert help_exc.value.code == 0
    assert "--out" in capsys.readouterr().out

    with pytest.raises(SystemExit) as bad_exc:
        BUILDER.main(["--out", "--help"])
    assert bad_exc.value.code == 2
    capsys.readouterr()

    # 2. sync-shared-references CLI parity & combined lazy argparse/shutil avoidance probe
    sync_repo = tmp_path / "cli_sync_repo"
    _make_shared_sync_repo(sync_repo)
    assert SYNCER.main(["--root", str(sync_repo)]) == 0
    assert "Synced 18 shared reference copies across 6 skills" in capsys.readouterr().out

    assert SYNCER.main(["--root", str(sync_repo), "--check"]) == 0
    assert "Verified 18 synced shared reference copies across 6 skills" in capsys.readouterr().out

    (sync_repo / "skills" / "neatlogs-py" / "references" / "phase-0-repo-scan.md").write_text(
        "drifted\n", encoding="utf-8"
    )
    assert SYNCER.main(["--root", str(sync_repo), "--check"]) == 1
    assert "ERROR:" in capsys.readouterr().err

    with pytest.raises(SystemExit) as sync_help_exc:
        SYNCER.main(["--help"])
    assert sync_help_exc.value.code == 0
    assert "--check" in capsys.readouterr().out

    probe_both = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import importlib.util, sys; from pathlib import Path; "
                f"sb = importlib.util.spec_from_file_location('b', {str(ROOT / 'scripts/build-preview-marketplace.py')!r}); "
                "mb = importlib.util.module_from_spec(sb); sb.loader.exec_module(mb); "
                "assert 'ctypes' not in sys.modules, 'ctypes loaded eagerly at import time'; "
                f"mb.PREVIEW = Path({str(cli_preview_src)!r}); mb.PLUGIN = Path({str(cli_plugin_src)!r}); "
                f"assert mb.main(['--out', {str(out_dir)!r}]) == 0; "
                "assert 'argparse' not in sys.modules and 'shutil' not in sys.modules; "
                "sys.modules.pop('ctypes', None); "
                f"ss = importlib.util.spec_from_file_location('s', {str(ROOT / 'scripts/sync-shared-references.py')!r}); "
                "ms = importlib.util.module_from_spec(ss); ss.loader.exec_module(ms); "
                "assert 'ctypes' not in sys.modules; "
                "assert ms.main(['--check']) == 0; "
                "assert 'argparse' not in sys.modules and 'shutil' not in sys.modules "
                "and 'ctypes' not in sys.modules and 'json' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe_both.returncode == 0


def test_eloop_shared_discovery_manifest_dir_rejection_and_interior_subdir_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. ELOOP symlink inside shared/ must not crash discover_shared_files, and a directory
    # at shared/manifest.json must fail --check mode.
    sync_repo = tmp_path / "sync_edge"
    _make_shared_sync_repo(sync_repo)
    assert SYNCER.sync_shared_references(sync_repo, check=False)[1] == []

    (sync_repo / "shared" / "loop.md").symlink_to("loop.md")
    (sync_repo / "shared" / "manifest.json").unlink()
    (sync_repo / "shared" / "manifest.json").mkdir()
    _, check_errors = SYNCER.sync_shared_references(sync_repo, check=True)
    assert any("shared/manifest.json" in err for err in check_errors), check_errors

    # 2. Interior real-subdirectory symlink cycle in preview plugin source fails closed.
    src_plugin = tmp_path / "plugin_src"
    src_preview = tmp_path / "preview_src"
    (src_plugin / "skills" / "setup" / "nested").mkdir(parents=True)
    (src_plugin / "skills" / "setup" / "SKILL.md").write_text("# Setup\n", encoding="utf-8")
    (src_plugin / "skills" / "setup" / "nested" / "cycle").symlink_to("../../setup")
    for rel in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        p = src_preview / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8")

    monkeypatch.setattr(BUILDER, "PLUGIN", src_plugin)
    monkeypatch.setattr(BUILDER, "PREVIEW", src_preview)
    with pytest.raises(SystemExit, match="symlink cycle in preview source"):
        BUILDER.build(tmp_path / "out_cold_cycle")

    # Warm rebuild also detects interior real-subdirectory cycle added after initial build.
    (src_plugin / "skills" / "setup" / "nested" / "cycle").unlink()
    warm_out = tmp_path / "out_warm_cycle"
    BUILDER.build(warm_out)
    (src_plugin / "skills" / "setup" / "nested" / "cycle").symlink_to("../../setup")
    with pytest.raises(SystemExit, match="symlink cycle in preview source"):
        BUILDER.build(warm_out)


def test_warm_preview_rebuild_detects_same_size_same_mtime_edits_on_coarse_or_recent_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_plugin = tmp_path / "coarse_plugin_src"
    src_preview = tmp_path / "coarse_preview_src"
    skill_md = src_plugin / "skills" / "setup" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("# Version A\n", encoding="utf-8")
    for rel in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        p = src_preview / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8")

    monkeypatch.setattr(BUILDER, "PLUGIN", src_plugin)
    monkeypatch.setattr(BUILDER, "PREVIEW", src_preview)

    out_dir = tmp_path / "coarse_out"
    # Case 1: whole-second coarse mtime (sub-second ns == 0) in the past with same byte length.
    coarse_ns = 1_700_000_000 * 1_000_000_000
    os.utime(skill_md, ns=(coarse_ns, coarse_ns))
    BUILDER.build(out_dir)
    dst_md = out_dir / "neatlogs" / "skills" / "setup" / "SKILL.md"
    assert dst_md.read_text(encoding="utf-8") == "# Version A\n"

    skill_md.write_text("# Version B\n", encoding="utf-8")
    os.utime(skill_md, ns=(coarse_ns, coarse_ns))
    assert os.stat(skill_md).st_mtime_ns == os.stat(dst_md).st_mtime_ns
    assert os.stat(skill_md).st_size == os.stat(dst_md).st_size
    BUILDER.build(out_dir)
    assert dst_md.read_text(encoding="utf-8") == "# Version B\n"

    # Case 2: sub-second mtime within 1s of current wall clock with same byte length.
    import time

    recent_ns = time.time_ns() - 50_000_000 + 123  # non-zero sub-second ns, <1s old
    os.utime(skill_md, ns=(recent_ns, recent_ns))
    BUILDER.build(out_dir)
    skill_md.write_text("# Version C\n", encoding="utf-8")
    os.utime(skill_md, ns=(recent_ns, recent_ns))
    BUILDER.build(out_dir)
    assert dst_md.read_text(encoding="utf-8") == "# Version C\n"


def test_cold_clonefile_bulk_donor_permissions_evals_cycles_and_exdev_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview = tmp_path / "preview"
    for rel in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        p = preview / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8")

    donor_skills = tmp_path / "donor_skills"
    donor_skills.mkdir()
    # Extra siblings inside donor_parent that must NOT appear in staged output.
    (donor_skills / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
    unlinked_dir = donor_skills / "unlinked-extra-skill"
    unlinked_dir.mkdir()
    (unlinked_dir / "SKILL.md").write_text("# Unlinked\n", encoding="utf-8")

    plugin = tmp_path / "plugins" / "neatlogs"
    (plugin / "skills").mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name":"neatlogs"}\n', encoding="utf-8")

    # 10 pure symlinked donor skills (>= 8 triggers 1-syscall bulk donor-parent clonefile)
    # with diverse file modes: 0o755, 0o640, 0o664, 0o644.
    modes = (0o755, 0o640, 0o664, 0o644)
    for idx in range(10):
        sname = f"donor-skill-{idx:02d}"
        sdir = donor_skills / sname
        (sdir / "references").mkdir(parents=True)
        md = sdir / "SKILL.md"
        md.write_text(f"# {sname}\n", encoding="utf-8")
        os.chmod(md, 0o644)
        payload_file = sdir / "references" / "asset.sh"
        payload_file.write_text(f"#!/bin/sh\necho {idx}\n", encoding="utf-8")
        os.chmod(payload_file, modes[idx % len(modes)])
        os.symlink(sdir, plugin / "skills" / sname)

    # Inline pure skill + inline impure skill (contains evals + interior file symlink).
    inline_pure = plugin / "skills" / "setup"
    inline_pure.mkdir()
    (inline_pure / "SKILL.md").write_text("# Setup\n", encoding="utf-8")

    ext_target = tmp_path / "shared-note.md"
    ext_target.write_text("Shared note\n", encoding="utf-8")
    os.chmod(ext_target, 0o640)

    inline_impure = plugin / "skills" / "verify"
    (inline_impure / "evals").mkdir(parents=True)
    (inline_impure / "evals" / "case.md").write_text("exclude me\n", encoding="utf-8")
    (inline_impure / "SKILL.md").write_text("# Verify\n", encoding="utf-8")
    os.symlink(ext_target, inline_impure / "note.md")

    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    # 1. Cold build using native clonefile (on darwin) vs pure stream fallback.
    clone_calls: list[tuple[str, str]] = []
    real_clone_syscall = BUILDER._clonefile_syscall

    def recording_clone(src: str, dst: str, flags: int = BUILDER.CLONE_NOFOLLOW) -> None:
        clone_calls.append((src, dst))
        real_clone_syscall(src, dst, flags)

    monkeypatch.setattr(BUILDER, "_clonefile_syscall", recording_clone)
    out_cloned = tmp_path / "out_cloned"
    BUILDER.build(out_cloned)

    if BUILDER._DARWIN_CLONEFILE is not None:
        # Donor parent cloned in 1 single bulk call rather than 10 per-skill calls.
        assert any(
            os.path.realpath(src) == os.path.realpath(donor_skills)
            for src, _ in clone_calls
        ), clone_calls

    monkeypatch.setattr(BUILDER, "_DARWIN_CLONEFILE", None)
    out_stream = tmp_path / "out_stream"
    BUILDER.build(out_stream)
    monkeypatch.undo()

    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    assert _snapshot_tree(out_cloned) == _snapshot_tree(out_stream)
    assert not (out_cloned / "neatlogs" / "skills" / ".DS_Store").exists()
    assert not (out_cloned / "neatlogs" / "skills" / "unlinked-extra-skill").exists()
    assert not (out_cloned / "neatlogs" / "skills" / "verify" / "evals").exists()
    for idx in range(10):
        asset = (
            out_cloned
            / "neatlogs"
            / "skills"
            / f"donor-skill-{idx:02d}"
            / "references"
            / "asset.sh"
        )
        assert stat.S_IMODE(os.lstat(asset).st_mode) == modes[idx % len(modes)]

    # 2. Direct _is_pure_cloneable_subtree validator checks: evals, symlink, cycle, FIFO.
    pure_dir = donor_skills / "donor-skill-00"
    pst = os.lstat(pure_dir)
    assert (
        BUILDER._is_pure_cloneable_subtree(
            str(pure_dir), frozenset({(pst.st_dev, pst.st_ino)}), 0o755
        )
        is True
    )
    assert (
        BUILDER._is_pure_cloneable_subtree(str(inline_impure), frozenset(), 0o755)
        is False
    )
    sub_st = os.lstat(pure_dir / "references")
    with pytest.raises(SystemExit, match="symlink cycle in preview source"):
        BUILDER._is_pure_cloneable_subtree(
            str(pure_dir), frozenset({(sub_st.st_dev, sub_st.st_ino)}), 0o755
        )
    if hasattr(os, "mkfifo"):
        fifo_dir = tmp_path / "fifo_pure_check"
        fifo_dir.mkdir()
        os.mkfifo(fifo_dir / "bad.fifo")
        with pytest.raises(
            SystemExit, match="unsupported non-regular entry in preview source"
        ):
            BUILDER._is_pure_cloneable_subtree(str(fifo_dir), frozenset(), 0o755)

    # 3. EXDEV cross-device fallback (including partial destination cleanup and sticky circuit-breaker)
    # probes clonefile once instead of O(N) times and matches byte-for-byte.
    exdev_probes: list[tuple[str, str]] = []

    def simulated_exdev_clone(
        src: str, dst: str, flags: int = BUILDER.CLONE_NOFOLLOW
    ) -> None:
        exdev_probes.append((src, dst))
        if os.path.isdir(src):
            os.mkdir(dst, 0o755)
            (Path(dst) / "partial.tmp").write_text("partial", encoding="utf-8")
        else:
            Path(dst).write_text("partial", encoding="utf-8")
        raise OSError(errno.EXDEV, "Cross-device link", src, None, dst)

    monkeypatch.setattr(BUILDER, "_clonefile_syscall", simulated_exdev_clone)
    out_exdev = tmp_path / "out_exdev"
    BUILDER.build(out_exdev)
    assert _snapshot_tree(out_exdev) == _snapshot_tree(out_stream)
    if BUILDER._DARWIN_CLONEFILE is not None:
        assert len(exdev_probes) == 1

    # 4. Linux `copy_file_range` EOF-proof single-call copy (`step = remaining + 1`, 0 extra os.read)
    # and concurrent-growth / empty-file handling.
    cfr_src = tmp_path / "cfr_src.bin"
    cfr_payload = b"Linux copy_file_range single-syscall EOF proof\n" * 16
    cfr_src.write_bytes(cfr_payload)

    cfr_steps: list[int] = []
    read_fds: list[int] = []
    real_read = os.read
    real_write = os.write

    def fake_copy_file_range(fd_in: int, fd_out: int, count: int) -> int:
        cfr_steps.append(count)
        chunk = real_read(fd_in, count)
        return real_write(fd_out, chunk) if chunk else 0

    def tracking_read(fd: int, n: int) -> bytes:
        read_fds.append(fd)
        return real_read(fd, n)

    with pytest.MonkeyPatch.context() as mp_cfr:
        mp_cfr.setattr(BUILDER, "_HAS_COPY_FILE_RANGE", True)
        mp_cfr.setattr(os, "copy_file_range", fake_copy_file_range, raising=False)
        mp_cfr.setattr(os, "read", tracking_read)

        # 4a. Normal file (`0 < size_hint < _COPY_CHUNK_BYTES`): proves EOF strictly via `written == 0` (0 os.read!).
        cfr_dst = tmp_path / "cfr_dst.bin"
        fd_in = os.open(cfr_src, os.O_RDONLY)
        fd_out = os.open(cfr_dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            BUILDER._copy_fd_bytes_cold(fd_in, fd_out, len(cfr_payload))
        finally:
            os.close(fd_out)
            os.close(fd_in)
        assert cfr_dst.read_bytes() == cfr_payload
        assert cfr_steps == [len(cfr_payload) + 1, 1]
        assert read_fds == []

        # 4b. Concurrently grown file (`actual_len > size_hint`): drains tail cleanly via os.read!
        cfr_steps.clear()
        read_fds.clear()
        cfr_grown_dst = tmp_path / "cfr_grown_dst.bin"
        fd_in = os.open(cfr_src, os.O_RDONLY)
        fd_out = os.open(cfr_grown_dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            BUILDER._copy_fd_bytes_cold(fd_in, fd_out, 32)
        finally:
            os.close(fd_out)
            os.close(fd_in)
        assert cfr_grown_dst.read_bytes() == cfr_payload
        assert cfr_steps == [33]
        assert len(read_fds) >= 1

        # 4c. Empty 0-byte file (`size_hint == 0`): verifies 0 bytes and returns early with 0 copy_file_range calls.
        cfr_steps.clear()
        read_fds.clear()
        empty_src = tmp_path / "empty_src.bin"
        empty_src.write_bytes(b"")
        empty_dst = tmp_path / "empty_dst.bin"
        fd_in = os.open(empty_src, os.O_RDONLY)
        fd_out = os.open(empty_dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            BUILDER._copy_fd_bytes_cold(fd_in, fd_out, 0)
        finally:
            os.close(fd_out)
            os.close(fd_in)
        assert empty_dst.read_bytes() == b""
        assert cfr_steps == []
        assert len(read_fds) == 1

        # 4d (F4). Storage-extent short return (`written == size_hint < step`) on a concurrently grown file
        # MUST NOT be treated as EOF (`written == 0` is the sole EOF proof); drains grown tail via _stream_fd_bytes!
        extent_steps: list[int] = []
        read_fds.clear()

        def short_extent_copy_file_range(fd_in_arg: int, fd_out_arg: int, count: int) -> int:
            extent_steps.append(count)
            cap = 32 if len(extent_steps) == 1 else count
            chunk = real_read(fd_in_arg, min(count, cap))
            return real_write(fd_out_arg, chunk) if chunk else 0

        mp_cfr.setattr(os, "copy_file_range", short_extent_copy_file_range, raising=False)
        cfr_extent_dst = tmp_path / "cfr_extent_dst.bin"
        fd_in = os.open(cfr_src, os.O_RDONLY)
        fd_out = os.open(cfr_extent_dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            BUILDER._copy_fd_bytes_cold(fd_in, fd_out, 32)
        finally:
            os.close(fd_out)
            os.close(fd_in)
        assert cfr_extent_dst.read_bytes() == cfr_payload
        assert extent_steps == [33, 1]
        assert len(read_fds) >= 1


def test_sync_shared_references_size_drift_zero_read_and_missing_clonefile_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_shared_sync_repo(tmp_path)
    # Sync missing copies from scratch (exercises APFS clonefile fast path on darwin).
    count_holder = [0]
    errors_holder: list[list[str]] = [[]]

    def _run_cold_sync() -> None:
        for skill in SYNCER.CONSUMING_SKILLS:
            refs = tmp_path / "skills" / skill / "references"
            if refs.exists():
                SYNCER._rmtree(os.fspath(refs))
        manifest = tmp_path / "shared" / "manifest.json"
        if manifest.exists():
            manifest.unlink()
        c, e = SYNCER.sync_shared_references(tmp_path, check=False)
        count_holder[0] = c
        errors_holder[0] = e

    elapsed_create_ms = _best_of_ms(_run_cold_sync, repeats=3)
    count, errors = count_holder[0], errors_holder[0]
    assert errors == []
    assert count == len(SYNCER.REQUIRED_SHARED_FILES) * len(SYNCER.CONSUMING_SKILLS)
    assert elapsed_create_ms < 2500.0

    for skill in SYNCER.CONSUMING_SKILLS:
        for fname in SYNCER.REQUIRED_SHARED_FILES:
            dest = tmp_path / "skills" / skill / "references" / fname
            src = tmp_path / "shared" / fname
            assert dest.read_bytes() == src.read_bytes()
            assert stat.S_IMODE(os.lstat(dest).st_mode) == 0o644

    # Introduce size drift on all copies and verify --check rejects via size check with 0 os.open / 0 os.read calls on drifted copies.
    drifted_paths: set[str] = set()
    for skill in SYNCER.CONSUMING_SKILLS:
        for fname in SYNCER.REQUIRED_SHARED_FILES:
            dest = tmp_path / "skills" / skill / "references" / fname
            dest.write_bytes(dest.read_bytes() + b"\nextra line\n")
            drifted_paths.add(os.fspath(dest))

    drifted_fds: set[int] = set()
    drifted_opens: list[str] = []
    drifted_reads: list[int] = []
    real_open = os.open
    real_read = os.read
    real_close = os.close

    def tracking_open(path, flags, mode=0o777):
        fd = real_open(path, flags, mode)
        p_str = os.fspath(path)
        if p_str in drifted_paths:
            drifted_opens.append(p_str)
            drifted_fds.add(fd)
        else:
            drifted_fds.discard(fd)
        return fd

    def tracking_read(fd: int, n: int) -> bytes:
        if fd in drifted_fds:
            drifted_reads.append(fd)
        return real_read(fd, n)

    def tracking_close(fd: int) -> None:
        drifted_fds.discard(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "read", tracking_read)
    monkeypatch.setattr(os, "close", tracking_close)

    drift_errors_holder: list[list[str]] = [[]]

    def _run_drift_check() -> None:
        _, de = SYNCER.sync_shared_references(tmp_path, check=True)
        drift_errors_holder[0] = de

    elapsed_drift_ms = _best_of_ms(_run_drift_check, repeats=3)
    drift_errors = drift_errors_holder[0]
    assert len(drift_errors) == len(drifted_paths)
    assert drifted_opens == []
    assert drifted_reads == []
    assert elapsed_drift_ms < 2500.0


def test_empty_existing_out_dir_preserves_inode_and_permissions_and_sync_honors_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Existing empty regular --out dir with 0o700 mode inside a 0o555 read-only parent dir
    # populates in place without os.replace over --out, preserving inode and 0o700 mode!
    preview, plugin, *_ = _make_synthetic_marketplace_sources(tmp_path)
    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    ro_parent = tmp_path / "ro_parent"
    ro_parent.mkdir()
    existing_empty = ro_parent / "existing_empty_out"
    existing_empty.mkdir(mode=0o700)
    os.chmod(existing_empty, 0o700)
    before_ino = os.lstat(existing_empty).st_ino
    os.chmod(ro_parent, 0o555)
    try:
        BUILDER.build(existing_empty)
        after_st = os.lstat(existing_empty)
        assert after_st.st_ino == before_ino
        assert stat.S_IMODE(after_st.st_mode) == 0o700
        assert (existing_empty / ".neatlogs-preview").is_file()
        assert (existing_empty / "neatlogs" / "skills" / "inline-skill" / "SKILL.md").is_file()
        assert (existing_empty / "neatlogs" / "skills" / "linked-skill" / "SKILL.md").is_file()
    finally:
        os.chmod(ro_parent, 0o755)

    # 2. sync-shared-references normalizes cloned missing-file permissions to 0o666 & ~umask
    # without mutating process-wide os.umask.
    sync_repo = tmp_path / "umask_sync_repo"
    _make_shared_sync_repo(sync_repo)
    for src_md in (sync_repo / "shared").glob("*.md"):
        os.chmod(src_md, 0o644)
    orig_umask = os.umask
    old_umask = orig_umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as mp_u:
            def _forbid_umask(_mask: int) -> int:
                raise AssertionError("sync_shared_references must not mutate os.umask")

            mp_u.setattr(os, "umask", _forbid_umask)
            cnt, errs = SYNCER.sync_shared_references(sync_repo, check=False)
    finally:
        orig_umask(old_umask)
    assert errs == [] and cnt > 0
    for skill in SYNCER.CONSUMING_SKILLS:
        for fname in SYNCER.REQUIRED_SHARED_FILES:
            dest = sync_repo / "skills" / skill / "references" / fname
            assert stat.S_IMODE(os.lstat(dest).st_mode) == (0o666 & ~0o077)


def test_f3_sync_clonefile_never_exposes_unmasked_dest_and_f6_finding5_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1 (F3). When src_imode != target_imode (e.g. 0o644 source under 0o077 umask -> 0o600),
    # _try_clonefile_missing NEVER clones directly to dest_path; it stages via .neatlogs-sync-tmp-*,
    # chmods before os.replace, and dest_path is born masked.
    f3_repo = tmp_path / "f3_repo"
    _make_shared_sync_repo(f3_repo)
    for src_md in (f3_repo / "shared").glob("*.md"):
        os.chmod(src_md, 0o644)

    cloned_targets: list[str] = []

    def fake_clonefile_c(src_b: bytes, dst_b: bytes, flags: int) -> int:
        src_s = os.fsdecode(src_b)
        dst_s = os.fsdecode(dst_b)
        cloned_targets.append(os.path.basename(dst_s))
        if os.path.lexists(dst_s):
            return -1
        src_mode = stat.S_IMODE(os.lstat(src_s).st_mode)
        data = Path(src_s).read_bytes()
        fd = SYNCER._ORIG_OS_OPEN(
            dst_s, os.O_WRONLY | os.O_CREAT | os.O_EXCL, src_mode
        )
        try:
            SYNCER._ORIG_OS_WRITE(fd, data)
            os.fchmod(fd, src_mode)
        finally:
            os.close(fd)
        return 0

    real_replace = os.replace
    replaced_modes: list[int] = []

    def checking_replace(src_p, dst_p):
        src_base = os.path.basename(os.fspath(src_p))
        if src_base.startswith(".neatlogs-sync-tmp-") and "-clone-" in src_base:
            assert not os.path.lexists(dst_p), f"dest existed before atomic replace: {dst_p}"
            replaced_modes.append(stat.S_IMODE(os.lstat(src_p).st_mode))
        return real_replace(src_p, dst_p)

    old_umask = os.umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as mp_f3:
            mp_f3.setattr(SYNCER, "_DARWIN_CLONEFILE", fake_clonefile_c)
            mp_f3.setattr(os, "replace", checking_replace)
            cnt, errs = SYNCER.sync_shared_references(f3_repo, check=False)
    finally:
        os.umask(old_umask)

    assert errs == [] and cnt == 18
    assert len(cloned_targets) == 18
    assert all(name.startswith(".neatlogs-sync-tmp-") for name in cloned_targets)
    assert replaced_modes == [0o600] * 18

    # When src_imode == target_imode (0o644 under 0o022 umask), clonefile targets dest_path directly.
    f3_direct = tmp_path / "f3_direct"
    _make_shared_sync_repo(f3_direct)
    for src_md in (f3_direct / "shared").glob("*.md"):
        os.chmod(src_md, 0o644)
    cloned_targets.clear()
    old_umask = os.umask(0o022)
    try:
        with pytest.MonkeyPatch.context() as mp_direct:
            mp_direct.setattr(SYNCER, "_DARWIN_CLONEFILE", fake_clonefile_c)
            cnt_d, errs_d = SYNCER.sync_shared_references(f3_direct, check=False)
    finally:
        os.umask(old_umask)
    assert errs_d == [] and cnt_d == 18
    assert all(not name.startswith(".neatlogs-sync-tmp-") for name in cloned_targets)

    # 2 (F6). Non-regular entries (directory and FIFO) at dest_path report accurate errors in --check
    # (never "missing synced copy") and repair cleanly in write mode without IsADirectoryError.
    f6_repo = tmp_path / "f6_repo"
    _make_shared_sync_repo(f6_repo)
    assert SYNCER.sync_shared_references(f6_repo, check=False)[1] == []

    dir_dest = f6_repo / "skills" / "neatlogs-py" / "references" / "phase-0-repo-scan.md"
    dir_dest.unlink()
    (dir_dest / "nested").mkdir(parents=True)
    (dir_dest / "nested" / "junk.txt").write_text("junk\n", encoding="utf-8")

    fifo_dest = f6_repo / "skills" / "neatlogs-ts" / "references" / "phase-0-repo-scan.md"
    has_fifo = hasattr(os, "mkfifo")
    if has_fifo:
        fifo_dest.unlink()
        os.mkfifo(fifo_dest)

    _, f6_check_errs = SYNCER.sync_shared_references(f6_repo, check=True)
    assert any(
        "skills/neatlogs-py/references/phase-0-repo-scan.md: must be a regular file copy, not a directory"
        == e
        for e in f6_check_errs
    ), f6_check_errs
    if has_fifo:
        assert any(
            "skills/neatlogs-ts/references/phase-0-repo-scan.md: must be a regular file copy"
            == e
            for e in f6_check_errs
        ), f6_check_errs
    assert not any("missing synced copy" in e for e in f6_check_errs), f6_check_errs

    repaired_cnt, repaired_errs = SYNCER.sync_shared_references(f6_repo, check=False)
    assert repaired_errs == [] and repaired_cnt == 18
    assert dir_dest.is_file() and not dir_dest.is_dir()
    if has_fifo:
        assert fifo_dest.is_file() and stat.S_ISREG(os.lstat(fifo_dest).st_mode)

    # 3 (Audit Finding 5). Canonical shared/*.md validation runs up front before unlinking stale files
    # or writing any destination copies.
    f5_repo = tmp_path / "f5_repo"
    _make_shared_sync_repo(f5_repo, extra_shared=("extra-removable.md",))
    assert SYNCER.sync_shared_references(f5_repo, check=False)[1] == []

    stale_copy = f5_repo / "skills" / "neatlogs-py" / "references" / "extra-removable.md"
    phase0_copy = f5_repo / "skills" / "neatlogs-py" / "references" / "phase-0-repo-scan.md"
    orig_phase0_bytes = phase0_copy.read_bytes()
    assert stale_copy.is_file()

    # Remove extra-removable.md, mutate phase-0-repo-scan.md, AND introduce an oversized canonical file.
    (f5_repo / "shared" / "extra-removable.md").unlink()
    (f5_repo / "shared" / "phase-0-repo-scan.md").write_text(
        "# Modified phase 0 that must NOT partially write\n", encoding="utf-8"
    )
    (f5_repo / "shared" / "zzz-oversized.md").write_text(
        "x" * (SYNCER.MAX_SHARED_BYTES + 100), encoding="utf-8"
    )

    f5_cnt, f5_errs = SYNCER.sync_shared_references(f5_repo, check=False)
    assert f5_cnt == 0
    assert any("zzz-oversized.md" in e for e in f5_errs), f5_errs
    assert stale_copy.is_file(), "stale copy was unlinked before canonical validation failed"
    assert phase0_copy.read_bytes() == orig_phase0_bytes, "destination partially mutated on invalid shared/"


def test_coarse_mtime_ctime_causality_zero_read_and_post_build_edit_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview, plugin, shared_skills = _make_synthetic_marketplace_sources(tmp_path / "src")
    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    coarse_ns = 1_700_000_000 * 1_000_000_000
    for base in (preview, plugin, shared_skills, tmp_path / "src"):
        for dp, _dn, fn in os.walk(base, followlinks=False):
            for fname in fn:
                fpath = os.path.join(dp, fname)
                if not os.path.islink(fpath):
                    os.utime(fpath, ns=(coarse_ns, coarse_ns))

    out_dir = tmp_path / "coarse_causality_out"
    BUILDER.build(out_dir)

    # Clean warm rebuild on coarse whole-second mtimes must perform 0 file os.open / os.read calls!
    file_opens: list[str] = []
    file_reads: list[int] = []
    real_open = os.open
    real_read = os.read

    with pytest.MonkeyPatch.context() as mp_io:
        mp_io.setattr(
            os,
            "open",
            lambda p, *a, **kw: (file_opens.append(os.fspath(p)), real_open(p, *a, **kw))[1],
        )
        mp_io.setattr(
            os,
            "read",
            lambda fd, n: (file_reads.append(fd), real_read(fd, n))[1],
        )
        BUILDER.build(out_dir)

    assert file_opens == []
    assert file_reads == []

    # Same-size edit + utime back to coarse_ns advances st_ctime_ns >= dst_st.st_ctime_ns and IS detected!
    guide_src = shared_skills / "linked-skill" / "references" / "guide.md"
    guide_dst = out_dir / "neatlogs" / "skills" / "linked-skill" / "references" / "guide.md"
    assert guide_dst.read_text(encoding="utf-8") == "Guide content\n"
    guide_src.write_text("Guide REVISED\n", encoding="utf-8")
    os.utime(guide_src, ns=(coarse_ns, coarse_ns))
    assert os.stat(guide_src).st_mtime_ns == os.stat(guide_dst).st_mtime_ns
    assert os.stat(guide_src).st_size == os.stat(guide_dst).st_size

    BUILDER.build(out_dir)
    assert guide_dst.read_text(encoding="utf-8") == "Guide REVISED\n"

    # Retargeting a regular-file symlink to a pre-existing older coarse-mtime target of equal size/mode
    # updates the symlink's own lstat ctime_ns (while target ctime_ns < dst ctime_ns) and MUST refresh!
    target_a = tmp_path / "sym_target_a.md"
    target_b = tmp_path / "sym_target_b.md"
    target_a.write_text("Target ALPHA!\n", encoding="utf-8")
    target_b.write_text("Target BRAVO!\n", encoding="utf-8")
    os.utime(target_a, ns=(coarse_ns, coarse_ns))
    os.utime(target_b, ns=(coarse_ns, coarse_ns))
    sym_link = plugin / "skills" / "inline-skill" / "retargeted.md"
    os.symlink(target_a, sym_link)
    BUILDER.build(out_dir)
    retargeted_dst = out_dir / "neatlogs" / "skills" / "inline-skill" / "retargeted.md"
    assert retargeted_dst.read_text(encoding="utf-8") == "Target ALPHA!\n"
    assert os.stat(target_b).st_ctime_ns <= os.stat(retargeted_dst).st_ctime_ns

    sym_tmp = plugin / "skills" / "inline-skill" / ".retarget-swap"
    os.symlink(target_b, sym_tmp)
    os.replace(sym_tmp, sym_link)
    BUILDER.build(out_dir)
    assert retargeted_dst.read_text(encoding="utf-8") == "Target BRAVO!\n"

    # Also verify under forced os.scandir fallback (_DARWIN_GETATTRLISTBULK = None).
    os.symlink(target_a, sym_tmp)
    os.replace(sym_tmp, sym_link)
    with pytest.MonkeyPatch.context() as mp_fb:
        mp_fb.setattr(BUILDER, "_DARWIN_GETATTRLISTBULK", None)
        BUILDER.build(out_dir)
    assert retargeted_dst.read_text(encoding="utf-8") == "Target ALPHA!\n"


def test_getattrlistbulk_vs_scandir_warm_parity_and_bulk_donor_evals_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview = tmp_path / "preview"
    for rel in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        p = preview / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8")

    donor_skills = tmp_path / "donor_skills"
    donor_skills.mkdir()
    plugin = tmp_path / "plugins" / "neatlogs"
    (plugin / "skills").mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name":"neatlogs"}\n', encoding="utf-8")

    # All 10 donor skills contain evals/ subdirectories; bulk 1-call donor clonefile must STILL trigger
    # and prune every evals/ directory cleanly!
    for idx in range(10):
        sname = f"eval-donor-{idx:02d}"
        sdir = donor_skills / sname
        (sdir / "references").mkdir(parents=True)
        (sdir / "evals" / "suite").mkdir(parents=True)
        (sdir / "evals" / "suite" / "case.md").write_text("exclude\n", encoding="utf-8")
        (sdir / "SKILL.md").write_text(f"# {sname}\n", encoding="utf-8")
        (sdir / "references" / "doc.md").write_text(f"Doc {idx}\n", encoding="utf-8")
        os.symlink(sdir, plugin / "skills" / sname)

    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    clone_srcs: list[str] = []
    real_clone = BUILDER._clonefile_syscall

    def tracking_clone(src: str, dst: str, flags: int = BUILDER.CLONE_NOFOLLOW) -> None:
        clone_srcs.append(os.path.realpath(src))
        real_clone(src, dst, flags)

    with pytest.MonkeyPatch.context() as mp_c:
        mp_c.setattr(BUILDER, "_clonefile_syscall", tracking_clone)
        out_bulk_warm = tmp_path / "out_bulk_warm"
        BUILDER.build(out_bulk_warm)

    if BUILDER._DARWIN_CLONEFILE is not None:
        assert os.path.realpath(donor_skills) in clone_srcs

    with pytest.MonkeyPatch.context() as mp_stream:
        mp_stream.setattr(BUILDER, "_DARWIN_CLONEFILE", None)
        out_scandir_warm = tmp_path / "out_scandir_warm"
        BUILDER.build(out_scandir_warm)
        out_enotsup_warm = tmp_path / "out_enotsup_warm"
        BUILDER.build(out_enotsup_warm)

    assert _snapshot_tree(out_bulk_warm) == _snapshot_tree(out_scandir_warm)
    for idx in range(10):
        assert not (
            out_bulk_warm / "neatlogs" / "skills" / f"eval-donor-{idx:02d}" / "evals"
        ).exists()

    # Apply mixed mutations to source and stale artifacts in all 3 warm targets, then compare
    # getattrlistbulk warm path vs forced os.scandir fallback vs ENOTSUP syscall fallback!
    (donor_skills / "eval-donor-03" / "references" / "doc.md").write_text(
        "Updated doc 03\n", encoding="utf-8"
    )
    new_inline = plugin / "skills" / "added-inline"
    new_inline.mkdir()
    (new_inline / "SKILL.md").write_text("# Added Inline\n", encoding="utf-8")
    for target_out in (out_bulk_warm, out_scandir_warm, out_enotsup_warm):
        (target_out / "neatlogs" / "skills" / "stale-file.txt").write_text(
            "stale\n", encoding="utf-8"
        )
        stale_d = target_out / "neatlogs" / "skills" / "stale-dir"
        stale_d.mkdir()
        (stale_d / "x.txt").write_text("x\n", encoding="utf-8")

    # 1. Native path (getattrlistbulk on Darwin)
    BUILDER.build(out_bulk_warm)

    # 2. Forced os.scandir fallback
    with pytest.MonkeyPatch.context() as mp_fb:
        mp_fb.setattr(BUILDER, "_DARWIN_GETATTRLISTBULK", None)
        BUILDER.build(out_scandir_warm)

    # 3. Simulated ENOTSUP (-1) from _getattrlistbulk_syscall
    with pytest.MonkeyPatch.context() as mp_err:
        mp_err.setattr(BUILDER, "_getattrlistbulk_syscall", lambda *_a: -1)
        BUILDER.build(out_enotsup_warm)

    fresh_ref = tmp_path / "fresh_ref"
    BUILDER.build(fresh_ref)
    ref_snap = _snapshot_tree(fresh_ref)
    assert _snapshot_tree(out_bulk_warm) == ref_snap
    assert _snapshot_tree(out_scandir_warm) == ref_snap
    assert _snapshot_tree(out_enotsup_warm) == ref_snap


def test_warm_non_coarse_subsecond_symlink_retargeting_refreshes_darwin_and_scandir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    preview, plugin, _ = _make_synthetic_marketplace_sources(tmp_path / "src")
    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    # Stamp two pre-existing targets with the EXACT SAME non-coarse sub-second st_mtime_ns
    # (simulating `cp -p` / `shutil.copy2` assets where st_mtime_ns % 1_000_000_000 != 0).
    non_coarse_ns = (
        ((time.time_ns() - 20_000_000_000) // 1_000_000_000) * 1_000_000_000
        + 123_456_789
    )
    assert (non_coarse_ns % 1_000_000_000) != 0
    for dp, _dn, fn in os.walk(tmp_path / "src", followlinks=False):
        for fname in fn:
            fpath = os.path.join(dp, fname)
            if not os.path.islink(fpath):
                os.utime(fpath, ns=(non_coarse_ns, non_coarse_ns))

    target_a = tmp_path / "subsec_target_a.md"
    target_b = tmp_path / "subsec_target_b.md"
    target_a.write_text("Subsecond ALPHA!\n", encoding="utf-8")
    target_b.write_text("Subsecond BRAVO!\n", encoding="utf-8")
    os.utime(target_a, ns=(non_coarse_ns, non_coarse_ns))
    os.utime(target_b, ns=(non_coarse_ns, non_coarse_ns))
    assert os.stat(target_a).st_mtime_ns == os.stat(target_b).st_mtime_ns
    assert os.stat(target_a).st_size == os.stat(target_b).st_size

    sym_link = plugin / "skills" / "inline-skill" / "retargeted-subsec.md"
    os.symlink(target_a, sym_link)

    out_dir = tmp_path / "subsec_retarget_out"
    BUILDER.build(out_dir)
    dst_file = out_dir / "neatlogs" / "skills" / "inline-skill" / "retargeted-subsec.md"
    assert dst_file.read_text(encoding="utf-8") == "Subsecond ALPHA!\n"
    assert os.stat(target_b).st_ctime_ns <= os.stat(dst_file).st_ctime_ns

    # 1. Atomic retarget to target_b on native path (Darwin getattrlistbulk when available).
    swap_tmp = plugin / "skills" / "inline-skill" / ".subsec-swap"
    os.symlink(target_b, swap_tmp)
    os.replace(swap_tmp, sym_link)
    BUILDER.build(out_dir)
    assert dst_file.read_text(encoding="utf-8") == "Subsecond BRAVO!\n"

    # 2. Atomic retarget back to target_a under forced os.scandir fallback (_DARWIN_GETATTRLISTBULK = None).
    os.symlink(target_a, swap_tmp)
    os.replace(swap_tmp, sym_link)
    with pytest.MonkeyPatch.context() as mp_scandir:
        mp_scandir.setattr(BUILDER, "_DARWIN_GETATTRLISTBULK", None)
        BUILDER.build(out_dir)
    assert dst_file.read_text(encoding="utf-8") == "Subsecond ALPHA!\n"

    # 3. Subsequent clean warm rebuild (with link_ctime_ns < dst_ctime_ns) performs 0 opens & 0 writes!
    opens: list[str] = []
    writes: list[int] = []
    real_open = os.open
    real_write = os.write
    with pytest.MonkeyPatch.context() as mp_zero:
        mp_zero.setattr(
            os,
            "open",
            lambda p, *a, **kw: (opens.append(os.fspath(p)), real_open(p, *a, **kw))[1],
        )
        mp_zero.setattr(
            os,
            "write",
            lambda fd, d: (writes.append(fd), real_write(fd, d))[1],
        )
        BUILDER.build(out_dir)
    assert opens == []
    assert writes == []


def test_cross_mount_exdev_circuit_breakers_for_copy_file_range_and_sync_clonefile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes

    # 1. build-preview-marketplace.py sticky per-build() cfr_disabled circuit-breaker on EXDEV.
    preview, plugin, _ = _make_synthetic_marketplace_sources(tmp_path / "cfr_src")
    extra_dir = plugin / "skills" / "inline-skill" / "references"
    extra_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(30):
        (extra_dir / f"ref-{idx:02d}.md").write_text(
            f"# Ref {idx:02d}\nBody line.\n", encoding="utf-8"
        )

    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    ref_out = tmp_path / "cfr_ref_out"
    BUILDER.build(ref_out)
    ref_snap = _snapshot_tree(ref_out)

    cfr_exdev_calls = 0

    def exdev_copy_file_range(fd_in: int, fd_out: int, count: int) -> int:
        nonlocal cfr_exdev_calls
        cfr_exdev_calls += 1
        raise OSError(errno.EXDEV, "Cross-device link")

    run_seq = 0
    with pytest.MonkeyPatch.context() as mp_cfr_exdev:
        mp_cfr_exdev.setattr(BUILDER, "_DARWIN_CLONEFILE", None)
        mp_cfr_exdev.setattr(BUILDER, "_HAS_COPY_FILE_RANGE", True)
        mp_cfr_exdev.setattr(
            os, "copy_file_range", exdev_copy_file_range, raising=False
        )

        def _run_cfr_exdev_build() -> None:
            nonlocal cfr_exdev_calls, run_seq
            cfr_exdev_calls = 0
            run_seq += 1
            out_p = tmp_path / f"cfr_exdev_out_{run_seq}"
            BUILDER.build(out_p)
            assert _snapshot_tree(out_p) == ref_snap
            assert cfr_exdev_calls == 1

        elapsed_cfr_ms = _best_of_ms(_run_cfr_exdev_build, repeats=3)
        assert elapsed_cfr_ms < 2500.0

    # Verify cfr_disabled is scoped per-build() so a subsequent same-mount build uses copy_file_range!
    cfr_ok_calls = 0
    real_read = os.read
    real_write = os.write

    def working_copy_file_range(fd_in: int, fd_out: int, count: int) -> int:
        nonlocal cfr_ok_calls
        cfr_ok_calls += 1
        chunk = real_read(fd_in, count)
        return real_write(fd_out, chunk) if chunk else 0

    with pytest.MonkeyPatch.context() as mp_cfr_ok:
        mp_cfr_ok.setattr(BUILDER, "_DARWIN_CLONEFILE", None)
        mp_cfr_ok.setattr(BUILDER, "_HAS_COPY_FILE_RANGE", True)
        mp_cfr_ok.setattr(
            os, "copy_file_range", working_copy_file_range, raising=False
        )
        out_same_mount = tmp_path / "cfr_same_mount_out"
        BUILDER.build(out_same_mount)
        assert _snapshot_tree(out_same_mount) == ref_snap
        assert cfr_ok_calls > 30

    # 2. sync-shared-references.py sticky per-sync_shared_references() clone_disabled circuit-breaker on EXDEV.
    sync_calls = 0

    def exdev_sync_clonefile(_src_b: bytes, _dst_b: bytes, _flags: int) -> int:
        nonlocal sync_calls
        sync_calls += 1
        ctypes.set_errno(errno.EXDEV)
        return -1

    for idx_u, test_umask in enumerate((0o022, 0o077)):
        sync_repo = tmp_path / f"sync_exdev_{idx_u}"
        _make_shared_sync_repo(sync_repo)
        for src_md in (sync_repo / "shared").glob("*.md"):
            os.chmod(src_md, 0o644)

        old_u = os.umask(test_umask)
        try:
            with pytest.MonkeyPatch.context() as mp_sync_exdev:
                mp_sync_exdev.setattr(
                    SYNCER, "_DARWIN_CLONEFILE", exdev_sync_clonefile
                )

                def _run_sync_exdev() -> None:
                    nonlocal sync_calls
                    for sk in SYNCER.CONSUMING_SKILLS:
                        refs = sync_repo / "skills" / sk / "references"
                        if refs.exists():
                            SYNCER._rmtree(os.fspath(refs))
                    sync_calls = 0
                    cnt, errs = SYNCER.sync_shared_references(
                        sync_repo, check=False
                    )
                    assert errs == [] and cnt == 18
                    assert sync_calls == 1

                elapsed_sync_ms = _best_of_ms(_run_sync_exdev, repeats=3)
                assert elapsed_sync_ms < 2500.0
        finally:
            os.umask(old_u)

        for sk in SYNCER.CONSUMING_SKILLS:
            for fname in SYNCER.REQUIRED_SHARED_FILES:
                dest = sync_repo / "skills" / sk / "references" / fname
                assert dest.read_bytes() == (sync_repo / "shared" / fname).read_bytes()
                assert stat.S_IMODE(os.lstat(dest).st_mode) == (0o666 & ~test_umask)

    # Verify clone_disabled resets on the next sync_shared_references() invocation!
    ok_clone_calls = 0

    def working_sync_clonefile(src_b: bytes, dst_b: bytes, _flags: int) -> int:
        nonlocal ok_clone_calls
        ok_clone_calls += 1
        src_s = os.fsdecode(src_b)
        dst_s = os.fsdecode(dst_b)
        src_mode = stat.S_IMODE(os.lstat(src_s).st_mode)
        fd = SYNCER._ORIG_OS_OPEN(
            dst_s, os.O_WRONLY | os.O_CREAT | os.O_EXCL, src_mode
        )
        try:
            SYNCER._ORIG_OS_WRITE(fd, Path(src_s).read_bytes())
        finally:
            os.close(fd)
        return 0

    same_mount_repo = tmp_path / "sync_same_mount"
    _make_shared_sync_repo(same_mount_repo)
    old_u = os.umask(0o022)
    try:
        with pytest.MonkeyPatch.context() as mp_sync_ok:
            mp_sync_ok.setattr(
                SYNCER, "_DARWIN_CLONEFILE", working_sync_clonefile
            )
            cnt_ok, errs_ok = SYNCER.sync_shared_references(
                same_mount_repo, check=False
            )
    finally:
        os.umask(old_u)
    assert errs_ok == [] and cnt_ok == 18
    assert ok_clone_calls == 18


def test_warm_dir_symlink_retargeting_subsecond_cp_p_and_future_mtime_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    for mode_idx, disable_bulk in enumerate((False, True)):
        case_root = tmp_path / f"w6_f5_{mode_idx}"
        preview, plugin, shared_skills = _make_synthetic_marketplace_sources(
            case_root / "src"
        )
        # Prepare a second pre-existing skill directory `linked-skill-v2` BEFORE initial build(out),
        # with identical file sizes, modes, and identical old non-zero subsecond mtime_ns!
        v1_dir = shared_skills / "linked-skill"
        v2_dir = shared_skills / "linked-skill-v2"
        v2_dir.mkdir(parents=True)
        (v2_dir / "references").mkdir()
        (v2_dir / "scripts").mkdir()

        v1_skill_bytes = (v1_dir / "SKILL.md").read_bytes()
        v1_guide_bytes = (v1_dir / "references" / "guide.md").read_bytes()
        v1_run_bytes = (v1_dir / "scripts" / "run.sh").read_bytes()
        v2_skill_bytes = b"V" + v1_skill_bytes[1:]
        v2_guide_bytes = b"W" + v1_guide_bytes[1:]
        assert len(v2_skill_bytes) == len(v1_skill_bytes)
        assert len(v2_guide_bytes) == len(v1_guide_bytes)

        (v2_dir / "SKILL.md").write_bytes(v2_skill_bytes)
        (v2_dir / "references" / "guide.md").write_bytes(v2_guide_bytes)
        (v2_dir / "scripts" / "run.sh").write_bytes(v1_run_bytes)
        os.chmod(v2_dir / "scripts" / "run.sh", 0o755)

        past_subsec_ns = time.time_ns() - 30_000_000_000 + 123_456_789
        if (past_subsec_ns % 1_000_000_000) == 0:
            past_subsec_ns += 123_456_789
        for root_p in (preview, plugin, shared_skills):
            for dp, _dn, fn in os.walk(root_p):
                for fname in fn:
                    fp = os.path.join(dp, fname)
                    if not os.path.islink(fp):
                        os.utime(fp, ns=(past_subsec_ns, past_subsec_ns))

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(BUILDER, "PREVIEW", preview)
            mp.setattr(BUILDER, "PLUGIN", plugin)
            if disable_bulk:
                mp.setattr(BUILDER, "_DARWIN_GETATTRLISTBULK", None)

            out_dir = case_root / "out"
            BUILDER.build(out_dir)

            # 1. Retarget directory symlink `plugin/skills/linked-skill` -> `v2_dir`!
            # Notice `v2_dir`'s files have ctime_ns < out_dir's files AND identical subsecond mtime_ns!
            skill_link = plugin / "skills" / "linked-skill"
            assert skill_link.is_symlink()
            tmp_sym = plugin / "skills" / ".retarget-linked-skill"
            tmp_sym.symlink_to(v2_dir)
            os.replace(tmp_sym, skill_link)

            # 2. `cp -p` equal-size regular-file overwrite preserving non-zero subsecond mtime_ns!
            inline_md = plugin / "skills" / "inline-skill" / "SKILL.md"
            orig_inline = inline_md.read_bytes()
            edited_inline = b"Z" + orig_inline[1:]
            assert len(edited_inline) == len(orig_inline)
            inline_md.write_bytes(edited_inline)
            os.utime(inline_md, ns=(past_subsec_ns, past_subsec_ns))

            # 3. Future-dated `src_mtime_ns > now_ns` equal-size edit with matching future dst mtime!
            mp_src = plugin / "plugin.json"
            mp_dst = out_dir / "neatlogs" / "plugin.json"
            orig_pj = mp_src.read_bytes()
            edited_pj = orig_pj[:-2] + b" \n"
            assert len(edited_pj) == len(orig_pj)
            future_ns = time.time_ns() + 60_000_000_000 + 777_888
            mp_src.write_bytes(edited_pj)
            os.utime(mp_src, ns=(future_ns, future_ns))
            os.utime(mp_dst, ns=(future_ns, future_ns))

            BUILDER.build(out_dir)

            assert (
                out_dir / "neatlogs" / "skills" / "linked-skill" / "SKILL.md"
            ).read_bytes() == v2_skill_bytes
            assert (
                out_dir
                / "neatlogs"
                / "skills"
                / "linked-skill"
                / "references"
                / "guide.md"
            ).read_bytes() == v2_guide_bytes
            assert (
                out_dir / "neatlogs" / "skills" / "inline-skill" / "SKILL.md"
            ).read_bytes() == edited_inline
            assert mp_dst.read_bytes() == edited_pj


def test_io_short_read_post_stat_growth_and_zero_write_eio_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conftest import _load_singleton_module

    packager = _load_singleton_module(
        "_packager_io_guard_test", ROOT / "scripts" / "package-skills.py"
    )
    real_read = os.read

    # 1. Post-fstat growth where first `os.read(fd, size_hint + 1)` returns exactly `size_hint` bytes
    # preserves `extra = os.read(fd, 1)` + trailing bytes across packager, syncer, and marketplace builder!
    grown_payload = b"0123456789ABCDEF_GROWN_TAIL_BYTES"
    f_in = tmp_path / "grown_src.bin"
    f_in.write_bytes(grown_payload)

    def _make_short_at_16():
        calls = 0

        def _short_read(fd: int, n: int) -> bytes:
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_read(fd, 16)
            return real_read(fd, n)

        return _short_read

    for reader_fn in (packager._read_all_fd, SYNCER._read_all_fd):
        fd = os.open(f_in, os.O_RDONLY)
        try:
            with pytest.MonkeyPatch.context() as mp_io:
                mp_io.setattr(os, "read", _make_short_at_16())
                assert reader_fn(fd, 16) == grown_payload
        finally:
            os.close(fd)

    # `_stream_fd_bytes` preserves `extra` byte on post-fstat growth
    f_out = tmp_path / "stream_out.bin"
    fd_in = os.open(f_in, os.O_RDONLY)
    fd_out = os.open(f_out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        with pytest.MonkeyPatch.context() as mp_st:
            mp_st.setattr(os, "read", _make_short_at_16())
            BUILDER._stream_fd_bytes(fd_in, fd_out, 16)
    finally:
        os.close(fd_in)
        os.close(fd_out)
    assert f_out.read_bytes() == grown_payload

    # `_read_regular_unchanged_bytes` and `_classify_dest_file` reject post-stat grown files!
    fd_probe_test = tmp_path / "grown_probe.md"
    fd_probe_test.write_bytes(grown_payload)
    with pytest.MonkeyPatch.context() as mp_ub:
        mp_ub.setattr(os, "read", _make_short_at_16())
        assert BUILDER._read_regular_unchanged_bytes(str(fd_probe_test), 16) is None

    # 2. Zero-progress `os.write` returning `0` raises `OSError(errno.EIO)` instead of spinning forever!
    sink = tmp_path / "zero_write_sink.bin"
    fd_w = os.open(sink, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        with pytest.MonkeyPatch.context() as mp_zw:
            mp_zw.setattr(os, "write", lambda _fd, _b: 0)
            with pytest.raises(OSError) as exc1:
                packager._write_all_fd(fd_w, b"abc")
            assert exc1.value.errno == errno.EIO
            with pytest.raises(OSError) as exc2:
                BUILDER._write_all(fd_w, b"abc")
            assert exc2.value.errno == errno.EIO
            with pytest.raises(OSError) as exc3:
                SYNCER._atomic_write_bytes(
                    str(tmp_path), "s.md", str(tmp_path / "s.md"), b"abc"
                )
            assert exc3.value.errno == errno.EIO
    finally:
        os.close(fd_w)


def test_staged_premasked_template_dir_clonefile_umask077_and_immutable_ctime_check_memo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import time

    SYNCER._DEST_VERIFIED_MEMO.clear()

    # 1. Staged pre-masked template-directory clonefile under strict `umask 0o077` across 16 skills (>= 4):
    repo = tmp_path / "tpl_clone_repo"
    (repo / "shared").mkdir(parents=True)
    for idx, fname in enumerate(SYNCER.REQUIRED_SHARED_FILES):
        p = repo / "shared" / fname
        p.write_text(
            f"# Canonical {fname} v{idx}\nShared reference body.\n",
            encoding="utf-8",
        )
        os.chmod(p, 0o644)

    many_skills = tuple(f"consuming-skill-{idx:02d}" for idx in range(16))
    for sk in many_skills:
        (repo / "skills" / sk).mkdir(parents=True)

    dir_clone_calls: list[tuple[str, str]] = []
    observed_tpl_modes: list[int] = []
    native_fn = SYNCER._get_darwin_clonefile()

    def dir_capable_clone_spy(src_b: bytes, dst_b: bytes, flags: int) -> int:
        src_s = os.fsdecode(src_b)
        dst_s = os.fsdecode(dst_b)
        dir_clone_calls.append((os.path.basename(src_s), dst_s))
        if os.path.isdir(src_s):
            for child in os.scandir(src_s):
                observed_tpl_modes.append(
                    stat.S_IMODE(child.stat(follow_symlinks=False).st_mode)
                )
        if native_fn is not None:
            return native_fn(src_b, dst_b, flags)
        if os.path.lexists(dst_s):
            return -1
        shutil.copytree(src_s, dst_s)
        return 0

    dir_capable_clone_spy._supports_dir_clone = True  # type: ignore[attr-defined]

    old_umask = os.umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SYNCER, "CONSUMING_SKILLS", many_skills)
            mp.setattr(SYNCER, "_DARWIN_CLONEFILE", dir_capable_clone_spy)
            cnt, errs = SYNCER.sync_shared_references(repo, check=False)
    finally:
        os.umask(old_umask)

    assert errs == []
    assert cnt == 16 * len(SYNCER.REQUIRED_SHARED_FILES)
    # Cloned in 1 directory clonefile call per missing skill (16 calls, NOT 16 * 3 = 48 per-file calls!)
    assert len(dir_clone_calls) == 16
    assert all(
        src_base.startswith(".neatlogs-sync-tpl-")
        for src_base, _ in dir_clone_calls
    )
    # Every file inside the private template directory was already masked to 0o600 before cloning (F3)!
    assert set(observed_tpl_modes) == {0o600}
    # Template directory is 100% cleaned up in finally!
    assert [
        p.name
        for p in (repo / "shared").iterdir()
        if p.name.startswith(".neatlogs-sync-tpl-")
    ] == []
    for sk in many_skills:
        for fname in SYNCER.REQUIRED_SHARED_FILES:
            dst_f = repo / "skills" / sk / "references" / fname
            assert dst_f.read_bytes() == (repo / "shared" / fname).read_bytes()
            assert stat.S_IMODE(os.lstat(dst_f).st_mode) == 0o600

    # 2. Immutable-ctime_ns `--check` verification memo (`>= 1s` old + non-zero subsecond `ctime_ns`):
    time.sleep(1.05)
    with pytest.MonkeyPatch.context() as mp_memo:
        mp_memo.setattr(SYNCER, "CONSUMING_SKILLS", many_skills)
        chk1_cnt, chk1_errs = SYNCER.sync_shared_references(repo, check=True)
        assert chk1_errs == [] and chk1_cnt == 16 * len(SYNCER.REQUIRED_SHARED_FILES)
        assert len(SYNCER._DEST_VERIFIED_MEMO) >= 16 * len(SYNCER.REQUIRED_SHARED_FILES)

        warm_ms = _best_of_ms(
            lambda: SYNCER.sync_shared_references(repo, check=True), repeats=5
        )
        assert warm_ms < 2000.0

        # Negative Control A: Same-size edit on canonical `shared/*.md` while destination stays memoized
        # MUST detect drift (`cached_bytes != new_src_bytes`)!
        src_p0 = repo / "shared" / SYNCER.REQUIRED_SHARED_FILES[0]
        orig_p0 = src_p0.read_bytes()
        edited_p0 = b"# CANONICAL" + orig_p0[11:]
        assert len(edited_p0) == len(orig_p0) and edited_p0 != orig_p0
        src_p0.write_bytes(edited_p0)
        _, src_drift_errs = SYNCER.sync_shared_references(repo, check=True)
        assert len(src_drift_errs) == 16
        src_p0.write_bytes(orig_p0)
        assert SYNCER.sync_shared_references(repo, check=True)[1] == []

        # Negative Control B: Same-size edit on 1 synced destination + backdated utime advances st_ctime_ns
        # -> memo miss -> `--check` immediately detects drift!
        dst_one = (
            repo
            / "skills"
            / many_skills[0]
            / "references"
            / SYNCER.REQUIRED_SHARED_FILES[0]
        )
        past_ns = time.time_ns() - 25_000_000_000 + 333_444
        dst_one.write_bytes(edited_p0)
        os.utime(dst_one, ns=(past_ns, past_ns))
        _, dst_drift_errs = SYNCER.sync_shared_references(repo, check=True)
        assert len(dst_drift_errs) == 1 and many_skills[0] in dst_drift_errs[0]


def test_qr2_f4_marker_byte_repair_and_qr2_f6_upfront_consuming_skill_and_stale_dir_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import shutil

    # 1. QR2-F4: Warm marketplace build repairs `.neatlogs-preview` even when corrupted to the EXACT same byte length.
    preview, plugin, _ = _make_synthetic_marketplace_sources(tmp_path / "mp_src")
    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    out_dir = tmp_path / "mp_out"
    BUILDER.build(out_dir)
    marker_file = out_dir / ".neatlogs-preview"
    assert marker_file.read_bytes() == BUILDER._MARKER_BYTES

    same_len_corrupt = b"X" * len(BUILDER._MARKER_BYTES)
    assert len(same_len_corrupt) == len(BUILDER._MARKER_BYTES)
    marker_file.write_bytes(same_len_corrupt)

    BUILDER.build(out_dir)
    assert marker_file.read_bytes() == BUILDER._MARKER_BYTES

    # 2. QR2-F6a: Missing consuming skill fails closed upfront BEFORE unlinking stale files or cloning earlier skills.
    repo_a = tmp_path / "sync_missing"
    _make_shared_sync_repo(repo_a)
    SYNCER.sync_shared_references(repo_a, check=False)
    first_skill = SYNCER.CONSUMING_SKILLS[0]
    last_skill = SYNCER.CONSUMING_SKILLS[-1]
    stale_in_first = repo_a / "skills" / first_skill / "references" / "retired.md"
    stale_in_first.write_text("# Keep on abort\n", encoding="utf-8")
    (repo_a / "shared" / SYNCER.SYNC_MANIFEST_NAME).write_text(
        json.dumps({"synced_files": [*sorted(SYNCER.REQUIRED_SHARED_FILES), "retired.md"]})
        + "\n",
        encoding="utf-8",
    )
    shutil.rmtree(repo_a / "skills" / last_skill)
    # Remove references/ on earlier skills to trigger the >= 4 missing-refs directory clonefile threshold if unguarded.
    for sk in SYNCER.CONSUMING_SKILLS[1:-1]:
        shutil.rmtree(repo_a / "skills" / sk / "references")

    cnt_a, errs_a = SYNCER.sync_shared_references(repo_a, check=False)
    assert cnt_a == 0
    assert any(f"skills/{last_skill}: consuming skill directory is missing" in e for e in errs_a)
    assert stale_in_first.is_file()
    for sk in SYNCER.CONSUMING_SKILLS[1:-1]:
        assert not (repo_a / "skills" / sk / "references").exists()

    # 3. QR2-F6b: Directory placed at a stale synced filename fails closed in `check=False` too.
    repo_b = tmp_path / "sync_stale_dir"
    _make_shared_sync_repo(repo_b)
    SYNCER.sync_shared_references(repo_b, check=False)
    stale_dir = repo_b / "skills" / last_skill / "references" / "retired_dir.md"
    stale_dir.mkdir(parents=True)
    stale_file_early = repo_b / "skills" / first_skill / "references" / "retired_dir.md"
    stale_file_early.write_text("# Untouched on abort\n", encoding="utf-8")
    (repo_b / "shared" / SYNCER.SYNC_MANIFEST_NAME).write_text(
        json.dumps({"synced_files": [*sorted(SYNCER.REQUIRED_SHARED_FILES), "retired_dir.md"]})
        + "\n",
        encoding="utf-8",
    )
    cnt_b, errs_b = SYNCER.sync_shared_references(repo_b, check=False)
    assert cnt_b == 0
    assert any("retired_dir.md: stale synced path is a directory" in e for e in errs_b)
    assert stale_dir.is_dir()
    assert stale_file_early.is_file()

    # 4. QR-F5: `check=True` rejects symlinked `skills/<skill>` consuming directories (even when target files match)
    #    and emits exactly ONE error (not 3 duplicate per-file errors) when a consuming skill directory is missing!
    repo_c = tmp_path / "sync_qrf5"
    _make_shared_sync_repo(repo_c)
    SYNCER.sync_shared_references(repo_c, check=False)

    # Case A: Missing skill in `check=True` emits exactly 1 error (and verifies the remaining 5*3=15 copies).
    shutil.rmtree(repo_c / "skills" / last_skill)
    cnt_chk_miss, errs_chk_miss = SYNCER.sync_shared_references(repo_c, check=True)
    assert cnt_chk_miss == (len(SYNCER.CONSUMING_SKILLS) - 1) * len(SYNCER.REQUIRED_SHARED_FILES)
    assert errs_chk_miss == [
        f"skills/{last_skill}: consuming skill directory is missing"
    ]

    # Case B: Symlinked skill directory pointing to a valid directory with matching synced files is rejected in BOTH modes.
    real_ext_skill = tmp_path / "external_matching_skill"
    (real_ext_skill / "references").mkdir(parents=True)
    for fname in SYNCER.REQUIRED_SHARED_FILES:
        (real_ext_skill / "references" / fname).write_bytes(
            (repo_c / "shared" / fname).read_bytes()
        )
    (repo_c / "skills" / last_skill).symlink_to(real_ext_skill, target_is_directory=True)

    cnt_chk_sym, errs_chk_sym = SYNCER.sync_shared_references(repo_c, check=True)
    assert cnt_chk_sym == (len(SYNCER.CONSUMING_SKILLS) - 1) * len(SYNCER.REQUIRED_SHARED_FILES)
    assert errs_chk_sym == [
        f"skills/{last_skill}: consuming skill directory must not be a symlink"
    ]
    cnt_wr_sym, errs_wr_sym = SYNCER.sync_shared_references(repo_c, check=False)
    assert cnt_wr_sym == 0
    assert errs_wr_sym == [
        f"skills/{last_skill}: consuming skill directory must not be a symlink"
    ]
