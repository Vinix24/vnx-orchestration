import json, os, shutil, subprocess, sys  # noqa: E401
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
import agent_message_bell as bell, agent_messages  # noqa: E401, E402

ROLE, SID = "demo/t0", "5b0e6c1a"
HOOK = "scripts/hooks/agent_message_bell_hook.sh"
# `vnx msg` arrives with a later PR: this stand-in passes its arguments to the real listen and release.
MSG = """import sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1] / "scripts" / "lib"))
import agent_message_roles as roles, agent_messages as messages
call = {"cwd": Path.cwd(), "now": datetime.now(timezone.utc)}
try:
    if sys.argv[2] == "listen":
        roles.listen(messages.msg_dir(), run_id=(sys.argv[4:] or [None])[0], **call)
    else:
        roles.release(messages.msg_dir(), role=None, decision=None, **call)
except messages.Refused as refusal:
    print(f"{refusal.code}: {refusal.detail}", file=sys.stderr)
    sys.exit(3)
"""


@pytest.fixture
def box(tmp_path):
    """A repo copy with the real modules, a roles file and the stand-in for `vnx`."""
    lib = tmp_path / "scripts" / "lib"
    # Copies, not links: a module that resolves its own path would put the real lib back on sys.path.
    shutil.copytree(ROOT / "scripts" / "lib", lib, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "scripts" / "hooks", tmp_path / "scripts" / "hooks")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "msg.py").write_text(MSG)
    (tmp_path / "bin" / "vnx").write_text(
        f'echo "$*" >> "$HOME/calls"\nexec "{sys.executable}" "$(dirname "$0")/msg.py" "$@"\n')
    (tmp_path / "project").mkdir()
    role = {"role": ROLE, "dir": str(tmp_path / "project"), "accounts": ["vnx"], "max_class": "own"}
    (tmp_path / "roles.json").write_text(json.dumps({"version": 1, "roles": [role], "routes": []}))
    return tmp_path


def messages_dir(box):
    return box / ".vnx-data" / "_messages"


def ledger(box):
    return [json.loads(line) for line in (messages_dir(box) / "messages.ndjson").read_text().splitlines()]


def run(box, event, payload=None, *, stdin=None, **env):
    base = {"PATH": os.environ["PATH"], "HOME": str(box), "CLAUDE_PID": str(os.getpid()),
            "VNX_MSG_DIR": str(messages_dir(box)), "VNX_MSG_ROLES_FILE": str(box / "roles.json"),
            "VNX_T0_ROTATION_STATE_DIR": str(box / "rot"), "VNX_MSG_ENABLED": "1"}
    payload = {"session_id": SID, "cwd": str(box / "project"), **(payload or {})}
    return subprocess.run([shutil.which("bash"), str(box / HOOK), event],
                          env={k: v for k, v in {**base, **env}.items() if v is not None},
                          input=stdin or json.dumps(payload), capture_output=True, text=True, timeout=30)


def result(done):
    return done.returncode, done.stdout, done.stderr


def test_whole_chain_with_the_real_modules(box):
    out = json.loads(run(box, "start").stdout)["hookSpecificOutput"]
    assert [(line["event"], line["session"]) for line in ledger(box)] == [("listener", SID)]
    target = agent_messages.read_fold(messages_dir(box)).listeners[ROLE]
    rung = bell.bell_path(messages_dir(box), ROLE)
    assert out["watchPaths"] == [str(rung)]
    assert bell.ring(messages_dir(box), target) == ("unverified", "none") and rung.is_file()
    mine = {"file_path": str(rung)}
    assert result(run(box, "changed", mine)) == (2, "", 'Post for demo/t0: run "vnx msg inbox"\n')
    for payload, env in [({**mine, "session_id": "other"}, {}), (mine, {"CLAUDE_CODE_SESSION_ID": "other"}),
                         ({"file_path": str(bell.bell_path(messages_dir(box), "demo/t1"))}, {})]:
        assert result(run(box, "changed", payload, **env)) == (0, "", ""), (payload, env)
    assert result(run(box, "end", {"reason": "clear"})) == (0, "", "") and len(ledger(box)) == 1
    assert result(run(box, "end", {"reason": "exit"})) == (0, "", "")
    assert ledger(box)[-1]["action"] == "released"
    assert result(run(box, "changed", mine)) == (0, "", "")


def test_refused_listen_and_a_directory_without_a_role(box):
    assert result(run(box, "start", CLAUDE_PID=None)) == (
        0, "[vnx msg] demo/t0: session_unknown (CLAUDE_PID is not set). "
           "This session does not hold the role and gets no ring.\n", "")
    for event in ("start", "changed", "end"):
        assert result(run(box, event, {"cwd": str(box)})) == (0, "", ""), event


def break_ledger(box):
    path = messages_dir(box) / "messages.ndjson"
    path.unlink()
    path.mkdir()


def break_config(box):
    (box / ".vnx").mkdir(exist_ok=True)
    (box / ".vnx" / "config.json").write_text("{")


def hang_vnx(box):
    # A stand-in that sleeps: the real listen and release cannot be made to hang. The limit is patched.
    (box / "bin" / "vnx").write_text("exec sleep 5\n")
    module = box / "scripts/lib/agent_message_bell.py"
    module.write_text(module.read_text().replace("MSG_TIMEOUT_S = 8", "MSG_TIMEOUT_S = 0.5"))


