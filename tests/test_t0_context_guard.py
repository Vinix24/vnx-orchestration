"""tests/test_t0_context_guard.py — the T0 context guard hook (dispatch 20260925-t0-context-rotation-enforced).

Every test runs the real hook script as a subprocess with a hook payload on stdin and a
synthetic transcript, in an environment built from scratch: the test process itself may run
inside a dispatch (VNX_DISPATCH_ID set), which would make every call a worker no-op.
Rotation state and receipts go to tmp paths via VNX_T0_ROTATION_STATE_DIR and
VNX_T0_ROTATION_RECEIPTS_FILE, never to a real store.

The project a payload's cwd lives in is a git repository with a ``.vnx-project-id`` and a
``.claude/terminals/T0/CLAUDE.md`` (rule 1 of plan t0-guard-gebruikersniveau), unless a test is
about a project without one of them.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / "scripts" / "hooks" / "t0_context_guard.py"
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))

import hook_coverage
import t0_rotation_state as rotation_state
from atomic_io import slot_lock

SESSION = "sess-abc-123"
PANE = "%42"

# Hook environments measured on 2026-10-16 (dispatch 20261016b-tg-g1-shim-coverage report).
MEASURED_T0_ENV = {"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SESSION_ATTENDED": "1",
                   "CLAUDE_CODE_CHILD_SESSION": "1"}
MEASURED_CLAUDE_P_ENV = {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli", "CLAUDE_CODE_SESSION_ATTENDED": "0",
                         "CLAUDE_CODE_CHILD_SESSION": "1"}


def _vnx_project(path: Path, project_id: Optional[str] = "consumer", *, t0: bool = True,
                 git: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if git and not (path / ".git").exists():
        subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True,
                       env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "HOME": str(path.parent), "GIT_CONFIG_NOSYSTEM": "1"})
    if project_id is not None:
        (path / ".vnx-project-id").write_text(project_id + "\n", encoding="utf-8")
    if t0:
        (path / ".claude" / "terminals" / "T0").mkdir(parents=True, exist_ok=True)
        (path / ".claude" / "terminals" / "T0" / "CLAUDE.md").write_text("# T0\n", encoding="utf-8")
    return path


def _transcript(path: Path, tokens: int) -> Path:
    entry = {"type": "assistant", "message": {"model": "claude-opus-5-5", "usage": {
        "input_tokens": 1, "cache_read_input_tokens": tokens - 1, "cache_creation_input_tokens": 0,
        "output_tokens": 50}}}
    path.write_text(json.dumps({"type": "user"}) + "\n" + json.dumps(entry) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def env_base(tmp_path) -> Dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "VNX_TERMINAL": "T0",
        "TMUX_PANE": PANE,
        "VNX_T0_ROTATION_STATE_DIR": str(tmp_path / "state"),
        "VNX_T0_ROTATION_RECEIPTS_FILE": str(tmp_path / "receipts" / "t0_receipts.ndjson"),
    }


def _run(tmp_path: Path, env: Dict[str, str], event: str, tokens: Optional[int], *,
         cwd: Optional[Path] = None, hook: Path = HOOK, timeout: float = 60,
         errors: Optional[list] = None, **extra) -> Optional[dict]:
    project = cwd or _vnx_project(tmp_path / "project")
    project.mkdir(parents=True, exist_ok=True)
    transcript = _transcript(tmp_path / "t.jsonl", tokens) if tokens is not None else tmp_path / "none.jsonl"
    payload = {"hook_event_name": event, "session_id": SESSION, "cwd": str(project),
               "transcript_path": str(transcript)}
    payload.update(extra)
    proc = subprocess.run([sys.executable, str(hook)], input=json.dumps(payload), env=env,
                          cwd=project, capture_output=True, text=True, timeout=timeout)
    assert proc.returncode == 0, proc.stderr
    if errors is not None:
        errors.extend(proc.stderr.splitlines())
    out = proc.stdout.strip()
    return json.loads(out) if out else None


def _bash_pre(tmp_path, env, tokens, command, **kw):
    return _run(tmp_path, env, "PreToolUse", tokens, tool_name="Bash",
                tool_input={"command": command}, **kw)


def _denied(decision: Optional[dict]) -> bool:
    return bool(decision) and decision["hookSpecificOutput"]["permissionDecision"] == "deny"


def _receipts(env) -> list:
    path = Path(env["VNX_T0_ROTATION_RECEIPTS_FILE"])
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ── bands ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("event", ["UserPromptSubmit", "PreToolUse", "Stop"])
def test_below_warn_is_silent(tmp_path, env_base, event):
    assert _run(tmp_path, env_base, event, 399_999, tool_name="Bash",
                tool_input={"command": "vnx dispatch 20260925-x"}) is None


def test_unmeasurable_transcript_is_silent(tmp_path, env_base):
    assert _run(tmp_path, env_base, "Stop", None) is None


def test_warn_injects_additional_context_on_prompt(tmp_path, env_base):
    decision = _run(tmp_path, env_base, "UserPromptSubmit", 426_361, prompt="ga door")
    ctx = decision["hookSpecificOutput"]
    assert ctx["hookEventName"] == "UserPromptSubmit"
    assert "426,361 tokens: there is no usable brief yet" in ctx["additionalContext"]
    assert "decision" not in decision


def test_warn_does_not_block_tools(tmp_path, env_base):
    assert _bash_pre(tmp_path, env_base, 450_000, "vnx dispatch 20260925-x") is None


def test_force_blocks_vnx_dispatch_and_gh_pr_create(tmp_path, env_base):
    for command in ("vnx dispatch 20260925-x",
                    "cd /repo && bin/vnx dispatch 20260925-x",
                    "vnx dispatch stage --instruction i.md --dispatch-id x --role r --slot T1",
                    "vnx dispatch-agent --role backend-developer",
                    "gh pr create --title t --body b",
                    "python3 scripts/lib/dispatch_bridge.py stage --dispatch-id x",
                    "python3 -c 'from dispatch_bridge import stage_spec_bundle; stage_spec_bundle(x)'"):
        decision = _bash_pre(tmp_path, env_base, 500_000, command)
        assert _denied(decision), command


def test_force_lets_finishing_work_through(tmp_path, env_base):
    for command in ("vnx dispatch --dry-run 20260925-x",
                    "vnx dispatch 20260925-x --dry-run",
                    "python3 scripts/pr_merge.py --dispatch-id 20260925-x 1920",
                    "gh pr checks 1920 --watch",
                    "gh pr view 1920",
                    "grep -n stage_spec_bundle scripts/lib/dispatch_bridge.py",
                    "cat scripts/lib/dispatch_bridge.py",
                    "bash scripts/t0_rotate_spawn.sh",
                    "tmux kill-window -t @3"):
        assert _bash_pre(tmp_path, env_base, 550_000, command) is None, command
    assert _run(tmp_path, env_base, "PreToolUse", 550_000, tool_name="Read",
                tool_input={"file_path": "/x"}) is None


def test_force_blocks_a_new_goal(tmp_path, env_base):
    assert _denied(_run(tmp_path, env_base, "PreToolUse", 520_000, tool_name="Skill",
                        tool_input={"skill": "goal", "args": "iets nieuws"}))
    assert _denied(_run(tmp_path, env_base, "PreToolUse", 520_000, tool_name="SlashCommand",
                        tool_input={"command": "/goal iets nieuws"}))
    decision = _run(tmp_path, env_base, "UserPromptSubmit", 520_000, prompt="/goal iets nieuws")
    assert decision["decision"] == "block"
    assert "/goal" in decision["reason"]
    # other skills (the rotation itself) pass
    assert _run(tmp_path, env_base, "PreToolUse", 520_000, tool_name="Skill",
                tool_input={"skill": "rotate"}) is None


def test_force_prompt_gets_force_context(tmp_path, env_base):
    decision = _run(tmp_path, env_base, "UserPromptSubmit", 510_000, prompt="status?")
    assert "start no new work" in decision["hookSpecificOutput"]["additionalContext"]


def test_force_stop_blocks_once_per_turn(tmp_path, env_base):
    decision = _run(tmp_path, env_base, "Stop", 500_000, stop_hook_active=False)
    assert decision["decision"] == "block"
    # the stop that follows the continuation passes
    assert _run(tmp_path, env_base, "Stop", 500_000, stop_hook_active=True) is None


def test_force_stop_respects_the_session_latch(tmp_path, env_base):
    sdir = Path(env_base["VNX_T0_ROTATION_STATE_DIR"])
    rotation_state.write_latch(sdir, session_id=SESSION, pane="", old_window="@1", new_window="@2")
    assert _run(tmp_path, env_base, "Stop", 500_000) is None
    # the latch releases the stop only; starting new work stays refused
    assert _denied(_bash_pre(tmp_path, env_base, 500_000, "gh pr create"))


def test_force_stop_respects_the_pane_latch(tmp_path, env_base):
    sdir = Path(env_base["VNX_T0_ROTATION_STATE_DIR"])
    rotation_state.write_latch(sdir, session_id=None, pane=PANE, old_window="@1", new_window="@2")
    assert _run(tmp_path, env_base, "Stop", 500_000) is None


def test_expired_latch_rearms_the_stop(tmp_path, env_base):
    sdir = Path(env_base["VNX_T0_ROTATION_STATE_DIR"])
    [latch] = rotation_state.write_latch(sdir, session_id=SESSION, pane="", old_window="@1",
                                         new_window="@2")
    old = time.time() - rotation_state.LATCH_TTL_SECONDS - 60
    os.utime(latch, (old, old))
    assert _run(tmp_path, env_base, "Stop", 500_000)["decision"] == "block"


def test_hard_stop_says_what_may_be_lost(tmp_path, env_base):
    decision = _run(tmp_path, env_base, "Stop", 600_000)
    assert decision["decision"] == "block"
    assert "what is not in the brief may be lost" in decision["reason"]


def test_force_writes_pending_marker_and_one_receipt_per_transition(tmp_path, env_base):
    _run(tmp_path, env_base, "Stop", 500_000)
    _run(tmp_path, env_base, "Stop", 505_000)
    sdir = Path(env_base["VNX_T0_ROTATION_STATE_DIR"])
    assert rotation_state.pending_session_id(sdir, PANE) == SESSION
    receipts = _receipts(env_base)
    assert [[r[k] for k in ("trigger", "session_id", "pane", "tokens", "level")] for r in receipts] == [
        [name, SESSION, PANE, 500_000, "force"] for name in ("t0_context_rotation_pending", "t0_brief_asked")]
    assert receipts[0]["receipt_kind"] == "state_mutation"
    assert receipts[0]["level"] == "force"
    _run(tmp_path, env_base, "Stop", 600_000)
    assert [r["level"] for r in _receipts(env_base)] == ["force", "force", "hard", "hard"]


def test_a_repeat_in_the_same_band_does_not_touch_the_marker(tmp_path, env_base):
    _run(tmp_path, env_base, "Stop", 500_000)
    marker = rotation_state.pending_path(Path(env_base["VNX_T0_ROTATION_STATE_DIR"]), PANE)
    before = marker.read_bytes()
    os.utime(marker, (1_000_000_000, 1_000_000_000))

    _run(tmp_path, env_base, "PreToolUse", 530_000, tool_name="Bash", tool_input={"command": "ls"})
    _run(tmp_path, env_base, "Stop", 560_000)

    assert marker.read_bytes() == before
    assert marker.stat().st_mtime == 1_000_000_000
    assert len(_receipts(env_base)) == 2  # the marker and the question, each once


def test_a_refusing_ledger_keeps_the_guard_working_and_the_transition_retries(tmp_path, env_base):
    """Ledger first (ADR-005): with no receipt there is no marker, and the guard still blocks.
    Once the ledger takes the append, the same crossing is recorded exactly once."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("a file where the receipts directory should be", encoding="utf-8")
    broken = {**env_base, "VNX_T0_ROTATION_RECEIPTS_FILE": str(blocker / "t0_receipts.ndjson")}
    marker = rotation_state.pending_path(Path(env_base["VNX_T0_ROTATION_STATE_DIR"]), PANE)

    assert _run(tmp_path, broken, "Stop", 500_000)["decision"] == "block"
    assert not marker.exists()

    assert _run(tmp_path, env_base, "Stop", 505_000)["decision"] == "block"
    assert marker.exists()
    assert [r["trigger"] for r in _receipts(env_base)] == ["t0_context_rotation_pending", "t0_brief_asked"]
    assert _run(tmp_path, {**env_base, "VNX_T0_ROTATION_STATE_DIR": str(blocker)}, "Stop", 450_000)["decision"] == "block"
    assert _receipts(env_base)[-1]["level"] == "warn"  # no folder for the mark, and its receipt is there: it came first


