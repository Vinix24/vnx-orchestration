"""AG-1f1: resolve the tenant before the door can start any work."""
import json
import os
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import dispatch_cli as door
from project_scope import TenantUnresolved


@pytest.fixture(autouse=True)
def isolated_project(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("VNX_") or key == "PROJECT_ROOT":
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("VNX_DATA_HOME", str(tmp_path / "counters"))
    monkeypatch.chdir(tmp_path)


def test_no_source_refuses_and_counts(tmp_path, caplog):
    with pytest.raises(TenantUnresolved, match="vnx init.*VNX_PROJECT_ID"):
        door._resolve_data_dir()
    assert "project_id_unresolved" in caplog.text
    record = json.loads((tmp_path / "counters/skip_metrics.ndjson").read_text())
    assert (record["context"], record["reason"]) == ("door", "project_id_unresolved")
    assert not (tmp_path / ".vnx-data/vnx-dev").exists()
    from argparse import Namespace
    from provider_dispatch import _resolve_receipt_role
    assert _resolve_receipt_role(Namespace(role="backend-developer", dispatch_id="ag1f1-role"), tmp_path) == "backend-developer"


@pytest.mark.parametrize("source", ["explicit", "env", "marker", "store"])
def test_resolved_data_dir(tmp_path, monkeypatch, source):
    if source == "env":
        monkeypatch.setenv("VNX_PROJECT_ID", "other")
    elif source == "marker":
        (tmp_path / ".vnx-project-id").write_text("other\n")
    elif source == "store":
        monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / ".vnx-data/other"))
    assert door._resolve_data_dir("other" if source == "explicit" else None) == tmp_path / ".vnx-data/other"


def test_subprocess_refuses_before_spawn(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["subprocess_dispatch", "--terminal-id", "T1",
                                        "--dispatch-id", "ag1f1-test", "--instruction", "Check identity"])
    with patch("subprocess.Popen") as spawn:
        with pytest.raises(SystemExit) as exc:
            runpy.run_module("subprocess_dispatch", run_name="__main__")
    assert exc.value.code != 0
    spawn.assert_not_called()
    assert "vnx init" in capsys.readouterr().err
    assert json.loads((tmp_path / "counters/skip_metrics.ndjson").read_text())["context"] == "door"


@pytest.mark.parametrize("value", ["missing", None, "", "..", "/other", [], "UNKNOWN"])
def test_invalid_or_absent_spec_refuses_before_lane(tmp_path, value, capsys):
    from test_run_dispatch_routing_and_gate_steps import _make_bundle_spec

    _, path = _make_bundle_spec(tmp_path)
    raw = json.loads(path.read_text())
    raw["project_id"] = value
    if value == "missing":
        del raw["project_id"]
    path.write_text(json.dumps(raw))
    with patch.object(door, "_run_lane") as lane, patch("subprocess.Popen") as spawn:
        assert door.main(["--spec-file", str(path)]) == 1
    lane.assert_not_called()
    spawn.assert_not_called()
    assert "project_id_unresolved" in capsys.readouterr().err


@pytest.mark.parametrize("source", ["explicit", "marker"])
def test_project_reaches_bundle_and_plan(tmp_path, monkeypatch, source):
    from dispatch_bridge import stage_spec_bundle
    from dispatch_plan import compile_plan
    from dispatch_spec import validate
    from test_dispatch_plan import _healthy_snapshot

    if source == "marker":
        (tmp_path / ".vnx-project-id").write_text("other\n")
    path = stage_spec_bundle(
        instruction_text="Check project identity", dispatch_id="ag1f1-project",
        role="backend-developer", target_slot="T1", provider="claude", model="sonnet",
        project_id="other" if source == "explicit" else None, data_dir=tmp_path / "store",
    )
    assert json.loads(path.read_text())["project_id"] == "other"
    spec = door.load_spec(path)
    assert door._resolve_door_authority(path, spec.project_id)[0] == "other"
    plan = compile_plan(validate(spec, project_id="other", repo_root=door._resolve_repo_root()), _healthy_snapshot())
    assert plan.project_id == "other"


def test_store_conflict_and_read_failure_stay_visible(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / ".vnx-data/other"))
    monkeypatch.setenv("VNX_PROJECT_ID", "foreign")
    with pytest.raises(TenantUnresolved, match="conflict"):
        door._resolve_data_dir()
    with patch.object(Path, "resolve", side_effect=OSError("unreadable")):
        with pytest.raises(TenantUnresolved, match="unreadable"):
            door._resolve_data_dir()


def test_explicit_id_and_data_root_keep_precedence(tmp_path, monkeypatch):
    monkeypatch.setenv("VNX_PROJECT_ID", "foreign")
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "external"))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    assert door._resolve_data_dir("other") == tmp_path / "external"


def test_reopen_lane_refuses_without_project(capsys):
    assert door.main(["--reopen-lane", "codex", "--reopen-reason", "retry"]) == 1
    assert "project_id_unresolved" in capsys.readouterr().err


def test_marker_fills_missing_spec_project(tmp_path):
    from test_run_dispatch_routing_and_gate_steps import _make_bundle_spec

    _, path = _make_bundle_spec(tmp_path)
    raw = json.loads(path.read_text())
    del raw["project_id"]
    path.write_text(json.dumps(raw))
    (tmp_path / ".vnx-project-id").write_text("other\n")
    spec, project_id, _, data, _ = door._load_door_input(path, None)
    assert spec.project_id == project_id == "other"
    assert data == path.parents[3]


@pytest.mark.parametrize("stage_only", [False, True])
def test_bridge_surfaces_refusal(tmp_path, capsys, stage_only):
    import dispatch_bridge as bridge

    instruction = tmp_path / "instruction.md"
    instruction.write_text("Check identity")
    if stage_only:
        code = bridge.main(["stage", "--dispatch-id", "ag1f1-bridge", "--role", "backend-developer",
                            "--slot", "T1", "--instruction", str(instruction)])
    else:
        code = bridge.bridge_dispatch(instruction_text="Check identity", dispatch_id="ag1f1-bridge",
                                      role="backend-developer", target_slot="T1")
    assert code == 1
    assert "vnx init" in capsys.readouterr().err
