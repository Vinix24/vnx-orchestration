"""SV-4b: the dispatch TMPDIR is removed after report and receipt, on a registry that survives teardown.

One case per codex finding, plus the happy paths:
  SV-4 r2 — the closing path keeps the dir while a recorded process group is alive or unknown;
  SV-4 r3 — teardown keeps the pgid registry entry of a group the kill skipped but that still runs;
  #3401 r1 — in a shared root only the owner marker proves ownership before a deletion;
  #3401 r3 — a spawn claims only a dir it created, never an existing unmarked one.
The age-based crash sweep of leftover dirs is SV-4c.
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
import dispatch_process_registry as dpr  # noqa: E402
import tmux_worktree  # noqa: E402
import worktree_location as wl  # noqa: E402

DID = "dlv-bbb222"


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


@pytest.fixture
def panel_seat(tmp_on, tmp_path, monkeypatch):
    """``run(report=, govern=)`` runs one claude panel seat whose spawn made its TMPDIR; returns that dir's path.

    The key reads as set only under the pins of the seat's own data dir, as in a project whose store
    differs from the caller's.
    """
    import dispatch_govern
    import plan_gate_panel
    from envelope_adapters_claude import ClaudeSubprocessAdapter
    base, scratch, read = tmp_path / "seat", tmp_path / "scratch", wl.config_runtime.get
    scratch.mkdir()
    monkeypatch.setattr(wl.config_runtime, "get", lambda key, strict=False: read(key, strict)
                        if os.environ.get("VNX_DATA_DIR") == str(base) else None)
    monkeypatch.setattr(plan_gate_panel, "_seat_checkout", lambda: tmp_path / "repo")

    def run(*, report: bool, govern=lambda: None):
        def spawn(self, spec, **kwargs):
            assert wl.dispatch_tmp_env(spec.dispatch_id, "proj")["TMPDIR"] == str(tmp_on / DID)
            if report:
                (scratch / f"{DID}.md").write_text("the review")
            return SimpleNamespace(returncode=0, completion_text="", status="success", error=None)

        def governed(*args, **kwargs):
            assert (tmp_on / DID).is_dir(), "the directory goes only after the report and the receipt"
            govern()

        monkeypatch.setattr(ClaudeSubprocessAdapter, "run", spawn)
        monkeypatch.setattr(dispatch_govern, "govern", governed)
        return plan_gate_panel._run_claude_headless_seat(
            dispatch_id=DID, model="opus", instruction="x", role="plan-reviewer", base=base,
            timeout_seconds=60, scratch=scratch)

    return run


def test_panel_seat_with_a_report_removes_its_tmp(panel_seat, tmp_on):
    assert panel_seat(report=True) == "the review"
    assert not (tmp_on / DID).exists()


def test_panel_seat_without_a_readable_report_removes_its_tmp(panel_seat, tmp_on):
    with pytest.raises(RuntimeError, match="no report for"):
        panel_seat(report=False)
    assert not (tmp_on / DID).exists()


def test_panel_seat_keeps_its_tmp_when_govern_raises(panel_seat, tmp_on):
    def broken():
        raise OSError("ledger unwritable")

    with pytest.raises(OSError, match="ledger unwritable"):
        panel_seat(report=True, govern=broken)
    assert (tmp_on / DID).is_dir()


def test_panel_seat_outcome_survives_a_failed_close(panel_seat, tmp_on, monkeypatch, caplog):
    import shutil
    monkeypatch.setattr(shutil, "rmtree", lambda path: (_ for _ in ()).throw(OSError("busy")))
    assert panel_seat(report=True) == "the review"
    assert (tmp_on / DID).is_dir() and "kept: error: busy" in caplog.text


def test_panel_seat_in_a_worktree_reads_the_process_record_of_the_main_checkout(panel_seat, tmp_on, tmp_path, monkeypatch):
    import plan_gate_panel
    checkout = tmp_path / "repo" / ".vnx-data" / "worktrees" / "dispatch-caller"
    checkout.mkdir(parents=True)
    monkeypatch.setattr(plan_gate_panel, "_seat_checkout", lambda: checkout)
    _registry(tmp_path / "repo", DID, {}).write_text("{corrupt")  # liveness unmeasurable: the dir must stay
    assert panel_seat(report=True) == "the review"
    assert (tmp_on / DID).is_dir()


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


@pytest.mark.parametrize("marker,reason", [
    (None, "owner unproven: no owner marker"),
    ("", "owner unproven: empty owner marker"),
    ("projb", "owned by 'projb'"),
])
def test_close_keeps_a_shared_root_dir_without_a_provable_owner(shared_on, tmp_path, marker, reason):
    d = _owned(shared_on, marker)
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and out.reason == reason and d.exists()


def test_close_keeps_a_dir_whose_owner_marker_is_a_symlink(shared_on, tmp_path):
    d = _mkdir(shared_on)
    (tmp_path / "owner").write_text("proj\n")
    (d / OWNER_FILE).symlink_to(tmp_path / "owner")
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and out.reason == "owner unproven: owner marker is a symlink" and d.exists()


def test_close_keeps_a_dir_whose_owner_marker_is_unreadable(shared_on, tmp_path, monkeypatch):
    d = _owned(shared_on, "proj")
    real = Path.read_text

    def denied(self, *a, **k):
        if self.name == OWNER_FILE:
            raise PermissionError(13, "denied", str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", denied)
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and out.reason.startswith("owner unproven: owner marker unread") and d.exists()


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


# ── r3 on #3401: a spawn claims only a dir it created ────────────────────────

def test_r3_spawn_never_adopts_an_unmarked_dir_in_a_shared_root(shared_on, tmp_path):
    """Codex repro: B's dir for D exists without a marker; A spawns D and must not claim it."""
    d = _owned(shared_on, None)
    with pytest.raises(wl.WorktreeLocationError, match="exists without an owner marker; owner unproven"):
        wl.dispatch_tmp_env(DID, "proj")
    assert not (d / OWNER_FILE).exists() and (d / "scratch.txt").exists()
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert not out.removed and out.reason.startswith("owner unproven") and d.exists()


