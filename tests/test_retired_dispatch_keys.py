"""ADR-106: a retired rollback key refuses at every entry point, before the door's claim.

Rule (ADR-106 point 2): VNX_DISPATCH_LEGACY or VNX_SINGLE_ENTRY_DISPATCH present with a
non-empty value, exact name, value not interpreted. Each entry point exits non-zero with
``retired_key``, chooses no fallback lane, starts no worker and reaches no claim point
(the door process, which owns the `claimed` row and the occupancy flock, is never run).
The pool runner's own claim (`claim_next_queued_dispatch`) is covered in
tests/test_pool_worker_runner.py::TestRetiredKeyRefusal.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "scripts" / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import retired_dispatch_keys as rdk  # noqa: E402

KEYS = ("VNX_DISPATCH_LEGACY", "VNX_SINGLE_ENTRY_DISPATCH")
SET_CASES = [pytest.param({k: v}, id=f"{k}={v}") for k in KEYS for v in ("1", "0", "yes")]


def _clean_env(**extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in KEYS}
    env.update(extra)
    return env


# --- the rule ---------------------------------------------------------------------------

@pytest.mark.parametrize("env", SET_CASES)
def test_any_non_empty_value_refuses(env):
    key = next(iter(env))
    assert rdk.find_retired_key(env) == key
    with pytest.raises(rdk.RetiredDispatchKey) as exc:
        rdk.refuse_if_set(env)
    assert exc.value.reason_code == "retired_key"
    assert exc.value.key == key
    assert "retired_key" in str(exc.value) and "ADR-106" in str(exc.value) and key in str(exc.value)


@pytest.mark.parametrize("env", [{}, {"VNX_DISPATCH_LEGACY": ""}, {"VNX_SINGLE_ENTRY_DISPATCH": ""},
                                 {"VNX_DISPATCH_LEGACY_X": "1", "XVNX_SINGLE_ENTRY_DISPATCH": "1"}],
                         ids=["unset", "legacy-empty", "single-empty", "near-miss-names"])
def test_unset_empty_or_other_names_pass(env):
    assert rdk.find_retired_key(env) is None
    rdk.refuse_if_set(env)


def test_cli_exit_codes():
    script = str(LIB / "retired_dispatch_keys.py")
    ok = subprocess.run([sys.executable, script], env=_clean_env(), capture_output=True, text=True)
    assert ok.returncode == 0 and ok.stderr == ""
    bad = subprocess.run([sys.executable, script], env=_clean_env(VNX_SINGLE_ENTRY_DISPATCH="1"),
                         capture_output=True, text=True)
    assert bad.returncode == 1
    assert "retired_key" in bad.stderr and "VNX_SINGLE_ENTRY_DISPATCH" in bad.stderr


# --- entry point 1: vnx dispatch <pending-id> -------------------------------------------

_DOOR_STUB = ("import os, sys\n"
              'open(os.environ["VNX_TEST_ARGV_MARKER"], "w").write("\\0".join(sys.argv[1:]))\n')


def _run_vnx_dispatch(tmp_path: Path, key_line: str, target: str) -> tuple:
    home = tmp_path / "stubhome"
    (home / "scripts" / "lib").mkdir(parents=True)
    (home / "scripts" / "lib" / "dispatch_cli.py").write_text(_DOOR_STUB, encoding="utf-8")
    dispatch_dir = tmp_path / "dispatches"
    (dispatch_dir / "pending" / "d-retired").mkdir(parents=True)
    (dispatch_dir / "pending" / "d-retired" / "dispatch-spec.json").write_text("{}", encoding="utf-8")
    marker = tmp_path / "door.marker"
    script = f"""
VNX_HOME='{home}'
VNX_DATA_DIR='{tmp_path}'
VNX_DISPATCH_DIR='{dispatch_dir}'
VNX_STATE_DIR='{tmp_path}/state'
export VNX_TEST_ARGV_MARKER='{marker}'
log() {{ echo "[LOG] $*"; }}
err() {{ echo "[ERR] $*" >&2; }}
source '{ROOT / "scripts" / "commands" / "dispatch.sh"}'
{key_line}
cmd_dispatch '{target}'
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=_clean_env())
    return r, marker


@pytest.mark.parametrize("key_line", ["VNX_DISPATCH_LEGACY=1", "VNX_SINGLE_ENTRY_DISPATCH=1",
                                      "export VNX_SINGLE_ENTRY_DISPATCH=0"])
@pytest.mark.parametrize("target", ["d-retired", "raw.md"], ids=["pending-id", "raw-form"])
def test_vnx_dispatch_refuses_before_the_door(tmp_path, key_line, target):
    if target == "raw.md":
        target = str(tmp_path / "raw.md")
        Path(target).write_text("[[TARGET:T1]]\nRole: backend-developer\n\nx\n", encoding="utf-8")
    r, marker = _run_vnx_dispatch(tmp_path, key_line, target)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "retired_key" in r.stderr and key_line.split("=")[0].split()[-1] in r.stderr
    assert not marker.exists(), "the door ran: it would have taken the claim"
    assert "subprocess" not in r.stdout.lower(), "a fallback lane was chosen"
    assert not (tmp_path / "state").exists(), "state was written before the refusal"


