"""ADR-116 SG-1: the switch, the caller, the path check and propose. Every home, folder, role and root is invented."""
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_message_roles as roles
import agent_messages as am
import config_registry
import config_store_db
import operator_queue as oq
import standing_grants as sg
from content_boundary_pin import pin_boundary

PID, NOW, DAY = "vnx-dev", datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc), timedelta(days=1)
SWITCH, DEFAULT, LIMIT = (f"VNX_STANDING_GRANTS_{name}" for name in ("ENABLED", "DEFAULT_DAYS", "MAX_DAYS"))
ITEM = {"id": "m-1", "argv": ["wc", "-l", "docs/plan.md"], "times": 3, "timeout_s": 30}
CALL = {"project_id": PID, "holder_role": "operating/t0", "action": "read_only_measurement", "scope_ref": "docs/plan.md",
        "items": [ITEM], "max_uses": 3, "expires_at": None}
TASK = {"holder_role": "vnx-dev/t0", "action": "next_plan_task", "items": [{"id": "dlv-0a1b"}], "max_uses": 1}
FAKE, LONG = "ghp_" + "a1B2" * 9, "d" * 120


def propose(box, **over):
    return sg.propose(box.state, **{**CALL, "root": box.root, "cwd": box.root, "now": NOW, **over})


def refused(box, code, kind=sg.InputRefused, **over):
    before = box.ledger.read_bytes()
    with pytest.raises(sg.GrantError) as caught:
        propose(box, **over)
    text = str(caught.value)
    assert (type(caught.value), caught.value.code, box.ledger.read_bytes()) == (kind, code, before), text
    assert not any(hidden in text for hidden in (str(box.base), FAKE, "plan.md", "operating", "zeta"))
    assert not any(FAKE.encode() in one.read_bytes() for one in box.state.iterdir())
    return text


