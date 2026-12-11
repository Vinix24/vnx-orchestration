"""SV-4d (OI-3344): a claude builder's tool commands use the dispatch TMPDIR, via CLAUDE_CODE_TMPDIR.

Claude Code ignores the TMPDIR it inherits for its sandboxed tool commands and uses its own temp
dir (default ``/tmp/claude-<uid>``). The adapter points that dir at the dispatch TMPDIR when
VNX_DISPATCH_TMP_ROOT is set, inside the builder's existing write boundary, and adds nothing when
it is unset or for a panel seat.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import claude_sandbox  # noqa: E402
import envelope_adapters_claude as eac  # noqa: E402
import worktree_location as wl  # noqa: E402
from provider_spawns import claude_spawn  # noqa: E402

DID = "dlv-ddd444"
KEY = "CLAUDE_CODE_TMPDIR"  # the literal Claude Code reads, so the red run fails on behaviour


@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    monkeypatch.delenv(wl.TMPDIR_ENV, raising=False)
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
    state = {"raw": None}
    monkeypatch.setattr(wl.config_runtime, "get",
                        lambda key, strict=False: state["raw"] if key == wl.DISPATCH_TMP_ROOT_KEY else None)
    (tmp_path / "vol" / "proj").mkdir(parents=True)
    (tmp_path / "repo").mkdir()

    def set_on(on=True):
        state["raw"] = f"{tmp_path}/vol/{{project}}" if on else None
        return (tmp_path / "vol" / "proj").resolve()
    return set_on


def _spec():
    return SimpleNamespace(dispatch_id=DID, data_dir=Path("/d"), state_dir=Path("/d/state"),
                           role="backend-developer", dispatch_paths=None)


def test_key_set_points_claude_code_tmpdir_at_the_dispatch_dir(tmp_root):
    root = tmp_root(True)
    env = eac._worker_extra_env(_spec())
    assert env[KEY] == env["TMPDIR"] == env[wl.TMPDIR_ENV] == str(root / DID)
    assert (root / DID).is_dir()


def test_key_unset_adds_no_key(tmp_root):
    tmp_root(False)
    env = eac._worker_extra_env(_spec())
    assert KEY not in env and "TMPDIR" not in env


def test_a_seat_gets_no_claude_code_tmpdir(tmp_root):
    tmp_root(True)
    assert KEY not in eac._worker_extra_env(_spec(), seat=True)


def _run_env(monkeypatch, **kwargs):
    seen = {}

    def fake_spawn(**kw):
        seen.update(kw["extra_env"])
        raise BrokenPipeError("stop after capture")
    monkeypatch.setattr(claude_spawn, "spawn_claude", fake_spawn)
    monkeypatch.setattr(eac, "_materialize_shadow_skills", lambda spec, cwd: None)
    spec = SimpleNamespace(**vars(_spec()), instruction="x", model="opus", terminal_id="T1",
                           requires_mcp=False, deadline_seconds=60)
    assert eac.ClaudeSubprocessAdapter().run(spec, **kwargs).status == "failure"
    return seen


def test_run_passes_it_to_a_builder_spawn_and_not_to_a_seat(tmp_root, tmp_path, monkeypatch):
    root = tmp_root(True)
    assert _run_env(monkeypatch)[KEY] == str(root / DID)
    seat = _run_env(monkeypatch, sandbox_allow_write=[tmp_path / "seat"])
    assert KEY not in seat


def test_the_builder_write_boundary_covers_exactly_that_dir(tmp_root, tmp_path, monkeypatch):
    tmp_root(True)
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)
    env = eac._worker_extra_env(_spec())
    wt = tmp_path / "wt"
    wt.mkdir()
    allow = claude_sandbox.build_sandbox(wt, DID, project_id="proj").settings["sandbox"]["filesystem"]["allowWrite"]
    assert allow == sorted({str(wt.resolve()), env[KEY]})


def test_close_removes_what_claude_code_writes_inside_the_dispatch_dir(tmp_root, tmp_path):
    root = tmp_root(True)
    env = eac._worker_extra_env(_spec())
    nested = Path(env[KEY]) / "claude-501" / "pytest-of-u" / "pytest-0"
    nested.mkdir(parents=True)
    (nested / "x.txt").write_text("x")
    out = wl.close_dispatch_tmp(DID, None, repo_root=tmp_path / "repo")
    assert out.removed and not (root / DID).exists()


PYTEST_KEY = "PYTEST_DEBUG_TEMPROOT"  # the literal pytest reads before tempfile.gettempdir() (r1)


def test_key_set_points_pytest_temproot_at_the_dispatch_dir_itself(tmp_root):
    root = tmp_root(True)
    env = eac._worker_extra_env(_spec())
    assert env[PYTEST_KEY] == env["TMPDIR"] == str(root / DID)


def test_no_pytest_temproot_when_unset_or_for_a_seat(tmp_root):
    tmp_root(False)
    assert PYTEST_KEY not in eac._worker_extra_env(_spec())
    tmp_root(True)
    assert PYTEST_KEY not in eac._worker_extra_env(_spec(), seat=True)


def test_run_passes_pytest_temproot_to_a_builder_spawn_and_not_to_a_seat(tmp_root, tmp_path, monkeypatch):
    root = tmp_root(True)
    assert _run_env(monkeypatch)[PYTEST_KEY] == str(root / DID)
    assert PYTEST_KEY not in _run_env(monkeypatch, sandbox_allow_write=[tmp_path / "seat"])


def test_a_real_pytest_puts_tmp_path_under_pytest_debug_temproot(tmp_path):
    import os
    import subprocess
    temproot = tmp_path / "temproot"
    temproot.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "test_probe.py").write_text("def test_probe(tmp_path):\n    print('TMP_PATH=' + str(tmp_path))\n")
    env = {**os.environ, PYTEST_KEY: str(temproot)}
    env.pop("PYTEST_ADDOPTS", None)
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider", "test_probe.py"],
                         cwd=work, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stdout + out.stderr
    line = next(ln for ln in out.stdout.splitlines() if ln.startswith("TMP_PATH="))
    seen = Path(line.split("=", 1)[1]).resolve()
    assert seen.is_relative_to(temproot.resolve())
