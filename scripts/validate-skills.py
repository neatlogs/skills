#!/usr/bin/env python3
"""Validate public skill packages without executing skill content."""

import os
import sys

if __name__ == "__main__":
    if sys.argv[1:] in (["-h"], ["--help"]):
        print("usage: validate-skills.py [--list-standalone]")
        raise SystemExit(0)
    if sys.argv[1:] == ["--list-standalone"]:
        _skills_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "skills"
        )
        with os.scandir(_skills_dir) as _entries:
            _names = sorted(
                _e.name
                for _e in _entries
                if (
                    _e.is_dir(follow_symlinks=False)
                    if not _e.is_symlink()
                    else os.path.isdir(_e.path)
                )
                and os.path.isfile(f"{_e.path}/SKILL.md")
            )
        sys.stdout.write("\n".join(_names) + ("\n" if _names else ""))
        raise SystemExit(0)

_SCRIPTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import _validate_skills_core as _core  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(_core.main())

_core._install_module_proxy(globals(), __name__)
