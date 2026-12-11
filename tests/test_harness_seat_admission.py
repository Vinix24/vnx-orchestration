"""Harness seat admission in observe mode (bouwer-sandbox P5a, plan-harness §6).

Only the external edges are patched: the claude CLI / boundary read (``current_values``), the
GateRunner's harness spawn, and the receipt emitters. The proof record, the health file and the
inbox ledger are real files under a tmp state dir.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(VNX_ROOT / "scripts"), str(VNX_ROOT / "scripts" / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gate_recorder
import gate_runner
import harness_sandbox_proof as proof
import harness_seat_admission as hsa
import operator_queue
from gate_runner import GateRunner

PID = "seat-test"
NOW = {"claude_cli_version": "2.0.0", "platform": "darwin", "os_version": "15.0",
       "boundary_digest": "d" * 64, "mechanism": "seatbelt"}
OLD = {**NOW, "claude_cli_version": "1.0.0"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    state_dir = tmp_path / ".vnx-data" / "state"
    (state_dir / "review_gates" / "requests").mkdir(parents=True)
    (state_dir / "review_gates" / "results").mkdir(parents=True)
    (tmp_path / ".vnx-data" / "unified_reports").mkdir()
    (tmp_path / ".vnx-project-id").write_text(PID + "\n", encoding="utf-8")
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    monkeypatch.delenv(hsa.ADMISSION_KEY, raising=False)
    monkeypatch.setattr(proof, "current_values", lambda: dict(NOW))
    monkeypatch.setattr(gate_runner, "_capture_main_checkout_state", lambda project_root, *a, **k: {"head": "main"})
    monkeypatch.setattr(gate_recorder, "emit_governance_receipt", lambda event, **fields: None)
    monkeypatch.setattr(gate_recorder, "publish_forge_check_run", lambda payload, **kw: None)
    spawns: List[str] = []
    monkeypatch.setattr(GateRunner, "_run_harness_lane_path",
                        lambda self, **kw: spawns.append(kw["gate"]) or {"status": "ran"})
    return {"state_dir": state_dir, "reports": tmp_path / ".vnx-data" / "unified_reports", "spawns": spawns}


def record(state_dir: Path, values: Dict[str, Any], verdict: str = "pass") -> None:
    with proof.locked(state_dir, PID) as writer:
        writer.started("r1", 99999, values, bound_usd=1.0, release=lambda: None)
        writer.result("r1", verdict, steps={}, cost_usd=None)


def run_gate(env, gate: str = "deepseek_gate") -> Dict[str, Any]:
    runner = GateRunner(state_dir=env["state_dir"], reports_dir=env["reports"])
    return runner.run(gate=gate, request_payload={"pr_number": 9, "commit_sha": "a" * 40, "prompt": "review"}, pr_number=9)


def health(env) -> Dict[str, Any]:
    return json.loads((env["state_dir"] / hsa.HEALTH_FILE).read_text(encoding="utf-8"))


def points(env, state: str = "open") -> List[Dict[str, Any]]:
    got = operator_queue.read_state(PID, state_dir=env["state_dir"])
    assert got["status"] == "ok"
    return [p for p in got["points"].values() if p["state"] == state]


def test_observe_signals_and_runs_the_seat(env):
    record(env["state_dir"], OLD)
    assert run_gate(env) == {"status": "ran"}
    assert env["spawns"] == ["deepseek_gate"]
    data = health(env)
    assert data["condition"] == "cli_version_changed" and data["mode"] == "observe"
    assert hsa.read_health(env["state_dir"])["freshness"] == "current"
    (point,) = points(env)
    assert len(point["vraag"]) <= 200 and "deepseek" in point["vraag"] and "cli_version_changed" in point["vraag"]


def test_enforce_refuses_the_seat_and_books_lane_unsandboxed(env, monkeypatch):
    monkeypatch.setenv(hsa.ADMISSION_KEY, "enforce")
    record(env["state_dir"], OLD)
    result = run_gate(env)
    assert env["spawns"] == []
    assert result["status"] == "not_executable" and result["reason"] == "lane_unsandboxed"
    assert "lane_unsandboxed:cli_version_changed" in result["reason_detail"]
    assert health(env)["mode"] == "enforce"
    assert len(points(env)) == 1


def test_enforce_admits_a_valid_seat(env, monkeypatch):
    monkeypatch.setenv(hsa.ADMISSION_KEY, "enforce")
    record(env["state_dir"], NOW)
    run_gate(env)
    assert env["spawns"] == ["deepseek_gate"] and health(env)["condition"] == "valid"


@pytest.mark.parametrize("value", ["", "bogus", "ENFORCE2"])
def test_unknown_mode_reads_as_observe(env, monkeypatch, value):
    monkeypatch.setenv(hsa.ADMISSION_KEY, value)
    assert hsa.read_mode(env["state_dir"], PID) == "observe"


def test_other_gates_are_admitted_without_signals(env):
    admission = hsa.admit(env["state_dir"], PID, "codex_gate")
    assert admission.admitted and not (env["state_dir"] / hsa.HEALTH_FILE).exists()


def test_no_record_and_changed_values(env):
    assert hsa.admit(env["state_dir"], PID, "deepseek_gate").condition == "proof_missing"
    record(env["state_dir"], {**NOW, "platform": "linux"})
    admission = hsa.admit(env["state_dir"], PID, "deepseek_gate")
    assert (admission.admitted, admission.condition) == (False, "platform_changed")
    assert admission.refusal == "lane_unsandboxed:platform_changed"


@pytest.mark.parametrize("field", list(proof.CHANGED))
@pytest.mark.parametrize("bad", ["missing", None, 7, ""])
def test_a_recorded_field_that_is_missing_or_malformed_is_proof_unknown(env, field, bad):
    values = dict(NOW)
    record(env["state_dir"], values)
    path = env["state_dir"] / proof.RECORD
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        if bad == "missing":
            row.pop(field)
        else:
            row[field] = bad
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert hsa.admit(env["state_dir"], PID, "deepseek_gate").condition == "proof_unknown"


@pytest.mark.parametrize("verdict, condition", [("fail", "proof_failed"), ("unknown", "proof_unknown")])
def test_verdicts_that_are_not_pass_do_not_admit(env, verdict, condition):
    record(env["state_dir"], NOW, verdict)
    assert hsa.admit(env["state_dir"], PID, "deepseek_gate").condition == condition


def test_a_torn_record_is_record_unreadable(env):
    record(env["state_dir"], NOW)
    with (env["state_dir"] / proof.RECORD).open("a") as handle:
        handle.write("{not json\n")
    assert hsa.admit(env["state_dir"], PID, "deepseek_gate").condition == "record_unreadable"


@pytest.mark.parametrize("error, condition", [
    (proof.ProofRefused("cli_version_unreadable: exit 1"), "cli_version_unreadable"),
    (proof.ProofRefused("proof_unknown: boundary digest unreadable: x"), "proof_unknown"),
    (RuntimeError("boom"), "proof_unknown")])
def test_unreadable_current_values_replace_a_changed_result(env, monkeypatch, error, condition):
    record(env["state_dir"], OLD)

    def broken():
        raise error

    monkeypatch.setattr(proof, "current_values", broken)
    assert hsa.admit(env["state_dir"], PID, "deepseek_gate").condition == condition
    assert health(env)["current"] is None


def test_glm_is_refused_with_any_record_and_observe_still_runs_it(env):
    record(env["state_dir"], NOW)
    admission = hsa.admit(env["state_dir"], PID, "glm_gate")
    assert (admission.admitted, admission.condition) == (False, "glm_refused")
    assert admission.refusal == "lane_unsandboxed:glm_refused"
    assert run_gate(env, "glm_gate") == {"status": "ran"} and env["spawns"] == ["glm_gate"]
    assert health(env)["condition"] == "glm_refused" and len(points(env)) == 1


def test_health_is_stale_when_missing_old_future_or_incomplete(env):
    sdir, now = env["state_dir"], datetime.now(timezone.utc)
    assert hsa.read_health(sdir)["freshness"] == "stale"
    path = sdir / hsa.HEALTH_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{bad")
    assert hsa.read_health(sdir)["freshness"] == "stale"

    def write(**data):
        path.write_text(json.dumps(data))
        return hsa.read_health(sdir, now=now)["freshness"]

    ok = {"written_at": now.isoformat(), "condition": "valid"}
    assert write(**ok) == "current"
    assert write(condition="valid") == "stale"
    assert write(**{**ok, "written_at": "yesterday"}) == "stale"
    assert write(**{**ok, "written_at": "2026-12-01T10:00:00"}) == "stale"  # naive
    assert write(**{**ok, "written_at": (now + timedelta(minutes=5)).isoformat()}) == "stale"
    assert write(**{**ok, "written_at": (now - timedelta(hours=25)).isoformat()}) == "stale"
    assert write(written_at=now.isoformat()) == "stale"
    assert write(**{**ok, "condition": None}) == "stale"


def test_inbox_opens_once_and_closes_only_on_a_valid_current_record(env):
    sdir = env["state_dir"]
    record(sdir, OLD)
    hsa.admit(sdir, PID, "deepseek_gate")
    hsa.admit(sdir, PID, "deepseek_gate")
    assert len(points(env)) == 1
    with proof.locked(sdir, PID) as writer:  # a probe started line, a result for a run of the old version
        writer.started("r2", 99998, OLD, bound_usd=1.0, release=lambda: None)
        writer.result("r2", "pass", steps={}, cost_usd=None)
    hsa.admit(sdir, PID, "deepseek_gate")
    assert len(points(env)) == 1 and points(env, "beantwoord") == []
    with proof.locked(sdir, PID) as writer:
        writer.started("r3", 99997, NOW, bound_usd=1.0, release=lambda: None)
    assert hsa.admit(sdir, PID, "deepseek_gate").condition == "proof_started_last"  # not valid: a second item
    assert len(points(env)) == 2 and points(env, "beantwoord") == []
    with proof.locked(sdir, PID) as writer:
        writer.started("r4", 99996, NOW, bound_usd=1.0, release=lambda: None)
        writer.result("r4", "pass", steps={}, cost_usd=None)
    assert hsa.admit(sdir, PID, "deepseek_gate").condition == "valid"
    assert points(env) == []
    closed = points(env, "beantwoord")
    assert len(closed) == 2 and all("2.0.0" in p["bewijs"] for p in closed)


def test_a_new_tuple_opens_a_new_item(env, monkeypatch):
    sdir = env["state_dir"]
    record(sdir, OLD)
    hsa.admit(sdir, PID, "deepseek_gate")
    monkeypatch.setattr(proof, "current_values", lambda: {**NOW, "claude_cli_version": "3.0.0"})
    hsa.admit(sdir, PID, "deepseek_gate")
    assert len(points(env)) == 2


def test_a_valid_deepseek_proof_leaves_the_glm_item_open(env):
    sdir = env["state_dir"]
    record(sdir, NOW)
    hsa.admit(sdir, PID, "glm_gate")
    assert hsa.admit(sdir, PID, "deepseek_gate").condition == "valid"
    still_open = points(env)
    assert len(still_open) == 1 and f":{hsa.GLM_REFUSED}:" in still_open[0]["ref"]
    assert points(env, "beantwoord") == []
