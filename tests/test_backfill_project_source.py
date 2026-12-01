"""AG-1g2: selected stores never borrow the operator's default tenant."""
import importlib
import json
import os
from pathlib import Path
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
for directory in ("scripts", "scripts/lib", "scripts/f39", "dashboard"):
    sys.path.insert(0, str(ROOT / directory))

from project_scope import TenantUnresolved
from test_backfill_dispatch_metadata import _mk_db
from test_planning_api import _seed_db


@pytest.fixture(params=[("missing", None), ("empty", ""), ("env", "other"), ("invalid", "../bad"),
                        ("marker", None), ("layout", None), ("marker", "other"), ("layout", "other"),
                        ("marker-conflict", "vnx-dev"), ("layout-conflict", "vnx-dev")], ids=lambda case: "-".join(map(str, case)))
def store(request, tmp_path, monkeypatch):
    source, env = request.param
    for key in list(os.environ):
        if key.startswith("VNX_") or key == "PROJECT_ROOT":
            monkeypatch.delenv(key)
    root = tmp_path / ".vnx-data" / "other" if source.startswith("layout") else tmp_path
    state = root / "state"
    state.mkdir(parents=True)
    monkeypatch.chdir(root)
    for key, value in {"HOME": str(tmp_path / "home"), "VNX_STATE_DIR": str(state),
                       "VNX_DATA_DIR": str(root), "VNX_DATA_DIR_EXPLICIT": "1"}.items():
        monkeypatch.setenv(key, value)
    if env is not None:
        monkeypatch.setenv("VNX_PROJECT_ID", env)
    if source.startswith("marker"):
        (root / ".vnx-project-id").write_text("other\n")
    return state, source in {"missing", "empty", "invalid"} or source.endswith("conflict")


@pytest.mark.parametrize("explicit", [None, "other", "/bad"])
@pytest.mark.parametrize("name", ["dispatch_metadata", "dispatch_track_linkage", "track_decision_ref", "pr_merged_receipts"])
def test_backfill_cli(store, name, explicit, monkeypatch, capsys):
    state, refuses = store
    mod = importlib.import_module("backfill_" + name)
    db = _mk_db(state)
    receipts = state / "t0_receipts.ndjson"
    for path in (state / "runtime_coordination.db", receipts):
        path.touch()
    roadmap = state.parent / "roadmap.yaml"
    roadmap.write_text("features: []\n")
    seen = []
    args = {"dispatch_metadata": ["--db-path", str(db), "--receipts-file", str(receipts)],
            "dispatch_track_linkage": ["--db", str(state / "runtime_coordination.db"), "--roadmap", str(roadmap)],
            "track_decision_ref": ["--data-dir", str(state.parent)],
            "pr_merged_receipts": ["--report-only", "--no-write"]}[name]
    if name in {"dispatch_track_linkage", "track_decision_ref"}:
        monkeypatch.setattr(mod, "dry_run", lambda *args: seen.append(args[-1]) or 0)
    elif name == "pr_merged_receipts":
        monkeypatch.setattr(mod, "_main_report_only", lambda args: seen.append(mod._audit_project_id(state, args.project_id)) or 0)
    if explicit:
        args += ["--project-id", explicit]
        refuses = explicit != "other"
    before = {p: p.read_bytes() for p in (db, receipts, state / "runtime_coordination.db")}
    try:
        code = mod.main(args)
    except SystemExit as exc:
        code = exc.code
    output = capsys.readouterr()
    assert code == (2 if refuses else 0), output
    if refuses:
        assert "vnx init" in output.err and "VNX_PROJECT_ID" in output.err
        assert not seen and all(p.read_bytes() == data for p, data in before.items())
        [row] = [json.loads(line) for line in (state / "skip_metrics.ndjson").read_text().splitlines()]
        assert row["context"] == "backfill_" + name and row["reason"] == "project_id_unresolved"
    else:
        assert seen == ["other"] if seen else "project_id    : other" in output.out


@pytest.mark.parametrize("site", ["replay_context_assembler", "fpc_certification", "api_observability", "api_planning"])
def test_library_and_dashboard(store, site, monkeypatch):
    state, refuses = store
    mod = importlib.import_module(site)
    if site != "fpc_certification":
        _seed_db(state / "runtime_coordination.db")
        with sqlite3.connect(state / "runtime_coordination.db") as conn:
            conn.execute("UPDATE tracks SET project_id='other', goal_state='OTHER-GOAL'")
    if site == "replay_context_assembler":
        call = lambda: mod._track_goal_section({"track": "T-NOW"}, state)
    elif site == "fpc_certification":
        mod.init_schema(state)
        with sqlite3.connect(state / "runtime_coordination.db") as conn:
            conn.execute("ALTER TABLE dispatches ADD COLUMN project_id TEXT")
        call = lambda: mod.FPCCertificationRunner(state)._register_test_dispatch("dlv-tenant-check")
    elif site == "api_observability":
        monkeypatch.setattr(mod, "CANONICAL_STATE_DIR", state)
        monkeypatch.setattr(mod, "_op_dashboard_project_id", lambda: "")
        monkeypatch.setattr(mod, "_runtime", lambda: {})
        call = lambda: mod.operator_get_observability({})
    else:
        call = lambda: mod._operator_get_planning(state)
    if refuses and site in {"replay_context_assembler", "fpc_certification"}:
        with pytest.raises(TenantUnresolved, match="vnx init"):
            call()
    else:
        result = call()
        if site == "api_observability":
            result, status = result
            assert status == (500 if refuses else 200)
        if refuses:
            assert "vnx init" in str(result) and "VNX_PROJECT_ID" in str(result)
        elif site == "replay_context_assembler":
            assert "OTHER-GOAL" in result
        elif site == "fpc_certification":
            with sqlite3.connect(state / "runtime_coordination.db") as conn:
                assert conn.execute("SELECT project_id FROM dispatches WHERE dispatch_id='dlv-tenant-check'").fetchone() == ("other",)
        else:
            assert result["project_id"] == "other"
    if refuses:
        rows = [json.loads(line) for line in (state / "skip_metrics.ndjson").read_text().splitlines()]
        assert any(row["context"] == site and row["reason"] == "project_id_unresolved" for row in rows)
