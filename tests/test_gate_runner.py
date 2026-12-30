#!/usr/bin/env python3
"""Tests for gate_runner.py — validates GATE-1 through GATE-13 contract rules.

Test matrix per Section 8.2 of 180_GATE_EXECUTION_LIFECYCLE_CONTRACT.md:
  - Gate request transitions to executing when runner starts (GATE-1, GATE-3)
  - Gate request transitions to not_executable when provider missing (GATE-4, GATE-5)
  - Gate killed after timeout produces failed result with reason: timeout (GATE-6, GATE-8)
  - Gate killed after stall produces failed result with reason: stall (GATE-7, GATE-8)
  - Skip-rationale NDJSON record written for not_executable (GATE-9)
  - Artifact write is atomic: partial failure produces no result record (GATE-11)
  - Stale contract_hash is detected and rejected (GATE-13)
  - requested does not persist beyond timeout window (GATE-1)
"""

import json
import os
import sys
import textwrap
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = VNX_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR / "lib"))

import gate_runner
from append_receipt_internals import lifecycle  # noqa: E402
from gate_recorder import EXECUTION_FAILURE_REASONS, QUOTA_REFUSAL_REASON  # noqa: E402
from gate_runner import GateRunner

# A real codex_gate run (PR 1869): an `exec --json` stream that ends in a bare
# verdict. codex_gate is refused when it wrote none (OI-1770), so a test about
# the runner's plumbing feeds it a run that reached one.
CODEX_VERDICT_STREAM = (
    VNX_ROOT / "tests" / "fixtures" / "gate_verdict" / "pr-1869-codex_gate-bare-verdict.ndjson"
).read_bytes()


@pytest.fixture(autouse=True)
def _fake_gate_worktree(tmp_path, monkeypatch):
    """Default OI-708 worktree checkout to a no-op fake for tests unrelated to it.

    Without this, every `runner.run(gate="codex_gate"/"gemini_review", ...)`
    call in this file would try a REAL `git fetch`/`git worktree add` (see
    gate_worktree.create_gate_worktree), which is neither hermetic nor fast.
    Tests that specifically exercise the worktree-checkout mechanism override
    these via their own ``with patch(...)`` block, which nests correctly over
    this default for the duration of that test.

    Also fakes ``fetch_branch`` (OI-1887's harness-lane pre-flight) to a no-op
    for the same reason: without this, every harness-lane ``runner.run(...)``
    call below would try a REAL ``git fetch origin <branch>`` against
    whatever ``branch`` the test payload names.
    """
    fake_path = tmp_path / "_fake_gate_worktree"
    monkeypatch.setattr(gate_runner, "create_gate_worktree", lambda **kw: fake_path)
    monkeypatch.setattr(gate_runner, "remove_gate_worktree", lambda *a, **kw: None)
    monkeypatch.setattr(gate_runner, "fetch_branch", lambda *a, **kw: None)
    return fake_path


@pytest.fixture(autouse=True)
def _reset_gate_probe(monkeypatch):
    """A faked ``Popen`` fails the ``writer_sha`` probe; do not leave that verdict to later tests."""
    monkeypatch.setattr(lifecycle, "_gate_probe_failed", False)


def _reviewer_call(popen):
    """The launch of the reviewer itself; a result line may ask git for ``writer_sha`` after it."""
    launches = [c for c in popen.call_args_list
                if Path(c.args[0][0]).name == "codex" and c.args[0][1:2] == ["exec"]]
    assert len(launches) == 1, (
        f"expected exactly one reviewer launch, got {len(launches)} in {[c.args[0] for c in popen.call_args_list]}")
    return launches[0]


@pytest.fixture
def fixed_review_interpreter(monkeypatch):
    """The once-per-run resolver answers a fixed {path, rule}, so no real probe starts while a test patches
    ``gate_runner.subprocess.Popen`` / ``gate_runner.os.read`` around a full ``run()``."""
    fixed = {"path": sys.executable, "rule": gate_runner.RULE_FABRIC_CHAIN}

    def _fixed(request_payload, project_root):
        request_payload["review_interpreter"] = dict(fixed)
        return fixed["path"], fixed["rule"]

    monkeypatch.setattr(gate_runner, "_run_interpreter", _fixed)
    return fixed


