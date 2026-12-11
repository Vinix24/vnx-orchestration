"""Golf schoon R22: pin ``scripts/lib/orphan_sweep.py::sweep`` (result, error order,
every log line). The PID backend is injected; the stores are real temp files.
The tmux session kinds are gone (D3, tmux-laag-opruimen); the sweep has two kinds, plus kind 4 (the dispatch TMPDIR sweep), which runs only when VNX_DISPATCH_TMP_ROOT is set (SV-4c). The lib module shares its basename with the CLI: load by path.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS / "lib"))

# ``sweep`` does ``import crash_recovery_sweep`` and scripts/ holds a CLI of that
# name too: pin the lib module under the bare name before any test runs.
_crs = sys.modules.get("crash_recovery_sweep")
if _crs is None or Path(getattr(_crs, "__file__", "")).parent.name != "lib":
    _crs_spec = importlib.util.spec_from_file_location(
        "crash_recovery_sweep", str(_SCRIPTS / "lib" / "crash_recovery_sweep.py")
    )
    _crs = importlib.util.module_from_spec(_crs_spec)
    sys.modules["crash_recovery_sweep"] = _crs
    _crs_spec.loader.exec_module(_crs)

_spec = importlib.util.spec_from_file_location(
    "orphan_sweep_lib_r22", str(_SCRIPTS / "lib" / "orphan_sweep.py")
)
osweep = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = osweep  # @dataclass resolves its module via sys.modules
_spec.loader.exec_module(osweep)


def _register(state_dir: Path, event: str, dispatch_id: str) -> None:
    path = state_dir / "dispatch_register.ndjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"timestamp": "2026-11-14T00:00:00.000000Z", "event": event,
                            "dispatch_id": dispatch_id}) + "\n")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("VNX_CURRENT_DISPATCH_ID", raising=False)
    data_dir = tmp_path / "data"
    state_dir = data_dir / "state"
    active = data_dir / "dispatches" / "active"
    for sid in ("m-dead", "m-prot"):
        (active / sid).mkdir(parents=True)
        (active / sid / "manifest.json").write_text(
            json.dumps({"dispatch_id": sid, "terminal": "T1", "model": "sonnet", "worker_pid": 999999})
        )
    state_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _register(state_dir, "dispatch_created", "m-dead")
    return repo, data_dir


def _run(store, caplog, *, dry_run):
    repo, data_dir = store
    caplog.set_level(logging.DEBUG, logger=osweep.__name__)
    res = osweep.sweep(
        repo_root=repo,
        data_dir=data_dir,
        current_dispatch_id="m-prot",
        dry_run=dry_run,
        pid_alive=lambda pid: False,
        project_id="vnx-dev",
    )
    logs = [
        (r.levelname, r.getMessage())
        for r in caplog.records if r.name == osweep.__name__
    ]
    return res.to_dict(), logs


def test_live_run_recovers_dead_manifest_fences_protected_and_logs_summary(store, caplog):
    d, logs = _run(store, caplog, dry_run=False)

    assert d["active_recovered"] == ["m-dead"]
    assert d["active_skipped_protected"] == ["m-prot"]
    assert d["worktrees_scanned"] == []
    assert d["errors"] == []
    assert logs == [(
        "INFO",
        "orphan_sweep: complete — worktrees removed=0 preserved=0 skipped_live=0; "
        f"active recovered=1 scanned=2 capped=False; active v3 counts={d['active_v3']}; "
        "tmp removed=0 kept=0; dry_run=False; errors=0",
    )]


def test_dry_run_mutates_nothing_and_logs_dry_run_summary(store, caplog):
    d, logs = _run(store, caplog, dry_run=True)

    _repo, data_dir = store
    assert d["dry_run"] is True
    assert (data_dir / "dispatches" / "active" / "m-dead").exists()
    assert len(logs) == 1 and "dry_run=True" in logs[0][1]
    assert logs[0][1].startswith("orphan_sweep: complete — worktrees removed=0 ")