@pytest.mark.parametrize("held_lock", ["append", "marker"])
def test_a_held_lock_never_takes_the_answer_of_the_hook(tmp_path, env_base, held_lock):
    """The hook has 10 s: 5 s leaves the other half for a loaded machine."""
    marker = rotation_state.pending_path(Path(env_base["VNX_T0_ROTATION_STATE_DIR"]), PANE)
    ledger = Path(env_base["VNX_T0_ROTATION_RECEIPTS_FILE"])
    lock = ledger.parent / "append_receipt.lock" if held_lock == "append" else marker.parent / f".{marker.name}.lock"
    lock.parent.mkdir(parents=True)
    events = [("UserPromptSubmit", {"prompt": "status?"}),
              ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "gh pr create"}}),
              ("Stop", {})]
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        for event, extra in events:
            errors: list = []
            assert _run(tmp_path, env_base, event, 520_000, timeout=5, errors=errors, **extra), event
            wanted = ("receipt for t0_context_rotation_pending not written" if held_lock == "append"
                      else "rotation state unavailable")
            assert len([line for line in errors if wanted in line]) == 1, errors
            assert not marker.exists()
    _run(tmp_path, env_base, "Stop", 520_000)
    assert marker.exists()
    assert "t0_context_rotation_pending" in [r["trigger"] for r in _receipts(env_base)]


def test_slot_lock_gives_up_on_a_thread_of_its_own_process(tmp_path):
    taken, release = threading.Event(), threading.Event()

    def hold():
        with slot_lock(tmp_path / "slot"):
            taken.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert taken.wait(30)
        with pytest.raises(TimeoutError):
            with slot_lock(tmp_path / "slot", timeout=0.1):
                pass
    finally:
        release.set()
        holder.join()


# ── worker sessions are always a no-op ──────────────────────────────────────


def _worker_cases(tmp_path, env_base):
    """Every case lives inside a project that passes rule 1, so the rule that refuses is the
    one the case names."""
    no_terminal = {k: v for k, v in env_base.items() if k != "VNX_TERMINAL"}
    proj = _vnx_project(tmp_path / "proj")
    p2 = _vnx_project(tmp_path / "p2")
    yield "dispatch-id", {**no_terminal, "VNX_DISPATCH_ID": "20260925-x"}, None
    yield "terminal T2", {**env_base, "VNX_TERMINAL": "T2"}, None
    yield "cwd terminals/T1", no_terminal, proj / ".claude" / "terminals" / "T1"
    yield "dispatch worktree", no_terminal, proj / ".vnx-data" / "worktrees" / "dispatch-x"
    yield "dispatch worktree with T0 env", env_base, p2 / ".vnx-data" / "worktrees" / "dispatch-y"
    yield "claude -p child of the T0", {**env_base, **MEASURED_CLAUDE_P_ENV}, None
    yield "worker-scoped seat", {**no_terminal, **MEASURED_T0_ENV, "VNX_WORKER_SCOPED": "1"}, None


