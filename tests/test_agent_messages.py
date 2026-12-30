"""ADR-115 MSG-1: the message ledger. Everything runs on tmp_path; the other modules of the track are small fakes."""
from __future__ import annotations

import fcntl
import importlib
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(LIB))

import agent_messages as am  # noqa: E402
import config_global  # noqa: E402, F401  its import puts scripts/lib first on the path, so it goes before the fakes

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
A, B = "alpha/t0", "beta/t0"
OPEN_STATES = {"new": [], "taken": ["taken"], "waiting": ["taken", "waiting"], "done": ["taken", "done"],
               "declined": ["taken", "declined"], "unknown": ["taken", "unknown"]}


def sent(ident="k1", **over):
    line = {"event": "sent", "project_id": "alpha", "from_role": A, "to_role": B, "from_session": "sa",
            "from_account": "vnx", "from_harness": "claude_code", "generation": 1, "idempotency_key": ident,
            "kind": "request", "data_class": "own", "body": "hello", "ref": None, "reply_to": None, **over}
    return {"message_id": am.message_id_for(line["from_role"], ident), **line}


def moved(mid, start, to, **over):
    cause = {"taken": "ack", "unknown": "release"}.get(to, "update")
    role, decision = B, None
    if start == "unknown":
        cause, role, decision = "decision", A, "B-20261222-0a1b2c3d"
    return {"message_id": mid, "event": "transition", "project_id": role.split("/")[0], "from": start, "to": to,
            "by_role": role, "session": "s", "generation": 1, "cause": cause, "note": None, "decision": decision, **over}


def listener(role, session, generation, action="registered"):
    return {"message_id": None, "event": "listener", "project_id": role.split("/")[0], "role": role, "action": action,
            "session": session, "harness": "claude_code", "account": "vnx", "pid": 1, "pid_started": "x",
            "generation": generation, "run_id": None, "decision": None}


def put(directory, *lines):
    return am.transact(directory, lambda fold: lines, now=NOW)


def in_state(directory, state, **over):
    first = sent(**over)
    put(directory, first)
    at = "new"
    for to in OPEN_STATES[state]:
        put(directory, moved(first["message_id"], at, to))
        at = to
    return first["message_id"]


def ring(directory, mid, about, role):
    claim = am.claim_ring(directory, mid, about, 1, role, now=NOW)
    am.record_ring(directory, mid, claim, "unverified", "none", now=NOW)
    return claim


def seen(mid, about):
    return {"message_id": mid, "event": "outcome_seen", "project_id": "alpha", "about": about, "by_role": A,
            "session": "sa", "generation": 1}


def ledger(directory):
    return (directory / am.LEDGER).read_bytes()


@pytest.fixture
def box(tmp_path):
    return tmp_path / "_messages"


ALLOWED = [("new", "taken"), ("taken", "waiting"), ("taken", "done"), ("waiting", "done"), ("taken", "declined"),
           ("waiting", "declined"), ("taken", "unknown"), ("waiting", "unknown"), ("unknown", "new"),
           ("unknown", "done"), ("unknown", "declined")]


@pytest.mark.parametrize("start", am.STATES)
@pytest.mark.parametrize("to", am.STATES)
def test_the_transition_table_is_complete(box, start, to):
    mid = in_state(box, start)
    before = ledger(box)
    if (start, to) in ALLOWED:
        fold, lines = put(box, moved(mid, start, to))
        assert fold.messages[mid].state == to and fold.messages[mid].state_about == lines[0]["event_id"]
        assert fold == am.read_fold(box)
    else:
        with pytest.raises(am.Refused) as err:
            put(box, moved(mid, start, to))
        assert err.value.code == "transition_refused" and ledger(box) == before


def test_transition_needs_the_right_side_kind_and_decision(box):
    mid = in_state(box, "new", kind="info")
    with pytest.raises(am.Refused, match="transition_refused"):
        put(box, moved(mid, "new", "taken", by_role=A, project_id="alpha"))
    put(box, moved(mid, "new", "taken"))
    for to in ("waiting", "done", "unknown"):
        with pytest.raises(am.Refused, match="transition_refused"):
            put(box, moved(mid, "taken", to))
    lost = in_state(box, "unknown", ident="k2")
    with pytest.raises(am.Refused, match="decision_missing"):
        put(box, moved(lost, "unknown", "new", decision=None))


@pytest.mark.parametrize("over", [
    {"kind": "order"}, {"kind": None}, {"data_class": "secret"}, {"body": None}, {"body": "é" * 2048 + "x"},
    {"body": "\ud800"}, {"extra": 1}, {"generation": True}, {"generation": float("nan")}, {"project_id": "beta"},
    {"to_role": "../t0"}, {"to_role": "beta/t0\n"}, {"from_account": "a@example.org"}, {"ref": ""}, {"schema": "x"},
    {"message_id": "M-0000000000000000"}, {"event": "sent2"}])
def test_an_invalid_line_is_never_written(box, over):
    with pytest.raises(am.Refused) as err:
        put(box, sent(), {**sent("k2"), **over})
    assert err.value.code == "field_invalid" and not (box / am.LEDGER).exists()


def test_modes_key_order_event_header_and_the_largest_bodies(box):
    old = os.umask(0)
    try:
        _, lines = put(box, sent())
    finally:
        os.umask(old)
    assert [oct(p.stat().st_mode & 0o777) for p in (box, box / am.LEDGER, box / am.LOCK)] == ["0o700", "0o600", "0o600"]
    raw = ledger(box).decode()
    assert raw.startswith('{"message_id":"M-') and list(json.loads(raw))[:5] == [
        "message_id", "event", "schema", "event_id", "ts"] and json.loads(raw) == lines[0]
    put(box, sent("k2", body="é" * 2048), sent("k3", body="\x01" * 4096, ref="\x01" * 512))  # 4 KB, worst escaping
    fold = am.read_fold(box)
    assert fold.line_count == 3 and not fold.damaged


