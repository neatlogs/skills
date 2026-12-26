"""Plan and optionally apply the next daily Skills release."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from versions import group_versions, set_group_version  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / ".claude-plugin/plugin.json"
RELEASE_PATHS = ("skills", "contracts", ".claude-plugin", "README.md", "CHANGELOG.md")
GROUP = "skills"
VERSION = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_PACKED_SKILL_TAG_RE = re.compile(
    rb"^[0-9a-f]{40,64} refs/tags/(skills-v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))\r?$",
    re.MULTILINE,
)


def git(*args: str, check: bool = True, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=check,
        timeout=timeout,
    )


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_git_common_dir(root: Path) -> str | None:
    if "GIT_DIR" in os.environ or "GIT_COMMON_DIR" in os.environ:
        return None
    root_str = os.fspath(root)
    dot_git = os.path.join(root_str, ".git")
    try:
        st = os.stat(dot_git)
    except OSError:
        return None

    if stat.S_ISDIR(st.st_mode):
        git_dir = dot_git
    elif stat.S_ISREG(st.st_mode):
        try:
            with open(dot_git, encoding="utf-8") as fh:
                raw = fh.read().strip()
        except OSError:
            return None
        if not raw.startswith("gitdir:"):
            return None
        git_dir = os.path.normpath(os.path.join(root_str, raw[7:].strip()))
    else:
        return None

    try:
        with open(os.path.join(git_dir, "commondir"), encoding="utf-8") as fh:
            common_rel = fh.read().strip()
    except FileNotFoundError:
        common_dir = git_dir
    except OSError:
        return None
    else:
        common_dir = os.path.normpath(os.path.join(git_dir, common_rel))

    if os.path.exists(os.path.join(common_dir, "reftable")):
        return None
    return common_dir


def _is_entry_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file(follow_symlinks=False) or (
            entry.is_symlink() and entry.is_file()
        )
    except OSError:
        return False


def _discover_skill_tags(root: Path) -> list[tuple[tuple[int, int, int], str]]:
    common_dir = _resolve_git_common_dir(root)
    versions: list[tuple[tuple[int, int, int], str]] = []
    if common_dir is not None:
        seen: set[str] = set()
        version_fullmatch = VERSION.fullmatch
        try:
            with os.scandir(os.path.join(common_dir, "refs", "tags")) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith("skills-v"):
                        value = name[8:]
                        if version_fullmatch(value) and _is_entry_file(entry):
                            seen.add(name)
                            a, b, c = value.split(".")
                            versions.append(((int(a), int(b), int(c)), name))
        except FileNotFoundError:
            pass
        except OSError:
            versions.clear()
            common_dir = None

        if common_dir is not None:
            try:
                with open(os.path.join(common_dir, "packed-refs"), "rb") as fh:
                    packed = fh.read()
            except FileNotFoundError:
                packed = b""
            except OSError:
                versions.clear()
                packed = b""
            if b"refs/tags/skills-v" in packed:
                for match in _PACKED_SKILL_TAG_RE.finditer(packed):
                    name = match.group(1).decode("ascii")
                    if name not in seen:
                        seen.add(name)
                        a, b, c = name[8:].split(".")
                        versions.append(((int(a), int(b), int(c)), name))

    if not versions:
        for tag in git("tag", "--list", "skills-v*").stdout.splitlines():
            value = tag.removeprefix("skills-v")
            if VERSION.fullmatch(value):
                a, b, c = value.split(".")
                versions.append(((int(a), int(b), int(c)), tag))
    return versions


def _latest_tag_state() -> tuple[tuple[int, int, int], str, bool]:
    versions = _discover_skill_tags(ROOT)
    if not versions:
        raise ValueError("No previous Skills release tag")
    parts, tag = max(versions)
    rev = git("rev-parse", "HEAD^{commit}", f"refs/tags/{tag}^{{commit}}", check=False)
    commits = rev.stdout.splitlines() if rev.returncode == 0 else []
    if len(commits) != 2:
        raise RuntimeError(rev.stderr.strip() or f"unable to resolve HEAD and {tag}")
    if commits[0] == commits[1]:
        return parts, tag, True
    anc = git("merge-base", "--is-ancestor", f"refs/tags/{tag}", "HEAD", check=False)
    if anc.returncode == 1:
        raise ValueError(f"latest release tag {tag} is not an ancestor of HEAD")
    if anc.returncode != 0:
        raise RuntimeError(anc.stderr.strip() or f"git merge-base failed for {tag}")
    return parts, tag, False


def latest_tag() -> tuple[str, str]:
    parts, tag, _ = _latest_tag_state()
    return f"{parts[0]}.{parts[1]}.{parts[2]}", tag


def plan(apply: bool) -> dict:
    payloads: dict[str, dict] = {}
    entries = group_versions(ROOT, GROUP, payloads)
    plugin_data = payloads.get(".claude-plugin/plugin.json")
    if not isinstance(plugin_data, dict) or "version" not in plugin_data:
        raise KeyError("version")
    current = plugin_data["version"]
    if not isinstance(current, str) or not VERSION.fullmatch(current):
        raise ValueError("plugin version must be major.minor.patch")
    for path, version in entries:
        if version != current:
            raise ValueError(f"{path} version {version!r} differs from the plugin version {current}")

    previous_parts, tag, head_equals_tag = _latest_tag_state()
    a, b, c = current.split(".")
    current_parts = (int(a), int(b), int(c))
    if current_parts < previous_parts:
        previous = f"{previous_parts[0]}.{previous_parts[1]}.{previous_parts[2]}"
        raise ValueError(f"source {current} is behind published {previous}")
    if current_parts > previous_parts:
        target, bump = current, False
    elif head_equals_tag:
        return {"action": "skip", "version": current, "baseline": tag}
    else:
        diff_cmd = (
            ("diff-tree", "--quiet")
            if all("/" not in path for path in RELEASE_PATHS)
            else ("diff-tree", "-r", "--quiet")
        )
        diff = git(*diff_cmd, f"refs/tags/{tag}", "HEAD", "--", *RELEASE_PATHS, check=False)
        if diff.returncode not in (0, 1):
            raise RuntimeError(diff.stderr)
        if diff.returncode == 0:
            return {"action": "skip", "version": current, "baseline": tag}
        target, bump = f"{current_parts[0]}.{current_parts[1]}.{current_parts[2] + 1}", True
    if apply and bump:
        set_group_version(ROOT, GROUP, target, payloads)
    return {"action": "publish", "version": target, "bump": bump, "commit": bump, "baseline": tag}


if __name__ == "__main__":
    try:
        argv = sys.argv[1:]
        if argv == []:
            apply_flag = False
        elif argv == ["--apply"]:
            apply_flag = True
        else:
            import argparse

            parser = argparse.ArgumentParser(description=__doc__)
            parser.add_argument("--apply", action="store_true")
            apply_flag = parser.parse_args(argv).apply
        print(json.dumps(plan(apply_flag), sort_keys=True))
    except (ValueError, RuntimeError, subprocess.SubprocessError, OSError) as error:
        print(f"daily Skills release planning failed: {error}", file=sys.stderr)
        sys.exit(1)
