"""Roles, one listener per role and takeover (ADR-115 decisions 6 and 7), on a ledger in tmp_path."""
import dataclasses
import importlib.util
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))
import agent_message_policy
import agent_message_read_policy
import agent_message_roles as roles
import agent_messages as ledger
import config_registry
from actor_class import DISPATCH_MARKERS

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
RUN, DECISION, T0 = "rotation-20261222-150000-4242", "B-20261222-0a1b2c3d", "operating/t0"
REAL_SESSION, LOCK = roles.current_session, threading.Lock()
LINK, LOST = RUN[:-1], ("M-takenrequest", "M-waitingblocker")


class Refused(Exception):
    code = property(lambda self: self.args[0])


def _lines(directory):
    return [json.loads(line) for line in (directory / "messages.ndjson").read_text().splitlines()]


def _fold(directory):
    lines = _lines(directory)
    fold = SimpleNamespace(messages={}, listeners={}, last_line={}, run_ids=set(), line_count=len(lines),
                           damaged=tuple((n, None) for n, line in enumerate(lines, 1) if line["event"] == "damaged"))
    for number, line in enumerate(lines, 1):
        if line["event"] == "sent":
            fold.messages[line["message_id"]] = SimpleNamespace(**line)
        elif line["event"] == "transition":
            fold.messages[line["message_id"]].state = line["to"]
        elif line["event"] == "listener":
            assert line["generation"] == number
            fold.listeners[line["role"]] = fold.last_line[line["role"]] = SimpleNamespace(**line)
            fold.run_ids.add(line["run_id"])
        if line["event"] == "damaged" or line.get("action") == "released":
            fold.listeners.clear()
    return fold


def _transact(directory, build, *, now):
    with LOCK:
        new = tuple(build(_fold(directory)))
        time.sleep(0.02)  # a check outside this lock would let the second listener in
        _post(directory, *new)
        return _fold(directory), new


def _post(directory, *rows):
    with open(directory / "messages.ndjson", "a") as out:
        out.writelines(json.dumps(row) + "\n" for row in rows)


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent_messages", SimpleNamespace(Refused=Refused, transact=_transact))
    box = SimpleNamespace(dir=tmp_path, cwd=tmp_path / "op", other=tmp_path / "op" / "deep", procs={})
    box.other.mkdir(parents=True), (tmp_path / "state" / RUN).mkdir(parents=True), _post(box.dir)
    box.data = {"version": 1, "routes": [], "roles": [
        {"role": T0, "dir": str(box.cwd), "accounts": ["vnx"], "max_class": "own"},
        {"role": "programma/manager", "dir": str(box.other), "accounts": ["sm"], "max_class": "public"}]}
    box.file, box.proof = tmp_path / "roles.json", tmp_path / "state" / RUN / "takeover.json"
    box.file.write_text(json.dumps(box.data))
    for key, value in (("VNX_OVERRIDE_MSG_ROLES_FILE", str(box.file)), ("VNX_OVERRIDE_MSG_ENABLED", "1"),
                       ("VNX_T0_ROTATION_STATE_DIR", str(tmp_path / "state")), ("HOME", str(tmp_path))):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(roles, "current_session", lambda: box.me)
    monkeypatch.setattr(roles, "_probe", lambda pid: box.procs.get(pid, ("dead", None)))

    def be(session, pid=1, harness="claude_code", account="vnx"):
        box.procs.setdefault(pid, ("alive", "s1"))
        box.me = roles.Session(session, harness, account, pid, "s1" if pid else None)
        return box.me

    def held(then="new", **old):  # "old" holds the role with a message in each state; then "new" starts
        box.be("old", **old)
        listener = box.listen()[0]
        for state, kind in (("taken", "request"), ("waiting", "blocker"), ("new", "request"), ("taken", "info")):
            _post(box.dir, {"message_id": f"M-{state}{kind}", "event": "sent", "to_role": T0, "kind": kind,
                            "from_role": "programma/manager", "from_session": "x", "state": state})
        box.be("new", pid=2) if then else None
        return listener

    box.be, box.held = be, held
    box.prove = lambda **change: box.proof.write_text(json.dumps(
        {"run_id": RUN, "role_dir": str(box.cwd), "from_session": "old", "to_session": "new", **change}))
    box.listen = lambda run_id=None: roles.listen(box.dir, cwd=box.cwd, run_id=run_id, now=NOW)
    box.release = lambda role=None, to=None: roles.release(box.dir, cwd=box.cwd, role=role, decision=to, now=NOW)
    return box


