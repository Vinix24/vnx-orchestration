"""OI-3664 part 3: a builder that stops on an ended Claude login says so, and stays out of the figures.

The lane runs the real envelope and the real GOVERN; only the claude spawn is replaced. The
door runs against a stand-in ``claude`` command. Every store is under ``tmp_path``.
"""
from __future__ import annotations

import dataclasses
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

VNX_ROOT = Path(__file__).resolve().parents[1]
for _path in (VNX_ROOT / "scripts", VNX_ROOT / "scripts" / "lib"):
    sys.path.insert(0, str(_path))

import cqs_calculator  # noqa: E402
import dispatch_cli  # noqa: E402
import dispatch_outcome_classifier  # noqa: E402
import governance_emit  # noqa: E402
import learning_failure_class  # noqa: E402
import stop_conditions  # noqa: E402
import test_k5b_governed_end_state as k5b  # noqa: E402
import weekly_digest  # noqa: E402
from append_receipt_internals import payload  # noqa: E402
from dispatch_spec import Provider  # noqa: E402
import failure_classification  # noqa: E402  (by attribute, so the old code runs the tests)
from failure_classification import classify_failure  # noqa: E402
from provider_dispatch import _PROVIDER_LANE_COOLDOWN_FAILURE_CLASSES  # noqa: E402
from provider_spawns.claude_spawn import ClaudeSpawnResult  # noqa: E402
from providers.smart_router.tier_routing import escalate_tier  # noqa: E402
from receipt_outcome import summarize  # noqa: E402
from test_claude_login import _answer, cli, pending  # noqa: E402,F401
from test_dispatch_cli import _clean_snapshot  # noqa: E402
from test_k5b_governed_end_state import _hermetic_append, _isolated_store  # noqa: E402,F401

SENTENCE = (
    "Failed to authenticate: this login reached its time limit and cannot be renewed. Run "
    "`claude auth login` to sign in again, or use `claude setup-token` and set "
    "CLAUDE_CODE_OAUTH_TOKEN for unattended jobs"
)
FOUR = [
    SENTENCE,
    "Login reached its time limit \u00b7 Please run /login",
    "Login expired \u00b7 Please run /login",
    "Failed to authenticate: OAuth token revoked. Set CLAUDE_CODE_OAUTH_TOKEN to a new token from "
    "`claude setup-token`, or unset it and run `claude auth login`.",
]
BUILDER_TEXT = "I changed the parser and now run the tests."
WORDS = ("login_ended: the default claude login ended while the builder ran. "
         "Renew it with: claude auth login")
NOW = datetime.now(timezone.utc)


def _class(text: str, provider: str = "claude", error=None) -> str:
    return classify_failure(status="failure", completion_text=text, error=error,
                            provider=provider)["failure_class"]


@pytest.mark.parametrize("sentence", FOUR)
def test_each_sentence_at_the_end_is_the_class_and_not_with_text_behind_it(sentence):
    assert _class(BUILDER_TEXT + sentence) == "login_ended"
    assert _class(sentence + f"\n\n{BUILDER_TEXT}") != "login_ended"
    assert _class(BUILDER_TEXT + sentence + "\n[lane-publication] pre_push: not_run") == "login_ended"
    assert _class(BUILDER_TEXT, error=sentence) == "login_ended"


@pytest.mark.parametrize("provider", ["deepseek-harness", "glm-harness"])
def test_a_harness_lane_runs_on_its_own_key(provider):
    assert _class(BUILDER_TEXT + SENTENCE, provider) != "login_ended"


@pytest.mark.parametrize("text,expected", [
    ("the server answered: authentication failed", "auth_rejected"),
    ("publication refused with 401", "auth_rejected"),
    ("Not logged in \u00b7 Please run /login", "unknown"),
    ("I fixed the message `Login expired` in the parser and its tests pass.", "unknown"),
])
def test_other_words_keep_their_class(text, expected):
    assert _class(text) == expected


def _lane(tmp_path: Path, text: str):
    """The real headless lane on provider claude; the builder fails with ``text`` and no error."""
    dispatch_id = "20261226-login-lane"
    data_dir, state_dir = k5b._stores(tmp_path)
    handover = k5b._begin(tmp_path, data_dir, state_dir, dispatch_id)
    plan = dataclasses.replace(k5b._make_plan(tmp_path, dispatch_id, lane="headless"),
                               provider=Provider.CLAUDE)

    def spawn(**_kwargs):
        return ClaudeSpawnResult(returncode=1, completion={}, events_written=1,
                                 session_id=k5b.SESSION, timed_out=False, completion_text=text,
                                 model_resolved="claude-sonnet-5-5")

    repo, _head = k5b._git_repo(tmp_path)
    from dispatch_envelope import run_envelope_headless_plan
    with k5b._lane_plumbing(tmp_path, worktree=repo), \
            patch("provider_spawns.claude_spawn.spawn_claude", side_effect=spawn):
        run_envelope_headless_plan(
            plan, k5b.issue_permit(plan), state_dir=state_dir, data_dir=data_dir,
            role="backend-developer", handover=handover, base_sha=None)
    lines = k5b._ledger_lines(state_dir)
    (end,) = k5b._finished(state_dir, dispatch_id)
    (receipt,) = [r for r in lines if r.get("receipt_kind") == "dispatch" and r.get("failure_class")]
    return receipt, end