def test_worker_sessions_are_a_noop_in_every_band(tmp_path, env_base):
    for label, env, cwd in _worker_cases(tmp_path, env_base):
        for event in ("UserPromptSubmit", "PreToolUse", "Stop"):
            decision = _run(tmp_path, env, event, 900_000, cwd=cwd, prompt="/goal x",
                            tool_name="Bash", tool_input={"command": "vnx dispatch x"})
            assert decision is None, (label, event, decision)
    assert _receipts(env_base) == []
    assert not Path(env_base["VNX_T0_ROTATION_STATE_DIR"]).exists()


def test_t0_without_explicit_terminal_is_guarded_at_project_root(tmp_path, env_base):
    env = {k: v for k, v in env_base.items() if k != "VNX_TERMINAL"}
    assert _run(tmp_path, env, "Stop", 500_000)["decision"] == "block"


# ── who is guarded: rules 1-3 ───────────────────────────────────────────────


def _no_terminal(env_base) -> Dict[str, str]:
    return {k: v for k, v in env_base.items() if k != "VNX_TERMINAL"}


def _all_events_silent(tmp_path, env, cwd, tokens=520_000) -> bool:
    return all(_run(tmp_path, env, event, tokens, cwd=cwd, prompt="/goal x", tool_name="Bash",
                    tool_input={"command": "vnx dispatch x"}) is None
               for event in ("UserPromptSubmit", "PreToolUse", "Stop"))


def test_the_measured_interactive_t0_is_guarded(tmp_path, env_base):
    env = {**_no_terminal(env_base), **MEASURED_T0_ENV}
    assert _run(tmp_path, env, "Stop", 520_000)["decision"] == "block"


def test_the_t0_folder_is_guarded(tmp_path, env_base):
    env = {**_no_terminal(env_base), **MEASURED_T0_ENV}
    t0_dir = _vnx_project(tmp_path / "project") / ".claude" / "terminals" / "T0"
    assert _run(tmp_path, env, "Stop", 520_000, cwd=t0_dir)["decision"] == "block"


def test_an_sdk_cli_session_gets_no_decision(tmp_path, env_base):
    """Rule 3: a `claude -p` the T0 starts inherits its pane and, here, an explicit T0 terminal."""
    env = {**env_base, **MEASURED_CLAUDE_P_ENV}
    assert _all_events_silent(tmp_path, env, _vnx_project(tmp_path / "project"))
    assert _receipts(env_base) == []


@pytest.mark.parametrize("entrypoint", ["sdk-ts", "sdk-py"])
def test_an_agent_sdk_session_gets_no_decision(tmp_path, env_base, entrypoint):
    env = {**env_base, "CLAUDE_CODE_ENTRYPOINT": entrypoint}
    assert _all_events_silent(tmp_path, env, _vnx_project(tmp_path / "project"))


def test_a_worker_scoped_session_gets_no_decision(tmp_path, env_base):
    env = {**_no_terminal(env_base), **MEASURED_T0_ENV, "VNX_WORKER_SCOPED": "1"}
    assert _all_events_silent(tmp_path, env, _vnx_project(tmp_path / "project"))
    assert _receipts(env_base) == []


def test_worker_scoped_zero_does_not_unguard(tmp_path, env_base):
    env = {**_no_terminal(env_base), **MEASURED_T0_ENV, "VNX_WORKER_SCOPED": "0"}
    assert _run(tmp_path, env, "Stop", 520_000)["decision"] == "block"


def test_a_project_id_without_a_t0_folder_gets_no_decision(tmp_path, env_base):
    """Rule 1: `~/Desktop/BUSINESS/clients` carries an id (`vincent-clients`) and no T0 folder."""
    clients = _vnx_project(tmp_path / "clients", "vincent-clients", t0=False)
    assert _all_events_silent(tmp_path, env_base, clients)
    assert _receipts(env_base) == []


@pytest.mark.parametrize("content", [None, "", "\nvnx-dev\n", "  \t\n"])
def test_a_t0_folder_without_a_project_id_gets_no_decision(tmp_path, env_base, content):
    project = _vnx_project(tmp_path / "project", None)
    if content is not None:
        (project / ".vnx-project-id").write_text(content, encoding="utf-8")
    assert _all_events_silent(tmp_path, env_base, project)


def test_outside_a_git_repository_gets_no_decision(tmp_path, env_base):
    assert _all_events_silent(tmp_path, env_base, _vnx_project(tmp_path / "plain", git=False))


def test_a_side_session_opts_out_with_vnx_terminal(tmp_path, env_base):
    env = {**env_base, **MEASURED_T0_ENV, "VNX_TERMINAL": "notes"}
    assert _all_events_silent(tmp_path, env, _vnx_project(tmp_path / "project"))


# ── a drifted cwd follows the session's project ─────────────────────────────


def _drifted_home(tmp_path: Path) -> Path:
    """The $HOME a T0's shell had drifted to (OI-2119 (d)): no repository above it."""
    home = tmp_path / "drifted-home"
    home.mkdir()
    return home


def test_a_drifted_cwd_follows_claude_project_dir(tmp_path, env_base):
    """OI-2119 (d): 3 of 143 sessions drifted to $HOME, so rule 1 failed on the payload cwd and
    the guard was silently off at 520K tokens. Claude Code sets CLAUDE_PROJECT_DIR to the folder
    the session started in; rule 1 uses it when the cwd names no project."""
    project = _vnx_project(tmp_path / "project")
    env = {**env_base, "CLAUDE_PROJECT_DIR": str(project)}
    home = _drifted_home(tmp_path)
    decisions = {
        event: _run(tmp_path, env, event, 520_000, cwd=home, prompt="status?",
                    tool_name="Bash", tool_input={"command": "vnx dispatch x"})
        for event in ("UserPromptSubmit", "PreToolUse", "Stop")
    }
    assert decisions["Stop"]["decision"] == "block"
    assert _denied(decisions["PreToolUse"])
    assert decisions["UserPromptSubmit"]["hookSpecificOutput"]["hookEventName"] == \
        "UserPromptSubmit"


def test_a_dispatch_worktree_cwd_stays_silent_with_the_main_project(tmp_path, env_base):
    """A dispatch worktree stays silent even when CLAUDE_PROJECT_DIR names the main checkout."""
    project = _vnx_project(tmp_path / "project")
    env = {**env_base, "CLAUDE_PROJECT_DIR": str(project)}
    assert _all_events_silent(tmp_path, env,
                              project / ".vnx-data" / "worktrees" / "dispatch-x")
    assert _receipts(env_base) == []


def test_a_worktree_claude_project_dir_stays_silent(tmp_path, env_base):
    project = _vnx_project(tmp_path / "project")
    env = {**env_base,
           "CLAUDE_PROJECT_DIR": str(project / ".vnx-data" / "worktrees" / "dispatch-x")}
    assert _all_events_silent(tmp_path, env, _drifted_home(tmp_path))
    assert _receipts(env_base) == []


def test_no_project_on_either_step_stays_silent(tmp_path, env_base):
    plain = tmp_path / "plain"
    plain.mkdir()
    env = {**env_base, "CLAUDE_PROJECT_DIR": str(plain)}
    assert _all_events_silent(tmp_path, env, _drifted_home(tmp_path))
    assert _receipts(env_base) == []


# ── user scope: the project's own registration wins ─────────────────────────


def _direct(path: Path) -> dict:
    return {"type": "command", "command": f'python3 "{path}"'}


def _covering_project(tmp_path: Path, hooks: dict, name: str = "settings.json") -> Path:
    project = _vnx_project(tmp_path / "project")
    (project / ".claude" / name).write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
    return project


def _trust(env_base, project: Path, trusted: Optional[bool] = True) -> None:
    """``$HOME/.claude.json`` with the project's trust decision; None leaves no file at all."""
    config = Path(env_base["HOME"]) / ".claude.json"
    if trusted is None:
        if config.exists():
            config.unlink()
        return
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"projects": {str(project): {
        "allowedTools": [], "hasTrustDialogAccepted": trusted}}}), encoding="utf-8")


