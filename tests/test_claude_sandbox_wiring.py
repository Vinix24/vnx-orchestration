"""ADR-100 decisions 1 and 6: the claude lanes start in the sandbox; the report path follows the lane."""
from __future__ import annotations

import dataclasses
import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import claude_sandbox
import envelope_adapters_claude as eac
import worker_permissions
from envelope_types import EnvelopeSpec
from prompt_assembler import PromptAssembler
from subprocess_adapter import SubprocessAdapter


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    return wt


def _deliver(worktree: Path, extra_cli_args=None, sandbox: bool = True, extra_env=None):
    calls = {}

    def fake_popen(cmd, **kwargs):
        calls["cmd"] = list(cmd)
        proc = MagicMock()
        proc.pid = 4242
        proc.stdout = io.BytesIO(b"")
        return proc

    with patch("subprocess_adapter.subprocess.Popen", side_effect=fake_popen) as popen, \
            patch("subprocess_adapter.os.setsid", create=True):
        adapter = SubprocessAdapter()
        adapter._get_event_store = lambda: None
        result = adapter.deliver("T1", "disp-1", instruction="do", model="sonnet",
                                 role="backend-developer", cwd=worktree, extra_cli_args=extra_cli_args,
                                 sandbox=sandbox, extra_env=extra_env)
    return result, calls.get("cmd"), popen


def test_subprocess_argv_carries_sandbox_and_deny_rules(worktree: Path) -> None:
    result, cmd, _ = _deliver(worktree)
    assert result.success
    assert cmd.count("--settings") == 1
    block = json.loads(cmd[cmd.index("--settings") + 1])["sandbox"]
    assert block["enabled"] is True and block["failIfUnavailable"] is True
    assert str(worktree.resolve()) in block["filesystem"]["allowWrite"]
    assert cmd[-2] == "--disallowedTools" and f"Read(/{Path.home() / '.ssh'})" in cmd[-1]


@pytest.mark.parametrize("ambient_project", [None, "other-project"])
def test_subprocess_passes_dispatch_project(worktree: Path, tmp_path: Path, monkeypatch, ambient_project) -> None:
    monkeypatch.setenv("VNX_DISPATCH_TMP_ROOT", str(tmp_path / "{project}"))
    if ambient_project is not None:
        monkeypatch.setenv("VNX_PROJECT_ID", ambient_project)
    with patch.object(claude_sandbox, "build_sandbox", wraps=claude_sandbox.build_sandbox) as build:
        result, cmd, _ = _deliver(worktree, extra_env={"VNX_PROJECT_ID": "p1"})
    build.assert_called_once_with(worktree, "disp-1", project_id="p1")
    assert result.success
    block = json.loads(cmd[cmd.index("--settings") + 1])["sandbox"]
    assert str(tmp_path.resolve() / "p1" / "disp-1") in block["filesystem"]["allowWrite"]
    assert os.environ.get("VNX_PROJECT_ID") == ambient_project


def test_subprocess_refuses_before_spawn_when_unsandboxed(worktree: Path, monkeypatch) -> None:
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: False)
    result, cmd, popen = _deliver(worktree)
    assert result.success is False and "lane_unsandboxed" in result.failure_reason
    popen.assert_not_called()
    assert cmd is None


