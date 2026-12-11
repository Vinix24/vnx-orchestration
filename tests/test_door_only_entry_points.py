"""ADR-106 point 5 (O4b): the three entry points dispatch through the door and nothing else.

O4 refused the retired rollback keys; the door-off else-branches they used to reach were left
unreachable. This file proves they are gone and that each entry point still reaches the door:

  * ``vnx dispatch <pending-id>`` (scripts/commands/dispatch.sh) runs dispatch_cli.py; a raw
    ``vnx dispatch <file.md>`` stays refused per ADR-025, offers no rollback key and starts no lane;
  * ``vnx dispatch-agent`` (scripts/commands/dispatch-agent.sh) runs dispatch_bridge.py only;
  * the pool spawn (pool_manager) builds the pool_worker_runner command and never a
    subprocess_dispatch one.

The shell tests run the real scripts; only the lane scripts at the process boundary are
recorders.
"""
from __future__ import annotations

import inspect
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "scripts" / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

DISPATCH_SH = ROOT / "scripts" / "commands" / "dispatch.sh"
DISPATCH_AGENT_SH = ROOT / "scripts" / "commands" / "dispatch-agent.sh"
KEYS = ("VNX_DISPATCH_LEGACY", "VNX_SINGLE_ENTRY_DISPATCH")

_RECORDER = ("import os, sys\n"
             'open(os.environ["VNX_TEST_CALLS"], "a").write('
             'os.path.basename(sys.argv[0]) + "\\0" + "\\0".join(sys.argv[1:]) + "\\n")\n')


def _clean_env(**extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in KEYS}
    env.pop("PYTHONPATH", None)
    env.update(extra)
    return env


