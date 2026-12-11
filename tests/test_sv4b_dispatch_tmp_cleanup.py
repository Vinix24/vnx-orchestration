"""SV-4b: the dispatch TMPDIR is removed after report and receipt, on a registry that survives teardown.

One case per codex finding on SV-4 (#3305), plus the happy paths:
  r1 — an unread receipt ledger (missing or OSError) never authorizes the crash cleanup;
  r2 — the closing path keeps the dir while a recorded process group is alive or unknown;
  r3 — teardown keeps the pgid registry entry of a group the kill skipped but that still runs.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import claude_gate_lane  # noqa: E402
import dispatch_envelope  # noqa: E402
import dispatch_outcome_classifier  # noqa: E402
import dispatch_process_registry as dpr  # noqa: E402
import orphan_sweep as osweep  # noqa: E402
import tmux_worktree  # noqa: E402
import worktree_location as wl  # noqa: E402

DID = "dlv-bbb222"
DAY = 24 * 3600


@pytest.fixture
def tmp_on(tmp_path, monkeypatch):
    """VNX_DISPATCH_TMP_ROOT set to ``<tmp>/vol/{project}``; returns the project's tmp root."""
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
    monkeypatch.delenv("VNX_CURRENT_DISPATCH_ID", raising=False)
    raw = f"{tmp_path}/vol/{{project}}"
    monkeypatch.setattr(wl.config_runtime, "get",
                        lambda key, strict=False: raw if key == wl.DISPATCH_TMP_ROOT_KEY else None)
    (tmp_path / "vol" / "proj").mkdir(parents=True)
    (tmp_path / "repo").mkdir()
    return (tmp_path / "vol" / "proj").resolve()


def _registry(repo: Path, did: str, groups: "dict[int, list[int]]") -> Path:
    path = repo / ".vnx-data" / "state" / "dispatch_pgids" / f"{did}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"dispatch_id": did, "groups": {str(k): v for k, v in groups.items()}}))
    return path


def _reaped_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    return proc.pid


@pytest.fixture
def surviving_group():
    """A live process group whose recorded member has exited: the kill skips it, it still runs."""
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    yield proc.pid, [_reaped_pid()]
    proc.kill()
    proc.wait(timeout=10)


def _mkdir(root: Path, did: str = DID, age: float = 0.0) -> Path:
    d = root / did
    d.mkdir()
    (d / "scratch.txt").write_text("x")
    if age:
        t = time.time() - age
        os.utime(d, (t, t))
    return d


# ── r3: the registry survives teardown ────────────────────────────────────────

def test_r3_cleanup_keeps_the_entry_of_a_group_the_kill_skipped(tmp_path, surviving_group):
    pgid, members = surviving_group
    entry = _registry(tmp_path, DID, {pgid: members})
    assert dpr.cleanup_dispatch_processes(DID, tmp_path / "wt", repo_root=tmp_path) == 0
    assert entry.exists()
    assert pgid in dpr.live_process_groups(DID, repo_root=tmp_path).alive