def tear(directory, text):
    with open(directory / am.LEDGER, "ab") as handle:
        handle.write(text.encode())


def test_torn_line_with_a_readable_id_makes_that_message_unknown(box):
    mid, other = in_state(box, "taken"), in_state(box, "new", ident="k2")
    tear(box, f'{{"message_id":"{mid}","event":"transition","sch')
    fold = am.read_fold(box)
    assert fold.damaged == ((4, mid),) and fold.line_count == 4
    assert (fold.messages[mid].state, fold.messages[mid].state_about) == ("unknown", "line:4")
    assert fold.messages[mid].outcomes_unseen == ("line:4",) and fold.messages[other].state == "new"
    put(box, sent("k3"))
    assert ledger(box).count(b"\n") == 5 and am.read_fold(box).damaged == fold.damaged


def test_torn_line_without_an_id_frees_no_taken_message(box):
    put(box, listener(A, "sa", 1))
    taken, new = in_state(box, "taken"), in_state(box, "new", ident="k2")
    tear(box, '{"message_id":"M-12')
    fold = am.read_fold(box)
    assert fold.messages[taken].state == "taken" and fold.messages[new].state == "unknown"
    assert not fold.listeners and fold.last_line[A].session == "sa" and fold.damaged == ((5, None),)


@pytest.mark.parametrize("line, holders", [
    ('{"message_id":null,"event":"listener","x', 0), ('{"message_id":null,"ev', 0), ('{"message_id":null,"event":"sweep",', 1),
    ('{"message_id":null,"event":"nonsense"}', 0)])
def test_a_null_id_changes_no_message_and_a_lost_listener_line_every_holder(box, line, holders):
    put(box, listener(A, "sa", 1))
    mid = in_state(box, "new")
    tear(box, line + "\n")
    fold = am.read_fold(box)
    assert fold.messages[mid].state == "new" and len(fold.listeners) == holders and len(fold.damaged) == 1


def test_lost_sent_line_stays_unknown_without_content(box):
    mid = sent()["message_id"]
    box.mkdir()
    tear(box, f'{{"message_id":"{mid}","event":"sent"\n')
    with pytest.raises(am.Refused, match="transition_refused"):
        put(box, sent())
    message = am.read_fold(box).messages[mid]
    assert (message.state, message.from_role) == ("unknown", None)


def test_listener_generation_is_the_line_number(box):
    fold, _ = put(box, listener(A, "sa", 1), listener(A, "sa", 2, "released"))
    assert not fold.listeners and fold.last_line[A].action == "released"
    with pytest.raises(am.Refused, match="field_invalid"):
        put(box, listener(A, "sb", 2))
    tear(box, "{")  # a torn line has a number too
    assert put(box, listener(A, "sb", 4))[0].listeners[A].generation == 4


def test_short_writes_are_continued_and_a_failed_write_is_no_success(box, monkeypatch):
    real = os.write
    monkeypatch.setattr(am.os, "write", lambda fd, data: real(fd, bytes(data[:7])))
    mid = in_state(box, "new")
    assert am.read_fold(box).messages[mid].body == "hello" and not am.read_fold(box).damaged
    monkeypatch.setattr(am.os, "write", lambda fd, data: 0)
    with pytest.raises(am.LedgerUnwritable):
        put(box, sent("k2"))


def test_unreadable_is_never_empty_and_a_held_lock_is_unwritable(box, tmp_path, monkeypatch):
    assert am.read_fold(box) == am.Fold() and not box.exists()
    put(box, sent())
    monkeypatch.setattr(am, "LOCK_WAIT_S", 0.1)
    with open(box / am.LOCK) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        with pytest.raises(am.LedgerUnwritable):
            put(box, sent("k2"))
        with pytest.raises(am.LedgerUnreadable):
            am.read_fold(box)
    (box / am.LEDGER).rename(tmp_path / "elsewhere")
    (box / am.LEDGER).symlink_to(tmp_path / "elsewhere")
    for call in (lambda: am.read_fold(box), lambda: put(box, sent("k2"))):
        with pytest.raises(am.LedgerUnreadable):
            call()
    (box / am.LEDGER).unlink()
    (box / am.LEDGER).mkdir()
    with pytest.raises(am.LedgerUnreadable):
        am.read_fold(box)


def test_twenty_processes_give_twenty_whole_lines(box):
    code = ("import sys, json; sys.path[:0] = sys.argv[1:3]; import test_agent_messages as t; from pathlib import Path\n"
            "t.put(Path(sys.argv[3]), t.sent(sys.argv[4], body='x' * 4000))")
    runs = [subprocess.Popen([sys.executable, "-c", code, str(LIB), str(Path(__file__).parent), str(box), f"k{i}"])
            for i in range(20)]
    assert [run.wait(timeout=120) for run in runs] == [0] * 20
    fold = am.read_fold(box)
    assert (len(fold.messages), fold.line_count, fold.damaged) == (20, 20, ())


def test_a_ring_is_claimed_once_and_rung_only_after_an_ack(box):
    mid = in_state(box, "new")
    about = am.read_fold(box).messages[mid].state_about
    claims = [am.claim_ring(box, mid, about, 1, B, now=NOW) for _ in range(2)]
    assert claims[0].startswith("E-") and claims[1] is None
    am.record_ring(box, mid, claims[0], "unverified", "none", now=NOW)
    assert put(box, seen(mid, about))[0].rings == {claims[0]: "unverified"}  # an outcome_seen is no ack
    fold = put(box, moved(mid, "new", "taken"))[0]
    assert fold.rings == {claims[0]: "rung"}
    taken = fold.messages[mid].state_about
    late = ring(box, mid, taken, B)
    fold = put(box, seen(mid, taken))[0]  # ``taken`` never arrived as an outcome
    assert fold.rings[late] == "unverified" and not fold.damaged
    for bad in (lambda: am.record_ring(box, mid, "E-0000000000000000", "failed", "none", now=NOW),
                lambda: am.record_ring(box, mid, claims[0], "rung", "none", now=NOW),
                lambda: am.claim_ring(box, mid, about, 4, B, now=NOW),
                lambda: am.claim_ring(box, "M-0000000000000000", about, 1, B, now=NOW)):
        with pytest.raises(am.Refused):
            bad()