def refuses(code, call, *args, why=None):
    with pytest.raises(Refused, match=why) as caught:
        call(*args)
    assert caught.value.code == code


def test_longest_directory_wins_and_a_sibling_prefix_does_not_match(box, tmp_path):
    book = roles.load_roles()
    (tmp_path / "link").symlink_to(box.other)
    assert roles.role_for(box.cwd / "x", book).role == T0
    assert roles.role_for(tmp_path / "link" / "x", book).role == "programma/manager"
    refuses("role_unknown", roles.role_for, tmp_path / "op-sibling", book)


@pytest.mark.parametrize("change", [
    {"version": 2}, {"version": True}, {"roles": []}, {"routes": None}, {"routes": [{"from": T0, "to": "no/such"}]},
    {"role": "Bad"}, {"role": "programma/manager"}, {"dir": "rel"}, {"dir": None}, {"accounts": ["unknown"]},
    {"accounts": []}, {"max_class": "secret"}, {"extra": 1}])
def test_a_malformed_roles_file_is_refused(box, change):
    (box.data if set(change) & {"version", "roles", "routes"} else box.data["roles"][0]).update(change)
    box.file.write_text(json.dumps(box.data))
    refuses("roles_invalid", roles.load_roles)


def test_only_an_empty_key_gives_the_default_roles(box, tmp_path, monkeypatch):
    for raw in (b"{", b"\xff", None):
        box.file.unlink() if raw is None else box.file.write_bytes(raw)
        refuses("roles_invalid", roles.load_roles)
    monkeypatch.setenv("VNX_OVERRIDE_MSG_ROLES_FILE", "")
    refuses("roles_invalid", roles.load_roles)  # no projects.json
    (tmp_path / ".vnx").mkdir()
    (tmp_path / ".vnx" / "projects.json").write_text('{"projects": [{"project_id": "abc", "path": "%s"}]}' % box.cwd)
    assert roles.load_roles().roles == {"abc/t0": roles.Role("abc/t0", box.cwd.resolve(), frozenset({"vnx"}), "own")}
    monkeypatch.setattr(config_registry, "resolve_with_source", lambda *a, **k: (None, "global_config_error"))
    refuses("roles_invalid", roles.load_roles)


def test_clear_and_a_planned_rotation_keep_the_taken_messages(box):
    first = box.held(then=None)
    assert box.listen() == (first, ()) and first.generation == 1  # same session, same process: no line
    box.be("cleared")
    cleared, lost = box.listen()
    assert (cleared.action, cleared.generation, lost) == ("renewed", 6, ())
    box.prove(from_session="cleared")
    box.be("new", pid=2)
    taken, lost = box.listen(RUN)
    assert (taken.action, taken.run_id, lost) == ("taken_over", RUN, ()) and box.listen(RUN)[0] == taken
    box.be("stranger", pid=3)
    refuses("not_listener", box.release)
    box.be("cleared")
    refuses("generation_stale", box.release)
    assert _fold(box.dir).messages[LOST[0]].state == "taken"
    box.be("new", pid=2)
    assert box.release() == ()
    box.be("cleared")
    assert box.listen()[1] == LOST
    box.be("new", pid=2)
    refuses("run_id_refused", box.listen, RUN, why="used before")


def _took_over(box):
    box.held()
    box.prove()
    box.listen(RUN)