def test_r3_reap_keeps_the_entry_of_a_group_the_kill_skipped(tmp_path, surviving_group):
    repo = tmp_path / "local"
    subprocess.run(["git", "init", "-q", "--initial-branch=main", str(repo)], check=True)
    for args in (["config", "user.email", "t@t.local"], ["config", "user.name", "T"],
                 ["commit", "-q", "--allow-empty", "-m", "init"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    handle = tmux_worktree.allocate(DID, repo_root=repo)
    pgid, members = surviving_group
    entry = _registry(repo.resolve(), DID, {pgid: members})
    tmux_worktree.reap(handle, "clean")
    assert entry.exists(), "a still-running group must keep its registry entry"


def test_release_clears_only_when_every_group_is_proven_dead(tmp_path, monkeypatch):
    dead = _reaped_pid()
    entry = _registry(tmp_path, DID, {dead: [dead]})
    assert not dpr.release_dispatch_pgids(DID, repo_root=tmp_path)
    assert not entry.exists()

    own = os.getpgid(0)
    entry = _registry(tmp_path, DID, {own: [os.getpid()]})
    monkeypatch.setattr(os, "getpgid", lambda pid: (_ for _ in ()).throw(PermissionError(pid)))
    assert dpr.release_dispatch_pgids(DID, repo_root=tmp_path).unknown == (own,)
    assert entry.exists()


def test_release_keeps_an_unreadable_entry(tmp_path):
    entry = _registry(tmp_path, DID, {})
    entry.write_text("{not json")
    assert dpr.release_dispatch_pgids(DID, repo_root=tmp_path).unmeasurable
    assert entry.exists()


def test_only_the_release_rule_clears_the_registry():
    """The three teardowns go through ``release_dispatch_pgids``; no caller clears on its own."""
    counts = {name: (ROOT / "scripts" / "lib" / name).read_text().count("clear_dispatch_pgids(")
              for name in ("dispatch_process_registry.py", "dispatch_worktree_isolation.py", "tmux_worktree.py")}
    assert counts == {"dispatch_process_registry.py": 2,  # its def and the one call in release
                      "dispatch_worktree_isolation.py": 0, "tmux_worktree.py": 0}


# ── normal cleanup: close_dispatch_tmp ────────────────────────────────────────

@pytest.mark.parametrize("recorded", [False, True])
def test_close_removes_the_dir_when_no_group_lives(tmp_on, tmp_path, recorded):
    d = _mkdir(tmp_on)
    if recorded:  # the normal path: the worker's own group is recorded and has exited
        dead = _reaped_pid()
        _registry(tmp_path / "repo", DID, {dead: [dead]})
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert out.removed and not d.exists()


def _key_unset(monkeypatch):
    monkeypatch.setattr(wl.config_runtime, "get", lambda key, strict=False: None)


def test_close_with_the_key_unset_touches_nothing(tmp_on, tmp_path, monkeypatch):
    d = _mkdir(tmp_on)
    _key_unset(monkeypatch)
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and out.reason == "key_unset" and d.exists()


def test_r2_close_keeps_the_dir_while_a_group_lives(tmp_on, tmp_path, surviving_group):
    d = _mkdir(tmp_on)
    pgid, members = surviving_group
    _registry(tmp_path / "repo", DID, {pgid: members})
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and "process group" in out.reason and d.exists()


def test_r2_close_keeps_the_dir_when_liveness_is_unmeasurable(tmp_on, tmp_path):
    d = _mkdir(tmp_on)
    _registry(tmp_path / "repo", DID, {}).write_text("{corrupt")
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and "unmeasurable" in out.reason and d.exists()


def test_close_never_follows_a_symlink(tmp_on, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_text("k")
    (tmp_on / DID).symlink_to(target)
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and "symlink" in out.reason
    assert (target / "keep.txt").exists() and (tmp_on / DID).is_symlink()


@pytest.mark.parametrize("bad", ["..", "a/../../b", ""])
def test_close_refuses_an_invalid_dispatch_id(tmp_on, tmp_path, bad):
    _mkdir(tmp_on)
    out = wl.close_dispatch_tmp(bad, None, repo_root=tmp_path / "repo")
    assert not out.removed and (tmp_on / DID).exists() and tmp_on.exists()


def _lane_exit(tmp_path, calls, monkeypatch, receipt="r.ndjson"):
    import dispatch_worktree_isolation
    monkeypatch.setattr(dispatch_envelope, "finalize_lane_exit", lambda *a, **k: calls.append("finalize"))
    monkeypatch.setattr(dispatch_envelope, "_archive_late_dispatch_events", lambda *a: calls.append("archive"))
    monkeypatch.setattr(dispatch_worktree_isolation, "remove_dispatch_worktree",
                        lambda *a, **k: calls.append("teardown"))
    monkeypatch.setattr(dispatch_envelope, "_govern",
                        lambda *a, **k: (calls.append("govern") or "report.md", receipt))
    monkeypatch.setattr(wl, "close_dispatch_tmp", lambda did, sd, *, repo_root: calls.append(("tmp", did)))
    return dispatch_envelope._LaneExit(SimpleNamespace(is_v3=False), state_dir=tmp_path, wt_path=tmp_path,
                                       dispatch_id=DID, project_root=tmp_path, terminal_id="T1")


def test_envelope_closes_the_tmp_after_report_receipt_and_teardown(tmp_path, monkeypatch):
    calls: list = []
    lane = _lane_exit(tmp_path, calls, monkeypatch)
    result = SimpleNamespace(status="success", error=None, completion_text="", governed_status=None)
    lane.govern(SimpleNamespace(), result, None, None)
    assert calls == ["govern", "finalize", "teardown", "archive", ("tmp", DID)]


@pytest.mark.parametrize("receipt", [None])
def test_envelope_keeps_the_tmp_without_a_receipt(tmp_path, monkeypatch, receipt):
    calls: list = []
    lane = _lane_exit(tmp_path, calls, monkeypatch, receipt=receipt)
    lane.govern(SimpleNamespace(), SimpleNamespace(status="success", error=None, completion_text="",
                                                   governed_status=None), None, None)
    assert ("tmp", DID) not in calls


def test_envelope_keeps_the_tmp_when_closed_without_governance(tmp_path, monkeypatch):
    calls: list = []
    _lane_exit(tmp_path, calls, monkeypatch).close()
    assert "teardown" in calls and ("tmp", DID) not in calls


def test_seat_closes_the_tmp_after_govern_and_teardown(tmp_path, monkeypatch):
    import dispatch_worktree_isolation
    from provider_spawns import claude_spawn
    calls: list = []
    monkeypatch.setattr(dispatch_worktree_isolation, "create_dispatch_worktree", lambda *a, **k: tmp_path)
    monkeypatch.setattr(claude_spawn, "spawn_claude", lambda **k: SimpleNamespace(model_resolved="opus"))
    monkeypatch.setattr(claude_gate_lane, "seat_env_overlay", lambda *a: {})
    monkeypatch.setattr(claude_gate_lane, "_remove_seat_worktree", lambda *a: calls.append("teardown"))
    monkeypatch.setattr(claude_gate_lane, "_govern", lambda run: calls.append("govern") or "text")
    monkeypatch.setattr(wl, "close_dispatch_tmp", lambda did, sd, *, repo_root: calls.append(("tmp", did)))
    out = claude_gate_lane.run_claude_seat(dispatch_id=DID, model="opus", prompt="p", data_dir=tmp_path,
                                           base_ref="origin/main", deadline_seconds=60, project_root=tmp_path)
    assert out == "text" and calls == ["teardown", "govern", ("tmp", DID)]


# ── crash cleanup: orphan_sweep tmp kind ─────────────────────────────────────

def _state(tmp_path, receipts: "list[dict] | None") -> Path:
    state = tmp_path / "data" / "state"
    state.mkdir(parents=True, exist_ok=True)
    if receipts is not None:
        (state / "t0_receipts.ndjson").write_text("".join(json.dumps(r) + "\n" for r in receipts))
    return state


def _sweep(tmp_path, *, dry_run=False, current=None):
    return osweep.sweep(repo_root=tmp_path / "repo", data_dir=tmp_path / "data", project_id="proj",
                        dry_run=dry_run, current_dispatch_id=current, pid_alive=lambda pid: False)


END = {"dispatch_id": DID, "event_type": "task_complete", "status": "success"}


def test_sweep_removes_a_dir_with_an_end_receipt(tmp_on, tmp_path):
    _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    res = _sweep(tmp_path)
    assert not d.exists()
    [ev] = res.tmp_removed
    assert ev["end"] == "end_receipt" and ev["process_groups"] == "none_live"
    assert ev["inside_tmp_root"] is True and ev["symlink"] is False
    assert res.to_dict()["tmp_removed"] == [ev]


def test_sweep_removes_a_dir_older_than_24h_without_receipt_when_every_recorded_group_is_dead(tmp_on, tmp_path):
    _state(tmp_path, [])
    d = _mkdir(tmp_on, age=DAY + 60)
    pgid = subprocess.Popen(["sleep", "0"], start_new_session=True)
    pgid.wait(timeout=10)
    _registry((tmp_path / "repo").resolve(), DID, {pgid.pid: [pgid.pid]})
    res = _sweep(tmp_path)
    assert not d.exists() and res.tmp_removed[0]["end"] == "older_than_24h_no_receipt"


def test_r2_sweep_keeps_an_old_no_receipt_dir_without_a_process_record(tmp_on, tmp_path):
    _state(tmp_path, [])
    d = _mkdir(tmp_on, age=DAY + 60)
    child = subprocess.Popen(["sleep", "60"])
    try:
        res = _sweep(tmp_path)
        assert child.poll() is None
        assert d.exists() and res.tmp_removed == []
        assert res.tmp_kept[0]["reason"] == wl.NO_PROCESS_RECORD_REFUSAL
    finally:
        child.kill()
        child.wait(timeout=10)


@pytest.mark.parametrize("groups", [{}, None])
def test_r2_sweep_keeps_an_old_no_receipt_dir_whose_record_holds_no_group(tmp_on, tmp_path, groups):
    _state(tmp_path, [])
    d = _mkdir(tmp_on, age=DAY + 60)
    path = _registry((tmp_path / "repo").resolve(), DID, {})
    if groups is None:
        path.write_text(json.dumps({"dispatch_id": DID}))
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_kept[0]["reason"] == wl.NO_PROCESS_RECORD_REFUSAL


def test_r2_an_end_receipt_dir_still_goes_without_a_process_record(tmp_on, tmp_path):
    _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    _sweep(tmp_path)
    assert not d.exists()


def test_sweep_keeps_a_young_dir_without_receipt(tmp_on, tmp_path):
    _state(tmp_path, [{"dispatch_id": DID, "event_type": "task_started", "status": "running"}])
    d = _mkdir(tmp_on, age=60)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_removed == [] and res.tmp_kept[0]["path"] == str(d)


def test_r1_a_missing_receipt_ledger_is_unread_never_no_receipt(tmp_on, tmp_path):
    _state(tmp_path, None)
    d = _mkdir(tmp_on, age=3 * DAY)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_removed == []
    assert "unread" in res.tmp_kept[0]["reason"]
    assert any(e.get("kind") == "tmp" for e in res.errors)


def test_r1_an_unreadable_receipt_ledger_is_unread(tmp_on, tmp_path, monkeypatch):
    _state(tmp_path, [])
    d = _mkdir(tmp_on, age=3 * DAY)
    real = Path.read_text

    def denied(self, *a, **k):
        if self.name == "t0_receipts.ndjson":
            raise PermissionError(13, "denied", str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", denied)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_removed == [] and "unread" in res.tmp_kept[0]["reason"]


def test_sweep_keeps_a_dir_whose_group_lives(tmp_on, tmp_path, surviving_group):
    _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    pgid, members = surviving_group
    _registry((tmp_path / "repo").resolve(), DID, {pgid: members})
    res = _sweep(tmp_path)
    assert d.exists() and "process group" in res.tmp_kept[0]["reason"]


def test_sweep_never_follows_a_symlink(tmp_on, tmp_path):
    _state(tmp_path, [END])
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_on / DID).symlink_to(target)
    res = _sweep(tmp_path)
    assert target.exists() and (tmp_on / DID).is_symlink() and "symlink" in res.tmp_kept[0]["reason"]


def test_sweep_fences_the_current_dispatch_and_honours_dry_run(tmp_on, tmp_path):
    _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    assert _sweep(tmp_path, current=DID).tmp_removed == [] and d.exists()
    res = _sweep(tmp_path, dry_run=True)
    assert len(res.tmp_removed) == 1 and d.exists()


def test_sweep_keeps_the_shared_review_scratch(tmp_on, tmp_path):
    _state(tmp_path, [])
    d = _mkdir(tmp_on, did=wl.REVIEW_SCRATCH_ID, age=3 * DAY)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_removed == [] and "scratch" in res.tmp_kept[0]["reason"]


def test_sweep_with_the_key_unset_has_no_tmp_kind(tmp_on, tmp_path, monkeypatch):
    _state(tmp_path, [END])
    d = _mkdir(tmp_on)
    _key_unset(monkeypatch)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_removed == [] and res.tmp_kept == []


def test_load_receipts_index_keeps_its_default_for_other_callers(tmp_path):
    assert dispatch_outcome_classifier.load_receipts_index(tmp_path) == {}
    with pytest.raises(OSError):
        dispatch_outcome_classifier.load_receipts_index(tmp_path, strict=True)


# ── r1 on #3401: ownership before deletion in a root several projects share ──

@pytest.fixture
def shared_on(tmp_path, monkeypatch):
    """VNX_DISPATCH_TMP_ROOT set to ``<tmp>/shared`` with no ``{project}``: every project's dirs sit side by side."""
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
    monkeypatch.delenv("VNX_CURRENT_DISPATCH_ID", raising=False)
    raw = str(tmp_path / "shared")
    monkeypatch.setattr(wl.config_runtime, "get",
                        lambda key, strict=False: raw if key == wl.DISPATCH_TMP_ROOT_KEY else None)
    (tmp_path / "shared").mkdir()
    (tmp_path / "repo").mkdir()
    return (tmp_path / "shared").resolve()


OWNER_FILE = ".vnx-tmp-owner"  # the marker name is a contract: dirs written before an upgrade keep it


def test_the_owner_marker_name_is_pinned():
    assert wl.TMP_OWNER_FILE == OWNER_FILE


def _owned(root: Path, owner: "str | None", did: str = DID, age: float = 0.0) -> Path:
    d = _mkdir(root, did=did)
    if owner is not None:
        (d / OWNER_FILE).write_text(owner + "\n")
    if age:
        t = time.time() - age
        os.utime(d, (t, t))
    return d


def test_sweep_keeps_another_projects_live_dir_in_a_shared_root(shared_on, tmp_path, surviving_group):
    """Codex repro: B's dir is older than 24 h, B's registry (not A's) holds a live group; A sweeps."""
    _state(tmp_path, [])
    d = _owned(shared_on, "projb", age=DAY + 60)
    pgid, members = surviving_group
    _registry(tmp_path / "repo-b", DID, {pgid: members})
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_removed == []
    assert res.tmp_kept[0]["reason"] == "owned by 'projb'"


@pytest.mark.parametrize("marker,reason", [
    (None, "owner unproven: no owner marker"),
    ("", "owner unproven: empty owner marker"),
])
def test_sweep_keeps_a_shared_root_dir_without_a_provable_owner(shared_on, tmp_path, marker, reason):
    _state(tmp_path, [END])
    d = _owned(shared_on, marker)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_removed == [] and res.tmp_kept[0]["reason"] == reason


def test_sweep_keeps_a_dir_whose_owner_marker_is_a_symlink(shared_on, tmp_path):
    _state(tmp_path, [END])
    d = _mkdir(shared_on)
    (tmp_path / "owner").write_text("proj\n")
    (d / OWNER_FILE).symlink_to(tmp_path / "owner")
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_kept[0]["reason"] == "owner unproven: owner marker is a symlink"


def test_sweep_keeps_a_dir_whose_owner_marker_is_unreadable(shared_on, tmp_path, monkeypatch):
    _state(tmp_path, [END])
    d = _owned(shared_on, "proj")
    real = Path.read_text

    def denied(self, *a, **k):
        if self.name == OWNER_FILE:
            raise PermissionError(13, "denied", str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", denied)
    res = _sweep(tmp_path)
    assert d.exists() and res.tmp_kept[0]["reason"].startswith("owner unproven: owner marker unread")


def test_sweep_removes_its_own_marked_dir_in_a_shared_root(shared_on, tmp_path):
    _state(tmp_path, [END])
    d = _owned(shared_on, "proj")
    res = _sweep(tmp_path)
    assert not d.exists() and res.tmp_removed[0]["owner"] == "proj"


def test_close_keeps_a_dir_another_project_owns(shared_on, tmp_path):
    d = _owned(shared_on, "projb")
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and out.reason == "owned by 'projb'" and d.exists()
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")  # idempotent keep
    assert d.exists()
    (d / OWNER_FILE).unlink()
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and out.reason.startswith("owner unproven") and d.exists()


def test_spawn_writes_the_owner_marker_and_the_close_removes_its_own_dir(shared_on, tmp_path):
    env = wl.dispatch_tmp_env(DID, "proj")
    d = Path(env["TMPDIR"])
    assert (d / OWNER_FILE).read_text().strip() == "proj"
    assert wl.dispatch_tmp_env(DID, "proj") == env  # a respawn of the same project keeps its dir
    assert wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo").removed and not d.exists()


def test_spawn_refuses_a_dir_another_project_owns(shared_on, tmp_path):
    d = _owned(shared_on, "projb")
    with pytest.raises(wl.WorktreeLocationError, match="owned by 'projb'"):
        wl.dispatch_tmp_env(DID, "proj")
    assert (d / OWNER_FILE).read_text().strip() == "projb"
