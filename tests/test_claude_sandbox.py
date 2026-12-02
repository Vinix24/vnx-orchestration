"""ADR-100 decisions 1 and 6: the claude sandbox block, its preflight and the lane argv."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import claude_sandbox
from claude_sandbox import LaneUnsandboxed, apply_to_argv, build_sandbox, deny_args


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                    "-q", "--allow-empty", "-m", "i"], check=True)
    wt = tmp_path / "outside-root" / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "b", str(wt)], check=True)
    return wt


def test_block_keys_and_values(worktree: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/acct/cfg")
    monkeypatch.setenv("SOME_API_TOKEN", "x")
    sb = build_sandbox(worktree, "d-1", home=Path("/home/u")).settings["sandbox"]
    assert sb["enabled"] is True and sb["failIfUnavailable"] is True
    assert sb["allowUnsandboxedCommands"] is False
    assert sb["network"]["allowedDomains"] == []
    assert sb["credentials"]["mode"] == "deny" and "env" not in sb["credentials"]
    assert {"GH_TOKEN", "GITHUB_TOKEN", "SOME_API_TOKEN"} <= set(sb["credentials"]["envVars"])
    deny = set(sb["filesystem"]["denyRead"])
    for p in ("/home/u/.codex", "/home/u/.config/gh", "/home/u/.ssh", "/home/u/.claude",
              "/home/u/.claude-salesminds", "/home/u/.vnx-data", "/home/u/Library/Keychains", "/acct/cfg"):
        assert p in deny


def test_deny_rules_cover_read_edit_write(worktree: Path) -> None:
    sb = build_sandbox(worktree, "d-1", home=Path("/home/u"))
    for tool in ("Read", "Edit", "Write"):
        assert f"{tool}(/home/u/Library/Keychains/**)" in sb.deny_rules
    assert deny_args(sb)[0] == "--disallowedTools"


def test_allow_write_is_resolved_worktree_not_vnx_data_path(worktree: Path) -> None:
    allow = build_sandbox(worktree, "d-1").settings["sandbox"]["filesystem"]["allowWrite"]
    assert str(worktree.resolve()) in allow
    assert str((worktree.parent.parent / "repo" / ".git").resolve()) in allow
    assert not any(".vnx-data/worktrees" in p for p in allow)


def test_dispatch_tmp_dir_joins_allow_write(worktree: Path, tmp_path: Path) -> None:
    tmp = tmp_path / "dtmp" / "d-1"
    with patch("worktree_location.dispatch_tmp_dir", return_value=tmp):
        allow = build_sandbox(worktree, "d-1").settings["sandbox"]["filesystem"]["allowWrite"]
    assert str(tmp.resolve()) in allow


def test_unreadable_tmp_location_refuses(worktree: Path) -> None:
    with patch("worktree_location.dispatch_tmp_dir", side_effect=RuntimeError("boom")):
        with pytest.raises(LaneUnsandboxed, match="lane_unsandboxed"):
            build_sandbox(worktree, "d-1")


@pytest.mark.parametrize("platform,exists", [("linux", True), ("darwin", False)])
def test_preflight_refuses(monkeypatch, platform: str, exists: bool) -> None:
    monkeypatch.undo()  # drop the autouse probe stub; patch the OS facts instead
    with patch.object(claude_sandbox.sys, "platform", platform), \
            patch.object(claude_sandbox.os.path, "exists", return_value=exists):
        with pytest.raises(LaneUnsandboxed) as ei:
            claude_sandbox.preflight()
    assert ei.value.reason == "lane_unsandboxed"


def test_apply_to_argv_one_settings_merged(worktree: Path) -> None:
    sb = build_sandbox(worktree, "d-1")
    own = json.dumps({"claudeMdExcludes": ["x"]})
    for given in (None, ["--settings", own, "--setting-sources", "project"]):
        out = apply_to_argv(given, sb)
        assert out.count("--settings") == 1
        merged = json.loads(out[out.index("--settings") + 1])
        assert merged["sandbox"]["enabled"] is True
        assert ("claudeMdExcludes" in merged) == (given is not None)


def _deliver(extra_cli_args, cwd, probe=True):
    from subprocess_adapter import SubprocessAdapter

    proc = MagicMock(stdout=iter([]), returncode=0, pid=1)
    proc.wait.return_value = 0
    with patch("subprocess.Popen", return_value=proc) as popen, \
            patch.object(claude_sandbox, "_probe_sandbox", lambda: probe), \
            patch.object(claude_sandbox, "_git_common_dir", return_value=None):
        result = SubprocessAdapter().deliver("T1", "d-1", instruction="do it", model="sonnet",
                                             cwd=cwd, extra_cli_args=extra_cli_args, role="backend-developer")
    return result, popen


def test_subprocess_argv_carries_sandbox_and_deny_rules(worktree: Path) -> None:
    _, popen = _deliver(["--setting-sources", "user,project,local"], worktree)
    cmd = popen.call_args.args[0]
    assert cmd.count("--settings") == 1
    assert json.loads(cmd[cmd.index("--settings") + 1])["sandbox"]["enabled"] is True
    assert cmd.index("do it") < len(cmd) - 2  # the prompt precedes the variadic deny flag
    assert any(a.startswith("Read(") and "Keychains" in a for a in cmd[-1].split(","))


def test_subprocess_refuses_before_spawn_when_unsandboxed(worktree: Path) -> None:
    result, popen = _deliver(None, worktree, probe=False)
    assert result.success is False and result.failure_reason.startswith("lane_unsandboxed")
    popen.assert_not_called()


def test_harness_lane_argv_unchanged(worktree: Path) -> None:
    _, popen = _deliver(["--bare"], worktree, probe=False)
    assert "--settings" not in popen.call_args.args[0]


def test_headless_builder_args_have_no_second_settings(worktree: Path, monkeypatch) -> None:
    import envelope_adapters_claude as eac

    monkeypatch.setattr(eac, "_setting_sources", lambda: ["project", "local"])
    out = apply_to_argv(eac._builder_cli_args(), build_sandbox(worktree, "d-1"))
    assert out.count("--settings") == 1
    assert "claudeMdExcludes" in json.loads(out[out.index("--settings") + 1])


def test_gh_left_the_worker_allow_list() -> None:
    import worker_permissions
    import subprocess_adapter

    assert "Bash(gh:*)" not in worker_permissions.DEFAULT_CODE_WORKER_TOOLS
    assert "Bash(gh:*)" not in subprocess_adapter._FALLBACK_CODE_WORKER_TOOLS


def test_prompt_and_env_point_at_worktree_report(tmp_path: Path, monkeypatch) -> None:
    from envelope_adapters_claude import _worker_extra_env
    from envelope_types import EnvelopeSpec
    from prompt_assembler import PromptAssembler

    monkeypatch.setenv("VNX_REPORT_IN_WORKTREE", "1")
    assert PromptAssembler()._resolve_report_path({"dispatch_id": "d-1", "data_dir": str(tmp_path)}) \
        == ".vnx/report/d-1.md"
    spec = MagicMock(spec=EnvelopeSpec, dispatch_id="d-1", data_dir=tmp_path, role=None,
                     dispatch_paths=None, state_dir=tmp_path)
    with patch("envelope_adapters_claude._switch_stamps", return_value={}):
        env = _worker_extra_env(spec, tmp_path / "wt")
    assert env["VNX_REPORT_PATH"] == str(tmp_path / "wt" / ".vnx" / "report" / "d-1.md")