def test_a_reopened_session_gets_its_role_back_after_a_release(box):
    _took_over(box)
    box.release()
    back = box.listen(RUN)[0]
    assert (back.action, back.run_id) == ("registered", None)
    count = len(_lines(box.dir))
    assert box.listen(RUN) == (back, ()) and len(_lines(box.dir)) == count  # two starts give one line


def test_a_reopened_session_in_a_new_process_listens_as_without_a_run_id(box):
    _took_over(box)
    del box.procs[2]  # gone without a release
    box.be("new", pid=3)
    back, lost = box.listen(RUN)
    assert (back.action, back.run_id, back.pid, lost) == ("taken_over", None, 3, ())


def _stranger(box):
    box.be("other", pid=3), box.listen(), box.release()


@pytest.mark.parametrize("crash", [False, True], ids=["released", "crashed"])
@pytest.mark.parametrize("who,between,lost", [
    ({}, None, ()), ({"account": "sm"}, None, ()),  # a new process, also on the other account
    ({"harness": "deepseek_harness"}, None, LOST), ({"session": "other"}, None, LOST),
    ({}, lambda box: _post(box.dir, {"event": "damaged"}), LOST), ({}, _stranger, LOST),
], ids=["same", "other-account", "other-harness", "other-conversation", "damaged", "held-in-between"])
def test_only_the_same_conversation_gets_its_messages_back(box, crash, who, between, lost):
    box.data["roles"][0]["accounts"] = ["vnx", "sm"]
    box.file.write_text(json.dumps(box.data))
    box.held(then=None)
    if crash:
        del box.procs[1]
    else:
        assert box.release() == () and [m.state for m in _fold(box.dir).messages.values()] == ["taken", "waiting", "new", "taken"]
    holder = _lines(box.dir)[-1 if not crash else 0]
    between(box) if between else None
    box.be(**{"session": "old", "pid": 2, **who})
    back, now_unknown = box.listen()
    moved = [line for line in _lines(box.dir) if line["event"] == "transition"]
    assert (back.action, back.pid) == ("taken_over" if crash and between is not _stranger else "registered", 2)
    assert now_unknown == (() if between is _stranger else lost) and tuple(line["message_id"] for line in moved) == lost
    assert all((line["session"], line["generation"], line["cause"]) == ("old", holder["generation"], "takeover") for line in moved)
    assert [m.state for m in _fold(box.dir).messages.values()] == (["unknown"] * 2 if lost else ["taken", "waiting"]) + ["new", "taken"]


def test_a_second_process_of_a_living_conversation_gets_nothing_and_a_forced_release_frees_at_once(box):
    box.held(then=None)
    box.be("old", pid=2)
    refuses("role_held", box.listen)
    assert box.release(T0, DECISION) == LOST and box.listen()[1] == ()
    assert [m.state for m in _fold(box.dir).messages.values()] == ["unknown", "unknown", "new", "taken"]


def test_a_forced_release_after_an_ordinary_one_makes_what_is_left_unknown(box):
    box.held(then=None)
    assert box.release() == ()
    released = _lines(box.dir)[-1]
    box.be("operator", pid=3)
    assert box.release(T0, DECISION) == LOST
    *moved, last = _lines(box.dir)[-3:]
    assert [(line["message_id"], line["to"], line["cause"], line["session"], line["generation"]) for line in moved] == [
        (mid, "unknown", "release", "old", released["generation"]) for mid in LOST]
    assert (last["action"], last["session"], last["decision"]) == ("released", "old", DECISION)
    # What is left is a new request and a taken info. A release moves neither, so there is nothing to release again.
    assert [m.state for m in _fold(box.dir).messages.values()] == ["unknown", "unknown", "new", "taken"]
    refuses("not_listener", box.release, T0, DECISION)
    box.be("old", pid=2)
    assert box.listen()[1] == () and [_fold(box.dir).messages[mid].state for mid in LOST] == ["unknown"] * 2