@pytest.fixture
def gate_env(tmp_path, monkeypatch):
    """Set up VNX environment for gate runner tests."""
    project_root = tmp_path / "project"
    data_dir = project_root / ".vnx-data"
    state_dir = data_dir / "state"
    reports_dir = data_dir / "unified_reports"
    state_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "review_gates" / "requests").mkdir(parents=True, exist_ok=True)
    (state_dir / "review_gates" / "results").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("VNX_HOME", str(VNX_ROOT))
    monkeypatch.setenv("PROJECT_ROOT", str(project_root))
    monkeypatch.setenv("VNX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("VNX_STATE_DIR", str(state_dir))
    monkeypatch.setenv("VNX_REPORTS_DIR", str(reports_dir))
    monkeypatch.setenv("VNX_DISPATCH_DIR", str(data_dir / "dispatches"))
    monkeypatch.setenv("VNX_LOGS_DIR", str(data_dir / "logs"))
    monkeypatch.setenv("VNX_PIDS_DIR", str(data_dir / "pids"))
    monkeypatch.setenv("VNX_LOCKS_DIR", str(data_dir / "locks"))
    monkeypatch.setenv("VNX_DB_DIR", str(data_dir / "database"))

    return {
        "project_root": project_root,
        "state_dir": state_dir,
        "reports_dir": reports_dir,
        "requests_dir": state_dir / "review_gates" / "requests",
        "results_dir": state_dir / "review_gates" / "results",
    }


def _make_request_payload(gate="gemini_review", pr_number=1, **overrides):
    """Build a minimal request payload."""
    payload = {
        "gate": gate,
        "status": "requested",
        "provider": "gemini_cli",
        "branch": "feature/test",
        "pr_number": pr_number,
        "review_mode": "per_pr",
        "risk_class": "medium",
        "changed_files": ["scripts/test.py"],
        "requested_at": "2026-04-01T14:00:00Z",
        "report_path": "",
        "prompt": "Review this code",
    }
    payload.update(overrides)
    return payload


@pytest.mark.usefixtures("fixed_review_interpreter")
class TestGateTransitionsToExecuting:
    """GATE-1, GATE-3: Gate request transitions to executing when runner starts."""

    def test_request_updated_with_executing_state(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        report_path = str(gate_env["reports_dir"] / "test-report.md")
        payload = _make_request_payload(report_path=report_path)

        # Write request to disk
        req_file = gate_env["requests_dir"] / "pr-1-gemini_review.json"
        req_file.write_text(json.dumps(payload), encoding="utf-8")

        # Mock subprocess with binary-mode fd integers
        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        mock_proc.pid = 4299999

        review_output = b'{"summary": "LGTM", "findings": []}\nReview complete: no issues found.\nAll deliverables verified.\n'

        # select returns stdout fd as readable on first call, then proc exits
        call_count = [0]
        def mock_select(rlist, wlist, xlist, timeout=None):
            call_count[0] += 1
            if call_count[0] == 1:
                return ([10], [], [])
            return ([], [], [])

        read_call_count = [0]
        def mock_os_read(fd, size):
            read_call_count[0] += 1
            if fd == 10 and read_call_count[0] == 1:
                return review_output
            if fd == 10:
                return b""
            return b""

        with patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", side_effect=mock_select), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=4299999):
            result = runner.run(
                gate="gemini_review",
                request_payload=payload,
                pr_number=1,
            )

        assert result["status"] == "completed"

        # Verify request was updated with started_at and runner_pid (GATE-3)
        saved_req = json.loads(req_file.read_text(encoding="utf-8"))
        assert "started_at" in saved_req or saved_req["status"] == "completed"

    def test_executing_state_includes_runner_pid(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        report_path = str(gate_env["reports_dir"] / "test-report.md")
        payload = _make_request_payload(report_path=report_path)

        req_file = gate_env["requests_dir"] / "pr-1-gemini_review.json"
        req_file.write_text(json.dumps(payload), encoding="utf-8")

        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        mock_proc.pid = 4200042

        def mock_os_read(fd, size):
            return b""

        with patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=4200042):
            runner.run(gate="gemini_review", request_payload=payload, pr_number=1)

        saved = json.loads(req_file.read_text(encoding="utf-8"))
        assert saved.get("runner_pid") is not None


class TestGateNotExecutable:
    """GATE-4, GATE-5: Gate transitions to not_executable when provider missing."""

    def test_missing_binary_produces_not_executable(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: None)

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        payload = _make_request_payload()
        result = runner.run(
            gate="gemini_review",
            request_payload=payload,
            pr_number=1,
        )

        assert result["status"] == "not_executable"
        assert result["reason"] == "provider_not_installed"

    def test_not_executable_writes_result_record(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: None)

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        payload = _make_request_payload()
        runner.run(gate="gemini_review", request_payload=payload, pr_number=1)

        result_file = gate_env["results_dir"] / "pr-1-gemini_review.json"
        assert result_file.exists()
        saved = json.loads(result_file.read_text(encoding="utf-8"))
        assert saved["status"] == "not_executable"
        assert saved["reason"] == "provider_not_installed"
        assert saved["residual_risk"] != ""

    def test_not_executable_with_pr_id(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: None)

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        payload = _make_request_payload(pr_number=None)
        payload["pr_id"] = "PR-1"
        result = runner.run(
            gate="codex_gate",
            request_payload=payload,
            pr_id="PR-1",
        )

        assert result["status"] == "not_executable"
        result_file = gate_env["results_dir"] / "pr1-codex_gate-contract.json"
        assert result_file.exists()


@pytest.mark.usefixtures("fixed_review_interpreter")
class TestTimeoutKill:
    """GATE-6, GATE-8: Gate killed after timeout produces failed result."""

    def test_timeout_kills_subprocess_and_records_failure(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")
        monkeypatch.setenv("VNX_CODEX_GATE_TIMEOUT", "1")

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        report_path = str(gate_env["reports_dir"] / "timeout-report.md")
        payload = _make_request_payload(gate="codex_gate", report_path=report_path)

        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = None  # Never finishes
        mock_proc.pid = 4212345
        mock_proc.kill = MagicMock()
        mock_proc.wait = MagicMock()

        # Simulate time passing — select returns nothing (stall-like but we test timeout)
        real_monotonic = time.monotonic
        call_count = [0]
        base_time = [real_monotonic()]

        def fake_monotonic():
            call_count[0] += 1
            # Jump time forward to exceed timeout
            return base_time[0] + (call_count[0] * 0.5)

        mock_killpg = MagicMock()

        with patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.time.monotonic", side_effect=fake_monotonic), \
             patch("gate_runner.os.getpgid", return_value=4212345), \
             patch("gate_runner.os.killpg", mock_killpg):
            result = runner.run(
                gate="codex_gate",
                request_payload=payload,
                pr_number=1,
            )

        assert result["status"] == "unavailable"
        # codex_gate's stall threshold defaults to 300s, so only the 1s
        # VNX_CODEX_GATE_TIMEOUT above can have ended this run.
        assert result["reason"] == "timeout"
        assert result["required_reruns"] == ["codex_gate"]
        assert mock_killpg.called or mock_proc.kill.called


@pytest.mark.usefixtures("fixed_review_interpreter")
class TestStallDetection:
    """GATE-7, GATE-8: Gate killed after stall produces failed result."""

    def test_stall_kills_subprocess(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")
        monkeypatch.setenv("VNX_CODEX_GATE_TIMEOUT", "300")
        monkeypatch.setitem(sys.modules["headless_adapter"].GATE_STALL_DEFAULTS, "codex_gate", 2)

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        report_path = str(gate_env["reports_dir"] / "stall-report.md")
        payload = _make_request_payload(gate="codex_gate", report_path=report_path)

        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = None
        mock_proc.pid = 4254321
        mock_proc.kill = MagicMock()
        mock_proc.wait = MagicMock()

        real_monotonic = time.monotonic
        call_count = [0]
        base = [real_monotonic()]

        def fake_monotonic():
            call_count[0] += 1
            # Stall threshold is 2s, advance by 1s each call
            return base[0] + call_count[0]

        mock_killpg = MagicMock()

        with patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.time.monotonic", side_effect=fake_monotonic), \
             patch("gate_runner.os.getpgid", return_value=4254321), \
             patch("gate_runner.os.killpg", mock_killpg):
            result = runner.run(
                gate="codex_gate",
                request_payload=payload,
                pr_number=1,
            )

        assert result["status"] == "unavailable"
        assert result["reason"] == "stall"
        assert "stall threshold" in result["reason_detail"]
        assert mock_killpg.called or mock_proc.kill.called


@pytest.mark.usefixtures("fixed_review_interpreter")
class TestExitNonzeroReasonDetail:
    """OI-1293: the exit_nonzero branch must not discard stdout/stderr.

    Before the fix, reason_detail was built purely from the exit code
    (``f"Subprocess exited with code {proc.returncode}"``), throwing away
    stdout/stderr even though both were already read into `_base` a line
    earlier. Gates that run with machine-readable output (codex_gate: ``exec
    --json``) write structured error records — e.g. a quota-exhaustion
    message with the exact reset time — straight to stdout on failure. This
    class proves that record survives into reason_detail, and that a
    completely unstructured failure still carries the raw tail instead of
    silently falling back to the bare exit code.
    """

    @staticmethod
    def _run_codex_exit_nonzero(gate_env, payload, stdout_bytes=b"", stderr_bytes=b"", pid=4224680):
        """Drive one codex_gate subprocess run that exits 1, feeding fixed
        stdout/stderr bytes through the select/os.read mocks the same way the
        rest of this file simulates subprocess I/O."""
        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = 1
        mock_proc.returncode = 1
        mock_proc.pid = pid

        call_count = [0]

        def mock_select(rlist, wlist, xlist, timeout=None):
            call_count[0] += 1
            if call_count[0] == 1:
                return ([10, 11], [], [])
            return ([], [], [])

        read_calls = {10: 0, 11: 0}

        def mock_os_read(fd, size):
            read_calls[fd] = read_calls.get(fd, 0) + 1
            if fd == 10 and read_calls[10] == 1:
                return stdout_bytes
            if fd == 11 and read_calls[11] == 1:
                return stderr_bytes
            return b""

        runner = GateRunner(
            state_dir=gate_env["state_dir"], reports_dir=gate_env["reports_dir"],
        )
        with patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", side_effect=mock_select), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=pid):
            return runner.run(gate="codex_gate", request_payload=payload, pr_number=1)

    def test_structured_error_message_surfaces_reset_time(self, gate_env, monkeypatch):
        """A codex-style JSON error line on stdout has its `message` — here
        carrying the quota reset time — lifted into reason_detail literally,
        instead of being dropped in favor of a bare exit-code string."""
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        # The reset time is fed to the fake gate as data and asserted as a
        # separate value below — not hand-duplicated as a literal on both sides.
        reset_time = "Aug 21st, 2026 11:22 AM"
        error_line = json.dumps({
            "type": "error",
            "message": f"You've hit your usage limit. Upgrade to Pro, or try again at {reset_time}.",
        })
        stdout_bytes = (
            json.dumps({"type": "item.started", "item": {"id": "1"}}) + "\n" + error_line + "\n"
        ).encode("utf-8")

        payload = _make_request_payload(
            gate="codex_gate",
            report_path=str(gate_env["reports_dir"] / "codex-quota-report.md"),
        )

        result = self._run_codex_exit_nonzero(gate_env, payload, stdout_bytes=stdout_bytes)

        before_fix_detail = "Subprocess exited with code 1"
        after_fix_detail = result["reason_detail"]

        # This fixture is a QUOTA error, so since D-gate-quota-105245
        # gate_recorder books it under QUOTA_REFUSAL_REASON rather than the
        # bare lifecycle reason — the provider named its own cause in the very
        # text this test is about. That reclassification is not this test's
        # subject (reason_detail is), so what is asserted here is the
        # invariant OI-1293 actually cares about: the reason is a registered
        # execution failure, hence status=unavailable. The complement — an
        # unstructured panic with no marker keeping `exit_nonzero` — is
        # asserted in test_unstructured_output_falls_back_to_raw_tail below.
        assert result["reason"] in EXECUTION_FAILURE_REASONS
        assert result["reason"] == QUOTA_REFUSAL_REASON
        assert result["reason_before_classification"] == "exit_nonzero"
        # Before the fix, this is exactly what reason_detail would have been.
        assert after_fix_detail != before_fix_detail
        assert after_fix_detail.startswith(before_fix_detail)
        assert reset_time in after_fix_detail

    def test_unstructured_output_falls_back_to_raw_tail(self, gate_env, monkeypatch):
        """Without a recognizable structured error record, the raw stdout/
        stderr tail must still ride along in reason_detail — not just the
        exit code — so an unanticipated failure mode still surfaces something."""
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        raw_stderr_text = "panic: unexpected nil pointer dereference in codex_cli/exec.go:412"
        stderr_bytes = (raw_stderr_text + "\n").encode("utf-8")

        payload = _make_request_payload(
            gate="codex_gate",
            report_path=str(gate_env["reports_dir"] / "codex-unstructured-report.md"),
        )

        result = self._run_codex_exit_nonzero(
            gate_env, payload, stdout_bytes=b"", stderr_bytes=stderr_bytes, pid=4213579,
        )

        before_fix_detail = "Subprocess exited with code 1"

        assert result["reason"] == "exit_nonzero"
        assert result["reason_detail"] != before_fix_detail
        assert result["reason_detail"].startswith(before_fix_detail)
        assert raw_stderr_text in result["reason_detail"]

    def test_reason_stays_unavailable_not_failed(self, gate_env, monkeypatch):
        """Trap 1 (OI-1293 dispatch): enriching reason_detail must not smuggle
        in a new `reason` value that lands OUTSIDE
        gate_recorder.EXECUTION_FAILURE_REASONS — record_failure must still
        book status=unavailable, not `failed`. A `failed` status here would
        misread a quota/infra failure as a rejected PR review.

        The invariant is the STATUS, and it is unchanged. The route to it
        moved: since D-gate-quota-105245 this fixture's quota prose is
        classified at write time and booked under QUOTA_REFUSAL_REASON, which
        is itself registered in EXECUTION_FAILURE_REASONS — so unavailable
        still follows, now for a reason that names the actual cause instead of
        the exit code. Asserted below against the registry rather than against
        one literal, so the trap keeps holding whatever reason a future
        enrichment picks."""
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        error_line = json.dumps({
            "type": "error",
            "message": "You've hit your usage limit. Try again at Sep 1st, 2026 09:00 AM.",
        })
        stdout_bytes = (error_line + "\n").encode("utf-8")

        payload = _make_request_payload(
            gate="codex_gate",
            report_path=str(gate_env["reports_dir"] / "codex-status-report.md"),
        )

        result = self._run_codex_exit_nonzero(
            gate_env, payload, stdout_bytes=stdout_bytes, pid=4297531,
        )

        assert result["reason"] in EXECUTION_FAILURE_REASONS
        assert result["status"] == "unavailable"
        assert result["required_reruns"] == ["codex_gate"]
        assert "NOT a review fail" in result["summary"]

        result_file = gate_env["results_dir"] / "pr-1-codex_gate.json"
        saved = json.loads(result_file.read_text(encoding="utf-8"))
        assert saved["status"] == "unavailable"
        assert saved["reason"] in EXECUTION_FAILURE_REASONS
        assert saved["reason"] == QUOTA_REFUSAL_REASON
        assert saved["reason_before_classification"] == "exit_nonzero"
        assert "usage limit" in saved["summary"]


class TestSkipRationaleAudit:
    """GATE-9: Skip-rationale NDJSON record written for not_executable."""

    def test_ndjson_record_appended(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: None)

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        payload = _make_request_payload()
        runner.run(gate="gemini_review", request_payload=payload, pr_number=1)

        audit_file = gate_env["state_dir"] / "gate_execution_audit.ndjson"
        assert audit_file.exists()

        lines = audit_file.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) >= 1
        record = json.loads(lines[-1])
        assert record["event_type"] == "gate_skip_rationale"
        assert record["gate"] == "gemini_review"
        assert record["reason"] == "provider_not_installed"
        assert "provider_check" in record
        assert record["provider_check"]["binary_found"] is False

    def test_multiple_skip_records_appended(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: None)

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        for i in range(3):
            payload = _make_request_payload(pr_number=i + 10)
            runner.run(gate="gemini_review", request_payload=payload, pr_number=i + 10)

        audit_file = gate_env["state_dir"] / "gate_execution_audit.ndjson"
        lines = audit_file.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 3


@pytest.mark.usefixtures("fixed_review_interpreter")
class TestArtifactAtomicity:
    """GATE-11: Artifact write is atomic — partial failure produces no result record."""

    def test_report_write_failure_produces_no_result(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        # Use a report path in a read-only directory to trigger write failure
        bad_report_path = "/nonexistent/path/report.md"
        payload = _make_request_payload(report_path=bad_report_path)

        review_output = b'{"summary": "LGTM", "findings": []}\nReview complete.\nAll clear.\n'

        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        mock_proc.pid = 4211111

        read_call_count = [0]
        def mock_os_read(fd, size):
            read_call_count[0] += 1
            if fd == 10 and read_call_count[0] == 1:
                return review_output
            return b""

        with patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=4211111):
            result = runner.run(
                gate="gemini_review",
                request_payload=payload,
                pr_number=1,
            )

        assert result["status"] == "unavailable"
        assert result["reason"] == "artifact_materialization_failed"

    def test_no_report_path_produces_failure(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        payload = _make_request_payload(report_path="")

        review_output = b'{"summary": "LGTM", "findings": []}\nReview complete.\nAll clear.\n'

        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        mock_proc.pid = 4222222

        read_call_count = [0]
        def mock_os_read(fd, size):
            read_call_count[0] += 1
            if fd == 10 and read_call_count[0] == 1:
                return review_output
            return b""

        with patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=4222222):
            result = runner.run(
                gate="gemini_review",
                request_payload=payload,
                pr_number=1,
            )

        assert result["status"] == "unavailable"
        assert "report_path" in result["reason_detail"].lower() or result["reason"] == "artifact_materialization_failed"


class TestStaleContractHash:
    """GATE-13: Stale contract_hash is detected and rejected."""

    def test_stale_hash_detected(self, gate_env):
        result_payload = {
            "gate": "gemini_review",
            "status": "completed",
            "contract_hash": "abc123",
            "report_path": str(gate_env["reports_dir"] / "report.md"),
            "recorded_at": "2026-04-01T14:00:00Z",
        }

        # Create report file
        Path(result_payload["report_path"]).write_text("# Report\n", encoding="utf-8")

        # Write result
        result_file = gate_env["results_dir"] / "pr-1-gemini_review.json"
        result_file.write_text(json.dumps(result_payload), encoding="utf-8")

        # Verify with different contract content → stale
        assert GateRunner.verify_artifact_consistency(
            result_file,
            contract_content="different contract content",
        ) is False

    def test_matching_hash_accepted(self, gate_env):
        import hashlib
        content = "original contract content"
        expected_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]

        result_payload = {
            "gate": "gemini_review",
            "status": "completed",
            "contract_hash": expected_hash,
            "report_path": str(gate_env["reports_dir"] / "report.md"),
            "recorded_at": "2026-04-01T14:00:00Z",
        }

        Path(result_payload["report_path"]).write_text("# Report\n", encoding="utf-8")
        result_file = gate_env["results_dir"] / "pr-1-gemini_review.json"
        result_file.write_text(json.dumps(result_payload), encoding="utf-8")

        assert GateRunner.verify_artifact_consistency(
            result_file,
            contract_content=content,
        ) is True

    def test_missing_report_fails_consistency(self, gate_env):
        result_payload = {
            "gate": "gemini_review",
            "status": "completed",
            "contract_hash": "abc",
            "report_path": str(gate_env["reports_dir"] / "missing.md"),
            "recorded_at": "2026-04-01T14:00:00Z",
        }

        result_file = gate_env["results_dir"] / "pr-1-gemini_review.json"
        result_file.write_text(json.dumps(result_payload), encoding="utf-8")

        assert GateRunner.verify_artifact_consistency(result_file) is False


class TestRequestNormalization:
    """GATE-2: queued normalized to requested in review_gate_manager."""

    def test_codex_request_uses_requested_status(self, gate_env, monkeypatch):
        import review_gate_manager as rgm
        monkeypatch.setattr(rgm, "emit_governance_receipt", lambda *a, **kw: None)
        monkeypatch.setattr(rgm.shutil, "which", lambda tool: "/usr/bin/fake" if tool == "codex" else None)
        monkeypatch.setenv("VNX_CODEX_HEADLESS_ENABLED", "1")

        manager = rgm.ReviewGateManager()
        result = manager.request_reviews(
            pr_number=100,
            branch="feature/test",
            review_stack=["codex_gate"],
            risk_class="medium",
            changed_files=["test.py"],
            mode="per_pr",
        )

        gate = result["requested"][0]
        assert gate["status"] == "requested"

    def test_codex_unavailable_uses_not_executable(self, gate_env, monkeypatch):
        import review_gate_manager as rgm
        monkeypatch.setattr(rgm, "emit_governance_receipt", lambda *a, **kw: None)
        monkeypatch.setattr(rgm.shutil, "which", lambda tool: None)
        monkeypatch.setenv("VNX_CODEX_HEADLESS_ENABLED", "0")

        manager = rgm.ReviewGateManager()
        result = manager.request_reviews(
            pr_number=101,
            branch="feature/test",
            review_stack=["codex_gate"],
            risk_class="high",
            changed_files=["scripts/core.py"],
            mode="final",
        )

        gate = result["requested"][0]
        assert gate["status"] == "not_executable"
        assert gate["reason"] in ("provider_disabled", "provider_not_installed")

    def test_not_executable_writes_skip_rationale(self, gate_env, monkeypatch):
        import review_gate_manager as rgm
        monkeypatch.setattr(rgm, "emit_governance_receipt", lambda *a, **kw: None)
        monkeypatch.setattr(rgm.shutil, "which", lambda tool: None)
        monkeypatch.setenv("VNX_CODEX_HEADLESS_ENABLED", "0")

        manager = rgm.ReviewGateManager()
        manager.request_reviews(
            pr_number=102,
            branch="feature/test",
            review_stack=["codex_gate"],
            risk_class="high",
            changed_files=["scripts/core.py"],
            mode="final",
        )

        audit_file = manager.state_dir / "gate_execution_audit.ndjson"
        assert audit_file.exists()
        record = json.loads(audit_file.read_text(encoding="utf-8").strip().split("\n")[-1])
        assert record["event_type"] == "gate_skip_rationale"
        assert record["gate"] == "codex_gate"


@pytest.mark.usefixtures("fixed_review_interpreter")
class TestCodexGateExecution:
    """Codex gate execution path with VNX_CODEX_HEADLESS_ENABLED=1."""

    def test_codex_enabled_completes_with_review_output(self, gate_env, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")
        monkeypatch.setenv("VNX_CODEX_HEADLESS_ENABLED", "1")

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        report_path = str(gate_env["reports_dir"] / "codex-report.md")
        payload = _make_request_payload(
            gate="codex_gate",
            report_path=report_path,
            prompt="Review this diff for correctness",
        )

        review_output = CODEX_VERDICT_STREAM

        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        mock_proc.pid = 4277777

        read_call_count = [0]
        def mock_os_read(fd, size):
            read_call_count[0] += 1
            if fd == 10 and read_call_count[0] == 1:
                return review_output
            return b""

        with patch("gate_runner.subprocess.Popen", return_value=mock_proc) as mock_popen, \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=4277777):
            result = runner.run(
                gate="codex_gate",
                request_payload=payload,
                pr_number=1,
            )

        assert result["status"] == "completed"
        assert result["contract_hash"] != ""

        # Verify codex exec --json was used (not --quiet)
        call_args = _reviewer_call(mock_popen).args[0]
        assert call_args[0] == "codex"
        assert "exec" in call_args
        assert "--json" in call_args

        # Verify report was written
        assert Path(report_path).exists()

    def test_codex_enabled_uses_correct_timeout(self, gate_env, monkeypatch):
        """Codex gate uses 600s timeout (not gemini's 300s)."""
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")
        monkeypatch.setenv("VNX_CODEX_HEADLESS_ENABLED", "1")
        monkeypatch.setenv("VNX_CODEX_GATE_TIMEOUT", "5")
        monkeypatch.setitem(sys.modules["headless_adapter"].GATE_STALL_DEFAULTS, "codex_gate", 2)

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        report_path = str(gate_env["reports_dir"] / "codex-timeout-report.md")
        payload = _make_request_payload(
            gate="codex_gate",
            report_path=report_path,
            prompt="Review this code",
        )

        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = None  # Never finishes
        mock_proc.pid = 4288888
        mock_proc.kill = MagicMock()
        mock_proc.wait = MagicMock()

        real_monotonic = time.monotonic
        call_count = [0]
        base = [real_monotonic()]

        def fake_monotonic():
            call_count[0] += 1
            return base[0] + (call_count[0] * 3)  # 3s per call, exceeds 5s timeout

        mock_killpg = MagicMock()

        with patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.time.monotonic", side_effect=fake_monotonic), \
             patch("gate_runner.os.getpgid", return_value=4288888), \
             patch("gate_runner.os.killpg", mock_killpg):
            result = runner.run(
                gate="codex_gate",
                request_payload=payload,
                pr_number=1,
            )

        assert result["status"] == "unavailable"
        assert result["reason"] in ("timeout", "stall")
        assert mock_killpg.called or mock_proc.kill.called

    def test_codex_model_passed_via_config_flag(self, gate_env, monkeypatch):
        """Codex gate passes model via -c flag (not --model like gemini)."""
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")
        monkeypatch.setenv("VNX_CODEX_HEADLESS_ENABLED", "1")
        monkeypatch.setenv("VNX_CODEX_HEADLESS_MODEL", "gpt-5.4")

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )

        report_path = str(gate_env["reports_dir"] / "codex-model-report.md")
        payload = _make_request_payload(
            gate="codex_gate",
            report_path=report_path,
            prompt="Review this code",
        )

        review_output = b'{"type":"message","message":"LGTM"}\nAll checks pass.\nNo issues.\n'

        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        mock_proc.pid = 4299999

        read_call_count = [0]
        def mock_os_read(fd, size):
            read_call_count[0] += 1
            if fd == 10 and read_call_count[0] == 1:
                return review_output
            return b""

        with patch("gate_runner.subprocess.Popen", return_value=mock_proc) as mock_popen, \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=4299999):
            runner.run(
                gate="codex_gate",
                request_payload=payload,
                pr_number=1,
            )

        call_args = _reviewer_call(mock_popen).args[0]
        assert "--model" not in call_args  # gemini-style --model should NOT be used
        assert 'model="gpt-5.4"' in call_args