def test_subprocess_refuses_tmp_root_without_project(worktree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("VNX_DISPATCH_TMP_ROOT", str(tmp_path / "{project}"))
    result, cmd, popen = _deliver(worktree)
    assert result.success is False and "lane_unsandboxed: tmp location unresolved: no project_id" in result.failure_reason
    popen.assert_not_called()
    assert cmd is None


def test_harness_lane_argv_unchanged(worktree: Path) -> None:
    result, cmd, _ = _deliver(worktree, extra_cli_args=["--bare"])
    assert result.success
    assert "--settings" not in cmd and "Read(" not in " ".join(cmd)


def test_headless_builder_args_have_no_second_settings(worktree: Path) -> None:
    carried = ["--settings", json.dumps({"model": "x"}), f"--settings={json.dumps({'env': {}})}"]
    _, cmd, _ = _deliver(worktree, extra_cli_args=carried)
    assert cmd.count("--settings") == 1 and not any(a.startswith("--settings=") for a in cmd)
    merged = json.loads(cmd[cmd.index("--settings") + 1])
    assert merged["model"] == "x" and merged["sandbox"]["enabled"] is True


def test_gh_left_the_worker_allow_list() -> None:
    assert "Bash(gh:*)" not in worker_permissions.DEFAULT_CODE_WORKER_TOOLS
    assert "Bash(gh:*)" not in (Path(__file__).resolve().parents[1] / "scripts/lib/prompts/roles/backend-developer.md"
                                ).read_text(encoding="utf-8")


def _spec(tmp_path: Path) -> EnvelopeSpec:
    return EnvelopeSpec(dispatch_id="d-9", terminal_id="T1", provider="claude", model="sonnet",
                        instruction="x", role="backend-developer", pr_id=None,
                        state_dir=tmp_path / "state", data_dir=tmp_path / "data")


def test_prompt_and_env_point_at_worktree_report(tmp_path: Path, worktree: Path, monkeypatch) -> None:
    monkeypatch.setenv("VNX_REPORT_IN_WORKTREE", "1")
    prompt = PromptAssembler().assemble({"role": "backend-developer", "dispatch_id": "d-9",
                                         "data_dir": str(tmp_path / "data")}, "do it")
    prompt = prompt.context + prompt.instruction
    assert ".vnx/report/d-9.md" in prompt and "{{REPORT_PATH}}" not in prompt


def _run_adapter(tmp_path: Path, cwd: Path, role: str = "backend-developer", **kw) -> dict:
    seen = {}
    fake = MagicMock(side_effect=lambda **k: seen.update(k) or (_ for _ in ()).throw(BrokenPipeError("stop")))
    spec = dataclasses.replace(_spec(tmp_path), role=role)
    with patch("provider_spawns.claude_spawn.spawn_claude", fake):
        eac.ClaudeSubprocessAdapter().run(spec, cwd=cwd, **kw)
    return seen


def test_a_panel_seat_is_not_sandboxed_and_keeps_the_store_path(tmp_path: Path, worktree: Path) -> None:
    seen = _run_adapter(tmp_path, worktree)  # the panel call: no report_in_worktree
    store = str(tmp_path / "data" / "unified_reports" / "d-9.md")
    assert seen["sandbox"] is False and seen["extra_env"]["VNX_REPORT_PATH"] == store
    assert "Report location" not in seen["prompt"] and ".vnx/report" not in seen["prompt"]
    _, cmd, _ = _deliver(worktree, sandbox=False)
    assert "--settings" not in cmd and f"Read(/{Path.home() / '.ssh'})" not in " ".join(cmd)


@pytest.mark.parametrize("role", ["quality-engineer", "backend-developer", "system-architect"])
def test_every_sandboxed_builder_gets_the_worktree_report_block(tmp_path: Path, worktree: Path, role: str) -> None:
    seen = _run_adapter(tmp_path, worktree, role, report_in_worktree=True)
    assert seen["sandbox"] is True
    assert seen["extra_env"]["VNX_REPORT_PATH"] == str(worktree / ".vnx" / "report" / "d-9.md")
    assert seen["prompt"].startswith("x") and "overrides any other report path" in seen["prompt"]
    assert all(t in seen["prompt"] for t in (".vnx/report/d-9.md", ".vnx/report/d-9.junit.xml", "uncommitted"))


@pytest.mark.parametrize("status", ["failure", "timeout", "raises"])
def test_report_is_collected_before_governance_on_every_outcome(tmp_path: Path, status: str) -> None:
    import dispatch_envelope as de
    wt = tmp_path / "wt"
    (wt / ".vnx" / "report").mkdir(parents=True)
    (wt / ".vnx" / "report" / "d-9.md").write_text("authored report")
    store = tmp_path / "data" / "unified_reports" / "d-9.md"
    at_govern = []
    exit_ = MagicMock()
    exit_.govern.side_effect = lambda *a, **kw: at_govern.append(store.read_text() if store.exists() else None)

    def worker():
        if status == "raises":
            raise RuntimeError("boom")
        return MagicMock(status=status, returncode=1)

    with patch.object(de, "_capture_remote_url", return_value=None), \
            patch.object(de, "_resolve_phantom_diff", return_value=None):
        de._work_then_govern(exit_, MagicMock(dispatch_id="d-9"), _spec(tmp_path), worker, lane_word="headless",
                             state_dir=tmp_path, wt_path=wt, project_root=tmp_path, base_ref="main",
                             target_branch="b", target_remote_head=None, skip_pr=True, integrity=None)
    assert at_govern == ["authored report"]
