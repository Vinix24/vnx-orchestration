"""SV-4: a TMPDIR per dispatch behind VNX_DISPATCH_TMP_ROOT (scratch-volume)."""
import os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "scripts" / "hooks"))

import claude_gate_lane, envelope_adapters_claude, provider_dispatch
import pretooluse_worker_scope_enforce as hook, worktree_location as wl

DID = "dlv-aaa111"

@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    monkeypatch.delenv("VNX_DISPATCH_TMPDIR", raising=False)
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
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
        os.environ.pop(wl.TMPDIR_ENV, None)
        if own is not None:
            os.environ[wl.TMPDIR_ENV] = str(own)
        return hook.evaluate({"tool_name": "Write", "tool_input": {"file_path": str(path)}, "cwd": "/wt"})[0]

def test_hook_allows_only_own_tmpdir_and_is_unchanged_when_unset(tmp_path, monkeypatch):
    own, other = tmp_path / "proj" / DID, tmp_path / "proj" / "dlv-other"
    own.mkdir(parents=True), other.mkdir()
    (own / "escape").symlink_to(other)
    monkeypatch.delenv(wl.TMPDIR_ENV, raising=False)  # inside a dispatch, tmp_path lies in the runner's own
    assert _decide(own / "a" / "x.txt", own) == "allow"
    for path in (other / "x.txt", own / "escape" / "x.txt", own / ".." / "dlv-other" / "x.txt", own):
        assert _decide(path, own) == "block", path
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # unset: still blocked, even with an ambient TMPDIR
    assert _decide(tmp_path / "x.txt") == "block"
    assert not hook._is_within_own_tmpdir(str(tmp_path / "x.txt"))