def _user_env(env_base, project: Path, scope: Optional[str] = "user",
              trusted: Optional[bool] = True) -> Dict[str, str]:
    _trust(env_base, project, trusted)
    env = {**env_base, "CLAUDE_PROJECT_DIR": str(project)}
    if scope is not None:
        env["VNX_HOOK_SCOPE"] = scope
    return env


def test_user_scope_skips_an_event_the_project_covers(tmp_path, env_base):
    project = _covering_project(tmp_path, {"Stop": [{"hooks": [_direct(HOOK)]}]})
    env = _user_env(env_base, project)
    assert _run(tmp_path, env, "Stop", 520_000) is None
    # the project does not cover UserPromptSubmit, so the user-level call still decides
    assert _run(tmp_path, env, "UserPromptSubmit", 520_000, prompt="status") is not None


@pytest.mark.parametrize("scope", ["project", None])
def test_a_project_scope_call_never_skips(tmp_path, env_base, scope):
    project = _covering_project(tmp_path, {"Stop": [{"hooks": [_direct(HOOK)]}]})
    assert _run(tmp_path, _user_env(env_base, project, scope), "Stop", 520_000)["decision"] == "block"


def test_user_scope_follows_the_pretooluse_matcher(tmp_path, env_base):
    project = _covering_project(tmp_path, {"PreToolUse": [{"matcher": "Bash",
                                                            "hooks": [_direct(HOOK)]}]})
    env = _user_env(env_base, project)
    assert _bash_pre(tmp_path, env, 520_000, "vnx dispatch 20261016-x") is None
    assert _denied(_run(tmp_path, env, "PreToolUse", 520_000, tool_name="Skill",
                        tool_input={"skill": "goal"}))


def test_user_scope_runs_when_the_project_entry_points_at_a_missing_file(tmp_path, env_base):
    project = _covering_project(tmp_path, {"Stop": [{"hooks": [_direct(tmp_path / "gone.py")]}]})
    assert _run(tmp_path, _user_env(env_base, project), "Stop", 520_000)["decision"] == "block"


def _shim_hook(vnx_home: Path) -> dict:
    return {"type": "command", "command": hook_coverage.registered_command(
        hook_coverage.GUARD_ENTRY, "project", vnx_home=str(vnx_home))}


def test_user_scope_runs_when_the_project_shim_is_missing(tmp_path, env_base):
    """codex advisory on #2075: a project registration through a shim that is gone exits 1
    itself, so the user-level call must decide instead of skipping."""
    project = _covering_project(tmp_path, {"Stop": [{"hooks": [_shim_hook(tmp_path / "pruned")]}]})
    assert _run(tmp_path, _user_env(env_base, project), "Stop", 520_000)["decision"] == "block"


def test_user_scope_skips_where_the_project_shim_exists(tmp_path, env_base):
    """The project-scope shim call starts the entry from VNX_HOME, so that entry must exist."""
    project = _covering_project(tmp_path, {"Stop": [{"hooks": [_shim_hook(REPO_ROOT)]}]})
    env = {**_user_env(env_base, project), "VNX_HOME": str(REPO_ROOT)}
    assert _run(tmp_path, env, "Stop", 520_000) is None


def test_user_scope_runs_when_the_project_settings_are_invalid(tmp_path, env_base):
    project = _vnx_project(tmp_path / "project")
    (project / ".claude" / "settings.json").write_text('{"hooks": {"Stop": [', encoding="utf-8")
    (project / ".claude" / "settings.local.json").mkdir()
    assert _run(tmp_path, _user_env(env_base, project), "Stop", 520_000)["decision"] == "block"


def test_user_scope_counts_settings_local(tmp_path, env_base):
    project = _covering_project(tmp_path, {"Stop": [{"hooks": [_direct(HOOK)]}]},
                                name="settings.local.json")
    assert _run(tmp_path, _user_env(env_base, project), "Stop", 520_000) is None


def test_user_scope_reads_the_settings_claude_code_loaded(tmp_path, env_base):
    """CLAUDE_PROJECT_DIR, not the git toplevel: a session started in a subdirectory has no
    project hooks, so the user-level guard is the one that runs."""
    project = _covering_project(tmp_path, {"Stop": [{"hooks": [_direct(HOOK)]}]})
    sub = project / "docs"
    sub.mkdir()
    env = _user_env(env_base, sub)
    assert _run(tmp_path, env, "Stop", 520_000, cwd=sub)["decision"] == "block"
    env_root = _user_env(env_base, project)
    assert _run(tmp_path, env_root, "Stop", 520_000, cwd=sub) is None


def test_user_scope_without_claude_project_dir_runs(tmp_path, env_base):
    _covering_project(tmp_path, {"Stop": [{"hooks": [_direct(HOOK)]}]})
    env = {**env_base, "VNX_HOOK_SCOPE": "user"}
    assert _run(tmp_path, env, "Stop", 520_000)["decision"] == "block"


# ── the brief the messages name (OI-3742) ────────────────────────────────────


def _band_texts(tmp_path, env, hook) -> list:
    """The prompt, refusal and stop text at 520K tokens, from a project without ``scripts``."""
    prompt = _run(tmp_path, env, "UserPromptSubmit", 520_000, hook=hook, prompt="status")
    deny = _run(tmp_path, env, "PreToolUse", 520_000, hook=hook, tool_name="Bash",
                tool_input={"command": "vnx dispatch 20261230-x"})
    assert not (tmp_path / "project" / "scripts").exists()
    return [prompt["hookSpecificOutput"]["additionalContext"],
            deny["hookSpecificOutput"]["permissionDecisionReason"],
            _run(tmp_path, env, "Stop", 520_000, hook=hook)["reason"]]


def test_the_band_text_names_one_absolute_brief_that_exists(tmp_path, env_base, brief):
    assert [re.findall(r"/\S+", text) for text in _band_texts(tmp_path, env_base, HOOK)] == [[str(brief)]] * 3


def test_a_guard_started_through_a_symlink_names_the_same_brief(tmp_path, env_base, brief):
    link = tmp_path / "cur rent"
    link.symlink_to(REPO_ROOT / "scripts", target_is_directory=True)
    assert [re.findall(r"/\S+", text) for text in _band_texts(tmp_path, env_base, link / "hooks" / HOOK.name)] == [[str(brief)]] * 3


def test_a_guard_without_the_other_scripts_names_the_same_brief(tmp_path, env_base, brief):
    scripts = tmp_path / "release" / "scripts"
    for folder in ("hooks", "lib"):
        shutil.copytree(REPO_ROOT / "scripts" / folder, scripts / folder)
    assert [re.findall(r"/\S+", text) for text in _band_texts(tmp_path, env_base, scripts / "hooks" / HOOK.name)] == [[str(brief)]] * 3


# ── fix-forward on #2075: what does not decide does not cover ───────────────


def _home_with_current(tmp_path: Path) -> Path:
    home = tmp_path / "home-with-current"
    hooks = home / ".vnx-system" / "current" / "scripts" / "hooks"
    hooks.mkdir(parents=True)
    for name in (hook_coverage.SHIM_NAME, hook_coverage.GUARD_ENTRY):
        shutil.copy2(REPO_ROOT / "scripts" / "hooks" / name, hooks / name)
    return home


def _shim_only_release(tmp_path: Path) -> Path:
    release = tmp_path / "shim-only-release"
    (release / "scripts" / "hooks").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "scripts" / "hooks" / hook_coverage.SHIM_NAME,
                 release / "scripts" / "hooks" / hook_coverage.SHIM_NAME)
    return release


