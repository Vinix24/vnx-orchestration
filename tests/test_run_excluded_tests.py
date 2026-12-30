"""The nightly run of the excluded tests (FQ-2 part b)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "ci"))

import run_excluded_tests as runner  # noqa: E402


def _run(tmp_path: Path, rows: list, *extra: str):
    (tmp_path / "scripts" / "ci").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scripts" / "ci" / "test_exclusions.txt").write_text("".join(f"{r}\n" for r in rows))
    out = tmp_path / "summary.md"
    code = runner.main([str(tmp_path), "--summary", str(out), "--today", "2026-11-22", *extra])
    return code, out.read_text()


def _outcomes(table: str) -> dict:
    return {c[1].strip(): c[2].strip() for c in (line.split("|") for line in table.splitlines()[2:]) if len(c) > 5}


def test_each_row_gets_its_outcome_and_a_runs_in_row_is_not_run(tmp_path):
    (tmp_path / "test_g.py").write_text("def test_a():\n    pass\n")
    (tmp_path / "test_r.py").write_text("def test_a():\n    assert False\n")
    (tmp_path / "test_s.py").write_text("import pytest\n@pytest.mark.skip\ndef test_a():\n    pass\n")
    (tmp_path / "test_i.py").write_text("import not_there_at_all\n")
    code, table = _run(tmp_path, ["test_g.py oi=OI-1000 until=2026-11-21", "test_r.py", "test_g.py::test_gone",
                                  "test_s.py", "test_i.py", "test_other.py runs-in=w:s"])
    assert code == 0
    assert _outcomes(table) == {"test_g.py": "green", "test_r.py": "red", "test_g.py::test_gone": "no_tests (exit 4)",
                                "test_s.py": "no_tests (exit 0)", "test_i.py": "no_tests (exit 2)"}
    assert "2026-11-21 (ended)" in table
    assert "green: test_g.py (OI-1000), take it off the list or write in the item why it stays" in table


def test_a_hanging_row_ends_with_its_grandchild_and_the_next_row_runs(tmp_path):
    (tmp_path / "test_h.py").write_text(
        "import subprocess, sys, time\nfrom pathlib import Path\ndef test_a():\n"
        "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
        "    Path('pid').write_text(str(child.pid))\n    time.sleep(600)\n")
    (tmp_path / "test_g.py").write_text("def test_a():\n    pass\n")
    _, table = _run(tmp_path, ["test_h.py", "test_g.py"], "--row-seconds", "20")
    assert _outcomes(table) == {"test_h.py": "timed_out", "test_g.py": "green"}
    pid, limit = int((tmp_path / "pid").read_text()), time.monotonic() + 10
    with pytest.raises(ProcessLookupError):
        while time.monotonic() < limit:
            os.kill(pid, 0)
            time.sleep(0.05)


def test_a_row_that_cannot_start_is_not_started_and_the_next_row_runs(tmp_path, monkeypatch):
    (tmp_path / "test_g.py").write_text("def test_a():\n    pass\n")
    real = runner.subprocess.Popen

    def popen(command, **kwargs):
        if "test_no.py" in command:
            raise OSError("cannot start")
        return real(command, **kwargs)

    monkeypatch.setattr(runner.subprocess, "Popen", popen)
    code, table = _run(tmp_path, ["test_no.py", "test_g.py"])
    assert code == 0
    assert _outcomes(table) == {"test_no.py": "not_started", "test_g.py": "green"}


def test_rows_after_the_total_limit_are_not_measured(tmp_path):
    code, table = _run(tmp_path, ["test_a.py", "test_b.py"], "--total-seconds", "0")
    assert code == 0 and set(_outcomes(table).values()) == {"not_measured"}


def test_an_empty_list_is_fine_and_an_unreadable_one_is_not(tmp_path):
    assert _run(tmp_path, []) == (0, "no excluded tests\n")
    assert runner.main([str(tmp_path / "nowhere")]) == 2


def test_the_nightly_job_stands_alone_and_runs_on_main_only():
    jobs = yaml.safe_load((REPO / ".github/workflows/vnx-ci-serial-truth.yml").read_text())["jobs"]
    job = jobs["excluded-tests"]
    assert "needs" not in job and job["if"] == "${{ github.ref == 'refs/heads/main' }}"
    assert not [j for j in jobs.values() if "excluded-tests" in str(j.get("needs", ""))]
    assert job["timeout-minutes"] == 30 and job["permissions"] == {"contents": "read"}
    assert job["steps"][-1]["if"] == "${{ !cancelled() }}"