FAILURES = {
    "ledger-changed": ("changed", break_ledger, {}, "LedgerUnreadable"),
    "ledger-end": ("end", break_ledger, {}, "LedgerUnreadable"),
    "module": ("start", lambda box: (box / "scripts/lib/agent_message_roles.py").unlink(), {},
               "ModuleNotFoundError"),
    "roles": ("start", lambda box: (box / "roles.json").write_text("{"), {}, "roles_invalid"),
    "key": ("start", break_config, {}, "roles_invalid"),
    "refused": ("end", lambda box: None, {"CLAUDE_PID": None}, "session_unknown"),
    "release-timeout": ("end", hang_vnx, {}, "TimeoutExpired"),
    "listen-timeout": ("start", hang_vnx, {}, "TimeoutExpired"),
    "stdin": ("start", lambda box: None, {"stdin": "{not json"}, "JSONDecodeError"),
    "event": ("bogus", lambda box: None, {"stdin": "{not json"}, "JSONDecodeError"),
}


@pytest.mark.parametrize("event, damage, extra, what", FAILURES.values(), ids=FAILURES)
def test_a_failure_is_one_line_and_exit_1_unless_the_hook_is_off(box, event, damage, extra, what):
    assert run(box, "start").returncode == 0
    damage(box)
    payload = {"file_path": str(bell.bell_path(messages_dir(box), ROLE))}
    name = "unknown" if event == "bogus" else event
    assert result(run(box, event, payload, **extra)) == (1, "", f"[vnx msg] doorbell {name} failed: {what}\n")
    for off in ({"VNX_DISPATCH_ID": "d1"}, {"VNX_MSG_ENABLED": "0"}):
        assert result(run(box, event, payload, **extra, **off)) == (0, "", ""), off


def test_shell_reports_when_python_or_lib_is_missing(box, tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "dirname").symlink_to(shutil.which("dirname"))
    line = "[vnx msg] doorbell hook could not run (exit {})\n"
    assert result(run(box, "start", PATH=str(tools))) == (1, "", line.format(127))
    assert result(run(box, "start", PATH=str(tools), VNX_DISPATCH_ID="d1")) == (0, "", "")
    shutil.rmtree(box / "scripts" / "lib")
    assert result(run(box, "start")) == (1, "", line.format(1))


def test_doorbell_off_stops_only_the_bell(box):
    off = {"VNX_MSG_DOORBELL": "0"}
    assert result(run(box, "start", **off)) == (0, "", "")
    assert ledger(box)[-1]["action"] == "registered"
    mine = {"file_path": str(bell.bell_path(messages_dir(box), ROLE))}
    assert result(run(box, "changed", mine, **off)) == (0, "", "")
    assert result(run(box, "end", **off)) == (0, "", "")
    assert ledger(box)[-1]["action"] == "released"


@pytest.mark.parametrize("proof, age, expected", [
    ({"to_session": SID}, 0, True), ({"to_session": "other"}, 0, False),
    ("{broken", 0, False), ({"to_session": SID}, 3700, False)])
def test_run_id_comes_only_from_a_recent_takeover_of_this_session(box, proof, age, expected):
    path = box / "rot" / "rotation-1" / "takeover.json"
    path.parent.mkdir(parents=True)
    path.write_text(proof if isinstance(proof, str) else json.dumps({"run_id": "rotation-1", **proof}))
    os.utime(path, (path.stat().st_mtime - age,) * 2)
    run(box, "start")
    assert (box / "calls").read_text() == ("msg listen --run-id rotation-1\n" if expected else "msg listen\n")


def listener(harness, **extra):
    return SimpleNamespace(**{"role": ROLE, "session": "thread-1", "harness": harness, "action": "registered", **extra})


def test_ring_claude_replaces_only_the_target_bell(tmp_path):
    own = bell.bell_path(tmp_path, "other/t0")
    own.parent.mkdir()
    own.write_text("mine")
    assert bell.ring(tmp_path, listener("claude_code")) == ("unverified", "none")
    assert bell.bell_path(tmp_path, ROLE).read_text() and own.read_text() == "mine"
    assert bell.ring(tmp_path, listener("claude_code", role="../x")) == ("failed", "command_failed")
    for nobody in (None, listener("unknown"), listener("codex", action="released")):
        assert bell.ring(tmp_path, nobody) == ("failed", "listener_gone")


@pytest.mark.parametrize("body, expected", [
    ('printf "%s\\n" "$@" > "$0.argv"', ("unverified", "none")), ("exit 1", ("failed", "command_failed")),
    ("exec sleep 5", ("failed", "timeout")), (None, ("failed", "command_missing"))])
def test_ring_codex(tmp_path, monkeypatch, body, expected):
    fake = tmp_path / "codex"
    if body:
        fake.write_text(f"#!/bin/sh\n{body}\n")
        fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/bin" if body else str(tmp_path))
    assert bell.ring(tmp_path, listener("codex"), timeout_s=1) == expected
    if expected[0] == "unverified":
        assert Path(f"{fake}.argv").read_text().splitlines() == [
            "queue", "--thread", "thread-1", "--message", 'Post for demo/t0: run "vnx msg inbox"']


def test_settings_keep_the_hooks_they_had():
    hooks = json.loads((ROOT / ".claude" / "settings.json").read_text())["hooks"]
    text = json.dumps(hooks)
    for name in ("block_raw_claude_spawn", "worker_scope_enforce", "block_subagent", "session_reconcile_cleanup",
                 "session_reconcile_autoclose", "build_t0_state_hook", "stop_report_hook", "hookpin_check"):
        assert name in text
