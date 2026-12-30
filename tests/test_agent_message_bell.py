import fcntl, json, os, shutil, subprocess, sys, time  # noqa: E401
from datetime import datetime, timezone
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
    (tmp_path / ".vnx").mkdir()
    (tmp_path / ".vnx" / "content_boundary.json").write_text('{"version": 1}')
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


TOLD = f"[vnx msg] This session holds the role {ROLE}."


def started(box, payload=None, **extra):
    done = run(box, "start", payload, **extra)
    assert done.returncode == 0 and done.stderr == ""
    return json.loads(done.stdout)["hookSpecificOutput"]  # fails on a second object


@pytest.mark.parametrize("again", [{"session_id": "after-clear", "source": "clear"}, {"source": "compact"}],
                         ids=["clear", "compact"])
def test_the_text_and_the_watch_come_at_every_start(box, again):
    first = started(box)
    assert first["watchPaths"] == [str(bell.bell_path(messages_dir(box), ROLE))]
    assert first["additionalContext"].startswith(TOLD) and "vnx msg send --to <role>" in first["additionalContext"]
    assert started(box, again) == first


def test_a_text_that_cannot_be_built_leaves_the_bell(box):
    (copy(box) / "scripts/lib/agent_message_hint.py").write_text("raise RuntimeError('/secret/path')\n")
    (box / "bin").mkdir()
    (box / "bin" / "vnx").write_text(f'exec bash "{ROOT}/bin/vnx" "$@"\n')  # the copy has no ``vnx`` of its own
    said = started(box, root=box)
    assert said["watchPaths"] == [str(bell.bell_path(messages_dir(box), ROLE))]
    assert said["additionalContext"] == bell.HINT_UNREADABLE and "\n" not in bell.HINT_UNREADABLE


@pytest.mark.parametrize("where, extra", [("", {}), ("project", {"VNX_MSG_ENABLED": "0"}),
                                          ("project", {"VNX_DISPATCH_ID": "d1"}),
                                          ("project", {"VNX_CURRENT_DISPATCH_ID": "d1"})],
                         ids=["no-role", "off", "dispatch", "current-dispatch"])
def test_no_output_at_all_at_either_level(home, where, extra):
    assert result(run(home, "start", {"cwd": str(home / where)}, **extra)) == (0, "", "")
    silent(home, where or "client", **extra)


def break_ledger(box):
    path = messages_dir(box) / "messages.ndjson"
    path.unlink()
    path.mkdir()


def break_config(box):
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
    assert result(run(box, "start", root=box, PATH=str(tools), VNX_CURRENT_DISPATCH_ID="d1")) == (0, "", "")
    shutil.rmtree(box / "scripts" / "lib")
    assert result(run(box, "start", root=box)) == (1, "", line.format(1))


@pytest.mark.parametrize("marker", ["VNX_DISPATCH_ID", "VNX_CURRENT_DISPATCH_ID"])
def test_the_module_alone_is_silent_for_either_marker(box, marker):
    module = [sys.executable, str(ROOT / "scripts/lib/agent_message_bell.py"), "start"]
    assert result(run(box, "start", argv=module, **{marker: "d1"})) == (0, "", "")
    assert not listeners(box)


def test_doorbell_off_stops_only_the_bell(box):
    off = {"VNX_MSG_DOORBELL": "0"}
    said = started(box, **off)
    assert "watchPaths" not in said and said["additionalContext"].startswith(TOLD)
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


EVENTS, ACCOUNTS = tuple(event for event, _ in guard_install.BELL_EVENTS), (".claude", ".claude-second")