def test_r3_a_retry_in_the_same_project_reuses_its_own_dir(shared_on, tmp_path):
    first = wl.dispatch_tmp_env(DID, "proj")
    (Path(first["TMPDIR"]) / "scratch.txt").write_text("x")
    assert wl.dispatch_tmp_env(DID, "proj") == first
    assert wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo").removed


@pytest.mark.parametrize("marker", ["", None])
def test_r3_spawn_refuses_an_existing_dir_with_an_empty_or_unreadable_marker(shared_on, monkeypatch, marker):
    d = _owned(shared_on, "proj" if marker is None else marker)
    if marker is None:
        real = Path.read_text
        monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(
            PermissionError(13, "denied")) if self.name == OWNER_FILE else real(self, *a, **k))
    with pytest.raises(wl.WorktreeLocationError, match="owner unproven"):
        wl.dispatch_tmp_env(DID, "proj")
    assert d.exists()


def test_r3_the_project_keyed_root_also_never_adopts_an_unmarked_dir(tmp_on):
    d = _mkdir(tmp_on)
    with pytest.raises(wl.WorktreeLocationError, match="exists without an owner marker"):
        wl.dispatch_tmp_env(DID, "proj")
    assert not (d / OWNER_FILE).exists()


def test_r3_a_failed_marker_write_leaves_no_unclaimed_dir(shared_on, monkeypatch):
    import atomic_io
    monkeypatch.setattr(atomic_io, "atomic_write_text",
                        lambda *a, **k: (_ for _ in ()).throw(OSError(28, "no space")))
    with pytest.raises(OSError, match="no space"):
        wl.dispatch_tmp_env(DID, "proj")
    assert not (shared_on / DID).exists()
