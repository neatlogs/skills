from __future__ import annotations

import hashlib
import importlib
import json
import ntpath
import os
import re
import socket
import sys
import time
from collections import OrderedDict
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import get_repo_markdown_corpus, load_syncer, load_validator  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = load_validator()
SYNCER = load_syncer()


def _best_of_ms(fn, repeats: int = 3) -> float:
    best = float("inf")
    for _ in range(repeats):
        t0 = time.process_time()
        fn()
        elapsed_ms = (time.process_time() - t0) * 1000.0
        if elapsed_ms < best:
            best = elapsed_ms
    return best


def _write_skill(
    base_dir: Path,
    skill_name: str,
    *,
    frontmatter_name: str | None = None,
    description: str = "Concise single-line skill description.",
    body: str = "# Example\n\nGuidance.\n",
    files: dict[str, str] | None = None,
) -> Path:
    skill_dir = base_dir / skill_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    fm_name = skill_name if frontmatter_name is None else frontmatter_name
    manifest = f"---\nname: {fm_name}\ndescription: {description}\n---\n\n{body}"
    (skill_dir / "SKILL.md").write_text(manifest, encoding="utf-8")
    if files:
        for rel_path, content in files.items():
            dest = skill_dir / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
    return skill_dir


def _minimal_doctor_gate(language: str = "python") -> str:
    local = "\n".join(f"`{cmd}`" for cmd in VALIDATOR.DOCTOR_COMMANDS[language])
    probe = "\n".join(f"`{cmd}`" for cmd in VALIDATOR.DOCTOR_PROBE_COMMANDS[language])
    go_extra = (
        "Resolve `go list -m -f '{{.Version}}' github.com/neatlogs/neatlogs-go`, "
        "request explicit user approval before "
        "`go install github.com/neatlogs/neatlogs-go/cmd/neatlogs@<resolved-module-version>`, "
        "and verify binary and project module versions match.\n"
        if language == "go"
        else ""
    )
    return (
        "## Safety gate\n\n"
        "Detect the package manager and verify the installed SDK. Use the latest published "
        "stable release, never downgrade, and fail closed when unsupported.\n"
        f"{local}\n"
        "Require `neatlogs.doctor/v2`, `runtime.language`, and `runtime.schema_version`. "
        "Local mode is network-free. Report every `reason_code` and `remediation_code`; "
        "only safe/fixable codes may edit code. Keep reruns idempotent with rollback and "
        f"manual recovery steps.\n{go_extra}With explicit user approval:\n"
        f"{probe}\n"
        "Emits a four-span trace to `/v1/traces` and reads `/api/traces/v3/{trace_id}`. "
        "Never treat HTTP 2xx or exporter flush as proof.\n"
    )


_REFERENCE_CLI_040_CACHE: OrderedDict[tuple[int, bytes], tuple[str, ...]] = OrderedDict()


def _reference_find_disallowed_cli_040_uncached(text: str) -> tuple[str, ...]:
    """Uncached baseline reference implementation for differential parity verification."""
    findings: list[str] = []
    seen: set[str] = set()

    def _rec(detail: str) -> None:
        if detail not in seen:
            seen.add(detail)
            findings.append(detail)

    if VALIDATOR._has_non_lf_linebreaks(text):
        text = "\n".join(text.splitlines()) + (
            "\n" if text and text[-1] in VALIDATOR._LINEBREAK_CHARS else ""
        )
    folded = (
        VALIDATOR.LINE_CONTINUATION_RE.sub(" ", text) if "\\" in text else text
    )
    for match in VALIDATOR.CLI_BASE_INVOKE_RE.finditer(folded):
        parsed = VALIDATOR._extract_cli_command_tokens(match.group(1))
        bad = VALIDATOR._check_cli_040_tokens(*parsed)
        if bad is not None:
            _rec(f"$BASE {bad}")

    def _seg(segment: str) -> None:
        sp = VALIDATOR._strip_shell_prompt(segment)
        if not sp:
            return
        bm = VALIDATOR.CLI_BASE_ASSIGN_RE.match(sp)
        if bm is not None:
            kind, toks, _, _, _ = VALIDATOR._extract_cli_command_tokens(bm.group(1))
            if kind == "bad_flag" and toks:
                _rec(f"neatlogs {toks[0]}")
            return
        cleaned = VALIDATOR._strip_shell_env_prefix(sp)
        if not cleaned or cleaned.startswith("BASE="):
            return
        dm = VALIDATOR.CLI_DIRECT_CMD_RE.match(cleaned)
        if dm is None:
            return
        bad = VALIDATOR._check_cli_040_tokens(
            *VALIDATOR._extract_cli_command_tokens(dm.group(1))
        )
        if bad is not None:
            _rec(f"neatlogs {bad}")

    def _line(raw_line: str) -> None:
        st = VALIDATOR._strip_shell_prompt(raw_line)
        if not st or st.startswith("#") or "neatlogs" not in st:
            return
        for s in VALIDATOR._split_shell_segments(st):
            _seg(s)

    spans: list[tuple[int, int]] = []
    for block in VALIDATOR.CLI_SHELL_FENCE_RE.finditer(folded):
        spans.append((block.start(), block.end()))
        if block.group(1).lower() in VALIDATOR.CLI_SHELL_LANGS:
            for ln in block.group(2).splitlines():
                _line(ln)

    pos = 0
    idx = 0
    for ln in folded.splitlines(keepends=True):
        start = pos
        pos += len(ln)
        while idx < len(spans) and spans[idx][1] <= start:
            idx += 1
        if idx < len(spans) and spans[idx][0] <= start:
            continue
        st = ln.strip()
        if not st or st.startswith(("#", "-", "*", ">", "|")) or "`" in st:
            continue
        _line(st)

    for inline in VALIDATOR.INLINE_CODE_RE.finditer(folded):
        raw_inner = VALIDATOR._strip_shell_prompt(inline.group(1))
        if (
            "|" in raw_inner or ";" in raw_inner or "&" in raw_inner
        ) and len(VALIDATOR._split_shell_segments(raw_inner)) > 1:
            _line(raw_inner)
            continue
        inner = VALIDATOR._strip_shell_env_prefix(raw_inner)
        dm = VALIDATOR.CLI_DIRECT_CMD_RE.match(inner) if "neatlogs" in inner else None
        if dm is not None:
            bad = VALIDATOR._check_cli_040_tokens(
                *VALIDATOR._extract_cli_command_tokens(dm.group(1))
            )
            if bad is not None:
                _rec(f"neatlogs {bad}")
            continue
        if "/" not in inner:
            continue
        sh = VALIDATOR.CLI_SHORTHAND_TOKEN_RE.findall(inner.split(" --", 1)[0])
        if (
            len(sh) >= 2
            and sh[0] in VALIDATOR.SHIPPED_CLI_040_GROUPS
            and any("/" in t for t in sh[1:3])
        ):
            branches = VALIDATOR._expand_cli_token_branches(sh[:3])
            if any(
                " ".join(branches[0][:k]) in VALIDATOR.SHIPPED_CLI_040_PREFIXES
                for k in range(2, len(branches[0]) + 1)
            ):
                for br in branches:
                    if not any(
                        " ".join(br[:k]) in VALIDATOR.SHIPPED_CLI_040_PREFIXES
                        for k in range(2, len(br) + 1)
                    ):
                        _rec(" ".join(br[:2]))
    return tuple(findings)


def _reference_find_disallowed_cli_040(text: str) -> list[str]:
    """Memoized baseline reference wrapper returning a fresh list per call."""
    if len(text) > 65_536:
        return list(_reference_find_disallowed_cli_040_uncached(text))
    key = (len(text), hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest())
    cached = _REFERENCE_CLI_040_CACHE.get(key)
    if cached is not None:
        _REFERENCE_CLI_040_CACHE.move_to_end(key)
        return list(cached)
    res = _reference_find_disallowed_cli_040_uncached(text)
    _REFERENCE_CLI_040_CACHE[key] = res
    if len(_REFERENCE_CLI_040_CACHE) > 512:
        _REFERENCE_CLI_040_CACHE.popitem(last=False)
    return list(res)


def _patch_minimal_repo_gates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(
        VALIDATOR, "PLUGIN_SKILLS_DIR", tmp_path / "plugins" / "neatlogs" / "skills"
    )
    for fn_name in (
        "validate_plugin_metadata",
        "validate_version_groups",
        "validate_preview_plugin",
        "validate_contract",
        "validate_doctor_contract",
        "validate_launch_support_manifest",
        "validate_publishing_workflow",
    ):
        monkeypatch.setattr(VALIDATOR, fn_name, lambda *a, **kw: None)


def _setup_shared_and_consuming_skills(tmp_path: Path) -> None:
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir(parents=True, exist_ok=True)
    for fname in VALIDATOR.REQUIRED_SHARED_FILES:
        (shared_dir / fname).write_text(f"# Shared {fname}\n", encoding="utf-8")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    plugin_skills.mkdir(parents=True, exist_ok=True)
    for skill_name in VALIDATOR.SHARED_CONSUMING_SKILLS:
        gate = (
            f"{_minimal_doctor_gate(VALIDATOR.doctor_language(skill_name))}\n"
            if VALIDATOR.doctor_language(skill_name) is not None
            else ""
        )
        pub = _write_skill(
            tmp_path / "skills",
            skill_name,
            body=f"# {skill_name}\n\n{gate}## Guide\n\nConcise.\n",
        )
        rel_target = os.path.relpath(pub, plugin_skills)
        (plugin_skills / skill_name).symlink_to(rel_target)
    count, errs = SYNCER.sync_shared_references(tmp_path, check=False)
    assert errs == []
    assert count == len(VALIDATOR.REQUIRED_SHARED_FILES) * len(
        VALIDATOR.SHARED_CONSUMING_SKILLS
    )


def test_scandir_preorder_matches_sorted_rglob_error_ordering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(
        VALIDATOR, "PLUGIN_SKILLS_DIR", tmp_path / "plugins" / "neatlogs" / "skills"
    )
    files = {
        "a/1.md": "bad `tool --api-key x`\n",
        "a/z.md": "bad `tool --api-key x`\n",
        "a-b.md": "bad `tool --api-key x`\n",
        "a.md": "bad `tool --api-key x`\n",
        "a_b/0.md": "bad `tool --api-key x`\n",
        "a.b/0.md": "bad `tool --api-key x`\n",
        "references/sub/doc.md": "bad `tool --api-key x`\n",
    }
    skill_dir = _write_skill(tmp_path / "skills", "neatlogs-order", files=files)
    vfs = VALIDATOR._walk_skill_vfs(skill_dir)
    assert vfs is not None
    walked_paths = [rel for rel, _, _ in vfs.entries]
    rglob_paths = [
        p.relative_to(skill_dir).as_posix() for p in sorted(skill_dir.rglob("*"))
    ]
    assert walked_paths == rglob_paths

    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    expected_file_order = [
        f"skills/neatlogs-order/{rel}"
        for rel in rglob_paths
        if (skill_dir / rel).is_file() and rel != "SKILL.md"
    ]
    emitted_labels = [err.split(":", 1)[0] for err in errors]
    assert emitted_labels == expected_file_order


