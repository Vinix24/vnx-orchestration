"""The outcome measurement CLI against the pinned 15-11 baseline definition."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "review_outcome_baseline.py"
WINDOW = ("--since", "2026-11-20", "--until", "2026-11-25")


def _row(pr, verdict="pass", n=1, **over):
    return {"project_id": "vnx-dev", "pr_number": pr, "head_sha": f"{pr:06d}{n:034d}", "seat": "codex_gate",
            "verdict": verdict, "blocking_count": 0, "recorded_at": f"2026-11-21T10:00:{n:02d}Z", **over}


def _run(tmp_path, rows, *args, tail=""):
    ledger = tmp_path / "rounds.ndjson"
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows) + tail, encoding="utf-8")
    return _cli("--ledger", str(ledger), *(args or WINDOW))


def _cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)


def _window(done):
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _known():
    """40 PRs: 30 pass at once, 6 fail then pass, 4 fail twice."""
    rows = [_row(pr) for pr in range(1, 31)]
    rows += [_row(pr, v, n) for pr in range(31, 37) for n, v in ((1, "fail"), (2, "pass"))]
    return rows + [_row(pr, "fail", n) for pr in range(37, 41) for n in (1, 2)]


def test_known_rows_give_exact_numbers_and_other_rows_change_nothing(tmp_path):
    noise = [_row(1, "fail", 3, seat="deepseek_gate"), _row(99, "fail", seat="deepseek_gate"),
             _row(98, "fail", recorded_at="2026-11-19T23:59:59Z"),
             _row(2, "fail", 4, recorded_at="2026-11-26T00:00:00Z")]
    result = _window(_run(tmp_path, _known()))
    assert _window(_run(tmp_path, _known() + noise)) == result
    assert (result["n"], result["fail_rounds"], result["calibration_fail_rounds"]) == (40, 14, 0)
    assert result["first_round_pass"] == {"count": 30, "percent": 75.0, "wilson95": [59.8, 85.8]}
    assert result["prs_with_fail"] == {"count": 10, "percent": 25.0, "wilson95": [14.2, 40.2]}


@pytest.mark.parametrize("calibration", [{"reask_result": "confirmed_advisory"}, {"reask_result": "new_value"}, {}])
def test_a_set_aside_fail_is_a_calibration_round_and_no_pass(tmp_path, calibration):
    rows = [_row(pr) for pr in range(1, 30)] + [_row(30, "fail", calibration=calibration)]
    result = _window(_run(tmp_path, rows))
    assert (result["calibration_fail_rounds"], result["fail_rounds"]) == (1, 0)
    assert (result["prs_with_fail"]["count"], result["first_round_pass"]["count"]) == (0, 29)


def test_29_prs_print_n_only_and_30_print_shares(tmp_path):
    few = _window(_run(tmp_path, [_row(pr) for pr in range(1, 30)]))
    assert few == {"since": "2026-11-20T00:00:00Z", "until": "2026-11-25T23:59:59Z", "n": 29}
    enough = _window(_run(tmp_path, [_row(pr) for pr in range(1, 31)]))
    assert enough["first_round_pass"]["percent"] == 100.0 and len(enough["prs_with_fail"]["wilson95"]) == 2


def _pinned():
    """596 PRs, 501 first-round PASS, 102 with a FAIL (95 first round, 7 later)."""
    at = {"recorded_at": "2026-11-15T11:20:00Z"}
    rows = [_row(pr, "fail" if pr <= 95 else "pass", **at) for pr in range(1, 597)]
    return rows + [_row(pr, "fail", 2, **at) for pr in range(96, 103)]


def test_baseline_reproduces_and_writes_the_report(tmp_path):
    report = tmp_path / "outcome.md"
    result = _window(_run(tmp_path, _pinned(), "--baseline", "--report", str(report)))
    assert (result["n"], result["first_round_pass"]["count"], result["prs_with_fail"]["count"]) == (596, 501, 102)
    text = report.read_text(encoding="utf-8")
    assert "| PRs | 596 | 596 |" in text and "| First-round PASS | 501 (84%) | 501 (84.1%" in text


@pytest.mark.parametrize("rows", [_known(), _pinned()[:580], _pinned() + [_row(
    pr, "fail", 3, recorded_at="2026-11-15T11:00:00Z") for pr in range(200, 220)]])
def test_baseline_drift_exits_3_with_one_line(tmp_path, rows):
    report = tmp_path / "outcome.md"
    done = _run(tmp_path, rows, "--baseline", "--report", str(report))
    assert (done.returncode, done.stdout, done.stderr) == (3, "definition drift\n", "")
    assert not report.exists()


@pytest.mark.parametrize("extra,tail", [
    ([], '{"project_id": "vnx-dev", "pr_number": 5, "head_'),
    ([_row(50, recorded_at="")], ""),
    ([_row(50, recorded_at="yesterday")], ""),
    ([_row(50, recorded_at="2026-11-21T10:00:00")], ""),
    ([_row(50, project_id="other")], ""),
])
def test_unusable_ledger_exits_2_without_a_share(tmp_path, extra, tail):
    done = _run(tmp_path, _known() + extra, tail=tail)
    assert (done.returncode, done.stdout) == (2, ""), done.stderr


@pytest.mark.parametrize("name", ["absent.ndjson", "."])
def test_missing_or_non_file_ledger_exits_2(tmp_path, name):
    done = _cli("--ledger", str(tmp_path / name), *WINDOW)
    assert (done.returncode, done.stdout) == (2, "") and "ledger" in done.stderr
