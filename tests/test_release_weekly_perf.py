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
    subprocess.run(["git", "pack-refs", "--all"], cwd=repo, check=True, timeout=30)
    subprocess.run(
        ["git", "repack", "-a", "-d", "-q", "--depth=20", "--window=20"],
        cwd=repo,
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

    # Create 32 historical packs (`pack-00` .. `pack-31`) that must NOT be opened during planning!
    prev_sha: str | None = None
    for p_idx in range(32):
        fi_chunks: list[bytes] = []
        for c_idx in range(4):
            mark = c_idx + 1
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
            if c_idx == 0 and prev_sha is not None:
                hdr += f"from {prev_sha}\n".encode("ascii")
            elif c_idx > 0:
                hdr += f"from :{c_idx}\n".encode("ascii")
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
            fi_chunks.append(hdr + body)
        subprocess.run(
            ["git", "fast-import", "--quiet", "--date-format=raw"],
            cwd=repo,
            input=b"".join(fi_chunks),
            check=True,
            timeout=30,
        )
        prev_sha = (repo / ".git" / "refs" / "heads" / "main").read_text(encoding="utf-8").strip()
        _pack_current_loose(f"pack-{p_idx:02d}")

    # Pack 32: baseline release commit + annotated tag skills-v1.2.3.
    assert prev_sha is not None
    base_msg = b"release 1.2.3 baseline"
    tag_msg = b"Annotated Skills 1.2.3"
    fi_32 = (
        b"commit refs/heads/main\nmark :1\nauthor "
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(base_msg)}\n".encode("ascii")
        + base_msg
        + f"\nfrom {prev_sha}\n".encode("ascii")
        + b"M 100644 inline scripts/tool.py\ndata 12\nVALUE = 100\n\n"
        + b"tag skills-v1.2.3\nfrom :1\ntagger "
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(tag_msg)}\n".encode("ascii")
        + tag_msg
        + b"\n"
    )
    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=fi_32,
        check=True,
        timeout=30,
    )
    base_tag_commit = (
        (repo / ".git" / "refs" / "heads" / "main").read_text(encoding="utf-8").strip()
    )
    _pack_current_loose("pack-32")

    # Pack 33: 11 side commits + a 12-parent octopus merge commit (header > 620 bytes!).
    fi_33_parts: list[bytes] = []
    for s_idx in range(1, 12):
        s_msg = f"side branch {s_idx}".encode("ascii")
        s_pl = f"# side {s_idx}\n".encode("ascii")
        fi_33_parts.append(
            f"commit refs/heads/_side_{s_idx}\nmark :{s_idx}\nauthor ".encode("ascii")
            + _FAST_IMPORT_IDENT
            + b"\ncommitter "
            + _FAST_IMPORT_IDENT
            + f"\ndata {len(s_msg)}\n".encode("ascii")
            + s_msg
            + f"\nfrom {base_tag_commit}\n".encode("ascii")
            + f"M 100644 inline scripts/side_{s_idx}.py\ndata {len(s_pl)}\n".encode("ascii")
            + s_pl
            + b"\n"
        )
    octo_msg = b"chore: 12-parent octopus merge commit"
    merge_lines = b"".join(f"merge :{s_idx}\n".encode("ascii") for s_idx in range(1, 12))
    fi_33_parts.append(
        b"commit refs/heads/main\nmark :20\nauthor "
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(octo_msg)}\n".encode("ascii")
        + octo_msg
        + f"\nfrom {base_tag_commit}\n".encode("ascii")
        + merge_lines
        + b"M 100644 inline scripts/octo.py\ndata 9\nOCTO = 1\n\n"
    )
    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=b"".join(fi_33_parts),
        check=True,
        timeout=30,
    )
    for s_idx in range(1, 12):
        (repo / ".git" / "refs" / "heads" / f"_side_{s_idx}").unlink()
    octo_sha = (repo / ".git" / "refs" / "heads" / "main").read_text(encoding="utf-8").strip()
    _pack_current_loose("pack-33")

    # Pack 34 (newest): 300 KiB (> _MAX_PACK_OBJECT_BYTES = 256 KiB) changelog commit updating skills/!
    huge_commit_msg = (
        "feat: update skill with 300 KiB release changelog body\n\n"
        + ("- Detailed release changelog line for verification.\n" * 6200)
    ).encode("utf-8")
    assert len(huge_commit_msg) > 300_000 > weekly._MAX_PACK_OBJECT_BYTES
    updated_skill_b = (
        b"---\nname: neatlogs-example\ndescription: Updated in 300KB commit.\n---\n\n# Updated\n"
    )
    fi_34 = (
        b"commit refs/heads/main\nmark :1\nauthor "
        + _FAST_IMPORT_IDENT
        + b"\ncommitter "
        + _FAST_IMPORT_IDENT
        + f"\ndata {len(huge_commit_msg)}\n".encode("ascii")
        + huge_commit_msg
        + f"\nfrom {octo_sha}\n".encode("ascii")
        + f"M 100644 inline skills/neatlogs-example/SKILL.md\ndata {len(updated_skill_b)}\n".encode(
            "ascii"
        )
        + updated_skill_b
        + b"\n"
    )
    subprocess.run(
        ["git", "fast-import", "--quiet", "--date-format=raw"],
        cwd=repo,
        input=fi_34,
        check=True,
        timeout=30,
    )
    _pack_current_loose("pack-34")
    subprocess.run(["git", "pack-refs", "--all"], cwd=repo, check=True, timeout=30)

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

    # ~2.5 MiB multi-thousand-plugin array manifest + ~2.5 MiB single-key manifest
    array_doc = {
        "name": "neatlogs",
        "description": "Multi-MB marketplace — UTF-8 em-dash parity.",
        "plugins": [
            {
                "name": f"neatlogs-plugin-{idx:05d}",
                "source": ".",
                "description": "x" * 170,
                "version": "1.0.0",
            }
            for idx in range(8500)
        ],
    }
    single_doc = {
        "name": "launch-support",
        "channel": "stable",
        "skills_version": "1.0.0",
        "matrix": [f"entry-{idx:05d}-" + ("y" * 190) for idx in range(10000)],
    }

    mp_path = bench_dir / "marketplace.json"
    sm_path = bench_dir / "support.json"
    mp_initial = (json.dumps(array_doc, indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    sm_initial = (json.dumps(single_doc, indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    assert len(mp_initial) > 2_000_000
    assert len(sm_initial) > 2_000_000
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

    # 1. Measure _try_surgical_splice directly on both >2 MiB manifests (< 2000.0 ms).
    for item in array_doc["plugins"]:
        item["version"] = "1.0.1"
    single_doc["skills_version"] = "1.0.1"

    spliced_mp, mp_ms = _best_of_ms(
        lambda: versions._try_surgical_splice(
            mp_initial,
            array_doc,
            ("plugins", "*", "version"),
            "1.0.0",
            "1.0.1",
            8500,
            verify_full_loads=True,
        ),
        repeats=3,
    )
    assert spliced_mp is not None
    assert mp_ms < 2000.0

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

    # 2. End-to-end set_group_version (both disk-only and pre-loaded payloads) produces canonical bytes.
    payloads: dict[str, dict] = {}
    assert {v for _, v in versions.group_versions(bench_dir, "multi_mb_test", payloads)} == {
        "1.0.0"
    }
    versions.set_group_version(bench_dir, "multi_mb_test", "1.0.1", payloads)
    assert mp_path.read_bytes() == (
        json.dumps(array_doc, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    assert sm_path.read_bytes() == (
        json.dumps(single_doc, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")

    # 3. Caller in-memory metadata mutation on >64 KiB single-key AND multi-key manifests
    # (nested edit inside data[keys[0]], deleted top-level key, and numeric prefix 10 -> 1)
    # ALWAYS falls back to json.dumps cleanly without dropping caller mutations!
    mp_doc_base = json.loads(mp_path.read_bytes())
    mp_doc_base["count"] = 10
    mp_doc_base["obsolete_meta"] = "drop-me"
    mp_path.write_bytes(
        (json.dumps(mp_doc_base, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    )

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
    # and set_group_version(payloads=None) canonicalizes via json.dumps!
    mp_canonical = mp_path.read_bytes()
    mid_colon = mp_canonical.find(b'": "', 500_000)
    assert mid_colon > 4096
    mp_noncanonical = (
        mp_canonical[:mid_colon] + b'":  "' + mp_canonical[mid_colon + 4 :]
    )
    mp_path.write_bytes(mp_noncanonical)
    expected_103 = json.loads(mp_noncanonical)
    for item in expected_103["plugins"]:
        item["version"] = "1.0.3"
    assert (
        versions._try_surgical_splice(
            mp_noncanonical,
            expected_103,
            ("plugins", "*", "version"),
            "1.0.2",
            "1.0.3",
            len(expected_103["plugins"]),
            verify_full_loads=True,
        )
        is None
    )
    versions.set_group_version(bench_dir, "multi_mb_test", "1.0.3")
    assert mp_path.read_bytes() == (
        json.dumps(expected_103, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")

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
    subprocess.run(["git", "pack-refs", "--all"], cwd=repo, check=True, timeout=30)
    subprocess.run(
        ["git", "repack", "-a", "-d", "-q"],
        cwd=repo,
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["git", "commit-graph", "write", "--reachable"],
        cwd=repo,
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
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Release Test"],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "init v1.0.0"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "tag", "skills-v1.0.0"], check=True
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
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "touch skills"],
        check=True,
    )
    head_tree = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True
    ).strip()
    subprocess.run(
        ["git", "-C", str(repo), "replace", head_tree, tag_tree],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "pack-refs", "--all", "--prune"],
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






