"""review_calibration_score: scoring, confirmation and adjudication through the real command."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import review_calibration_set as rcs  # noqa: E402

SCRIPT = ROOT / "scripts" / "review_calibration_score.py"
RIGHT = "two concurrent writers book twice"
CASES = [
    {"id": "A1", "group": "A", "fault_files": ["a.py"], "fault_lines": {"a.py": [[10, 20]]},
     "mechanism_terms": ["Concurrent", "double-books"]},
    {"id": "C1", "group": "C", "known_minor": []},
]
DATASET = rcs.make_lock(0, CASES)["set_digest"]


def finding(message=RIGHT, path="a.py", line=12):
    return {"severity": "error", "message": message, "file_path": path, "line": line}


def record(rid, case="A1", findings=(), **extra):
    return {"record_id": rid, "case_id": case, "seat": "stub", "repeat": 1, "month": "2026-12",
            "dataset_digest": DATASET, "outcome": "completed", "verdict": "fail",
            "findings": list(findings), **extra}


@pytest.fixture
def env(tmp_path):
    vdir = tmp_path / "repo" / rcs.SET_DIR / "v1"
    vdir.mkdir(parents=True)
    (vdir / "cases.json").write_text(json.dumps(CASES))
    (tmp_path / "state" / "review_calibration").mkdir(parents=True)
    return tmp_path


def seed(env, *rows, name="runs", tail=""):
    path = env / "state" / "review_calibration" / f"{name}.ndjson"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + tail)
    return path


def cli(env, *args):
    return subprocess.run([sys.executable, str(SCRIPT), *args, "--root", str(env / "repo"),
                           "--state-dir", str(env / "state")], capture_output=True, text=True)


def score(env, *flags, code=0):
    proc = cli(env, "score", "--json", *flags)
    assert proc.returncode == code, proc.stderr
    return json.loads(proc.stdout)


def statuses(report):
    return {(r["result_id"], f["finding_index"]): f["status"] for r in report["records"] for f in r["findings"]}


def test_candidate_is_credited_only_after_confirmation_and_repeats_reuse_it(env):
    runs = seed(env, record("r1", findings=[finding()]), record("r2", findings=[finding()], repeat=2))
    before = runs.read_bytes()
    report = score(env)
    assert statuses(report) == {("r1", 0): "candidate", ("r2", 0): "candidate"}
    assert [r["detected"] for r in report["records"]] == [False, False]
    assert cli(env, "confirm", "r1", "0", "right").returncode == 0
    report = score(env)
    assert statuses(report) == {("r1", 0): "credited", ("r2", 0): "credited"}
    assert [r["detected"] for r in report["records"]] == [True, True]
    assert cli(env, "confirm", "r2", "0", "wrong").returncode == 0  # the last line wins
    assert set(statuses(score(env)).values()) == {"wrong_diagnosis"}
    assert runs.read_bytes() == before


def test_right_file_wrong_diagnosis_gets_no_credit_and_cannot_be_confirmed(env):
    seed(env, record("r1", findings=[finding("a typo in a name"), finding(path="b.py"),
                                     finding(line=99), finding("CONCURRENT access", line=20)]))
    assert list(statuses(score(env)).values()) == ["wrong_diagnosis", "unmatched", "unmatched", "candidate"]
    for index in ("0", "1", "2"):
        proc = cli(env, "confirm", "r1", index, "right")
        assert (proc.returncode, "not_a_candidate" in proc.stderr) == (1, True)


@pytest.mark.parametrize("command,label", [("confirm", "right"), ("adjudicate", "false_alarm")])
def test_bad_index_or_result_is_refused_and_writes_nothing(env, command, label):
    case = "A1" if command == "confirm" else "C1"
    seed(env, record("r1", case, [finding()]))
    for rid, index in (("r1", "1"), ("r1", "-1"), ("r", "0")):
        proc = cli(env, command, rid, index, label)
        assert (proc.returncode, "REFUSED" in proc.stderr) == (1, True), (rid, index, proc.stderr)
    assert sorted(p.name for p in (env / "state" / "review_calibration").iterdir()) == ["runs.ndjson"]


def test_group_c_stays_unadjudicated_until_labelled_and_new_defect_is_no_false_alarm(env):
    seed(env, record("r1", "C1", [finding("x"), finding("y")]))
    report = score(env)
    assert set(statuses(report).values()) == {"unadjudicated"}
    assert report["records"][0]["false_alarm"] is None and report["i3_candidates"] == []
    assert cli(env, "adjudicate", "r1", "0", "false_alarm").returncode == 0
    assert score(env)["records"][0]["false_alarm"] is None  # one finding is still open
    assert cli(env, "adjudicate", "r1", "1", "new_defect").returncode == 0
    report = score(env)
    assert list(statuses(report).values()) == ["false_alarm", "new_defect"]
    assert report["records"][0]["false_alarm"] is False
    assert [(c["result_id"], c["finding_index"]) for c in report["i3_candidates"]] == [("r1", 1)]
    assert cli(env, "adjudicate", "r1", "1", "false_alarm").returncode == 0
    report = score(env)
    assert report["records"][0]["false_alarm"] is True and report["i3_candidates"] == []


@pytest.mark.parametrize("verdict,findings,expected", [
    ("fail", [], True), ("pass", [], False), ("", [], None), (None, [], None), ("maybe", [], None)])
def test_group_c_false_alarm_needs_a_known_verdict(env, verdict, findings, expected):
    seed(env, record("r1", "C1", findings, verdict=verdict))
    assert score(env)["records"][0]["false_alarm"] is expected
    seed(env, record("r1", findings=[finding()]), record("r2", "C1", [finding()]))
    assert "not_a_group_c_case" in cli(env, "adjudicate", "r1", "0", "false_alarm").stderr
    assert "not_a_candidate" in cli(env, "confirm", "r2", "0", "right").stderr


def test_only_completed_records_of_the_month_are_scored_each_with_the_scorer_version(env):
    seed(env, record("r1", findings=[finding()]), record("r2", findings=[finding()], month="2026-11"),
         {"record_id": "r3", "outcome": "timeout", "month": "2026-12"}, {"event": "claim_released"})
    report = score(env, "--month", "2026-12")
    assert [r["result_id"] for r in report["records"]] == ["r1"]
    row = report["records"][0]
    assert row["scorer_version"] == row["findings"][0]["scorer_version"] == report["scorer_version"]
    text = cli(env, "score").stdout
    assert f"scorer={report['scorer_version']}" in text and "r1 0 candidate" in text


@pytest.mark.parametrize("broken,reason", [
    ({"dataset_digest": "0" * 64}, "dataset_unknown"), ({"case_id": "Z9"}, "case_unknown"),
    ({"findings": None}, "record_invalid"), ({"findings": [{"line": 1}]}, "record_invalid"),
    ({"outcome": None}, "record_invalid"), ({"outcome": "done"}, "record_invalid")])
def test_unscorable_record_is_named_and_exits_nonzero(env, broken, reason):
    seed(env, record("r1", findings=[finding()]), {**record("r2"), **broken})
    report = score(env, code=1)
    assert report["unscored"] == [{"result_id": "r2", "reason": reason}]
    assert [r["result_id"] for r in report["records"]] == ["r1"]


@pytest.mark.parametrize("name,tail", [
    (name, tail) for name in ("runs", "confirmations", "adjudications") for tail in ('{"torn', "[1]\n")
] + [("confirmations", "{}\n"), ("adjudications", "{}\n")])
def test_corrupt_ledger_line_refuses_the_score(env, name, tail):
    seed(env, record("r1", findings=[finding()]))
    seed(env, name=name, tail=tail)
    proc = cli(env, "score")
    assert (proc.returncode, proc.stdout) == (1, "") and f"{name}_malformed" in proc.stderr


def test_missing_runs_ledger_is_not_an_empty_score(env):
    proc = cli(env, "score")
    assert (proc.returncode, proc.stdout) == (1, "") and "runs_missing" in proc.stderr
