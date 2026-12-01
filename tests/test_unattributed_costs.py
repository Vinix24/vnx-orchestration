"""ADR-094: caller identity or the machine-wide unattributed ledger."""
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/lib"))
import harness_run_cost as harness
import cost_ledger
import project_id_refusals as refusals
import provider_costs as costs


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "operator-home"))
    monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / ".vnx-data"))
    for key in ("VNX_PROJECT_ID", "VNX_DATA_DIR", "VNX_DATA_DIR_EXPLICIT", "VNX_STATE_DIR"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path / ".vnx-data"


@pytest.mark.parametrize("ambient", [None, "other"])
@pytest.mark.parametrize("pid", [None, "", 42, "../other", "/other", "UNKNOWN"])
def test_unresolved_never_uses_environment(home, monkeypatch, caplog, ambient, pid):
    if ambient:
        monkeypatch.setenv("VNX_PROJECT_ID", ambient)
    costs.emit_provider_cost("codex", "gpt-5.5", 10, 5, 1.25, "dispatch-1", project_id=pid)
    event = json.loads((home / refusals.UNATTRIBUTED_LEDGER_NAME).read_text())
    assert costs.caller_costs_path(pid) == home / refusals.UNATTRIBUTED_LEDGER_NAME
    assert "project_id" not in event
    assert (event["dispatch_id"], event["provider"], event["model"]) == ("dispatch-1", "codex", "gpt-5.5")
    assert (event["input_tokens"], event["output_tokens"]) == (10, 5)
    assert event["cwd"] == str(Path.cwd()) and event["reason"] == "project_id_unresolved"
    assert "project_id_unresolved" in caplog.text
    assert not (home / "other").exists() and not (home / "vnx-dev").exists()
    assert refusals.project_id_refusal_section(home)["total"] == 1


def test_concurrent_unattributed_and_doctor(home):
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda ref: costs.emit_provider_cost("codex", "gpt-5.5", 1, 2, 1.25, ref), ["a", "b"]))
    path = home / refusals.UNATTRIBUTED_LEDGER_NAME
    assert costs.ledger_lock_path(path).is_file()
    with path.open("a") as stream:
        stream.write(json.dumps({"timestamp": (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(),
                                 "cost_usd_estimate": 9}) + "\n{bad json\n")
    section = refusals.project_id_refusal_section(home)
    assert section["unattributed"] == {"ledger": True, "count": 2, "amount_usd": 2.5, "unreadable": 1}
    assert refusals.format_section(section)[0] == "warn"


def test_explicit_project_wins(home, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "other")
    costs.emit_provider_cost("codex", "gpt-5.5", 10, 5, 1.25, "dispatch-1", project_id="caller")
    assert json.loads(costs.costs_path_in(home / "caller").read_text())["project_id"] == "caller"
    assert harness.ledger_project_id(home / "caller/state") == "caller"
    assert harness.ledger_project_id(home / "unstructured") is None


@pytest.mark.parametrize("pid", [None, "", 42, "UNKNOWN", object()])
def test_harness_keeps_unattributed_run(home, monkeypatch, pid):
    monkeypatch.setenv("VNX_PROJECT_ID", "other")
    now = datetime.now(timezone.utc)
    run = harness.BuilderRun("deepseek-harness", "deepseek-v4-pro", now, now, spawn_refused="refused")
    record = harness.record_builder_run(run, project_id=pid, producer="builder", dispatch_id="dispatch-1")
    assert record["run_id"] == "builder:dispatch-1:1" and "project_id" not in record
    assert record["tokens"] == dict.fromkeys(harness.LEDGER_TOKEN_FIELDS, 0)
    assert json.loads((home / refusals.UNATTRIBUTED_LEDGER_NAME).read_text()) == record
    assert refusals.project_id_refusal_section(home)["unattributed"]["count"] == 1


@pytest.mark.parametrize("amount", [None, "unknown", float("nan"), True])
def test_doctor_never_treats_unknown_amount_as_zero(home, amount):
    home.mkdir()
    (home / refusals.UNATTRIBUTED_LEDGER_NAME).write_text(json.dumps({
        "timestamp": datetime.now(timezone.utc).isoformat(), "cost_usd_estimate": amount}) + "\n")
    assert refusals.project_id_refusal_section(home)["unattributed"]["unreadable"] == 1


def test_symlink_and_write_failure_stay_visible(home, tmp_path, caplog):
    home.mkdir()
    (home / "alias").symlink_to(tmp_path, target_is_directory=True)
    assert costs.cost_project_id("alias") is None
    (home / refusals.UNATTRIBUTED_LEDGER_NAME).mkdir()
    costs.emit_provider_cost("codex", "gpt-5.5", 1, 2, 0.1)
    assert "unattributed cost write failed" in caplog.text
    section = refusals.project_id_refusal_section(home)
    assert section["errors"] and refusals.format_section(section)[0] == "warn"


def test_unattributed_pricing_failure_keeps_the_run(home, monkeypatch):
    def unreadable(*args):
        raise OSError("price registry unreadable")
    monkeypatch.setattr(cost_ledger, "_resolve_cost", unreadable)
    now = datetime.now(timezone.utc)
    run = harness.BuilderRun("deepseek-harness", "deepseek-v4-pro", now, now, spawn_refused="refused")
    record = harness.record_builder_run(run, project_id=None, producer="builder", dispatch_id="dispatch-1")
    assert record["cost_usd"] is None and "registry unreadable" in record["pricing_error"]
    assert json.loads((home / refusals.UNATTRIBUTED_LEDGER_NAME).read_text()) == record


def test_unattributed_nonfinite_json_is_reported(home, caplog):
    costs.emit_provider_cost("codex", "gpt-5.5", 1, 2, float("nan"))
    assert "unattributed cost write failed" in caplog.text
    assert not (home / refusals.UNATTRIBUTED_LEDGER_NAME).exists()
