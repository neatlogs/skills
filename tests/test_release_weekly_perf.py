"""Release planner tests for zero-spawn Git resolution, Merkle tree diffing, ancestry guards, and CLI fallbacks."""
from __future__ import annotations

import errno
import hashlib
import inspect
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RELEASE_DIR = ROOT / "scripts" / "release"
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))
import weekly  # noqa: E402
import versions  # noqa: E402
from versions import group_versions, set_group_version  # noqa: E402

_FAST_IMPORT_IDENT = b"Release Test <release-test@example.invalid> 1700000000 +0000"
_SEED_FIXTURE_SHAS: dict[Path, dict[str, str]] = {}


def _best_of_ms(fn, *, repeats: int = 3):
    best_ms = float("inf")
    last_result = None
    for _ in range(repeats):
        t0 = time.process_time()
        last_result = fn()
        elapsed_ms = (time.process_time() - t0) * 1000.0
        if elapsed_ms < best_ms:
            best_ms = elapsed_ms
    return last_result, best_ms


def _version_group_payloads(
    version: str = "1.2.3",
    *,
    tool_value: int = 1,
    skill_description: str = "Synthetic skill.",
    skill_heading: str = "Skill",
) -> dict[str, bytes]:
    # Include non-ASCII UTF-8 em-dash (0xe2 0x80 0x94) matching real .claude-plugin/plugin.json.
    return {
        ".claude-plugin/plugin.json": (
            json.dumps(
                {
                    "name": "neatlogs",
                    "description": "Synthetic plugin — UTF-8 em-dash regression guard.",
                    "version": version,
                    "skills": "./skills",
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8"),
        ".claude-plugin/marketplace.json": (
            json.dumps(
                {
                    "name": "neatlogs",
                    "description": "Synthetic marketplace — UTF-8 em-dash.",
                    "plugins": [
                        {"name": "neatlogs-skills", "source": ".", "version": version}
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8"),
        "contracts/launch-support-manifest.json": (
            json.dumps({"skills_version": version}, indent=2) + "\n"
        ).encode("utf-8"),
        "skills/neatlogs-example/SKILL.md": (
            f"---\nname: neatlogs-example\ndescription: {skill_description}\n---\n\n# {skill_heading}\n"
        ).encode("utf-8"),
        "README.md": b"# Synthetic README\n",
        "CHANGELOG.md": b"# Changelog\n",
        "scripts/tool.py": f"VALUE = {tool_value}\n".encode("utf-8"),
    }


def _write_version_group_files(repo: Path, version: str = "1.2.3") -> None:
    (repo / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (repo / "contracts").mkdir(parents=True, exist_ok=True)
    (repo / "skills" / "neatlogs-example").mkdir(parents=True, exist_ok=True)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    for rel_path, payload in _version_group_payloads(version=version).items():
        (repo / rel_path).write_bytes(payload)


def _fi_commit(
    ref: str,
    mark: int,
    message: str,
    files: dict[str, bytes],
    *,
    from_mark: int | None = None,
) -> bytes:
    msg_b = message.encode("utf-8")
    parts = [
        f"commit {ref}\nmark :{mark}\nauthor ".encode("utf-8")
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(msg_b)}\n".encode("utf-8")
        + msg_b
        + b"\n"
    ]
    if from_mark is not None:
        parts.append(f"from :{from_mark}\n".encode("utf-8"))
    for rel_path, payload in files.items():
        parts.append(
            f"M 100644 inline {rel_path}\ndata {len(payload)}\n".encode("utf-8")
            + payload
            + b"\n"
        )
    return b"".join(parts)


def _fi_tag(name: str, from_mark: int, message: str) -> bytes:
    msg_b = message.encode("utf-8")
    return (
        f"tag {name}\nfrom :{from_mark}\ntagger ".encode("utf-8")
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(msg_b)}\n".encode("utf-8")
        + msg_b
        + b"\n"
    )


@pytest.fixture(scope="module")
def _seed_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    seed_root = tmp_path_factory.mktemp("weekly_seed")
    empty_template = seed_root / "empty_tpl"
    empty_template.mkdir()
    repo = seed_root / "repo"
    repo.mkdir()

    # Build the entire fixture commit & annotated-tag DAG in 2 git subprocess spawns
    # (zero reliance on ROOT having git tags, so shallow PR CI checkouts work identically).
    subprocess.run(
        ["git", "init", "--quiet", f"--template={empty_template}", "-b", "main"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    stream = b"".join(
        [
            _fi_commit(
                "refs/heads/main",
                1,
                "initial release",
                _version_group_payloads("1.2.3"),
            ),
            _fi_tag("skills-v1.2.3", 1, "Skills 1.2.3"),
            _fi_tag("app-v9.9.9", 1, "Other product tag"),
            _fi_commit(
                "refs/heads/_c_1_2_10",
                2,
                "release 1.2.10",
                _version_group_payloads("1.2.10", tool_value=2),
                from_mark=1,
            ),
            _fi_tag("skills-v1.2.10", 2, "Skills 1.2.10"),
            _fi_commit(
                "refs/heads/_c_non_rel",
                3,
                "chore: internal script tweak",
                {"scripts/tool.py": b"VALUE = 42\n"},
                from_mark=1,
            ),
            _fi_commit(
                "refs/heads/_c_rel",
                4,
                "feat: update skill",
                {
                    "skills/neatlogs-example/SKILL.md": (
                        b"---\nname: neatlogs-example\n"
                        b"description: Updated synthetic skill.\n---\n\n# Updated\n"
                    )
                },
                from_mark=3,
            ),
            _fi_commit(
                "refs/heads/_c_2_0_0",
                5,
                "diverged 2.0.0",
                _version_group_payloads("2.0.0"),
                from_mark=1,
            ),
            _fi_tag("skills-v2.0.0", 5, "Skills 2.0.0"),
            _fi_commit(
                "refs/heads/_c_c_locale",
                6,
                "feat: branch sharing tag name",
                {
                    "skills/neatlogs-example/SKILL.md": (
                        "---\nname: neatlogs-example\n"
                        "description: Updated — em-dash.\n---\n\n# Updated\n"
                    ).encode("utf-8")
                },
                from_mark=1,
            ),
        ]
    )
    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=stream,
        capture_output=True,
        check=True,
        timeout=30,
    )

    refs_dir = repo / ".git" / "refs"
    shas = {
        "c_main": (refs_dir / "heads" / "main").read_text(encoding="utf-8").strip(),
        "c_1_2_10": (refs_dir / "heads" / "_c_1_2_10").read_text(encoding="utf-8").strip(),
        "c_non_rel": (refs_dir / "heads" / "_c_non_rel").read_text(encoding="utf-8").strip(),
        "c_rel": (refs_dir / "heads" / "_c_rel").read_text(encoding="utf-8").strip(),
        "c_2_0_0": (refs_dir / "heads" / "_c_2_0_0").read_text(encoding="utf-8").strip(),
        "c_c_locale": (refs_dir / "heads" / "_c_c_locale").read_text(encoding="utf-8").strip(),
        "t_1_2_3": (refs_dir / "tags" / "skills-v1.2.3").read_text(encoding="utf-8").strip(),
        "t_app_9_9_9": (refs_dir / "tags" / "app-v9.9.9").read_text(encoding="utf-8").strip(),
        "t_1_2_10": (refs_dir / "tags" / "skills-v1.2.10").read_text(encoding="utf-8").strip(),
        "t_2_0_0": (refs_dir / "tags" / "skills-v2.0.0").read_text(encoding="utf-8").strip(),
    }
    for extra_head in ("_c_1_2_10", "_c_non_rel", "_c_rel", "_c_2_0_0", "_c_c_locale"):
        (refs_dir / "heads" / extra_head).unlink()
    for extra_tag in ("app-v9.9.9", "skills-v1.2.10", "skills-v2.0.0"):
        (refs_dir / "tags" / extra_tag).unlink()

    _write_version_group_files(repo, version="1.2.3")
    _SEED_FIXTURE_SHAS[repo] = shas
    return repo


def _link_or_copy(src: str, dst: str) -> None:
    try:
        os.link(src, dst)
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EMLINK):
            raise
        shutil.copy2(src, dst)


def _ignore_git_objects(_dir: str, names: list[str]) -> tuple[str, ...]:
    return ("objects",) if "objects" in names else ()


def _clone_seed(
    seed_repo: Path,
    tmp_path: Path,
    *,
    copy_objects: bool = False,
    name: str = "repo",
) -> Path:
    dst = tmp_path / name
    shutil.copytree(
        seed_repo,
        dst,
        ignore=_ignore_git_objects,
        copy_function=shutil.copyfile,
    )
    if copy_objects:
        shutil.copytree(
            seed_repo / ".git" / "objects",
            dst / ".git" / "objects",
            copy_function=_link_or_copy,
        )
    else:
        os.symlink(seed_repo / ".git" / "objects", dst / ".git" / "objects")
    return dst


def test_git_helper_sets_utf8_encoding_and_30s_timeout_and_zero_network(
    _seed_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sig = inspect.signature(weekly.git)
    assert sig.parameters["timeout"].default == 30
    monkeypatch.setattr(weekly, "ROOT", _seed_repo)
    monkeypatch.setattr(weekly, "PLUGIN", _seed_repo / ".claude-plugin/plugin.json")

    def _forbid_network(*_args, **_kwargs):
        raise AssertionError("network socket access is forbidden in weekly.py")

    monkeypatch.setattr(socket, "socket", _forbid_network)
    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    result = weekly.plan(False)
    assert result == {"action": "skip", "version": "1.2.3", "baseline": "skills-v1.2.3"}


def test_head_equals_latest_tag_skips_in_single_git_subprocess(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path)
    monkeypatch.setattr(weekly, "ROOT", repo)

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    # 1. HEAD == latest_tag (loose annotated tag): 0 git subprocesses!
    result, elapsed_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert result == {"action": "skip", "version": "1.2.3", "baseline": "skills-v1.2.3"}
    assert git_calls == []
    assert elapsed_ms < 2000.0

    # 2. HEAD != latest_tag (non-release commit touching scripts/ only): 0 git subprocesses!
    (repo / ".git" / "refs" / "heads" / "main").write_text(
        f"{shas['c_non_rel']}\n", encoding="utf-8"
    )
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []

    # 3. HEAD != latest_tag (release-path commit touching skills/): 0 git subprocesses!
    (repo / ".git" / "refs" / "heads" / "main").write_text(
        f"{shas['c_rel']}\n", encoding="utf-8"
    )
    assert weekly.plan(False) == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []

    # 4. Diverged non-ancestor higher tag raises ValueError in 0 git subprocesses!
    (repo / ".git" / "refs" / "tags" / "skills-v2.0.0").write_text(
        f"{shas['t_2_0_0']}\n", encoding="utf-8"
    )
    with pytest.raises(
        ValueError, match=r"latest release tag skills-v2\.0\.0 is not an ancestor of HEAD"
    ):
        weekly.plan(False)
    assert git_calls == []


def test_tag_discovery_across_loose_packed_refs_worktree_and_reftable_fallback(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path)

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    # Pack skills-v1.2.3 alongside non-semver and non-skills tags that must be ignored.
    (repo / ".git" / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled sorted \n"
        f"{shas['t_app_9_9_9']} refs/tags/app-v9.9.9\n"
        f"^{shas['c_main']}\n"
        f"{shas['t_1_2_3']} refs/tags/skills-v1.2.3\n"
        f"^{shas['c_main']}\n"
        f"{shas['c_main']} refs/tags/skills-v1.2.99-rc1\n",
        encoding="utf-8",
    )
    (repo / ".git" / "refs" / "tags" / "skills-v1.2.3").unlink()
    assert not (repo / ".git" / "refs" / "tags" / "skills-v1.2.3").exists()
    assert (repo / ".git" / "packed-refs").is_file()

    monkeypatch.setattr(weekly, "ROOT", repo)
    assert weekly.latest_tag() == ("1.2.3", "skills-v1.2.3")
    assert git_calls == []

    # Simulate reftable directory presence -> cleanly falls back to `git` CLI.
    reftable_dir = repo / ".git" / "reftable"
    reftable_dir.mkdir()
    assert weekly._resolve_git_dirs(repo) is None
    assert weekly._resolve_git_common_dir(repo) is None
    assert weekly.latest_tag() == ("1.2.3", "skills-v1.2.3")
    assert len(git_calls) == 2
    reftable_dir.rmdir()
    git_calls.clear()

    # Add a newer loose annotated tag (1.2.10 > 1.2.3) so semver tuple beats lexical order.
    (repo / ".git" / "refs" / "heads" / "main").write_text(
        f"{shas['c_1_2_10']}\n", encoding="utf-8"
    )
    (repo / ".git" / "refs" / "tags" / "skills-v1.2.10").write_text(
        f"{shas['t_1_2_10']}\n", encoding="utf-8"
    )
    _write_version_group_files(repo, version="1.2.10")
    (repo / "scripts" / "tool.py").write_text("VALUE = 2\n", encoding="utf-8")

    # Verify zero-spawn discovery & planning from a linked git worktree (.git file -> gitdir + commondir).
    wt = tmp_path / "linked-worktree"
    wt.mkdir()
    wt_admin = repo / ".git" / "worktrees" / "linked-worktree"
    wt_admin.mkdir(parents=True)
    (wt_admin / "HEAD").write_text(f"{shas['c_1_2_10']}\n", encoding="utf-8")
    (wt_admin / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_admin / "gitdir").write_text(f"{wt / '.git'}\n", encoding="utf-8")
    (wt / ".git").write_text(f"gitdir: {wt_admin}\n", encoding="utf-8")
    _write_version_group_files(wt, version="1.2.10")
    assert (wt / ".git").is_file()
    assert weekly._resolve_git_dirs(wt) == (str(wt_admin), str(repo / ".git"))

    monkeypatch.setattr(weekly, "ROOT", wt)
    assert weekly.latest_tag() == ("1.2.10", "skills-v1.2.10")
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.10",
        "baseline": "skills-v1.2.10",
    }
    assert git_calls == []


def test_git_gc_packed_objects_zero_spawn_when_equal_and_cli_fallback_when_ahead(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    # Copy `.git/objects` before packing so `_seed_repo` loose objects stay untouched.
    repo = _clone_seed(_seed_repo, tmp_path, copy_objects=True, name="gc_repo")
    git_dir = repo / ".git"
    heads_dir = git_dir / "refs" / "heads"
    tags_dir = git_dir / "refs" / "tags"

    # Write sorted packed-refs directly (zero `git pack-refs` subprocess spawn) and pack all objects
    # via 1 lightweight `git pack-objects --delta-base-offset` call preserving full `git` CLI parity.
    (git_dir / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled sorted \n"
        f"{shas['c_2_0_0']} refs/heads/_keep_div\n"
        f"{shas['c_non_rel']} refs/heads/_keep_non_rel\n"
        f"{shas['c_rel']} refs/heads/_keep_rel\n"
        f"{shas['c_main']} refs/heads/main\n"
        f"{shas['t_2_0_0']} refs/tags/_keep_t_2_0_0\n"
        f"^{shas['c_2_0_0']}\n"
        f"{shas['t_1_2_3']} refs/tags/skills-v1.2.3\n"
        f"^{shas['c_main']}\n",
        encoding="utf-8",
    )
    for loose_ref in (*heads_dir.iterdir(), *tags_dir.iterdir()):
        if loose_ref.is_file():
            loose_ref.unlink()

    pack_dir = git_dir / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    loose_oids = [
        f"{bucket.name}{obj.name}"
        for bucket in (git_dir / "objects").iterdir()
        if len(bucket.name) == 2 and bucket.is_dir()
        for obj in bucket.iterdir()
        if obj.is_file()
    ]
    subprocess.run(
        ["git", "pack-objects", "--delta-base-offset", "-q", str(pack_dir / "pack")],
        cwd=repo,
        input=("\n".join(loose_oids) + "\n").encode("ascii"),
        capture_output=True,
        check=True,
        timeout=30,
    )
    for bucket in list((git_dir / "objects").iterdir()):
        if len(bucket.name) == 2 and bucket.is_dir():
            shutil.rmtree(bucket)

    assert list(pack_dir.glob("*.idx"))

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)
    monkeypatch.setattr(weekly, "ROOT", repo)

    # 1. Packed HEAD == packed tag (via packed-refs ^peeled + .idx v2 os.pread): 0 git subprocesses!
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []

    # 2. Packed lightweight tag (`fully-peeled` without `^` line) with HEAD == tag: 0 git subprocesses!
    packed_refs_path = repo / ".git" / "packed-refs"
    orig_packed_refs = packed_refs_path.read_text(encoding="utf-8")
    packed_refs_path.write_text(
        "# pack-refs with: peeled fully-peeled sorted \n"
        f"{shas['c_main']} refs/heads/main\n"
        f"{shas['c_main']} refs/tags/skills-v1.2.3\n",
        encoding="utf-8",
    )
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []
    packed_refs_path.write_text(orig_packed_refs, encoding="utf-8")

    # 3. Packed HEAD != packed tag (non-release commit): 0 git subprocesses via _FastPackStore!
    (heads_dir / "main").write_text(f"{shas['c_non_rel']}\n", encoding="utf-8")
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []

    # 4. Packed HEAD != packed tag (release-path bump commit): 0 git subprocesses via _FastPackStore!
    (heads_dir / "main").write_text(f"{shas['c_rel']}\n", encoding="utf-8")
    assert weekly.plan(False) == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []

    # 5. Packed diverged non-ancestor tag: 0 git subprocesses (peels packed OBJ_TAG + exhausts BFS to root)!
    (repo / ".git" / "refs" / "tags" / "skills-v2.0.0").write_text(
        f"{shas['t_2_0_0']}\n", encoding="utf-8"
    )
    with pytest.raises(
        ValueError, match=r"latest release tag skills-v2\.0\.0 is not an ancestor of HEAD"
    ) as exc_fast:
        weekly.plan(False)
    assert git_calls == []

    # 6a. Explicit git CLI fallback when an .idx has a missing .pack file:
    # verifies exact ValueError message parity with `git` CLI (`rev-parse` + `merge-base`).
    orphan_idx = pack_dir / "pack-0000000000000000000000000000000000000000.idx"
    fanout_zero = b"\x00" * 1024
    orphan_idx.write_bytes(b"\xfftOc\x00\x00\x00\x02" + fanout_zero + (b"\x00" * 40))
    try:
        with pytest.raises(ValueError) as exc_cli:
            weekly.plan(False)
        assert str(exc_cli.value) == str(exc_fast.value)
        assert [c[0] for c in git_calls] == ["rev-parse", "merge-base"]
    finally:
        orphan_idx.unlink()
        (repo / ".git" / "refs" / "tags" / "skills-v2.0.0").unlink()
        git_calls.clear()

    # 6b. Explicit git CLI fallback when commit ancestry exceeds _MAX_ANCESTOR_BFS_COMMITS (> 128 hops)
    # and packed root tree exceeds _MAX_PACK_OBJECT_BYTES: delegates to `merge-base` + `diff-tree`.
    with pytest.MonkeyPatch.context() as mp_fb:
        mp_fb.setattr(weekly, "_MAX_ANCESTOR_BFS_COMMITS", 1)
        mp_fb.setattr(weekly._FastPackStore, "read_tree_body", lambda *_a: None)
        assert weekly.plan(False) == {
            "action": "publish",
            "version": "1.2.4",
            "bump": True,
            "commit": True,
            "baseline": "skills-v1.2.3",
        }
        assert [c[0] for c in git_calls] == ["merge-base", "diff-tree"]


def test_shallow_alternates_and_git_object_directory_cleanly_fall_back_to_git_cli(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path, name="fallback_repo")
    # Replace `.git/objects` symlink with a lightweight local directory symlinking each subdir
    # so writing `.git/objects/info/alternates` never mutates `_seed_repo`.
    objects_link = repo / ".git" / "objects"
    objects_link.unlink()
    objects_link.mkdir()
    for entry in (_seed_repo / ".git" / "objects").iterdir():
        if entry.name != "info":
            os.symlink(entry, objects_link / entry.name)
    monkeypatch.setattr(weekly, "ROOT", repo)

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    # 1a. `.git/shallow` with shallow boundary at `c_main` and `HEAD == c_non_rel`:
    # delegates ancestry to `git merge-base --is-ancestor` while root tree diff stays identical.
    (repo / ".git" / "refs" / "heads" / "main").write_text(
        f"{shas['c_non_rel']}\n", encoding="utf-8"
    )
    shallow_file = repo / ".git" / "shallow"
    shallow_file.write_text(f"{shas['c_main']}\n", encoding="utf-8")
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }
    assert any(c[0] == "merge-base" for c in git_calls)
    git_calls.clear()

    # 1b. `.git/shallow` cutting off `HEAD` (`c_non_rel`) itself so `c_main` is no longer an ancestor
    # (even though `c_main` exists loose on disk!): matches `git merge-base --is-ancestor` ValueError!
    shallow_file.write_text(f"{shas['c_non_rel']}\n", encoding="utf-8")
    with pytest.raises(
        ValueError, match=r"latest release tag skills-v1\.2\.3 is not an ancestor of HEAD"
    ):
        weekly.plan(False)
    assert [c[0] for c in git_calls] == ["merge-base"]
    shallow_file.unlink()
    git_calls.clear()

    # 2. `.git/objects/info/alternates` -> `_resolve_git_dirs` returns None and delegates to git CLI.
    (repo / ".git" / "refs" / "heads" / "main").write_text(
        f"{shas['c_rel']}\n", encoding="utf-8"
    )
    alternates_file = repo / ".git" / "objects" / "info" / "alternates"
    alternates_file.parent.mkdir(parents=True, exist_ok=True)
    alternates_file.write_text("", encoding="utf-8")
    assert weekly._resolve_git_dirs(repo) is None
    assert weekly._resolve_git_common_dir(repo) is None
    assert weekly.plan(False) == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    assert [c[0] for c in git_calls] == ["tag", "rev-parse", "merge-base", "diff-tree"]
    alternates_file.unlink()
    git_calls.clear()

    # 3. `GIT_OBJECT_DIRECTORY` -> `_resolve_git_dirs` returns None and delegates to git CLI.
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(repo / ".git" / "objects"))
    assert weekly._resolve_git_dirs(repo) is None
    assert weekly.plan(False) == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    assert [c[0] for c in git_calls] == ["tag", "rev-parse", "merge-base", "diff-tree"]


def test_head_ahead_skips_non_release_paths_and_bumps_release_paths(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path)
    monkeypatch.setattr(weekly, "ROOT", repo)

    # Commit touching only scripts/ (outside RELEASE_PATHS) must skip.
    (repo / "scripts" / "tool.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / ".git" / "refs" / "heads" / "main").write_text(
        f"{shas['c_non_rel']}\n", encoding="utf-8"
    )

    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }

    # Commit touching nested file under skills/ (inside RELEASE_PATHS) must publish & bump.
    (repo / "skills" / "neatlogs-example" / "SKILL.md").write_text(
        "---\nname: neatlogs-example\ndescription: Updated synthetic skill.\n---\n\n# Updated\n",
        encoding="utf-8",
    )
    (repo / ".git" / "refs" / "heads" / "main").write_text(
        f"{shas['c_rel']}\n", encoding="utf-8"
    )

    dry_run = weekly.plan(False)
    assert dry_run == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    assert {v for _, v in group_versions(repo, "skills")} == {"1.2.3"}

    applied = weekly.plan(True)
    assert applied == dry_run
    assert {v for _, v in group_versions(repo, "skills")} == {"1.2.4"}
    assert "—" in (repo / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")

    # Pre-bumped version > latest tag publishes without bumping again.
    assert weekly.plan(False) == {
        "action": "publish",
        "version": "1.2.4",
        "bump": False,
        "commit": False,
        "baseline": "skills-v1.2.3",
    }

    # Source version behind latest tag raises ValueError.
    _write_version_group_files(repo, version="1.2.2")
    with pytest.raises(ValueError, match=r"source 1\.2\.2 is behind published 1\.2\.3"):
        weekly.plan(False)


def test_non_ancestor_higher_release_tag_raises_value_error(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path)
    # Attach annotated tag skills-v2.0.0 pointing to diverged side-release commit (not an ancestor of main).
    (repo / ".git" / "refs" / "tags" / "skills-v2.0.0").write_text(
        f"{shas['t_2_0_0']}\n", encoding="utf-8"
    )
    monkeypatch.setattr(weekly, "ROOT", repo)

    with pytest.raises(
        ValueError, match=r"latest release tag skills-v2\.0\.0 is not an ancestor of HEAD"
    ):
        weekly.plan(False)


def test_weekly_cli_succeeds_under_strict_c_locale(
    _seed_repo: Path,
    tmp_path: Path,
) -> None:
    # Run the real CLI script inside an isolated tagged repo (with UTF-8 em-dashes in
    # .claude-plugin/*.json) so shallow fetch-depth=1 PR CI checkouts without tags work.
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path)
    rel_dir = repo / "scripts" / "release"
    rel_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "scripts" / "release" / "weekly.py", rel_dir / "weekly.py")
    shutil.copyfile(ROOT / "scripts" / "release" / "versions.py", rel_dir / "versions.py")

    # Point HEAD to a conflicting branch named skills-v1.2.3 ahead of the tag to verify
    # refs/tags/<tag> disambiguation in ref resolution, ancestry, and root tree diff.
    (repo / ".git" / "refs" / "heads" / "skills-v1.2.3").write_text(
        f"{shas['c_c_locale']}\n", encoding="utf-8"
    )
    (repo / ".git" / "HEAD").write_text(
        "ref: refs/heads/skills-v1.2.3\n", encoding="utf-8"
    )
    (repo / "skills" / "neatlogs-example" / "SKILL.md").write_text(
        "---\nname: neatlogs-example\ndescription: Updated — em-dash.\n---\n\n# Updated\n",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONUTF8": "0",
    }
    proc = subprocess.run(
        [sys.executable, str(rel_dir / "weekly.py")],
        cwd=repo,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload == {
        "action": "publish",
        "baseline": "skills-v1.2.3",
        "bump": True,
        "commit": True,
        "version": "1.2.4",
    }


def test_resolve_git_common_dir_defers_to_git_when_git_dir_env_is_set(
    _seed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_git_dir = str(_seed_repo / ".git")
    assert weekly._resolve_git_dirs(_seed_repo) == (expected_git_dir, expected_git_dir)
    assert weekly._resolve_git_common_dir(_seed_repo) == expected_git_dir

    for env_var in (
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
    ):
        monkeypatch.setenv(env_var, expected_git_dir)
        assert weekly._resolve_git_dirs(_seed_repo) is None
        assert weekly._resolve_git_common_dir(_seed_repo) is None
        monkeypatch.delenv(env_var)


def _write_loose_git_object(git_dir: Path, obj_type: bytes, body: bytes) -> str:
    raw = obj_type + b" " + str(len(body)).encode("ascii") + b"\x00" + body
    oid = hashlib.sha1(raw).hexdigest()
    obj_dir = git_dir / "objects" / oid[:2]
    obj_dir.mkdir(parents=True, exist_ok=True)
    obj_file = obj_dir / oid[2:]
    if not obj_file.exists():
        obj_file.write_bytes(zlib.compress(raw))
    return oid


def test_nested_tags_gpgsig_mode_diff_deep_bfs_fallback_and_publish_workflow_cache(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify publish-skills.yml omits pip cache (since it writes RELEASE_TOKEN into .git/config),
    # while validate-skills.yml retains pip cache keyed on requirements-ci.txt.
    publish_wf = (ROOT / ".github" / "workflows" / "publish-skills.yml").read_text(
        encoding="utf-8"
    )
    validate_wf = (ROOT / ".github" / "workflows" / "validate-skills.yml").read_text(
        encoding="utf-8"
    )
    assert 'cache: "pip"' not in publish_wf
    assert "cache-dependency-path" not in publish_wf
    assert 'cache: "pip"' in validate_wf
    assert "cache-dependency-path: requirements-ci.txt" in validate_wf

    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path, copy_objects=True, name="edge_repo")
    git_dir = repo / ".git"
    monkeypatch.setattr(weekly, "ROOT", repo)

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    # Read c_main's root tree OID and raw tree bytes so we can craft synthetic commits & mode changes.
    c_main_meta = weekly._read_loose_commit_meta(str(git_dir), shas["c_main"])
    assert c_main_meta is not None
    main_tree_oid, _ = c_main_meta
    raw_tree_zlib = (
        git_dir / "objects" / main_tree_oid[:2] / main_tree_oid[2:]
    ).read_bytes()
    raw_tree_full = zlib.decompress(raw_tree_zlib)
    tree_body = raw_tree_full[raw_tree_full.index(b"\x00") + 1 :]

    # 1. Doubly-annotated tag (tag -> tag -> commit) + symref chain + 1.5 KiB GPG signature commit
    # whose root tree changes ONLY README.md mode (100644 -> 100755) with identical blob SHA-1!
    nested_tag_oid = _write_loose_git_object(
        git_dir,
        b"tag",
        f"object {shas['t_1_2_3']}\ntype tag\ntag skills-v1.2.3\ntagger ".encode("ascii")
        + _FAST_IMPORT_IDENT
        + b"\n\nnested tag\n",
    )
    (git_dir / "refs" / "tags" / "skills-v1.2.3").write_text(
        f"{nested_tag_oid}\n", encoding="utf-8"
    )
    exec_tree_body = tree_body.replace(b"100644 README.md\x00", b"100755 README.md\x00")
    assert exec_tree_body != tree_body
    exec_tree_oid = _write_loose_git_object(git_dir, b"tree", exec_tree_body)
    gpgsig_block = b"gpgsig -----BEGIN PGP SIGNATURE-----\n" + (
        b" " + b"A" * 64 + b"\n"
    ) * 24 + b" -----END PGP SIGNATURE-----\n"
    signed_commit_oid = _write_loose_git_object(
        git_dir,
        b"commit",
        f"tree {exec_tree_oid}\nparent {shas['c_main']}\nauthor ".encode("ascii")
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + b"\n"
        + gpgsig_block
        + b"\nchmod +x README.md\n",
    )
    (git_dir / "refs" / "heads" / "main").write_text(
        f"{signed_commit_oid}\n", encoding="utf-8"
    )
    (git_dir / "refs" / "heads" / "alias").write_text(
        "ref: refs/heads/main\n", encoding="utf-8"
    )
    (git_dir / "HEAD").write_text("ref: refs/heads/alias\n", encoding="utf-8")

    assert weekly.plan(False) == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []

    # 2. > 128 loose commit chain: bounded BFS cleanly delegates ancestry to `git merge-base`
    # while root Merkle tree diff still skips `git diff-tree`!
    cur_parent = shas["c_main"]
    for step in range(132):
        cur_parent = _write_loose_git_object(
            git_dir,
            b"commit",
            f"tree {main_tree_oid}\nparent {cur_parent}\nauthor ".encode("ascii")
            + _FAST_IMPORT_IDENT
            + b"\ncommitter "
            + _FAST_IMPORT_IDENT
            + f"\n\nempty commit {step}\n".encode("ascii"),
        )
    (git_dir / "refs" / "heads" / "main").write_text(
        f"{cur_parent}\n", encoding="utf-8"
    )
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }
    assert [c[0] for c in git_calls] == ["merge-base"]

    # 3. Wildcard metacharacters in RELEASE_PATHS bypass fast root-tree diff and pass `-r` to `git diff-tree`.
    git_calls.clear()
    (git_dir / "refs" / "heads" / "main").write_text(
        f"{shas['c_rel']}\n", encoding="utf-8"
    )
    (repo / "skills" / "neatlogs-example" / "SKILL.md").write_text(
        "---\nname: neatlogs-example\ndescription: Updated.\n---\n\n# Updated\n",
        encoding="utf-8",
    )
    with pytest.MonkeyPatch.context() as mp_glob:
        mp_glob.setattr(weekly, "RELEASE_PATHS", ("skill*",))
        assert not weekly._can_fast_diff_release_paths(weekly.RELEASE_PATHS)
        assert weekly.plan(False)["action"] == "publish"
    assert len(git_calls) == 1 and git_calls[0][:3] == ("diff-tree", "-r", "--quiet")

    # 4. Missing .pack file alongside .idx returns False cleanly instead of trusting commit_type_guaranteed.
    orphan_idx_dir = tmp_path / "orphan_git"
    (orphan_idx_dir / "objects" / "pack").mkdir(parents=True)
    fake_oid_raw = bytes.fromhex("11" * 20)
    fanout = b"".join(
        (1 if b >= 0x11 else 0).to_bytes(4, "big") for b in range(256)
    )
    idx_payload = (
        b"\xfftOc\x00\x00\x00\x02"
        + fanout
        + fake_oid_raw
        + (0).to_bytes(4, "big")
        + (12).to_bytes(4, "big")
        + (b"\x00" * 40)
    )
    (orphan_idx_dir / "objects" / "pack" / "pack-orphan.idx").write_bytes(idx_payload)
    assert (
        weekly._verify_packed_commit_oid(
            str(orphan_idx_dir),
            "11" * 20,
            commit_type_guaranteed=True,
            idx_cache=[None],
        )
        is False
    )


def test_monorepo_50k_packed_refs_bsearch_zero_spawn_and_unsorted_fallback_parity(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path, name="monorepo_50k")
    git_dir = repo / ".git"
    _write_version_group_files(repo, version="1.2.10")
    (repo / "scripts" / "tool.py").write_text("VALUE = 2\n", encoding="utf-8")

    # Remove all loose refs so both HEAD (`refs/heads/main`) and `skills-v*` tags must be
    # resolved strictly from the 50,000-tag monorepo `packed-refs`.
    for loose_ref in (
        *(git_dir / "refs" / "heads").iterdir(),
        *(git_dir / "refs" / "tags").iterdir(),
    ):
        if loose_ref.is_file():
            loose_ref.unlink()

    records: list[tuple[str, str]] = [
        ("refs/heads/main", f"{shas['c_1_2_10']} refs/heads/main\n"),
        (
            "refs/tags/skills-v1.2.10",
            f"{shas['t_1_2_10']} refs/tags/skills-v1.2.10\n^{shas['c_1_2_10']}\n",
        ),
        (
            "refs/tags/skills-v1.2.3",
            f"{shas['t_1_2_3']} refs/tags/skills-v1.2.3\n^{shas['c_main']}\n",
        ),
        (
            "refs/tags/skills-v1.2.99-rc1",
            f"{shas['c_1_2_10']} refs/tags/skills-v1.2.99-rc1\n",
        ),
    ]
    # Add 400 packed feature branches before `refs/heads/main` so `refs/heads/main` lies past the
    # initial header probe and exercises O(log N) `os.pread` binary search on the same open fd.
    for b_idx in range(400):
        b_ref = f"refs/heads/feat-{b_idx:04d}"
        records.append((b_ref, f"{shas['c_main']} {b_ref}\n"))

    prefixes = ("app-v", "cli-v", "sdk-go-v", "sdk-py-v", "web-v")
    for idx in range(50_000):
        pfx = prefixes[idx % len(prefixes)]
        t_ref = f"refs/tags/{pfx}{idx // 1000}.{(idx // 20) % 50}.{idx % 20:04d}"
        records.append((t_ref, f"{shas['t_app_9_9_9']} {t_ref}\n^{shas['c_main']}\n"))

    sorted_records = sorted(records, key=lambda kv: kv[0].encode("ascii"))
    packed_refs_path = git_dir / "packed-refs"
    sorted_payload = (
        b"# pack-refs with: peeled fully-peeled sorted \n"
        + "".join(line for _, line in sorted_records).encode("ascii")
    )
    packed_refs_path.write_bytes(sorted_payload)
    assert len(sorted_payload) >= 5_000_000

    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin" / "plugin.json")

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    # Track `os.pread` bytes read from `packed-refs` to prove O(log N) sub-16 KiB I/O on >5 MiB file.
    real_open = os.open
    real_pread = os.pread
    packed_fds: set[int] = set()
    pread_bytes = 0

    def tracking_open(path, flags, mode=0o777):
        fd = real_open(path, flags, mode)
        if os.fspath(path) == os.fspath(packed_refs_path):
            packed_fds.add(fd)
        else:
            packed_fds.discard(fd)
        return fd

    def tracking_pread(fd: int, n: int, offset: int) -> bytes:
        nonlocal pread_bytes
        chunk = real_pread(fd, n, offset)
        if fd in packed_fds:
            pread_bytes += len(chunk)
        return chunk

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "pread", tracking_pread)

    def _run_monorepo_plan():
        nonlocal pread_bytes
        pread_bytes = 0
        return weekly.plan(False)

    plan_res, elapsed_plan_ms = _best_of_ms(_run_monorepo_plan, repeats=3)

    assert plan_res == {
        "action": "skip",
        "version": "1.2.10",
        "baseline": "skills-v1.2.10",
    }
    assert git_calls == []
    assert elapsed_plan_ms < 2000.0
    assert 0 < pread_bytes < 16384

    discovered, elapsed_disc_ms = _best_of_ms(
        lambda: sorted(weekly._discover_skill_tags(repo)),
        repeats=3,
    )
    assert discovered == [
        ((1, 2, 3), "skills-v1.2.3"),
        ((1, 2, 10), "skills-v1.2.10"),
    ]
    assert weekly.latest_tag() == ("1.2.10", "skills-v1.2.10")
    assert git_calls == []
    assert elapsed_disc_ms < 2000.0

    # Unsorted >5 MiB `packed-refs` (no `sorted` trait, reverse-interleaved records) must fall back
    # to bounded `find`/`rfind` scan with 100% identical outputs and 0 `git` spawns.
    unsorted_records = list(reversed(sorted_records))
    unsorted_payload = (
        b"# pack-refs with: peeled fully-peeled \n"
        + "".join(line for _, line in unsorted_records).encode("ascii")
    )
    packed_refs_path.write_bytes(unsorted_payload)

    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.10",
        "baseline": "skills-v1.2.10",
    }
    assert sorted(weekly._discover_skill_tags(repo)) == [
        ((1, 2, 3), "skills-v1.2.3"),
        ((1, 2, 10), "skills-v1.2.10"),
    ]
    assert weekly.latest_tag() == ("1.2.10", "skills-v1.2.10")
    assert git_calls == []

    # Multi-kilobyte `skills-v*` block (>60 `skills-v0.0.<k>` tags spanning >6 KiB) + `skills-v*`
    # positioned at the very end of a >= 64 KiB `sorted` `packed-refs` (exercising the separate
    # upper-bound binary search and EOF record boundary).
    eof_records: list[tuple[str, str]] = [
        ("refs/heads/main", f"{shas['c_1_2_10']} refs/heads/main\n"),
        (
            "refs/tags/skills-v1.2.10",
            f"{shas['t_1_2_10']} refs/tags/skills-v1.2.10\n^{shas['c_1_2_10']}\n",
        ),
        (
            "refs/tags/skills-v1.2.3",
            f"{shas['t_1_2_3']} refs/tags/skills-v1.2.3\n^{shas['c_main']}\n",
        ),
    ]
    for k in range(64):
        s_ref = f"refs/tags/skills-v0.0.{k}"
        eof_records.append((s_ref, f"{shas['t_1_2_3']} {s_ref}\n^{shas['c_main']}\n"))
    for idx in range(900):
        a_ref = f"refs/tags/app-v0.0.{idx:04d}"
        eof_records.append((a_ref, f"{shas['t_app_9_9_9']} {a_ref}\n^{shas['c_main']}\n"))
    eof_records.sort(key=lambda kv: kv[0].encode("ascii"))
    eof_payload = (
        b"# pack-refs with: peeled fully-peeled sorted \n"
        + "".join(line for _, line in eof_records).encode("ascii")
    )
    assert len(eof_payload) >= 65536
    packed_refs_path.write_bytes(eof_payload)

    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.10",
        "baseline": "skills-v1.2.10",
    }
    assert len(weekly._discover_skill_tags(repo)) == 66
    assert git_calls == []


