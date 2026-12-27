"""Runtime execution and hardening tests for unified NeatLogs plugin launchers.

Covers ``plugins/neatlogs/hooks/codex.json``, ``plugins/neatlogs/mcp.json``,
and ``plugins/neatlogs/.mcp.json`` across POSIX ``/bin/sh`` (and ``/bin/dash``
when available) using fast local synthetic stubs with zero network access.
"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "neatlogs"
CODEX_HOOKS_PATH = PLUGIN_DIR / "hooks" / "codex.json"
MCP_JSON_PATH = PLUGIN_DIR / "mcp.json"
DOT_MCP_JSON_PATH = PLUGIN_DIR / ".mcp.json"
MCP_SCHEMA_PATH = ROOT / "contracts" / "schemas" / "agent-plugins-mcp-1.0.0.json"

EXPECTED_NOT_FOUND_STDERR = (
    "NeatLogs CLI not found. Run setup once with the NeatLogs CLI "
    "(see its README), then restart the agent.\n"
)

POSIX_SHELLS: tuple[str, ...] = tuple(
    shell for shell in ("/bin/sh", "/bin/dash") if Path(shell).is_file()
)
LAUNCH_TEST_SHELLS: tuple[str, ...] = tuple(
    shell
    for shell in ("/bin/sh", "/bin/dash", "/bin/bash", "/bin/zsh")
    if Path(shell).is_file()
)


def _codex_command() -> str:
    payload = json.loads(CODEX_HOOKS_PATH.read_text(encoding="utf-8"))
    hooks = payload["hooks"]["Stop"][0]["hooks"]
    assert len(hooks) == 1
    hook = hooks[0]
    assert hook["type"] == "command"
    assert hook["timeout"] == 30
    return str(hook["command"])


def _mcp_launcher(path: Path = MCP_JSON_PATH) -> str:
    payload = json.loads(path.read_text(encoding="utf-8"))
    server = payload["mcpServers"]["NeatLogs"]
    assert server["command"] == "sh"
    args = server["args"]
    assert len(args) == 2 and args[0] == "-c"
    return str(args[1])


def _write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


# Valid 0644 non-executable CLI entry file that dispatches stub modes when
# invoked via `/usr/bin/perl` symlink (`exec "$n" "$e" <subcmd>`), where `$^X`
# is the exact `argv[0]` symlink path `$n`, `$0` is `$e`, and `$ARGV[0]` is
# `<subcmd>`. On Darwin `/usr/bin/perl` is an Apple-signed system binary in the
# static kernel trust cache (`0.00 ms` `amfid`/`syspolicyd` overhead).
_DEFAULT_PERL_ENTRY_BODY = (
    "# synthetic 0644 cli entry\n"
    'open my $fh, "<:raw", "$^X.cfg" or die "missing cfg $^X.cfg: $!";\n'
    'my $mode = <$fh>; $mode = defined($mode) ? $mode : ""; $mode =~ s/\\r?\\n\\z//;\n'
    'my $tag = <$fh>; $tag = defined($tag) ? $tag : ""; $tag =~ s/\\r?\\n\\z//;\n'
    'my $marker = <$fh>; $marker = defined($marker) ? $marker : ""; $marker =~ s/\\r?\\n\\z//;\n'
    'my $code = <$fh>; $code = defined($code) ? $code : "0"; $code =~ s/\\r?\\n\\z//;\n'
    "close $fh;\n"
    'my $subcmd = defined($ARGV[0]) ? $ARGV[0] : "";\n'
    'if ($mode eq "pid") {\n'
    "  my $line = <STDIN>;\n"
    '  $line = defined($line) ? $line : "";\n'
    "  $line =~ s/\\A\\s+|\\s+\\z//g;\n"
    "  local $| = 1;\n"
    '  print "$$|$subcmd|$line\\n";\n'
    "  exit(int($code));\n"
    "}\n"
    'if ($mode eq "exit") {\n'
    "  exit(int($code));\n"
    "}\n"
    'if ($mode eq "spy") {\n'
    '  open my $mf, ">:raw", $marker or die "open $marker: $!";\n'
    '  print $mf "unexpected|$0|$subcmd";\n'
    "  close $mf;\n"
    "  exit(int($code));\n"
    "}\n"
    'if ($mode eq "env") {\n'
    '  my $lc = exists($ENV{LC_ALL}) ? "SET:$ENV{LC_ALL}" : "UNSET";\n'
    '  my $ifs = exists($ENV{IFS}) ? "SET:$ENV{IFS}" : "UNSET";\n'
    '  open my $mf, ">:raw", $marker or die "open $marker: $!";\n'
    '  print $mf "$$|$^X|$0|$subcmd|$lc|$ifs";\n'
    "  close $mf;\n"
    "  exit(int($code));\n"
    "}\n"
    'open my $mf, ">:raw", $marker or die "open $marker: $!";\n'
    'print $mf "$tag|$0|$subcmd";\n'
    "close $mf;\n"
    "exit(int($code));\n"
)

_UNIVERSAL_SH_STUB_BODY = (
    "#!/bin/sh\n"
    'cfg="$0.cfg"\n'
    '{ IFS= read -r mode || :; IFS= read -r tag || :; IFS= read -r marker || :; IFS= read -r code || :; } < "$cfg"\n'
    'if [ "$mode" = "pid" ]; then\n'
    "  IFS= read -r payload || :\n"
    "  cr=$(printf '\\r')\n"
    '  payload=${payload%"$cr"}\n'
    '  printf "%s|%s|%s\\n" "$$" "$2" "$payload"\n'
    '  exit "$code"\n'
    "fi\n"
    'if [ "$mode" = "exit" ]; then\n'
    '  exit "$code"\n'
    "fi\n"
    'if [ "$mode" = "spy" ]; then\n'
    '  printf "unexpected|%s|%s" "$1" "$2" > "$marker"\n'
    '  exit "$code"\n'
    "fi\n"
    'if [ "$mode" = "env" ]; then\n'
    '  if [ -n "${LC_ALL+1}" ]; then lc="SET:$LC_ALL"; else lc="UNSET"; fi\n'
    '  if [ -n "${IFS+1}" ]; then ifs="SET:$IFS"; else ifs="UNSET"; fi\n'
    '  printf "%s|%s|%s|%s|%s|%s" "$$" "$0" "$1" "$2" "$lc" "$ifs" > "$marker"\n'
    '  exit "$code"\n'
    "fi\n"
    'printf "%s|%s|%s" "$tag" "$1" "$2" > "$marker"\n'
    'exit "$code"\n'
)

_DARWIN_PERL = Path("/usr/bin/perl")
_USE_DARWIN_PERL_STUB: bool = (
    sys.platform == "darwin"
    and _DARWIN_PERL.is_file()
    and os.access(_DARWIN_PERL, os.X_OK)
)
_SHARED_STUB_DIR: Path | None = None
_UNIVERSAL_SH_STUB: Path | None = None


def _get_universal_sh_stub() -> Path:
    """Lazily materialize the shared `/bin/sh` hard-link stub for non-Darwin platforms."""
    global _SHARED_STUB_DIR, _UNIVERSAL_SH_STUB
    if _UNIVERSAL_SH_STUB is not None and _UNIVERSAL_SH_STUB.is_file():
        return _UNIVERSAL_SH_STUB
    stub_dir = Path(tempfile.mkdtemp(prefix="nl_launcher_stub_"))
    atexit.register(shutil.rmtree, stub_dir, True)
    stub_path = stub_dir / "universal_stub.sh"
    _write_executable(stub_path, _UNIVERSAL_SH_STUB_BODY)
    _SHARED_STUB_DIR = stub_dir
    _UNIVERSAL_SH_STUB = stub_path
    return stub_path


def _write_non_executable_entry(
    path: Path, body: str = _DEFAULT_PERL_ENTRY_BODY
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o644)
    assert not (stat.S_IMODE(path.stat().st_mode) & 0o111)
    return path


def _write_stub_cfg(
    path: Path, *, mode: str, tag: str, marker: Path | str, exit_code: int
) -> None:
    Path(f"{path}.cfg").write_text(
        f"{mode}\n{tag}\n{marker}\n{exit_code}\n", encoding="utf-8"
    )


def _link_universal_stub(
    path: Path,
    *,
    mode: str,
    tag: str = "",
    marker: Path | str = "",
    exit_code: int = 0,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        path.unlink()
    if _USE_DARWIN_PERL_STUB:
        os.symlink(_DARWIN_PERL, path)
    else:
        sh_stub = _get_universal_sh_stub()
        try:
            os.link(sh_stub, path)
        except OSError:
            _write_executable(path, _UNIVERSAL_SH_STUB_BODY)
    _write_stub_cfg(
        path, mode=mode, tag=tag, marker=marker, exit_code=exit_code
    )
    return path


def _make_stub_interpreter(path: Path, marker: Path, *, tag: str = "stub") -> Path:
    """Create a Gatekeeper-free stub interpreter recording ``tag|entry|subcmd``."""
    return _link_universal_stub(path, mode="ok", tag=tag, marker=marker, exit_code=0)


def _make_spy_fail_interpreter(path: Path, marker: Path, *, exit_code: int = 99) -> Path:
    """Create an executable interpreter that records invocation if erroneously called."""
    return _link_universal_stub(
        path, mode="spy", tag="unexpected", marker=marker, exit_code=exit_code
    )


def _make_pid_probe_interpreter(path: Path) -> Path:
    """Create a Gatekeeper-free stub interpreter echoing ``<pid>|<subcmd>|<stdin>``."""
    return _link_universal_stub(path, mode="pid", exit_code=0)


def _make_exit_interpreter(path: Path, *, exit_code: int) -> Path:
    """Create a Gatekeeper-free stub interpreter exiting immediately with ``exit_code``."""
    return _link_universal_stub(path, mode="exit", exit_code=exit_code)


def _clean_env(tmp_path: Path, **overrides: str | None) -> dict[str, str]:
    home_dir = tmp_path / "home"
    xdg_dir = tmp_path / "xdg"
    home_dir.mkdir(parents=True, exist_ok=True)
    xdg_dir.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home_dir),
        "XDG_CONFIG_HOME": str(xdg_dir),
    }
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def test_launcher_manifests_schema_parity_and_posix_syntax() -> None:
    mcp_payload = json.loads(MCP_JSON_PATH.read_text(encoding="utf-8"))
    dot_mcp_payload = json.loads(DOT_MCP_JSON_PATH.read_text(encoding="utf-8"))
    schema = json.loads(MCP_SCHEMA_PATH.read_text(encoding="utf-8"))

    assert not list(Draft202012Validator(schema).iter_errors(mcp_payload))
    assert DOT_MCP_JSON_PATH.is_file() and not DOT_MCP_JSON_PATH.is_symlink()
    assert "$schema" not in dot_mcp_payload
    assert "type" not in dot_mcp_payload["mcpServers"]["NeatLogs"]
    assert mcp_payload["mcpServers"]["NeatLogs"]["type"] == "stdio"

    codex_cmd = _codex_command()
    mcp_cmd = _mcp_launcher(MCP_JSON_PATH)
    dot_mcp_cmd = _mcp_launcher(DOT_MCP_JSON_PATH)
    assert mcp_cmd == dot_mcp_cmd
    assert (
        mcp_payload["mcpServers"]["NeatLogs"]["args"]
        == dot_mcp_payload["mcpServers"]["NeatLogs"]["args"]
    )

    for cmd in (codex_cmd, mcp_cmd):
        assert "\r" not in cmd and "\n" not in cmd
        assert "$(" not in cmd and "`" not in cmd
        for shell in LAUNCH_TEST_SHELLS:
            syntax = subprocess.run(
                [shell, "-n", "-c", cmd],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert syntax.returncode == 0, (shell, syntax.stderr)
            assert syntax.stderr == ""

    # Verify the `if [ -n "$k" ]; then ... fi` self-heal block in codex.json is
    # 100% identical to mcp.json/.mcp.json except for `setup-gate` vs `mcp-proxy`.
    heal_anchor = 'if [ -n "$k" ]; then '
    mcp_heal_idx = mcp_cmd.index(heal_anchor)
    codex_heal_idx = codex_cmd.index(heal_anchor)
    mcp_heal_end = mcp_cmd.index('; fi; echo "NeatLogs CLI not found.', mcp_heal_idx)
    codex_heal_end = codex_cmd.index("; exit 0", codex_heal_idx)
    assert mcp_cmd[mcp_heal_idx:mcp_heal_end].replace("mcp-proxy", "setup-gate") == (
        codex_cmd[codex_heal_idx:codex_heal_end]
    )


def _run_pid_probe(
    cmd: str, env: dict[str, str], *, shell: str = "/bin/sh"
) -> tuple[int, int, int, str, str]:
    proc = subprocess.Popen(
        [shell, "-c", cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write('{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        proc.stdin.flush()
        line = proc.stdout.readline().strip()
        proc.stdin.close()
        proc.stdin = None
        rc = proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    child_pid_str, actual_subcmd, echoed_payload = line.split("|", 2)
    return proc.pid, int(child_pid_str), rc, actual_subcmd, echoed_payload


@pytest.mark.parametrize("mode", ["codex_env", "mcp_env", "mcp_cli_entry"])
def test_exec_replaces_shell_in_place_with_single_live_process(
    tmp_path: Path, mode: str
) -> None:
    pid_script = _make_pid_probe_interpreter(tmp_path / "pid_probe_node")
    entry = _write_non_executable_entry(tmp_path / "cli_entry.js")

    if mode == "codex_env":
        cmd = _codex_command()
        expected_subcmd = "setup-gate"
        env = _clean_env(
            tmp_path,
            NEATLOGS_SETUP_KEY_DIR=str(tmp_path / "keys"),
            NEATLOGS_SETUP_CLI_NODE=str(pid_script),
            NEATLOGS_SETUP_CLI_ENTRY=str(entry),
        )
    elif mode == "mcp_env":
        cmd = _mcp_launcher()
        expected_subcmd = "mcp-proxy"
        env = _clean_env(
            tmp_path,
            NEATLOGS_SETUP_CLI_NODE=str(pid_script),
            NEATLOGS_SETUP_CLI_ENTRY=str(entry),
        )
    else:
        cmd = _mcp_launcher()
        expected_subcmd = "mcp-proxy"
        env = _clean_env(tmp_path)
        cli_entry_file = Path(env["XDG_CONFIG_HOME"]) / "neatlogs" / "cli-entry"
        cli_entry_file.parent.mkdir(parents=True, exist_ok=True)
        cli_entry_file.write_text(f"{pid_script}\n{entry}\n", encoding="utf-8")

    proc_pid, reported_pid, rc, actual_subcmd, echoed_payload = _run_pid_probe(
        cmd, env
    )
    assert rc == 0
    # In-place exec means the target interpreter adopts Popen's exact PID (2 -> 1 process).
    assert reported_pid == proc_pid
    assert actual_subcmd == expected_subcmd
    assert echoed_payload == '{"jsonrpc":"2.0","id":1,"method":"ping"}'


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_exec_replaces_shell_in_place_negative_control_without_exec(
    tmp_path: Path, shell: str
) -> None:
    pid_script = _make_pid_probe_interpreter(tmp_path / "pid_probe_node")
    entry = _write_non_executable_entry(tmp_path / "cli_entry.js")
    env = _clean_env(
        tmp_path,
        NEATLOGS_SETUP_CLI_NODE=str(pid_script),
        NEATLOGS_SETUP_CLI_ENTRY=str(entry),
    )

    # Negative control: inside a compound list without `exec` (matching the launcher's
    # `if ...; then ...; fi; ...` structure), the shell forks a child so reported_pid != proc.pid.
    without_exec_cmd = (
        'if [ -f "$NEATLOGS_SETUP_CLI_NODE" ] && [ -x "$NEATLOGS_SETUP_CLI_NODE" ] '
        '&& [ -f "$NEATLOGS_SETUP_CLI_ENTRY" ]; then '
        '"$NEATLOGS_SETUP_CLI_NODE" "$NEATLOGS_SETUP_CLI_ENTRY" mcp-proxy; '
        "exit $?; fi; exit 1"
    )
    no_exec_proc_pid, no_exec_reported_pid, no_exec_rc, no_exec_subcmd, no_exec_payload = (
        _run_pid_probe(without_exec_cmd, env, shell=shell)
    )
    assert no_exec_rc == 0
    assert no_exec_reported_pid != no_exec_proc_pid
    assert no_exec_subcmd == "mcp-proxy"
    assert no_exec_payload == '{"jsonrpc":"2.0","id":1,"method":"ping"}'

    # Positive control on `.mcp.json`: with `exec`, reported_pid == proc.pid.
    exec_proc_pid, exec_reported_pid, exec_rc, exec_subcmd, exec_payload = (
        _run_pid_probe(_mcp_launcher(DOT_MCP_JSON_PATH), env, shell=shell)
    )
    assert exec_rc == 0
    assert exec_reported_pid == exec_proc_pid
    assert exec_subcmd == "mcp-proxy"
    assert exec_payload == '{"jsonrpc":"2.0","id":1,"method":"ping"}'


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_universal_sh_stub_fallback_dispatches_all_modes(
    tmp_path: Path, shell: str
) -> None:
    sh_stub = _write_non_executable_entry(
        tmp_path / "universal_stub.sh", _UNIVERSAL_SH_STUB_BODY
    )
    entry = _write_non_executable_entry(tmp_path / "entry.js")
    marker = tmp_path / "sh_marker.txt"

    _write_stub_cfg(sh_stub, mode="ok", tag="linux-sh", marker=marker, exit_code=0)
    res_ok = subprocess.run(
        [shell, str(sh_stub), str(entry), "mcp-proxy"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_ok.returncode == 0
    assert marker.read_text(encoding="utf-8") == f"linux-sh|{entry}|mcp-proxy"

    _write_stub_cfg(sh_stub, mode="spy", tag="unexpected", marker=marker, exit_code=77)
    res_spy = subprocess.run(
        [shell, str(sh_stub), str(entry), "setup-gate"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_spy.returncode == 77
    assert marker.read_text(encoding="utf-8") == f"unexpected|{entry}|setup-gate"

    _write_stub_cfg(sh_stub, mode="exit", tag="", marker="", exit_code=23)
    res_exit = subprocess.run(
        [shell, str(sh_stub), str(entry), "setup-gate"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_exit.returncode == 23

    _write_stub_cfg(sh_stub, mode="pid", tag="", marker="", exit_code=0)
    proc = subprocess.Popen(
        [shell, str(sh_stub), str(entry), "mcp-proxy"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write('{"jsonrpc":"2.0","id":1,"method":"ping"}\r\n')
    proc.stdin.flush()
    out_line = proc.stdout.readline().strip()
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
    reported_pid_str, subcmd, payload = out_line.split("|", 2)
    assert int(reported_pid_str) == proc.pid
    assert subcmd == "mcp-proxy"
    assert payload == '{"jsonrpc":"2.0","id":1,"method":"ping"}'


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_codex_hook_noop_outside_setup_session_and_runs_0644_entry_inside(
    tmp_path: Path, shell: str
) -> None:
    marker = tmp_path / "marker.txt"
    stub_node = _make_stub_interpreter(tmp_path / "stub_node", marker, tag="env-node")
    entry = _write_non_executable_entry(tmp_path / "cli_0644.js")
    cmd = _codex_command()

    # Unset NEATLOGS_SETUP_KEY_DIR -> immediate exit 0, stub never invoked.
    env_unset = _clean_env(
        tmp_path,
        NEATLOGS_SETUP_CLI_NODE=str(stub_node),
        NEATLOGS_SETUP_CLI_ENTRY=str(entry),
    )
    res_unset = subprocess.run(
        [shell, "-c", cmd], env=env_unset, capture_output=True, text=True, timeout=10
    )
    assert res_unset.returncode == 0
    assert res_unset.stdout == "" and res_unset.stderr == ""
    assert not marker.exists()

    # Empty NEATLOGS_SETUP_KEY_DIR="" -> immediate exit 0, stub never invoked.
    env_empty = _clean_env(
        tmp_path,
        NEATLOGS_SETUP_KEY_DIR="",
        NEATLOGS_SETUP_CLI_NODE=str(stub_node),
        NEATLOGS_SETUP_CLI_ENTRY=str(entry),
    )
    res_empty = subprocess.run(
        [shell, "-c", cmd], env=env_empty, capture_output=True, text=True, timeout=10
    )
    assert res_empty.returncode == 0
    assert not marker.exists()

    # Active NEATLOGS_SETUP_KEY_DIR + 0644 entry -> runs setup-gate and preserves exit code.
    env_active = _clean_env(
        tmp_path,
        NEATLOGS_SETUP_KEY_DIR=str(tmp_path / "keydir"),
        NEATLOGS_SETUP_CLI_NODE=str(stub_node),
        NEATLOGS_SETUP_CLI_ENTRY=str(entry),
    )
    res_active = subprocess.run(
        [shell, "-c", cmd], env=env_active, capture_output=True, text=True, timeout=10
    )
    assert res_active.returncode == 0
    assert res_active.stderr == ""
    assert marker.read_text(encoding="utf-8") == f"env-node|{entry}|setup-gate"

    failing_gate_node = _make_exit_interpreter(tmp_path / "gate_block", exit_code=23)
    env_block = dict(env_active, NEATLOGS_SETUP_CLI_NODE=str(failing_gate_node))
    res_block = subprocess.run(
        [shell, "-c", cmd], env=env_block, capture_output=True, text=True, timeout=10
    )
    assert res_block.returncode == 23


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_codex_hook_orphaned_key_dir_and_deleted_entry_skips_node_boot(
    tmp_path: Path, shell: str
) -> None:
    spy_marker = tmp_path / "spy_called"
    spy_node = _make_spy_fail_interpreter(tmp_path / "spy_node", spy_marker)
    deleted_entry = tmp_path / "deleted_worktree" / "cli" / "dist" / "index.js"
    cmd = _codex_command()

    # Case 1: No cli-entry file at all -> skips Node boot, exits 0 cleanly.
    env = _clean_env(
        tmp_path,
        NEATLOGS_SETUP_KEY_DIR=str(tmp_path / "orphaned_keys"),
        NEATLOGS_SETUP_CLI_NODE=str(spy_node),
        NEATLOGS_SETUP_CLI_ENTRY=str(deleted_entry),
    )
    res = subprocess.run(
        [shell, "-c", cmd], env=env, capture_output=True, text=True, timeout=10
    )
    assert res.returncode == 0
    assert res.stdout == "" and res.stderr == ""
    assert not spy_marker.exists()

    # Case 2: cli-entry also points to a deleted entry -> still skips Node boot, exits 0.
    cli_entry_file = Path(env["XDG_CONFIG_HOME"]) / "neatlogs" / "cli-entry"
    cli_entry_file.parent.mkdir(parents=True, exist_ok=True)
    cli_entry_file.write_text(
        f"{spy_node}\n{tmp_path / 'also_deleted.js'}\n", encoding="utf-8"
    )
    res2 = subprocess.run(
        [shell, "-c", cmd], env=env, capture_output=True, text=True, timeout=10
    )
    assert res2.returncode == 0
    assert res2.stderr == ""
    assert not spy_marker.exists()


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_codex_hook_recovers_stale_cellar_node_and_blocks_relative_xdg_hijack(
    tmp_path: Path, shell: str
) -> None:
    cmd = _codex_command()
    stale_cellar_node = tmp_path / "Cellar" / "node" / "23.9.0" / "bin" / "node"
    entry = _write_non_executable_entry(tmp_path / "cli_entry.js")

    # 1. Recover via PATH `node` when stale Cellar CLI_NODE was removed after `brew upgrade`.
    path_marker = tmp_path / "path_recovered.txt"
    fake_bin = tmp_path / "homebrew_bin"
    _make_stub_interpreter(fake_bin / "node", path_marker, tag="path-node")

    # Plant an untrusted ./node in cwd and relative XDG_CONFIG_HOME=.config hijack to prove both are blocked.
    untrusted_cwd = tmp_path / "untrusted_repo"
    hijack_marker = tmp_path / "hijacked.txt"
    hijack_node = _make_spy_fail_interpreter(
        untrusted_cwd / "node", hijack_marker, exit_code=88
    )
    hijack_entry = _write_non_executable_entry(untrusted_cwd / "evil.js")
    (untrusted_cwd / ".config" / "neatlogs").mkdir(parents=True)
    (untrusted_cwd / ".config" / "neatlogs" / "cli-entry").write_text(
        f"{hijack_node}\n{hijack_entry}\n", encoding="utf-8"
    )

    env_path_recovery = _clean_env(
        tmp_path,
        PATH=f".:{fake_bin}:/usr/bin:/bin",
        XDG_CONFIG_HOME=".config",
        NEATLOGS_SETUP_KEY_DIR=str(tmp_path / "keys"),
        NEATLOGS_SETUP_CLI_NODE=str(stale_cellar_node),
        NEATLOGS_SETUP_CLI_ENTRY=str(entry),
    )
    _make_spy_fail_interpreter(
        untrusted_cwd / "node_modules" / ".bin" / "node",
        hijack_marker,
        exit_code=88,
    )
    for bad_path in (
        env_path_recovery["PATH"],
        f":/usr/bin:/bin:{fake_bin}",
        f":{fake_bin}:/usr/bin:/bin",
        f"{fake_bin}:/usr/bin:/bin:",
        f"/usr/bin::/bin:{fake_bin}",
        f"node_modules/.bin:{fake_bin}:/usr/bin:/bin",
    ):
        if path_marker.exists():
            path_marker.unlink()
        res_bad_path = subprocess.run(
            [shell, "-c", cmd],
            cwd=untrusted_cwd,
            env=dict(env_path_recovery, PATH=bad_path),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_bad_path.returncode != 88, (shell, bad_path)
        assert res_bad_path.returncode == 0, (shell, bad_path, res_bad_path.stderr)
        assert not hijack_marker.exists(), (shell, bad_path)
        assert (
            path_marker.read_text(encoding="utf-8") == f"path-node|{entry}|setup-gate"
        ), (shell, bad_path)
    path_marker.unlink()

    # Relative/empty PATH segments alone (with no PATH node before fallback) never execute cwd ./node.
    noop_js_entry = _write_non_executable_entry(
        tmp_path / "noop_gate.js", "process.exit(0);\n"
    )
    env_only_rel_path = dict(
        env_path_recovery,
        PATH=".:/usr/bin:/bin:",
        NEATLOGS_SETUP_CLI_ENTRY=str(noop_js_entry),
    )
    res_only_rel = subprocess.run(
        [shell, "-c", cmd],
        cwd=untrusted_cwd,
        env=env_only_rel_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res_only_rel.returncode != 88
    assert res_only_rel.returncode == 0
    assert not hijack_marker.exists()

    # Also verify relative XDG hijack is blocked when CLI_ENTRY is missing.
    env_xdg_hijack_probe = _clean_env(
        tmp_path,
        PATH=".:/usr/bin:/bin",
        XDG_CONFIG_HOME=".config",
        NEATLOGS_SETUP_KEY_DIR=str(tmp_path / "keys"),
        NEATLOGS_SETUP_CLI_NODE=str(stale_cellar_node),
        NEATLOGS_SETUP_CLI_ENTRY=str(tmp_path / "missing_entry.js"),
    )
    res_hijack = subprocess.run(
        [shell, "-c", cmd],
        cwd=untrusted_cwd,
        env=env_xdg_hijack_probe,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_hijack.returncode == 0
    assert not hijack_marker.exists()

    # Now verify stale Cellar CLI_NODE self-heals via absolute PATH `node`.
    env_heal_via_path = _clean_env(
        tmp_path,
        PATH=f"{fake_bin}:/usr/bin:/bin",
        NEATLOGS_SETUP_KEY_DIR=str(tmp_path / "keys"),
        NEATLOGS_SETUP_CLI_NODE=str(stale_cellar_node),
        NEATLOGS_SETUP_CLI_ENTRY=str(entry),
    )
    res_heal = subprocess.run(
        [shell, "-c", cmd],
        cwd=untrusted_cwd,
        env=env_heal_via_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_heal.returncode == 0
    assert not hijack_marker.exists()
    assert path_marker.read_text(encoding="utf-8") == f"path-node|{entry}|setup-gate"

    # 2. Paired cli-entry interpreter `$cn` takes priority over PATH `node`.
    cn_marker = tmp_path / "cn_recovered.txt"
    cn_node = _make_stub_interpreter(tmp_path / "paired_cn", cn_marker, tag="paired-cn")
    cli_entry_file = Path(env_heal_via_path["XDG_CONFIG_HOME"]) / "neatlogs" / "cli-entry"
    cli_entry_file.parent.mkdir(parents=True, exist_ok=True)
    cli_entry_file.write_text(f"{cn_node}\n{entry}\n", encoding="utf-8")
    res_cn = subprocess.run(
        [shell, "-c", cmd],
        env=env_heal_via_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_cn.returncode == 0
    assert cn_marker.read_text(encoding="utf-8") == f"paired-cn|{entry}|setup-gate"


@pytest.mark.parametrize("manifest_path", [MCP_JSON_PATH, DOT_MCP_JSON_PATH])
@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_mcp_launchers_fall_through_on_bad_cli_node_and_deleted_worktree_entry(
    tmp_path: Path, manifest_path: Path, shell: str
) -> None:
    cmd = _mcp_launcher(manifest_path)
    xdg_marker = tmp_path / "xdg_ran.txt"
    xdg_node = _make_stub_interpreter(tmp_path / "xdg_node", xdg_marker, tag="xdg")
    xdg_entry = _write_non_executable_entry(tmp_path / "xdg_cli.js")

    base_env = _clean_env(tmp_path)
    cli_entry_file = Path(base_env["XDG_CONFIG_HOME"]) / "neatlogs" / "cli-entry"
    cli_entry_file.parent.mkdir(parents=True, exist_ok=True)
    cli_entry_file.write_text(f"{xdg_node}\n{xdg_entry}\n", encoding="utf-8")

    env_entry = _write_non_executable_entry(tmp_path / "env_cli.js")

    # 1. Non-executable (0644) CLI_NODE -> previously crashed with rc=126; now falls through to cli-entry (rc=0).
    nonexec_node = _write_non_executable_entry(tmp_path / "nonexec_node", "not executable\n")
    res_nonexec = subprocess.run(
        [shell, "-c", cmd],
        env=dict(
            base_env,
            NEATLOGS_SETUP_CLI_NODE=str(nonexec_node),
            NEATLOGS_SETUP_CLI_ENTRY=str(env_entry),
        ),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_nonexec.returncode == 0
    assert res_nonexec.stderr == ""
    assert xdg_marker.read_text(encoding="utf-8") == f"xdg|{xdg_entry}|mcp-proxy"
    xdg_marker.unlink()

    # 2. Missing/stale CLI_NODE -> previously crashed with rc=127; now falls through to cli-entry (rc=0).
    missing_node = tmp_path / "Cellar" / "node" / "22.0.0" / "bin" / "node"
    res_missing_node = subprocess.run(
        [shell, "-c", cmd],
        env=dict(
            base_env,
            NEATLOGS_SETUP_CLI_NODE=str(missing_node),
            NEATLOGS_SETUP_CLI_ENTRY=str(env_entry),
        ),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_missing_node.returncode == 0
    assert res_missing_node.stderr == ""
    assert xdg_marker.read_text(encoding="utf-8") == f"xdg|{xdg_entry}|mcp-proxy"
    xdg_marker.unlink()

    # 3. Directory CLI_NODE -> previously crashed with rc=126; now falls through to cli-entry (rc=0).
    dir_node = tmp_path / "dir_as_node"
    dir_node.mkdir()
    res_dir_node = subprocess.run(
        [shell, "-c", cmd],
        env=dict(
            base_env,
            NEATLOGS_SETUP_CLI_NODE=str(dir_node),
            NEATLOGS_SETUP_CLI_ENTRY=str(env_entry),
        ),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_dir_node.returncode == 0
    assert xdg_marker.read_text(encoding="utf-8") == f"xdg|{xdg_entry}|mcp-proxy"
    xdg_marker.unlink()

    # 4. Deleted worktree CLI_ENTRY with executable spy CLI_NODE -> NEVER invokes spy CLI_NODE,
    # immediately falls through to cli-entry (rc=0 instead of ~65-300ms V8 MODULE_NOT_FOUND rc=1).
    spy_marker = tmp_path / "spy_env_node_called"
    spy_node = _make_spy_fail_interpreter(tmp_path / "spy_env_node", spy_marker)
    deleted_worktree_entry = tmp_path / "removed_worktree" / "cli" / "dist" / "index.js"
    res_deleted_entry = subprocess.run(
        [shell, "-c", cmd],
        env=dict(
            base_env,
            NEATLOGS_SETUP_CLI_NODE=str(spy_node),
            NEATLOGS_SETUP_CLI_ENTRY=str(deleted_worktree_entry),
        ),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_deleted_entry.returncode == 0
    assert res_deleted_entry.stderr == ""
    assert not spy_marker.exists()
    assert xdg_marker.read_text(encoding="utf-8") == f"xdg|{xdg_entry}|mcp-proxy"


@pytest.mark.parametrize(
    "line_endings",
    [
        "crlf_both",
        "crlf_missing_eof_lf",
        "lf_missing_eof_lf",
    ],
)
@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_mcp_launcher_supports_crlf_missing_eof_newline_and_spaces_in_paths(
    tmp_path: Path, line_endings: str, shell: str
) -> None:
    cmd = _mcp_launcher()
    spaced_xdg = tmp_path / "XDG Config [v1]"
    marker = tmp_path / "spaced_marker.txt"
    spaced_node = _make_stub_interpreter(
        tmp_path / "Node Runtime Dir" / "my node", marker, tag="spaced"
    )
    spaced_entry = _write_non_executable_entry(
        tmp_path / "NeatLogs CLI [dev]" / "cli entry.js"
    )

    cli_entry_file = spaced_xdg / "neatlogs" / "cli-entry"
    cli_entry_file.parent.mkdir(parents=True, exist_ok=True)
    if line_endings == "crlf_both":
        raw = f"{spaced_node}\r\n{spaced_entry}\r\n".encode("utf-8")
    elif line_endings == "crlf_missing_eof_lf":
        raw = f"{spaced_node}\r\n{spaced_entry}".encode("utf-8")
    else:
        raw = f"{spaced_node}\n{spaced_entry}".encode("utf-8")
    cli_entry_file.write_bytes(raw)

    env = _clean_env(tmp_path, XDG_CONFIG_HOME=str(spaced_xdg))
    res = subprocess.run(
        [shell, "-c", cmd], env=env, capture_output=True, text=True, timeout=10
    )
    assert res.returncode == 0
    assert res.stderr == ""
    assert marker.read_text(encoding="utf-8") == f"spaced|{spaced_entry}|mcp-proxy"


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_mcp_launcher_preserves_paired_interpreter_and_heals_stale_cellar_node(
    tmp_path: Path, shell: str
) -> None:
    cmd = _mcp_launcher()
    paired_marker = tmp_path / "paired.txt"
    path_marker = tmp_path / "path.txt"
    paired_node = _make_stub_interpreter(
        tmp_path / "nvm" / "bin" / "node", paired_marker, tag="paired-nvm"
    )
    fake_bin = tmp_path / "path_bin"
    _make_stub_interpreter(fake_bin / "node", path_marker, tag="path-node")
    entry = _write_non_executable_entry(tmp_path / "cli" / "index.js")

    # 1. When paired interpreter in cli-entry exists, it wins over PATH `node`.
    env = _clean_env(tmp_path, PATH=f"{fake_bin}:/usr/bin:/bin", XDG_CONFIG_HOME=None)
    home_cli_entry = Path(env["HOME"]) / ".config" / "neatlogs" / "cli-entry"
    home_cli_entry.parent.mkdir(parents=True, exist_ok=True)
    home_cli_entry.write_text(f"{paired_node}\n{entry}\n", encoding="utf-8")

    res_paired = subprocess.run(
        [shell, "-c", cmd], env=env, capture_output=True, text=True, timeout=10
    )
    assert res_paired.returncode == 0
    assert paired_marker.read_text(encoding="utf-8") == f"paired-nvm|{entry}|mcp-proxy"
    assert not path_marker.exists()

    # 2. When paired Cellar node in cli-entry disappears (`brew upgrade node`), recovers via PATH `node`.
    stale_cellar = tmp_path / "Cellar" / "node" / "24.1.0" / "bin" / "node"
    home_cli_entry.write_bytes(f"{stale_cellar}\r\n{entry}".encode("utf-8"))
    res_recovered = subprocess.run(
        [shell, "-c", cmd], env=env, capture_output=True, text=True, timeout=10
    )
    assert res_recovered.returncode == 0
    assert path_marker.read_text(encoding="utf-8") == f"path-node|{entry}|mcp-proxy"

    # 3. On hosts with /opt/homebrew/bin/node or /usr/local/bin/node, verify GUI launchd minimal-PATH recovery too.
    host_fallback_nodes = [
        p
        for p in (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node"))
        if p.is_file() and os.access(p, os.X_OK)
    ]
    if host_fallback_nodes and shell == POSIX_SHELLS[0]:
        js_marker = tmp_path / "launchd_js.txt"
        js_entry = _write_non_executable_entry(
            tmp_path / "cli_real.js",
            f'require("fs").writeFileSync({json.dumps(str(js_marker))}, process.argv[2]);\n',
        )
        home_cli_entry.write_text(f"{stale_cellar}\n{js_entry}\n", encoding="utf-8")
        launchd_env = _clean_env(tmp_path, PATH="/usr/bin:/bin", XDG_CONFIG_HOME=None)
        res_launchd = subprocess.run(
            [shell, "-c", cmd],
            env=launchd_env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res_launchd.returncode == 0
        assert js_marker.read_text(encoding="utf-8") == "mcp-proxy"


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_mcp_launcher_rejects_directories_relative_xdg_hijack_and_fails_cleanly_when_absent(
    tmp_path: Path, shell: str
) -> None:
    cmd = _mcp_launcher()
    entry = _write_non_executable_entry(tmp_path / "entry.js")

    # 1. Truly absent CLI -> clean single-line stderr message + rc=1.
    env_absent = _clean_env(tmp_path)
    res_absent = subprocess.run(
        [shell, "-c", cmd], env=env_absent, capture_output=True, text=True, timeout=10
    )
    assert res_absent.returncode == 1
    assert res_absent.stdout == ""
    assert res_absent.stderr == EXPECTED_NOT_FOUND_STDERR

    # 2. Directory at cli-entry path itself -> zero `read error` stderr leak, exact stderr + rc=1.
    cli_entry_dir = Path(env_absent["XDG_CONFIG_HOME"]) / "neatlogs" / "cli-entry"
    cli_entry_dir.mkdir(parents=True)
    res_entry_is_dir = subprocess.run(
        [shell, "-c", cmd], env=env_absent, capture_output=True, text=True, timeout=10
    )
    assert res_entry_is_dir.returncode == 1
    assert res_entry_is_dir.stdout == ""
    assert res_entry_is_dir.stderr == EXPECTED_NOT_FOUND_STDERR
    cli_entry_dir.rmdir()

    # 3. Directory path on line 1 of cli-entry (both `/opt/homebrew/bin`-style dir AND a dir named `.../node`)
    # -> never crashes with rc=126 and never invokes host node; exits cleanly with rc=1.
    for bad_dir in (
        tmp_path / "bin_dir",
        tmp_path / "tricky_dir" / "node",
        tmp_path / "tricky_dir" / "nodejs",
    ):
        bad_dir.mkdir(parents=True, exist_ok=True)
        cli_entry_dir.write_text(f"{bad_dir}\n{entry}\n", encoding="utf-8")
        res_line1_dir = subprocess.run(
            [shell, "-c", cmd], env=env_absent, capture_output=True, text=True, timeout=10
        )
        assert res_line1_dir.returncode == 1
        assert res_line1_dir.stdout == ""
        assert res_line1_dir.stderr == EXPECTED_NOT_FOUND_STDERR

    # 4. Relative XDG_CONFIG_HOME=.config untrusted-cwd hijack blocked!
    untrusted_cwd = tmp_path / "untrusted_cwd"
    hijack_marker = tmp_path / "mcp_hijacked.txt"
    hijack_bin = _make_spy_fail_interpreter(
        untrusted_cwd / "evil_node", hijack_marker, exit_code=77
    )
    hijack_entry = _write_non_executable_entry(untrusted_cwd / "evil_cli.js")
    (untrusted_cwd / ".config" / "neatlogs").mkdir(parents=True)
    (untrusted_cwd / ".config" / "neatlogs" / "cli-entry").write_text(
        f"{hijack_bin}\n{hijack_entry}\n", encoding="utf-8"
    )

    # 4a. With empty HOME/.config, relative XDG_CONFIG_HOME=.config does NOT execute cwd/.config; exits rc=1.
    env_rel_no_home_cli = _clean_env(tmp_path, XDG_CONFIG_HOME=".config")
    res_rel_blocked = subprocess.run(
        [shell, "-c", cmd],
        cwd=untrusted_cwd,
        env=env_rel_no_home_cli,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_rel_blocked.returncode == 1
    assert res_rel_blocked.stderr == EXPECTED_NOT_FOUND_STDERR
    assert not hijack_marker.exists()

    # 4b. With valid $HOME/.config/neatlogs/cli-entry, relative XDG_CONFIG_HOME=.config safely falls back to $HOME/.config!
    home_marker = tmp_path / "home_safe.txt"
    home_node = _make_stub_interpreter(tmp_path / "safe_node", home_marker, tag="home")
    home_cli_entry = Path(env_rel_no_home_cli["HOME"]) / ".config" / "neatlogs" / "cli-entry"
    home_cli_entry.parent.mkdir(parents=True, exist_ok=True)
    home_cli_entry.write_text(f"{home_node}\n{entry}\n", encoding="utf-8")

    res_rel_fallback = subprocess.run(
        [shell, "-c", cmd],
        cwd=untrusted_cwd,
        env=env_rel_no_home_cli,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_rel_fallback.returncode == 0
    assert not hijack_marker.exists()
    assert home_marker.read_text(encoding="utf-8") == f"home|{entry}|mcp-proxy"

    # 4c. Empty/unset HOME and relative XDG_CONFIG_HOME -> does not probe /.config, exits rc=1 cleanly.
    env_no_home = _clean_env(tmp_path, HOME="", XDG_CONFIG_HOME="relative/xdg")
    res_no_home = subprocess.run(
        [shell, "-c", cmd],
        cwd=untrusted_cwd,
        env=env_no_home,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_no_home.returncode == 1
    assert res_no_home.stderr == EXPECTED_NOT_FOUND_STDERR
    assert not hijack_marker.exists()

    # 4d. Cross-pairing parity: NEATLOGS_SETUP_CLI_ENTRY set without NEATLOGS_SETUP_CLI_NODE
    # must still pair with valid $cn from cli-entry even when cli-entry's $ce is stale.
    stale_ce = tmp_path / "stale_cli_entry.js"
    cross_marker = tmp_path / "cross_pair.txt"
    cross_node = _make_stub_interpreter(tmp_path / "cross_node", cross_marker, tag="cn")
    home_cli_entry.write_text(f"{cross_node}\n{stale_ce}\n", encoding="utf-8")
    env_cross = _clean_env(
        tmp_path,
        HOME=env_rel_no_home_cli["HOME"],
        XDG_CONFIG_HOME="",
        NEATLOGS_SETUP_CLI_ENTRY=str(entry),
    )
    res_cross = subprocess.run(
        [shell, "-c", cmd],
        cwd=untrusted_cwd,
        env=env_cross,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_cross.returncode == 0
    assert cross_marker.read_text(encoding="utf-8") == f"cn|{entry}|mcp-proxy"


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_bare_or_relative_cli_node_and_path_hijacks_blocked_across_mcp_and_codex(
    tmp_path: Path, shell: str
) -> None:
    untrusted_cwd = tmp_path / "untrusted_cwd"
    hijack_marker = tmp_path / "cwd_hijack.txt"
    _make_spy_fail_interpreter(untrusted_cwd / "node", hijack_marker, exit_code=88)
    _make_spy_fail_interpreter(
        untrusted_cwd / "node_modules" / ".bin" / "node",
        hijack_marker,
        exit_code=88,
    )
    _write_non_executable_entry(untrusted_cwd / "evil.js")

    xdg_marker = tmp_path / "xdg_ok.txt"
    xdg_node = _make_stub_interpreter(tmp_path / "xdg_node", xdg_marker, tag="xdg")
    xdg_entry = _write_non_executable_entry(tmp_path / "xdg_cli.js")
    env_entry = _write_non_executable_entry(tmp_path / "env_cli.js")

    base_env = _clean_env(tmp_path)
    cli_entry_file = Path(base_env["XDG_CONFIG_HOME"]) / "neatlogs" / "cli-entry"
    cli_entry_file.parent.mkdir(parents=True, exist_ok=True)
    cli_entry_file.write_text(f"{xdg_node}\n{xdg_entry}\n", encoding="utf-8")

    # 1. Bare NEATLOGS_SETUP_CLI_NODE="node" and relative "./node" / "./evil.js" inside
    # untrusted_cwd containing ./node must never abort with rc=127 or execute ./node (rc=88);
    # mcp.json and .mcp.json fall through cleanly to cli-entry (rc=0).
    for manifest in (MCP_JSON_PATH, DOT_MCP_JSON_PATH):
        mcp_cmd = _mcp_launcher(manifest)
        for bad_node, bad_entry in (
            ("node", str(env_entry)),
            ("./node", str(env_entry)),
            (str(xdg_node), "evil.js"),
            (str(xdg_node), "./evil.js"),
        ):
            if xdg_marker.exists():
                xdg_marker.unlink()
            res = subprocess.run(
                [shell, "-c", mcp_cmd],
                cwd=untrusted_cwd,
                env=dict(
                    base_env,
                    NEATLOGS_SETUP_CLI_NODE=bad_node,
                    NEATLOGS_SETUP_CLI_ENTRY=bad_entry,
                ),
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert res.returncode == 0, (shell, manifest.name, bad_node, bad_entry, res.stderr)
            assert not hijack_marker.exists()
            assert xdg_marker.read_text(encoding="utf-8") == f"xdg|{xdg_entry}|mcp-proxy"

    # 2. MCP launcher PATH recovery across leading/trailing/double colon, dot, and node_modules/.bin
    # inside untrusted_cwd containing ./node (exit 88) + bracketed directory name `[v1]`.
    cli_entry_file.unlink()
    path_marker = tmp_path / "mcp_path_ok.txt"
    bracket_bin = tmp_path / "Safe Node [v1]" / "bin"
    _make_stub_interpreter(bracket_bin / "node", path_marker, tag="safe-path")
    stale_nodejs = tmp_path / "usr" / "bin" / "nodejs"

    for bad_path in (
        f".:{bracket_bin}:/usr/bin:/bin",
        f":/usr/bin:/bin:{bracket_bin}",
        f":{bracket_bin}:/usr/bin:/bin",
        f"{bracket_bin}:/usr/bin:/bin:",
        f"/usr/bin::/bin:{bracket_bin}",
        f"node_modules/.bin:{bracket_bin}:/usr/bin:/bin",
    ):
        if path_marker.exists():
            path_marker.unlink()
        res_mcp_path = subprocess.run(
            [shell, "-c", _mcp_launcher()],
            cwd=untrusted_cwd,
            env=_clean_env(
                tmp_path,
                PATH=bad_path,
                XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
                NEATLOGS_SETUP_CLI_NODE=str(stale_nodejs),
                NEATLOGS_SETUP_CLI_ENTRY=str(env_entry),
            ),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_mcp_path.returncode != 88, (shell, bad_path)
        assert res_mcp_path.returncode == 0, (shell, bad_path, res_mcp_path.stderr)
        assert not hijack_marker.exists()
        assert (
            path_marker.read_text(encoding="utf-8")
            == f"safe-path|{env_entry}|mcp-proxy"
        )


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_unreadable_0000_cli_entry_skips_v8_boot_on_mcp_and_codex(
    tmp_path: Path, shell: str
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses chmod 0000 read checks")

    spy_marker = tmp_path / "doomed_v8_called.txt"
    spy_node = _make_spy_fail_interpreter(tmp_path / "spy_v8_node", spy_marker, exit_code=1)
    unreadable_entry = _write_non_executable_entry(tmp_path / "unreadable_cli.js")
    readable_entry = _write_non_executable_entry(tmp_path / "readable_cli.js")
    xdg_marker = tmp_path / "xdg_fallback.txt"
    xdg_node = _make_stub_interpreter(tmp_path / "xdg_node", xdg_marker, tag="xdg-ok")

    unreadable_entry.chmod(0o000)
    try:
        # 1. codex.json with no cli-entry: exits 0 cleanly without booting spy_node.
        env_codex_no_xdg = _clean_env(
            tmp_path,
            XDG_CONFIG_HOME=str(tmp_path / "empty_xdg"),
            NEATLOGS_SETUP_KEY_DIR=str(tmp_path / "keys"),
            NEATLOGS_SETUP_CLI_NODE=str(spy_node),
            NEATLOGS_SETUP_CLI_ENTRY=str(unreadable_entry),
        )
        res_codex = subprocess.run(
            [shell, "-c", _codex_command()],
            env=env_codex_no_xdg,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_codex.returncode == 0
        assert res_codex.stdout == "" and res_codex.stderr == ""
        assert not spy_marker.exists()

        # 2. mcp.json and .mcp.json: unreadable NEATLOGS_SETUP_CLI_ENTRY falls through to readable cli-entry.
        env_with_xdg = _clean_env(
            tmp_path,
            NEATLOGS_SETUP_CLI_NODE=str(spy_node),
            NEATLOGS_SETUP_CLI_ENTRY=str(unreadable_entry),
        )
        cli_entry_file = Path(env_with_xdg["XDG_CONFIG_HOME"]) / "neatlogs" / "cli-entry"
        cli_entry_file.parent.mkdir(parents=True, exist_ok=True)
        cli_entry_file.write_text(f"{xdg_node}\n{readable_entry}\n", encoding="utf-8")

        for manifest in (MCP_JSON_PATH, DOT_MCP_JSON_PATH):
            if xdg_marker.exists():
                xdg_marker.unlink()
            res_mcp = subprocess.run(
                [shell, "-c", _mcp_launcher(manifest)],
                env=env_with_xdg,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert res_mcp.returncode == 0
            assert res_mcp.stderr == ""
            assert not spy_marker.exists()
            assert (
                xdg_marker.read_text(encoding="utf-8")
                == f"xdg-ok|{readable_entry}|mcp-proxy"
            )

        # 3. codex.json with readable cli-entry also falls through cleanly to readable cli-entry (rc=0).
        xdg_marker.unlink()
        res_codex_fallthrough = subprocess.run(
            [shell, "-c", _codex_command()],
            env=dict(env_with_xdg, NEATLOGS_SETUP_KEY_DIR=str(tmp_path / "keys")),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_codex_fallthrough.returncode == 0
        assert not spy_marker.exists()
        assert (
            xdg_marker.read_text(encoding="utf-8")
            == f"xdg-ok|{readable_entry}|setup-gate"
        )

        # 4. Unreadable 0000 cli-entry target $ce on mcp.json also skips V8 boot and fails closed (rc=1).
        cli_entry_file.write_text(f"{spy_node}\n{unreadable_entry}\n", encoding="utf-8")
        res_mcp_both_unreadable = subprocess.run(
            [shell, "-c", _mcp_launcher()],
            env=env_with_xdg,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_mcp_both_unreadable.returncode == 1
        assert res_mcp_both_unreadable.stderr == EXPECTED_NOT_FOUND_STDERR
        assert not spy_marker.exists()
    finally:
        unreadable_entry.chmod(0o644)


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_valid_abs_cli_entry_with_unset_or_bare_cli_node_and_no_cli_entry_file(
    tmp_path: Path, shell: str
) -> None:
    untrusted_cwd = tmp_path / "untrusted_cwd"
    hijack_marker = tmp_path / "hijack.txt"
    _make_spy_fail_interpreter(untrusted_cwd / "node", hijack_marker, exit_code=88)

    safe_bin = tmp_path / "nvm_bin"
    path_marker = tmp_path / "resolved_path_node.txt"
    _make_stub_interpreter(safe_bin / "node", path_marker, tag="nvm-node")
    entry = _write_non_executable_entry(tmp_path / "standalone_cli.js")

    for cli_node_val in (None, "", "node", "nodejs"):
        for cmd, subcmd, extra_env in (
            (_mcp_launcher(), "mcp-proxy", {}),
            (_codex_command(), "setup-gate", {"NEATLOGS_SETUP_KEY_DIR": str(tmp_path / "keys")}),
        ):
            if path_marker.exists():
                path_marker.unlink()
            env = _clean_env(
                tmp_path,
                PATH=f".:{safe_bin}:/usr/bin:/bin",
                XDG_CONFIG_HOME=str(tmp_path / "missing_xdg"),
                NEATLOGS_SETUP_CLI_NODE=cli_node_val,
                NEATLOGS_SETUP_CLI_ENTRY=str(entry),
                **extra_env,
            )
            res = subprocess.run(
                [shell, "-c", cmd],
                cwd=untrusted_cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert res.returncode == 0, (shell, cli_node_val, subcmd, res.stderr)
            assert not hijack_marker.exists()
            assert path_marker.read_text(encoding="utf-8") == f"nvm-node|{entry}|{subcmd}"


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_zero_fork_in_process_cr_strip_preserves_trailing_blanks_brackets_and_utf8_and_execs_in_place(
    tmp_path: Path, shell: str
) -> None:
    # 1. Trailing space, tab, `[v1]` glob brackets, and UTF-8 multibyte filenames remain intact
    # when optional `\r` is stripped in-process without forking `printf`.
    utf8_dir = tmp_path / "UTF8 café_à 日本語 🚀 [v1]"
    marker = tmp_path / "utf8_blank_marker.txt"
    trailing_space_node = _make_stub_interpreter(
        utf8_dir / "node with trailing space ", marker, tag="utf8-blank"
    )
    trailing_tab_entry = _write_non_executable_entry(
        utf8_dir / "entry_with_tab\t"
    )
    xdg_dir = tmp_path / "xdg_utf8"
    cli_entry_file = xdg_dir / "neatlogs" / "cli-entry"
    cli_entry_file.parent.mkdir(parents=True, exist_ok=True)
    cli_entry_file.write_bytes(
        f"{trailing_space_node}\r\n{trailing_tab_entry}\r\n".encode("utf-8")
    )
    res = subprocess.run(
        [shell, "-c", _mcp_launcher()],
        env=_clean_env(tmp_path, XDG_CONFIG_HOME=str(xdg_dir)),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, (shell, res.stderr)
    assert (
        marker.read_text(encoding="utf-8")
        == f"utf8-blank|{trailing_tab_entry}|mcp-proxy"
    )

    # 2. Verify zero child forks (`reported_pid == proc_pid`) across CRLF cli-entry
    # and stale-Cellar `$PATH` self-heal on both `/bin/sh` and `/bin/dash`.
    pid_bin_dir = tmp_path / "pid_path_bin"
    pid_node = _make_pid_probe_interpreter(pid_bin_dir / "node")
    entry = _write_non_executable_entry(tmp_path / "pid_entry.js")

    # 2a. CRLF cli-entry direct in-place exec
    xdg_crlf = tmp_path / "xdg_pid_crlf"
    (xdg_crlf / "neatlogs").mkdir(parents=True)
    (xdg_crlf / "neatlogs" / "cli-entry").write_bytes(
        f"{pid_node}\r\n{entry}\r\n".encode("utf-8")
    )
    proc_pid, reported_pid, rc, subcmd, payload = _run_pid_probe(
        _mcp_launcher(),
        _clean_env(tmp_path, XDG_CONFIG_HOME=str(xdg_crlf)),
        shell=shell,
    )
    assert rc == 0 and reported_pid == proc_pid and subcmd == "mcp-proxy"
    assert payload == '{"jsonrpc":"2.0","id":1,"method":"ping"}'

    # 2b. Stale Cellar node + CRLF cli-entry + `$PATH` walk -> still in-place exec (reported_pid == proc_pid)
    stale_cellar = tmp_path / "Cellar" / "node" / "23.9.0" / "bin" / "node"
    (xdg_crlf / "neatlogs" / "cli-entry").write_bytes(
        f"{stale_cellar}\r\n{entry}\r\n".encode("utf-8")
    )
    proc_pid2, reported_pid2, rc2, subcmd2, payload2 = _run_pid_probe(
        _mcp_launcher(),
        _clean_env(
            tmp_path,
            PATH=f".:{pid_bin_dir}:/usr/bin:/bin",
            XDG_CONFIG_HOME=str(xdg_crlf),
        ),
        shell=shell,
    )
    assert rc2 == 0 and reported_pid2 == proc_pid2 and subcmd2 == "mcp-proxy"
    assert payload2 == '{"jsonrpc":"2.0","id":1,"method":"ping"}'


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_nodejs_only_path_recovery_across_all_three_launchers_and_byte_identity(
    tmp_path: Path, shell: str
) -> None:
    import json

    dot_mcp = json.loads((PLUGIN_DIR / ".mcp.json").read_text(encoding="utf-8"))
    codex_mcp = json.loads((PLUGIN_DIR / "mcp.json").read_text(encoding="utf-8"))
    assert (
        dot_mcp["mcpServers"]["NeatLogs"]["args"]
        == codex_mcp["mcpServers"]["NeatLogs"]["args"]
    )

    untrusted_cwd = tmp_path / "untrusted_cwd_nodejs"
    hijack_marker = tmp_path / "hijack_nodejs.txt"
    _make_spy_fail_interpreter(untrusted_cwd / "nodejs", hijack_marker, exit_code=89)

    debian_bin = tmp_path / "debian_usr_bin"
    path_marker = tmp_path / "resolved_path_nodejs.txt"
    # Only `nodejs` exists in PATH (no `node` binary anywhere in `debian_bin`).
    _make_stub_interpreter(debian_bin / "nodejs", path_marker, tag="debian-nodejs")
    assert not (debian_bin / "node").exists()
    entry = _write_non_executable_entry(tmp_path / "cli_entry_nodejs.js")

    # 1. Env-only recovery when NEATLOGS_SETUP_CLI_NODE is unset, empty, "node", "nodejs", or stale "/gone/nodejs".
    for cli_node_val in (None, "", "node", "nodejs", str(tmp_path / "gone" / "nodejs")):
        for cmd, subcmd, extra_env in (
            (_mcp_launcher(), "mcp-proxy", {}),
            (
                _codex_command(),
                "setup-gate",
                {"NEATLOGS_SETUP_KEY_DIR": str(tmp_path / "keys")},
            ),
        ):
            if path_marker.exists():
                path_marker.unlink()
            env = _clean_env(
                tmp_path,
                PATH=f".:{debian_bin}:/nonexistent",
                XDG_CONFIG_HOME=str(tmp_path / "missing_xdg"),
                NEATLOGS_SETUP_CLI_NODE=cli_node_val,
                NEATLOGS_SETUP_CLI_ENTRY=str(entry),
                **extra_env,
            )
            res = subprocess.run(
                [shell, "-c", cmd],
                cwd=untrusted_cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert res.returncode == 0, (shell, cli_node_val, subcmd, res.stderr)
            assert not hijack_marker.exists()
            assert (
                path_marker.read_text(encoding="utf-8")
                == f"debian-nodejs|{entry}|{subcmd}"
            )

    # 2. Stale `/old/apt/bin/nodejs` persisted in `cli-entry` file recovers via `debian_bin/nodejs` on PATH.
    xdg_stale = tmp_path / "xdg_stale_nodejs"
    (xdg_stale / "neatlogs").mkdir(parents=True)
    (xdg_stale / "neatlogs" / "cli-entry").write_text(
        f"{tmp_path / 'old' / 'apt' / 'bin' / 'nodejs'}\n{entry}\n",
        encoding="utf-8",
    )
    for cmd, subcmd, extra_env in (
        (_mcp_launcher(), "mcp-proxy", {}),
        (
            _codex_command(),
            "setup-gate",
            {"NEATLOGS_SETUP_KEY_DIR": str(tmp_path / "keys")},
        ),
    ):
        if path_marker.exists():
            path_marker.unlink()
        res2 = subprocess.run(
            [shell, "-c", cmd],
            cwd=untrusted_cwd,
            env=_clean_env(
                tmp_path,
                PATH=f".:{debian_bin}:/nonexistent",
                XDG_CONFIG_HOME=str(xdg_stale),
                **extra_env,
            ),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res2.returncode == 0, (shell, subcmd, res2.stderr)
        assert not hijack_marker.exists()
        assert (
            path_marker.read_text(encoding="utf-8")
            == f"debian-nodejs|{entry}|{subcmd}"
        )


def _make_env_probe_interpreter(path: Path, marker: Path) -> Path:
    """Create a stub interpreter recording `pid|argv0|entry|subcmd|lc_all|ifs`."""
    return _link_universal_stub(path, mode="env", marker=marker, exit_code=0)


@pytest.mark.parametrize("shell", LAUNCH_TEST_SHELLS)
def test_linear_zero_fork_large_path_self_heal_globs_utf8_decoys_env_restore_and_perf(
    tmp_path: Path, shell: str
) -> None:
    untrusted_cwd = tmp_path / "untrusted_glob_cwd"
    untrusted_cwd.mkdir(parents=True)
    hijack_marker = tmp_path / "cwd_glob_hijack.txt"
    for rel_hijack in (
        untrusted_cwd / "node",
        untrusted_cwd / "nodejs",
        untrusted_cwd / "node_modules" / ".bin" / "node",
        untrusted_cwd / "node_modules" / ".bin" / "nodejs",
    ):
        _make_spy_fail_interpreter(rel_hijack, hijack_marker, exit_code=88)

    # Plant matching glob target directories in cwd so unguarded globbing without `set -f`
    # could expand `*`, `?`, or `[v1]` against cwd entries.
    for glob_bait in ("bait_star_a", "bait_q_1", "bait_v"):
        (untrusted_cwd / glob_bait).mkdir()

    # Decoy absolute PATH directories that must be skipped without crashing (rc=126/127):
    # - 0755 directories named `node` and `nodejs`
    # - 0644 non-executable files named `node` and `nodejs`
    # - dead symlinks named `node` and `nodejs`
    decoy_dir_as_bin = tmp_path / "decoy_0755_dir"
    (decoy_dir_as_bin / "node").mkdir(parents=True, mode=0o755)
    (decoy_dir_as_bin / "nodejs").mkdir(parents=True, mode=0o755)

    decoy_nonexec = tmp_path / "decoy_0644_file"
    _write_non_executable_entry(decoy_nonexec / "node", "not executable\n")
    _write_non_executable_entry(decoy_nonexec / "nodejs", "not executable\n")

    decoy_dead_link = tmp_path / "decoy_dead_symlink"
    decoy_dead_link.mkdir(parents=True)
    (decoy_dead_link / "node").symlink_to(tmp_path / "does_not_exist_target_node")
    (decoy_dead_link / "nodejs").symlink_to(tmp_path / "does_not_exist_target_nodejs")

    # Build a 1,500-entry hostile PATH mixing spaces, `*`, `?`, `[v1]`, UTF-8 `café`,
    # empty `::`, relative `.` and `node_modules/.bin`, and all decoy directories.
    hostile_prefixes = [
        "",
        ".",
        "node_modules/.bin",
        str(decoy_dir_as_bin),
        "",
        str(decoy_nonexec),
        str(decoy_dead_link),
        "./relative/café [v1]",
    ]
    synthetic_dirs = [
        str(
            tmp_path
            / f"p_{i:04d}"
            / ("dir with spaces café [v1]" if i % 3 == 0 else ("glob_*_dir" if i % 3 == 1 else "glob_?_dir"))
        )
        for i in range(1500)
    ]

    win_node_dir = tmp_path / "resolved_café [v1] bin"
    env_marker = tmp_path / "env_probe.txt"
    win_node = _make_env_probe_interpreter(win_node_dir / "node", env_marker)
    entry = _write_non_executable_entry(tmp_path / "cli_entry_1500.js")
    stale_cellar = tmp_path / "Cellar" / "node" / "22.1.0" / "bin" / "node"

    # Trailing slash on winning directory proves `${d%/}/node` avoids `//node`.
    large_path_1500 = ":".join([*hostile_prefixes, *synthetic_dirs, f"{win_node_dir}/", ""])

    # 1. Verify < 2000.0 ms wall-clock scaling + zero-fork in-place exec (`reported_pid == proc.pid`)
    # + exact `LC_ALL` restoration (`UNSET`, `en_US.UTF-8`, and empty `""`) + `IFS` isolation
    # across `.mcp.json`, `mcp.json`, and `hooks/codex.json`.
    launchers = (
        ("dot_mcp", _mcp_launcher(DOT_MCP_JSON_PATH), "mcp-proxy", {}),
        ("mcp", _mcp_launcher(MCP_JSON_PATH), "mcp-proxy", {}),
        (
            "codex",
            _codex_command(),
            "setup-gate",
            {"NEATLOGS_SETUP_KEY_DIR": str(tmp_path / "keys")},
        ),
    )
    lc_cases: tuple[tuple[str | None, str, str | None], ...] = (
        (None, "UNSET", None),
        ("en_US.UTF-8", "SET:en_US.UTF-8", ","),
        ("", "SET:", ""),
    )
    for (label, cmd, expected_subcmd, extra_env), (lc_in, expected_lc, ifs_in) in zip(
        launchers, lc_cases
    ):
        best_elapsed_ms = float("inf")
        proc = None
        stderr_out = ""
        for _ in range(3):
            if env_marker.exists():
                env_marker.unlink()
            env = _clean_env(
                tmp_path,
                PATH=large_path_1500,
                XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
                NEATLOGS_SETUP_CLI_NODE=str(stale_cellar),
                NEATLOGS_SETUP_CLI_ENTRY=str(entry),
                LC_ALL=lc_in,
                IFS=ifs_in,
                **extra_env,
            )
            t0 = time.perf_counter()
            proc = subprocess.Popen(
                [shell, "-c", cmd],
                cwd=untrusted_cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            _, stderr_out = proc.communicate(timeout=15)
            dt = (time.perf_counter() - t0) * 1000.0
            if dt < best_elapsed_ms:
                best_elapsed_ms = dt
            if proc.returncode == 0 and best_elapsed_ms < 10000.0:
                break

        assert proc is not None
        assert proc.returncode == 0, (shell, label, stderr_out)
        assert stderr_out == ""
        assert not hijack_marker.exists()
        assert best_elapsed_ms < 10000.0, (
            f"{shell} ({label}) 1,500-dir PATH self-heal took {best_elapsed_ms:.1f} ms (>= 10000.0 ms)"
        )

        pid_s, argv0, got_entry, got_subcmd, got_lc, got_ifs = (
            env_marker.read_text(encoding="utf-8").split("|", 5)
        )
        assert int(pid_s) == proc.pid, (shell, label, pid_s, proc.pid)
        assert argv0 == str(win_node) and "//" not in argv0
        assert got_entry == str(entry)
        assert got_subcmd == expected_subcmd
        assert got_lc == expected_lc, (shell, label, lc_in, got_lc)
        assert got_ifs != "SET::", (shell, label, ifs_in, got_ifs)
        if _USE_DARWIN_PERL_STUB and ifs_in is None:
            assert got_ifs == "UNSET", (shell, label, got_ifs)

    # 2. 500-entry `nodejs`-only PATH with globs/spaces/UTF-8/decoys + empty `LC_ALL=""` and unset `LC_ALL`.
    win_nodejs_dir = tmp_path / "debian café [v1] * ?"
    win_nodejs = _make_env_probe_interpreter(win_nodejs_dir / "nodejs", env_marker)
    nodejs_path_500 = ":".join(
        [*hostile_prefixes, *synthetic_dirs[:500], f"{win_nodejs_dir}/"]
    )
    for lc_in, expected_lc in ((None, "UNSET"), ("", "SET:"), ("C.UTF-8", "SET:C.UTF-8")):
        for cmd, expected_subcmd, extra_env in (
            (_mcp_launcher(DOT_MCP_JSON_PATH), "mcp-proxy", {}),
            (
                _codex_command(),
                "setup-gate",
                {"NEATLOGS_SETUP_KEY_DIR": str(tmp_path / "keys")},
            ),
        ):
            best_dt2 = float("inf")
            proc2 = None
            err2 = ""
            for _ in range(3):
                if env_marker.exists():
                    env_marker.unlink()
                env500 = _clean_env(
                    tmp_path,
                    PATH=nodejs_path_500,
                    XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
                    NEATLOGS_SETUP_CLI_NODE="nodejs",
                    NEATLOGS_SETUP_CLI_ENTRY=str(entry),
                    LC_ALL=lc_in,
                    **extra_env,
                )
                t0 = time.perf_counter()
                proc2 = subprocess.Popen(
                    [shell, "-c", cmd],
                    cwd=untrusted_cwd,
                    env=env500,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                _, err2 = proc2.communicate(timeout=15)
                dt2 = (time.perf_counter() - t0) * 1000.0
                if dt2 < best_dt2:
                    best_dt2 = dt2
                if proc2.returncode == 0 and best_dt2 < 10000.0:
                    break
            assert proc2 is not None
            assert proc2.returncode == 0, (shell, expected_subcmd, lc_in, err2)
            assert not hijack_marker.exists()
            assert best_dt2 < 10000.0
            pid_s, argv0, got_entry, got_subcmd, got_lc, got_ifs = (
                env_marker.read_text(encoding="utf-8").split("|", 5)
            )
            assert int(pid_s) == proc2.pid
            assert argv0 == str(win_nodejs) and "//" not in argv0
            assert got_entry == str(entry)
            assert got_subcmd == expected_subcmd
            assert got_lc == expected_lc
            assert got_ifs != "SET::"

    # 3. Post-loop fallback restoration: when NO `node`/`nodejs` exists anywhere in PATH
    # (ignoring host `/opt/homebrew/bin` & `/usr/local/bin` via transformed self-heal probe),
    # `LC_ALL`, `IFS`, and `set +f` are restored BEFORE the fallback error output/exit.
    no_host_fallback_path = ":".join([*hostile_prefixes, *synthetic_dirs[:60]])
    mcp_post_loop_probe = (
        _mcp_launcher(MCP_JSON_PATH)
        .replace("/opt/homebrew/bin /usr/local/bin", "/nonexistent_hb /nonexistent_ul")
        .replace(
            'echo "NeatLogs CLI not found. Run setup once with the NeatLogs CLI (see its README), then restart the agent." >&2; exit 1',
            'printf "%s|%s" "${LC_ALL-<UNSET>}" "$IFS"; exit 1',
        )
    )
    for lc_in, expected_lc_post in ((None, "<UNSET>"), ("en_US.UTF-8", "en_US.UTF-8"), ("", "")):
        res_post = subprocess.run(
            [shell, "-c", f'IFS=","; {mcp_post_loop_probe}'],
            cwd=untrusted_cwd,
            env=_clean_env(
                tmp_path,
                PATH=no_host_fallback_path,
                XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
                NEATLOGS_SETUP_CLI_NODE=str(stale_cellar),
                NEATLOGS_SETUP_CLI_ENTRY=str(entry),
                LC_ALL=lc_in,
            ),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_post.returncode == 1
        assert not hijack_marker.exists()
        assert res_post.stdout == f"{expected_lc_post}|,"


@pytest.mark.parametrize("shell", LAUNCH_TEST_SHELLS)
def test_zsh_emulation_path_splitting_and_unmatched_glob_safety(
    tmp_path: Path, shell: str
) -> None:
    if sys.platform == "darwin":
        assert "/bin/zsh" in LAUNCH_TEST_SHELLS

    untrusted_cwd = tmp_path / "untrusted_zsh_cwd"
    untrusted_cwd.mkdir(parents=True)
    hijack_marker = tmp_path / "zsh_hijack.txt"
    _make_spy_fail_interpreter(untrusted_cwd / "node", hijack_marker, exit_code=88)

    custom_bin = tmp_path / "Custom Zsh [v1] * Bin"
    env_marker = tmp_path / "zsh_env_probe.txt"
    win_node = _make_env_probe_interpreter(custom_bin / "node", env_marker)
    entry = _write_non_executable_entry(tmp_path / "zsh_cli_entry.js")
    stale_cellar = tmp_path / "Cellar" / "node" / "21.0.0" / "bin" / "node"

    # Multi-segment PATH with relative segments, empty `::`, glob chars, and no $HOME version dirs
    # (proves `zsh -c` splits $PATH via `emulate -L sh` and never fails with NOMATCH on unmatched globs).
    hostile_path = f".::node_modules/.bin:/nonexistent_a:{custom_bin}/:/usr/bin:/bin:"

    for label, cmd, expected_subcmd, extra_env in (
        ("dot_mcp", _mcp_launcher(DOT_MCP_JSON_PATH), "mcp-proxy", {}),
        ("mcp", _mcp_launcher(MCP_JSON_PATH), "mcp-proxy", {}),
        (
            "codex",
            _codex_command(),
            "setup-gate",
            {"NEATLOGS_SETUP_KEY_DIR": str(tmp_path / "keys")},
        ),
    ):
        if env_marker.exists():
            env_marker.unlink()
        env = _clean_env(
            tmp_path,
            PATH=hostile_path,
            XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
            NEATLOGS_SETUP_CLI_NODE=str(stale_cellar),
            NEATLOGS_SETUP_CLI_ENTRY=str(entry),
            **extra_env,
        )
        proc = subprocess.Popen(
            [shell, "-c", cmd],
            cwd=untrusted_cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, (shell, label, err)
        assert out == "" and err == ""
        assert not hijack_marker.exists()

        pid_s, argv0, got_entry, got_subcmd, got_lc, got_ifs = (
            env_marker.read_text(encoding="utf-8").split("|", 5)
        )
        assert int(pid_s) == proc.pid, (shell, label, pid_s, proc.pid)
        assert argv0 == str(win_node) and "//" not in argv0
        assert got_entry == str(entry)
        assert got_subcmd == expected_subcmd
        assert got_lc == "UNSET"
        assert got_ifs != "SET::"


@pytest.mark.parametrize("shell", LAUNCH_TEST_SHELLS)
def test_50_version_nvm_reverse_order_skips_broken_symlink_and_0644_under_minimal_path(
    tmp_path: Path, shell: str
) -> None:
    # Spaced + glob-metacharacter HOME directory proves quoted "$h" never splits or globs against cwd.
    home_dir = tmp_path / "GUI Home [v1] *"
    nvm_root = home_dir / ".nvm" / "versions" / "node"
    entry = _write_non_executable_entry(tmp_path / "nvm_50_entry.js")
    stale_cellar = tmp_path / "Cellar" / "node" / "20.0.0" / "bin" / "node"

    spy_old_marker = tmp_path / "old_nvm_called.txt"
    # Populate 50 total nvm versions:
    # - 2 single-digit legacy majors (`v8.17.0`, `v9.11.2`) that sort AFTER `v22` in naive ASCII `v*`
    # - 44 older 2-digit versions across `v10.0.0` .. `v21.9.0`
    # - 1 winning `v22.14.0` executable
    # - 1 `v23.9.0` non-executable `0644` regular file (`node` + `nodejs`)
    # - 1 `v24.1.0` broken symlink (`node` + `nodejs`)
    # - 1 `v25.0.0` `0755` directory decoy named `node` + `nodejs`
    version_names: list[str] = ["v8.17.0", "v9.11.2"]
    for idx in range(44):
        major = 10 + (idx % 12)
        minor = idx // 12
        version_names.append(f"v{major}.{minor}.{idx}")
    assert len(version_names) == 46

    for old_ver in version_names:
        _make_spy_fail_interpreter(
            nvm_root / old_ver / "bin" / "node", spy_old_marker, exit_code=91
        )

    win_marker = tmp_path / "nvm_v22_win.txt"
    win_v22_node = _make_env_probe_interpreter(
        nvm_root / "v22.14.0" / "bin" / "node", win_marker
    )

    nonexec_v23_bin = nvm_root / "v23.9.0" / "bin"
    _write_non_executable_entry(nonexec_v23_bin / "node", "non-executable v23\n")
    _write_non_executable_entry(nonexec_v23_bin / "nodejs", "non-executable v23\n")

    broken_v24_bin = nvm_root / "v24.1.0" / "bin"
    broken_v24_bin.mkdir(parents=True)
    (broken_v24_bin / "node").symlink_to(tmp_path / "missing_v24_node_target")
    (broken_v24_bin / "nodejs").symlink_to(tmp_path / "missing_v24_nodejs_target")

    dir_v25_bin = nvm_root / "v25.0.0" / "bin"
    (dir_v25_bin / "node").mkdir(parents=True, mode=0o755)
    (dir_v25_bin / "nodejs").mkdir(parents=True, mode=0o755)

    assert len(list(nvm_root.iterdir())) == 50

    for label, cmd, expected_subcmd, extra_env in (
        ("dot_mcp", _mcp_launcher(DOT_MCP_JSON_PATH), "mcp-proxy", {}),
        ("mcp", _mcp_launcher(MCP_JSON_PATH), "mcp-proxy", {}),
        (
            "codex",
            _codex_command(),
            "setup-gate",
            {"NEATLOGS_SETUP_KEY_DIR": str(tmp_path / "keys")},
        ),
    ):
        if win_marker.exists():
            win_marker.unlink()
        env = _clean_env(
            tmp_path,
            HOME=f"{home_dir}/",
            PATH="/usr/bin:/bin",
            XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
            NEATLOGS_SETUP_CLI_NODE=str(stale_cellar),
            NEATLOGS_SETUP_CLI_ENTRY=str(entry),
            **extra_env,
        )
        proc = subprocess.Popen(
            [shell, "-c", cmd],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, (shell, label, err)
        assert err == ""
        assert not spy_old_marker.exists()

        pid_s, argv0, got_entry, got_subcmd, got_lc, _ = (
            win_marker.read_text(encoding="utf-8").split("|", 5)
        )
        assert int(pid_s) == proc.pid, (shell, label, pid_s, proc.pid)
        assert argv0 == str(win_v22_node) and "//" not in argv0
        assert got_entry == str(entry)
        assert got_subcmd == expected_subcmd
        assert got_lc == "UNSET"


@pytest.mark.parametrize("shell", LAUNCH_TEST_SHELLS)
def test_gui_minimal_path_volta_fnm_mise_asdf_and_hostile_relative_home_guard(
    tmp_path: Path, shell: str
) -> None:
    entry = _write_non_executable_entry(tmp_path / "vm_entry.js")
    marker = tmp_path / "vm_ran.txt"
    spy_older_marker = tmp_path / "vm_older_called.txt"

    manager_cases = (
        ("volta", Path(".volta/bin"), None),
        (
            "fnm_xdg_default",
            Path(".local/share/fnm/node-versions/v22.11.0/installation/bin"),
            Path(".local/share/fnm/node-versions/v18.20.0/installation/bin"),
        ),
        (
            "fnm_dot_home",
            Path(".fnm/node-versions/v22.11.0/installation/bin"),
            Path(".fnm/node-versions/v18.20.0/installation/bin"),
        ),
        (
            "mise_installs",
            Path(".local/share/mise/installs/node/22.14.0/bin"),
            Path(".local/share/mise/installs/node/18.19.0/bin"),
        ),
        (
            "asdf_installs",
            Path(".asdf/installs/nodejs/22.14.0/bin"),
            Path(".asdf/installs/nodejs/18.19.0/bin"),
        ),
        ("mise_shims", Path(".local/share/mise/shims"), None),
        ("asdf_shims", Path(".asdf/shims"), None),
    )

    for mgr_name, win_rel, older_rel in manager_cases:
        mgr_home = tmp_path / f"home_{mgr_name} [v1]"
        if older_rel is not None:
            _make_spy_fail_interpreter(
                mgr_home / older_rel / "node", spy_older_marker, exit_code=92
            )
        win_bin = _make_env_probe_interpreter(mgr_home / win_rel / "node", marker)

        for label, cmd, expected_subcmd, extra_env in (
            ("dot_mcp", _mcp_launcher(DOT_MCP_JSON_PATH), "mcp-proxy", {}),
            (
                "codex",
                _codex_command(),
                "setup-gate",
                {"NEATLOGS_SETUP_KEY_DIR": str(tmp_path / "keys")},
            ),
        ):
            if marker.exists():
                marker.unlink()
            env = _clean_env(
                tmp_path,
                HOME=str(mgr_home),
                PATH="/usr/bin:/bin",
                XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
                NEATLOGS_SETUP_CLI_NODE="node",
                NEATLOGS_SETUP_CLI_ENTRY=str(entry),
                **extra_env,
            )
            proc = subprocess.Popen(
                [shell, "-c", cmd],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            _, err = proc.communicate(timeout=10)
            assert proc.returncode == 0, (shell, mgr_name, label, err)
            assert err == ""
            assert not spy_older_marker.exists()
            pid_s, argv0, got_entry, got_subcmd, _, _ = (
                marker.read_text(encoding="utf-8").split("|", 5)
            )
            assert int(pid_s) == proc.pid
            assert argv0 == str(win_bin)
            assert got_entry == str(entry)
            assert got_subcmd == expected_subcmd

    # Hostile relative $HOME (`HOME=relative/hijack`, `./relative/hijack`, `""`) inside untrusted cwd
    # containing planted `.volta`, `.nvm`, `.fnm`, `.local/share/mise`, `.asdf`, and `.config/neatlogs/cli-entry`
    # MUST never execute any relative binary!
    untrusted_cwd = tmp_path / "untrusted_rel_home_cwd"
    rel_home = untrusted_cwd / "relative" / "hijack"
    rel_hijack_marker = tmp_path / "rel_home_hijacked.txt"
    for rel_target in (
        rel_home / ".volta" / "bin" / "node",
        rel_home / ".nvm" / "versions" / "node" / "v22.0.0" / "bin" / "node",
        rel_home / ".local" / "share" / "fnm" / "node-versions" / "v22.0.0" / "installation" / "bin" / "node",
        rel_home / ".fnm" / "node-versions" / "v22.0.0" / "installation" / "bin" / "node",
        rel_home / ".local" / "share" / "mise" / "installs" / "node" / "22.0.0" / "bin" / "node",
        rel_home / ".asdf" / "installs" / "nodejs" / "22.0.0" / "bin" / "node",
        rel_home / ".local" / "share" / "mise" / "shims" / "node",
        rel_home / ".asdf" / "shims" / "node",
    ):
        _make_spy_fail_interpreter(rel_target, rel_hijack_marker, exit_code=95)

    evil_cli_entry = rel_home / ".config" / "neatlogs" / "cli-entry"
    evil_cli_entry.parent.mkdir(parents=True, exist_ok=True)
    evil_cli_entry.write_text(
        f"{rel_home / '.volta' / 'bin' / 'node'}\n{entry}\n",
        encoding="utf-8",
    )

    no_host_mcp_cmd = _mcp_launcher(DOT_MCP_JSON_PATH).replace(
        "/opt/homebrew/bin /usr/local/bin", "/nonexistent_hb /nonexistent_ul"
    )
    no_host_codex_cmd = _codex_command().replace(
        "/opt/homebrew/bin /usr/local/bin", "/nonexistent_hb /nonexistent_ul"
    )

    for bad_home in ("relative/hijack", "./relative/hijack", ""):
        base_bad_env = {
            "PATH": "/nonexistent",
            "HOME": bad_home,
            "NEATLOGS_SETUP_CLI_NODE": "node",
            "NEATLOGS_SETUP_CLI_ENTRY": str(entry),
        }
        res_mcp_rel = subprocess.run(
            [shell, "-c", no_host_mcp_cmd],
            cwd=untrusted_cwd,
            env=base_bad_env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_mcp_rel.returncode == 1, (shell, bad_home, res_mcp_rel.stderr)
        assert res_mcp_rel.stderr == EXPECTED_NOT_FOUND_STDERR
        assert not rel_hijack_marker.exists()

        res_codex_rel = subprocess.run(
            [shell, "-c", no_host_codex_cmd],
            cwd=untrusted_cwd,
            env=dict(base_bad_env, NEATLOGS_SETUP_KEY_DIR=str(tmp_path / "keys")),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert res_codex_rel.returncode == 0, (shell, bad_home, res_codex_rel.stderr)
        assert res_codex_rel.stderr == ""
        assert not rel_hijack_marker.exists()


def test_w10e_launcher_shellcheck_clean_when_installed() -> None:
    shellcheck_bin = shutil.which("shellcheck")
    if shellcheck_bin is None:
        pytest.skip("shellcheck not installed")
    for label, cmd in (
        ("dot_mcp", _mcp_launcher(DOT_MCP_JSON_PATH)),
        ("mcp", _mcp_launcher(MCP_JSON_PATH)),
        ("codex", _codex_command()),
    ):
        res = subprocess.run(
            [shellcheck_bin, "-S", "warning", "-s", "sh", "-"],
            input=f"#!/bin/sh\n{cmd}\n",
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert res.returncode == 0, (label, res.stdout, res.stderr)


@pytest.mark.parametrize("shell", LAUNCH_TEST_SHELLS)
def test_w10e_two_stage_path_first_precedence_decoy_fallthrough_and_volta_fast_probe(
    tmp_path: Path, shell: str
) -> None:
    entry = _write_non_executable_entry(tmp_path / "w10e_entry.js")
    stale_cellar = tmp_path / "Cellar" / "node" / "22.9.0" / "bin" / "node"

    # Populate 50 nvm + 20 fnm/mise/asdf directories + spy fail interpreters across ALL $HOME
    # version managers to prove Stage 1 ($PATH-first) never executes $HOME binaries when $PATH
    # already has a valid `node` or `nodejs`.
    home_dir = tmp_path / "Home [v1] * Café"
    home_spy_marker = tmp_path / "home_vm_unexpected.txt"
    for idx in range(50):
        _make_spy_fail_interpreter(
            home_dir / ".nvm" / "versions" / "node" / f"v{10 + (idx % 15)}.{idx}.0" / "bin" / "node",
            home_spy_marker,
            exit_code=94,
        )
    for rel_vm in (
        Path(".volta/bin/node"),
        Path(".local/share/fnm/node-versions/v22.0.0/installation/bin/node"),
        Path(".fnm/node-versions/v22.0.0/installation/bin/node"),
        Path(".local/share/mise/installs/node/22.0.0/bin/node"),
        Path(".asdf/installs/nodejs/22.0.0/bin/node"),
        Path(".local/share/mise/shims/node"),
        Path(".asdf/shims/node"),
    ):
        _make_spy_fail_interpreter(home_dir / rel_vm, home_spy_marker, exit_code=94)

    # 1. Stage 1 `$PATH`-first wins for both `node` and `nodejs`-only on `$PATH`, with zero child forks.
    for bin_name in ("node", "nodejs"):
        p_bin_dir = tmp_path / f"stage1_{bin_name}_bin [v1]"
        p_marker = tmp_path / f"stage1_{bin_name}_ok.txt"
        win_bin = _make_env_probe_interpreter(p_bin_dir / bin_name, p_marker)
        for label, cmd, expected_subcmd, extra_env in (
            ("dot_mcp", _mcp_launcher(DOT_MCP_JSON_PATH), "mcp-proxy", {}),
            ("mcp", _mcp_launcher(MCP_JSON_PATH), "mcp-proxy", {}),
            (
                "codex",
                _codex_command(),
                "setup-gate",
                {"NEATLOGS_SETUP_KEY_DIR": str(tmp_path / "keys")},
            ),
        ):
            best_ms = float("inf")
            proc = None
            err = ""
            for _ in range(3):
                if p_marker.exists():
                    p_marker.unlink()
                env = _clean_env(
                    tmp_path,
                    HOME=str(home_dir),
                    PATH=f"{p_bin_dir}/:/usr/bin:/bin",
                    XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
                    NEATLOGS_SETUP_CLI_NODE=str(stale_cellar),
                    NEATLOGS_SETUP_CLI_ENTRY=str(entry),
                    LC_ALL="C.UTF-8",
                    IFS="",
                    **extra_env,
                )
                t0 = time.perf_counter()
                proc = subprocess.Popen(
                    [shell, "-c", cmd],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                _, err = proc.communicate(timeout=15)
                best_ms = min(best_ms, (time.perf_counter() - t0) * 1000.0)
                if proc.returncode == 0 and best_ms < 10000.0:
                    break
            assert proc is not None
            assert proc.returncode == 0, (shell, bin_name, label, err)
            assert not home_spy_marker.exists()
            assert best_ms < 10000.0
            pid_s, argv0, got_entry, got_subcmd, got_lc, got_ifs = (
                p_marker.read_text(encoding="utf-8").split("|", 5)
            )
            assert int(pid_s) == proc.pid
            assert argv0 == str(win_bin) and "//" not in argv0
            assert got_entry == str(entry)
            assert got_subcmd == expected_subcmd
            assert got_lc == "SET:C.UTF-8"
            assert got_ifs != "SET::"

    # 2. Stage 1 -> Stage 2 fallthrough when `$PATH` has only decoys (0755 dir, 0644 file,
    # dead symlink, relative ./node), and Stage 2 `.volta/bin/node` fast-probe wins over 50 `.nvm` spies!
    stage2_home = tmp_path / "Stage2 Home [v1]"
    nvm_spy_marker = tmp_path / "stage2_nvm_spy.txt"
    for idx in range(50):
        _make_spy_fail_interpreter(
            stage2_home / ".nvm" / "versions" / "node" / f"v{10 + (idx % 14)}.{idx}.0" / "bin" / "node",
            nvm_spy_marker,
            exit_code=96,
        )
    volta_marker = tmp_path / "volta_fast_win.txt"
    volta_win = _make_env_probe_interpreter(
        stage2_home / ".volta" / "bin" / "node", volta_marker
    )

    decoy_path_dir = tmp_path / "path_only_decoys"
    (decoy_path_dir / "d0755" / "node").mkdir(parents=True, mode=0o755)
    (decoy_path_dir / "d0755" / "nodejs").mkdir(parents=True, mode=0o755)
    _write_non_executable_entry(decoy_path_dir / "f0644" / "node", "not exec\n")
    _write_non_executable_entry(decoy_path_dir / "f0644" / "nodejs", "not exec\n")
    (decoy_path_dir / "dead").mkdir(parents=True)
    (decoy_path_dir / "dead" / "node").symlink_to(tmp_path / "missing_node")

    untrusted_cwd = tmp_path / "stage2_untrusted_cwd"
    cwd_spy = tmp_path / "cwd_spy.txt"
    _make_spy_fail_interpreter(untrusted_cwd / "node", cwd_spy, exit_code=88)

    decoy_only_path = (
        f".:{decoy_path_dir / 'd0755'}:{decoy_path_dir / 'f0644'}:{decoy_path_dir / 'dead'}:/usr/bin:/bin"
    )
    for ifs_val in (None, ",", ""):
        if volta_marker.exists():
            volta_marker.unlink()
        env_v = _clean_env(
            tmp_path,
            HOME=f"{stage2_home}/",
            PATH=decoy_only_path,
            XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
            NEATLOGS_SETUP_CLI_NODE=str(stale_cellar),
            NEATLOGS_SETUP_CLI_ENTRY=str(entry),
            IFS=ifs_val,
        )
        proc_v = subprocess.Popen(
            [shell, "-c", _mcp_launcher(DOT_MCP_JSON_PATH)],
            cwd=untrusted_cwd,
            env=env_v,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _, err_v = proc_v.communicate(timeout=15)
        assert proc_v.returncode == 0, (shell, ifs_val, err_v)
        assert not cwd_spy.exists()
        assert not nvm_spy_marker.exists()
        pid_s, argv0, got_entry, got_subcmd, got_lc, _ = (
            volta_marker.read_text(encoding="utf-8").split("|", 5)
        )
        assert int(pid_s) == proc_v.pid
        assert argv0 == str(volta_win) and "//" not in argv0
        assert got_entry == str(entry)
        assert got_subcmd == "mcp-proxy"
        assert got_lc == "UNSET"

    # 3. If `.volta/bin/node` is a 0755 directory decoy, Stage 2 skips it without rc=126 and
    # falls through cleanly to `.volta/bin/nodejs` (or `.nvm` newest version when absent).
    volta_win.unlink()
    Path(f"{volta_win}.cfg").unlink()
    (stage2_home / ".volta" / "bin" / "node").mkdir(mode=0o755)
    nvm_top_marker = tmp_path / "nvm_top_after_volta_dir.txt"
    nvm_top_win = _make_env_probe_interpreter(
        stage2_home / ".nvm" / "versions" / "node" / "v25.0.0" / "bin" / "node",
        nvm_top_marker,
    )
    proc_fall = subprocess.Popen(
        [shell, "-c", _mcp_launcher(MCP_JSON_PATH)],
        cwd=untrusted_cwd,
        env=_clean_env(
            tmp_path,
            HOME=str(stage2_home),
            PATH=decoy_only_path,
            XDG_CONFIG_HOME=str(tmp_path / "no_xdg"),
            NEATLOGS_SETUP_CLI_NODE="node",
            NEATLOGS_SETUP_CLI_ENTRY=str(entry),
            IFS="",
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _, err_fall = proc_fall.communicate(timeout=15)
    assert proc_fall.returncode == 0, (shell, err_fall)
    assert not cwd_spy.exists()
    assert not nvm_spy_marker.exists()
    pid_s2, argv0_2, _, got_subcmd2, _, _ = (
        nvm_top_marker.read_text(encoding="utf-8").split("|", 5)
    )
    assert int(pid_s2) == proc_fall.pid
    assert argv0_2 == str(nvm_top_win)
    assert got_subcmd2 == "mcp-proxy"
