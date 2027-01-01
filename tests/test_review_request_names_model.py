"""A ``review_gate_request`` line names the model the seat runs (OI-3846, ADR-119 decision 2)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
for _path in (VNX_ROOT / "scripts", VNX_ROOT / "scripts" / "lib", VNX_ROOT / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import gate_request_handler
import gate_runner
import review_gate_manager
import review_stack_support
from gate_lane_contract import MODEL_DEFAULTS, gate_model
from identity_block import model_fields
from providers import provider_registry

PR, BRANCH, HEAD = review_stack_support.PR, review_stack_support.BRANCH, review_stack_support.HEAD_SHA
CODEX_ENV = ("VNX_CODEX_HEADLESS_MODEL", "VNX_CODEX_MODEL")
MODEL_ENV = {gate: MODEL_DEFAULTS[gate][0] for gate in ("deepseek_gate", "kimi_gate", "glm_gate", "claude_gate")}
MODEL_ENV["codex_gate"] = CODEX_ENV[0]


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = review_stack_support.build_project_store(tmp_path, monkeypatch)
    review_stack_support.pin_legacy_review_config(monkeypatch)
    for name in (*MODEL_ENV.values(), *CODEX_ENV):
        monkeypatch.delenv(name, raising=False)  # after the pin: it sets the deepseek variable
    monkeypatch.setenv("VNX_PROVIDER_SWITCH_FILE", str(tmp_path / "providers.json"))
    monkeypatch.setattr(gate_request_handler, "get_pr_base_branch", lambda _pr: "")
    monkeypatch.setattr(gate_request_handler, "get_pr_head_sha", lambda _pr: HEAD)
    monkeypatch.setattr(gate_request_handler, "gate_is_available", lambda *a, **k: True)
    monkeypatch.setattr(review_gate_manager.ReviewGateManager, "_codex_headless_available", lambda _self: True)
    # The door refuses kimi as a seat (ADR-100 decision 5); its line is still the emitter's to name.
    monkeypatch.setattr(review_gate_manager.ReviewGateManager, "_seat_switch_refusal", lambda _self, _gate: None)
    return store


def _request(gate):
    result = review_gate_manager.ReviewGateManager().request_reviews(
        pr_number=PR, branch=BRANCH, review_stack=[gate], risk_class="medium",
        changed_files=["scripts/a.py"], mode="per_pr", dispatch_id="dlv-names-model", head_sha=HEAD)
    (payload,) = result["requested"]
    assert (payload["gate"], payload["status"]) == (gate, "requested"), payload
    return payload


def _lines(env):
    text = (env["state_dir"] / "t0_receipts.ndjson").read_text(encoding="utf-8")
    return [r for r in map(json.loads, text.splitlines()) if r.get("event_type") == "review_gate_request"]


def _assert_names(line, gate):
    model = gate_model(gate)
    assert model, gate
    assert (line["model"], line["model_raw"]) == (model_fields(model)["model"], model)


@pytest.mark.parametrize("override", [None, "set-by-variable"])
@pytest.mark.parametrize("gate", sorted(MODEL_ENV))
def test_a_new_request_line_names_the_seats_model(env, monkeypatch, gate, override):
    if override:
        monkeypatch.setenv(MODEL_ENV[gate], override)
    _request(gate)
    (line,) = _lines(env)
    _assert_names(line, gate)
    if override:
        assert line["model_raw"] == override


def test_the_same_request_twice_is_one_line(env):
    _request("kimi_gate")
    _request("kimi_gate")
    (line,) = _lines(env)
    _assert_names(line, "kimi_gate")


def test_the_codex_record_gives_no_pin_to_a_later_run(env, monkeypatch):
    _request("codex_gate")
    (line,) = _lines(env)
    _assert_names(line, "codex_gate")
    record = json.loads((env["requests_dir"] / f"pr-{PR}-codex_gate.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(provider_registry, "resolve_codex_model",
                        lambda explicit=None, **_kw: explicit or "the-new-default")

    runner = gate_runner.GateRunner.__new__(gate_runner.GateRunner)
    cmd = runner._build_gate_cmd("codex_gate", "codex", record)

    assert 'model="the-new-default"' in cmd


def test_a_takeover_names_the_model_of_the_substitute(env):
    exhausted = {
        "gate": "kimi_gate", "pr_number": PR, "status": "unavailable", "reason": "dispatch_error",
        "residual_risk": "Error code: 403 - {'type': 'access_terminated_error'}",
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "branch": BRANCH, "commit_sha": HEAD,
    }
    (env["results_dir"] / f"pr-{PR}-kimi_gate.json").write_text(json.dumps(exhausted), encoding="utf-8")

    advanced = review_gate_manager.ReviewGateManager()._advance_seat(
        {"seat": "kimi_gate", "gate": "kimi_gate", "status": "requested"}, {}, pr_number=PR, branch=BRANCH,
        risk_class="medium", changed_files=["scripts/a.py"], mode="per_pr",
        dispatch_id="dlv-names-model", head_sha=HEAD)

    assert advanced and advanced["gate"] != "kimi_gate", advanced
    (line,) = _lines(env)
    _assert_names(line, advanced["gate"])
    assert gate_model(advanced["gate"]) != gate_model("kimi_gate")