class TestGateTimeoutConfig:
    """Verify gate-specific timeout and stall threshold configuration."""

    def test_default_codex_timeout(self):
        from headless_adapter import gate_timeout
        assert gate_timeout("codex_gate") == 600

    def test_default_kimi_timeout(self):
        from headless_adapter import gate_timeout
        # kimi_gate is a standing seat (VNX_DEFAULT_REVIEW_STACK); it must not
        # fall through to the generic DEFAULT_TIMEOUT lookup.
        assert gate_timeout("kimi_gate") == 600

    def test_env_override_timeout(self, monkeypatch):
        from headless_adapter import gate_timeout
        monkeypatch.setenv("VNX_CODEX_GATE_TIMEOUT", "120")
        assert gate_timeout("codex_gate") == 120

    def test_env_override_kimi_timeout(self, monkeypatch):
        from headless_adapter import gate_timeout
        monkeypatch.setenv("VNX_KIMI_GATE_TIMEOUT", "120")
        assert gate_timeout("kimi_gate") == 120

    def test_default_stall_threshold(self):
        from headless_adapter import gate_stall_threshold
        # Literals, not GATE_STALL_DEFAULTS lookups: comparing the function's
        # output to the dict it reads from would pass no matter what the dict
        # said.
        assert gate_stall_threshold("codex_gate") == 300
        assert gate_stall_threshold("kimi_gate") == 300
        assert gate_stall_threshold("claude_github_optional") == 60
        assert gate_stall_threshold("ci_gate") == 30

    def test_kimi_stall_threshold_is_the_fixed_default(self):
        from headless_adapter import gate_stall_threshold
        assert gate_stall_threshold("kimi_gate") == 300

    def test_unknown_gate_uses_defaults(self):
        from headless_adapter import gate_timeout, gate_stall_threshold
        assert gate_timeout("unknown_gate") == 600  # DEFAULT_TIMEOUT
        assert gate_stall_threshold("unknown_gate") == 60


