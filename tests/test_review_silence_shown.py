"""OI-3660 part 2: missing reviews are shown, and a finished build is not written off. Every id is invented."""
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

import review_stack_support  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)
import gate_obligation_runner as runner
import review_silence as rs
from gate_obligations import obligation_path, register_obligation
from vnx_cli.commands import doctor

ROOT = Path(__file__).resolve().parent.parent
GATE, BUILD = "codex_gate", "01_code_generation"


@pytest.fixture
def state(tmp_path, monkeypatch):
    path = tmp_path / "data" / "state"
    (path / "review_gates" / "results").mkdir(parents=True)
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
    monkeypatch.setattr(runner, "_pr_from_dispatch_metadata", lambda sd, did: None)
    monkeypatch.setattr(runner, "_resolve_github_owner_repo", lambda sd: "owner/repo")
    monkeypatch.setattr(runner, "_new_github_snapshot", lambda owner_repo: None)
    monkeypatch.setattr(runner, "_pr_from_github", lambda did, owner_repo, snapshot=None: None)
    monkeypatch.setattr(runner, "_branch_exists_on_github", lambda did, owner_repo, snapshot=None: False)
    monkeypatch.setattr(runner, "_dispatch_is_live", lambda sd, did: False)
    monkeypatch.setattr(runner, "_list_open_prs", lambda owner_repo: {"prs": [], "suspect": False})
    return path


def receipt(state, dispatch_id, status="success", task_class=BUILD, **other):
    line = {"event_type": "dispatch_governed", "dispatch_id": dispatch_id, "status": status,
            "task_class": task_class, "timestamp": "2026-01-05T00:00:00Z", **other}
    with (state / "t0_receipts.ndjson").open("a") as out:
        out.write(json.dumps(line) + "\n")


def register(state, dispatch_id="d-1"):
    register_obligation(state_dir=state, dispatch_id=dispatch_id, gate=GATE, project_id="proj")
    return obligation_path(state, dispatch_id)


def record(path):
    return json.loads(path.read_text())


def test_a_finished_build_stays_pending_and_is_written_once(state):
    path = register(state)
    receipt(state, "d-1")
    assert runner.run(state, write=False)["outcomes"][0]["action"] == "would_stay_pending"
    assert "never reviewed" in runner.run(state, write=False)["outcomes"][0]["detail"]
    assert runner.run(state)["pending_after"] == 1
    got = record(path)
    assert (got["status"], got["reason"], got.get("attempts") or 0) == ("pending", "build_ended_without_review", 0)
    assert got["reason_detail"] == "dispatch d-1 ended as a finished build and its work was never reviewed."
    first = path.read_bytes()
    for _ in range(100):
        runner.run(state)
    assert path.read_bytes() == first


@pytest.mark.parametrize("branch, live", [(True, False), (None, False), (False, None), (False, True)])
def test_a_marked_record_never_moves_or_escalates(state, monkeypatch, branch, live):
    path = register(state)
    receipt(state, "d-1")
    runner.run(state)
    first = path.read_bytes()
    monkeypatch.setattr(runner, "_branch_exists_on_github", lambda did, owner_repo, snapshot=None: branch)
    monkeypatch.setattr(runner, "_dispatch_is_live", lambda sd, did: live)
    monkeypatch.setattr(runner, "_STAY_PENDING_ESCALATION_ATTEMPTS", 1)
    assert runner.run(state)["outcomes"][0]["action"] == "pending" and path.read_bytes() == first
    monkeypatch.setattr(runner, "_resolve_github_owner_repo", lambda sd: None)
    monkeypatch.setattr(runner, "_UNRESOLVABLE_ESCALATION_ATTEMPTS", 1)
    assert runner.run(state)["outcomes"][0]["action"] == "pending" and path.read_bytes() == first


@pytest.mark.parametrize("lines", [
    [{"status": "failed"}], [{"status": "blocked"}], [{"task_class": "04_review"}], [{"task_class": "02_research"}],
    [{"task_class": None}], [{"task_class": "99_unknown"}], [{"status": "unknown"}], [{"project_id": "proj-2"}],
    [{"dispatch_id": "d-10"}], [{}, {"status": "failed"}], []])
def test_everything_else_is_retired_as_before(state, lines):
    path = register(state)
    for other in lines:
        receipt(state, **{"dispatch_id": "d-1", **other})
    runner.run(state)
    assert (record(path)["status"], record(path)["reason"]) == ("retired", "no_pr_branch_gone")


@pytest.mark.parametrize("damage", [
    {"status": None}, {"status": ""}, {"status": 3}, "no status", "torn line", "unreadable file"])