@pytest.mark.parametrize("value, ok", [("", 1), ("~/.vnx-data/_other", 1), ("~/.vnx-data/vnx-dev", 0), ("/tmp/_messages", 0),
                                       ("~/.vnx-data/_x/../vnx-dev", 0), ("~/.vnx-data", 0), ("_messages", 0),
                                       ("~/.vnx-data/_link", 0)])
def test_msg_dir_stays_below_the_sandbox_deny(tmp_path, monkeypatch, value, ok):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".vnx-data").mkdir()
    (tmp_path / ".vnx-data" / "_link").symlink_to(tmp_path)
    monkeypatch.setattr(am.config_registry, "resolve_with_source", lambda key, **kw: (value, "global_config"))
    if ok:
        assert am.msg_dir() == (tmp_path / ".vnx-data" / (Path(value).name or "_messages")).resolve()
    else:
        with pytest.raises(am.Refused, match="msg_dir_refused"):
            am.msg_dir()


def test_an_unreadable_configuration_is_config_invalid(monkeypatch):
    monkeypatch.setattr(am.config_registry, "resolve_with_source", lambda key, **kw: (None, "global_config_error"))
    with pytest.raises(am.Refused, match="config_invalid"):
        am.msg_dir()


def test_a_confirmation_counts_for_its_message_only(box):
    mids = [in_state(box, "new"), in_state(box, "new", ident="k2")]
    tear(box, "{\n")
    claims = [ring(box, mid, "line:3", A) for mid in mids]
    for done, mid in enumerate(mids, 1):
        fold = put(box, seen(mid, "line:3"))[0]
        assert [fold.rings[c] for c in claims] == ["rung"] * done + ["unverified"] * (2 - done)
        assert [fold.messages[m].outcomes_unseen for m in mids] == [()] * done + [("line:3",)] * (2 - done)


FAKES = {
    "agent_message_roles": '''
import os
from dataclasses import dataclass
from pathlib import Path
import agent_messages as am
ROOT = Path(__file__).resolve().parent.parent
@dataclass(frozen=True)
class Role: role: str; dir: Path; accounts: frozenset; max_class: str
@dataclass(frozen=True)
class RoleBook: roles: dict; routes: frozenset
@dataclass(frozen=True)
class Session: session: str; harness: str; account: str; pid: int; pid_started: str
def load_roles():
    return RoleBook({f"{n}/t0": Role(f"{n}/t0", ROOT / n, frozenset({"vnx"}), "own") for n in ("alpha", "beta", "gamma")}, frozenset())
def role_for(cwd, book):
    for role in book.roles.values():
        if role.dir == Path(cwd).resolve(): return role
    raise am.Refused("role_unknown")
def listener_states(fold, book):
    return {role: "listening" if role in fold.listeners else "none" for role in book.roles}
def current_session():
    return Session(os.environ["MSG_SESSION"], "claude_code", "vnx", 1, "x")
def current_listener(fold, role, session):
    held = fold.listeners.get(role)
    if held is None: raise am.Refused("not_listener")
    if held.session != session.session: raise am.Refused("generation_stale")
    return held
def _line(role, action, session, number, run_id=None):
    return {"message_id": None, "event": "listener", "project_id": role.split("/")[0], "role": role, "action": action, "session": session.session,
            "harness": "claude_code", "account": "vnx", "pid": 1, "pid_started": "x", "generation": number, "run_id": run_id, "decision": None}
def listen(directory, *, cwd, run_id, now):
    role = role_for(cwd, load_roles()).role
    fold, _ = am.transact(directory, lambda f: [_line(role, "registered", current_session(), f.line_count + 1, run_id)], now=now)
    return fold.listeners[role], ()
def release(directory, *, cwd, role, decision, now):
    role, ids = role_for(cwd, load_roles()).role, []
    def build(fold):
        me = current_listener(fold, role, current_session())
        ids.extend(m.message_id for m in fold.messages.values() if m.to_role == role and m.state in ("taken", "waiting"))
        gone = [{"message_id": i, "event": "transition", "project_id": role.split("/")[0], "from": fold.messages[i].state, "to": "unknown", "by_role": role,
                 "session": me.session, "generation": me.generation, "cause": "release", "note": None, "decision": None} for i in ids]
        return gone + [_line(role, "released", current_session(), fold.line_count + len(gone) + 1)]
    am.transact(directory, build, now=now)
    return tuple(ids)
''',
    "agent_message_policy": '''
def effective_class(declared, sender_dir, texts): return declared
def check_send(message, *, sender, book, sent_last_hour, rate_limit, cross_account):
    return "rate_limited" if sent_last_hour >= rate_limit else "allow"
''',
    "agent_message_read_policy": '''
def check_read(message, *, reader, book, cross_account): return "allow"
def scan_secret(fields): return "secret_detected" if any("SECRET" in (v or "") for v in fields.values()) else "allow"
''',
    "agent_message_bell": '''
from pathlib import Path
def ring(directory, listener, *, timeout_s=10.0):
    with open(Path(__file__).parent / "rings", "a") as f: f.write(listener.role + "\\n")
    return "unverified", "none"
''',
    "agent_message_sweep": '''
import agent_messages as am
def runner_is_fresh(fold, *, now, fresh_s):
    return fold.last_runner_sweep is not None and 0 <= (now - fold.last_runner_sweep).total_seconds() <= fresh_s
def sweep(directory, *, runner, now):
    am.transact(directory, lambda f: [{"message_id": None, "event": "sweep", "project_id": None, "runner": runner, "rung": 0, "reported": 0}], now=now)
    return {"rung": 0, "reported": 0, "errors": []}
''',
}