def test_a_forced_release_of_a_released_role_goes_through_after_a_damaged_line(box):
    box.held(then=None)
    box.release()
    box.be("operator", pid=3)
    box.release(T0, DECISION)
    refuses("not_listener", box.release, T0, DECISION)  # nothing is left and nothing is doubtful
    _post(box.dir, {"event": "damaged"})
    assert box.release(T0, DECISION) == ()
    last = _lines(box.dir)[-1]
    assert (last["action"], last["session"], last["decision"]) == ("released", "old", DECISION)


@pytest.mark.parametrize("spoil", [
    lambda box: (box.be("other", pid=3), box.listen(), box.release(), box.be("new", pid=2)),
    lambda box: box.be("other", pid=3),
    lambda box: _post(box.dir, {"event": "damaged"}),
    lambda box: box.proof.unlink(),
    lambda box: box.prove(to_session="other"),
    lambda box: box.prove(role_dir=str(box.other)),
], ids=["held-in-between", "another-session", "damaged", "no-proof", "proof-of-another-session", "proof-of-another-role"])
def test_a_used_run_id_stays_refused_without_every_condition(box, spoil):
    _took_over(box)
    box.release()
    spoil(box)
    refuses("run_id_refused", box.listen, RUN, why="used before")


def test_a_run_id_nobody_used_is_not_left_out(box):
    box.be("new", pid=2), box.listen(), box.release(), box.prove()
    refuses("run_id_refused", box.listen, RUN, why="nobody holds the role")


@pytest.mark.parametrize("process,dead", [(("dead", None), True), (("alive", "later"), True),
                                          (("alive", "s1"), False), (("unknown", None), False), (("alive", None), False)])
def test_only_a_process_that_is_provably_gone_loses_the_role(box, process, dead):
    box.held()
    box.procs[1] = process
    if dead:
        listener, lost = box.listen()
        assert (listener.action, listener.generation, lost) == ("taken_over", 8, LOST)
        assert [m.state for m in _fold(box.dir).messages.values()] == ["unknown", "unknown", "new", "taken"]
    else:
        refuses("role_held", box.listen, why="session old")
        assert _lines(box.dir)[-1].items() >= {"event": "refused", "reason": "role_held", "from_role": T0}.items()


@pytest.mark.parametrize("run,change", [
    (RUN, None), ("", {}), ("../" + RUN, {}), (LINK, {"run_id": LINK}), (RUN, {"run_id": LINK}), (RUN, {"role_dir": "deep"}),
    (RUN, {"role_dir": "."}), (RUN, {"from_session": "x"}), (RUN, {"to_session": "x"}), (RUN, {"from_session": None})])
def test_a_run_id_without_matching_proof_is_refused(box, run, change):
    box.held()
    box.proof.parent.with_name(LINK).symlink_to(box.proof.parent)
    if change is not None:
        box.prove(**{k: str(box.other) if v == "deep" else v for k, v in change.items()})
    refuses("run_id_refused", box.listen, run, why="Repair the rotation")


def test_two_simultaneous_listeners_give_one_holder(box, monkeypatch):
    sessions = [box.be("s1"), box.be("s2", pid=2)]
    monkeypatch.setattr(roles, "current_session", sessions.pop)
    with ThreadPoolExecutor(2) as pool:
        failures = [call.exception() for call in [pool.submit(box.listen), pool.submit(box.listen)]]
    assert sorted(getattr(failure, "code", "holds") for failure in failures) == ["holds", "role_held"]


def test_a_codex_listener_lives_until_it_is_released_with_a_decision(box):
    box.held(then=None, pid=None, harness="codex")
    assert box.listen()[0].generation == 1
    box.be("new", pid=2)
    refuses("role_held", box.listen)
    for decision in (None, "B-1", DECISION + "\n"):
        refuses("decision_missing", box.release, T0, decision)
    refuses("role_unknown", box.release, "no/such", DECISION)
    assert box.release(T0, DECISION) == LOST and _lines(box.dir)[-1]["decision"] == DECISION
    refuses("not_listener", box.release, T0, DECISION)
    assert box.listen()[0].action == "registered" and box.release() == ()