def _code_lines(path: Path) -> list:
    """The non-comment lines of a source file (a comment naming a lane is not a lane)."""
    return [ln for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def _calls(log: Path) -> list:
    if not log.exists():
        return []
    return [line.split("\0")[0] for line in log.read_text().splitlines()]


# --- entry point 1: vnx dispatch ---------------------------------------------------------

def _run_vnx_dispatch(tmp_path: Path, *args: str) -> tuple:
    home = tmp_path / "stubhome"
    (home / "scripts" / "lib").mkdir(parents=True)
    for name in ("dispatch_cli.py", "subprocess_dispatch.py", "dispatch_bridge.py"):
        (home / "scripts" / "lib" / name).write_text(_RECORDER, encoding="utf-8")
    dispatch_dir = tmp_path / "dispatches"
    (dispatch_dir / "pending" / "d-door").mkdir(parents=True)
    (dispatch_dir / "pending" / "d-door" / "dispatch-spec.json").write_text("{}", encoding="utf-8")
    log = tmp_path / "calls.log"
    quoted = " ".join(f"'{a}'" for a in args)
    script = f"""
VNX_HOME='{home}'
VNX_DATA_DIR='{tmp_path}'
VNX_DISPATCH_DIR='{dispatch_dir}'
VNX_STATE_DIR='{tmp_path}/state'
log() {{ echo "[LOG] $*"; }}
err() {{ echo "[ERR] $*" >&2; }}
source '{DISPATCH_SH}'
cmd_dispatch {quoted}
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       env=_clean_env(VNX_TEST_CALLS=str(log)))
    return r, log, dispatch_dir


def test_vnx_dispatch_pending_id_runs_the_door(tmp_path):
    r, log, dispatch_dir = _run_vnx_dispatch(tmp_path, "d-door")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _calls(log) == ["dispatch_cli.py"]
    argv = log.read_text().splitlines()[0].split("\0")
    assert str(dispatch_dir / "pending" / "d-door" / "dispatch-spec.json") in argv


@pytest.mark.parametrize("extra", [(), ("--dry-run",), ("--adapter", "subprocess")],
                         ids=["plain", "dry-run", "adapter-flag"])
def test_vnx_dispatch_raw_file_refused_without_a_lane(tmp_path, extra):
    raw = tmp_path / "raw.md"
    raw.write_text("[[TARGET:T1]]\nRole: backend-developer\n\nx\n", encoding="utf-8")
    r, log, _ = _run_vnx_dispatch(tmp_path, str(raw), *extra)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "ADR-025" in r.stderr
    assert _calls(log) == [], "a lane script ran for the raw form"
    for key in KEYS:
        assert key not in r.stderr, "the refusal still offers a rollback key"
    assert not (tmp_path / "dispatches" / "active").exists()


def test_dispatch_sh_has_no_legacy_route():
    code = "\n".join(_code_lines(DISPATCH_SH))
    assert "subprocess_dispatch.py" not in code
    assert "_door_on" not in code
    # ADR-106 point 5: after O4b the key names appear in scripts/ only in the refusal.
    for key in KEYS:
        assert key not in DISPATCH_SH.read_text(encoding="utf-8")


# --- entry point 2: vnx dispatch-agent ---------------------------------------------------

def test_dispatch_agent_sh_runs_only_the_door(tmp_path):
    root = tmp_path / "proj"
    (root / "scripts" / "commands").mkdir(parents=True)
    shutil.copy(DISPATCH_AGENT_SH, root / "scripts" / "commands")
    shutil.copytree(LIB, root / "scripts" / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("dispatch_bridge.py", "subprocess_dispatch.py"):
        (root / "scripts" / "lib" / name).write_text(_RECORDER, encoding="utf-8")
    (root / "agents" / "hello").mkdir(parents=True)
    (root / "agents" / "hello" / "CLAUDE.md").write_text("# hello\n", encoding="utf-8")
    log = tmp_path / "calls.log"
    env = _clean_env(VNX_TEST_CALLS=str(log), VNX_PROJECT_ID="door-only-test", VNX_AUTO_ROUTE="1")
    r = subprocess.run(["bash", str(root / "scripts" / "commands" / "dispatch-agent.sh"),
                        "--agent", "hello", "--instruction", "hi", "--model", "opus"],
                       capture_output=True, text=True, env=env, cwd=str(root))
    assert r.returncode == 0, r.stdout + r.stderr
    assert _calls(log) == ["dispatch_bridge.py"]
    argv = log.read_text().splitlines()[0].split("\0")
    assert "--instruction-stdin" in argv and "--auto-route" not in argv
    assert argv[argv.index("--model") + 1] == "opus"


def test_dispatch_agent_sh_has_no_legacy_route():
    code = "\n".join(_code_lines(DISPATCH_AGENT_SH))
    assert "subprocess_dispatch.py" not in code
    assert "if true" not in code
    for key in KEYS:
        assert key not in DISPATCH_AGENT_SH.read_text(encoding="utf-8")


# --- entry point 3: the pool spawn -------------------------------------------------------

def test_pool_spawn_starts_the_door_runner(monkeypatch, tmp_path):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    import pool_manager
    proc = MagicMock()
    proc.pid = os.getpid()
    with patch("pool_worktree_manager.create_worker_worktree", return_value=tmp_path), \
         patch.object(pool_manager.subprocess, "Popen", return_value=proc) as popen:
        result = pool_manager._spawn_via_provider_dispatch("proj", "default", "T1", "claude",
                                                            "backend-developer")
    assert result.success is True, result.error
    cmd = popen.call_args[0][0]
    assert cmd[1:3] == ["-m", "scripts.lib.pool_worker_runner"]
    assert not any("subprocess_dispatch" in part for part in cmd)


def test_pool_command_builder_has_no_subprocess_dispatch_route():
    import pool_manager
    source = inspect.getsource(pool_manager._pool_worker_command)
    assert "subprocess_dispatch" not in source
    assert "if True" not in source


# --- the bash refusal helper the two shell entry points share ----------------------------

@pytest.mark.parametrize("line,rc", [("", 0), ("VNX_DISPATCH_LEGACY=1", 1),
                                     ("VNX_SINGLE_ENTRY_DISPATCH=0", 1),
                                     ("export VNX_SINGLE_ENTRY_DISPATCH=yes", 1),
                                     ("VNX_DISPATCH_LEGACY=", 0)],
                         ids=["unset", "legacy-unexported", "single-unexported", "exported", "empty"])
def test_bash_refusal_helper_sees_unexported_keys(line, rc):
    script = f"""set -u
source '{LIB / "retired_dispatch_keys.sh"}'
{line}
vnx_refuse_retired_dispatch_keys '{sys.executable}'
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=_clean_env())
    assert r.returncode == rc, r.stderr
    assert ("retired_key" in r.stderr) is (rc == 1)
