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
                if rel == ".neatlogs-preview":
                    parsed_fp = BUILDER._parse_marker_fingerprints(payload)
                    assert parsed_fp is not None, "invalid .neatlogs-preview fingerprint payload"
                    norm_payload: object = (
                        BUILDER._MARKER_BYTES,
                        tuple(
                            sorted(
                                (rp, sz)
                                for rp, (_ino, _ct, sz) in parsed_fp.items()
                            )
                        ),
                    )
                    mtime = None
                else:
                    norm_payload = payload
                    mtime = st.st_mtime_ns
                snap[("file", rel)] = (norm_payload, stat.S_IMODE(st.st_mode), mtime)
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
        assert warm_ms < 3000.0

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
    orig_marker_bytes = marker_file.read_bytes()
    assert orig_marker_bytes.startswith(BUILDER._MARKER_BYTES)
    assert BUILDER._parse_marker_fingerprints(orig_marker_bytes) is not None

    same_len_corrupt = b"X" * len(orig_marker_bytes)
    assert len(same_len_corrupt) == len(orig_marker_bytes)
    marker_file.write_bytes(same_len_corrupt)

    BUILDER.build(out_dir)
    repaired_marker_bytes = marker_file.read_bytes()
    assert repaired_marker_bytes.startswith(BUILDER._MARKER_BYTES)
    assert BUILDER._parse_marker_fingerprints(repaired_marker_bytes) is not None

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


def test_two_gen_sync_memo_above_4096_bulk_dirfd_readv_short_reads_and_skip_unmemoizable_fstat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    # 1. Explicit 2-generation memo rotation (`gen0 -> gen1`) + promotion on hit without thrashing.
    SYNCER._DEST_VERIFIED_MEMO.clear()
    with pytest.MonkeyPatch.context() as mp_rot:
        mp_rot.setattr(SYNCER, "_DEST_MEMO_GEN_MAX", 64)
        for idx in range(100):
            SYNCER._DEST_VERIFIED_MEMO.store(
                (1, idx + 1, 32, 1000, 1000, 0o100644),
                f"payload-{idx:03d}".encode("utf-8"),
            )
        # Disjoint gen0 (36 items) + gen1 (64 items) retains all 100 items instead of wiping to 36!
        assert len(SYNCER._DEST_VERIFIED_MEMO) == 100
        # Accessing an early item from gen1 promotes it into gen0 cleanly.
        assert SYNCER._DEST_VERIFIED_MEMO.lookup((1, 1, 32, 1000, 1000, 0o100644)) == b"payload-000"
        assert (1, 1, 32, 1000, 1000, 0o100644) in SYNCER._DEST_VERIFIED_MEMO
    SYNCER._DEST_VERIFIED_MEMO.clear()

    # 2. > 4,096 synced files (`170` skills * `26` shared files = `4,420 > 4,096`, >= 2,048 parallel shards):
    #    Cold (<1s) check skips redundant fstat(fd) on matched files; warm (>=1s) check hits 100% memo
    #    with 0 destination file reads on BOTH Darwin getattrlistbulk and Linux dir_fd fallback!
    big_repo = tmp_path / "big_sync_repo"
    extra_shared = tuple(f"extra-shared-{idx:02d}.md" for idx in range(23))
    all_shared = (*SYNCER.REQUIRED_SHARED_FILES, *extra_shared)
    assert len(all_shared) == 26
    skills_170 = tuple(f"skill-{idx:03d}" for idx in range(170))
    (big_repo / "shared").mkdir(parents=True)
    for idx, fname in enumerate(all_shared):
        (big_repo / "shared" / fname).write_text(
            f"# Shared {fname} v{idx}\nGuidance content body.\n",
            encoding="utf-8",
        )
    for sk in skills_170:
        (big_repo / "skills" / sk).mkdir(parents=True)

    with pytest.MonkeyPatch.context() as mp_big:
        mp_big.setattr(SYNCER, "CONSUMING_SKILLS", skills_170)
        cnt_w, errs_w = SYNCER.sync_shared_references(big_repo, check=False)
        assert errs_w == [] and cnt_w == 170 * 26

        # Fresh (<1s) or coarse-second files skip os.fstat(fd) on cold verification match!
        coarse_file = tmp_path / "coarse_dest.md"
        coarse_bytes = b"# Coarse clock verification payload\n"
        coarse_file.write_bytes(coarse_bytes)
        fstat_calls: list[int] = []
        real_fstat = os.fstat
        with pytest.MonkeyPatch.context() as mp_fs:
            mp_fs.setattr(
                os,
                "fstat",
                lambda fd: (fstat_calls.append(fd), real_fstat(fd))[1],
            )
            # now_ns right after creation -> (now_ns - l_ctime) < 1s -> eligible_for_memo is False -> 0 fstat!
            st_fresh = SYNCER._classify_dest_file(
                str(coarse_file), coarse_bytes, now_ns=os.lstat(coarse_file).st_ctime_ns + 100
            )
            assert st_fresh == SYNCER._STATE_MATCH
            assert fstat_calls == []

        time.sleep(1.05)
        SYNCER._DEST_VERIFIED_MEMO.clear()
        cnt_c1, errs_c1 = SYNCER.sync_shared_references(big_repo, check=True)
        assert errs_c1 == [] and cnt_c1 == 4420
        assert len(SYNCER._DEST_VERIFIED_MEMO) >= 4420

        # Warm pass on Darwin bulk + 4 shards: 0 os.read / 0 os.readv on destination copies!
        readv_calls: list[int] = []
        real_readv = getattr(os, "readv", None)
        if real_readv is not None:
            mp_big.setattr(
                os,
                "readv",
                lambda fd, bufs: (readv_calls.append(fd), real_readv(fd, bufs))[1],
            )
        warm_darwin_ms = _best_of_ms(
            lambda: SYNCER.sync_shared_references(big_repo, check=True), repeats=3
        )
        assert warm_darwin_ms < 2500.0
        assert readv_calls == []

        # Forced non-bulk Linux dir_fd fallback also hits 100% memo with 0 destination reads!
        with pytest.MonkeyPatch.context() as mp_linux:
            mp_linux.setattr(SYNCER, "_SYNC_BULK_DISABLED", [True])
            cnt_lnx, errs_lnx = SYNCER.sync_shared_references(big_repo, check=True)
            assert errs_lnx == [] and cnt_lnx == 4420
            assert readv_calls == []

        # Negative Control: same-size drift on 1 destination file + backdated utime advances ctime_ns -> detected!
        drift_target = big_repo / "skills" / "skill-123" / "references" / all_shared[0]
        orig_b = drift_target.read_bytes()
        drifted_b = b"!" + orig_b[1:]
        past_ns = time.time_ns() - 20_000_000_000 + 54321
        drift_target.write_bytes(drifted_b)
        os.utime(drift_target, ns=(past_ns, past_ns))
        _, errs_drift = SYNCER.sync_shared_references(big_repo, check=True)
        assert errs_drift == [
            f"skills/skill-123/references/{all_shared[0]}: drifted from shared/{all_shared[0]}; "
            "run `python3 -B scripts/sync-shared-references.py`"
        ]

    # 3. Wave-7 POSIX short-read & post-stat concurrent-growth loop on os.readv + TLS bytearray!
    if hasattr(os, "readv"):
        real_rv = os.readv
        rv_probe = tmp_path / "readv_probe.md"
        expected_rv = b"0123456789ABCDEF_EXACT_LEN"
        rv_probe.write_bytes(expected_rv)

        # 3a. 5-byte short reads via os.readv still verify exact match with zero heap bytes allocation.
        def _chunked_5_readv(fd: int, bufs) -> int:
            mv0 = memoryview(bufs[0])[:5]
            return real_rv(fd, (mv0,))

        with pytest.MonkeyPatch.context() as mp_rv1:
            mp_rv1.setattr(os, "readv", _chunked_5_readv)
            assert (
                SYNCER._classify_dest_file(str(rv_probe), expected_rv, now_ns=0)
                == SYNCER._STATE_MATCH
            )

        # 3b. Post-lstat growth where 1st readv returns exactly len(expected_rv) matching bytes and
        #     2nd readv returns grown tail byte MUST loop and reject as _STATE_DRIFTED!
        grown_rv_file = tmp_path / "readv_grown.md"
        grown_rv_file.write_bytes(expected_rv + b"_TAIL")
        orig_lstat = os.lstat

        class _FakeSt:
            def __init__(self, st, fake_sz: int) -> None:
                self.st_mode = st.st_mode
                self.st_size = fake_sz
                self.st_dev = st.st_dev
                self.st_ino = st.st_ino
                self.st_mtime_ns = st.st_mtime_ns
                self.st_ctime_ns = st.st_ctime_ns

        rv_call_no = 0

        def _short_at_exact_len_readv(fd: int, bufs) -> int:
            nonlocal rv_call_no
            rv_call_no += 1
            if rv_call_no == 1:
                mv0 = memoryview(bufs[0])[: len(expected_rv)]
                return real_rv(fd, (mv0,))
            return real_rv(fd, bufs)

        with pytest.MonkeyPatch.context() as mp_rv2:
            mp_rv2.setattr(
                os,
                "lstat",
                lambda p: _FakeSt(orig_lstat(p), len(expected_rv))
                if os.fspath(p) == str(grown_rv_file)
                else orig_lstat(p),
            )
            mp_rv2.setattr(SYNCER, "_ORIG_OS_LSTAT", os.lstat)
            mp_rv2.setattr(os, "readv", _short_at_exact_len_readv)
            assert (
                SYNCER._classify_dest_file(str(grown_rv_file), expected_rv, now_ns=0)
                == SYNCER._STATE_DRIFTED
            )
            assert rv_call_no >= 2