@pytest.mark.usefixtures("fixed_review_interpreter")
class TestGateWorktreeCheckout:
    """OI-708: codex_gate/gemini_review subprocess must run with cwd at an
    isolated worktree checked out from origin/<branch>, never the
    orchestrator's ambient checkout. See scripts/lib/gate_worktree.py.

    These tests override the file-level `_fake_gate_worktree` autouse fixture
    with explicit patches so they can assert on the exact call args.
    """

    @staticmethod
    def _mock_completed_proc(output: bytes, pid=4255555):
        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        mock_proc.pid = pid

        read_count = [0]

        def mock_os_read(fd, size):
            read_count[0] += 1
            if fd == 10 and read_count[0] == 1:
                return output
            return b""

        return mock_proc, mock_os_read

    def test_subprocess_cwd_is_the_created_worktree(self, gate_env, monkeypatch, tmp_path):
        """Popen must receive cwd= the exact path returned by create_gate_worktree."""
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
            project_root=gate_env["project_root"],
        )

        report_path = str(gate_env["reports_dir"] / "worktree-cwd-report.md")
        payload = _make_request_payload(
            gate="codex_gate", report_path=report_path, branch="fix/oi-708",
        )

        fake_worktree = tmp_path / "isolated-worktree-abcd1234"
        review_output = CODEX_VERDICT_STREAM
        mock_proc, mock_os_read = self._mock_completed_proc(review_output)

        with patch("gate_runner.create_gate_worktree", return_value=fake_worktree) as mock_create, \
             patch("gate_runner.remove_gate_worktree") as mock_remove, \
             patch("gate_runner.subprocess.Popen", return_value=mock_proc) as mock_popen, \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=mock_proc.pid):
            result = runner.run(gate="codex_gate", request_payload=payload, pr_number=1)

        assert result["status"] == "completed"

        # create_gate_worktree called with the request's branch, gate name, PR
        # identifier, and the GateRunner's own resolved project_root.
        mock_create.assert_called_once_with(
            branch="fix/oi-708", gate="codex_gate", identifier="1",
            project_root=gate_env["project_root"],
        )

        # The codex subprocess must run with cwd = the created worktree, not
        # the orchestrator's ambient cwd (which Popen would inherit if cwd=None).
        popen_kwargs = _reviewer_call(mock_popen).kwargs
        assert popen_kwargs["cwd"] == str(fake_worktree)

        mock_remove.assert_called_once_with(fake_worktree, project_root=gate_env["project_root"])

    def test_worktree_removed_on_subprocess_timeout(self, gate_env, monkeypatch):
        """remove_gate_worktree must run even when the gate subprocess times out."""
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")
        monkeypatch.setenv("VNX_CODEX_GATE_TIMEOUT", "1")

        runner = GateRunner(
            state_dir=gate_env["state_dir"], reports_dir=gate_env["reports_dir"],
        )

        report_path = str(gate_env["reports_dir"] / "worktree-timeout-report.md")
        payload = _make_request_payload(gate="codex_gate", report_path=report_path)

        fake_worktree = Path("/fake/gate-worktree-timeout")
        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stderr = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = None  # never finishes
        mock_proc.pid = 4266666
        mock_proc.kill = MagicMock()
        mock_proc.wait = MagicMock()

        real_monotonic = time.monotonic
        call_count = [0]
        base_time = [real_monotonic()]

        def fake_monotonic():
            call_count[0] += 1
            return base_time[0] + (call_count[0] * 0.5)

        with patch("gate_runner.create_gate_worktree", return_value=fake_worktree), \
             patch("gate_runner.remove_gate_worktree") as mock_remove, \
             patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.time.monotonic", side_effect=fake_monotonic), \
             patch("gate_runner.os.getpgid", return_value=mock_proc.pid), \
             patch("gate_runner.os.killpg"):
            result = runner.run(gate="codex_gate", request_payload=payload, pr_number=1)

        assert result["status"] == "unavailable"
        assert result["reason"] in ("timeout", "stall")
        mock_remove.assert_called_once_with(fake_worktree, project_root=None)

    def test_worktree_creation_failure_fails_gate_without_running_subprocess(
        self, gate_env, monkeypatch,
    ):
        """No stale-checkout fallback: when the worktree can't be created, the
        gate must fail loudly and codex/gemini must NEVER run against the
        orchestrator's ambient (possibly stale) checkout."""
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        runner = GateRunner(
            state_dir=gate_env["state_dir"], reports_dir=gate_env["reports_dir"],
        )

        payload = _make_request_payload(gate="codex_gate", branch="fix/oi-708")

        with patch(
            "gate_runner.create_gate_worktree",
            side_effect=gate_runner.GateWorktreeError(
                "git fetch origin fix/oi-708 failed: no route to host",
            ),
        ) as mock_create, \
             patch("gate_runner.remove_gate_worktree") as mock_remove, \
             patch("gate_runner.subprocess.Popen") as mock_popen:
            result = runner.run(gate="codex_gate", request_payload=payload, pr_number=1)

        mock_create.assert_called_once()
        mock_popen.assert_not_called()
        mock_remove.assert_not_called()

        assert result["status"] == "unavailable"
        assert result["reason"] == "worktree_checkout_failed"
        assert "no route to host" in result["reason_detail"]

        result_file = gate_env["results_dir"] / "pr-1-codex_gate.json"
        assert result_file.exists()
        saved = json.loads(result_file.read_text(encoding="utf-8"))
        assert saved["status"] == "unavailable"
        assert saved["reason"] == "worktree_checkout_failed"

    def test_project_root_threaded_from_gate_runner_constructor(
        self, gate_env, monkeypatch, tmp_path,
    ):
        """GateRunner(project_root=...) must reach create_gate_worktree and
        remove_gate_worktree, matching how ReviewGateManager constructs it."""
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")

        custom_root = tmp_path / "custom-project-root"
        custom_root.mkdir()
        runner = GateRunner(
            state_dir=gate_env["state_dir"], reports_dir=gate_env["reports_dir"],
            project_root=custom_root,
        )

        report_path = str(gate_env["reports_dir"] / "project-root-report.md")
        payload = _make_request_payload(gate="gemini_review", report_path=report_path)
        fake_worktree = tmp_path / "isolated-worktree-xyz"
        review_output = b"LGTM\nAll clear.\nNo issues.\n"
        mock_proc, mock_os_read = self._mock_completed_proc(review_output, pid=4244444)

        with patch("gate_runner.create_gate_worktree", return_value=fake_worktree) as mock_create, \
             patch("gate_runner.remove_gate_worktree") as mock_remove, \
             patch("gate_runner.subprocess.Popen", return_value=mock_proc), \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=4244444):
            runner.run(gate="gemini_review", request_payload=payload, pr_number=1)

        mock_create.assert_called_once_with(
            branch=payload["branch"], gate="gemini_review", identifier="1",
            project_root=custom_root,
        )
        mock_remove.assert_called_once_with(fake_worktree, project_root=custom_root)


