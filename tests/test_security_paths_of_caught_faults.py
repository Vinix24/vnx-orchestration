"""The security table covers the four areas where the second reviewer caught security faults (DK3).

Per area the path asserts a kind, a neighbour in the same area that handles no untrusted text stays
unclassified, and the readers (risk class, second seat, size limit, plan panel, change kind) are asked
through their own functions.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import plan_gate_panel
import pr_size_policy
import review_changekind
import review_risk_class
import review_seat_evaluation
import smart_router

GATE_PROMPT = ["scripts/gate_runner.py", "scripts/lib/gate_prompt.py", "scripts/lib/gate_prompt_files.py",
               "scripts/lib/gate_calibration.py", "scripts/lib/governed_lane.py"]
DELTA_FENCE = ["scripts/lib/review_delta.py", "scripts/lib/review_delta_decide.py",
               "scripts/lib/review_delta_shadow.py"]
SANDBOX = ["scripts/probes/harness_sandbox_probe.py", "scripts/probes/harness_probe.sb",
           "scripts/probes/harness_probe_guard.py", "scripts/probes/builder_round2_probe.py"]
INBOX = ["scripts/lib/inbound_inbox.py", "scripts/inbox_cli.py", "scripts/lib/operator_queue.py",
         "scripts/lib/operator_queue_ask.py", "scripts/lib/operator_queue_dream_analyzer.py",
         "scripts/lib/operator_queue_grant.py", "scripts/lib/operator_queue_inbox.py",
         "scripts/lib/operator_queue_steering_verdict.py"]
MERGE_DOOR = ["scripts/pr_merge.py", "scripts/lib/merge_preflight_adr_check.py",
              "scripts/lib/merge_preflight_ci_check.py", "scripts/lib/merge_target.py",
              "scripts/lib/pr_size_policy.py", "scripts/lib/attestation.py", "scripts/lib/attest_override.py",
              "scripts/lib/attest_record.py"]
REVIEW_GATE = ["scripts/review_gate_manager.py", "scripts/lib/review_seat_evaluation.py",
               "scripts/lib/review_seats.py", "scripts/lib/review_rounds.py", "scripts/lib/gate_stack_resolver.py",
               "scripts/lib/gate_lane_contract.py", "scripts/lib/smart_router.py"]
DISPATCH_DOOR = ["scripts/lib/dispatch_cli.py", "scripts/lib/dispatch_plan.py"]
#: ``plan_scope_rule_version()`` on origin/main before this change.
VERSION_BEFORE = "71754c023adb457d"


def _assert_kind(paths, kind):
    assert {p: smart_router.security_path_kind(p) for p in paths} == {p: kind for p in paths}
    assert {smart_router.plan_scope_path_category(p) for p in paths} == {"security"}
    assert [p for p in paths if not (ROOT / p).is_file()] == [], "the table names a file that does not exist"


def test_the_prompt_building_of_the_gate_runner_is_security():
    _assert_kind(GATE_PROMPT, "gate-prompt")


def test_the_fence_of_the_delta_review_is_security():
    _assert_kind(DELTA_FENCE, "delta-fence")


def test_the_sandbox_probe_is_security_also_where_the_name_does_not_say_sandbox():
    _assert_kind(SANDBOX, "sandbox-module")


def test_the_inbox_import_is_security():
    _assert_kind(INBOX, "inbox-import")


@pytest.mark.parametrize("paths, kind", [
    (MERGE_DOOR, "merge-door"), (REVIEW_GATE, "review-gate"), (DISPATCH_DOOR, "dispatch-door"),
])
def test_the_doors_that_decide_about_reviews_and_merges_are_security(paths, kind):
    _assert_kind(paths, kind)


def test_a_change_to_the_merge_door_alone_needs_both_seats():
    risk = _risk("scripts/pr_merge.py")
    decision = review_seat_evaluation.seats_for_signals(review_seat_evaluation.SeatSignalInput(
        stack=("codex_gate", "kimi_gate"), seat1_outcome="pass", seat1_reviewer="codex_gate",
        seat1_takeover_from="", real_warning_count=0, prescan_count=0, risk_class=risk.risk_class,
        risk_paths=risk.deciding, irreversible=False, head_sha="b" * 40))
    assert (decision.signals, decision.seats) == (("security_path",), ("codex_gate", "kimi_gate"))
    assert review_seat_evaluation._signal_risk(risk) is True


@pytest.mark.parametrize("path, category", [
    ("scripts/lib/review_prune_shadow.py", "gate-merge"),
    ("scripts/review_calibration_report.py", None),
    ("scripts/planning_cli.py", None),
    ("scripts/gate_obligation_runner.py", "gate-merge"),
    ("scripts/lib/gate_recorder.py", "gate-merge"),
    ("scripts/lib/review_delta_compare.py", "gate-merge"),
    ("scripts/lib/harness_probe_budget.py", None),
    ("scripts/lib/operator_queue_audit.py", None),
    ("scripts/morning_round_cli.py", None),
    ("tests/test_gate_runner.py", None),
    ("docs/scripts/inbox_cli.py", None),
])
def test_a_near_miss_keeps_its_own_category(path, category):
    assert smart_router.security_path_kind(path) is None
    assert smart_router.plan_scope_path_category(path) == category


def test_the_rule_version_moved_with_the_table():
    assert smart_router.plan_scope_rule_version() != VERSION_BEFORE


def _risk(path):
    return review_risk_class.derive_risk_class(review_risk_class.DiffReading((path,)))


@pytest.mark.parametrize("path", ["scripts/gate_runner.py", "scripts/lib/inbound_inbox.py"])
def test_the_risk_class_is_high_on_a_security_path_and_the_second_seat_is_a_signal(path):
    risk = _risk(path)
    assert (risk.risk_class, risk.deciding) == ("high", ((path, "security"),))
    assert review_seat_evaluation._signal_risk(risk) is True


def test_a_gate_merge_neighbour_is_still_no_second_seat_signal():
    risk = _risk("scripts/lib/gate_recorder.py")
    assert (risk.risk_class, review_seat_evaluation._signal_risk(risk)) == ("high", False)


@pytest.mark.parametrize("path, limit", [
    ("scripts/gate_runner.py", ("security", 300)), ("scripts/lib/gate_recorder.py", ("hold", 450)),
])
def test_the_size_limit_of_a_new_path_is_the_security_limit(path, limit, monkeypatch, tmp_path):
    for key in pr_size_policy.KEYS:
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(f"VNX_OVERRIDE_{key.removeprefix('VNX_')}", raising=False)
    monkeypatch.setenv("VNX_GLOBAL_CONFIG_FILE", str(tmp_path / "none" / "config.json"))
    measured = pr_size_policy.Measurement(350, (path,), "origin/main", "0" * 12)
    verdict = pr_size_policy.verdict(7, "", "main", tmp_path, resolver=lambda _pid, _key: None,
                                     measurer=lambda *_a: measured, grant_reader=lambda *_a: ("none", None, ""))
    assert (verdict.limit_kind, verdict.limit) == limit


def test_the_plan_panel_seats_both_reviewers_from_the_start():
    assert plan_gate_panel.second_seat_from_start(["scripts/gate_runner.py"]) == "security path scripts/gate_runner.py"
    assert plan_gate_panel.second_seat_from_start(["scripts/lib/gate_recorder.py"]) is None


def test_a_rebase_that_brings_in_a_new_path_is_rework_and_carries_no_pass():
    kinds = {p: k for p in ("scripts/lib/review_delta.py",) if (k := review_changekind.security_path_kind(p))}
    assert review_changekind.decide(True, True, True, (), (), kinds, {}) == ("REWORK", "security_path")