def test_warm_marketplace_ctime_healing_2gen_pair_memo_and_parallel_w6_f5_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    BUILDER._WARM_PAIR_MEMO.clear()

    # Build >= 64 skills (70 skills * 5 files = 350 files) to exercise 4-worker parallel warm diffing
    # on BOTH Darwin getattrlistbulk and forced os.scandir fallback!
    for mode_idx, disable_bulk in enumerate((False, True)):
        case_dir = tmp_path / f"heal_case_{mode_idx}"
        preview = case_dir / "preview"
        for rel in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
            p = preview / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8")

        donor_skills = case_dir / "skills"
        plugin = case_dir / "plugins" / "neatlogs"
        (plugin / "skills").mkdir(parents=True)
        (plugin / "plugin.json").write_text('{"name":"neatlogs"}\n', encoding="utf-8")

        past_subsec_ns = time.time_ns() - 30_000_000_000 + 246_813_579
        if (past_subsec_ns % 1_000_000_000) == 0:
            past_subsec_ns += 246_813_579

        for idx in range(70):
            sdir = donor_skills / f"skill-{idx:03d}"
            (sdir / "references").mkdir(parents=True)
            (sdir / "SKILL.md").write_text(f"# Skill {idx:03d}\n", encoding="utf-8")
            for r_i in range(4):
                (sdir / "references" / f"ref-{r_i}.md").write_text(
                    f"Reference {idx:03d}-{r_i} body.\n", encoding="utf-8"
                )
            os.symlink(sdir, plugin / "skills" / f"skill-{idx:03d}")

        # Pre-existing v2 skill directory with identical sizes, modes, and old subsecond mtimes for W6-F5 check!
        v2_dir = donor_skills / "skill-000-v2"
        (v2_dir / "references").mkdir(parents=True)
        v1_md_b = (donor_skills / "skill-000" / "SKILL.md").read_bytes()
        v2_md_b = b"V" + v1_md_b[1:]
        (v2_dir / "SKILL.md").write_bytes(v2_md_b)
        for r_i in range(4):
            orig_rb = (donor_skills / "skill-000" / "references" / f"ref-{r_i}.md").read_bytes()
            (v2_dir / "references" / f"ref-{r_i}.md").write_bytes(b"W" + orig_rb[1:])

        for root_p in (preview, plugin, donor_skills):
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

            out_dir = case_dir / "out"
            BUILDER.build(out_dir)
            snap_before, inodes_before = _snapshot_tree_with_inodes(out_dir)

            # Simulate git checkout / symlink refresh advancing symlink ctime_ns > dst_ctime_ns!
            time.sleep(0.02)
            for idx in range(70):
                lnk = plugin / "skills" / f"skill-{idx:03d}"
                swap_lnk = plugin / "skills" / f".refresh-{idx:03d}"
                os.symlink(donor_skills / f"skill-{idx:03d}", swap_lnk)
                os.replace(swap_lnk, lnk)
            time.sleep(1.05)

            # Pass 1 after symlink refresh: verifies bytes match and heals dst_ctime_ns > eff_src_ctime_ns
            # with 0 inode churn and 0 mtime churn!
            BUILDER.build(out_dir)
            snap_healed, inodes_healed = _snapshot_tree_with_inodes(out_dir)
            assert snap_healed == snap_before
            assert inodes_healed == inodes_before

            # Pass 2+ steady warm rebuild: 0 skill/marketplace file opens, 0 reads, 0 utime!
            opened_paths: list[str] = []
            utime_ops: list[object] = []
            real_open = os.open
            real_utime = os.utime
            with pytest.MonkeyPatch.context() as mp_spy:
                mp_spy.setattr(
                    os,
                    "open",
                    lambda p, *a, **kw: (
                        opened_paths.append(os.fspath(p)),
                        real_open(p, *a, **kw),
                    )[1],
                )
                mp_spy.setattr(BUILDER, "_ORIG_OS_OPEN", os.open)
                mp_spy.setattr(
                    os,
                    "utime",
                    lambda p, *a, **kw: (utime_ops.append(p), real_utime(p, *a, **kw))[1],
                )
                mp_spy.setattr(BUILDER, "_ORIG_OS_UTIME", os.utime)

                steady_ms = _best_of_ms(lambda: BUILDER.build(out_dir), repeats=3)
                assert steady_ms < 2500.0
                # Only .neatlogs-preview marker (QR2-F4) or directories (getattrlistbulk) opened;
                # ZERO skill/plugin/marketplace regular files opened and ZERO utimes!
                non_dir_non_marker = [
                    p
                    for p in opened_paths
                    if os.path.basename(p) != ".neatlogs-preview"
                    and not os.path.isdir(p)
                ]
                assert non_dir_non_marker == []
                assert utime_ops == []

            # Immediately after healing, verify 100% W6-F5 safety:
            # (a) directory symlink retarget to older pre-existing v2_dir
            swap_v2 = plugin / "skills" / ".swap-v2"
            os.symlink(v2_dir, swap_v2)
            os.replace(swap_v2, plugin / "skills" / "skill-000")
            # (b) cp -p equal-size overwrite preserving old subsecond mtime_ns
            cp_p_src = donor_skills / "skill-001" / "SKILL.md"
            cp_p_orig = cp_p_src.read_bytes()
            cp_p_edit = b"Z" + cp_p_orig[1:]
            cp_p_src.write_bytes(cp_p_edit)
            os.utime(cp_p_src, ns=(past_subsec_ns, past_subsec_ns))
            # (c) future-dated src_mtime_ns > now_ns equal-size edit
            pj_src = plugin / "plugin.json"
            pj_dst = out_dir / "neatlogs" / "plugin.json"
            pj_edit = pj_src.read_bytes()[:-2] + b" \n"
            fut_ns = time.time_ns() + 60_000_000_000 + 333_222
            pj_src.write_bytes(pj_edit)
            os.utime(pj_src, ns=(fut_ns, fut_ns))
            os.utime(pj_dst, ns=(fut_ns, fut_ns))

            BUILDER.build(out_dir)
            assert (out_dir / "neatlogs" / "skills" / "skill-000" / "SKILL.md").read_bytes() == v2_md_b
            assert (out_dir / "neatlogs" / "skills" / "skill-001" / "SKILL.md").read_bytes() == cp_p_edit
            assert pj_dst.read_bytes() == pj_edit

    # Fallback check: when os.utime raises EACCES/EROFS during heal, _WARM_PAIR_MEMO prevents re-reading!
    BUILDER._WARM_PAIR_MEMO.clear()
    ro_case = tmp_path / "eacces_memo_case"
    prev_ro, plug_ro, sh_ro = _make_synthetic_marketplace_sources(ro_case / "src")
    old_ns = time.time_ns() - 25_000_000_000 + 111_222
    for dp, _dn, fn in os.walk(ro_case / "src"):
        for fname in fn:
            fp = os.path.join(dp, fname)
            if not os.path.islink(fp):
                os.utime(fp, ns=(old_ns, old_ns))
    with pytest.MonkeyPatch.context() as mp_ro:
        mp_ro.setattr(BUILDER, "PREVIEW", prev_ro)
        mp_ro.setattr(BUILDER, "PLUGIN", plug_ro)
        out_ro = ro_case / "out"
        BUILDER.build(out_ro)
        time.sleep(0.02)
        lnk_ro = plug_ro / "skills" / "linked-skill"
        sw_ro = plug_ro / "skills" / ".sw-ro"
        os.symlink(sh_ro / "linked-skill", sw_ro)
        os.replace(sw_ro, lnk_ro)
        time.sleep(1.05)

        def _eacces_utime(*_a, **_kw):
            raise PermissionError(errno.EACCES, "read-only destination")

        mp_ro.setattr(BUILDER, "_ORIG_OS_UTIME", _eacces_utime)
        mp_ro.setattr(os, "utime", _eacces_utime)
        BUILDER.build(out_ro)
        assert len(BUILDER._WARM_PAIR_MEMO) >= 3

        # Next warm build hits _WARM_PAIR_MEMO with 0 _bytes_match_on_disk calls!
        bm_calls: list[str] = []
        mp_ro.setattr(
            BUILDER,
            "_bytes_match_on_disk_with_atime",
            lambda s, *_a: (bm_calls.append(s), (True, None))[1],
        )
        BUILDER.build(out_ro)
        assert bm_calls == []


