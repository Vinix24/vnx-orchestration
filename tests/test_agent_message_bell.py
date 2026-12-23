import json, os, shutil, subprocess, sys  # noqa: E401
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
import agent_message_bell as bell, agent_messages  # noqa: E401, E402
import guard_install  # noqa: E402
from test_agent_messages import put  # noqa: E402

ROLE, SID = "demo/t0", "5b0e6c1a"
HOOK = "scripts/hooks/agent_message_bell_hook.sh"
RUN = "rotation-20261222-150000-4242"


@pytest.fixture
def box(tmp_path):
    """An empty HOME with a roles file and messages turned on; the hook, ``vnx`` and ``msg`` are this checkout's."""
    (tmp_path / "project").mkdir()
    role = {"role": ROLE, "dir": str(tmp_path / "project"), "accounts": ["vnx"], "max_class": "own"}
    (tmp_path / "roles.json").write_text(json.dumps({"version": 1, "roles": [role], "routes": []}))
    put(messages_dir(tmp_path), {"message_id": None, "event": "switch", "project_id": None, "state": "on"})
    return tmp_path


def copy(box):
    """The hook and its modules in ``box``, for the cases that damage one."""
    # Copies, not links: a module that resolves its own path would put the real lib back on sys.path.
    for part in ("lib", "hooks"):
        shutil.copytree(ROOT / "scripts" / part, box / "scripts" / part, ignore=shutil.ignore_patterns("__pycache__"))
    return box


def messages_dir(box):
    return box / ".vnx-data" / "_messages"


def ledger(box):
    return [json.loads(line) for line in (messages_dir(box) / "messages.ndjson").read_text().splitlines()]


def listeners(box):
    return [line for line in ledger(box) if line["event"] == "listener"]


def run(box, event, payload=None, *, stdin=None, root=ROOT, argv=None, **env):
    base = {"PATH": os.environ["PATH"], "HOME": str(box), "CLAUDE_PID": str(os.getpid()),
            "VNX_MSG_DIR": str(messages_dir(box)), "VNX_MSG_ROLES_FILE": str(box / "roles.json"),
            "VNX_T0_ROTATION_STATE_DIR": str(box / "rot"), "VNX_MSG_ENABLED": "1"}
    payload = {"session_id": SID, "cwd": str(box / "project"), **(payload or {})}
    return subprocess.run(argv or [shutil.which("bash"), str(root / HOOK), event], cwd=payload["cwd"],
                          env={k: v for k, v in {**base, **env}.items() if v is not None},
                          input=stdin or json.dumps(payload), capture_output=True, text=True, timeout=30)


def result(done):
    return done.returncode, done.stdout, done.stderr


def test_whole_chain_with_the_real_modules(box):
    out = json.loads(run(box, "start").stdout)["hookSpecificOutput"]
    assert [line["session"] for line in listeners(box)] == [SID]
    target = agent_messages.read_fold(messages_dir(box)).listeners[ROLE]
    rung = bell.bell_path(messages_dir(box), ROLE)
    assert out["watchPaths"] == [str(rung)]
    assert bell.ring(messages_dir(box), target) == ("unverified", "none") and rung.is_file()
    mine = {"file_path": str(rung)}
    assert result(run(box, "changed", mine)) == (2, "", 'Post for demo/t0: run "vnx msg inbox"\n')
    for payload, env in [({**mine, "session_id": "other"}, {}), (mine, {"CLAUDE_CODE_SESSION_ID": "other"}),
                         ({"file_path": str(bell.bell_path(messages_dir(box), "demo/t1"))}, {})]:
        assert result(run(box, "changed", payload, **env)) == (0, "", ""), (payload, env)
    assert result(run(box, "end", {"reason": "clear"})) == (0, "", "") and len(listeners(box)) == 1
    assert result(run(box, "end", {"reason": "exit"})) == (0, "", "")
    assert ledger(box)[-1]["action"] == "released"
    assert result(run(box, "changed", mine)) == (0, "", "")


def test_refused_listen_and_a_directory_without_a_role(box):
    assert result(run(box, "start", CLAUDE_PID=None)) == (
        0, "[vnx msg] demo/t0: session_unknown (CLAUDE_PID is not set). "
           "This session does not hold the role and gets no ring.\n", "")
    for event in ("start", "changed", "end"):
        assert result(run(box, event, {"cwd": str(box)})) == (0, "", ""), event
    # A role directory that is no VNX project has no rotation directory: it registers without a run id.
    assert result(run(box, "start", VNX_T0_ROTATION_STATE_DIR=None)) == (0, result(run(box, "start"))[1], "")
    assert (listeners(box)[-1]["session"], listeners(box)[-1]["run_id"]) == (SID, None)


def break_ledger(box):
    path = messages_dir(box) / "messages.ndjson"
    path.unlink()
    path.mkdir()


def break_config(box):
    (box / ".vnx").mkdir(exist_ok=True)
    (box / ".vnx" / "config.json").write_text("{")


def patch(box, old, new):
    module = box / "scripts/lib/agent_message_bell.py"
    module.write_text(module.read_text().replace(old, new))
    return box