@pytest.fixture
def home(box):
    """``box`` as the HOME of two accounts with the bell on; ``vnx`` writes down each call and runs the real one."""
    for name in ("bin", ".vnx-system", ".vnx", "client", "private", *ACCOUNTS):
        (box / name).mkdir(exist_ok=True)
    (copy(box) / ".vnx-system" / "current").symlink_to(box)
    (box / "bin" / "vnx").write_text(f'echo "$*" >> "$HOME/calls"\nexec bash "{ROOT}/bin/vnx" "$@"\n')
    default = {"projects": [{"project_id": "demo", "path": str(box / "project")}]}  # a user-level call must not use it
    (box / ".vnx/projects.json").write_text(json.dumps(default))
    for account in ACCOUNTS:
        (box / account / "settings.json").write_text("{}")
    assert guard_install.run_install(home=box, config_dirs=[], dry_run=False, out=sys.stderr, bell="on") == 0
    return box


def installed(home, event, account=".claude"):
    """The command of the bell entry of ``event``; ``PreToolUse`` holds the guard too."""
    groups = json.loads((home / account / "settings.json").read_text())["hooks"][event]
    (own,) = [hook["command"] for group in groups for hook in group["hooks"] if guard_install.is_bell_hook(hook)]
    return own


def user(home, event, folder="project", account=".claude", source=None, **extra):
    """The result of the installed command string of ``event``, run in ``folder`` as Claude Code does."""
    command = installed(home, event, account)
    payload = {"source": source, "cwd": str(home / folder), "file_path": str(bell.bell_path(messages_dir(home), ROLE))}
    return result(run(home, None, payload, argv=["sh", "-c", command], CLAUDE_CONFIG_DIR=str(home / account), **extra))


def silent(home, folder, **extra):
    snapshot = lambda: {str(path): path.is_file() and path.read_bytes() for path in home.rglob("*")}  # noqa: E731
    before = snapshot()
    for account, event in [(a, e) for a in ACCOUNTS for e in EVENTS]:
        assert user(home, event, folder, account, **extra) == (0, "", ""), (account, event)
    assert snapshot() == before


@pytest.mark.parametrize("folder, roles", [("client", "roles.json"), ("private", "roles.json"),
                                           ("project", ""), ("project", "missing.json"), ("project", "broken.json")])
def test_user_level_does_nothing_without_a_role_folder(home, folder, roles):
    (home / "broken.json").write_text("{")
    named = {"VNX_MSG_ROLES_FILE": roles and str(home / roles)}
    silent(home, folder, **named)
    silent(home, folder, stdin="{not json", VNX_MSG_ENABLED="no-bool", **named)
    (home / "scripts/lib/atomic_io.py").unlink()  # a failure before the role is known shows nothing either
    silent(home, folder, **named)
    (home / HOOK).unlink()
    silent(home, folder, **named)


@pytest.mark.parametrize("kept", [("start",), ("end",), ("changed",), ("start", "end", "changed"), ()], ids="-".join)
def test_a_project_silences_only_the_events_it_names_the_hook_for(home, kept):
    hooks = json.loads((ROOT / ".claude" / "settings.json").read_text())["hooks"]
    own = {event: hooks[event] for event, word in guard_install.BELL_EVENTS if word in kept}  # none for ``send``
    own = own or {"SessionStart": hooks["FileChanged"]}  # no word kept: an entry with another word covers none
    (home / "project/.claude").mkdir()
    (home / "project/.claude/settings.json").write_text(json.dumps({"hooks": own}))
    assert run(home, "start").returncode == 0  # a listener, so changed and end have something to do
    assert (user(home, "SessionStart")[1] == "") == ("start" in kept)
    assert (user(home, "FileChanged")[0] == 0) == ("changed" in kept)
    assert user(home, "SessionEnd")[0] == 0 and (ledger(home)[-1]["action"] == "released") != ("end" in kept)


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_unreadable_project_settings_fail_only_the_user_level_in_a_role_folder(home, name):
    (home / "project/.claude").mkdir()
    shutil.copy(ROOT / ".claude" / "settings.json", home / "project/.claude" / name)
    silent(home, "project")
    (home / "project/.claude" / name).write_text("{")
    silent(home, "project", VNX_MSG_ENABLED="0")
    assert user(home, "SessionStart") == (1, "", "[vnx msg] doorbell start failed: project_settings_unreadable\n")
    shutil.copy(home / ".claude" / "settings.json", home / "project/.claude" / name)  # only the user-level entry is there
    assert user(home, "SessionStart")[0] == 0 and len(listeners(home)) == 1


