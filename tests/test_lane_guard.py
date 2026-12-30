"""The spawn guard travels with the lane (ADR-100 decision 1): a builder without it does not start."""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import claude_sandbox
import envelope_adapters_claude
import envelope_govern
from envelope_types import EnvelopeSpec
from subprocess_adapter import SubprocessAdapter

SCRIPT, DETECTOR = "pretooluse_block_raw_claude_spawn.sh", "pretooluse_spawn_detector.py"
REAL_CHECK = getattr(claude_sandbox, "_check_guard", None)  # conftest.py replaces it for every other test


@pytest.fixture(autouse=True)
def hooks(tmp_path: Path, monkeypatch) -> Path:
    """The hooks folder of a copy of the fabric, with a space in its path; ``claude_sandbox`` runs from that copy."""
    if REAL_CHECK is not None:
        monkeypatch.setattr(claude_sandbox, "_check_guard", REAL_CHECK)
    monkeypatch.delenv("VNX_DISPATCH_TMP_ROOT", raising=False)
    folder = tmp_path / "my fabric" / "scripts" / "hooks"
    folder.mkdir(parents=True)
    for name in (SCRIPT, DETECTOR):
        shutil.copy(REPO / "scripts" / "hooks" / name, folder / name)
    monkeypatch.setattr(claude_sandbox, "__file__", str(folder.parent / "lib" / "claude_sandbox.py"))
    return folder


def _deliver(tmp_path: Path, extra=(), start=None):
    """(result, claude argv or None) of a builder start in a worktree without ``.claude``."""
    (worktree := tmp_path / "wt").mkdir()
    started, real_popen = [], subprocess.Popen

    def popen(cmd, **kwargs):
        if cmd[0] != "claude":
            return real_popen(cmd, **kwargs)
        started.append(list(cmd))
        return MagicMock(pid=4204242, stdout=io.BytesIO(b""))

    adapter = SubprocessAdapter()
    adapter._get_event_store = lambda: None
    with patch("subprocess_adapter.subprocess.Popen", side_effect=popen):
        result = start(worktree) if start else adapter.deliver(
            "T1", "disp-1", instruction="do", model="sonnet", role="backend-developer", cwd=worktree, sandbox=True,
            extra_cli_args=[*envelope_adapters_claude._builder_cli_args(), *extra])
    return result, started[0] if started else None


def _settings(argv: list) -> dict:
    assert argv.count("--settings") == 1
    return json.loads(argv[argv.index("--settings") + 1])


def _lane_hook(argv: list) -> dict:
    groups = _settings(argv).get("hooks", {}).get("PreToolUse", [])
    found = [(g["matcher"], h) for g in groups for h in g["hooks"] if SCRIPT in h["command"]]
    assert [matcher for matcher, _ in found] == ["Bash"], groups
    return found[0][1]


def _run_hook(argv: list, command: str) -> subprocess.CompletedProcess:
    event = {"session_id": "s", "transcript_path": "/t", "cwd": "/", "hook_event_name": "PreToolUse",
             "tool_name": "Bash", "tool_input": {"command": command}}
    return subprocess.run(["/bin/sh", "-c", _lane_hook(argv)["command"]], input=json.dumps(event),
                          capture_output=True, text=True, timeout=30)


