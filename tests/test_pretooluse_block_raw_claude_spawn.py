"""Tests for pretooluse_block_raw_claude_spawn.sh and pretooluse_spawn_detector.py.

Covers:
  claude:
  - BLOCK: claude -p, claude --print, claude --dangerously-skip-permissions
  - BLOCK: background/nohup/bash-c/pipe variants of the above
  - BLOCK: combined flags in any order
  - ALLOW: python3 scripts/lib/subprocess_dispatch.py (governed wrapper)
  - ALLOW: python3 scripts/lib/provider_dispatch.py   (governed wrapper)
  - ALLOW: claude --version, claude --help (benign)
  - ALLOW: interactive claude (no blocked flags)
  - ALLOW: grep -p (grep's -p should not trigger claude guard)

  kimi (live-proven bypass gap 2026-06-09):
  - BLOCK: kimi --print / kimi -p (prompt-executing, bypasses receipt trail)
  - BLOCK: nohup/background/pipe variants of kimi --print
  - ALLOW: kimi login / kimi --version / kimi --help / bare kimi (benign)

  codex:
  - BLOCK: codex exec <args> (prompt-executing, bypasses receipt trail)
  - ALLOW: codex --version / codex --help / bare codex (benign)

  general:
  - ALLOW: non-Bash tool calls (Write, Read, etc.)
  - JSON output contract (OI-1643): PreToolUse deny is
    {"hookSpecificOutput":{"hookEventName":"PreToolUse",
    "permissionDecision":"deny","permissionDecisionReason":"..."}}, empty on
    allow. The deprecated flat {"decision":"block","reason":"..."} form is a
    PostToolUse/Stop/UserPromptSubmit contract that Claude Code silently
    ignores for PreToolUse — assert_blocked() below unwraps the envelope and
    still returns {"decision": "block", "reason": ...} so existing assertions
    read unchanged.
  - Exit code always 0
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_SCRIPT = REPO_ROOT / "scripts" / "hooks" / "pretooluse_block_raw_claude_spawn.sh"
DETECTOR_MODULE = REPO_ROOT / "scripts" / "hooks" / "pretooluse_spawn_detector.py"

sys.path.insert(0, str(DETECTOR_MODULE.parent))
from pretooluse_spawn_detector import classify  # noqa: E402


# ── Helpers ───────────────────────────────────────────────────────────────────

def make_payload(tool_name: str, command: str | None = None) -> str:
    """Build a minimal Claude Code PreToolUse JSON payload."""
    payload: dict = {
        "tool_name": tool_name,
        "session_id": "test-session-govhook",
        "cwd": "/tmp/test-project",
        "transcript_path": "/tmp/test.jsonl",
    }
    if command is not None:
        payload["tool_input"] = {"command": command}
    return json.dumps(payload)


def run_hook(tool_name: str, command: str | None = None) -> tuple[int, str]:
    """Invoke the bash hook script with a mock payload.

    Returns (returncode, stdout).  stdout is empty for allow; JSON for block.
    """
    result = subprocess.run(
        ["bash", str(HOOK_SCRIPT)],
        input=make_payload(tool_name, command),
        capture_output=True,
        text=True,
        timeout=15,
    )
    return result.returncode, result.stdout


def assert_blocked(tool_name: str, command: str) -> dict:
    """Run hook; assert deny decision (PreToolUse hookSpecificOutput contract).
    Returns the parsed hookSpecificOutput dict (not the outer envelope) so
    existing callers keep reading .get("reason") unchanged.
    """
    rc, out = run_hook(tool_name, command)
    assert rc == 0, f"Hook must exit 0 even on deny; got {rc}"
    assert out.strip(), f"Blocked command produced no output: {command!r}"
    data = json.loads(out)
    hso = data.get("hookSpecificOutput", {})
    assert hso.get("hookEventName") == "PreToolUse", (
        f"Expected PreToolUse hookSpecificOutput for {command!r}, got {data!r}"
    )
    assert hso.get("permissionDecision") == "deny", (
        f"Expected deny for {command!r}, got {hso.get('permissionDecision')!r}"
    )
    return {"decision": "block", "reason": hso.get("permissionDecisionReason")}


def assert_allowed(tool_name: str, command: str | None = None) -> None:
    """Run hook; assert allow (empty stdout)."""
    rc, out = run_hook(tool_name, command)
    assert rc == 0, f"Hook must exit 0; got {rc}"
    assert out.strip() == "", (
        f"Expected empty output (allow) for {command!r}, got {out!r}"
    )


# ── Python-layer unit tests (fast, no subprocess) ─────────────────────────────

class TestClassifyDirect:
    """Test the classify() function from pretooluse_spawn_detector.py directly."""

    # Blocked cases
    def test_classify_blocks_claude_dash_p(self):
        assert classify('claude -p "do the thing"') == "block"

    def test_classify_blocks_claude_print(self):
        assert classify("claude --print 'hello'") == "block"

    def test_classify_blocks_dangerously_skip(self):
        assert classify("claude --dangerously-skip-permissions") == "block"

    def test_classify_blocks_combined_flags(self):
        assert classify('claude --dangerously-skip-permissions -p "hi"') == "block"

    def test_classify_blocks_reversed_flags(self):
        assert classify('claude -p "hi" --dangerously-skip-permissions') == "block"

    def test_classify_blocks_with_model_flag(self):
        assert classify('claude --model opus -p "task"') == "block"

    def test_classify_blocks_nohup(self):
        assert classify('nohup claude -p "task" &') == "block"

    def test_classify_blocks_pipe(self):
        assert classify('claude -p "task" | grep result') == "block"

    def test_classify_blocks_background(self):
        assert classify('claude -p "task" &') == "block"

    def test_classify_blocks_bash_c(self):
        assert classify('bash -c \'claude -p "task"\'') == "block"

    def test_classify_blocks_after_and_operator(self):
        assert classify('setup && claude -p "go"') == "block"

    def test_classify_blocks_after_semicolon(self):
        assert classify('setup; claude -p "go"') == "block"

    # Allowed cases
    def test_classify_allows_subprocess_dispatch(self):
        assert classify("python3 scripts/lib/subprocess_dispatch.py dispatch-123") == "allow"

    def test_classify_allows_provider_dispatch(self):
        assert classify("python3 scripts/lib/provider_dispatch.py dispatch-123") == "allow"

    def test_classify_allows_subprocess_dispatch_full_path(self):
        assert classify("/home/user/proj/scripts/lib/subprocess_dispatch.py run") == "allow"

    def test_classify_allows_claude_version(self):
        assert classify("claude --version") == "allow"

    def test_classify_allows_claude_help(self):
        assert classify("claude --help") == "allow"

    def test_classify_allows_interactive_claude(self):
        assert classify("claude") == "allow"

    def test_classify_allows_empty_command(self):
        assert classify("") == "allow"

    def test_classify_allows_git_command(self):
        assert classify("git status") == "allow"

    def test_classify_allows_grep_p(self):
        """grep -p must NOT trigger the claude guard."""
        assert classify("grep -p pattern file.txt") == "allow"

    def test_classify_allows_mkdir_p(self):
        """mkdir -p must NOT trigger."""
        assert classify("mkdir -p /some/path") == "allow"

    def test_classify_allows_python_script_unrelated(self):
        assert classify("python3 scripts/some_other_script.py") == "allow"

    def test_classify_allows_claude_in_path_string(self):
        """If 'claude' appears in a file path but not as a command token, allow."""
        assert classify("cat /home/user/.config/claude/settings.json") == "allow"


# ── Kimi provider tests ───────────────────────────────────────────────────────

class TestClassifyKimi:
    """Unit tests for kimi CLI spawn detection.

    Live-proven bypass gap (2026-06-09): raw `kimi --print` bypassed the receipt
    trail the same way `claude -p` did. These tests lock the guard in place.
    """

    # Blocked cases
    def test_classify_blocks_kimi_print(self):
        assert classify("kimi --print 'write me a summary'") == "block"

    def test_classify_blocks_kimi_dash_p(self):
        assert classify('kimi -p "do the thing"') == "block"

    def test_classify_blocks_kimi_print_background(self):
        assert classify('kimi --print "task" &') == "block"

    def test_classify_blocks_kimi_print_nohup(self):
        assert classify('nohup kimi --print "task" &') == "block"

    def test_classify_blocks_kimi_print_pipe(self):
        assert classify('kimi --print "task" | grep result') == "block"

    def test_classify_blocks_kimi_print_after_and(self):
        assert classify('setup && kimi --print "go"') == "block"

    def test_classify_blocks_kimi_dash_p_after_semicolon(self):
        assert classify('cd /tmp; kimi -p "go"') == "block"

    # Allowed cases
    def test_classify_allows_kimi_login(self):
        assert classify("kimi login") == "allow"

    def test_classify_allows_kimi_version(self):
        assert classify("kimi --version") == "allow"

    def test_classify_allows_kimi_short_version(self):
        assert classify("kimi -v") == "allow"

    def test_classify_allows_kimi_help(self):
        assert classify("kimi --help") == "allow"

    def test_classify_allows_kimi_short_help(self):
        assert classify("kimi -h") == "allow"

    def test_classify_allows_bare_kimi(self):
        assert classify("kimi") == "allow"

    def test_classify_allows_kimi_in_path(self):
        """'kimi' in a file path must not trigger the guard."""
        assert classify("cat /home/user/.kimi/config.json") == "allow"

    def test_classify_allows_provider_dispatch_kimi(self):
        """Governed wrapper invocation for kimi must always be allowed."""
        assert classify("python3 scripts/lib/provider_dispatch.py --provider kimi") == "allow"


# ── Codex provider tests ──────────────────────────────────────────────────────

class TestClassifyCodex:
    """Unit tests for codex CLI spawn detection."""

    # Blocked cases
    def test_classify_blocks_codex_exec(self):
        assert classify("codex exec --json") == "block"

    def test_classify_blocks_codex_exec_with_prompt(self):
        assert classify('codex exec --json "write a function"') == "block"

    def test_classify_blocks_codex_exec_background(self):
        assert classify("codex exec --json &") == "block"

    def test_classify_blocks_codex_exec_nohup(self):
        assert classify("nohup codex exec --json &") == "block"

    def test_classify_blocks_codex_exec_pipe(self):
        assert classify("codex exec --json | tee output.json") == "block"

    def test_classify_blocks_codex_exec_after_and(self):
        assert classify("setup && codex exec --json") == "block"

    # Allowed cases
    def test_classify_allows_codex_version(self):
        assert classify("codex --version") == "allow"

    def test_classify_allows_codex_help(self):
        assert classify("codex --help") == "allow"

    def test_classify_allows_bare_codex(self):
        assert classify("codex") == "allow"

    def test_classify_allows_provider_dispatch_codex(self):
        """Governed wrapper invocation for codex must always be allowed."""
        assert classify("python3 scripts/lib/provider_dispatch.py --provider codex") == "allow"

    def test_classify_allows_codex_in_path(self):
        """'codex' in a file path must not trigger the guard."""
        assert classify("ls /home/user/.codex/") == "allow"


# ── Integration tests (full bash hook via subprocess) ─────────────────────────

class TestHookBlockedCases:
    """Full hook execution — blocked commands."""

    def test_blocks_claude_dash_p(self):
        assert_blocked("Bash", 'claude -p "do the thing"')

    def test_blocks_claude_print(self):
        assert_blocked("Bash", "claude --print 'task'")

    def test_blocks_claude_dangerously_skip_permissions(self):
        assert_blocked("Bash", "claude --dangerously-skip-permissions")

    def test_blocks_combined_flags(self):
        assert_blocked("Bash", 'claude --dangerously-skip-permissions -p "task"')

    def test_blocks_reversed_flag_order(self):
        assert_blocked("Bash", 'claude -p "task" --dangerously-skip-permissions')

    def test_blocks_background_spawn(self):
        assert_blocked("Bash", 'claude -p "task" &')

    def test_blocks_nohup_spawn(self):
        assert_blocked("Bash", 'nohup claude -p "task" &')

    def test_blocks_bash_c_spawn(self):
        assert_blocked("Bash", 'bash -c \'claude -p "task"\'')

    def test_blocks_with_model_flag(self):
        assert_blocked("Bash", 'claude --model claude-opus-4-7 -p "task"')

    def test_blocks_with_pipe(self):
        assert_blocked("Bash", 'claude -p "task" | grep done')

    def test_blocks_after_and_operator(self):
        assert_blocked("Bash", 'cd /tmp && claude -p "task"')


class TestHookAllowedCases:
    """Full hook execution — allowed commands."""

    def test_allows_subprocess_dispatch(self):
        assert_allowed("Bash", "python3 scripts/lib/subprocess_dispatch.py dispatch-123")

    def test_allows_provider_dispatch(self):
        assert_allowed("Bash", "python3 scripts/lib/provider_dispatch.py dispatch-123")

    def test_allows_claude_version(self):
        assert_allowed("Bash", "claude --version")

    def test_allows_claude_help(self):
        assert_allowed("Bash", "claude --help")

    def test_allows_interactive_claude(self):
        assert_allowed("Bash", "claude")

    def test_allows_git_command(self):
        assert_allowed("Bash", "git status")

    def test_allows_grep_p(self):
        """grep -p must NOT be caught as a claude -p pattern."""
        assert_allowed("Bash", "grep -p pattern file.txt")

    def test_allows_python_script(self):
        assert_allowed("Bash", "python3 scripts/build_t0_state.py")

    def test_allows_non_bash_write_tool(self):
        assert_allowed("Write")

    def test_allows_non_bash_read_tool(self):
        assert_allowed("Read")

    def test_allows_non_bash_grep_tool(self):
        assert_allowed("Grep")

    def test_allows_kimi_login(self):
        assert_allowed("Bash", "kimi login")

    def test_allows_kimi_version(self):
        assert_allowed("Bash", "kimi --version")

    def test_allows_kimi_help(self):
        assert_allowed("Bash", "kimi --help")

    def test_allows_codex_version(self):
        assert_allowed("Bash", "codex --version")

    def test_allows_codex_help(self):
        assert_allowed("Bash", "codex --help")


class TestHookBlockedProviderCLIs:
    """Full hook execution — kimi and codex blocked cases."""

    def test_blocks_kimi_print(self):
        assert_blocked("Bash", 'kimi --print "write a summary"')

    def test_blocks_kimi_dash_p(self):
        assert_blocked("Bash", 'kimi -p "do the thing"')

    def test_blocks_kimi_print_background(self):
        assert_blocked("Bash", 'kimi --print "task" &')

    def test_blocks_kimi_print_after_and(self):
        assert_blocked("Bash", 'setup && kimi --print "go"')

    def test_blocks_codex_exec(self):
        assert_blocked("Bash", "codex exec --json")

    def test_blocks_codex_exec_background(self):
        assert_blocked("Bash", "codex exec --json &")

    def test_blocks_codex_exec_after_and(self):
        assert_blocked("Bash", "setup && codex exec --json")

    def test_blocks_codex_exec_with_pipe(self):
        assert_blocked("Bash", "codex exec --json | tee output.json")


class TestHookOutputContract:
    """Block output must be valid JSON with the required fields."""

    def test_block_is_valid_json(self):
        _, out = run_hook("Bash", 'claude -p "test"')
        data = json.loads(out)
        assert isinstance(data, dict)

    def test_block_uses_hookspecificoutput_envelope(self):
        """OI-1643 regression guard: PreToolUse must use hookSpecificOutput.
        permissionDecision, not the deprecated flat {"decision":"block"} form
        (that form is the PostToolUse/Stop/UserPromptSubmit contract and is
        silently ignored for PreToolUse — the bug this fix closes).
        """
        _, out = run_hook("Bash", 'claude -p "test"')
        data = json.loads(out)
        assert "decision" not in data, "deprecated flat form must not reappear"
        hso = data["hookSpecificOutput"]
        assert hso["hookEventName"] == "PreToolUse"
        assert hso["permissionDecision"] == "deny"
        assert hso["permissionDecisionReason"]

    def test_block_has_decision_block(self):
        data = assert_blocked("Bash", 'claude -p "test"')
        assert data["decision"] == "block"

    def test_block_has_reason_field(self):
        data = assert_blocked("Bash", 'claude -p "test"')
        assert "reason" in data
        assert len(data["reason"]) > 10

    def test_reason_mentions_subprocess_dispatch(self):
        data = assert_blocked("Bash", 'claude -p "test"')
        assert "subprocess_dispatch" in data["reason"]

    def test_reason_mentions_receipt(self):
        data = assert_blocked("Bash", 'claude --dangerously-skip-permissions')
        assert "receipt" in data["reason"].lower()

    def test_block_kimi_has_receipt_in_reason(self):
        data = assert_blocked("Bash", 'kimi --print "task"')
        assert "receipt" in data["reason"].lower()

    def test_block_codex_has_receipt_in_reason(self):
        data = assert_blocked("Bash", "codex exec --json")
        assert "receipt" in data["reason"].lower()

    def test_allow_produces_no_stdout(self):
        _, out = run_hook("Bash", "claude --version")
        assert out.strip() == ""

    def test_exit_code_always_zero_on_block(self):
        rc, _ = run_hook("Bash", 'claude -p "task"')
        assert rc == 0

    def test_exit_code_always_zero_on_allow(self):
        rc, _ = run_hook("Bash", "claude --version")
        assert rc == 0


class TestHookSyntaxAndExistence:
    """Static checks on the hook files."""

    def test_hook_script_exists(self):
        assert HOOK_SCRIPT.exists(), f"Hook script missing: {HOOK_SCRIPT}"

    def test_detector_module_exists(self):
        assert DETECTOR_MODULE.exists(), f"Detector module missing: {DETECTOR_MODULE}"

    def test_hook_script_bash_syntax(self):
        result = subprocess.run(
            ["bash", "-n", str(HOOK_SCRIPT)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"bash -n failed:\n{result.stderr}"
        )

    def test_detector_python_syntax(self):
        result = subprocess.run(
            [sys.executable, "-m", "py_compile", str(DETECTOR_MODULE)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"Python syntax check failed:\n{result.stderr}"
        )


# ── HB-5f: VNX_GUARD_FAIL_CLOSED=1 (codex hook adapter) ──────────────────────

def _guard_copy(tmp_path: Path, detector_body: str | None) -> Path:
    """The guard in tmp_path beside a detector with ``detector_body``, or no detector."""
    guard = tmp_path / HOOK_SCRIPT.name
    guard.write_bytes(HOOK_SCRIPT.read_bytes())
    if detector_body is not None:
        (tmp_path / DETECTOR_MODULE.name).write_text(detector_body, encoding="utf-8")
    return guard


def _no_jq_path(tmp_path: Path) -> str:
    """A PATH holding only bash, cat, dirname and python3: no jq."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("bash", "cat", "dirname"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    (bin_dir / "python3").symlink_to(sys.executable)
    return str(bin_dir)


