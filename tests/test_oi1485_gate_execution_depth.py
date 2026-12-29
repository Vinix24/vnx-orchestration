"""A gate run that investigated nothing is not a PASS (OI-1485).

Measured on PR #1707: two codex_gate runs on the same head sha under the same
contract_hash — same instruction, same diff — where one took 16 shell calls,
read 11 files, spent 239992 input tokens and found a real defect, and the
other took none, spent 18219, and returned clean in 14 seconds. Its own
residual_risk said so: "The review is limited to the provided diff."

Every one of the seven headless-review invariants held for both. Nothing in
that list asks whether the gate did any work, so the shallow PASS was
indistinguishable from the real one on the record a merge decision reads.

Two things are asserted here. The record must carry what the run DID, not only
what it concluded; and a run that reached a verdict without a single
investigative action must not be recorded as a completed review.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = VNX_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR / "lib"))

from gate_artifacts import materialize_artifacts

# The two shapes, as codex actually emits them. The degenerate run's single
# item.completed is an agent_message: the verdict itself. Emitting a verdict is
# not evidence of having looked at anything. Both streams end in a real verdict
# object (OI-1770): codex_gate is refused when it wrote none, and these tests
# are about execution depth, so the depth check has to be the only thing that
# can refuse the degenerate run.
DEGENERATE_STREAM = "\n".join([
    json.dumps({"type": "thread.started", "thread_id": "01a0-dead-beef"}),
    json.dumps({"type": "turn.started"}),
    json.dumps({"type": "item.completed", "item": {
        "id": "item_0", "type": "agent_message",
        "text": json.dumps({
            "verdict": "pass",
            "findings": [],
            "residual_risk": "The review is limited to the provided diff.",
        }),
    }}),
    json.dumps({"type": "turn.completed",
                "usage": {"input_tokens": 18219, "output_tokens": 602}}),
]) + "\n"

REAL_STREAM = "\n".join(
    [
        json.dumps({"type": "thread.started", "thread_id": "01a0-live-0001"}),
        json.dumps({"type": "turn.started"}),
    ]
    + [
        json.dumps({"type": "item.completed", "item": {
            "id": f"item_{i}", "type": "command_execution",
            "command": f"/bin/zsh -lc \"sed -n '1,200p' scripts/lib/mod_{i}.py\"",
            "exit_code": 0, "status": "completed",
        }})
        for i in range(16)
    ]
    + [
        json.dumps({"type": "item.completed", "item": {
            "id": "item_99", "type": "agent_message",
            "text": json.dumps({
                "verdict": "pass",
                "findings": [{
                    "severity": "warning",
                    "message": "heredoc termination is looser than Bash.",
                    "file_path": "scripts/lib/mod_3.py",
                    "line": 41,
                }],
                "residual_risk": None,
            }),
        }}),
        json.dumps({"type": "turn.completed",
                    "usage": {"input_tokens": 239992, "output_tokens": 11728}}),
    ]
) + "\n"

# A lane that emits no event stream at all. kimi_gate and glm_gate reports
# carry prose only — measured, both had zero JSON event lines. Ends with a
# real VERDICT_CONTRACT block (OI-1767) so this fixture clears the
# verdict-block guard exactly like a real harness-lane report would — this
# test is about event-stream depth measurement, not verdict-block presence.
NO_STREAM = (
    "## Review\n\n"
    "No blocking findings. Two advisories below.\n\n"
    "1. scripts/lib/mod.py:41 — the retry loop re-reads the config each pass;\n"
    "   hoisting it out is cheaper and removes a window where a mid-run edit\n"
    "   changes behaviour between attempts.\n"
    "2. tests/test_mod.py:12 — the fixture builds its own tmp dir instead of\n"
    "   taking tmp_path, so a failed run leaves it behind.\n\n"
    "Residual risk: the diff was reviewed against main at 17de88de.\n\n"
    "```json\n"
    '{\n  "verdict": "pass",\n  "findings": [],\n  "residual_risk": "reviewed against main at 17de88de"\n}\n'
    "```\n"
)


@pytest.fixture
def gate_dirs(tmp_path):
    requests = tmp_path / "state" / "review_gates" / "requests"
    results = tmp_path / "state" / "review_gates" / "results"
    reports = tmp_path / "unified_reports"
    for d in (requests, results, reports):
        d.mkdir(parents=True, exist_ok=True)
    return requests, results, reports


def _request(reports_dir: Path, gate: str = "codex_gate") -> dict:
    # A harness-lane gate must sign with its own identity (OI-1725); a
    # path_binary gate carries the builder's dispatch-id BY DESIGN. The codex
    # tests keep the builder form, the kimi/glm tests mint the gate-eigen one.
    if gate in ("kimi_gate", "glm_gate"):
        dispatch_id = f"{gate[:-5]}-gate-pr1707-1788800000"
    else:
        dispatch_id = "20260828-t0-alpha-oi1482-parser"
    return {
        "gate": gate,
        "pr_id": "1707",
        "pr_number": 1707,
        "branch": "fix/oi1482-bin-vnx-command-parser",
        "report_path": str(reports_dir / f"{gate}-report.md"),
        "contract_hash": "088a30754169bb91",
        "dispatch_id": dispatch_id,
    }


def _run(gate_dirs, stdout: str, gate: str = "codex_gate", duration: float = 14.0):
    requests, results, reports = gate_dirs
    return materialize_artifacts(
        gate=gate, pr_number=1707, pr_id="1707", stdout=stdout,
        request_payload=_request(reports, gate), duration_seconds=duration,
        requests_dir=requests, results_dir=results, reports_dir=reports,
    )


def test_a_run_that_investigated_nothing_is_not_recorded_as_completed(gate_dirs):
    """The core of OI-1485: 14 seconds and no actions must not read as a review."""
    payload = _run(gate_dirs, DEGENERATE_STREAM)

    assert payload["status"] != "completed", (
        "a gate run that took zero investigative actions was recorded as a "
        "completed review — every headless invariant passes on this record, so "
        "nothing downstream can tell it from a real PASS"
    )
    assert payload["status"] == "unavailable", (
        "a degenerate run is an absence of evidence, like a timeout — not a "
        f"rejected PR; got status={payload['status']!r}"
    )
    assert payload.get("required_reruns") == ["codex_gate"], (
        "the run must be bought again, not silently accepted"
    )


def test_the_refusal_carries_the_counts_that_justify_it(gate_dirs):
    """A record that says "degenerate" without the numbers cannot be checked."""
    payload = _run(gate_dirs, DEGENERATE_STREAM)

    depth = payload.get("execution_depth")
    assert isinstance(depth, dict), (
        f"the refusal record carries no execution_depth: {payload.get('reason')!r}"
    )
    assert depth["parsed"] is True
    assert depth["investigative_actions"] == 0
    assert depth["shell_calls"] == 0
    assert depth["agent_messages"] == 1
    assert depth["input_tokens"] == 18219
    assert "18219" in payload["reason_detail"], (
        "reason_detail must name the measurement, not just the verdict"
    )


def test_the_refused_runs_report_is_kept_as_evidence(gate_dirs):
    """Deleting it would repeat the evidence loss the overwrite guard prevents."""
    _requests, _results, reports = gate_dirs
    payload = _run(gate_dirs, DEGENERATE_STREAM)

    report = reports / "codex_gate-report.md"
    assert report.exists(), "the refused run's report was deleted"
    assert payload.get("degenerate_report_path") == str(report), (
        "the record must point at the report of the run it refused, or the "
        "evidence is on disk with nothing referring to it"
    )
    assert payload["report_path"] == "", (
        "an unavailable record must not claim a report as gate evidence"
    )


def test_a_real_run_is_recorded_with_what_it_did(gate_dirs):
    payload = _run(gate_dirs, REAL_STREAM, duration=227.0)

    assert payload["status"] == "completed"
    depth = payload.get("execution_depth")
    assert isinstance(depth, dict), (
        "the result record carries no execution_depth — the record still says "
        "the gate ran without saying whether it looked"
    )
    assert depth["investigative_actions"] == 16
    assert depth["shell_calls"] == 16
    assert depth["files_read"] == 16
    assert depth["input_tokens"] == 239992


def test_a_lane_that_emits_no_event_stream_is_unaffected(gate_dirs):
    """Fail open on measurement, closed only on measured emptiness.

    kimi_gate and glm_gate emit no events. Unmeasured must never be read as
    "did nothing" — that would take every unmeasurable lane offline.
    """
    payload = _run(gate_dirs, NO_STREAM, gate="kimi_gate")

    assert payload["status"] == "completed", (
        "a lane without an event stream was refused as degenerate — "
        "unparsed depth is not measured emptiness"
    )
    depth = payload.get("execution_depth")
    assert isinstance(depth, dict)
    assert depth["parsed"] is False


def test_depth_measurement_matches_the_two_measured_shapes():
    """Unit-level, against the shapes taken from the real PR #1707 reports."""
    from gate_depth import is_degenerate, measure_execution_depth

    shallow = measure_execution_depth(DEGENERATE_STREAM)
    assert shallow.parsed is True
    assert shallow.investigative_actions == 0
    assert shallow.agent_messages == 1
    assert is_degenerate(shallow) is True

    real = measure_execution_depth(REAL_STREAM)
    assert real.parsed is True
    assert real.investigative_actions == 16
    assert real.files_read == 16
    assert is_degenerate(real) is False

    unmeasured = measure_execution_depth(NO_STREAM)
    assert unmeasured.parsed is False
    assert is_degenerate(unmeasured) is False, (
        "an unmeasured run must never be judged degenerate"
    )