def test_the_builder_argv_holds_the_guard_and_denies_agent(tmp_path: Path, hooks: Path) -> None:
    result, argv = _deliver(tmp_path)
    assert result.success, result.failure_reason
    hook = _lane_hook(argv)
    assert str(hooks.resolve() / SCRIPT) in hook["command"]
    own = json.loads((REPO / ".claude/settings.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert [hook["timeout"]] == [h["timeout"] for g in own for h in g["hooks"] if SCRIPT in h["command"]]
    denied = [argv[i + 1].split(",") for i, a in enumerate(argv) if a == "--disallowedTools"]
    assert "Agent" in sum(denied, [])


def test_the_guard_refuses_a_spawn_and_allows_the_rest(tmp_path: Path) -> None:
    _, argv = _deliver(tmp_path)
    for command in ("claude -p x", "codex exec x", "kimi -p x"):
        done = _run_hook(argv, command)
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", command
    for command in ("git status", "claude --version"):
        done = _run_hook(argv, command)
        assert (done.returncode, done.stdout) == (0, ""), command


def _break(hooks: Path, how: str) -> None:
    if how == "script gone":
        (hooks / SCRIPT).unlink()
    elif how == "detector gone":
        (hooks / DETECTOR).unlink()
    elif how == "allows everything":
        (hooks / SCRIPT).write_text("exit 0\n", encoding="utf-8")
    else:
        body = {"crash": "raise RuntimeError('x')\n", "refuses everything": "print('block')\n"}[how]
        (hooks / DETECTOR).write_text(body, encoding="utf-8")


@pytest.mark.parametrize("how", ["script gone", "detector gone", "crash"])
def test_a_guard_that_breaks_during_the_run_refuses_with_exit_2(tmp_path: Path, hooks: Path, how: str) -> None:
    _, argv = _deliver(tmp_path)
    _break(hooks, how)
    assert _run_hook(argv, "git status").returncode == 2


@pytest.mark.parametrize("how,detail", [
    ("script gone", SCRIPT), ("detector gone", DETECTOR), ("crash", "no answer on 'codex exec"),
    ("allows everything", "answers None on 'codex exec"), ("refuses everything", "answers 'deny' on 'git status'")])
def test_no_guard_no_start(tmp_path: Path, hooks: Path, how: str, detail: str) -> None:
    _break(hooks, how)
    result, argv = _deliver(tmp_path)
    assert argv is None and result.success is False
    assert result.failure_reason.startswith("builder_guard_missing: ") and detail in result.failure_reason


def test_the_receipt_says_why_nothing_started(tmp_path: Path, hooks: Path) -> None:
    _break(hooks, "script gone")
    spec = EnvelopeSpec(dispatch_id="disp-1", terminal_id="T1", provider="claude", model="sonnet", instruction="do",
                        role="backend-developer", pr_id=None, state_dir=tmp_path / "s", data_dir=tmp_path / "d")
    result, argv = _deliver(tmp_path, start=lambda cwd: envelope_adapters_claude.ClaudeSubprocessAdapter().run(
        spec, cwd=cwd, report_in_worktree=True))
    assert argv is None and result.status == "failure"
    assert "builder_guard_missing: " in envelope_govern._classify_receipt_failure(spec, result, 1.0)["failure_reason"]


def test_the_check_has_a_time_limit_and_writes_nothing_in_the_data_dir(tmp_path: Path, hooks: Path, monkeypatch) -> None:
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    shutil.copytree(REPO / "scripts" / "lib", hooks.parent / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    assert _deliver(tmp_path)[1] is not None
    assert not (tmp_path / "data" / "events" / "hook_blocks.ndjson").exists()
    (hooks / SCRIPT).write_text("exec sleep 5\n", encoding="utf-8")
    monkeypatch.setattr(claude_sandbox, "GUARD_CHECK_LIMIT", 0.2, raising=False)
    with pytest.raises(claude_sandbox.LaneUnsandboxed, match="^builder_guard_missing: .*timed out"):
        claude_sandbox.build_sandbox(tmp_path, "disp-1")


def test_the_hooks_of_a_caller_stay_beside_the_guard(tmp_path: Path) -> None:
    mine, stop = ({"matcher": m, "hooks": [{"type": "command", "command": c}]} for m, c in (("Bash", "a"), ("", "b")))
    _, argv = _deliver(tmp_path, ["--settings", json.dumps({"hooks": {"PreToolUse": [mine]}, "disableAllHooks": True}),
                                  "--settings=" + json.dumps({"hooks": {"PreToolUse": [stop], "Stop": [stop]}})])
    merged = _settings(argv)
    assert merged["hooks"]["PreToolUse"][:2] == [mine, stop] and merged["hooks"]["Stop"] == [stop]
    assert len(merged["hooks"]["PreToolUse"]) == 3 and _lane_hook(argv)
    assert merged["disableAllHooks"] is False


@pytest.mark.parametrize("bad", [None, [], {"PreToolUse": None}])
def test_malformed_caller_hooks_refuse(tmp_path: Path, bad) -> None:
    result, argv = _deliver(tmp_path, ["--settings", json.dumps({"hooks": bad})])
    assert argv is None and "hooks is not an object of lists" in result.failure_reason
