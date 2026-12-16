"""HB-5e: the codex hook adapter reads every codex shell input shape and fails closed on a masked guard failure."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "scripts" / "hooks"
SCOPE = HOOKS / "pretooluse_worker_scope_enforce.sh"
RAW = HOOKS / "pretooluse_block_raw_claude_spawn.sh"
SHELL_TOOLS = ["Bash", "shell", "local_shell", "exec_command", "unified_exec"]
PATCH = "*** Begin Patch\n*** Add File: outside.txt\n+probe\n*** End Patch\n"


def _env(tmp_path, **extra):
    leaked = {"VNX_GUARD_FAIL_CLOSED", "VNX_DISPATCH_PATHS", "VNX_ENFORCE_WORKER_PERMISSIONS", "VNX_WORKER_ROLE"}
    env = {k: v for k, v in os.environ.items() if k not in leaked}
    return {**env, "VNX_DATA_DIR": str(tmp_path / "d"), "VNX_STATE_DIR": str(tmp_path / "s"), **extra}


def adapt(guard, tool, tool_input, tmp_path, digest=None, **extra):
    digest = digest or hashlib.sha256(guard.read_bytes()).hexdigest()
    event = {"tool_name": tool, "tool_input": tool_input, "cwd": str(ROOT)} if tool else {}
    done = subprocess.run([sys.executable, str(HOOKS / "codex_hook_adapter.py"), "--sha256", digest, "--timeout",
                           "5", str(guard)], input=json.dumps(event), capture_output=True, text=True,
                          env=_env(tmp_path, **extra))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else None


def _recording_guard(tmp_path):
    guard = tmp_path / "rec.sh"
    guard.write_text(f'cat >> "{tmp_path / "seen.ndjson"}"\necho >> "{tmp_path / "seen.ndjson"}"\n',
                     encoding="utf-8")
    return guard


def _seen(tmp_path):
    return [json.loads(line) for line in (tmp_path / "seen.ndjson").read_text().splitlines() if line.strip()]


def _scope_copy(tmp_path, core_body):
    """The real wrapper beside a core of our choosing (None: no core at all)."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    shutil.copy(SCOPE, hooks / SCOPE.name)
    if core_body is not None:
        (hooks / "pretooluse_worker_scope_enforce.py").write_text(core_body, encoding="utf-8")
    return hooks / SCOPE.name


def test_each_guard_refusal_is_deny_with_reason_and_allow_is_empty(tmp_path):
    raw = adapt(RAW, "Bash", {"command": "claude -p hi"}, tmp_path)
    assert raw["permissionDecision"] == "deny"
    assert raw["permissionDecisionReason"].startswith("[vnx-guard pretooluse_block_raw_claude_spawn.sh] ")
    sub = adapt(HOOKS / "pretooluse_block_subagent.sh", "spawn_agent", {}, tmp_path)
    assert sub["permissionDecision"] == "deny" and sub["permissionDecisionReason"]
    scope = adapt(SCOPE, "apply_patch", {"input": PATCH}, tmp_path,
                  VNX_ENFORCE_WORKER_PERMISSIONS="1", VNX_DISPATCH_PATHS='["claudedocs"]')
    assert scope["permissionDecision"] == "deny" and "worker-scope" in scope["permissionDecisionReason"]
    assert adapt(RAW, "Bash", {"command": "ls"}, tmp_path) is None
    assert adapt(SCOPE, "exec_command", {"cmd": "ls"}, tmp_path) is None


@pytest.mark.parametrize("body,expected", [("exit 3", "guard exited 3"), ("echo garbage", "unparseable")])
def test_crashing_or_garbage_guard_is_deny(tmp_path, body, expected):
    guard = tmp_path / "g.sh"
    guard.write_text(f"cat >/dev/null\n{body}\n", encoding="utf-8")
    out = adapt(guard, "exec_command", {"cmd": "ls"}, tmp_path)
    assert out["permissionDecision"] == "deny" and expected in out["permissionDecisionReason"]


@pytest.mark.parametrize("tool", SHELL_TOOLS)
@pytest.mark.parametrize("key,value,command", [
    ("cmd", "ls", ["ls"]), ("cmd", ["bash", "-lc", "ls -la"], ["ls -la", "bash -lc 'ls -la'"]),
    ("command", "ls", ["ls"]), ("command", ["ls", "-la"], ["ls -la"])])
def test_every_codex_shell_shape_reaches_the_guard_as_a_bash_command(tmp_path, tool, key, value, command):
    assert adapt(_recording_guard(tmp_path), tool, {key: value}, tmp_path) is None
    assert [(p["tool_name"], p["tool_input"]) for p in _seen(tmp_path)] == [("Bash", {"command": c}) for c in command]


@pytest.mark.parametrize("tool", SHELL_TOOLS)
def test_a_cmd_spawning_claude_is_refused(tmp_path, tool):
    assert adapt(RAW, tool, {"cmd": "claude -p hi"}, tmp_path)["permissionDecision"] == "deny"


@pytest.mark.parametrize("tool_input", [{}, {"cmd": ""}, {"cmd": 7}, {"cmd": []}, {"cmd": ["ls", 1]}])
def test_shell_input_without_a_usable_command_is_deny(tmp_path, tool_input):
    out = adapt(_recording_guard(tmp_path), "exec_command", tool_input, tmp_path)
    assert out["permissionDecision"] == "deny" and "has no command" in out["permissionDecisionReason"]
    assert not (tmp_path / "seen.ndjson").exists()