def _uncovering(tmp_path: Path):
    """(label, project hook, extra env, trust) for registrations that decide nothing."""
    direct = _direct(HOOK)
    yield "(a) VNX_HOOK_SCOPE=user", {"type": "command",
                                       "command": f'VNX_HOOK_SCOPE=user python3 "{HOOK}"'}, {}, True
    yield "(a) test -f", {"type": "command", "command": f'test -f "{HOOK}"'}, {}, True
    yield "(a) grep", {"type": "command", "command": f'grep -c hooks "{HOOK}"'}, {}, True
    # $HOME/.vnx-system/current holds the shim and the guard, so only the single quotes keep
    # this call from running.
    yield "(b) single-quoted $HOME", {"type": "command", "command": (
        f"sh '$HOME/.vnx-system/current/scripts/hooks/{hook_coverage.SHIM_NAME}' "
        f"{hook_coverage.GUARD_ENTRY}")}, {"HOME": str(_home_with_current(tmp_path))}, True
    yield "(d) entry missing", _shim_hook(REPO_ROOT), {
        "VNX_HOME": str(_shim_only_release(tmp_path))}, True
    yield "(f) async", {**direct, "async": True}, {}, True
    yield "(f) asyncRewake", {**direct, "asyncRewake": True}, {}, True
    yield "(g) untrusted", direct, {}, False
    yield "(g) trust unreadable", direct, {}, None


def test_user_scope_decides_where_the_project_registration_decides_nothing(tmp_path, env_base):
    """codex and deepseek on #2075: each of these counted as coverage, so the user-level call
    skipped while nothing decided at 520K tokens."""
    for label, hook, extra, trusted in _uncovering(tmp_path):
        project = _covering_project(tmp_path, {"Stop": [{"hooks": [hook]}]})
        env = {**_user_env(env_base, project, trusted=trusted), **extra,
               "CLAUDE_CONFIG_DIR": env_base["HOME"]}
        decision = _run(tmp_path, env, "Stop", 520_000, session_id=label)
        assert decision is not None and decision["decision"] == "block", label


def test_user_scope_still_skips_for_a_registration_that_decides(tmp_path, env_base):
    for hook in (_direct(HOOK), {**_direct(HOOK), "async": False},
                 {"type": "command", "command": f'if [ -f "{HOOK}" ]; then python3 "{HOOK}"; fi'},
                 {"type": "command", "command": f"bash -c 'exec python3 \"{HOOK}\"'"}):
        project = _covering_project(tmp_path, {"Stop": [{"hooks": [hook]}]})
        assert _run(tmp_path, _user_env(env_base, project), "Stop", 520_000) is None, hook


def _logging_git(tmp_path: Path) -> tuple:
    bin_dir = tmp_path / "bin-logging-git"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "git.log"
    (bin_dir / "git").write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexec "{shutil.which("git")}" "$@"\n',
                                 encoding="utf-8")
    (bin_dir / "git").chmod(0o755)
    return bin_dir, log


@pytest.mark.parametrize("scope", ["user", "project"])
def test_the_guard_starts_no_git_on_its_way_to_a_decision(tmp_path, env_base, scope):
    """(h): `git rev-parse` had a 10 s timeout inside a hook that has 10 s. Rule 1, coverage and
    the rotation state now resolve without starting git, through the transition receipt."""
    bin_dir, log = _logging_git(tmp_path)
    project = _covering_project(tmp_path, {"Stop": [{"hooks": [_direct(tmp_path / "gone.py")]}]})
    env = {**_user_env(env_base, project, scope=scope),
           "PATH": f"{bin_dir}{os.pathsep}{env_base['PATH']}"}
    assert _run(tmp_path, env, "Stop", 520_000)["decision"] == "block"
    assert not log.exists(), log.read_text(encoding="utf-8")


def test_the_rotation_state_follows_the_root_rule_1_found(tmp_path, env_base):
    """Without an override the pending marker lands under the project id of rule 1's root,
    from the T0 folder as from the root."""
    env = {k: v for k, v in env_base.items() if k != "VNX_T0_ROTATION_STATE_DIR"}
    project = _vnx_project(tmp_path / "project")
    t0_dir = project / ".claude" / "terminals" / "T0"
    assert _run(tmp_path, env, "Stop", 520_000, cwd=t0_dir)["decision"] == "block"
    sdir = Path(env["HOME"]) / ".vnx-data" / "consumer" / "state" / "t0_rotation"
    assert rotation_state.pending_session_id(sdir, PANE) == SESSION


def test_garbage_stdin_is_silent(tmp_path, env_base):
    proc = subprocess.run([sys.executable, str(HOOK)], input="not json", env=env_base,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and proc.stdout == ""


# ── registration ─────────────────────────────────────────────────────────────


def _guard_events(settings: dict) -> set:
    events = set()
    for event, groups in settings.get("hooks", {}).items():
        for group in groups:
            for hook in group.get("hooks", []):
                if "t0_context_guard.py" in hook.get("command", ""):
                    events.add(event)
                    if event == "PreToolUse":
                        assert set(group["matcher"].split("|")) >= {"Bash", "Skill"}
    return events


def test_guard_not_registered_in_fabric_settings():
    """G3 (dispatch dlv-2f23d1dbf443): the guard runs at USER level now
    (`vnx guard install`, `vnx guard check --require-user` OK). The fabric
    repo's own .claude/settings.json must carry no project-level entry, or
    `vnx guard check --require-user` reports vnx-dev as "project (direct)".
    """
    settings = json.loads((REPO_ROOT / ".claude" / "settings.json").read_text())
    assert _guard_events(settings) == set()


def test_guard_not_registered_in_consumer_template(tmp_path):
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import vnx_settings_merge

    settings = vnx_settings_merge.load_template(str(REPO_ROOT), str(tmp_path / "project"))
    assert _guard_events(settings) == set()


@pytest.mark.parametrize("variant", ["default", "minimal"])
def test_guard_not_registered_in_init_templates(variant):
    from jinja2 import Environment, FileSystemLoader

    path = REPO_ROOT / "templates" / "init" / variant
    rendered = Environment(loader=FileSystemLoader(str(path))).get_template("settings.json.j2").render(
        project_name="p", project_id="p", vnx_version="0", engine_root=str(REPO_ROOT))
    assert _guard_events(json.loads(rendered)) == set()


# ---------------------------------------------------------------------------
# _is_t0_session: the T0 identity check, moved here from the deleted Stop hook
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cwd,env,expected", [
    ("/p", {"VNX_TERMINAL": "T0"}, True),
    ("/p", {"VNX_TERMINAL": "t0"}, True),
    ("/p", {"VNX_TERMINAL_ID": "T2"}, False),
    ("/p", {"VNX_TERMINAL": "T1", "VNX_TERMINAL_ID": "T0"}, False),
    ("/p", {"VNX_DISPATCH_ID": "d-1"}, False),
    ("/p", {"VNX_CURRENT_DISPATCH_ID": "d-1"}, False),
    ("/p", {"VNX_TERMINAL": "T0", "VNX_CURRENT_DISPATCH_ID": "d-1"}, True),
    ("/p", {"VNX_TMUX_SIGNAL_DIR": "/x"}, False),
    ("/p", {"VNX_TERMINAL": "T0", "VNX_DISPATCH_ID": "d-1"}, True),
    ("/p/.claude/terminals/T3", {}, False),
    ("/p/.claude/terminals/T1/sub", {}, False),
    ("/p/.claude/terminals/T0", {}, True),
    ("/p", {}, True),
    ("", {}, True),
])
def test_is_t0_session_identity(cwd, env, expected):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "hooks"))
    import t0_context_guard

    assert t0_context_guard._is_t0_session(cwd, env) is expected


# ── a transcript with a compaction ─────────────────────────────