def hang_vnx(box):
    # The one stand-in for bin/vnx: the real listen and release cannot be made to hang. The limit is patched.
    (copy(box) / "bin").mkdir()
    (box / "bin" / "vnx").write_text("exec sleep 5\n")
    return patch(box, "MSG_TIMEOUT_S = 8", "MSG_TIMEOUT_S = 0.5")


FAILURES = {
    "ledger-changed": ("changed", break_ledger, {}, "LedgerUnreadable"),
    "ledger-end": ("end", break_ledger, {}, "LedgerUnreadable"),
    "module": ("start", lambda box: (copy(box) / "scripts/lib/agent_message_roles.py").unlink() or box, {},
               "ModuleNotFoundError"),
    "rotation": ("start", lambda box: patch(copy(box), "import t0_rotation_state\n", "raise RuntimeError\n"), {},
                 "RuntimeError"),
    "rotation-dir": ("start", lambda box: (box / "rot").write_text(""), {}, "NotADirectoryError"),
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
    root = damage(box)
    extra = {**extra, "root": root} if isinstance(root, Path) else extra
    before = listeners(box) if not event == "changed" and damage is not break_ledger else None
    payload = {"file_path": str(bell.bell_path(messages_dir(box), ROLE))}
    name = "unknown" if event == "bogus" else event
    assert result(run(box, event, payload, **extra)) == (1, "", f"[vnx msg] doorbell {name} failed: {what}\n")
    assert before is None or listeners(box) == before
    for off in ({"VNX_DISPATCH_ID": "d1"}, {"VNX_MSG_ENABLED": "0"}):
        assert result(run(box, event, payload, **extra, **off)) == (0, "", ""), off


def test_shell_reports_when_python_or_lib_is_missing(box, tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "dirname").symlink_to(shutil.which("dirname"))
    copy(box)
    line = "[vnx msg] doorbell hook could not run (exit {})\n"
    assert result(run(box, "start", root=box, PATH=str(tools))) == (1, "", line.format(127))
    assert result(run(box, "start", root=box, PATH=str(tools), VNX_DISPATCH_ID="d1")) == (0, "", "")
    shutil.rmtree(box / "scripts" / "lib")
    assert result(run(box, "start", root=box)) == (1, "", line.format(1))


def test_doorbell_off_stops_only_the_bell(box):
    off = {"VNX_MSG_DOORBELL": "0"}
    assert result(run(box, "start", **off)) == (0, "", "")
    assert ledger(box)[-1]["action"] == "registered"
    mine = {"file_path": str(bell.bell_path(messages_dir(box), ROLE))}
    assert result(run(box, "changed", mine, **off)) == (0, "", "")
    assert result(run(box, "end", **off)) == (0, "", "")
    assert ledger(box)[-1]["action"] == "released"


def prove(box, data, run_id=RUN, age=0):
    """``takeover.json`` from ``s-old`` to this session; a dict overrides fields, ``None`` leaves no file."""
    path = box / "rot" / run_id / "takeover.json"
    path.parent.mkdir(parents=True)
    if data is None:
        return
    base = {"run_id": run_id, "role_dir": str(box / "project"), "from_session": "s-old", "to_session": SID}
    path.write_text(data if isinstance(data, str) else json.dumps({**base, **data}))
    os.utime(path, (path.stat().st_mtime - age,) * 2)


@pytest.mark.parametrize("data, age, used", [
    ({}, 0, True), ({"to_session": "other"}, 0, False), ({}, 3700, False), ("{broken", 3700, False), (None, 0, False)])
def test_run_id_comes_only_from_a_recent_takeover_of_this_session(box, data, age, used):
    run(box, "start", {"session_id": "s-old"})
    prove(box, data, age=age)
    assert run(box, "start").returncode == 0
    last = listeners(box)[-1]
    assert (last["session"], last["run_id"]) == (SID, RUN if used else None)


@pytest.mark.parametrize("proofs, what", [
    (["{broken"], "unreadable"), (["[]"], "unreadable"), (['{"run_id": "x"}'], "unreadable"),
    ([{"to_session": None}], "unreadable"), ([{"to_session": 7}], "unreadable"),
    ([{"run_id": "rotation-other"}], "unreadable"), ([{}, {}], "ambiguous")])
def test_a_recent_proof_that_cannot_decide_fails_and_listen_does_not_run(box, proofs, what):
    for number, data in enumerate(proofs):
        prove(box, data, run_id=f"{RUN}{number}")
    assert result(run(box, "start")) == (1, "", f"[vnx msg] doorbell start failed: rotation_proof_{what}\n")
    assert listeners(box) == []


@pytest.mark.parametrize("damage, code", [
    (lambda box: (messages_dir(box) / "messages.ndjson").chmod(0o400), "ledger_not_written"),
    (break_ledger, "ledger_unreadable")], ids=["exit-4", "exit-5"])
def test_a_ledger_exit_of_listen_is_named(box, damage, code):
    damage(box)
    line = f"[vnx msg] demo/t0: {code}. This session does not hold the role and gets no ring.\n"
    assert result(run(box, "start")) == (0, line, "")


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


EVENTS, ACCOUNTS = ("SessionStart", "SessionEnd", "FileChanged"), (".claude", ".claude-second")


@pytest.fixture
def home(box):
    """``box`` as the HOME of two accounts with the bell on; ``vnx`` writes down each call and runs the real one."""
    for name in ("bin", ".vnx-system", ".vnx", "client", "private", *ACCOUNTS):
        (box / name).mkdir()
    (copy(box) / ".vnx-system" / "current").symlink_to(box)
    (box / "bin" / "vnx").write_text(f'echo "$*" >> "$HOME/calls"\nexec bash "{ROOT}/bin/vnx" "$@"\n')
    default = {"projects": [{"project_id": "demo", "path": str(box / "project")}]}  # a user-level call must not use it
    (box / ".vnx/projects.json").write_text(json.dumps(default))
    for account in ACCOUNTS:
        (box / account / "settings.json").write_text("{}")
    assert guard_install.run_install(home=box, config_dirs=[], dry_run=False, out=sys.stderr, bell="on") == 0
    return box


def user(home, event, folder="project", account=".claude", **extra):
    """The result of the installed command string of ``event``, run in ``folder`` as Claude Code does."""
    command = json.loads((home / account / "settings.json").read_text())["hooks"][event][0]["hooks"][0]["command"]
    payload = {"cwd": str(home / folder), "file_path": str(bell.bell_path(messages_dir(home), ROLE))}
    return result(run(home, None, payload, argv=["sh", "-c", command], CLAUDE_CONFIG_DIR=str(home / account), **extra))


def silent(home, folder, **extra):
    snapshot = lambda: {str(path): path.is_file() and path.read_bytes() for path in home.rglob("*")}  # noqa: E731
    before = snapshot()
    for account, event in [(a, e) for a in ACCOUNTS for e in EVENTS]:
        assert user(home, event, folder, account, **extra) == (0, "", ""), (account, event)
    assert snapshot() == before


@pytest.mark.parametrize("folder", ["client", "private"])
def test_user_level_does_nothing_outside_the_role_folders(home, folder):
    silent(home, folder)
    silent(home, folder, stdin="{not json", VNX_MSG_ENABLED="no-bool")
    (home / "scripts/lib/atomic_io.py").unlink()  # a failure before the role is known shows nothing either
    silent(home, folder)
    (home / HOOK).unlink()
    silent(home, folder)


@pytest.mark.parametrize("name", ["", "missing.json", "broken.json"])
def test_user_level_without_a_usable_roles_file_does_nothing(home, name):
    (home / "broken.json").write_text("{")
    silent(home, "project", VNX_MSG_ROLES_FILE=name and str(home / name))


def test_user_level_listens_once_and_wakes_in_the_folder_of_the_role(home):
    code, out, err = user(home, "SessionStart")
    assert (code, err, (home / "calls").read_text()) == (0, "", "msg listen\n")
    assert json.loads(out)["hookSpecificOutput"]["watchPaths"] == [str(bell.bell_path(messages_dir(home), ROLE))]
    assert user(home, "FileChanged") == (2, "", 'Post for demo/t0: run "vnx msg inbox"\n')
    assert user(home, "SessionEnd", stdin="{")[2] == "[vnx msg] doorbell end failed: JSONDecodeError\n"
    assert user(home, "SessionEnd") == (0, "", "") and ledger(home)[-1]["action"] == "released"


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_user_level_leaves_the_bell_to_a_project_that_names_the_hook(home, name):
    own = home / "project" / ".claude" / name
    own.parent.mkdir()
    shutil.copy(ROOT / ".claude" / "settings.json", own)
    silent(home, "project")
    own.write_text("{")
    silent(home, "project", VNX_MSG_ENABLED="0")
    assert user(home, "SessionStart") == (1, "", "[vnx msg] doorbell start failed: project_settings_unreadable\n")
    shutil.copy(home / ".claude" / "settings.json", own)  # HOME as a role folder: only the user-level entry is there
    assert user(home, "SessionStart")[0] == 0 and len(listeners(home)) == 1


@pytest.mark.parametrize("kept", [("start",), ("end",), ("changed",), ("start", "end", "changed"), ()], ids="-".join)
def test_a_project_silences_only_the_events_it_names_the_hook_for(home, kept):
    hooks = json.loads((ROOT / ".claude" / "settings.json").read_text())["hooks"]
    own = {event: hooks[event] for event, word in guard_install.BELL_EVENTS if word in kept}
    own = own or {"SessionStart": hooks["FileChanged"]}  # no word kept: an entry with another word covers none
    (home / "project/.claude").mkdir()
    (home / "project/.claude/settings.json").write_text(json.dumps({"hooks": own}))
    assert run(home, "start").returncode == 0  # a listener, so changed and end have something to do
    assert (user(home, "SessionStart")[1] == "") == ("start" in kept)
    assert (user(home, "FileChanged")[0] == 0) == ("changed" in kept)
    assert user(home, "SessionEnd")[0] == 0 and (ledger(home)[-1]["action"] == "released") != ("end" in kept)