@pytest.mark.parametrize("core_body", ["import sys\nsys.exit(1)\n", "raise RuntimeError('core crashed')\n", None])
def test_masked_scope_core_failure_is_deny_through_the_adapter(tmp_path, core_body):
    out = adapt(_scope_copy(tmp_path, core_body), "apply_patch", {"input": PATCH}, tmp_path,
                VNX_ENFORCE_WORKER_PERMISSIONS="1")
    assert out["permissionDecision"] == "deny" and "guard exited" in out["permissionDecisionReason"]
    assert "worker-scope core" in out["permissionDecisionReason"]


@pytest.mark.parametrize("core_body", ["import sys\nsys.exit(1)\n", None])
@pytest.mark.parametrize("flag", [None, "0", ""])
def test_without_the_flag_the_wrapper_still_exits_zero_silently(tmp_path, core_body, flag):
    extra = {} if flag is None else {"VNX_GUARD_FAIL_CLOSED": flag}
    done = subprocess.run(["bash", str(_scope_copy(tmp_path, core_body))], input="{}", capture_output=True,
                          text=True, env=_env(tmp_path, **extra))
    assert (done.returncode, done.stdout) == (0, "")


def test_with_the_flag_a_working_core_still_allows(tmp_path):
    done = subprocess.run(["bash", str(_scope_copy(tmp_path, "pass\n"))], input="{}", capture_output=True,
                          text=True, env=_env(tmp_path, VNX_GUARD_FAIL_CLOSED="1"))
    assert (done.returncode, done.stdout) == (0, "")


def test_spawn_guard_with_a_broken_detector_is_deny_through_the_adapter(tmp_path):
    guard = tmp_path / RAW.name
    guard.write_bytes(RAW.read_bytes())
    (tmp_path / "pretooluse_spawn_detector.py").write_text("raise RuntimeError('detector crashed')\n")
    out = adapt(guard, "exec_command", {"cmd": "ls"}, tmp_path)
    assert out["permissionDecision"] == "deny" and "guard exited" in out["permissionDecisionReason"]


@pytest.mark.parametrize("argv", [[], ["guard"], ["--sha256"], ["--sha256", "x", "--timeout", "soon", "g"]])
def test_an_adapter_argument_error_prints_a_deny_and_returns_zero(capsys, argv):
    sys.path.insert(0, str(HOOKS))
    import codex_hook_adapter
    assert codex_hook_adapter.main(argv) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "argument" in out["permissionDecisionReason"]


SHELL_SPAWNS = [["bash", "-lc", "claude -p 'say hi'"], ["/bin/zsh", "-c", "claude -p hi"],
                ["sh", "-c", "cd /tmp && claude -p hi"]]


@pytest.mark.parametrize("tool,key", [("shell", "command"), ("exec_command", "cmd")])
@pytest.mark.parametrize("argv", SHELL_SPAWNS)
def test_a_shell_argv_list_spawning_claude_is_refused(tmp_path, tool, key, argv):
    out = adapt(RAW, tool, {key: argv}, tmp_path)
    assert out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"].startswith("[vnx-guard pretooluse_block_raw_claude_spawn.sh] ")


@pytest.mark.parametrize("tool,key", [("shell", "command"), ("exec_command", "cmd")])
@pytest.mark.parametrize("argv", [["bash", "-lc", "echo hi"], ["ls", "-la"]])
def test_a_harmless_argv_list_is_allowed(tmp_path, tool, key, argv):
    assert adapt(RAW, tool, {key: argv}, tmp_path) is None


@pytest.mark.parametrize("argv", [["bash", "-c"], ["/bin/sh", "-ec"], ["zsh", "-o", "x", "-lic"]])
def test_a_shell_argv_list_with_c_but_no_script_is_deny(tmp_path, argv):
    out = adapt(_recording_guard(tmp_path), "shell", {"command": argv}, tmp_path)
    assert out["permissionDecision"] == "deny" and "has no script" in out["permissionDecisionReason"]
    assert not (tmp_path / "seen.ndjson").exists()


@pytest.mark.parametrize("argv,script", [(["bash", "-lc", "ls -la"], "ls -la"),
                                         (["/usr/bin/dash", "-e", "-c", "echo a", "name"], "echo a")])
def test_a_shell_argv_list_hands_the_script_then_the_joined_argv(tmp_path, argv, script):
    import shlex
    assert adapt(_recording_guard(tmp_path), "shell", {"command": argv}, tmp_path) is None
    assert [p["tool_input"]["command"] for p in _seen(tmp_path)] == [script, shlex.join(argv)]


@pytest.mark.parametrize("name", ["spawn_agent", "functions.spawn_agent", "collaboration.spawn_agent",
                                  "functions.collaboration.spawn_agent", "multi_agent_v1.spawn_agent",
                                  "collaborationspawn_agent", "multi_agent_v1spawn_agent"])
def test_every_measured_spawn_agent_spelling_is_refused_by_the_subagent_guard(tmp_path, name):
    """OI-3399: codex-cli 0.177.0 records ``spawn_agent`` under a namespace; every serialisation is refused."""
    sub = adapt(HOOKS / "pretooluse_block_subagent.sh", name, {"message": "reply ok"}, tmp_path)
    assert sub is not None and sub["permissionDecision"] == "deny"
    assert sub["permissionDecisionReason"].startswith("[vnx-guard pretooluse_block_subagent.sh] ")


def test_an_agent_sibling_is_not_translated_to_agent(tmp_path):
    assert adapt(_recording_guard(tmp_path), "collaboration.wait_agent", {}, tmp_path) is None
    assert [p["tool_name"] for p in _seen(tmp_path)] == ["collaboration.wait_agent"]
