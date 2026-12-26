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
from versions import group_versions  # noqa: E402

_FAST_IMPORT_IDENT = b"Release Test <release-test@example.invalid> 1700000000 +0000"
_SEED_FIXTURE_SHAS: dict[Path, dict[str, str]] = {}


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
    t0 = time.perf_counter()
    result = weekly.plan(False)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert result == {"action": "skip", "version": "1.2.3", "baseline": "skills-v1.2.3"}
    assert git_calls == []
    assert elapsed_ms < 200.0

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
    # Must copy `.git/objects` before running `git gc` so `_seed_repo` loose objects stay untouched.
    repo = _clone_seed(_seed_repo, tmp_path, copy_objects=True, name="gc_repo")
    # Pin reachable branches before `git gc` so non-release, release-bump, and diverged commits get packed too.
    heads_dir = repo / ".git" / "refs" / "heads"
    (heads_dir / "_keep_non_rel").write_text(f"{shas['c_non_rel']}\n", encoding="utf-8")
    (heads_dir / "_keep_rel").write_text(f"{shas['c_rel']}\n", encoding="utf-8")
    (heads_dir / "_keep_div").write_text(f"{shas['c_2_0_0']}\n", encoding="utf-8")
    (repo / ".git" / "refs" / "tags" / "_keep_t_2_0_0").write_text(
        f"{shas['t_2_0_0']}\n", encoding="utf-8"
    )
    subprocess.run(["git", "pack-refs", "--all"], cwd=repo, check=True, timeout=30)
    subprocess.run(["git", "repack", "-adq"], cwd=repo, check=True, timeout=30)

    pack_dir = repo / ".git" / "objects" / "pack"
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

    # 3. Packed HEAD != packed tag (non-release commit): cleanly falls back to git CLI!
    (heads_dir / "main").write_text(f"{shas['c_non_rel']}\n", encoding="utf-8")
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.3",
        "baseline": "skills-v1.2.3",
    }
    assert [c[0] for c in git_calls] == ["merge-base", "diff-tree"]
    git_calls.clear()

    # 4. Packed HEAD != packed tag (release-path bump commit): cleanly falls back to git CLI!
    (heads_dir / "main").write_text(f"{shas['c_rel']}\n", encoding="utf-8")
    assert weekly.plan(False) == {
        "action": "publish",
        "version": "1.2.4",
        "bump": True,
        "commit": True,
        "baseline": "skills-v1.2.3",
    }
    assert [c[0] for c in git_calls] == ["merge-base", "diff-tree"]
    git_calls.clear()

    # 5. Packed diverged non-ancestor tag: cleanly falls back to git merge-base and raises ValueError!
    (repo / ".git" / "refs" / "tags" / "skills-v2.0.0").write_text(
        f"{shas['t_2_0_0']}\n", encoding="utf-8"
    )
    with pytest.raises(
        ValueError, match=r"latest release tag skills-v2\.0\.0 is not an ancestor of HEAD"
    ):
        weekly.plan(False)
    # Loose tag file pointing to packed annotated tag object falls back to rev-parse + merge-base.
    assert [c[0] for c in git_calls] == ["rev-parse", "merge-base"]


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
    # Verify publish-skills.yml enables pip cache keyed on requirements-ci.txt matching validate-skills.yml.
    publish_wf = (ROOT / ".github" / "workflows" / "publish-skills.yml").read_text(
        encoding="utf-8"
    )
    assert 'cache: "pip"' in publish_wf
    assert "cache-dependency-path: requirements-ci.txt" in publish_wf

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