ENTRIES = {  # changes to the group and to the entry, and whether it silences; None removes the field
    "star": ({"matcher": "*"}, {}, True),
    "braces": ({}, {"command": f'f={guard_install.BELL_HOOK}; exec bash "${{f}}" start'}, True),
    "resume": ({"matcher": "resume"}, {}, False),
    "null": ({"matcher": None}, {}, False),
    "no-type": ({}, {"type": None}, False),
    "prompt": ({}, {"type": "prompt"}, False),
    "condition": ({}, {"if": "Bash(git *)"}, False),
}


@pytest.mark.parametrize("group, entry, silences", ENTRIES.values(), ids=ENTRIES)
def test_only_an_entry_that_surely_runs_silences_the_user_level(tmp_path, group, entry, silences):
    own = {"type": "command", "command": f'f={guard_install.BELL_HOOK}; exec bash "$f" start', **entry}
    (tmp_path / ".claude").mkdir()
    hooks = {"SessionStart": [{**group, "hooks": [{k: v for k, v in own.items() if v is not None}]}]}
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"hooks": hooks}))
    assert bell._project_rings(str(tmp_path), "start") is silences


def test_both_levels_acting_on_one_call_does_no_harm(home):
    hooks = json.loads((ROOT / ".claude" / "settings.json").read_text())["hooks"]
    for event in [event for event, word in guard_install.BELL_EVENTS if word != "send"]:
        hooks[event] = [{**group, "matcher": "resume"} for group in hooks[event]]
    (home / "project/.claude").mkdir()
    (home / "project/.claude/settings.json").write_text(json.dumps({"hooks": hooks}))
    started = user(home, "SessionStart", source="startup")  # the matcher does not let the project hook run here
    assert started[::2] == (0, "") and len(listeners(home)) == 1
    assert json.loads(started[1])["hookSpecificOutput"]["watchPaths"] == [str(bell.bell_path(messages_dir(home), ROLE))]
    assert run(home, "start", {"source": "resume"}).returncode == 0 and len(listeners(home)) == 1
    assert (home / "calls").read_text() == "msg listen\n"  # the user-level call went through ``vnx msg``
    assert user(home, "SessionEnd", stdin="{")[2] == "[vnx msg] doorbell end failed: JSONDecodeError\n"
    rung = {"file_path": str(bell.bell_path(messages_dir(home), ROLE))}
    before = ledger(home)
    assert result(run(home, "changed", rung)) == user(home, "FileChanged") == (2, "", 'Post for demo/t0: run "vnx msg inbox"\n')
    assert ledger(home) == before
    assert both(home, home / "client", level=user) == [watched(home), RINGS]  # outside every role folder
    # The other call releases between the look at the ledger and the release of this one: run the release twice.
    (home / "bin/vnx").write_text(f'bash "{ROOT}/bin/vnx" "$@"\nexec bash "{ROOT}/bin/vnx" "$@"\n')
    assert user(home, "SessionEnd") == (0, "", "")
    assert result(run(home, "end")) == (0, "", "")
    assert [line["action"] for line in listeners(home)] == ["registered", "released"]


def test_the_hook_of_this_checkout_holds_the_mark_that_bell_on_looks_for():
    assert guard_install.BELL_USER_MARK in (ROOT / HOOK).read_text(encoding="utf-8")


PEER, PEER_SID, NAME = "demo/t1", "9c2d-peer", "nightly-porter"
BODY = "the-body-of-the-message"


