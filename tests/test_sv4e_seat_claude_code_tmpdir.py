"""SV-4e (OI-3345): a claude review seat's tool commands use its dispatch TMPDIR, via CLAUDE_CODE_TMPDIR.

The claude gate seat spawns with ``sandbox=True`` and no explicit write list, so its sandbox
boundary is the builder one: its worktree, the git common dir and its dispatch TMPDIR
(``claude_sandbox._tmp_dir``). Pointing Claude Code's temp dir and PYTEST_DEBUG_TEMPROOT at that
same dir keeps a seat's pytest ``tmp_path`` off ``/tmp/claude-<uid>`` without widening the boundary.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import claude_gate_lane  # noqa: E402
import claude_sandbox  # noqa: E402
import provider_switch  # noqa: E402
import worktree_location as wl  # noqa: E402

DID = "gate-sv4e-seat"
KEY = "CLAUDE_CODE_TMPDIR"  # the literal Claude Code reads, so the red run fails on behaviour


@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    monkeypatch.delenv(wl.TMPDIR_ENV, raising=False)
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
    monkeypatch.setattr(provider_switch, "worker_env_stamps",
                        lambda dispatch_id, **kw: {provider_switch.PROJECT_ENV: "proj"})
    state = {"raw": None}
    monkeypatch.setattr(wl.config_runtime, "get",
                        lambda key, strict=False: state["raw"] if key == wl.DISPATCH_TMP_ROOT_KEY else None)
    (tmp_path / "vol" / "proj").mkdir(parents=True)

    def set_on(on=True):
        state["raw"] = f"{tmp_path}/vol/{{project}}" if on else None
        return (tmp_path / "vol" / "proj").resolve()
    return set_on


def test_key_set_points_the_seat_claude_code_tmpdir_at_its_dispatch_dir(tmp_root, tmp_path):
    root = tmp_root(True)
    env = claude_gate_lane.seat_env_overlay(DID, tmp_path / "data")
    assert env[KEY] == env["TMPDIR"] == env[wl.TMPDIR_ENV] == str(root / DID)
    assert (root / DID).is_dir()


def test_key_unset_adds_nothing(tmp_root, tmp_path):
    tmp_root(False)
    env = claude_gate_lane.seat_env_overlay(DID, tmp_path / "data")
    assert KEY not in env and "TMPDIR" not in env and wl.TMPDIR_ENV not in env


def test_the_seat_scrub_set_keeps_the_key():
    import fnmatch
    assert not any(fnmatch.fnmatchcase(KEY, p) for p in claude_gate_lane.SUBSCRIPTION_SCRUB_KEYS)


def test_the_seat_write_boundary_is_unchanged_by_the_key(tmp_root, tmp_path, monkeypatch):
    tmp_root(True)
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)
    wt = tmp_path / "wt"
    wt.mkdir()

    def allow_write():
        # the seat's sandbox call: build_sandbox with its cwd and project, no explicit allow_write
        block = claude_sandbox.build_sandbox(wt, DID, project_id="proj")
        return block.settings["sandbox"]["filesystem"]["allowWrite"]

    before = allow_write()
    env = claude_gate_lane.seat_env_overlay(DID, tmp_path / "data")
    assert allow_write() == before == sorted({str(wt.resolve()), env[KEY]})


PYTEST_KEY = "PYTEST_DEBUG_TEMPROOT"  # pytest's tmp_path root, read before tempfile.gettempdir() (r1)


def test_key_set_points_the_seat_pytest_temproot_at_its_dispatch_dir(tmp_root, tmp_path):
    root = tmp_root(True)
    env = claude_gate_lane.seat_env_overlay(DID, tmp_path / "data")
    assert env[PYTEST_KEY] == env["TMPDIR"] == str(root / DID)


def test_key_unset_adds_no_pytest_temproot(tmp_root, tmp_path):
    tmp_root(False)
    assert PYTEST_KEY not in claude_gate_lane.seat_env_overlay(DID, tmp_path / "data")


def test_the_seat_scrub_set_keeps_the_pytest_key():
    import fnmatch
    assert not any(fnmatch.fnmatchcase(PYTEST_KEY, p) for p in claude_gate_lane.SUBSCRIPTION_SCRUB_KEYS)