@pytest.mark.parametrize("mode", ["agentic", "single_shot"])
@pytest.mark.parametrize("coverage,degenerate", [
    ({"diff_chars": 0}, True), ({"diff_chars": 40}, False), ({}, None), ({"diff_chars": None}, None),
])
def test_a_measured_empty_diff_is_degenerate(mode, coverage, degenerate):
    from gate_depth import (ExecutionDepth, degenerate_detail, from_dict, is_degenerate,
                            single_shot_depth, with_diff_coverage)

    if mode == "agentic":
        base, unmeasured = ExecutionDepth(parsed=True, investigative_actions=1), False
    else:  # unmeasured single_shot keeps its own rule: 0 characters is degenerate
        base = single_shot_depth(int(coverage.get("diff_chars") or 0), False)
        unmeasured = base.diff_chars == 0
    depth = with_diff_coverage(base, coverage)

    expected = unmeasured if degenerate is None else degenerate
    assert is_degenerate(depth) is expected
    assert is_degenerate(from_dict(depth.to_dict())) is expected
    if mode == "agentic" and expected:
        assert "diff was empty" in degenerate_detail(depth)


def test_an_old_record_reads_back_without_the_new_field():
    from gate_depth import ExecutionDepth, from_dict

    old = ExecutionDepth(parsed=True, investigative_actions=1).to_dict()
    assert "diff_measured" not in old
    assert old["diff_chars"] == 0
    assert from_dict(old).to_dict() == old


