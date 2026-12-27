#!/usr/bin/env python3
"""Validate public skill packages without executing skill content."""

import os
import sys

if __name__ == "__main__":
    if sys.argv[1:] in (["-h"], ["--help"]):
        print("usage: validate-skills.py [--list-standalone]")
        raise SystemExit(0)
    if sys.argv[1:] == ["--list-standalone"]:
        from _stat import S_ISREG

        def _is_reg(path: str) -> bool:
            try:
                return S_ISREG(os.lstat(path).st_mode)
            except OSError:
                return False

        _sdir = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "skills")
        with os.scandir(_sdir) as _it:
            _ns = sorted(e.name for e in _it if not e.is_symlink() and e.is_dir(follow_symlinks=False) and _is_reg(f"{e.path}/SKILL.md"))
        sys.stdout.write("\n".join(_ns) + ("\n" if _ns else ""))
        raise SystemExit(0)

_SCRIPTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import _validate_skills_core as _core  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(_core.main())

_core._install_module_proxy(globals(), __name__)
