"""tests/test_orphan_sweep.py — OI-1192 orphan-sweep contract tests.

Covers the requirements from the dispatch, per kind (the tmux session kinds 1
and 1b are gone — D3, ``tmux-laag-opruimen``):

  * an orphan is RECOGNIZED and cleaned/marked (a confirmed-orphan clean worktree
    -> reaped; a dead-PID active manifest -> recovered),
  * a LIVE or UNCERTAIN dispatch is LEFT ALONE (register shows it in flight;
    register or ledger unmeasurable; protected invoking-dispatch id),
  * a worktree with uncommitted work is MARKED (git worktree lock), never deleted,
  * the sweep never starts tmux at all.

The PID predicate is injected, so kind-3 tests are deterministic and never touch
real process IDs. Kind-2 tests use a REAL git repo in a tmpdir (mirroring
test_tmux_worktree.py) so classify_path/reap run their real code path — the
exact teardown path the sweep reuses.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
# Unconditional inserts (mirrors test_crash_recovery_sweep.py): scripts/lib is
# frequently ALREADY on sys.path (installed package + conftest), so a
# `not in sys.path` guard would skip the front-insert and leave scripts/ ahead,
# resolving `orphan_sweep` to the CLI instead of the lib module.
sys.path.insert(0, str(_SCRIPT_DIR))
sys.path.insert(0, str(_SCRIPT_DIR / "lib"))

import orphan_sweep as osweep  # noqa: E402  (the lib module)
import tmux_worktree  # noqa: E402
import vnx_paths  # noqa: E402

# scripts/ and scripts/lib both define an orphan_sweep module; the lib one wins
# for `import orphan_sweep` (scripts/lib is inserted last). Import the CLI
# explicitly by file to test main().
import importlib.util as _ilu  # noqa: E402

_cli_spec = _ilu.spec_from_file_location(
    "orphan_sweep_cli", str(_SCRIPT_DIR / "orphan_sweep.py")
)
osweep_cli = _ilu.module_from_spec(_cli_spec)
_cli_spec.loader.exec_module(osweep_cli)


@pytest.fixture
def env(tmp_path):
    """Pin runtime dirs to a per-test tmp tree; clear the current-dispatch fence.

    The current-dispatch fence (VNX_CURRENT_DISPATCH_ID) is exported by the
    dispatch worker and inherited by pytest, so it must be cleared here or the
    default would protect a real dispatch id in every test.
    """
    data_dir = tmp_path / ".vnx-data"
    state_dir = data_dir / "state"
    reports_dir = data_dir / "unified_reports"
    active = data_dir / "dispatches" / "active"
    for d in (data_dir, state_dir, reports_dir, active):
        d.mkdir(parents=True)
    keys = (
        "VNX_DATA_DIR", "VNX_DATA_DIR_EXPLICIT", "VNX_STATE_DIR",
        "VNX_REPORTS_DIR", "VNX_PROJECT_ID", "VNX_CURRENT_DISPATCH_ID",
    )
    orig = {k: os.environ.get(k) for k in keys}
    os.environ["VNX_DATA_DIR"] = str(data_dir)
    os.environ["VNX_DATA_DIR_EXPLICIT"] = "1"
    os.environ["VNX_STATE_DIR"] = str(state_dir)
    os.environ["VNX_REPORTS_DIR"] = str(reports_dir)
    os.environ["VNX_PROJECT_ID"] = "vnx-dev"
    os.environ.pop("VNX_CURRENT_DISPATCH_ID", None)
    yield data_dir
    for k, v in orig.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def _git_repo(tmp_path: Path) -> Path:
    """Bare origin + local clone with an initial commit (mirrors test_tmux_worktree)."""
    bare = tmp_path / "origin.git"
    bare.mkdir()
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(bare)],
        check=True, capture_output=True,
    )
    local = tmp_path / "local"
    subprocess.run(["git", "clone", str(bare), str(local)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(local), "config", "user.email", "test@test.local"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(local), "config", "user.name", "Test"],
        check=True, capture_output=True,
    )
    (local / "README.md").write_text("init\n")
    subprocess.run(["git", "-C", str(local), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(local), "commit", "-m", "initial"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(local), "push", "-u", "origin", "main"],
        check=True, capture_output=True,
    )
    return local


def _alloc(local: Path, dispatch_id: str) -> tmux_worktree.WorktreeHandle:
    return tmux_worktree.allocate(dispatch_id, repo_root=local)


def _write_register_event(env: Path, event: str, dispatch_id: str) -> None:
    """Append a raw register event, bypassing dispatch_register.append_event's
    identity resolution/VALID_EVENTS gate — this is test data setup, not a
    call through the write API under test."""
    path = env / "state" / "dispatch_register.ndjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "timestamp": "2026-08-19T00:00:00.000000Z",
            "event": event,
            "dispatch_id": dispatch_id,
        }) + "\n")


def _write_register_event_in_state_dir(state_dir: Path, event: str, dispatch_id: str) -> None:
    """Like _write_register_event, but writes directly under a given
    state_dir instead of an ``env``-fixture data_dir — for tests that pin an
    explicit state_dir independent of data_dir/central resolution."""
    path = state_dir / "dispatch_register.ndjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "timestamp": "2026-08-21T00:00:00.000000Z",
            "event": event,
            "dispatch_id": dispatch_id,
        }) + "\n")


def _write_receipt(env: Path, dispatch_id: str, *, event_type: str, status: str) -> None:
    path = env / "state" / "t0_receipts.ndjson"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "dispatch_id": dispatch_id,
            "event_type": event_type,
            "status": status,
        }) + "\n")


def _make_active(env: Path, dispatch_id: str, *, worker_pid=None):
    d = env / "dispatches" / "active" / dispatch_id
    d.mkdir(parents=True)
    manifest = {"dispatch_id": dispatch_id, "terminal": "T1", "model": "sonnet"}
    if worker_pid is not None:
        manifest["worker_pid"] = worker_pid
    (d / "manifest.json").write_text(json.dumps(manifest))
    return d


# ---------------------------------------------------------------------------
# Kind 2 — worktrees (real git repo + real classify/reap)
# ---------------------------------------------------------------------------

def test_clean_orphan_worktree_reaped(env, tmp_path):
    local = _git_repo(tmp_path)
    handle = _alloc(local, "clean-1")
    assert handle.path.is_dir()

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    assert str(handle.path) in res.worktrees_removed
    assert not handle.path.exists()
    branches = subprocess.check_output(
        ["git", "-C", str(local), "branch", "--list", "dispatch/clean-1"],
        text=True,
    ).strip()
    assert "dispatch/clean-1" not in branches


def test_dirty_orphan_worktree_marked_not_deleted(env, tmp_path):
    local = _git_repo(tmp_path)
    handle = _alloc(local, "dirty-1")
    (handle.path / "uncommitted.txt").write_text("wip\n")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    # Marked (locked), never deleted: uncommitted work is preserved verbatim.
    assert str(handle.path) in res.worktrees_preserved
    assert handle.path.is_dir()
    assert (handle.path / "uncommitted.txt").exists()
    assert res.worktrees_removed == []
    porcelain = subprocess.check_output(
        ["git", "-C", str(local), "worktree", "list", "--porcelain"],
        text=True,
    )
    assert "locked" in porcelain


def test_protected_worktree_left_alone(env, tmp_path):
    local = _git_repo(tmp_path)
    handle = _alloc(local, "prot-1")

    res = osweep.sweep(
        repo_root=local,
        data_dir=env,
        current_dispatch_id="prot-1",  # unknown to the register -> would be orphan without the fence
        project_id="vnx-dev",
    )

    assert str(handle.path) in res.worktrees_skipped_live
    assert handle.path.is_dir()


def test_sweep_is_idempotent(env, tmp_path):
    local = _git_repo(tmp_path)
    handle = _alloc(local, "idem-1")

    first = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)
    assert str(handle.path) in first.worktrees_removed

    second = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)
    assert second.worktrees_scanned == []
    assert second.worktrees_removed == []
    assert second.errors == []


# ---------------------------------------------------------------------------
# OI-1427 — a headless dispatch's worktree must survive a sweep: it has no
# session to probe. The register knows this dispatch (a dispatch_created event
# is written by the door for EVERY lane before the worktree is even created) and
# shows no terminal outcome yet: that is the life-sign this class of worktree
# actually has.
# ---------------------------------------------------------------------------

def test_headless_inflight_worktree_survives_sweep(env, tmp_path):
    """A register-known dispatch with no terminal outcome is in flight: its
    freshly-allocated (clean) worktree is skipped, never reaped -- the OI-1427
    incident (a live headless dispatch's worktree deleted out from under it)."""
    local = _git_repo(tmp_path)
    handle = _alloc(local, "headless-1")
    _write_register_event(env, "dispatch_created", "headless-1")  # known, in flight

    res = osweep.sweep(
        repo_root=local,
        data_dir=env,
        project_id="vnx-dev",
    )

    assert str(handle.path) in res.worktrees_skipped_live
    assert handle.path.is_dir()
    assert res.worktrees_removed == []


def test_headless_worktree_reaped_once_register_shows_terminal(env, tmp_path):
    """The flip side: once the register proves the dispatch reached a terminal
    outcome, the new criterion must NOT protect it forever -- otherwise a
    genuinely orphaned headless worktree (crashed wrapper, but one that got as
    far as writing dispatch_completed) could never be swept."""
    local = _git_repo(tmp_path)
    handle = _alloc(local, "headless-done-1")
    _write_register_event(env, "dispatch_created", "headless-done-1")
    _write_register_event(env, "dispatch_completed", "headless-done-1")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    assert str(handle.path) in res.worktrees_removed
    assert not handle.path.exists()


def test_headless_unknown_worktree_unaffected_by_new_criterion(env, tmp_path):
    """A worktree whose dispatch id the register has never heard of (e.g. a
    genuinely stale leftover) must still be reaped exactly as before -- the
    new criterion only ever ADDS protection, never removes it, and must never
    turn 'register says nothing' into a reason to preserve."""
    local = _git_repo(tmp_path)
    handle = _alloc(local, "never-registered-1")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    assert str(handle.path) in res.worktrees_removed
    assert not handle.path.exists()


def test_headless_register_unmeasurable_fails_open_on_worktree(env, tmp_path, monkeypatch):
    """'Cannot measure the register' must never collapse into 'not in flight'."""
    import dispatch_register

    def _raise(*, state_dir=None):
        raise RuntimeError("register read blew up")

    monkeypatch.setattr(dispatch_register, "read_events", _raise)
    local = _git_repo(tmp_path)
    handle = _alloc(local, "unmeasurable-1")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    assert str(handle.path) in res.worktrees_skipped_live
    assert handle.path.is_dir()
    assert res.worktrees_removed == []
    assert any(e.get("kind") == "completed_check" for e in res.errors)


# ---------------------------------------------------------------------------
# Kind 3 — active manifests (delegated to crash_recovery_sweep)
# ---------------------------------------------------------------------------

def test_active_manifest_recovered_via_delegation(env):
    _make_active(env, "act-1", worker_pid=999999)

    res = osweep.sweep(
        data_dir=env, pid_alive=lambda pid: False,
        project_id="vnx-dev",
    )

    assert res.active_recovered == ["act-1"]
    assert not (env / "dispatches" / "active" / "act-1").exists()
    assert (env / "dispatches" / "dead_letter" / "act-1" / "manifest.json").exists()


def test_active_manifest_protected(env):
    _make_active(env, "act-1", worker_pid=999999)

    res = osweep.sweep(
        data_dir=env,
        current_dispatch_id="act-1",
        pid_alive=lambda pid: False,  # even provably dead
        project_id="vnx-dev",
    )

    assert res.active_skipped_protected == ["act-1"]
    assert (env / "dispatches" / "active" / "act-1").exists()


# ---------------------------------------------------------------------------
# Central-store resolution (OI-1353 follow-up) — sweep() reads the register/
# receipts/active-manifest store via the fabric's canonical resolver when
# neither data_dir nor state_dir is given, NOT via a repo-relative guess.
# Worktrees stay repo-relative regardless of where that store resolves.
# ---------------------------------------------------------------------------

def test_resolve_central_paths_uses_fabric_resolver(monkeypatch, tmp_path):
    """_resolve_central_paths must defer entirely to vnx_paths.resolve_paths()
    — not read $VNX_DATA_DIR itself — so it stays in lockstep with every
    other canonical caller (dispatch_register._register_path included)."""
    fake_data_dir = tmp_path / "central" / "vnx-dev"
    fake_state_dir = fake_data_dir / "some-other-state-subdir"
    monkeypatch.setattr(
        vnx_paths, "resolve_paths",
        lambda: {"VNX_DATA_DIR": str(fake_data_dir), "VNX_STATE_DIR": str(fake_state_dir)},
    )
    # A real $VNX_DATA_DIR is ALSO set (by the autouse isolation fixture) to a
    # DIFFERENT path — proves the resolver's answer wins, not a raw env read.
    assert os.environ.get("VNX_DATA_DIR") != str(fake_data_dir)

    data_dir, state_dir, error = osweep._resolve_central_paths(tmp_path / "some-repo")

    assert (data_dir, state_dir, error) == (fake_data_dir, fake_state_dir, None)


def test_resolve_central_paths_failure_records_error_and_falls_back(monkeypatch, tmp_path):
    def _raise():
        raise RuntimeError("no vnx runtime installed")

    monkeypatch.setattr(vnx_paths, "resolve_paths", _raise)
    monkeypatch.delenv("VNX_DATA_DIR", raising=False)
    repo_root = tmp_path / "repo"

    data_dir, state_dir, error = osweep._resolve_central_paths(repo_root)

    assert error is not None and "no vnx runtime installed" in error
    assert data_dir == repo_root / ".vnx-data"
    assert state_dir == repo_root / ".vnx-data" / "state"


def test_sweep_records_error_when_central_resolver_fails(tmp_path, monkeypatch):
    """A failed central-store resolution must show up as a measurement error
    in ``errors`` — never pass silently as though the (possibly wrong)
    fallback store's emptiness were a valid 'zero dispatches known'."""
    def _raise():
        raise RuntimeError("vnx runtime not installed")

    monkeypatch.setattr(vnx_paths, "resolve_paths", _raise)
    monkeypatch.delenv("VNX_DATA_DIR", raising=False)
    local = _git_repo(tmp_path)

    res = osweep.sweep(project_id="vnx-dev", repo_root=local)

    matches = [e for e in res.errors if e.get("kind") == "data_dir_resolution"]
    assert matches, (
        "a failed central-path resolution must be recorded as a measurement "
        "error, never silently treated as 'zero dispatches known'"
    )
    assert "vnx runtime not installed" in matches[0]["error"]


def test_worktree_kind_stays_repo_relative_when_central_store_differs(monkeypatch, tmp_path):
    """kind 2 (worktrees) must be derived from repo_root regardless of where
    data_dir/state_dir resolve to — only the register/receipts (1b) and
    active-manifest (3) kinds should ever follow the central store."""
    local = _git_repo(tmp_path)
    handle = _alloc(local, "wt-central-1")

    central_dir = tmp_path / "elsewhere-central"
    monkeypatch.setattr(
        vnx_paths, "resolve_paths",
        lambda: {"VNX_DATA_DIR": str(central_dir), "VNX_STATE_DIR": str(central_dir / "state")},
    )

    res = osweep.sweep(project_id="vnx-dev", repo_root=local)

    assert len(res.worktrees_scanned) == 1
    assert str(handle.path) in res.worktrees_removed
    assert not handle.path.exists()
    assert str(handle.path).startswith(str(local)), (
        "worktree path must stay under repo_root even though data_dir "
        "resolved to a completely different central store"
    )
    assert not central_dir.exists(), (
        "the (bogus) central store must never be created/touched by the "
        "worktree kind"
    )


# ---------------------------------------------------------------------------
# Dry-run + CLI
# ---------------------------------------------------------------------------


def test_cli_dry_run_json(env, tmp_path):
    local = _git_repo(tmp_path)
    handle = _alloc(local, "cli-1")
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = osweep_cli.main([
            "--repo-root", str(local),
            "--data-dir", str(env),
            "--dry-run", "--json",
        ])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["dry_run"] is True
    assert str(handle.path) in payload["worktrees_removed"]
    # Dry-run wrote nothing.
    assert handle.path.is_dir()


# ---------------------------------------------------------------------------
# D3 — the sweep has no tmux layer any more
# ---------------------------------------------------------------------------

def _fake_tmux_on_path(tmp_path: Path, monkeypatch) -> Path:
    """Put a ``tmux`` first on PATH that records every call; return the record file."""
    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    record = tmp_path / "tmux-calls.txt"
    exe = bindir / "tmux"
    exe.write_text(f'#!/bin/sh\necho "$@" >> "{record}"\nexit 1\n')
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    return record


def test_sweep_never_starts_tmux_and_still_reaps_orphan(env, tmp_path, monkeypatch):
    record = _fake_tmux_on_path(tmp_path, monkeypatch)
    local = _git_repo(tmp_path)
    handle = _alloc(local, "no-tmux-1")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    assert not record.exists(), f"sweep started tmux: {record.read_text()}"
    assert str(handle.path) in res.worktrees_removed
    assert res.errors == []


def test_result_dict_carries_no_tmux_fields(env):
    res = osweep.sweep(project_id="vnx-dev", data_dir=env)
    assert [k for k in res.to_dict() if "tmux" in k] == []
    assert [k for k in vars(res) if "tmux" in k] == []


@pytest.mark.parametrize("kwarg", [
    "list_sessions", "probe_liveness", "kill_session", "capture_pane", "account_data_root",
])
def test_sweep_refuses_the_removed_tmux_arguments(env, kwarg):
    with pytest.raises(TypeError):
        osweep.sweep(project_id="vnx-dev", data_dir=env, **{kwarg: None})


def test_cli_summary_has_no_tmux_part(env, tmp_path, capsys):
    local = _git_repo(tmp_path)
    rc = osweep_cli.main(["--repo-root", str(local), "--data-dir", str(env), "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "tmux" not in out
    assert out.startswith("orphan_sweep: would reap 0 worktree(s)")


def test_cli_refuses_the_removed_account_data_root_flag(env, tmp_path):
    with pytest.raises(SystemExit):
        osweep_cli.main(["--data-dir", str(env), "--account-data-root", str(tmp_path)])


# ---------------------------------------------------------------------------
# OI-3137 — never reap active, dirty or uncertain; reap a confirmed orphan
# ---------------------------------------------------------------------------

def test_active_worktree_is_never_reaped(env, tmp_path):
    """Known to the register, no terminal outcome: active."""
    local = _git_repo(tmp_path)
    handle = _alloc(local, "active-1")
    _write_register_event(env, "dispatch_created", "active-1")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    assert str(handle.path) in res.worktrees_skipped_live
    assert res.worktrees_removed == [] and res.worktrees_preserved == []
    assert handle.path.is_dir()


def test_dirty_orphan_is_locked_and_kept_in_the_same_sweep_as_a_clean_orphan(env, tmp_path):
    local = _git_repo(tmp_path)
    dirty = _alloc(local, "dirty-2")
    clean = _alloc(local, "clean-2")
    (dirty.path / "wip.txt").write_text("wip\n")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    assert str(dirty.path) in res.worktrees_preserved
    assert (dirty.path / "wip.txt").read_text() == "wip\n"
    assert str(clean.path) in res.worktrees_removed
    assert not clean.path.exists()


def test_uncertain_ledger_never_reaps_the_worktree(env, tmp_path, monkeypatch):
    """A ledger that cannot be read is uncertain, never 'not in flight'."""
    def _raise(state_dir):
        raise OSError("ledger unreadable")

    monkeypatch.setattr(osweep, "read_ledger", _raise)
    local = _git_repo(tmp_path)
    handle = _alloc(local, "uncertain-ledger-1")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    assert str(handle.path) in res.worktrees_skipped_live
    assert res.worktrees_removed == []
    assert handle.path.is_dir()
    assert any(e.get("kind") == "ledger" for e in res.errors)


def test_confirmed_orphan_by_terminal_receipt_is_reaped(env, tmp_path):
    local = _git_repo(tmp_path)
    handle = _alloc(local, "receipt-done-1")
    _write_register_event(env, "dispatch_created", "receipt-done-1")
    _write_receipt(env, "receipt-done-1", event_type="task_complete", status="success")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local, data_dir=env)

    assert str(handle.path) in res.worktrees_removed
    assert not handle.path.exists()


# ---------------------------------------------------------------------------
# Store resolution still decides the register the worktree pass reads
# ---------------------------------------------------------------------------

def test_sweep_reads_register_from_central_store_when_dirs_omitted(env, tmp_path):
    """No data_dir/state_dir: the in-flight register event in the central store
    (the ``env`` fixture's pinned VNX_DATA_DIR_EXPLICIT=1) must protect the worktree."""
    local = _git_repo(tmp_path)
    handle = _alloc(local, "central-1")
    _write_register_event(env, "dispatch_created", "central-1")

    res = osweep.sweep(project_id="vnx-dev", repo_root=local)

    assert str(handle.path) in res.worktrees_skipped_live
    assert handle.path.is_dir()
    assert not any(e.get("kind") == "data_dir_resolution" for e in res.errors)


def test_explicit_state_dir_wins_over_central_resolution(monkeypatch, tmp_path):
    explicit_state_dir = tmp_path / "explicit-state"
    explicit_state_dir.mkdir()
    _write_register_event_in_state_dir(explicit_state_dir, "dispatch_created", "explicit-1")
    local = _git_repo(tmp_path)
    handle = _alloc(local, "explicit-1")

    bogus_central = tmp_path / "wrong-central-store"
    monkeypatch.setattr(
        vnx_paths, "resolve_paths",
        lambda: {
            "VNX_DATA_DIR": str(bogus_central),
            "VNX_STATE_DIR": str(bogus_central / "state"),
        },
    )

    res = osweep.sweep(repo_root=local, state_dir=explicit_state_dir, project_id="vnx-dev")

    assert str(handle.path) in res.worktrees_skipped_live
    assert not bogus_central.exists()  # resolver's answer was never touched


def test_explicit_data_dir_still_derives_state_dir_unchanged(env, monkeypatch, tmp_path):
    local = _git_repo(tmp_path)
    handle = _alloc(local, "explicit-data-1")
    _write_register_event(env, "dispatch_created", "explicit-data-1")

    def _fail_if_called():
        raise AssertionError("central resolver must not be consulted when data_dir is explicit")

    monkeypatch.setattr(vnx_paths, "resolve_paths", _fail_if_called)

    res = osweep.sweep(repo_root=local, data_dir=env, project_id="vnx-dev")

    assert str(handle.path) in res.worktrees_skipped_live


def test_dry_run_mutates_nothing(env, tmp_path):
    local = _git_repo(tmp_path)
    handle = _alloc(local, "dry-1")
    _make_active(env, "dry-act", worker_pid=999999)

    res = osweep.sweep(
        repo_root=local, data_dir=env, dry_run=True,
        pid_alive=lambda pid: False, project_id="vnx-dev",
    )

    assert res.dry_run
    assert str(handle.path) in res.worktrees_removed  # reported as would-reap
    assert handle.path.is_dir()                         # worktree untouched
    assert (env / "dispatches" / "active" / "dry-act").exists()  # manifest untouched
