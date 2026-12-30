"""OI-3542: a gate result says what the test runs of the reviewer gave."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts" / "lib"), str(ROOT / "scripts")]

import closure_verifier
import gate_artifacts
import gate_depth

GREEN = "===== 66 passed, 2 warnings in 3.10s =====\n"
RED = "=== short test summary info ===\nFAILED tests/test_a.py::test_x - boom\n1 failed, 324 passed in 9.00s (0:00:09)\n"
ERRORS = "ERROR tests/test_a.py::test_y - PermissionError\n== 21 errors in 1.00s ==\n"
CONFTEST = "ImportError while loading conftest '/x/conftest.py'.\n"


def _stream(*runs, command="/bin/zsh -lc 'python3 -m pytest tests/test_a.py -q'"):
    events = [{"type": "thread.started"}]
    for index, (output, code) in enumerate(runs):
        events.append({"type": "item.completed", "item": {
            "id": f"item_{index}", "type": "command_execution", "command": command,
            "aggregated_output": output, "exit_code": code, "status": "completed"}})
    return "\n".join(map(json.dumps, events))


def _depth(*runs, **kw):
    return gate_depth.measure_execution_depth(_stream(*runs, **kw))


@pytest.mark.parametrize("runs, expected", [
    ([(GREEN, 0)], "66 passed"),
    ([(RED, 1)], "324 passed, 1 failed (tests/test_a.py::test_x)"),
    ([(ERRORS, 1)], "NONE PASSED, 21 errors (tests/test_a.py::test_y)"),
    ([("63 errors in 2s\n", 1), ("63 passed in 2s\n", 0)], "63 errors, then 63 passed"),
    ([("collected 9 items\n..", None)], "1 run without a result"),
    ([(CONFTEST, 4), ("2 passed in 1s\n", 0)], "1 run without a result (exit 4), then 2 passed"),
    ([("no tests ran in 0.01s\n", 5)], "NONE PASSED, no tests ran"),
    ([], "none run"),
    ([(".\n1 passed in 1s\n", 2)], "1 passed (exit 2)"),
])
def test_sentence(runs, expected):
    assert gate_depth.reviewer_tests(_depth(*runs))[0] == f"reviewer tests: {expected}"


@pytest.mark.parametrize("code, attention", [(2, True), (None, False), (0, False)])
def test_a_cut_off_run_needs_attention(code, attention):
    assert gate_depth.reviewer_tests(_depth(("1 passed in 1s\n", code)))[1] is attention


@pytest.mark.parametrize("code", [None, "0", False])
def test_an_exit_code_that_is_no_zero_is_red(code):
    run = {"summary": True, "passed": 1, "failed": 0, "errors": 0, "skipped": 0, "not_passed": [], "exit_code": code}
    assert gate_depth.reviewer_tests(gate_depth.from_dict({"test_runs": [run]}))[1] is True


@pytest.mark.parametrize("command", ["cat pytest.log", "/bin/zsh -lc 'rg \"x|pytest\" tests'", "pytest --version"])
def test_reading_a_summary_line_is_not_a_run(command):
    assert _depth((GREEN, 0), command=command).test_runs == ()


def test_not_a_stream_and_an_old_record_are_not_measured():
    for depth in (gate_depth.measure_execution_depth("plain text"), gate_depth.from_dict({"parsed": True})):
        assert depth.test_runs is None and "test_runs" not in depth.to_dict()
        assert gate_depth.reviewer_tests(depth) == ("", False)


@pytest.mark.parametrize("bad", ["x", [None], [{}], [{"summary": True, "passed": None}]])
def test_a_malformed_record_is_never_read_as_green(bad):
    depth = gate_depth.from_dict({"test_runs": bad})
    assert gate_depth.reviewer_tests(depth) == ("reviewer tests: unreadable in the record", True)


def test_the_latest_ten_runs_and_the_count_of_the_rest():
    depth = _depth((RED, 1), *[(GREEN, 0)] * 10)
    assert (len(depth.test_runs), depth.test_runs_omitted) == (10, 1)
    assert gate_depth.reviewer_tests(depth) == ("reviewer tests: 660 passed; 1 earlier run(s) not shown (1 not green)", True)
    assert gate_depth.from_dict(json.loads(json.dumps(depth.to_dict()))) == depth


def test_node_ids_are_cleaned_and_capped():
    output = f"FAILED t.py::a\x07b\nFAILED {'n' * 5000}\n2 failed in 1s\n"
    nodes = _depth((output, 1)).test_runs[0]["not_passed"]
    assert nodes == ["t.py::ab", "n" * 200]


def _door(tmp_path, depth):
    report = tmp_path / "report.md"
    report.write_text("All checks passed.\n", encoding="utf-8")
    record = {"gate": "codex_gate", "pr_id": "PR-42", "status": "completed", "blocking_count": 0,
              "contract_hash": "abc123", "report_path": str(report), "branch": "feature/x"}
    if depth is not None:
        record["execution_depth"] = depth.to_dict()
    (tmp_path / "pr42-codex_gate-contract.json").write_text(json.dumps(record), encoding="utf-8")
    return closure_verifier.check_review_gate_for_merge(
        "PR-42", "codex_gate", tmp_path, branch="feature/x", seats=["codex_gate"])


def test_the_door_names_a_red_run_and_keeps_its_verdict(tmp_path):
    old = _door(tmp_path, None)
    green, red = _door(tmp_path, _depth((GREEN, 0))), _door(tmp_path, _depth((RED, 1)))
    assert old["verdict"] == green["verdict"] == red["verdict"] == "GO"
    assert green["message"] == old["message"]
    assert red["message"] == (f"{old['message']}; seat codex_gate reviewer tests: "
                              "324 passed, 1 failed (tests/test_a.py::test_x)")


def test_the_record_and_the_report_carry_the_sentence(tmp_path):
    stdout = _stream((RED, 1))
    report = gate_artifacts.format_report("codex_gate", stdout, {"pr_id": "PR-42"})
    assert report.index("reviewer tests: 324 passed, 1 failed") < report.index("## Gate Output")
    payload = {"summary": "codex_gate execution completed successfully"}
    gate_artifacts._finish_summary(payload, "codex_gate", "pass", False, _depth((RED, 1)))
    assert payload["summary"].startswith("codex_gate execution completed successfully; reviewer tests: 324")
