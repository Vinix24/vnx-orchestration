"""ADR-100 decision 4: codex reviews read-only and a codex build spec is refused (`lane_unsandboxed`)."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

VNX_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(VNX_ROOT / "scripts"), str(VNX_ROOT / "scripts" / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config_registry as cr

_INSTRUCTION = "# build\n\nDo the work.\n"


@pytest.fixture(autouse=True)
def _clean_config(monkeypatch):
    import config_runtime as crt
    for key in list(cr.CONFIG_REGISTRY):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(f"VNX_OVERRIDE_{cr._bare(key)}", raising=False)
    monkeypatch.setenv("VNX_MORNING_PAUSE_ENABLED", "false")
    for key in [k for k in os.environ if k.startswith("VNX_OVERRIDE_PROVIDER_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    for reset in (crt._wired_for.clear, lambda: cr.set_db_resolver(None), lambda: cr.set_default_project_id(None)):
        reset()
    yield
    for reset in (crt._wired_for.clear, lambda: cr.set_db_resolver(None), lambda: cr.set_default_project_id(None)):
        reset()


def _compile(tmp_path, provider):
    from dispatch_plan import RuntimeSnapshot, compile_plan
    from dispatch_spec import DispatchSpec, ValidatedSpec

    ifile = tmp_path / "instruction.md"
    ifile.write_text(_INSTRUCTION, encoding="utf-8")
    spec = DispatchSpec(
        schema_version=1, project_id="vnx-dev", dispatch_id="s5-codex-001", staging_id="staging-001",
        instruction_file=ifile, role="backend-developer", target_slot="T1", gate="codex_gate",
        dispatch_paths=(), provider=provider,
    )
    slots = ["T0", "T1", "T2", "T3"]
    snapshot = RuntimeSnapshot(
        staging_promoted=True, target_health={s: "healthy" for s in slots},
        target_capable={s: True for s in slots}, model_pins={},
        claude_serial_enabled=True, constraint_verdicts=(), claude_api_metered=False,
    )
    vspec = ValidatedSpec(spec=spec, instruction_text=_INSTRUCTION, normalized_paths=(),
                          instruction_sha256=hashlib.sha256(_INSTRUCTION.encode()).hexdigest())
    return compile_plan(vspec, snapshot)


def test_reviewer_prefix_is_read_only():
    from codex_review_argv import codex_review_argv_prefix

    assert codex_review_argv_prefix() == ["codex", "exec", "--json", "--sandbox", "read-only"]


def test_gate_runner_codex_argv_carries_read_only():
    import gate_runner

    argv = gate_runner.GATE_CLI_ARGS["codex_gate"]
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert not [a for a in argv if "bypass" in a]


def test_gate_runner_default_args_stay_read_only_without_a_scratch():
    import gate_runner  # ADR-104: workspace-write needs a scratch

    runner = gate_runner.GateRunner.__new__(gate_runner.GateRunner)
    cmd = runner._build_gate_cmd("codex_gate", "codex", {})
    assert cmd[cmd.index("--sandbox") + 1] == "read-only" and "workspace-write" not in cmd


def test_codex_wrapper_argv_carries_read_only():
    import codex_wrapper

    done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    with mock.patch.object(codex_wrapper.subprocess, "run", return_value=done) as run, \
            mock.patch("provider_costs.emit_provider_cost"):
        codex_wrapper.codex_exec("p", model="gpt-test")
    cmd = run.call_args.args[0]
    assert cmd[cmd.index("--sandbox") + 1] == "read-only"
    assert not [a for a in cmd if "bypass" in a]


def test_no_bypass_flag_in_scripts():
    hits = [
        str(f.relative_to(VNX_ROOT)) for f in (VNX_ROOT / "scripts").rglob("*")
        if f.suffix in {".py", ".sh"} and "dangerously-bypass-approvals-and-sandbox" in f.read_text(errors="replace")
    ]
    assert hits == [], hits


@pytest.mark.parametrize("name, refused", [("CODEX", True), ("CLAUDE", False)])
def test_codex_build_spec_is_refused_before_any_spawn(tmp_path, name, refused):
    from dispatch_plan import ExecutionPlan, Reject
    from dispatch_spec import Provider

    if not refused:  # the claude plan may probe its environment; only the refused route must never spawn
        assert isinstance(_compile(tmp_path, Provider[name]), ExecutionPlan)
        return
    with mock.patch("subprocess.Popen") as popen:
        result = _compile(tmp_path, Provider[name])
    popen.assert_not_called()
    assert isinstance(result, Reject) and result.code == "lane_unsandboxed"
    assert "codex" in result.reason


def test_codex_build_argv_without_sandbox_flag_has_no_record():
    from provider_spawns import codex_spawn

    with pytest.raises(ValueError, match="--sandbox"):
        codex_spawn._codex_policy_record(["codex", "exec", "--json"], None, "d" * 8, "d-1", "T1")
