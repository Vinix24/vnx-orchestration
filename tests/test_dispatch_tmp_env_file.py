"""OI-3506: the shell commands of a claude builder and a claude gate seat get the TMPDIR of their own dispatch.

Claude Code gives a sandboxed command ``TMPDIR=/tmp/claude-<uid>``, one folder for all sessions. Only the
file named in ``CLAUDE_ENV_FILE`` moves it, so the lane writes one per dispatch outside the write boundary
and removes it at the close. The names are literals here: they are what Claude Code and the lane agree on.
"""
import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import claude_gate_lane  # noqa: E402
import claude_sandbox  # noqa: E402
import dispatch_envelope  # noqa: E402
import dispatch_worktree_isolation  # noqa: E402
import envelope_adapters_claude as eac  # noqa: E402
import subprocess_adapter  # noqa: E402
import worktree_location as wl  # noqa: E402
from provider_spawns import claude_spawn  # noqa: E402

DID = "dlv-eee555"
NAME = "CLAUDE_ENV_FILE"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A state dir, a worktree and a tmp root with a space and quotes in its name; ``spawns`` holds each start."""
    for name in (NAME, wl.TMPDIR_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
    volume = tmp_path / "a vol's \"x\" $HOME"
    (volume / "proj").mkdir(parents=True)
    for name in ("wt", "repo", "data"):
        (tmp_path / name).mkdir()
    w = SimpleNamespace(raw=f"{volume}/{{project}}", root=(volume / "proj").resolve(), wt=tmp_path / "wt",
                        repo=tmp_path / "repo", data=tmp_path / "data", state=tmp_path / "data" / "state", spawns=[])
    w.dir = w.state / "claude_env"
    monkeypatch.setattr(wl.config_runtime, "get",
                        lambda key, strict=False: w.raw if key == wl.DISPATCH_TMP_ROOT_KEY else None)
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)
    monkeypatch.setattr(eac, "_materialize_shadow_skills", lambda spec, cwd: None)

    def fake_spawn(**kw):
        # what ``SubprocessAdapter.deliver`` makes of the call: the child's env and its write list
        _, argv, refused = subprocess_adapter._sandbox_step(
            kw["cwd"], kw["dispatch_id"], kw.get("extra_cli_args"), kw["sandbox"], extra_env=kw["extra_env"],
            allow_write=kw.get("sandbox_allow_write"))
        assert not refused
        env = subprocess_adapter._child_env(kw["dispatch_id"], kw["extra_env"], kw["scrub_env_keys"])
        allow = json.loads(argv[argv.index("--settings") + 1])["sandbox"]["filesystem"]["allowWrite"]
        w.spawns.append(SimpleNamespace(env=env, allow=allow, had_file=Path(env.get(NAME, "")).is_file()))
        raise BrokenPipeError("stop after capture")
    monkeypatch.setattr(claude_spawn, "spawn_claude", fake_spawn)
    return w


def _build(w, did=DID, **kwargs):
    spec = SimpleNamespace(dispatch_id=did, data_dir=w.data, state_dir=w.state, role="backend-developer",
                           dispatch_paths=None, instruction="x", model="opus", terminal_id="T1",
                           requires_mcp=False, deadline_seconds=60)
    assert eac.ClaudeSubprocessAdapter().run(spec, cwd=w.wt, **(kwargs or {"report_in_worktree": True})).status == "failure"
    return w.spawns[-1]


def _gate_seat(w, monkeypatch, result=None):
    """One ``run_claude_seat``; with *result* the run ends and closes, else the spawn stops it."""
    capture = claude_spawn.spawn_claude

    def spawn(**kw):
        try:
            capture(**kw)
        except BrokenPipeError:
            if result is None:
                raise
        return result
    monkeypatch.setattr(claude_spawn, "spawn_claude", spawn)
    monkeypatch.setattr(dispatch_worktree_isolation, "create_dispatch_worktree", lambda *a, **k: w.wt)
    monkeypatch.setattr(claude_gate_lane, "_remove_seat_worktree", lambda *a: None)
    monkeypatch.setattr(claude_gate_lane, "_govern", lambda run: "text")
    with pytest.raises(BrokenPipeError) if result is None else nullcontext():
        claude_gate_lane.run_claude_seat(dispatch_id=DID, model="opus", prompt="p", data_dir=w.data, project_root=w.repo,
                                         base_ref="origin/main", deadline_seconds=60)
    return w.spawns[-1]


@pytest.fixture(params=["builder", "gate seat"])
def start(request, world, monkeypatch):
    return (lambda: _build(world)) if request.param == "builder" else (lambda: _gate_seat(world, monkeypatch))


def test_the_commands_of_the_spawn_get_the_dispatch_tmpdir(world, start):
    env = start().env
    path = Path(env.get(NAME, ""))
    assert path.is_file() and path.stat().st_mode & 0o777 == 0o600 and len(path.read_text().splitlines()) == 1
    for shell in ("/bin/sh", "bash"):
        out = subprocess.run([shell, "-c", '. "$1"; bash -c \'printf %s "$TMPDIR"\'', "x", str(path)],
                             env={"PATH": "/usr/bin:/bin", "TMPDIR": "/shared"}, capture_output=True, text=True)
        assert out.stdout == str(world.root / DID) == env["TMPDIR"], out.stderr


def test_the_file_lies_outside_the_write_boundary_of_the_same_spawn(world, start):
    seen = start()
    path = Path(seen.env.get(NAME, ""))
    assert path.is_absolute() and str(world.root / DID) in seen.allow and str(world.wt.resolve()) in seen.allow
    assert not [allowed for allowed in seen.allow if path.resolve().is_relative_to(allowed)]


def test_key_unset_gives_no_variable_and_no_file(world, start):
    """Guards old behaviour: without the key nothing changes."""
    world.raw = None
    assert NAME not in start().env and not world.dir.exists()


def test_a_panel_seat_gets_no_variable_and_no_file(world):
    """Guards old behaviour: the write boundary of a panel seat holds no dispatch TMPDIR."""
    assert NAME not in _build(world, sandbox_allow_write=[world.wt / "seat"]).env and not world.dir.exists()


@pytest.mark.parametrize("key_set", [True, False])
def test_the_variable_of_the_parent_never_comes_through(world, start, monkeypatch, key_set):
    monkeypatch.setenv(NAME, "/parent/session.sh")
    if not key_set:
        world.raw = None
    assert start().env.get(NAME) == (str((world.dir / f"{DID}.sh").resolve()) if key_set else None)


def test_a_failed_write_is_one_warning_and_the_spawn_starts(world, start, caplog, monkeypatch):
    monkeypatch.setenv(NAME, "/parent/session.sh")
    world.state.mkdir()
    world.dir.write_text("a file where the folder must come")
    env = start().env
    assert NAME not in env and env["TMPDIR"] == str(world.root / DID)
    assert len([r for r in caplog.records if DID in r.getMessage() and "share /tmp/claude-<uid>" in r.getMessage()]) == 1


def _end(w, monkeypatch, status):
    """The real close of the envelope for a run that ended with *status*."""
    monkeypatch.setattr(dispatch_envelope, "finalize_lane_exit", lambda *a, **k: None)
    monkeypatch.setattr(dispatch_envelope, "_archive_late_dispatch_events", lambda *a: None)
    monkeypatch.setattr(dispatch_worktree_isolation, "remove_dispatch_worktree", lambda *a, **k: None)
    monkeypatch.setattr(dispatch_envelope, "_govern", lambda *a, **k: ("report.md", "r.ndjson"))
    lane = dispatch_envelope._LaneExit(SimpleNamespace(is_v3=False), state_dir=w.state, wt_path=w.wt,
                                       dispatch_id=DID, project_root=w.repo, terminal_id="T1")
    return lane.govern(SimpleNamespace(), SimpleNamespace(status=status, error=None, completion_text="",
                                                          governed_status=None), None, None)


@pytest.mark.parametrize("status", ["success", "failure", "timeout"])
def test_the_end_of_a_dispatch_removes_its_own_file_only(world, monkeypatch, status):
    _build(world)
    _build(world, "dlv-eee5555")
    assert sorted(p.name for p in world.dir.glob("*")) == [f"{DID}.sh", "dlv-eee5555.sh"]
    assert _end(world, monkeypatch, status).status == status
    assert [p.name for p in world.dir.iterdir()] == ["dlv-eee5555.sh"]
    assert not (world.root / DID).exists() and (world.root / "dlv-eee5555").is_dir()


@pytest.mark.parametrize("code, timed_out", [(0, False), (1, False), (1, True)])
def test_the_end_of_a_gate_seat_removes_its_file(world, monkeypatch, code, timed_out):
    seen = _gate_seat(world, monkeypatch, SimpleNamespace(model_resolved="opus", returncode=code, timed_out=timed_out))
    assert seen.had_file and not list(world.dir.iterdir()) and not (world.root / DID).exists()


def test_a_file_that_cannot_be_removed_is_one_warning_and_the_same_result(world, monkeypatch, caplog):
    (world.dir / f"{DID}.sh").mkdir(parents=True)  # a folder: ``unlink`` refuses it on every platform
    assert _end(world, monkeypatch, "success").status == "success"
    assert len([r for r in caplog.records if "command env file" in r.getMessage() and DID in r.getMessage()]) == 1


@pytest.mark.parametrize("bad", ["..", "../victim", "/victim"])
def test_an_id_with_a_path_in_it_removes_nothing_elsewhere(world, caplog, bad):
    world.dir.mkdir(parents=True)
    victim = world.state / "victim.sh"
    victim.write_text("keep")
    assert not wl.close_dispatch_tmp(bad, world.state, repo_root=world.repo).removed
    assert victim.read_text() == "keep" and "command env file" in caplog.text