def test_a_receipt_without_an_answer_books_nothing(state, damage):
    path = register(state)
    ledger = state / "t0_receipts.ndjson"
    receipt(state, "d-1", status="failed")
    if damage == "unreadable file":
        ledger.unlink(), ledger.mkdir()
    elif damage == "torn line":
        ledger.open("a").write('{"event_type": "dispatch_governed", "dispatch_id": "d-1", "sta')
    elif damage == "no status":
        ledger.open("a").write('{"event_type": "dispatch_governed", "dispatch_id": "d-1"}\n')
    else:
        receipt(state, "d-1", **damage)
    before = path.read_bytes()
    outcome = runner.run(state)["outcomes"][0]
    assert outcome["action"] == "pending" and "receipts" in outcome["detail"] and path.read_bytes() == before


def test_a_receipt_beyond_the_read_limit_books_nothing(state, monkeypatch):
    path = register(state)
    receipt(state, "d-1")
    for n in range(20):
        receipt(state, f"other-{n}")
    monkeypatch.setattr(rs, "_BLOCK", 100), monkeypatch.setattr(rs, "_MOST_BYTES", 300)
    runner.run(state)
    assert record(path)["status"] == "pending" and not record(path).get("reason")


def test_a_later_verdict_is_booked(state, monkeypatch):
    path = register(state)
    receipt(state, "d-1")
    runner.run(state)
    report = state / "report.md"
    report.write_text("verdict")
    (state / "review_gates" / "results" / "d-1.json").write_text(json.dumps({
        "gate": GATE, "dispatch_id": "d-1", "status": "completed", "contract_hash": "abc", "report_path": str(report),
        "blocking_findings": [], "pr_number": 7, "commit_sha": "head1"}))
    monkeypatch.setattr(runner, "_get_pr_head_sha_for_gate", lambda pr: "head1")
    assert runner.run(state)["outcomes"][0]["action"] == "fulfilled"
    assert record(path)["status"] == "fulfilled"


def test_two_hundred_obligations_read_the_receipts_once(state, monkeypatch):
    for n in range(200):
        register(state, f"d-{n}"), receipt(state, f"d-{n}")
    reads, confirms = [], []
    real = rs._lines_back
    monkeypatch.setattr(rs, "_lines_back", lambda path: reads.append(path) or real(path))
    monkeypatch.setattr(runner, "_confirm_branch_live", lambda *a: confirms.append(a) or False)
    assert runner.run(state)["pending_after"] == 200
    assert (len(reads), confirms) == (1, [])
    runner.run(state)
    assert (len(reads), confirms) == (1, [])


def _hook_output(tmp_path, index):
    project = tmp_path / "project"
    (project / ".claude" / "terminals" / "T0").mkdir(parents=True)
    data = tmp_path / "vnx-data"
    (data / "state").mkdir(parents=True)
    (data / "state" / "t0_index.json").write_text(json.dumps(index))
    env = {**os.environ, "PROJECT_ROOT": str(project), "VNX_HOME": str(ROOT), "VNX_DATA_DIR": str(data),
           "VNX_DATA_DIR_EXPLICIT": "1", "VNX_SKIP_PROJECT_HOOK": "0", "VNX_SILENT_DEGRADED": "1",
           "VNX_PROJECT_ID": "proj", "HOME": str(tmp_path / "home")}
    env.pop("VNX_STATE_DIR", None)
    out = subprocess.run(["bash", str(ROOT / "hooks" / "sessionstart.sh")], cwd=str(project / ".claude" / "terminals" / "T0"),
                         env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("status, shown", [("silent", True), ("off", True), ("unmeasured", True), ("ok", False), (None, False)])
def test_the_session_start_shows_the_line(tmp_path, status, shown):
    index = {"review_silence": {"status": status, "line": "reviews: invented line"}} if status else {}
    assert ("reviews: invented line" in _hook_output(tmp_path, index)) is shown


def _doctor(state):
    return doctor._check_review_silence(state.parent.parent, state.parent)


def test_doctor_without_any_ledger_passes(state):
    assert (_doctor(state).name, _doctor(state).status) == ("reviews:silence", doctor.PASS)


@pytest.mark.parametrize("status, expected", [("ok", "PASS"), ("silent", "WARN"), ("off", "WARN"), ("unmeasured", "WARN")])
def test_doctor_on_each_state(state, monkeypatch, status, expected):
    monkeypatch.setattr(rs, "measure", lambda *a, **kw: {"status": status, "line": f"reviews: {status}"})
    got = _doctor(state)
    assert (got.status, got.detail) == (getattr(doctor, expected), f"reviews: {status}")


def test_doctor_measures_itself_and_touches_no_inbox(state):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for n in range(20):
        receipt(state, f"d-{n}", timestamp=now)
    got = _doctor(state)
    assert got.status == doctor.WARN and "20 builds" in got.detail
    assert sorted(p.name for p in state.iterdir()) == ["review_gates", "t0_receipts.ndjson"]


def test_doctor_turns_an_error_into_a_warning(state, monkeypatch):
    monkeypatch.setattr(rs, "measure", lambda *a, **kw: 1 / 0)
    got = _doctor(state)
    assert got.status == doctor.WARN and "ZeroDivisionError" in got.detail