def _compacted_run(tmp_path, env, event, trigger, post_tokens=21_789, **extra):
    """A transcript with a compact boundary with ``trigger`` and a small count, then ``after``."""
    after = extra.pop("after", ())
    project = _vnx_project(tmp_path / "project")
    boundary = {"type": "system", "subtype": "compact_boundary", "isSidechain": False,
                "compactMetadata": {"trigger": trigger, "preTokens": 400_000, "postTokens": post_tokens}}
    transcript = tmp_path / "c.jsonl"
    transcript.write_text("".join(json.dumps(line) + "\n" for line in (
        {"type": "user", "message": {"content": "SECRET-IN-BRIEF"}}, boundary, *after)), encoding="utf-8")
    payload = {"hook_event_name": event, "session_id": SESSION, "cwd": str(project),
               "transcript_path": str(transcript)}
    payload.update(extra)
    proc = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), env=env,
                          cwd=project, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.strip()
    return json.loads(out) if out else None


# ── after any compaction new work waits until the brief was read (dlv-e63540065943) ─────────────

ASKING = [("UserPromptSubmit", {"prompt": "status"}), ("UserPromptSubmit", {"prompt": "/goal x"}),
          ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "vnx dispatch --id x"}}),
          ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "gh pr create"}}),
          ("PreToolUse", {"tool_name": "Skill", "tool_input": {"skill": "goal"}}), ("Stop", {})]
TRIGGERS = ["manual", "auto", None, "unknown"]
LAST_WORDS = "When one Read cannot hold the whole brief, shorten the brief first and then read it."


@pytest.fixture
def brief(tmp_path) -> Path:
    path = _vnx_project(tmp_path / "project").resolve() / "daily-log" / "handoff.md"
    path.parent.mkdir()
    path.write_text("SECRET-IN-BRIEF\n", encoding="utf-8")
    return path


def _read_of(brief: Path) -> list:
    call = {"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": str(brief)}}
    return [{"type": "assistant", "message": {"content": [call]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t"}]}}]


def _no_rotation_recorded(env) -> bool:
    return not _receipts(env) and not list(Path(env["VNX_T0_ROTATION_STATE_DIR"]).glob("**/*"))


@pytest.mark.parametrize("trigger", TRIGGERS)
def test_an_unread_brief_is_asked_for_after_any_compaction(tmp_path, env_base, brief, trigger):
    for event, extra in ASKING:
        out = _compacted_run(tmp_path, env_base, event, trigger, **extra)
        text = _reason(out)
        assert "This session was compacted" in text and f" {brief} " in text
        assert text.startswith("[VNX T0 context-guard] This session") and text.endswith("counts. " + LAST_WORDS)
        assert "SECRET-IN-BRIEF" not in json.dumps(out) and not re.search("rotat|roteer", text, re.I)
        assert (out.get("decision") == "block") is (event == "Stop" or extra.get("prompt") == "/goal x")
        assert _denied(out) if event == "PreToolUse" else True
    assert _no_rotation_recorded(env_base)


def test_unread_finishing_work_and_a_second_stop_pass(tmp_path, env_base, brief):
    for command in ("git status", "python3 scripts/pr_merge.py --dispatch-id x 1"):
        assert _compacted_run(tmp_path, env_base, "PreToolUse", "manual", tool_name="Bash",
                              tool_input={"command": command}) is None
    assert _compacted_run(tmp_path, env_base, "Stop", "manual", stop_hook_active=True) is None
    sdir = Path(env_base["VNX_T0_ROTATION_STATE_DIR"])
    rotation_state.write_latch(sdir, session_id=SESSION, pane="", old_window="@1", new_window="@2")
    assert _compacted_run(tmp_path, env_base, "Stop", "manual") is None


@pytest.mark.parametrize("trigger", ["manual", "auto"])
def test_a_complete_read_ends_the_request(tmp_path, env_base, brief, trigger):
    for event, extra in ASKING:
        assert _compacted_run(tmp_path, env_base, event, trigger, **extra) is not None
        assert _compacted_run(tmp_path, env_base, event, trigger, after=_read_of(brief), **extra) is None
    assert _no_rotation_recorded(env_base)


def test_after_an_automatic_compaction_the_force_band_follows_the_size(tmp_path, env_base, brief):
    usage = {"type": "assistant", "message": {"model": "claude-opus-5-6", "usage": {"input_tokens": 510_000}}}
    for event, extra in ASKING[:-1]:  # one session asks at Stop once
        out = _compacted_run(tmp_path, env_base, event, "auto", after=[*_read_of(brief), usage], **extra)
        assert out is not None and out == _run(tmp_path, env_base, event, 510_000, **extra)
    assert [r["level"] for r in _receipts(env_base)] == ["force"]


@pytest.mark.parametrize("tokens", [450_000, 510_000, 610_000])
def test_a_band_speaks_first_and_the_brief_last_in_one_answer(tmp_path, env_base, brief, tokens):
    usage = {"type": "assistant", "message": {"model": "claude-opus-5-6", "usage": {"input_tokens": tokens}}}
    for event, extra in ASKING:
        band = _run(tmp_path, env_base, event, tokens, **extra)
        text = _reason(_compacted_run(tmp_path, env_base, event, "manual", after=[usage], session_id="s2", **extra))
        assert text.startswith(_reason(band) + "\n\n[VNX" if band else "[VNX T0 context-guard] This")
        assert text.endswith(LAST_WORDS)


@pytest.mark.parametrize("kind", ["missing", "empty", "folder", "symlink outside"])
def test_without_a_usable_brief_nothing_is_asked(tmp_path, env_base, brief, kind):
    assert _compacted_run(tmp_path, env_base, "Stop", "auto") is not None
    brief.unlink()
    (tmp_path / "outside.md").write_text("x", encoding="utf-8")
    {"missing": lambda: None, "empty": brief.touch, "folder": brief.mkdir,
     "symlink outside": lambda: brief.symlink_to(tmp_path / "outside.md")}[kind]()
    for event, extra in ASKING:
        for trigger in TRIGGERS:
            assert _compacted_run(tmp_path, env_base, event, trigger, **extra) is None
    assert _no_rotation_recorded(env_base)


def _reason(decision: dict) -> str:
    specific = decision.get("hookSpecificOutput", {})
    return (decision.get("reason") or specific.get("permissionDecisionReason")
            or specific["additionalContext"])


@pytest.mark.parametrize("now, band", [(400_000, "warn"), (500_000, "force"), (600_000, "hard")])
@pytest.mark.parametrize("growth, name, cause", [
    (40_000, "Edit", None), (40_001, "Write", "much was added"), (0, "Bash", "did not write the brief as it is now"),
    (-1, "Write", "older than the previous compaction"), (None, "Write", "no usable brief yet")])
def test_a_band_asks_for_the_brief_only_when_it_is_not_fresh(tmp_path, env_base, brief, now, band, growth, name, cause):
    lines = _wrote(brief, now, name)
    lines[0]["message"]["usage"]["input_tokens"] = now - (growth or 0)
    lines[2:2] = [{"type": "system", "subtype": "compact_boundary"}, *_read_of(brief)] if growth == -1 else []
    if growth is None:
        brief.unlink()
    spoke = []
    for event, extra in [*ASKING, ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "git status"}}), ("Stop", {})]:
        out, err = _precompact(tmp_path, env_base, lines, event=event, **extra)
        spoke.append(bool(out))
        if out:
            text = _reason(json.loads(out))
            assert all(part in text for part in (cause, f"{now:,} tokens", f" {brief} ", "numbered next steps"))
            assert ("may be lost" in text) is (band == "hard") and not re.search("rotat|roteer", out + err, re.I)
            assert ("Refused: " in text) is (band != "warn" and (event, extra) in ASKING[1:5])
    assert spoke == ([True, True, *[band != "warn"] * 3, True, False, False] if cause else [False] * 8)  # the second Stop is silent
    assert [r["level"] for r in _receipts(env_base)] == ([band] * (1 if band == "warn" else 2) if cause else [])


# ── a heredoc that only mentions a start (OI-3580) ───────────────────────────

STARTS = ("vnx dispatch 20261231-x", "gh pr create --title t",
          "python3 -c 'stage_spec_bundle(x)'", "python3 scripts/lib/dispatch_bridge.py stage")