def test_damage_account_ledger_failure_and_switch(box, monkeypatch):
    box.held()
    _post(box.dir, {"event": "damaged"})
    refuses("role_held", box.listen)
    box.be("old")
    refuses("generation_stale", box.release)
    assert box.listen()[0].action == "renewed" and _fold(box.dir).messages[LOST[0]].state == "taken"
    box.be("old", account="unknown")
    refuses("account_not_allowed", box.listen)
    monkeypatch.setattr(sys.modules["agent_messages"], "transact", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        box.listen()
    monkeypatch.setenv("VNX_OVERRIDE_MSG_ENABLED", "0")
    refuses("disabled", box.listen)


def test_release_by_a_holder_whose_account_is_not_allowed_changes_nothing(box):
    box.held(then=None)
    for account in ("unknown", "sm"):
        box.be("old", account=account)
        refuses("account_not_allowed", box.release)
        fold, last = _fold(box.dir), _lines(box.dir)[-1]
        assert [fold.messages[i].state for i in LOST] == ["taken", "waiting"] and fold.listeners[T0].session == "old"
        assert (last["event"], last["command"], last["reason"]) == ("refused", "release", "account_not_allowed")
    assert box.release(T0, DECISION) == LOST


def test_current_session_and_its_account(box, tmp_path, monkeypatch):
    for name in [n for n in os.environ if n.startswith(("CODEX_", "ANTHROPIC_", "CLAUDE"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc")
    refuses("session_unknown", REAL_SESSION)
    monkeypatch.setenv("CLAUDE_PID", "7")
    for box.procs[7] in (("dead", None), ("unknown", None), ("alive", None)):
        refuses("session_unknown", REAL_SESSION)
    box.procs[7] = ("alive", "s1")
    assert REAL_SESSION() == roles.Session("abc", "claude_code", "vnx", 7, "s1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "b"))
    for mapping, slot in (('[{"map": "~/b", "slot": "sm"}]', "sm"), ("[]", "unknown"), ("{", "unknown")):
        monkeypatch.setenv("VNX_OVERRIDE_ACCOUNT_DIRS", mapping)
        assert REAL_SESSION().account == slot
    for url, harness in (("http://localhost:1", "unknown"), ("https://api.deepseek.com/anthropic", "deepseek_harness")):
        monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
        assert REAL_SESSION().harness == harness
    monkeypatch.setenv("CODEX_THREAD_ID", "t1")
    refuses("session_unknown", REAL_SESSION)


@pytest.mark.skipif(importlib.util.find_spec("agent_messages") is None, reason="agent_messages (MSG-1) is absent")
def test_listen_and_release_on_the_real_ledger(box, monkeypatch):
    monkeypatch.delitem(sys.modules, "agent_messages")
    box.be("old")
    assert (box.listen()[0].generation, box.release()) == (1, ())


def _proved(box, **change):
    box.prove(**change)


def _used(box):  # another role spent this run id
    import agent_messages
    agent_messages.transact(box.dir, lambda fold: [
        {"message_id": None, "event": "listener", "project_id": "programma", "role": "programma/manager",
         "session": "p", "harness": "claude_code", "action": "registered", "account": "sm", "pid": 9,
         "pid_started": "s1", "generation": 1, "run_id": RUN, "decision": None}], now=NOW)
    box.prove()


def _held_by_another(box, then_release=False):
    box.be("holder", pid=3), box.listen()
    box.release() if then_release else None
    box.be("new", pid=2), box.prove()


@pytest.mark.parametrize("arrange,why", [
    (_proved, None),
    (lambda box: _proved(box, from_session="anyone"), None),  # nothing to compare the predecessor with
    (_used, "used before"),
    (lambda box: _proved(box, role_dir=str(box.other)), "another role"),
    (lambda box: _proved(box, to_session="x"), "another holder or successor"),
    (lambda box: None, "not usable"),
    (_held_by_another, "another holder or successor"),
    (lambda box: _held_by_another(box, then_release=True), "nobody holds"),
    (lambda box: (_post(box.dir, {"event": "damaged"}), _proved(box)), "damaged line"),
], ids=["first", "first-any-from", "used", "role", "to", "no-proof", "held", "released", "damaged"])
@pytest.mark.skipif(importlib.util.find_spec("agent_messages") is None, reason="agent_messages (MSG-1) is absent")
def test_the_first_rotation_of_a_role_that_never_had_a_line(box, monkeypatch, arrange, why):
    monkeypatch.delitem(sys.modules, "agent_messages")
    import agent_messages
    box.be("new", pid=2)
    arrange(box)
    if why is None:
        listener, lost = box.listen(RUN)
        assert (listener.action, listener.run_id, lost) == ("registered", RUN, ())
        assert RUN in agent_messages.read_fold(box.dir).run_ids
        box.be("new", pid=4)  # another process of the successor, so the holder line does not answer for it
        with pytest.raises(agent_messages.Refused, match="role_held"):  # its own used run id takes nothing over
            box.listen(RUN)
        return
    with pytest.raises(agent_messages.Refused, match=why) as caught:
        box.listen(RUN)
    assert caught.value.code == "run_id_refused"


MANAGER, THREAD = "programma/manager", "0199-thread-a"
# What the reader of 1.14.1 and 1.15.1 takes. A value outside it damages their ledger: never widen this copy.
OLD_VALUES = {"account": {"vnx", "sm", "unknown"}, "harness": {"claude_code", "codex", "deepseek_harness", "unknown"}}


@pytest.fixture
def shells(box, tmp_path, monkeypatch):
    """The real ledger and policies: a Codex shell in the folder of T0 and a Claude session for the other role."""
    for name in list(os.environ):
        if name.startswith(("CODEX_", "CLAUDE", "ANTHROPIC_")) or name in DISPATCH_MARKERS:
            monkeypatch.delenv(name)
    monkeypatch.setitem(sys.modules, "agent_messages", ledger)
    box.data["routes"], box.data["roles"][1]["max_class"] = [{"from": T0, "to": MANAGER}, {"from": MANAGER, "to": T0}], "own"
    box.file.write_text(json.dumps(box.data))
    (tmp_path / ".vnx").mkdir()
    (tmp_path / ".vnx" / "content_boundary.json").write_text(json.dumps({"version": 1, "provider_class_rules": [
        {"provider": name, "classes": ["public", "own"], "projects": ["operating", "programma"],
         "decision": "B-20261222-9b71eea2"} for name in ("claude", "codex")]}))
    box.set = lambda key, value: monkeypatch.setenv(f"VNX_OVERRIDE_MSG_{key}", value)
    for key, value in (("CODEX_ROLES", T0), ("CROSS_ACCOUNT", "1"), ("DOORBELL", "0")):
        box.set(key, value)
    ledger.transact(box.dir, lambda fold: [{"message_id": None, "event": "sweep", "project_id": None, "runner": "porter",
                                            "rung": 0, "reported": 0}], now=NOW)

    def codex(thread=THREAD):
        monkeypatch.setattr(roles, "current_session", REAL_SESSION)
        for name, value in (("THREAD_ID", thread), ("SESSION_ID", thread), ("SANDBOX", "seatbelt")):
            monkeypatch.setenv(f"CODEX_{name}", value)

    def claude(*who, **more):
        monkeypatch.setattr(roles, "current_session", lambda: box.me)
        box.be(*who, **more)

    def send(cwd, to, key):
        return ledger.send(box.dir, cwd=cwd, to_role=to, kind="request", data_class="own", body="hello", ref=None,
                           reply_to=None, now=NOW, **{"idempotency_key": key}).message_id
    box.codex, box.claude, box.send = codex, claude, send
    box.ack = lambda cwd, mid: ledger.ack(box.dir, mid, cwd=cwd, now=NOW).state
    box.done = lambda cwd, mid: ledger.update(box.dir, mid, cwd=cwd, state="done", note="ok", decision=None, now=NOW).state
    return box


def code_of(call, *args):
    with pytest.raises(ledger.Refused) as caught:
        call(*args)
    return caught.value.code


@pytest.mark.parametrize("name,value,why", [
    ("CODEX_THREAD_ID", None, "CODEX_THREAD_ID"), ("CODEX_THREAD_ID", "", "CODEX_THREAD_ID"),
    ("CODEX_THREAD_ID", "-x", "CODEX_THREAD_ID"), ("CODEX_THREAD_ID", THREAD + "\n", "CODEX_THREAD_ID"),
    ("CODEX_SESSION_ID", "parent", "CODEX_SESSION_ID"), ("CODEX_SESSION_ID", "", "CODEX_SESSION_ID"),
    ("CLAUDE_CODE_SESSION_ID", "c", "Claude Code"), ("CLAUDE_PID", "7", "Claude Code"),
    *((marker, "dlv-x", "dispatch") for marker in DISPATCH_MARKERS)])
def test_a_codex_shell_that_is_not_certainly_its_own_thread_is_refused(shells, monkeypatch, name, value, why):
    shells.codex()
    assert roles.current_session() == roles.Session(THREAD, "codex", "unknown", None, None)
    monkeypatch.delenv("CODEX_SESSION_ID")
    assert roles.current_session().session == THREAD  # it may be absent
    monkeypatch.delenv(name, raising=False) if value is None else monkeypatch.setenv(name, value)
    with pytest.raises(ledger.Refused, match=why) as caught:
        roles.current_session()
    assert caught.value.code == "session_unknown"


@pytest.mark.parametrize("value,opened", [
    (T0, True), (f" {MANAGER} , {T0}", True), ("", False), (MANAGER, False), (f"{T0},no/such", False), (T0 + "x", False), (None, False)])
def test_a_role_is_closed_for_codex_until_it_is_named(shells, tmp_path, monkeypatch, value, opened):
    shells.codex()
    shells.set("CODEX_ROLES", value or "")
    if value is None:  # the global file cannot be read, and the environment below it would open the role
        (tmp_path / "config.json").write_text("{")
        for key, text in (("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "config.json")), ("VNX_MSG_CODEX_ROLES", T0)):
            monkeypatch.setenv(key, text)
        monkeypatch.delenv("VNX_OVERRIDE_MSG_CODEX_ROLES")
    if opened:
        assert shells.listen()[0].harness == "codex"
    else:
        assert code_of(shells.listen) == "account_not_allowed" and not ledger.read_fold(shells.dir).listeners


def _both_hold(box):
    box.claude("m", account="sm")
    roles.listen(box.dir, cwd=box.other, run_id=None, now=NOW)
    box.codex()
    return box.listen()[0]


def test_a_codex_holder_goes_through_every_command(shells):
    box, me = shells, _both_hold(shells)
    assert (me.session, me.harness, me.account, me.pid, me.pid_started) == (THREAD, "codex", "unknown", None, None)
    assert box.listen() == (me, ())
    box.codex("0199-thread-b")
    assert code_of(box.listen) == "role_held" and code_of(box.release) == "not_listener"
    box.claude("c", pid=2)
    assert code_of(box.listen) == "role_held"
    assert roles.listener_states(ledger.read_fold(box.dir), roles.load_roles())[T0] == "listening"
    box.claude("m", account="sm")
    first, second = box.send(box.other, T0, "k1"), box.send(box.other, T0, "k2")
    box.codex()
    assert [item["body"] for item in ledger.inbox(box.dir, cwd=box.cwd)] == ["hello", "hello"]
    assert (box.ack(box.cwd, first), box.done(box.cwd, first), box.ack(box.cwd, second)) == ("taken", "done", "taken")
    back = box.send(box.cwd, MANAGER, "k1")
    box.claude("m", account="sm")
    assert (box.ack(box.other, back), box.done(box.other, back)) == ("taken", "done")
    box.codex()
    assert box.ack(box.cwd, back) == "done" and box.release() == ()
    assert box.listen()[0].action == "registered" and box.release(T0, DECISION) == (second,)
    lines = _lines(box.dir)
    for line in lines:
        for name, allowed in OLD_VALUES.items():
            assert {line[key] for key in (name, f"from_{name}") if key in line} <= allowed
    assert {"listener", "sent"} <= {line["event"] for line in lines if "codex" in line.values()}
    assert not ledger.read_fold(box.dir).damaged


def test_codex_always_counts_as_another_account_and_a_closed_role_stops_its_holder(shells):
    box, _ = shells, _both_hold(shells)
    sent = box.send(box.cwd, MANAGER, "k1")
    fold, book = ledger.read_fold(box.dir), roles.load_roles()
    read = lambda reader, cross: agent_message_read_policy.check_read(fold.messages[sent], reader=reader, book=book, cross_account=cross)
    assert [read(fold.listeners[T0], cross) for cross in (True, False, 1)] == ["allow"] + ["account_crosses"] * 2
    box.set("CROSS_ACCOUNT", "0")
    assert code_of(box.send, box.cwd, MANAGER, "k2") == "account_crosses"
    box.claude("m", account="sm")
    assert code_of(box.send, box.other, T0, "k2") == "account_crosses"
    box.set("CROSS_ACCOUNT", "1"), box.set("CODEX_ROLES", "")
    assert code_of(box.ack, box.other, sent) == "account_crosses"
    assert code_of(box.send, box.other, T0, "k2") == "reader_unknown"
    box.codex()
    assert code_of(box.send, box.cwd, MANAGER, "k2") == "sender_unknown" and code_of(box.release) == "account_not_allowed"
    assert code_of(box.ack, box.cwd, sent) == "reader_unknown"


@pytest.mark.parametrize("harness", ["claude_code", "deepseek_harness", "unknown"])
def test_no_other_session_with_an_unknown_account_gets_in(shells, monkeypatch, harness):
    box, me = shells, _both_hold(shells)
    sent = box.send(box.cwd, MANAGER, "k1")
    message = ledger.read_fold(box.dir).messages[sent]
    book, other = roles.load_roles(), dataclasses.replace(me, harness=harness)
    line = {"from_role": T0, "to_role": MANAGER, "data_class": "public"}
    assert agent_message_policy.check_send(line, sender=other, book=book, sent_last_hour=0, rate_limit=9,
                                           cross_account=True) == "sender_unknown"
    read = lambda message, reader: agent_message_read_policy.check_read(message, reader=reader, book=book, cross_account=True)
    assert read(message, me) == "allow" and read(message, other) == "reader_unknown"
    assert read(dataclasses.replace(message, from_harness=harness), ledger.read_fold(box.dir).listeners[MANAGER]) == "account_crosses"
    assert [roles.open_codex_pair("codex", name, T0, book) for name in ("unknown", "vnx", "sm")] == [True, False, False]
    box.release()
    box.claude("c", harness=harness, account="unknown")
    assert code_of(box.listen) == code_of(box.release) == "account_not_allowed"
    box.codex()  # then a whole Claude session next to only CODEX_SESSION_ID: still a Codex shell, so refused
    monkeypatch.delenv("CODEX_THREAD_ID"), monkeypatch.delenv("CODEX_SANDBOX")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "c"), monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    with pytest.raises(ledger.Refused, match="session_unknown CODEX_THREAD_ID"):
        roles.current_session()