def _run_guard(guard: Path, command: str, flag: bool, path: str | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "VNX_GUARD_FAIL_CLOSED"}
    if flag:
        env["VNX_GUARD_FAIL_CLOSED"] = "1"
    if path is not None:
        env["PATH"] = path
    return subprocess.run([shutil.which("bash"), str(guard)], input=make_payload("Bash", command),
                          capture_output=True, text=True, timeout=15, env=env)


BROKEN_DETECTORS = {
    "missing": None,
    "raises": "raise RuntimeError('detector crashed')\n",
    "garbage": "print('maybe')\n",
}


@pytest.mark.parametrize("kind", sorted(BROKEN_DETECTORS))
def test_fail_closed_broken_detector_exits_non_zero(tmp_path, kind):
    done = _run_guard(_guard_copy(tmp_path, BROKEN_DETECTORS[kind]), "ls", flag=True)
    assert done.returncode != 0 and done.stdout == ""
    assert "spawn" in done.stderr


@pytest.mark.parametrize("kind", ["missing", "garbage"])
def test_without_flag_broken_detector_still_allows_silently(tmp_path, kind):
    done = _run_guard(_guard_copy(tmp_path, BROKEN_DETECTORS[kind]), "ls", flag=False)
    assert (done.returncode, done.stdout) == (0, "")


