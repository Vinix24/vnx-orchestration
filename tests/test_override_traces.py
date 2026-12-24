"""override_traces: the digest's overrides section, fed with the shapes of the real writers."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS_LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(SCRIPTS_LIB))

import override_traces as ot  # noqa: E402

CUTOFF = datetime(2026, 5, 1, tzinfo=timezone.utc)
TS = "2026-05-02T10:00:00Z"
PID = "vnx-dev"


def _write(state: Path, name: str, *records) -> Path:
    path = state / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _collect(state: Path):
    return ot.collect_overrides(state, cutoff=CUTOFF, project_id=PID)


def _gate(name, overridden=True, verdict="GO", message="OVERRIDE: skipped (flaky)", **extra):
    return {"gate": name, "verdict": verdict, "overridden": overridden, "message": message, **extra}


def _merged(*gates, **extra):
    return {"event_type": "pr_merged", "timestamp": TS, "pr_number": 7, "preflight_gates": list(gates), **extra}


def _round(reason="cap", ts=TS, project=PID, head="abc"):
    return {"kind": "override", "project_id": project, "pr_number": 7, "head_sha": head, "total": 3,
            "reason": reason, "set_by": "VNX_OVERRIDE_B3_REASON", "source": "operator", "recorded_at": ts}


WAIVED = [{"feature": "plan_gate", "key": "VNX_OVERRIDE_PLAN_GATE", "value": "1",
           "source": "override", "override_reason": "urgent"}]
FINDING = {"project_id": PID, "ts": TS, "dispatch_id": "d1", "outcome": "override", "override_reason": "urgent"}


@pytest.mark.parametrize("name,record,lock,target", [
    ("t0_receipts.ndjson", _merged(_gate("ci")), "ci", "PR #7"),
    ("t0_receipts.ndjson", _merged(_gate("ci", False), contract_invalid_override={"flag": "f", "reason": "r"}),
     "contract_invalid", "PR #7"),
    ("t0_receipts.ndjson", _merged(review_seats={"round_ledger": {"override": {
        "reason": "r", "carrier": "flag", "applied": True}}}), "b3_cap", "PR #7"),
    ("t0_receipts.ndjson", {"event_type": "review_gate_result", "timestamp": TS, "pr_number": 7,
                            "override_b3": {"reason": "r", "carrier": "env"}}, "b3_cap", "PR #7"),
    ("review_gates/rounds.ndjson", _round(), "b3_cap", "PR #7"),
    ("route_decisions.ndjson", {"timestamp": TS, "dispatch_id": "d1", "decision": {
        "project_id": PID, "waived_guarantees": WAIVED}}, "plan_gate", "d1"),
    ("sidedoor_overrides.ndjson", {"timestamp": TS, "reason": "r", "path": "a.py"}, "sidedoor", "a.py"),
    ("deliverable_predecessor.ndjson", FINDING, "predecessor", "d1"),
    ("blast_radius.ndjson", FINDING, "blast_radius", "d1"),
    ("morning_round.ndjson", {"project_id": PID, "ts": TS, "kind": "override", "ref": "PR #7 d1",
                              "reason": "r"}, "morning_pause", "PR #7"),
    ("governance_audit.ndjson", {"timestamp": TS, "check_name": "gate_x", "override": "r",
                                 "dispatch_id": "d1"}, "gate_x", "d1"),
])
def test_each_trace_gives_one_line(tmp_path, name, record, lock, target):
    _write(tmp_path, name, record)
    section = _collect(tmp_path)
    assert [(line["lock"], line["target"], line["time"]) for line in section["lines"]] == [(lock, target, TS)]
    assert section["unread"] == []


def test_the_same_override_in_two_traces_is_one_line(tmp_path):
    _write(tmp_path, "review_gates/rounds.ndjson", _round("ship it"))
    _write(tmp_path, "t0_receipts.ndjson",
           {"event_type": "review_gate_result", "timestamp": "2026-05-02T11:00:00Z", "pr_number": 7,
            "override_b3": {"reason": "ship it", "carrier": "env"}},
           _merged(_gate("morning_pause", message="morning_pause: open; overridden: late")))
    _write(tmp_path, "morning_round.ndjson",
           {"project_id": PID, "ts": TS, "kind": "override", "ref": "PR #7", "reason": "late"})
    lines = _collect(tmp_path)["lines"]
    assert sorted((line["lock"], line["reason"], len(line["traces"])) for line in lines) == [
        ("b3_cap", "ship it", 2), ("morning_pause", "late", 2)]


def test_window_order_tenant_and_refused_override(tmp_path):
    newer = "2026-05-03T10:00:00Z"
    _write(tmp_path, "review_gates/rounds.ndjson", _round("old", "2026-04-01T00:00:00Z"),
           _round("first"), _round("second", newer), _round("theirs", project="vnx-dev-2"))
    _write(tmp_path, "t0_receipts.ndjson", _merged(_gate("ci", verdict="NO-GO")))
    assert [line["reason"] for line in _collect(tmp_path)["lines"]] == ["second", "first"]


def test_missing_files_and_no_override(tmp_path):
    section = _collect(tmp_path)
    assert section["lines"] == [] and section["unread"] == []
    assert ot.render_text(section) == "  overrides: none used (9 of 9 traces read)"


def test_unreadable_file_is_named(tmp_path):
    (tmp_path / "sidedoor_overrides.ndjson").mkdir()  # a read fails for every user, root included
    section = _collect(tmp_path)
    assert section["unread"] == [{"trace": "sidedoor_overrides.ndjson",
                                  "why": "cannot be read (IsADirectoryError)"}]
    assert "incomplete" in ot.render_text(section) and "none used" not in ot.render_text(section)


@pytest.mark.parametrize("name", ["t0_receipts.ndjson", "review_gates/rounds.ndjson"])
def test_torn_last_line_is_named_and_the_rest_is_kept(tmp_path, name):
    record = _round() if "rounds" in name else _merged(_gate("ci"))
    path = _write(tmp_path, name, record)
    path.write_text(path.read_text() + '{"event_type": "pr_mer', encoding="utf-8")
    section = _collect(tmp_path)
    assert len(section["lines"]) == 1
    assert [item["trace"] for item in section["unread"]] == [name]


@pytest.mark.parametrize("record", [
    _merged({"gate": "ci"}), _merged(_gate("ci", overridden="yes")), _merged(contract_invalid_override="x"),
    {"event_type": "review_gate_result", "override_b3": "x"}, ["not", "an", "object"],
])
def test_unknown_shape_is_unread(tmp_path, record):
    _write(tmp_path, "t0_receipts.ndjson", record)
    assert [item["trace"] for item in _collect(tmp_path)["unread"]] == ["t0_receipts.ndjson"]


def test_reason_is_one_clean_line_of_at_most_200(tmp_path):
    _write(tmp_path, "sidedoor_overrides.ndjson",
           {"timestamp": TS, "path": "a.py", "reason": "one\ntwo\x1b[31m\u202e" + "x" * 300})
    reason = _collect(tmp_path)["lines"][0]["reason"]
    assert reason.startswith("one two [31m x") and len(reason) == 200

# Index 0 is older than CUTOFF, then one inside the window and one whose time cannot be read.
STAMPED = [json.dumps(dict.fromkeys(("timestamp", "ts", "recorded_at"), at)) for at in ("2026-04-01", TS, "x")]


@pytest.mark.parametrize("name", ["route_decisions.ndjson", "blast_radius.ndjson", "review_gates/rounds.ndjson"])
@pytest.mark.parametrize("line", [*STAMPED, "{}", STAMPED[0][:-1]])  # the last one is torn, with the old time
def test_only_an_unknown_shape_from_before_the_window_is_no_finding(tmp_path, name, line):
    _write(tmp_path, name).write_text(line, encoding="utf-8")
    section = _collect(tmp_path)
    assert [item["trace"] for item in section["unread"]] == ([] if line == STAMPED[0] else [name])
    assert ("none used" in ot.render_text(section)) is (line == STAMPED[0])


ID = "approved round 5 (B-20261211-e20fa617)"
SAID = 'in the chat: "yes, review #7 with the override"'


@pytest.mark.parametrize("flip", [False, True])
@pytest.mark.parametrize("gates,merge,lines", [
    ([("aaa", "cap")], "cap", 1),
    ([("aaa", ID + ": review of the fix")], ID + ": merge after review", 1),
    ([("aaa", SAID + "; grant on the parent")], SAID + "; merging now", 1),
    ([("aaa", "cap"), ("aaa", "cap")], "cap", 1),  # two seats of one round
    ([("aaa", "cap"), ("bbb", "cap")], "cap", 2),  # two heads are two uses
    ([("", "cap"), ("bbb", "cap")], "cap", 2),  # no head: joins the merge, never a gate receipt
    ([("aaa", "flaky test")], "urgent release", 2),
    ([("aaa", ID + ": x")], ID.replace("617", "618") + ": x", 2),
])
def test_an_override_the_gate_and_the_merge_record_is_one_line(tmp_path, gates, merge, lines, flip):
    records = [{"event_type": "review_gate_result", "timestamp": f"2026-05-02T10:0{n}:00Z", "pr_number": 7,
                "commit_sha": head, "head_sha": head, "override_b3": {"reason": reason, "carrier": "env"}}
               for n, (head, reason) in enumerate(gates)]
    records.append(_merged(head_sha="aaa", review_seats={"round_ledger": {"override": {
        "reason": merge, "carrier": "flag", "applied": True}}}) | {"timestamp": "2026-05-02T11:00:00Z"})
    _write(tmp_path, "t0_receipts.ndjson", *(records[::-1] if flip else records))
    _write(tmp_path, "review_gates/rounds.ndjson", _round(gates[0][1], "2026-05-02T09:00:00Z"))
    found = _collect(tmp_path)["lines"]
    assert len(found) == lines
    if lines == 1:
        assert (found[0]["time"], found[0]["reason"]) == ("2026-05-02T11:00:00Z", gates[0][1] if len(gates[0][1]) <= len(merge) else merge)
        assert found[0]["traces"] == ["t0_receipts.ndjson", "review_gates/rounds.ndjson"]


def _review(head, ts, reason="cap"):
    return {"event_type": "review_gate_result", "timestamp": ts, "pr_number": 7, "commit_sha": head,
            "override_b3": {"reason": reason, "carrier": "env"}}


GATE_AT = "2026-05-02T11:00:00Z"


@pytest.mark.parametrize("flip", [False, True])  # the order of the lines in the two files
@pytest.mark.parametrize("head,at,lines", [
    ("aaa", "2026-05-02T09:00:00Z", 1),  # the round first, the review of its commit later
    ("aaa", "2026-05-02T12:00:00Z", 2),  # a round after the review is a new use
    ("aaa", GATE_AT, 2),
    ("aaa", "x", 2),  # a time that cannot be read shows no order
    ("bbb", "2026-05-02T09:00:00Z", 1),
    ("bbb", "2026-05-02T12:00:00Z", 1),
])
def test_a_rounds_override_and_a_gate_receipt(tmp_path, head, at, lines, flip):
    other = _round("other", "2026-05-02T08:00:00Z") | {"pr_number": 8}
    rounds = [_round(ts=at, head=head), other]
    receipts = [_review("bbb", GATE_AT), _merged(_gate("ci"))]
    _write(tmp_path, "review_gates/rounds.ndjson", *(rounds[::-1] if flip else rounds))
    _write(tmp_path, "t0_receipts.ndjson", *(receipts[::-1] if flip else receipts))
    found = [line for line in _collect(tmp_path)["lines"] if (line["lock"], line["target"]) == ("b3_cap", "PR #7")]
    assert len(found) == lines


@pytest.mark.parametrize("at", ["", None])
def test_a_rounds_override_without_a_time_is_named_as_unread(tmp_path, at):
    _write(tmp_path, "review_gates/rounds.ndjson", _round(ts=at, head="aaa"))
    _write(tmp_path, "t0_receipts.ndjson", _review("bbb", GATE_AT))
    section = _collect(tmp_path)
    assert [item["trace"] for item in section["unread"]] == ["review_gates/rounds.ndjson"]
    assert [line["traces"] for line in section["lines"]] == [["t0_receipts.ndjson"]]


@pytest.mark.parametrize("at", ["x", "", None])
def test_a_gate_receipt_without_a_readable_time_does_not_join(tmp_path, at):
    _write(tmp_path, "review_gates/rounds.ndjson", _round(head="aaa"))
    _write(tmp_path, "t0_receipts.ndjson", _review("bbb", at))
    assert len(_collect(tmp_path)["lines"]) == 2


@pytest.mark.parametrize("flip", [False, True])
def test_the_same_reason_used_twice_is_two_lines(tmp_path, flip):
    rounds = [_round(ts="2026-05-02T09:00:00Z", head="aaa"), _round(ts="2026-05-02T11:00:00Z", head="bbb")]
    receipts = [_review("bbb", "2026-05-02T10:00:00Z"), _review("ccc", "2026-05-02T12:00:00Z")]
    _write(tmp_path, "review_gates/rounds.ndjson", *(rounds[::-1] if flip else rounds))
    _write(tmp_path, "t0_receipts.ndjson", *(receipts[::-1] if flip else receipts))
    lines = _collect(tmp_path)["lines"]
    assert [(line["time"], line["traces"]) for line in lines] == [
        (at, ["t0_receipts.ndjson", "review_gates/rounds.ndjson"])
        for at in ("2026-05-02T12:00:00Z", "2026-05-02T10:00:00Z")]
