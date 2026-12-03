"""ADR-100 decisions 1 and 6: the claude sandbox block, its preflight and the lane argv."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import claude_sandbox
from claude_sandbox import LaneUnsandboxed, apply_to_argv, build_sandbox, deny_args


@pytest.fixture(autouse=True)
def _sandbox_probe(monkeypatch) -> None:
    monkeypatch.setattr(claude_sandbox, "_probe_sandbox", lambda: True)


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
              "/home/u/.vnx-data", "/home/u/Library/Keychains", "/acct/cfg"):
        assert p in deny


def test_every_claude_config_location_is_denied(worktree: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude-other").mkdir()
    (home / ".claude.json").write_text("{}")
    (home / ".clauded").mkdir()
    deny = set(build_sandbox(worktree, "d-1", home=home).settings["sandbox"]["filesystem"]["denyRead"])
    assert {str(home / n) for n in (".claude", ".claude-other", ".claude.json")} <= deny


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