def test_without_flag_raising_detector_still_exits_zero_silently(tmp_path):
    # A raising Python detector prints a traceback; without the flag the guard stays exit 0, empty stdout.
    done = _run_guard(_guard_copy(tmp_path, BROKEN_DETECTORS["raises"]), "ls", flag=False)
    assert (done.returncode, done.stdout) == (0, "")


def test_fail_closed_without_jq_still_denies_raw_claude(tmp_path):
    guard = _guard_copy(tmp_path, DETECTOR_MODULE.read_text(encoding="utf-8"))
    done = _run_guard(guard, "claude -p hi", flag=True, path=_no_jq_path(tmp_path))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_without_flag_and_without_jq_the_fast_path_is_unchanged(tmp_path):
    guard = _guard_copy(tmp_path, DETECTOR_MODULE.read_text(encoding="utf-8"))
    done = _run_guard(guard, "claude -p hi", flag=False, path=_no_jq_path(tmp_path))
    assert (done.returncode, done.stdout) == (0, "")


@pytest.mark.parametrize("flag", [True, False])
def test_raw_claude_is_denied_in_both_modes(flag):
    done = _run_guard(HOOK_SCRIPT, "claude -p hi", flag=flag)
    assert done.returncode == 0
    assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_fail_closed_working_detector_still_allows_a_clean_command():
    done = _run_guard(HOOK_SCRIPT, "ls -la", flag=True)
    assert (done.returncode, done.stdout) == (0, "")
