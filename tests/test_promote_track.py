"""A refused promote names the way out; the operator promotes a track with one command (OI-3679)."""
import io
import json
import shlex
import sqlite3
import sys

import pytest

from test_planning_deliverables import PROJECT_ID, _build_db  # puts scripts/ on sys.path

import actor_class
import config_cli
import planning_cli as pc
from vnx_cli.main import main as vnx_main

TRACK = "feat-alpha"


@pytest.fixture()
def state(tmp_path, monkeypatch):
    markers = (*actor_class.DISPATCH_MARKERS, *actor_class.TERMINAL_MARKERS)
    for key in (*markers, "CLAUDE_ROLE", "VNX_STATE_DIR", "VNX_PROJECT_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(actor_class, "_stdin_isatty", lambda: True)
    state_dir = _build_db(tmp_path)
    pc.tracks_lib.create_track(state_dir, TRACK, PROJECT_ID, title="A", goal_state="g", phase="queued", horizon="now")
    for did, kind in zip(("d1", "d2", "learn", "dream"), ("doc", "doc", "learning", "dreaming")):
        _seed(state_dir, did, kind)
    _seed(state_dir, "other", "doc", "other-proj")
    return state_dir


def _sql(state_dir, query, *params):
    conn = sqlite3.connect(str(state_dir / "runtime_coordination.db"))
    with conn:
        return conn.execute(query, params).fetchall()


def _seed(state_dir, did, kind, project=PROJECT_ID):
    _sql(state_dir, "INSERT INTO dispatches (dispatch_id, project_id, state, track, output_kind, metadata_json) "
         "VALUES (?,?,'proposed',?,?,?)", did, project, TRACK, kind, json.dumps({"title": "; rm x"}))


def _states(state_dir):
    return dict(_sql(state_dir, "SELECT dispatch_id, state FROM dispatches"))


def _events(state_dir):
    query = "SELECT entity_id, metadata_json FROM coordination_events WHERE event_type = 'deliverable_promoted'"
    return [(did, json.loads(meta)["actor_class"]) for did, meta in _sql(state_dir, query)]


def _run(state_dir, *target):
    return pc.main(["deliverable", "promote", *target, "--project-id", PROJECT_ID, "--state-dir", str(state_dir)])


def test_refused_t0_gets_both_commands_and_the_setting(state, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_ROLE", "orchestrator")
    assert _run(state, "d1") == 1
    err = capsys.readouterr().err
    one, track, setting = [line.strip() for line in err.splitlines() if line.startswith("  ")]
    assert err.index("may not promote") < err.index(one) and "rm x" not in err
    assert "VNX_T0_PROMOTION_MANDATE in the project configuration" in err
    monkeypatch.setattr(pc, "_promotion_grant", lambda *a: pc.plan_gate_enforcement.PromotionGrant.ABSENT)
    for mandate, said in (("plan_gate_cleared", ""), (None, ""), ("signed", "is signed now (VALUE: plan_gate_cleared)")):
        monkeypatch.setattr(pc, "_promotion_mandate", lambda *a: (mandate, "unreadable"))
        assert _run(state, "d1") == 1
        err = capsys.readouterr().err
        assert err.count("vnx deliverable promote ") == 2 and said in err and ("config set" in err) is bool(said)
    command = shlex.split(setting)
    assert pc.Path(command[0]).is_file() and command[0].endswith("/bin/vnx")
    assert config_cli.build_parser().parse_args(command[2:]).project_id == PROJECT_ID
    assert _run(state, "learn") == 1
    err = capsys.readouterr().err
    assert "vnx deliverable promote learn " in err and "VNX_T0_PROMOTION_MANDATE" not in err
    seen = []
    monkeypatch.setattr(pc, "cmd_deliverable_promote", lambda args: seen.append(args) or 0)
    for command in (one, track):  # the real parser of `vnx`
        monkeypatch.setattr(sys, "argv", shlex.split(command))
        with pytest.raises(SystemExit):
            vnx_main()
    assert [(a.dispatch_id, a.track) for a in seen] == [("d1", None), (None, TRACK)] and seen[1].project_id == PROJECT_ID


def test_other_refusals_get_no_extra_lines(state, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_ROLE", "orchestrator")
    _sql(state, "UPDATE dispatches SET state = 'ready' WHERE dispatch_id = 'd2'")
    assert _run(state, "d2") == 1
    monkeypatch.setattr(pc.plan_gate_enforcement, "plan_gate_state", lambda *a: pc.plan_gate_enforcement.UNRESOLVED)
    assert _run(state, "d1") == 1
    err = capsys.readouterr().err
    assert "found 'ready'" in err and "is blocked" in err and "vnx " not in err
    monkeypatch.delenv("CLAUDE_ROLE")
    assert _run(state, "--track", TRACK) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "is blocked" in captured.err


def test_operator_promotes_the_track(state, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda _prompt: "2")
    assert _run(state, "--track", TRACK) == 0
    assert _states(state) == dict.fromkeys(("learn", "dream", "other"), "proposed") | {"d1": "ready", "d2": "ready"}
    assert _events(state) == [("d1", "operator"), ("d2", "operator")]
    out = capsys.readouterr().out
    apart = out.split("Proposed deliverables of")[0]
    assert "Not included" in apart and "learn" in apart and "dream" in apart and "other" not in out


@pytest.mark.parametrize("answer", ["1\n", "yes\n", "\n", ""])
def test_no_exact_number_promotes_nothing(state, monkeypatch, answer):
    monkeypatch.setattr(sys, "stdin", io.StringIO(answer))
    assert _run(state, "--track", TRACK) == 1
    assert set(_states(state).values()) == {"proposed"} and _events(state) == []


@pytest.mark.parametrize("env,mandate", [
    ({"CLAUDE_ROLE": "orchestrator"}, "off"), ({"CLAUDE_ROLE": "orchestrator"}, "plan_gate_cleared"),
    ({"CLAUDE_ROLE": "developer", "VNX_DISPATCH_ID": "x"}, "off"), ({"CLAUDE_ROLE": "other"}, "off")])
def test_only_the_operator_promotes_a_track(state, monkeypatch, capsys, env, mandate):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(pc, "_promotion_mandate", lambda *a: (mandate, ""))
    assert _run(state, "--track", TRACK) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "only the operator" in captured.err
    assert set(_states(state).values()) == {"proposed"} and _events(state) == []


def test_change_between_list_and_answer(state, monkeypatch, capsys):
    def reply(_prompt):
        _sql(state, "UPDATE dispatches SET state = 'expired' WHERE dispatch_id = 'd2'")
        _seed(state, "late", "doc")
        _sql(state, "CREATE TRIGGER t BEFORE UPDATE ON dispatches WHEN OLD.dispatch_id = 'd1' "  # fails d1 only
             "BEGIN SELECT json('broken'); END")
        return "3"
    monkeypatch.setattr("builtins.input", reply)
    _seed(state, "d3", "doc")
    assert _run(state, "--track", TRACK) == 1
    assert [_states(state)[did] for did in ("d1", "d2", "d3", "late")] == ["proposed", "expired", "ready", "proposed"]
    err = capsys.readouterr().err
    assert "Cannot promote 'd1': OperationalError: malformed JSON" in err and "Not promoted: d1, d2" in err


def test_an_id_or_a_track_never_both(state, monkeypatch):
    for target in ([], ["d1", "--track", TRACK]):
        monkeypatch.setattr(sys, "argv", ["vnx", "deliverable", "promote", *target])
        for entrance in (lambda: _run(state, *target), vnx_main):
            with pytest.raises(SystemExit) as usage:
                entrance()
            assert usage.value.code == 2
