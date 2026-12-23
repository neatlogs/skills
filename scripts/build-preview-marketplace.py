"""Assemble the self-contained preview marketplace for the unified neatlogs plugin.

The unified plugin is not listed in the public marketplaces until a compatible CLI is published.
Hosts copy a plugin folder without following links that leave it, so the preview bundles real
copies of the shared skills. Usage: python scripts/build-preview-marketplace.py --out DIR
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "neatlogs"
PREVIEW = ROOT / "preview"


def build(out: Path) -> Path:
    if out.exists() and any(out.iterdir()):
        if not (out / ".neatlogs-preview").is_file():
            raise SystemExit(f"{out} is not empty and was not built by this script")
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / ".neatlogs-preview").write_text("built by scripts/build-preview-marketplace.py\n", encoding="utf-8")
    for manifest in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        (out / manifest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(PREVIEW / manifest, out / manifest)
    shutil.copytree(PLUGIN, out / "neatlogs", symlinks=False, ignore=shutil.ignore_patterns("evals"))
    for path in (out / "neatlogs").rglob("*"):
        if path.is_symlink():
            raise SystemExit(f"preview plugin still contains a link: {path}")
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    print(build(args.out.resolve()))
    sys.exit(0)