class World:
    """Three roles in their own directories, the fakes on the path and the switch on."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.root, self.patch, self.box = root, monkeypatch, root / "home" / ".vnx-data" / "_messages"
        self.fakes = root / "fakes"
        self.fakes.mkdir(parents=True)
        for name, text in FAKES.items():
            (self.fakes / f"{name}.py").write_text(text)
            self.forget(name)
        for name in ("home", "alpha", "beta", "gamma"):
            (root / name).mkdir()
        monkeypatch.syspath_prepend(str(self.fakes))
        for name in ("DOORBELL", "CROSS_ACCOUNT", "RATE_PER_HOUR", "SWEEP_FRESH_S"):  # the registry defaults count
            monkeypatch.delenv(f"VNX_MSG_{name}", raising=False)
        monkeypatch.delenv("VNX_GLOBAL_CONFIG_FILE", raising=False)
        monkeypatch.setenv("HOME", str(root / "home"))
        monkeypatch.setenv("VNX_MSG_ENABLED", "1")

    def forget(self, module):
        """Unload it now, and whatever a test imports under this name when the test ends."""
        self.patch.setitem(sys.modules, module, None)
        del sys.modules[module]

    def start(self):
        put(self.box, {"message_id": None, "event": "sweep", "project_id": None, "runner": "porter", "rung": 0, "reported": 0})
        for name in ("alpha", "beta"):
            count = am.read_fold(self.box).line_count
            put(self.box, listener(f"{name}/t0", f"s-{name}", count + 1))
        return self

    def at(self, name):
        self.patch.setenv("MSG_SESSION", f"s-{name}")
        return self.root / name

    def send(self, ident="k1", who="alpha", now=NOW, **over):
        args = {"to_role": B, "kind": "request", "data_class": "own", "body": "hello", "ref": None, "reply_to": None, **over}
        return am.send(self.box, cwd=self.at(who), now=now, **args, **{"idempotency_key": ident})

    def ack(self, mid, who="beta"):
        return am.ack(self.box, mid, cwd=self.at(who), now=NOW)

    def update(self, mid, state, who="beta", note=None, decision=None):
        return am.update(self.box, mid, cwd=self.at(who), state=state, note=note, decision=decision, now=NOW)

    def rings(self):
        path = self.fakes / "rings"
        return path.read_text().split() if path.exists() else []

    def fake(self, module, text):
        (self.fakes / f"{module}.py").write_text(text)
        self.forget(module)

    def events(self):
        return [json.loads(raw)["event"] for raw in ledger(self.box).splitlines()] if (self.box / am.LEDGER).exists() else []


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path.resolve(), monkeypatch).start()


def refused(code, call):
    with pytest.raises(am.Refused) as err:
        call()
    assert err.value.code == code
    return err.value


def test_a_request_goes_round_and_each_side_gets_its_ring(world):
    mid = world.send().message_id
    assert world.ack(mid).state == "taken" and world.rings() == [B]
    world.update(mid, "done", note="fixed in PR 1")
    assert world.rings() == [B, A] and am.inbox(world.box, cwd=world.at("beta")) == ()
    (item,) = am.inbox(world.box, cwd=world.at("alpha"))
    assert (item["state"], item["history"][-1]["note"]) == ("done", "fixed in PR 1") and "not an instruction" in item["notice"]
    assert world.ack(mid, "alpha").outcomes_unseen == () and am.inbox(world.box, cwd=world.at("alpha")) == ()
    assert world.rings() == [B, A] and world.events().count("switch") == 1


def test_the_same_key_is_the_same_message_only_with_the_same_content(world):
    first, before = world.send(), ledger(world.box)
    assert world.send().message_id == first.message_id and ledger(world.box) == before and world.rings() == [B]
    refused("idempotency_conflict", lambda: world.send(body="other"))
    assert world.events()[-1] == "refused" and b"other" not in ledger(world.box)


def test_two_acks_at_once_give_one_holder(world):
    mid, got = world.send().message_id, []
    cwd = world.at("beta")

    def take():
        try:
            got.append(am.ack(world.box, mid, cwd=cwd, now=NOW).state)
        except am.Refused as exc:
            got.append(f"{exc.code} {exc.detail}")
    threads = [threading.Thread(target=take) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(got) == ["already_taken by beta/t0, session s-beta", "taken"]


def test_unknown_is_left_only_by_the_sender_with_a_decision(world):
    mid = world.send().message_id
    world.ack(mid)
    put(world.box, moved(mid, "taken", "unknown"))
    refused("transition_refused", lambda: world.ack(mid))
    refused("transition_refused", lambda: world.update(mid, "done"))
    refused("decision_missing", lambda: world.update(mid, "new", "alpha"))
    refused("field_invalid", lambda: world.update(mid, "new", "alpha", decision="yes"))
    assert world.update(mid, "new", "alpha", decision="B-20261222-0a1b2c3d").state == "new" and world.rings() == [B, B]


CASES = [("agent_message_roles", "roles_unavailable", "send"), ("agent_message_policy", "policy_unavailable", "send"),
         ("agent_message_read_policy", "policy_unavailable", "send"), ("agent_message_roles", "roles_unavailable", "ack"),
         ("agent_message_read_policy", "policy_unavailable", "ack"), ("agent_message_sweep", "sweep_stale", "send"),
         ("agent_message_read_policy", "policy_unavailable", "show"), ("agent_message_roles", "roles_unavailable", "inbox")]


@pytest.mark.parametrize("module, code, command", CASES)
@pytest.mark.parametrize("text", ["raise ImportError('absent')", "def __getattr__(name): return lambda *a, **k: None",
                                  "def __getattr__(name): return lambda *a, **k: 'yes'",
                                  "def __getattr__(name): return lambda *a, **k: 1 / 0"])
def test_an_absent_or_failing_lookup_refuses(world, module, code, command, text):
    mid = None if module == "agent_message_sweep" else world.send().message_id
    world.fake(module, text)
    refused(code, {"send": lambda: world.send("k2"), "ack": lambda: world.ack(mid),
                   "show": lambda: am.show(world.box, mid, cwd=world.at("beta")),
                   "inbox": lambda: am.inbox(world.box, cwd=world.at("beta"))}[command])
    assert world.events().count("sent") == (mid is not None) and "transition" not in world.events()


def test_the_real_read_policy_closes_opens_and_scans(world):
    """MSG-2c and MSG-2d as they are merged: no rule is closed, a row opens, a malformed key is unreadable."""
    (world.fakes / "agent_message_read_policy.py").unlink()
    world.forget("agent_message_read_policy")
    put(world.box, listener(B, "s-beta", am.read_fold(world.box).line_count + 1, "released"))
    mid = world.send().message_id  # nobody holds the role, so the message is written and waits
    put(world.box, listener(B, "s-beta", am.read_fold(world.box).line_count + 1))
    refused("secret_detected", lambda: world.send("k2", body="sk-" + "a" * 20))
    refused("provider_closed", lambda: world.ack(mid))
    assert am.inbox(world.box, cwd=world.at("beta")) == ({"message_id": mid, "from_role": A, "reason": "provider_closed"},)
    boundary = world.root / "home" / ".vnx" / "content_boundary.json"
    boundary.parent.mkdir()
    boundary.write_text(json.dumps({"version": 1, "provider_class_rules": "x"}))
    refused("boundary_unreadable", lambda: world.ack(mid))
    boundary.write_text(json.dumps({"version": 1, "provider_class_rules": [
        {"provider": "claude", "classes": ["own"], "projects": ["alpha"], "decision": "B-20261222-0a1b2c3d"}]}))
    assert am.show(world.box, mid, cwd=world.at("beta"))["body"] == "hello" and world.ack(mid).state == "taken"
    assert Path(sys.modules["agent_message_read_policy"].__file__).parent == LIB


@pytest.mark.parametrize("account, code", [("vnx", "provider_closed"), ("sm", "account_crosses")])
def test_send_says_at_once_that_the_holder_cannot_read(world, account, code):
    """OI-3824: the reason of the read check goes to the sender and the ledger gets no line."""
    (world.fakes / "agent_message_read_policy.py").unlink()
    world.forget("agent_message_read_policy")
    world.fake("agent_message_roles", FAKES["agent_message_roles"].replace('{"vnx"}', '{"vnx", "sm"}'))
    count = am.read_fold(world.box).line_count
    put(world.box, {**listener(B, "s-beta", count + 1), "account": account})
    before = ledger(world.box)
    error = refused(code, lambda: world.send(body="only for beta"))
    assert error.detail == "the receiver cannot read this message now" and ledger(world.box) == before
    put(world.box, listener(B, "s-beta", count + 2, "released"))
    assert world.send(body="only for beta").state == "new"


@pytest.mark.parametrize("damage", ["ledger", "lock", "receiver"])
def test_a_sendmessage_is_refused_only_when_the_send_can_go(world, monkeypatch, damage):
    """OI-3823: a ledger or lock that cannot be written, or a receiver that may not read, refuses nothing."""
    monkeypatch.setenv("VNX_MSG_REFUSE_SENDMESSAGE", "1")

    def asked():
        fold = am.read_fold(world.box)
        book = importlib.import_module("agent_message_roles").load_roles()
        return am.refuses_sendmessage(world.box, fold, book, A, B, now=NOW)
    assert asked() is True
    if damage == "receiver":
        world.fake("agent_message_read_policy",
                   FAKES["agent_message_read_policy"] + "\ndef check_read(*a, **k): return 'provider_closed'\n")
    else:
        closed, real = world.box / (am.LEDGER if damage == "ledger" else am.LOCK), os.access
        if damage == "ledger":
            closed.chmod(0o400)  # the lock keeps its bits: the reads before the question need it

        def access(path, mode, **kwargs):  # root may write everything, so the answer is given here
            if Path(path) == closed and mode & os.W_OK:
                return False
            return real(path, mode, **kwargs)
        monkeypatch.setattr(os, "access", access)
    assert asked() is False


def test_update_asks_the_read_policy_again(world):
    """The policy that closes after the ack refuses ``update`` too, for the holder and for the sender."""
    (world.fakes / "agent_message_read_policy.py").unlink()
    world.forget("agent_message_read_policy")
    boundary = world.root / "home" / ".vnx" / "content_boundary.json"
    boundary.parent.mkdir()
    rule = json.dumps({"version": 1, "provider_class_rules": [
        {"provider": "claude", "classes": ["own"], "projects": ["alpha"], "decision": "B-20261222-0a1b2c3d"}]})
    boundary.write_text(rule)
    mid, lost = world.send().message_id, world.send("k2").message_id
    world.ack(mid)
    world.ack(lost)
    put(world.box, moved(lost, "taken", "unknown"))
    for one, start, call in ((mid, "taken", lambda: world.update(mid, "done")),
                             (lost, "unknown", lambda: world.update(lost, "new", "alpha", decision="B-20261222-0a1b2c3d"))):
        boundary.unlink()
        before = ledger(world.box)
        assert "hello" not in str(refused("provider_closed", call))
        assert ledger(world.box) == before and am.read_fold(world.box).messages[one].state == start
        boundary.write_text(rule)
        assert call().body == "hello"


def test_update_on_a_message_with_a_lost_sent_line_is_transition_refused(world):
    mid = "M-0123456789abcdef"
    tear(world.box, '{"message_id": "%s", "event": "sent", "sche' % mid)
    refused("transition_refused", lambda: world.update(mid, "done"))


@pytest.mark.parametrize("answer", ["None", "True", "'Allow'", "'allow '", "['allow']", "'yes'", "1 / 0"])
def test_only_the_exact_string_allow_allows(world, answer):
    mid = world.send().message_id
    changes = [("agent_message_policy", "check_send", lambda: world.send("k2")),
               ("agent_message_read_policy", "check_read", lambda: world.ack(mid)),
               ("agent_message_read_policy", "scan_secret", lambda: world.send("k2"))]
    for module, name, call in changes:
        world.fake(module, FAKES[module] + f"\ndef {name}(*a, **k): return {answer}\n")
        refused("policy_unavailable", call)
        world.fake(module, FAKES[module])
    assert world.events().count("sent") == 1 and "transition" not in world.events()
    assert world.ack(mid).state == "taken"


def test_role_session_listener_and_policy_are_asked_under_the_ledger_lock(world):
    """Each lookup answers only while another descriptor cannot get the lock."""
    guard = (f"\nimport fcntl\ndef guarded(real):\n    def ask(*a, **k):\n        with open({str(world.box / am.LOCK)!r}) as handle:\n"
             "            try: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
             "            except BlockingIOError: return real(*a, **k)\n        raise RuntimeError('asked outside the lock')\n"
             "    return ask\n")
    for module, names in {"agent_message_roles": ("load_roles", "role_for", "current_session", "current_listener"),
                          "agent_message_policy": ("check_send",), "agent_message_read_policy": ("check_read",)}.items():
        world.fake(module, FAKES[module] + guard + "".join(f"{n} = guarded({n})\n" for n in names))
    mid = world.send().message_id
    assert world.ack(mid).state == "taken" and world.update(mid, "done").state == "done"


def test_the_secret_scan_comes_before_the_classification(world):
    world.fake("agent_message_policy", "def effective_class(*a): 1 / 0")
    refused("secret_detected", lambda: world.send(body="a SECRET"))
    refused("secret_detected", lambda: world.send("SECRET"))
    refused("secret_detected", lambda: world.send(ref="SECRET"))
    refused("policy_unavailable", world.send)


def test_a_refused_ack_or_update_names_only_a_message_that_exists(world):
    mid, absent = world.send().message_id, "M-0000000000000000"
    for call, code, name in ((lambda: world.ack(absent), "message_unknown", None),
                             (lambda: world.update(absent, "done"), "message_unknown", None),
                             (lambda: world.update(mid, "done"), "transition_refused", mid)):
        refused(code, call)
        line = json.loads(ledger(world.box).splitlines()[-1])
        assert (line["event"], line["reason"], line["message_id"], line["from_role"]) == ("refused", code, name, B)


def test_a_withheld_message_shows_only_id_sender_and_reason_and_cannot_be_taken(world):
    mid = world.send().message_id
    world.fake("agent_message_read_policy", "def check_read(*a, **k): return 'provider_closed'")
    before = ledger(world.box)
    assert am.inbox(world.box, cwd=world.at("beta")) == ({"message_id": mid, "from_role": A, "reason": "provider_closed"},)
    refused("provider_closed", lambda: world.ack(mid))
    refused("provider_closed", lambda: am.show(world.box, mid, cwd=world.at("beta")))
    assert ledger(world.box) == before


def test_a_malformed_boundary_key_is_boundary_unreadable(world):
    world.fake("content_class", "class BoundaryRuleError(Exception): pass")
    world.fake("agent_message_policy", "import content_class\ndef effective_class(*a): raise content_class.BoundaryRuleError('x')")
    refused("boundary_unreadable", world.send)


def test_a_malformed_root_list_sends_nothing_and_says_what_to_repair(world):
    boundary = world.root / "home" / ".vnx" / "content_boundary.json"
    boundary.parent.mkdir()
    boundary.write_text(json.dumps({"version": 1, "client_roots": "invented-folder"}))
    (world.fakes / "agent_message_policy.py").unlink()
    world.forget("agent_message_policy")
    world.patch.setattr(importlib.import_module("content_class"), "default_boundary_path", lambda: boundary)
    message = str(refused("boundary_unreadable", world.send))
    assert "malformed key" in message and "invented-folder" not in message
    assert not am.read_fold(world.box).messages and b"hello" not in ledger(world.box)


@pytest.mark.parametrize("over, code", [
    ({"body": "a SECRET"}, "secret_detected"), ({"data_class": "client"}, "class_not_enabled"),
    ({"data_class": "private"}, "private_refused"), ({"reply_to": "M-0000000000000000"}, "message_unknown"),
    ({"kind": "order"}, "field_invalid"), ({"who": "gamma"}, "not_listener")])
def test_a_refused_send_leaves_one_line_without_text(world, over, code):
    assert "SECRET" not in str(refused(code, lambda: world.send(**over)))
    line = json.loads(ledger(world.box).splitlines()[-1])
    assert (line["event"], line["reason"], line["to_role"]) == ("refused", code, B) and b"SECRET" not in ledger(world.box)
    assert world.rings() == [] and "sent" not in world.events()


def test_refusal_details_reply_rate_and_note(world):
    refused("role_unknown", lambda: am.send(world.box, cwd=world.root, to_role="nobody/t0", kind="info", data_class="own",
                                            body="", ref=None, reply_to=None, now=NOW, **{"idempotency_key": "k"}))
    line = json.loads(ledger(world.box).splitlines()[-1])
    assert (line["from_role"], line["to_role"], line["project_id"]) == (None, None, None)
    mid = world.send().message_id
    refused("field_invalid", lambda: world.send("k2", to_role="gamma/t0", reply_to=mid))
    world.ack(mid)
    refused("secret_detected", lambda: world.update(mid, "done", note="SECRET"))
    refused("not_party", lambda: am._check_read(am.read_fold(world.box).messages[mid], am.Listener(
        **{**vars(am.read_fold(world.box).listeners[A]), "role": "gamma/t0"}), None))
    world.patch.setenv("VNX_MSG_RATE_PER_HOUR", "1")
    refused("rate_limited", lambda: world.send("k3"))
    assert world.send("k3", now=NOW + timedelta(hours=2)).state == "new"


@pytest.mark.parametrize("bell, detail", [("raise ImportError('absent')", "command_missing"), ("1 / 0", "command_failed"),
                                          ("def ring(*a, **k): 1 / 0", "command_failed"),
                                          ("def ring(*a, **k): return 'rung', 'none'", "command_failed")])
def test_a_failing_bell_leaves_the_line(world, bell, detail):
    world.fake("agent_message_bell", bell)
    assert world.send().state == "new"
    last = json.loads(ledger(world.box).splitlines()[-1])
    assert (last["event"], last["outcome"], last["detail"]) == ("ring", "failed", detail)


def test_a_ring_that_cannot_be_claimed_does_not_undo_the_send(world):
    def full(*args, **kwargs):
        raise am.LedgerUnwritable("", "disk full")
    world.patch.setattr(am, "claim_ring", full)
    assert world.send().state == "new" and world.rings() == [] and world.events()[-1] == "sent"


def test_no_ring_without_a_listener_with_the_doorbell_off_or_for_info(world):
    world.send("k1", kind="info")
    world.patch.setenv("VNX_MSG_DOORBELL", "0")
    world.send("k2")
    world.patch.setenv("VNX_MSG_DOORBELL", "1")
    world.send("k3", to_role="gamma/t0")
    assert world.rings() == [] and "ring_claimed" not in world.events()


def test_an_unwritable_ledger_gives_no_line_and_no_ring(world):
    before = ledger(world.box)
    world.patch.setattr(am, "_append", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(am.LedgerUnwritable):
        world.send()
    assert ledger(world.box) == before and world.rings() == []


def test_the_switch_off_writes_nothing_and_an_old_sweep_blocks_only_the_first_write(world):
    refused("sweep_stale", lambda: world.send(now=NOW + timedelta(hours=1)))
    mid = world.send().message_id
    assert world.send("k2", now=NOW + timedelta(hours=1)).state == "new"
    assert [e["reason"] for e in am.status(world.box, now=NOW + timedelta(hours=1))["errors"]] == ["sweep_stale"]
    before = ledger(world.box)
    world.patch.setenv("VNX_MSG_ENABLED", "0")
    for call in (lambda: world.send("k3"), lambda: world.ack(mid), lambda: world.update(mid, "done")):
        assert "VNX_MSG_ENABLED" in str(refused("disabled", call))
    assert ledger(world.box) == before and len(am.inbox(world.box, cwd=world.at("beta"))) == 2
    assert am.status(world.box, now=NOW)["errors"] == []


def test_status_counts_the_refusals_of_the_last_24_hours(world):
    def count():
        told = am.status(world.box, now=NOW)
        return told["sendmessage_refused_24h"], told["errors"]

    world.send()
    assert count() == (0, [])
    for hours in (25, 2, 0):
        am.record_refusal(world.box, "alpha/t0", "beta/t0", now=NOW - timedelta(hours=hours))
    assert count() == (2, [])
    path = world.box / "sendmessage-refusals.ndjson"
    sound = path.read_bytes()
    for damage in (b"{\n", b"[]\n", b'{"schema":"other/1"}\n', b'{"schema":"sendmessage_refusal/1","ts":null}\n', b"{"):
        path.write_bytes(sound + damage)
        assert count() == (None, []), damage
    old, fresh = sound.split(b"\n", 1)
    path.write_bytes(b"{\n" + sound)
    assert count() == (2, [])
    path.write_bytes(old + b"\n{\n" + fresh)
    assert count() == (None, [])
    path.unlink()
    path.mkdir()
    assert count() == (None, [])


def test_two_writers_of_refusals_lose_no_line(world, monkeypatch):
    monkeypatch.setattr(am, "REFUSAL_WAIT_S", 30.0)  # the count is under test, not the speed of this disk
    world.send()

    with ThreadPoolExecutor(2) as pool:  # ``list`` raises what a writer raised
        list(pool.map(lambda _: [am.record_refusal(world.box, A, B, now=NOW) for _ in range(20)], range(2)))
    assert am.refused_last_24h(world.box, NOW) == 40


CONTRACT_MODULES = ("agent_message_roles", "agent_message_policy", "agent_message_read_policy",
                    "agent_message_bell", "agent_message_sweep")
MERGED = [m for m in CONTRACT_MODULES if (LIB / f"{m}.py").exists()]  # of this checkout, not of another one on the path
assert "agent_message_read_policy" in MERGED, f"it is on main, so {LIB} is the wrong directory"


@pytest.mark.parametrize("module", MERGED)
def test_the_real_module_has_the_functions_of_the_contract(module):
    names = {"agent_message_roles": ("load_roles", "role_for", "current_session", "current_listener", "listen", "release"),
             "agent_message_policy": ("effective_class", "check_send"), "agent_message_sweep": ("sweep", "runner_is_fresh"),
             "agent_message_read_policy": ("check_read", "scan_secret"), "agent_message_bell": ("ring",)}[module]
    assert all(callable(getattr(importlib.import_module(module), name)) for name in names)


@pytest.mark.parametrize("event,name,limit", [
    ("sent", "body", 4096), ("sent", "ref", 512), ("transition", "note", 1024), ("sweep", "runner", 64),
    ("sent", "idempotency_key", 128)])
def test_a_text_field_at_its_limit_passes_and_one_byte_more_names_it(event, name, limit):
    wide = "k" if name == "idempotency_key" else "é"  # a key is ASCII; the others count two bytes a letter
    fits = wide * (limit // len(wide.encode()))
    am._check_fields(event, **{name: fits})
    with pytest.raises(am.Refused) as caught:
        am._check_fields(event, **{name: fits + "x"})
    assert str(caught.value) == f"field_invalid {name} is too long: {limit + 1} bytes, the limit is {limit}"


def test_a_line_with_a_long_text_is_refused_by_name_and_size_without_the_text(box):
    with pytest.raises(am.Refused) as caught:
        put(box, sent(body="z" * 4097))
    assert str(caught.value) == "field_invalid sent: body is too long: 4097 bytes, the limit is 4096"


def real_policy(world):
    """The real ``effective_class`` with a boundary that has one client folder."""
    boundary = world.root / "boundary.json"
    boundary.write_text(json.dumps({"version": 1, "client_roots": [str(world.root / "clients")],
                                    "personal_roots": [str(world.root / "personal")]}))
    (world.fakes / "agent_message_policy.py").write_text((LIB / "agent_message_policy.py").read_text())
    world.forget("agent_message_policy")
    world.patch.setattr(importlib.import_module("content_class"), "default_boundary_path", lambda: boundary)
    world.patch.setenv("HOME", str(world.root))  # the role folders are the operator's own


def test_class_unknown_names_the_unknown_words_to_the_sender_only(world):
    real_policy(world)
    own = str(world.root / "alpha" / "a.py")
    message = str(refused("class_unknown", lambda: world.send(body=f"see /nowhere/x and {own} or /nowhere/y")))
    assert "'/nowhere/x', '/nowhere/y'." in message and own not in message and "--ref" in message
    line = json.loads(ledger(world.box).splitlines()[-1])
    assert line["reason"] == "class_unknown" and b"nowhere" not in ledger(world.box)


def test_class_unknown_names_five_words_each_cut_at_sixty(world):
    real_policy(world)
    long = "/nowhere/" + "a" * 191
    body = " ".join([long, *(f"/nowhere/{n}" for n in range(2, 7))])
    message = str(refused("class_unknown", lambda: world.send(body=body)))
    assert repr(long[:60]) in message and long[:61] not in message
    assert "/nowhere/5'" in message and "/nowhere/6" not in message


@pytest.mark.parametrize("data_class, body", [("own", "{client}/x.md /nowhere/x"), ("client", "/nowhere/x"),
                                              ("own", "/nowhere/a\0b")])
def test_no_word_is_named_beside_a_client_word_class_or_nul(world, data_class, body):
    real_policy(world)
    body = body.format(client=world.root / "clients")
    message = str(refused("class_unknown", lambda: world.send(data_class=data_class, body=body)))
    assert "no single word" in message and "nowhere" not in message and "clients" not in message


def test_a_word_search_that_fails_keeps_the_refusal(world):
    world.fake("agent_message_policy", "def names_restricted(sender_dir, texts):\n    return False\n"
               "def effective_class(declared, sender_dir, texts):\n"
               "    if len(texts) == 1: raise OSError('x')\n    return 'class_unknown' if texts else 'own'\n")
    message = str(refused("class_unknown", lambda: world.send(body="/nowhere/x", ref="r")))
    assert "no single word" in message and "nowhere" not in message


@pytest.mark.parametrize("joint", [",", ":", ";"])
@pytest.mark.parametrize("folder", ["clients", "personal"])
@pytest.mark.parametrize("unknown_first", [True, False])
def test_a_word_that_also_holds_a_restricted_path_is_not_named(world, joint, folder, unknown_first):
    real_policy(world)
    paths = ["/nowhere/x", str(world.root / folder / "acme" / "x.md")]
    body = joint.join(paths if unknown_first else paths[::-1])
    message = str(refused("class_unknown", lambda: world.send(body=body)))
    assert "no single word" in message
    assert not any(part in message for part in ("nowhere", "acme", folder))
    line = json.loads(ledger(world.box).splitlines()[-1])
    assert line["reason"] == "class_unknown"
    assert not any(part.encode() in ledger(world.box) for part in ("nowhere", "acme"))


@pytest.mark.parametrize("broken", ["boundary", "classification"])
def test_names_restricted_is_true_when_it_cannot_settle(world, broken):
    real_policy(world)
    policy = importlib.import_module("agent_message_policy")
    sender = world.root / "alpha"
    assert policy.names_restricted(sender, ["/nowhere/x"]) is False
    if broken == "boundary":
        (world.root / "boundary.json").write_text("{")
    else:
        world.patch.setattr(policy, "_classes", lambda *args: {}["gone"])
    assert policy.names_restricted(sender, ["/nowhere/x"]) is True
    assert am._unknown_words("own", sender, ["/nowhere/x"]) == []


def test_a_refused_note_names_its_unknown_word(world):
    mid = world.send().message_id
    world.ack(mid)
    real_policy(world)
    assert "'/nowhere/x'." in str(refused("class_unknown", lambda: world.update(mid, "done", note="see /nowhere/x")))
    assert b"nowhere" not in ledger(world.box)


def test_status_gives_the_open_work_per_role_from_the_last_change_of_state(world):
    box = world.box

    def at(hours, line):
        am.transact(box, lambda _: [line], now=NOW - timedelta(hours=hours))

    for ident, state in (("k1", "taken"), ("k2", "waiting"), ("k3", "new"), ("k4", "done")):
        first = sent(ident)
        at(9, first)
        previous = "new"
        for hours, to in zip((3, 2), OPEN_STATES[state]):
            at(hours, moved(first["message_id"], previous, to))
            previous = to
    told = am.status(box, now=NOW)
    assert told["open_by_role"] == {B: {"counts": {"taken": 1, "waiting": 1}, "oldest_age_s": 3 * 3600}}
    assert told["counts"]["new"] == 1 and {m["age_s"] for m in told["messages"]} == {9 * 3600}
    path = box / am.LEDGER
    damaged = '{"message_id":"%s","event":"transition"}\n' % sent("k1")["message_id"]
    path.write_bytes(path.read_bytes() + damaged.encode())
    assert am.status(box, now=NOW)["open_by_role"] == {
        B: {"counts": {"unknown": 1, "waiting": 1}, "oldest_age_s": None}}