# ``@`` stands for the start; each row runs once per entry of STARTS.
TEXT_BODIES = [
    "cat > file <<'EOF'\n@\nEOF", "cat >> file <<EOF\n@\nEOF", "tee file <<EOF\n@\nEOF",
    "tee -a file <<EOF\n@\nEOF", "python3 script.py <<EOF\n@\nEOF",
    "cat <<'EOF' > \"a file.md\"  # it's a note\nit's `@`\nEOF",
    "cat > file <<-EOF\n\t@\n\tEOF", 'cat > file <<"EOF"\n@\n$(@)\nEOF',
    "cat > file <<\\EOF\n@\n`@`\nEOF", "cat > file <<EOF\nrun \\`@\\`\nEOF",
    "cat > file <<EOF\nrun \\$(@)\nEOF", "cat > file <<EOF\nrun \\\\\\`@\\`\nEOF",
    "cd /repo && cat > a <<'A' && echo ok\n@\nA\ncat > b <<'B'\n@\nB\ngit status",
    "bash <<A\nls\nA\ncat > b <<'B'\n@\nB",
    "tee file <<EOF\n@\nEOF\n| bash",  # no pipeline: the shell refuses a line that starts with a pipe
]
COMMAND_BODIES = [
    # a reader that runs its input
    "bash <<EOF\n@\nEOF", "sh -s <<EOF\n@\nEOF", "zsh -f <<EOF\n@\nEOF", "python3 <<EOF\n@\nEOF",
    "python3 - <<EOF\n@\nEOF", "ssh host <<EOF\n@\nEOF", "cat <<EOF | bash\n@\nEOF",
    "tee file <<EOF | bash\n@\nEOF", "cat > file <<EOF \\\n | bash\n@\nEOF",
    "{ tee file <<EOF\n@\nEOF\n} | bash", "if true; then\ntee file <<EOF\n@\nEOF\nfi | bash",
    "tee >(bash) <<EOF\n@\nEOF", "{ cat > /dev/stdout <<EOF\n@\nEOF\n} | bash",
    # on a line of its own in the group, so only the path can refuse it
    *(f"{{\ncat > {out} <<'EOF'\n@\nEOF\n}} | bash" for out in ("/dev/stdout", '"/dev/stdout"', "'/dev/fd/1'", r"\/dev/stdout")),
    "{\ncat <<'EOF' > \"/dev/stdout\"\n@\nEOF\n} | bash",
    "python3 /dev/stdin <<EOF\n@\nEOF",
    # a command around the heredoc
    "@\ncat > file <<EOF\nx\nEOF", "cat > file <<EOF\nx\nEOF\n@", "cat > file <<EOF && @\nx\nEOF",
    "@ && cat > file <<EOF\nx\nEOF",
    # not taken apart: unknown reader, no end word, two on one line, inside quotes
    "somereader <<EOF\n@\nEOF", "cat > file <<EOF\n@", "cat > file <<EOF\n@\n EOF",
    "cat > file <<A <<B\nx\nA\n@\nB", "echo '\ncat > file <<EOF\n'\n@\nEOF",
    "# cat > file <<EOF\n@\nEOF", "cat > file <<EO\"F\"\n@\nEOF",
    # a here-string has no body
    "cat > file <<< EOF\n@\nEOF",
    # the shell runs a part of the body, or ends it at a joined line
    "cat > file <<EOF\n$(@)\nEOF", "cat > file <<EOF\n`@`\nEOF", "cat > file <<EOF\n\\\\$(@)\nEOF",
    "cat > file <<EOF\n${ @; }\nEOF", "cat > file <<EOF\nEO\\\nF\n@\nEOF",
]


def _guard_module():
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "hooks"))
    import t0_context_guard

    return t0_context_guard


@pytest.mark.parametrize("start", STARTS)
@pytest.mark.parametrize("template,refused", [(t, False) for t in TEXT_BODIES]
                         + [(c, True) for c in COMMAND_BODIES])
def test_a_heredoc_body_is_text_only_for_a_reader_that_does_not_run_it(template, refused, start):
    command = template.replace("@", start)
    rule = _guard_module().blocked_start("Bash", {"command": command})
    assert (rule is not None) is refused, command


@pytest.mark.parametrize("template,runs", [(t, False) for t in TEXT_BODIES] + [("tee file <<EOF | bash\n@\nEOF", True)])
def test_a_real_shell_does_not_run_a_body_that_is_text(template, runs, tmp_path):
    (tmp_path / "script.py").write_text("", encoding="utf-8")
    subprocess.run(["bash", "-c", template.replace("@", "touch ran")], cwd=tmp_path, capture_output=True, timeout=30)
    assert (tmp_path / "ran").exists() is runs


def test_the_hook_lets_a_handoff_through_and_refuses_the_same_text_for_bash(tmp_path, env_base):
    body = "<<'EOF'\n1. vnx dispatch 20261231-x\nEOF"
    assert _bash_pre(tmp_path, env_base, 520_000, f"cat > handoff.md {body}") is None
    assert _denied(_bash_pre(tmp_path, env_base, 520_000, f"bash {body}"))


# ── PreCompact: may this compaction go through (dlv-2c1a4b172632) ─────────────

T = 1_800_000_000
KEEP = "Keep the work rules, the decisions with their numbers, the open questions and the next steps"
CHECK = "so check the state before acting"
NO_CHILD = """import runpy, sys
def _hook(event, args):
    if event in ("subprocess.Popen", "os.posix_spawn", "os.fork", "os.forkpty", "os.exec", "os.system"):
        sys.stderr.write("STARTED A PROCESS\\n")
sys.addaudithook(_hook)
runpy.run_path(sys.argv[1], run_name="__main__")
"""


def _size(at: int, tokens: int, *blocks) -> dict:
    return {"type": "assistant", "timestamp": f"2027-01-15T08:00:{at:02}.000Z", "message": {
        "model": "claude-opus-5-6", "content": list(blocks), "usage": {"input_tokens": tokens}}}


def _wrote(brief: Path, now: int, name: str = "Write") -> list:
    """The brief was written at second 11 with 100.000 tokens; the context is ``now``."""
    os.utime(brief, (T + 11, T + 11))
    call = {"type": "tool_use", "id": "w", "name": name, "input": {"file_path": str(brief), "content": "SECRET-IN-BRIEF"}}
    return [_size(10, 100_000, call), {"type": "user", "timestamp": "2027-01-15T08:00:12.000Z", "message": {
        "content": [{"type": "tool_result", "tool_use_id": "w", "content": "SECRET-IN-BRIEF"}]}}, _size(20, now)]