def _encode_pack_entry_header(obj_type: int, size: int) -> bytes:
    b0 = ((obj_type & 7) << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(b0 | 0x80)
        b0 = size & 0x7F
        size >>= 7
    out.append(b0)
    return bytes(out)


def _encode_ofs_delta_distance(distance: int) -> bytes:
    assert distance > 0
    groups = [distance & 0x7F]
    distance >>= 7
    while distance > 0:
        distance -= 1
        groups.append(0x80 | (distance & 0x7F))
        distance >>= 7
    return bytes(reversed(groups))


def test_verify_packed_commit_oid_direct_ofs_delta_commit_vs_non_commit_types(
    tmp_path: Path,
) -> None:
    common_dir = tmp_path / "ofs_delta_git"
    pack_dir = common_dir / "objects" / "pack"
    pack_dir.mkdir(parents=True)

    # Build a synthetic `.pack` v2 containing base objects of types 1 (COMMIT), 2 (TREE),
    # 3 (BLOB), 4 (TAG), plus OBJ_OFS_DELTA (type 6) chains pointing to each base type
    # (covering both 1-byte `< 128` and multi-byte `>= 128` negative delta offsets, plus
    # an out-of-bounds corrupt delta offset).
    dummy_zlib = zlib.compress(b"synthetic")
    padding_blob = zlib.compress(b"P" * 256 + bytes(range(256)))
    assert len(padding_blob) >= 140

    pack_buf = bytearray(b"PACK")
    obj_offsets: dict[str, int] = {}

    def _append_base(oid_hex: str, obj_type: int, payload: bytes = dummy_zlib) -> int:
        off = len(pack_buf)
        obj_offsets[oid_hex] = off
        pack_buf.extend(_encode_pack_entry_header(obj_type, 16))
        pack_buf.extend(payload)
        return off

    def _append_ofs_delta(oid_hex: str, base_off: int) -> int:
        off = len(pack_buf)
        obj_offsets[oid_hex] = off
        pack_buf.extend(_encode_pack_entry_header(6, 16))
        pack_buf.extend(_encode_ofs_delta_distance(off - base_off))
        pack_buf.extend(dummy_zlib)
        return off

    oid_base_commit = "10" + ("01" * 19)
    oid_base_tree = "20" + ("02" * 19)
    oid_base_blob = "30" + ("03" * 19)
    oid_base_tag = "40" + ("04" * 19)
    oid_delta_commit_short = "50" + ("05" * 19)
    oid_delta_commit_multibyte = "60" + ("06" * 19)
    oid_delta_commit_chained = "70" + ("07" * 19)
    oid_delta_tree = "80" + ("08" * 19)
    oid_delta_blob = "90" + ("09" * 19)
    oid_delta_tag = "a0" + ("0a" * 19)
    oid_delta_corrupt_oob = "b0" + ("0b" * 19)

    pack_buf = bytearray(b"PACK\x00\x00\x00\x02" + (11).to_bytes(4, "big"))
    off_commit = _append_base(oid_base_commit, 1)
    _append_ofs_delta(oid_delta_commit_short, off_commit)
    off_tree = _append_base(oid_base_tree, 2)
    off_blob = _append_base(oid_base_blob, 3, payload=padding_blob)
    off_tag = _append_base(oid_base_tag, 4)

    assert len(pack_buf) - off_commit >= 128
    off_delta_commit_mb = _append_ofs_delta(oid_delta_commit_multibyte, off_commit)
    _append_ofs_delta(oid_delta_commit_chained, off_delta_commit_mb)
    _append_ofs_delta(oid_delta_tree, off_tree)
    _append_ofs_delta(oid_delta_blob, off_blob)
    _append_ofs_delta(oid_delta_tag, off_tag)

    # Corrupt OBJ_OFS_DELTA whose negative distance points before byte 12 of `.pack`.
    oob_off = len(pack_buf)
    obj_offsets[oid_delta_corrupt_oob] = oob_off
    pack_buf.extend(_encode_pack_entry_header(6, 16))
    pack_buf.extend(_encode_ofs_delta_distance(oob_off - 4))
    pack_buf.extend(dummy_zlib)
    pack_buf.extend(hashlib.sha1(pack_buf).digest())

    # Build sorted `.idx` v2 matching `obj_offsets`.
    sorted_items = sorted(
        (bytes.fromhex(h), h, off) for h, off in obj_offsets.items()
    )
    counts = [0] * 256
    for raw_oid, _, _ in sorted_items:
        counts[raw_oid[0]] += 1
    running = 0
    fanout = bytearray()
    for c in counts:
        running += c
        fanout.extend(running.to_bytes(4, "big"))

    idx_buf = bytearray(b"\xfftOc\x00\x00\x00\x02")
    idx_buf.extend(fanout)
    for raw_oid, _, _ in sorted_items:
        idx_buf.extend(raw_oid)
    for _ in sorted_items:
        idx_buf.extend((0).to_bytes(4, "big"))
    for _, _, off in sorted_items:
        idx_buf.extend(off.to_bytes(4, "big"))
    idx_buf.extend(b"\x00" * 40)

    (pack_dir / "pack-ofs.pack").write_bytes(bytes(pack_buf))
    (pack_dir / "pack-ofs.idx").write_bytes(bytes(idx_buf))

    idx_cache: list[list[tuple[str, bytes]] | None] = [None]
    for commit_oid in (
        oid_base_commit,
        oid_delta_commit_short,
        oid_delta_commit_multibyte,
        oid_delta_commit_chained,
    ):
        for guaranteed in (False, True):
            assert (
                weekly._verify_packed_commit_oid(
                    str(common_dir),
                    commit_oid,
                    commit_type_guaranteed=guaranteed,
                    idx_cache=idx_cache,
                )
                is True
            ), (commit_oid, guaranteed)

    for non_commit_oid in (
        oid_base_tree,
        oid_base_blob,
        oid_base_tag,
        oid_delta_tree,
        oid_delta_blob,
        oid_delta_tag,
        oid_delta_corrupt_oob,
    ):
        for guaranteed in (False, True):
            assert (
                weekly._verify_packed_commit_oid(
                    str(common_dir),
                    non_commit_oid,
                    commit_type_guaranteed=guaranteed,
                    idx_cache=idx_cache,
                )
                is False
            ), (non_commit_oid, guaranteed)


def _scan_pack_entry_types(pack_path: Path) -> set[int]:
    """Scan a valid Git `.pack` v2 file sequentially to collect every entry's 3-bit object type."""
    raw = pack_path.read_bytes()
    assert raw[:8] == b"PACK\x00\x00\x00\x02"
    total = int.from_bytes(raw[8:12], "big")
    pos = 12
    end = len(raw) - 20
    found_types: set[int] = set()
    for _ in range(total):
        assert pos < end
        b = raw[pos]
        obj_type = (b >> 4) & 7
        found_types.add(obj_type)
        pos += 1
        while b & 0x80:
            b = raw[pos]
            pos += 1
        if obj_type == 6:  # OBJ_OFS_DELTA
            c = raw[pos]
            pos += 1
            while c & 0x80:
                c = raw[pos]
                pos += 1
        elif obj_type == 7:  # OBJ_REF_DELTA
            pos += 20
        dobj = zlib.decompressobj()
        dobj.decompress(raw[pos:end])
        assert dobj.eof
        consumed = (end - pos) - len(dobj.unused_data)
        pos += consumed
    assert pos == end
    return found_types


def test_packed_ofs_and_ref_deltas_repack_zero_spawn_and_cli_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_tpl = tmp_path / "empty_tpl"
    empty_tpl.mkdir()
    repo = tmp_path / "delta_repo"
    repo.mkdir()

    subprocess.run(
        ["git", "init", "--quiet", f"--template={empty_tpl}", "-b", "main"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )

    # Create 24 top-level files so consecutive root trees share ~900 bytes and delta-compress
    # tightly into OBJ_OFS_DELTA and OBJ_REF_DELTA chains under `git repack --depth=20 --window=20`.
    base_files = _version_group_payloads("1.2.3")
    for extra_idx in range(24):
        base_files[f"extra_root_file_{extra_idx:02d}.txt"] = (
            f"shared root entry {extra_idx:02d}\n".encode("ascii")
        )

    shared_note = ("Shared release notes block — " + ("alpha beta gamma " * 16) + "\n") * 4
    stream_parts: list[bytes] = [
        _fi_commit("refs/heads/main", 1, f"release 1.2.3\n\n{shared_note}", base_files),
        _fi_tag("skills-v1.2.3", 1, f"Annotated tag 1.2.3\n\n{shared_note}"),
    ]
    prev_mark = 1
    for step in range(1, 7):
        mark = step + 1
        stream_parts.append(
            _fi_commit(
                "refs/heads/main",
                mark,
                f"chore: non-release step {step}\n\n{shared_note}",
                {"scripts/tool.py": f"VALUE = {100 + step}\n".encode("ascii")},
                from_mark=prev_mark,
            )
        )
        prev_mark = mark

    mark_non_rel_tip = prev_mark
    stream_parts.append(
        _fi_commit(
            "refs/heads/ release_prep".replace(" ", ""),
            20,
            f"release 1.2.4\n\n{shared_note}",
            {
                **_version_group_payloads("1.2.4", tool_value=200),
                "README.md": b"# Updated README 1.2.4\n",
            },
            from_mark=mark_non_rel_tip,
        )
    )
    stream_parts.append(
        _fi_tag("skills-v1.2.4", 20, f"Annotated tag 1.2.4\n\n{shared_note}")
    )
    prev_rel = 20
    for step in range(1, 6):
        m_id = 20 + step
        stream_parts.append(
            _fi_commit(
                "refs/heads/main",
                m_id,
                f"feat: skill improvement {step}\n\n{shared_note}",
                {
                    "skills/neatlogs-example/SKILL.md": (
                        f"---\nname: neatlogs-example\ndescription: Skill rev {step}.\n---\n\n# Rev {step}\n"
                    ).encode("utf-8"),
                    "CHANGELOG.md": f"# Changelog\n\n- Rev {step}\n".encode("utf-8"),
                },
                from_mark=prev_rel,
            )
        )
        prev_rel = m_id

    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=b"".join(stream_parts),
        capture_output=True,
        check=True,
        timeout=30,
    )

    non_rel_tip_sha = (
        subprocess.check_output(["git", "rev-parse", "refs/tags/skills-v1.2.4~1"], cwd=repo, text=True)
        .strip()
    )
    rel_tip_sha = (
        subprocess.check_output(["git", "rev-parse", "refs/heads/main"], cwd=repo, text=True)
        .strip()
    )
    tag_124_commit = (
        subprocess.check_output(
            ["git", "rev-parse", "refs/tags/skills-v1.2.4^{commit}"], cwd=repo, text=True
        )
        .strip()
    )

    # 1. `git repack -a -d --depth=20 --window=20` + `git pack-refs --all` -> OBJ_OFS_DELTA (type 6).
    subprocess.run(
        ["git", "pack-refs", "--all"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "repack", "-a", "-d", "-q", "--depth=20", "--window=20"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    pack_dir = repo / ".git" / "objects" / "pack"
    ofs_packs = list(pack_dir.glob("*.pack"))
    assert len(ofs_packs) == 1
    ofs_types = _scan_pack_entry_types(ofs_packs[0])
    assert 6 in ofs_types, f"expected OBJ_OFS_DELTA (6) in repack types {ofs_types}"

    _write_version_group_files(repo, version="1.2.4")
    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin" / "plugin.json")

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    def _forced_cli_plan() -> dict:
        with pytest.MonkeyPatch.context() as mp_cli:
            mp_cli.setattr(weekly, "_resolve_git_dirs", lambda _root: None)
            mp_cli.setattr(weekly, "git", real_git)
            return weekly.plan(False)

    # Verify publish plan on delta-packed HEAD ahead of delta-packed annotated tag (`0` git spawns).
    fast_pub, pub_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert git_calls == []
    assert pub_ms < 2000.0
    assert fast_pub == _forced_cli_plan()
    assert fast_pub == {
        "action": "publish",
        "version": "1.2.5",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.4",
    }

    # Verify skip when HEAD == packed annotated tag (`0` git spawns).
    (repo / ".git" / "refs" / "heads" / "main").write_text(f"{tag_124_commit}\n", encoding="utf-8")
    assert weekly.plan(False) == _forced_cli_plan()
    assert git_calls == []

    # Verify skip across 6 packed commits touching only non-release `scripts/tool.py` (`0` git spawns).
    (repo / ".git" / "refs" / "tags" / "skills-v1.2.4").unlink(missing_ok=True)
    pr_path = repo / ".git" / "packed-refs"
    orig_pr = pr_path.read_text(encoding="utf-8")
    pr_without_124 = "\n".join(
        line
        for line in orig_pr.splitlines()
        if "skills-v1.2.4" not in line and not line.startswith(f"^{tag_124_commit}")
    ) + "\n"
    pr_path.write_text(pr_without_124, encoding="utf-8")
    _write_version_group_files(repo, version="1.2.3")
    (repo / ".git" / "refs" / "heads" / "main").write_text(f"{non_rel_tip_sha}\n", encoding="utf-8")
    assert weekly.plan(False) == _forced_cli_plan()
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []

    # Restore skills-v1.2.4 and main -> rel_tip_sha, then repack WITHOUT `--delta-base-offset`
    # so Git emits OBJ_REF_DELTA (type 7) entries instead of OBJ_OFS_DELTA!
    pr_path.write_text(orig_pr, encoding="utf-8")
    _write_version_group_files(repo, version="1.2.4")
    (repo / ".git" / "refs" / "heads" / "main").write_text(f"{rel_tip_sha}\n", encoding="utf-8")

    all_oids = subprocess.check_output(
        ["git", "rev-list", "--objects", "--all"],
        cwd=repo,
        text=True,
    )
    oid_lines = "\n".join(line.split()[0] for line in all_oids.splitlines() if line) + "\n"
    ref_pack_prefix = tmp_path / "ref_delta_pack"
    subprocess.run(
        ["git", "pack-objects", "-q", "--depth=20", "--window=20", str(ref_pack_prefix)],
        cwd=repo,
        input=oid_lines.encode("ascii"),
        capture_output=True,
        check=True,
        timeout=30,
    )
    for old_f in pack_dir.iterdir():
        old_f.unlink()
    for new_f in tmp_path.glob("ref_delta_pack-*.pack"):
        shutil.move(str(new_f), str(pack_dir / new_f.name))
    for new_idx in tmp_path.glob("ref_delta_pack-*.idx"):
        shutil.move(str(new_idx), str(pack_dir / new_idx.name))

    ref_packs = list(pack_dir.glob("*.pack"))
    assert len(ref_packs) == 1
    ref_types = _scan_pack_entry_types(ref_packs[0])
    assert 7 in ref_types and 6 not in ref_types, f"expected OBJ_REF_DELTA (7) in {ref_types}"

    git_calls.clear()
    fast_ref_res, ref_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert git_calls == []
    assert ref_ms < 2000.0
    assert fast_ref_res == _forced_cli_plan()
    assert fast_ref_res == {
        "action": "publish",
        "version": "1.2.5",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.4",
    }

    # Verify unknown Git v1 extensions cleanly fall back to git CLI while safe extensions stay 0-spawn.
    cfg_path = repo / ".git" / "config"
    orig_cfg = cfg_path.read_text(encoding="utf-8")
    cfg_path.write_text(
        orig_cfg + "\n[core]\n\trepositoryformatversion = 1\n[extensions]\n\tworktreeconfig = true\n",
        encoding="utf-8",
    )
    assert weekly._resolve_git_dirs(repo) is not None
    assert weekly.plan(False) == fast_ref_res
    assert git_calls == []

    cfg_path.write_text(
        orig_cfg + "\n[core]\n\trepositoryformatversion = 1\n[extensions]\n\tunknownfutureext = true\n",
        encoding="utf-8",
    )
    assert weekly._resolve_git_dirs(repo) is None

    # `partialclone` is a valid Git v1 extension accepted by `git` CLI that `_resolve_git_dirs`
    # delegates cleanly to `git` CLI so partial-clone promisor packs stay handled by `git`.
    cfg_path.write_text(
        orig_cfg
        + '\n[remote "origin"]\n\turl = .\n[core]\n\trepositoryformatversion = 1\n[extensions]\n\tpartialclone = origin\n',
        encoding="utf-8",
    )
    assert weekly._resolve_git_dirs(repo) is None
    assert weekly.plan(False) == fast_ref_res
    assert [c[0] for c in git_calls] == ["tag", "rev-parse", "merge-base", "diff-tree"]
    cfg_path.write_text(orig_cfg, encoding="utf-8")
    git_calls.clear()

    # Verify `_apply_git_delta` 64 KiB `cp_size == 0` (`0x10000`) copy block & corruption guards,
    # plus PEP 562 `weekly.subprocess` attribute access.
    base_64k = bytes(i & 0xFF for i in range(70_000))
    # Varint 70000 = 0xf0 0xa2 0x04; varint 65539 = 0x83 0x80 0x04;
    # cmd 0x81 (copy with off_byte0=4, size=0 -> 0x10000) + cmd 0x03 (insert b"END").
    delta_64k = bytes([0xF0, 0xA2, 0x04, 0x83, 0x80, 0x04, 0x81, 0x04, 0x03]) + b"END"
    patched_64k = weekly._apply_git_delta(base_64k, delta_64k)
    assert patched_64k == base_64k[4 : 4 + 0x10000] + b"END"
    assert weekly._apply_git_delta(b"short", delta_64k) is None
    assert weekly._apply_git_delta(b"abc", b"\x03\x03\x00") is None  # reserved opcode 0
    assert weekly._apply_git_delta(b"abc", b"\x03\x05\x03xyz") is None  # result size mismatch
    assert weekly.subprocess is subprocess


def test_windows_no_pread_fallback_across_packed_git_and_packed_refs_bsearch(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path, copy_objects=True, name="win_nopread_repo")
    git_dir = repo / ".git"
    _write_version_group_files(repo, version="1.2.3")

    # Build a >= 64 KiB sorted `packed-refs` so `_PackedRefsReader` exercises O(log N) binary search,
    # and pack all objects into `.idx` v2 + `.pack` v2 with `HEAD` (`c_rel`) ahead of `skills-v1.2.3`.
    records: list[tuple[str, str]] = [
        ("refs/heads/main", f"{shas['c_rel']} refs/heads/main\n"),
        (
            "refs/tags/skills-v1.2.3",
            f"{shas['t_1_2_3']} refs/tags/skills-v1.2.3\n^{shas['c_main']}\n",
        ),
    ]
    for b_idx in range(120):
        b_ref = f"refs/heads/branch-{b_idx:04d}"
        records.append((b_ref, f"{shas['c_main']} {b_ref}\n"))
    for idx in range(950):
        a_ref = f"refs/tags/other-v0.0.{idx:04d}"
        records.append((a_ref, f"{shas['t_app_9_9_9']} {a_ref}\n^{shas['c_main']}\n"))
    records.sort(key=lambda kv: kv[0].encode("ascii"))
    packed_payload = (
        b"# pack-refs with: peeled fully-peeled sorted \n"
        + "".join(line for _, line in records).encode("ascii")
    )
    assert len(packed_payload) >= 65536
    (git_dir / "packed-refs").write_bytes(packed_payload)
    for loose_ref in (
        *(git_dir / "refs" / "heads").iterdir(),
        *(git_dir / "refs" / "tags").iterdir(),
    ):
        if loose_ref.is_file():
            loose_ref.unlink()

    pack_dir = git_dir / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    loose_oids = [
        f"{bucket.name}{obj.name}"
        for bucket in (git_dir / "objects").iterdir()
        if len(bucket.name) == 2 and bucket.is_dir()
        for obj in bucket.iterdir()
        if obj.is_file()
    ]
    subprocess.run(
        ["git", "pack-objects", "--delta-base-offset", "-q", str(pack_dir / "pack")],
        cwd=repo,
        input=("\n".join(loose_oids) + "\n").encode("ascii"),
        capture_output=True,
        check=True,
        timeout=30,
    )
    for bucket in list((git_dir / "objects").iterdir()):
        if len(bucket.name) == 2 and bucket.is_dir():
            shutil.rmtree(bucket)

    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin" / "plugin.json")

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    # Simulate Windows (`os.pread` absent on `os` module + `_HAS_PREAD = False`, AND `delattr` alone).
    monkeypatch.delattr(os, "pread", raising=False)
    assert not hasattr(os, "pread")

    expected = {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    assert weekly.plan(False) == expected
    monkeypatch.setattr(weekly, "_HAS_PREAD", False)
    res, win_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert res == expected
    assert win_ms < 2000.0
    assert weekly.latest_tag() == ("1.2.3", "skills-v1.2.3")
    assert weekly._discover_skill_tags(repo) == [((1, 2, 3), "skills-v1.2.3")]
    assert git_calls == []


def test_versions_noop_zero_write_surgical_parity_and_enospc_two_phase_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "ver_repo"
    _write_version_group_files(repo, version="1.2.3")
    skill_rels = tuple(versions.VERSION_GROUPS["skills"])

    # Set a deterministic older timestamp and custom mode on file #1 so any accidental disk write
    # or mode reset is immediately caught by `st_ino`, `st_mtime_ns`, and `S_IMODE`.
    os.chmod(repo / skill_rels[0], 0o640)
    fixed_ns = 1_700_000_000_000_000_000
    for idx, rel in enumerate(skill_rels):
        p = repo / rel
        ts = fixed_ns + idx * 1_000_000
        os.utime(p, ns=(ts, ts))

    def _snapshot() -> dict[str, tuple[int, int, int, bytes]]:
        snap: dict[str, tuple[int, int, int, bytes]] = {}
        for rel in skill_rels:
            p = repo / rel
            st = p.stat()
            snap[rel] = (
                st.st_ino,
                st.st_mtime_ns,
                os.stat(p).st_mode & 0o777,
                p.read_bytes(),
            )
        return snap

    before_snap = _snapshot()

    # 1. No-op zero-write proof (both with pre-loaded `payloads` AND disk-only `payloads=None`).
    payloads: dict[str, dict] = {}
    assert {v for _, v in group_versions(repo, "skills", payloads)} == {"1.2.3"}
    set_group_version(repo, "skills", "1.2.3", payloads)
    assert _snapshot() == before_snap

    set_group_version(repo, "skills", "1.2.3")
    assert _snapshot() == before_snap

    # 2. Surgical C-`bytes` bump produces 100% byte-identical output to `json.dumps(..., indent=2)`
    # across multi-hundred-plugin manifests with UTF-8 em-dashes and preserves existing file modes.
    large_mp_data = {
        "name": "neatlogs",
        "description": "Large marketplace — UTF-8 em-dash parity test.",
        "plugins": [
            {
                "name": f"neatlogs-skill-{idx:03d}",
                "source": ".",
                "description": f"Plugin {idx:03d} — route /api/v3/{{trace_id}}.",
                "version": "1.2.3",
                "keywords": ["neatlogs", "tracing"],
            }
            for idx in range(250)
        ],
    }
    (repo / ".claude-plugin/marketplace.json").write_bytes(
        (json.dumps(large_mp_data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    )

    set_group_version(repo, "skills", "1.2.14")
    assert ((repo / skill_rels[0]).stat().st_mode & 0o777) == 0o640
    for rel in skill_rels:
        raw_after = (repo / rel).read_bytes()
        parsed_after = json.loads(raw_after)
        canonical = (
            json.dumps(parsed_after, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        assert raw_after == canonical, f"non-canonical bytes in {rel}"
    assert {v for _, v in group_versions(repo, "skills")} == {"1.2.14"}

    # 3. Non-standard JSON formatting (minified, 4-space, `\u2014` escape, CRLF, caller-mutated
    # `payloads`) cleanly falls back to `json.dumps(..., indent=2, ensure_ascii=False) + "\n"`.
    (repo / ".claude-plugin/plugin.json").write_bytes(
        b'{"name":"neatlogs","description":"Escaped \\u2014 dash","version":"1.2.14","skills":"./skills"}'
    )
    (repo / "contracts/launch-support-manifest.json").write_bytes(
        b'{\r\n    "skills_version":  "1.2.14"\r\n}\r\n'
    )
    mut_payloads: dict[str, dict] = {}
    group_versions(repo, "skills", mut_payloads)
    mut_payloads[".claude-plugin/plugin.json"]["homepage"] = "https://neatlogs.com"
    set_group_version(repo, "skills", "1.3.0", mut_payloads)
    for rel in skill_rels:
        raw_after = (repo / rel).read_bytes()
        parsed_after = json.loads(raw_after)
        canonical = (
            json.dumps(parsed_after, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        assert raw_after == canonical
    assert json.loads((repo / ".claude-plugin/plugin.json").read_bytes())["homepage"] == (
        "https://neatlogs.com"
    )

    # Verify iterative `_values` and `_assign` on deeply nested multi-wildcard paths.
    nested_doc = {
        "sections": [
            {"items": [{"version": "1.0.0"}, {"version": "1.0.0"}]},
            {"items": [{"version": "1.0.0"}]},
        ]
    }
    deep_keys = ("sections", "*", "items", "*", "version")
    assert versions._values(nested_doc, deep_keys) == ["1.0.0", "1.0.0", "1.0.0"]
    versions._assign(nested_doc, deep_keys, "2.0.0")
    assert versions._values(nested_doc, deep_keys) == ["2.0.0", "2.0.0", "2.0.0"]

    # 4. Two-phase crash-atomic rollback on injected `ENOSPC` mid-group write:
    # file #1 stages cleanly, file #2 raises ENOSPC -> file #1 MUST stay untouched & 0 `.tmp` left!
    for idx, rel in enumerate(skill_rels):
        p = repo / rel
        ts = fixed_ns + 50_000_000 + idx * 1_000_000
        os.utime(p, ns=(ts, ts))
    pre_enospc_snap = _snapshot()

    real_os_open = os.open
    real_os_write = os.write
    second_tmp_fds: set[int] = set()
    tmp_open_count = 0

    def tracking_tmp_open(path, flags, mode=0o777):
        nonlocal tmp_open_count
        fd = real_os_open(path, flags, mode)
        if ".versions-tmp-" in os.fsdecode(os.fspath(path)):
            tmp_open_count += 1
            if tmp_open_count == 2:
                second_tmp_fds.add(fd)
        return fd

    def failing_second_write(fd: int, data) -> int:
        if fd in second_tmp_fds:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_os_write(fd, data)

    with pytest.MonkeyPatch.context() as mp_io:
        mp_io.setattr(os, "open", tracking_tmp_open)
        mp_io.setattr(os, "write", failing_second_write)
        with pytest.raises(OSError) as exc_info:
            set_group_version(repo, "skills", "9.9.9")
        assert exc_info.value.errno == errno.ENOSPC

    assert tmp_open_count == 2
    assert _snapshot() == pre_enospc_snap
    assert {v for _, v in group_versions(repo, "skills")} == {"1.3.0"}
    leftover_tmps = [
        p for p in repo.rglob("*") if ".versions-tmp-" in p.name
    ]
    assert leftover_tmps == []

    # 5. CLI fast flags (`--check`, `--group`) defer `argparse` and validate cleanly.
    with pytest.MonkeyPatch.context() as mp_cli:
        mp_cli.setattr(versions, "ROOT", ROOT)
        assert versions.main(["--check"]) == 0
        assert versions.main(["--group", "skills", "--check"]) == 0

    # 6. Adversarial multi-section, >64 KiB inline-tail, `{}` empty-dict, non-dict, and corrupt JSON guards:
    # trailing top-level sections (`categories`, `metadata`) must NEVER be mutated by `plugins/*/version`
    # splicing, `{}` items must receive `"version"`, non-dict items must raise `TypeError`, and corrupt JSON
    # past 16 KiB must raise `json.JSONDecodeError`.
    adv_dir = tmp_path / "adv_versions"
    adv_dir.mkdir(parents=True)
    multi_sec_doc = {
        "plugins": [
            {"name": f"p{i}", "pad": "x" * 200, "version": "1.0.0"}
            for i in range(90)
        ],
        "categories": [{"name": "c1", "version": "1.0.0"}],
    }
    multi_sec_path = adv_dir / "multi.json"
    multi_sec_path.write_text(
        json.dumps(multi_sec_doc, indent=2) + "\n", encoding="utf-8"
    )

    empty_item_doc = {
        "plugins": [
            {"name": f"p{i}", "pad": "x" * 200, "version": "1.0.0"}
            for i in range(90)
        ]
        + [{}]
    }
    empty_item_path = adv_dir / "empty_item.json"
    empty_item_path.write_text(
        json.dumps(empty_item_doc, indent=2) + "\n", encoding="utf-8"
    )

    inline_tail_bytes = (
        '{\n  "plugins": [\n    {\n      "name": "p1",\n      "pad": "'
        + ("a" * 70_000)
        + '",\n      "version": "1.0.0"\n    },\n    {"name": "p2", "version": "1.0.0"}\n  ],\n'
        '  "metadata": {\n    "schema": {\n      "version": "1.0.0"\n    }\n  }\n}\n'
    ).encode("utf-8")
    inline_tail_path = adv_dir / "inline_tail.json"
    inline_tail_path.write_bytes(inline_tail_bytes)

    with pytest.MonkeyPatch.context() as mp_adv:
        mp_adv.setitem(
            versions.VERSION_GROUPS,
            "adv_multi",
            {
                "multi.json": ("plugins", "*", "version"),
                "empty_item.json": ("plugins", "*", "version"),
                "inline_tail.json": ("plugins", "*", "version"),
            },
        )
        versions.set_group_version(adv_dir, "adv_multi", "2.0.0")

        parsed_multi = json.loads(multi_sec_path.read_text(encoding="utf-8"))
        assert all(p["version"] == "2.0.0" for p in parsed_multi["plugins"])
        assert parsed_multi["categories"][0]["version"] == "1.0.0"

        parsed_empty = json.loads(empty_item_path.read_text(encoding="utf-8"))
        assert all(p["version"] == "2.0.0" for p in parsed_empty["plugins"])

        parsed_inline = json.loads(inline_tail_path.read_text(encoding="utf-8"))
        assert [p["version"] for p in parsed_inline["plugins"]] == ["2.0.0", "2.0.0"]
        assert parsed_inline["metadata"]["schema"]["version"] == "1.0.0"

        # Non-dict item raises TypeError even >16 KiB
        bad_item_path = adv_dir / "bad_item.json"
        bad_item_path.write_text(
            json.dumps(
                {
                    "plugins": [
                        {"name": f"p{i}", "pad": "x" * 200, "version": "1.0.0"}
                        for i in range(90)
                    ]
                    + [123]
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        mp_adv.setitem(
            versions.VERSION_GROUPS,
            "adv_bad_item",
            {"bad_item.json": ("plugins", "*", "version")},
        )
        with pytest.raises(TypeError):
            versions.set_group_version(adv_dir, "adv_bad_item", "2.0.0")

        # Corrupt trailing JSON >16 KiB raises JSONDecodeError
        corrupt_path = adv_dir / "corrupt.json"
        corrupt_path.write_bytes(
            multi_sec_path.read_bytes()[:-10] + b"CORRUPT\n}\n"
        )
        mp_adv.setitem(
            versions.VERSION_GROUPS,
            "adv_corrupt",
            {"corrupt.json": ("plugins", "*", "version")},
        )
        with pytest.raises(json.JSONDecodeError):
            versions.set_group_version(adv_dir, "adv_corrupt", "3.0.0")


def _write_rfc1950_pack_and_idx_v2(
    pack_dir: Path,
    prefix_name: str,
    entries: list[tuple[bytes, int, bytes]],
) -> tuple[Path, Path]:
    """Write a genuine Git `.pack` v2 + `.idx` v2 (with verified CRC-32 & SHA-1 trailers)."""
    pack_buf = bytearray(b"PACK\x00\x00\x00\x02" + len(entries).to_bytes(4, "big"))
    idx_records: list[tuple[bytes, int, int]] = []
    for raw_oid, obj_type_int, raw_payload in entries:
        off = len(pack_buf)
        hdr = _encode_pack_entry_header(obj_type_int, len(raw_payload))
        entry_bytes = hdr + zlib.compress(raw_payload)
        crc = zlib.crc32(entry_bytes) & 0xFFFFFFFF
        pack_buf.extend(entry_bytes)
        idx_records.append((raw_oid, crc, off))

    pack_sha1 = hashlib.sha1(pack_buf).digest()
    pack_buf.extend(pack_sha1)

    idx_records.sort(key=lambda rec: rec[0])
    counts = [0] * 256
    for raw_oid, _, _ in idx_records:
        counts[raw_oid[0]] += 1
    running = 0
    idx_buf = bytearray(b"\xfftOc\x00\x00\x00\x02")
    for c in counts:
        running += c
        idx_buf.extend(running.to_bytes(4, "big"))
    for raw_oid, _, _ in idx_records:
        idx_buf.extend(raw_oid)
    for _, crc, _ in idx_records:
        idx_buf.extend(crc.to_bytes(4, "big"))
    for _, _, off in idx_records:
        idx_buf.extend(off.to_bytes(4, "big"))
    idx_buf.extend(pack_sha1)
    idx_buf.extend(hashlib.sha1(idx_buf).digest())

    stem = f"{prefix_name}-{pack_sha1.hex()}"
    pack_path = pack_dir / f"{stem}.pack"
    idx_path = pack_dir / f"{stem}.idx"
    pack_path.write_bytes(bytes(pack_buf))
    idx_path.write_bytes(bytes(idx_buf))
    return pack_path, idx_path


def test_multipack_lazy_mru_open_large_300kb_commit_12_parent_octopus_and_orphan_idx_zero_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_tpl = tmp_path / "empty_tpl"
    empty_tpl.mkdir()
    repo = tmp_path / "multipack_repo"
    repo.mkdir()

    subprocess.run(
        ["git", "init", "--quiet", f"--template={empty_tpl}", "-b", "main"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    _write_version_group_files(repo, version="1.2.3")
    pack_dir = repo / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)

    def _pack_current_loose(prefix_name: str) -> None:
        loose = [
            f"{bucket.name}{obj.name}"
            for bucket in (repo / ".git" / "objects").iterdir()
            if len(bucket.name) == 2 and bucket.is_dir()
            for obj in bucket.iterdir()
            if obj.is_file()
        ]
        assert loose
        subprocess.run(
            [
                "git",
                "pack-objects",
                "--delta-base-offset",
                "-q",
                str(pack_dir / prefix_name),
            ],
            cwd=repo,
            input=("\n".join(loose) + "\n").encode("ascii"),
            capture_output=True,
            check=True,
            timeout=30,
        )
        for bucket in list((repo / ".git" / "objects").iterdir()):
            if len(bucket.name) == 2 and bucket.is_dir():
                shutil.rmtree(bucket)

    # Emit all 35 pack groups (`pack-00` .. `pack-34`, including baseline tag skills-v1.2.3,
    # 12-parent octopus merge, and 300 KiB commit) in 1 `git fast-import` call, pack into 35
    # genuine RFC-1950 `.pack` v2 + `.idx` v2 files in Python, and verify via `git fsck --full`!
    all_fi_chunks: list[bytes] = []
    for p_idx in range(32):
        for c_idx in range(4):
            mark = p_idx * 4 + c_idx + 1
            msg = f"historical pack {p_idx:02d} commit {c_idx}".encode("ascii")
            hdr = (
                f"commit refs/heads/main\nmark :{mark}\nauthor ".encode("ascii")
                + _FAST_IMPORT_IDENT
                + b"\ncommitter "
                + _FAST_IMPORT_IDENT
                + f"\ndata {len(msg)}\n".encode("ascii")
                + msg
                + b"\n"
            )
            if mark > 1:
                hdr += f"from :{mark - 1}\n".encode("ascii")
            if p_idx == 0 and c_idx == 0:
                files = _version_group_payloads("1.2.3")
                body = b"".join(
                    f"M 100644 inline {rp}\ndata {len(pl)}\n".encode("ascii")
                    + pl
                    + b"\n"
                    for rp, pl in files.items()
                )
            else:
                pl = f"VAL = '{p_idx}_{c_idx}'\n".encode("ascii") + (b"#" * 256) + b"\n"
                body = (
                    f"M 100644 inline scripts/hist_{p_idx:02d}.py\ndata {len(pl)}\n".encode(
                        "ascii"
                    )
                    + pl
                    + b"\n"
                )
            all_fi_chunks.append(hdr + body)

    # Pack 32 (mark :129): baseline release commit + annotated tag skills-v1.2.3.
    base_msg = b"release 1.2.3 baseline"
    tag_msg = b"Annotated Skills 1.2.3"
    all_fi_chunks.append(
        b"commit refs/heads/main\nmark :129\nauthor "
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(base_msg)}\n".encode("ascii")
        + base_msg
        + b"\nfrom :128\n"
        + b"M 100644 inline scripts/tool.py\ndata 12\nVALUE = 100\n\n"
        + b"tag skills-v1.2.3\nfrom :129\ntagger "
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(tag_msg)}\n".encode("ascii")
        + tag_msg
        + b"\n"
    )

    # Pack 33 (marks :130..:140 side commits + mark :141 12-parent octopus merge > 620B header!).
    for s_idx in range(1, 12):
        s_mark = 129 + s_idx
        s_msg = f"side branch {s_idx}".encode("ascii")
        s_pl = f"# side {s_idx}\n".encode("ascii")
        all_fi_chunks.append(
            f"commit refs/heads/_side_{s_idx}\nmark :{s_mark}\nauthor ".encode("ascii")
            + _FAST_IMPORT_IDENT
            + b"\ncommitter "
            + _FAST_IMPORT_IDENT
            + f"\ndata {len(s_msg)}\n".encode("ascii")
            + s_msg
            + b"\nfrom :129\n"
            + f"M 100644 inline scripts/side_{s_idx}.py\ndata {len(s_pl)}\n".encode(
                "ascii"
            )
            + s_pl
            + b"\n"
        )
    octo_msg = b"chore: 12-parent octopus merge commit"
    merge_lines = b"".join(
        f"merge :{129 + s_idx}\n".encode("ascii") for s_idx in range(1, 12)
    )
    all_fi_chunks.append(
        b"commit refs/heads/main\nmark :141\nauthor "
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(octo_msg)}\n".encode("ascii")
        + octo_msg
        + b"\nfrom :129\n"
        + merge_lines
        + b"M 100644 inline scripts/octo.py\ndata 9\nOCTO = 1\n\n"
    )

    # Pack 34 (mark :142, newest): 300 KiB (> _MAX_PACK_OBJECT_BYTES = 256 KiB) changelog commit updating skills/!
    huge_commit_msg = (
        "feat: update skill with 300 KiB release changelog body\n\n"
        + ("- Detailed release changelog line for verification.\n" * 6200)
    ).encode("utf-8")
    assert len(huge_commit_msg) > 300_000 > weekly._MAX_PACK_OBJECT_BYTES
    updated_skill_b = (
        b"---\nname: neatlogs-example\ndescription: Updated in 300KB commit.\n---\n\n# Updated\n"
    )
    all_fi_chunks.append(
        b"commit refs/heads/main\nmark :142\nauthor "
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(huge_commit_msg)}\n".encode("ascii")
        + huge_commit_msg
        + b"\nfrom :141\n"
        + f"M 100644 inline skills/neatlogs-example/SKILL.md\ndata {len(updated_skill_b)}\n".encode(
            "ascii"
        )
        + updated_skill_b
        + b"\n"
    )

    marks_file = tmp_path / "hist_marks.txt"
    subprocess.run(
        [
            "git",
            "-c",
            "fastimport.unpackLimit=10000",
            "fast-import",
            "--quiet",
            "--date-format=raw",
            f"--export-marks={marks_file}",
        ],
        cwd=repo,
        input=b"".join(all_fi_chunks),
        capture_output=True,
        check=True,
        timeout=30,
    )
    for s_idx in range(1, 12):
        (repo / ".git" / "refs" / "heads" / f"_side_{s_idx}").unlink()

    mark_to_sha: dict[int, str] = {}
    for line in marks_file.read_text(encoding="ascii").splitlines():
        if line.startswith(":"):
            m_str, sha_str = line.split()
            mark_to_sha[int(m_str[1:])] = sha_str

    objects_root = repo / ".git" / "objects"
    type_map = {b"commit": 1, b"tree": 2, b"blob": 3, b"tag": 4}
    packed_raw_oids: set[bytes] = set()

    def _read_loose_obj(oid_hex: str) -> tuple[int, bytes]:
        raw_z = (objects_root / oid_hex[:2] / oid_hex[2:]).read_bytes()
        full = zlib.decompress(raw_z)
        nul = full.index(b"\x00")
        t_name = full[: full.index(b" ", 0, nul)]
        return type_map[t_name], full[nul + 1 :]

    def _collect_tree_closure(
        tree_raw_oid: bytes,
        out_entries: list[tuple[bytes, int, bytes]],
    ) -> None:
        if tree_raw_oid in packed_raw_oids:
            return
        packed_raw_oids.add(tree_raw_oid)
        t_type, t_body = _read_loose_obj(tree_raw_oid.hex())
        assert t_type == 2
        out_entries.append((tree_raw_oid, 2, t_body))
        pos = 0
        n = len(t_body)
        while pos < n:
            sp = t_body.index(b" ", pos)
            mode_b = t_body[pos:sp]
            nul = t_body.index(b"\x00", sp + 1)
            child_oid = t_body[nul + 1 : nul + 21]
            pos = nul + 21
            if mode_b == b"40000":
                _collect_tree_closure(child_oid, out_entries)
            elif child_oid not in packed_raw_oids:
                packed_raw_oids.add(child_oid)
                c_type, c_body = _read_loose_obj(child_oid.hex())
                out_entries.append((child_oid, c_type, c_body))

    def _add_commit_to_group(
        c_sha: str, out_entries: list[tuple[bytes, int, bytes]]
    ) -> None:
        c_raw_oid = bytes.fromhex(c_sha)
        if c_raw_oid in packed_raw_oids:
            return
        packed_raw_oids.add(c_raw_oid)
        c_type, c_body = _read_loose_obj(c_sha)
        assert c_type == 1
        out_entries.append((c_raw_oid, 1, c_body))
        tree_hex = c_body[5:45].decode("ascii")
        _collect_tree_closure(bytes.fromhex(tree_hex), out_entries)

    for p_idx in range(32):
        group_entries: list[tuple[bytes, int, bytes]] = []
        for c_idx in range(4):
            _add_commit_to_group(mark_to_sha[p_idx * 4 + c_idx + 1], group_entries)
        _write_rfc1950_pack_and_idx_v2(pack_dir, f"pack-{p_idx:02d}", group_entries)

    # Pack 32: baseline commit (:129) + annotated tag skills-v1.2.3
    tag_obj_sha = (
        (repo / ".git" / "refs" / "tags" / "skills-v1.2.3")
        .read_text(encoding="utf-8")
        .strip()
    )
    base_tag_commit = mark_to_sha[129]
    pack32_entries: list[tuple[bytes, int, bytes]] = []
    _add_commit_to_group(base_tag_commit, pack32_entries)
    tag_raw_oid = bytes.fromhex(tag_obj_sha)
    packed_raw_oids.add(tag_raw_oid)
    t_obj_type, t_obj_body = _read_loose_obj(tag_obj_sha)
    assert t_obj_type == 4
    pack32_entries.append((tag_raw_oid, 4, t_obj_body))
    _write_rfc1950_pack_and_idx_v2(pack_dir, "pack-32", pack32_entries)

    # Pack 33: 11 side commits (:130..:140) + 12-parent octopus merge (:141)
    pack33_entries: list[tuple[bytes, int, bytes]] = []
    for m_id in range(130, 142):
        _add_commit_to_group(mark_to_sha[m_id], pack33_entries)
    _write_rfc1950_pack_and_idx_v2(pack_dir, "pack-33", pack33_entries)

    # Pack 34: 300 KiB head commit (:142)
    tip_34_sha = mark_to_sha[142]
    pack34_entries: list[tuple[bytes, int, bytes]] = []
    _add_commit_to_group(tip_34_sha, pack34_entries)
    _write_rfc1950_pack_and_idx_v2(pack_dir, "pack-34", pack34_entries)

    for bucket in list(objects_root.iterdir()):
        if len(bucket.name) == 2 and bucket.is_dir():
            shutil.rmtree(bucket)
    shutil.rmtree(repo / ".git" / "logs", ignore_errors=True)

    (repo / ".git" / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled sorted \n"
        f"{tip_34_sha} refs/heads/main\n"
        f"{tag_obj_sha} refs/tags/skills-v1.2.3\n"
        f"^{base_tag_commit}\n",
        encoding="utf-8",
    )
    (repo / ".git" / "refs" / "heads" / "main").unlink(missing_ok=True)
    (repo / ".git" / "refs" / "tags" / "skills-v1.2.3").unlink(missing_ok=True)

    fsck = subprocess.run(
        ["git", "fsck", "--full"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert fsck.returncode == 0, fsck.stderr

    idx_files = sorted(pack_dir.glob("pack-*.idx"))
    assert len(idx_files) == 35
    base_ts = time.time() - 500.0
    for idx_pos, idx_f in enumerate(idx_files):
        ts = base_ts + idx_pos * 5.0
        os.utime(idx_f, (ts, ts))
        pk_f = idx_f.with_suffix(".pack")
        os.utime(pk_f, (ts, ts))

    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin" / "plugin.json")

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    real_open = os.open
    real_pread = os.pread
    pack_opens: list[str] = []
    pack_fds: set[int] = set()
    pack_preads = 0
    pack_dir_prefix = os.fspath(pack_dir)

    def tracking_open(path, flags, mode=0o777):
        fd = real_open(path, flags, mode)
        p_str = os.fspath(path)
        if p_str.startswith(pack_dir_prefix):
            pack_opens.append(os.path.basename(p_str))
            pack_fds.add(fd)
        else:
            pack_fds.discard(fd)
        return fd

    def tracking_pread(fd: int, n: int, offset: int) -> bytes:
        nonlocal pack_preads
        if fd in pack_fds:
            pack_preads += 1
        return real_pread(fd, n, offset)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "pread", tracking_pread)

    def _run_multipack_plan():
        nonlocal pack_preads
        pack_opens.clear()
        pack_fds.clear()
        pack_preads = 0
        return weekly.plan(False)

    fast_res, elapsed_ms = _best_of_ms(_run_multipack_plan, repeats=3)
    assert elapsed_ms < 2000.0
    assert git_calls == []
    assert fast_res == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    # Lazy newest-first MRU opens ONLY the 3 newest packs (6 opens: 3 .idx + 3 .pack) out of 35 packs (70 files)!
    assert len(pack_opens) <= 8, pack_opens
    assert all(
        name.startswith(("pack-34-", "pack-33-", "pack-32-")) for name in pack_opens
    ), pack_opens
    assert pack_preads <= 12

    # Verify exact parity with forced git CLI!
    with pytest.MonkeyPatch.context() as mp_cli:
        mp_cli.setattr(weekly, "_resolve_git_dirs", lambda _root: None)
        mp_cli.setattr(weekly, "git", real_git)
        assert weekly.plan(False) == fast_res

    # Verify orphan .idx (missing .pack) fails closed in 0 os.open calls on pack_dir and falls back to git CLI!
    orphan_idx = pack_dir / "pack-99-orphan.idx"
    orphan_idx.write_bytes(b"\xfftOc\x00\x00\x00\x02" + (b"\x00" * 1064))
    try:
        pack_opens.clear()
        git_calls.clear()
        store = weekly._FastPackStore(os.fspath(repo / ".git"))
        assert store._ensure_loaded() is False
        assert pack_opens == []
        assert weekly.plan(False) == fast_res
        assert pack_opens == []
        assert len(git_calls) >= 2
    finally:
        orphan_idx.unlink()


def test_versions_multi_mb_surgical_splice_perf_and_single_key_metadata_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench_dir = tmp_path / "multi_mb_versions"
    bench_dir.mkdir()

    # Build canonical ~2.5 MiB byte templates once and reuse derived templates instead of
    # repeatedly re-serializing/parsing multi-MB manifests across sub-assertions!
    desc_pad = "x" * 170
    row_pad = "y" * 190
    plugin_entries = [
        (
            '    {\n'
            f'      "name": "neatlogs-plugin-{idx:05d}",\n'
            '      "source": ".",\n'
            f'      "description": "{desc_pad}",\n'
            '      "version": "1.0.0"\n'
            '    }'
        )
        for idx in range(8500)
    ]
    mp_initial = (
        '{\n'
        '  "name": "neatlogs",\n'
        '  "description": "Multi-MB marketplace — UTF-8 em-dash parity.",\n'
        '  "plugins": [\n'
        + ",\n".join(plugin_entries)
        + "\n  ]\n}\n"
    ).encode("utf-8")

    mp_256_initial = (
        '{\n'
        '  "name": "neatlogs",\n'
        '  "description": "256-slot surgical splice ceiling manifest — em-dash.",\n'
        '  "plugins": [\n'
        + ",\n".join(plugin_entries[:256])
        + "\n  ]\n}\n"
    ).encode("utf-8")

    matrix_entries = ",\n".join(
        f'    "entry-{idx:05d}-{row_pad}"' for idx in range(10000)
    )
    sm_initial = (
        '{\n'
        '  "name": "launch-support",\n'
        '  "channel": "stable",\n'
        '  "skills_version": "1.0.0",\n'
        '  "matrix": [\n'
        + matrix_entries
        + "\n  ]\n}\n"
    ).encode("utf-8")

    assert len(mp_initial) > 2_000_000
    assert len(sm_initial) > 2_000_000
    mp_path = bench_dir / "marketplace.json"
    sm_path = bench_dir / "support.json"
    mp_path.write_bytes(mp_initial)
    sm_path.write_bytes(sm_initial)

    monkeypatch.setitem(
        versions.VERSION_GROUPS,
        "multi_mb_test",
        {
            "marketplace.json": ("plugins", "*", "version"),
            "support.json": ("skills_version",),
        },
    )

    # 1. Verify slot_count <= 256 surgical splice gate:
    # - 8,500-slot array (> 256) returns None immediately so set_group_version uses C json.dumps!
    # - 256-slot array (<= 256) and >2 MiB single-key manifest splice directly in C bytes!
    array_doc_8500 = json.loads(mp_initial)
    for item in array_doc_8500["plugins"]:
        item["version"] = "1.0.1"
    array_doc_256 = json.loads(mp_256_initial)
    for item in array_doc_256["plugins"]:
        item["version"] = "1.0.1"
    single_doc = json.loads(sm_initial)
    single_doc["skills_version"] = "1.0.1"

    gated_8500, gate_ms = _best_of_ms(
        lambda: versions._try_surgical_splice(
            mp_initial,
            array_doc_8500,
            ("plugins", "*", "version"),
            "1.0.0",
            "1.0.1",
            8500,
            verify_full_loads=True,
        ),
        repeats=3,
    )
    assert gated_8500 is None
    assert gate_ms < 2000.0

    spliced_256, mp256_ms = _best_of_ms(
        lambda: versions._try_surgical_splice(
            mp_256_initial,
            array_doc_256,
            ("plugins", "*", "version"),
            "1.0.0",
            "1.0.1",
            256,
            verify_full_loads=True,
        ),
        repeats=3,
    )
    assert spliced_256 == mp_256_initial.replace(
        b'"version": "1.0.0"', b'"version": "1.0.1"'
    )
    assert mp256_ms < 2000.0

    spliced_sm, sm_ms = _best_of_ms(
        lambda: versions._try_surgical_splice(
            sm_initial,
            single_doc,
            ("skills_version",),
            "1.0.0",
            "1.0.1",
            1,
            verify_full_loads=True,
        ),
        repeats=3,
    )
    assert spliced_sm is not None
    assert sm_ms < 2000.0

    # 2. End-to-end set_group_version produces exact canonical bytes (< 2000.0 ms).
    expected_mp_101 = mp_initial.replace(
        b'"version": "1.0.0"', b'"version": "1.0.1"'
    )
    expected_sm_101 = sm_initial.replace(
        b'"skills_version": "1.0.0"', b'"skills_version": "1.0.1"'
    )
    payloads: dict[str, dict] = {}
    assert {
        v for _, v in versions.group_versions(bench_dir, "multi_mb_test", payloads)
    } == {"1.0.0"}
    _, set_8500_ms = _best_of_ms(
        lambda: versions.set_group_version(
            bench_dir, "multi_mb_test", "1.0.1", payloads
        ),
        repeats=1,
    )
    assert set_8500_ms < 2000.0
    assert mp_path.read_bytes() == expected_mp_101
    assert sm_path.read_bytes() == expected_sm_101

    # 3. Caller in-memory metadata mutation on >64 KiB single-key AND multi-key manifests
    # ALWAYS falls back to json.dumps cleanly without dropping caller mutations!
    mp_with_extra = (
        expected_mp_101[:-2]
        + b',\n  "count": 10,\n  "obsolete_meta": "drop-me"\n}\n'
    )
    mp_path.write_bytes(mp_with_extra)

    mut_payloads: dict[str, dict] = {}
    versions.group_versions(bench_dir, "multi_mb_test", mut_payloads)
    mut_payloads["support.json"]["channel"] = "canary"
    mut_payloads["support.json"]["extra_flag"] = True
    mut_payloads["marketplace.json"]["plugins"][0]["description"] = "updated-nested-desc"
    del mut_payloads["marketplace.json"]["obsolete_meta"]
    mut_payloads["marketplace.json"]["count"] = 1
    versions.set_group_version(bench_dir, "multi_mb_test", "1.0.2", mut_payloads)
    parsed_sm = json.loads(sm_path.read_bytes())
    assert parsed_sm["skills_version"] == "1.0.2"
    assert parsed_sm["channel"] == "canary"
    assert parsed_sm["extra_flag"] is True
    parsed_mp = json.loads(mp_path.read_bytes())
    assert parsed_mp["plugins"][0]["version"] == "1.0.2"
    assert parsed_mp["plugins"][0]["description"] == "updated-nested-desc"
    assert "obsolete_meta" not in parsed_mp
    assert parsed_mp["count"] == 1

    # Non-canonical spacing buried past byte 4,096 (>64 KiB) returns None from _try_surgical_splice
    # (tested on <=256-slot >64 KiB manifest so spacing check itself rejects!) and set_group_version canonicalizes!
    mp_256_102 = mp_256_initial.replace(
        b'"version": "1.0.0"', b'"version": "1.0.2"'
    )
    assert len(mp_256_102) > 65536
    mid_colon = mp_256_102.find(b'": "', 20_000)
    assert mid_colon > 16384
    mp_noncanonical = (
        mp_256_102[:mid_colon] + b'":  "' + mp_256_102[mid_colon + 4 :]
    )
    mp_path.write_bytes(mp_noncanonical)
    sm_path.write_bytes(
        expected_sm_101.replace(
            b'"skills_version": "1.0.1"', b'"skills_version": "1.0.2"'
        )
    )
    expected_256_103_doc = json.loads(mp_noncanonical)
    for item in expected_256_103_doc["plugins"]:
        item["version"] = "1.0.3"
    assert (
        versions._try_surgical_splice(
            mp_noncanonical,
            expected_256_103_doc,
            ("plugins", "*", "version"),
            "1.0.2",
            "1.0.3",
            len(expected_256_103_doc["plugins"]),
            verify_full_loads=True,
        )
        is None
    )
    versions.set_group_version(bench_dir, "multi_mb_test", "1.0.3")
    assert mp_path.read_bytes() == mp_256_initial.replace(
        b'"version": "1.0.0"', b'"version": "1.0.3"'
    )

    # 4. Malformed JSON syntax in >2 MiB manifest ALWAYS raises JSONDecodeError on group_versions / --check!
    sm_path.write_bytes(sm_path.read_bytes()[:-16] + b"BROKEN_JSON\n}\n")
    with pytest.raises(json.JSONDecodeError):
        versions.group_versions(bench_dir, "multi_mb_test")
    assert (
        versions.main(["--check", "--group", "multi_mb_test", "--root", str(bench_dir)])
        == 1
    )


def test_versions_read_bytes_and_mode_preserves_every_byte_on_short_read_and_post_fstat_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat as stat_mod
    import versions

    sample = (
        json.dumps({"version": "1.2.3", "notes": "A" * 120}, indent=2) + "\n"
    ).encode("utf-8")
    target = tmp_path / "plugin.json"
    target.write_bytes(sample)

    real_read = os.read
    real_fstat = os.fstat

    # 1. Short initial os.read returning < size bytes (e.g. signal/pipe/chunked filesystem).
    calls_short = 0

    def short_os_read(fd: int, n: int) -> bytes:
        nonlocal calls_short
        calls_short += 1
        if calls_short == 1:
            return real_read(fd, 17)
        return real_read(fd, min(n, 29))

    with pytest.MonkeyPatch.context() as mp1:
        mp1.setattr(os, "read", short_os_read)
        got_bytes, got_mode = versions._read_bytes_and_mode(target)
    assert got_bytes == sample
    assert got_mode == stat_mod.S_IMODE(os.lstat(target).st_mode)

    # 2. Post-fstat file growth: fstat reports smaller `size` (40) while file actually has `len(sample)` bytes,
    # and initial `os.read(fd, size + 1)` returns exactly `size` (40) bytes so `extra = os.read(fd, 1)` is non-empty!
    class _ShrunkStat:
        def __init__(self, st: os.stat_result, fake_size: int) -> None:
            self.st_size = fake_size
            self.st_mode = st.st_mode

    calls_grow = 0

    def grow_fstat(fd: int):
        return _ShrunkStat(real_fstat(fd), 40)

    def grow_os_read(fd: int, n: int) -> bytes:
        nonlocal calls_grow
        calls_grow += 1
        if calls_grow == 1:
            assert n == 41
            return real_read(fd, 40)
        return real_read(fd, n)

    with pytest.MonkeyPatch.context() as mp2:
        mp2.setattr(os, "fstat", grow_fstat)
        mp2.setattr(os, "read", grow_os_read)
        grown_bytes, _ = versions._read_bytes_and_mode(target)
    assert grown_bytes == sample
    assert json.loads(grown_bytes)["notes"] == "A" * 120


def test_commit_graph_v1_1500_merge_dag_diverged_stale_paint_clock_skew_and_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_tpl = tmp_path / "empty_tpl"
    empty_tpl.mkdir()
    repo = tmp_path / "cg_1500_repo"
    repo.mkdir()

    subprocess.run(
        ["git", "init", "--quiet", f"--template={empty_tpl}", "-b", "main"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    _write_version_group_files(repo, version="1.2.3")
    base_payloads = _version_group_payloads("1.2.3")

    def _ident_at(ts_sec: int) -> bytes:
        return f"Release Test <release-test@example.invalid> {ts_sec} +0000".encode(
            "ascii"
        )

    base_ts = 1_700_000_000
    stream: list[bytes] = [
        _fi_commit("refs/heads/main", 1, "initial 1.2.3", base_payloads),
    ]
    prev_mark = 1
    next_mark = 2
    tag_base_mark = 1
    early_div_base_mark = 1
    late_div_base_mark = 1

    # Build a 1,500-commit DAG including 2-parent merges, a 4-parent octopus merge
    # (exercising CGPH `EDGE` chunk!), and -300s severe committer clock skew!
    for step in range(2, 1501):
        ts_val = base_ts - 300 if (step % 17 == 0) else base_ts + step
        ident_b = _ident_at(ts_val)
        pl = f"VALUE = {step}\n".encode("ascii")
        if step == 300:
            # 4-parent octopus merge to exercise commit-graph `EDGE` extra-parent list.
            octo_sides: list[int] = []
            for s_i in range(3):
                sm = next_mark
                next_mark += 1
                octo_sides.append(sm)
                s_pl = f"OCTO_SIDE = {s_i}\n".encode("ascii")
                stream.append(
                    f"commit refs/heads/_side\nmark :{sm}\nauthor ".encode("ascii")
                    + ident_b
                    + b"\ncommitter "
                    + ident_b
                    + f"\ndata 4\nocto\nfrom :{prev_mark - s_i - 1}\n".encode("ascii")
                    + f"M 100644 inline scripts/octo_{s_i}.py\ndata {len(s_pl)}\n".encode(
                        "ascii"
                    )
                    + s_pl
                    + b"\n"
                )
            mm = next_mark
            next_mark += 1
            merges_b = b"".join(f"merge :{sm}\n".encode("ascii") for sm in octo_sides)
            stream.append(
                f"commit refs/heads/main\nmark :{mm}\nauthor ".encode("ascii")
                + ident_b
                + b"\ncommitter "
                + ident_b
                + f"\ndata 7\noctopus\nfrom :{prev_mark}\n".encode("ascii")
                + merges_b
                + f"M 100644 inline scripts/tool.py\ndata {len(pl)}\n".encode("ascii")
                + pl
                + b"\n"
            )
            prev_mark = mm
        elif step % 15 == 0 and step > 25:
            sm = next_mark
            next_mark += 1
            stream.append(
                f"commit refs/heads/_side\nmark :{sm}\nauthor ".encode("ascii")
                + ident_b
                + b"\ncommitter "
                + ident_b
                + f"\ndata 4\nside\nfrom :{prev_mark - 3}\n".encode("ascii")
                + f"M 100644 inline scripts/side.py\ndata {len(pl)}\n".encode("ascii")
                + pl
                + b"\n"
            )
            mm = next_mark
            next_mark += 1
            stream.append(
                f"commit refs/heads/main\nmark :{mm}\nauthor ".encode("ascii")
                + ident_b
                + b"\ncommitter "
                + ident_b
                + f"\ndata 5\nmerge\nfrom :{prev_mark}\nmerge :{sm}\n".encode("ascii")
                + f"M 100644 inline scripts/tool.py\ndata {len(pl)}\n".encode("ascii")
                + pl
                + b"\n"
            )
            prev_mark = mm
        else:
            cm = next_mark
            next_mark += 1
            stream.append(
                f"commit refs/heads/main\nmark :{cm}\nauthor ".encode("ascii")
                + ident_b
                + b"\ncommitter "
                + ident_b
                + f"\ndata 4\nstep\nfrom :{prev_mark}\n".encode("ascii")
                + f"M 100644 inline scripts/tool.py\ndata {len(pl)}\n".encode("ascii")
                + pl
                + b"\n"
            )
            prev_mark = cm

        if step == 20:
            early_div_base_mark = prev_mark
        elif step == 40:
            tag_base_mark = prev_mark
        elif step == 1492:
            late_div_base_mark = prev_mark

    # Annotated baseline tag skills-v1.2.3 near commit #40 (so HEAD is >1,450 commits ahead!).
    stream.append(_fi_tag("skills-v1.2.3", tag_base_mark, "Skills 1.2.3"))

    # Diverged commit A (low topological generation, branched off commit #20 BEFORE skills-v1.2.3,
    # and with +300s future clock skew; NOT an ancestor of HEAD!).
    div_low_mark = next_mark
    next_mark += 1
    ident_plus = _ident_at(base_ts + 5000)
    stream.append(
        f"commit refs/heads/_div_low\nmark :{div_low_mark}\nauthor ".encode("ascii")
        + ident_plus
        + b"\ncommitter "
        + ident_plus
        + f"\ndata 7\ndiv_low\nfrom :{early_div_base_mark}\n".encode("ascii")
        + b"M 100644 inline scripts/div_low.py\ndata 6\nD = 1\n\n"
    )

    # Diverged chain B (higher topological generation than HEAD, 12 commits off commit #1492).
    div_hi_prev = late_div_base_mark
    for d_step in range(12):
        dm = next_mark
        next_mark += 1
        d_pl = f"DH = {d_step}\n".encode("ascii")
        stream.append(
            f"commit refs/heads/_div_hi\nmark :{dm}\nauthor ".encode("ascii")
            + _ident_at(base_ts - 300)
            + b"\ncommitter "
            + _ident_at(base_ts - 300)
            + f"\ndata 6\ndiv_hi\nfrom :{div_hi_prev}\n".encode("ascii")
            + f"M 100644 inline scripts/div_hi.py\ndata {len(d_pl)}\n".encode("ascii")
            + d_pl
            + b"\n"
        )
        div_hi_prev = dm

    # Skewed merge commit: first parent is `_div_low` (NOT descended from skills-v1.2.3, +5000s),
    # second parent is a `-300s` clock-skewed descendant of `skills-v1.2.3` touching `README.md`!
    skew_anc_mark = next_mark
    next_mark += 1
    ident_minus_300 = _ident_at(base_ts - 300)
    stream.append(
        f"commit refs/heads/_skew_child\nmark :{skew_anc_mark}\nauthor ".encode("ascii")
        + ident_minus_300
        + b"\ncommitter "
        + ident_minus_300
        + f"\ndata 9\nskewchild\nfrom :{tag_base_mark}\n".encode("ascii")
        + b"M 100644 inline README.md\ndata 21\n# Skewed README bump\n\n"
    )
    skew_merge_mark = next_mark
    next_mark += 1
    stream.append(
        f"commit refs/heads/_skew_head\nmark :{skew_merge_mark}\nauthor ".encode("ascii")
        + ident_minus_300
        + b"\ncommitter "
        + ident_minus_300
        + f"\ndata 9\nskewmerge\nfrom :{div_low_mark}\nmerge :{skew_anc_mark}\n".encode(
            "ascii"
        )
        + b"M 100644 inline README.md\ndata 21\n# Skewed README bump\n\n"
        + b"M 100644 inline scripts/skew.py\ndata 6\nS = 1\n\n"
    )

    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=b"".join(stream),
        capture_output=True,
        check=True,
        timeout=30,
    )

    heads_dir = repo / ".git" / "refs" / "heads"
    tags_dir = repo / ".git" / "refs" / "tags"
    main_tip_sha = (heads_dir / "main").read_text(encoding="utf-8").strip()
    div_low_sha = (heads_dir / "_div_low").read_text(encoding="utf-8").strip()
    div_hi_sha = (heads_dir / "_div_hi").read_text(encoding="utf-8").strip()
    skew_head_sha = (heads_dir / "_skew_head").read_text(encoding="utf-8").strip()
    (heads_dir / "_side").unlink(missing_ok=True)
    (heads_dir / "_skew_child").unlink(missing_ok=True)

    # Keep temporary refs during repack + commit-graph write so all branches enter `.pack` & `commit-graph`,
    # then remove helper branch refs.
    subprocess.run(
        ["git", "pack-refs", "--all"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "repack", "-a", "-d", "-q"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "commit-graph", "write", "--reachable"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    cg_path = repo / ".git" / "objects" / "info" / "commit-graph"
    assert cg_path.is_file()
    orig_cg_bytes = cg_path.read_bytes()
    cg_obj = weekly._load_commit_graph_v1(os.fspath(repo / ".git"))
    assert cg_obj is not None and cg_obj.total >= 1500
    assert cg_obj.edge_end > cg_obj.edge_start  # 4-parent octopus EDGE chunk verified!

    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin" / "plugin.json")

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    def _forced_cli_outcome():
        with pytest.MonkeyPatch.context() as mp_cli:
            mp_cli.setattr(weekly, "_resolve_git_dirs", lambda _root: None)
            mp_cli.setattr(weekly, "git", real_git)
            try:
                return ("ok", weekly.plan(False))
            except ValueError as exc:
                return ("err", str(exc))

    # 1. 1,500-commit merge DAG WITH `commit-graph`: 0 git spawns, exact CLI parity, < 2000.0 ms!
    res_cg, cg_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert git_calls == []
    assert cg_ms < 2000.0
    assert ("ok", res_cg) == _forced_cli_outcome()
    assert res_cg == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }

    # 2. `-300s` clock-skewed crisscross merge (`first-parent` NOT descended from tag, `second-parent`
    # descended from tag with `-300s` committer timestamp): exact parity WITH and WITHOUT `commit-graph`!
    (heads_dir / "main").write_text(f"{skew_head_sha}\n", encoding="utf-8")
    expected_skew = _forced_cli_outcome()
    assert expected_skew == (
        "ok",
        {
            "action": "publish",
            "version": "1.2.4",
            "bump": True,
            "commit": True,
            "baseline": "skills-v1.2.3",
        },
    )
    git_calls.clear()
    assert ("ok", weekly.plan(False)) == expected_skew
    assert git_calls == []

    cg_path.unlink()
    assert ("ok", weekly.plan(False)) == expected_skew
    assert git_calls == []
    cg_path.write_bytes(orig_cg_bytes)
    (heads_dir / "main").write_text(f"{main_tip_sha}\n", encoding="utf-8")

    # 3. Diverged non-ancestor `skills-v2.0.0` tags (both `h_gen < t_gen` O(1) generation reject
    # AND `h_gen > t_gen` low-generation side branch!) WITH and WITHOUT `commit-graph`: 0 spawns!
    for div_sha in (div_hi_sha, div_low_sha):
        (tags_dir / "skills-v2.0.0").write_text(f"{div_sha}\n", encoding="utf-8")
        cli_expected = _forced_cli_outcome()
        assert cli_expected[0] == "err"

        # 3a. With `commit-graph`:
        git_calls.clear()

        def _run_div_cg():
            with pytest.raises(ValueError) as exc_info:
                weekly.plan(False)
            return str(exc_info.value)

        err_cg, div_cg_ms = _best_of_ms(_run_div_cg, repeats=3)
        assert err_cg == cli_expected[1]
        assert git_calls == []
        assert div_cg_ms < 2000.0

        # 3b. Without `commit-graph` (Bidirectional `FROM_TAG` DAG Stale-Painting across 1,500 packed commits!):
        cg_path.unlink()
        git_calls.clear()
        err_nocg, div_nocg_ms = _best_of_ms(_run_div_cg, repeats=3)
        assert err_nocg == cli_expected[1]
        assert git_calls == []
        assert div_nocg_ms < 2000.0
        cg_path.write_bytes(orig_cg_bytes)

    (tags_dir / "skills-v2.0.0").unlink()

    # 4. Corrupt `commit-graph` (bad magic, truncation, and mid-file bit-flip breaking SHA-1 trailer)
    # all return `None` fail-closed from `_load_commit_graph_v1` and fall back cleanly!
    mut_mid = bytearray(orig_cg_bytes)
    mut_mid[len(mut_mid) // 2] ^= 0xFF
    for corrupt_bytes in (
        b"BAD!" + orig_cg_bytes[4:],
        orig_cg_bytes[:-12],
        bytes(mut_mid),
    ):
        cg_path.write_bytes(corrupt_bytes)
        assert weekly._load_commit_graph_v1(os.fspath(repo / ".git")) is None
        git_calls.clear()
        assert weekly.plan(False) == res_cg
        assert git_calls == []
    cg_path.write_bytes(orig_cg_bytes)

    # 5. Brand-new loose commits layered ABOVE `commit-graph` (`HEAD` absent from `commit-graph`,
    # merging a loose non-ancestor side commit with `main_tip_sha` which IS in `commit-graph`): 0 spawns!
    tip_meta = weekly._load_commit_graph_v1(
        os.fspath(repo / ".git")
    ).commit_meta_by_oid(main_tip_sha)
    assert tip_meta is not None
    tip_tree_oid = tip_meta[0]
    loose_above = _write_loose_git_object(
        repo / ".git",
        b"commit",
        f"tree {tip_tree_oid}\nparent {div_low_sha}\nparent {main_tip_sha}\nauthor ".encode(
            "ascii"
        )
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + b"\n\nnew loose merge commit above commit-graph\n",
    )
    assert (
        weekly._load_commit_graph_v1(os.fspath(repo / ".git")).lookup_oid(loose_above)
        == -1
    )
    (heads_dir / "main").write_text(f"{loose_above}\n", encoding="utf-8")
    git_calls.clear()
    res_loose_above, loose_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert git_calls == []
    assert loose_ms < 2000.0
    assert ("ok", res_loose_above) == _forced_cli_outcome()


def test_recursive_merkle_path_trie_nested_release_paths_zero_spawn_and_cli_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify path-trie eligibility rejects empty, absolute, trailing-slash, traversal, and glob pathspecs.
    assert weekly._can_fast_diff_release_paths(
        ("skills/neatlogs-py", ".claude-plugin/plugin.json", "README.md")
    )
    for rejected in (
        (),
        ("",),
        ("/skills/neatlogs-py",),
        ("skills/neatlogs-py/",),
        ("skills//neatlogs-py",),
        ("./skills/neatlogs-py",),
        ("skills/./neatlogs-py",),
        ("skills/../contracts",),
        ("skills/neatlogs-*",),
        (":(exclude)skills/neatlogs-py",),
        ("skills\\neatlogs-py",),
    ):
        assert not weekly._can_fast_diff_release_paths(rejected), rejected

    empty_tpl = tmp_path / "empty_tpl"
    empty_tpl.mkdir()
    repo = tmp_path / "nested_trie_repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", f"--template={empty_tpl}", "-b", "main"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )

    # Baseline commit WITHOUT any `skills/` directory at all (`skills` absent in baseline tag!).
    base_no_skills = {
        k: v
        for k, v in _version_group_payloads("1.2.3").items()
        if not k.startswith("skills/")
    }
    py_md = b"---\nname: neatlogs-py\ndescription: Py skill.\n---\n# Py\n"
    ts_md = b"---\nname: neatlogs-ts\ndescription: TS skill.\n---\n# TS\n"
    updated_plugin_json = (
        json.dumps(
            {
                "name": "neatlogs",
                "description": "Updated plugin description.",
                "version": "1.2.3",
                "skills": "./skills",
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    updated_mp_json = (
        json.dumps(
            {
                "name": "neatlogs",
                "description": "Updated sibling marketplace only.",
                "plugins": [
                    {"name": "neatlogs-skills", "source": ".", "version": "1.2.3"}
                ],
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")

    stream = b"".join(
        [
            # Mark 1: baseline v1.2.3 with NO `skills/` directory at all.
            _fi_commit("refs/heads/main", 1, "base without skills dir", base_no_skills),
            _fi_tag("skills-v1.2.3", 1, "Skills 1.2.3"),
            # Mark 2: newly add `skills/` containing ONLY sibling `skills/neatlogs-ts` -> skip!
            _fi_commit(
                "refs/heads/_c_new_skills_ts_only",
                2,
                "feat: add skills dir with neatlogs-ts only",
                {"skills/neatlogs-ts/SKILL.md": ts_md},
                from_mark=1,
            ),
            # Mark 3: newly add `skills/` containing watched `skills/neatlogs-py` -> publish!
            _fi_commit(
                "refs/heads/_c_new_skills_with_py",
                3,
                "feat: add neatlogs-py",
                {"skills/neatlogs-py/SKILL.md": py_md},
                from_mark=2,
            ),
            # Mark 4: baseline v1.2.4 where BOTH `skills/neatlogs-py` and `skills/neatlogs-ts` exist.
            _fi_commit(
                "refs/heads/_c_both_base",
                4,
                "release 1.2.4",
                {
                    **_version_group_payloads("1.2.4"),
                    "skills/neatlogs-py/SKILL.md": py_md,
                    "skills/neatlogs-ts/SKILL.md": ts_md,
                },
                from_mark=3,
            ),
            # Mark 5: modify ONLY sibling `skills/neatlogs-ts` + `.claude-plugin/marketplace.json` -> skip!
            _fi_commit(
                "refs/heads/_c_sibling_only",
                5,
                "feat: update neatlogs-ts and marketplace only",
                {
                    "skills/neatlogs-ts/SKILL.md": ts_md + b"\nMore TS docs\n",
                    ".claude-plugin/marketplace.json": (
                        updated_mp_json.replace(b'"1.2.3"', b'"1.2.4"')
                    ),
                },
                from_mark=4,
            ),
            # Mark 6: modify watched `skills/neatlogs-py` -> publish!
            _fi_commit(
                "refs/heads/_c_watched_py",
                6,
                "feat: update neatlogs-py",
                {"skills/neatlogs-py/SKILL.md": py_md + b"\nMore Py docs\n"},
                from_mark=4,
            ),
            # Mark 7: modify watched `.claude-plugin/plugin.json` -> publish!
            _fi_commit(
                "refs/heads/_c_watched_plugin_json",
                7,
                "feat: update plugin.json metadata",
                {
                    ".claude-plugin/plugin.json": (
                        updated_plugin_json.replace(b'"1.2.3"', b'"1.2.4"')
                    )
                },
                from_mark=4,
            ),
            # Mark 8: baseline where `skills` was a regular file `100644`, followed by mark 9 turning `skills` into a dir!
            _fi_commit(
                "refs/heads/_c_file_skills_base",
                8,
                "skills as regular file",
                {**base_no_skills, "skills": b"plain file\n"},
            ),
        ]
    )
    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=stream,
        capture_output=True,
        check=True,
        timeout=30,
    )

    heads = repo / ".git" / "refs" / "heads"
    tags = repo / ".git" / "refs" / "tags"
    shas = {
        p.name: p.read_text(encoding="utf-8").strip()
        for p in heads.iterdir()
        if p.is_file()
    }
    subprocess.run(
        ["git", "repack", "-a", "-d", "-q"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )

    nested_paths = ("skills/neatlogs-py", ".claude-plugin/plugin.json")
    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin" / "plugin.json")
    monkeypatch.setattr(weekly, "RELEASE_PATHS", nested_paths)

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    def _cli_plan() -> dict:
        with pytest.MonkeyPatch.context() as mp_cli:
            mp_cli.setattr(weekly, "_resolve_git_dirs", lambda _root: None)
            mp_cli.setattr(weekly, "git", real_git)
            return weekly.plan(False)

    # Case A: Newly added `skills/` dir containing ONLY `skills/neatlogs-ts` -> action == "skip" (0 spawns)!
    _write_version_group_files(repo, version="1.2.3")
    (heads / "main").write_text(f"{shas['_c_new_skills_ts_only']}\n", encoding="utf-8")
    git_calls.clear()
    res_a, ms_a = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert git_calls == []
    assert ms_a < 2000.0
    assert res_a == _cli_plan()
    assert res_a["action"] == "skip"

    # Case B: Newly added `skills/` dir containing `skills/neatlogs-py` -> action == "publish" (0 spawns)!
    (heads / "main").write_text(f"{shas['_c_new_skills_with_py']}\n", encoding="utf-8")
    git_calls.clear()
    res_b = weekly.plan(False)
    assert git_calls == []
    assert res_b == _cli_plan()
    assert res_b["action"] == "publish"

    # Advance baseline tag to skills-v1.2.4 (`_c_both_base`).
    (tags / "skills-v1.2.4").write_text(f"{shas['_c_both_base']}\n", encoding="utf-8")
    _write_version_group_files(repo, version="1.2.4")

    # Case C: Changed sibling `skills/neatlogs-ts` and `.claude-plugin/marketplace.json` -> action == "skip" (0 spawns)!
    (heads / "main").write_text(f"{shas['_c_sibling_only']}\n", encoding="utf-8")
    git_calls.clear()
    res_c, ms_c = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert git_calls == []
    assert ms_c < 2000.0
    assert res_c == _cli_plan()
    assert res_c["action"] == "skip"

    # Case D: Changed watched `skills/neatlogs-py` -> action == "publish" (0 spawns)!
    (heads / "main").write_text(f"{shas['_c_watched_py']}\n", encoding="utf-8")
    git_calls.clear()
    res_d = weekly.plan(False)
    assert git_calls == []
    assert res_d == _cli_plan()
    assert res_d["action"] == "publish"

    # Case E: Changed watched `.claude-plugin/plugin.json` -> action == "publish" (0 spawns)!
    (heads / "main").write_text(
        f"{shas['_c_watched_plugin_json']}\n", encoding="utf-8"
    )
    git_calls.clear()
    res_e = weekly.plan(False)
    assert git_calls == []
    assert res_e == _cli_plan()
    assert res_e["action"] == "publish"

    # Case F: Non-tree regular file `skills` (`100644`) turning into directory `skills/` (`40000`)
    # at intermediate trie node cleanly delegates to `git diff-tree -r --quiet` with `-r`!
    (tags / "skills-v1.2.4").unlink()
    _write_version_group_files(repo, version="1.2.3")
    (tags / "skills-v1.2.3").write_text(
        f"{shas['_c_file_skills_base']}\n", encoding="utf-8"
    )
    file_to_dir_commit = _write_loose_git_object(
        repo / ".git",
        b"commit",
        f"tree {weekly._peel_oid_to_commit(os.fspath(repo / '.git'), shas['_c_new_skills_ts_only'], pack_store=weekly._FastPackStore(os.fspath(repo / '.git')))[1][0]}\n"
        f"parent {shas['_c_file_skills_base']}\nauthor ".encode("ascii")
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + b"\n\nreplace file skills with dir skills/neatlogs-ts\n",
    )
    (heads / "main").write_text(f"{file_to_dir_commit}\n", encoding="utf-8")
    git_calls.clear()
    res_f = weekly.plan(False)
    assert res_f == _cli_plan()
    assert res_f["action"] == "skip"
    assert len(git_calls) == 1 and git_calls[0][:3] == ("diff-tree", "-r", "--quiet")


def test_versions_wave7_multi_top_array_tail_single_parse_and_mid_file_corruption_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vdir = tmp_path / "w7_versions"
    vdir.mkdir()

    mp_doc = {
        "name": "neatlogs",
        "plugins": [
            {
                "name": f"plugin-{idx:04d}",
                "description": "p" * 160,
                "version": "1.0.0",
            }
            for idx in range(600)
        ],
        "bundles": [{"name": "bundle-a", "version": "9.9.9"}],
        "categories": [{"name": "cat-a", "version": "8.8.8"}],
    }
    sm_doc = {
        "name": "launch-support",
        "skills_version": "1.0.0",
        "matrix": [f"row-{idx:04d}-" + ("m" * 160) for idx in range(700)],
    }

    mp_path = vdir / "marketplace.json"
    sm_path = vdir / "support.json"
    mp_raw = (json.dumps(mp_doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    sm_raw = (json.dumps(sm_doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    assert len(mp_raw) > 65536 and len(sm_raw) > 65536
    mp_path.write_bytes(mp_raw)
    sm_path.write_bytes(sm_raw)

    monkeypatch.setitem(
        versions.VERSION_GROUPS,
        "w7_grp",
        {
            "marketplace.json": ("plugins", "*", "version"),
            "support.json": ("skills_version",),
        },
    )

    # 1. Disk-only `set_group_version` (`payloads=None`) on >64 KiB multi-top-array JSON:
    # trailing `"bundles"` (`9.9.9`) and `"categories"` (`8.8.8`) stay untouched & bytes are canonical!
    _, bump_ms = _best_of_ms(
        lambda: versions.set_group_version(vdir, "w7_grp", "1.0.1"),
        repeats=3,
    )
    assert bump_ms < 2000.0
    for item in mp_doc["plugins"]:
        item["version"] = "1.0.1"
    sm_doc["skills_version"] = "1.0.1"
    assert mp_path.read_bytes() == (
        json.dumps(mp_doc, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    assert sm_path.read_bytes() == (
        json.dumps(sm_doc, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")

    # 2. Mid-file JSON syntax corruption in EITHER `mp_path` or `sm_path` ALWAYS raises
    # `json.JSONDecodeError` across `set_group_version` (both bump AND same-version no-op!) and `group_versions`!
    good_mp = mp_path.read_bytes()
    good_sm = sm_path.read_bytes()

    mid_mp = good_mp.index(b"\n", len(good_mp) // 2) + 1
    mp_path.write_bytes(good_mp[:mid_mp] + b"<<<CORRUPT_SYNTAX>>>\n" + good_mp[mid_mp:])
    with pytest.raises(json.JSONDecodeError):
        versions.set_group_version(vdir, "w7_grp", "1.0.2")
    with pytest.raises(json.JSONDecodeError):
        versions.set_group_version(vdir, "w7_grp", "1.0.1")
    with pytest.raises(json.JSONDecodeError):
        versions.group_versions(vdir, "w7_grp")
    mp_path.write_bytes(good_mp)

    mid_sm = good_sm.index(b"\n", len(good_sm) // 2) + 1
    sm_path.write_bytes(good_sm[:mid_sm] + b"<<<CORRUPT_SYNTAX>>>\n" + good_sm[mid_sm:])
    with pytest.raises(json.JSONDecodeError):
        versions.set_group_version(vdir, "w7_grp", "1.0.2")
    with pytest.raises(json.JSONDecodeError):
        versions.set_group_version(vdir, "w7_grp", "1.0.1")
    with pytest.raises(json.JSONDecodeError):
        versions.group_versions(vdir, "w7_grp")
    sm_path.write_bytes(good_sm)

    # 3. Deceptive >64 KiB non-canonical multi-key line + 6-space nested `"version": "1.0.1"`
    # rejects algebraic splice and canonicalizes via json.dumps without touching nested `"version"`!
    tricky_bytes = (
        b'{\n  "name": "neatlogs",\n  "plugins": [\n'
        b'    {\n      "name": "p0", "version": "1.0.1",\n'
        b'      "nested": {\n      "version": "1.0.1"\n      },\n'
        + b'      "pad": "'
        + (b"x" * 70_000)
        + b'"\n    }\n  ]\n}\n'
    )
    assert len(tricky_bytes) > 65536
    mp_path.write_bytes(tricky_bytes)
    versions.set_group_version(vdir, "w7_grp", "1.0.5")
    parsed_tricky = json.loads(mp_path.read_bytes())
    assert parsed_tricky["plugins"][0]["version"] == "1.0.5"
    assert parsed_tricky["plugins"][0]["nested"]["version"] == "1.0.1"


def test_packed_only_refs_replace_without_loose_dir_falls_back_to_git_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import subprocess

    repo = tmp_path / "packed_replace_repo"
    repo.mkdir()
    _write_version_group_files(repo, version="1.0.0")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Release Test"],
        capture_output=True,
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "init v1.0.0"],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "tag", "skills-v1.0.0"],
        capture_output=True,
        check=True,
    )
    tag_tree = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "skills-v1.0.0^{tree}"],
        text=True,
    ).strip()

    # Commit a change to skills/, then replace HEAD's root tree object with tag_tree via `git replace`
    # so `git diff-tree` sees zero changes under active object replacement, and pack+prune refs!
    skill_md = repo / "skills" / "demo" / "SKILL.md"
    skill_md.parent.mkdir(parents=True, exist_ok=True)
    skill_md.write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "touch skills"],
        capture_output=True,
        check=True,
    )
    head_tree = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True
    ).strip()
    subprocess.run(
        ["git", "-C", str(repo), "replace", head_tree, tag_tree],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "pack-refs", "--all", "--prune"],
        capture_output=True,
        check=True,
    )
    loose_replace_dir = repo / ".git" / "refs" / "replace"
    if loose_replace_dir.exists():
        shutil.rmtree(loose_replace_dir)
    assert not loose_replace_dir.exists()
    assert b" refs/replace/" in (repo / ".git" / "packed-refs").read_bytes()

    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin" / "plugin.json")
    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def tracking_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", tracking_git)
    res = weekly.plan(False)
    assert git_calls, "packed refs/replace/ must fall back to git CLI"
    assert res["action"] == "skip"


def _build_synthetic_cgph_layer_bytes(
    layer_idx: int,
    base_oids_raw: bytes,
    commits: list[tuple[bytes, bytes, tuple[int, ...], int]],
) -> tuple[bytes, str]:
    """Build a valid SHA-1-verified `CGPH` v1 split or monolithic commit-graph layer."""
    import struct

    counts = [0] * 256
    oidl = bytearray()
    cdat = bytearray()
    edge_words: list[int] = []

    for idx_in_layer, (raw_oid, tree_oid, parents, gen) in enumerate(commits):
        counts[raw_oid[0]] += 1
        oidl.extend(raw_oid)
        if not parents:
            p1 = 0x70000000
            p2 = 0x70000000
        elif len(parents) == 1:
            p1 = parents[0]
            p2 = 0x70000000
        elif len(parents) == 2:
            p1 = parents[0]
            p2 = parents[1]
        else:
            p1 = parents[0]
            p2 = 0x80000000 | len(edge_words)
            for extra_p in parents[1:-1]:
                edge_words.append(extra_p)
            edge_words.append(0x80000000 | parents[-1])
        gen_word = gen << 2
        cdat.extend(tree_oid)
        cdat.extend(
            struct.pack(">4I", p1, p2, gen_word, 1_700_000_000 + idx_in_layer)
        )

    oidf = bytearray()
    running = 0
    for c in counts:
        running += c
        oidf.extend(running.to_bytes(4, "big"))

    chunk_items: list[tuple[bytes, bytes]] = []
    if layer_idx > 0:
        assert len(base_oids_raw) == layer_idx * 20
        chunk_items.append((b"BASE", base_oids_raw))
    chunk_items.append((b"OIDF", bytes(oidf)))
    chunk_items.append((b"OIDL", bytes(oidl)))
    chunk_items.append((b"CDAT", bytes(cdat)))
    if edge_words:
        chunk_items.append(
            (b"EDGE", b"".join(w.to_bytes(4, "big") for w in edge_words))
        )

    num_chunks = len(chunk_items)
    buf = bytearray(b"CGPH" + bytes([1, 1, num_chunks, layer_idx]))
    cur_off = 8 + (num_chunks + 1) * 12
    for cid, payload in chunk_items:
        buf.extend(cid)
        buf.extend(struct.pack(">Q", cur_off))
        cur_off += len(payload)
    buf.extend(b"\x00\x00\x00\x00")
    buf.extend(struct.pack(">Q", cur_off))
    for _cid, payload in chunk_items:
        buf.extend(payload)

    trailer = hashlib.sha1(buf).digest()
    buf.extend(trailer)
    return bytes(buf), trailer.hex()


def test_split_commit_graph_chain_66k_edge_octopus_and_corrupt_base_trailer_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part 1: Genuine Git 3-layer split `commit-graph-chain` (`git commit-graph write --split=no-merge`)
    # with cross-layer 2-parent & 4-parent EDGE octopus merges + adversarial corruption controls!
    empty_tpl = tmp_path / "empty_tpl"
    empty_tpl.mkdir()
    repo = tmp_path / "split_cg_repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", f"--template={empty_tpl}", "-b", "main"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    _write_version_group_files(repo, version="1.2.3")

    # Layer 0: initial release + tag skills-v1.2.3 + diverged branch + 150 commits
    l0_parts = [
        _fi_commit("refs/heads/main", 1, "init 1.2.3", _version_group_payloads("1.2.3")),
        _fi_tag("skills-v1.2.3", 1, "Skills 1.2.3"),
        _fi_commit(
            "refs/heads/_diverged",
            2,
            "diverged 2.0.0",
            _version_group_payloads("2.0.0"),
            from_mark=1,
        ),
    ]
    prev_m = 1
    for i in range(3, 153):
        l0_parts.append(
            _fi_commit(
                "refs/heads/main",
                i,
                f"l0 commit {i}",
                {"scripts/tool.py": f"VALUE = {i}\n".encode("ascii")},
                from_mark=prev_m,
            )
        )
        prev_m = i
    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=b"".join(l0_parts),
        capture_output=True,
        check=True,
        timeout=30,
    )
    l0_tip = (repo / ".git/refs/heads/main").read_text(encoding="utf-8").strip()
    div_sha = (repo / ".git/refs/heads/_diverged").read_text(encoding="utf-8").strip()
    subprocess.run(
        ["git", "repack", "-a", "-d", "-q"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "commit-graph", "write", "--reachable", "--split=no-merge"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )

    # Layer 1: 120 commits building on Layer 0 + side branches for cross-layer octopus merge
    l1_parts: list[bytes] = []
    for s_i in range(1, 4):
        s_msg = f"side {s_i}".encode("ascii")
        s_pl = f"X = {s_i}\n".encode("ascii")
        l1_parts.append(
            f"commit refs/heads/_octo_{s_i}\nmark :{s_i}\nauthor ".encode("ascii")
            + _FAST_IMPORT_IDENT
            + b"\ncommitter "
            + _FAST_IMPORT_IDENT
            + f"\ndata {len(s_msg)}\n".encode("ascii")
            + s_msg
            + f"\nfrom {l0_tip}\n".encode("ascii")
            + f"M 100644 inline scripts/s_{s_i}.py\ndata {len(s_pl)}\n".encode("ascii")
            + s_pl
            + b"\n"
        )
    for step in range(10, 130):
        from_line = (
            f"from {l0_tip}\n".encode("ascii")
            if step == 10
            else f"from :{step - 1}\n".encode("ascii")
        )
        m_msg = f"l1 {step}".encode("ascii")
        pl = f"VALUE = {1000 + step}\n".encode("ascii")
        l1_parts.append(
            f"commit refs/heads/main\nmark :{step}\nauthor ".encode("ascii")
            + _FAST_IMPORT_IDENT
            + b"\ncommitter "
            + _FAST_IMPORT_IDENT
            + f"\ndata {len(m_msg)}\n".encode("ascii")
            + m_msg
            + b"\n"
            + from_line
            + f"M 100644 inline scripts/tool.py\ndata {len(pl)}\n".encode("ascii")
            + pl
            + b"\n"
        )
    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=b"".join(l1_parts),
        capture_output=True,
        check=True,
        timeout=30,
    )
    l1_tip = (repo / ".git/refs/heads/main").read_text(encoding="utf-8").strip()
    octo_shas = [
        (repo / f".git/refs/heads/_octo_{s_i}").read_text(encoding="utf-8").strip()
        for s_i in range(1, 4)
    ]
    subprocess.run(
        ["git", "repack", "-a", "-d", "-q"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "commit-graph", "write", "--reachable", "--split=no-merge"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )

    # Layer 2: 4-parent cross-layer EDGE octopus merge + 100 linear commits (non-release tip + release tip)
    merges_b = b"".join(f"merge {s}\n".encode("ascii") for s in octo_shas)
    l2_parts: list[bytes] = [
        b"commit refs/heads/main\nmark :1\nauthor "
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + b"\ndata 11\ncross-octo!\n"
        + f"from {l1_tip}\n".encode("ascii")
        + merges_b
        + b"M 100644 inline scripts/octo.py\ndata 6\nO = 1\n\n"
    ]
    for step in range(2, 102):
        m2_msg = f"l2 {step}".encode("ascii")
        pl = f"VALUE = {2000 + step}\n".encode("ascii")
        l2_parts.append(
            f"commit refs/heads/main\nmark :{step}\nauthor ".encode("ascii")
            + _FAST_IMPORT_IDENT
            + b"\ncommitter "
            + _FAST_IMPORT_IDENT
            + f"\ndata {len(m2_msg)}\n".encode("ascii")
            + m2_msg
            + f"\nfrom :{step - 1}\n".encode("ascii")
            + f"M 100644 inline scripts/tool.py\ndata {len(pl)}\n".encode("ascii")
            + pl
            + b"\n"
        )
    upd_md = b"---\nname: neatlogs-example\ndescription: Split CG.\n---\n# Split\n"
    l2_parts.append(
        b"commit refs/heads/_rel_tip\nmark :200\nauthor "
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + b"\ndata 8\nrel bump\nfrom :101\n"
        + f"M 100644 inline skills/neatlogs-example/SKILL.md\ndata {len(upd_md)}\n".encode(
            "ascii"
        )
        + upd_md
        + b"\n"
    )
    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=b"".join(l2_parts),
        capture_output=True,
        check=True,
        timeout=30,
    )
    non_rel_tip = (repo / ".git/refs/heads/main").read_text(encoding="utf-8").strip()
    rel_tip = (repo / ".git/refs/heads/_rel_tip").read_text(encoding="utf-8").strip()
    subprocess.run(
        ["git", "repack", "-a", "-d", "-q"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "commit-graph", "write", "--reachable", "--split=no-merge"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "pack-refs", "--all"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )

    chains_dir = repo / ".git/objects/info/commit-graphs"
    chain_file = chains_dir / "commit-graph-chain"
    assert not (repo / ".git/objects/info/commit-graph").exists()
    chain_lines = chain_file.read_text(encoding="ascii").strip().splitlines()
    assert len(chain_lines) == 3

    cg = weekly._load_commit_graph_v1(os.fspath(repo / ".git"))
    assert cg is not None and len(cg._layers) == 3 and cg.total >= 370
    assert cg.edge_end > cg.edge_start

    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin/plugin.json")
    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git
    monkeypatch.setattr(
        weekly,
        "git",
        lambda *a, **kw: (git_calls.append(a), real_git(*a, **kw))[1],
    )

    res_skip, skip_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert res_skip == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []
    assert skip_ms < 2000.0

    (repo / ".git/refs/heads/main").write_text(f"{rel_tip}\n", encoding="utf-8")
    res_pub, pub_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert res_pub == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    assert git_calls == []
    assert pub_ms < 2000.0

    (repo / ".git/refs/tags/skills-v2.0.0").write_text(f"{div_sha}\n", encoding="utf-8")
    with pytest.raises(
        ValueError,
        match=r"latest release tag skills-v2\.0\.0 is not an ancestor of HEAD",
    ):
        weekly.plan(False)
    assert git_calls == []
    (repo / ".git/refs/tags/skills-v2.0.0").unlink()
    (repo / ".git/refs/heads/main").write_text(f"{non_rel_tip}\n", encoding="utf-8")

    # Adversarial negative controls on split commit-graph-chain (Git writes 0o444 on chain files):
    os.chmod(chain_file, 0o644)
    orig_chain_bytes = chain_file.read_bytes()
    tip_hash = chain_lines[2]
    tip_graph_path = chains_dir / f"graph-{tip_hash}.graph"
    orig_tip_bytes = tip_graph_path.read_bytes()

    # Negative Control A: Corrupt `BASE` chunk OID in layer 2 (even with recomputed valid SHA-1 trailer!)
    base_idx = orig_tip_bytes.index(bytes.fromhex(chain_lines[0]))
    mut_base = bytearray(orig_tip_bytes[:-20])
    mut_base[base_idx] ^= 0xFF
    new_base_sha = hashlib.sha1(mut_base).digest()
    forged_graph = chains_dir / f"graph-{new_base_sha.hex()}.graph"
    forged_graph.write_bytes(bytes(mut_base) + new_base_sha)
    chain_file.write_text(
        f"{chain_lines[0]}\n{chain_lines[1]}\n{new_base_sha.hex()}\n",
        encoding="ascii",
    )
    assert weekly._load_commit_graph_v1(os.fspath(repo / ".git")) is None
    assert weekly.plan(False) == res_skip
    assert git_calls == []
    forged_graph.unlink()

    # Negative Control B: Valid internal SHA-1 trailer that mismatches `<sha1>` filename!
    wrong_name_hash = ("0" if tip_hash[0] != "0" else "1") + tip_hash[1:]
    wrong_graph = chains_dir / f"graph-{wrong_name_hash}.graph"
    wrong_graph.write_bytes(orig_tip_bytes)
    chain_file.write_text(
        f"{chain_lines[0]}\n{chain_lines[1]}\n{wrong_name_hash}\n",
        encoding="ascii",
    )
    assert weekly._load_commit_graph_v1(os.fspath(repo / ".git")) is None
    wrong_graph.unlink()

    # Negative Control C: SHA-256 hash_version == 2 rejected fail-closed!
    mut_sha256 = bytearray(orig_tip_bytes[:-20])
    mut_sha256[5] = 2
    sha256_trl = hashlib.sha1(mut_sha256).digest()
    sha256_graph = chains_dir / f"graph-{sha256_trl.hex()}.graph"
    sha256_graph.write_bytes(bytes(mut_sha256) + sha256_trl)
    chain_file.write_text(
        f"{chain_lines[0]}\n{chain_lines[1]}\n{sha256_trl.hex()}\n",
        encoding="ascii",
    )
    assert weekly._load_commit_graph_v1(os.fspath(repo / ".git")) is None
    sha256_graph.unlink()

    # Negative Control D: Missing intermediate layer file fails closed!
    mid_graph = chains_dir / f"graph-{chain_lines[1]}.graph"
    mid_bytes = mid_graph.read_bytes()
    chain_file.write_bytes(orig_chain_bytes)
    mid_graph.unlink()
    assert weekly._load_commit_graph_v1(os.fspath(repo / ".git")) is None
    assert weekly.plan(False) == res_skip
    mid_graph.write_bytes(mid_bytes)
    assert weekly._load_commit_graph_v1(os.fspath(repo / ".git")) is not None

    # Part 2: Synthetic 66,000-commit (>65,535!) 3-layer split `commit-graph-chain` with
    # cross-layer >65k `EDGE` 5-parent octopus merge and zero-allocation bytearray walk!
    syn_git = tmp_path / "syn_66k_git"
    syn_chains = syn_git / "objects" / "info" / "commit-graphs"
    syn_chains.mkdir(parents=True)
    dummy_tree = b"\xaa" * 20

    def _oid_for(layer_no: int, local_no: int, layer_len: int) -> bytes:
        bucket = layer_no * 64 + (local_no * 64 // layer_len) + 1
        return (bucket << 152 | (local_no + 1)).to_bytes(20, "big")

    # Layer 0: 25,000 commits (0 .. 24,999); commit 5 is baseline tag, commit 6 is diverged side tip!
    l0_commits: list[tuple[bytes, bytes, tuple[int, ...], int]] = []
    for k in range(25_000):
        oid_b = _oid_for(0, k, 25_000)
        if k == 0:
            parents, gen = (), 1
        elif k == 6:
            parents, gen = (4,), 6  # diverged off commit 4 (before tag at commit 5!)
        elif k == 7:
            parents, gen = (5,), 7  # main spine continues from tag commit 5!
        else:
            parents, gen = (k - 1,), k + 1
        l0_commits.append((oid_b, dummy_tree, parents, gen))

    # Layer 1: 25,000 commits (25,000 .. 49,999) chaining from commit 24,999
    l1_commits: list[tuple[bytes, bytes, tuple[int, ...], int]] = []
    for k in range(25_000):
        g_idx = 25_000 + k
        oid_b = _oid_for(1, k, 25_000)
        l1_commits.append((oid_b, dummy_tree, (g_idx - 1,), g_idx + 1))

    # Layer 2: 16,000 commits (50,000 .. 65,999), where commit 65,999 is a 5-parent EDGE octopus merge
    # referencing >65k parent indices (65,998, 65,800, 65,600) AND cross-layer parents (40,000, 5)!
    l2_commits: list[tuple[bytes, bytes, tuple[int, ...], int]] = []
    for k in range(16_000):
        g_idx = 50_000 + k
        oid_b = _oid_for(2, k, 16_000)
        if g_idx == 65_999:
            parents = (65_998, 65_800, 65_600, 40_000, 12)
        else:
            parents = (g_idx - 1,)
        l2_commits.append((oid_b, dummy_tree, parents, g_idx + 1))

    b0, h0 = _build_synthetic_cgph_layer_bytes(0, b"", l0_commits)
    b1, h1 = _build_synthetic_cgph_layer_bytes(1, bytes.fromhex(h0), l1_commits)
    b2, h2 = _build_synthetic_cgph_layer_bytes(
        2, bytes.fromhex(h0) + bytes.fromhex(h1), l2_commits
    )
    (syn_chains / f"graph-{h0}.graph").write_bytes(b0)
    (syn_chains / f"graph-{h1}.graph").write_bytes(b1)
    (syn_chains / f"graph-{h2}.graph").write_bytes(b2)
    (syn_chains / "commit-graph-chain").write_text(
        f"{h0}\n{h1}\n{h2}\n", encoding="ascii"
    )

    cg66k = weekly._load_commit_graph_v1(os.fspath(syn_git))
    assert cg66k is not None
    assert cg66k.total == 66_000
    assert cg66k.parent_indices(65_999) == (65_998, 65_800, 65_600, 40_000, 12)

    tag_hex = l0_commits[5][0].hex()
    div_hex = l0_commits[6][0].hex()
    tip_hex = l2_commits[-1][0].hex()
    meta_tip = cg66k.commit_meta_by_oid(tip_hex)
    assert meta_tip is not None and len(meta_tip[1]) == 5

    is_anc, anc_66k_ms = _best_of_ms(
        lambda: cg66k.is_ancestor(tag_hex, tip_hex), repeats=3
    )
    assert is_anc is True
    assert anc_66k_ms < 2000.0
    assert cg66k.is_ancestor(div_hex, tip_hex) is False


def test_50_deep_ofs_delta_2gen_pack_cache_rotation_and_verify_hop_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _varint(n: int) -> bytes:
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            if n:
                out.append(b | 0x80)
            else:
                out.append(b)
                return bytes(out)

    def _full_replace_delta(base_b: bytes, target_b: bytes) -> bytes:
        p = 0
        lim = min(len(base_b), len(target_b), 65535)
        while p < lim and base_b[p] == target_b[p]:
            p += 1
        out = bytearray(_varint(len(base_b)) + _varint(len(target_b)))
        if p >= 8:
            cmd = 0x80
            args = bytearray()
            if p & 0xFF:
                cmd |= 0x10
                args.append(p & 0xFF)
            if (p >> 8) & 0xFF:
                cmd |= 0x20
                args.append((p >> 8) & 0xFF)
            out.append(cmd)
            out.extend(args)
        else:
            p = 0
        rem = target_b[p:]
        pos = 0
        while pos < len(rem):
            chunk = rem[pos : pos + 127]
            out.append(len(chunk))
            out.extend(chunk)
            pos += len(chunk)
        return bytes(out)

    empty_tpl = tmp_path / "empty_tpl"
    empty_tpl.mkdir()
    repo = tmp_path / "deep_delta_repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", f"--template={empty_tpl}", "-b", "main"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    _write_version_group_files(repo, version="1.2.3")

    upd_md = b"---\nname: neatlogs-example\ndescription: 52-deep delta.\n---\n# Delta\n"
    fi_seed = b"".join(
        [
            _fi_commit("refs/heads/_t_base", 1, "base", _version_group_payloads("1.2.3")),
            _fi_commit(
                "refs/heads/_t_rel",
                2,
                "rel",
                {
                    **_version_group_payloads("1.2.3"),
                    "skills/neatlogs-example/SKILL.md": upd_md,
                },
                from_mark=1,
            ),
        ]
    )
    subprocess.run(
        [
            "git",
            "-c",
            "fastimport.unpackLimit=1000",
            "fast-import",
            "--quiet",
            "--date-format=raw",
        ],
        cwd=repo,
        input=fi_seed,
        capture_output=True,
        check=True,
        timeout=30,
    )
    c_base_seed = (repo / ".git/refs/heads/_t_base").read_text(encoding="utf-8").strip()
    c_rel_seed = (repo / ".git/refs/heads/_t_rel").read_text(encoding="utf-8").strip()
    base_tree_oid = weekly._read_loose_commit_meta(
        os.fspath(repo / ".git"), c_base_seed
    )[0]
    rel_tree_oid = weekly._read_loose_commit_meta(
        os.fspath(repo / ".git"), c_rel_seed
    )[0]
    (repo / ".git/refs/heads/_t_base").unlink()
    (repo / ".git/refs/heads/_t_rel").unlink()
    shutil.rmtree(repo / ".git/logs", ignore_errors=True)

    objects_root = repo / ".git/objects"
    type_map = {b"commit": 1, b"tree": 2, b"blob": 3, b"tag": 4}
    base_entries: list[tuple[bytes, int, bytes]] = []
    for bucket in sorted(objects_root.iterdir()):
        if len(bucket.name) == 2 and bucket.is_dir():
            for obj_f in sorted(bucket.iterdir()):
                oid_hex = bucket.name + obj_f.name
                if oid_hex in (c_base_seed, c_rel_seed):
                    continue
                full = zlib.decompress(obj_f.read_bytes())
                nul = full.index(b"\x00")
                t_name = full[: full.index(b" ", 0, nul)]
                base_entries.append(
                    (bytes.fromhex(oid_hex), type_map[t_name], full[nul + 1 :])
                )
            shutil.rmtree(bucket)

    pack_buf = bytearray(b"PACK\x00\x00\x00\x02")
    idx_records: list[tuple[bytes, int, int]] = []

    def _add_raw_entry(raw_oid: bytes, obj_type: int, payload: bytes) -> int:
        off = len(pack_buf)
        eb = _encode_pack_entry_header(obj_type, len(payload)) + zlib.compress(payload)
        pack_buf.extend(eb)
        idx_records.append((raw_oid, zlib.crc32(eb) & 0xFFFFFFFF, off))
        return off

    def _add_ofs_delta_entry(
        raw_oid: bytes, base_off: int, delta_payload: bytes
    ) -> int:
        off = len(pack_buf)
        eb = (
            _encode_pack_entry_header(6, len(delta_payload))
            + _encode_ofs_delta_distance(off - base_off)
            + zlib.compress(delta_payload)
        )
        pack_buf.extend(eb)
        idx_records.append((raw_oid, zlib.crc32(eb) & 0xFFFFFFFF, off))
        return off

    pack_buf.extend(b"\x00\x00\x00\x00")
    for r_oid, t_int, body_b in base_entries:
        _add_raw_entry(r_oid, t_int, body_b)

    pad_notes = b"Shared release verification notes.\n" * 40
    commit_shas: list[str] = []
    prev_body = b""
    prev_off = -1
    for depth_i in range(53):
        t_oid = rel_tree_oid if depth_i == 52 else base_tree_oid
        parent_line = (
            b""
            if depth_i == 0
            else f"parent {commit_shas[-1]}\n".encode("ascii")
        )
        c_body = (
            f"tree {t_oid}\n".encode("ascii")
            + parent_line
            + b"author "
            + _FAST_IMPORT_IDENT
            + b"\ncommitter "
            + _FAST_IMPORT_IDENT
            + f"\n\ncommit step {depth_i:03d}\n".encode("ascii")
            + pad_notes
        )
        full_hdr = f"commit {len(c_body)}\x00".encode("ascii") + c_body
        c_raw = hashlib.sha1(full_hdr).digest()
        commit_shas.append(c_raw.hex())
        if depth_i == 0:
            prev_off = _add_raw_entry(c_raw, 1, c_body)
        else:
            d_bytes = _full_replace_delta(prev_body, c_body)
            prev_off = _add_ofs_delta_entry(c_raw, prev_off, d_bytes)
        prev_body = c_body

    blob_prev = b"Blob base content line.\n" * 20
    blob_hdr0 = f"blob {len(blob_prev)}\x00".encode("ascii") + blob_prev
    blob_off = _add_raw_entry(hashlib.sha1(blob_hdr0).digest(), 3, blob_prev)
    last_blob_hex = ""
    for b_i in range(1, 53):
        b_cur = blob_prev + f"extra {b_i}\n".encode("ascii")
        b_raw = hashlib.sha1(f"blob {len(b_cur)}\x00".encode("ascii") + b_cur).digest()
        last_blob_hex = b_raw.hex()
        blob_off = _add_ofs_delta_entry(
            b_raw, blob_off, _full_replace_delta(blob_prev, b_cur)
        )
        blob_prev = b_cur

    extra_blob_oids: list[bytes] = []
    for e_i in range(280):
        eb_body = f"cache-gen-blob-{e_i:04d}\n".encode("ascii") * 32
        eb_raw = hashlib.sha1(
            f"blob {len(eb_body)}\x00".encode("ascii") + eb_body
        ).digest()
        extra_blob_oids.append(eb_raw)
        _add_raw_entry(eb_raw, 3, eb_body)

    pack_buf[8:12] = len(idx_records).to_bytes(4, "big")
    pack_sha1 = hashlib.sha1(pack_buf).digest()
    pack_buf.extend(pack_sha1)

    idx_records.sort(key=lambda r: r[0])
    counts = [0] * 256
    for r_oid, _, _ in idx_records:
        counts[r_oid[0]] += 1
    running = 0
    idx_buf = bytearray(b"\xfftOc\x00\x00\x00\x02")
    for c in counts:
        running += c
        idx_buf.extend(running.to_bytes(4, "big"))
    for r_oid, _, _ in idx_records:
        idx_buf.extend(r_oid)
    for _, crc, _ in idx_records:
        idx_buf.extend(crc.to_bytes(4, "big"))
    for _, _, off in idx_records:
        idx_buf.extend(off.to_bytes(4, "big"))
    idx_buf.extend(pack_sha1)
    idx_buf.extend(hashlib.sha1(idx_buf).digest())

    pack_dir = repo / ".git/objects/pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / f"pack-{pack_sha1.hex()}.pack").write_bytes(bytes(pack_buf))
    (pack_dir / f"pack-{pack_sha1.hex()}.idx").write_bytes(bytes(idx_buf))

    (repo / ".git/refs/heads/main").write_text(f"{commit_shas[-1]}\n", encoding="utf-8")
    (repo / ".git/refs/tags/skills-v1.2.3").write_text(
        f"{commit_shas[0]}\n", encoding="utf-8"
    )
    (repo / ".git/refs/tags/_keep_blob_chain").write_text(
        f"{last_blob_hex}\n", encoding="utf-8"
    )
    for e_i, eb_raw in enumerate(extra_blob_oids):
        (repo / f".git/refs/tags/_keep_eb_{e_i:03d}").write_text(
            f"{eb_raw.hex()}\n", encoding="utf-8"
        )

    fsck = subprocess.run(
        ["git", "fsck", "--full"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert fsck.returncode == 0, fsck.stderr

    idx_cache: list[list[tuple[str, bytes]] | None] = [None]
    assert (
        weekly._verify_packed_commit_oid(
            os.fspath(repo / ".git"),
            commit_shas[-1],
            commit_type_guaranteed=False,
            idx_cache=idx_cache,
        )
        is True
    )
    assert (
        weekly._verify_packed_commit_oid(
            os.fspath(repo / ".git"),
            last_blob_hex,
            commit_type_guaranteed=True,
            idx_cache=idx_cache,
        )
        is False
    )

    with weekly._FastPackStore(os.fspath(repo / ".git")) as store:
        hot_loc = store._locate_oid(bytes.fromhex(commit_shas[-1]))
        assert hot_loc[0] and hot_loc[1] >= 0
        assert store.read_commit_meta(commit_shas[-1]) is not None
        for eb_raw in extra_blob_oids:
            ok, sl, off = store._locate_oid(eb_raw)
            assert ok and sl >= 0
            assert store._read_entry_at(sl, off) is not None
            assert len(store._obj_cache) <= weekly._PACK_OBJ_CACHE_GEN_MAX_ENTRIES
            assert len(store._obj_cache_old) <= weekly._PACK_OBJ_CACHE_GEN_MAX_ENTRIES
            assert store._obj_cache_bytes <= weekly._PACK_OBJ_CACHE_GEN_MAX_BYTES
        assert len(store._obj_cache_old) > 0

    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin/plugin.json")
    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git
    monkeypatch.setattr(
        weekly,
        "git",
        lambda *a, **kw: (git_calls.append(a), real_git(*a, **kw))[1],
    )
    res, delta_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert git_calls == []
    assert delta_ms < 2000.0
    assert res == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }


def test_sorted_git_tree_bsearch_base_name_compare_4mb_tree_and_malformed_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert weekly._MAX_PACK_OBJECT_BYTES == 262144
    assert weekly._MAX_TREE_OBJECT_BYTES == 4_194_304

    tricky_oid_a = b"\x00100644 a\x00" + (b"\x7f" * 10)
    tricky_oid_b = (b"\x55" * 19) + b"\x00"
    assert len(tricky_oid_a) == 20 and len(tricky_oid_b) == 20

    entries_dir_skills: list[tuple[bytes, bytes, bytes]] = []
    for idx in range(9500):
        oid = tricky_oid_a if (idx & 1) == 0 else tricky_oid_b
        entries_dir_skills.append(
            (b"100644", f"pad-entry-{idx:05d}.txt".encode("ascii"), oid)
        )
    entries_dir_skills.append((b"100644", b"skills!bang", b"\x10" * 20))
    for s_i in range(55):
        entries_dir_skills.append(
            (b"100644", f"skills-{s_i:03d}".encode("ascii"), b"\x11" * 20)
        )
    entries_dir_skills.append((b"40000", b"skills-aaa", b"\x12" * 20))
    entries_dir_skills.append((b"100644", b"skills.dot", b"\x13" * 20))
    entries_dir_skills.append((b"40000", b"skills", b"\x22" * 20))
    entries_dir_skills.append((b"100644", b"skills0", b"\x23" * 20))
    entries_dir_skills.append((b"100644", b"skills_under", b"\x24" * 20))
    entries_dir_skills.append((b"100644", b"README.md", b"\x33" * 20))
    entries_dir_skills.append((b"100755", b"CHANGELOG.md", b"\x44" * 20))

    def _git_tree_sort_key(item: tuple[bytes, bytes, bytes]) -> bytes:
        return (item[1] + b"/") if item[0] in (b"40000", b"040000") else item[1]

    entries_dir_skills.sort(key=_git_tree_sort_key)
    tree_body_1 = b"".join(
        m + b" " + nm + b"\x00" + oid for m, nm, oid in entries_dir_skills
    )
    assert len(tree_body_1) > 350_000 > weekly._MAX_PACK_OBJECT_BYTES

    wanted = frozenset(
        {
            b"skills",
            b"skills-aaa",
            b"skills.dot",
            b"skills0",
            b"skills_under",
            b"README.md",
            b"CHANGELOG.md",
            b"nonexistent-entry",
        }
    )
    expected_linear = weekly._parse_tree_body_subset(tree_body_1, wanted)
    got_bsearch, bsearch_ms = _best_of_ms(
        lambda: weekly._lookup_tree_body_subset(tree_body_1, wanted),
        repeats=10,
    )
    assert got_bsearch == expected_linear
    assert got_bsearch[b"skills"] == (b"40000", b"\x22" * 20)
    assert got_bsearch[b"skills-aaa"] == (b"40000", b"\x12" * 20)
    assert got_bsearch[b"skills.dot"] == (b"100644", b"\x13" * 20)
    assert got_bsearch[b"skills0"] == (b"100644", b"\x23" * 20)
    assert bsearch_ms < 2000.0

    entries_file_skills = [
        (b"100644", b"skills", b"\x99" * 20) if nm == b"skills" else (m, nm, o)
        for m, nm, o in entries_dir_skills
    ]
    entries_file_skills.sort(key=_git_tree_sort_key)
    tree_body_file = b"".join(
        m + b" " + nm + b"\x00" + oid for m, nm, oid in entries_file_skills
    )
    assert weekly._lookup_tree_body_subset(
        tree_body_file, wanted
    ) == weekly._parse_tree_body_subset(tree_body_file, wanted)

    entries_no_skills = [
        (m, nm, o) for m, nm, o in entries_dir_skills if nm != b"skills"
    ]
    tree_body_absent = b"".join(
        m + b" " + nm + b"\x00" + oid for m, nm, oid in entries_no_skills
    )
    res_absent = weekly._lookup_tree_body_subset(tree_body_absent, wanted)
    assert res_absent is not None and b"skills" not in res_absent
    assert res_absent == weekly._parse_tree_body_subset(tree_body_absent, wanted)

    unsorted_entries = list(reversed(entries_dir_skills[:120]))
    unsorted_body = b"".join(
        m + b" " + nm + b"\x00" + oid for m, nm, oid in unsorted_entries
    )
    assert len(unsorted_body) >= 2048
    assert weekly._lookup_tree_body_subset(
        unsorted_body, wanted
    ) == weekly._parse_tree_body_subset(unsorted_body, wanted)

    fake_git = tmp_path / "big_tree_git"
    (fake_git / "objects" / "pack").mkdir(parents=True)
    tree_body_2 = tree_body_1.replace(b"\x22" * 20, b"\x29" * 20)
    loose_oid_1 = _write_loose_git_object(fake_git, b"tree", tree_body_1)

    t2_hdr = f"tree {len(tree_body_2)}\x00".encode("ascii") + tree_body_2
    packed_raw_2 = hashlib.sha1(t2_hdr).digest()
    _write_rfc1950_pack_and_idx_v2(
        fake_git / "objects" / "pack",
        "pack-bigtree",
        [(packed_raw_2, 2, tree_body_2)],
    )
    with weekly._FastPackStore(os.fspath(fake_git)) as store:
        assert (
            weekly._diff_root_trees(
                os.fspath(fake_git),
                store,
                loose_oid_1,
                packed_raw_2.hex(),
                ("skills", "README.md"),
            )
            is True
        )
        assert (
            weekly._diff_root_trees(
                os.fspath(fake_git),
                store,
                loose_oid_1,
                packed_raw_2.hex(),
                ("README.md", "CHANGELOG.md"),
            )
            is False
        )


def test_wave8_qr2_f5_pre_mutated_payloads_write_and_tree_oid_fake_mode_boundary_parity(
    tmp_path: Path,
) -> None:
    # 1. QR2-F5: set_group_version writes to disk even when caller supplies pre-mutated `payloads`
    # whose in-memory version already equals `version` while disk still holds the old version.
    repo = tmp_path / "ver_repo"
    _write_version_group_files(repo, version="1.2.13")
    pre_mutated: dict[str, dict] = {}
    for rel in versions.VERSION_GROUPS["skills"]:
        pre_mutated[rel] = json.loads((repo / rel).read_text(encoding="utf-8"))
    for rel, keys in versions.VERSION_GROUPS["skills"].items():
        versions._assign(pre_mutated[rel], keys, "9.9.9")

    versions.set_group_version(repo, "skills", "9.9.9", payloads=pre_mutated)
    on_disk = versions.group_versions(repo, "skills")
    assert {v for _, v in on_disk} == {"9.9.9"}

    # 2. Blind Review #1: _lookup_tree_body_subset never snaps onto fake `<mode> ` bytes inside 20-byte OIDs.
    def _te(mode: bytes, name: bytes, oid: bytes) -> bytes:
        assert len(oid) == 20
        return mode + b" " + name + b"\x00" + oid

    prefix = [_te(b"100644", f"a_{i:03d}.txt".encode("ascii"), b"\x11" * 20) for i in range(45)]
    rk = _te(b"100644", b"eat", b"\x22" * 10 + b"\x00" + b"\x22" * 9)
    rk1 = _te(b"40000", b"eat2", b"40000 m_fake_oid_pad")
    rk1b = _te(b"100644", b"eat3", b"100644 pig\x00123456789")
    rk2 = _te(b"100644", b"pig", b"\x33" * 20)
    rk3 = _te(b"100644", b"zoo", b"\x44" * 20)
    suffix = [_te(b"100644", f"zz_{i:03d}.txt".encode("ascii"), b"\x55" * 20) for i in range(40)]
    hostile_tree = b"".join([*prefix, rk, rk1, rk1b, rk2, rk3, *suffix])
    assert len(hostile_tree) >= 2048

    for wanted in (
        frozenset({b"pig"}),
        frozenset({b"eat", b"eat2", b"eat3", b"pig", b"zoo"}),
        frozenset({b"missing_entry", b"pig"}),
    ):
        assert weekly._lookup_tree_body_subset(
            hostile_tree, wanted
        ) == weekly._parse_tree_body_subset(hostile_tree, wanted)


def test_wave9_packed_refs_digit_width_bsearch_shadowing_and_corrupt_fallbacks(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _SEED_FIXTURE_SHAS[_seed_repo]
    repo = _clone_seed(_seed_repo, tmp_path, name="w9_packed_refs")
    git_dir = repo / ".git"
    tags_dir = git_dir / "refs" / "tags"

    for loose_ref in (
        *(git_dir / "refs" / "heads").iterdir(),
        *tags_dir.iterdir(),
    ):
        if loose_ref.is_file():
            loose_ref.unlink()

    # Build >= 64 KiB sorted `packed-refs` spanning digit widths 1..6 across major, minor, and patch,
    # where ASCII order interleaves shorter widths (`skills-v9.*` > `skills-v100000.*`, `skills-v1.2.999` > `skills-v1.2.10000`).
    records: list[tuple[str, str]] = [
        ("refs/heads/main", f"{shas['c_1_2_10']} refs/heads/main\n"),
        ("refs/tags/skills-v999999-rc1", f"{shas['c_main']} refs/tags/skills-v999999-rc1\n"),
        ("refs/tags/skills-v9-rc1", f"{shas['c_main']} refs/tags/skills-v9-rc1\n"),
        ("refs/tags/skills-v01.0.0", f"{shas['c_main']} refs/tags/skills-v01.0.0\n"),
        ("refs/tags/skills-v1.02.0", f"{shas['c_main']} refs/tags/skills-v1.02.0\n"),
        ("refs/tags/skills-v1.2.03", f"{shas['c_main']} refs/tags/skills-v1.2.03\n"),
        (
            "refs/tags/skills-v10.200.10000",
            f"{shas['t_1_2_10']} refs/tags/skills-v10.200.10000\n^{shas['c_1_2_10']}\n",
        ),
        (
            "refs/tags/skills-v10.200.9999",
            f"{shas['t_1_2_3']} refs/tags/skills-v10.200.9999\n^{shas['c_main']}\n",
        ),
    ]
    # Populate >4,000 `skills-v*` tags across majors 0..9 (`w=1` > `"10."` in ASCII!) and patches 0..180 (`> 4 KiB` patch span).
    for idx in range(4200):
        maj = idx % 10
        min_v = (idx // 10) % 14
        pat = idx // 140
        t_ref = f"refs/tags/skills-v{maj}.{min_v}.{pat}"
        records.append((t_ref, f"{shas['t_1_2_3']} {t_ref}\n^{shas['c_main']}\n"))
    for pat in range(180):
        t_ref = f"refs/tags/skills-v10.200.{pat}"
        records.append((t_ref, f"{shas['t_1_2_3']} {t_ref}\n^{shas['c_main']}\n"))
    for pat in range(90, 99):
        t_ref = f"refs/tags/skills-v10.99.{pat}"
        records.append((t_ref, f"{shas['t_1_2_3']} {t_ref}\n^{shas['c_main']}\n"))

    records.sort(key=lambda kv: kv[0].encode("ascii"))
    pr_path = git_dir / "packed-refs"
    clean_payload = (
        b"# pack-refs with: peeled fully-peeled sorted \n"
        + "".join(line for _, line in records).encode("ascii")
    )
    assert len(clean_payload) > 400_000
    pr_path.write_bytes(clean_payload)

    _write_version_group_files(repo, version="10.200.10000")
    (repo / "scripts" / "tool.py").write_text("VALUE = 2\n", encoding="utf-8")

    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin" / "plugin.json")
    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git
    monkeypatch.setattr(
        weekly,
        "git",
        lambda *a, **kw: (git_calls.append(a), real_git(*a, **kw))[1],
    )

    # 1. Direct `max_skill_tag_record` finds `10.200.10000` despite thousands of ASCII-higher `skills-v9.*` and `10.200.9999` tags!
    with weekly._PackedRefsReader(os.fspath(git_dir)) as reader:
        assert reader.has_replace_refs() is False
        rec, bsearch_ms = _best_of_ms(
            lambda: reader.max_skill_tag_record(set()),
            repeats=5,
        )
        assert bsearch_ms < 2500.0
        assert rec == (
            f"{shas['t_1_2_10']} refs/tags/skills-v10.200.10000\n^{shas['c_1_2_10']}\n".encode(
                "ascii"
            )
        )
        # Loose-shadowing `skills-v10.200.10000` in `seen_bytes` steps back cleanly to `10.200.9999`!
        rec_shadow = reader.max_skill_tag_record({b"skills-v10.200.10000"})
        assert rec_shadow == (
            f"{shas['t_1_2_3']} refs/tags/skills-v10.200.9999\n^{shas['c_main']}\n".encode(
                "ascii"
            )
        )

    plan_res, plan_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert plan_ms < 2500.0
    assert git_calls == []
    assert plan_res == {
        "action": "skip",
        "version": "10.200.10000",
        "baseline": "skills-v10.200.10000",
    }

    # 2. Loose `.git/refs/tags/` directory entry named like a higher semver tag (`skills-v999.0.0/`)
    # is rejected by `_is_entry_file(entry)`, while a real loose tag `skills-v100000.0.0` wins over packed!
    bogus_dir = tags_dir / "skills-v999.0.0"
    bogus_dir.mkdir(parents=True)
    assert weekly.latest_tag() == ("10.200.10000", "skills-v10.200.10000")
    bogus_dir.rmdir()

    loose_hi = tags_dir / "skills-v100000.0.0"
    loose_hi.write_text(f"{shas['c_1_2_10']}\n", encoding="utf-8")
    _write_version_group_files(repo, version="100000.0.0")
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "100000.0.0",
        "baseline": "skills-v100000.0.0",
    }
    assert git_calls == []
    loose_hi.unlink()
    _write_version_group_files(repo, version="10.200.10000")

    # 3. Fail-closed (`return None` -> fallback to `_fallback_full_buffer()`) on unsorted line,
    # invalid 40-char hex OID, or >6-digit semver component in a `sorted`-header `packed-refs`:
    # 3a. Unsorted line injected near the tail of `skills-v*`:
    unsorted_tail = (
        clean_payload
        + f"{shas['t_1_2_3']} refs/tags/skills-v0.0.0\n".encode("ascii")
    )
    pr_path.write_bytes(unsorted_tail)
    with weekly._PackedRefsReader(os.fspath(git_dir)) as bad_r1:
        assert bad_r1.max_skill_tag_record(set()) is None
    assert weekly.latest_tag() == ("10.200.10000", "skills-v10.200.10000")

    # 3b. Invalid 40-char non-hex OID (`zzzz...`):
    bad_oid_payload = clean_payload.replace(
        f"{shas['t_1_2_10']} refs/tags/skills-v10.200.10000".encode("ascii"),
        (b"z" * 40) + b" refs/tags/skills-v10.200.10000",
    )
    pr_path.write_bytes(bad_oid_payload)
    with weekly._PackedRefsReader(os.fspath(git_dir)) as bad_r2:
        assert bad_r2.max_skill_tag_record(set()) is None
    _write_version_group_files(repo, version="10.200.9999")
    assert weekly.latest_tag() == ("10.200.9999", "skills-v10.200.9999")

    # 3c. QR9-F6: >=7-digit semver components (`skills-v1000000.0.0` AND `skills-v10.200.1000099` vs
    # `skills-v10.200.999999`) sort numerically directly inside `_PackedRefsReader.max_skill_tag_record`!
    patch_7d_records = [
        *records,
        *[
            (
                f"refs/tags/skills-v10.200.{20000 + p}",
                f"{shas['t_1_2_3']} refs/tags/skills-v10.200.{20000 + p}\n^{shas['c_main']}\n",
            )
            for p in range(120)
        ],
        (
            "refs/tags/skills-v10.200.999999",
            f"{shas['t_1_2_3']} refs/tags/skills-v10.200.999999\n^{shas['c_main']}\n",
        ),
        (
            "refs/tags/skills-v10.200.1000099",
            f"{shas['t_1_2_10']} refs/tags/skills-v10.200.1000099\n^{shas['c_1_2_10']}\n",
        ),
    ]
    patch_7d_records.sort(key=lambda kv: kv[0].encode("ascii"))
    pr_path.write_bytes(
        b"# pack-refs with: peeled fully-peeled sorted \n"
        + "".join(line for _, line in patch_7d_records).encode("ascii")
    )
    with weekly._PackedRefsReader(os.fspath(git_dir)) as r_p7:
        assert r_p7.max_skill_tag_record(set()) == (
            f"{shas['t_1_2_10']} refs/tags/skills-v10.200.1000099\n^{shas['c_1_2_10']}\n".encode(
                "ascii"
            )
        )
    assert weekly.latest_tag() == ("10.200.1000099", "skills-v10.200.1000099")

    seven_digit_records = [
        *patch_7d_records,
        (
            "refs/tags/skills-v1000000.0.0",
            f"{shas['t_1_2_10']} refs/tags/skills-v1000000.0.0\n^{shas['c_1_2_10']}\n",
        ),
    ]
    seven_digit_records.sort(key=lambda kv: kv[0].encode("ascii"))
    pr_path.write_bytes(
        b"# pack-refs with: peeled fully-peeled sorted \n"
        + "".join(line for _, line in seven_digit_records).encode("ascii")
    )
    with weekly._PackedRefsReader(os.fspath(git_dir)) as r7:
        assert r7.max_skill_tag_record(set()) == (
            f"{shas['t_1_2_10']} refs/tags/skills-v1000000.0.0\n^{shas['c_1_2_10']}\n".encode(
                "ascii"
            )
        )
    assert weekly.latest_tag() == ("1000000.0.0", "skills-v1000000.0.0")


def test_wave9_versions_4k_snapshot_splice_marshal_guards_and_qr_f6_canonical_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vdir = tmp_path / "w9_versions"
    vdir.mkdir()
    versions._PAYLOAD_SNAPSHOTS.clear()

    mp_4k_doc = {
        "name": "neatlogs",
        "homepage": "https://github.com:443/neatlogs/skills",
        "plugins": [
            {
                "name": f"plugin-{idx:04d}",
                "source": f"./plugins/plugin-{idx:04d}",
                "description": f"Plugin {idx:04d}, [docs](https://neatlogs.com) ready.",
                "version": "1.0.0",
            }
            for idx in range(4100)
        ],
    }
    sm_doc = {
        "skills_version": "1.0.0",
        "notes": [f"item-{idx:04d}-" + ("n" * 160) for idx in range(600)],
    }
    mp_path = vdir / "marketplace.json"
    sm_path = vdir / "support.json"
    mp_raw = (json.dumps(mp_4k_doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    sm_raw = (json.dumps(sm_doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    mp_path.write_bytes(mp_raw)
    sm_path.write_bytes(sm_raw)

    monkeypatch.setitem(
        versions.VERSION_GROUPS,
        "w9_grp",
        {
            "marketplace.json": ("plugins", "*", "version"),
            "support.json": ("skills_version",),
        },
    )

    # 1. Preserve `_try_surgical_splice(..., >256 slots, verify_full_loads=True) is None`,
    # while `_try_snapshot_verified_splice` splices all 4,100 plugins in C!
    mut_4k = json.loads(mp_raw)
    versions._assign(mut_4k, ("plugins", "*", "version"), "1.0.1")
    assert (
        versions._try_surgical_splice(
            mp_raw,
            mut_4k,
            ("plugins", "*", "version"),
            "1.0.0",
            "1.0.1",
            4100,
            verify_full_loads=True,
        )
        is None
    )
    snap_spliced, splice_ms = _best_of_ms(
        lambda: versions._try_snapshot_verified_splice(
            mp_raw,
            mut_4k,
            ("plugins", "*", "version"),
            "1.0.0",
            "1.0.1",
            4100,
        ),
        repeats=3,
    )
    assert splice_ms < 2500.0
    assert snap_spliced == mp_raw.replace(
        b'"version": "1.0.0"', b'"version": "1.0.1"'
    )

    # 2. `group_versions(..., payloads)` + `set_group_version(..., payloads)` uses `_PAYLOAD_SNAPSHOTS`
    # with ZERO `json.dumps` calls on clean bump, and ZERO `json.loads` calls on unmutated no-op!
    payloads: dict[str, dict] = {}
    versions.group_versions(vdir, "w9_grp", payloads)
    assert len(versions._PAYLOAD_SNAPSHOTS) == 2

    real_dumps = json.dumps
    real_loads = json.loads
    dumps_calls = 0
    loads_calls = 0

    def counting_dumps(*a, **kw):
        nonlocal dumps_calls
        dumps_calls += 1
        return real_dumps(*a, **kw)

    def counting_loads(*a, **kw):
        nonlocal loads_calls
        loads_calls += 1
        return real_loads(*a, **kw)

    with pytest.MonkeyPatch.context() as mp_cnt:
        mp_cnt.setattr(json, "dumps", counting_dumps)
        mp_cnt.setattr(json, "loads", counting_loads)
        _, set_ms = _best_of_ms(
            lambda: versions.set_group_version(vdir, "w9_grp", "1.0.1", payloads),
            repeats=1,
        )
        assert set_ms < 2500.0
        assert dumps_calls == 0
        assert loads_calls == 0
        # Repeat same-version no-op: 0 `json.loads`, 0 `json.dumps`, 0 writes!
        versions.set_group_version(vdir, "w9_grp", "1.0.1", payloads)
        assert dumps_calls == 0
        assert loads_calls == 0

    assert mp_path.read_bytes() == mp_raw.replace(
        b'"version": "1.0.0"', b'"version": "1.0.1"'
    )
    assert sm_path.read_bytes() == sm_raw.replace(
        b'"skills_version": "1.0.0"', b'"skills_version": "1.0.1"'
    )

    # 3. Bounded `_PAYLOAD_SNAPSHOTS` (maxsize 16) FIFO eviction:
    many_holders: list[dict] = []
    for idx in range(22):
        d_obj = {"version": "1.0.0", "idx": idx}
        many_holders.append(d_obj)
        versions._record_payload_snapshot(
            d_obj, (b'{\n  "pad": "' + (b"x" * 5000) + b'"\n}\n')
        )
        assert len(versions._PAYLOAD_SNAPSHOTS) <= 16

    # 4. Caller mutations (`W6-F2` nested mutation, reordered keys, same-version metadata edit, and
    # `QR2-F5` pre-mutated version after `group_versions`) are ALL caught by `marshal.dumps`!
    p_mut: dict[str, dict] = {}
    versions.group_versions(vdir, "w9_grp", p_mut)
    # 4a. Same-version (`not changed`) + nested caller mutation MUST write caller's edit!
    p_mut["marketplace.json"]["plugins"][2050]["description"] = "nested-same-ver-edit"
    versions.set_group_version(vdir, "w9_grp", "1.0.1", p_mut)
    assert (
        json.loads(mp_path.read_bytes())["plugins"][2050]["description"]
        == "nested-same-ver-edit"
    )

    # 4b. Reordered keys on >4 KiB dict caught by `marshal.dumps`!
    p_reord: dict[str, dict] = {}
    versions.group_versions(vdir, "w9_grp", p_reord)
    sm_d = p_reord["support.json"]
    rebuilt = {"notes": sm_d["notes"], "skills_version": sm_d["skills_version"]}
    sm_d.clear()
    sm_d.update(rebuilt)
    versions.set_group_version(vdir, "w9_grp", "1.0.2", p_reord)
    assert tuple(json.loads(sm_path.read_bytes()).keys()) == (
        "notes",
        "skills_version",
    )

    # 4c. `QR2-F5` pre-mutated dict even when originally snapshotted by `group_versions`:
    p_pre: dict[str, dict] = {}
    versions.group_versions(vdir, "w9_grp", p_pre)
    versions._assign(p_pre["marketplace.json"], ("plugins", "*", "version"), "1.0.9")
    versions._assign(p_pre["support.json"], ("skills_version",), "1.0.9")
    versions.set_group_version(vdir, "w9_grp", "1.0.9", p_pre)
    assert {v for _, v in versions.group_versions(vdir, "w9_grp")} == {"1.0.9"}

    # 5. `QR-F6` + Escape + Duplicate-Key Canonical Normalization across `_try_surgical_splice`,
    # `_try_snapshot_verified_splice`, and `set_group_version`:
    single_grp_dir = tmp_path / "qr_f6_dir"
    single_grp_dir.mkdir()
    monkeypatch.setitem(
        versions.VERSION_GROUPS,
        "qr_f6_single",
        {"manifest.json": ("version",)},
    )
    monkeypatch.setitem(
        versions.VERSION_GROUPS,
        "qr_f6_multi",
        {"mp.json": ("plugins", "*", "version")},
    )

    qr_f6_single_cases: list[tuple[str, bytes]] = [
        (
            "missing_colon_space",
            b'{\n  "version": "1.0.0",\n  "count":1\n}\n',
        ),
        (
            "inline_array_two",
            b'{\n  "version": "1.0.0",\n  "items": [1, 2]\n}\n',
        ),
        (
            "inline_array_one",
            b'{\n  "version": "1.0.0",\n  "items": [1]\n}\n',
        ),
        (
            "padded_empty_brace",
            b'{\n  "version": "1.0.0",\n  "empty": { }\n}\n',
        ),
        (
            "padded_empty_brack",
            b'{\n  "version": "1.0.0",\n  "empty": [ ]\n}\n',
        ),
        (
            "multiline_empty_brace",
            b'{\n  "version": "1.0.0",\n  "empty": {\n  }\n}\n',
        ),
        (
            "top_dup_keys",
            b'{\n  "version": "1.0.0",\n  "dup": 1,\n  "dup": 2\n}\n',
        ),
        (
            "nested_dup_keys",
            b'{\n  "version": "1.0.0",\n  "meta": {\n    "dup": 1,\n    "dup": 2\n  }\n}\n',
        ),
        (
            "single_line_dup_keys",
            b'{\n  "version": "1.0.0",\n  "dup": 1, "dup": 2\n}\n',
        ),
        (
            "backslash_escape",
            b'{\n  "version": "1.0.0",\n  "quote": "say \\"hi\\""\n}\n',
        ),
    ]

    mf_path = single_grp_dir / "manifest.json"
    for case_name, raw_case in qr_f6_single_cases:
        # Test both <=16 KiB and >16 KiB (`shrunk` fast filter) variants!
        for pad_len in (0, 20_000):
            if pad_len:
                raw_in = (
                    raw_case[:-2]
                    + b',\n  "pad": "'
                    + (b"p" * pad_len)
                    + b'"\n}\n'
                )
            else:
                raw_in = raw_case
            parsed_in = json.loads(raw_in)
            parsed_in["version"] = "2.0.0"
            assert (
                versions._try_surgical_splice(
                    raw_in,
                    parsed_in,
                    ("version",),
                    "1.0.0",
                    "2.0.0",
                    1,
                    verify_full_loads=True,
                )
                is None
            ), f"_try_surgical_splice accepted {case_name} (pad={pad_len})"
            assert (
                versions._try_snapshot_verified_splice(
                    raw_in,
                    parsed_in,
                    ("version",),
                    "1.0.0",
                    "2.0.0",
                    1,
                )
                is None
            ), f"_try_snapshot_verified_splice accepted {case_name} (pad={pad_len})"

            mf_path.write_bytes(raw_in)
            versions.set_group_version(single_grp_dir, "qr_f6_single", "2.0.0")
            expected_canon = (
                json.dumps(parsed_in, indent=2, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            assert mf_path.read_bytes() == expected_canon, case_name

    # Multi-slot `QR-F6` duplicate key & non-canonical spacing check:
    mp_f6_path = single_grp_dir / "mp.json"
    for raw_mp_case in (
        b'{\n  "plugins": [\n    {\n      "name": "a",\n      "count":1,\n      "version": "1.0.0"\n    },\n    {\n      "name": "b",\n      "items": [1, 2],\n      "version": "1.0.0"\n    }\n  ]\n}\n',
        b'{\n  "plugins": [\n    {\n      "dup": 1,\n      "dup": 2,\n      "version": "1.0.0"\n    },\n    {\n      "empty": { },\n      "version": "1.0.0"\n    }\n  ]\n}\n',
    ):
        parsed_mp_in = json.loads(raw_mp_case)
        versions._assign(parsed_mp_in, ("plugins", "*", "version"), "2.0.0")
        assert (
            versions._try_surgical_splice(
                raw_mp_case,
                parsed_mp_in,
                ("plugins", "*", "version"),
                "1.0.0",
                "2.0.0",
                2,
                verify_full_loads=True,
            )
            is None
        )
        assert (
            versions._try_snapshot_verified_splice(
                raw_mp_case,
                parsed_mp_in,
                ("plugins", "*", "version"),
                "1.0.0",
                "2.0.0",
                2,
            )
            is None
        )
        mp_f6_path.write_bytes(raw_mp_case)
        versions.set_group_version(single_grp_dir, "qr_f6_multi", "2.0.0")
        assert mp_f6_path.read_bytes() == (
            json.dumps(parsed_mp_in, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")


def _build_synthetic_midx_v1(
    pack_idx_names: list[str],
    entries: list[tuple[bytes, int, int]],
    *,
    force_loff: bool = False,
    hash_version: int = 1,
    version: int = 1,
    magic: bytes = b"MIDX",
    omit_loff: bool = False,
) -> bytes:
    """Build a Git `MIDX` v1 binary buffer with `PNAM`, `OIDF`, `OIDL`, `OOFF`, and optional `LOFF`."""
    import struct

    sorted_entries = sorted(entries, key=lambda item: item[0])
    pnam = bytearray()
    for name in pack_idx_names:
        pnam.extend(name.encode("utf-8") + b"\x00")
    while len(pnam) & 3:
        pnam.append(0)

    counts = [0] * 256
    oidl = bytearray()
    ooff = bytearray()
    loff = bytearray()
    for raw_oid, pack_id, pack_off in sorted_entries:
        assert len(raw_oid) == 20
        counts[raw_oid[0]] += 1
        oidl.extend(raw_oid)
        if force_loff or pack_off >= 0x80000000:
            large_idx = len(loff) // 8
            loff.extend(struct.pack(">Q", pack_off))
            ooff.extend(struct.pack(">2I", pack_id, 0x80000000 | large_idx))
        else:
            ooff.extend(struct.pack(">2I", pack_id, pack_off))

    oidf = bytearray()
    running = 0
    for c in counts:
        running += c
        oidf.extend(struct.pack(">I", running))

    chunk_list: list[tuple[bytes, bytes]] = [
        (b"PNAM", bytes(pnam)),
        (b"OIDF", bytes(oidf)),
        (b"OIDL", bytes(oidl)),
        (b"OOFF", bytes(ooff)),
    ]
    if loff and not omit_loff:
        chunk_list.append((b"LOFF", bytes(loff)))

    num_chunks = len(chunk_list)
    out = bytearray(magic + bytes([version, hash_version, num_chunks, 0]))
    out.extend(struct.pack(">I", len(pack_idx_names)))
    cur_off = 12 + (num_chunks + 1) * 12
    for cid, payload in chunk_list:
        out.extend(cid)
        out.extend(struct.pack(">Q", cur_off))
        cur_off += len(payload)
    out.extend(b"\x00\x00\x00\x00")
    out.extend(struct.pack(">Q", cur_off))
    for _cid, payload in chunk_list:
        out.extend(payload)
    out.extend(hashlib.sha1(out).digest())
    return bytes(out)


def test_wave9_midx_v1_zero_slurp_loff_unindexed_newer_pack_2slot_mru_and_corrupt_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_tpl = tmp_path / "empty_tpl"
    empty_tpl.mkdir()
    repo = tmp_path / "midx_repo"
    repo.mkdir()

    subprocess.run(
        ["git", "init", "--quiet", f"--template={empty_tpl}", "-b", "main"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    _write_version_group_files(repo, version="1.2.3")
    pack_dir = repo / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True, exist_ok=True)

    # Create 12 packs (`pack-00` .. `pack-11`) via fast-import + pack-objects, then write real Git `multi-pack-index`!
    fi_chunks: list[bytes] = []
    for idx in range(12):
        mark = idx + 1
        msg = f"midx commit {idx}".encode("ascii")
        hdr = (
            f"commit refs/heads/main\nmark :{mark}\nauthor ".encode("ascii")
            + _FAST_IMPORT_IDENT
            + b"\ncommitter "
            + _FAST_IMPORT_IDENT
            + f"\ndata {len(msg)}\n".encode("ascii")
            + msg
            + b"\n"
        )
        if mark > 1:
            hdr += f"from :{mark - 1}\n".encode("ascii")
        if idx == 0:
            files = _version_group_payloads("1.2.3")
            body = b"".join(
                f"M 100644 inline {rp}\ndata {len(pl)}\n".encode("ascii")
                + pl
                + b"\n"
                for rp, pl in files.items()
            )
        else:
            pl = f"STEP = {idx}\n".encode("ascii")
            body = (
                f"M 100644 inline scripts/s_{idx:02d}.py\ndata {len(pl)}\n".encode(
                    "ascii"
                )
                + pl
                + b"\n"
            )
        fi_chunks.append(hdr + body)
        if idx == 0:
            fi_chunks.append(_fi_tag("skills-v1.2.3", 1, "Skills 1.2.3"))

    marks_f = tmp_path / "midx_marks.txt"
    subprocess.run(
        [
            "git",
            "-c",
            "fastimport.unpackLimit=5000",
            "fast-import",
            "--quiet",
            "--date-format=raw",
            f"--export-marks={marks_f}",
        ],
        cwd=repo,
        input=b"".join(fi_chunks),
        capture_output=True,
        check=True,
        timeout=30,
    )
    mark_sha = {
        int(line.split()[0][1:]): line.split()[1]
        for line in marks_f.read_text(encoding="ascii").splitlines()
        if line.startswith(":")
    }

    objects_root = repo / ".git" / "objects"
    type_map = {b"commit": 1, b"tree": 2, b"blob": 3, b"tag": 4}
    seen_oids: set[bytes] = set()

    def _read_loose(oid_h: str) -> tuple[int, bytes]:
        full = zlib.decompress((objects_root / oid_h[:2] / oid_h[2:]).read_bytes())
        nul = full.index(b"\x00")
        t_nm = full[: full.index(b" ", 0, nul)]
        return type_map[t_nm], full[nul + 1 :]

    def _collect_tree(t_raw: bytes, dest: list[tuple[bytes, int, bytes]]) -> None:
        if t_raw in seen_oids:
            return
        seen_oids.add(t_raw)
        tt, tb = _read_loose(t_raw.hex())
        dest.append((t_raw, tt, tb))
        pos = 0
        while pos < len(tb):
            sp = tb.index(b" ", pos)
            md = tb[pos:sp]
            nl = tb.index(b"\x00", sp + 1)
            ch = tb[nl + 1 : nl + 21]
            pos = nl + 21
            if md == b"40000":
                _collect_tree(ch, dest)
            elif ch not in seen_oids:
                seen_oids.add(ch)
                ct, cb = _read_loose(ch.hex())
                dest.append((ch, ct, cb))

    for p_i in range(12):
        grp: list[tuple[bytes, int, bytes]] = []
        c_sha = mark_sha[p_i + 1]
        c_raw = bytes.fromhex(c_sha)
        seen_oids.add(c_raw)
        _, c_body = _read_loose(c_sha)
        grp.append((c_raw, 1, c_body))
        _collect_tree(bytes.fromhex(c_body[5:45].decode("ascii")), grp)
        if p_i == 0:
            t_sha = (
                (repo / ".git/refs/tags/skills-v1.2.3")
                .read_text(encoding="utf-8")
                .strip()
            )
            t_raw = bytes.fromhex(t_sha)
            seen_oids.add(t_raw)
            _, t_body = _read_loose(t_sha)
            grp.append((t_raw, 4, t_body))
        _write_rfc1950_pack_and_idx_v2(pack_dir, f"pack-{p_i:02d}", grp)

    for bdir in list(objects_root.iterdir()):
        if len(bdir.name) == 2 and bdir.is_dir():
            shutil.rmtree(bdir)

    subprocess.run(
        ["git", "pack-refs", "--all"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    (repo / ".git/refs/heads/main").unlink(missing_ok=True)
    (repo / ".git/refs/tags/skills-v1.2.3").unlink(missing_ok=True)
    subprocess.run(
        ["git", "multi-pack-index", "write"],
        cwd=repo,
        capture_output=True,
        check=True,
        timeout=30,
    )
    midx_file = pack_dir / "multi-pack-index"
    assert midx_file.is_file()
    orig_midx_bytes = midx_file.read_bytes()

    monkeypatch.setattr(weekly, "ROOT", repo)
    monkeypatch.setattr(weekly, "PLUGIN", repo / ".claude-plugin" / "plugin.json")
    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git
    monkeypatch.setattr(
        weekly,
        "git",
        lambda *a, **kw: (git_calls.append(a), real_git(*a, **kw))[1],
    )

    def _cli_plan() -> dict:
        with pytest.MonkeyPatch.context() as mp_c:
            mp_c.setattr(weekly, "_resolve_git_dirs", lambda _r: None)
            mp_c.setattr(weekly, "git", real_git)
            return weekly.plan(False)

    # 1. Valid `MIDX` v1 opens ZERO `.idx` files and spawns ZERO `git` subprocesses!
    opened_idx: list[str] = []
    real_open = os.open

    def tracking_open(path, flags, mode=0o777):
        p_s = os.fspath(path)
        if p_s.endswith(".idx"):
            opened_idx.append(os.path.basename(p_s))
        return real_open(path, flags, mode)

    with pytest.MonkeyPatch.context() as mp_o:
        mp_o.setattr(os, "open", tracking_open)
        res_midx, midx_ms = _best_of_ms(lambda: weekly.plan(False), repeats=3)
    assert midx_ms < 2500.0
    assert git_calls == []
    assert opened_idx == []
    assert res_midx == _cli_plan()
    assert res_midx["action"] == "skip"

    # 2. Newer unindexed `.pack` + `.idx` added AFTER `multi-pack-index` was written (touching `skills/`)
    # is searched alongside `MIDX` with ZERO `git` subprocesses!
    new_blob = b"---\nname: neatlogs-example\ndescription: Unindexed pack.\n---\n"
    new_blob_oid = hashlib.sha1(
        f"blob {len(new_blob)}\x00".encode("ascii") + new_blob
    ).digest()
    ex_tree = (
        b"100644 SKILL.md\x00" + new_blob_oid
    )
    ex_tree_oid = hashlib.sha1(
        f"tree {len(ex_tree)}\x00".encode("ascii") + ex_tree
    ).digest()
    skills_tree = b"40000 neatlogs-example\x00" + ex_tree_oid
    skills_tree_oid = hashlib.sha1(
        f"tree {len(skills_tree)}\x00".encode("ascii") + skills_tree
    ).digest()
    # Clone tip root tree replacing `skills` subtree OID with `skills_tree_oid`
    with weekly._FastPackStore(os.fspath(repo / ".git")) as st_tmp:
        tip_meta = st_tmp.read_commit_meta(mark_sha[12])
        assert tip_meta is not None
        old_root_body = st_tmp.read_tree_body(tip_meta[0])
        assert old_root_body is not None
    sp_sk = old_root_body.index(b"40000 skills\x00")
    oid_off = sp_sk + len(b"40000 skills\x00")
    new_root_body = (
        old_root_body[:oid_off] + skills_tree_oid + old_root_body[oid_off + 20 :]
    )
    new_root_oid = hashlib.sha1(
        f"tree {len(new_root_body)}\x00".encode("ascii") + new_root_body
    ).digest()
    new_commit_body = (
        f"tree {new_root_oid.hex()}\nparent {mark_sha[12]}\nauthor ".encode("ascii")
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + b"\n\nunindexed newer pack commit\n"
    )
    new_commit_oid = hashlib.sha1(
        f"commit {len(new_commit_body)}\x00".encode("ascii") + new_commit_body
    ).digest()
    extra_idx_p, extra_pack_p = _write_rfc1950_pack_and_idx_v2(
        pack_dir,
        "pack-99-extra",
        [
            (new_blob_oid, 3, new_blob),
            (ex_tree_oid, 2, ex_tree),
            (skills_tree_oid, 2, skills_tree),
            (new_root_oid, 2, new_root_body),
            (new_commit_oid, 1, new_commit_body),
        ],
    )
    (repo / ".git/refs/heads/main").write_text(
        f"{new_commit_oid.hex()}\n", encoding="utf-8"
    )
    git_calls.clear()
    res_extra = weekly.plan(False)
    assert git_calls == []
    assert res_extra == _cli_plan()
    assert res_extra["action"] == "publish"
    (repo / ".git/refs/heads/main").unlink()
    extra_idx_p.unlink()
    extra_pack_p.unlink()

    # 3. Synthetic 64-bit `LOFF` chunk lookup (>204 entries in one fanout bucket exercising
    # multi-step 20B pread + <=4 KiB leaf + 64-bit `LOFF` offset!) & missing/OOB `LOFF` fail-closed:
    loff_dir = tmp_path / "syn_loff"
    loff_dir.mkdir()
    (loff_dir / "pack-a.pack").write_bytes(b"PACK\x00\x00\x00\x02\x00\x00\x00\x00" + (b"\x00" * 40))
    many_b0 = [
        (bytes([0x42]) + idx.to_bytes(19, "big"), 0, 12 + idx)
        for idx in range(260)
    ]
    target_oid_64 = bytes([0x42]) + (259).to_bytes(19, "big")
    large_64_off = (1 << 33) + 4096
    many_b0[-1] = (target_oid_64, 0, large_64_off)
    midx_loff_bytes = _build_synthetic_midx_v1(
        ["pack-a.idx"], many_b0, force_loff=True
    )
    midx_loff_p = loff_dir / "multi-pack-index"
    midx_loff_p.write_bytes(midx_loff_bytes)
    loaded_loff = weekly._load_midx_v1(
        os.fspath(midx_loff_p), {"pack-a": os.fspath(loff_dir / "pack-a.pack")}
    )
    assert loaded_loff is not None and loaded_loff.has_loff is True
    try:
        assert loaded_loff.find_oid(target_oid_64) == (True, 0, large_64_off)
        assert loaded_loff.find_oid(bytes([0x42]) + (9999).to_bytes(19, "big")) == (
            True,
            -1,
            -1,
        )
    finally:
        loaded_loff.close()

    # Missing `LOFF` chunk when `0x80000000` bit is set fails closed (`(False, -1, -1)`):
    midx_no_loff_p = loff_dir / "midx-no-loff"
    midx_no_loff_p.write_bytes(
        _build_synthetic_midx_v1(
            ["pack-a.idx"], many_b0, force_loff=True, omit_loff=True
        )
    )
    loaded_bad_loff = weekly._load_midx_v1(
        os.fspath(midx_no_loff_p), {"pack-a": os.fspath(loff_dir / "pack-a.pack")}
    )
    assert loaded_bad_loff is not None
    try:
        assert loaded_bad_loff.find_oid(target_oid_64) == (False, -1, -1)
    finally:
        loaded_bad_loff.close()

    # 4. Corrupt `MIDX` (bad magic, SHA-256 `hash_version=2`, truncated, missing `.pack`, and orphan `.idx`)
    # ALL fail closed in `_FastPackStore` and fall back to `git` CLI cleanly!
    # 4a. Orphan `.idx` alongside valid `MIDX` fails closed with ZERO `os.open` calls!
    orphan_idx = pack_dir / "pack-orphan.idx"
    orphan_idx.write_bytes(b"\xfftOc\x00\x00\x00\x02" + (b"\x00" * 1064))
    open_calls_orphan: list[str] = []

    def track_orphan_open(path, flags, mode=0o777):
        if os.fspath(path).startswith(os.fspath(pack_dir)):
            open_calls_orphan.append(os.path.basename(os.fspath(path)))
        return real_open(path, flags, mode)

    with pytest.MonkeyPatch.context() as mp_orph:
        mp_orph.setattr(os, "open", track_orphan_open)
        st_orph = weekly._FastPackStore(os.fspath(repo / ".git"))
        assert st_orph._ensure_loaded() is False
        assert open_calls_orphan == []
    orphan_idx.unlink()

    # 4b. Bad magic, SHA-256 hash version 2, missing `.pack` in PNAM, and truncated file
    # fail closed in `_FastPackStore` and delegate to `git` CLI (`len(git_calls) >= 1`) with exact CLI parity!
    sha256_midx = bytearray(orig_midx_bytes)
    sha256_midx[5] = 2
    missing_pack_midx = _build_synthetic_midx_v1(
        ["pack-nonexistent.idx"], [(bytes([0x10]) * 20, 0, 12)]
    )
    for bad_midx in (
        b"BADX" + orig_midx_bytes[4:],
        bytes(sha256_midx),
        missing_pack_midx,
        orig_midx_bytes[:-24],
    ):
        os.chmod(midx_file, 0o644)
        midx_file.write_bytes(bad_midx)
        st_bad = weekly._FastPackStore(os.fspath(repo / ".git"))
        assert st_bad._ensure_loaded() is False
        git_calls.clear()
        try:
            got_bad = ("ok", weekly.plan(False))
        except RuntimeError as exc_bad:
            got_bad = ("err", type(exc_bad).__name__)
        assert len(git_calls) >= 1
        with pytest.MonkeyPatch.context() as mp_cli_bad:
            mp_cli_bad.setattr(weekly, "_resolve_git_dirs", lambda _r: None)
            mp_cli_bad.setattr(weekly, "git", real_git)
            try:
                exp_bad = ("ok", weekly.plan(False))
            except RuntimeError as exc_cli:
                exp_bad = ("err", type(exc_cli).__name__)
        assert got_bad == exp_bad

    os.chmod(midx_file, 0o644)
    midx_file.unlink()

    # 5. Aligned 20-byte `.idx` binary search (rejecting unaligned cross-boundary 20B byte splice!)
    # and 2-slot MRU (`_mru_slot`, `_mru_slot2`) zero-thrash alternating lookups!
    oid_a = bytes.fromhex("30" + "11" * 9 + "aa" * 10)
    oid_b = bytes.fromhex("30" + "bb" * 10 + "22" * 9)
    cross_boundary_oid = oid_a[10:] + oid_b[:10]
    assert len(cross_boundary_oid) == 20 and cross_boundary_oid[0] == 0xAA
    # Force `cross_boundary_oid[0] == 0x30` so it lands in the SAME fanout bucket `0x30`!
    oid_1 = bytes.fromhex("30" + "11" * 9 + "30" + "aa" * 9)
    oid_2 = bytes.fromhex("30" + "cc" * 10 + "22" * 9)
    fake_unaligned = oid_1[10:] + oid_2[:10]
    assert len(fake_unaligned) == 20 and fake_unaligned[0] == 0x30
    align_dir = tmp_path / "align_idx"
    align_dir.mkdir()
    a_pack, a_idx = _write_rfc1950_pack_and_idx_v2(
        align_dir,
        "pack-align",
        [(oid_1, 3, b"one"), (oid_2, 3, b"two")],
    )
    open_p = weekly._OpenPackV2(
        idx_path=os.fspath(a_idx),
        pack_path=os.fspath(a_pack),
        idx_size=a_idx.stat().st_size,
        pack_size=a_pack.stat().st_size,
    )
    try:
        assert fake_unaligned in a_idx.read_bytes()
        assert open_p.find_offset(fake_unaligned) == (True, -1)
        ok1, off1 = open_p.find_offset(oid_1)
        ok2, off2 = open_p.find_offset(oid_2)
        assert ok1 and off1 >= 12 and ok2 and off2 >= 12
    finally:
        open_p.close()

    # 2-slot MRU alternating lookups between pack-00 (tag) and pack-11 (HEAD) without MIDX:
    with weekly._FastPackStore(os.fspath(repo / ".git")) as store_2mru:
        raw_old = bytes.fromhex(mark_sha[1])
        raw_new = bytes.fromhex(mark_sha[12])
        assert store_2mru._locate_oid(raw_new)[1] >= 0
        assert store_2mru._locate_oid(raw_old)[1] >= 0
        find_calls = 0
        orig_find = weekly._OpenPackV2.find_offset

        def counting_find(self_p, roid):
            nonlocal find_calls
            find_calls += 1
            return orig_find(self_p, roid)

        with pytest.MonkeyPatch.context() as mp_f:
            mp_f.setattr(weekly._OpenPackV2, "find_offset", counting_find)
            for _ in range(10):
                assert store_2mru._locate_oid(raw_new)[1] >= 0
                assert store_2mru._locate_oid(raw_old)[1] >= 0
        # 20 alternating lookups across 12 packs touch at most 2 `.idx` lookups per call (<= 40, vs 120+ with 1-slot MRU)!
        assert find_calls <= 40


def test_qr9_f4_versions_float_values_and_even_6space_depth2_misindents_fallback_to_canonical_dumps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vdir = tmp_path / "qr9_f4"
    vdir.mkdir()
    monkeypatch.setitem(
        versions.VERSION_GROUPS,
        "qr9_f4_grp",
        {"manifest.json": ("version",)},
    )
    mf = vdir / "manifest.json"

    bad_raws: list[tuple[str, bytes]] = [
        (
            "float_trailing_zeros",
            b'{\n  "version": "1.0.0",\n  "ratio": 1.00\n}\n',
        ),
        (
            "float_exponent",
            b'{\n  "version": "1.0.0",\n  "limit": 1e5\n}\n',
        ),
        (
            "neg_zero_int",
            b'{\n  "version": "1.0.0",\n  "offset": -0\n}\n',
        ),
        (
            "even_6space_depth2_dict",
            b'{\n  "version": "1.0.0",\n  "meta": {\n      "k": "v",\n      "k2": "v2"\n  }\n}\n',
        ),
        (
            "even_2space_depth2_dict",
            b'{\n  "version": "1.0.0",\n  "meta": {\n  "k": "v"\n  }\n}\n',
        ),
        (
            "even_4space_close_brace_depth1",
            b'{\n  "version": "1.0.0",\n  "meta": {\n    "k": "v"\n    }\n}\n',
        ),
    ]

    for label, base_raw in bad_raws:
        for pad_len in (0, 4_096):
            raw_in = (
                base_raw[:-2] + b',\n  "pad": "' + (b"x" * pad_len) + b'"\n}\n'
                if pad_len
                else base_raw
            )
            mf.write_bytes(raw_in)
            payloads: dict[str, dict] = {}
            versions.group_versions(vdir, "qr9_f4_grp", payloads)
            mut = json.loads(raw_in)
            mut["version"] = "2.0.0"
            assert (
                versions._try_snapshot_verified_splice(
                    raw_in, mut, ("version",), "1.0.0", "2.0.0", 1
                )
                is None
            ), (label, pad_len)
            assert (
                versions._try_surgical_splice(
                    raw_in,
                    mut,
                    ("version",),
                    "1.0.0",
                    "2.0.0",
                    1,
                    verify_full_loads=True,
                )
                is None
            ), (label, pad_len)
            versions.set_group_version(vdir, "qr9_f4_grp", "2.0.0", payloads)
            expected = (
                json.dumps(mut, indent=2, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            assert mf.read_bytes() == expected, (label, pad_len)


def test_w10c_stratified_tree_bsearch_real_marketplace_c_splicer_and_in_memory_midx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Win 10C-1: Stratified 16-anchor `>= 32 KiB` Git tree binary search + `< 32 KiB` alignment parity
    # including hostile 20B OIDs (`\x00` + `40000 m_fake_oid_pad` + `100644 o_eat3`), `rec0` & `rec_hi`
    # boundary hits, directory vs file `base_name_compare` gap > 1 KiB, and unsorted/malformed fallbacks!
    def _te(mode: bytes, name: bytes, oid: bytes) -> bytes:
        assert len(oid) == 20
        return mode + b" " + name + b"\x00" + oid

    def _tkey(item: tuple[bytes, bytes, bytes]) -> bytes:
        return (item[1] + b"/") if item[0] in (b"40000", b"040000") else item[1]

    hostile_oid_nul = b"\x22" * 10 + b"\x00" + b"\x22" * 9
    hostile_oid_mode = b"40000 m_fake_oid_pad"
    hostile_oid_pig = b"100644 pig\x00123456789"
    big_items: list[tuple[bytes, bytes, bytes]] = [
        (b"40000", b".claude-plugin", b"\x10" * 20),
        (b"100644", b"CHANGELOG.md", b"\x11" * 20),
        (b"100644", b"README.md", b"\x12" * 20),
        (b"40000", b"contracts", b"\x13" * 20),
        (b"100644", b"eat", hostile_oid_nul),
        (b"40000", b"eat2", hostile_oid_mode),
        (b"100644", b"o_eat3", hostile_oid_pig),
        (b"100644", b"pig", b"\x33" * 20),
        (b"100644", b"skills!bang", b"\x34" * 20),
        (b"40000", b"skills", b"\x35" * 20),
        (b"100644", b"skills0", b"\x36" * 20),
        (b"100755", b"zz-tail.sh", b"\x37" * 20),
    ]
    for i in range(60):
        big_items.append(
            (b"100644", f"skills-{i:03d}.txt".encode("ascii"), b"\x38" * 20)
        )
    for i in range(1500):
        oid = hostile_oid_nul if (i & 3) == 0 else hashlib.sha1(f"e{i}".encode()).digest()
        big_items.append(
            (b"100644", f" entry-pad-{i:04d}.ts".strip().encode("ascii"), oid)
        )
    big_items.sort(key=_tkey)
    big_body = b"".join(_te(m, nm, o) for m, nm, o in big_items)
    assert len(big_body) >= weekly._TREE_STRATIFIED_BSEARCH_MIN_BYTES

    wanted_set = frozenset(
        {
            b".claude-plugin",
            b"CHANGELOG.md",
            b"README.md",
            b"contracts",
            b"eat",
            b"eat2",
            b"o_eat3",
            b"pig",
            b"skills",
            b"skills0",
            b"zz-tail.sh",
            b"absent-key",
        }
    )
    expected_big = weekly._parse_tree_body_subset(big_body, wanted_set)
    got_big, tree_ms = _best_of_ms(
        lambda: weekly._lookup_tree_body_subset(big_body, wanted_set),
        repeats=5,
    )
    assert tree_ms < 2500.0
    assert got_big == expected_big
    assert got_big[b"o_eat3"] == (b"100644", hostile_oid_pig)
    assert got_big[b"skills"] == (b"40000", b"\x35" * 20)

    # Local unsorted swap inside `>= 32 KiB` tree fails closed to linear `_parse_tree_body_subset`:
    swapped_items = list(big_items)
    mid_i = len(swapped_items) // 2
    swapped_items[mid_i], swapped_items[mid_i + 1] = (
        swapped_items[mid_i + 1],
        swapped_items[mid_i],
    )
    swapped_body = b"".join(_te(m, nm, o) for m, nm, o in swapped_items)
    assert weekly._lookup_tree_body_subset(
        swapped_body, wanted_set
    ) == weekly._parse_tree_body_subset(swapped_body, wanted_set)
    assert weekly._lookup_tree_body_subset(swapped_body[:-3], wanted_set) is None

    # 2. Win 10C-2: Real-schema `marketplace.json` (`keywords` varying lengths + `author` sub-dict)
    # C regex verifier & zero-full-`json.loads` splicer + negative adversarial controls!
    vdir = tmp_path / "w10c_versions"
    vdir.mkdir()
    kw_variants = (
        ["neatlogs", "llm", "observability", "tracing", "agents", "python", "sdk"],
        ["neatlogs", "typescript", "nodejs", "openai", "anthropic", "vercel", "mcp", "sdk"],
        ["neatlogs", "go"],
        ["neatlogs", "cli", "public-api", "traces", "evals"],
    )
    real_mp_doc = {
        "$schema": "https://anthropic.com/claude-code/marketplace.schema.json",
        "name": "neatlogs",
        "description": "AI agent skills for NeatLogs — observability and tracing.",
        "owner": {"name": "NeatLogs", "email": "support@example.invalid"},
        "plugins": [
            {
                "name": f"neatlogs-plugin-{idx:04d}",
                "source": ".",
                "description": f"Plugin {idx:04d} — semantic spans, hooks, and wrappers.",
                "version": "1.2.13",
                "category": "observability",
                "keywords": list(kw_variants[idx % len(kw_variants)]),
                "author": {
                    "name": "NeatLogs",
                    "email": "support@example.invalid",
                },
                "homepage": "https://neatlogs.com",
                "repository": "https://github.com/neatlogs/skills",
                "license": "MIT",
            }
            for idx in range(600)
        ],
    }
    mp_raw = (
        json.dumps(real_mp_doc, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    mp_file = vdir / "marketplace.json"
    mp_file.write_bytes(mp_raw)

    monkeypatch.setitem(
        versions.VERSION_GROUPS,
        "w10c_real_mp",
        {"marketplace.json": ("plugins", "*", "version")},
    )

    probed = versions._fast_probe_3key(mp_raw, ("plugins", "*", "version"))
    assert probed is not None
    assert probed[2] == 600 and probed[3] == "1.2.13"

    # Verify `set_group_version(..., payloads=None)` runs ZERO full `json.loads` and ZERO `json.dumps`!
    full_loads_lengths: list[int] = []
    dumps_calls = 0
    real_loads = json.loads
    real_dumps = json.dumps

    def tracking_loads(s, *a, **kw):
        full_loads_lengths.append(len(s))
        return real_loads(s, *a, **kw)

    def tracking_dumps(*a, **kw):
        nonlocal dumps_calls
        dumps_calls += 1
        return real_dumps(*a, **kw)

    with pytest.MonkeyPatch.context() as mp_j:
        mp_j.setattr(json, "loads", tracking_loads)
        mp_j.setattr(json, "dumps", tracking_dumps)
        _, set_none_ms = _best_of_ms(
            lambda: versions.set_group_version(vdir, "w10c_real_mp", "1.2.14"),
            repeats=1,
        )
        assert set_none_ms < 2500.0
        assert dumps_calls == 0
        # Only the ~1 KiB `shell_raw` (outer shell + item_0) was passed to `json.loads`, NEVER full `mp_raw`!
        assert all(ln < 4096 for ln in full_loads_lengths)

        # Same-version no-op: still ZERO `json.dumps` and ZERO full `json.loads`!
        full_loads_lengths.clear()
        versions.set_group_version(vdir, "w10c_real_mp", "1.2.14")
        assert dumps_calls == 0
        assert all(ln < 4096 for ln in full_loads_lengths)

    expected_14 = mp_raw.replace(
        b'"version": "1.2.13"', b'"version": "1.2.14"'
    )
    assert mp_file.read_bytes() == expected_14

    # Adversarial `_fast_probe_3key` negative controls (escapes, CRLF, tab indents,
    # duplicate nested/author keys, extra item key violating newline-quote identity, non-uniform version):
    bad_3key_cases = [
        mp_raw.replace(b"\n", b"\r\n"),
        mp_raw.replace(b'"MIT"', b'"MIT\\t"'),
        mp_raw.replace(b'      "license": "MIT"', b'\t"license": "MIT"', 1),
        mp_raw.replace(
            b'"email": "support@example.invalid"\n      }',
            b'"email": "support@example.invalid",\n        "name": "DupAuthor"\n      }',
            1,
        ),
        mp_raw.replace(
            b'"license": "MIT"\n    }',
            b'"license": "MIT",\n      "extra": "1"\n    }',
            1,
        ),
        mp_raw.replace(b'"version": "1.2.13"', b'"version": "0.9.0"', 1),
    ]
    for bad_3k in bad_3key_cases:
        assert (
            versions._fast_probe_3key(bad_3k, ("plugins", "*", "version"))
            is None
        )
        mp_file.write_bytes(bad_3k)
        versions.set_group_version(vdir, "w10c_real_mp", "2.0.0")
        parsed_canon = json.loads(bad_3k)
        versions._assign(parsed_canon, ("plugins", "*", "version"), "2.0.0")
        assert mp_file.read_bytes() == (
            json.dumps(parsed_canon, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")

    # Unescaped control char / raw newline inside string and invalid UTF-8 are rejected by `_fast_probe_3key`
    # and raise `JSONDecodeError` / `UnicodeDecodeError` in `set_group_version`:
    last_mit = mp_raw.rfind(b'"MIT"')
    raw_nl_in_str = mp_raw[:last_mit] + b'"MI\nT"' + mp_raw[last_mit + 5 :]
    for illegal_raw in (
        mp_raw.replace(b'"MIT"', b'"MIT\t"', 1),
        raw_nl_in_str,
        mp_raw.replace(b'"MIT"', b'"MIT\xff"', 1),
    ):
        assert (
            versions._fast_probe_3key(illegal_raw, ("plugins", "*", "version"))
            is None
        )
        mp_file.write_bytes(illegal_raw)
        with pytest.raises(ValueError):
            versions.set_group_version(vdir, "w10c_real_mp", "2.0.0")

    # 3. Win 10C-3: In-memory `<= 16 MiB` `MIDX` (`fd == -1`, `midx_buf` buffered), `fake_unaligned`
    # cross-boundary 20B rejection in `_MultiPackIndexV1.find_oid` & `_CommitGraphV1.find_oid_index`,
    # and `commit_graph` `FROM_TAG` `tag_queue` skip when `tag_cg_idx >= 0`!
    midx_d = tmp_path / "w10c_midx"
    midx_d.mkdir()
    (midx_d / "pack-u.pack").write_bytes(
        b"PACK\x00\x00\x00\x02\x00\x00\x00\x00" + (b"\x00" * 40)
    )
    m_oid_1 = bytes.fromhex("42" + "11" * 9 + "42" + "aa" * 9)
    m_oid_2 = bytes.fromhex("42" + "cc" * 10 + "22" * 9)
    m_fake_unaligned = m_oid_1[10:] + m_oid_2[:10]
    assert len(m_fake_unaligned) == 20 and m_fake_unaligned[0] == 0x42
    midx_bytes = _build_synthetic_midx_v1(
        ["pack-u.idx"], [(m_oid_1, 0, 12), (m_oid_2, 0, 28)]
    )
    assert m_fake_unaligned in midx_bytes
    midx_p = midx_d / "multi-pack-index"
    midx_p.write_bytes(midx_bytes)

    midx_mem = weekly._load_midx_v1(
        os.fspath(midx_p), {"pack-u": os.fspath(midx_d / "pack-u.pack")}
    )
    assert midx_mem is not None
    assert midx_mem.fd == -1 and midx_mem.midx_buf is not None
    assert midx_mem.find_oid(m_fake_unaligned) == (True, -1, -1)
    assert midx_mem.find_oid(m_oid_1) == (True, 0, 12)
    assert midx_mem.find_oid(m_oid_2) == (True, 0, 28)
    midx_mem.close()

    # Streaming `pread` fallback when `st_size > _IDX_IN_MEMORY_MAX_BYTES`:
    with pytest.MonkeyPatch.context() as mp_lim:
        mp_lim.setattr(weekly, "_IDX_IN_MEMORY_MAX_BYTES", 32)
        midx_stream = weekly._load_midx_v1(
            os.fspath(midx_p), {"pack-u": os.fspath(midx_d / "pack-u.pack")}
        )
        assert midx_stream is not None
        try:
            assert midx_stream.fd >= 0 and midx_stream.midx_buf is None
            assert midx_stream.find_oid(m_fake_unaligned) == (True, -1, -1)
            assert midx_stream.find_oid(m_oid_1) == (True, 0, 12)
            assert midx_stream.find_oid(m_oid_2) == (True, 0, 28)
        finally:
            midx_stream.close()