@pytest.fixture
def box(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    box = SimpleNamespace(base=base, root=base / "project", state=base / "state", ledger=base / "state" / sg.LEDGER)
    box.messages, box.boundary, box.roles = base / "home/.vnx-data/_messages", base / "boundary.json", base / "roles.json"
    for folder in (box.root / "docs", box.root / "up", box.root / "a/b", box.state, box.messages, base / "Klanten/zeta/b"):
        folder.mkdir(parents=True)
    for name in ("docs/plan.md", "a/b/plan.md", FAKE, LONG):
        (box.root / name).write_text("plan\n")
    for name, target in (("out.md", box.roles), ("in.md", "docs/plan.md"), ("fake.md", FAKE), ("up/in", base / "Klanten/zeta")):
        (box.root / name).symlink_to(target)
    os.mkfifo(box.root / "pipe")
    box.roles.write_text(json.dumps({"version": 1, "routes": [], "roles": [
        {"role": "operating/t0", "dir": str(box.root), "accounts": ["vnx"], "max_class": "own"}]}))
    box.boundary.write_text(json.dumps({"version": 1, "client_roots": [str(base / "Klanten")], "personal_roots": []}))
    pin_boundary(monkeypatch, box.boundary)
    for name, value in (("HOME", base / "home"), ("VNX_OVERRIDE_MSG_ROLES_FILE", box.roles), ("VNX_OVERRIDE_MSG_ENABLED", 1)):
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(roles, "_probe", lambda pid: ("dead", None))  # so the next session may take the role over
    box.be = lambda name: monkeypatch.setattr(roles, "current_session", lambda: roles.Session(name, "claude_code", "vnx", 7, name))
    box.listen = lambda name: (box.be(name), roles.listen(am.msg_dir(), cwd=box.root, run_id=None, now=NOW))
    box.listen("s-1")
    propose(box, **TASK, expires_at=NOW + DAY)  # a line that every refusal must leave as it is
    return box


def row(box, **values):
    with sqlite3.connect(box.state / "runtime_coordination.db") as conn:
        config_store_db.ensure_config_tables(conn)
        conn.executemany("INSERT INTO project_config (project_id, config_key, config_value, updated_by) VALUES (?, ?, ?, 'op')",
                         [(PID, name, value) for name, value in values.items()])


@pytest.mark.parametrize("value, on", [("1", True), *((value, False) for value in (None, "0", "true", "1 ", ""))])
def test_only_the_exact_approved_row_is_on(box, monkeypatch, value, on):
    row(box, **({} if value is None else {SWITCH: value}))
    assert sg.enabled(PID, box.state) is on and sg.enabled("other-dev", box.state) is False
    monkeypatch.setattr(config_store_db, "make_db_resolver", lambda *a, **k: 1 / 0)
    assert sg.enabled(PID, box.state) is False
    rows = [config_registry.CONFIG_REGISTRY[name] for name in (SWITCH, DEFAULT, LIMIT)]
    assert [(one.default, one.scope, one.requires_approval) for one in rows] == [(n, "project", True) for n in ("0", "14", "30")]


def test_no_other_layer_and_no_damaged_store_turns_it_on(box, monkeypatch):
    (box.base / "global.json").write_text(json.dumps({"version": 1, "values": {SWITCH: {"value": "1"}}}))
    for name, value in (("VNX_GLOBAL_CONFIG_FILE", str(box.base / "global.json")), (SWITCH, "1"), ("VNX_OVERRIDE_" + SWITCH[4:], "1")):
        monkeypatch.setenv(name, value)
        assert config_registry.resolve_with_source(SWITCH)[0] == "1" and sg.enabled(PID, box.state) is False
    (box.state / "runtime_coordination.db").write_bytes(b"no database" * 99)
    assert sg.enabled(PID, box.state) is False
    refused(box, "config_invalid")


@pytest.mark.parametrize("values", [{DEFAULT: "31"}, {LIMIT: "13"}, *(
    {name: bad} for name in (DEFAULT, LIMIT) for bad in ("0", "-1", "x", "", "1.5", "999999999"))])
def test_a_wrong_number_of_days_is_config_invalid(box, values):
    row(box, **values)
    refused(box, "config_invalid")


@pytest.mark.parametrize("change", [
    lambda box, mp: mp.setattr(roles, "role_for", lambda *a: None), lambda box, mp: mp.setattr(am, "read_fold", lambda d: 1 / 0),
    lambda box, mp: box.be("s-1"), lambda box, mp: box.be("s-9"), lambda box, mp: box.roles.write_text("{"),
    lambda box, mp: (box.messages / am.LEDGER).unlink(), lambda box, mp: (box.messages / am.LEDGER).write_bytes(b"\xff\n")])
def test_the_caller_is_the_listener_and_any_doubt_is_role_unknown(box, monkeypatch, change):
    assert sg.caller(box.root / "docs") == ("operating/t0", "s-1")
    box.listen("s-2")
    assert sg.caller(box.root) == ("operating/t0", "s-2")
    refused(box, "role_unknown", sg.Refused, cwd=box.base)
    change(box, monkeypatch)
    refused(box, "role_unknown", sg.Refused)


@pytest.mark.parametrize("over", [TASK, {}])
def test_propose_writes_one_exact_line_and_only_once(box, over):
    before, made = box.ledger.read_bytes(), propose(box, **over, now=NOW + timedelta(microseconds=5))
    body = {**CALL, **over, "expires_at": "2027-01-06T12:00:00Z", "schema": "standing_grant_proposal/1",
            "scope_sha256": hashlib.sha256(b"plan\n").hexdigest()}
    line = {"event": "proposed", "project_id": PID, "proposal": body, "proposal_sha256": sg.proposal_sha256(body),
            "proposed_by": "operating/t0", "schema": "standing_grant/1", "ts": "2026-12-23T12:00:00Z"}
    whole = before + sg._encode(line) + b"\n"
    assert box.ledger.read_bytes() == whole
    for spelling in ("docs/plan.md", "in.md", "./docs//plan.md"):  # one real file, so one proposal
        assert propose(box, **over, scope_ref=spelling) == made and box.ledger.read_bytes() == whole
    assert propose(box, **over, expires_at=(NOW + 30 * DAY).astimezone(timezone(DAY / 24))).expires_at == "2027-01-22T12:00:00Z"


@pytest.mark.parametrize("code, over", [
    *(("secret_detected", {name: FAKE}) for name in ("project_id", "holder_role", "scope_ref")), ("input_invalid", {"action": FAKE}),
    *(("secret_detected", {"items": [{**ITEM, **one}]}) for one in ({"id": FAKE}, {"argv": ["wc", FAKE]})),
    ("secret_detected", {**TASK, "items": [{"id": FAKE}]}), ("secret_detected", {"scope_ref": "fake.md"}),  # where it leads to
    ("restricted_path", {"scope_ref": "../Klanten/zeta"}), ("program_not_allowed", {"items": [{**ITEM, "argv": ["git"]}]}),
    *(("restricted_path", {"items": [{**ITEM, "argv": ["wc", arg]}]}) for arg in ("../Klanten/zeta", "--x=../Klanten", "up")),
    *(("input_invalid", {"scope_ref": v}) for v in ("docs", "gone", "out.md", "../roles.json", "docs/../docs/plan.md", "pipe", 7, None)),
    *(("input_invalid", {"expires_at": bad}) for bad in (NOW + 30 * DAY + DAY / 86400, NOW, NOW - DAY, datetime(2027, 1, 1), "x")),
    *(("input_invalid", {"now": bad}) for bad in (datetime(2026, 12, 23), None, datetime.max.replace(tzinfo=timezone(-DAY / 2)))),
    *(("input_invalid", over) for over in ({"items": None}, {"max_uses": 4}, {"max_uses": None}, {"project_id": None},
                                           {"holder_role": "x"}, {**TASK, "holder_role": "other-dev/t0"}))])
def test_propose_refuses_and_writes_nothing(box, code, over):
    text = refused(box, code, **over)
    assert "github_token" in text or code != "secret_detected"


def test_a_point_that_this_ledger_does_not_know(box):
    old, made, whole = box.ledger.read_bytes(), propose(box), box.ledger.read_bytes()
    box.ledger.write_bytes(old)
    for sha in ("0" * 64, made.proposal_sha256):
        oq.open_point(PID, bron=2, ref=f"grant:{sha}", revisie=1, vraag="x?", sluit_bij="x", opened_by="T0", kopieerblok="x",
                      now="2026-12-23T12:30:00Z", state_dir=box.state)
    assert propose(box, expires_at=NOW + 2 * DAY)  # a point of another proposal is no reason to refuse
    refused(box, "point_exists")
    (box.state / oq.LEDGER_FILENAME).write_bytes(b"{\n")
    assert "inbox" in refused(box, "ledger_unreadable", sg.Refused)
    box.ledger.write_bytes(whole)
    assert propose(box) == made and box.ledger.read_bytes() == whole  # a proposal that stands needs no inbox


@pytest.mark.parametrize("folder, below", [("a/b", "plan.md"), ("a", "b/plan.md")])
def test_a_check_that_cannot_run_and_a_folder_swapped_for_a_link_refuse(box, monkeypatch, folder, below):
    check, digest = sg._refuse, hashlib.sha256(secret := b"figures of zeta\n").hexdigest()
    (box.base / "Klanten/zeta" / below).write_bytes(secret)

    def swap(*rules):  # runs after the path is resolved and before the file is opened
        if rules[0][1] == "not a path below the root" and not (box.root / folder).is_symlink():
            (box.root / folder).rename(box.base / "moved"), (box.root / folder).symlink_to(box.base / "Klanten/zeta")
        check(*rules)

    monkeypatch.setattr(sg, "_refuse", swap)
    assert digest not in refused(box, "input_invalid", scope_ref="a/b/plan.md") and (box.root / folder).is_symlink()
    assert not any(hidden in one.read_bytes() for one in box.state.iterdir() for hidden in (secret, digest.encode()))
    refused(box, "input_invalid", scope_ref=str(box.root / "docs/plan.md"))  # absolute, also inside the root
    assert "question" in refused(box, "input_invalid", scope_ref=LONG)
    for damage in (lambda: box.boundary.write_text("{"), box.boundary.unlink):
        damage()
        refused(box, "boundary_unreadable")
    monkeypatch.setattr(sg.secret_patterns, "find", lambda text: 1 / 0)
    refused(box, "input_invalid")


def test_a_codex_holder_of_an_opened_role_is_no_caller(box, monkeypatch):
    monkeypatch.setenv("VNX_OVERRIDE_MSG_CODEX_ROLES", "operating/t0")
    monkeypatch.setattr(roles, "current_session", lambda: roles.Session("t-1", "codex", "unknown", None, None))
    assert roles.listen(am.msg_dir(), cwd=box.root, run_id=None, now=NOW)[0].session == "t-1"
    with pytest.raises(sg.Refused, match="role_unknown"):
        sg.caller(box.root)
