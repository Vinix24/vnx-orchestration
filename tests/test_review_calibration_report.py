"""K2: the weekly calibration report reads rounds.ndjson and writes nothing."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import review_stack_support  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "review_calibration_report.py"
NOW = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)  # ISO week 2026-W50
W50, W49 = "2026-12-08T10:00:00Z", "2026-12-01T10:00:00Z"


def row(seat="codex_gate", at=W50, **extra):
    base = {
        "project_id": "p", "pr_number": 1, "head_sha": "a" * 40, "seat": seat, "reviewer": seat,
        "takeover_from": "", "verdict": "pass", "blocking_count": 0, "report_path": "/r.md",
        "dispatch_id": "d", "recorded_at": at, "branch": "b", "source": "gate",
    }
    return {**base, **extra}


def cal(result):
    return {"original_verdict": "fail", "reask_attempted": True, "reask_result": result}


def ledger(tmp_path, items, raw_tail=""):
    gates = tmp_path / "review_gates"
    gates.mkdir(parents=True, exist_ok=True)
    path = gates / "rounds.ndjson"
    path.write_text("".join(json.dumps(i) + "\n" for i in items) + raw_tail, encoding="utf-8")
    return path


def run(tmp_path, *flags):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--state-dir", str(tmp_path), "--project-id", "p", *flags],
        capture_output=True, text=True,
    )


def report(path, **kw):
    import review_calibration_report as mod

    return mod.build_report(path, project_id="p", now=NOW, **kw)


def test_rounds_per_seat_and_week_skip_opened_and_override(tmp_path):
    path = ledger(tmp_path, [
        row(), row(), row(at=W49), row(seat="kimi_gate"),
        {"kind": "opened", "project_id": "p", "pr_number": 1, "recorded_at": W50},
        {"kind": "override", "project_id": "p", "pr_number": 1, "recorded_at": W50},
    ])
    counts = {(r["seat"], r["week"]): r["rounds"] for r in report(path)["rows"]}
    assert counts == {("codex_gate", "2026-W50"): 2, ("codex_gate", "2026-W49"): 1, ("kimi_gate", "2026-W50"): 1}


def test_each_reask_result_has_its_column_and_plain_row_is_no_contradiction(tmp_path):
    path = ledger(tmp_path, [
        row(calibration=cal("raised_to_blocking")), row(calibration=cal("confirmed_advisory")),
        row(calibration=cal("refused:budget")), row(calibration=cal("not_run")),
        row(calibration=cal("surprise")), row(),
    ])
    (r,) = report(path)["rows"]
    assert (r["rounds"], r["contradictions"], r["raised_to_blocking"], r["confirmed_advisory"]) == (6, 5, 1, 1)
    assert (r["refused_or_not_run"], r["other"]) == (2, 1)
    assert r["reasons"] == {"refused:budget": 1, "not_run": 1, "'surprise'": 1}


def test_malformed_line_is_reported_and_readable_rows_count(tmp_path):
    path = ledger(tmp_path, [row(), row()], raw_tail="{torn\n")
    rep = report(path)
    assert [b["line"] for b in rep["unreadable_lines"]] == [3]
    assert rep["rows"][0]["rounds"] == 2


def test_undated_row_is_reported_not_dropped(tmp_path):
    rep = report(ledger(tmp_path, [row(at="not a date")]))
    assert rep["undated_lines"] == [1] and rep["rows"] == []


def test_missing_ledger_exits_nonzero_with_reason(tmp_path):
    done = run(tmp_path)
    assert done.returncode == 2
    assert "unreadable" in done.stderr and "does not exist" in done.stderr
    assert done.stdout == ""


def test_seat_and_project_filters(tmp_path):
    path = ledger(tmp_path, [row(), row(seat="kimi_gate"), row(project_id="other")])
    assert [r["seat"] for r in report(path, seat="kimi_gate")["rows"]] == ["kimi_gate"]
    assert report(path)["rows"][0]["rounds"] == 1


def test_json_matches_table_counts(tmp_path):
    ledger(tmp_path, [row(calibration=cal("raised_to_blocking")), row()])
    table = run(tmp_path)
    data = json.loads(run(tmp_path, "--json").stdout)
    assert table.returncode == 0
    (r,) = data["rows"]
    assert (r["rounds"], r["contradictions"], r["raised_to_blocking"]) == (2, 1, 1)
    line = next(l for l in table.stdout.splitlines() if l.startswith("codex_gate"))
    assert line.split()[2:5] == ["2", "1", "1"]


def test_script_never_writes(tmp_path):
    path = ledger(tmp_path, [row(calibration=cal("not_run"))])
    os.utime(path, (1_000_000, 1_000_000))
    before = (path.read_bytes(), path.stat().st_mtime_ns, sorted(p.name for p in tmp_path.rglob("*")))
    assert run(tmp_path).returncode == 0 and run(tmp_path, "--json").returncode == 0
    assert (path.read_bytes(), path.stat().st_mtime_ns, sorted(p.name for p in tmp_path.rglob("*"))) == before
