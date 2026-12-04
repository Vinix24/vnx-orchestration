"""SV-4: a TMPDIR per dispatch behind VNX_DISPATCH_TMP_ROOT (scratch-volume)."""
import inspect, json, os, sys, time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "scripts" / "hooks"))

import claude_gate_lane, dispatch_envelope, envelope_adapters_claude, orphan_sweep, provider_dispatch, provider_switch
import dispatch_process_registry as dpr, pretooluse_worker_scope_enforce as hook, worktree_location as wl

DID = "dlv-aaa111"
END = {DID: [{"event_type": "task_complete", "status": "success"}]}
LIVE = dpr.LivenessReport()
KEEP = [dpr.LivenessReport(**{k: v}) for k, v in (("alive", (42,)), ("unknown", (42,)), ("unmeasurable", "unreadable"))]

@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    monkeypatch.delenv("VNX_DISPATCH_TMPDIR", raising=False)
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
    monkeypatch.setattr(provider_switch, "worker_env_stamps",
                        lambda did, **kw: {"VNX_PROJECT_ID": "proj", "VNX_WORKER_DISPATCH_ID": did or ""})
    state = {"raw": None}
    monkeypatch.setattr(wl.config_runtime, "get",
                        lambda key, strict=False: state["raw"] if key == wl.DISPATCH_TMP_ROOT_KEY else None)
    (tmp_path / "vol").mkdir()
    def set_on(on=True):
        state["raw"] = f"{tmp_path}/vol/{{project}}" if on else None
        return (tmp_path / "vol" / "proj").resolve()
    return set_on

def _lane_envs():
    spec = SimpleNamespace(dispatch_id=DID, data_dir=Path("/d"), state_dir=Path("/d/state"),
                           role="backend-developer", dispatch_paths=None)
    return {"claude": envelope_adapters_claude._worker_extra_env(spec),
            "provider": provider_dispatch._worker_role_env("backend-developer", dispatch_id=DID) or {},
            "gate": claude_gate_lane.seat_env_overlay(DID, Path("/d"))}

def test_key_unset_leaves_every_lane_env_unchanged(tmp_root):
    tmp_root(False)
    for lane, env in _lane_envs().items():
        assert "TMPDIR" not in env and wl.TMPDIR_ENV not in env, lane
    assert wl.dispatch_tmp_env(DID) == {}
    res = orphan_sweep.OrphanSweepResult()
    orphan_sweep._sweep_dispatch_tmp(None, "proj", result=res, protected=set(), receipts_index=END, dry_run=False)
    assert res.to_dict()["tmp_removed"] == res.tmp_kept == res.errors == []

def test_key_set_creates_dir_and_every_lane_carries_it(tmp_root):
    root = tmp_root(True)
    for lane, env in _lane_envs().items():
        assert env["TMPDIR"] == env[wl.TMPDIR_ENV] == str(root / DID), lane
    assert (root / DID).is_dir() and oct((root / DID).stat().st_mode & 0o777) == "0o700"
    (root / "dlv-sym").symlink_to(root / DID)
    with pytest.raises(wl.WorktreeLocationError):
        wl.dispatch_tmp_env("dlv-sym")

def _decide(path, own=None):
    env = {"VNX_WORKER_ROLE": "quality-engineer", "VNX_ENFORCE_WORKER_PERMISSIONS": "1"}
    with mock.patch.dict(os.environ, env):
        for key in ("VNX_WORKER_ENFORCEMENT_SKIP", wl.TMPDIR_ENV):
            os.environ.pop(key, None)
        if own is not None:
            os.environ[wl.TMPDIR_ENV] = str(own)
        return hook.evaluate({"tool_name": "Write", "tool_input": {"file_path": str(path)}, "cwd": "/wt"})[0]

def test_hook_allows_only_own_tmpdir_and_is_unchanged_when_unset(tmp_path, monkeypatch):
    own, other = tmp_path / "proj" / DID, tmp_path / "proj" / "dlv-other"
    own.mkdir(parents=True), other.mkdir()
    (own / "escape").symlink_to(other)
    assert _decide(own / "a" / "x.txt", own) == "allow"
    for path in (other / "x.txt", own / "escape" / "x.txt", own / ".." / "dlv-other" / "x.txt", own):
        assert _decide(path, own) == "block", path
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # unset: still blocked, even with an ambient TMPDIR
    assert _decide(tmp_path / "x.txt") == "block"
    assert not hook._is_within_own_tmpdir(str(tmp_path / "x.txt"))

