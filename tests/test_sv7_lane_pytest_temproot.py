"""SV-7 (OI-3365): codex gate, provider lane and panel seat give pytest their own temp root."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "scripts"))

import codex_review_argv  # noqa: E402
import gate_runner  # noqa: E402
import plan_gate_panel  # noqa: E402
import provider_dispatch  # noqa: E402
import provider_switch  # noqa: E402
import worktree_location as wl  # noqa: E402
from content_boundary_pin import pin_boundary  # noqa: E402

KEY = "PYTEST_DEBUG_TEMPROOT"  # the literal pytest reads, so the red run fails on behaviour
LEAK = [pytest.param("/elsewhere", id="leak"), pytest.param(None, id="unset")]


@pytest.fixture
def caller_env(monkeypatch):
    def set_it(value):
        if value is None:
            monkeypatch.delenv(KEY, raising=False)
        else:
            monkeypatch.setenv(KEY, value)
    return set_it


@pytest.mark.parametrize("inherited", LEAK)
def test_codex_gate_child_temproot_is_its_scratch(inherited, caller_env, monkeypatch, tmp_path):
    caller_env(inherited)
    seen = {}

    class Stop(Exception):
        pass

    def fake_popen(*a, **kw):
        seen.update(kw["env"])
        raise Stop

    monkeypatch.setattr(gate_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(gate_runner._rec, "gate_never_switched", lambda gate: True)
    runner = gate_runner.GateRunner.__new__(gate_runner.GateRunner)
    monkeypatch.setattr(runner, "_build_gate_cmd", lambda *a, **kw: ["codex", "-c", codex_review_argv.UNPROVEN], raising=False)
    monkeypatch.setattr(gate_runner, "_run_interpreter", lambda *a, **kw: (None, 0))
    runner._project_root, runner._state_dir = tmp_path, tmp_path / "state"
    pin_boundary(monkeypatch, tmp_path / "none.json")
    with pytest.raises(Stop):
        runner._run_with_stall_detection(gate="codex_gate", binary="codex", prompt="", timeout=5,
                                         stall_threshold=5, request_payload={}, scratch=tmp_path / "scratch")
    assert seen[KEY] == seen["TMPDIR"] == str(tmp_path / "scratch")


@pytest.mark.parametrize("inherited", LEAK)
def test_provider_lane_child_temproot_is_its_dispatch_tmpdir(inherited, caller_env, monkeypatch, tmp_path):
    caller_env(inherited)
    monkeypatch.delenv(wl.TMPDIR_ENV, raising=False)
    monkeypatch.setenv("VNX_PROJECT_ID", "proj")
    monkeypatch.setattr(wl.config_runtime, "get",
                        lambda key, strict=False: f"{tmp_path}/vol/{{project}}" if key == wl.DISPATCH_TMP_ROOT_KEY else None)
    (tmp_path / "vol" / "proj").mkdir(parents=True)
    monkeypatch.setattr(provider_switch, "worker_env_stamps",
                        lambda dispatch_id, **kw: {provider_switch.PROJECT_ENV: "proj"})
    env = provider_dispatch._worker_role_env(None, dispatch_id="sv7-lane")
    assert env[KEY] == env["TMPDIR"] and env["TMPDIR"].endswith("sv7-lane")


@pytest.mark.parametrize("inherited", LEAK)
def test_panel_seat_child_has_no_foreign_temproot(inherited, caller_env, tmp_path):
    caller_env(inherited)
    env = plan_gate_panel._seat_child_env(tmp_path, None)
    assert KEY not in env  # the seat sets no TMPDIR; the lane child sets both for its own dispatch
