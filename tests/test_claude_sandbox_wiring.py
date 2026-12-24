"""ADR-100 decisions 1 and 6: the claude lanes start in the sandbox; the report path follows the lane."""
from __future__ import annotations

import dataclasses
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import claude_sandbox
import envelope_adapters_claude as eac
import review_read_deny
import worker_permissions
from envelope_types import EnvelopeSpec
from prompt_assembler import PromptAssembler
from provider_spawns import deepseek_harness_spawn, glm_harness_spawn, harness_config_dir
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
    os.utime(wt / ".vnx" / "report" / "d-9.md", (4_000_000_000, 4_000_000_000))  # written during the attempt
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


# ADR-100 A3: the --bare harness review seats carry the credential deny rules.


@pytest.fixture
def seat_home(tmp_path: Path, monkeypatch) -> Path:
    """An own HOME and data dir, so no operator file is listed or written."""
    home = tmp_path / "home"
    (home / ".config" / "vnx").mkdir(parents=True)
    (home / ".config" / "vnx" / "some-service.env").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("VNX_PROVIDER_ENV_FILE", str(home / "provider.env"))
    for name in ("CLAUDE_CONFIG_DIR", "VNX_PRIVATE_NAMES_FILE"):
        monkeypatch.delenv(name, raising=False)
    return home


def _seat(lane_name: str, worktree: Path):
    """Run one review seat down to Popen; return (spawn result, claude argv or None)."""
    lane = glm_harness_spawn if lane_name == "glm" else deepseek_harness_spawn
    spawn = getattr(lane, f"spawn_{lane.__name__.rsplit('.', 1)[-1].removesuffix('_spawn')}")
    argv = []
    real_popen = subprocess.Popen

    def fake_popen(cmd, **kwargs):
        if Path(str(cmd[0])).name != "claude":
            return real_popen(cmd, **kwargs)
        argv.extend(cmd)
        proc = MagicMock(pid=4242, returncode=0, stdout=io.BytesIO(b""))
        proc.poll.return_value = 0
        return proc

    with patch("subprocess_adapter.subprocess.Popen", side_effect=fake_popen), \
            patch("subprocess_adapter.os.setsid", create=True), \
            patch.object(glm_harness_spawn, "_proxy_reachable", return_value=True), \
            patch.object(SubprocessAdapter, "_get_event_store", lambda self: None), \
            patch.object(SubprocessAdapter, "read_events_with_timeout", lambda self, t, **k: iter([])):
        result = spawn(prompt="review", model=None, dispatch_id=f"seat-{lane_name}", terminal_id="T1",
                       cwd=worktree, extra_env={"VNX_WORKER_ROLE": "review-gate"})
    return result, argv or None


def _flag_entries(argv, flag: str):
    return [entry for a, value in zip(argv, argv[1:]) if a == flag for entry in value.split(",")]


@pytest.mark.parametrize("lane_name", ["deepseek", "glm"])
def test_harness_seat_argv_carries_the_exact_credential_deny_rules(seat_home, worktree, lane_name, monkeypatch) -> None:
    monkeypatch.setattr(claude_sandbox, "sys", MagicMock(platform="darwin"))
    _, argv = _seat(lane_name, worktree)
    paths = [*claude_sandbox.seat_deny_read_paths(), *map(str, review_read_deny.shared_temp_folder())]
    assert str(seat_home / ".ssh") in paths and str(seat_home / ".config" / "vnx" / "some-service.env") in paths
    expected = {f"{tool}(/{volume}{p}{suffix})" for p in paths for tool in ("Read", "Grep", "Glob")
                for suffix in ("", "/**") for volume in ("", "/System/Volumes/Data")}
    denied = _flag_entries(argv, "--disallowedTools")
    assert {r for r in denied if r.startswith(("Read(", "Grep(", "Glob("))} == expected
    assert {"Bash(git stash:*)", "mcp__*"} <= set(denied)
    assert "--bare" in argv


@pytest.mark.parametrize("lane_name", ["deepseek", "glm"])
def test_harness_seat_tool_set_is_exact(seat_home, worktree, lane_name) -> None:
    _, argv = _seat(lane_name, worktree)
    for flag in ("--tools", "--allowedTools"):
        assert sorted(_flag_entries(argv, flag)) == ["Glob", "Grep", "Read"]
    assert set(claude_sandbox.SEAT_READ_TOOLS) == {"Read", "Grep", "Glob"}


@pytest.mark.parametrize("lane_name", ["deepseek", "glm"])
@pytest.mark.parametrize("keep", [0, -1], ids=["no-rules", "one-rule-short"])
def test_harness_seat_without_the_rules_is_refused(seat_home, worktree, lane_name, keep) -> None:
    real = harness_config_dir._with_seat_deny_rules
    broken = lambda args, rules: real(args, rules[:keep]) if keep else list(args)
    with patch.object(harness_config_dir, "_with_seat_deny_rules", broken):
        result, argv = _seat(lane_name, worktree)
    assert argv is None
    assert result.returncode == 1 and result.spawn_refused == "lane_unsandboxed"
    assert result.error.startswith("lane_unsandboxed: harness seat argv lacks")


@pytest.mark.parametrize("failure", [claude_sandbox.LaneUnsandboxed("lane_unsandboxed: cannot list"),
                                     PermissionError("denied")], ids=["unlisted", "os-error"])
def test_harness_seat_is_refused_when_the_path_list_cannot_be_read(seat_home, worktree, failure) -> None:
    with patch.object(claude_sandbox, "deny_read_paths", side_effect=failure):
        result, argv = _seat("deepseek", worktree)
    assert argv is None
    assert result.spawn_refused == "lane_unsandboxed" and "lane_unsandboxed" in result.error