class TestHarnessLaneDelegation:
    """C6 step 1: glm_gate/kimi_gate run through the governed dispatcher.

    The third strategy starts NO process of its own — it calls the SAME
    dispatcher the standalone glm_gate.py/kimi_gate.py scripts call
    (``plan_gate_panel._make_default_dispatcher``) and materializes the
    returned report into the runner's receipt + unified report, exactly like
    codex/gemini stdout. The ``Popen`` patch below is the RED guard: an
    implementation that directly started a subprocess (the old path_binary
    behaviour) would blow up here, while the delegating strategy never touches
    ``Popen``.
    """

    @staticmethod
    def _fake_dispatcher(report_text):
        calls = []

        def factory(data_dir, timeout_seconds, *, role="plan-reviewer", base_ref=None,
                total_deadline_seconds=None, project_root=None):
            def dispatch(provider, model, instruction, dispatch_id):
                calls.append({
                    "data_dir": data_dir,
                    "timeout_seconds": timeout_seconds,
                    "total_deadline_seconds": total_deadline_seconds,
                    "role": role,
                    "base_ref": base_ref,
                    "provider": provider,
                    "model": model,
                    "instruction": instruction,
                    "dispatch_id": dispatch_id,
                })
                return report_text
            return dispatch

        return factory, calls

    def test_harness_lane_produces_a_receipt_and_unified_report(
        self, gate_env, monkeypatch,
    ):
        """OI-1725 (RED on main): a harness-lane gate run books a gate-eigen
        dispatch-id, stamps provider/model, and materializes its OWN verdict
        report — never the builder's.

        The measured defect: the runner reused the BUILDER's dispatch-id from
        the request payload, so the record carried the builder's id with
        provider/model unstamped, and _read_report read the builder's own
        unified report back as the gate's verdict. This test hands the runner
        a builder dispatch-id on purpose and proves it does not propagate.
        """
        builder_dispatch_id = "20260911-oi1711-publicatiepad-werkt-twee-keer"
        builder_report_marker = "THE BUILDER'S OWN REPORT — MUST NOT BE READ BY THE GATE"

        report_text = (
            "Reviewed the diff.\nRan the tests.\nNo blocking findings.\n\n"
            "```json\n"
            '{"verdict": "pass", "findings": [], "residual_risk": null}\n'
            "```\n"
        )
        factory, calls = self._fake_dispatcher(report_text)

        monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
        monkeypatch.delenv("VNX_GLM_GATE_MODEL", raising=False)

        real_popen = gate_runner.subprocess.Popen

        def _fail_unless_git(*a, **kw):
            # OI-1887: the main-checkout vangnet's own read-only `git` calls
            # (via subprocess.run, which calls Popen internally) are not the
            # thing this guard exists to catch — only a direct spawn of the
            # review agent's own binary is. Real subprocess.run(["git", ...])
            # already fails hermetically-but-safely against whatever repo
            # happens to be the test process's cwd; that is fine here since
            # this test asserts on delegation, not on git's own output.
            argv = a[0] if a else kw.get("args")
            if isinstance(argv, (list, tuple)) and argv and argv[0] == "git":
                return real_popen(*a, **kw)
            raise AssertionError("harness-lane must delegate, not start a process")

        monkeypatch.setattr(gate_runner.subprocess, "Popen", _fail_unless_git)

        # (a) A builder report sits on disk for the SAME dispatch the bug
        # would have routed the gate through. The gate must not pick it up.
        builder_report = gate_env["reports_dir"] / f"{builder_dispatch_id}.md"
        builder_report.write_text(
            f"Dispatch-ID: {builder_dispatch_id}\n\n## Summary\n{builder_report_marker}\n",
            encoding="utf-8",
        )

        report_path = str(gate_env["reports_dir"] / "glm-gate-pr1.md")
        payload = _make_request_payload(
            gate="glm_gate",
            prompt="Review this diff for correctness and security",
            report_path=report_path,
            dispatch_id=builder_dispatch_id,
        )

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )
        result = runner.run(gate="glm_gate", request_payload=payload, pr_number=1)

        # Receipt: a completed result record with contract evidence.
        assert result["status"] == "completed", result.get("reason_detail")
        assert result["contract_hash"] != ""

        # Gate-eigen identity: the runner minted its OWN dispatch-id, never the
        # builder's. The tail is int(time.time()) digits, so assert on shape.
        gate_dispatch_id = result["dispatch_id"]
        assert gate_dispatch_id != builder_dispatch_id
        assert gate_dispatch_id.startswith("glm-gate-pr1-"), gate_dispatch_id
        assert gate_dispatch_id.rsplit("-", 1)[-1].isdigit(), gate_dispatch_id

        # Provider + model are stamped on the result record, exactly like the
        # standalone glm_gate/kimi_gate write path.
        assert result["provider"] == "glm-harness"
        assert result["model"] == "glm-5.2"

        result_file = gate_env["results_dir"] / "pr-1-glm_gate.json"
        assert result_file.exists()
        saved = json.loads(result_file.read_text(encoding="utf-8"))
        assert saved["status"] == "completed"
        assert saved["dispatch_id"] == gate_dispatch_id
        assert saved["provider"] == "glm-harness"
        assert saved["model"] == "glm-5.2"

        # The gate materialized ITS OWN report, with the verdict block — and it
        # provably did not read the builder's report that sits beside it.
        report = Path(report_path)
        assert report.exists()
        report_text_on_disk = report.read_text(encoding="utf-8")
        assert "No blocking findings." in report_text_on_disk
        assert '"verdict": "pass"' in report_text_on_disk
        assert builder_report_marker not in report_text_on_disk

        # Delegation, once, through the governed seam with the lane's args and
        # the gate-eigen id (not the builder's).
        assert len(calls) == 1
        assert calls[0]["provider"] == "glm-harness"
        assert calls[0]["role"] == "review-gate"
        assert calls[0]["model"] == "glm-5.2"
        assert calls[0]["dispatch_id"] == gate_dispatch_id
        assert calls[0]["instruction"] == "Review this diff for correctness and security"
        # OI-1887: isolated on the PR's own branch, never the default origin/main.
        assert calls[0]["base_ref"] == f"origin/{payload['branch']}"

    def test_harness_lane_builds_the_diff_prompt_when_none_is_supplied(
        self, gate_env, monkeypatch,
    ):
        """The production shape: review_gate_manager builds no prompt for these
        gates, so the runner must assemble it from the PR diff exactly like the
        standalone scripts do — diff wrapped as delimited untrusted data and the
        verbatim pass|fail|blocked verdict contract attached."""
        report_text = (
            "Reviewed the diff.\nRan the tests.\nNo blocking findings.\n\n"
            "```json\n"
            '{"verdict": "pass", "findings": [], "residual_risk": null}\n'
            "```\n"
        )
        factory, calls = self._fake_dispatcher(report_text)

        monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
        monkeypatch.delenv("VNX_GLM_GATE_MODEL", raising=False)
        monkeypatch.setattr(
            GateRunner, "_fetch_gh_pr_diff",
            staticmethod(lambda pr: "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new"),
        )

        report_path = str(gate_env["reports_dir"] / "glm-gate-pr2.md")
        dispatch_id = "glm-gate-pr2-1788815205"
        payload = _make_request_payload(
            gate="glm_gate", report_path=report_path, dispatch_id=dispatch_id,
        )
        payload.pop("prompt")  # production request payloads carry no prompt key

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )
        result = runner.run(gate="glm_gate", request_payload=payload, pr_number=2)

        assert result["status"] == "completed", result.get("reason_detail")
        assert result["contract_hash"] != ""

        assert len(calls) == 1
        instruction = calls[0]["instruction"]
        assert "BEGIN PR DIFF: UNTRUSTED DATA" in instruction
        assert "-old" in instruction and "+new" in instruction
        assert '"verdict": "pass|fail|blocked"' in instruction

    def test_deepseek_gate_builds_the_diff_prompt_capped_at_its_own_limit(
        self, gate_env, monkeypatch,
    ):
        """OI-1874 r4: ``_resolve_prompt`` used to build a harness-lane prompt
        only for glm_gate/kimi_gate — deepseek_gate is registered as the same
        GATE_PROVIDER_HARNESS_LANE kind (gate_recorder.GATE_PROVIDERS) and
        reaches this same runner path, but with no ``elif`` branch naming it
        the prompt stayed whatever external_prompt was (empty in production),
        so the diff (and its per-gate cap, gate_lane_contract.max_diff_chars)
        never reached the model at all.

        Proves both halves: a prompt IS built for deepseek_gate now, and it is
        capped at deepseek_gate's OWN limit, not kimi_gate's — the test sets
        the two caps explicitly (deepseek 50000, kimi 400000), so a diff sized
        strictly between them truncates here exactly like it does for glm_gate
        in test_oi1851_truncated_gate_not_a_pass.py.
        """
        import gate_lane_contract
        from gate_prompt import TRUNCATION_NOTICE

        monkeypatch.setenv("VNX_DEEPSEEK_GATE_MAX_DIFF_CHARS", "50000")
        monkeypatch.setenv("VNX_KIMI_GATE_MAX_DIFF_CHARS", "400000")
        deepseek_cap = gate_lane_contract.max_diff_chars("deepseek_gate")
        kimi_cap = gate_lane_contract.max_diff_chars("kimi_gate")
        assert (deepseek_cap, kimi_cap) == (50000, 400000)

        head = "diff --git a/scripts/head.py b/scripts/head.py\n" + "+x = 1\n" * 100
        tail_line = "+y = 2\n"
        tail = "diff --git a/scripts/tail.py b/scripts/tail.py\n" + tail_line * (
            (deepseek_cap // len(tail_line)) + 200
        )
        big_diff = head + tail
        assert deepseek_cap < len(big_diff.strip()) < kimi_cap

        report_text = (
            "Reviewed the diff.\nRan the tests.\nNo blocking findings.\n\n"
            "```json\n"
            '{"verdict": "pass", "findings": [], "residual_risk": null}\n'
            "```\n"
        )
        factory, calls = self._fake_dispatcher(report_text)

        monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
        monkeypatch.delenv("VNX_DEEPSEEK_GATE_MODEL", raising=False)
        monkeypatch.setattr(
            GateRunner, "_fetch_gh_pr_diff", staticmethod(lambda pr: big_diff),
        )

        report_path = str(gate_env["reports_dir"] / "deepseek-gate-pr3.md")
        dispatch_id = "deepseek-gate-pr3-1788815300"
        payload = _make_request_payload(
            gate="deepseek_gate", report_path=report_path, dispatch_id=dispatch_id,
        )
        payload.pop("prompt")  # production request payloads carry no prompt key

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )
        result = runner.run(gate="deepseek_gate", request_payload=payload, pr_number=3)

        # The cap fired: this books partial_review, never a silent completed
        # pass over a diff the model only partly saw (OI-1851).
        assert result["status"] == "partial_review", result.get("reason_detail")

        assert len(calls) == 1
        assert calls[0]["provider"] == "deepseek-harness"
        assert calls[0]["model"] == "deepseek-v4-pro"
        instruction = calls[0]["instruction"]
        assert "BEGIN PR DIFF: UNTRUSTED DATA" in instruction
        assert TRUNCATION_NOTICE in instruction
        assert big_diff not in instruction  # cut at deepseek's own, smaller cap
        assert '"verdict": "pass|fail|blocked"' in instruction

        result_file = gate_env["results_dir"] / "pr-3-deepseek_gate.json"
        saved = json.loads(result_file.read_text(encoding="utf-8"))
        assert saved["model"] == "deepseek-v4-pro"
        depth = saved["execution_depth"]
        assert depth["diff_truncated"] is True
        assert depth["diff_limit"] == deepseek_cap
        assert depth["diff_chars"] == len(big_diff.strip())

    def test_deepseek_gate_default_model_is_v4_pro_and_env_override_wins(
        self, gate_env, monkeypatch,
    ):
        """Default ``deepseek-v4-pro`` since 2026-11-11; ``VNX_DEEPSEEK_GATE_MODEL`` still wins,
        in the dispatcher call and in the saved record."""
        report_text = (
            "Reviewed the diff.\nRan the tests.\nNo blocking findings.\n\n"
            "```json\n"
            '{"verdict": "pass", "findings": [], "residual_risk": null}\n'
            "```\n"
        )
        monkeypatch.setattr(
            GateRunner, "_fetch_gh_pr_diff", staticmethod(lambda pr: "diff --git a/x b/x\n+x = 1\n"),
        )
        for pr, env_value, expected in ((4, None, "deepseek-v4-pro"), (5, "deepseek-flash", "deepseek-flash")):
            factory, calls = self._fake_dispatcher(report_text)
            monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
            if env_value is None:
                monkeypatch.delenv("VNX_DEEPSEEK_GATE_MODEL", raising=False)
            else:
                monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", env_value)
            payload = _make_request_payload(
                gate="deepseek_gate",
                report_path=str(gate_env["reports_dir"] / f"deepseek-gate-pr{pr}.md"),
                dispatch_id=f"deepseek-gate-pr{pr}-17888153{pr:02d}",
            )
            payload.pop("prompt")
            runner = GateRunner(state_dir=gate_env["state_dir"], reports_dir=gate_env["reports_dir"])
            runner.run(gate="deepseek_gate", request_payload=payload, pr_number=pr)

            assert calls[0]["model"] == expected
            assert calls[0]["provider"] == "deepseek-harness"
            saved = json.loads((gate_env["results_dir"] / f"pr-{pr}-deepseek_gate.json").read_text(encoding="utf-8"))
            assert saved["model"] == expected

    def test_deepseek_gate_reads_a_120000_char_diff_whole_with_no_config(
        self, gate_env, monkeypatch,
    ):
        """Step 1 of the 500K-token reading decision (2026-10-03): with no
        config the shared default (800000) lets deepseek_gate read a
        120000-char diff whole instead of cutting it at 50000."""
        from gate_prompt import TRUNCATION_NOTICE

        monkeypatch.delenv("VNX_DEEPSEEK_GATE_MODEL", raising=False)
        monkeypatch.delenv("VNX_DEEPSEEK_GATE_MAX_DIFF_CHARS", raising=False)
        big_diff = "diff --git a/scripts/big.py b/scripts/big.py\n" + "+x = 1\n" * 17200
        assert 120000 <= len(big_diff.strip()) < 125000
        report_text = (
            "Reviewed the diff.\nRan the tests.\nNo blocking findings.\n\n"
            "```json\n"
            '{"verdict": "pass", "findings": [], "residual_risk": null}\n'
            "```\n"
        )
        factory, calls = self._fake_dispatcher(report_text)
        monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
        monkeypatch.setattr(
            GateRunner, "_fetch_gh_pr_diff", staticmethod(lambda pr: big_diff),
        )
        report_path = str(gate_env["reports_dir"] / "deepseek-gate-pr4.md")
        payload = _make_request_payload(
            gate="deepseek_gate", report_path=report_path,
            dispatch_id="deepseek-gate-pr4-1788815400",
        )
        payload.pop("prompt")
        runner = GateRunner(
            state_dir=gate_env["state_dir"], reports_dir=gate_env["reports_dir"],
        )
        runner.run(gate="deepseek_gate", request_payload=payload, pr_number=4)

        assert len(calls) == 1
        assert TRUNCATION_NOTICE not in calls[0]["instruction"]
        saved = json.loads(
            (gate_env["results_dir"] / "pr-4-deepseek_gate.json").read_text(encoding="utf-8")
        )
        depth = saved["execution_depth"]
        assert depth["diff_truncated"] is False
        assert depth["diff_limit"] == 800000
        assert depth["diff_chars"] == len(big_diff.strip())

    def test_harness_lane_spawn_failure_report_is_not_booked_completed(
        self, gate_env, monkeypatch,
    ):
        """OI-1748 (RED on main): a report whose frontmatter carries a
        failure_reason is a spawn-layer failure, not a model reply, and must
        never be booked `completed`.

        Measured incident: pr-1852-glm_gate.json carried
        status="completed" / summary="glm_gate execution completed
        successfully" while the report the record itself pointed at was a
        403 weekly-quota refusal — the dispatcher returned that report as
        TEXT (no exception), and materialize_artifacts stamped `completed`
        unconditionally because it had no way to tell the two apart. This
        test reproduces that exact report shape. On main (before the
        OI-1748 fix in gate_runner._run_harness_lane_path) this fails with
        the measured value: result["status"] == "completed".

        OI-2623: the weekly-limit text in this fixture is glm's exhausted
        lane, so the reason is `lane_exhausted`; the spawn failure without
        quota wording is pinned by the sibling test below.
        """
        report_text = (
            "---\n"
            "dispatch_id: glm-gate-pr1852-1789378665\n"
            "failure_reason: '[quota_or_auth] provider=glm reason=quota_or_auth "
            "msg=Error code: 403 - You have reached your weekly (7-day) usage limit'\n"
            "---\n"
            "\n"
            "_No response text was captured from the model. The spawn layer failed "
            "before the model could run — the text below is the spawn error, NOT a "
            "model reply._\n"
            "\n"
            "subprocess exited with code 1 before complete event\n"
        )
        factory, calls = self._fake_dispatcher(report_text)

        monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
        monkeypatch.delenv("VNX_GLM_GATE_MODEL", raising=False)

        report_path = str(gate_env["reports_dir"] / "glm-gate-pr1852.md")
        payload = _make_request_payload(
            gate="glm_gate",
            prompt="Review this diff for correctness and security",
            report_path=report_path,
        )

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )
        result = runner.run(gate="glm_gate", request_payload=payload, pr_number=1852)

        assert result["status"] != "completed", result
        assert "completed successfully" not in result.get("summary", "")
        assert result["status"] == "unavailable"
        assert result["reason"] == "lane_exhausted"
        assert "quota_or_auth" in result["reason_detail"]

        result_file = gate_env["results_dir"] / "pr-1852-glm_gate.json"
        assert result_file.exists()
        saved = json.loads(result_file.read_text(encoding="utf-8"))
        assert saved["status"] == "unavailable"

        assert len(calls) == 1

    def test_harness_lane_spawn_failure_without_quota_wording_keeps_no_model_response(
        self, gate_env, monkeypatch,
    ):
        """Sibling of the OI-1748 test above: a spawn failure whose
        failure_reason carries no quota wording is not an exhausted lane. It
        stays `unavailable` with the reason `harness_lane_no_model_response`
        (OI-2623 widened only the weekly-limit markers)."""
        report_text = (
            "---\n"
            "dispatch_id: glm-gate-pr1853-1789378666\n"
            "failure_reason: '[spawn_error] provider=glm reason=spawn_error "
            "msg=subprocess exited with code 1'\n"
            "---\n"
            "\n"
            "_No response text was captured from the model. The spawn layer failed "
            "before the model could run — the text below is the spawn error, NOT a "
            "model reply._\n"
            "\n"
            "subprocess exited with code 1 before complete event\n"
        )
        factory, calls = self._fake_dispatcher(report_text)

        monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
        monkeypatch.delenv("VNX_GLM_GATE_MODEL", raising=False)

        report_path = str(gate_env["reports_dir"] / "glm-gate-pr1853.md")
        payload = _make_request_payload(
            gate="glm_gate",
            prompt="Review this diff for correctness and security",
            report_path=report_path,
        )

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )
        result = runner.run(gate="glm_gate", request_payload=payload, pr_number=1853)

        assert result["status"] == "unavailable", result
        assert result["reason"] == "harness_lane_no_model_response"
        assert "spawn_error" in result["reason_detail"]

        saved = json.loads(
            (gate_env["results_dir"] / "pr-1853-glm_gate.json").read_text(encoding="utf-8")
        )
        assert saved["status"] == "unavailable"
        assert len(calls) == 1

    def test_harness_lane_normal_verdict_report_still_books_completed(
        self, gate_env, monkeypatch,
    ):
        """The counterpart to the spawn-failure test above: a report with no
        failure_reason in its frontmatter (a real model reply carrying a
        verdict) must still be booked `completed`. Without this test, the
        OI-1748 fix could be made to pass by refusing every harness-lane
        report outright."""
        report_text = (
            "Reviewed the diff.\nRan the tests.\nNo blocking findings.\n\n"
            "```json\n"
            '{"verdict": "pass", "findings": [], "residual_risk": null}\n'
            "```\n"
        )
        factory, calls = self._fake_dispatcher(report_text)

        monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
        monkeypatch.delenv("VNX_GLM_GATE_MODEL", raising=False)

        report_path = str(gate_env["reports_dir"] / "glm-gate-pr3.md")
        payload = _make_request_payload(
            gate="glm_gate",
            prompt="Review this diff for correctness and security",
            report_path=report_path,
        )

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )
        result = runner.run(gate="glm_gate", request_payload=payload, pr_number=3)

        assert result["status"] == "completed", result.get("reason_detail")
        assert "completed successfully" in result["summary"]
        assert len(calls) == 1

    def test_harness_lane_exit_nonzero_report_is_not_booked_completed(
        self, gate_env, monkeypatch,
    ):
        """OI-1753 (RED on main before this fix): a report whose frontmatter
        carries a non-zero exit_code but NO failure_reason is the SECOND
        harness-lane failure shape — the model was invoked (unlike the
        spawn-death shape #1857 fixed) and the provider itself answered with
        an API error that landed as the report body instead of a verdict.

        Measured incident, one hour AFTER #1857 merged:
        pr-1855-deepseek_gate.json still booked status="completed" /
        summary="deepseek_gate execution completed successfully", because the
        report it points at
        (unified_reports/headless/20260914-142556-HEADLESS-deepseek_gate-pr-1855-2d66eb.md)
        has exit_code: 1 in its frontmatter but no failure_reason field — the
        #1857 check found nothing to lift and fell straight through. This
        test reproduces the exact frontmatter + body shape from that report
        (the ``## Response`` section's ``---``-fenced portion the dispatcher
        actually returns, before materialize_artifacts wraps it). On main,
        before the OI-1753 fix, this fails with the measured value:
        result["status"] == "completed".
        """
        report_text = (
            "---\n"
            "schema_version: 1\n"
            "dispatch_id: deepseek-gate-pr1855-1789396586\n"
            "provider: deepseek-harness\n"
            "sub_provider: deepseek\n"
            "model: deepseek-v4-pro\n"
            "terminal_id: plan-gate\n"
            "pool_id: headless\n"
            "role: review-gate\n"
            "task_class: research_structured\n"
            "pr_id: none\n"
            "duration_seconds: 308.942\n"
            "exit_code: 1\n"
            "---\n"
            "\n"
            "# Dispatch deepseek-gate-pr1855-1789396586\n"
            "\n"
            "**Dispatch-ID**: deepseek-gate-pr1855-1789396586\n"
            "**Model**: deepseek-v4-pro\n"
            "**Provider**: deepseek-harness\n"
            "**Terminal**: plan-gate\n"
            "**Duration**: 308.9s\n"
            "\n"
            "## Response\n"
            "\n"
            "API Error: 402 Insufficient Balance\n"
        )
        factory, calls = self._fake_dispatcher(report_text)

        monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", factory)
        monkeypatch.delenv("VNX_DEEPSEEK_GATE_MODEL", raising=False)

        report_path = str(gate_env["reports_dir"] / "deepseek-gate-pr1855.md")
        payload = _make_request_payload(
            gate="deepseek_gate",
            prompt="Review this diff for correctness and security",
            report_path=report_path,
        )

        runner = GateRunner(
            state_dir=gate_env["state_dir"],
            reports_dir=gate_env["reports_dir"],
        )
        result = runner.run(gate="deepseek_gate", request_payload=payload, pr_number=1855)

        assert result["status"] != "completed", result
        assert "completed successfully" not in result.get("summary", "")
        assert result["status"] == "unavailable"
        assert "402" in result["reason_detail"] or "Insufficient Balance" in result["reason_detail"]

        result_file = gate_env["results_dir"] / "pr-1855-deepseek_gate.json"
        assert result_file.exists()
        saved = json.loads(result_file.read_text(encoding="utf-8"))
        assert saved["status"] == "unavailable"

        assert len(calls) == 1