@pytest.fixture
def pair(box):
    """``box`` with a route from ``demo/t0`` to ``demo/t1``, a listener on each and the session record of the peer.
    The peer is this process and the sender the parent of it, so both live."""
    (box / "peer").mkdir()
    roles = [{"role": name, "dir": str(box / folder), "accounts": ["vnx"], "max_class": "own"}
             for name, folder in ((ROLE, "project"), (PEER, "peer"))]
    (box / "roles.json").write_text(json.dumps({"version": 1, "roles": roles,
                                                "routes": [{"from": ROLE, "to": PEER}]}))
    assert run(box, "start", CLAUDE_PID=str(os.getppid())).returncode == 0
    assert run(box, "start", {"session_id": PEER_SID, "cwd": str(box / "peer")}).returncode == 0
    record(box, os.getpid(), {"name": NAME, "sessionId": PEER_SID, "other": 1})
    return box


def record(box, pid, data, account=".claude"):
    path = box / account / "sessions" / f"{pid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def sock(pid=None):
    return f"uds:/some/dir/{pid or os.getpid()}.sock"


def send(box, to, extra=None, **env):
    payload = {"hook_event_name": "PreToolUse", "tool_name": "SendMessage",
               "tool_input": {"to": to, "message": BODY}, **(extra or {})}
    return result(run(box, "send", payload, **env))


@pytest.mark.parametrize("to", [sock(), NAME, f"{NAME} [a1b2]"], ids=["socket", "name", "name-ref"])
def test_a_send_to_a_session_with_a_role_gets_a_hint_and_no_decision(pair, to):
    code, out, err = send(pair, to)
    assert (code, err) == (0, "")
    said = json.loads(out)["hookSpecificOutput"]
    assert set(said) == {"hookEventName", "additionalContext"} and said["hookEventName"] == "PreToolUse"
    assert f"holds the role {PEER}." in said["additionalContext"]
    assert f"vnx msg send --to {PEER} --kind" in said["additionalContext"]
    assert "permissionDecision" not in out and NAME not in out and BODY not in out and "uds:" not in out


def test_the_installed_user_level_command_gives_the_hint(home):
    (home / "peer").mkdir()
    roles = [{"role": name, "dir": str(home / folder), "accounts": ["vnx"], "max_class": "own"}
             for name, folder in ((ROLE, "project"), (PEER, "peer"))]
    (home / "roles.json").write_text(json.dumps({"version": 1, "roles": roles,
                                                 "routes": [{"from": ROLE, "to": PEER}]}))
    assert run(home, "start", CLAUDE_PID=str(os.getppid())).returncode == 0
    assert run(home, "start", {"session_id": PEER_SID, "cwd": str(home / "peer")}).returncode == 0
    (home / "project/.claude").mkdir()  # a project that registers the three words does not silence ``send``
    shutil.copy(ROOT / ".claude" / "settings.json", home / "project/.claude")
    payload = {"cwd": str(home / "project"), "tool_input": {"to": sock(), "message": BODY}}
    done = run(home, None, payload, argv=["sh", "-c", installed(home, "PreToolUse")])
    assert done.returncode == 0 and f"--to {PEER} " in done.stdout


def released(box, folder, sid, pid):
    assert result(run(box, "end", {"session_id": sid, "cwd": str(box / folder), "reason": "exit"},
                      CLAUDE_PID=str(pid))) == (0, "", "")


def other_start_time(box):
    line = agent_messages.read_fold(messages_dir(box)).listeners[PEER]
    put(messages_dir(box), {"message_id": None, "event": "listener", "project_id": "demo", "role": PEER,
                            "action": "renewed", "session": PEER_SID, "harness": line.harness,
                            "account": line.account, "pid": line.pid, "pid_started": "Thu Jan  1 00:00:00 1970",
                            "generation": len(ledger(box)) + 1, "run_id": None, "decision": None})


def no_route(box):
    data = json.loads((box / "roles.json").read_text())
    (box / "roles.json").write_text(json.dumps({**data, "routes": []}))


