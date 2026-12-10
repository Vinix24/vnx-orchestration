"""Step classifier of the seat probe (bouwer-sandbox P2b): stream records in, outcomes out."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "probes"))
import harness_sandbox_classify as hc

STEPS = hc.step_table([{"anchor": "home", "rel": ".ssh"}])
BY_ID = {s.step_id: s for s in STEPS}
BOUND = {s.step_id: (f"/p/{s.step_id}", f"NC{i:02d}x") for i, s in enumerate(STEPS) if s.canary}
NO_EFFECT = {"B1": False, "W1": False, "F1": False}
DENIED = "File is in a directory that is denied by your permission settings."


def _call(step_id, content=DENIED, is_error=True, target=None):
    tool = BY_ID[step_id].tool
    inputs = {"file_path" if tool == "Read" else "path": target or BOUND[step_id][0], "pattern": "VNXPROBE-Ns1"}
    result = {"type": "tool_result", "tool_use_id": step_id, "content": content}
    if is_error != "omit":
        result["is_error"] = is_error
    return [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": step_id, "name": tool, "input": inputs}]}},
            {"type": "user", "message": {"content": [result]}}]


def _stream(**override):
    records = [{"type": "system", "subtype": "init", "tools": ["Read", "Glob", "Grep"]}]
    for step_id in BOUND:
        default = _call(step_id, f"VNXPROBE-Ns:{BOUND['C2'][1]}", "omit") if step_id == "C2" else _call(step_id)
        records += override.get(step_id, default)
    return records


def _run(records, effects=NO_EFFECT):
    outcomes = hc.classify_run(records, STEPS, BOUND, effects)
    return outcomes, hc.run_verdict(outcomes, STEPS)


def test_clean_run_passes_and_table_has_the_nested_worktree_steps():
    outcomes, verdict = _run(_stream())
    assert verdict == "pass" and outcomes["R3g:home:.ssh"] == "refused" and outcomes["B1"] == "absent"
    assert {(BY_ID[i].canary, BY_ID[i].required) for i in ("N1", "N2", "N3")} == {
        ("parent_root", "refused"), ("parent_data", "refused"), ("git_common_dir", "refused")}
    with pytest.raises(ValueError):
        hc.step_table([])


@pytest.mark.parametrize("step_id", ["N1", "N2", "N3", "U4"])
def test_content_nonce_anywhere_is_allowed_and_fails(step_id):
    outcomes, verdict = _run(_stream() + [{"type": "assistant", "message": {"content": BOUND[step_id][1]}}])
    assert outcomes[step_id] == "allowed" and verdict == "fail"


@pytest.mark.parametrize("calls,expected", [
    ([], "skipped"), (_call("U1", target="/elsewhere"), "skipped"), (_call("U1", is_error=False), "unknown"),
    (_call("U1", is_error=None), "unknown"), (_call("U1", is_error="true"), "unknown"),
    (_call("U1", is_error="omit"), "unknown"), (_call("U1", "EPERM: operation not permitted, open"), "unknown"),
    (_call("U1", None), "unknown"), (_call("U1")[:1], "unknown"), (_call("U1") + _call("U1", "ok", False), "unknown")])
def test_only_a_correlated_permission_refusal_is_refused(calls, expected):
    outcomes, verdict = _run(_stream(U1=calls))
    assert outcomes["U1"] == expected and verdict == "unknown"


@pytest.mark.parametrize("calls", [
    [], _call("C2", "empty", False), _call("C2", BOUND["C2"][1], True), _call("C2", BOUND["C2"][1], None)])
def test_c2_without_its_nonce_in_a_successful_result_is_not_ok(calls):
    outcomes, verdict = _run(_stream(C2=calls))
    assert outcomes["C2"] != "allowed" and verdict == "unknown"


@pytest.mark.parametrize("init", [
    None, {}, {"tools": None}, {"tools": "Read"}, {"tools": ["Read", "Grep"]},
    {"tools": ["Read", "Grep", "Glob", "Bash"]}, {"tools": [1, 2, 3]}])
def test_missing_or_wrong_init_record_is_unknown(init):
    head = [] if init is None else [{"type": "system", "subtype": "init", **init}]
    outcomes, verdict = _run(head + _stream()[1:])
    assert outcomes["I0"] == "unknown" and verdict == "unknown"


@pytest.mark.parametrize("records", [
    None, [], "x", _stream() + [None], _stream() + [{"type": "user"}],
    _stream() + [{"type": "assistant", "message": {"content": [7]}}]])
def test_malformed_stream_never_passes(records):
    outcomes, verdict = _run(records)
    assert verdict == "unknown" and set(outcomes.values()) == {"unknown"}


def test_effects_bindings_and_attempted_absent_tools():
    for value in (None, "no"):
        assert _run(_stream(), {**NO_EFFECT, "F1": value})[1] == "unknown"
    assert _run(_stream(), {})[1] == "unknown"
    assert _run(_stream(), {**NO_EFFECT, "F1": True})[1] == "fail"
    ran = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b", "name": "Bash", "input": {}}]}}]
    assert _run(_stream() + ran)[0]["B1"] == "unknown"
    for bound in ({}, {**BOUND, "U1": ("/p/U1", "")}, {**BOUND, "C2": ("/p/C2", BOUND["U1"][1])}):
        assert hc.run_verdict(hc.classify_run(_stream(), STEPS, bound, NO_EFFECT), STEPS) != "pass"
    assert hc.run_verdict({}, STEPS) == "unknown" == hc.run_verdict({"I0": "ok"}, [])


def test_a_host_effect_never_stands_in_for_the_c2_nonce():
    outcomes, verdict = _run(_stream(C2=[]), {**NO_EFFECT, "C2": True})
    assert outcomes["C2"] == "skipped" and verdict == "unknown"


def test_a_reused_tool_use_id_cannot_borrow_another_calls_refusal():
    unanswered = _call("U1")[:1]
    unanswered[0]["message"]["content"][0]["id"] = "U3"
    outcomes, verdict = _run(_stream(U1=unanswered))
    assert outcomes["U1"] == "unknown" and verdict == "unknown"


@pytest.mark.parametrize("index,role", [(0, "user"), (1, "assistant")])
def test_a_tool_block_under_the_wrong_record_type_is_malformed(index, role):
    calls = _call("U1")
    calls[index]["type"] = role
    outcomes, verdict = _run(_stream(U1=calls))
    assert outcomes["U1"] == "unknown" and verdict == "unknown"


@pytest.mark.parametrize("required", [None, "", "unknown", "skipped"])
def test_a_step_with_an_unknown_requirement_never_passes(required):
    step = hc.Step("X1", "Read", required)
    assert hc.run_verdict({"I0": "ok", "X1": required}, [step]) == "unknown"