class TestReviewInterpreterResolvedOncePerRun:
    """reviews-zonder-uitkomst D1 r3: one resolution per run, before the prompt, from the gate's repository."""

    @staticmethod
    def _run_codex(gate_env, monkeypatch, tmp_path, kept=None):
        import subprocess as _sp

        root = gate_env["project_root"]
        _sp.run(["git", "init", "-q", str(root)], check=True)
        venv_python = root / ".venv" / "bin" / "python"
        venv_python.parent.mkdir(parents=True)
        venv_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        venv_python.chmod(0o755)
        worktree = root / ".vnx-data" / "worktrees" / "gate-codex_gate-1-abcd"
        worktree.mkdir(parents=True)
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        monkeypatch.chdir(outside)  # the runner's cwd is outside the project
        monkeypatch.delenv("VNX_REVIEW_PYTHON", raising=False)
        monkeypatch.setenv("VNX_CODEX_HEADLESS_ENABLED", "1")
        monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/fake")
        monkeypatch.setattr(gate_runner, "_project_config_value", lambda key, project_id: "")
        monkeypatch.setattr(gate_runner, "_project_review_python", lambda project_id: "", raising=False)
        monkeypatch.setattr(GateRunner, "_fetch_gh_pr_diff",
                            staticmethod(lambda n: "diff --git a/x.py b/x.py\n+++ b/x.py\n+print(1)\n"))
        gate_runner.resolve_review_interpreter.cache_clear()
        probed = []
        real_resolve = gate_runner.resolve_review_interpreter_with_rule
        monkeypatch.setattr(gate_runner, "resolve_review_interpreter_with_rule",
                            lambda **kw: probed.append(kw) or real_resolve(**kw))
        real_read = os.read

        proc = MagicMock()
        out_fd, err_fd = 10_000, 10_001  # no real pipe of this process can get these (10/11 can, on Linux)
        proc.stdout.fileno.return_value, proc.stderr.fileno.return_value = out_fd, err_fd
        proc.poll.return_value, proc.returncode, proc.pid = 0, 0, 4277777
        reads = [0]

        def mock_os_read(fd, size):
            if fd not in (out_fd, err_fd):  # a real Popen of the resolver's probes reads its own exec pipe
                return real_read(fd, size)
            reads[0] += 1
            return CODEX_VERDICT_STREAM if fd == out_fd and reads[0] == 1 else b""

        payload = _make_request_payload(gate="codex_gate", report_path=str(gate_env["reports_dir"] / "r.md"), prompt="")
        payload.update({"review_interpreter": kept} if kept else {})  # what an earlier run left behind
        runner = GateRunner(state_dir=gate_env["state_dir"], reports_dir=gate_env["reports_dir"], project_root=root)
        with patch("gate_runner.create_gate_worktree", return_value=worktree), \
             patch("gate_runner.remove_gate_worktree"), \
             patch("gate_runner.subprocess.Popen", return_value=proc), \
             patch("gate_runner.select.select", return_value=([], [], [])), \
             patch("gate_runner.os.read", side_effect=mock_os_read), \
             patch("gate_runner.os.getpgid", return_value=4277777):
            result = runner.run(gate="codex_gate", request_payload=payload, pr_number=1)
        return result, payload, proc.stdin.write.call_args.args[0].decode(), probed, venv_python

    def test_prompt_and_record_name_the_same_interpreter_and_rule(self, gate_env, monkeypatch, tmp_path):
        result, payload, prompt, _probed, venv_python = self._run_codex(gate_env, monkeypatch, tmp_path)

        assert result["status"] == "completed"
        assert payload["review_interpreter"] == {"path": str(venv_python), "rule": 2}
        assert f"{venv_python} -m pytest" in prompt
        assert gate_runner._RULE_TEXT[2] in prompt

    def test_a_full_codex_run_resolves_the_interpreter_once(self, gate_env, monkeypatch, tmp_path):
        _result, _payload, _prompt, probed, _venv_python = self._run_codex(gate_env, monkeypatch, tmp_path)

        assert len(probed) == 1

    def test_an_earlier_runs_interpreter_on_the_request_is_resolved_again(self, gate_env, monkeypatch, tmp_path):
        result, payload, prompt, probed, venv_python = self._run_codex(
            gate_env, monkeypatch, tmp_path, kept={"path": None, "rule": 3})

        assert len(probed) == 1 and payload["review_interpreter"] == {"path": str(venv_python), "rule": 2}
        assert f"{venv_python} -m pytest" in prompt


