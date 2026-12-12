"""Request-time takeover of an unadmitted harness seat (bouwer-sandbox P5b, OI-3338).

Only the spawn edges are patched (the harness dispatcher, the codex subprocess path, the branch
fetch) next to the CLI/boundary read and ``gh``. Request round, runner, proof record, records and
the merge door's seat evaluation are the real ones on a tmp store.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

import review_stack_support  # noqa: F401  (puts scripts/ and scripts/lib on sys.path)
from review_stack_support import BRANCH, HEAD_SHA, PR, build_project_store, isolate_config_registry
from review_seat_support import file_record_as

import gate_runner
import harness_sandbox_proof as proof
import harness_seat_admission as hsa

PID = "seat-takeover-test"
NOW = {"claude_cli_version": "2.0.0", "platform": "darwin", "os_version": "15.0",
       "boundary_digest": "d" * 64, "mechanism": "seatbelt"}
OLD = {**NOW, "claude_cli_version": "1.0.0"}
PASS_REPORT = 'Reviewed.\n\n```json\n{"verdict": "pass", "findings": [], "residual_risk": null}\n```\n'


@pytest.fixture(autouse=True)
def _clean_config_registry(monkeypatch):
    yield from isolate_config_registry(monkeypatch)


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = build_project_store(tmp_path, monkeypatch)
    (store["project_root"] / ".vnx-project-id").write_text(PID + "\n", encoding="utf-8")
    monkeypatch.setenv("VNX_OVERRIDE_DEFAULT_REVIEW_STACK", "codex_gate,deepseek_gate")
    monkeypatch.setenv("VNX_OVERRIDE_REVIEW_GATE_TAKEOVER_CHAIN", "codex_gate,deepseek_gate,claude_gate")
    monkeypatch.setenv("VNX_OVERRIDE_CI_GATE_REQUIRED", "0")
    monkeypatch.setenv("VNX_DEEPSEEK_GATE_MODEL", "deepseek-flash")
    monkeypatch.delenv(hsa.ADMISSION_KEY, raising=False)
    monkeypatch.setattr(proof, "current_values", lambda: dict(NOW))
    store["spawns"] = _patch_spawns(monkeypatch, store)
    store["admits"] = []
    real_admit = hsa.admit
    monkeypatch.setattr(hsa, "admit", lambda s, p, gate: store["admits"].append(gate) or real_admit(s, p, gate))
    return store


def _patch_spawns(monkeypatch, store) -> List[str]:
    import gate_request_handler
    import review_gate_manager

    spawns: List[str] = []

    def dispatcher(gate, *args, **kwargs):
        return lambda provider, model, prompt, dispatch_id: spawns.append(gate) or PASS_REPORT

    def codex(self, *, gate, pr_number, request_payload, **kwargs):
        spawns.append(gate)
        report = store["reports_dir"] / "codex-pass.md"
        report.write_text(PASS_REPORT, encoding="utf-8")
        record: Dict[str, Any] = {
            "gate": gate, "pr_id": str(pr_number), "pr_number": pr_number, "status": "completed",
            "branch": BRANCH, "commit_sha": HEAD_SHA, "contract_hash": "c" * 16, "report_path": str(report),
            "blocking_findings": [], "advisory_findings": [], "recorded_at": "2026-12-12T10:00:00Z",
        }
        file_record_as(store["results_dir"], record, gate)
        return record

    monkeypatch.setattr(gate_runner, "_build_harness_lane_dispatcher", dispatcher)
    monkeypatch.setattr(gate_runner.GateRunner, "_resolve_prompt", lambda self, gate, payload: "review")  # no gh
    monkeypatch.setattr(gate_runner, "fetch_branch", lambda *a, **k: None)
    monkeypatch.setattr(gate_runner, "_capture_main_checkout_state", lambda *a, **k: {"head": "main"})
    monkeypatch.setattr(gate_runner.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(gate_runner.GateRunner, "_run_subprocess_path", codex)
    monkeypatch.setattr(
        gate_request_handler.GateRequestHandlerMixin, "_codex_headless_available", lambda self: True)
    monkeypatch.setattr(review_gate_manager, "emit_governance_receipt", lambda event, **fields: None)
    return spawns


def _record_proof(env, values: Dict[str, Any]) -> None:
    with proof.locked(env["state_dir"], PID) as writer:
        writer.started("r1", 99999, values, bound_usd=1.0, release=lambda: None)
        writer.result("r1", "pass", steps={}, cost_usd=None)


def _run_round() -> Dict[str, Any]:
    import review_gate_manager

    return review_gate_manager.ReviewGateManager().request_and_execute(
        pr_number=PR, branch=BRANCH, risk_class="high",
        changed_files=["scripts/lib/claude_sandbox.py"], mode="per_pr",
        dispatch_id="20261212-p5b-seat-takeover",
    )


def _hops(env) -> List[Dict[str, Any]]:
    hops: List[Dict[str, Any]] = []
    for path in env["requests_dir"].glob("*.json"):
        hops.extend(json.loads(path.read_text(encoding="utf-8")).get("takeover_path") or [])
    return hops


def test_enforce_passes_the_unadmitted_seat_over_and_the_next_seat_fills_it(env, monkeypatch):
    import pr_merge

    monkeypatch.setenv(hsa.ADMISSION_KEY, "enforce")
    _record_proof(env, OLD)

    _run_round()

    assert env["spawns"].count("deepseek_gate") == 0
    assert env["spawns"].count("claude_gate") == 1
    (hop,) = _hops(env)
    assert (hop["gate"], hop["reason"]) == ("deepseek_gate", "lane_unsandboxed")
    assert "lane_unsandboxed:cli_version_changed" in hop["detail"]
    verdict = pr_merge._review_seats_verdict(
        PR, "codex_gate", env["state_dir"], branch=BRANCH, head_sha=HEAD_SHA, b3_override=None)
    seats = verdict["review_seats"]
    assert verdict["verdict"] == "GO", verdict
    assert seats["filled_by"]["deepseek_gate"] == "claude_gate" and seats["unfilled"] == [], seats


def test_observe_dispatches_the_seat_without_a_hop_and_admits_once(env):
    _record_proof(env, OLD)

    _run_round()

    assert env["spawns"].count("deepseek_gate") == 1 and env["spawns"].count("claude_gate") == 0
    assert _hops(env) == []
    assert env["admits"].count("deepseek_gate") == 1


def test_enforce_with_a_valid_record_dispatches_the_seat(env, monkeypatch):
    monkeypatch.setenv(hsa.ADMISSION_KEY, "enforce")
    _record_proof(env, NOW)

    _run_round()

    assert env["spawns"].count("deepseek_gate") == 1 and env["spawns"].count("claude_gate") == 0
    assert _hops(env) == []