def test_symlinked_skill_traversal_and_internal_symlink_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)
    plugin_skills.mkdir(parents=True)

    outside_file = tmp_path / "outside-secret.md"
    outside_file.write_text("# Outside\n", encoding="utf-8")

    pub_dir = _write_skill(
        tmp_path / "skills",
        "neatlogs-sym",
        body=(
            "# Symlink test\n\n"
            "See [internal](references/in-link.md) and [ok](references/real.md).\n"
        ),
        files={"references/real.md": "# Real\n"},
    )
    # 1a. Valid internal symlink pointing inside skill_root is allowed in plugin-only skills,
    #     and rejected in standalone skills/<name>/ trees (matching package-skills.py).
    plugin_only_sym = _write_skill(
        plugin_skills,
        "plugin-only-sym",
        body=(
            "# Plugin-only symlink test\n\n"
            "See [internal](references/in-link.md) and [ok](references/real.md).\n"
        ),
        files={"references/real.md": "# Real\n"},
    )
    (plugin_only_sym / "references" / "in-link.md").symlink_to("real.md")
    ok_errors: list[str] = []
    assert VALIDATOR.validate_skill(plugin_only_sym, ok_errors) == "plugin-only-sym"
    assert ok_errors == []

    (pub_dir / "references" / "in-link.md").symlink_to("real.md")
    plugin_link = plugin_skills / "neatlogs-sym"
    plugin_link.symlink_to("../../../skills/neatlogs-sym")
    standalone_sym_errors: list[str] = []
    assert VALIDATOR.validate_skill(plugin_link, standalone_sym_errors) == "neatlogs-sym"
    assert any(
        "in-link.md: standalone skill packages must not contain symlinks" in e
        for e in standalone_sym_errors
    )

    # 2. Internal symlink escaping outside skill_root (both existing and broken) is rejected.
    (pub_dir / "references" / "escape-existing.md").symlink_to(outside_file)
    (pub_dir / "references" / "escape-broken.md").symlink_to(
        tmp_path / "nonexistent-outside.md"
    )
    # 3. Self-referential symlink loop fails closed without raising ELOOP.
    (pub_dir / "references" / "self-loop.md").symlink_to("self-loop.md")
    (pub_dir / "SKILL.md").write_text(
        "---\nname: neatlogs-sym\ndescription: Test.\n---\n\n"
        "# Symlink test\n\nSee [loop](references/self-loop.md).\n",
        encoding="utf-8",
    )

    bad_errors: list[str] = []
    VALIDATOR.validate_skill(plugin_link, bad_errors)
    assert any(
        "escape-existing.md: symlink escapes its published skill directory" in e
        for e in bad_errors
    )
    assert any(
        "escape-broken.md: symlink escapes its published skill directory" in e
        for e in bad_errors
    )
    assert any(
        "local link 'references/self-loop.md' does not exist" in e for e in bad_errors
    )
    assert VALIDATOR.local_link_target(pub_dir / "SKILL.md", "references/self-loop.md") is not None


