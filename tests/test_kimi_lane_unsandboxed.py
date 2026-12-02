"""ADR-100 decision 5: the door refuses kimi as builder and as reviewer seat (`lane_unsandboxed`).

Build route: ``compile_plan`` (the single decision point of the door) rejects ``provider=kimi``
before any lane or spawn is chosen. Reviewer seat: ``provider_switch.decide("kimi_gate")`` is
refused, and the seat walk books it through the same writers as ``provider_switched_off`` with
the reason ``lane_unsandboxed``. Nothing here launches a process.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(VNX_ROOT / "scripts"), str(VNX_ROOT / "scripts" / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config_registry as cr
from review_stack_support import pin_legacy_review_config

HEAD = "c" * 40
PR = 7411
REASON = "lane_unsandboxed"
SWITCHED_OFF = "provider_switched_off"
_INSTRUCTION = "# build\n\nDo the work.\n"
CHAIN = "VNX_REVIEW_GATE_TAKEOVER_CHAIN"


def _compile(tmp_path: Path, provider):
    from dispatch_plan import RuntimeSnapshot, compile_plan
    from dispatch_spec import DispatchSpec, ValidatedSpec

    ifile = tmp_path / "instruction.md"
    ifile.write_text(_INSTRUCTION, encoding="utf-8")
    spec = DispatchSpec(
        schema_version=1, project_id="vnx-dev", dispatch_id="s6-kimi-001", staging_id="staging-001",
        instruction_file=ifile, role="backend-developer", target_slot="T1", gate="codex_gate",
        dispatch_paths=(), provider=provider,
    )
    slots = ["T0", "T1", "T2", "T3"]
    snapshot = RuntimeSnapshot(
        staging_promoted=True, target_health={s: "healthy" for s in slots},
        target_capable={s: True for s in slots}, model_pins={},
        claude_serial_enabled=True, constraint_verdicts=(), claude_api_metered=False,
    )
    vspec = ValidatedSpec(spec=spec, instruction_text=_INSTRUCTION, normalized_paths=(),
                          instruction_sha256=hashlib.sha256(_INSTRUCTION.encode()).hexdigest())
    return compile_plan(vspec, snapshot)


@pytest.mark.parametrize("provider_name, refused", [("KIMI", True), ("CLAUDE", False)])
def test_build_route_refuses_kimi_only_and_spawns_nothing(tmp_path, monkeypatch, provider_name, refused):
    from dispatch_plan import ExecutionPlan, Reject
    from dispatch_spec import Provider

    spawned: List[Any] = []
    if refused:  # the claude plan may probe its environment; only the refused route must never spawn
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a) or pytest.fail("spawned"))
    result = _compile(tmp_path, getattr(Provider, provider_name))

    if refused:
        assert isinstance(result, Reject) and not isinstance(result, ExecutionPlan)
        assert result.code == REASON and "ADR-100 decision 5" in result.reason
    else:
        assert isinstance(result, ExecutionPlan)
    assert spawned == []


@pytest.fixture(autouse=True)
def _clean_config(monkeypatch):
    import config_runtime as crt
    for key in list(cr.CONFIG_REGISTRY):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(f"VNX_OVERRIDE_{cr._bare(key)}", raising=False)
    monkeypatch.setenv("VNX_MORNING_PAUSE_ENABLED", "false")
    for key in [k for k in os.environ if k.startswith("VNX_OVERRIDE_PROVIDER_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    for reset in (crt._wired_for.clear, lambda: cr.set_db_resolver(None), lambda: cr.set_default_project_id(None)):
        reset()
    yield
    for reset in (crt._wired_for.clear, lambda: cr.set_db_resolver(None), lambda: cr.set_default_project_id(None)):
        reset()


@pytest.fixture
def store(tmp_path, monkeypatch):
    project_root = tmp_path / "project"
    data_dir = project_root / ".vnx-data"
    state_dir = data_dir / "state"
    reports_dir = data_dir / "unified_reports"
    for d in (state_dir / "review_gates" / "requests", state_dir / "review_gates" / "results", reports_dir):
        d.mkdir(parents=True, exist_ok=True)
    (project_root / ".vnx-project-id").write_text("kimi-test\n", encoding="utf-8")
    env = {
        "VNX_HOME": str(VNX_ROOT), "PROJECT_ROOT": str(project_root),
        "VNX_DATA_DIR": str(data_dir), "VNX_DATA_DIR_EXPLICIT": "1",
        "VNX_STATE_DIR": str(state_dir), "VNX_REPORTS_DIR": str(reports_dir),
        "VNX_DISPATCH_DIR": str(data_dir / "dispatches"), "VNX_LOGS_DIR": str(data_dir / "logs"),
        "VNX_PIDS_DIR": str(data_dir / "pids"), "VNX_LOCKS_DIR": str(data_dir / "locks"),
        "VNX_DB_DIR": str(data_dir / "database"),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(project_root)
    from review_seat_support import open_pr_in_ledger

    open_pr_in_ledger(state_dir, PR)
    import gate_recorder
    import gate_request_handler
    import review_gate_manager
    monkeypatch.setattr(gate_request_handler, "get_pr_head_sha", lambda pr_number: HEAD)
    monkeypatch.setattr(gate_recorder, "get_pr_head_sha", lambda pr_number: HEAD)
    monkeypatch.setattr(review_gate_manager, "emit_governance_receipt", lambda event, **f: None)
    monkeypatch.setattr(gate_recorder, "emit_governance_receipt", lambda event, **f: None)
    monkeypatch.setattr(gate_recorder, "publish_forge_check_run", lambda payload, **kw: None)
    pin_legacy_review_config(monkeypatch)
    return {"state_dir": state_dir, "reports_dir": reports_dir, "results_dir": state_dir / "review_gates" / "results"}


@pytest.fixture
def launches(monkeypatch):
    import review_gate_manager
    from atomic_io import atomic_write_json
    calls: List[str] = []

    def fake_dispatch_one_review(self, gate, pr_number, branch, risk_class, changed_files, mode, dispatch_id):
        calls.append(gate)
        payload = {"gate": gate, "status": "requested", "branch": branch, "pr_number": pr_number,
                   "commit_sha": HEAD, "dispatch_id": dispatch_id}
        atomic_write_json(self._request_path(gate, pr_number), payload)
        return payload

    monkeypatch.setattr(review_gate_manager.ReviewGateManager, "_dispatch_one_review", fake_dispatch_one_review)
    return calls


def _seats(stack) -> Dict[str, Dict[str, Any]]:
    import review_gate_manager
    result = review_gate_manager.ReviewGateManager().request_reviews(
        pr_number=PR, branch="feat/kimi", review_stack=stack, risk_class="medium",
        changed_files=["scripts/lib/gate_request_handler.py"], mode="per_pr", dispatch_id="20261202-s6-test",
    )
    return {p["gate"]: p for p in result["requested"]}


@pytest.mark.parametrize("override", [None, "on"])
def test_decide_refuses_kimi_gate_even_when_kimi_is_switched_on(monkeypatch, override):
    import provider_switch

    if override:
        monkeypatch.setenv("VNX_OVERRIDE_PROVIDER_KIMI", override)
    decision = provider_switch.decide("kimi_gate", consumer="test")

    assert not decision.allowed and decision.refusal_reason == REASON
    assert decision.detail().startswith(REASON + ":")


def test_other_gates_keep_their_decision():
    import provider_switch

    assert provider_switch.decide("codex_gate", consumer="test").allowed
    deepseek = provider_switch.decide("deepseek_gate", consumer="test")
    assert deepseek.allowed and deepseek.refusal_reason == SWITCHED_OFF


def test_stack_codex_kimi_runs_codex_never_kimi_and_books_the_reason(store, launches):
    by_gate = _seats(["codex_gate", "kimi_gate"])

    assert "kimi_gate" not in launches and launches[0] == "codex_gate"
    assert by_gate["codex_gate"]["status"] == "requested"
    successor = next(p for g, p in by_gate.items() if g not in ("codex_gate", "kimi_gate"))
    assert successor["takeover_from"] == "kimi_gate" and successor["takeover_reason"] == REASON
    [hop] = successor["takeover_path"]
    assert hop["gate"] == "kimi_gate" and hop["reason"] == REASON and hop["status"] == "disabled"


@pytest.mark.parametrize("standing_pass", [False, True])
def test_kimi_seat_without_successor_is_not_executable_and_never_pass(store, launches, monkeypatch, standing_pass):
    monkeypatch.setenv(CHAIN, "codex_gate,kimi_gate")
    if standing_pass:  # a kimi PASS on this very head must not hold the seat
        report = store["reports_dir"] / f"kimi_gate-pr{PR}.md"
        report.write_text("verdict\n", encoding="utf-8")
        (store["results_dir"] / f"pr-{PR}-kimi_gate.json").write_text(json.dumps({
            "gate": "kimi_gate", "pr_number": PR, "pr_id": str(PR), "status": "pass", "branch": "feat/kimi",
            "commit_sha": HEAD, "contract_hash": "0123456789abcdef", "report_path": str(report),
            "blocking_findings": [], "recorded_at": "2026-12-01T10:00:00Z",
            "dispatch_id": f"kimi-gate-pr{PR}-1790000000",
        }), encoding="utf-8")

    seat = _seats(["kimi_gate"])["kimi_gate"]

    assert launches == []
    assert seat["status"] == "not_executable" and seat["reason"] == REASON
    if not standing_pass:
        on_disk = json.loads((store["results_dir"] / f"pr-{PR}-kimi_gate.json").read_text(encoding="utf-8"))
        assert on_disk["status"] == "not_executable" and on_disk["reason"] == REASON


def test_gate_refusal_is_booked_with_the_new_reason(store):
    import gate_recorder

    refusal = gate_recorder.gate_switch_refusal("kimi_gate", state_dir=store["state_dir"])
    assert refusal is not None and refusal.refusal_reason == REASON != gate_recorder.PROVIDER_SWITCHED_OFF_REASON
    assert REASON in gate_recorder.NON_VERDICT_NOT_EXECUTABLE_REASONS
    assert REASON in gate_recorder.RUNNER_REFUSAL_NOT_EXECUTABLE_REASONS


def _chain(route) -> List[Any]:
    out = []
    while route is not None:
        out.append(route)
        route = route.fallback
    return out


@pytest.mark.parametrize("tier, providers", [
    ("tier-zero", ["deepseek-harness", "codex"]),
    ("tier-low", ["deepseek-harness", "codex"]),
    ("kimi-k3", ["codex"]),
])
def test_router_never_offers_kimi_as_an_automatic_candidate(tier, providers):
    from providers.smart_router.tier_routing import resolve_tier_route

    chain = _chain(resolve_tier_route(tier, env={"DEEPSEEK_API_KEY": "k"}))
    assert [r.provider for r in chain] == providers
    assert all(r.lane != "kimi_cli" for r in chain)


def _persist_kimi_pass(store) -> None:
    import review_rounds

    report = store["reports_dir"] / f"kimi_gate-pr{PR}.md"
    report.write_text("verdict\n", encoding="utf-8")
    (store["results_dir"] / f"pr-{PR}-kimi_gate.json").write_text(json.dumps({
        "gate": "kimi_gate", "project_id": "kimi-test", "pr_number": PR, "pr_id": str(PR), "status": "pass", "branch": "feat/kimi",
        "commit_sha": HEAD, "contract_hash": "0123456789abcdef", "report_path": str(report),
        "blocking_findings": [], "recorded_at": "2026-12-01T10:00:00Z", "dispatch_id": f"kimi-gate-pr{PR}-1790000000",
    }), encoding="utf-8")
    review_rounds.append_verdict(review_rounds.ledger_path(store["state_dir"] / "review_gates"), review_rounds.RoundLine(
        project_id="kimi-test", pr_number=PR, head_sha=HEAD, seat="kimi_gate", reviewer="kimi_gate", takeover_from="",
        verdict="pass", blocking_count=0, report_path=str(report), dispatch_id=f"kimi-gate-pr{PR}-1790000000",
        recorded_at="2026-12-01T10:00:00Z", branch="feat/kimi", source="gate"))


def test_persisted_kimi_pass_and_round_line_is_not_reported_as_the_seat_answer(store, launches, monkeypatch):
    monkeypatch.setenv(CHAIN, "codex_gate,kimi_gate")
    _persist_kimi_pass(store)
    seat = _seats(["kimi_gate"])["kimi_gate"]
    assert launches == [] and seat["status"] == "not_executable" and seat["reason"] == REASON


def test_persisted_kimi_pass_never_fills_a_seat_in_the_merge_evaluation(store):
    from review_seat_evaluation import evaluate_review_seats

    _persist_kimi_pass(store)
    evaluation = evaluate_review_seats(
        str(PR), store["results_dir"], branch="feat/kimi", project_id="kimi-test", head_sha=HEAD, seats=["kimi_gate"],
    )

    assert not evaluation.fills[0].filled
