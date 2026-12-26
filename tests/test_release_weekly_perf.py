"""Release planner tests for tag discovery, fast-path diffing, ancestry guards, and C-locale safety."""
from __future__ import annotations

import inspect
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RELEASE_DIR = ROOT / "scripts" / "release"
if str(RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(RELEASE_DIR))
import weekly  # noqa: E402
from versions import group_versions  # noqa: E402


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Release Test",
        "GIT_AUTHOR_EMAIL": "release-test@example.invalid",
        "GIT_COMMITTER_NAME": "Release Test",
        "GIT_COMMITTER_EMAIL": "release-test@example.invalid",
    }
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
        timeout=30,
    )


def _write_version_group_files(repo: Path, version: str = "1.2.3") -> None:
    (repo / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (repo / "contracts").mkdir(parents=True, exist_ok=True)
    (repo / "skills" / "neatlogs-example").mkdir(parents=True, exist_ok=True)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)

    # Include non-ASCII UTF-8 em-dash (0xe2 0x80 0x94) matching real .claude-plugin/plugin.json.
    (repo / ".claude-plugin" / "plugin.json").write_text(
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
        + "\n",
        encoding="utf-8",
    )
    (repo / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps(
            {
                "name": "neatlogs",
                "description": "Synthetic marketplace — UTF-8 em-dash.",
                "plugins": [{"name": "neatlogs-skills", "source": ".", "version": version}],
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "contracts" / "launch-support-manifest.json").write_text(
        json.dumps({"skills_version": version}, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo / "skills" / "neatlogs-example" / "SKILL.md").write_text(
        "---\nname: neatlogs-example\ndescription: Synthetic skill.\n---\n\n# Skill\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Synthetic README\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    (repo / "scripts" / "tool.py").write_text("VALUE = 1\n", encoding="utf-8")


@pytest.fixture(scope="module")
def _seed_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = tmp_path_factory.mktemp("weekly_seed") / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _write_version_group_files(repo, version="1.2.3")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial release")
    _git(repo, "tag", "-a", "skills-v1.2.3", "-m", "Skills 1.2.3")
    return repo


def _clone_seed(seed_repo: Path, tmp_path: Path) -> Path:
    dst = tmp_path / "repo"
    shutil.copytree(seed_repo, dst)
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
    _seed_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(weekly, "ROOT", _seed_repo)

    git_calls: list[tuple[str, ...]] = []
    real_git = weekly.git

    def counting_git(*args: str, **kwargs):
        git_calls.append(args)
        return real_git(*args, **kwargs)

    monkeypatch.setattr(weekly, "git", counting_git)

    result = weekly.plan(False)
    assert result == {"action": "skip", "version": "1.2.3", "baseline": "skills-v1.2.3"}
    assert len(git_calls) == 1
    assert git_calls[0][0] == "rev-parse"


def test_tag_discovery_across_loose_packed_refs_worktree_and_reftable_fallback(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone_seed(_seed_repo, tmp_path)
    # Add non-semver and non-skills tags that must be ignored.
    _git(repo, "tag", "-a", "app-v9.9.9", "-m", "Other product tag")
    _git(repo, "tag", "skills-v1.2.99-rc1")

    # Pack all existing refs so skills-v1.2.3 lives exclusively in packed-refs.
    _git(repo, "pack-refs", "--all", "--prune")
    assert not (repo / ".git" / "refs" / "tags" / "skills-v1.2.3").exists()
    assert (repo / ".git" / "packed-refs").is_file()

    monkeypatch.setattr(weekly, "ROOT", repo)
    assert weekly.latest_tag() == ("1.2.3", "skills-v1.2.3")

    # Simulate reftable directory presence -> cleanly falls back to `git tag --list`.
    reftable_dir = repo / ".git" / "reftable"
    reftable_dir.mkdir()
    assert weekly._resolve_git_common_dir(repo) is None
    assert weekly.latest_tag() == ("1.2.3", "skills-v1.2.3")
    reftable_dir.rmdir()

    # Add a newer loose annotated tag (1.2.10 > 1.2.3) so semver tuple beats lexical order.
    (repo / "scripts" / "tool.py").write_text("VALUE = 2\n", encoding="utf-8")
    _write_version_group_files(repo, version="1.2.10")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "release 1.2.10")
    _git(repo, "tag", "-a", "skills-v1.2.10", "-m", "Skills 1.2.10")

    # Verify discovery from a linked git worktree (.git file -> gitdir + commondir).
    wt = tmp_path / "linked-worktree"
    _git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
    assert (wt / ".git").is_file()

    monkeypatch.setattr(weekly, "ROOT", wt)
    assert weekly.latest_tag() == ("1.2.10", "skills-v1.2.10")
    assert weekly.plan(False) == {
        "action": "skip",
        "version": "1.2.10",
        "baseline": "skills-v1.2.10",
    }


def test_head_ahead_skips_non_release_paths_and_bumps_release_paths(
    _seed_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone_seed(_seed_repo, tmp_path)
    monkeypatch.setattr(weekly, "ROOT", repo)

    # Commit touching only scripts/ (outside RELEASE_PATHS) must skip.
    (repo / "scripts" / "tool.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(repo, "add", "scripts/tool.py")
    _git(repo, "commit", "-m", "chore: internal script tweak")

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
    _git(repo, "add", "skills/neatlogs-example/SKILL.md")
    _git(repo, "commit", "-m", "feat: update skill")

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
    repo = _clone_seed(_seed_repo, tmp_path)
    _git(repo, "checkout", "-b", "side-release")
    _write_version_group_files(repo, version="2.0.0")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "diverged 2.0.0")
    _git(repo, "tag", "-a", "skills-v2.0.0", "-m", "Skills 2.0.0")

    # Return HEAD to main (where 2.0.0 is NOT an ancestor of HEAD).
    _git(repo, "checkout", "main")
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
    repo = _clone_seed(_seed_repo, tmp_path)
    rel_dir = repo / "scripts" / "release"
    rel_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts" / "release" / "weekly.py", rel_dir / "weekly.py")
    shutil.copy2(ROOT / "scripts" / "release" / "versions.py", rel_dir / "versions.py")
    # Also create a conflicting branch named skills-v1.2.3 ahead of the tag to verify
    # refs/tags/<tag> disambiguation in merge-base and diff-tree.
    _git(repo, "checkout", "-b", "skills-v1.2.3")
    (repo / "skills" / "neatlogs-example" / "SKILL.md").write_text(
        "---\nname: neatlogs-example\ndescription: Updated — em-dash.\n---\n\n# Updated\n",
        encoding="utf-8",
    )
    _git(repo, "add", "skills/neatlogs-example/SKILL.md")
    _git(repo, "commit", "-m", "feat: branch sharing tag name")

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
