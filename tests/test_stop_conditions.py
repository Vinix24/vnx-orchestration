#!/usr/bin/env python3
"""Tests for scripts/lib/stop_conditions.py (T0 autonomous-chain halts).

Covers the tri-state contract (TRIGGERED / CLEAR / UNMEASURABLE — UNMEASURABLE
is a third branch, never a stand-in value of either other state) for all four
measurable checks:

  - check_main_ci_red               (E1)
  - check_gh_auth_dead               (E4)
  - check_provider_exhausted         (kimi-style structural exhaustion)
  - check_repeated_gate_failure_cause (E6)

plus run_all_checks()/write_halt_file() orchestration. gh is always mocked —
no network, no dependency on this machine's actual GitHub auth state.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPT_DIR / "lib"))

import gate_artifacts  # noqa: E402
import gate_outcome  # noqa: E402
import stop_conditions as sc  # noqa: E402
from stop_conditions import (  # noqa: E402
    CheckStatus,
    StateDirUnresolvable,
    StopConditionResult,
    check_gh_auth_dead,
    check_main_ci_red,
    check_provider_exhausted,
    check_repeated_gate_failure_cause,
    run_all_checks,
    write_halt_file,
)


# ── helpers ──────────────────────────────────────────────────────────────


def _proc(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


def _gh_replies(runs, commits=("c" * 40, "b" * 40, "a" * 40)):
    """A fake subprocess.run for main_window: commits call, then runs call."""

    def fake(argv, **_kwargs):
        if argv[1] == "api" and "/commits/" in argv[2]:
            return _proc(0, "scripts/lib/x.py\n", "")
        if argv[1] == "api":
            return _proc(0, "".join(f"{sha}\t{_MAIN_RUN_TIME}\n" for sha in commits), "")
        return _proc(0, json.dumps(runs), "")

    return fake


_MAIN_RUN_TIME = "2026-09-04T08:00:00Z"
_MAIN_NOW = datetime(2026, 9, 4, 8, 5, tzinfo=timezone.utc)  # inside the 40 minute age limit


def _ci_run(sha, run_id, conclusion="success", status="completed"):
    return {"databaseId": run_id, "headSha": sha, "status": status, "conclusion": conclusion,
            "createdAt": _MAIN_RUN_TIME, "attempt": 1}


def _write_receipt_lines(path: Path, records: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _attempt(provider, status, failure_class=None, dispatch_id="d1", ts="2026-09-04T00:00:00Z", event_type="task_complete"):
    return {
        "event_type": event_type,
        "provider": provider,
        "status": status,
        "failure_class": failure_class,
        "dispatch_id": dispatch_id,
        "timestamp": ts,
    }


def _kimi_403_failure_reason() -> str:
    # The exact live shape measured on the ledger 2026-09-03/04 (grounds the
    # exhaustion check against a case known to exist, not a fabricated one).
    return (
        "kimi-cli: [quota_or_auth] provider=kimi reason=quota_or_auth "
        "msg='Expecting value: line 1 column 1 (char 0)' "
        "raw='Error code: 403 - {\\'error\\': {\\'message\\': \"You've reached "
        "your weekly (7-day) usage limit"
    )


def _codex_quota_failure_reason() -> str:
    # OI-1628: the exact shape a codex quota-exhaustion receipt carries once
    # both codex_spawn.py's task_complete handling and
    # failure_classification.py's credit_exhausted keywords are fixed —
    # grounded on the real task_complete event measured 2026-09-05 on three
    # live dispatches (~/.codex/sessions/2026/09/05/rollout-*.jsonl).
    return (
        "openai-api: credit/balance exhausted — You've hit your usage limit. "
        "Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
        "https://chatgpt.com/codex/settings/usage to purchase more credits "
        "or try again at 2:27 PM. (codex_error_info: usage_limit_exceeded)"
    )


def _gate_result(pr_number, gate, *, status, reason=None, blocking_findings=None, recorded_at="2026-09-04T00:00:00Z"):
    d = {"pr_number": pr_number, "gate": gate, "status": status, "recorded_at": recorded_at}
    if reason is not None:
        d["reason"] = reason
    if blocking_findings is not None:
        d["blocking_findings"] = blocking_findings
    return d


# ── check_main_ci_red (E1) ──────────────────────────────────────────────


class TestMainCiRed:
    A, B, C = "a" * 40, "b" * 40, "c" * 40

    def _check(self, tmp_path, runs, **kwargs):
        kwargs.setdefault("now", _MAIN_NOW)
        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("main_window.subprocess.run", side_effect=_gh_replies(runs)):
            return check_main_ci_red(tmp_path, **kwargs)

    def test_gh_missing_is_unmeasurable(self, tmp_path):
        with patch("stop_conditions.shutil.which", return_value=None):
            result = check_main_ci_red(tmp_path)
        assert result.status == CheckStatus.UNMEASURABLE

    def test_gh_vanishing_during_the_read_is_unmeasurable(self, tmp_path):
        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("main_window.subprocess.run", side_effect=FileNotFoundError("gh")):
            result = check_main_ci_red(tmp_path)
        assert result.status == CheckStatus.UNMEASURABLE
        assert "commits_gh_missing" in result.message

    def test_green_window_is_clear(self, tmp_path):
        result = self._check(tmp_path, [_ci_run(self.A, 1), _ci_run(self.B, 2), _ci_run(self.C, 3)])
        assert result.status == CheckStatus.CLEAR
        assert result.evidence["window"]["verdict"] == "green"

    def test_red_in_the_middle_of_the_window_is_triggered_with_its_cause(self, tmp_path):
        state = tmp_path / "state"
        state.mkdir()
        _write_receipt_lines(state / "t0_receipts.ndjson", [
            {"event_type": "pr_merged", "merge_sha": self.B, "pr_number": 7, "dispatch_id": "d-mid"},
            {"event_type": "pr_merged", "merge_sha": self.C, "pr_number": 8, "dispatch_id": "d-top"},
        ])
        runs = [_ci_run(self.A, 1), _ci_run(self.B, 2, "failure"), _ci_run(self.C, 3, None, "in_progress")]
        result = self._check(tmp_path, runs, state_dir=state)
        assert result.status == CheckStatus.TRIGGERED
        for needle in (self.B, "run 2", "PR #7", "d-mid", "2 merge", "niet bewezen"):
            assert needle in result.message
        assert result.evidence["window"]["first_red"]["sha"] == self.B

    def test_red_without_receipt_names_no_receipt(self, tmp_path):
        result = self._check(tmp_path, [_ci_run(self.A, 1), _ci_run(self.B, 2, "failure"), _ci_run(self.C, 3, None, "queued")])
        assert result.status == CheckStatus.TRIGGERED
        assert "no_receipt" in result.message

    def test_red_run_followed_by_a_newer_green_is_clear(self, tmp_path):
        result = self._check(tmp_path, [_ci_run(self.A, 1, "failure"), _ci_run(self.B, 2, "failure"), _ci_run(self.C, 3)])
        assert result.status == CheckStatus.CLEAR

    def test_running_window_is_unmeasurable_not_clear(self, tmp_path):
        result = self._check(tmp_path, [_ci_run(self.A, 1), _ci_run(self.B, 2), _ci_run(self.C, 3, None, "in_progress")])
        assert result.status == CheckStatus.UNMEASURABLE
        assert result.evidence["window"]["verdict"] == "running"

    def test_empty_run_list_is_unmeasurable_history_incomplete(self, tmp_path):
        result = self._check(tmp_path, [])
        assert result.status == CheckStatus.UNMEASURABLE
        assert "history_incomplete" in result.message

    def test_gh_nonzero_exit_is_unmeasurable(self, tmp_path):
        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("main_window.subprocess.run", return_value=_proc(1, "", "boom")):
            result = check_main_ci_red(tmp_path)
        assert result.status == CheckStatus.UNMEASURABLE

    def test_malformed_runs_json_is_unmeasurable(self, tmp_path):
        def fake(argv, **_kwargs):
            return _proc(0, "c" * 40 if argv[1] == "api" else "not json", "")

        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("main_window.subprocess.run", side_effect=fake):
            result = check_main_ci_red(tmp_path)
        assert result.status == CheckStatus.UNMEASURABLE
        assert "runs_bad_json" in result.message

    def test_timeout_is_unmeasurable(self, tmp_path):
        import subprocess as _sp

        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("main_window.subprocess.run", side_effect=_sp.TimeoutExpired(cmd="gh", timeout=15)):
            result = check_main_ci_red(tmp_path)
        assert result.status == CheckStatus.UNMEASURABLE

    def test_run_all_checks_hands_its_state_dir_to_the_window(self, tmp_path):
        clear = StopConditionResult(check_id="x", status=CheckStatus.CLEAR, message="ok")
        with patch("stop_conditions.check_main_ci_red", return_value=clear) as mocked, \
             patch("stop_conditions.check_gh_auth_dead", return_value=clear):
            run_all_checks(state_dir=tmp_path, project_root=tmp_path, write_halt=False)
        assert mocked.call_args.kwargs["state_dir"] == tmp_path


# ── check_gh_auth_dead (E4) ──────────────────────────────────────────────


class TestGhAuthDead:
    def test_gh_missing_is_unmeasurable(self):
        with patch("stop_conditions.shutil.which", return_value=None):
            result = check_gh_auth_dead()
        assert result.status == CheckStatus.UNMEASURABLE

    def test_auth_status_nonzero_is_triggered(self):
        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("stop_conditions.subprocess.run", return_value=_proc(1, "", "not logged in")):
            result = check_gh_auth_dead()
        assert result.status == CheckStatus.TRIGGERED

    def test_auth_timeout_is_unmeasurable(self):
        import subprocess as _sp

        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("stop_conditions.subprocess.run", side_effect=_sp.TimeoutExpired(cmd="gh", timeout=10)):
            result = check_gh_auth_dead()
        assert result.status == CheckStatus.UNMEASURABLE

    def test_auth_ok_quota_positive_is_clear(self):
        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("stop_conditions.subprocess.run", side_effect=[_proc(0, "", ""), _proc(0, "4999", "")]):
            result = check_gh_auth_dead()
        assert result.status == CheckStatus.CLEAR
        assert result.evidence["remaining"] == 4999

    def test_auth_ok_quota_zero_is_triggered(self):
        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("stop_conditions.subprocess.run", side_effect=[_proc(0, "", ""), _proc(0, "0", "")]):
            result = check_gh_auth_dead()
        assert result.status == CheckStatus.TRIGGERED

    def test_auth_ok_quota_check_fails_is_unmeasurable(self):
        with patch("stop_conditions.shutil.which", return_value="/usr/bin/gh"), \
             patch("stop_conditions.subprocess.run", side_effect=[_proc(0, "", ""), _proc(1, "", "boom")]):
            result = check_gh_auth_dead()
        assert result.status == CheckStatus.UNMEASURABLE
        assert result.evidence.get("auth_ok") is True


# ── check_provider_exhausted ─────────────────────────────────────────────


class TestProviderExhausted:
    def test_missing_receipts_file_is_unmeasurable(self, tmp_path):
        result = check_provider_exhausted(tmp_path / "nope.ndjson")
        assert result.status == CheckStatus.UNMEASURABLE

    def test_kimi_403_streak_triggers(self, tmp_path):
        receipts = tmp_path / "t0_receipts.ndjson"
        records = [_attempt("kimi", "success")] + [
            _attempt("kimi", "failure", failure_class="auth_rejected", dispatch_id=f"d{i}")
            for i in range(3)
        ]
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.TRIGGERED
        assert "kimi" in result.message or "kimi" in json.dumps(result.evidence)

    def test_success_breaks_the_streak(self, tmp_path):
        receipts = tmp_path / "t0_receipts.ndjson"
        records = [
            _attempt("kimi", "failure", failure_class="auth_rejected"),
            _attempt("kimi", "success"),
            _attempt("kimi", "failure", failure_class="auth_rejected"),
        ]
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.CLEAR

    def test_non_exhaustion_failures_do_not_trigger(self, tmp_path):
        receipts = tmp_path / "t0_receipts.ndjson"
        records = [_attempt("glm-harness", "failure", failure_class="timeout") for _ in range(3)]
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.CLEAR

    def test_insufficient_attempts_is_unmeasurable(self, tmp_path):
        receipts = tmp_path / "t0_receipts.ndjson"
        records = [_attempt("kimi", "failure", failure_class="auth_rejected")]
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.UNMEASURABLE

    def test_ambiguous_status_excluded_from_timeline(self, tmp_path):
        # "timeout"/"unknown"/"no_signal" statuses must not silently count as
        # either a success (masking exhaustion) or a matching failure.
        receipts = tmp_path / "t0_receipts.ndjson"
        records = (
            [_attempt("kimi", "unknown", failure_class=None)] * 5
            + [_attempt("kimi", "failure", failure_class="auth_rejected") for _ in range(3)]
        )
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.TRIGGERED

    def test_report_contract_invalid_event_type_excluded(self, tmp_path):
        # report_contract_invalid carries a top-level provider field too, but
        # is a report-format concern, not a provider-call outcome.
        receipts = tmp_path / "t0_receipts.ndjson"
        records = [
            {"event_type": "report_contract_invalid", "provider": "kimi", "status": "failure", "failure_class": "auth_rejected", "timestamp": "t"}
            for _ in range(5)
        ]
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.UNMEASURABLE

    def test_kimi_403_realistic_failure_reason_fixture(self, tmp_path):
        # Grounds the check against the exact live shape (nul-is-eerst-een-
        # meetfout discipline): the receipt ledger's real kimi 403 records
        # carry failure_class="auth_rejected" with this failure_reason text.
        receipts = tmp_path / "t0_receipts.ndjson"
        records = [
            {
                "event_type": "task_complete",
                "provider": "kimi",
                "status": "failure",
                "failure_class": "auth_rejected",
                "failure_reason": _kimi_403_failure_reason(),
                "dispatch_id": f"d{i}",
                "timestamp": "2026-09-04T00:00:00Z",
            }
            for i in range(3)
        ]
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.TRIGGERED

    def test_codex_quota_realistic_failure_reason_fixture(self, tmp_path):
        # OI-1628: before this dispatch's fix, codex's usage-limit exhaustion
        # classified as failure_class="no_verdict" — not in
        # EXHAUSTION_FAILURE_CLASSES — so this check never fired for codex no
        # matter how many consecutive quota failures piled up. Grounds the
        # check against the exact receipt shape once classify_failure()
        # correctly labels it credit_exhausted (fixture, not the live store).
        receipts = tmp_path / "t0_receipts.ndjson"
        records = [
            {
                "event_type": "task_complete",
                "provider": "codex",
                "status": "failure",
                "failure_class": "credit_exhausted",
                "failure_reason": _codex_quota_failure_reason(),
                "dispatch_id": f"d{i}",
                "timestamp": "2026-09-05T00:00:00Z",
            }
            for i in range(3)
        ]
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.TRIGGERED


# ── check_repeated_gate_failure_cause (E6) ──────────────────────────────


class TestRepeatedGateFailureCause:
    def test_missing_results_dir_is_unmeasurable(self, tmp_path):
        result = check_repeated_gate_failure_cause(tmp_path / "nope")
        assert result.status == CheckStatus.UNMEASURABLE

    def test_same_reason_three_times_triggers(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        for i, pr in enumerate([101, 102, 103]):
            d = _gate_result(pr, "codex_gate", status="unavailable", reason="provider_not_installed", recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.TRIGGERED

    def test_different_reasons_does_not_trigger(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        reasons = ["provider_not_installed", "exit_nonzero", "dispatch_error"]
        for i, (pr, reason) in enumerate(zip([201, 202, 203], reasons)):
            d = _gate_result(pr, "codex_gate", status="failed", reason=reason, recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.CLEAR

    def test_clean_pass_breaks_the_streak(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        d1 = _gate_result(301, "codex_gate", status="unavailable", reason="provider_not_installed", recorded_at="2026-09-01T00:00:00Z")
        d2 = _gate_result(302, "codex_gate", status="pass", recorded_at="2026-09-02T00:00:00Z")
        d3 = _gate_result(303, "codex_gate", status="unavailable", reason="provider_not_installed", recorded_at="2026-09-03T00:00:00Z")
        for pr, d in [(301, d1), (302, d2), (303, d3)]:
            (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.CLEAR

    def test_blocking_findings_repeated_triggers(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        for i, pr in enumerate([401, 402, 403]):
            d = _gate_result(
                pr, "kimi_gate", status="completed",
                blocking_findings=[{"severity": "blocking", "message": "x"}],
                recorded_at=f"2026-09-0{i+1}T00:00:00Z",
            )
            (results_dir / f"pr-{pr}-kimi_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.TRIGGERED

    @staticmethod
    def _write_blocked(results_dir, pr, gate, findings, day):
        d = _gate_result(
            pr, gate, status="completed",
            blocking_findings=findings,
            recorded_at=f"2026-10-{day:02d}T00:00:00Z",
        )
        (results_dir / f"pr-{pr}-{gate}.json").write_text(json.dumps(d))

    def test_three_prs_blocked_in_three_different_files_do_not_trigger(self, tmp_path):
        # OI-2074: #2061/#2062/#2063 each carried a different defect in a
        # different file; that is three findings, not one recurring cause.
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        files = ["scripts/content_boundary_check.py", "scripts/cleanup_reviewed_worktrees.py", "scripts/lib/content_class.py"]
        for i, (pr, path) in enumerate(zip([2061, 2062, 2063], files)):
            self._write_blocked(results_dir, pr, "codex_gate", [{"severity": "error", "message": f"defect {i}", "file_path": path}], i + 1)
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.CLEAR

    def test_three_prs_blocked_in_the_same_file_trigger_despite_different_wording(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        for i, pr in enumerate([2101, 2102, 2103]):
            self._write_blocked(results_dir, pr, "codex_gate", [{"severity": "error", "message": f"worded differently {i}", "file_path": "scripts/lib/x.py", "line": 10 + i}], i + 1)
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.TRIGGERED
        assert "file:scripts/lib/x.py" in result.message

    def test_same_file_trips_also_with_different_extra_findings(self, tmp_path):
        # Risk R-h: a shared file still trips E6 when each PR carries other
        # blocking findings in other files besides.
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        extras = ["scripts/a.py", "scripts/b.py", "scripts/c.py"]
        for i, (pr, extra) in enumerate(zip([2201, 2202, 2203], extras)):
            self._write_blocked(
                results_dir, pr, "codex_gate",
                [
                    {"severity": "error", "message": "m", "file_path": extra},
                    {"severity": "error", "message": "n", "file_path": "scripts/shared.py"},
                ],
                i + 1,
            )
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.TRIGGERED

    def test_shared_file_must_be_in_every_pr_of_the_window(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        files = ["scripts/shared.py", "scripts/other.py", "scripts/shared.py"]
        for i, (pr, path) in enumerate(zip([2301, 2302, 2303], files)):
            self._write_blocked(results_dir, pr, "codex_gate", [{"severity": "error", "message": "m", "file_path": path}], i + 1)
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.CLEAR

    def test_blocking_finding_without_file_path_keeps_legacy_cause(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        findings = [[{"severity": "error", "message": "a"}], [{"severity": "error", "message": "b", "file_path": ""}], [{"severity": "error", "message": "c", "file_path": None}]]
        for i, (pr, f) in enumerate(zip([2401, 2402, 2403], findings)):
            self._write_blocked(results_dir, pr, "codex_gate", f, i + 1)
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.TRIGGERED

    def test_gate_result_cause_shapes(self):
        from stop_conditions import _gate_result_cause
        assert _gate_result_cause({"status": "completed", "blocking_findings": [{"file_path": "a.py"}, {"file_path": "b.py"}, {"message": "x"}]}) == frozenset({"file:a.py", "file:b.py", "blocking_findings"})
        assert _gate_result_cause({"status": "completed", "blocking_findings": []}) is None
        assert _gate_result_cause({"status": "completed", "blocking_findings": ["junk"]}) == frozenset({"blocking_findings"})
        assert _gate_result_cause({"status": "failed", "reason": "exit_nonzero"}) == frozenset({"reason:exit_nonzero"})
        assert _gate_result_cause({"status": "pass"}) is None

    def test_insufficient_dated_records_is_unmeasurable(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        d = _gate_result(501, "codex_gate", status="unavailable", reason="provider_not_installed")
        (results_dir / "pr-501-codex_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.UNMEASURABLE

    def test_missing_recorded_at_excluded_from_ordering(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        # Two dated + one undated (same cause) — undated must not count
        # toward the n=3 window, so this reads as insufficient data, not
        # a triggered 3-streak.
        d1 = _gate_result(601, "codex_gate", status="unavailable", reason="provider_not_installed", recorded_at="2026-09-01T00:00:00Z")
        d2 = _gate_result(602, "codex_gate", status="unavailable", reason="provider_not_installed", recorded_at="2026-09-02T00:00:00Z")
        d3 = {"pr_number": 603, "gate": "codex_gate", "status": "unavailable", "reason": "provider_not_installed"}  # no recorded_at
        for pr, d in [(601, d1), (602, d2), (603, d3)]:
            (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.UNMEASURABLE

    def test_malformed_json_file_skipped(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        (results_dir / "pr-999-codex_gate.json").write_text("not json{")
        for i, pr in enumerate([701, 702, 703]):
            d = _gate_result(pr, "codex_gate", status="unavailable", reason="provider_not_installed", recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.TRIGGERED

    def test_unbuilt_gate_runner_missing_does_not_trigger(self, tmp_path):
        # OI-1693: gate_runner_missing means the gate was never built, not
        # that it failed and might recover — a 3x streak of it must NOT
        # trigger E6. This is the case that was ROOD before the fix (main
        # b634b58b: deepseek_gate's #1729/#1782/#1803 forced
        # --override-stop-conditions on every dispatch since 07-09).
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        for i, pr in enumerate([1729, 1782, 1803]):
            d = _gate_result(pr, "deepseek_gate", status="not_executable", reason="gate_runner_missing", recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-deepseek_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status != CheckStatus.TRIGGERED

    def test_provider_not_installed_still_triggers_alongside_unbuilt_gate(self, tmp_path):
        # Proves the fix is narrow: a REAL recurring cause (provider not
        # installed, which can recover on retry) on one gate must still
        # trigger E6, even while an unbuilt gate's records sit in the same
        # results dir and are excluded from every streak.
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        for i, pr in enumerate([901, 902, 903]):
            d = _gate_result(pr, "codex_gate", status="unavailable", reason="provider_not_installed", recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))
        for i, pr in enumerate([1729, 1782, 1803]):
            d = _gate_result(pr, "deepseek_gate", status="not_executable", reason="gate_runner_missing", recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-deepseek_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.TRIGGERED

    def test_unbuilt_gate_notice_names_gate_and_newest_pr(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        for i, pr in enumerate([1729, 1782, 1803]):
            d = _gate_result(pr, "deepseek_gate", status="not_executable", reason="gate_runner_missing", recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-deepseek_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        notice = result.evidence["per_gate"]["repeated_gate_failure_cause:unbuilt:deepseek_gate"]
        assert notice["status"] == CheckStatus.UNMEASURABLE.value
        assert "deepseek_gate" in notice["message"]
        assert "1803" in notice["message"]
        assert notice["evidence"]["gate"] == "deepseek_gate"
        assert notice["evidence"]["count"] == 3
        assert notice["evidence"]["newest_pr"] == 1803

    def test_mixed_reasons_on_same_gate_only_excludes_unbuilt_records(self, tmp_path):
        # A gate can flip from gate_runner_missing to a real cause mid-window
        # (the runner shipped, then broke). Only the unbuilt-reason records
        # are pulled out of the streak; the real ones still count normally.
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        d1 = _gate_result(1001, "deepseek_gate", status="not_executable", reason="gate_runner_missing", recorded_at="2026-09-01T00:00:00Z")
        d2 = _gate_result(1002, "deepseek_gate", status="unavailable", reason="provider_not_installed", recorded_at="2026-09-02T00:00:00Z")
        d3 = _gate_result(1003, "deepseek_gate", status="unavailable", reason="provider_not_installed", recorded_at="2026-09-03T00:00:00Z")
        for pr, d in [(1001, d1), (1002, d2), (1003, d3)]:
            (results_dir / f"pr-{pr}-deepseek_gate.json").write_text(json.dumps(d))
        # Only 2 non-unbuilt dated records remain for this gate -> below n=3,
        # so this must read as insufficient data, never triggered.
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status != CheckStatus.TRIGGERED

    def test_verdict_without_findings_streak_does_not_trigger_and_is_loud(self, tmp_path):
        # ADR-080 besluit 4: a rejection without findings is no verdict and no
        # recurring cause: no E6, exactly one loud notice for the gate.
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        for i, pr in enumerate([3001, 3002, 3003]):
            d = _gate_result(pr, "codex_gate", status="unavailable", reason="verdict_without_findings", recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status != CheckStatus.TRIGGERED
        per_gate = result.evidence["per_gate"]
        notices = [k for k in per_gate if "verdict_without_findings" in k]
        assert notices == ["repeated_gate_failure_cause:verdict_without_findings:codex_gate"]
        notice = per_gate[notices[0]]
        assert notice["status"] == CheckStatus.UNMEASURABLE.value
        assert notice["evidence"]["count"] == 3
        assert notice["evidence"]["newest_pr"] == 3003
        assert notice["evidence"]["gate"] == "codex_gate"

    def test_verdict_without_findings_record_neither_counts_nor_breaks_streak(self, tmp_path):
        # Absence of a verdict says nothing about the cause: two real failures
        # plus the reclassified record do not trigger (it does not count), and
        # a third real failure with the same cause triggers although the
        # reclassified record sits inside the window (it does not break it).
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        recs = [
            (4001, "provider_not_installed", "2026-09-01T00:00:00Z"),
            (4002, "verdict_without_findings", "2026-09-02T00:00:00Z"),
            (4003, "provider_not_installed", "2026-09-03T00:00:00Z"),
        ]
        for pr, reason, ts in recs:
            d = _gate_result(pr, "codex_gate", status="unavailable", reason=reason, recorded_at=ts)
            (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))
        assert check_repeated_gate_failure_cause(results_dir, n=3).status != CheckStatus.TRIGGERED
        d = _gate_result(4004, "codex_gate", status="unavailable", reason="provider_not_installed", recorded_at="2026-09-04T00:00:00Z")
        (results_dir / "pr-4004-codex_gate.json").write_text(json.dumps(d))
        assert check_repeated_gate_failure_cause(results_dir, n=3).status == CheckStatus.TRIGGERED

    def test_verdict_without_findings_classified_in_own_bucket(self):
        record = {"status": "unavailable", "reason": "verdict_without_findings"}
        assert sc._classify_gate_record(record)[0] == "no_verdict"
        # Unknown / missing reason stays counted (fail-closed on evidence).
        assert sc._classify_gate_record({"status": "unavailable", "reason": "other"})[0] == "counted"
        assert sc._classify_gate_record({"status": "unavailable"})[0] == "counted"

    def test_different_gates_scored_independently(self, tmp_path):
        # codex_gate stays clean; kimi_gate has the 3x repeat — overall must
        # still trigger (any-sub-triggered wins), and the untriggered gate
        # must not mask it.
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        for i, pr in enumerate([801, 802, 803]):
            d = _gate_result(pr, "codex_gate", status="pass", recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))
        for i, pr in enumerate([811, 812, 813]):
            d = _gate_result(pr, "kimi_gate", status="unavailable", reason="provider_not_installed", recorded_at=f"2026-09-0{i+1}T00:00:00Z")
            (results_dir / f"pr-{pr}-kimi_gate.json").write_text(json.dumps(d))
        result = check_repeated_gate_failure_cause(results_dir, n=3)
        assert result.status == CheckStatus.TRIGGERED


@pytest.mark.parametrize("real_days,expected", [((), CheckStatus.UNMEASURABLE), ((1, 3, 5), CheckStatus.TRIGGERED)])
@pytest.mark.parametrize("limit", ["github_rate_limited", "model_at_capacity"])
def test_outside_limit_does_not_count_toward_the_repeat_stop(tmp_path, real_days, expected, limit):
    # Three is the E6 threshold: three limits must not trip it, and three real failures around two still must.
    runs = [(day, "provider_not_installed") for day in real_days]
    runs += [(day, limit) for day in ((2, 4) if real_days else (1, 2, 3))]
    for day, reason in runs:
        d = _gate_result(900 + day, "codex_gate", status="unavailable", reason=reason,
                         recorded_at=f"2026-09-0{day}T00:00:00Z")
        (tmp_path / f"pr-{900 + day}-codex_gate.json").write_text(json.dumps(d))

    result = check_repeated_gate_failure_cause(tmp_path, n=3)

    assert result.status == expected
    assert f"reason:{limit}" in json.dumps(result.to_dict())
    assert "GitHub rate limit" in json.dumps(result.to_dict())


def test_github_limit_books_no_model_run():
    assert gate_outcome._never_started({"status": "unavailable", "reason": "github_rate_limited"})


# ── E6: advisory-only rejections take their cause from the advisory files ──


def _synthetic():
    return {"severity": "error", "file_path": "", "line": 0,
            "message": f"{gate_artifacts.VERDICT_ENTRY_PREFIX}: verdict 'fail' read as fail; 1 finding(s), none at a blocking severity"}


def _advisory(path):
    return {"severity": "warning", "message": "real defect", "file_path": path, "line": 3}


def _write_gate(results_dir, pr, blocking, advisory, day):
    d = _gate_result(pr, "codex_gate", status="completed", blocking_findings=blocking,
                     recorded_at=f"2026-09-0{day}T00:00:00Z")
    d["advisory_findings"] = advisory
    (results_dir / f"pr-{pr}-codex_gate.json").write_text(json.dumps(d))


class TestAdvisoryOnlyRejectionCause:
    def _dir(self, tmp_path):
        results_dir = tmp_path / "results"
        results_dir.mkdir()
        return results_dir

    def test_three_advisory_rejections_on_different_files_do_not_trigger(self, tmp_path):
        rd = self._dir(tmp_path)
        for i, pr in enumerate([501, 502, 503]):
            _write_gate(rd, pr, [_synthetic()], [_advisory(f"a{i}.py")], i + 1)
        assert check_repeated_gate_failure_cause(rd, n=3).status == CheckStatus.CLEAR

    def test_three_advisory_rejections_on_one_file_trigger_naming_it(self, tmp_path):
        rd = self._dir(tmp_path)
        for i, pr in enumerate([511, 512, 513]):
            _write_gate(rd, pr, [_synthetic()], [_advisory("same.py"), _advisory(f"x{i}.py")], i + 1)
        result = check_repeated_gate_failure_cause(rd, n=3)
        assert result.status == CheckStatus.TRIGGERED
        assert "file:same.py" in result.message
        assert "file:x0.py" not in result.message

    def test_synthetic_only_without_advisory_path_keeps_legacy_cause(self):
        for advisory in ([], None, [{"message": "m", "file_path": ""}], [{"message": "m"}], "junk", [None]):
            record = {"status": "completed", "blocking_findings": [_synthetic()]}
            if advisory is not None:
                record["advisory_findings"] = advisory
            assert sc._gate_result_cause(record) == frozenset({"blocking_findings"})

    def test_real_blocking_finding_with_synthetic_entry_keeps_todays_cause(self):
        record = {
            "status": "completed",
            "blocking_findings": [{"severity": "blocking", "message": "x", "file_path": "real.py"}, _synthetic()],
            "advisory_findings": [_advisory("adv.py")],
        }
        assert sc._gate_result_cause(record) == frozenset({"file:real.py", "blocking_findings"})

    def test_non_string_message_is_not_synthetic(self):
        record = {"status": "completed", "blocking_findings": [{"message": None, "file_path": ""}],
                  "advisory_findings": [_advisory("adv.py")]}
        assert sc._gate_result_cause(record) == frozenset({"blocking_findings"})

    def test_classify_buckets_unchanged(self):
        unbuilt = {"status": "failed", "reason": next(iter(sc._UNBUILT_GATE_REASONS))}
        exhausted = {"status": "failed", "reason": sc.QUOTA_REFUSAL_REASON}
        assert sc._classify_gate_record(unbuilt)[0] == "unbuilt"
        assert sc._classify_gate_record(exhausted)[0] == "exhausted"
        advisory_only = {"status": "completed", "blocking_findings": [_synthetic()],
                         "advisory_findings": [_advisory("a.py")]}
        assert sc._classify_gate_record(advisory_only) == ("counted", frozenset({"file:a.py"}))


# ── tri-state discipline (cross-cutting) ────────────────────────────────


class TestTriState:
    def test_check_status_has_exactly_three_members(self):
        assert {m.value for m in CheckStatus} == {"triggered", "clear", "unmeasurable"}

    def test_combine_all_unmeasurable_stays_unmeasurable(self):
        subs = [
            StopConditionResult("x:a", CheckStatus.UNMEASURABLE, "no data"),
            StopConditionResult("x:b", CheckStatus.UNMEASURABLE, "no data"),
        ]
        combined = sc._combine("x", subs, sub_key="per_thing")
        assert combined.status == CheckStatus.UNMEASURABLE

    def test_combine_empty_is_unmeasurable_not_clear(self):
        combined = sc._combine("x", [], sub_key="per_thing")
        assert combined.status == CheckStatus.UNMEASURABLE

    def test_combine_one_triggered_wins_over_clear(self):
        subs = [
            StopConditionResult("x:a", CheckStatus.CLEAR, "fine"),
            StopConditionResult("x:b", CheckStatus.TRIGGERED, "bad"),
        ]
        combined = sc._combine("x", subs, sub_key="per_thing")
        assert combined.status == CheckStatus.TRIGGERED

    def test_to_dict_status_is_json_safe_string(self):
        r = StopConditionResult("id", CheckStatus.CLEAR, "msg")
        d = r.to_dict()
        json.dumps(d)  # must not raise
        assert d["status"] == "clear"


# ── orchestration ────────────────────────────────────────────────────────


class TestRunAllChecksAndHalt:
    def test_halt_written_when_any_triggered(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        triggered = StopConditionResult("gh_auth_dead", CheckStatus.TRIGGERED, "dead")
        clear1 = StopConditionResult("main_ci_red", CheckStatus.CLEAR, "ok")
        clear2 = StopConditionResult("provider_exhausted", CheckStatus.UNMEASURABLE, "no data")
        clear3 = StopConditionResult("repeated_gate_failure_cause", CheckStatus.CLEAR, "ok")
        with patch("stop_conditions.check_main_ci_red", return_value=clear1), \
             patch("stop_conditions.check_gh_auth_dead", return_value=triggered), \
             patch("stop_conditions.check_provider_exhausted", return_value=clear2), \
             patch("stop_conditions.check_repeated_gate_failure_cause", return_value=clear3):
            results = run_all_checks(state_dir=state_dir, project_root=tmp_path)
        assert any(r.status == CheckStatus.TRIGGERED for r in results)
        halt_path = state_dir / "halt.json"
        assert halt_path.is_file()
        payload = json.loads(halt_path.read_text())
        assert len(payload["triggered"]) == 1
        assert payload["triggered"][0]["check_id"] == "gh_auth_dead"
        assert len(payload["all_checks"]) == 5

    def test_no_halt_written_when_nothing_triggered(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        clear = StopConditionResult("x", CheckStatus.CLEAR, "ok")
        with patch("stop_conditions.check_main_ci_red", return_value=clear), \
             patch("stop_conditions.check_gh_auth_dead", return_value=clear), \
             patch("stop_conditions.check_provider_exhausted", return_value=clear), \
             patch("stop_conditions.check_repeated_gate_failure_cause", return_value=clear):
            run_all_checks(state_dir=state_dir, project_root=tmp_path)
        assert not (state_dir / "halt.json").is_file()

    def test_write_halt_file_is_atomic_no_partial_on_disk(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        results = [StopConditionResult("x", CheckStatus.TRIGGERED, "bad")]
        halt_path = write_halt_file(state_dir, results)
        assert halt_path == state_dir / "halt.json"
        # no leftover tmp files
        assert not list(state_dir.glob("*.tmp"))
        payload = json.loads(halt_path.read_text())
        assert payload["triggered"][0]["check_id"] == "x"

    def test_write_halt_file_separates_scoped_out_from_triggered(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        blocking = StopConditionResult("provider_exhausted", CheckStatus.TRIGGERED, "bad")
        other = StopConditionResult("repeated_gate_failure_cause", CheckStatus.TRIGGERED, "other gate")
        halt_path = write_halt_file(
            state_dir, [blocking, other], scoped_out=[other], scope={"providers": ["kimi"], "gates": ["glm_gate"]},
        )
        payload = json.loads(halt_path.read_text())
        assert [t["check_id"] for t in payload["triggered"]] == ["provider_exhausted"]
        assert payload["scoped_out"][0]["check_id"] == "repeated_gate_failure_cause"
        assert payload["scoped_out"][0]["scope"] == {"providers": ["kimi"], "gates": ["glm_gate"]}
        assert [c.get("scope") for c in payload["all_checks"]] == [None, "scoped_out"]

    def test_write_halt_file_default_has_empty_scoped_out(self, tmp_path):
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        halt_path = write_halt_file(state_dir, [StopConditionResult("x", CheckStatus.TRIGGERED, "bad")])
        assert json.loads(halt_path.read_text())["scoped_out"] == []


# ── central-mode path gate (OI: un-grandfathered violation, PR #1754 review) ─
#
# stop_conditions.py must never fall back to a __file__-anchored repo-local
# .vnx-data guess: scripts/check_no_file_derived_data_paths.py forbids this
# exact bug class (a central install would resolve the shared fabric
# checkout's own .vnx-data instead of the project's ~/.vnx-data/<project_id>,
# forking state). These tests pin that both directly (the gate's own scanner
# against this module's source) and behaviorally (the tri-state contract
# a caller sees when state-dir truly cannot be resolved).


class TestCentralModePathGate:
    def test_module_source_has_no_file_derived_data_path_violations(self):
        import importlib

        scripts_dir = str(Path(sc.__file__).resolve().parent.parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        gate = importlib.import_module("check_no_file_derived_data_paths")
        source = Path(sc.__file__).read_text(encoding="utf-8")
        violations = gate.check_source(source)
        assert violations == [], f"central-mode path gate violation(s) in stop_conditions.py: {violations}"

    def test_resolve_state_dir_raises_never_a_repo_local_fallback(self, monkeypatch):
        monkeypatch.delenv("VNX_STATE_DIR", raising=False)
        monkeypatch.delenv("VNX_DATA_DIR", raising=False)
        monkeypatch.delenv("VNX_DATA_DIR_EXPLICIT", raising=False)
        with patch("vnx_paths.resolve_paths", side_effect=RuntimeError("boom")):
            with pytest.raises(StateDirUnresolvable):
                sc._resolve_state_dir()

    def test_resolve_state_dir_honors_direct_env_override_not_canonical(self, monkeypatch, tmp_path):
        # Direct VNX_STATE_DIR override still works (not __file__-anchored) —
        # only the removed repo-local __file__ fallback is forbidden.
        monkeypatch.setenv("VNX_STATE_DIR", str(tmp_path))
        with patch("vnx_paths.resolve_paths", side_effect=RuntimeError("boom")):
            result = sc._resolve_state_dir()
        assert result == tmp_path

    def test_provider_exhausted_unmeasurable_when_state_dir_unresolvable(self):
        with patch("stop_conditions._resolve_state_dir", side_effect=StateDirUnresolvable("boom")):
            result = check_provider_exhausted()
        assert result.status == CheckStatus.UNMEASURABLE

    def test_repeated_gate_failure_cause_unmeasurable_when_state_dir_unresolvable(self):
        with patch("stop_conditions._resolve_state_dir", side_effect=StateDirUnresolvable("boom")):
            result = check_repeated_gate_failure_cause()
        assert result.status == CheckStatus.UNMEASURABLE

    def test_run_all_checks_survives_unresolvable_state_dir_no_halt_written(self, tmp_path):
        clear = StopConditionResult("x", CheckStatus.CLEAR, "ok")
        with patch("stop_conditions._resolve_state_dir", side_effect=StateDirUnresolvable("boom")), \
             patch("stop_conditions.check_main_ci_red", return_value=clear), \
             patch("stop_conditions.check_gh_auth_dead", return_value=clear):
            results = run_all_checks(state_dir=None, project_root=tmp_path)
        by_id = {r.check_id: r for r in results}
        assert by_id["provider_exhausted"].status == CheckStatus.UNMEASURABLE
        assert by_id["repeated_gate_failure_cause"].status == CheckStatus.UNMEASURABLE
        # nothing crashed and no halt.json materialized anywhere under tmp_path
        assert not list(tmp_path.rglob("halt.json"))

    def test_default_project_root_calls_resolver_with_no_file_anchor(self):
        with patch("stop_conditions.resolve_project_root", return_value=Path("/x")) as mock_resolver:
            sc._default_project_root()
        mock_resolver.assert_called_once_with()


# ── completion-outcome vocabulary (OI: hand-typed duplicate of receipt_verdict) ─


class TestCompletionOutcomeVocabulary:
    def test_vocab_is_imported_not_redefined(self):
        import receipt_verdict

        assert sc.SUCCESS_STATUSES is receipt_verdict.SUCCESS_STATUSES
        assert sc.HARD_FAILURE_STATUSES is receipt_verdict.HARD_FAILURE_STATUSES

    def test_contract_invalid_status_counts_as_a_real_failure_attempt(self, tmp_path):
        # "contract_invalid" is in the canonical HARD_FAILURE_STATUSES but was
        # NOT in the old hand-typed {"failed", "failure"} pair — with only the
        # hand-typed pair, only 1 of these 3 records would register as an
        # "attempt" (insufficient data -> UNMEASURABLE). With the canonical
        # vocabulary all 3 register; none are exhaustion-class, so the verdict
        # is a measured CLEAR, not a data-starved UNMEASURABLE.
        receipts = tmp_path / "t0_receipts.ndjson"
        records = [
            _attempt("glm-harness", "contract_invalid", failure_class=None),
            _attempt("glm-harness", "contract_invalid", failure_class=None),
            _attempt("glm-harness", "failure", failure_class="auth_rejected"),
        ]
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.CLEAR

    def test_completed_status_recognized_as_success_breaks_streak(self, tmp_path):
        # "completed" (distinct from "complete") is in the canonical
        # SUCCESS_STATUSES but was NOT in the old hand-typed
        # {"success", "done", "complete"} triple.
        receipts = tmp_path / "t0_receipts.ndjson"
        records = [
            _attempt("kimi", "failure", failure_class="auth_rejected"),
            _attempt("kimi", "completed"),
            _attempt("kimi", "failure", failure_class="auth_rejected"),
        ]
        _write_receipt_lines(receipts, records)
        result = check_provider_exhausted(receipts, threshold=3)
        assert result.status == CheckStatus.CLEAR


# ── ledger label <-> spec-provider/gate scoping (OI-1694) ──────────────────
#
# stop_conditions.run_all_checks() itself stays UNSCOPED (measures every
# provider/gate on the ledger, always) — see run_all_checks's own call site,
# which never threads providers=/gates= through. The scoping objects below
# only decide whether a TRIGGERED sub-result is *relevant* to one particular
# dispatch; that decision is made by the door (dispatch_cli.py), not here.
# These tests pin the vocabulary/relevance contract in isolation from the door.


class TestLedgerScoping:
    def test_known_relevant_label_matches_its_own_provider(self):
        assert sc.ledger_label_is_relevant("kimi", {"kimi"}) is True

    def test_known_irrelevant_label_does_not_match_an_unrelated_provider(self):
        # "kimi" is a KNOWN ledger label (it has its own alias entry) — a
        # dispatch scoped to "claude" only must NOT treat it as relevant.
        assert sc.ledger_label_is_relevant("kimi", {"claude"}) is False

    def test_claude_family_aliases_are_recognized(self):
        for label in ("claude", "claude_code", "anthropic"):
            assert sc.ledger_label_is_relevant(label, {"claude"}) is True

    def test_codex_family_aliases_are_recognized(self):
        for label in ("codex", "codex_cli"):
            assert sc.ledger_label_is_relevant(label, {"codex"}) is True

    def test_litellm_zai_and_glm_harness_share_the_same_ledger_label(self):
        assert sc.ledger_label_is_relevant("glm-harness", {"litellm:zai"}) is True
        assert sc.ledger_label_is_relevant("glm-harness", {"glm-harness"}) is True

    def test_unknown_ledger_vocabulary_is_relevant_fail_closed(self):
        # Free text / a future provider / a typo — never in ANY alias set —
        # can never be positively proven unrelated, so it stays relevant
        # regardless of scope.
        assert sc.ledger_label_is_relevant("Moonshot AI (Kimi Code CLI)", {"claude"}) is True
        assert sc.ledger_label_is_relevant("`.", {"claude"}) is True

    def test_empty_spec_providers_still_recognizes_unknown_as_relevant(self):
        assert sc.ledger_label_is_relevant("some-new-provider", set()) is True

    def test_empty_spec_providers_excludes_known_labels(self):
        assert sc.ledger_label_is_relevant("kimi", set()) is False

    def test_triggered_entity_labels_extracts_only_triggered_providers(self):
        # Build a combined result directly via _combine to avoid depending on
        # ledger I/O for this pure extraction test.
        triggered = StopConditionResult(
            "provider_exhausted:kimi", CheckStatus.TRIGGERED, "kimi exhausted", evidence={"provider": "kimi"},
        )
        clear = StopConditionResult(
            "provider_exhausted:claude", CheckStatus.CLEAR, "claude fine", evidence={"provider": "claude"},
        )
        combined = sc._combine("provider_exhausted", [triggered, clear], sub_key="per_provider")
        labels = sc.triggered_entity_labels(combined, sub_key="per_provider", entity_field="provider")
        assert labels == {"kimi"}

    def test_triggered_entity_labels_extracts_gate_names(self):
        triggered = StopConditionResult(
            "repeated_gate_failure_cause:glm_gate", CheckStatus.TRIGGERED, "glm_gate repeat", evidence={"gate": "glm_gate"},
        )
        combined = sc._combine("repeated_gate_failure_cause", [triggered], sub_key="per_gate")
        labels = sc.triggered_entity_labels(combined, sub_key="per_gate", entity_field="gate")
        assert labels == {"glm_gate"}


class TestLedgerScopingEnumDrift:
    """Every Provider/Gate enum member must have an explicit entry in the
    corresponding alias map — a missing entry is not an empty scope, it is a
    silent hole in the scoping contract. Mirrors
    test_closure_verifier_gate_enum_drift.py's style."""

    def test_every_provider_enum_member_has_a_ledger_alias_entry(self):
        from dispatch_spec import Provider

        missing = [p.value for p in Provider if p.value not in sc.PROVIDER_LEDGER_ALIASES]
        assert not missing, f"Provider enum member(s) missing from PROVIDER_LEDGER_ALIASES: {missing}"

    def test_every_gate_enum_member_has_a_ledger_provider_entry(self):
        from dispatch_spec import Gate

        missing = [g.value for g in Gate if g.value not in sc.GATE_LEDGER_PROVIDERS]
        assert not missing, f"Gate enum member(s) missing from GATE_LEDGER_PROVIDERS: {missing}"

    def test_non_model_gates_carry_an_explicit_empty_set_not_a_missing_key(self):
        # ci_gate/wiring_gate/claude_github_optional run on gh, not a model
        # provider — they must still be a real (empty) dict entry, never
        # simply absent, so a lookup miss can never be confused with "runs
        # on no provider by design".
        for gate_name in ("ci_gate", "wiring_gate", "claude_github_optional"):
            assert gate_name in sc.GATE_LEDGER_PROVIDERS
            assert sc.GATE_LEDGER_PROVIDERS[gate_name] == frozenset()


# ── Standalone-import contract + shared prefix (D3a round 2) ────────────────


def test_stop_conditions_imports_without_the_receipt_stack():
    import subprocess

    lib = str(SCRIPT_DIR / "lib")
    code = (
        "import sys; sys.path.insert(0, %r); import stop_conditions; "
        "bad = [m for m in ('gate_recorder', 'gate_artifacts') if m in sys.modules]; "
        "print(','.join(bad)); sys.exit(1 if bad else 0)" % lib
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_verdict_entry_prefix_is_one_shared_value():
    import failure_classification
    import stop_conditions

    shared = failure_classification.VERDICT_ENTRY_PREFIX
    assert shared == "verdict_without_blocking_finding"
    assert gate_artifacts.VERDICT_ENTRY_PREFIX == shared
    assert stop_conditions.VERDICT_ENTRY_PREFIX == shared