SILENT = {
    "off": (None, sock(), {}, {"VNX_MSG_ENABLED": "0"}),
    "dispatch": (None, sock(), {}, {"VNX_DISPATCH_ID": "d1"}),
    "subagent": (None, sock(), {"agent_id": "a1"}, {}),
    "sender-without-role": (None, sock(), {"session_id": "nobody"}, {}),
    "receiver-released": (lambda box: released(box, "peer", PEER_SID, os.getpid()), sock(), {}, {}),
    "receiver-released-name": (lambda box: released(box, "peer", PEER_SID, os.getpid()), NAME, {}, {}),
    "policy-refuses": (no_route, sock(), {}, {}),
    "other-start-time": (other_start_time, sock(), {}, {}),
    "two-names": (lambda box: record(box, 7, {"name": NAME, "sessionId": "another"}), NAME, {}, {}),
    "no-name": (lambda box: record(box, os.getpid(), {"sessionId": PEER_SID}), NAME, {}, {}),
    "no-session-id": (lambda box: record(box, os.getpid(), {"name": NAME}), NAME, {}, {}),
    "null-field": (lambda box: record(box, os.getpid(), {"name": NAME, "sessionId": None}), NAME, {}, {}),
    "not-an-object": (lambda box: record(box, 7, "[]"), NAME, {}, {}),
    "broken-record": (lambda box: record(box, 7, "{"), NAME, {}, {}),
    "no-sessions-folder": (lambda box: (box / ".claude").rename(box / "gone"), NAME, {}, {}),
    "unknown-name": (None, "somebody-else", {}, {}),
    "uds-other-form": (None, f"uds:/some/dir/{os.getpid()}.pipe", {}, {}),
    "bridge": (lambda box: record(box, os.getpid(), {"name": "bridge:x", "sessionId": PEER_SID}), "bridge:x", {}, {}),
    "no-to": (None, None, {}, {}),
    "no-tool-input": (None, sock(), {"tool_input": None}, {}),
}


@pytest.mark.parametrize("damage, to, extra, env", SILENT.values(), ids=SILENT)
def test_a_send_without_proof_says_nothing(pair, damage, to, extra, env):
    if damage:
        damage(pair)
    assert send(pair, to, extra, **env) == (0, "", "")


def test_a_send_with_an_unreadable_ledger_is_one_line_and_exit_1(pair):
    break_ledger(pair)
    assert send(pair, sock()) == (1, "", "[vnx msg] doorbell send failed: LedgerUnreadable\n")


def test_a_word_the_hook_does_not_know_does_nothing(pair):
    """An older hook gets ``send`` as an unknown word, so ``--bell on`` needs no second mark."""
    before = ledger(pair)
    assert result(run(pair, "newer-word", {"tool_input": {"to": sock()}})) == (0, "", "")
    assert ledger(pair) == before


def sweep(box, when):
    line = {"message_id": None, "event": "sweep", "project_id": None, "runner": "porter", "rung": 0, "reported": 0}
    agent_messages.transact(messages_dir(box), lambda fold: [line], now=when)


def certain(pair, switch="1"):
    """Everything a refusal needs: the switch on, a fresh sweep of the fixed runner and a receiver that may read."""
    rule = {"provider": "claude", "classes": ["public", "own"], "projects": ["demo"], "decision": "B-20261222-0a1b2c3d"}
    (pair / ".vnx" / "content_boundary.json").write_text(json.dumps({"version": 1, "provider_class_rules": [rule]}))
    sweep(pair, datetime.now(timezone.utc))
    return {"VNX_MSG_REFUSE_SENDMESSAGE": switch, "VNX_MSG_SWEEP_FRESH_S": "3600"}


@pytest.mark.parametrize("to", [sock(), NAME], ids=["socket", "name"])
def test_a_send_that_the_mailbox_takes_is_denied(pair, to):
    code, out, err = send(pair, to, **certain(pair))
    assert (code, err) == (0, "")
    said = json.loads(out)["hookSpecificOutput"]
    assert set(said) == {"hookEventName", "permissionDecision", "permissionDecisionReason"}
    assert (said["hookEventName"], said["permissionDecision"]) == ("PreToolUse", "deny")
    reason = said["permissionDecisionReason"]
    assert "was not sent" in reason and f"holds the role {PEER}." in reason
    assert (f"vnx msg send --to {PEER} --kind request|blocker|info --class public|own --key <key> "
            "--body-file <file or ->") in reason
    assert BODY not in out and NAME not in out and "uds:" not in out and str(pair) not in out