def test_a_truncated_stream_still_yields_what_arrived():
    """A malformed line must not abort the count of the lines that parsed."""
    from gate_depth import measure_execution_depth

    truncated = (
        json.dumps({"type": "thread.started"}) + "\n"
        + json.dumps({"type": "item.completed", "item": {
            "id": "a", "type": "command_execution", "command": "cat x.py"}}) + "\n"
        + '{"type": "item.completed", "item": {"id": "b", "type": "comm\n'
    )
    depth = measure_execution_depth(truncated)
    assert depth.parsed is True
    assert depth.investigative_actions == 1
    assert depth.files_read == 1


# --------------------------------------------------------------------------
# Item-type classification. The permissive default has to sit where being
# wrong is safe, and for a degeneracy check that is nowhere.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("alias", ["assistant_message", "output_text", "reasoning"])
def test_a_message_alias_is_not_an_investigative_action(alias):
    """kimi_gate blocking finding on baabcec4.

    Classifying by "everything that is not a known message is work" reads an
    unknown MESSAGE alias as work. A run that took zero tools while emitting
    one would then clear the floor — the exact shape the floor exists to catch,
    let through by the alias it happened not to know.
    """
    from gate_depth import is_degenerate, measure_execution_depth

    stream = "\n".join([
        json.dumps({"type": "thread.started"}),
        json.dumps({"type": "turn.started"}),
        json.dumps({"type": "item.completed", "item": {
            "id": "item_0", "type": alias, "text": "No blocking issues found."}}),
        json.dumps({"type": "turn.completed",
                    "usage": {"input_tokens": 18219, "output_tokens": 602}}),
    ]) + "\n"

    depth = measure_execution_depth(stream)
    assert depth.investigative_actions == 0, (
        f"{alias!r} counted as an investigative action"
    )
    assert depth.agent_messages == 1
    assert depth.unrecognised_item_types == ()
    assert is_degenerate(depth) is True, (
        f"a zero-tool run emitting {alias!r} cleared the degeneracy floor"
    )


