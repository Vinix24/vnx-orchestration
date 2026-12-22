import json, os, shutil, subprocess, sys  # noqa: E401
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
import agent_message_bell as bell  # noqa: E402

ROLE, SID = "demo/t0", "5b0e6c1a"
FAKES = {
    "agent_messages": """import json, os
from pathlib import Path
from types import SimpleNamespace as N
def msg_dir(): return Path(os.environ["FAKE_DIR"])
def read_fold(d): return N(listeners={r: N(session=s) for r, s in json.loads((d / "held.json").read_text()).items()})
""",
    "agent_message_roles": """from types import SimpleNamespace as N
def load_roles(): return None
def role_for(cwd, book):
    if cwd.name != "project": raise LookupError("role_unknown")
    return N(role="demo/t0")
""",
}


@pytest.fixture
def box(tmp_path):
    """A repo copy with fakes for the modules of the other builds, and a fake `vnx` that logs its arguments."""
    lib = tmp_path / "scripts" / "lib"
    lib.mkdir(parents=True)
    for source in (ROOT / "scripts" / "lib").iterdir():
        if not source.name.startswith(("agent_message", "__")):
            (lib / source.name).symlink_to(source)
    shutil.copy(bell.__file__, lib)
    for name, code in FAKES.items():
        (lib / f"{name}.py").write_text(code)
    shutil.copytree(ROOT / "scripts" / "hooks", tmp_path / "scripts" / "hooks")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "vnx").write_text(
        'echo "$*" >> "$FAKE_DIR/calls"\n[ -n "$CLAUDE_PID" ] || { echo "session_unknown: x" >&2; exit 3; }\n')
    (tmp_path / "project").mkdir()
    (tmp_path / "held.json").write_text(json.dumps({ROLE: SID}))
    return tmp_path


def run(box, event, payload=None, **env):
    base = {"PATH": os.environ["PATH"], "HOME": str(box), "FAKE_DIR": str(box), "CLAUDE_PID": "1",
            "VNX_T0_ROTATION_STATE_DIR": str(box / "rot"), "VNX_MSG_ENABLED": "1"}
    payload = {"session_id": SID, "cwd": str(box / "project"), **(payload or {})}
    return subprocess.run(["bash", str(box / "scripts/hooks/agent_message_bell_hook.sh"), event],
                          env={k: v for k, v in {**base, **env}.items() if v is not None},
                          input=json.dumps(payload), capture_output=True, text=True, timeout=30)


def test_file_changed_rings_only_for_the_bell_of_the_held_role(box):
    mine = {"file_path": str(bell.bell_path(box, ROLE))}
    done = run(box, "changed", mine)
    assert (done.returncode, done.stderr) == (2, 'Post for demo/t0: run "vnx msg inbox"\n')
    for payload, env in [(mine, {"VNX_MSG_ENABLED": "0"}), (mine, {"VNX_MSG_DOORBELL": "0"}),
                         (mine, {"VNX_DISPATCH_ID": "d1"}), ({**mine, "session_id": "other"}, {}),
                         (mine, {"CLAUDE_CODE_SESSION_ID": "other"}),
                         ({"file_path": str(bell.bell_path(box, "demo/t1"))}, {})]:
        quiet = run(box, "changed", payload, **env)
        assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, "", ""), (payload, env)


def test_session_start_and_end(box):
    for env in ({}, {"CLAUDE_CODE_SESSION_ID": SID}):
        out = json.loads(run(box, "start", **env).stdout)["hookSpecificOutput"]
        assert out["watchPaths"] == [str(bell.bell_path(box, ROLE))]
    refused = run(box, "start", CLAUDE_PID=None)
    assert (refused.returncode, refused.stdout) == (0, "[vnx msg] demo/t0: session_unknown (CLAUDE_PID is not "
                                                    "set). This session does not hold the role and gets no ring.\n")
    for payload, env in [({}, {"VNX_DISPATCH_ID": "d1"}), ({"cwd": str(box)}, {}), ({"session_id": None}, {})]:
        assert run(box, "start", payload, CLAUDE_PID=None, **env).stdout == ""
    (box / "calls").unlink()
    run(box, "end", {"reason": "clear"})
    assert not (box / "calls").exists()
    run(box, "end", {"reason": "exit"})
    assert (box / "calls").read_text() == "msg release\n"
    broken = subprocess.run(["bash", str(box / "scripts/hooks/agent_message_bell_hook.sh"), "start"],
                            input="{not json", capture_output=True, text=True, timeout=30)
    assert (broken.returncode, broken.stdout) == (0, "")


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


@pytest.mark.skipif(not (ROOT / "scripts/lib/agent_messages.py").exists()
                    or not (ROOT / "scripts/lib/agent_message_roles.py").exists(),
                    reason="needs agent_messages and agent_message_roles")
def test_real_modules_offer_what_the_hook_calls():
    import agent_message_roles
    import agent_messages

    assert all(callable(f) for f in (agent_messages.msg_dir, agent_messages.read_fold,
                                     agent_message_roles.load_roles, agent_message_roles.role_for))