def test_the_receipt_and_the_end_line_name_the_login_and_not_the_builders_text(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    receipt, end = _lane(tmp_path, BUILDER_TEXT + SENTENCE)
    assert (receipt["failure_class"], receipt["failure_reason"]) == ("login_ended", WORDS)
    assert (end["end_state"], end["reason"], end["failure_reason"]) == ("failed", "login_ended", WORDS)
    for line in (receipt, end):
        assert BUILDER_TEXT not in json.dumps(line) and "time limit" not in json.dumps(line)


def test_a_config_folder_is_named_with_its_command(tmp_path, monkeypatch):
    folder = str(tmp_path / "account-b")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", folder)
    receipt, end = _lane(tmp_path, SENTENCE)
    assert receipt["failure_reason"] == end["failure_reason"] == (
        f"login_ended: the claude login of config folder {folder} ended while the builder ran. "
        f"Renew it with: CLAUDE_CONFIG_DIR={folder} claude auth login")


def test_an_ordinary_failure_keeps_lane_failed(tmp_path):
    _receipt, end = _lane(tmp_path, "the tests are red and I could not repair them")
    assert end["reason"] == "lane_failed" and "failure_reason" not in end


@pytest.fixture
def ran(tmp_path):
    """The receipt and end line the real writers make for a builder that stopped on its login."""
    return _lane(tmp_path, BUILDER_TEXT + SENTENCE)


def test_the_outcome_classifier_names_the_login(ran):
    receipt, end = ran
    for line in (receipt, end):
        assert dispatch_outcome_classifier._map_captured_reason(line["failure_reason"]) == "login-ended"
    status, reason = dispatch_outcome_classifier._classify_receipts([receipt])
    assert dispatch_outcome_classifier.classify_outcome(dispatch_outcome_classifier.DispatchOutcomeEvidence(
        dispatch_id="d", project_id=k5b.PROJECT, terminal_receipt_status=status,
        terminal_receipt_failure_reason=reason)) == "failed\u27e8login-ended\u27e9"


def test_the_learning_loop_counts_it_and_makes_no_rule(ran):
    receipt, end = ran
    for group in ([receipt], [end], [receipt, end]):
        assert learning_failure_class.classify_failure(group) == "login_ended"
    assert "login_ended" in learning_failure_class.FAILURE_CLASSES
    assert "login_ended" not in learning_failure_class.ELIGIBLE_CLASSES


def test_it_is_no_work_signal_no_exhaustion_and_the_t0_still_has_to_start_it_again(ran):
    receipt, end = ran
    assert payload._is_infrastructure_failure(receipt)
    for closed in (stop_conditions.EXHAUSTION_FAILURE_CLASSES, _PROVIDER_LANE_COOLDOWN_FAILURE_CLASSES,
                   dispatch_cli._BLOCKING_FAILURE_CLASSES):
        assert "login_ended" not in closed
    assert cqs_calculator.calculate_cqs(receipt, None)["cqs"] is None
    summary = summarize([receipt, end], project_id=k5b.PROJECT)
    assert summary["outcomes"][0]["decision"] == "reject"


def test_no_tier_climb_and_the_operator_is_told(tmp_path):
    decision = escalate_tier("tier-2", parent_dispatch="d", failure_class="login_ended")
    assert (decision.action, decision.notify_operator) == ("no_climb", True)
    from dispatch_bridge import stage_escalation_bundle
    with pytest.raises(ValueError, match="claude auth login"):
        stage_escalation_bundle(rejected_dispatch_id="d", tier_from="tier-2", failure_class="login_ended",
                                instruction_text="x", dispatch_id="e", role="backend-developer",
                                target_slot="T1", data_dir=tmp_path)


def _digest(tmp_path: Path, monkeypatch, records) -> dict:
    ledger = tmp_path / "digest.ndjson"
    ledger.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    monkeypatch.setattr(weekly_digest, "RECEIPTS_PATH", ledger)
    metrics = {"dispatch_outcomes": {"total": 0, "success": 0, "failure": 0, "unknown": 0, "login_ended": 0},
               "patterns_learned": 0, "avg_success_confidence": None, "pending_suggestions": 0,
               "antipatterns_active": 0}
    weekly_digest._collect_receipt_outcomes(metrics, (NOW - timedelta(days=7)).strftime("%Y-%m-%d"))
    metrics["text"] = weekly_digest._template_narrative(metrics, 7)
    return metrics


def test_two_successes_and_one_ended_login_give_a_full_rate_over_two(ran, tmp_path, monkeypatch):
    receipt, end = ran
    good = [{"event_type": "task_complete", "receipt_kind": "dispatch", "dispatch_id": did,
             "status": "success", "timestamp": receipt["timestamp"], "project_id": k5b.PROJECT,
             "report_file": f"{did}.md",
             "verification": {"method": "pytest", "tests_run": 3, "tests_passed": 3, "tests_failed": 0}}
            for did in ("good-1", "good-2")]
    other = dict(good[0], dispatch_id=receipt["dispatch_id"], project_id="other-project")
    metrics = _digest(tmp_path, monkeypatch, [*good, receipt, end, other])
    out = metrics["dispatch_outcomes"]
    assert (out["total"], out["success"], out["failure"], out["login_ended"]) == (2, 2, 0, 1)
    assert out["verdict_counts"]["reject"] == 0
    assert "2 dispatches (100% success)" in metrics["text"] and "1 stopped on an ended" in metrics["text"]
    assert "stopped on" not in _digest(tmp_path, monkeypatch, good)["text"]


def test_a_refusal_followed_by_a_real_failure_is_that_failure():
    refused = {"dispatch_id": "d", "failure_class": "login_ended", "delivery_state": "delivery_refused",
               "status": "blocked"}
    failed = {"dispatch_id": "d", "failure_class": "unknown", "status": "failed", "failure_reason": "red"}
    assert failure_classification.stopped_on_login([refused]) and not failure_classification.stopped_on_login([refused, failed])
    assert learning_failure_class.classify_failure([refused, failed]) == "failed"
    assert dispatch_outcome_classifier._classify_receipts([refused, failed]) == ("failure", "red")


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_refused_fire_is_booked_once_and_the_same_id_fires_after_the_renewal(cli, pending, dry_run):
    cli.install(_answer(ends_at="2020-01-01T00:00:00Z"))
    ledger = pending.state / "t0_receipts.ndjson"
    with patch("dispatch_cli.build_runtime_snapshot", return_value=_clean_snapshot()), \
            patch("dispatch_cli._execute_claude_headless", return_value=0) as execute:
        assert dispatch_cli.run_dispatch(pending.spec, dry_run=dry_run) == 1
        if dry_run:
            assert not ledger.exists()
            return
        (line,) = [json.loads(raw) for raw in ledger.read_text(encoding="utf-8").splitlines()]
        assert (line["failure_class"], line["delivery_state"]) == ("login_ended", "delivery_refused")
        assert line["failure_reason"].startswith("login_ended: the default claude login ended on ")
        assert cqs_calculator.calculate_cqs(line, None)["cqs"] is None
        assert failure_classification.stopped_on_login([line])

        cli.install(_answer(ends_at="2999-01-01T00:00:00Z"))
        assert dispatch_cli.run_dispatch(pending.spec, dry_run=False) == 0
        assert execute.call_count == 1


def test_a_builder_that_ran_and_stopped_still_blocks_a_second_fire(ran, tmp_path):
    receipt, _end = ran
    reason = dispatch_cli._refire_guard_verdict(
        receipt["dispatch_id"], state_dir=tmp_path / "vnx-data" / "state", refire_reason=None)
    assert reason and "terminal receipt" in reason


def test_every_refusal_of_the_door_is_left_out_of_the_quality_score():
    assert cqs_calculator.calculate_cqs(
        {"status": "blocked", "delivery_state": "delivery_refused"}, None)["cqs"] is None
    assert cqs_calculator.calculate_cqs({"status": "blocked"}, None)["cqs"] is not None


def test_a_receipt_that_cannot_be_written_still_refuses(cli, pending, capsys, monkeypatch):
    cli.install(_answer(ends_at="2020-01-01T00:00:00Z"))

    def down(**_kwargs):
        raise OSError("ledger down")

    monkeypatch.setattr(governance_emit, "emit_dispatch_receipt", down)
    with patch("dispatch_cli.build_runtime_snapshot", return_value=_clean_snapshot()), \
            patch("dispatch_cli._execute_claude_headless", return_value=0) as execute:
        assert dispatch_cli.run_dispatch(pending.spec, dry_run=False) == 1
    execute.assert_not_called()
    err = capsys.readouterr().err
    assert "claude-login-ended" in err and "ledger down" in err