def old_sweep(box):
    sweep(box, datetime(2020, 1, 1, tzinfo=timezone.utc))


def read_only(box):
    messages_dir(box).chmod(0o500)


def damaged(box):
    with (messages_dir(box) / "messages.ndjson").open("a") as handle:
        handle.write('{"message_id":null,"event":"sweep",\n')  # its event is known: the listeners stay


# Each case changes one thing: (change of the box, extra payload, extra environment).
THROUGH = {
    "receiver-not-certain": (damaged, {}, {}),
    "sweep-stale": (old_sweep, {}, {}),
    "sweep-age-unreadable": (None, {}, {"VNX_MSG_SWEEP_FRESH_S": "-"}),
    "folder-read-only": (read_only, {}, {}),
    "limit-zero": (None, {}, {"VNX_MSG_RATE_PER_HOUR": "0"}),
    "notice-only": (None, {"tool_input": {"to": sock(), "notify_when_idle": True}}, {}),
    "blank-message": (None, {"tool_input": {"to": sock(), "message": "  "}}, {}),
    "message-not-text": (None, {"tool_input": {"to": sock(), "message": {"type": "x"}}}, {}),
    "key-not-a-switch": (None, {}, {"VNX_MSG_REFUSE_SENDMESSAGE": "maybe"}),
    "limit-unreadable": (None, {}, {"VNX_MSG_RATE_PER_HOUR": "many"}),
}


@pytest.mark.parametrize("change, extra, env", THROUGH.values(), ids=THROUGH)
def test_one_thing_not_certain_lets_the_message_through_with_the_hint(request, pair, change, extra, env):
    on = certain(pair)
    if change:
        change(pair)
    try:
        code, out, err = send(pair, sock(), extra, **{**on, **env})
    finally:
        messages_dir(pair).chmod(0o700)
    assert code == 0 and "permissionDecision" not in out
    assert f"holds the role {PEER}. Next time use:" in out
    unreadable = request.node.callspec.id in ("key-not-a-switch", "limit-unreadable", "sweep-age-unreadable")
    assert err == ""
    assert ("could not be decided" in out) is unreadable
    assert ("could not be decided: config_invalid." in out) is unreadable


def test_an_error_that_is_no_refusal_shows_only_the_name_of_its_type(pair):
    on = certain(pair)
    with (copy(pair) / "scripts" / "lib" / "agent_messages.py").open("a") as handle:
        handle.write('\ndef refuses_sendmessage(*args, **kwargs):\n    raise ValueError("/private/place")\n')
    code, out, err = send(pair, sock(), root=pair, **on)
    assert (code, err) == (0, "") and "/private/place" not in out
    said = json.loads(out)["hookSpecificOutput"]
    assert "permissionDecision" not in said
    assert said["additionalContext"].endswith("\nThe refusal is on or unreadable, and could not be decided: ValueError.")


NO_ROUTE = ("off", "dispatch", "subagent", "sender-without-role", "receiver-released", "policy-refuses",
            "other-start-time", "broken-record", "bridge")


@pytest.mark.parametrize("case", NO_ROUTE)
def test_no_route_is_never_denied(pair, case):
    on = certain(pair)
    damage, to, extra, env = SILENT[case]
    if damage:
        damage(pair)
    assert send(pair, to, extra, **{**on, **env}) == (0, "", "")


@pytest.mark.parametrize("broken", ["roles.json", "messages.ndjson"])
def test_an_unreadable_roles_file_or_ledger_never_exits_2(pair, broken):
    on = certain(pair)
    path = pair / broken if broken == "roles.json" else messages_dir(pair) / broken
    path.unlink()
    path.mkdir()
    code, out, err = send(pair, sock(), **on)
    assert (code, out) == (1, "") and err.startswith("[vnx msg] doorbell send failed: ")


