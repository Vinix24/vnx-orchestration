"""MSG-6: ``status`` says per role whether somebody listens and whether messages are on. tmp_path only."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from test_agent_messages import am, listener, put, sent, tear  # puts scripts/lib on the path
import agent_message_sweep  # noqa: E402, F401  before test_msg_cli puts scripts/ first, where daily_metrics.py hides the package
from test_msg_cli import machine, msg_cli  # noqa: F401  ``machine`` is a fixture
import agent_message_roles as roles
import operator_queue as oq

A, B, DECISION = "alpha/t0", "beta/t0", "B-20261223-0a1b2c3d"
TORN, TORN_LISTENER = '{"message_id":null,"ev', '{"message_id":null,"event":"listener","x'
STAMP = {"message_id": None, "event": "sweep", "project_id": None, "runner": "porter", "rung": 0, "reported": 0}


def now():
    return datetime.now(timezone.utc)


def reasons(data):
    return [e["reason"] for e in data["errors"]]


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    root = tmp_path.resolve()
    for name in ("alpha", "beta", ".vnx"):
        (root / name).mkdir()
    (root / ".vnx" / "projects.json").write_text(json.dumps(
        {"projects": [{"project_id": n, "path": str(root / n)} for n in ("alpha", "beta")]}))
    for key in list(os.environ):
        if key.startswith(("VNX_", "CODEX_", "CLAUDE_", "ANTHROPIC_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("VNX_MSG_ENABLED", "1")
    procs = []

    def listen(name, session="s-1"):
        procs.append(subprocess.Popen(["sleep", "60"]))
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
        monkeypatch.setenv("CLAUDE_PID", str(procs[-1].pid))
        roles.listen(run.box, cwd=root / name, run_id=None, now=now())
        return procs[-1]

    def run(*argv):
        monkeypatch.chdir(root)
        return msg_cli.main(list(argv)), capsys.readouterr().out

    def status():
        code, out = run("status", "--json")
        return code, json.loads(out)
    run.box, run.listen, run.status = root / ".vnx-data" / "_messages", listen, status
    am.transact(run.box, lambda fold: [STAMP], now=now())
    yield run
    for proc in procs:
        proc.kill()
        proc.wait()


def states(box):
    return box.status()[1]["listeners"]

def raw(box, **over):
    number = am.read_fold(box.box).line_count + 1
    put(box.box, {**listener(A, "s-raw", number), "pid": os.getpid(), "pid_started": "x", **over})

def release(box, role=A):
    return box("release", "--role", role, "--decision", DECISION)[0]

def test_no_line_released_living_and_ended(box):
    assert states(box) == {A: "none", B: "none"}
    proc = box.listen("alpha")
    assert states(box) == {A: "listening", B: "none"}
    proc.kill(), proc.wait()
    assert states(box)[A] == "none"
    assert release(box) == 0 and states(box)[A] == "none"
    raw(box, role="gone/t0", project_id="gone")
    assert sorted(states(box)) == [A, B]


@pytest.mark.parametrize("over, probe, value", [
    ({"harness": "codex", "pid": None, "pid_started": None}, None, "listening"),
    ({"pid": None}, None, "unknown"), ({"pid_started": None}, None, "unknown"),
    ({}, ("alive", "other"), "none"), ({}, ("unknown", None), "unknown"), ({}, ("alive", None), "unknown"),
    ({}, ("odd", "x"), "unknown")])
def test_the_holder_decides(box, monkeypatch, over, probe, value):
    raw(box, **over)
    if probe:
        monkeypatch.setattr(roles, "_probe", lambda pid: probe)
    assert states(box)[A] == value


@pytest.mark.parametrize("torn", [TORN, TORN_LISTENER, '{"message_id":null,"event":"sweep",'])
def test_damage_hides_even_a_dead_process_until_a_new_listen(box, torn):
    proc = box.listen("alpha")
    proc.kill(), proc.wait()
    tear(box.box, torn + "\n")
    assert states(box) == {A: "unknown", B: "unknown"}
    box.listen("alpha", "s-2")
    assert states(box) == {A: "listening", B: "unknown"}


@pytest.mark.parametrize("released_before", [False, True])
def test_release_after_damage_gives_none(box, released_before):
    box.listen("alpha")
    if released_before:
        assert release(box) == 0 and release(box) == 3  # no damage: still not_listener
    assert release(box, B) == 3  # never registered
    tear(box.box, TORN + "\n")
    assert release(box, B) == 3 and release(box) == 0
    assert states(box) == {A: "none", B: "unknown"}
    last = am.read_fold(box.box).last_line[A]
    assert (last.action, last.session, last.decision) == ("released", "s-1", DECISION)


def test_a_broken_roles_file_is_one_error_and_no_listeners(box, tmp_path, monkeypatch):
    put(box.box, sent())
    (tmp_path / "bad.json").write_text("{")
    monkeypatch.setenv("VNX_OVERRIDE_MSG_ROLES_FILE", str(tmp_path / "bad.json"))
    code, data = box.status()
    assert code == 5 and data["listeners"] == {} and reasons(data) == ["roles_invalid"]
    assert data["counts"]["new"] == 1 and len(data["messages"]) == 1
    monkeypatch.delenv("VNX_OVERRIDE_MSG_ROLES_FILE")
    for bad in (lambda *a: None, lambda *a: {A: "dead"}, lambda *a: 1 / 0):
        monkeypatch.setattr(roles, "listener_states", bad)
        code, data = box.status()
        assert code == 5 and data["listeners"] == {} and reasons(data) == ["roles_unavailable"]


@pytest.mark.parametrize("value, enabled, word", [("1", True, "on"), ("0", False, "off"), ("maybe", None, "unknown")])
def test_enabled_is_the_setting_never_the_ledger(box, monkeypatch, value, enabled, word):
    put(box.box, {"message_id": None, "event": "switch", "project_id": None, "state": "on"})
    proc = box.listen("alpha")
    monkeypatch.setenv("VNX_MSG_ENABLED", value)
    code, data = box.status()
    assert data["enabled"] is enabled and code == (5 if enabled is None else 0)
    assert reasons(data) == (["config_invalid"] if enabled is None else [])
    text = box("status")[1]
    assert f"messages are {word}\n" in text and f"{A} listening\n" in text and f"{B} none" in text
    assert "s-1" not in text and str(proc.pid) not in text


def test_an_old_sweep_and_an_unreadable_ledger(box):
    (box.box / am.LEDGER).unlink()
    am.transact(box.box, lambda fold: [STAMP], now=now() - timedelta(hours=1))
    code, data = box.status()
    assert code == 5 and reasons(data) == ["sweep_stale"] and data["listeners"] == {A: "none", B: "none"}
    (box.box / am.LEDGER).unlink()
    (box.box / am.LEDGER).mkdir()
    code, data = box.status()
    assert code == 5 and [e["reason"] for e in data.pop("errors")] == ["ledger_unreadable"]
    assert data == {"counts": None, "messages": None, "listeners": {}, "open_by_role": None, "enabled": True,
                    "sendmessage_refused_24h": 0}


def test_status_and_sweep_are_the_same_inside_and_outside_a_project(machine, monkeypatch):  # noqa: F811
    back = {"project_id": "beta", "from_role": B, "to_role": A}
    am.transact(machine.box, lambda fold: [sent()], now=now() - timedelta(days=1))
    am.transact(machine.box, lambda fold: [sent("k2", **back), STAMP], now=now())
    stores, saved = machine.home / ".vnx-data", machine.root / "saved"
    (stores / "alpha" / "state").mkdir(parents=True), (stores / "beta" / "state").mkdir(parents=True)
    shutil.copytree(stores, saved)
    monkeypatch.setenv("HOME", str(machine.home))
    for argv in (["status", "--json"], ["sweep", "--runner", "porter", "--json"]):
        seen = []
        for where in (machine.root / "alpha", machine.home):
            # OI-3622: not rmtree. bin/vnx writes its invocation line after it ends (ADR-075 decision 7),
            # and a file that appears under rmtree fails it. A rename leaves that writer alone.
            os.rename(stores, machine.root / f"used-{argv[0]}-{len(seen)}")
            shutil.copytree(saved, stores, dirs_exist_ok=True)
            done = machine(where, *argv, VNX_MSG_ENABLED="1")
            data = json.loads(done.stdout or "null")
            assert data is not None, done.stderr
            [message.pop("age_s") for message in data.get("messages", [])]
            seen.append((done.returncode, data, done.stderr))
            if argv[0] == "sweep":
                assert data["reported"] == 1 and len(oq.read_state("alpha")["points"]) == 1
                assert not oq.read_state("beta")["points"]
        assert seen[0] == seen[1] and seen[0][0] == 0