def _precompact(tmp_path, env, lines, trigger="auto", shell=None, cwd=None, event="PreCompact", **extra):
    """(stdout, stderr) of the hook; ``lines`` None is a transcript that does not exist. No child process, ever.
    The JSON log lines of the receipt writer (a tmp store has no config database) are left out of stderr."""
    transcript = tmp_path / "pre.jsonl"
    if lines is not None:
        transcript.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    cwd = cwd or tmp_path / "project"
    payload = {**extra, "hook_event_name": event, "trigger": trigger, "session_id": SESSION,
               "transcript_path": str(transcript), "cwd": str(cwd)}
    proc = subprocess.run([sys.executable, "-c", NO_CHILD, str(HOOK)], input=json.dumps(payload), env=env,
                          cwd=shell or cwd, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and "STARTED A PROCESS" not in proc.stderr, proc.stderr
    assert "SECRET-IN-BRIEF" not in proc.stdout + proc.stderr
    return proc.stdout, "".join(line for line in proc.stderr.splitlines(True) if not line.startswith('{"code":'))


@pytest.mark.parametrize("event, trigger, entry, said, again", [
    *(("Stop", None, _size(1, size), said, False) for size, said in ((450_000, ""), (500_000, "text"), (600_000, "text"))),
    *((event, None, _size(1, 90_000), "", True) for event in ("Stop", "UserPromptSubmit", "PreToolUse")),
    ("PreCompact", "manual", _size(1, 450_000), "text", True), ("PreCompact", "auto", _size(1, 450_000), "text", False),  # auto: held
    ("Stop", None, {"type": "assistant", "message": {"model": "claude-opus-5-6", "usage": None}}, "no_size", False),
    ("Stop", None, {"type": "assistant", "message": {"model": "x-9", "usage": {"input_tokens": 510_000}}}, "unknown_model", False)])
def test_a_band_asks_once_until_a_compaction(tmp_path, env_base, event, trigger, entry, said, again):
    assert _run(tmp_path, env_base, "Stop", 450_000)["decision"] == "block"
    out, err = _precompact(tmp_path, env_base, [entry], trigger, event=event, **ASKING[3][1])
    assert ("text" if out else err.removeprefix("t0_context_guard: the bands stay silent: ").strip()) == said
    assert bool(_run(tmp_path, env_base, "Stop", 450_000)) is again


@pytest.mark.parametrize("trigger, has_brief, now, reason, code", [
    ("manual", False, 110_000, "typed", None), ("auto", True, 110_000, "fresh", None),
    ("auto", True, 200_000, "hold", "grown"), ("auto", True, 590_000, "ceiling", "grown"),
    ("auto", False, 110_000, "hold", "brief_missing"), ("auto", True, None, "unreadable", "no_transcript")])
def test_precompact_answers_and_books_what_it_lets_through(tmp_path, env_base, brief, trigger, has_brief, now, reason, code):
    env = {**env_base, "VNX_T0_ROTATE_HARD_TOKENS": "590000"}
    lines = _wrote(brief, now) if now else None
    if not has_brief:
        brief.unlink()
    out, err = _precompact(tmp_path, env, lines, trigger)
    assert err.splitlines() == ([f"t0_context_guard: compaction let through without a check: {code}"]
                                if reason == "unreadable" else [])
    assert not Path(env["VNX_T0_ROTATION_STATE_DIR"]).exists()  # no pending marker, no latch
    if reason == "hold":
        answer = json.loads(out)
        assert set(answer) == {"decision", "reason"} and answer["decision"] == "block"
        assert f"write the brief at {brief} with Write or Edit" in answer["reason"]
        assert _receipts(env) == []
        return
    assert not out.startswith("{") and KEEP in out and (CHECK in out) is (reason == "ceiling")
    assert (f"read {brief} completely" in out) is has_brief and (str(tmp_path) in out) is has_brief
    [receipt] = _receipts(env)
    measured = {"tokens": now, "growth": now - 100_000, "ceiling": 590_000} if now and trigger == "auto" else {}
    expected = {"trigger": "t0_compaction_allowed", "receipt_kind": "state_mutation", "session_id": SESSION,
                "compaction_trigger": trigger, "reason": reason, **({"code": code} if code else {}), **measured}
    if has_brief:
        expected.update(brief="daily-log/handoff.md", brief_sha256=hashlib.sha256(brief.read_bytes()).hexdigest())
    names = ("code", "tokens", "growth", "ceiling", "brief", "brief_sha256")
    assert {k: v for k, v in receipt.items() if k in expected or k in names} == expected
    assert "SECRET-IN-BRIEF" not in json.dumps(receipt)


def test_precompact_says_per_code_what_to_do_and_a_repeated_hold_books_nothing(tmp_path, env_base, brief):
    boundary = {"type": "system", "subtype": "compact_boundary", "timestamp": "2027-01-15T08:00:15.000Z"}
    wrote, texts = _wrote(brief, 110_000), set()
    for lines in (_wrote(brief, 110_000, "Bash"), [*wrote[:2], boundary, wrote[2]], _wrote(brief, 200_000)):
        answers = {_precompact(tmp_path, env_base, lines)[0] for _ in range(3)}
        assert len(answers) == 1
        text = json.loads(answers.pop())["reason"]
        assert f"write the brief at {brief} with Write or Edit" in text
        assert ("Bash does not count, and one Edit is enough" in text) is (not texts)  # only not_written_here
        texts.add(text)
    assert len(texts) == 3 and _no_rotation_recorded(env_base)


def test_precompact_is_silent_outside_a_guarded_session(tmp_path, env_base, brief):
    cases = [(label, env, cwd) for label, env, cwd in _worker_cases(tmp_path, env_base)]
    for label, env, cwd in [*cases, ("no T0", env_base, _vnx_project(tmp_path / "plain", t0=False))]:
        (cwd or tmp_path).mkdir(parents=True, exist_ok=True)
        for trigger in ("auto", "manual"):
            assert _precompact(tmp_path, env, [_size(1, 110_000)], trigger, cwd=cwd) == ("", ""), label
    covered = _covering_project(tmp_path, {"PreCompact": [{"hooks": [_direct(HOOK)]}]})
    assert _precompact(tmp_path, _user_env(env_base, covered), [_size(1, 110_000)]) == ("", "")
    assert _no_rotation_recorded(env_base)


@pytest.mark.parametrize("kind", ["no folder", "locked"])
def test_precompact_goes_on_without_its_receipt(tmp_path, env_base, brief, kind):
    ledger = tmp_path / "ledger" / "t0_receipts.ndjson"
    if kind == "no folder":
        ledger.parent.write_text("a file where the folder should be", encoding="utf-8")
        out, err = _precompact(tmp_path, {**env_base, "VNX_T0_ROTATION_RECEIPTS_FILE": str(ledger)}, _wrote(brief, 110_000))
    else:
        ledger.parent.mkdir()
        with open(ledger.parent / "append_receipt.lock", "w") as held:  # by another writer, for longer than the hook has
            fcntl.flock(held, fcntl.LOCK_EX)
            out, err = _precompact(tmp_path, {**env_base, "VNX_T0_ROTATION_RECEIPTS_FILE": str(ledger)}, _wrote(brief, 110_000))
    assert f"read {brief} completely" in out and len(err.splitlines()) == 1 and "t0_compaction_allowed not written" in err
    assert not ledger.exists()


def test_precompact_books_in_the_ledger_of_the_project_of_the_session(tmp_path, env_base, brief):
    env = {k: v for k, v in env_base.items() if not k.startswith("VNX_T0_ROTATION")}
    other = _vnx_project(tmp_path / "other", "neighbour")
    assert KEEP in _precompact(tmp_path, env, _wrote(brief, 110_000), shell=other)[0]
    data = Path(env["HOME"]) / ".vnx-data"
    [line] = (data / "consumer" / "state" / "t0_receipts.ndjson").read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["trigger"] == "t0_compaction_allowed" and not (data / "neighbour").exists()


def test_precompact_hashes_what_it_can_and_an_exception_lets_it_through(tmp_path, env_base, brief, monkeypatch, capsys):
    guard, booked = _guard_module(), []
    monkeypatch.setattr(guard.rotation_state, "emit_event", lambda name, **fields: booked.append(fields))
    gone = brief.with_name("gone.md")
    guard._record_compaction(brief.parents[1], {}, guard.compaction_gate.Decision(True, "typed"), gone)
    assert booked[0]["brief"] == "daily-log/gone.md" and booked[0]["brief_sha256"] is None
    assert "brief not hashed" in capsys.readouterr().err

    def broken(*_, **__):
        raise RuntimeError("broken")
    monkeypatch.setattr(guard.rotation_state, "state_dir", broken)
    assert KEEP in guard._pre_compact({"trigger": "manual"}, brief.parents[1])
    assert capsys.readouterr().err.splitlines() == ["t0_context_guard: compaction receipt not written: broken"]
    monkeypatch.setattr(guard, "handle", broken)
    monkeypatch.setattr(sys, "stdin", open(os.devnull))
    assert guard.main() == 0 and capsys.readouterr() == ("", "t0_context_guard: broken\n")