@pytest.mark.parametrize("live", [LIVE, dpr.LivenessReport(dead=(42,)), *KEEP])
def test_closing_path_removes_the_dir_only_when_no_group_may_use_it(tmp_root, monkeypatch, live):
    tmp_root(True)
    tmp = Path(wl.dispatch_tmp_env(DID)["TMPDIR"])
    (tmp / "junk").write_text("x")
    monkeypatch.setattr(dpr, "live_process_groups", lambda did, repo_root: live)
    wl.close_dispatch_tmp(DID, Path("/d/state"), repo_root=ROOT)
    assert tmp.exists() is bool(live)  # alive, unknown or unmeasurable keeps it for the sweep
    wl.close_dispatch_tmp(DID, Path("/d/state"), repo_root=ROOT)  # idempotent: an absent dir is no error
    src = inspect.getsource(dispatch_envelope)  # the envelope's close() and the gate seat call it
    assert "close_dispatch_tmp(self.dispatch_id, self.state_dir, repo_root=self.project_root)" in src
    assert 'close_dispatch_tmp(dispatch_id, base / "state", repo_root=root)' in inspect.getsource(claude_gate_lane)

def _sweep(root, monkeypatch, *, receipts, live=LIVE, age=0.0, dry_run=False):
    monkeypatch.setattr(dpr, "live_process_groups", lambda did, repo_root: live)
    result = orphan_sweep.OrphanSweepResult()
    orphan_sweep._sweep_dispatch_tmp(Path("/r"), "proj", result=result, protected=set(), receipts_index=receipts,
                                     dry_run=dry_run, now=time.time() + age)
    return result

@pytest.mark.parametrize("ledger,age,end", [("end", 0, "end_receipt"), ("readable", 25, "older_than_24h_no_receipt"),
                                            ("unreadable", 25, None), ("missing", 25, None)])
def test_full_sweep_removes_only_on_end_evidence_from_a_read_ledger(tmp_root, tmp_path, monkeypatch, ledger, age, end):
    root, state, receipts = tmp_root(True), tmp_path / "state", tmp_path / "state" / "t0_receipts.ndjson"
    (root / DID).mkdir(parents=True), state.mkdir()
    os.utime(root / DID, (time.time() - age * 3600,) * 2)
    if ledger != "missing":
        receipts.write_text(json.dumps({**END[DID][0], "dispatch_id": DID if ledger == "end" else "dlv-other"}))
        receipts.chmod(0 if ledger == "unreadable" else 0o600)
    monkeypatch.setattr(dpr, "live_process_groups", lambda did, repo_root: LIVE)
    res = orphan_sweep.sweep(tmp_path, tmp_path, state_dir=state, project_id="proj")  # sweep()'s own ledger read
    assert (root / DID).exists() is (end is None)
    assert (res.tmp_removed if end else res.tmp_kept) == [{"path": str(root / DID), "dispatch_id": DID, "symlink": False,
                                                           "inside_tmp_root": True, "end": end, "process_groups": "none_live"}]
    assert sum("t0_receipts.ndjson unread" in e["error"] for e in res.errors) == (end is None)

@pytest.mark.parametrize("kw", [dict(receipts={}), dict(receipts=None, age=25 * 3600), dict(receipts=END, dry_run=True)]
                         + [dict(receipts=END, live=k) for k in KEEP],
                         ids=["no_end_young", "receipts_unreadable_old", "dry", "live", "unknown", "unmeasurable"])
def test_sweep_keeps_when_end_or_liveness_condition_missing(tmp_root, monkeypatch, kw):
    root = tmp_root(True)
    (root / DID).mkdir(parents=True)
    res = _sweep(root, monkeypatch, **kw)
    assert (root / DID).is_dir()
    assert len(res.tmp_removed if kw.get("dry_run") else res.tmp_kept) == 1  # dry run: decided, not deleted

def test_sweep_keeps_symlink_inside_and_outside_root(tmp_root, tmp_path, monkeypatch):
    root = tmp_root(True)
    outside, inside = tmp_path / "outside", root / "dlv-real"
    outside.mkdir(), inside.mkdir(parents=True), (root / DID).symlink_to(outside), (root / "dlv-link").symlink_to(inside)
    res = _sweep(root, monkeypatch, receipts={**END, "dlv-link": END[DID]})
    kept = {e["dispatch_id"]: (e["inside_tmp_root"], e["symlink"]) for e in res.tmp_kept}
    assert (kept[DID], kept["dlv-link"]) == ((False, True), (True, True))
    assert outside.is_dir() and inside.is_dir() and res.tmp_removed == []