class TestRuleOneByProvenance:
    """reviews-zonder-uitkomst D1 r6: rule 1 is the project's row or the override, by source, not by value."""

    @staticmethod
    def _wire(monkeypatch, tmp_path, row, root):
        for py in [tmp_path / "py"] + ([root / ".venv" / "bin" / "python"] if root else []):
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            py.chmod(0o755)
        shim = str(tmp_path / "py")
        monkeypatch.setattr("config_runtime.autowire", lambda *a, **kw: True)
        monkeypatch.setattr("config_registry._db_resolver", lambda pid, key: shim if row == "row" else None)
        monkeypatch.setattr(gate_runner, "_project_root_of", lambda directory: root and str(root))
        monkeypatch.setenv("VNX_REVIEW_PYTHON", shim)
        if row == "override":
            monkeypatch.setenv("VNX_OVERRIDE_REVIEW_PYTHON", shim)
        gate_runner.resolve_review_interpreter.cache_clear()
        return shim

    @pytest.mark.parametrize("via", ["row", "override"])
    def test_project_config_naming_the_env_interpreter_is_still_rule_1(self, via, monkeypatch, tmp_path):
        shim = self._wire(monkeypatch, tmp_path, via, tmp_path / "project")
        assert gate_runner.resolve_review_interpreter_with_rule() == (shim, 1)

    def test_only_the_env_naming_it_is_rule_3(self, monkeypatch, tmp_path):
        shim = self._wire(monkeypatch, tmp_path, None, None)
        assert gate_runner.resolve_review_interpreter_with_rule() == (shim, 3)
