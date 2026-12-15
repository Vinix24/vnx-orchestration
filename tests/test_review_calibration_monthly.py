"""review_calibration_monthly: comparability, matched cohorts and delivery through the real command."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
import operator_queue as oq  # noqa: E402
import review_calibration_set as rcs  # noqa: E402

SCRIPT = ROOT / "scripts" / "review_calibration_monthly.py"
CASES = [
    {"id": "A1", "group": "A", "fault_files": ["a.py"], "fault_lines": {"a.py": [[10, 20]]},
     "mechanism_terms": ["concurrent"]},
    {"id": "C1", "group": "C", "known_minor": []},
]
DIGEST = rcs.make_lock(0, CASES)["set_digest"]
GOOD = {"severity": "error", "message": "concurrent writers", "file_path": "a.py", "line": 12}


def rec(month, case="A1", repeat=1, seat="stub", outcome="completed", digest=DIGEST, prompt="p1", rid=None):
    base = {"record_id": rid or f"{month}-{case}-{seat}-{repeat}-{outcome}", "case_id": case, "seat": seat,
            "repeat": repeat, "month": month, "dataset_digest": digest, "gate_prompt_digest": prompt,
            "outcome": outcome, "tokens": {"output_tokens": 10}, "duration_seconds": 2.0}
    if outcome == "completed":
        base.update(verdict="fail", findings=[GOOD] if case == "A1" else [])
    return base


def full(month, **kw):
    return [rec(month, c, n, **kw) for c in ("A1", "C1") for n in (1, 2)]


@pytest.fixture
def env(tmp_path):
    vdir = tmp_path / "repo" / rcs.SET_DIR / "v1"
    vdir.mkdir(parents=True)
    (vdir / "cases.json").write_text(json.dumps(CASES))
    (tmp_path / "state" / "review_calibration").mkdir(parents=True)
    return tmp_path


def seed(env, rows):
    (env / "state" / "review_calibration" / "runs.ndjson").write_text("".join(json.dumps(r) + "\n" for r in rows))


def cli(env, *args):
    return subprocess.run([sys.executable, str(SCRIPT), args[0], "--root", str(env / "repo"),
                           "--state-dir", str(env / "state"), *args[1:]], capture_output=True, text=True)


def report(env, *args):
    proc = cli(env, "report", *args)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_changed_dataset_digest_is_not_comparable(env):
    seed(env, full("2026-11") + full("2026-12", digest="f" * 64))
    out = report(env)
    assert "not comparable with the previous month" in out and "dataset_digest_differs" in out


def test_changed_prompt_digest_is_not_comparable(env):
    seed(env, full("2026-11") + full("2026-12", prompt="p2"))
    assert "gate_prompt_digest_differs" in report(env)


def test_prompts_swapped_between_cases_are_not_comparable(env):
    def month(m, a, c):
        return [rec(m, "A1", n, prompt=a) for n in (1, 2)] + [rec(m, "C1", n, prompt=c) for n in (1, 2)]
    seed(env, month("2026-11", "p1", "p2") + month("2026-12", "p2", "p1"))
    cmp = json.loads(report(env, "--json"))["comparison"]["2026-12"]["stub"]
    assert cmp == {"comparable": False, "reasons": ["gate_prompt_digest_differs"]}


@pytest.mark.parametrize("prompt", [None, "absent"])
def test_prompt_digest_missing_in_both_months_is_not_comparable(env, prompt):
    rows = full("2026-11", prompt=prompt) + full("2026-12", prompt=prompt)
    if prompt == "absent":
        for row in rows:
            del row["gate_prompt_digest"]
    seed(env, rows)
    cmp = json.loads(report(env, "--json"))["comparison"]["2026-12"]["stub"]
    assert cmp == {"comparable": False, "reasons": ["gate_prompt_digest_differs"]}


def hold(env, case="A1", repeat=1, seat="stub-held", month="2026-12"):
    claims = env / "state" / "review_calibration" / "claims"
    claims.mkdir(exist_ok=True)
    (claims / f"{month}.{case}.{seat}.r{repeat}.{DIGEST}").write_text("")


def test_seat_with_only_held_claims_is_in_the_record(env):
    seed(env, full("2026-12"))
    hold(env)
    hold(env, "C1", 2)
    seat = json.loads(report(env, "--json"))["months"]["2026-12"]["stub-held"]
    assert seat["counts"] == {"completed": 0, "failed": 0, "unknown": 2, "refused": 0}
    assert seat["items"] == {"A1 r1": "held_unknown", "C1 r2": "held_unknown"}
    assert (seat["planned"], seat["pending"]) == (4, ["A1 r2", "C1 r1"])


def test_month_with_only_held_claims_is_in_the_record(env):
    seed(env, full("2026-11"))
    hold(env)
    assert json.loads(report(env, "--json"))["months"]["2026-12"]["stub-held"]["counts"]["unknown"] == 1


def test_seat_under_80_percent_is_not_comparable(env):
    seed(env, full("2026-11") + full("2026-12")[:2] + [rec("2026-12", "C1", 1, outcome="timeout")])
    out = report(env)
    assert "stub: not comparable" in out and "current_completed_2_of_4_under_80%" in out
    assert "completed=2 failed=1" in out and "tokens: 30 duration=6.0s" in out


def test_failing_or_empty_k2_report_is_unavailable_not_zero(env):
    seed(env, full("2026-12"))
    assert f"calibration: {'calibration data unavailable'}" in report(env)  # no review_gates ledger: exit 2
    gates = env / "state" / "review_gates"
    gates.mkdir()
    (gates / "rounds.ndjson").write_text("")
    out = report(env)
    assert "calibration data unavailable" in out and "contradictions=0" not in out


def test_comparison_runs_on_the_intersection(env):
    lost = [r for r in full("2026-12") if r["case_id"] != "A1"]  # month 2 lost the hard case
    lost += [rec("2026-12", "A1", 1, outcome="timeout"), rec("2026-12", "A1", 2, outcome="timeout")]
    seed(env, full("2026-11") + lost)
    out = report(env, "--min-completed", "0.5")
    assert "cohort=2" in out and "detected 0->0" in out
    assert "outside cohort A1 r1 previous=completed current=timeout" in out
    assert "outside cohort A1 r2 previous=completed current=timeout" in out


def test_json_counts_every_figure(env):
    seed(env, full("2026-12"))
    confirm = subprocess.run([sys.executable, str(ROOT / "scripts" / "review_calibration_score.py"), "confirm",
                              "2026-12-A1-stub-1-completed", "0", "right", "--root", str(env / "repo"),
                              "--state-dir", str(env / "state")], capture_output=True, text=True)
    assert confirm.returncode == 0, confirm.stderr
    seat = json.loads(report(env, "--json"))["months"]["2026-12"]["stub"]
    assert (seat["detected"], seat["counts"]["completed"], seat["tokens"], seat["planned"]) == (2, 4, 40, 4)  # the confirmation holds for the same text on the same case


def delivered(env, month="2026-12"):
    before = sorted(p for p in (env / "state").rglob("*") if p.is_file())
    proc = cli(env, "deliver", "--month", month, "--project-id", "tproj", "--inbox-state-dir", str(env / "queue"))
    after = sorted(p for p in (env / "state").rglob("*") if p.is_file())
    return proc, sorted(set(after) - set(before)), oq.read_lines("tproj", state_dir=env / "queue")


def test_deliver_opens_one_status_point_with_counts(env):
    seed(env, full("2026-12"))
    proc, added, lines = delivered(env)
    assert proc.returncode == 0, proc.stderr
    assert added == [env / "state" / "review_calibration" / "monthly" / "2026-12.json"]  # nothing else written
    opened = [l for l in lines if l["kind"] == "opened"]
    assert len(opened) == 1 and "complete" in opened[0]["vraag"] and "incomplete" not in opened[0]["vraag"]
    assert "stub completed=4 failed=0 unknown=0" in opened[0]["kopieerblok"]
    assert str(added[0]) in opened[0]["kopieerblok"]
    assert [l["kanaal"] for l in lines if l["kind"] == "presented"] == ["status"]


def test_deliver_incomplete_month_lists_pending_and_resume(env):
    seed(env, full("2026-12")[:3])
    proc, _, lines = delivered(env)
    assert proc.returncode == 0, proc.stderr
    opened = [l for l in lines if l["kind"] == "opened"][0]
    assert "incomplete" in opened["vraag"]
    assert "pending: stub:C1 r2" in opened["kopieerblok"] and "run-set --seat stub --repeats 2" in opened["kopieerblok"]


def test_deliver_names_a_seat_with_only_held_claims_as_incomplete(env):
    seed(env, full("2026-12"))
    hold(env)
    proc, _, lines = delivered(env)
    assert proc.returncode == 0, proc.stderr
    opened = [l for l in lines if l["kind"] == "opened"][0]
    assert "2026-12 incomplete" in opened["vraag"]
    assert "stub-held completed=0 failed=0 unknown=1" in opened["kopieerblok"]
    assert "stub-held:A1 r2" in opened["kopieerblok"]


def test_deliver_refuses_an_unknown_month_and_writes_nothing(env):
    seed(env, full("2026-12"))
    proc, added, lines = delivered(env, "2026-10")
    assert proc.returncode == 1 and "month_has_no_runs" in proc.stderr and added == [] and lines == []


def test_missing_runs_ledger_is_refused(env):
    proc = cli(env, "report")
    assert proc.returncode == 1 and "runs_missing" in proc.stderr
