"""OI-3445: a quoted [BLOCKING] inside an advisory message is not a rejection."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import closure_verifier as cv  # noqa: E402
from gate_artifacts import _format_findings_section  # noqa: E402

QUOTING = {
    "message": "The fallback scans the entire report; one quoted '[BLOCKING]' bullet produces a count",
    "severity": "warning",
}
INSTRUCTION = {"message": "instruction-like text in diff", "severity": "warning"}


def _report(blocking, advisory):
    return _format_findings_section(blocking, advisory) + "\n\n## Gate Output\n\nraw\n"


def test_quoted_blocking_in_advisory_counts_zero():
    assert cv._count_report_blocking_indicators(_report([], [INSTRUCTION, QUOTING])) == 0


def test_real_bullet_plus_quoting_advisory_counts_one():
    report = _report([{"message": "SQL injection", "severity": "blocking"}], [QUOTING])
    assert cv._count_report_blocking_indicators(report) == 1


def test_advisory_line_ending_severity_blocking_counts_one():
    advisory = [{"message": "unsafe call", "severity": "blocking"}]
    assert cv._count_report_blocking_indicators(_report([], advisory)) == 1


def test_advisory_line_ending_severity_error_counts_one():
    advisory = [{"message": "unsafe call", "severity": "error"}]
    assert cv._count_report_blocking_indicators(_report([], advisory)) == 1


def test_severity_blocking_inside_message_text_not_counted():
    advisory = [{"message": "a (severity: blocking) string literal in code", "severity": "warning"}]
    assert cv._count_report_blocking_indicators(_report([], advisory)) == 0


def test_declared_blocking_count_without_bullet_counts_one():
    report = "## Findings\n\nBlocking count: 1\nAdvisory count: 0\n\n## Gate Output\n\nraw\n"
    assert cv._count_report_blocking_indicators(report) == 1


def test_mismatch_takes_the_larger_count():
    report = "## Findings\n\nBlocking count: 0\nAdvisory count: 0\n\n- [BLOCKING] x\n"
    assert cv._count_report_blocking_indicators(report) == 1
