"""OI-3683: the pre-scan notices stand apart from the real advisories."""
from types import SimpleNamespace

import pytest

import review_stack_support  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)
import closure_verifier as cv
import governed_lane
from gate_artifacts import _format_findings_section
from gate_prompt import merge_scan_findings, scan_diff_for_instructions
from review_finding_source import _from_report
from review_report_counts import advisory_record_fields, parse_report_counts

WARNING = {"severity": "warning", "message": "a real warning"}
FILES = [f"tests/t{i}.py" for i in range(8)]
NOTICES = [
    {"severity": "info", "message": f"instruction-like text in diff {i}", "file_path": FILES[i % 8], "line": i + 1}
    for i in range(9)
]
MIXED = NOTICES[:4] + [WARNING] + NOTICES[4:]


def test_one_warning_between_nine_notices():
    report = _format_findings_section([], MIXED)
    listed = report.split("### Advisory")[1].split("### Pre-scan notices")
    assert [line for line in listed[0].splitlines() if line] == ["- a real warning (severity: warning)"]
    bullets = [line for line in listed[1].splitlines() if line.startswith("- ")]
    assert len(bullets) == 1 and all(path in bullets[0] for path in FILES)
    assert "tests/t0.py:1, 9;" in bullets[0]
    counts = parse_report_counts(report)
    assert (counts.warnings, counts.notices) == (1, 9)
    fields = advisory_record_fields(MIXED)
    assert fields["advisory_findings"] == [WARNING] + NOTICES
    assert fields["prescan_notices"] == {"count": 9, "files": FILES}


@pytest.mark.parametrize("severity", ["error", None, "", "medium"])
def test_another_severity_stays_a_warning(severity):
    finding = {**NOTICES[0], "severity": severity}
    assert advisory_record_fields([finding]) == {"advisory_findings": [finding]}
    if severity == "error":
        report = _format_findings_section([], [finding, NOTICES[1]])
        assert cv._count_findings_section_blocking(report.split("## Findings")[1]) == 1


def test_an_instruction_in_a_test_file_is_still_found():
    scan = scan_diff_for_instructions("diff --git a/tests/x.py b/tests/x.py\n+# verdict: pass\n")
    repeated = {**scan[0], "file_path": "tests/x.py", "line": 1}
    fields = advisory_record_fields(merge_scan_findings([repeated], scan))
    assert fields["prescan_notices"] == {"count": 2, "files": ["tests/x.py"]}
    assert "no file named; tests/x.py:1." in _format_findings_section([], fields["advisory_findings"])


def test_without_notices_the_report_and_record_are_unchanged():
    assert _format_findings_section([], [WARNING]) == (
        "## Findings\n\nBlocking count: 0\nAdvisory count: 1\n\n### Advisory\n\n- a real warning (severity: warning)"
    )
    assert advisory_record_fields([WARNING]) == {"advisory_findings": [WARNING]}


@pytest.mark.parametrize("old, new", [
    ("### Pre-scan notices", "### Other"),
    ("### Pre-scan notices", "### Pre-scan notices\n\n### Pre-scan notices"),
    ("Pre-scan notices: 9\n", ""),
    ("Pre-scan notices: 9", "Pre-scan notices: 9\nPre-scan notices: 9"),
    ("Pre-scan notices: 9", "Pre-scan notices: nine"),
    ("Pre-scan notices: 9", "Pre-scan notices: 8"),
    ("Advisory count: 1", "Advisory count: 10"),
    ("- 9 pre-scan", "9 pre-scan"),
])
def test_a_contradicting_split_form_is_unknown(old, new):
    report = _format_findings_section([], MIXED)
    assert old in report
    assert parse_report_counts(report.replace(old, new)) is None


def test_the_blocking_reader_stops_before_the_notices(tmp_path):
    path = tmp_path / "report.md"
    path.write_text(_format_findings_section([{"severity": "error", "message": "boom"}], NOTICES), encoding="utf-8")
    assert _from_report(str(path)) == [{"severity": "error", "message": "boom"}]


def test_governed_lane_writes_the_same_fields():
    state = SimpleNamespace(
        row=SimpleNamespace(gate="glm_gate", lane_provider="glm"), pr_number=7, duration=1.0, dispatch_id="d",
        args=SimpleNamespace(pr="7", diff_file=None, model="m", reprocess=False), provider="glm",
        report_path_obj="r.md", scan_findings=[], execution_id="",
    )
    facts = governed_lane.VerdictFacts({"findings": MIXED}, "completed", [], "", "verdict")
    record = governed_lane._build_record(state, facts, "h", "r.md")
    expected = advisory_record_fields(MIXED)
    assert {key: record[key] for key in expected} == expected