def test_sync_preexisting_refs_hierarchical_batch_slots_rename_swap_umask077_and_large_qrf5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "batch_slot_repo"
    extra_shared = tuple(f"shared-frag-{idx:02d}.md" for idx in range(7))
    all_shared = (*SYNCER.REQUIRED_SHARED_FILES, *extra_shared)
    assert len(all_shared) == 10
    (repo / "shared").mkdir(parents=True)
    for idx, fname in enumerate(all_shared):
        p = repo / "shared" / fname
        p.write_text(f"# Canonical {fname} v{idx}\nBody text.\n", encoding="utf-8")
        os.chmod(p, 0o644)

    # 40 skills (> 32 batch fanout -> exercises multi-batch b0 -> b1 + tail bt cloning!):
    # - 00..13 (14 skills): missing references/
    # - 14..25 (12 skills): empty pre-existing references/ with custom 0o750 mode
    # - 26..37 (12 skills): pre-existing references/ with 3 skill-local regular files + drifted shared copy
    # - 38..39 (2 skills): pre-existing references/ with 18 local files (>16) or local subdir (per-file premasked clone)
    skills_40 = tuple(f"skill-{idx:02d}" for idx in range(40))
    local_inodes_before: dict[tuple[str, str], tuple[int, int, int]] = {}

    for idx, sk in enumerate(skills_40):
        sdir = repo / "skills" / sk
        sdir.mkdir(parents=True)
        refs = sdir / "references"
        if 14 <= idx <= 25:
            refs.mkdir()
            os.chmod(refs, 0o750)
        elif 26 <= idx <= 37:
            refs.mkdir()
            os.chmod(refs, 0o750)
            for l_i in range(3):
                lf = refs / f"local-{l_i}.md"
                lf.write_text(f"# Local {sk}-{l_i}\n", encoding="utf-8")
                os.chmod(lf, 0o640)
                lst = os.lstat(lf)
                local_inodes_before[(sk, lf.name)] = (
                    lst.st_ino,
                    stat.S_IMODE(lst.st_mode),
                    lst.st_mtime_ns,
                )
            # Drifted prior shared copy
            (refs / all_shared[0]).write_text("old drifted content\n", encoding="utf-8")
        elif idx == 38:
            refs.mkdir()
            for l_i in range(18):
                (refs / f"many-local-{l_i:02d}.md").write_text("keep\n", encoding="utf-8")
        elif idx == 39:
            (refs / "local_subdir").mkdir(parents=True)
            (refs / "local_subdir" / "nested.md").write_text("keep nested\n", encoding="utf-8")

    orig_umask = os.umask
    old_u = orig_umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SYNCER, "CONSUMING_SKILLS", skills_40)
            mp.setattr(
                os,
                "umask",
                lambda _m: (_ for _ in ()).throw(
                    AssertionError("sync_shared_references must not call os.umask")
                ),
            )
            t0 = os.times()
            cnt, errs = SYNCER.sync_shared_references(repo, check=False)
            elapsed_cpu_ms = ((os.times().user + os.times().system) - (t0.user + t0.system)) * 1000.0
    finally:
        orig_umask(old_u)

    assert errs == [] and cnt == 400
    assert elapsed_cpu_ms < 2500.0
    assert not [p for p in (repo / "shared").iterdir() if p.name.startswith(".neatlogs-sync-tpl-")]

    for idx, sk in enumerate(skills_40):
        refs = repo / "skills" / sk / "references"
        if 14 <= idx <= 37:
            assert stat.S_IMODE(os.lstat(refs).st_mode) == 0o750
        for fname in all_shared:
            df = refs / fname
            assert df.read_bytes() == (repo / "shared" / fname).read_bytes()
            # Every synced file is born masked to 0o666 & ~0o077 == 0o600 (F3)!
            assert stat.S_IMODE(os.lstat(df).st_mode) == 0o600

    for (sk, lname), (ino_b, mode_b, mtime_b) in local_inodes_before.items():
        lf = repo / "skills" / sk / "references" / lname
        lst_a = os.lstat(lf)
        assert lst_a.st_ino == ino_b
        assert stat.S_IMODE(lst_a.st_mode) == mode_b
        assert lst_a.st_mtime_ns == mtime_b

    assert len(list((repo / "skills" / "skill-38" / "references").glob("many-local-*.md"))) == 18
    assert (repo / "skills" / "skill-39" / "references" / "local_subdir" / "nested.md").is_file()

    # Large-scale (>= 16 skills os.scandir fast path) QR-F5 symlinked/missing consuming skill rejection!
    ext_dir = tmp_path / "ext_skill_target"
    (ext_dir / "references").mkdir(parents=True)
    for fname in all_shared:
        (ext_dir / "references" / fname).write_bytes((repo / "shared" / fname).read_bytes())
    SYNCER._rmtree(str(repo / "skills" / "skill-39"))
    os.symlink(ext_dir, repo / "skills" / "skill-39")

    with pytest.MonkeyPatch.context() as mp_qr:
        mp_qr.setattr(SYNCER, "CONSUMING_SKILLS", skills_40)
        c_chk, e_chk = SYNCER.sync_shared_references(repo, check=True)
        assert c_chk == 39 * 10
        assert e_chk == ["skills/skill-39: consuming skill directory must not be a symlink"]
        c_wr, e_wr = SYNCER.sync_shared_references(repo, check=False)
        assert c_wr == 0
        assert e_wr == ["skills/skill-39: consuming skill directory must not be a symlink"]


