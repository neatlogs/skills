#!/usr/bin/env python3
"""Synchronize canonical shared/*.md fragments into consuming skill packages.

Each skill directory under ``skills/<id>/`` is zipped standalone during release,
so shared guidance must exist as byte-identical local copies inside each
consuming skill's ``references/`` folder with zero ``../`` escaping links.

Usage:
  python3 -B scripts/sync-shared-references.py          # write byte-identical copies
  python3 -B scripts/sync-shared-references.py --check  # exit 1 on drift or missing files
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYNC_MANIFEST_NAME = "manifest.json"
REQUIRED_SHARED_FILES = (
    "phase-0-repo-scan.md",
    "naming-6-level-contract.md",
    "cli-readability-gate.md",
)
CONSUMING_SKILLS = (
    "neatlogs-py",
    "neatlogs-py-setup",
    "neatlogs-ts",
    "neatlogs-go",
    "neatlogs-ingest",
    "neatlogs-multi-workflow",
)
MAX_SHARED_BYTES = 4500


def discover_shared_files(shared_dir: Path) -> list[Path]:
    if not shared_dir.is_dir():
        return []
    return sorted(
        path for path in shared_dir.iterdir() if path.is_file() and path.suffix == ".md"
    )


def _read_sync_manifest(manifest_path: Path, errors: list[str]) -> list[str] | None:
    if manifest_path.is_symlink():
        errors.append(
            f"shared/{SYNC_MANIFEST_NAME}: sync manifest must not be a symlink"
        )
        return None
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"shared/{SYNC_MANIFEST_NAME}: unreadable: {exc}")
        return None
    synced = data.get("synced_files") if isinstance(data, dict) else None
    if not isinstance(synced, list) or not all(
        isinstance(item, str) and Path(item).name == item and item.endswith(".md")
        for item in synced
    ):
        errors.append(
            f"shared/{SYNC_MANIFEST_NAME}: synced_files must be a list of .md filenames"
        )
        return None
    return synced


def sync_shared_references(root: Path = ROOT, *, check: bool = False) -> tuple[int, list[str]]:
    """Sync or verify byte-identical shared/*.md copies across consuming skills.

    Returns ``(copied_or_checked_count, errors)``.
    """
    shared_dir = root / "shared"
    skills_dir = root / "skills"
    errors: list[str] = []

    shared_files = discover_shared_files(shared_dir)
    found_names = {path.name for path in shared_files}
    for required in REQUIRED_SHARED_FILES:
        if required not in found_names:
            errors.append(f"shared/{required}: canonical shared file is missing")

    if errors:
        return 0, errors

    manifest_path = shared_dir / SYNC_MANIFEST_NAME
    previous_synced = _read_sync_manifest(manifest_path, errors)
    current_names = sorted(found_names)
    stale_names = sorted(set(previous_synced or ()) - found_names)

    for stale_name in stale_names:
        for skill in CONSUMING_SKILLS:
            refs_dir = skills_dir / skill / "references"
            stale_dest = refs_dir / stale_name
            if not (stale_dest.exists() or stale_dest.is_symlink()):
                continue
            if check:
                errors.append(
                    f"skills/{skill}/references/{stale_name}: stale synced file removed from shared/; "
                    "run `python3 -B scripts/sync-shared-references.py`"
                )
            elif stale_dest.parent == refs_dir and (
                stale_dest.is_symlink() or stale_dest.is_file()
            ):
                stale_dest.unlink()

    count = 0
    for src in shared_files:
        if src.is_symlink():
            errors.append(f"shared/{src.name}: canonical shared file must not be a symlink")
            continue
        src_bytes = src.read_bytes()
        if len(src_bytes) > MAX_SHARED_BYTES:
            errors.append(
                f"shared/{src.name}: size {len(src_bytes)} B exceeds limit {MAX_SHARED_BYTES} B"
            )
        for skill in CONSUMING_SKILLS:
            skill_dir = skills_dir / skill
            if not skill_dir.is_dir():
                errors.append(f"skills/{skill}: consuming skill directory is missing")
                continue
            dest = skill_dir / "references" / src.name
            if check:
                if dest.is_symlink():
                    errors.append(
                        f"skills/{skill}/references/{src.name}: must be a regular file copy, not a symlink"
                    )
                elif not dest.is_file():
                    errors.append(
                        f"skills/{skill}/references/{src.name}: missing synced copy of shared/{src.name}"
                    )
                elif dest.read_bytes() != src_bytes:
                    errors.append(
                        f"skills/{skill}/references/{src.name}: drifted from shared/{src.name}; "
                        "run `python3 -B scripts/sync-shared-references.py`"
                    )
                else:
                    count += 1
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.is_symlink():
                    dest.unlink()
                dest.write_bytes(src_bytes)
                count += 1

    expected_manifest = json.dumps({"synced_files": current_names}, indent=2) + "\n"
    if check:
        if previous_synced is None and not manifest_path.is_symlink() and not manifest_path.exists():
            errors.append(
                f"shared/{SYNC_MANIFEST_NAME}: missing sync manifest; "
                "run `python3 -B scripts/sync-shared-references.py`"
            )
        elif previous_synced is not None and sorted(previous_synced) != current_names:
            errors.append(
                f"shared/{SYNC_MANIFEST_NAME}: drifted from shared/*.md; "
                "run `python3 -B scripts/sync-shared-references.py`"
            )
    elif not errors:
        manifest_path.write_text(expected_manifest, encoding="utf-8")

    return count, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync or check byte-identical shared/*.md copies in consuming skills."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify copies are byte-identical without writing files.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)

    count, errors = sync_shared_references(args.root.resolve(), check=args.check)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.check:
        print(f"Verified {count} synced shared reference copies across {len(CONSUMING_SKILLS)} skills")
    else:
        print(f"Synced {count} shared reference copies across {len(CONSUMING_SKILLS)} skills")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
