"""Comprehensive parity, determinism, security, C-locale, and atomic rollback tests for scripts/package-skills.py."""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import zipfile
import zlib
from pathlib import Path
from types import ModuleType

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import load_validator  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
PACKAGER_PATH = ROOT / "scripts" / "package-skills.py"
VALIDATOR = load_validator()


def _load_packager() -> ModuleType:
    spec = importlib.util.spec_from_file_location("package_skills", PACKAGER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PACKAGER = _load_packager()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_skill(
    skills_root: Path,
    skill_id: str,
    description: str | None = "Synthetic test skill description.",
    extra_files: dict[str, bytes] | None = None,
) -> Path:
    sdir = skills_root / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    if description is None:
        frontmatter = f"---\nname: {skill_id}\n---\n\n# {skill_id}\n"
    else:
        frontmatter = (
            f"---\nname: {skill_id}\ndescription: {description}\n---\n\n# {skill_id}\n"
        )
    (sdir / "SKILL.md").write_text(frontmatter, encoding="utf-8")
    if extra_files:
        for rel, payload in extra_files.items():
            target = sdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
    return sdir


def _collect_expected_skill_tree(skill_dir: Path, skill_id: str) -> dict[str, bytes | None]:
    """Collect expected ZIP member paths -> bytes (None for explicit directory entries)."""
    expected: dict[str, bytes | None] = {f"{skill_id}/": None}

    def _walk(curr: Path, prefix: str) -> None:
        for child in sorted(curr.iterdir(), key=lambda p: p.name):
            if child.name == ".DS_Store":
                continue
            if child.is_dir():
                arc = f"{prefix}{child.name}/"
                expected[arc] = None
                _walk(child, arc)
            else:
                expected[f"{prefix}{child.name}"] = child.read_bytes()

    _walk(skill_dir, f"{skill_id}/")
    return expected


@pytest.fixture(scope="module")
def _repo_j4_build(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[list[str], Path, Path, str, object]:
    """Build all real-repo standalone skills once (`jobs=4`) for read-only parity assertions."""
    standalone_ids = VALIDATOR.standalone_skills()
    assert standalone_ids and standalone_ids == PACKAGER.discover_standalone_skill_ids(SKILLS_DIR)

    base_dir = tmp_path_factory.mktemp("repo_j4_build")
    skills_file = base_dir / "standalone-skills.txt"
    skills_file.write_text("\n".join(standalone_ids) + "\n", encoding="utf-8")

    out_dir = base_dir / "dist"
    menu_out = out_dir / "skill-menu.json"
    version = "0.4.0"

    prev_sde = os.environ.pop("SOURCE_DATE_EPOCH", None)
    try:
        result = PACKAGER.package_skills(
            skills_dir=SKILLS_DIR,
            skills_file=skills_file,
            out_dir=out_dir,
            menu_out=menu_out,
            version=version,
            jobs=4,
        )
    finally:
        if prev_sde is not None:
            os.environ["SOURCE_DATE_EPOCH"] = prev_sde

    return standalone_ids, out_dir, menu_out, version, result


def test_real_repo_28_skills_archive_parity_unzip_and_menu_parity(
    _repo_j4_build: tuple[list[str], Path, Path, str, object],
) -> None:
    standalone_ids, out_dir, menu_out, version, result = _repo_j4_build
    expected_standalone = VALIDATOR.standalone_skills()
    assert standalone_ids == expected_standalone
    assert result.skill_ids == tuple(standalone_ids)
    assert len(result.zip_paths) == len(standalone_ids)
    assert result.menu_path == menu_out

    # Zero temporary staging files left behind.
    all_out_names = sorted(p.name for p in out_dir.iterdir())
    expected_out_names = sorted([*(f"{sid}.zip" for sid in standalone_ids), "skill-menu.json"])
    assert all_out_names == expected_out_names

    unzip_bin = shutil.which("unzip")
    zip_bin = shutil.which("zip")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        assert unzip_bin is not None, "Info-ZIP 'unzip' must be present in GitHub Actions CI"
        assert zip_bin is not None, "Info-ZIP 'zip' must be present in GitHub Actions CI"
    if unzip_bin:
        proc = subprocess.run(
            [unzip_bin, "-tq", "*.zip"],
            cwd=str(out_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc.returncode == 0, f"unzip -tq failed: {proc.stderr}\n{proc.stdout}"
        assert (
            f"{len(standalone_ids)} archives were successfully processed"
            in proc.stdout
        ), proc.stdout

    ref_zip_zf: zipfile.ZipFile | None = None
    ref_names_by_skill: dict[str, set[str]] = {sid: set() for sid in standalone_ids}
    if zip_bin:
        zip_proc = subprocess.run(
            [zip_bin, "-0", "-qr", "-", *(f"{sid}/" for sid in standalone_ids)],
            cwd=str(SKILLS_DIR),
            capture_output=True,
            check=True,
            timeout=30,
        )
        ref_zip_zf = zipfile.ZipFile(io.BytesIO(zip_proc.stdout), "r")
        for name in ref_zip_zf.namelist():
            if name.endswith("/.DS_Store"):
                continue
            top_sid = name.split("/", 1)[0]
            if top_sid in ref_names_by_skill:
                ref_names_by_skill[top_sid].add(name)

    try:
        for sid in standalone_ids:
            zpath = out_dir / f"{sid}.zip"
            assert zpath.is_file()

            expected_tree = _collect_expected_skill_tree(SKILLS_DIR / sid, sid)
            with zipfile.ZipFile(zpath, "r") as zf:
                assert zf.testzip() is None
                infos = zf.infolist()
                assert [zi.filename for zi in infos] == list(expected_tree.keys())
                for zi in infos:
                    assert zi.date_time == PACKAGER.DEFAULT_ZIP_DATETIME
                    assert zi.create_system == 3
                    expected_payload = expected_tree[zi.filename]
                    if expected_payload is None:
                        assert zi.filename.endswith("/")
                        assert (zi.external_attr >> 16) == 0o40755
                        assert zf.read(zi.filename) == b""
                    else:
                        src_mode = os.stat(SKILLS_DIR / zi.filename).st_mode
                        expected_mode = 0o100755 if (src_mode & 0o111) else 0o100644
                        assert (zi.external_attr >> 16) == expected_mode
                        assert zi.compress_type == zipfile.ZIP_DEFLATED
                        assert zf.read(zi.filename) == expected_payload

                if ref_zip_zf is not None:
                    ref_names = ref_names_by_skill[sid]
                    assert set(zf.namelist()) == ref_names
                    for member in sorted(ref_names):
                        assert zf.read(member) == ref_zip_zf.read(member)
    finally:
        if ref_zip_zf is not None:
            ref_zip_zf.close()

    # Byte-for-byte skill-menu.json parity against the reference publish-skills contract.
    expected_entries = []
    for sid in standalone_ids:
        raw_md = (SKILLS_DIR / sid / "SKILL.md").read_text(encoding="utf-8")
        desc = ""
        for line in raw_md.splitlines():
            if line.startswith("description:"):
                desc = line[len("description:") :].strip().replace('"', "").strip()[:80]
                break
        expected_entries.append(
            {
                "id": sid,
                "name": desc or sid,
                "downloadUrl": f"{PACKAGER.DEFAULT_BASE_URL}/{sid}.zip",
            }
        )
    expected_menu_bytes = json.dumps(
        {"version": version, "categories": {"setup": expected_entries}},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    actual_menu_bytes = menu_out.read_bytes()
    assert actual_menu_bytes == expected_menu_bytes
    assert json.loads(actual_menu_bytes.decode("utf-8"))["version"] == version


def test_deterministic_sha256_equality_between_jobs_1_and_jobs_4_and_source_date_epoch(
    _repo_j4_build: tuple[list[str], Path, Path, str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    standalone_ids, out_j4, _, version, _ = _repo_j4_build
    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    out_j1 = tmp_path / "j1"

    PACKAGER.package_skills(
        skills_dir=SKILLS_DIR,
        out_dir=out_j1,
        menu_out=out_j1 / "skill-menu.json",
        version=version,
        jobs=1,
    )

    files_j1 = sorted(p.name for p in out_j1.iterdir())
    files_j4 = sorted(p.name for p in out_j4.iterdir())
    assert files_j1 == files_j4
    assert len(files_j1) == len(standalone_ids) + 1  # standalone ZIPs + skill-menu.json

    for fname in files_j1:
        assert _sha256(out_j1 / fname) == _sha256(out_j4 / fname), fname

    # Verify SOURCE_DATE_EPOCH support & clamping.
    assert PACKAGER.resolve_zip_datetime("1700000000") == (2023, 11, 14, 22, 13, 20)
    assert PACKAGER.resolve_zip_datetime("0") == (1980, 1, 1, 0, 0, 0)
    with pytest.raises(PACKAGER.PackagingError):
        PACKAGER.resolve_zip_datetime("not-an-epoch")


def test_allowing_out_dir_equal_to_skills_dir_for_publish_workflow_and_idempotent_rerun(
    tmp_path: Path,
) -> None:
    skills_copy = tmp_path / "skills"
    s1 = _write_skill(skills_copy, "alpha-skill", "Alpha description.")
    exec_script = s1 / "scripts" / "run.sh"
    exec_script.parent.mkdir()
    exec_script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    os.chmod(exec_script, 0o755)
    _write_skill(skills_copy, "beta-skill", "Beta description.")

    skills_file = tmp_path / "standalone.txt"
    skills_file.write_text("alpha-skill\nbeta-skill\n", encoding="utf-8")

    # Run 1: --out-dir skills --menu-out skills/skill-menu.json (exact publish-skills.yml layout).
    res1 = PACKAGER.package_skills(
        skills_dir=skills_copy,
        skills_file=skills_file,
        out_dir=skills_copy,
        menu_out=skills_copy / "skill-menu.json",
        version="0.5.0",
        jobs=2,
    )
    assert len(res1.zip_paths) == 2
    alpha_sha = _sha256(skills_copy / "alpha-skill.zip")
    beta_sha = _sha256(skills_copy / "beta-skill.zip")

    with zipfile.ZipFile(skills_copy / "alpha-skill.zip") as zf:
        exec_info = zf.getinfo("alpha-skill/scripts/run.sh")
        assert (exec_info.external_attr >> 16) == 0o100755
        md_info = zf.getinfo("alpha-skill/SKILL.md")
        assert (md_info.external_attr >> 16) == 0o100644

    # Run 2: discovery mode (no --skills-file) when *.zip and skill-menu.json already sit in skills/.
    res2 = PACKAGER.package_skills(
        skills_dir=skills_copy,
        out_dir=skills_copy,
        menu_out=skills_copy / "skill-menu.json",
        version="0.5.0",
        jobs=2,
    )
    assert res2.skill_ids == ("alpha-skill", "beta-skill")
    assert _sha256(skills_copy / "alpha-skill.zip") == alpha_sha
    assert _sha256(skills_copy / "beta-skill.zip") == beta_sha


def test_utf8_em_dash_straddling_byte_80_under_strict_c_locale(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    # Case A: 78 ASCII chars (bytes 0..77) + '—' (bytes 78, 79, 80 -> byte 80 splits inside 3-byte sequence) + " tail"
    prefix_78 = "A" * 78
    desc_a = f"{prefix_78}\u2014X trailing words"
    assert len(desc_a[:80]) == 80
    assert desc_a[:80].endswith("\u2014X")
    assert len(desc_a[:80].encode("utf-8")) == 82

    # Case B: 79 ASCII chars (bytes 0..78) + '—' (bytes 79, 80, 81 -> byte 80 splits right after lead byte 0xE2) + " tail"
    prefix_79 = "B" * 79
    desc_b = f'"{prefix_79}\u2014 trailing words"'
    expected_b = f"{prefix_79}\u2014"
    assert len(expected_b) == 80
    assert len(expected_b.encode("utf-8")) == 82

    # Case C: empty description falls back to skill_id; Case D: single-quoted YAML description
    _write_skill(skills_dir, "straddle-78", desc_a)
    _write_skill(skills_dir, "straddle-79", desc_b)
    _write_skill(skills_dir, "empty-desc", '""')
    _write_skill(skills_dir, "no-desc", None)
    _write_skill(skills_dir, "single-quoted", "'Single quoted — value'")

    out_dir = tmp_path / "out"
    menu_out = out_dir / "skill-menu.json"

    env = dict(os.environ)
    env.update(
        {
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONUTF8": "0",
        }
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(PACKAGER_PATH),
            "--skills-dir",
            str(skills_dir),
            "--out-dir",
            str(out_dir),
            "--menu-out",
            str(menu_out),
            "--version",
            "2.1.0",
            "--jobs",
            "2",
        ],
        env=env,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")

    raw_menu = menu_out.read_bytes()
    decoded = raw_menu.decode("utf-8")
    assert "\ufffd" not in decoded
    parsed = json.loads(decoded)
    by_id = {item["id"]: item["name"] for item in parsed["categories"]["setup"]}
    assert by_id["straddle-78"] == f"{prefix_78}\u2014X"
    assert len(by_id["straddle-78"]) == 80
    assert by_id["straddle-79"] == expected_b
    assert len(by_id["straddle-79"]) == 80
    assert by_id["empty-desc"] == "empty-desc"
    assert by_id["no-desc"] == "no-desc"
    assert by_id["single-quoted"] == "Single quoted \u2014 value"


def test_ds_store_regular_file_excluded_but_ds_store_symlink_and_dir_fail_closed(
    tmp_path: Path,
) -> None:
    # 1. Regular .DS_Store files at root and nested dirs are excluded cleanly.
    clean_skills = tmp_path / "clean_skills"
    sdir = _write_skill(
        clean_skills,
        "clean-skill",
        "Clean skill.",
        extra_files={
            ".DS_Store": b"\x00\x00\x00\x01Bud1",
            "references/.DS_Store": b"\x00\x00\x00\x01Bud1",
            "references/guide.md": b"# Guide\n",
        },
    )
    out_clean = tmp_path / "out_clean"
    PACKAGER.package_skills(skills_dir=clean_skills, out_dir=out_clean, jobs=1)
    with zipfile.ZipFile(out_clean / "clean-skill.zip") as zf:
        assert zf.namelist() == [
            "clean-skill/",
            "clean-skill/SKILL.md",
            "clean-skill/references/",
            "clean-skill/references/guide.md",
        ]

    # 2. A symlink named .DS_Store MUST fail closed (checked BEFORE skipping .DS_Store!).
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    (sdir / ".DS_Store").unlink()
    os.symlink(secret, sdir / ".DS_Store")

    out_sym = tmp_path / "out_sym"
    with pytest.raises(PACKAGER.PackagingError, match="symlink rejected"):
        PACKAGER.package_skills(skills_dir=clean_skills, out_dir=out_sym, jobs=1)
    assert not list(out_sym.glob("*"))

    # 3. A self-looping .DS_Store -> .DS_Store symlink also fails closed with PackagingError.
    (sdir / ".DS_Store").unlink()
    os.symlink(sdir / ".DS_Store", sdir / ".DS_Store")
    with pytest.raises(PACKAGER.PackagingError, match="symlink rejected"):
        PACKAGER.package_skills(skills_dir=clean_skills, out_dir=out_sym, jobs=1)

    # 4. A directory named .DS_Store also fails closed.
    (sdir / ".DS_Store").unlink()
    (sdir / ".DS_Store").mkdir()
    with pytest.raises(PACKAGER.PackagingError, match="non-regular .DS_Store"):
        PACKAGER.package_skills(skills_dir=clean_skills, out_dir=out_sym, jobs=1)


def test_symlinks_eloop_special_files_and_path_traversal_fail_closed(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    _write_skill(outside, "escaped-skill", "Outside.")
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("secret", encoding="utf-8")

    # 1. Root skill directory symlink (discovery mode and --skills-file mode).
    s_root_sym = tmp_path / "s_root_sym"
    _write_skill(s_root_sym, "good-skill")
    os.symlink(outside / "escaped-skill", s_root_sym / "linked-skill")
    with pytest.raises(PACKAGER.PackagingError, match="symlink"):
        PACKAGER.package_skills(skills_dir=s_root_sym, out_dir=tmp_path / "o1")
    sf_linked = tmp_path / "sf_linked.txt"
    sf_linked.write_text("linked-skill\n", encoding="utf-8")
    with pytest.raises(PACKAGER.PackagingError, match="symlink"):
        PACKAGER.package_skills(
            skills_dir=s_root_sym, skills_file=sf_linked, out_dir=tmp_path / "o1b"
        )

    # 2. Internal file symlink.
    s_file_sym = tmp_path / "s_file_sym"
    fdir = _write_skill(s_file_sym, "file-sym-skill")
    os.symlink(outside_file, fdir / "leak.md")
    with pytest.raises(PACKAGER.PackagingError, match="symlink rejected"):
        PACKAGER.package_skills(skills_dir=s_file_sym, out_dir=tmp_path / "o2")

    # 3. Internal directory symlink.
    s_dir_sym = tmp_path / "s_dir_sym"
    ddir = _write_skill(s_dir_sym, "dir-sym-skill")
    os.symlink(outside, ddir / "references")
    with pytest.raises(PACKAGER.PackagingError, match="symlink rejected"):
        PACKAGER.package_skills(skills_dir=s_dir_sym, out_dir=tmp_path / "o3")

    # 4. Self-referential and mutual ELOOP symlink cycles (Python 3.12 RuntimeError guard).
    s_eloop = tmp_path / "s_eloop"
    ldir = _write_skill(s_eloop, "eloop-skill")
    loop_a = ldir / "loop-a"
    loop_b = ldir / "loop-b"
    os.symlink(loop_b, loop_a)
    os.symlink(loop_a, loop_b)
    with pytest.raises(PACKAGER.PackagingError):
        PACKAGER.package_skills(skills_dir=s_eloop, out_dir=tmp_path / "o4")

    top_loop = tmp_path / "top_loop"
    os.symlink(top_loop, top_loop)
    valid_skills = tmp_path / "valid_skills"
    vdir = _write_skill(valid_skills, "valid-skill")
    with pytest.raises(PACKAGER.PackagingError):
        PACKAGER.package_skills(skills_dir=top_loop, out_dir=tmp_path / "o4b")
    with pytest.raises(PACKAGER.PackagingError):
        PACKAGER.package_skills(skills_dir=valid_skills, out_dir=top_loop / "nested")

    # 5. --skills-file traversal & invalid IDs.
    for bad_content in (
        "../escaped-skill\n",
        "valid-skill/../../outside\n",
        "..\n",
        ".hidden\n",
        "Upper-Case\n",
        "valid-skill\nvalid-skill\n",
        "\n",
    ):
        bad_sf = tmp_path / "bad_sf.txt"
        bad_sf.write_text(bad_content, encoding="utf-8")
        with pytest.raises(PACKAGER.PackagingError):
            PACKAGER.package_skills(
                skills_dir=valid_skills,
                skills_file=bad_sf,
                out_dir=tmp_path / "o5",
            )

    # 6. --out-dir and --menu-out inside a skill subtree must fail closed BEFORE mkdir.
    nested_inside_skill = vdir / "nested-dist"
    with pytest.raises(PACKAGER.PackagingError, match="resolves inside skill subtree"):
        PACKAGER.package_skills(skills_dir=valid_skills, out_dir=nested_inside_skill)
    assert not nested_inside_skill.exists()

    with pytest.raises(PACKAGER.PackagingError, match="resolves inside skill subtree"):
        PACKAGER.package_skills(
            skills_dir=valid_skills,
            out_dir=tmp_path / "o6",
            menu_out=vdir / "skill-menu.json",
            version="1.0.0",
        )

    # 7. Special FIFO node inside skill directory fails closed without blocking.
    if hasattr(os, "mkfifo"):
        s_fifo = tmp_path / "s_fifo"
        fifodir = _write_skill(s_fifo, "fifo-skill")
        os.mkfifo(fifodir / "pipe.fifo")
        with pytest.raises(PACKAGER.PackagingError, match="non-regular"):
            PACKAGER.package_skills(skills_dir=s_fifo, out_dir=tmp_path / "o7")


def test_two_phase_atomic_enospc_and_crc_rollback_preserves_existing_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skills_dir = tmp_path / "skills"
    for idx in range(6):
        _write_skill(
            skills_dir,
            f"skill-{idx}",
            f"Skill {idx} initial description.",
            extra_files={"references/doc.md": f"Payload {idx}\n".encode("utf-8") * 50},
        )

    out_dir = tmp_path / "out"
    menu_out = out_dir / "skill-menu.json"

    # Baseline v1.0.0 build that must remain 100% intact across rollbacks.
    PACKAGER.package_skills(
        skills_dir=skills_dir,
        out_dir=out_dir,
        menu_out=menu_out,
        version="1.0.0",
        jobs=4,
    )
    baseline_digests = {p.name: _sha256(p) for p in sorted(out_dir.iterdir())}
    assert len(baseline_digests) == 7

    # Modify source skills for v2.0.0 so a partial overwrite would change digests.
    for idx in range(6):
        (skills_dir / f"skill-{idx}" / "references" / "doc.md").write_text(
            f"Updated v2 payload {idx}\n" * 80, encoding="utf-8"
        )

    # Verify staged temp names NEVER match *.zip globs, and inject ENOSPC on the 4th write.
    real_os_open = os.open
    real_os_write = os.write
    observed_staged_names: list[str] = []
    write_calls = 0
    lock = threading.Lock()

    def tracking_open(path, flags, mode=0o777):
        name = os.path.basename(os.fspath(path))
        if flags & os.O_CREAT:
            with lock:
                observed_staged_names.append(name)
        return real_os_open(path, flags, mode)

    def failing_write(fd: int, data: bytes | memoryview) -> int:
        nonlocal write_calls
        with lock:
            write_calls += 1
            current = write_calls
        if current == 4:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_os_write(fd, data)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "write", failing_write)

    with pytest.raises(PACKAGER.PackagingError, match="No space left on device"):
        PACKAGER.package_skills(
            skills_dir=skills_dir,
            out_dir=out_dir,
            menu_out=menu_out,
            version="2.0.0",
            jobs=4,
        )

    monkeypatch.undo()

    assert observed_staged_names
    for staged_name in observed_staged_names:
        assert staged_name.startswith(".")
        assert staged_name.endswith(".tmp")
        assert not fnmatch.fnmatch(staged_name, "*.zip")

    # 0 .tmp orphans and 100% unchanged v1.0.0 .zip + skill-menu.json digests.
    after_enospc_digests = {p.name: _sha256(p) for p in sorted(out_dir.iterdir())}
    assert after_enospc_digests == baseline_digests
    assert not list(out_dir.glob("*.tmp"))
    assert not list(out_dir.glob(".*"))

    # Also test ENOSPC occurring specifically while staging skill-menu.json AFTER all ZIPs staged.
    write_calls_menu = 0
    total_skills = 6

    def fail_on_menu_write(fd: int, data: bytes | memoryview) -> int:
        nonlocal write_calls_menu
        with lock:
            write_calls_menu += 1
            current = write_calls_menu
        if current > total_skills:
            raise OSError(errno.ENOSPC, "No space left on device during menu write")
        return real_os_write(fd, data)

    monkeypatch.setattr(os, "write", fail_on_menu_write)
    with pytest.raises(PACKAGER.PackagingError, match="No space left on device"):
        PACKAGER.package_skills(
            skills_dir=skills_dir,
            out_dir=out_dir,
            menu_out=menu_out,
            version="2.0.0",
            jobs=2,
        )
    monkeypatch.undo()

    assert {p.name: _sha256(p) for p in sorted(out_dir.iterdir())} == baseline_digests
    assert not list(out_dir.glob(".*"))

    # Also test on-disk CRC-32 corruption detection rolling back cleanly.
    def corrupting_write(fd: int, data: bytes | memoryview) -> int:
        raw = bytes(data)
        if len(raw) > 32 and raw[:2] == b"PK":
            # Flip payload bits inside compressed stream while leaving headers parseable.
            mutated = bytearray(raw)
            mutated[len(mutated) // 2] ^= 0xFF
            return real_os_write(fd, bytes(mutated))
        return real_os_write(fd, raw)

    monkeypatch.setattr(os, "write", corrupting_write)
    with pytest.raises(PACKAGER.PackagingError):
        PACKAGER.package_skills(
            skills_dir=skills_dir,
            out_dir=out_dir,
            menu_out=menu_out,
            version="2.0.0",
            jobs=1,
        )
    monkeypatch.undo()

    assert {p.name: _sha256(p) for p in sorted(out_dir.iterdir())} == baseline_digests
    assert not list(out_dir.glob(".*"))


def test_offline_zero_socket_calls_and_cli_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbidden_network(*args, **kwargs):
        raise AssertionError("network/socket call attempted during offline packaging")

    monkeypatch.setattr(socket, "socket", _forbidden_network)
    monkeypatch.setattr(socket, "create_connection", _forbidden_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbidden_network)

    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "offline-skill", "100% offline skill.")
    out_dir = tmp_path / "out"

    rc = PACKAGER.main(
        [
            "--skills-dir",
            str(skills_dir),
            "--out-dir",
            str(out_dir),
            "--menu-out",
            str(out_dir / "skill-menu.json"),
            "--version",
            "0.4.0",
            "--jobs",
            "2",
        ]
    )
    assert rc == 0
    assert (out_dir / "offline-skill.zip").is_file()
    assert (out_dir / "skill-menu.json").is_file()

    # Missing --version when --menu-out is set must return exit code 1.
    rc_missing_ver = PACKAGER.main(
        [
            "--skills-dir",
            str(skills_dir),
            "--out-dir",
            str(out_dir),
            "--menu-out",
            str(out_dir / "skill-menu.json"),
        ]
    )
    assert rc_missing_ver == 1

    # Invalid --jobs <= 0 must return exit code 1.
    rc_bad_jobs = PACKAGER.main(
        [
            "--skills-dir",
            str(skills_dir),
            "--out-dir",
            str(out_dir),
            "--jobs",
            "0",
        ]
    )
    assert rc_bad_jobs == 1


def test_workflows_and_publishing_validator_contract() -> None:
    errors: list[str] = []
    VALIDATOR.validate_publishing_workflow(errors)
    assert errors == []

    validate_wf = (ROOT / ".github" / "workflows" / "validate-skills.yml").read_text(
        encoding="utf-8"
    )
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in validate_wf
    assert 'cache: "pip"' in validate_wf
    assert "cache-dependency-path: requirements-ci.txt" in validate_wf
    assert (
        'python scripts/validate-skills.py --list-standalone > "$RUNNER_TEMP/standalone-skills.txt"'
        in validate_wf
    )
    assert (
        'python scripts/package-skills.py --skills-dir skills --skills-file "$RUNNER_TEMP/standalone-skills.txt" --out-dir "$RUNNER_TEMP/neatlogs-skills" --menu-out "$RUNNER_TEMP/neatlogs-skills/skill-menu.json" --version 0.0.0 --jobs 4'
        in validate_wf
    )
    assert (
        'jq -e --argjson expected "$expected_count" \'.version == "0.0.0" and (.categories.setup | type == "array" and length == $expected)\' "$RUNNER_TEMP/neatlogs-skills/skill-menu.json" >/dev/null'
        in validate_wf
    )
    assert 'test "$zip_count" -eq "$expected_count"' in validate_wf
    assert "zip -qr" not in validate_wf
    assert "unzip -tq" in validate_wf

    publish_wf = (ROOT / ".github" / "workflows" / "publish-skills.yml").read_text(
        encoding="utf-8"
    )
    assert "cache:" not in publish_wf
    assert "release not found|HTTP 404|\\(404\\)" in publish_wf
    assert "|not found" not in publish_wf
    assert "RELEASE_RETRY: ${{ steps.plan.outputs.retry }}" in publish_wf
    assert 'if [[ "$RELEASE_RETRY" != true && -f scripts/package-skills.py ]]; then' in publish_wf
    assert (
        'python "$RUNNER_TEMP/package-skills.py" --skills-dir skills --skills-file "$RUNNER_TEMP/standalone-skills.txt" --out-dir skills --menu-out skills/skill-menu.json --version "$SKILLS_VERSION" --jobs 4'
        in publish_wf
    )
    assert 'trap \'git remote set-url origin "$clean_origin"\' EXIT' in publish_wf
    assert 'git remote set-url origin "$clean_origin"' in publish_wf
    assert (
        "expected_all_names=$(jq -c '[(.categories.setup[].id + \".zip\"), \"skill-menu.json\"] | sort' skills/skill-menu.json)"
        in publish_wf
    )
    assert (
        "([.assets[] | select(asset_ok) | .name] | sort) == $expected_all_names"
        in publish_wf
    )
    assert "([.assets[].name] | sort) == $expected_all_names" in publish_wf
    assert ".state // \"uploaded\"" not in publish_wf
    assert "< <(" not in publish_wf
    assert 'gh release view --json assets -- "$tag"' in publish_wf
    assert (
        'gh release view --json url,tagName,isDraft,isPrerelease,assets -- "$tag"'
        in publish_wf
    )
    assert 'gh release delete-asset --yes -- "$tag" "$stale_name"' in publish_wf
    assert (
        'cp scripts/package-skills.py "$RUNNER_TEMP/package-skills.py"'
        in publish_wf
    )
    assert (
        'cp requirements-ci.txt "$RUNNER_TEMP/requirements-ci.txt"'
        in publish_wf
    )
    assert (
        'python -m pip install -r "$RUNNER_TEMP/requirements-ci.txt"'
        in publish_wf
    )
    assert (
        'python scripts/validate-skills.py --list-standalone > "$RUNNER_TEMP/standalone-skills.txt"'
        in publish_wf
    )
    assert 'test -s "$RUNNER_TEMP/standalone-skills.txt"' in publish_wf
    assert (
        'python scripts/package-skills.py --skills-dir skills --skills-file "$RUNNER_TEMP/standalone-skills.txt" --out-dir skills --menu-out skills/skill-menu.json --version "$SKILLS_VERSION" --jobs 4'
        in publish_wf
    )
    assert (
        'python "$RUNNER_TEMP/package-skills.py" --skills-dir skills --out-dir skills --menu-out skills/skill-menu.json --version "$SKILLS_VERSION" --jobs 4'
        in publish_wf
    )
    assert (
        "jq -e '.version == env.SKILLS_VERSION and (.categories.setup | type == \"array\" and length > 0)' skills/skill-menu.json >/dev/null"
        in publish_wf
    )
    assert (
        "menu_count=$(jq '.categories.setup | length' skills/skill-menu.json)"
        in publish_wf
    )
    assert 'test "$zip_count" -eq "$menu_count"' in publish_wf
    assert "unzip -tq" in publish_wf
    assert "zip -qr" not in publish_wf
    assert "cut -c1-80" not in publish_wf


def test_extract_skill_description_yaml_single_quote_unquoting() -> None:
    # Single-quoted YAML scalar unquotes outer quotes and unescapes doubled '' -> '.
    scalar_md = b"---\nname: s\ndescription: 'it''s fast'\n---\n"
    assert PACKAGER.extract_skill_description(scalar_md, "s") == "it's fast"

    # Unquoted scalar beginning and ending with separate single-quoted words keeps both quotes.
    multi_word_md = b"---\nname: s\ndescription: 'foo' and 'bar'\n---\n"
    assert PACKAGER.extract_skill_description(multi_word_md, "s") == "'foo' and 'bar'"

    # Body `description:` lines outside opening YAML frontmatter must never be read.
    body_only_md = (
        b"---\nname: s\n---\n\n# Body\n\ndescription: leaked from body prose\n"
    )
    assert PACKAGER.extract_skill_description(body_only_md, "s") == "s"

    no_frontmatter_md = b"# No frontmatter\n\ndescription: leaked from body\n"
    assert PACKAGER.extract_skill_description(no_frontmatter_md, "s") == "s"

    unclosed_frontmatter_md = b"---\nname: s\ndescription: unclosed frontmatter\n"
    assert PACKAGER.extract_skill_description(unclosed_frontmatter_md, "s") == "s"


def test_native_pkzip_encoder_bit_identical_to_stdlib_zipfile_on_real_and_utf8_trees(
    _repo_j4_build: tuple[list[str], Path, Path, str, object],
    tmp_path: Path,
) -> None:
    # 1. Synthetic archive with directories, ASCII, empty file, executable 0o755, and UTF-8 non-ASCII filenames.
    skills_root = tmp_path / "skills"
    sdir = _write_skill(
        skills_root,
        "pkzip-parity",
        "Native PKZIP parity check.",
        extra_files={
            "references/empty.md": b"",
            "references/ascii-guide.md": b"# ASCII Guide\n" + (b"line\n" * 300),
            "references/caf\u00e9-\u00fcber-\u65e5\u672c\u8a9e.md": "UTF-8 body \u2014 ok\n".encode(
                "utf-8"
            ),
            "scripts/tool.sh": b"#!/bin/sh\necho parity\n",
        },
    )
    os.chmod(sdir / "scripts" / "tool.sh", 0o755)
    os.chmod(sdir / "references" / "ascii-guide.md", 0o644)

    custom_dt = (2023, 11, 14, 22, 13, 20)
    native_bytes, entries, _ = PACKAGER._build_skill_zip_bytes(
        str(sdir), "pkzip-parity", custom_dt
    )
    # Build exact reference bytes via stdlib zipfile.ZipFile
    raw_entries: list[tuple[str, bytes | None, int]] = []
    with zipfile.ZipFile(io.BytesIO(native_bytes), "r") as zf:
        utf8_info = zf.getinfo(
            "pkzip-parity/references/caf\u00e9-\u00fcber-\u65e5\u672c\u8a9e.md"
        )
        assert utf8_info.flag_bits & 0x800
        ascii_info = zf.getinfo("pkzip-parity/SKILL.md")
        assert (ascii_info.flag_bits & 0x800) == 0
        exec_info = zf.getinfo("pkzip-parity/scripts/tool.sh")
        assert (exec_info.external_attr >> 16) == 0o100755
        for zi in zf.infolist():
            payload = None if zi.filename.endswith("/") else zf.read(zi.filename)
            raw_entries.append((zi.filename, payload, zi.external_attr))

    stdlib_bytes = PACKAGER._encode_pkzip_zip64_fallback(raw_entries, custom_dt)
    assert hashlib.sha256(native_bytes).hexdigest() == hashlib.sha256(stdlib_bytes).hexdigest()
    assert native_bytes == stdlib_bytes
    assert [r[0] for r in raw_entries] == entries

    # 2. Verify all 28 real repo skills produce 100% identical SHA-256 bytes to stdlib zipfile.ZipFile.
    standalone_ids, out_j4, _, _, _ = _repo_j4_build
    for sid in standalone_ids:
        real_native = (out_j4 / f"{sid}.zip").read_bytes()
        real_raw: list[tuple[str, bytes | None, int]] = []
        with zipfile.ZipFile(io.BytesIO(real_native), "r") as zf:
            for zi in zf.infolist():
                payload = None if zi.filename.endswith("/") else zf.read(zi.filename)
                real_raw.append((zi.filename, payload, zi.external_attr))
        real_stdlib = PACKAGER._encode_pkzip_zip64_fallback(
            real_raw, PACKAGER.DEFAULT_ZIP_DATETIME
        )
        assert hashlib.sha256(real_native).hexdigest() == hashlib.sha256(real_stdlib).hexdigest(), sid
        assert real_native == real_stdlib, sid


def test_normal_path_testzip_catches_encoder_crc_or_header_corruption_when_disk_equals_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skills_root = tmp_path / "skills"
    _write_skill(skills_root, "corrupt-enc-skill", "Encoder self-test.")
    orig_encode = PACKAGER._encode_pkzip_archive

    # 1. Flip a CRC-32 byte inside _encode_pkzip_archive output (so disk_bytes == zip_bytes holds!).
    def crc_corrupting_encode(raw_entries, zip_dt):
        buf = bytearray(orig_encode(raw_entries, zip_dt))
        sig_idx = buf.rfind(b"PK\x03\x04")
        assert sig_idx != -1
        buf[sig_idx + 14] ^= 0xFF  # local header CRC-32 byte
        cd_idx = buf.rfind(b"PK\x01\x02")
        assert cd_idx != -1
        buf[cd_idx + 16] ^= 0xFF  # central directory CRC-32 byte
        return bytes(buf)

    monkeypatch.setattr(PACKAGER, "_encode_pkzip_archive", crc_corrupting_encode)
    out_crc = tmp_path / "out_crc"
    with pytest.raises(PACKAGER.PackagingError, match="CRC-32 verification failed"):
        PACKAGER.package_skills(skills_dir=skills_root, out_dir=out_crc, jobs=1)
    assert not out_crc.exists() or list(out_crc.iterdir()) == []

    # 2. Corrupt EOCD signature in _encode_pkzip_archive output (disk_bytes == zip_bytes).
    def header_corrupting_encode(raw_entries, zip_dt):
        buf = bytearray(orig_encode(raw_entries, zip_dt))
        buf[-22:-18] = b"BAD!"
        return bytes(buf)

    monkeypatch.setattr(PACKAGER, "_encode_pkzip_archive", header_corrupting_encode)
    out_hdr = tmp_path / "out_hdr"
    with pytest.raises(PACKAGER.PackagingError, match="archive verification failed"):
        PACKAGER.package_skills(skills_dir=skills_root, out_dir=out_hdr, jobs=1)
    assert not out_hdr.exists() or list(out_hdr.iterdir()) == []


def _craft_single_file_pkzip(
    arc_name: str,
    comp_data: bytes,
    *,
    crc: int,
    uncomp_size: int,
    method: int = 8,
    lh_time: int = 0,
    cd_time: int = 0,
    lh_name_override: bytes | None = None,
    leading_pad: bytes = b"",
    eocd_comment: bytes = b"",
) -> bytes:
    cd_name = arc_name.encode("utf-8")
    lh_name = cd_name if lh_name_override is None else lh_name_override
    flags = 0 if arc_name.isascii() else 0x800
    comp_size = len(comp_data)
    lh_offset = len(leading_pad)
    lh = struct.pack(
        "<4s5H3L2H",
        b"PK\x03\x04",
        20,
        flags,
        method,
        lh_time,
        0x5021,
        crc & 0xFFFFFFFF,
        comp_size,
        uncomp_size,
        len(lh_name),
        0,
    )
    cd_offset = lh_offset + len(lh) + len(lh_name) + comp_size
    cd = struct.pack(
        "<4s6H3L5H2L",
        b"PK\x01\x02",
        (3 << 8) | 20,
        20,
        flags,
        method,
        cd_time,
        0x5021,
        crc & 0xFFFFFFFF,
        comp_size,
        uncomp_size,
        len(cd_name),
        0,
        0,
        0,
        0,
        0o100644 << 16,
        lh_offset,
    )
    cd_bytes = cd + cd_name
    eocd = (
        struct.pack(
            "<4s4H2LH",
            b"PK\x05\x06",
            0,
            0,
            1,
            1,
            len(cd_bytes),
            cd_offset,
            len(eocd_comment),
        )
        + eocd_comment
    )
    return leading_pad + lh + lh_name + comp_data + cd_bytes + eocd


def test_independent_pkzip_verifier_rejects_trailing_garbage_lh_cd_mismatch_and_zip_bomb_cap() -> None:
    entry_name = "bomb-check/SKILL.md"
    payload = b"---\nname: bomb-check\n---\n# Valid body\n"
    valid_crc = zlib.crc32(payload) & 0xFFFFFFFF
    valid_deflate = zlib.compress(payload, 6, wbits=-15)

    # Baseline sanity: valid single-entry archive passes independent C-zlib verification.
    clean_zip = _craft_single_file_pkzip(
        entry_name, valid_deflate, crc=valid_crc, uncomp_size=len(payload)
    )
    PACKAGER._verify_persisted_zip_bytes(
        clean_zip, clean_zip, "clean.zip.tmp", [entry_name]
    )

    # 1. Trailing garbage bytes appended after Z_STREAM_END (dobj.unused_data != b"") must fail closed.
    trailing_garbage_zip = _craft_single_file_pkzip(
        entry_name,
        valid_deflate + b"\xde\xad\xbe\xef",
        crc=valid_crc,
        uncomp_size=len(payload),
    )
    with pytest.raises(PACKAGER.PackagingError, match="archive verification failed"):
        PACKAGER._verify_persisted_zip_bytes(
            trailing_garbage_zip,
            trailing_garbage_zip,
            "trailing.zip.tmp",
            [entry_name],
        )

    # 2a. LH-vs-CD metadata mismatch (local DOS time != central DOS time) must fail closed.
    lh_cd_meta_mismatch = _craft_single_file_pkzip(
        entry_name,
        valid_deflate,
        crc=valid_crc,
        uncomp_size=len(payload),
        lh_time=1,
        cd_time=2,
    )
    with pytest.raises(PACKAGER.PackagingError, match="archive verification failed"):
        PACKAGER._verify_persisted_zip_bytes(
            lh_cd_meta_mismatch,
            lh_cd_meta_mismatch,
            "lh_meta.zip.tmp",
            [entry_name],
        )

    # 2b. LH-vs-CD raw filename mismatch (same length, spoiled byte in LH) must fail closed.
    spoiled_lh_name = b"bomb-check/SPOIL.md"
    assert len(spoiled_lh_name) == len(entry_name)
    lh_cd_name_mismatch = _craft_single_file_pkzip(
        entry_name,
        valid_deflate,
        crc=valid_crc,
        uncomp_size=len(payload),
        lh_name_override=spoiled_lh_name,
    )
    with pytest.raises(PACKAGER.PackagingError, match="archive verification failed"):
        PACKAGER._verify_persisted_zip_bytes(
            lh_cd_name_mismatch,
            lh_cd_name_mismatch,
            "lh_name.zip.tmp",
            [entry_name],
        )

    # 2c. Non-contiguous local header offset (`c_local_offset != expected_local_offset`) must fail closed.
    non_contiguous_zip = _craft_single_file_pkzip(
        entry_name,
        valid_deflate,
        crc=valid_crc,
        uncomp_size=len(payload),
        leading_pad=b"\x00\x00\x00\x00",
    )
    with pytest.raises(PACKAGER.PackagingError, match="archive verification failed"):
        PACKAGER._verify_persisted_zip_bytes(
            non_contiguous_zip,
            non_contiguous_zip,
            "gap.zip.tmp",
            [entry_name],
        )

    # 3. Zip-bomb `uncomp_size` cap rejection: stream inflates to 65,536 bytes while headers claim 32 B.
    bomb_deflate = zlib.compress(b"\x00" * 65536, 9, wbits=-15)
    claimed_len = 32
    claimed_crc = zlib.crc32(b"\x00" * claimed_len) & 0xFFFFFFFF
    bomb_zip = _craft_single_file_pkzip(
        entry_name,
        bomb_deflate,
        crc=claimed_crc,
        uncomp_size=claimed_len,
    )
    with pytest.raises(PACKAGER.PackagingError, match="archive verification failed"):
        PACKAGER._verify_persisted_zip_bytes(
            bomb_zip, bomb_zip, "bomb.zip.tmp", [entry_name]
        )

    # 4. Commented EOCD automatically delegates to stdlib ZipFile fallback, passing valid archives
    # and still enforcing CRC-32 failure contract.
    commented_valid = _craft_single_file_pkzip(
        entry_name,
        valid_deflate,
        crc=valid_crc,
        uncomp_size=len(payload),
        eocd_comment=b"fallback-comment",
    )
    PACKAGER._verify_persisted_zip_bytes(
        commented_valid, commented_valid, "commented.zip.tmp", [entry_name]
    )
    commented_bad_crc = _craft_single_file_pkzip(
        entry_name,
        valid_deflate,
        crc=valid_crc ^ 0xFFFFFFFF,
        uncomp_size=len(payload),
        eocd_comment=b"fallback-comment",
    )
    with pytest.raises(PACKAGER.PackagingError, match="CRC-32 verification failed"):
        PACKAGER._verify_persisted_zip_bytes(
            commented_bad_crc,
            commented_bad_crc,
            "commented_bad.zip.tmp",
            [entry_name],
        )


def test_f2_workflow_info_zip_and_skill_menu_jq_verification_gates(
    _repo_j4_build: tuple[list[str], Path, Path, str, object],
    tmp_path: Path,
) -> None:
    jq_bin = shutil.which("jq")
    unzip_bin = shutil.which("unzip")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        assert jq_bin is not None and unzip_bin is not None
    if jq_bin is None or unzip_bin is None:
        pytest.skip("jq or unzip not installed locally")

    standalone_ids, out_dir, _, version, _ = _repo_j4_build
    work = tmp_path / "skills"
    shutil.copytree(out_dir, work)

    gate_script = """
set -euo pipefail
jq -e '.version == env.SKILLS_VERSION and (.categories.setup | type == "array" and length > 0)' skills/skill-menu.json >/dev/null
shopt -s nullglob
zips=(skills/*.zip)
shopt -u nullglob
zip_count=${#zips[@]}
test "$zip_count" -gt 0
menu_count=$(jq '.categories.setup | length' skills/skill-menu.json)
test "$zip_count" -eq "$menu_count"
test "$zip_count" -eq "$EXPECTED_COUNT"
for z in "${zips[@]}"; do
  unzip -tq "$z" >/dev/null
done
"""
    base_env = {
        **os.environ,
        "SKILLS_VERSION": version,
        "EXPECTED_COUNT": str(len(standalone_ids)),
    }
    ok = subprocess.run(
        ["bash", "-c", gate_script],
        cwd=str(tmp_path),
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr

    # Wrong version in env fails jq gate.
    bad_ver = subprocess.run(
        ["bash", "-c", gate_script],
        cwd=str(tmp_path),
        env={**base_env, "SKILLS_VERSION": "9.9.9"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_ver.returncode != 0

    # Corrupting a ZIP payload fails external Info-ZIP unzip -tq gate.
    first_zip = work / f"{standalone_ids[0]}.zip"
    orig_bytes = first_zip.read_bytes()
    mutated = bytearray(orig_bytes)
    mutated[len(mutated) // 2] ^= 0xFF
    first_zip.write_bytes(bytes(mutated))
    bad_crc = subprocess.run(
        ["bash", "-c", gate_script],
        cwd=str(tmp_path),
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_crc.returncode != 0

    # Missing a ZIP fails count gate.
    first_zip.unlink()
    bad_count = subprocess.run(
        ["bash", "-c", gate_script],
        cwd=str(tmp_path),
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_count.returncode != 0


def test_f6_non_utf8_surrogate_paths_raise_packaging_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dt = PACKAGER.DEFAULT_ZIP_DATETIME
    bad_arc = "bad-skill/references/surrogate-\udcff.md"
    raw_entries = [
        ("bad-skill/", None, PACKAGER._ZIP_DIR_EXTERNAL_ATTR),
        (bad_arc, b"body\n", PACKAGER._ZIP_FILE_EXTERNAL_ATTR),
    ]
    with pytest.raises(
        PACKAGER.PackagingError, match="non-UTF-8 path in skill 'bad-skill'"
    ):
        PACKAGER._encode_pkzip_archive(raw_entries, dt)

    with pytest.raises(
        PACKAGER.PackagingError, match="non-UTF-8 path in skill 'bad-skill'"
    ):
        PACKAGER._encode_pkzip_zip64_fallback(raw_entries, dt)

    skills_root = tmp_path / "skills"
    sdir = _write_skill(skills_root, "surrogate-skill", "Surrogate test.")
    with pytest.raises(
        PACKAGER.PackagingError, match="non-UTF-8 path in skill"
    ):
        PACKAGER._build_skill_zip_bytes(str(sdir), "bad-\udcff", dt)

    real_scandir = os.scandir

    class _FakeSurrogateEntry:
        name = "bad-\udcff.md"
        path = str(sdir / "SKILL.md")

        def is_symlink(self) -> bool:
            return False

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            return False

        def is_file(self, *, follow_symlinks: bool = True) -> bool:
            return True

    class _FakeScandirCtx:
        def __init__(self, entries):
            self._entries = entries

        def __enter__(self):
            return iter(self._entries)

        def __exit__(self, *exc):
            return False

    def fake_scandir(p):
        if os.fspath(p) == str(sdir):
            with real_scandir(p) as it:
                real_entries = list(it)
            return _FakeScandirCtx([*real_entries, _FakeSurrogateEntry()])
        return real_scandir(p)

    monkeypatch.setattr(os, "scandir", fake_scandir)
    with pytest.raises(
        PACKAGER.PackagingError,
        match="non-UTF-8 path in skill 'surrogate-skill'",
    ):
        PACKAGER._build_skill_zip_bytes(str(sdir), "surrogate-skill", dt)


def test_cross_platform_no_pread_fallback_and_lazy_stdlib_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skills_root = tmp_path / "skills"
    for idx in range(3):
        _write_skill(
            skills_root,
            f"win-skill-{idx}",
            f"Cross-platform skill {idx}.",
            extra_files={"references/guide.md": (f"Line {idx}\n" * 4000).encode("utf-8")},
        )

    out_ref = tmp_path / "out_ref"
    PACKAGER.package_skills(
        skills_dir=skills_root,
        out_dir=out_ref,
        menu_out=out_ref / "skill-menu.json",
        version="1.2.3",
        jobs=2,
    )

    monkeypatch.setattr(PACKAGER, "_HAS_PREAD", False)
    monkeypatch.delattr(os, "pread", raising=False)
    out_nopread = tmp_path / "out_nopread"
    PACKAGER.package_skills(
        skills_dir=skills_root,
        out_dir=out_nopread,
        menu_out=out_nopread / "skill-menu.json",
        version="1.2.3",
        jobs=2,
    )
    monkeypatch.undo()

    for fname in sorted(p.name for p in out_ref.iterdir()):
        assert _sha256(out_ref / fname) == _sha256(out_nopread / fname)

    # Subprocess import-hygiene check: packaging without --menu-out newly loads neither
    # zipfile, json, concurrent.futures, logging, nor argparse.
    out_lazy = tmp_path / "out_lazy"
    probe = subprocess.run(
        [
            sys.executable,
            "-BS",
            "-c",
            (
                "import importlib.util, sys; "
                "before = set(sys.modules); "
                f"sp = importlib.util.spec_from_file_location('pkg', {str(PACKAGER_PATH)!r}); "
                "m = importlib.util.module_from_spec(sp); sp.loader.exec_module(m); "
                f"assert m.main(['--skills-dir', {str(skills_root)!r}, '--out-dir', {str(out_lazy)!r}, '--jobs', '2']) == 0; "
                "added = set(sys.modules) - before; "
                "bad = [x for x in ('zipfile', 'json', 'concurrent.futures', 'logging', 'argparse') if x in added]; "
                "assert not bad, f'unexpectedly imported {bad} (added={sorted(added)})'"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.returncode == 0


def test_warm_idempotent_skip_rewrite_zero_tmp_churn_and_selective_update(
    tmp_path: Path,
) -> None:
    skills_root = tmp_path / "skills"
    for idx in range(3):
        _write_skill(
            skills_root,
            f"idem-skill-{idx}",
            f"Idempotent skill {idx}.",
            extra_files={"references/ref.md": f"Body {idx}\n".encode("utf-8")},
        )

    out_dir = tmp_path / "dist"
    menu_out = out_dir / "skill-menu.json"
    PACKAGER.package_skills(
        skills_dir=skills_root,
        out_dir=out_dir,
        menu_out=menu_out,
        version="0.4.0",
        jobs=2,
    )

    tracked = sorted(out_dir.iterdir())
    assert len(tracked) == 4
    before_meta = {
        p.name: (os.lstat(p).st_ino, os.lstat(p).st_mtime_ns, _sha256(p))
        for p in tracked
    }

    # Clean warm rerun: 0 .tmp files, 0 os.replace calls -> identical inodes & mtimes!
    PACKAGER.package_skills(
        skills_dir=skills_root,
        out_dir=out_dir,
        menu_out=menu_out,
        version="0.4.0",
        jobs=2,
    )
    after_warm_meta = {
        p.name: (os.lstat(p).st_ino, os.lstat(p).st_mtime_ns, _sha256(p))
        for p in sorted(out_dir.iterdir())
    }
    assert after_warm_meta == before_meta

    # Modify only idem-skill-1: untouched skills preserve original inodes, changed skill updates!
    (skills_root / "idem-skill-1" / "references" / "ref.md").write_text(
        "Updated body for skill 1\n", encoding="utf-8"
    )
    PACKAGER.package_skills(
        skills_dir=skills_root,
        out_dir=out_dir,
        menu_out=menu_out,
        version="0.4.0",
        jobs=2,
    )
    assert os.lstat(out_dir / "idem-skill-0.zip").st_ino == before_meta["idem-skill-0.zip"][0]
    assert os.lstat(out_dir / "idem-skill-2.zip").st_ino == before_meta["idem-skill-2.zip"][0]
    assert _sha256(out_dir / "idem-skill-1.zip") != before_meta["idem-skill-1.zip"][2]

    # Same-length corruption in an existing on-disk ZIP is detected and repaired atomically!
    z0 = out_dir / "idem-skill-0.zip"
    good_z0_sha = _sha256(z0)
    corrupted = bytearray(z0.read_bytes())
    corrupted[len(corrupted) // 2] ^= 0xFF
    z0.write_bytes(bytes(corrupted))
    assert _sha256(z0) != good_z0_sha

    PACKAGER.package_skills(
        skills_dir=skills_root,
        out_dir=out_dir,
        menu_out=menu_out,
        version="0.4.0",
        jobs=2,
    )
    assert _sha256(z0) == good_z0_sha


def _best_of_ms(fn, *, repeats: int = 3):
    import time

    best_ms = float("inf")
    last = None
    for _ in range(repeats):
        t0 = time.process_time()
        last = fn()
        elapsed_ms = (time.process_time() - t0) * 1000.0
        if elapsed_ms < best_ms:
            best_ms = elapsed_ms
    return last, best_ms


def test_targeted_skills_file_monorepo_zero_scandir_and_all_9_error_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mono_skills = tmp_path / "mono_skills"
    mono_skills.mkdir()
    for idx in range(600):
        _write_skill(
            mono_skills,
            f"skill-{idx:04d}",
            f"Monorepo skill {idx:04d} description.",
            extra_files={
                "references/guide.md": f"Guide payload {idx:04d}\n".encode("utf-8")
            },
        )

    requested = ["skill-0002", "skill-0250", "skill-0599"]
    skills_file = tmp_path / "requested.txt"
    skills_file.write_text("\n".join(requested) + "\n", encoding="utf-8")

    # Reference build via discovery on a small 3-skill copy for exact SHA-256 comparison.
    ref_skills = tmp_path / "ref_skills"
    for sid in requested:
        shutil.copytree(mono_skills / sid, ref_skills / sid)
    ref_out = tmp_path / "ref_out"
    PACKAGER.package_skills(
        skills_dir=ref_skills,
        out_dir=ref_out,
        menu_out=ref_out / "skill-menu.json",
        version="1.4.0",
        jobs=2,
    )

    real_scandir = os.scandir
    scanned_dirs: list[str] = []

    def tracking_scandir(path="."):
        scanned_dirs.append(os.path.abspath(os.fspath(path)))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", tracking_scandir)
    mono_abs = os.path.abspath(os.fspath(mono_skills))

    def _run_targeted():
        scanned_dirs.clear()
        return PACKAGER.package_skills(
            skills_dir=mono_skills,
            skills_file=skills_file,
            out_dir=mono_skills,
            menu_out=mono_skills / "skill-menu.json",
            version="1.4.0",
            jobs=2,
        )

    res, elapsed_ms = _best_of_ms(_run_targeted, repeats=3)
    monkeypatch.setattr(os, "scandir", real_scandir)

    assert elapsed_ms < 2500.0
    assert res.skill_ids == tuple(requested)
    assert mono_abs not in scanned_dirs
    for sid in requested:
        assert _sha256(mono_skills / f"{sid}.zip") == _sha256(ref_out / f"{sid}.zip")
    assert _sha256(mono_skills / "skill-menu.json") == _sha256(
        ref_out / "skill-menu.json"
    )

    # Refusing to overwrite symlink or directory target at out_dir/<sid>.zip in <=128 lstat probe mode.
    bad_out_sym = tmp_path / "bad_out_sym"
    bad_out_sym.mkdir()
    os.symlink(tmp_path / "nowhere", bad_out_sym / "skill-0002.zip")
    with pytest.raises(
        PACKAGER.PackagingError,
        match="refusing to overwrite symlink or directory target",
    ):
        PACKAGER.package_skills(
            skills_dir=mono_skills,
            skills_file=skills_file,
            out_dir=bad_out_sym,
            jobs=1,
        )

    bad_out_dir = tmp_path / "bad_out_dir"
    (bad_out_dir / "skill-0250.zip").mkdir(parents=True)
    with pytest.raises(
        PACKAGER.PackagingError,
        match="refusing to overwrite symlink or directory target",
    ):
        PACKAGER.package_skills(
            skills_dir=mono_skills,
            skills_file=skills_file,
            out_dir=bad_out_dir,
            jobs=1,
        )

    # Character-for-character PackagingError parity across all 9 error cases vs discovery / reference!
    def _assert_exact_error_parity(
        case_name: str,
        setup_fn,
        req_ids: list[str],
        *,
        custom_out_rel: str | None = None,
        custom_menu_rel: str | None = None,
    ) -> None:
        base = tmp_path / f"parity_{case_name}"
        s_disc = base / "skills_disc"
        s_targ = base / "skills_targ"
        for s_root in (s_disc, s_targ):
            _write_skill(s_root, "good-skill", "Good skill.")
            _write_skill(s_root, "sibling-skill", "Unrequested sibling skill.")
            setup_fn(s_root)

        sf_case = base / "sf.txt"
        sf_case.write_text("\n".join(req_ids) + "\n", encoding="utf-8")

        # Capture reference discovery-mode error (using identical skills_dir path via rename swap so
        # embedded path strings match character-for-character!).
        canon_skills = base / "skills"
        s_disc.rename(canon_skills)
        out_p = (
            canon_skills / custom_out_rel
            if custom_out_rel is not None
            else base / "out_disc"
        )
        menu_p = (
            canon_skills / custom_menu_rel
            if custom_menu_rel is not None
            else None
        )
        try:
            # In discovery mode, if the case tests a missing/plain-file requested ID, run the old
            # _inspect_skills_root + membership check directly on canon_skills.
            if case_name in ("missing_folder", "missing_skill_md", "plain_file_in_skills"):
                _, disc_ids, _ = PACKAGER._inspect_skills_root(canon_skills)
                disc_set = set(disc_ids)
                for rid in req_ids:
                    if rid not in disc_set:
                        raise PACKAGER.PackagingError(
                            f"missing standalone skill folder or regular SKILL.md for {rid!r} in {canon_skills}"
                        )
                raise AssertionError(f"expected reference error for {case_name}")
            else:
                PACKAGER.package_skills(
                    skills_dir=canon_skills,
                    out_dir=out_p,
                    menu_out=menu_p,
                    version="1.0.0" if menu_p is not None else None,
                    jobs=1,
                )
                raise AssertionError(f"expected discovery error for {case_name}")
        except PACKAGER.PackagingError as ref_exc:
            ref_msg = str(ref_exc)
        finally:
            canon_skills.rename(s_disc)

        s_targ.rename(canon_skills)
        out_p_targ = (
            canon_skills / custom_out_rel
            if custom_out_rel is not None
            else base / "out_targ"
        )
        menu_p_targ = (
            canon_skills / custom_menu_rel
            if custom_menu_rel is not None
            else None
        )
        try:
            with pytest.raises(PACKAGER.PackagingError) as targ_exc_info:
                PACKAGER.package_skills(
                    skills_dir=canon_skills,
                    skills_file=sf_case,
                    out_dir=out_p_targ,
                    menu_out=menu_p_targ,
                    version="1.0.0" if menu_p_targ is not None else None,
                    jobs=1,
                )
            assert str(targ_exc_info.value) == ref_msg, case_name
        finally:
            canon_skills.rename(s_targ)

    # 1. Missing requested folder
    _assert_exact_error_parity("missing_folder", lambda _s: None, ["absent-skill"])
    # 2. Missing SKILL.md
    _assert_exact_error_parity(
        "missing_skill_md",
        lambda s: (s / "no-manifest").mkdir(),
        ["no-manifest"],
    )
    # 3. Symlink SKILL.md
    ext_md = tmp_path / "ext_manifest.md"
    ext_md.write_text("---\nname: x\n---\n", encoding="utf-8")

    def _setup_sym_md(s: Path) -> None:
        (s / "sym-manifest").mkdir()
        os.symlink(ext_md, s / "sym-manifest" / "SKILL.md")

    _assert_exact_error_parity("symlink_skill_md", _setup_sym_md, ["sym-manifest"])
    # 4. Directory SKILL.md
    _assert_exact_error_parity(
        "dir_skill_md",
        lambda s: (s / "dir-manifest" / "SKILL.md").mkdir(parents=True),
        ["dir-manifest"],
    )
    # 5. Plain regular file in skills/
    _assert_exact_error_parity(
        "plain_file_in_skills",
        lambda s: (s / "plain-entry").write_text("not a dir\n", encoding="utf-8"),
        ["plain-entry"],
    )
    # 6. Symlink in skills/
    _assert_exact_error_parity(
        "symlink_in_skills",
        lambda s: os.symlink(s / "good-skill", s / "linked-entry"),
        ["linked-entry"],
    )
    # 7. FIFO in skills/
    if hasattr(os, "mkfifo"):
        _assert_exact_error_parity(
            "fifo_in_skills",
            lambda s: os.mkfifo(s / "fifo-entry"),
            ["fifo-entry"],
        )
    # 8. --out-dir / --menu-out inside requested skill subtree
    _assert_exact_error_parity(
        "out_inside_requested",
        lambda _s: None,
        ["good-skill"],
        custom_out_rel="good-skill/nested-out",
    )
    _assert_exact_error_parity(
        "menu_inside_requested",
        lambda _s: None,
        ["good-skill"],
        custom_menu_rel="good-skill/skill-menu.json",
    )
    # 9. --out-dir / --menu-out inside unrequested sibling skill subtree
    _assert_exact_error_parity(
        "out_inside_unrequested_sibling",
        lambda _s: None,
        ["good-skill"],
        custom_out_rel="sibling-skill/nested-out",
    )
    _assert_exact_error_parity(
        "menu_inside_unrequested_sibling",
        lambda _s: None,
        ["good-skill"],
        custom_menu_rel="sibling-skill/skill-menu.json",
    )


def test_two_hit_deflate_and_verify_memo_crc_collision_and_warm_cd_causality_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    PACKAGER._DEFLATE_SEEN_ONCE.clear()
    PACKAGER._DEFLATE_MEMO.clear()
    PACKAGER._DEFLATE_MEMO_BYTES[0] = 0
    PACKAGER._VERIFY_SEEN_ONCE.clear()
    PACKAGER._VERIFY_MEMO.clear()
    PACKAGER._VERIFY_MEMO_BYTES[0] = 0

    shared_a = b"# Shared Fragment A\n" + (b"Telemetry contract line A.\n" * 400)
    shared_b = b"# Shared Fragment B\n" + (b"Telemetry contract line B.\n" * 350)
    skills_dir = tmp_path / "memo_skills"
    for idx in range(12):
        _write_skill(
            skills_dir,
            f"memo-skill-{idx:02d}",
            f"Unique memo skill {idx:02d} description.",
            extra_files={
                "references/shared-a.md": shared_a,
                "references/shared-b.md": shared_b,
            },
        )

    # Inject a synthetic CRC-32 collision for shared_a into _DEFLATE_MEMO before packaging:
    # same (len, crc32) key, different raw bytes + bogus deflate stream -> C memcmp MUST reject it!
    key_a = (len(shared_a), zlib.crc32(shared_a) & 0xFFFFFFFF)
    fake_raw_a = b"X" * len(shared_a)
    assert fake_raw_a != shared_a
    PACKAGER._DEFLATE_MEMO[key_a] = (fake_raw_a, b"\x03\x00BOGUS_STREAM")

    out_dir = tmp_path / "memo_out"
    _, cold_ms = _best_of_ms(
        lambda: PACKAGER.package_skills(
            skills_dir=skills_dir,
            out_dir=out_dir,
            jobs=4,
        ),
        repeats=3,
    )
    assert cold_ms < 2500.0

    # Verify every produced ZIP is 100% SHA-256 bit-identical to stdlib zipfile.ZipFile!
    for idx in range(12):
        sid = f"memo-skill-{idx:02d}"
        zbytes = (out_dir / f"{sid}.zip").read_bytes()
        raw_entries: list[tuple[str, bytes | None, int]] = []
        with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
            assert zf.read(f"{sid}/references/shared-a.md") == shared_a
            for zi in zf.infolist():
                payload = None if zi.filename.endswith("/") else zf.read(zi.filename)
                raw_entries.append((zi.filename, payload, zi.external_attr))
        stdlib_ref = PACKAGER._encode_pkzip_zip64_fallback(
            raw_entries, PACKAGER.DEFAULT_ZIP_DATETIME
        )
        assert zbytes == stdlib_ref

    # Verify 2-hit admission: unique 1-hit SKILL.md files are NOT promoted into _DEFLATE_MEMO on 1 cold run.
    PACKAGER._DEFLATE_SEEN_ONCE.clear()
    PACKAGER._DEFLATE_MEMO.clear()
    PACKAGER._DEFLATE_MEMO_BYTES[0] = 0
    PACKAGER._VERIFY_SEEN_ONCE.clear()
    PACKAGER._VERIFY_MEMO.clear()
    PACKAGER._VERIFY_MEMO_BYTES[0] = 0

    out_dir_2 = tmp_path / "memo_out_2"
    PACKAGER.package_skills(skills_dir=skills_dir, out_dir=out_dir_2, jobs=2)
    unique_md_0 = (skills_dir / "memo-skill-00" / "SKILL.md").read_bytes()
    unique_key_0 = (len(unique_md_0), zlib.crc32(unique_md_0) & 0xFFFFFFFF)
    key_b = (len(shared_b), zlib.crc32(shared_b) & 0xFFFFFFFF)
    assert unique_key_0 in PACKAGER._DEFLATE_SEEN_ONCE
    assert unique_key_0 not in PACKAGER._DEFLATE_MEMO
    assert key_a in PACKAGER._DEFLATE_MEMO
    assert key_b in PACKAGER._DEFLATE_MEMO
    assert key_a in PACKAGER._VERIFY_MEMO
    assert key_b in PACKAGER._VERIFY_MEMO

    # Prepare warm CD + ctime/mtime causality state:
    # source files predating ZIPs, and ZIPs >= 1s old with non-zero sub-second ctime_ns.
    now_ns = time.time_ns()
    src_past_ns = now_ns - 30_000_000_000 + 111_222
    for dp, _dn, fn in os.walk(skills_dir):
        for fname in fn:
            os.utime(os.path.join(dp, fname), ns=(src_past_ns, src_past_ns))

    warm_out = tmp_path / "warm_cd_out"
    PACKAGER.package_skills(
        skills_dir=skills_dir,
        out_dir=warm_out,
        menu_out=warm_out / "skill-menu.json",
        version="2.0.0",
        jobs=4,
    )
    zip_past_ns = time.time_ns() - 5_000_000_000 + 333_444
    inodes_before: dict[str, int] = {}
    shas_before: dict[str, str] = {}
    for zp in sorted(warm_out.glob("*.zip")):
        os.utime(zp, ns=(zip_past_ns, zip_past_ns))
        zst = os.lstat(zp)
        inodes_before[zp.name] = zst.st_ino
        shas_before[zp.name] = _sha256(zp)

    # 1. Warm rerun without --menu-out: ZERO deflate/build calls and ZERO cold _read_regular_file_no_follow calls,
    # while fast C zlib.crc32 verifies every regular source file against Central Directory c_crc!
    read_paths: list[str] = []
    crc_paths: list[str] = []
    build_calls: list[str] = []
    real_read_reg = PACKAGER._read_regular_file_no_follow
    real_crc_reg = PACKAGER._crc32_regular_file_no_follow
    real_build = PACKAGER._build_skill_zip_bytes

    def tracking_read_reg(path: str):
        read_paths.append(path)
        return real_read_reg(path)

    def tracking_crc_reg(path: str, *, keep_bytes: bool = False):
        crc_paths.append(path)
        return real_crc_reg(path, keep_bytes=keep_bytes)

    def tracking_build(*args, **kwargs):
        build_calls.append(args[1])
        return real_build(*args, **kwargs)

    monkeypatch.setattr(PACKAGER, "_read_regular_file_no_follow", tracking_read_reg)
    monkeypatch.setattr(PACKAGER, "_crc32_regular_file_no_follow", tracking_crc_reg)
    monkeypatch.setattr(PACKAGER, "_build_skill_zip_bytes", tracking_build)

    def _run_warm_no_menu():
        read_paths.clear()
        crc_paths.clear()
        build_calls.clear()
        return PACKAGER.package_skills(
            skills_dir=skills_dir,
            out_dir=warm_out,
            jobs=4,
        )

    _, warm_ms = _best_of_ms(_run_warm_no_menu, repeats=3)
    assert warm_ms < 2500.0
    assert [p for p in read_paths if p.startswith(os.fspath(skills_dir))] == []
    assert build_calls == []
    assert len(crc_paths) == 12 * 3
    for zname, orig_ino in inodes_before.items():
        assert os.lstat(warm_out / zname).st_ino == orig_ino

    # 2. Warm rerun WITH --menu-out: still ZERO deflate/build calls and single-pass CRC+SKILL.md read.
    read_paths.clear()
    crc_paths.clear()
    build_calls.clear()
    PACKAGER.package_skills(
        skills_dir=skills_dir,
        out_dir=warm_out,
        menu_out=warm_out / "skill-menu.json",
        version="2.0.0",
        jobs=4,
    )
    assert [p for p in read_paths if p.startswith(os.fspath(skills_dir))] == []
    assert build_calls == []
    assert len(crc_paths) == 12 * 3
    monkeypatch.setattr(PACKAGER, "_read_regular_file_no_follow", real_read_reg)
    monkeypatch.setattr(PACKAGER, "_crc32_regular_file_no_follow", real_crc_reg)
    monkeypatch.setattr(PACKAGER, "_build_skill_zip_bytes", real_build)

    # 3. Same-size edit EVEN when source mtime_ns < zip_mtime_ns AND source ctime_ns < zip_ctime_ns
    # (simulating reused --out-dir across git checkouts) is caught by c_crc mismatch and MUST rebuild!
    target_ref = skills_dir / "memo-skill-03" / "references" / "shared-a.md"
    edited_a = b"# Edited Fragment A!\n" + shared_a[21:]
    assert len(edited_a) == len(shared_a)
    target_ref.write_bytes(edited_a)
    os.utime(target_ref, ns=(src_past_ns, src_past_ns))
    # Touch memo-skill-03.zip afterward so zip_ctime_ns > target_ref.st_ctime_ns!
    z3_path = warm_out / "memo-skill-03.zip"
    os.utime(z3_path, ns=(zip_past_ns, zip_past_ns))
    assert os.lstat(target_ref).st_ctime_ns <= os.lstat(z3_path).st_ctime_ns
    PACKAGER.package_skills(skills_dir=skills_dir, out_dir=warm_out, jobs=2)
    with zipfile.ZipFile(z3_path) as zf:
        assert zf.read("memo-skill-03/references/shared-a.md") == edited_a
    assert os.lstat(warm_out / "memo-skill-00.zip").st_ino == inodes_before["memo-skill-00.zip"]

    # 3b. Directory swap (mv) between two skill folders with older file ctimes MUST rebuild via c_crc!
    dir_01 = skills_dir / "memo-skill-01"
    dir_03 = skills_dir / "memo-skill-03"
    swap_tmp = tmp_path / "swap_skill_tmp"
    os.rename(dir_01, swap_tmp)
    os.rename(dir_03, dir_01)
    os.rename(swap_tmp, dir_03)
    # Re-write SKILL.md frontmatter names only? Actually c_crc of shared-a.md differs between 01 and 03!
    os.utime(warm_out / "memo-skill-01.zip", ns=(zip_past_ns, zip_past_ns))
    os.utime(warm_out / "memo-skill-03.zip", ns=(zip_past_ns, zip_past_ns))
    PACKAGER.package_skills(skills_dir=skills_dir, out_dir=warm_out, jobs=2)
    with zipfile.ZipFile(warm_out / "memo-skill-01.zip") as zf01:
        assert zf01.read("memo-skill-01/references/shared-a.md") == edited_a
    with zipfile.ZipFile(warm_out / "memo-skill-03.zip") as zf03:
        assert zf03.read("memo-skill-03/references/shared-a.md") == shared_a

    # 3c. Future-dated .zip (mtime > now_ns) MUST NOT warm-skip and must repair its future timestamp!
    z2_path = warm_out / "memo-skill-02.zip"
    future_ns = time.time_ns() + 60_000_000_000
    os.utime(z2_path, ns=(future_ns, future_ns))
    PACKAGER.package_skills(skills_dir=skills_dir, out_dir=warm_out, jobs=1)
    assert os.lstat(z2_path).st_mtime_ns <= time.time_ns() + 1_000_000_000

    # 4. Corrupting 1 byte inside an >=1s-old on-disk .zip ALWAYS fails _verify_persisted_zip_bytes and rewrites!
    z0_path = warm_out / "memo-skill-00.zip"
    corrupted = bytearray(z0_path.read_bytes())
    corrupted[len(corrupted) // 2] ^= 0x5A
    z0_path.write_bytes(bytes(corrupted))
    os.utime(z0_path, ns=(zip_past_ns, zip_past_ns))
    PACKAGER.package_skills(skills_dir=skills_dir, out_dir=warm_out, jobs=2)
    assert _sha256(z0_path) == shas_before["memo-skill-00.zip"]

    # 5. Symlink added inside an >=1s-old skill tree still fails closed on warm CD path!
    os.symlink(target_ref, skills_dir / "memo-skill-00" / "rogue-link.md")
    with pytest.raises(PACKAGER.PackagingError, match="symlink rejected"):
        PACKAGER.package_skills(skills_dir=skills_dir, out_dir=warm_out, jobs=1)


def test_subsecond_back_to_back_warm_crc_skip_and_parallel_large_file_deflate_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    skills_dir = tmp_path / "hub_skills"
    large_chunks = {
        f"references/part-{idx}.md": (
            f"# Hub Reference Part {idx}\n".encode("utf-8")
            + b"".join(
                f"Section {idx}.{line:04d}: structured span attribute specification.\n".encode(
                    "ascii"
                )
                for line in range(4200)
            )
        )
        for idx in range(4)
    }
    assert sum(len(v) for v in large_chunks.values()) > 900_000
    _write_skill(
        skills_dir,
        "hub-large-skill",
        "Large multi-file hub skill.",
        extra_files=large_chunks,
    )
    for idx in range(3):
        _write_skill(
            skills_dir,
            f"small-skill-{idx}",
            f"Small companion skill {idx}.",
            extra_files={"references/note.md": f"Companion note {idx}\n".encode("utf-8")},
        )

    out_j4 = tmp_path / "out_j4"
    out_j1 = tmp_path / "out_j1"

    # 1. Cold build with `jobs=4` (exercising intra-skill parallel large-file deflate on `hub-large-skill`)
    # MUST be 100% SHA-256 bit-identical to `jobs=1` and stdlib `zipfile.ZipFile`!
    _, cold_j4_ms = _best_of_ms(
        lambda: PACKAGER.package_skills(
            skills_dir=skills_dir,
            out_dir=out_j4,
            menu_out=out_j4 / "skill-menu.json",
            version="1.5.0",
            jobs=4,
        ),
        repeats=1,
    )
    assert cold_j4_ms < 2500.0

    PACKAGER.package_skills(
        skills_dir=skills_dir,
        out_dir=out_j1,
        menu_out=out_j1 / "skill-menu.json",
        version="1.5.0",
        jobs=1,
    )

    for out_p in sorted(out_j4.iterdir()):
        assert _sha256(out_p) == _sha256(out_j1 / out_p.name), out_p.name
        if out_p.suffix == ".zip":
            zbytes = out_p.read_bytes()
            raw_entries: list[tuple[str, bytes | None, int]] = []
            with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
                for zi in zf.infolist():
                    payload = None if zi.filename.endswith("/") else zf.read(zi.filename)
                    raw_entries.append((zi.filename, payload, zi.external_attr))
            assert zbytes == PACKAGER._encode_pkzip_zip64_fallback(
                raw_entries, PACKAGER.DEFAULT_ZIP_DATETIME
            )

    # 2. Immediate `< 1s` back-to-back warm rerun (NO `os.utime` aging!) AND `1s`-granularity
    # integer-second timestamp (`% 1_000_000_000 == 0`):
    # ZERO `_build_skill_zip_bytes` calls, ZERO `.tmp` files staged, all inodes preserved!
    inodes_before = {p.name: os.lstat(p).st_ino for p in sorted(out_j4.iterdir())}
    build_calls: list[str] = []
    staged_calls: list[str] = []
    real_build = PACKAGER._build_skill_zip_bytes
    real_stage = PACKAGER._stage_and_verify_zip_single_fd

    def tracking_build(*args, **kwargs):
        build_calls.append(args[1])
        return real_build(*args, **kwargs)

    def tracking_stage(*args, **kwargs):
        staged_calls.append(args[1])
        return real_stage(*args, **kwargs)

    monkeypatch.setattr(PACKAGER, "_build_skill_zip_bytes", tracking_build)
    monkeypatch.setattr(PACKAGER, "_stage_and_verify_zip_single_fd", tracking_stage)

    def _run_immediate_warm():
        build_calls.clear()
        staged_calls.clear()
        return PACKAGER.package_skills(
            skills_dir=skills_dir,
            out_dir=out_j4,
            menu_out=out_j4 / "skill-menu.json",
            version="1.5.0",
            jobs=4,
        )

    _, subsec_warm_ms = _best_of_ms(_run_immediate_warm, repeats=3)
    assert subsec_warm_ms < 2500.0
    assert build_calls == []
    assert staged_calls == []
    assert {p.name: os.lstat(p).st_ino for p in sorted(out_j4.iterdir())} == inodes_before

    # Simulate 1s-granularity filesystem (`st_mtime_ns % 1_000_000_000 == 0`): still warm-skips!
    whole_sec_ns = (time.time_ns() // 1_000_000_000) * 1_000_000_000
    for zp in out_j4.glob("*.zip"):
        os.utime(zp, ns=(whole_sec_ns, whole_sec_ns))
    _run_immediate_warm()
    assert build_calls == []
    assert staged_calls == []

    # 3. Negative control A: Immediate `< 1s` equal-size edit MUST rebuild via `c_crc` mismatch!
    note_0 = skills_dir / "small-skill-0" / "references" / "note.md"
    orig_note = note_0.read_bytes()
    edited_note = b"COMPANION NOTE 0\n"
    assert len(edited_note) == len(orig_note) and edited_note != orig_note
    note_0.write_bytes(edited_note)

    _run_immediate_warm()
    assert build_calls == ["small-skill-0"]
    assert staged_calls == ["small-skill-0.zip"]
    with zipfile.ZipFile(out_j4 / "small-skill-0.zip") as zf0:
        assert zf0.read("small-skill-0/references/note.md") == edited_note
    assert os.lstat(out_j4 / "hub-large-skill.zip").st_ino == inodes_before["hub-large-skill.zip"]

    # 4. Negative control B: Future-dated `.zip` (`st_mtime_ns > now_ns`) MUST rebuild & repair timestamp!
    z1_path = out_j4 / "small-skill-1.zip"
    future_ns = time.time_ns() + 60_000_000_000
    os.utime(z1_path, ns=(future_ns, future_ns))
    _run_immediate_warm()
    assert build_calls == ["small-skill-1"]
    assert staged_calls == ["small-skill-1.zip"]
    assert os.lstat(z1_path).st_mtime_ns <= time.time_ns() + 1_000_000_000


def test_two_stage_immutable_ctime_warm_memo_nested_thread_gate_and_zero_splitlines_frontmatter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    PACKAGER._SRC_CRC_MEMO.clear()
    PACKAGER._ZIP_VERIFIED_MEMO.clear()

    # 1. Nested-thread-storm gate:
    # - Packaging >= jobs (8 >= 4) large multi-file skills spawns ONLY outer worker threads (0 inner deflate threads)!
    # - Packaging < jobs (1 < 4) large multi-file hub skill spawns inner `neatlogs-deflate-*` helper threads!
    large_files = {
        "references/big-a.md": b"# Big A\n" + (b"Telemetry specification line A.\n" * 9500),
        "references/big-b.md": b"# Big B\n" + (b"Telemetry specification line B.\n" * 9500),
    }
    assert sum(len(v) for v in large_files.values()) > 550_000
    many_skills = tmp_path / "many_large_skills"
    for idx in range(8):
        _write_skill(
            many_skills,
            f"large-skill-{idx:02d}",
            f"Large skill {idx:02d} — UTF-8 frontmatter.",
            extra_files=large_files,
        )

    started_thread_names: list[str] = []
    real_thread_start = threading.Thread.start

    def tracking_thread_start(self_th: threading.Thread) -> None:
        started_thread_names.append(self_th.name)
        real_thread_start(self_th)

    monkeypatch.setattr(threading.Thread, "start", tracking_thread_start)

    out_many = tmp_path / "out_many"
    PACKAGER.package_skills(
        skills_dir=many_skills,
        out_dir=out_many,
        menu_out=out_many / "skill-menu.json",
        version="1.0.0",
        jobs=4,
    )
    assert [n for n in started_thread_names if n.startswith("neatlogs-deflate-")] == []
    assert len([n for n in started_thread_names if n.startswith("neatlogs-pkg-")]) == 3

    # Single huge skill with jobs=4 (1 < 4) enables parallel per-skill deflate!
    started_thread_names.clear()
    one_sf = tmp_path / "one_skill.txt"
    one_sf.write_text("large-skill-00\n", encoding="utf-8")
    out_one = tmp_path / "out_one"
    PACKAGER.package_skills(
        skills_dir=many_skills,
        skills_file=one_sf,
        out_dir=out_one,
        jobs=4,
    )
    assert len([n for n in started_thread_names if n.startswith("neatlogs-deflate-")]) >= 1
    assert _sha256(out_one / "large-skill-00.zip") == _sha256(
        out_many / "large-skill-00.zip"
    )

    # 2. Two-stage immutable-ctime_ns warm memo (`_SRC_CRC_MEMO` + `_ZIP_VERIFIED_MEMO` + Stage-1 filter):
    # Deterministically advance `PACKAGER.time.time_ns` >= 2s past all created files/zips (zero `time.sleep`!).
    all_many_files = [
        p
        for p in (*many_skills.rglob("*"), *out_many.glob("*.zip"))
        if p.is_file()
    ]
    for p_chk in all_many_files:
        while (os.lstat(p_chk).st_ctime_ns % 1_000_000_000) == 0:
            os.utime(p_chk, None)
    max_init_ns = max(
        max(st.st_ctime_ns, st.st_mtime_ns)
        for st in (os.lstat(p) for p in all_many_files)
    )
    real_time_ns = time.time_ns
    monkeypatch.setattr(
        PACKAGER.time,
        "time_ns",
        lambda: max(real_time_ns(), max_init_ns) + 2_000_000_000,
    )

    # Pass 1 populates _SRC_CRC_MEMO and _ZIP_VERIFIED_MEMO.
    PACKAGER.package_skills(
        skills_dir=many_skills,
        out_dir=out_many,
        menu_out=out_many / "skill-menu.json",
        version="1.0.0",
        jobs=4,
    )
    assert len(PACKAGER._SRC_CRC_MEMO) >= 16
    assert len(PACKAGER._ZIP_VERIFIED_MEMO) == 8

    # Pass 2 hits Stage-1 warm filter on main thread: 0 worker threads spawned, 0 file opens on skills/zips!
    started_thread_names.clear()
    _, stage1_ms = _best_of_ms(
        lambda: PACKAGER.package_skills(
            skills_dir=many_skills,
            out_dir=out_many,
            menu_out=out_many / "skill-menu.json",
            version="1.0.0",
            jobs=4,
        ),
        repeats=3,
    )
    assert stage1_ms < 2500.0
    assert started_thread_names == []
    assert [p.name for p in out_many.iterdir() if p.name.startswith(".")] == []

    # 3. Adversarial W6-F1 checks against populated _SRC_CRC_MEMO & _ZIP_VERIFIED_MEMO:
    # 3a. Directory `mv` swap between large-skill-01 and large-skill-02 (SKILL.md inodes swap -> c_crc mismatch!)
    d01 = many_skills / "large-skill-01"
    d02 = many_skills / "large-skill-02"
    swap_d = tmp_path / "swap_dir"
    os.rename(d01, swap_d)
    os.rename(d02, d01)
    os.rename(swap_d, d02)
    PACKAGER.package_skills(
        skills_dir=many_skills,
        out_dir=out_many,
        menu_out=out_many / "skill-menu.json",
        version="1.0.0",
        jobs=4,
    )
    with zipfile.ZipFile(out_many / "large-skill-01.zip") as zf1:
        assert b"Large skill 02" in zf1.read("large-skill-01/SKILL.md")
    with zipfile.ZipFile(out_many / "large-skill-02.zip") as zf2:
        assert b"Large skill 01" in zf2.read("large-skill-02/SKILL.md")

    # 3b. Same-size edit + backdated utime advances st_ctime_ns -> misses _SRC_CRC_MEMO -> rebuilds!
    ref03 = many_skills / "large-skill-03" / "references" / "big-a.md"
    orig_ref03 = ref03.read_bytes()
    edited_ref03 = b"# BIG X\n" + orig_ref03[8:]
    assert len(edited_ref03) == len(orig_ref03)
    old_ns = time.time_ns() - 20_000_000_000 + 123_456
    ref03.write_bytes(edited_ref03)
    os.utime(ref03, ns=(old_ns, old_ns))
    PACKAGER.package_skills(skills_dir=many_skills, out_dir=out_many, jobs=4)
    with zipfile.ZipFile(out_many / "large-skill-03.zip") as zf3:
        assert zf3.read("large-skill-03/references/big-a.md") == edited_ref03

    # 3c. 1-byte `.zip` bit-flip + backdated utime advances `.zip` st_ctime_ns -> misses _ZIP_VERIFIED_MEMO -> repairs!
    z04 = out_many / "large-skill-04.zip"
    good_z04 = _sha256(z04)
    flipped = bytearray(z04.read_bytes())
    flipped[len(flipped) // 2] ^= 0xA5
    z04.write_bytes(bytes(flipped))
    os.utime(z04, ns=(old_ns, old_ns))
    PACKAGER.package_skills(skills_dir=many_skills, out_dir=out_many, jobs=4)
    assert _sha256(z04) == good_z04
    assert [p.name for p in out_many.iterdir() if p.name.startswith(".")] == []

    # 3d. Changing SOURCE_DATE_EPOCH invalidates (dos_date, dos_time) in _ZIP_VERIFIED_MEMO and updates archive!
    z00_before = _sha256(out_many / "large-skill-00.zip")
    with pytest.MonkeyPatch.context() as mp_sde:
        mp_sde.setenv("SOURCE_DATE_EPOCH", "1710000000")
        PACKAGER.package_skills(
            skills_dir=many_skills,
            skills_file=one_sf,
            out_dir=out_many,
            jobs=2,
        )
    assert _sha256(out_many / "large-skill-00.zip") != z00_before

    # 4. Zero-splitlines() extract_skill_description parity (LF, CRLF, CR-only, huge body, invalid trailing UTF-8):
    huge_md = (
        b"---\r\nname: s\r\ndescription: 'Fast ''frontmatter'' scan'\r\n---\r\n"
        + (b"# Heading\nMarkdown prose line.\n" * 3000)
    )
    got_desc, desc_ms = _best_of_ms(
        lambda: PACKAGER.extract_skill_description(huge_md, "s"), repeats=10
    )
    assert got_desc == "Fast 'frontmatter' scan"
    assert desc_ms < 2500.0
    assert (
        PACKAGER.extract_skill_description(
            b"---\rname: s\rdescription: Classic CR\r---\r# Body\r", "s"
        )
        == "Classic CR"
    )
    with pytest.raises(PACKAGER.PackagingError, match="invalid UTF-8"):
        PACKAGER.extract_skill_description(huge_md + b"\xff\xfe", "s")


def test_qr2_f1_warm_rebuild_overwrites_noncanonical_compresslevel1_archive_with_canonical_bytes(
    tmp_path: Path,
) -> None:
    import time

    skills_dir = tmp_path / "skills"
    sdir = skills_dir / "neatlogs-demo"
    (sdir / "references").mkdir(parents=True)
    (sdir / "SKILL.md").write_text(
        "---\nname: neatlogs-demo\ndescription: Canonical warm reproducibility test.\n---\n\n"
        + ("# Guide\nDetailed repeated section line for deflate level divergence.\n" * 120),
        encoding="utf-8",
    )
    (sdir / "references" / "details.md").write_text(
        "# Details\n" + ("Structured instrumentation notes and examples.\n" * 150),
        encoding="utf-8",
    )

    clean_out = tmp_path / "clean_out"
    PACKAGER.package_skills(skills_dir=skills_dir, out_dir=clean_out, jobs=1)
    canonical_bytes = (clean_out / "neatlogs-demo.zip").read_bytes()

    # Build a valid PKZIP archive with identical Central Directory metadata, permissions,
    # timestamps, and CRC-32s, but compressed at compresslevel=1 instead of canonical level 6.
    warm_out = tmp_path / "warm_out"
    warm_out.mkdir()
    alt_zip_path = warm_out / "neatlogs-demo.zip"
    with zipfile.ZipFile(clean_out / "neatlogs-demo.zip", "r") as zf_in:
        with zipfile.ZipFile(
            alt_zip_path,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=1,
        ) as zf_out:
            for zi in zf_in.infolist():
                clone_zi = zipfile.ZipInfo(zi.filename, date_time=zi.date_time)
                clone_zi.create_system = zi.create_system
                clone_zi.create_version = zi.create_version
                clone_zi.extract_version = zi.extract_version
                clone_zi.flag_bits = zi.flag_bits
                clone_zi.external_attr = zi.external_attr
                clone_zi.compress_type = zi.compress_type
                payload = b"" if zi.filename.endswith("/") else zf_in.read(zi.filename)
                zf_out.writestr(
                    clone_zi,
                    payload,
                    compress_type=zi.compress_type,
                    compresslevel=(None if zi.compress_type == zipfile.ZIP_STORED else 1),
                )

    alt_before = alt_zip_path.read_bytes()
    assert alt_before != canonical_bytes
    past_ns = time.time_ns() - 10_000_000_000 + 333_444
    os.utime(alt_zip_path, ns=(past_ns, past_ns))

    PACKAGER.package_skills(skills_dir=skills_dir, out_dir=warm_out, jobs=2)
    assert alt_zip_path.read_bytes() == canonical_bytes


def test_wave9_64k_2gen_cold_seeded_memos_4350_files_write_through_verify_and_read_all_fd_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    assert PACKAGER._SRC_CRC_MEMO_MAX_ENTRIES == 65536
    assert PACKAGER._ZIP_VERIFIED_MEMO_MAX_ENTRIES == 16384

    PACKAGER._SRC_CRC_MEMO.clear()
    PACKAGER._ZIP_VERIFIED_MEMO.clear()

    # 1. `_read_all_fd` Wave-7 POSIX short-read & post-`fstat`-growth EOF loop guard:
    sample_file = tmp_path / "short_grow.bin"
    sample_bytes = b"0123456789abcdef" * 30  # 480 bytes
    sample_file.write_bytes(sample_bytes)
    real_read = os.read

    # 1a. Chunked short reads returning 19 bytes at a time:
    fd1 = os.open(sample_file, os.O_RDONLY)
    try:
        with pytest.MonkeyPatch.context() as mp_sr:
            mp_sr.setattr(
                os,
                "read",
                lambda fd, n: real_read(fd, min(n, 19)),
            )
            assert PACKAGER._read_all_fd(fd1, len(sample_bytes)) == sample_bytes
    finally:
        os.close(fd1)

    # 1b. Post-fstat growth (`size_hint = 64 < 480`, initial read returns exact `size_hint = 64` bytes so `extra = os.read(fd, 1)` triggers):
    fd2 = os.open(sample_file, os.O_RDONLY)
    read_step = 0

    def growing_read(fd: int, n: int) -> bytes:
        nonlocal read_step
        read_step += 1
        if read_step == 1:
            assert n == 65
            return real_read(fd, 64)
        return real_read(fd, n)

    try:
        with pytest.MonkeyPatch.context() as mp_gr:
            mp_gr.setattr(os, "read", growing_read)
            assert PACKAGER._read_all_fd(fd2, 64) == sample_bytes
    finally:
        os.close(fd2)

    # 2. 2-generation memo rotation (no `.clear()` cliff!) and cascading `.clear()`:
    with pytest.MonkeyPatch.context() as mp_rot:
        mp_rot.setattr(PACKAGER, "_SRC_CRC_MEMO_MAX_ENTRIES", 4)
        mp_rot.setattr(PACKAGER, "_ZIP_VERIFIED_MEMO_MAX_ENTRIES", 4)
        for idx in range(5):
            PACKAGER._src_memo_put_locked(
                (1, idx, 10, 100, 101, 0o100644),
                (idx, 10, 0o100644, None),
                b"\xaa" * 32,
            )
            PACKAGER._zip_memo_put_locked(
                (1, idx, 20, 100, 101),
                (1, 2, (), f"desc-{idx}"),
            )
        # Entry 0 rotated into `_OLD` generation instead of being wiped, and promotes on lookup!
        assert len(PACKAGER._SRC_CRC_MEMO) == 1
        assert len(PACKAGER._SRC_CRC_MEMO_OLD) == 4
        promoted_src = PACKAGER._src_memo_get((1, 0, 10, 100, 101, 0o100644))
        assert promoted_src is not None and promoted_src[0][0] == 0
        assert (1, 0, 10, 100, 101, 0o100644) in PACKAGER._SRC_CRC_MEMO

        assert PACKAGER._zip_memo_has((1, 0, 20, 100, 101)) is True
        promoted_zip = PACKAGER._zip_memo_get((1, 0, 20, 100, 101))
        assert promoted_zip is not None and promoted_zip[3] == "desc-0"
        assert (1, 0, 20, 100, 101) in PACKAGER._ZIP_VERIFIED_MEMO

    PACKAGER._SRC_CRC_MEMO.clear()
    PACKAGER._ZIP_VERIFIED_MEMO.clear()
    assert len(PACKAGER._SRC_CRC_MEMO_OLD) == 0
    assert len(PACKAGER._ZIP_VERIFIED_MEMO_OLD) == 0
    assert len(PACKAGER._CANONICAL_ZIP_SHA256_MEMO) == 0
    assert len(PACKAGER._CANONICAL_ZIP_SHA256_MEMO_OLD) == 0
    assert not hasattr(PACKAGER, "_SRC_COLD_SEED_MEMO")
    assert not hasattr(PACKAGER, "_ZIP_COLD_SEED_MEMO")

    # 3a. Deterministic `< 1.0 s` non-seeding proof (`QR9-F3` / `QR10-F1` / `CL10-F2`):
    # Compact 12-skill (`36`-file) fixture with pinned `PACKAGER.time.time_ns` so every file satisfies
    # `0 <= pinned_now - ctime < 600_000_000 < 1_000_000_000` regardless of host/CI I/O load!
    subsec_skills = tmp_path / "skills_subsec_36"
    subsec_skills.mkdir()
    subsec_files: list[Path] = []
    for idx in range(12):
        sf_dir = subsec_skills / f"sub-skill-{idx:02d}"
        (sf_dir / "references").mkdir(parents=True)
        for rel_n, txt in (
            (
                "SKILL.md",
                f"---\nname: sub-skill-{idx:02d}\ndescription: Subsec {idx:02d}.\n---\n# Sub {idx:02d}\n",
            ),
            ("references/a.md", f"Subsec A {idx:02d}\n"),
            ("references/b.md", f"Subsec B {idx:02d}\n"),
        ):
            fp = sf_dir / rel_n
            fp.write_text(txt, encoding="utf-8")
            subsec_files.append(fp)

    for _attempt in range(5):
        ts_vals = [
            ts
            for p in subsec_files
            for st in (os.lstat(p),)
            for ts in (st.st_mtime_ns, st.st_ctime_ns)
        ]
        min_ts, max_ts = min(ts_vals), max(ts_vals)
        if max_ts - min_ts < 500_000_000:
            break
        for p in subsec_files:
            os.utime(p, None)
    else:
        max_ts = max(os.lstat(p).st_ctime_ns for p in subsec_files)

    pinned_subsec_ns = max_ts + 100_000_000
    subsec_out = tmp_path / "out_subsec_36"
    with pytest.MonkeyPatch.context() as mp_sub:
        mp_sub.setattr(PACKAGER.time, "time_ns", lambda: pinned_subsec_ns)
        PACKAGER.package_skills(
            skills_dir=subsec_skills,
            out_dir=subsec_out,
            menu_out=subsec_out / "skill-menu.json",
            version="1.0.0",
            jobs=4,
        )
    assert len(PACKAGER._SRC_CRC_MEMO) == 0
    assert len(PACKAGER._ZIP_VERIFIED_MEMO) == 0
    assert len(PACKAGER._CANONICAL_ZIP_SHA256_MEMO) == 12

    # QR10-F1: Even if wall-clock time advances by +5.0s AFTER pre-read `now_ns` was captured at
    # `package_skills()` entry, neither `< 1.0s` source files nor newly built ZIPs may seed memos!
    PACKAGER._SRC_CRC_MEMO.clear()
    PACKAGER._ZIP_VERIFIED_MEMO.clear()
    jump_calls = 0

    def jumping_time_ns() -> int:
        nonlocal jump_calls
        jump_calls += 1
        return (
            pinned_subsec_ns
            if jump_calls == 1
            else (pinned_subsec_ns + 5_000_000_000)
        )

    subsec_out_jump = tmp_path / "out_subsec_jump"
    with pytest.MonkeyPatch.context() as mp_jmp:
        mp_jmp.setattr(PACKAGER.time, "time_ns", jumping_time_ns)
        PACKAGER.package_skills(
            skills_dir=subsec_skills,
            out_dir=subsec_out_jump,
            menu_out=subsec_out_jump / "skill-menu.json",
            version="1.0.0",
            jobs=4,
        )
    assert len(PACKAGER._SRC_CRC_MEMO) == 0
    assert len(PACKAGER._ZIP_VERIFIED_MEMO) == 0

    # 3b. >4,200-file (`1,420` skills * 3 files = `4,260` files > 4,096!) cold build ->
    # deterministic aged warm (`+2.0s` pinned `time_ns`, zero `time.sleep`!) Stage-1 hit + 1-skill incremental rebuild!
    PACKAGER._SRC_CRC_MEMO.clear()
    PACKAGER._ZIP_VERIFIED_MEMO.clear()
    big_skills = tmp_path / "skills_4260"
    big_skills.mkdir()
    big_src_files: list[Path] = []
    for idx in range(1420):
        s_folder = big_skills / f"skill-{idx:04d}"
        (s_folder / "references").mkdir(parents=True)
        p_md = s_folder / "SKILL.md"
        p_a = s_folder / "references" / "a.md"
        p_b = s_folder / "references" / "b.md"
        p_md.write_text(
            f"---\nname: skill-{idx:04d}\ndescription: Summary for skill {idx:04d}.\n---\n# Skill {idx:04d}\n",
            encoding="utf-8",
        )
        p_a.write_text(f"Reference A {idx:04d}\n", encoding="utf-8")
        p_b.write_text(f"Reference B {idx:04d}\n", encoding="utf-8")
        big_src_files.extend((p_md, p_a, p_b))

    big_out = tmp_path / "out_4260"
    menu_file = big_out / "skill-menu.json"
    PACKAGER.package_skills(
        skills_dir=big_skills,
        out_dir=big_out,
        menu_out=menu_file,
        version="1.0.0",
        jobs=4,
    )
    # QR10-F1: Freshly written/replaced ZIPs are NEVER seeded into `_ZIP_VERIFIED_MEMO` in the same run!
    assert len(PACKAGER._ZIP_VERIFIED_MEMO) == 0

    big_zip_files = [big_out / f"skill-{idx:04d}.zip" for idx in range(1420)]
    for p_chk in (*big_src_files, *big_zip_files):
        while (os.lstat(p_chk).st_ctime_ns % 1_000_000_000) == 0:
            os.utime(p_chk, None)

    inodes_initial = {zp.name: os.lstat(zp).st_ino for zp in big_zip_files}
    max_created_ns = max(
        max(st.st_ctime_ns, st.st_mtime_ns)
        for st in (os.lstat(p) for p in (*big_src_files, *big_zip_files))
    )

    started_threads: list[str] = []
    real_th_start = threading.Thread.start

    def tracking_th_start(self_t: threading.Thread) -> None:
        started_threads.append(self_t.name)
        real_th_start(self_t)

    with pytest.MonkeyPatch.context() as mp_aged:
        mp_aged.setattr(
            PACKAGER.time,
            "time_ns",
            lambda: max_created_ns + 2_000_000_000,
        )
        # First aged warm pass reads and verifies all >=1s-aged 4,260 files (> 4,096!) and 1,420 zips,
        # populating the 64K memos without overwriting unchanged ZIPs!
        PACKAGER.package_skills(
            skills_dir=big_skills,
            out_dir=big_out,
            menu_out=menu_file,
            version="1.0.0",
            jobs=4,
        )
        assert len(PACKAGER._SRC_CRC_MEMO) >= 4260
        assert len(PACKAGER._ZIP_VERIFIED_MEMO) == 1420

        # Subsequent aged warm pass hits Stage-1 main-thread memos for all 4,260 files and 1,420 zips
        # with ZERO worker threads and ZERO deflate rebuilds!
        with pytest.MonkeyPatch.context() as mp_w:
            mp_w.setattr(threading.Thread, "start", tracking_th_start)
            _, warm_4260_ms = _best_of_ms(
                lambda: PACKAGER.package_skills(
                    skills_dir=big_skills,
                    out_dir=big_out,
                    menu_out=menu_file,
                    version="1.0.0",
                    jobs=4,
                ),
                repeats=2,
            )
        assert warm_4260_ms < 5000.0
        assert started_threads == []
        assert len(PACKAGER._SRC_CRC_MEMO) >= 4260
        assert len(PACKAGER._ZIP_VERIFIED_MEMO) == 1420

        # Modify 1 skill (`skill-0500`): 1,419 untouched skills skip on Stage-1 main thread, only 1 rebuilds!
        edited_md_500 = big_skills / "skill-0500" / "SKILL.md"
        edited_md_500.write_text(
            "---\nname: skill-0500\ndescription: Updated 0500 summary.\n---\n# Updated\n",
            encoding="utf-8",
        )
        edit_st = os.lstat(edited_md_500)
        pinned_after_edit_ns = max(
            max_created_ns + 2_000_000_000,
            max(edit_st.st_ctime_ns, edit_st.st_mtime_ns) + 100_000_000,
        )
        mp_aged.setattr(
            PACKAGER.time, "time_ns", lambda: pinned_after_edit_ns
        )
        _, one_chg_ms = _best_of_ms(
            lambda: PACKAGER.package_skills(
                skills_dir=big_skills,
                out_dir=big_out,
                menu_out=menu_file,
                version="1.0.0",
                jobs=4,
            ),
            repeats=1,
        )
    assert one_chg_ms < 5000.0
    assert os.lstat(big_out / "skill-0000.zip").st_ino == inodes_initial["skill-0000.zip"]
    assert os.lstat(big_out / "skill-1419.zip").st_ino == inodes_initial["skill-1419.zip"]
    assert b"Updated 0500 summary." in menu_file.read_bytes()

    # 4. Write-through canonical verify guard: when `_verify_persisted_zip_bytes` (or `os.write`) is
    # monkeypatched, `_stage_and_verify_zip_single_fd` MUST still invoke `_verify_persisted_zip_bytes`!
    verify_invocations: list[str] = []
    real_verify = PACKAGER._verify_persisted_zip_bytes

    def counting_verify(disk_b, zip_b, path_s, entries_l):
        verify_invocations.append(os.path.basename(path_s))
        return real_verify(disk_b, zip_b, path_s, entries_l)

    one_sf = tmp_path / "one_sf.txt"
    one_sf.write_text("skill-0500\n", encoding="utf-8")
    verify_out = tmp_path / "verify_out"
    with pytest.MonkeyPatch.context() as mp_v:
        mp_v.setattr(PACKAGER, "_verify_persisted_zip_bytes", counting_verify)
        PACKAGER.package_skills(
            skills_dir=big_skills,
            skills_file=one_sf,
            out_dir=verify_out,
            jobs=1,
        )
    assert len(verify_invocations) == 1

    # 5. QR9-F3 sub-second mtime/ctime non-caching + RR9-F1 publish-skills.yml `--list-standalone` grep guard:
    PACKAGER._SRC_CRC_MEMO.clear()
    fresh_f = tmp_path / "fresh_subsec.md"
    fresh_f.write_text("subsecond content\n", encoding="utf-8")
    now_subsec = os.lstat(fresh_f).st_ctime_ns + 100_000_000  # 0.1s (< 1.0s!)
    PACKAGER._crc32_regular_file_no_follow(
        os.fspath(fresh_f), keep_bytes=True, now_ns=now_subsec
    )
    assert len(PACKAGER._SRC_CRC_MEMO) == 0

    wf_text = (
        Path(__file__).resolve().parents[1]
        / ".github"
        / "workflows"
        / "publish-skills.yml"
    ).read_text(encoding="utf-8")
    assert (
        "elif [[ -f scripts/validate-skills.py ]] && grep -q -- '--list-standalone' scripts/validate-skills.py; then"
        in wf_text
    )
    assert '--list-standalone > "$RUNNER_TEMP/standalone-skills.txt" 2>/dev/null' not in wf_text


def test_w10c_content_addressed_zip_sha256_memo_8mb_single_flight_and_empty_memo_lstat_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert PACKAGER._MEMO_MAX_ITEM_BYTES == 8_388_608
    assert PACKAGER._MEMO_MAX_TOTAL_BYTES == 67_108_864

    PACKAGER._DEFLATE_SEEN_ONCE.clear()
    PACKAGER._DEFLATE_MEMO.clear()
    PACKAGER._DEFLATE_MEMO_BYTES[0] = 0
    PACKAGER._VERIFY_SEEN_ONCE.clear()
    PACKAGER._VERIFY_MEMO.clear()
    PACKAGER._VERIFY_MEMO_BYTES[0] = 0
    PACKAGER._SRC_CRC_MEMO.clear()
    PACKAGER._ZIP_VERIFIED_MEMO.clear()

    # 1. Single-flight `threading.Event` coalescing on `> 1 MiB` (`1.4 MiB`) shared payload across 4 concurrent threads:
    # `zlib.compress` runs EXACTLY ONCE across all 4 concurrent callers, and 2-hit admission promotes into `_DEFLATE_MEMO`!
    shared_1400k = (
        b"# Shared 1.4 MiB Reference\n"
        + b"".join(
            f"Rule {i:05d}: deterministic PKZIP level-6 single-flight compression.\n".encode(
                "ascii"
            )
            for i in range(21_000)
        )
    )
    assert 1_048_576 < len(shared_1400k) <= PACKAGER._MEMO_MAX_ITEM_BYTES
    shared_crc = zlib.crc32(shared_1400k) & 0xFFFFFFFF
    shared_key = (len(shared_1400k), shared_crc)

    compress_calls = 0
    compress_lock = threading.Lock()
    leader_entered = threading.Event()
    release_leader = threading.Event()
    real_compress = zlib.compress

    def gated_compress(data: bytes, level: int = -1, wbits: int = 15) -> bytes:
        nonlocal compress_calls
        if len(data) == len(shared_1400k) and data == shared_1400k:
            with compress_lock:
                compress_calls += 1
            leader_entered.set()
            release_leader.wait(timeout=5.0)
        return real_compress(data, level, wbits)

    results_sf: list[tuple[int, bytes] | None] = [None] * 4

    def _sf_caller(slot: int) -> None:
        if slot > 0:
            leader_entered.wait(timeout=5.0)
        results_sf[slot] = PACKAGER._deflate_raw_cached(shared_1400k, shared_crc)

    with pytest.MonkeyPatch.context() as mp_sf:
        mp_sf.setattr(zlib, "compress", gated_compress)
        threads = [threading.Thread(target=_sf_caller, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        assert leader_entered.wait(timeout=5.0)
        # Allow followers to queue onto the in-flight `threading.Event` before releasing leader.
        for _ in range(200):
            with PACKAGER._MEMO_LOCK:
                inf = PACKAGER._DEFLATE_INFLIGHT.get(shared_key)
                if inf is not None and inf[2][1] is True:
                    break
            threading.Event().wait(0.002)
        release_leader.set()
        for th in threads:
            th.join(timeout=5.0)

    assert compress_calls == 1
    assert PACKAGER._DEFLATE_INFLIGHT == {}
    expected_raw_deflate = real_compress(shared_1400k, 6, wbits=-15)
    for slot_res in results_sf:
        assert slot_res == (shared_crc, expected_raw_deflate)
    assert shared_key in PACKAGER._DEFLATE_MEMO
    assert shared_key in PACKAGER._VERIFY_MEMO

    # 1b. Unique 1-hit `>= 16 KiB` payload is NOT promoted to `_DEFLATE_MEMO` on a single call,
    # and synthetic CRC-32 collision in `_DEFLATE_INFLIGHT` is rejected via `inflight_raw == data`!
    unique_32k = b"Unique 32 KiB payload line.\n" * 1200
    assert len(unique_32k) >= PACKAGER._SINGLEFLIGHT_MIN_BYTES
    u_key = (len(unique_32k), zlib.crc32(unique_32k) & 0xFFFFFFFF)
    PACKAGER._deflate_raw_cached(unique_32k)
    assert u_key in PACKAGER._DEFLATE_SEEN_ONCE
    assert u_key not in PACKAGER._DEFLATE_MEMO

    fake_ev = threading.Event()
    fake_ev.set()
    PACKAGER._DEFLATE_INFLIGHT[u_key] = (
        fake_ev,
        b"Z" * len(unique_32k),
        [b"\x03\x00WRONG", False],
    )
    try:
        got_crc, got_comp = PACKAGER._deflate_raw_cached(unique_32k)
        assert got_comp == real_compress(unique_32k, 6, wbits=-15)
        assert got_crc == u_key[1]
    finally:
        PACKAGER._DEFLATE_INFLIGHT.pop(u_key, None)

    # 2. Pure content-addressed `_CANONICAL_ZIP_SHA256_MEMO` `< 1s` warm verify:
    # `0` deflate, `0` inflate, `len(_SRC_CRC_MEMO) == 0`, `len(_ZIP_VERIFIED_MEMO) == 0`,
    # `0` `os.lstat` inside `_crc32_regular_file_no_follow`, and companion `.clear()` cascade!
    PACKAGER._SRC_CRC_MEMO.clear()
    PACKAGER._ZIP_VERIFIED_MEMO.clear()
    skills_dir = tmp_path / "csha_skills"
    for idx in range(6):
        _write_skill(
            skills_dir,
            f"csha-skill-{idx:02d}",
            f"Content SHA skill {idx:02d}.",
            extra_files={"references/shared.md": shared_1400k},
        )
    src_files = [p for p in skills_dir.rglob("*") if p.is_file()]
    for p in src_files:
        os.utime(p, None)
    max_src_ns = max(
        max(st.st_ctime_ns, st.st_mtime_ns)
        for st in (os.lstat(p) for p in src_files)
    )

    out_dir = tmp_path / "csha_out"
    with pytest.MonkeyPatch.context() as mp_cold:
        mp_cold.setattr(PACKAGER.time, "time_ns", lambda: max_src_ns + 100_000_000)
        PACKAGER.package_skills(
            skills_dir=skills_dir,
            out_dir=out_dir,
            menu_out=out_dir / "skill-menu.json",
            version="1.0.0",
            jobs=4,
        )

    assert len(PACKAGER._SRC_CRC_MEMO) == 0
    assert len(PACKAGER._ZIP_VERIFIED_MEMO) == 0
    assert len(PACKAGER._CANONICAL_ZIP_SHA256_MEMO) == 6
    # Verify keys contain ZERO paths, ZERO inodes, ZERO timestamps — strictly `(dos_date, dos_time, cd_sha256_entries)`!
    for ckey, cval in PACKAGER._CANONICAL_ZIP_SHA256_MEMO.items():
        assert isinstance(ckey[0], int) and isinstance(ckey[1], int)
        assert isinstance(ckey[2], tuple)
        assert isinstance(cval[0], int) and isinstance(cval[1], bytes) and len(cval[1]) == 32

    all_paths = [
        p for p in (*skills_dir.rglob("*"), *out_dir.glob("*.zip")) if p.is_file()
    ]
    for p in all_paths:
        os.utime(p, None)
    max_warm_ns = max(
        max(st.st_ctime_ns, st.st_mtime_ns)
        for st in (os.lstat(p) for p in all_paths)
    )

    deflate_warm_calls = 0
    inflate_warm_calls = 0
    real_decompressobj = zlib.decompressobj

    def forbid_deflate(*a, **kw):
        nonlocal deflate_warm_calls
        deflate_warm_calls += 1
        return real_compress(*a, **kw)

    def forbid_inflate(*a, **kw):
        nonlocal inflate_warm_calls
        inflate_warm_calls += 1
        return real_decompressobj(*a, **kw)

    with pytest.MonkeyPatch.context() as mp_warm:
        mp_warm.setattr(PACKAGER.time, "time_ns", lambda: max_warm_ns + 100_000_000)
        mp_warm.setattr(zlib, "compress", forbid_deflate)
        mp_warm.setattr(zlib, "decompressobj", forbid_inflate)
        _, warm_csha_ms = _best_of_ms(
            lambda: PACKAGER.package_skills(
                skills_dir=skills_dir,
                out_dir=out_dir,
                menu_out=out_dir / "skill-menu.json",
                version="1.0.0",
                jobs=4,
            ),
            repeats=2,
        )
    assert warm_csha_ms < 5000.0
    assert deflate_warm_calls == 0
    assert inflate_warm_calls == 0
    assert len(PACKAGER._SRC_CRC_MEMO) == 0
    assert len(PACKAGER._ZIP_VERIFIED_MEMO) == 0

    # Empty `_SRC_CRC_MEMO` skips `os.lstat` inside `_crc32_regular_file_no_follow`:
    lstat_calls = 0
    real_lstat = os.lstat

    def counting_lstat(p):
        nonlocal lstat_calls
        lstat_calls += 1
        return real_lstat(p)

    one_f = os.fspath(skills_dir / "csha-skill-00" / "SKILL.md")
    with pytest.MonkeyPatch.context() as mp_ls:
        mp_ls.setattr(os, "lstat", counting_lstat)
        PACKAGER._crc32_regular_file_no_follow(
            one_f, keep_bytes=False, now_ns=max_warm_ns + 100_000_000
        )
    assert lstat_calls == 0

    # Companion clear + 2-generation rotation on `_CANONICAL_ZIP_SHA256_MEMO`:
    with pytest.MonkeyPatch.context() as mp_crot:
        mp_crot.setattr(PACKAGER, "_ZIP_VERIFIED_MEMO_MAX_ENTRIES", 4)
        PACKAGER._ZIP_VERIFIED_MEMO.clear()
        assert len(PACKAGER._CANONICAL_ZIP_SHA256_MEMO) == 0
        for idx in range(5):
            PACKAGER._canonical_zip_sha_put_locked(
                (1, idx, ()), (100 + idx, b"\xbb" * 32, f"d-{idx}")
            )
        assert len(PACKAGER._CANONICAL_ZIP_SHA256_MEMO) == 1
        assert len(PACKAGER._CANONICAL_ZIP_SHA256_MEMO_OLD) == 4
        assert PACKAGER._canonical_zip_sha_get((1, 0, ())) == (
            100,
            b"\xbb" * 32,
            "d-0",
        )
    PACKAGER._ZIP_VERIFIED_MEMO.clear()
    assert len(PACKAGER._CANONICAL_ZIP_SHA256_MEMO) == 0
    assert len(PACKAGER._CANONICAL_ZIP_SHA256_MEMO_OLD) == 0


def test_publish_workflow_preflight_packaging_and_partial_draft_release_retry(
    tmp_path: Path,
) -> None:
    import json
    import subprocess
    import textwrap

    publish_wf = (ROOT / ".github" / "workflows" / "publish-skills.yml").read_text(
        encoding="utf-8"
    )

    # 1. Preflight package-skills.py runs inside "Validate release inputs" BEFORE token creation & git tag push.
    val_idx = publish_wf.index("- name: Validate release inputs")
    tok_idx = publish_wf.index("- name: Create a repository-scoped release token")
    tag_idx = publish_wf.index("- name: Commit version and tag exact release source")
    assert val_idx < tok_idx < tag_idx
    val_block = publish_wf[val_idx:tok_idx]
    assert "RELEASE_VERSION: ${{ steps.plan.outputs.version }}" in val_block
    assert "RELEASE_RETRY: ${{ steps.plan.outputs.retry }}" in val_block
    assert 'if [[ "$RELEASE_RETRY" != true && -f requirements-ci.txt ]]; then' in val_block
    assert 'if [[ "$RELEASE_RETRY" != true && -f scripts/package-skills.py ]]; then' in val_block
    assert (
        'python scripts/package-skills.py --skills-dir skills '
        '--out-dir "$RUNNER_TEMP/preflight-dist" '
        '--menu-out "$RUNNER_TEMP/preflight-dist/skill-menu.json" '
        '--version "$RELEASE_VERSION"' in val_block
    )
    assert (
        'python "$RUNNER_TEMP/package-skills.py" --skills-dir skills '
        '--out-dir "$RUNNER_TEMP/preflight-dist" '
        '--menu-out "$RUNNER_TEMP/preflight-dist/skill-menu.json" '
        '--version "$RELEASE_VERSION"' in val_block
    )
    assert 'rm -rf "$RUNNER_TEMP/preflight-dist"' in val_block

    # 1b. Rung 4 subprocess proof for historical-tag AND retry preflight fallback:
    # In GitHub Actions for repo `neatlogs/skills`, `RUNNER_TEMP` is `<work>/_temp` while
    # the checkout `cwd` is `<work>/skills`. Without `--skills-dir skills`,
    # `Path(__file__).resolve().parents[1] / "skills"` resolves to `<work>/skills` (the checkout root)
    # instead of `<work>/skills/skills`!
    import shutil

    bash_bin = shutil.which("bash")
    jq_bin = shutil.which("jq")
    assert bash_bin is not None and jq_bin is not None

    ga_work = tmp_path / "work"
    ga_runner_temp = ga_work / "_temp"
    ga_checkout = ga_work / "skills"
    ga_runner_temp.mkdir(parents=True)
    (ga_checkout / "skills").mkdir(parents=True)
    (ga_checkout / "contracts").mkdir(parents=True)
    copied_packager = ga_runner_temp / "package-skills.py"
    shutil.copy2(ROOT / "scripts" / "package-skills.py", copied_packager)
    (ga_runner_temp / "requirements-ci.txt").write_text("# runner-temp-reqs\n", encoding="utf-8")
    for sid, desc in (("alpha", "Alpha setup skill."), ("beta", "Beta setup skill.")):
        sdir = ga_checkout / "skills" / sid
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {sid}\ndescription: {desc}\n---\n\n# {sid}\n",
            encoding="utf-8",
        )

    bad_preflight = ga_runner_temp / "preflight-bad"
    proc_no_flag = subprocess.run(
        [
            sys.executable,
            str(copied_packager),
            "--out-dir",
            str(bad_preflight),
            "--menu-out",
            str(bad_preflight / "skill-menu.json"),
            "--version",
            "1.2.3",
        ],
        cwd=ga_checkout,
        capture_output=True,
        text=True,
    )
    assert proc_no_flag.returncode != 0

    ok_preflight = ga_runner_temp / "preflight-dist"
    proc_with_flag = subprocess.run(
        [
            sys.executable,
            str(copied_packager),
            "--skills-dir",
            "skills",
            "--out-dir",
            str(ok_preflight),
            "--menu-out",
            str(ok_preflight / "skill-menu.json"),
            "--version",
            "1.2.3",
        ],
        cwd=ga_checkout,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc_with_flag.returncode == 0
    assert sorted(p.name for p in ok_preflight.glob("*.zip")) == [
        "alpha.zip",
        "beta.zip",
    ]
    menu_payload = json.loads((ok_preflight / "skill-menu.json").read_text(encoding="utf-8"))
    assert menu_payload["version"] == "1.2.3"
    assert [item["id"] for item in menu_payload["categories"]["setup"]] == [
        "alpha",
        "beta",
    ]
    saved_menu_json = (ok_preflight / "skill-menu.json").read_bytes()

    # 1c. Executed Rung-4 test of the literal "Validate release inputs" bash block (`F1`):
    # When a broken `scripts/package-skills.py` (`exit 42`) exists in the checked-out tag,
    # `RELEASE_RETRY=true` MUST execute `$RUNNER_TEMP/package-skills.py` (and `$RUNNER_TEMP/requirements-ci.txt`),
    # whereas `RELEASE_RETRY=false` executes checkout `scripts/package-skills.py` and fails with rc == 42!
    run_marker = "        run: |\n"
    val_script = textwrap.dedent(
        val_block[val_block.index(run_marker) + len(run_marker) :]
    )
    (ga_checkout / "scripts").mkdir(parents=True, exist_ok=True)
    (ga_checkout / "requirements-ci.txt").write_text("# tagged-reqs\n", encoding="utf-8")
    (ga_checkout / "scripts" / "validate-skills.py").write_text(
        "import sys\nsys.exit(0)\n",
        encoding="utf-8",
    )
    (ga_checkout / "scripts" / "package-skills.py").write_text(
        "import sys\nsys.exit(42)\n",
        encoding="utf-8",
    )
    py_stub_dir = tmp_path / "py_stub_bin"
    py_stub_dir.mkdir()
    py_log = tmp_path / "validate_py_invocations.jsonl"
    py_wrapper = py_stub_dir / "python"
    py_wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"real_py = {sys.executable!r}\n"
        "args = sys.argv[1:]\n"
        "log_p = pathlib.Path(os.environ['F1_PY_LOG'])\n"
        "with log_p.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(args) + '\\n')\n"
        "if args[:3] == ['-m', 'pip', 'install'] or args[:2] == ['-m', 'pytest']:\n"
        "    raise SystemExit(0)\n"
        "os.execv(real_py, [real_py, *args])\n",
        encoding="utf-8",
    )
    py_wrapper.chmod(0o755)

    f1_env = dict(os.environ)
    f1_env["PATH"] = f"{py_stub_dir}{os.pathsep}{f1_env.get('PATH', '')}"
    f1_env["RUNNER_TEMP"] = str(ga_runner_temp)
    f1_env["RELEASE_VERSION"] = "1.2.3"
    f1_env["F1_PY_LOG"] = str(py_log)

    py_log.write_text("", encoding="utf-8")
    retry_val_proc = subprocess.run(
        [bash_bin, "-c", val_script],
        cwd=ga_checkout,
        env={**f1_env, "RELEASE_RETRY": "true"},
        capture_output=True,
        text=True,
    )
    assert retry_val_proc.returncode == 0, retry_val_proc.stderr
    retry_calls = [
        json.loads(line)
        for line in py_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert ["-m", "pip", "install", "-r", str(ga_runner_temp / "requirements-ci.txt")] in retry_calls
    assert any(
        call and call[0] == str(copied_packager) and "--skills-dir" in call
        for call in retry_calls
    )
    assert not any(
        call and call[0] == "scripts/package-skills.py" for call in retry_calls
    )
    assert not (ga_runner_temp / "preflight-dist").exists()

    # Negative control (`RELEASE_RETRY=false`): executes checkout `scripts/package-skills.py` -> exits 42!
    py_log.write_text("", encoding="utf-8")
    fresh_val_proc = subprocess.run(
        [bash_bin, "-c", val_script],
        cwd=ga_checkout,
        env={**f1_env, "RELEASE_RETRY": "false"},
        capture_output=True,
        text=True,
    )
    assert fresh_val_proc.returncode == 42
    fresh_calls = [
        json.loads(line)
        for line in py_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert ["-m", "pip", "install", "-r", "requirements-ci.txt"] in fresh_calls
    assert any(
        call and call[0] == "scripts/package-skills.py" for call in fresh_calls
    )

    # 2. Extract and run the inline Python release-completeness check from "Plan the daily release".
    assert (
        'gh release view "skills-v${version}" --json isDraft,isPrerelease,assets'
        in publish_wf
    )
    py_start = publish_wf.index("python - <<'PY'\n") + len("python - <<'PY'\n")
    py_end = publish_wf.index("\n          PY\n", py_start)
    py_script = textwrap.dedent(publish_wf[py_start:py_end])

    git_repo = tmp_path / "tag_repo"
    (git_repo / "skills" / "alpha").mkdir(parents=True)
    (git_repo / "skills" / "beta").mkdir(parents=True)
    (git_repo / "skills" / "sym-manifest").mkdir(parents=True)
    (git_repo / "skills" / "alpha" / "SKILL.md").write_text("# A\n", encoding="utf-8")
    (git_repo / "skills" / "beta" / "SKILL.md").write_text("# B\n", encoding="utf-8")
    (git_repo / "outside.md").write_text("# Out\n", encoding="utf-8")
    os.symlink("../../outside.md", git_repo / "skills" / "sym-manifest" / "SKILL.md")

    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
        ["git", "add", "."],
        ["git", "commit", "-qm", "init"],
        ["git", "tag", "skills-v1.2.3"],
    ):
        subprocess.run(cmd, cwd=git_repo, check=True)

    def _eval_release(payload: dict) -> str:
        env = dict(os.environ)
        env["RELEASE_TAG"] = "refs/tags/skills-v1.2.3"
        env["RELEASE_JSON"] = json.dumps(payload)
        proc = subprocess.run(
            [sys.executable, "-c", py_script],
            cwd=git_repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    healthy_assets = [
        {"name": "skill-menu.json", "size": 128},
        {"name": "alpha.zip", "size": 512},
        {"name": "beta.zip", "size": 640},
    ]
    assert (
        _eval_release(
            {"isDraft": False, "isPrerelease": False, "assets": healthy_assets}
        )
        == "healthy"
    )
    # Draft, prerelease, missing/0-byte skill-menu.json, missing/0-byte/extra/wrong .zip all trigger retry!
    for incomplete_payload in (
        {"isDraft": True, "isPrerelease": False, "assets": healthy_assets},
        {"isDraft": False, "isPrerelease": True, "assets": healthy_assets},
        {"isDraft": False, "isPrerelease": False, "assets": healthy_assets[1:]},
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [{"name": "skill-menu.json", "size": 0}, *healthy_assets[1:]],
        },
        {"isDraft": False, "isPrerelease": False, "assets": healthy_assets[:2]},
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                healthy_assets[0],
                healthy_assets[1],
                {"name": "beta.zip", "size": 0},
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [*healthy_assets, {"name": "extra.zip", "size": 100}],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                healthy_assets[0],
                healthy_assets[1],
                {"name": "wrong.zip", "size": 640},
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                {"name": "skill-menu.json", "size": 128, "state": "starter"},
                healthy_assets[1],
                healthy_assets[2],
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                healthy_assets[0],
                healthy_assets[1],
                {"name": "beta.zip", "size": 640, "state": "starter"},
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                healthy_assets[0],
                healthy_assets[1],
                {"name": "beta.zip", "size": 640, "state": ""},
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                *healthy_assets,
                {"name": "notes.txt", "size": 64, "state": "starter"},
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                *healthy_assets,
                {"name": "notes.txt", "size": 64, "state": "uploaded"},
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
                {"name": "skill-menu.json", "size": 128, "state": "starter"},
                healthy_assets[1],
                healthy_assets[2],
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                {"name": "skill-menu.json", "size": 128, "state": False},
                healthy_assets[1],
                healthy_assets[2],
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                healthy_assets[0],
                healthy_assets[1],
                {"name": "beta.zip", "size": 640, "state": False},
            ],
        },
        {
            "isDraft": False,
            "isPrerelease": False,
            "assets": [
                *healthy_assets,
                {"name": "-stale.zip", "size": 256, "state": "uploaded"},
            ],
        },
    ):
        assert _eval_release(incomplete_payload) == "incomplete"

    assert (
        _eval_release(
            {
                "isDraft": False,
                "isPrerelease": False,
                "assets": [
                    {**a, "state": "uploaded"} for a in healthy_assets
                ],
            }
        )
        == "healthy"
    )

    # 3. Executed bash + jq Rung-4 tests for "Prune unexpected release assets on retry"
    #    (ordered BEFORE "Create the GitHub Release") and "Verify the published release and assets",
    #    proving bijective convergence across Plan -> Prune -> simulated upload -> Verify -> next-day Plan == "healthy"!
    pkg_idx = publish_wf.index("- name: Package skills and generate skill-menu.json")
    prune_idx = publish_wf.index("- name: Prune unexpected release assets on retry")
    create_idx = publish_wf.index("- name: Create the GitHub Release")
    verify_idx = publish_wf.index("- name: Verify the published release and assets")
    notify_idx = publish_wf.index("  notify-slack:")
    assert pkg_idx < prune_idx < create_idx < verify_idx < notify_idx

    prune_step = publish_wf[prune_idx:create_idx]
    prune_run_marker = "        run: |\n"
    prune_script = textwrap.dedent(
        prune_step[prune_step.index(prune_run_marker) + len(prune_run_marker) :]
    )

    verify_step = publish_wf[verify_idx:notify_idx]
    verify_full_script = textwrap.dedent(
        verify_step[verify_step.index(prune_run_marker) + len(prune_run_marker) :]
    )
    verify_jq_end = verify_full_script.index("remote_tag=$(")
    verify_assets_script = verify_full_script[:verify_jq_end]

    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    gh_stub = stub_bin / "gh"
    # Enforce real `gh` (`spf13/pflag`) `--` end-of-options parsing and single-asset deletion semantics:
    gh_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "state_path = pathlib.Path(os.environ['STUB_GH_STATE'])\n"
        "log_path = pathlib.Path(os.environ['STUB_GH_LOG'])\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['release', 'view']:\n"
        "    rest = args[2:]\n"
        "    pos = []\n"
        "    json_fields = None\n"
        "    i = 0\n"
        "    after_dd = False\n"
        "    while i < len(rest):\n"
        "        tok = rest[i]\n"
        "        if not after_dd and tok == '--':\n"
        "            after_dd = True\n"
        "            i += 1\n"
        "            continue\n"
        "        if not after_dd and tok == '--json':\n"
        "            if i + 1 >= len(rest):\n"
        "                sys.stderr.write('flag needs an argument: --json\\n')\n"
        "                raise SystemExit(1)\n"
        "            json_fields = rest[i + 1]\n"
        "            i += 2\n"
        "            continue\n"
        "        if not after_dd and tok.startswith('-'):\n"
        "            sys.stderr.write(f'unknown flag: {tok}\\n')\n"
        "            raise SystemExit(1)\n"
        "        pos.append(tok)\n"
        "        i += 1\n"
        "    if len(pos) > 1:\n"
        "        sys.stderr.write(f'accepts at most 1 arg(s), received {len(pos)}\\n')\n"
        "        raise SystemExit(1)\n"
        "    if len(pos) != 1 or not json_fields:\n"
        "        sys.stderr.write(f'invalid gh release view args: {args!r}\\n')\n"
        "        raise SystemExit(1)\n"
        "    forced_rc = os.environ.get('STUB_GH_VIEW_EXIT')\n"
        "    if forced_rc:\n"
        "        sys.stderr.write(os.environ.get('STUB_GH_VIEW_ERR', '') + '\\n')\n"
        "        raise SystemExit(int(forced_rc))\n"
        "    raw_out = os.environ.get('STUB_GH_RAW_STDOUT')\n"
        "    if raw_out is not None:\n"
        "        sys.stdout.write(raw_out)\n"
        "        raise SystemExit(0)\n"
        "    sys.stdout.write(state_path.read_text(encoding='utf-8'))\n"
        "    raise SystemExit(0)\n"
        "if args[:2] == ['release', 'delete-asset']:\n"
        "    rest = args[2:]\n"
        "    pos = []\n"
        "    saw_yes = False\n"
        "    after_dd = False\n"
        "    for tok in rest:\n"
        "        if not after_dd and tok == '--':\n"
        "            after_dd = True\n"
        "            continue\n"
        "        if not after_dd and tok in ('--yes', '-y'):\n"
        "            saw_yes = True\n"
        "            continue\n"
        "        if not after_dd and tok.startswith('-'):\n"
        "            sys.stderr.write(f'unknown flag: {tok}\\n')\n"
        "            raise SystemExit(1)\n"
        "        pos.append(tok)\n"
        "    if not saw_yes or not after_dd or len(pos) != 2:\n"
        "        sys.stderr.write(f'invalid gh release delete-asset args: {args!r}\\n')\n"
        "        raise SystemExit(1)\n"
        "    tag, asset_name = pos\n"
        "    with log_path.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(f'{tag}\\t{asset_name}\\n')\n"
        "    data = json.loads(state_path.read_text(encoding='utf-8'))\n"
        "    removed = False\n"
        "    new_assets = []\n"
        "    for a in data['assets']:\n"
        "        if not removed and a.get('name') == asset_name:\n"
        "            removed = True\n"
        "            continue\n"
        "        new_assets.append(a)\n"
        "    if not removed:\n"
        "        sys.stderr.write(f'asset {asset_name} not found in release {tag}\\n')\n"
        "        raise SystemExit(1)\n"
        "    data['assets'] = new_assets\n"
        "    state_path.write_text(json.dumps(data), encoding='utf-8')\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(f'unexpected gh invocation: {args!r}')\n",
        encoding="utf-8",
    )
    gh_stub.chmod(0o755)

    sim_repo = tmp_path / "sim_release_repo"
    (sim_repo / "skills").mkdir(parents=True)
    (sim_repo / "skills" / "skill-menu.json").write_bytes(saved_menu_json)
    gh_state_file = tmp_path / "gh_release_state.json"
    gh_log_file = tmp_path / "gh_delete_log.txt"

    base_env = dict(os.environ)
    base_env["PATH"] = f"{stub_bin}{os.pathsep}{base_env.get('PATH', '')}"
    base_env["RUNNER_TEMP"] = str(ga_runner_temp)
    base_env["RELEASE_VERSION"] = "1.2.3"
    base_env["STUB_GH_STATE"] = str(gh_state_file)
    base_env["STUB_GH_LOG"] = str(gh_log_file)

    fresh_upload_specs = (
        ("skill-menu.json", 128),
        ("alpha.zip", 512),
        ("beta.zip", 640),
    )

    def _simulate_gh_release_upload() -> dict:
        """Simulate `softprops/action-gh-release@v2` running right AFTER `Prune`."""
        if gh_state_file.is_file():
            data = json.loads(gh_state_file.read_text(encoding="utf-8"))
        else:
            data = {}
        data["url"] = "https://example.invalid/releases/skills-v1.2.3"
        data["tagName"] = "skills-v1.2.3"
        data["isDraft"] = False
        data["isPrerelease"] = False
        assets = list(data.get("assets", []))
        for up_name, up_size in fresh_upload_specs:
            for idx, existing in enumerate(assets):
                if isinstance(existing, dict) and existing.get("name") == up_name:
                    del assets[idx]
                    break
            assets.append({"name": up_name, "size": up_size, "state": "uploaded"})
        data["assets"] = assets
        gh_state_file.write_text(json.dumps(data), encoding="utf-8")
        return data

    def _assert_bijective_retry_convergence(
        case_label: str,
        initial_assets: list[dict],
        expected_deleted: list[str],
    ) -> None:
        init_payload = {
            "url": "https://example.invalid/releases/skills-v1.2.3",
            "tagName": "skills-v1.2.3",
            "isDraft": False,
            "isPrerelease": False,
            "assets": initial_assets,
        }
        # Step A: Plan marks the broken/non-bijective release as "incomplete" (triggering retry=true)
        assert _eval_release(init_payload) == "incomplete", case_label
        gh_state_file.write_text(json.dumps(init_payload), encoding="utf-8")
        gh_log_file.write_text("", encoding="utf-8")

        # Pre-prune Verify MUST ALSO reject the non-bijective state (exact predicate parity with Plan!)
        pre_verify = subprocess.run(
            [bash_bin, "-c", verify_assets_script],
            cwd=sim_repo,
            env=base_env,
            capture_output=True,
            text=True,
        )
        assert pre_verify.returncode != 0, f"{case_label}: Verify unexpectedly passed before Prune"

        # Step B: Prune runs BEFORE Create the GitHub Release and deletes unexpected/broken/duplicate assets
        prune_res = subprocess.run(
            [bash_bin, "-c", prune_script],
            cwd=sim_repo,
            env=base_env,
            capture_output=True,
            text=True,
        )
        assert prune_res.returncode == 0, f"{case_label}: {prune_res.stderr}"
        actual_deleted = [
            line
            for line in gh_log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert actual_deleted == [
            f"skills-v1.2.3\t{name}" for name in expected_deleted
        ], case_label

        # Step C: Simulated `Create the GitHub Release` uploads fresh `skills/*.zip` and `skills/skill-menu.json`
        final_payload = _simulate_gh_release_upload()

        # Step D: Verify passes on the converged release
        post_verify = subprocess.run(
            [bash_bin, "-c", verify_assets_script],
            cwd=sim_repo,
            env=base_env,
            capture_output=True,
            text=True,
        )
        assert post_verify.returncode == 0, f"{case_label}: {post_verify.stderr}"

        # Step E: Next-day Plan evaluates the exact same converged release as "healthy" (0 infinite retry loop!)
        assert _eval_release(final_payload) == "healthy", case_label

    # (i) Non-zip `"starter"` asset `notes.txt` (plus non-zip `"uploaded"` `checksums.txt` + extra `.zip`s):
    _assert_bijective_retry_convergence(
        "non_zip_starter_notes_txt",
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": "uploaded"},
            {"name": "notes.txt", "size": 64, "state": "starter"},
        ],
        ["notes.txt"],
    )
    _assert_bijective_retry_convergence(
        "extra_zips_and_uploaded_non_zip",
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": "uploaded"},
            {"name": "extra.zip", "size": 300, "state": "uploaded"},
            {"name": "wrong.zip", "size": 400, "state": "uploaded"},
            {"name": "checksums.txt", "size": 64, "state": "uploaded"},
        ],
        ["extra.zip", "wrong.zip", "checksums.txt"],
    )

    # (ii) Duplicate `"starter"` `skill-menu.json` alongside `"uploaded"` `skill-menu.json`
    #      (plus duplicate `"uploaded"` `skill-menu.json` and missing asset with 0 stale deletions):
    _assert_bijective_retry_convergence(
        "duplicate_starter_skill_menu",
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "skill-menu.json", "size": 128, "state": "starter"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": "uploaded"},
        ],
        ["skill-menu.json", "skill-menu.json"],
    )
    _assert_bijective_retry_convergence(
        "duplicate_uploaded_skill_menu",
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": "uploaded"},
        ],
        ["skill-menu.json", "skill-menu.json"],
    )
    _assert_bijective_retry_convergence(
        "partial_upload_zero_stale_assets",
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
        ],
        [],
    )

    # (iii) Leading-dash `-stale.zip` passed safely via `--yes -- "$tag" "$stale_name"`:
    _assert_bijective_retry_convergence(
        "leading_dash_stale_zip",
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": "uploaded"},
            {"name": "-stale.zip", "size": 256, "state": "uploaded"},
        ],
        ["-stale.zip"],
    )

    # (iv) `state: False` rejected identically by BOTH `Plan` and `Verify`, pruned, and healed:
    _assert_bijective_retry_convergence(
        "state_false_skill_menu",
        [
            {"name": "skill-menu.json", "size": 128, "state": False},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": "uploaded"},
        ],
        ["skill-menu.json"],
    )
    _assert_bijective_retry_convergence(
        "state_false_zip",
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": False},
        ],
        ["beta.zip"],
    )

    # (v) `404 release not found` is a clean no-op in `Prune` (before `Create` creates the release),
    # while non-404 `gh` errors fail closed (`rc != 0`):
    if gh_state_file.exists():
        gh_state_file.unlink()
    gh_log_file.write_text("", encoding="utf-8")
    prune_404 = subprocess.run(
        [bash_bin, "-c", prune_script],
        cwd=sim_repo,
        env={
            **base_env,
            "STUB_GH_VIEW_EXIT": "1",
            "STUB_GH_VIEW_ERR": "release not found",
        },
        capture_output=True,
        text=True,
    )
    assert prune_404.returncode == 0, prune_404.stderr
    assert gh_log_file.read_text(encoding="utf-8") == ""
    converged_after_404 = _simulate_gh_release_upload()
    verify_after_404 = subprocess.run(
        [bash_bin, "-c", verify_assets_script],
        cwd=sim_repo,
        env=base_env,
        capture_output=True,
        text=True,
    )
    assert verify_after_404.returncode == 0, verify_after_404.stderr
    assert _eval_release(converged_after_404) == "healthy"

    prune_502 = subprocess.run(
        [bash_bin, "-c", prune_script],
        cwd=sim_repo,
        env={
            **base_env,
            "STUB_GH_VIEW_EXIT": "1",
            "STUB_GH_VIEW_ERR": "HTTP 502: Bad Gateway",
        },
        capture_output=True,
        text=True,
    )
    assert prune_502.returncode != 0
    assert "HTTP 502: Bad Gateway" in prune_502.stderr

    # (vi) Malformed JSON / `jq` error in `Prune` fails closed (`rc != 0`) instead of being swallowed by `< <(...)`:
    for bad_stdout in ("{malformed-json", json.dumps({"unexpected": "no_assets_key"})):
        gh_log_file.write_text("", encoding="utf-8")
        prune_bad_json = subprocess.run(
            [bash_bin, "-c", prune_script],
            cwd=sim_repo,
            env={**base_env, "STUB_GH_RAW_STDOUT": bad_stdout},
            capture_output=True,
            text=True,
        )
        assert prune_bad_json.returncode != 0
        assert gh_log_file.read_text(encoding="utf-8") == ""

    # Same-count `wrong.zip` (replacing `beta.zip`), 0-byte asset, and non-`"uploaded"` states all fail `Verify`:
    for bad_verify_assets in (
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "wrong.zip", "size": 640, "state": "uploaded"},
        ],
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": "starter"},
        ],
        [
            {"name": "skill-menu.json", "size": 128, "state": "starter"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": "uploaded"},
        ],
        [
            {"name": "skill-menu.json", "size": 128, "state": "uploaded"},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 0, "state": "uploaded"},
        ],
        [
            {"name": "skill-menu.json", "size": 128, "state": False},
            {"name": "alpha.zip", "size": 512, "state": "uploaded"},
            {"name": "beta.zip", "size": 640, "state": "uploaded"},
        ],
    ):
        gh_state_file.write_text(
            json.dumps(
                {
                    "url": "https://example.invalid/releases/skills-v1.2.3",
                    "tagName": "skills-v1.2.3",
                    "isDraft": False,
                    "isPrerelease": False,
                    "assets": bad_verify_assets,
                }
            ),
            encoding="utf-8",
        )
        bad_res = subprocess.run(
            [bash_bin, "-c", verify_assets_script],
            cwd=sim_repo,
            env=base_env,
            capture_output=True,
            text=True,
        )
        assert bad_res.returncode != 0