def test_cross_device_exdev_intra_stage_cow_umask077_bulk_donor_and_deep_dirfd_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Cross-Device EXDEV cold build (`src -> stage_dir` fails EXDEV, intra-`stage_dir` succeeds):
    #    Shared pure-file directories and shared symlinked files cross the mount boundary ONCE!
    xdev_root = tmp_path / "xdev_case"
    preview = xdev_root / "preview"
    for rel in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        p = preview / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8")

    shared_refs = xdev_root / "shared_refs"
    shared_refs.mkdir(parents=True)
    ref_body = "Shared cross-mount reference payload line.\n" * 80
    for j in range(12):
        (shared_refs / f"shared-{j:02d}.md").write_text(
            f"# Shared {j:02d}\n{ref_body}", encoding="utf-8"
        )
    shared_single = xdev_root / "shared-single.md"
    shared_single.write_text("# Single shared file\n" + ref_body, encoding="utf-8")

    donor_skills = xdev_root / "donor_skills"
    plugin = xdev_root / "plugins" / "neatlogs"
    (plugin / "skills").mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name":"neatlogs"}\n', encoding="utf-8")
    for i in range(36):
        sd = donor_skills / f"skill-{i:02d}"
        sd.mkdir(parents=True)
        (sd / "SKILL.md").write_text(f"# Skill {i:02d}\n", encoding="utf-8")
        os.symlink(shared_refs, sd / "references")
        os.symlink(shared_single, sd / "common.md")
        os.symlink(sd, plugin / "skills" / f"skill-{i:02d}")

    monkeypatch.setattr(BUILDER, "PREVIEW", preview)
    monkeypatch.setattr(BUILDER, "PLUGIN", plugin)

    ref_out = xdev_root / "ref_same_mount"
    BUILDER.build(ref_out)
    expected_snap = _snapshot_tree(ref_out)
    total_shared_bytes_once = sum(
        (shared_refs / f"shared-{j:02d}.md").stat().st_size for j in range(12)
    ) + shared_single.stat().st_size

    # 1a. Cross-mount clonefile EXDEV + intra-stage_dir CoW clonefile (Darwin) or intra-stage_dir copy_file_range (Linux):
    mnt_b = xdev_root / "mount_b"
    mnt_b.mkdir()
    mnt_b_prefix = os.fspath(mnt_b) + os.sep
    real_clone_sys = BUILDER._clonefile_syscall
    real_write = os.write
    real_read = os.read

    if BUILDER._DARWIN_CLONEFILE is not None:
        intra_clones: list[tuple[str, str]] = []
        written_bytes_darwin = 0

        def _xdev_clonefile(src_p: str, dst_p: str, flags: int = BUILDER.CLONE_NOFOLLOW) -> None:
            if not (
                os.path.abspath(src_p).startswith(mnt_b_prefix)
                and os.path.abspath(dst_p).startswith(mnt_b_prefix)
            ):
                raise OSError(errno.EXDEV, "Cross-device link", src_p, None, dst_p)
            intra_clones.append((src_p, dst_p))
            real_clone_sys(src_p, dst_p, flags)

        def _counting_write_d(fd: int, data: bytes) -> int:
            nonlocal written_bytes_darwin
            n = real_write(fd, data)
            written_bytes_darwin += max(n, 0)
            return n

        with pytest.MonkeyPatch.context() as mp_xd:
            mp_xd.setattr(BUILDER, "_clonefile_syscall", _xdev_clonefile)
            mp_xd.setattr(os, "write", _counting_write_d)
            # Note: monkeypatching os.write disables clonefile guard unless _ORIG_OS_WRITE matches os.write
            mp_xd.setattr(BUILDER, "_ORIG_OS_WRITE", os.write)
            out_xd = mnt_b / "darwin_xdev_out"
            BUILDER.build(out_xd)

        assert _snapshot_tree(out_xd) == expected_snap
        # 35 intra-stage_dir directory clones + 35 intra-stage_dir single-file clones!
        assert len(intra_clones) == 70
        # Physical bytes written is ~1x shared payload, NOT 36x!
        assert written_bytes_darwin < total_shared_bytes_once * 3

    # 1b. Linux cross-mount copy_file_range EXDEV (`src -> stage_dir` fails EXDEV, `stage_dir -> stage_dir` succeeds):
    fd_path_map: dict[int, str] = {}
    real_open = os.open
    real_close = os.close
    intra_cfr_calls = 0
    stream_write_bytes_linux = 0

    def _tracking_open_l(path, flags, mode=0o777):
        fd = real_open(path, flags, mode)
        fd_path_map[fd] = os.path.abspath(os.fspath(path))
        return fd

    def _tracking_close_l(fd: int) -> None:
        fd_path_map.pop(fd, None)
        real_close(fd)

    def _xdev_cfr_linux(fd_in: int, fd_out: int, count: int) -> int:
        nonlocal intra_cfr_calls
        p_in = fd_path_map.get(fd_in, "")
        p_out = fd_path_map.get(fd_out, "")
        if not (p_in.startswith(mnt_b_prefix) and p_out.startswith(mnt_b_prefix)):
            raise OSError(errno.EXDEV, "Cross-device copy_file_range")
        intra_cfr_calls += 1
        chunk = real_read(fd_in, count)
        return real_write(fd_out, chunk) if chunk else 0

    def _counting_userland_write_l(fd: int, data: bytes) -> int:
        nonlocal stream_write_bytes_linux
        n = real_write(fd, data)
        stream_write_bytes_linux += max(n, 0)
        return n

    with pytest.MonkeyPatch.context() as mp_lnx:
        mp_lnx.setattr(BUILDER, "_DARWIN_CLONEFILE", None)
        mp_lnx.setattr(BUILDER, "_HAS_COPY_FILE_RANGE", True)
        mp_lnx.setattr(os, "open", _tracking_open_l)
        mp_lnx.setattr(BUILDER, "_ORIG_OS_OPEN", _tracking_open_l)
        mp_lnx.setattr(os, "close", _tracking_close_l)
        mp_lnx.setattr(BUILDER, "_ORIG_OS_CLOSE", _tracking_close_l)
        mp_lnx.setattr(os, "write", _counting_userland_write_l)
        mp_lnx.setattr(BUILDER, "_ORIG_OS_WRITE", _counting_userland_write_l)
        mp_lnx.setattr(os, "copy_file_range", _xdev_cfr_linux, raising=False)

        out_lnx_xdev = mnt_b / "linux_xdev_out"
        BUILDER.build(out_lnx_xdev)

    assert _snapshot_tree(out_lnx_xdev) == expected_snap
    # 35 * (12 + 1) = 455 intra-stage_dir files copied via kernel copy_file_range (2 calls each for EOF proof)
    assert intra_cfr_calls >= 455
    assert stream_write_bytes_linux < total_shared_bytes_once * 3

    # 2. Bulk donor clonefile under strict `umask 0o077` with post-clone dir os.chmod!
    u77_root = tmp_path / "umask077_donor"
    prev_77 = u77_root / "preview"
    for rel in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        p = prev_77 / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8")
    donor_77 = u77_root / "donor_skills"
    plug_77 = u77_root / "plugins" / "neatlogs"
    (plug_77 / "skills").mkdir(parents=True)
    (plug_77 / "plugin.json").write_text('{"name":"neatlogs"}\n', encoding="utf-8")
    for idx in range(10):
        sd = donor_77 / f"dskill-{idx:02d}"
        (sd / "references").mkdir(parents=True)
        (sd / "evals").mkdir(parents=True)
        (sd / "evals" / "drop.md").write_text("drop\n", encoding="utf-8")
        (sd / "SKILL.md").write_text(f"# DSkill {idx}\n", encoding="utf-8")
        sh_f = sd / "references" / "tool.sh"
        sh_f.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        os.chmod(sh_f, 0o755 if idx % 2 == 0 else 0o640)
        os.chmod(sd, 0o755)
        os.chmod(sd / "references", 0o755)
        os.symlink(sd, plug_77 / "skills" / f"dskill-{idx:02d}")

    bulk_cloned_srcs: list[str] = []
    old_u = os.umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as mp_77:
            mp_77.setattr(BUILDER, "PREVIEW", prev_77)
            mp_77.setattr(BUILDER, "PLUGIN", plug_77)
            mp_77.setattr(
                BUILDER,
                "_clonefile_syscall",
                lambda s, d, f=BUILDER.CLONE_NOFOLLOW: (
                    bulk_cloned_srcs.append(os.path.realpath(s)),
                    real_clone_sys(s, d, f),
                )[1],
            )
            out_77_clone = u77_root / "out_77_clone"
            BUILDER.build(out_77_clone)

        with pytest.MonkeyPatch.context() as mp_77_stream:
            mp_77_stream.setattr(BUILDER, "PREVIEW", prev_77)
            mp_77_stream.setattr(BUILDER, "PLUGIN", plug_77)
            mp_77_stream.setattr(BUILDER, "_DARWIN_CLONEFILE", None)
            out_77_stream = u77_root / "out_77_stream"
            BUILDER.build(out_77_stream)
    finally:
        os.umask(old_u)

    if BUILDER._DARWIN_CLONEFILE is not None:
        assert os.path.realpath(donor_77) in bulk_cloned_srcs
    assert _snapshot_tree(out_77_clone) == _snapshot_tree(out_77_stream)
    assert (
        stat.S_IMODE(
            os.lstat(out_77_clone / "neatlogs" / "skills" / "dskill-00" / "references").st_mode
        )
        == 0o700
    )

    # 3. Iterative dir_fd-anchored _rmtree on >1,024-byte (Darwin PATH_MAX) AND 1,150-level deep
    #    (RecursionError + 256-FD EMFILE window) stale tree with 0o500 read-only interior dirs
    #    and rogue symlinks to protected external directories!
    protected_dir = tmp_path / "protected_target"
    protected_dir.mkdir()
    protected_keep = protected_dir / "must_survive.txt"
    protected_keep.write_text("untouched\n", encoding="utf-8")

    def _build_deep_long_tree(root_dir: Path, depth: int = 1150) -> None:
        root_dir.mkdir(parents=True, exist_ok=True)
        seg_name = "d" * 40  # 1,150 * 41 = 47,150 bytes >> 1,024 Darwin PATH_MAX & 4,096 Linux PATH_MAX!
        curr_fd = os.open(root_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        ro_fds_to_lock: list[int] = []
        try:
            for level in range(depth):
                os.mkdir(seg_name, 0o755, dir_fd=curr_fd)
                next_fd = os.open(
                    seg_name,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                    dir_fd=curr_fd,
                )
                if level in (10, 500, 1140):
                    f_fd = os.open(
                        "leaf.txt",
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o444,
                        dir_fd=next_fd,
                    )
                    os.write(f_fd, b"stale")
                    os.close(f_fd)
                    os.symlink(os.fspath(protected_dir), "rogue_sym", dir_fd=next_fd)
                    ro_fds_to_lock.append(os.dup(next_fd))
                os.close(curr_fd)
                curr_fd = next_fd
        finally:
            os.close(curr_fd)
            for lfd in ro_fds_to_lock:
                try:
                    os.fchmod(lfd, 0o500)
                finally:
                    os.close(lfd)

    # 3a. Direct SYNCER._rmtree on 47,150-byte / 1,150-deep read-only stale tree!
    deep_sync_stale = tmp_path / "deep_sync_stale"
    _build_deep_long_tree(deep_sync_stale, depth=1150)
    SYNCER._rmtree(str(deep_sync_stale))
    assert not deep_sync_stale.exists()
    assert protected_keep.read_text(encoding="utf-8") == "untouched\n"

    # 3b. Warm BUILDER.build(out) pruning a 47,150-byte / 1,150-deep read-only stale tree inside out/neatlogs/skills/!
    warm_deep_out = u77_root / "warm_deep_out"
    with pytest.MonkeyPatch.context() as mp_wd:
        mp_wd.setattr(BUILDER, "PREVIEW", prev_77)
        mp_wd.setattr(BUILDER, "PLUGIN", plug_77)
        BUILDER.build(warm_deep_out)
        clean_snap = _snapshot_tree(warm_deep_out)
        stale_deep_inside = warm_deep_out / "neatlogs" / "skills" / "deep_stale_tree"
        _build_deep_long_tree(stale_deep_inside, depth=1150)
        BUILDER.build(warm_deep_out)
        assert not stale_deep_inside.exists()
        assert _snapshot_tree(warm_deep_out) == clean_snap
        assert protected_keep.read_text(encoding="utf-8") == "untouched\n"


def test_qr9_f2_and_qr9_f5_sync_refs_symlink_fail_closed_and_deferred_warm_heal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import time

    # 1. QR9-F2: skills/<skill>/references symlink to an outside directory MUST fail closed in
    # BOTH --check and write modes (across >=16-skill Darwin bulk/dirfd AND <16-skill fallback)
    # without writing or overwriting any file outside the repo!
    outside_victim = tmp_path / "outside_victim"
    outside_victim.mkdir()
    victim_file = outside_victim / "cli-readability-gate.md"
    victim_file.write_text("DO_NOT_OVERWRITE\n", encoding="utf-8")

    for n_consuming in (2, 18):
        repo_sym = tmp_path / f"qr9_f2_{n_consuming}"
        (repo_sym / "shared").mkdir(parents=True)
        (repo_sym / "skills").mkdir(parents=True)
        for req_name in SYNCER.REQUIRED_SHARED_FILES:
            (repo_sym / "shared" / req_name).write_text(
                f"# Shared {req_name}\n", encoding="utf-8"
            )
        skills_names = tuple(f"skill-{i:02d}" for i in range(n_consuming))
        for s_name in skills_names:
            s_dir = repo_sym / "skills" / s_name
            if s_name == skills_names[0]:
                os.symlink(os.fspath(outside_victim), os.fspath(s_dir))
                continue
            s_dir.mkdir(parents=True)
            if s_name == skills_names[-1]:
                os.symlink(os.fspath(outside_victim), os.fspath(s_dir / "references"))
            else:
                (s_dir / "references").mkdir()
                for req_name in SYNCER.REQUIRED_SHARED_FILES:
                    (s_dir / "references" / req_name).write_text(
                        f"# Shared {req_name}\n", encoding="utf-8"
                    )
        with pytest.MonkeyPatch.context() as mp_s:
            mp_s.setattr(SYNCER, "CONSUMING_SKILLS", skills_names)
            c_chk, errs_chk = SYNCER.sync_shared_references(repo_sym, check=True)
            assert any("consuming skill directory must not be a symlink" in e for e in errs_chk)
            assert any("references directory must not be a symlink" in e for e in errs_chk)
            c_wr, errs_wr = SYNCER.sync_shared_references(repo_sym, check=False)
            assert c_wr == 0
            assert any("consuming skill directory must not be a symlink" in e for e in errs_wr)
            assert any("references directory must not be a symlink" in e for e in errs_wr)
        assert victim_file.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE\n"

    # 2. QR9-F5a: Deferred warm ctime healing must NOT heal earlier files if a later source entry
    # fails validation (e.g. broken symlink in preview plugin source), and MUST heal once clean!
    src_root = tmp_path / "qr9_f5_src"
    prev_dir = src_root / "preview"
    plug_dir = src_root / "plugins" / "neatlogs"
    (prev_dir / ".claude-plugin").mkdir(parents=True)
    (prev_dir / ".agents" / "plugins").mkdir(parents=True)
    (plug_dir / "skills" / "alpha").mkdir(parents=True)
    (plug_dir / "skills" / "zeta").mkdir(parents=True)
    (prev_dir / ".claude-plugin" / "marketplace.json").write_text("{}\n", encoding="utf-8")
    (prev_dir / ".agents" / "plugins" / "marketplace.json").write_text("{}\n", encoding="utf-8")
    alpha_src = plug_dir / "skills" / "alpha" / "SKILL.md"
    alpha_src.write_text("---\nname: alpha\ndescription: A.\n---\n", encoding="utf-8")
    zeta_src = plug_dir / "skills" / "zeta" / "SKILL.md"
    zeta_src.write_text("---\nname: zeta\ndescription: Z.\n---\n", encoding="utf-8")

    out_dir = tmp_path / "qr9_f5_out"
    with pytest.MonkeyPatch.context() as mp_b:
        mp_b.setattr(BUILDER, "PREVIEW", prev_dir)
        mp_b.setattr(BUILDER, "PLUGIN", plug_dir)
        BUILDER.build(out_dir)

        old_ts = time.time_ns() - 10_000_000_000
        if (old_ts % 1_000_000_000) == 0:
            old_ts += 123_456
        os.utime(alpha_src, ns=(old_ts, old_ts))
        alpha_dst = out_dir / "neatlogs" / "skills" / "alpha" / "SKILL.md"
        os.utime(alpha_dst, ns=(old_ts, old_ts))
        # Touch alpha_src mode in-place so src_ctime_ns > dst_ctime_ns while bytes & mtime match,
        # and advance `BUILDER.time.time_ns` by +2s so `now_ns - src_ctime_ns >= 1s` (`can_heal == True`)!
        os.chmod(alpha_src, os.lstat(alpha_src).st_mode & 0o777)
        real_time_ns = BUILDER.time.time_ns
        mp_b.setattr(BUILDER.time, "time_ns", lambda: real_time_ns() + 2_000_000_000)
        BUILDER._WARM_PAIR_MEMO.clear()

        # Plant broken symlink in later directory `zeta` so warm validation aborts!
        bad_link = plug_dir / "skills" / "zeta" / "broken.md"
        os.symlink(os.fspath(tmp_path / "does_not_exist"), os.fspath(bad_link))

        heal_calls: list[str] = []
        orig_heal = BUILDER._apply_heal_dst_ctime

        def spy_heal(dst_p, *rest):
            heal_calls.append(dst_p)
            return orig_heal(dst_p, *rest)

        mp_b.setattr(BUILDER, "_apply_heal_dst_ctime", spy_heal)
        with pytest.raises((SystemExit, FileNotFoundError)):
            BUILDER.build(out_dir)
        assert heal_calls == []

        bad_link.unlink()
        BUILDER.build(out_dir)
        assert any(p.endswith("alpha/SKILL.md") for p in heal_calls)

    # 3. QR9-F5b: Undocumented bare positional `DIR` CLI invocation is rejected (`--out` required)!
    bare_out = tmp_path / "bare_cli_out"
    proc_bare = subprocess.run(
        [
            sys.executable,
            os.fspath(ROOT / "scripts" / "build-preview-marketplace.py"),
            os.fspath(bare_out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bare.returncode != 0
    assert "--out" in proc_bare.stderr
    assert not bare_out.exists()


def test_qr10_f5_nonempty_shared_only_references_rename_swap_and_cost_aware_partial_drift(
    tmp_path: Path,
) -> None:
    has_darwin_swap = (
        SYNCER._get_darwin_clonefile() is not None
        and SYNCER._get_darwin_renamex_np() is not None
    )

    # 1. QR10-F5 Required Regression Test (both <128-pair 6-skill default AND >=128-pair 20-skill bulk):
    #    Non-empty shared-only references/ directories (`not local_names_c`) with drifted content
    #    must promote batch slots via renamex_np(_RENAME_SWAP) without hitting ENOTEMPTY on os.replace,
    #    swapping directory inodes across 100% of consuming skills on Darwin!
    for case_name, n_sk, extra_cnt in (("small6", 6, 0), ("bulk20", 20, 7)):
        repo = tmp_path / f"qr10_f5_{case_name}"
        extra_files = tuple(f"extra-{i:02d}.md" for i in range(extra_cnt))
        all_shared = (*SYNCER.REQUIRED_SHARED_FILES, *extra_files)
        skills = tuple(f"skill-{i:02d}" for i in range(n_sk))
        (repo / "shared").mkdir(parents=True)
        for idx, fname in enumerate(all_shared):
            p = repo / "shared" / fname
            p.write_text(
                f"# Canonical {fname} v{idx}\nShared guidance.\n",
                encoding="utf-8",
            )
            os.chmod(p, 0o644)

        dir_inodes_before: dict[str, int] = {}
        for sk in skills:
            refs = repo / "skills" / sk / "references"
            refs.mkdir(parents=True)
            os.chmod(refs, 0o750)
            for fname in all_shared:
                (refs / fname).write_text(
                    f"drifted prior copy in {sk}/{fname}\n", encoding="utf-8"
                )
            dir_inodes_before[sk] = os.lstat(refs).st_ino

        old_u = os.umask(0o077)
        try:
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(SYNCER, "CONSUMING_SKILLS", skills)
                cnt, errs = SYNCER.sync_shared_references(repo, check=False)
        finally:
            os.umask(old_u)

        assert errs == []
        assert cnt == n_sk * len(all_shared)
        dir_inodes_swapped = 0
        for sk in skills:
            refs = repo / "skills" / sk / "references"
            rst = os.lstat(refs)
            if rst.st_ino != dir_inodes_before[sk]:
                dir_inodes_swapped += 1
            assert stat.S_IMODE(rst.st_mode) == 0o750
            for fname in all_shared:
                df = refs / fname
                assert df.read_bytes() == (repo / "shared" / fname).read_bytes()
                assert stat.S_IMODE(os.lstat(df).st_mode) == 0o600
        if has_darwin_swap:
            assert dir_inodes_swapped == len(skills)

    # 2. Win 10D-2 Cost-Aware Partial-Drift Dispatch + Sharded Premasked Replacement:
    #    When only 1/10 shared files drifts across 20 skills (with 2 local files each),
    #    cost-aware guard skips full-dir RENAME_SWAP and updates ONLY the 1 drifted file per skill!
    bulk_repo = tmp_path / "qr10_f5_bulk20"
    bulk_skills = tuple(f"skill-{i:02d}" for i in range(20))
    bulk_shared = (
        *SYNCER.REQUIRED_SHARED_FILES,
        *(f"extra-{i:02d}.md" for i in range(7)),
    )
    local_inos: dict[tuple[str, str], int] = {}
    untouched_shared_inos: dict[tuple[str, str], int] = {}
    dir_inos_mid: dict[str, int] = {}

    for sk in bulk_skills:
        refs = bulk_repo / "skills" / sk / "references"
        dir_inos_mid[sk] = os.lstat(refs).st_ino
        for li in range(2):
            lf = refs / f"local-only-{li}.md"
            lf.write_text(f"# Local {sk} {li}\n", encoding="utf-8")
            local_inos[(sk, lf.name)] = os.lstat(lf).st_ino
        for fname in bulk_shared[1:]:
            untouched_shared_inos[(sk, fname)] = os.lstat(refs / fname).st_ino

    drifted_name = bulk_shared[0]
    (bulk_repo / "shared" / drifted_name).write_text(
        "# Updated single canonical shared fragment\nNew body.\n",
        encoding="utf-8",
    )

    old_u = os.umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as mp_p:
            mp_p.setattr(SYNCER, "CONSUMING_SKILLS", bulk_skills)
            cnt_p, errs_p = SYNCER.sync_shared_references(
                bulk_repo, check=False
            )
            partial_ms = _best_of_ms(
                lambda: SYNCER.sync_shared_references(bulk_repo, check=False),
                repeats=3,
            )
    finally:
        os.umask(old_u)

    assert errs_p == [] and cnt_p == 200
    assert partial_ms < 3500.0
    for sk in bulk_skills:
        refs = bulk_repo / "skills" / sk / "references"
        assert os.lstat(refs).st_ino == dir_inos_mid[sk]
        df0 = refs / drifted_name
        assert df0.read_bytes() == (
            bulk_repo / "shared" / drifted_name
        ).read_bytes()
        assert stat.S_IMODE(os.lstat(df0).st_mode) == 0o600
        for fname in bulk_shared[1:]:
            assert (
                os.lstat(refs / fname).st_ino
                == untouched_shared_inos[(sk, fname)]
            )
        for li in range(2):
            lname = f"local-only-{li}.md"
            assert os.lstat(refs / lname).st_ino == local_inos[(sk, lname)]


def test_win10d1_apfs_cloneid_cold_extent_verification_and_qr9_f2_nondir_vs_symlink(
    tmp_path: Path,
) -> None:
    import time

    repo = tmp_path / "w10d1_repo"
    extra_7 = tuple(f"frag-{i:02d}.md" for i in range(7))
    all_10 = (*SYNCER.REQUIRED_SHARED_FILES, *extra_7)
    skills_50 = tuple(f"skill-{i:03d}" for i in range(50))
    (repo / "shared").mkdir(parents=True)
    for idx, fname in enumerate(all_10):
        (repo / "shared" / fname).write_text(
            f"# Fragment {fname} v{idx}\n" + ("Guidance line.\n" * 20),
            encoding="utf-8",
        )
    for sk in skills_50:
        (repo / "skills" / sk).mkdir(parents=True)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(SYNCER, "CONSUMING_SKILLS", skills_50)
        c_init, e_init = SYNCER.sync_shared_references(repo, check=False)
        assert e_init == [] and c_init == 500
        time.sleep(1.05)

        SYNCER._DEST_VERIFIED_MEMO.clear()
        readv_fds: list[int] = []
        real_readv = getattr(os, "readv", None)
        if real_readv is not None:
            def _spy_readv(fd: int, bufs):
                readv_fds.append(fd)
                return real_readv(fd, bufs)

            mp.setattr(os, "readv", _spy_readv)
            mp.setattr(SYNCER, "_ORIG_OS_READV", _spy_readv)

        c_cold, e_cold = SYNCER.sync_shared_references(repo, check=True)
        assert e_cold == [] and c_cold == 500
        assert len(SYNCER._DEST_VERIFIED_MEMO) >= 500
        if (
            sys.platform == "darwin"
            and SYNCER._get_darwin_clonefile() is not None
            and SYNCER._get_darwin_getattrlistbulk() is not None
            and real_readv is not None
        ):
            # Skill 0 reads its 10 files once to seed verified_clones; skills 1..49 perform ZERO readv calls!
            assert len(readv_fds) == len(all_10)

        # Negative Control: In-place pwrite (breaking APFS CoW without unlinking or changing size/inode!)
        # + backdated utime MUST change ATTR_CMNEXT_CLONEID and be detected on cold --check!
        victim_dest = (
            repo / "skills" / "skill-037" / "references" / all_10[0]
        )
        st_before = os.lstat(victim_dest)
        orig_bytes = victim_dest.read_bytes()
        fd_mut = os.open(victim_dest, os.O_WRONLY)
        try:
            os.write(fd_mut, b"!" if orig_bytes[:1] != b"!" else b"?")
        finally:
            os.close(fd_mut)
        os.utime(
            victim_dest, ns=(st_before.st_atime_ns, st_before.st_mtime_ns)
        )
        assert os.lstat(victim_dest).st_ino == st_before.st_ino
        assert os.lstat(victim_dest).st_size == st_before.st_size

        SYNCER._DEST_VERIFIED_MEMO.clear()
        _, e_mut = SYNCER.sync_shared_references(repo, check=True)
        assert e_mut == [
            f"skills/skill-037/references/{all_10[0]}: drifted from shared/{all_10[0]}; "
            "run `python3 -B scripts/sync-shared-references.py`"
        ]

        # QR9-F2: Distinguish symlink vs regular file at skills/<skill>/references in >=128-pair bulk mode,
        # and abort write mode BEFORE mutating skill-037 or touching outside directory!
        outside_dir = tmp_path / "outside_protected"
        outside_dir.mkdir()
        outside_sentinel = outside_dir / all_10[0]
        outside_sentinel.write_text("PROTECTED\n", encoding="utf-8")

        SYNCER._rmtree(str(repo / "skills" / "skill-048" / "references"))
        os.symlink(outside_dir, repo / "skills" / "skill-048" / "references")
        SYNCER._rmtree(str(repo / "skills" / "skill-049" / "references"))
        (repo / "skills" / "skill-049" / "references").write_text(
            "not a directory\n", encoding="utf-8"
        )

        mutated_37_bytes = victim_dest.read_bytes()
        _, e_qr_chk = SYNCER.sync_shared_references(repo, check=True)
        assert any(
            "skills/skill-048/references: references directory must not be a symlink"
            == err
            for err in e_qr_chk
        )
        assert any(
            "skills/skill-049/references: references path must be a directory"
            == err
            for err in e_qr_chk
        )

        c_qr_wr, e_qr_wr = SYNCER.sync_shared_references(repo, check=False)
        assert c_qr_wr == 0
        assert any(
            "skills/skill-048/references: references directory must not be a symlink"
            == err
            for err in e_qr_wr
        )
        assert any(
            "skills/skill-049/references: references path must be a directory"
            == err
            for err in e_qr_wr
        )
        assert outside_sentinel.read_text(encoding="utf-8") == "PROTECTED\n"
        assert victim_dest.read_bytes() == mutated_37_bytes


def test_win10d3_and_win10d4_lazy_apfs_cloneid_warm_heal_impure_donor_and_mostly_inline_bulk_clone(
    tmp_path: Path,
) -> None:
    import time

    # 1. Win 10D-4a: Impure-tolerant donor bulk clone (10 pure + 2 impure donor skills >= 8 pure)
    w4_root = tmp_path / "w10d4"
    preview = w4_root / "preview"
    for rel in (
        ".claude-plugin/marketplace.json",
        ".agents/plugins/marketplace.json",
    ):
        p = preview / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8")

    ext_note = w4_root / "external-note.md"
    ext_note.write_text("Dereferenced external note\n", encoding="utf-8")

    donor_dir = w4_root / "donor_skills"
    plugin_donor = w4_root / "plugins_donor" / "neatlogs"
    (plugin_donor / "skills").mkdir(parents=True)
    (plugin_donor / "plugin.json").write_text(
        '{"name":"neatlogs"}\n', encoding="utf-8"
    )
    for i in range(12):
        sd = donor_dir / f"dskill-{i:02d}"
        (sd / "references").mkdir(parents=True)
        (sd / "evals").mkdir()
        (sd / "evals" / "skip.md").write_text("skip\n", encoding="utf-8")
        (sd / "SKILL.md").write_text(f"# Donor {i:02d}\n", encoding="utf-8")
        (sd / "references" / "ref.md").write_text("Ref\n", encoding="utf-8")
        if i in (3, 11):
            os.symlink(ext_note, sd / "references" / "ext.md")
        os.symlink(sd, plugin_donor / "skills" / f"dskill-{i:02d}")

    # 2. Win 10D-4b: Mostly-inline src_dir bulk clone (11 pure inline + 1 impure inline + 2 symlinked skills)
    plugin_inline = w4_root / "plugins_inline" / "neatlogs"
    (plugin_inline / "skills" / "evals").mkdir(parents=True)
    (plugin_inline / "skills" / "evals" / "drop.md").write_text(
        "drop\n", encoding="utf-8"
    )
    (plugin_inline / "plugin.json").write_text(
        '{"name":"neatlogs"}\n', encoding="utf-8"
    )
    for i in range(12):
        sd = plugin_inline / "skills" / f"iskill-{i:02d}"
        (sd / "references").mkdir(parents=True)
        (sd / "evals").mkdir()
        (sd / "evals" / "drop.md").write_text("drop\n", encoding="utf-8")
        (sd / "SKILL.md").write_text(f"# Inline {i:02d}\n", encoding="utf-8")
        (sd / "references" / "guide.md").write_text(
            "Guide\n", encoding="utf-8"
        )
        if i == 9:
            os.symlink(ext_note, sd / "references" / "linked.md")
    os.symlink(donor_dir / "dskill-00", plugin_inline / "skills" / "sym-a")
    os.symlink(donor_dir / "dskill-03", plugin_inline / "skills" / "sym-b")

    real_clone_sys = BUILDER._clonefile_syscall
    old_u = os.umask(0o077)
    try:
        for label, plug_dir, expected_bulk_src in (
            ("donor", plugin_donor, donor_dir),
            ("inline", plugin_inline, plugin_inline / "skills"),
        ):
            cloned_srcs: list[str] = []
            out_clone = w4_root / f"out_{label}_clone"
            out_stream = w4_root / f"out_{label}_stream"
            with pytest.MonkeyPatch.context() as mp_c:
                mp_c.setattr(BUILDER, "PREVIEW", preview)
                mp_c.setattr(BUILDER, "PLUGIN", plug_dir)
                mp_c.setattr(
                    BUILDER,
                    "_clonefile_syscall",
                    lambda s, d, f=BUILDER.CLONE_NOFOLLOW, cs=cloned_srcs: (
                        cs.append(os.path.realpath(s)),
                        real_clone_sys(s, d, f),
                    )[1],
                )
                BUILDER.build(out_clone)
            with pytest.MonkeyPatch.context() as mp_s:
                mp_s.setattr(BUILDER, "PREVIEW", preview)
                mp_s.setattr(BUILDER, "PLUGIN", plug_dir)
                mp_s.setattr(BUILDER, "_DARWIN_CLONEFILE", None)
                BUILDER.build(out_stream)

            assert _snapshot_tree(out_clone) == _snapshot_tree(out_stream)
            if BUILDER._DARWIN_CLONEFILE is not None:
                assert os.path.realpath(expected_bulk_src) in cloned_srcs
    finally:
        os.umask(old_u)

    # 3. Win 10D-3: Lazy APFS ATTR_CMNEXT_CLONEID warm proof (0 disk byte reads),
    #    sharded post-validation utime healing (>=64 ops), QR9-F5a abort safety, and pwrite negative control!
    w3_root = tmp_path / "w10d3"
    prev3 = w3_root / "preview"
    for rel in (
        ".claude-plugin/marketplace.json",
        ".agents/plugins/marketplace.json",
    ):
        p = prev3 / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"plugins":[{"source":"./neatlogs"}]}\n', encoding="utf-8")
    donor3 = w3_root / "donor3"
    plug3 = w3_root / "plugins" / "neatlogs"
    (plug3 / "skills").mkdir(parents=True)
    (plug3 / "plugin.json").write_text('{"name":"neatlogs"}\n', encoding="utf-8")

    old_ns = time.time_ns() - 30_000_000_000 + 246_810
    if (old_ns % 1_000_000_000) == 0:
        old_ns += 246_810
    for i in range(68):
        sd = donor3 / f"skill-{i:03d}"
        (sd / "references").mkdir(parents=True)
        (sd / "empty_sub").mkdir()
        (sd / "SKILL.md").write_text(f"# Skill {i:03d}\nBody.\n", encoding="utf-8")
        for j in range(3):
            (sd / "references" / f"r-{j}.md").write_text(
                f"Ref {i:03d}-{j}\n", encoding="utf-8"
            )
        os.symlink(sd, plug3 / "skills" / f"skill-{i:03d}")
    for rp in (prev3, plug3, donor3):
        for dp, _dn, fns in os.walk(rp):
            for fn in fns:
                fp = os.path.join(dp, fn)
                if not os.path.islink(fp):
                    os.utime(fp, ns=(old_ns, old_ns))

    out3 = w3_root / "out3"
    with pytest.MonkeyPatch.context() as mp3:
        mp3.setattr(BUILDER, "PREVIEW", prev3)
        mp3.setattr(BUILDER, "PLUGIN", plug3)
        BUILDER.build(out3)

        # Refresh all 68 skill symlinks (68 * 4 = 272 >= 64 heal ops) and advance builder clock +2s.
        for i in range(68):
            lnk = plug3 / "skills" / f"skill-{i:03d}"
            sw = plug3 / "skills" / f".sw-{i:03d}"
            os.symlink(donor3 / f"skill-{i:03d}", sw)
            os.replace(sw, lnk)
        real_tns = BUILDER.time.time_ns
        mp3.setattr(BUILDER.time, "time_ns", lambda: real_tns() + 2_000_000_000)
        BUILDER._WARM_PAIR_MEMO.clear()

        # QR9-F5a check across >= 64 parallel sharded skills: broken symlink in last skill aborts BEFORE ANY utime!
        bad_sym = donor3 / "skill-067" / "broken.md"
        os.symlink(w3_root / "missing-target", bad_sym)
        utime_calls: list[object] = []
        real_utime = os.utime
        with pytest.MonkeyPatch.context() as mp_ut:
            def _spy_ut(p, *a, **kw):
                utime_calls.append(p)
                return real_utime(p, *a, **kw)

            mp_ut.setattr(os, "utime", _spy_ut)
            mp_ut.setattr(BUILDER, "_ORIG_OS_UTIME", _spy_ut)
            with pytest.raises((SystemExit, FileNotFoundError)):
                BUILDER.build(out3)
        assert utime_calls == []
        bad_sym.unlink()

        # Clean warm heal pass: on Darwin APFS, lazy ATTR_CMNEXT_CLONEID proves all 272 cloned files
        # with ZERO _bytes_match_on_disk_with_atime calls, then heals all 272 ctimes in sharded batch!
        disk_cmp_calls: list[str] = []
        orig_cmp = BUILDER._bytes_match_on_disk_with_atime
        with pytest.MonkeyPatch.context() as mp_cmp:
            mp_cmp.setattr(
                BUILDER,
                "_bytes_match_on_disk_with_atime",
                lambda s, *a: (disk_cmp_calls.append(s), orig_cmp(s, *a))[1],
            )
            BUILDER.build(out3)
        if (
            sys.platform == "darwin"
            and BUILDER._DARWIN_CLONEFILE is not None
            and BUILDER._DARWIN_GETATTRLISTBULK is not None
        ):
            assert disk_cmp_calls == []

        # Negative Control: In-place pwrite breaking APFS CoW on donor3/skill-012/SKILL.md + restored mtime
        # MUST change clone_id, fall through to byte comparison, and update out3!
        s12_src = donor3 / "skill-012" / "SKILL.md"
        s12_dst = out3 / "neatlogs" / "skills" / "skill-012" / "SKILL.md"
        s12_orig = s12_src.read_bytes()
        fd12 = os.open(s12_src, os.O_WRONLY)
        try:
            os.write(fd12, b"M")
        finally:
            os.close(fd12)
        os.utime(s12_src, ns=(old_ns, old_ns))
        BUILDER.build(out3)
        assert s12_dst.read_bytes() == b"M" + s12_orig[1:]


def test_win10d5_linux_dirfd_single_stat_cold_check_1thread_warm_check_and_staged_nonclone_write(
    tmp_path: Path,
) -> None:
    import time

    repo = tmp_path / "w10d5_linux"
    extra_7 = tuple(f"lnx-frag-{i:02d}.md" for i in range(7))
    all_10 = (*SYNCER.REQUIRED_SHARED_FILES, *extra_7)
    skills_40 = tuple(f"lskill-{i:02d}" for i in range(40))
    (repo / "shared").mkdir(parents=True)
    for idx, fname in enumerate(all_10):
        (repo / "shared" / fname).write_text(
            f"# Linux Shared {fname} v{idx}\nBody.\n", encoding="utf-8"
        )
    for sk in skills_40:
        (repo / "skills" / sk).mkdir(parents=True)

    old_u = os.umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(SYNCER, "CONSUMING_SKILLS", skills_40)
            mp.setattr(SYNCER, "_SYNC_BULK_DISABLED", [True])
            mp.setattr(SYNCER, "_DARWIN_CLONEFILE", None)

            replace_calls: list[tuple[str, str]] = []
            real_replace = os.replace

            def _spy_replace(s, d, *a, **kw):
                replace_calls.append((os.fspath(s), os.fspath(d)))
                return real_replace(s, d, *a, **kw)

            mp.setattr(os, "replace", _spy_replace)
            mp.setattr(SYNCER, "_ORIG_OS_REPLACE", _spy_replace)

            cnt_w, errs_w = SYNCER.sync_shared_references(repo, check=False)
            assert errs_w == [] and cnt_w == 400
            # 40 per-skill staged directory replaces + 1 manifest.json replace = 41 (NOT 401 per-file replaces!)
            assert len(replace_calls) == 41
            for sk in skills_40:
                assert not [
                    p
                    for p in (repo / "skills" / sk).iterdir()
                    if p.name.startswith(".neatlogs-sync-tmp-")
                ]
                for fname in all_10:
                    df = repo / "skills" / sk / "references" / fname
                    assert (
                        df.read_bytes()
                        == (repo / "shared" / fname).read_bytes()
                    )
                    assert stat.S_IMODE(os.lstat(df).st_mode) == 0o600

            time.sleep(1.05)
            SYNCER._DEST_VERIFIED_MEMO.clear()

            # Cold dir_fd --check (empty memo): opens directly via O_RDONLY|O_NOFOLLOW + single fstat(fd)
            # with ZERO os.stat(..., dir_fd=...) fstatat calls!
            dirfd_stat_calls: list[object] = []
            real_stat = os.stat

            def _spy_stat(p, *a, **kw):
                if kw.get("dir_fd") is not None:
                    dirfd_stat_calls.append(p)
                return real_stat(p, *a, **kw)

            mp.setattr(os, "stat", _spy_stat)
            mp.setattr(SYNCER, "_ORIG_OS_STAT", _spy_stat)

            cnt_c, errs_c = SYNCER.sync_shared_references(repo, check=True)
            assert errs_c == [] and cnt_c == 400
            if SYNCER._HAS_DIR_FD and SYNCER._HAS_O_NOFOLLOW:
                assert dirfd_stat_calls == []
            assert len(SYNCER._DEST_VERIFIED_MEMO) >= 400

            # Warm dir_fd --check (populated memo, 1-thread GIL-free): 0 destination file reads!
            read_calls: list[int] = []
            readv_calls: list[int] = []
            real_read = os.read
            real_readv = getattr(os, "readv", None)
            mp.setattr(
                os,
                "read",
                lambda fd, n: (read_calls.append(fd), real_read(fd, n))[1],
            )
            if real_readv is not None:
                mp.setattr(
                    os,
                    "readv",
                    lambda fd, b: (readv_calls.append(fd), real_readv(fd, b))[1],
                )
                mp.setattr(SYNCER, "_ORIG_OS_READV", os.readv)
            mp.setattr(SYNCER, "_ORIG_OS_READ", os.read)

            warm_lnx_ms = _best_of_ms(
                lambda: SYNCER.sync_shared_references(repo, check=True),
                repeats=3,
            )
            assert warm_lnx_ms < 3500.0
            # 0 destination readv calls across all 3 runs; only canonical shared/*.md + manifest.json read!
            assert readv_calls == []
            assert len(read_calls) <= 3 * (len(all_10) + 1) * 3
    finally:
        os.umask(old_u)


def test_warm_destination_same_size_utime_tamper_healed_apfs_and_simulated_linux(
    tmp_path: Path,
) -> None:
    import time

    preview, plugin, _ = _make_synthetic_marketplace_sources(tmp_path / "tamper_src")
    old_ns = time.time_ns() - 10_000_000_000 + 135_791
    for dp, _dn, fn in os.walk(tmp_path / "tamper_src"):
        for fname in fn:
            fp = os.path.join(dp, fname)
            if not os.path.islink(fp):
                os.utime(fp, ns=(old_ns, old_ns))

    canonical_pj = (plugin / "plugin.json").read_bytes()
    tampered_pj = canonical_pj.replace(b'"neatlogs"', b'"tampered"')
    assert len(tampered_pj) == len(canonical_pj) and tampered_pj != canonical_pj

    modes = [
        ("apfs_native", False, False),
        ("sim_linux_bulk", True, False),
        ("sim_linux_scandir", True, True),
    ]
    for label, disable_clone, disable_bulk in modes:
        BUILDER._WARM_PAIR_MEMO.clear()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(BUILDER, "PREVIEW", preview)
            mp.setattr(BUILDER, "PLUGIN", plugin)
            if disable_clone:
                mp.setattr(BUILDER, "_DARWIN_CLONEFILE", None)
            if disable_bulk:
                mp.setattr(BUILDER, "_DARWIN_GETATTRLISTBULK", None)

            out = tmp_path / f"out_{label}"
            BUILDER.build(out)
            dst_pj = out / "neatlogs" / "plugin.json"
            assert dst_pj.read_bytes() == canonical_pj

            # Overwrite out/neatlogs/plugin.json in-place with equal-length tampered bytes
            # and restore (atime_ns, mtime_ns) via os.utime.
            st_before = os.lstat(dst_pj)
            with open(dst_pj, "r+b") as fh:
                fh.write(tampered_pj)
            os.utime(dst_pj, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            assert dst_pj.read_bytes() == tampered_pj
            assert os.lstat(dst_pj).st_mtime_ns == st_before.st_mtime_ns

            # On native APFS, even forging .neatlogs-preview with tampered dst metadata cannot bypass clone_id!
            if not disable_clone and BUILDER._get_darwin_clonefile() is not None:
                (out / ".neatlogs-preview").write_bytes(
                    BUILDER._build_marker_bytes_for_out(os.fspath(out))
                )

            BUILDER.build(out)
            assert dst_pj.read_bytes() == canonical_pj, label

            # Subsequent clean warm build(out) performs zero regular file opens!
            opened_files: list[str] = []
            real_open = os.open
            with pytest.MonkeyPatch.context() as mp_spy:
                mp_spy.setattr(
                    os,
                    "open",
                    lambda p, *a, **kw: (
                        opened_files.append(os.fspath(p)),
                        real_open(p, *a, **kw),
                    )[1],
                )
                BUILDER.build(out)
            assert opened_files == [], (label, opened_files)