def test_vnx_dispatch_unset_runs_the_door(tmp_path):
    r, marker = _run_vnx_dispatch(tmp_path, "unset VNX_DISPATCH_LEGACY VNX_SINGLE_ENTRY_DISPATCH",
                                  "d-retired")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "--spec-file" in marker.read_text().split("\0")


# --- entry point 2a: vnx dispatch-agent (scripts/commands/dispatch-agent.sh) ------------

_RECORDER = ("import os, sys\n"
             'open(os.environ["VNX_TEST_CALLS"], "a").write(os.path.basename(sys.argv[0]) + "\\n")\n')


def _agent_tree(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "scripts" / "commands").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "commands" / "dispatch-agent.sh", root / "scripts" / "commands")
    # The whole tree, so a new import cannot go missing. A copy, not a symlink: the
    # recorders below overwrite two of these files.
    shutil.copytree(LIB, root / "scripts" / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("dispatch_bridge.py", "subprocess_dispatch.py"):
        (root / "scripts" / "lib" / name).write_text(_RECORDER, encoding="utf-8")
    (root / "agents" / "hello").mkdir(parents=True)
    (root / "agents" / "hello" / "CLAUDE.md").write_text("# hello\n", encoding="utf-8")
    return root


def _run_agent_sh(tmp_path: Path, **keys: str) -> tuple:
    root = _agent_tree(tmp_path)
    calls = tmp_path / "calls.log"
    env = _clean_env(VNX_TEST_CALLS=str(calls), VNX_PROJECT_ID="retired-key-test", **keys)
    env.pop("PYTHONPATH", None)  # an inherited path would resolve imports from the real checkout
    r = subprocess.run(["bash", str(root / "scripts" / "commands" / "dispatch-agent.sh"),
                        "--agent", "hello", "--instruction", "hi"],
                       capture_output=True, text=True, env=env, cwd=str(root))
    return r, calls, root


@pytest.mark.parametrize("keys", SET_CASES)
def test_dispatch_agent_sh_refuses_before_the_door(tmp_path, keys):
    r, calls, root = _run_agent_sh(tmp_path, **keys)
    assert r.returncode != 0
    assert "retired_key" in r.stderr and next(iter(keys)) in r.stderr
    assert not calls.exists(), "a lane script ran (door or legacy worker)"
    assert not (root / ".vnx-data").exists(), "a pending dispatch was written before the refusal"


def test_dispatch_agent_sh_unset_runs_the_door(tmp_path):
    r, calls, _root = _run_agent_sh(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls.read_text().split() == ["dispatch_bridge.py"]


# --- entry point 2b: vnx dispatch-agent (pip CLI, vnx_cli) ------------------------------

def _run_agent_cli(tmp_path: Path, monkeypatch) -> tuple:
    agent = tmp_path / "examples" / "hello"
    agent.mkdir(parents=True)
    (agent / "CLAUDE.md").write_text("# hello")
    (agent / "config.yaml").write_text('governance_profile: minimal\ndefault_instruction: "hi"\n')
    import dispatch_bridge
    from vnx_cli import _engine
    from vnx_cli.commands.dispatch_agent import vnx_dispatch_agent
    with patch.object(_engine, "engine_root", return_value=tmp_path), \
         patch("vnx_cli.commands.dispatch_agent._engine.ensure_engine_on_path"), \
         patch.object(dispatch_bridge, "deliver_via_door", return_value=True) as door:
        rc = vnx_dispatch_agent(Namespace(agent="hello", instruction=None, model="sonnet",
                                          project_dir=str(tmp_path)))
    return rc, door


@pytest.mark.parametrize("keys", SET_CASES)
def test_dispatch_agent_cli_refuses_before_the_door(tmp_path, monkeypatch, capsys, keys):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    for k, v in keys.items():
        monkeypatch.setenv(k, v)
    rc, door = _run_agent_cli(tmp_path, monkeypatch)
    assert rc == 1
    assert "retired_key" in capsys.readouterr().err
    door.assert_not_called()


def test_dispatch_agent_cli_unset_runs_the_door(tmp_path, monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    rc, door = _run_agent_cli(tmp_path, monkeypatch)
    assert rc == 0
    assert door.called


# --- entry point 3: the pool path (pool_manager spawn) ----------------------------------

@pytest.mark.parametrize("keys", SET_CASES)
def test_pool_spawn_refuses_without_starting_a_worker(monkeypatch, keys):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    for k, v in keys.items():
        monkeypatch.setenv(k, v)
    import pool_manager
    with patch("pool_worktree_manager.create_worker_worktree") as wt, \
         patch.object(pool_manager.subprocess, "Popen") as popen:
        result = pool_manager._spawn_via_provider_dispatch("proj", "default", "T1", "claude",
                                                            "backend-developer")
    assert result.success is False
    assert result.error.startswith("retired_key") and next(iter(keys)) in result.error
    wt.assert_not_called()
    popen.assert_not_called()


def test_pool_command_is_the_door_runner(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    import pool_manager
    cmd = pool_manager._pool_worker_command("proj", "default", "T1", "backend-developer")
    assert "scripts.lib.pool_worker_runner" in cmd
    assert "scripts.lib.subprocess_dispatch" not in cmd