@pytest.mark.parametrize("work_type", [
    # The three that actually occur in this store (measured over 348 reports),
    "command_execution", "file_change", "web_search",
    # plus the two carried for codex versions this store has not seen. Listed
    # in the set but unexercised, they were a claim rather than a behaviour --
    # a typo in either would have gone unnoticed until a run depended on it.
    "mcp_tool_call", "patch_apply",
])
def test_every_declared_work_type_counts(work_type):
    """Every member of the investigative set, not only the observed ones."""
    from gate_depth import is_degenerate, measure_execution_depth

    stream = "\n".join([
        json.dumps({"type": "thread.started"}),
        json.dumps({"type": "item.completed", "item": {
            "id": "w", "type": work_type, "command": "sed -n '1,40p' x.py"}}),
    ]) + "\n"

    depth = measure_execution_depth(stream)
    assert depth.investigative_actions == 1
    assert depth.unrecognised_item_types == ()
    assert is_degenerate(depth) is False


def test_an_unknown_item_type_suspends_the_judgement_and_is_named():
    """Neither bucket: the count becomes a floor, not a measurement.

    Refusing on it would be refusing on something not measured — the one thing
    this check must never do (the same rule that keeps stream-less lanes
    working). Counting it as work would restore the hole. So it is recorded,
    named, and the judgement is suspended.
    """
    from gate_depth import is_degenerate, measure_execution_depth

    stream = "\n".join([
        json.dumps({"type": "thread.started"}),
        json.dumps({"type": "item.completed", "item": {
            "id": "u", "type": "some_future_type", "detail": "?"}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 900}}),
    ]) + "\n"

    depth = measure_execution_depth(stream)
    assert depth.investigative_actions == 0
    assert depth.unrecognised_item_types == ("some_future_type",), (
        "an unclassifiable item type vanished from the record — a reader "
        "cannot tell a clean zero from an unmeasured one"
    )
    assert is_degenerate(depth) is False


def test_extra_cannot_dress_a_failure_record_as_evidenced(tmp_path):
    """glm_gate advisory on 7fa96753.

    `has_complete_evidence` reads report_path + contract_hash to decide whether
    a terminal record is DECIDED. A caller able to set those through `extra`
    could hand an `unavailable` record the shape of a real verdict without any
    report existing. Identity and verdict were already reserved; the evidence
    trio is the same class of field and was not.
    """
    from gate_recorder import record_failure

    requests = tmp_path / "requests"
    results = tmp_path / "results"
    for d in (requests, results):
        d.mkdir(parents=True, exist_ok=True)

    payload = record_failure(
        gate="codex_gate", pr_number=1485, pr_id="",
        result={
            "reason": "gate_execution_degenerate", "reason_detail": "0 actions",
            "duration_seconds": 14.0, "partial_output_lines": 4, "runner_pid": 1,
        },
        request_payload={"gate": "codex_gate", "pr_number": 1485,
                         "commit_sha": "c" * 40, "branch": "fix/x"},
        requests_dir=requests, results_dir=results,
        extra={
            "execution_depth": {"parsed": True, "investigative_actions": 0},
            "report_path": "/tmp/forged-report.md",
            "contract_hash": "forged",
            "required_reruns": [],
        },
    )

    assert payload["report_path"] == "", (
        "a caller set report_path through extra — an unavailable record now "
        "claims a report as gate evidence"
    )
    assert payload["contract_hash"] != "forged"
    assert payload["required_reruns"] == ["codex_gate"], (
        "required_reruns was overwritten, so the run would never be bought again"
    )
    assert payload["execution_depth"]["investigative_actions"] == 0, (
        "the non-reserved key that extra exists for must still get through"
    )