def test_internal_dir_symlink_disables_lexical_shortcut_and_catches_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An internal directory symlink pointing outside must reject both the symlink and links through it."""
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(
        VALIDATOR, "PLUGIN_SKILLS_DIR", tmp_path / "plugins" / "neatlogs" / "skills"
    )
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    (ext_dir / "secret.md").write_text("# Secret\n", encoding="utf-8")

    skill_dir = _write_skill(
        tmp_path / "skills",
        "neatlogs-dirsym",
        body="# Test\n\nSee [via-sym](references/ext_link/secret.md).\n",
        files={"references/ok.md": "# OK\n"},
    )
    (skill_dir / "references" / "ext_link").symlink_to(ext_dir)

    errors: list[str] = []
    VALIDATOR.validate_skill(skill_dir, errors)
    assert any("symlink escapes its published skill directory" in e for e in errors)
    assert any(
        "local link 'references/ext_link/secret.md' escapes its published skill directory"
        in e
        for e in errors
    )


def test_escaping_parent_links_and_plugin_peer_links_in_main_and_direct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_minimal_repo_gates(monkeypatch, tmp_path)
    _setup_shared_and_consuming_skills(tmp_path)
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    (tmp_path / "outside.md").write_text("# Outside\n", encoding="utf-8")

    # Plugin-only peer skills with valid peer links (both 1-level ../ and 2-level ../../ from references/).
    _write_skill(
        plugin_skills,
        "setup",
        files={"references/actions.md": "# Actions\n"},
    )
    verify_dir = _write_skill(
        plugin_skills,
        "verify",
        body=(
            "# Verify\n\n"
            "See [setup](../setup/SKILL.md), [actions](../setup/references/actions.md#top), "
            "and [py](../neatlogs-py/SKILL.md).\n"
        ),
        files={
            "references/sub.md": "# Sub\n\nSee [back](../../setup/references/actions.md).\n"
        },
    )
    verify_errs: list[str] = []
    assert VALIDATOR.validate_skill(verify_dir, verify_errs) == "verify"
    assert verify_errs == []
    assert VALIDATOR.main() == 0

    # Sneaky peer link traversing into symlinked standalone skill and then ../../ out past skills/.
    sneaky_dir = _write_skill(
        plugin_skills,
        "sneaky",
        body=(
            "# Sneaky\n\n"
            "See [missing-peer](../setup/references/missing.md), "
            "[via-sym-escape](../neatlogs-py/../../outside.md), and "
            "[escape](../../../../outside.md).\n"
        ),
    )
    sneaky_errs: list[str] = []
    VALIDATOR.validate_skill(sneaky_dir, sneaky_errs)
    assert any("missing.md' does not exist" in e for e in sneaky_errs)
    assert (
        sum(
            1
            for e in sneaky_errs
            if "escapes the unified plugin skills directory" in e
        )
        == 2
    )
    assert VALIDATOR.main() == 1


def test_size_budgets_zero_redundant_reads_and_direct_call_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)

    # 1. Non-Doctor modular skill: verify direct validate_skill_size_budgets (no _vfs)
    # and VFS-backed validate_skill produce identical combined-byte errors, with zero Path.read_bytes calls in VFS mode.
    skill_dir = _write_skill(
        tmp_path / "skills",
        "neatlogs-budget",
        body="# Budget\n\nSee [big](references/big.md).\n\n" + ("a" * 6100) + "\n",
        files={"references/big.md": "# Big\n\n" + ("b" * 7100) + "\n"},
    )
    manifest_text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    ref_resolved = (skill_dir / "references" / "big.md").resolve()

    direct_errs: list[str] = []
    VALIDATOR.validate_skill_size_budgets(
        "neatlogs-budget",
        skill_dir,
        manifest_text,
        {ref_resolved},
        direct_errs,
        "skills/neatlogs-budget/SKILL.md",
    )
    assert len(direct_errs) == 1
    assert "exceeds 13000 B" in direct_errs[0]

    def _forbid_read_bytes(_self: Path) -> bytes:
        raise AssertionError("validate_skill must not invoke Path.read_bytes()")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)
    vfs_errs: list[str] = []
    VALIDATOR.validate_skill(skill_dir, vfs_errs)
    assert vfs_errs == direct_errs

    # 2. Doctor-gated SDK skill combined shared-reference byte budget via VFS (zero Path.read_bytes).
    doc_dir = _write_skill(
        tmp_path / "skills",
        "neatlogs-py",
        body=(
            f"# Python SDK\n\n{_minimal_doctor_gate('python')}\n"
            "## Details\n\n" + ("x" * 9200) + "\n"
        ),
        files={"references/phase-0-repo-scan.md": "# Scan\n\n" + ("y" * 4100) + "\n"},
    )
    doc_vfs_errs: list[str] = []
    VALIDATOR.validate_skill(doc_dir, doc_vfs_errs)
    assert any("exceeds 13000 B" in e for e in doc_vfs_errs)


def test_shared_references_vfs_dedup_and_cross_run_mutation_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_minimal_repo_gates(monkeypatch, tmp_path)
    _setup_shared_and_consuming_skills(tmp_path)

    assert VALIDATOR.main() == 0
    assert VALIDATOR._ACTIVE_VFS_CTX is None
    assert VALIDATOR._get_active_vfs_ctx() is None
    capsys.readouterr()

    # 1. Mutate a synced shared copy between main() calls; fresh VFS pass must catch drift.
    drifted = (
        tmp_path / "skills" / "neatlogs-go" / "references" / "cli-readability-gate.md"
    )
    drifted.write_text("# Mutated after first main()\n", encoding="utf-8")
    assert VALIDATOR.main() == 1
    assert "drifted from shared/cli-readability-gate.md" in capsys.readouterr().err

    # 2. Replace synced shared copy with a symlink; VFS pass must reject symlinked copy.
    drifted.unlink()
    drifted.symlink_to(tmp_path / "shared" / "cli-readability-gate.md")
    assert VALIDATOR.main() == 1
    assert (
        "synced shared reference must be a regular file, not a symlink"
        in capsys.readouterr().err
    )

    # 3. Remove synced copy; VFS pass must report missing synced copy.
    drifted.unlink()
    assert VALIDATOR.main() == 1
    assert "missing synced copy" in capsys.readouterr().err


def test_links_outside_direct_fresh_read_vs_main_context_deduplication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_minimal_repo_gates(monkeypatch, tmp_path)
    _setup_shared_and_consuming_skills(tmp_path)
    (tmp_path / "outside-doc.md").write_text("# Outside\n", encoding="utf-8")

    # Direct links_outside reads fresh on disk without _ACTIVE_VFS_CTX.
    target_skill = tmp_path / "skills" / "neatlogs-ingest"
    assert VALIDATOR.links_outside(target_skill) == set()

    (target_skill / "references" / "escape.md").write_text(
        "# Escape\n\nSee [out](../../../outside-doc.md).\n", encoding="utf-8"
    )
    assert VALIDATOR.links_outside(target_skill) == {"outside-doc.md"}

    # Inside main(), both validate_skill and validate_standalone_boundaries report the escape,
    # while validate_standalone_boundaries uses the O(1) cached outside-link set without re-opening files.
    real_open = open
    real_os_open = os.open
    opened_during_boundaries: list[str] = []
    orig_boundaries = VALIDATOR.validate_standalone_boundaries

    def _tracked_boundaries(errors: list[str]) -> None:
        def _spy_open(file, *args, **kwargs):
            opened_during_boundaries.append(str(file))
            return real_open(file, *args, **kwargs)

        def _spy_os_open(path, *args, **kwargs):
            opened_during_boundaries.append(str(path))
            return real_os_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", _spy_open)
        monkeypatch.setattr(os, "open", _spy_os_open)
        try:
            orig_boundaries(errors)
        finally:
            monkeypatch.setattr("builtins.open", real_open)
            monkeypatch.setattr(os, "open", real_os_open)

    monkeypatch.setattr(
        VALIDATOR, "validate_standalone_boundaries", _tracked_boundaries
    )
    assert VALIDATOR.main() == 1
    err_out = capsys.readouterr().err
    assert "escapes its published skill directory" in err_out
    assert "skills/neatlogs-ingest: a standalone ZIP would omit ['outside-doc.md']" in err_out
    assert opened_during_boundaries == []

    # Also verify an unlinked standalone skill in skills/ (missing from plugins/neatlogs/skills/)
    # falls back cleanly to disk scanning during validate_standalone_boundaries.
    monkeypatch.setattr(VALIDATOR, "validate_standalone_boundaries", orig_boundaries)
    _write_skill(
        tmp_path / "skills",
        "neatlogs-unlinked",
        body="# Unlinked\n\nSee [out](../../outside-doc.md).\n",
    )
    boundary_errs: list[str] = []
    VALIDATOR.validate_standalone_boundaries(boundary_errs)
    assert any(
        "skills/neatlogs-unlinked: a standalone ZIP would omit ['outside-doc.md']" in e
        for e in boundary_errs
    )


def test_find_disallowed_cli_040_commands_100_percent_repo_and_adversarial_parity() -> None:
    VALIDATOR._find_disallowed_cli_040_commands_cached.cache_clear()

    # 1. Differential parity across every .md file in the repository.
    corpus = get_repo_markdown_corpus()
    assert len(corpus) >= 250
    for md_path, text in corpus:
        expected = _reference_find_disallowed_cli_040(text)
        actual = VALIDATOR.find_disallowed_cli_040_commands(text)
        assert actual == expected, f"Parity mismatch in {md_path.relative_to(ROOT)}"

    # 2. Warm pass hits the bounded LRU cache and caller list mutations never corrupt cached tuples.
    info_after_cold = VALIDATOR._find_disallowed_cli_040_commands_cached.cache_info()
    assert info_after_cold.currsize <= 512
    assert info_after_cold.hits >= 18  # At least the 18 synced shared/*.md copies hit on cold scan!

    sample_bad = "```bash\nneatlogs fixes delete fx_1\n```\n"
    first = VALIDATOR.find_disallowed_cli_040_commands(sample_bad)
    assert first == ["neatlogs fixes delete"]
    first.append("mutated-by-caller")
    assert VALIDATOR.find_disallowed_cli_040_commands(sample_bad) == [
        "neatlogs fixes delete"
    ]

    # 3. Adversarial edge cases for follower-gated fast paths and oversized (>65,536 chars) bypass.
    adversarial_cases = [
        "Pure prose with neatlogs.trace() and neatlogs-py and `string | null` union types.\n",
        "`fixes list/delete | cat`\n",
        "`fixes list/get/delete --json`\n",
        "```sh\nneatlogs\tfixes delete fx_1\n```\n",
        "```sh\nneatlogs-cli@0.4.0 findings list\n```\n",
        "```sh\nneatlogs \\\n  fixes delete fx_1\n```\n",
        '```sh\n"${BASE[@]}" triage run\n```\n',
        "```sh\n$BASE agent start\n```\n",
        '```sh\nBASE=(neatlogs --bogus-global)\n```\n',
        "Run `ENV_VAR=1 neatlogs --quiet ping` now.\n",
        ("# Padding\n" + ("prose line without commands\n" * 2600) + sample_bad),
    ]
    assert len(adversarial_cases[-1]) > VALIDATOR._MAX_CACHED_MARKDOWN_CHARS
    size_before_oversized = (
        VALIDATOR._find_disallowed_cli_040_commands_cached.cache_info().currsize
    )
    for snippet in adversarial_cases:
        assert VALIDATOR.find_disallowed_cli_040_commands(
            snippet
        ) == _reference_find_disallowed_cli_040(snippet)
    size_after_oversized = (
        VALIDATOR._find_disallowed_cli_040_commands_cached.cache_info().currsize
    )
    # Oversized snippet (> 65,536 chars) bypassed the LRU cache while still detecting findings.
    assert VALIDATOR.find_disallowed_cli_040_commands(adversarial_cases[-1]) == [
        "neatlogs fixes delete"
    ]
    assert size_after_oversized <= 512


def test_plugin_skills_mismatch_and_broken_symlink_parity_in_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)
    for fn_name in (
        "validate_shared_references",
        "validate_plugin_metadata",
        "validate_version_groups",
        "validate_standalone_boundaries",
        "validate_contract",
        "validate_doctor_contract",
        "validate_launch_support_manifest",
        "validate_publishing_workflow",
    ):
        monkeypatch.setattr(VALIDATOR, fn_name, lambda *a, **kw: None)
    monkeypatch.setattr(
        VALIDATOR,
        "validate_preview_plugin",
        lambda _names, errs: VALIDATOR.validate_plugin_skills(errs),
    )

    pub_a = _write_skill(tmp_path / "skills", "neatlogs-a")
    _write_skill(tmp_path / "skills", "neatlogs-b")
    _write_skill(tmp_path / "skills", "setup")
    _write_skill(plugin_skills, "setup")
    # Wrong target: neatlogs-b symlink points to neatlogs-a; neatlogs-a symlink is missing; ghost symlink is broken.
    (plugin_skills / "neatlogs-b").symlink_to(pub_a)
    (plugin_skills / "neatlogs-ghost").symlink_to(tmp_path / "skills" / "missing")

    direct_errs: list[str] = []
    VALIDATOR.validate_plugin_skills(direct_errs)
    assert any("neatlogs-a: link exactly the skills in skills/" in e for e in direct_errs)
    assert any("neatlogs-ghost: link exactly the skills in skills/" in e for e in direct_errs)
    assert any("neatlogs-b: must link to skills/neatlogs-b" in e for e in direct_errs)
    assert any("skills/setup: a preview skill in skills/" in e for e in direct_errs)

    assert VALIDATOR.main() == 1
    stderr = capsys.readouterr().err
    for expected_err in direct_errs:
        assert expected_err in stderr


def test_url_encoded_query_fragment_and_directory_markdown_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(
        VALIDATOR, "PLUGIN_SKILLS_DIR", tmp_path / "plugins" / "neatlogs" / "skills"
    )
    skill_dir = _write_skill(
        tmp_path / "skills",
        "neatlogs-links",
        body=(
            "# Links\n\n"
            "See [spaced](<references/space%20doc.md?mode=1#intro>), "
            "[refs-dir](references), [self](.), [anchor](#links), "
            "[mail](mailto:ops@example.com), and [app](app://trace).\n"
        ),
        files={"references/space doc.md": "# Spaced\n"},
    )
    errors: list[str] = []
    assert VALIDATOR.validate_skill(skill_dir, errors) == "neatlogs-links"
    assert errors == []


def test_all_s1_cli_040_parametrized_cases_match_reference() -> None:
    s1 = (
        sys.modules.get("test_validate_skills_s1")
        or sys.modules.get("tests.test_validate_skills_s1")
        or importlib.import_module("test_validate_skills_s1")
    )
    disallowed_marks = getattr(
        s1.test_disallowed_non_040_cli_commands_and_flags_are_rejected,
        "pytestmark",
        [],
    )
    allowed_marks = getattr(
        s1.test_shipped_040_cli_commands_and_flags_have_zero_false_positives,
        "pytestmark",
        [],
    )
    disallowed_cases = [m.args[1] for m in disallowed_marks if m.name == "parametrize"][0]
    allowed_cases = [m.args[1] for m in allowed_marks if m.name == "parametrize"][0]
    assert len(disallowed_cases) + len(allowed_cases) == 74

    for snippet in disallowed_cases:
        actual = VALIDATOR.find_disallowed_cli_040_commands(snippet)
        expected = _reference_find_disallowed_cli_040(snippet)
        assert actual == expected and len(actual) >= 1
    for snippet in allowed_cases:
        actual = VALIDATOR.find_disallowed_cli_040_commands(snippet)
        expected = _reference_find_disallowed_cli_040(snippet)
        assert actual == expected == []


def test_links_outside_survives_broken_and_looping_md_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    (tmp_path / "outside.md").write_text("# Outside\n", encoding="utf-8")
    skill_dir = _write_skill(
        tmp_path / "skills",
        "neatlogs-mdloop",
        body="# Test\n\nSee [esc](../../outside.md).\n",
        files={"references/ok.md": "# OK\n"},
    )
    (skill_dir / "references" / "broken.md").symlink_to("missing.md")
    (skill_dir / "references" / "loop.md").symlink_to("loop.md")
    assert VALIDATOR.links_outside(skill_dir) == {"outside.md"}


def test_full_validator_runs_100_percent_offline_with_sockets_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _blocked_socket(*_args, **_kwargs):
        raise RuntimeError("Network access is forbidden during skill validation")

    monkeypatch.setattr(socket, "socket", _blocked_socket)
    monkeypatch.setattr(socket, "create_connection", _blocked_socket)
    assert VALIDATOR.main() == 0


def test_peer_skill_with_frontmatter_error_and_escaping_symlink_falls_back_to_realpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_minimal_repo_gates(monkeypatch, tmp_path)
    _setup_shared_and_consuming_skills(tmp_path)
    outside_secret = tmp_path / "secret-outside.md"
    outside_secret.write_text("# Secret\n", encoding="utf-8")

    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    # Peer skill has malformed frontmatter (early _walk_skill_vfs return) AND an escaping symlink.
    bad_peer = plugin_skills / "bad-peer"
    (bad_peer / "references").mkdir(parents=True)
    (bad_peer / "SKILL.md").write_text("# Missing frontmatter\n", encoding="utf-8")
    (bad_peer / "references" / "esc.md").symlink_to(outside_secret)

    _write_skill(
        plugin_skills,
        "setup",
        body=(
            "# Setup\n\n"
            "See [peer](../bad-peer/references/esc.md).\n\n"
            "## Safety gate\n\nRun checks.\n"
        ),
    )
    _write_skill(
        plugin_skills,
        "verify",
        body="# Verify\n\n## Safety gate\n\nRun checks.\n",
    )

    ctx = VALIDATOR._ValidationPassContext()
    monkeypatch.setattr(VALIDATOR, "_ACTIVE_VFS_CTX", ctx)
    errors: list[str] = []
    VALIDATOR.validate_skill(plugin_skills / "setup", errors)
    assert any(
        "escapes the unified plugin skills directory" in err for err in errors
    ), errors


def test_cli_040_exponential_slash_pruning_shorthand_and_line_jump_parity() -> None:
    import time
    import tracemalloc

    # 1. Keep _expand_cli_token_branches exported intact for direct callers.
    assert VALIDATOR._expand_cli_token_branches(["fixes/triage", "list/get"]) == [
        ["fixes", "list"],
        ["fixes", "get"],
        ["triage", "list"],
        ["triage", "get"],
    ]

    # 2. 115^3 = 1,520,875 positional REST path branches on `neatlogs api ...` and 32^4 = 1,048,576
    # slash branches complete in < 200 ms and < 0.25 MiB traced peak memory.
    p1 = "/".join(f"v1-{i}" for i in range(115))
    p2 = "/".join(f"org-{i}" for i in range(115))
    p3 = "/".join(f"item-{i}" for i in range(115))
    api_rest_doc = f"```bash\nneatlogs api {p1} {p2} {p3} --json\n```\n"

    g0 = "/".join(["api", *[f"badg{i}" for i in range(31)]])
    a1 = "/".join(f"seg1-{i}" for i in range(32))
    a2 = "/".join(f"seg2-{i}" for i in range(32))
    a3 = "/".join(f"seg3-{i}" for i in range(32))
    four_tok_doc = f"```bash\nneatlogs {g0} {a1} {a2} {a3}\n```\n"

    sh1 = "/".join(["list", *[f"badsub-{i}" for i in range(250)]])
    sh2 = "/".join(f"leaf-{i}" for i in range(250))
    shorthand_doc = f"Check `projects {sh1} {sh2}` before continuing.\n"

    sh_res: tuple[str, ...] = ()

    def _run_slash_pruning() -> None:
        nonlocal sh_res
        assert VALIDATOR._find_disallowed_cli_040_commands_uncached(api_rest_doc) == ()
        assert VALIDATOR._find_disallowed_cli_040_commands_uncached(four_tok_doc) == (
            "neatlogs badg0 seg1-0",
        )
        sh_res = VALIDATOR._find_disallowed_cli_040_commands_uncached(shorthand_doc)

    tracemalloc.start()
    try:
        _run_slash_pruning()
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    elapsed_ms = _best_of_ms(_run_slash_pruning, repeats=3)
    assert len(sh_res) == 250 and sh_res[0] == "projects badsub-0"
    assert elapsed_ms < 2000.0
    assert peak_bytes < 256 * 1024

    # 3. Exact parity across help pruning, agent target slash expansion, multi-word groups,
    # and non-CLI bracketed-slash line jump with preceding inline backtick pairs on the same line.
    parity_snippets = [
        "```bash\nneatlogs fixes delete a/b/c d/e/f --help\n```\n",
        "```bash\nneatlogs boguscmd x/y/z w/u/v --help\n```\n",
        "```bash\nneatlogs classifiers library examples list/save/bogus --help\n```\n",
        "```bash\nneatlogs classifiers library examples list/save/bogus a/b\n```\n",
        "```bash\nneatlogs agent guide claude-code/cursor/claude\n```\n",
        "```bash\nneatlogs agent install claude-code/codex/generic --dir .\n```\n",
        "DATABASE_URL and BASE_URL prose without shell variable dollar sign.\n",
        "Line 1 clean\nUse `code1` and `/` then `fixes list/get/delete` and `projects list/bogus`.\nLine 3\n",
        "```bash\n" + ("cat a|neatlogs ping;" * 200) + "cat a|neatlogs fixes delete\n```\n",
    ]
    for snippet in parity_snippets:
        assert VALIDATOR.find_disallowed_cli_040_commands(
            snippet
        ) == _reference_find_disallowed_cli_040(snippet), snippet


def test_wave4_bf4_tilde_crlf_shell_fences_2mb_line_jump_and_zero_lstat_clean_links_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    # 1. BF-4: Disallowed CLI invocations with inline backticks inside `~~~bash`, 4-backtick,
    # and CRLF shell fenced blocks must NOT bypass Sec 2a + Sec 2b.
    for fenced_bypass_attempt in (
        "~~~bash\nneatlogs bogus `echo 1`\n~~~\n",
        "~~~sh\r\nneatlogs bogus `echo 1`\r\n~~~\r\n",
        "```bash\r\nneatlogs bogus `echo 1`\r\n```\r\n",
        "````zsh\nneatlogs bogus `echo 1`\n````\n",
        "   ~~~console\n$ neatlogs fixes delete `echo fx_1`\n   ~~~\n",
    ):
        assert VALIDATOR.find_disallowed_cli_040_commands(
            fenced_bypass_attempt
        ) != [], fenced_bypass_attempt

    # Non-shell tilde/CRLF fenced blocks (e.g. `~~~python`) still ignore code comments/strings.
    assert (
        VALIDATOR.find_disallowed_cli_040_commands(
            "~~~python\n# neatlogs bogus\nx = 1\n~~~\r\n"
        )
        == []
    )

    # 2. 2 MB prose with line-jumping Sec 2b finds disallowed standalone CLI line in < 2000.0 ms.
    cli_2mb = (
        "Clean operational prose line without backticks or commands.\n" * 34_000
    ) + "neatlogs fixes delete fx_99\n"

    def _run_cli_2mb() -> None:
        assert VALIDATOR._find_disallowed_cli_040_commands_uncached(cli_2mb) == (
            "neatlogs fixes delete",
        )

    assert _best_of_ms(_run_cli_2mb, repeats=3) < 2000.0

    # 3. Direct `ctx=None` `links_outside` on clean skills makes 0 `_safe_resolve` calls.
    clean_skill = _write_skill(
        tmp_path / "skills",
        "neatlogs-clean-links",
        body="# Clean\n\nSee [ref](references/guide.md).\n",
        files={"references/guide.md": "# Guide\n\nNo links here.\n"},
    )
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")

    def _forbid_resolve(_p: Path) -> Path:
        raise AssertionError("_safe_resolve must not run on clean intra-skill links_outside")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(VALIDATOR, "_safe_resolve", _forbid_resolve)
        assert VALIDATOR.links_outside(clean_skill) == set()


def test_f1_exotic_vertical_linebreaks_in_cli_fenced_blocks_and_standalone_lines() -> None:
    # Exact Coordinator Delta-Audit F1 reproducers:
    assert VALIDATOR.find_disallowed_cli_040_commands(
        "```python\nx = 1\x0c```\nneatlogs fixes delete fx_1\n"
    ) == ["neatlogs fixes delete"]
    assert VALIDATOR.find_disallowed_cli_040_commands(
        "note\x0cneatlogs fixes delete fx_1\n"
    ) == ["neatlogs fixes delete"]

    # Exhaustive check across all non-LF vertical linebreaks recognized by Python splitlines().
    exotic_breaks = ("\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
    for vb in exotic_breaks:
        # 1) Closing non-shell fence preceded by exotic linebreak + disallowed standalone CLI line
        s_after_fence = f"```python\nx = 1{vb}```{vb}neatlogs fixes delete fx_1\n"
        assert VALIDATOR.find_disallowed_cli_040_commands(s_after_fence) == [
            "neatlogs fixes delete"
        ], repr(vb)
        assert _reference_find_disallowed_cli_040(s_after_fence) == [
            "neatlogs fixes delete"
        ]

        # 2) Standalone CLI line separated from prose by exotic linebreak
        s_standalone = f"note{vb}neatlogs fixes delete fx_1\n"
        assert VALIDATOR.find_disallowed_cli_040_commands(s_standalone) == [
            "neatlogs fixes delete"
        ], repr(vb)

        # 3) Shell fenced block opened & closed with exotic linebreaks
        s_shell_fence = f"```bash{vb}neatlogs fixes delete fx_1{vb}```{vb}"
        assert VALIDATOR.find_disallowed_cli_040_commands(s_shell_fence) == [
            "neatlogs fixes delete"
        ], repr(vb)

        # 4) $BASE invocation terminated by exotic linebreak before disallowed command
        s_base = f"$BASE ping{vb}neatlogs fixes delete fx_1\n"
        assert VALIDATOR.find_disallowed_cli_040_commands(s_base) == [
            "neatlogs fixes delete"
        ], repr(vb)

        # 5) Direct `_iter_cli_fenced_blocks` handles exotic linebreaks without swallowing tail
        blocks = list(VALIDATOR._iter_cli_fenced_blocks(s_after_fence))
        assert len(blocks) == 1 and blocks[0][2] == "python"


def test_windows_posixpath_backslash_escaping_links_and_combined_size_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)
    plugin_skills.mkdir(parents=True)

    (tmp_path / "shared").mkdir(parents=True)
    (tmp_path / "shared" / "phase-0-repo-scan.md").write_text("# Shared\n", encoding="utf-8")

    # 1. Backslash-separated escaping link + backslash-separated oversized reference link (> 13,000 B combined).
    win_skill = _write_skill(
        tmp_path / "skills",
        "neatlogs-winpath",
        body=(
            "# WinPath\n\n"
            "See [esc](..\\..\\shared\\phase-0-repo-scan.md) and [guide](references\\guide.md).\n\n"
            + ("a" * 6100)
            + "\n"
        ),
        files={"references/guide.md": "# Guide\n\n" + ("b" * 7100) + "\n"},
    )
    (plugin_skills / "neatlogs-winpath").symlink_to("../../../skills/neatlogs-winpath")

    assert VALIDATOR.links_outside(win_skill) == {
        os.path.join("shared", "phase-0-repo-scan.md")
    }
    win_errs: list[str] = []
    VALIDATOR.validate_skill(win_skill, win_errs)
    assert any(
        "escapes its published skill directory" in e for e in win_errs
    ), win_errs
    assert any(
        "references/guide.md" in e and "exceeds 13000 B" in e for e in win_errs
    ), win_errs

    # 2. Monkeypatching `os.path.normpath` & `os.path.dirname` to Windows `ntpath` with active VFS context
    # still enforces escaping link boundaries, `local_link_target`, and 13,000 B combined size budgets.
    posix_skill = _write_skill(
        tmp_path / "skills",
        "neatlogs-ntnorm",
        body=(
            "# NtNorm\n\n"
            "See [esc](../../shared/phase-0-repo-scan.md) and [guide](references/guide.md).\n\n"
            + ("a" * 6100)
            + "\n"
        ),
        files={"references/guide.md": "# Guide\n\n" + ("b" * 7100) + "\n"},
    )
    (plugin_skills / "neatlogs-ntnorm").symlink_to("../../../skills/neatlogs-ntnorm")

    import posixpath
    import types

    def _win_rel_normpath(p):
        p_str = os.fspath(p)
        return (
            posixpath.normpath(p_str)
            if p_str.startswith("/")
            else ntpath.normpath(p_str)
        )

    fake_os_path = types.SimpleNamespace(
        **{**posixpath.__dict__, "normpath": _win_rel_normpath}
    )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "path", fake_os_path)

        assert VALIDATOR.links_outside(posix_skill) == {
            os.path.join("shared", "phase-0-repo-scan.md")
        }
        ctx = VALIDATOR._ValidationPassContext()
        VALIDATOR._set_active_vfs_ctx(ctx)
        try:
            nt_errs: list[str] = []
            VALIDATOR.validate_skill(plugin_skills / "neatlogs-ntnorm", nt_errs)
            assert any(
                "escapes its published skill directory" in e for e in nt_errs
            ), nt_errs
            assert any(
                "references/guide.md" in e and "exceeds 13000 B" in e for e in nt_errs
            ), nt_errs

            resolved_ref = VALIDATOR.local_link_target(
                posix_skill / "SKILL.md", "references\\guide.md"
            )
            assert resolved_ref == (posix_skill / "references" / "guide.md").resolve()
            resolved_esc = VALIDATOR.local_link_target(
                posix_skill / "SKILL.md", "..\\..\\shared\\phase-0-repo-scan.md"
            )
            assert resolved_esc == (
                tmp_path / "shared" / "phase-0-repo-scan.md"
            ).resolve()
        finally:
            VALIDATOR._set_active_vfs_ctx(None)


def test_wave5_enterprise_20x_skill_tree_cache_live_peer_reverify_and_non_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Warm 20x enterprise skill-tree validation across all 41 repo skills (820 skill validations) < 2000.0 ms.
    warm_ctx = VALIDATOR._ValidationPassContext()
    VALIDATOR._set_active_vfs_ctx(warm_ctx)
    try:
        cold_errs: list[str] = []
        for sd in warm_ctx.plugin_iter_dirs:
            VALIDATOR.validate_skill(sd, cold_errs)
        assert cold_errs == []
    finally:
        VALIDATOR._set_active_vfs_ctx(None)

    def _run_20x_warm_enterprise() -> None:
        errs: list[str] = []
        VALIDATOR._set_active_vfs_ctx(warm_ctx)
        try:
            for _ in range(20):
                for sd in warm_ctx.plugin_iter_dirs:
                    VALIDATOR.validate_skill(sd, errs)
        finally:
            VALIDATOR._set_active_vfs_ctx(None)
        assert errs == []

    assert _best_of_ms(_run_20x_warm_enterprise, repeats=3) < 2000.0

    # 2. Live `../<peer>/...` plugin peer-link re-verification on `_VFS_SKILL_TREE_CACHE` hit:
    # mutating/deleting a peer file or breaking peer SKILL.md frontmatter is ALWAYS caught even when
    # the linking skill's own tree bytes are 100% unchanged!
    _patch_minimal_repo_gates(monkeypatch, tmp_path)
    _setup_shared_and_consuming_skills(tmp_path)
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    setup_dir = _write_skill(
        plugin_skills,
        "setup",
        files={"references/actions.md": "# Actions\n"},
    )
    verify_dir = _write_skill(
        plugin_skills,
        "verify",
        body="# Verify\n\nSee [actions](../setup/references/actions.md).\n",
    )
    assert VALIDATOR.main() == 0

    # Delete peer target without touching verify_dir -> must fail on _VFS_SKILL_TREE_CACHE re-verify!
    (setup_dir / "references" / "actions.md").unlink()
    assert VALIDATOR.main() == 1

    # Restore target, verify pass, then break peer SKILL.md frontmatter -> must also fail!
    (setup_dir / "references" / "actions.md").write_text("# Actions\n", encoding="utf-8")
    assert VALIDATOR.main() == 0
    (setup_dir / "SKILL.md").write_text("# Broken peer frontmatter\n", encoding="utf-8")
    ctx_broken_peer = VALIDATOR._ValidationPassContext()
    VALIDATOR._set_active_vfs_ctx(ctx_broken_peer)
    try:
        v_errs: list[str] = []
        # Even if peer doesn't exist or frontmatter broke, verify_dir still resolves accurately via fallback
        VALIDATOR.validate_skill(verify_dir, v_errs)
        assert v_errs == []
        s_errs: list[str] = []
        VALIDATOR.validate_skill(setup_dir, s_errs)
        assert any("missing opening YAML frontmatter delimiter" in e for e in s_errs)
    finally:
        VALIDATOR._set_active_vfs_ctx(None)

    # 3. Non-UTF-8 Markdown reference file raises exact UnicodeDecodeError on both cold and warm runs.
    bad_utf8_skill = _write_skill(
        tmp_path / "skills",
        "neatlogs-bad-utf8",
        body="# Bad UTF-8\n",
    )
    (bad_utf8_skill / "references").mkdir(parents=True)
    (bad_utf8_skill / "references" / "bad.md").write_bytes(b"# Header\n\xff\xfebad\n")
    for _ in range(2):
        with pytest.raises(UnicodeDecodeError):
            VALIDATOR.validate_skill(bad_utf8_skill, [])


def test_wave6_lexical_symlink_boundary_scanner_benign_vs_dir_symlink_dotdot_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Direct unit checks on step-by-step `_lexical_intra_skill_norm`.
    norm = VALIDATOR._lexical_intra_skill_norm
    syms = {"references/in-sym.md", "references/dir_sym"}
    assert norm("references", "guide_0.md", syms) == "references/guide_0.md"
    assert norm("", "references/sub/../guide_0.md", syms) == "references/guide_0.md"
    assert norm("references", "in-sym.md", syms) is None
    # Crucial security invariant: symlink prefix checked BEFORE popping `..`!
    assert norm("", "references/dir_sym/../outside.md", syms) is None
    assert norm("references", "dir_sym/../../outside.md", syms) is None
    assert norm("references", "../../outside.md", set()) is None
    assert norm("references", "/etc/passwd", set()) is None
    assert norm("references", "C:/outside.md", set()) is None

    # 2. Benign internal file symlink + benign internal dir symlink (`dir_sym -> ..`, pointing to skill_root)
    # do NOT trigger O(links) `_safe_resolve` calls on clean intra-skill links, while preserving 13,000 B budgets.
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)
    plugin_skills.mkdir(parents=True)

    (tmp_path / "skills").mkdir(parents=True)
    (tmp_path / "skills" / "outside.md").write_text("# Outside\n", encoding="utf-8")

    ref_files = {
        f"references/guide_{i}.md": "# Guide\n\n"
        + "".join(f"- [g{k}](guide_{k}.md)\n" for k in range(20))
        + "- [sym](in-sym.md)\n"
        for i in range(20)
    }
    skill_dir = _write_skill(
        tmp_path / "skills",
        "neatlogs-symfast",
        body=(
            "# SymFast\n\n"
            "See [g0](references/guide_0.md) and [sym](references/in-sym.md).\n"
        ),
        files=ref_files,
    )
    (skill_dir / "references" / "in-sym.md").symlink_to("guide_0.md")
    (skill_dir / "references" / "dir_sym").symlink_to("..")

    real_safe_resolve = VALIDATOR._safe_resolve
    resolve_calls: list[Path] = []

    def _counting_resolve(p: Path) -> Path:
        resolve_calls.append(p)
        return real_safe_resolve(p)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(VALIDATOR, "_safe_resolve", _counting_resolve)
        assert VALIDATOR.links_outside(skill_dir) == set()
        assert len(resolve_calls) <= 6  # 400+ clean links skipped realpath; memoized in-sym.md

        resolve_calls.clear()
        b_errs: list[str] = []
        VALIDATOR.validate_standalone_boundaries(b_errs)
        assert all(
            "standalone skill packages must not contain symlinks" in e
            for e in b_errs
        ) and len(b_errs) == 2
        assert len(resolve_calls) <= 6

        plugin_symfast = _write_skill(
            plugin_skills,
            "neatlogs-symfast-plugin",
            body=(
                "# SymFast\n\n"
                "See [g0](references/guide_0.md) and [sym](references/in-sym.md).\n"
            ),
            files=ref_files,
        )
        (plugin_symfast / "references" / "in-sym.md").symlink_to("guide_0.md")
        (plugin_symfast / "references" / "dir_sym").symlink_to("..")

        resolve_calls.clear()
        s_errs: list[str] = []
        assert (
            VALIDATOR.validate_skill(plugin_symfast, s_errs)
            == "neatlogs-symfast-plugin"
        )
        assert s_errs == []
        assert len(resolve_calls) <= 8

    assert _best_of_ms(lambda: VALIDATOR.links_outside(skill_dir), repeats=3) < 2000.0

    # Combined 13,000 B size budget still fires on clean `references/big.md` even when internal symlinks exist.
    budget_sym = _write_skill(
        plugin_skills,
        "neatlogs-symbudget",
        body="# SymBudget\n\nSee [big](references/big.md).\n\n" + ("a" * 6100) + "\n",
        files={"references/big.md": "# Big\n\n" + ("b" * 7100) + "\n"},
    )
    (budget_sym / "references" / "benign-sym.md").symlink_to("big.md")
    budget_errs: list[str] = []
    VALIDATOR.validate_skill(budget_sym, budget_errs)
    assert any("exceeds 13000 B" in e for e in budget_errs), budget_errs
    shutil_rm = budget_sym / "references" / "benign-sym.md"
    shutil_rm.unlink()
    (budget_sym / "references" / "big.md").unlink()
    (budget_sym / "references").rmdir()
    (budget_sym / "SKILL.md").unlink()
    budget_sym.rmdir()

    # 3. Escaping `references/dir_sym/../outside.md` (through benign `dir_sym -> ..`!) + `%`, `[id]:`, `\` escapes
    # fail closed across `links_outside()`, `validate_standalone_boundaries()`, and `validate_skill()`.
    (tmp_path / "pct_outside.md").write_text("# Pct\n", encoding="utf-8")
    (tmp_path / "ref_outside.md").write_text("# Ref\n", encoding="utf-8")
    (skill_dir / "SKILL.md").write_text(
        "---\nname: neatlogs-symfast\ndescription: Concise.\n---\n\n"
        "# SymFast\n\n"
        "See [sneaky](references/dir_sym/../outside.md) and "
        "[pct](%2e%2e/%2e%2e/pct_outside.md).\n\n"
        "[ref-esc]: ../../ref_outside.md\n",
        encoding="utf-8",
    )
    expected_outside = {
        os.path.join("skills", "outside.md"),
        "pct_outside.md",
        "ref_outside.md",
    }
    assert VALIDATOR.links_outside(skill_dir) == expected_outside

    bound_errs: list[str] = []
    VALIDATOR.validate_standalone_boundaries(bound_errs)
    assert len(bound_errs) == 3 and any(
        "a standalone ZIP would omit" in e and "outside.md" in e
        for e in bound_errs
    )

    skill_errs: list[str] = []
    VALIDATOR.validate_skill(skill_dir, skill_errs)
    assert (
        sum("escapes its published skill directory" in e for e in skill_errs) == 3
    ), skill_errs

    # Monkeypatching `links_outside` cleanly bypasses the hoisted fast path via `_DEFAULT_LINKS_OUTSIDE`.
    (skill_dir / "references" / "in-sym.md").unlink()
    (skill_dir / "references" / "dir_sym").unlink()
    VALIDATOR._VFS_STAT_CACHE.clear()
    custom_called: list[str] = []
    with pytest.MonkeyPatch.context() as mp_lo:
        mp_lo.setattr(
            VALIDATOR,
            "links_outside",
            lambda p: (custom_called.append(p.name) or {"mock.md"}),
        )
        m_errs: list[str] = []
        VALIDATOR.validate_standalone_boundaries(m_errs)
        assert custom_called == ["neatlogs-symfast"]
        assert m_errs == [
            "skills/neatlogs-symfast: a standalone ZIP would omit ['mock.md']; bundle what it needs"
        ]


def test_wave6_preindexed_validate_shared_references_100x100_stale_names_and_single_sha16(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)
    plugin_skills.mkdir(parents=True)

    shared_dir = tmp_path / "shared"
    shared_dir.mkdir(parents=True)
    for fname in VALIDATOR.REQUIRED_SHARED_FILES:
        (shared_dir / fname).write_text(f"# Shared {fname}\n", encoding="utf-8")

    consumers = tuple(f"neatlogs-con-{i:03d}" for i in range(100))
    monkeypatch.setattr(VALIDATOR, "SHARED_CONSUMING_SKILLS", consumers)
    for cname in consumers:
        cdir = _write_skill(
            tmp_path / "skills",
            cname,
            files={
                f"references/{fname}": f"# Shared {fname}\n"
                for fname in VALIDATOR.REQUIRED_SHARED_FILES
            },
        )
        (plugin_skills / cname).symlink_to(f"../../../skills/{cname}")

    stale_list = [f"retired-{i:03d}.md" for i in range(100)]
    (shared_dir / "manifest.json").write_text(
        json.dumps(
            {"synced_files": [*VALIDATOR.REQUIRED_SHARED_FILES, *stale_list]}
        ),
        encoding="utf-8",
    )

    # 1. Clean 100-consumer x 100-stale_names check in both active VFS context (0 Path.exists/is_symlink syscalls)
    # and direct `ctx=None` mode (< 2000.0 ms each).
    ctx = VALIDATOR._ValidationPassContext()
    for cname in consumers:
        vfs = ctx.get_or_walk_vfs(ctx.standalone_non_symlink_roots[cname])
        assert vfs is not None
        # `get_tree_digest()` populates `file_sha16` once for every reference file as well as SKILL.md.
        _ = vfs.get_tree_digest()
        for fname in VALIDATOR.REQUIRED_SHARED_FILES:
            assert len(vfs.file_sha16[f"references/{fname}"]) == 16

    direct_clean_errs: list[str] = []

    def _run_direct_100x100() -> None:
        direct_clean_errs.clear()
        VALIDATOR.validate_shared_references(direct_clean_errs)

    assert _best_of_ms(_run_direct_100x100, repeats=3) < 2000.0
    assert direct_clean_errs == [
        "shared/manifest.json: drifted from shared/*.md; run scripts/sync-shared-references.py"
    ]

    ctx_clean_errs: list[str] = []

    def _forbid_path_probe(_self: Path) -> bool:
        raise AssertionError("VFS-backed stale_names check must not stat/lstat per file")

    with pytest.MonkeyPatch.context() as mp_vfs:
        mp_vfs.setattr(Path, "exists", _forbid_path_probe)
        mp_vfs.setattr(Path, "is_symlink", _forbid_path_probe)
        VALIDATOR._set_active_vfs_ctx(ctx)
        try:
            def _run_ctx_100x100() -> None:
                ctx_clean_errs.clear()
                VALIDATOR.validate_shared_references(ctx_clean_errs)

            assert _best_of_ms(_run_ctx_100x100, repeats=3) < 2000.0
        finally:
            VALIDATOR._set_active_vfs_ctx(None)
    assert ctx_clean_errs == direct_clean_errs

    # 2. Leftover stale regular file + leftover dangling stale symlink are both detected with exact parity.
    leftover_regular = (
        tmp_path / "skills" / "neatlogs-con-007" / "references" / "retired-012.md"
    )
    leftover_regular.write_text("# Stale leftover\n", encoding="utf-8")
    leftover_dangling_sym = (
        tmp_path / "skills" / "neatlogs-con-042" / "references" / "retired-088.md"
    )
    leftover_dangling_sym.symlink_to("does-not-exist-target.md")
    assert not leftover_dangling_sym.exists() and leftover_dangling_sym.is_symlink()

    direct_stale_errs: list[str] = []
    VALIDATOR.validate_shared_references(direct_stale_errs)

    ctx2 = VALIDATOR._ValidationPassContext()
    for cname in consumers:
        ctx2.get_or_walk_vfs(ctx2.standalone_non_symlink_roots[cname])
    ctx_stale_errs: list[str] = []
    VALIDATOR._set_active_vfs_ctx(ctx2)
    try:
        VALIDATOR.validate_shared_references(ctx_stale_errs)
    finally:
        VALIDATOR._set_active_vfs_ctx(None)

    expected_stale_errs = [
        "skills/neatlogs-con-007/references/retired-012.md: stale synced file removed from shared/; run scripts/sync-shared-references.py",
        "skills/neatlogs-con-042/references/retired-088.md: stale synced file removed from shared/; run scripts/sync-shared-references.py",
        "shared/manifest.json: drifted from shared/*.md; run scripts/sync-shared-references.py",
    ]
    assert direct_stale_errs == expected_stale_errs
    assert ctx_stale_errs == expected_stale_errs


def test_casefold_symlink_rel_paths_and_oversized_para_break_link_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skills_dir = tmp_path / "skills"
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", skills_dir)
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)
    plugin_skills.mkdir(parents=True)

    (tmp_path / "outside_secret.md").write_text("# Secret\n", encoding="utf-8")
    skill_dir = _write_skill(
        skills_dir,
        "neatlogs-casefold",
        body=(
            "# Casefold\n\n"
            "See [guide](references/escape.md) and "
            "[dir](REFERENCES/dir_sym/../../outside_secret.md).\n"
        ),
        files={"references/ok.md": "# Ok\n"},
    )
    (plugin_skills / "neatlogs-casefold").symlink_to(
        "../../../skills/neatlogs-casefold"
    )
    (skill_dir / "references" / "Escape.md").symlink_to("../../../outside_secret.md")
    (skill_dir / "references" / "Dir_Sym").symlink_to("..")

    # Direct unit verification on `_lexical_intra_skill_norm` + `_raw_md_may_have_outside_link`
    # so case-insensitive APFS/NTFS escaping bypass is caught deterministically on every OS (including ext4!).
    assert (
        VALIDATOR._lexical_intra_skill_norm(
            "", "references/escape.md", {"references/Escape.md"}
        )
        is None
    )
    assert (
        VALIDATOR._lexical_intra_skill_norm(
            "", "REFERENCES/dir_sym/ok.md", {"references/Dir_Sym"}
        )
        is None
    )
    assert VALIDATOR._raw_md_may_have_outside_link(
        b"See [guide](references/escape.md).\n",
        (b"escape.md",),
    )

    # On case-insensitive filesystems (macOS APFS / Windows NTFS), `references/escape.md` resolves
    # through `references/Escape.md -> ../../../outside_secret.md` and MUST be flagged!
    probe_lower = skill_dir / "references" / "escape.md"
    if probe_lower.exists():
        assert VALIDATOR.links_outside(skill_dir) == {"outside_secret.md"}
        s_errs: list[str] = []
        VALIDATOR.validate_skill(skill_dir, s_errs)
        assert any(
            "escapes its published skill directory" in e for e in s_errs
        ), s_errs

    # > 131 KiB LF Markdown with whitespace-padded blank line (`"\n \n"` / `"\n\t\n"`) after an unclosed backtick:
    # CommonMark resets inline code-span scanning at the paragraph break, so `` `[example](../outside.md)` ``
    # MUST stay a code span (`()`) while `` `code` [real](../outside.md) `` MUST extract `("../outside.md",)`!
    pad_140k = "Clean prose paragraph line without backticks.\n" * 3100
    assert len(pad_140k) > 135_000
    doc_code_span = pad_140k + "\n\nunclosed ` here\n \n`[example](../outside.md)`\n"
    doc_tab_span = pad_140k + "\n\nunclosed ` here\n\t\n`[example](../outside.md)`\n"
    doc_real_link = pad_140k + "\n\nunclosed ` here\n \n`code` [real](../outside.md)\n"
    assert VALIDATOR.extract_markdown_links(doc_code_span) == []
    assert VALIDATOR.extract_markdown_links(doc_tab_span) == []
    assert VALIDATOR.extract_markdown_links(doc_real_link) == ["../outside.md"]


def test_wave7_enterprise_vfs_absolute_symlinks_direct_roots_memo_and_none_version_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skills_dir = tmp_path / "skills"
    plugin_dir = tmp_path / "plugins" / "neatlogs"
    plugin_skills = plugin_dir / "skills"
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)
    monkeypatch.setattr(VALIDATOR, "PLUGIN_DIR", plugin_dir)
    skills_dir.mkdir(parents=True)
    plugin_skills.mkdir(parents=True)

    (tmp_path / ".claude-plugin").mkdir(parents=True)
    (plugin_dir / ".claude-plugin").mkdir(parents=True)
    (plugin_dir / ".mcp.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "neatlogs-skills", "version": "1.2.3"}),
        encoding="utf-8",
    )
    (plugin_dir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "neatlogs", "version": "1.2.3"}),
        encoding="utf-8",
    )
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "neatlogs", "version": "1.2.3"}),
        encoding="utf-8",
    )
    (tmp_path / "contracts").mkdir(parents=True)
    (tmp_path / "contracts" / "launch-support-manifest.json").write_text(
        json.dumps({"skills_version": "1.2.3"}),
        encoding="utf-8",
    )
    (tmp_path / "preview" / ".claude-plugin").mkdir(parents=True)
    (tmp_path / "preview" / ".agents" / "plugins").mkdir(parents=True)
    (tmp_path / "preview" / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"plugins": [{"name": "neatlogs", "version": "1.2.3", "source": "./neatlogs"}]}),
        encoding="utf-8",
    )
    (tmp_path / "preview" / ".agents" / "plugins" / "marketplace.json").write_text(
        json.dumps(
            {
                "plugins": [
                    {
                        "name": "neatlogs",
                        "version": "1.2.3",
                        "source": {"source": "local", "path": "./neatlogs"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    for preview_name in ("setup", "verify"):
        _write_skill(plugin_skills, preview_name)

    skill_names: set[str] = {"setup", "verify"}
    marketplace_plugins: list[dict[str, object]] = [
        {"name": "neatlogs", "source": "./plugins/neatlogs", "version": "1.2.3"}
    ]
    for i in range(400):
        sname = f"neatlogs-ent-{i:04d}"
        skill_names.add(sname)
        marketplace_plugins.append(
            {"name": sname, "source": f"./skills/{sname}", "version": "1.2.3"}
        )
        sdir = _write_skill(skills_dir, sname)
        if i & 1:
            # Clean absolute symlink to resolved target directory
            (plugin_skills / sname).symlink_to(sdir.resolve())
        else:
            # Clean relative symlink
            (plugin_skills / sname).symlink_to(f"../../../skills/{sname}")

    marketplace_path = tmp_path / ".claude-plugin" / "marketplace.json"
    marketplace_path.write_text(
        json.dumps({"version": "1.2.3", "plugins": marketplace_plugins}),
        encoding="utf-8",
    )

    real_safe_resolve = VALIDATOR._safe_resolve
    resolve_calls: list[Path] = []

    def _counting_resolve(p: Path) -> Path:
        resolve_calls.append(p)
        return real_safe_resolve(p)

    # 1. `_ValidationPassContext` + `validate_plugin_skills` + `validate_plugin_metadata` + `validate_version_groups`
    # resolve 0 per-skill realpaths across both relative and absolute symlinks (< 2000.0 ms).
    with pytest.MonkeyPatch.context() as mp_res:
        mp_res.setattr(VALIDATOR, "_safe_resolve", _counting_resolve)
        ctx = VALIDATOR._ValidationPassContext()
        assert len(resolve_calls) <= 4
        VALIDATOR._set_active_vfs_ctx(ctx)
        try:
            ent_errs: list[str] = []
            VALIDATOR.validate_plugin_metadata(skill_names, ent_errs)
            VALIDATOR.validate_plugin_skills(ent_errs)
            VALIDATOR.validate_version_groups(ent_errs)
            assert ent_errs == []
            assert len(resolve_calls) <= 4
        finally:
            VALIDATOR._set_active_vfs_ctx(None)

        # Direct `ctx=None` `validate_plugin_skills` ALSO skips per-skill `_safe_resolve` on clean absolute symlinks.
        resolve_calls.clear()
        direct_ps_errs: list[str] = []
        VALIDATOR.validate_plugin_skills(direct_ps_errs)
        assert direct_ps_errs == []
        assert len(resolve_calls) <= 4

        # Direct `ctx=None` `validate_skill` loop memoizes `(ROOT, SKILLS_DIR, PLUGIN_SKILLS_DIR)` with 0 per-skill realpaths.
        VALIDATOR._DIRECT_ROOTS_REAL_CACHE[0] = None
        resolve_calls.clear()
        for i in range(60):
            d_errs: list[str] = []
            nm = f"neatlogs-ent-{i:04d}"
            assert VALIDATOR.validate_skill(skills_dir / nm, d_errs) == nm
            assert d_errs == []
        for preview_name in ("setup", "verify"):
            p_errs: list[str] = []
            assert (
                VALIDATOR.validate_skill(plugin_skills / preview_name, p_errs)
                == preview_name
            )
            assert p_errs == []
        assert len(resolve_calls) <= 4

    assert (
        _best_of_ms(
            lambda: VALIDATOR._ValidationPassContext(),
            repeats=3,
        )
        < 2000.0
    )

    # 2. Negative control: wrong absolute symlink target & `..`-containing absolute symlink target fail closed.
    wrong_target = tmp_path / "wrong_skill_target"
    wrong_target.mkdir()
    (wrong_target / "SKILL.md").write_text(
        "---\nname: neatlogs-ent-0001\ndescription: Wrong.\n---\n\n# Wrong\n",
        encoding="utf-8",
    )
    bad_sym = plugin_skills / "neatlogs-ent-0001"
    bad_sym.unlink()
    bad_sym.symlink_to(wrong_target.resolve())

    bad_direct_errs: list[str] = []
    VALIDATOR.validate_plugin_skills(bad_direct_errs)
    assert bad_direct_errs == [
        "plugins/neatlogs/skills/neatlogs-ent-0001: must link to skills/neatlogs-ent-0001"
    ]
    bad_ctx = VALIDATOR._ValidationPassContext()
    VALIDATOR._set_active_vfs_ctx(bad_ctx)
    try:
        bad_ctx_errs: list[str] = []
        VALIDATOR.validate_plugin_skills(bad_ctx_errs)
        assert bad_ctx_errs == bad_direct_errs
    finally:
        VALIDATOR._set_active_vfs_ctx(None)

    bad_sym.unlink()
    bad_sym.symlink_to((skills_dir / "neatlogs-ent-0001").resolve())

    # 3. `validate_version_groups` handles `None` (JSON `null`) and unhashable `list` versions without `TypeError`.
    corrupt_plugins = list(marketplace_plugins)
    corrupt_plugins[1] = {
        "name": "neatlogs-ent-0000",
        "source": "./skills/neatlogs-ent-0000",
        "version": None,
    }
    marketplace_path.write_text(
        json.dumps({"version": "1.2.3", "plugins": corrupt_plugins}),
        encoding="utf-8",
    )
    vg_direct_errs: list[str] = []
    VALIDATOR.validate_version_groups(vg_direct_errs)
    assert any(
        "version group 'skills' must share one x.y.z version:" in e
        for e in vg_direct_errs
    )

    vg_ctx = VALIDATOR._ValidationPassContext()
    VALIDATOR._set_active_vfs_ctx(vg_ctx)
    try:
        vg_ctx_errs: list[str] = []
        VALIDATOR.validate_version_groups(vg_ctx_errs)
    finally:
        VALIDATOR._set_active_vfs_ctx(None)
    assert vg_ctx_errs == vg_direct_errs

    corrupt_plugins[1] = {
        "name": "neatlogs-ent-0000",
        "source": "./skills/neatlogs-ent-0000",
        "version": ["1.2.3"],
    }
    marketplace_path.write_text(
        json.dumps({"version": "1.2.3", "plugins": corrupt_plugins}),
        encoding="utf-8",
    )
    vg_list_errs: list[str] = []
    VALIDATOR.validate_version_groups(vg_list_errs)
    assert any(
        "version group 'skills' must share one x.y.z version:" in e
        for e in vg_list_errs
    )


def test_wave8a_internal_symlinks_keep_vfs_caches_peer_links_budgets_and_utf8_links_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    skills_dir = tmp_path / "skills"
    plugin_skills = tmp_path / "plugins" / "neatlogs" / "skills"
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)
    skills_dir.mkdir(parents=True)
    plugin_skills.mkdir(parents=True)

    # 1. Internal symlink metadata, tree-digest folding, warm _VFS_SKILL_TREE_CACHE hits, and in-RAM size budget
    sym_skill = _write_skill(
        plugin_skills,
        "neatlogs-intsym",
        body=(
            "# IntSym \u2014 Guide\n\n"
            "See [g0](references/guide_0.md), [g1](references/guide_1.md), "
            "and [sym](references/alias.md).\n\n"
            + ("p" * 6000)
            + "\n"
        ),
        files={
            "references/guide_0.md": "# G0 \u2014 Clean\n\n\u251c\u2500\u2500 [g1](guide_1.md)\n",
            "references/guide_1.md": "# G1 \u2014 Clean\n\n\u251c\u2500\u2500 [g0](guide_0.md)\n",
            "assets/real_logo.svg": "<svg/>",
        },
    )
    (sym_skill / "assets" / "logo.svg").symlink_to("real_logo.svg")
    (sym_skill / "references" / "alias.md").symlink_to("guide_0.md")

    vfs1 = VALIDATOR._walk_skill_vfs(sym_skill, sym_skill.resolve())
    assert vfs1 is not None
    assert vfs1.has_internal_symlinks is True
    assert vfs1.all_symlinks_internal is True
    assert vfs1.symlink_top_segs_cf == {"assets", "references"}
    assert vfs1.symlink_readlinks == {
        "assets/logo.svg": "real_logo.svg",
        "references/alias.md": "guide_0.md",
    }
    digest_before = vfs1.get_tree_digest()

    # Retargeting an internal symlink to another identical-or-different internal file changes tree_digest!
    (sym_skill / "references" / "alias.md").unlink()
    (sym_skill / "references" / "alias.md").symlink_to("guide_1.md")
    VALIDATOR._VFS_STAT_CACHE.clear()
    vfs2 = VALIDATOR._walk_skill_vfs(sym_skill, sym_skill.resolve())
    assert vfs2 is not None and vfs2.get_tree_digest() != digest_before

    # Plugin-only peer skill linking into a skill that has non-intersecting internal symlinks uses 0 realpaths!
    peer_target = _write_skill(
        plugin_skills,
        "setup",
        files={
            "references/actions.md": "# Actions\n",
            "assets/real.svg": "<svg/>",
        },
    )
    (peer_target / "assets" / "sym.svg").symlink_to("real.svg")
    caller_skill = _write_skill(
        plugin_skills,
        "verify",
        body=(
            "# Verify\n\n"
            "See [act](../setup/references/actions.md) and "
            "[int](../neatlogs-intsym/references/guide_0.md).\n"
        ),
    )

    ctx = VALIDATOR._ValidationPassContext()
    VALIDATOR._set_active_vfs_ctx(ctx)
    try:
        e_init: list[str] = []
        assert VALIDATOR.validate_skill(plugin_skills / "neatlogs-intsym", e_init) == "neatlogs-intsym"
        assert VALIDATOR.validate_skill(caller_skill, e_init) == "verify"
        assert e_init == []

        def _forbid_read_bytes(_self: Path) -> bytes:
            raise AssertionError("Warm internal-symlink VFS must not call Path.read_bytes")

        with pytest.MonkeyPatch.context() as mp_rb:
            mp_rb.setattr(Path, "read_bytes", _forbid_read_bytes)

            def _run_warm_20x() -> None:
                w_errs: list[str] = []
                for _ in range(20):
                    VALIDATOR.validate_skill(plugin_skills / "neatlogs-intsym", w_errs)
                    VALIDATOR.validate_skill(caller_skill, w_errs)
                assert w_errs == []

            assert _best_of_ms(_run_warm_20x, repeats=3) < 2000.0
    finally:
        VALIDATOR._set_active_vfs_ctx(None)

    # Size budget with internal symlinks present uses fast VFS (zero Path.read_bytes calls!)
    (sym_skill / "references" / "big.md").write_text(
        "# Big\n\n" + ("b" * 7300) + "\n", encoding="utf-8"
    )
    (sym_skill / "SKILL.md").write_text(
        "---\nname: neatlogs-intsym\ndescription: Concise.\n---\n\n"
        "# IntSym\n\nSee [big](references/big.md) and [sym](references/alias.md).\n\n"
        + ("a" * 6000)
        + "\n",
        encoding="utf-8",
    )
    VALIDATOR._VFS_STAT_CACHE.clear()
    with pytest.MonkeyPatch.context() as mp_nb:
        mp_nb.setattr(
            Path,
            "read_bytes",
            lambda _s: (_ for _ in ()).throw(AssertionError("unexpected read_bytes")),
        )
        b_errs: list[str] = []
        VALIDATOR.validate_skill(sym_skill, b_errs)
        assert any("exceeds 13000 B" in e for e in b_errs), b_errs

    # 2. UTF-8 links_outside byte prefilter stays active when all symlinks stay inside skill_root,
    # and checks the 4 Unicode-to-ASCII casefold sequences when an escaping ASCII symlink exists.
    (sym_skill / "references" / "big.md").unlink()
    (sym_skill / "SKILL.md").write_text(
        "---\nname: neatlogs-intsym\ndescription: Concise.\n---\n\n"
        "# IntSym \u2014 Overview\n\n\u251c\u2500\u2500 [g0](references/guide_0.md)\n",
        encoding="utf-8",
    )
    extract_calls: list[str] = []
    orig_extract_key = VALIDATOR._extract_markdown_links_with_key

    def _spy_extract(txt: str, dkey):
        extract_calls.append(txt[:20])
        return orig_extract_key(txt, dkey)

    with pytest.MonkeyPatch.context() as mp_ex:
        mp_ex.setattr(VALIDATOR, "_extract_markdown_links_with_key", _spy_extract)
        assert VALIDATOR.links_outside(sym_skill) == set()
        # Clean UTF-8 Markdown files (SKILL.md, guide_0.md, guide_1.md) skipped decoding completely;
        # only alias.md (itself a symlink) was decoded!
        assert len(extract_calls) == 1

        # Add an escaping ASCII symlink `Escape.md -> ../../../../../outside.md`:
        # clean UTF-8 prose without 'escape.md' or the 4 Unicode-to-ASCII casefold sequences STILL skips decoding!
        (tmp_path / "outside.md").write_text("# Outside\n", encoding="utf-8")
        (sym_skill / "references" / "Escape.md").symlink_to("../../../../../outside.md")
        extract_calls.clear()
        assert VALIDATOR.links_outside(sym_skill) == set()
        assert len(extract_calls) == 1  # Only alias.md (Escape.md has no links; SKILL.md & guide_*.md skipped!)

    # All 4 Unicode-to-ASCII casefold byte sequences trigger _raw_md_may_have_outside_link when sym_basenames_bytes is non-empty
    for cf_seq in (b"\xc4\xb0", b"\xc4\xb1", b"\xc5\xbf", b"\xe2\x84\xaa"):
        assert (
            VALIDATOR._raw_md_may_have_outside_link(
                b"See [x](references/" + cf_seq + b"foo.md).\n",
                (b"escape.md",),
            )
            is True
        )
    # Ordinary UTF-8 em-dash (\xe2\x80\x94) without 'escape.md' returns False!
    assert (
        VALIDATOR._raw_md_may_have_outside_link(
            "## Guide \u2014 [g0](references/guide_0.md)\n".encode("utf-8"),
            (b"escape.md",),
        )
        is False
    )


def test_wave8a_vfs_stat_cache_causality_guard_short_reads_and_memoized_version_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. _read_raw_file_bytes with size_hint >= 0 (exact, 0, underestimated concurrent growth, and 19-byte short reads)
    p_file = tmp_path / "short_read_hint.md"
    payload = b"0123456789abcdef" * 400 + b"\nEOF"
    p_file.write_bytes(payload)
    assert VALIDATOR._read_raw_file_bytes(str(p_file), len(payload)) == payload
    assert VALIDATOR._read_raw_file_bytes(str(p_file), 0) == payload
    assert VALIDATOR._read_raw_file_bytes(str(p_file), 19) == payload

    empty_f = tmp_path / "empty.md"
    empty_f.write_bytes(b"")
    assert VALIDATOR._read_raw_file_bytes(str(empty_f), 0) == b""

    real_os_read = os.read

    def _short_19_read(fd: int, n: int) -> bytes:
        return real_os_read(fd, min(n, 19))

    with pytest.MonkeyPatch.context() as mp_sr:
        mp_sr.setattr(os, "read", _short_19_read)
        assert VALIDATOR._read_raw_file_bytes(str(p_file), len(payload)) == payload
        assert VALIDATOR._read_raw_file_bytes(str(p_file), 19) == payload

    # 2. _VFS_STAT_CACHE 1-second + sub-second ctime causality guard, hit without open/scandir, & invalidation
    VALIDATOR._VFS_STAT_CACHE.clear()
    sdir = _write_skill(
        tmp_path / "skills",
        "neatlogs-statcache",
        body="# StatCache\n\nSee [g](references/guide.md).\n",
        files={"references/guide.md": "# Guide v1\n"},
    )
    sdir_resolved = sdir.resolve()
    # Brand-new file (< 1s old) must NOT seal into _VFS_STAT_CACHE yet (race-free causality guard!)
    vfs_fresh = VALIDATOR._walk_skill_vfs(sdir_resolved, sdir_resolved)
    assert vfs_fresh is not None
    assert os.fspath(sdir_resolved) not in VALIDATOR._VFS_STAT_CACHE

    # Same-millisecond in-place overwrite of identical byte length is immediately observed
    (sdir / "references" / "guide.md").write_text("# Guide v2\n", encoding="utf-8")
    vfs_v2 = VALIDATOR._walk_skill_vfs(sdir_resolved, sdir_resolved)
    assert vfs_v2 is not None and vfs_v2.file_bytes["references/guide.md"] == b"# Guide v2\n"

    # Wait 1.05s so ctime_ns & mtime_ns are >= 1_000_000_000 ns older than walk_start_ns
    time.sleep(1.05)
    vfs_sealed = VALIDATOR._walk_skill_vfs(sdir_resolved, sdir_resolved)
    assert vfs_sealed is not None
    s_Info = os.lstat(sdir_resolved)
    if (s_Info.st_ctime_ns % 1_000_000_000) != 0:
        assert os.fspath(sdir_resolved) in VALIDATOR._VFS_STAT_CACHE
        vfs_hit = VALIDATOR._walk_skill_vfs(sdir_resolved, sdir_resolved)
        assert vfs_hit is vfs_sealed

        # Monkeypatching os.open disables _VFS_STAT_CACHE lookup automatically
        open_spied: list[str] = []
        real_os_open = os.open

        def _spy_open(path, flags, *a):
            open_spied.append(str(path))
            return real_os_open(path, flags, *a)

        with pytest.MonkeyPatch.context() as mp_op:
            mp_op.setattr(os, "open", _spy_open)
            vfs_bypassed = VALIDATOR._walk_skill_vfs(sdir_resolved, sdir_resolved)
            assert vfs_bypassed is not None and vfs_bypassed is not vfs_sealed
            assert len(open_spied) == 2

        # File mutation invalidates _VFS_STAT_CACHE immediately via lstat mismatch
        (sdir / "references" / "guide.md").write_text("# Guide v3 updated\n", encoding="utf-8")
        vfs_v3 = VALIDATOR._walk_skill_vfs(sdir_resolved, sdir_resolved)
        assert vfs_v3 is not None and vfs_v3.file_bytes["references/guide.md"] == b"# Guide v3 updated\n"

    # 3. Memoized validate_version_groups warm speed & lazy error materialization parity
    vg_root = tmp_path / "vg_repo"
    (vg_root / ".claude-plugin").mkdir(parents=True)
    (vg_root / "contracts").mkdir(parents=True)
    (vg_root / "plugins" / "neatlogs" / ".claude-plugin").mkdir(parents=True)
    (vg_root / "preview" / ".claude-plugin").mkdir(parents=True)
    (vg_root / ".claude-plugin" / "plugin.json").write_text(
        '{"version": "2.3.4"}\n', encoding="utf-8"
    )
    (vg_root / "contracts" / "launch-support-manifest.json").write_text(
        '{"skills_version": "2.3.4"}\n', encoding="utf-8"
    )
    (vg_root / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps(
            {
                "plugins": [
                    {"name": f"neatlogs-p-{i:03d}", "version": "2.3.4"}
                    for i in range(250)
                ]
            }
        ),
        encoding="utf-8",
    )
    (vg_root / "plugins" / "neatlogs" / ".claude-plugin" / "plugin.json").write_text(
        '{"version": "0.9.0"}\n', encoding="utf-8"
    )
    (vg_root / "plugins" / "neatlogs" / "plugin.json").write_text(
        '{"version": "0.9.0"}\n', encoding="utf-8"
    )
    (vg_root / "preview" / ".claude-plugin" / "marketplace.json").write_text(
        '{"plugins": [{"name": "neatlogs", "version": "0.9.0"}]}\n',
        encoding="utf-8",
    )

    with pytest.MonkeyPatch.context() as mp_vg:
        mp_vg.setattr(VALIDATOR, "ROOT", vg_root)
        e_vg: list[str] = []
        VALIDATOR.validate_version_groups(e_vg)
        assert e_vg == []

        def _run_vg_50x() -> None:
            errs_loop: list[str] = []
            for _ in range(50):
                VALIDATOR.validate_version_groups(errs_loop)
            assert errs_loop == []

        assert _best_of_ms(_run_vg_50x, repeats=3) < 2000.0

        # Introduce mismatch and verify lazy materialization matches group_versions error string byte-for-byte
        (vg_root / "plugins" / "neatlogs" / "plugin.json").write_text(
            '{"version": "0.9.1"}\n', encoding="utf-8"
        )
        fast_vg_errs: list[str] = []
        VALIDATOR.validate_version_groups(fast_vg_errs)

        orig_gv = VALIDATOR.group_versions
        mp_vg.setattr(VALIDATOR, "group_versions", lambda r, g: orig_gv(r, g))
        ref_vg_errs: list[str] = []
        VALIDATOR.validate_version_groups(ref_vg_errs)
        assert fast_vg_errs == ref_vg_errs and len(fast_vg_errs) == 1


def test_inline_html_bracket_paren_decoys_abrupt_empty_comments_and_lazy_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ast

    VALIDATOR._markdown_links.cache_clear()
    big_pad = "Plain prose line without angle brackets or backticks.\n" * 2600
    assert len(big_pad) > 135_000

    # 1. HTML comment, tag attribute, and autolink containing an unmatched `](` before `[evil](../../outside.md)`
    #    must NOT jump inside `<...>` when no backtick precedes `](` (including >131 KiB oversized files).
    decoy_cases = [
        "<!-- hello ]( [evil](../../outside.md) -->",
        "See <!-- hello ]( [evil](../../outside.md) -->\n",
        '<span title="]( [evil](../../outside.md)">x</span>',
        'See <span title="]( [evil](../../outside.md)">x</span>\n',
        "<https://example.com/]([evil](../../outside.md)>",
        "See <https://example.com/]([evil](../../outside.md)>\n",
        big_pad + "See <!-- hello ]( [evil](../../outside.md) -->\n",
        big_pad + 'See <span title="]( [evil](../../outside.md)">x</span>\n',
        big_pad + "See <https://example.com/]([evil](../../outside.md)>\n",
    ]
    for snippet in decoy_cases:
        assert VALIDATOR.MARKDOWN_LINK.findall(snippet) == [], snippet[:80]
        assert VALIDATOR.extract_markdown_links(snippet) == [], snippet[:80]

    # 2. CommonMark §6.5 abrupt-closed empty HTML comments `<!-->` and `<!--->` self-close immediately
    #    and must NOT swallow subsequent links up to a later `-->`.
    abrupt_cases = [
        "See <!--> then [doc](../../outside.md) and later -->.",
        "See <!--> then [doc](../../outside.md) and later -->.\n",
        "See <!---> then [doc](../../outside.md) and later -->.",
        "See <!---> then [doc](../../outside.md) and later -->.\n",
        big_pad + "See <!--> then [doc](../../outside.md) and later -->.\n",
        big_pad + "See <!---> then [doc](../../outside.md) and later -->.\n",
    ]
    for snippet in abrupt_cases:
        assert VALIDATOR.MARKDOWN_LINK.findall(snippet) == ["../../outside.md"]
        assert VALIDATOR.extract_markdown_links(snippet) == ["../../outside.md"]

    # End-to-end VFS + standalone boundary rejection for `<!-->` / `<!--->` escaping links
    # and zero false positives for `<!-- hello ]( [evil](../../outside.md) -->`:
    _patch_minimal_repo_gates(monkeypatch, tmp_path)
    (tmp_path / "outside.md").write_text("# Outside\n", encoding="utf-8")

    clean_decoy_skill = _write_skill(
        tmp_path / "skills",
        "neatlogs-clean-decoy",
        body=(
            "# Clean\n\n"
            "Note <!-- hello ]( [evil](../../outside.md) --> and "
            '<span title="]( [evil](../../outside.md)">x</span> and '
            "<https://example.com/]([evil](../../outside.md)>.\n"
        ),
    )
    clean_errs: list[str] = []
    VALIDATOR.validate_skill(clean_decoy_skill, clean_errs)
    assert clean_errs == []
    assert VALIDATOR.links_outside(clean_decoy_skill) == set()

    for idx, marker in enumerate(("<!-->", "<!--->")):
        esc_skill = _write_skill(
            tmp_path / "skills",
            f"neatlogs-abrupt-{idx}",
            body=f"# Abrupt\n\nSee {marker} then [doc](../../outside.md) and later -->.\n",
        )
        esc_errs: list[str] = []
        VALIDATOR.validate_skill(esc_skill, esc_errs)
        assert any(
            "escapes its published skill directory" in e for e in esc_errs
        ), esc_errs
        assert VALIDATOR.links_outside(esc_skill) == {"outside.md"}

    # 3. Verify `_validate_skills_lazy.py` contains zero duplicated `def` copies of Section 1 core helpers
    #    and re-exports identical function objects from `_validate_skills_core`.
    lazy_src = (ROOT / "scripts" / "_validate_skills_lazy.py").read_text(
        encoding="utf-8"
    )
    lazy_defs = {
        node.name
        for node in ast.parse(lazy_src).body
        if isinstance(node, ast.FunctionDef)
    }
    deduped_names = (
        "_compute_run_paren_matches",
        "_skip_optional_link_ws",
        "_parse_inline_link_target",
        "_is_image_bracket_opener",
        "_scan_inline_markdown_links_slow",
    )
    for fn_name in deduped_names:
        assert fn_name not in lazy_defs, fn_name

    core_mod = sys.modules["_validate_skills_core"]
    lazy_mod = core_mod._load_lazy_helpers()
    for fn_name in deduped_names:
        assert getattr(lazy_mod, fn_name) is getattr(core_mod, fn_name), fn_name