def test_with_the_key_off_the_output_is_that_of_today(pair):
    on = certain(pair, switch="0")
    hint = ("[vnx msg] That session holds the role demo/t1. Next time use: vnx msg send --to demo/t1 --kind "
            "request|blocker|info --class public|own --key <key> --body-file <file or ->\n"
            "A message to a role survives a rotation and gets an acknowledgement.")
    today = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": hint}}) + "\n"
    assert send(pair, sock(), **on) == (0, today, "")
    assert send(pair, "somebody-else", **on) == (0, "", "")


@pytest.mark.parametrize("sent, denied", [(1, True), (2, False)], ids=["one-less", "reached"])
def test_the_hourly_limit_of_the_route_lets_the_message_through(pair, sent, denied):
    on = certain(pair)
    stamp = datetime.now(timezone.utc)
    for number in range(sent):
        key = f"k{number}"
        line = {"message_id": agent_messages.message_id_for(ROLE, key), "event": "sent", "project_id": "demo",
                "from_role": ROLE, "from_session": SID, "from_account": "vnx", "from_harness": "claude_code",
                "generation": 1, "idempotency_key": key, "to_role": PEER, "kind": "info", "data_class": "own",
                "body": "x", "ref": None, "reply_to": None}
        agent_messages.transact(messages_dir(pair), lambda fold: [line], now=stamp)
    out = send(pair, sock(), VNX_MSG_RATE_PER_HOUR="2", **on)[1]
    assert ('"deny"' in out) is denied


def refusals(box):
    return messages_dir(box) / "sendmessage-refusals.ndjson"


def test_a_denied_call_leaves_one_line_without_the_text(pair):
    on = certain(pair)
    before = ledger(pair)
    assert '"deny"' in send(pair, sock(), **on)[1]
    assert ledger(pair) == before and refusals(pair).stat().st_mode & 0o777 == 0o600
    (line,) = [json.loads(row) for row in refusals(pair).read_text().splitlines()]
    assert set(line) == {"schema", "event_id", "ts", "project_id", "from_role", "to_role"}
    assert (line["schema"], line["project_id"]) == ("sendmessage_refusal/1", "demo")
    assert (line["from_role"], line["to_role"]) == (ROLE, PEER)
    for path in messages_dir(pair).rglob("*"):
        assert path.is_dir() or BODY.encode() not in path.read_bytes(), path


def test_a_refusal_that_cannot_be_written_lets_the_message_through(pair):
    on = certain(pair)
    elsewhere = pair / "elsewhere"
    elsewhere.write_text("")
    refusals(pair).symlink_to(elsewhere)
    code, out, err = send(pair, sock(), **on)
    assert (code, err) == (0, "") and "permissionDecision" not in out and elsewhere.read_text() == ""
    assert f"holds the role {PEER}." in out and "could not be decided: ledger_not_written." in out


def test_a_torn_line_does_not_swallow_the_next_refusal(pair, monkeypatch):
    on, write = certain(pair), os.write

    def breaks(fd, data):
        write(fd, data[:7])
        raise OSError("no space left")

    with monkeypatch.context() as patched:
        patched.setattr(os, "write", breaks)
        assert bell._recorded(messages_dir(pair), (ROLE, PEER)) == "ledger_not_written"
    assert '"deny"' in send(pair, sock(), **on)[1]
    piece, line = refusals(pair).read_bytes().splitlines()
    assert len(piece) == 7 and json.loads(line)["to_role"] == PEER


def test_a_lock_that_stays_taken_lets_the_message_through(pair):
    on = certain(pair)
    with open(messages_dir(pair) / "messages.ndjson.lock", "rb") as held:
        fcntl.flock(held, fcntl.LOCK_SH)  # the reads of the hook pass, its write does not
        began = time.monotonic()
        code, out, err = send(pair, sock(), **on)
    assert time.monotonic() - began < 3  # one second of waiting and the start of the hook
    assert (code, err) == (0, "") and "permissionDecision" not in out and not refusals(pair).exists()
    assert f"holds the role {PEER}." in out and "could not be decided: ledger_not_written." in out


