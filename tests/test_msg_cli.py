"""``vnx msg``: arguments, exit codes and output. tmp_path only. In-process the other modules of the track are fakes;
the tests with ``machine`` run the ``vnx`` of a central install as a process, with the real modules."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "lib")]

import agent_turns  # noqa: E402,F401  (loaded with the real roles module, before a test puts its fake there)
import msg_cli  # noqa: E402
from cli_invocations import build_vorm  # noqa: E402
from test_agent_messages import World, am, ledger, moved, put, sent, tear  # noqa: E402

SEND = ["send", "--to", "beta/t0", "--kind", "request", "--class", "own", "--key", "k1"]


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    world = World(tmp_path.resolve(), monkeypatch)

    def run(who, *argv):
        monkeypatch.chdir(world.at(who))
        code = msg_cli.main(list(argv))
        out = capsys.readouterr()
        return code, out.out, out.err
    run.world = world
    return run


def begin(cli):
    assert cli("alpha", "sweep", "--runner", "porter")[0] == 0
    assert cli("alpha", "listen")[0] == 0 and cli("beta", "listen", "--json")[0] == 0


def test_a_message_through_every_command(cli):
    begin(cli)
    code, out, _ = cli("alpha", *SEND, "--body", "look\x1b[2J\nM-1 forged", "--json")
    mid = json.loads(out)["message_id"]
    assert code == 0 and json.loads(out)["state"] == "new"
    code, out, _ = cli("beta", "inbox")
    assert code == 0 and "\x1b" not in out and "    | M-1 forged" in out and "data from another agent" in out
    code, out, err = cli("alpha", "status")
    assert code == 0 and mid in out and "look" not in out and err == ""
    assert "look" not in cli("alpha", "status", "--json")[1]
    assert cli("beta", "ack", mid)[0] == 0
    code, _, err = cli("beta", "ack", mid)
    assert code == 3 and err.split()[0] == "already_taken" and "s-beta" in err
    code, out, _ = cli("beta", "release", "--json")
    assert code == 0 and json.loads(out)["unknown"] == [mid] and cli.world.rings() == ["beta/t0", "alpha/t0"]
    assert cli("alpha", "update", mid, "--state", "done", "--decision", "B-20261222-0a1b2c3d")[0] == 0
    code, out, _ = cli("alpha", "show", mid, "--json")
    assert code == 0 and [h["to"] for h in json.loads(out)["history"]] == ["taken", "unknown", "done"]


def test_a_body_from_a_file_and_from_stdin(cli, tmp_path, monkeypatch):
    begin(cli)
    (tmp_path / "body").write_bytes("é\r\n".encode())
    assert cli("alpha", *SEND, "--body-file", str(tmp_path / "body"))[0] == 0
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO("é\r\n".encode())))
    assert cli("alpha", *SEND, "--body-file", "-")[0] == 0  # the same bytes: the same message
    for bad in (str(tmp_path / "absent"), str(tmp_path)):
        with pytest.raises(SystemExit) as err:
            cli("alpha", *SEND, "--body-file", bad)
        assert err.value.code == 2


def test_disabled_and_stale_are_6_and_write_nothing_when_off(cli, monkeypatch):
    assert cli("alpha", "listen")[::2] == (6, "sweep_stale no fixed runner swept recently: VNX_MSG_SWEEP_FRESH_S\n")
    before = ledger(cli.world.box)
    assert cli.world.events() == ["refused"] and b'"command":"listen","reason":"sweep_stale","from_role":"alpha/t0"' in before
    monkeypatch.setenv("VNX_MSG_ENABLED", "0")
    for argv in (SEND + ["--body", "x"], ["ack", "M-1"], ["update", "M-1", "--state", "done"], ["listen"]):
        code, _, err = cli("alpha", *argv)
        assert code == 6 and err.startswith("disabled ") and "VNX_MSG_ENABLED" in err
    assert ledger(cli.world.box) == before and cli("alpha", "status")[0] == 0


def test_ledger_errors_are_4_and_5(cli, monkeypatch):
    begin(cli)
    before = ledger(cli.world.box)
    monkeypatch.setattr(am.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk")))
    monkeypatch.setattr(am.os, "write", lambda fd, data: 0)
    assert cli("alpha", *SEND, "--body", "x")[0] == 4 and ledger(cli.world.box) == before and cli.world.rings() == []
    tear(cli.world.box, '{"mess')
    code, _, err = cli("alpha", "status")
    assert code == 5 and f"line {before.count(10) + 1}: damaged" in err
    (cli.world.box / am.LEDGER).unlink()
    (cli.world.box / am.LEDGER).mkdir()
    assert cli("alpha", "status")[0] == 5


@pytest.mark.parametrize("argv, module", [(["listen"], "agent_message_roles"), (["release"], "agent_message_roles"),
                                          (["sweep"], "agent_message_sweep")])
def test_an_absent_module_is_69_and_a_broken_one_is_1(cli, monkeypatch, argv, module):
    def absent(name):
        raise ModuleNotFoundError(f"No module named {name!r}", name=name)
    with monkeypatch.context() as patch:
        patch.setattr(msg_cli.importlib, "import_module", absent)
        assert cli("alpha", *argv)[0] == 69
    cli.world.fake(module, "import a_module_that_is_not_there")
    assert cli("alpha", *argv)[0] == 1


def test_the_invocation_ledger_names_every_subcommand_and_no_value():
    (sub,) = [a for a in msg_cli._parser()._actions if a.dest == "cmd"]
    assert len(sub.choices) == 9 and all(build_vorm(["msg", name]) == f"vnx msg {name}" for name in sub.choices)
    assert build_vorm(["msg", *SEND, "--body", "some text"]) == "vnx msg send --body --class --key --kind --to"


def test_wrong_arguments_are_2(cli):
    for argv in ([], ["send"], ["update", "M-1", "--state", "taken"], SEND + ["--body", "x", "--body-file", "y"]):
        with pytest.raises(SystemExit) as err:
            cli("alpha", *argv)
        assert err.value.code == 2


ON = {"message_id": None, "event": "switch", "project_id": None, "state": "on"}


@pytest.fixture
def machine(tmp_path):
    """The shim of a central install whose ``current`` is this checkout, two registered projects and an empty HOME."""
    root = tmp_path.resolve()
    shim, home = root / "system" / "bin" / "vnx", root / "home"
    shim.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts" / "templates" / "vnx_shim.sh.tpl", shim)
    shim.chmod(0o755)
    (root / "system" / "current").symlink_to(ROOT)
    (home / ".vnx").mkdir(parents=True)
    for name in ("alpha", "beta"):
        (root / name).mkdir()
        (root / name / ".vnx-project-id").write_text(name + "\n")
    (home / ".vnx" / "projects.json").write_text(json.dumps(
        {"projects": [{"project_id": name, "path": str(root / name)} for name in ("alpha", "beta")]}))
    base = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(tmp_path)}

    def run(where, *argv, **env):
        return subprocess.run([str(shim), "msg", *argv], env={**base, **env}, cwd=where, capture_output=True, text=True,
                              timeout=60)
    run.root, run.home, run.box = root, home, home / ".vnx-data" / "_messages"
    return run


def test_the_calls_of_the_session_hooks(machine):
    """Exactly what the hooks of MSG-3 call, and the first word on stderr they read."""
    put(machine.box, ON)  # turned on before, so no sweep is asked for
    alpha = machine.root / "alpha"
    env = {"VNX_MSG_ENABLED": "1", "CLAUDE_CODE_SESSION_ID": "s-1"}
    pid = {"CLAUDE_PID": str(os.getpid())}
    done = machine(alpha, "listen", **env, **pid)
    assert (done.returncode, done.stdout) == (0, "alpha/t0 generation 2\n"), done.stderr
    assert am.read_fold(machine.box).listeners["alpha/t0"].session == "s-1"
    # A warning of another module (a damaged audit log of the global configuration) comes after the reason code.
    (machine.home / ".vnx" / "config_audit.ndjson").write_text("no json\n")
    for argv in (["listen"], ["listen", "--run-id", "rotation-20261222-150000-4242"], ["release"]):
        done = machine(alpha, *argv, **env)
        assert done.returncode == 3 and done.stderr.split()[0] == "session_unknown", done.stderr
        assert "config_audit.ndjson" in done.stderr and done.stdout == ""
    done = machine(alpha, "listen", "--run-id", "rotation-20261222-150000-4242", **{**env, "CLAUDE_CODE_SESSION_ID": "s-2"}, **pid)
    assert done.returncode == 3 and done.stderr.split()[0] == "run_id_refused"
    assert am.read_fold(machine.box).listeners["alpha/t0"].session == "s-1"
    held = sent(project_id="beta", from_role="beta/t0", to_role="alpha/t0")
    mid = held["message_id"]
    put(machine.box, held, moved(mid, "new", "taken", by_role="alpha/t0", project_id="alpha"))
    done = machine(alpha, "release", **env, **pid)
    assert (done.returncode, done.stdout) == (0, "released\n") and am.read_fold(machine.box).listeners == {}
    assert am.read_fold(machine.box).messages[mid].state == "taken"
    # The operator, outside every project and without a session: the conversation does not come back.
    forced = ["release", "--role", "alpha/t0", "--decision", "B-20261222-0a1b2c3d", "--json"]
    done = machine(machine.home, *forced, VNX_MSG_DOORBELL="0")
    assert done.returncode == 0 and json.loads(done.stdout)["unknown"] == [mid], done.stderr
    done = machine(machine.home, *forced, VNX_MSG_DOORBELL="0")
    assert done.returncode == 3 and done.stderr.split()[0] == "not_listener", done.stderr


@pytest.mark.parametrize("mode", ["operator", "starter"])
def test_status_is_the_same_inside_and_outside_a_project(machine, mode):
    other = {"project_id": "beta", "from_role": "beta/t0", "to_role": "alpha/t0", "kind": "blocker"}
    put(machine.box, sent(), sent("k2", **other))
    store = machine.home / ".vnx-data" / "alpha"
    store.mkdir()
    (store / "mode.json").write_text(json.dumps({"mode": mode}))
    seen = []
    for where in (machine.root / "alpha", machine.home):
        done = machine(where, "status", "--json")
        data = json.loads(done.stdout or "null")
        assert data is not None and all(isinstance(m.pop("age_s"), int) for m in data["messages"]), done.stderr
        seen.append((done.returncode, data, done.stderr))
    assert seen[0] == seen[1] and seen[0][0] == 0
    assert [m["from_role"] for m in seen[0][1]["messages"]] == ["alpha/t0", "beta/t0"]


def test_help_and_an_unknown_flag_do_nothing(machine):
    done = machine(machine.home, "--help")
    assert done.returncode == 0 and "listen" in done.stdout and not machine.box.exists()
    put(machine.box, ON)
    before = ledger(machine.box)
    # The last two are the start of a real flag; it is not completed.
    for argv in (["status", "--frob"], ["sweep", "--frob", "x"], ["listen", "--run", "x"], ["release", "--rol", "alpha/t0"]):
        done = machine(machine.root / "alpha", *argv, VNX_MSG_ENABLED="1")
        assert done.returncode == 2 and "unrecognized arguments" in done.stderr and done.stdout == ""
    assert ledger(machine.box) == before


def test_a_note_that_is_too_long_names_its_limit_and_the_size(cli):
    note = "é" * 750  # 1500 bytes in 750 letters
    code, _, err = cli("beta", "update", "M-1", "--state", "done", "--note", note)
    assert (code, err) == (3, "field_invalid note is too long: 1500 bytes, the limit is 1024\n")


@pytest.mark.parametrize("command,option,limit", [
    ("send", "--body", 4096), ("send", "--body-file", 4096), ("send", "--ref", 512), ("send", "--key", 128),
    ("update", "--note", 1024), ("sweep", "--runner", 64)])
def test_the_help_of_a_text_option_names_its_limit(capsys, command, option, limit):
    actions = msg_cli._parser()._subparsers._group_actions[0].choices[command]._actions
    text = next(a.help for a in actions if option in a.option_strings)
    assert f"at most {limit} bytes" in text


def test_a_codex_session_takes_an_own_message_and_sees_no_client_text(machine):
    (machine.home / ".vnx" / "content_boundary.json").write_text(json.dumps({"version": 1, "provider_class_rules": [
        {"provider": "codex", "classes": ["public", "own"], "projects": ["alpha"], "decision": "B-20261222-9b71eea2"}]}))
    own, client = sent(), sent("k2", data_class="client", body="client-text")
    put(machine.box, ON, own, client)
    beta = machine.root / "beta"
    env = {"VNX_MSG_ENABLED": "1", "VNX_MSG_CROSS_ACCOUNT": "1", "VNX_MSG_DOORBELL": "0", "CODEX_SANDBOX": "seatbelt",
           "CODEX_THREAD_ID": "0199-thread", "CODEX_SESSION_ID": "0199-thread"}
    done = machine(beta, "listen", **env)
    assert (done.returncode, done.stderr.split()[0]) == (3, "account_not_allowed")
    env["VNX_MSG_CODEX_ROLES"] = "beta/t0"
    assert machine(beta, "listen", **env).returncode == 0
    done = machine(beta, "inbox", **env)
    assert "hello" in done.stdout and "client-text" not in done.stdout + done.stderr
    assert f"{client['message_id']} from alpha/t0: withheld, class_not_enabled" in done.stdout
    assert machine(beta, "ack", own["message_id"], **env).returncode == 0
    done = machine(beta, "ack", client["message_id"], **env)
    assert (done.returncode, done.stderr.split()[0]) == (3, "class_not_enabled")
    assert [m.state for m in am.read_fold(machine.box).messages.values()] == ["taken", "new"]