def test_an_empty_rule_list_never_passes_the_seat_check() -> None:
    with pytest.raises(claude_sandbox.LaneUnsandboxed):
        harness_config_dir.require_seat_deny_rules(["--disallowedTools", "mcp__*"], [])


# ADR-100 A8: --restricted on one boundary template, and its digest.

NOT_BOUNDARY_FLAGS = {"--output-format", "--verbose", "--model", "--append-system-prompt-file"}


def test_harness_seat_without_restricted_is_refused(seat_home, worktree) -> None:
    with patch.object(harness_config_dir, "_with_restricted", lambda args, template: list(args)):
        result, argv = _seat("deepseek", worktree)
    assert argv is None
    assert result.returncode == 1 and result.spawn_refused == "lane_unsandboxed"
    assert result.error.startswith("lane_unsandboxed:restricted_missing")


@pytest.mark.parametrize("lane_name", ["deepseek", "glm"])
def test_harness_seat_argv_is_the_template(seat_home, worktree, lane_name) -> None:
    _, argv = _seat(lane_name, worktree)
    template = harness_config_dir.seat_boundary_template()
    flags = {a for a in argv if a.startswith("--")} - NOT_BOUNDARY_FLAGS
    assert flags == set(template["flags"]) | {a for a in template["scope_args"] if a.startswith("--")} | {"--settings"}
    assert "--restricted" in flags and "--add-dir" not in argv
    assert json.loads(argv[argv.index("--settings") + 1]) == template["settings"] == {"cleanupPeriodDays": 365}
    assert argv[-len(template["scope_args"]):] == template["scope_args"]
    assert sorted(_flag_entries(argv, "--tools")) == template["tools"] == ["Glob", "Grep", "Read"]


def test_probe_and_production_render_the_same_owned_env(seat_home, worktree, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(seat_home / "inherited"))
    seen = {}
    with patch("subprocess_adapter.SubprocessAdapter.deliver",
               side_effect=lambda *a, **k: seen.update(k) or MagicMock(success=False, failure_reason="stop")):
        _seat("deepseek", worktree)
    owned = harness_config_dir.seat_boundary_template()["env"]
    production = {k: v for k, v in seen["extra_env"].items() if k.startswith(("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_"))}
    lane_dir = str(harness_config_dir.ensure_harness_config_dir("deepseek-harness"))
    assert production == {k: v.replace("${HARNESS_CONFIG_DIR}", lane_dir) for k, v in owned.items()}


def test_digest_ignores_home(seat_home, tmp_path, monkeypatch) -> None:
    canary = harness_config_dir.boundary_digest()
    other = tmp_path / "other-home"
    (other / ".config" / "vnx").mkdir(parents=True)
    (other / ".config" / "vnx" / "another.env").write_text("")
    (other / ".claude-account-b").mkdir()
    monkeypatch.setenv("HOME", str(other))
    assert harness_config_dir.boundary_digest() == canary


@pytest.mark.parametrize("target,value", [
    ("claude_sandbox.HOME_DENY_RELS", (".ssh",)),
    ("claude_gate_lane.SEAT_TOOLS", ("Read",)),
    ("claude_gate_lane.SEAT_PERMISSION_MODE", "auto"),
    ("provider_spawns.harness_config_dir.BARE_FLAG", "--other"),
    ("provider_spawns.harness_config_dir.SEAT_OWNED_ENV", {"CLAUDE_CODE_SIMPLE": "1"}),
], ids=["rule", "tool", "flag", "bare", "env"])
def test_digest_changes_with_the_boundary(seat_home, monkeypatch, target, value) -> None:
    before = harness_config_dir.boundary_digest()
    monkeypatch.setattr(target, value)
    assert harness_config_dir.boundary_digest() != before


def test_digest_follows_the_managed_settings(seat_home, tmp_path, monkeypatch) -> None:
    managed = tmp_path / "managed"
    monkeypatch.setattr(harness_config_dir, "MANAGED_SETTINGS_DIR", managed)
    digests = [harness_config_dir.boundary_digest()]
    (managed / "managed-settings.d").mkdir(parents=True)
    for name, text in (("managed-settings.json", "{}"), ("managed-settings.d/a.json", "{}"),
                       ("managed-settings.d/a.json", "[]")):
        (managed / name).write_text(text)
        digests.append(harness_config_dir.boundary_digest())
    assert len(set(digests)) == 4


@pytest.mark.parametrize("name", ["managed-settings.json", "managed-settings.d"])
def test_unreadable_managed_settings_is_not_absent(seat_home, worktree, tmp_path, monkeypatch, name) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    if name.endswith(".d"):
        (managed / name).write_text("not a directory")
    else:
        (managed / name).mkdir()
    monkeypatch.setattr(harness_config_dir, "MANAGED_SETTINGS_DIR", managed)
    with pytest.raises(claude_sandbox.LaneUnsandboxed):
        harness_config_dir.boundary_digest()
    result, argv = _seat("deepseek", worktree)
    assert argv is None and result.spawn_refused == "lane_unsandboxed"


@pytest.mark.parametrize("mechanism", ["bare_settings", None, "", 2, "missing"])
def test_only_restricted_settings_is_a_valid_mechanism(seat_home, mechanism) -> None:
    template = harness_config_dir.seat_boundary_template()
    if mechanism == "missing":
        del template["mechanism"]
    else:
        template["mechanism"] = mechanism
    with pytest.raises(claude_sandbox.LaneUnsandboxed, match="lane_unsandboxed:mechanism_changed"):
        harness_config_dir.boundary_digest(template)