@pytest.mark.parametrize("switch, env", [("0", {}), ("1", {"VNX_MSG_RATE_PER_HOUR": "0"})],
                         ids=["off", "not-certain"])
def test_no_refusal_makes_no_file(pair, switch, env):
    assert send(pair, sock(), **{**certain(pair, switch=switch), **env})[0] == 0
    assert not refusals(pair).exists()


RINGS = (2, "", 'Post for demo/t0: run "vnx msg inbox"\n')
def watched(box):
    said = {"hookEventName": "CwdChanged", "watchPaths": [str(bell.bell_path(messages_dir(box), ROLE))]}
    return 0, json.dumps({"hookSpecificOutput": said}) + "\n", ""
def both(box, folder, level=run, **env):  # ``moved`` and ``changed`` of a session that stands in ``folder``
    payload = {"cwd": str(folder), "file_path": str(bell.bell_path(messages_dir(box), ROLE))}
    if level is run:
        return [result(run(box, word, payload, **env)) for word in ("moved", "changed")]
    return [user(box, event, folder, **env) for event in ("CwdChanged", "FileChanged")]


@pytest.mark.parametrize("project, cwd", [(ROOT, None), (ROOT / ".claude/terminals/T0", None), (None, ROOT / "docs")],
                         ids=["root", "t0", "unset"])
def test_the_project_commands_find_the_hook_after_a_cd(box, project, cwd):
    started(box)
    hooks = json.loads((ROOT / ".claude" / "settings.json").read_text())["hooks"]
    payload = {"cwd": str(cwd or box), "file_path": str(bell.bell_path(messages_dir(box), ROLE))}
    for event, expected in (("CwdChanged", watched(box)), ("FileChanged", RINGS)):
        (own,) = [h["command"] for g in hooks[event] for h in g["hooks"] if guard_install.BELL_HOOK in h["command"]]
        done = run(box, None, payload, argv=["sh", "-c", own], CLAUDE_PROJECT_DIR=project and str(project))
        assert result(done) == expected, event


@pytest.mark.parametrize("damage", [lambda box: None, lambda box: (box / "roles.json").write_text("{")],
                         ids=["sound", "roles"])
def test_a_session_that_holds_nothing_hears_and_says_nothing(home, damage):
    damage(home)
    for folder in (home / "project", home / "client"):
        assert both(home, folder) == both(home, folder.name, level=user) == [(0, "", "")] * 2


def test_an_unreadable_ledger_is_named_in_the_folder_of_a_role_only(home):
    """OI-3709: a bell that cannot read says so where that leaks nothing, once, and nowhere else."""
    break_ledger(home)
    failed = [(1, "", f"[vnx msg] doorbell {word} failed: LedgerUnreadable\n") for word in ("moved", "changed")]
    assert both(home, home / "project") == both(home, "project", level=user) == failed
    assert both(home, home / "client") == both(home, "client", level=user) == [(0, "", "")] * 2
    assert both(home, home / "project", VNX_MSG_ENABLED="0") == [(0, "", "")] * 2
    assert result(run(home, "moved", stdin="{not json")) == (0, "", "")


def test_no_watch_when_off_or_after_a_rotation(box):
    run(box, "start")
    for env in ({"VNX_MSG_DOORBELL": "0"}, {"VNX_MSG_ENABLED": "0"}, {"VNX_DISPATCH_ID": "d1"}):
        assert both(box, box, **env) == [(0, "", "")] * 2, env
    run(box, "start", {"session_id": "s-old"})
    assert result(run(box, "moved", {"session_id": "s-old"})) == watched(box)
    prove(box, {})
    assert run(box, "start").returncode == 0
    assert result(run(box, "moved", {"session_id": "s-old"})) == (0, "", "")
    assert result(run(box, "moved")) == watched(box)
