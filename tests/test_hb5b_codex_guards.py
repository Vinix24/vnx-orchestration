"""HB-5b: the codex hook adapter and its generated registration."""
import hashlib
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOKS, SETTINGS = ROOT / "scripts" / "hooks", ROOT / ".claude" / "settings.json"
sys.path[:0] = [str(ROOT / "scripts" / "lib" / "adapters"), str(ROOT / "scripts" / "lib")]
installer = importlib.import_module("codex_hooks_install")


def adapt(guard, tool, tool_input, tmp_path, digest=None, **env):
    env = {**os.environ, "VNX_DATA_DIR": str(tmp_path / "d"), "VNX_STATE_DIR": str(tmp_path / "s"), **env}
    digest = digest or hashlib.sha256(guard.read_bytes()).hexdigest()
    event = {"tool_name": tool, "tool_input": tool_input, "cwd": str(ROOT)} if tool else {}
    done = subprocess.run([sys.executable, str(HOOKS / "codex_hook_adapter.py"), "--sha256", digest, "--timeout",
                           "3", str(guard)], input=json.dumps(event), capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else None


def test_each_guard_refusal_is_codex_deny_and_allow_is_empty(tmp_path):
    raw = adapt(HOOKS / "pretooluse_block_raw_claude_spawn.sh", "Bash", {"command": "claude -p hi"}, tmp_path)
    assert raw["permissionDecision"] == "deny" and raw["permissionDecisionReason"].startswith(
        "[vnx-guard pretooluse_block_raw_claude_spawn.sh] ")
    assert adapt(HOOKS / "pretooluse_block_subagent.sh", "spawn_agent", {}, tmp_path)["permissionDecision"] == "deny"
    patch = "*** Begin Patch\n*** Add File: outside.txt\n+probe\n*** End Patch\n"
    scope = adapt(HOOKS / "pretooluse_worker_scope_enforce.sh", "apply_patch", {"command": patch}, tmp_path,
                  VNX_ENFORCE_WORKER_PERMISSIONS="1", VNX_DISPATCH_PATHS='["claudedocs"]')
    assert scope["permissionDecision"] == "deny" and "worker-scope" in scope["permissionDecisionReason"]
    assert adapt(HOOKS / "pretooluse_block_raw_claude_spawn.sh", "Bash", {"command": "ls"}, tmp_path) is None


@pytest.mark.parametrize("body,tool,digest,expected", [
    ("exit 3", "Bash", None, "guard exited 3"), ("echo garbage", "Bash", None, "unparseable"),
    ("sleep 9", "Bash", None, "timed out"), ("echo '{\"decision\":\"block\"}'", "Bash", None, "unparseable"),
    ("exit 0", None, None, "not translatable"), ("exit 0", "Bash", "0" * 64, "registered digest")])
def test_broken_guard_or_input_is_deny(tmp_path, body, tool, digest, expected):
    guard = tmp_path / "g.sh"
    guard.write_text(f"cat >/dev/null\n{body}\n", encoding="utf-8")
    out = adapt(guard, tool, {"command": "ls"}, tmp_path, digest)
    assert out["permissionDecision"] == "deny" and expected in out["permissionDecisionReason"]


def test_install_keeps_unrelated_entries_is_idempotent_and_has_parity(tmp_path):
    hooks_json = tmp_path / "hooks.json"
    own = {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-own-hook"}]}
    hooks_json.write_text(json.dumps({"hooks": {"PreToolUse": [own], "Stop": [own]}}, indent=2) + "\n")
    assert installer.check(SETTINGS, hooks_json) is not None and installer.install(SETTINGS, hooks_json)
    doc = json.loads(hooks_json.read_text())
    assert doc["hooks"]["Stop"] == [own] and doc["hooks"]["PreToolUse"][0] == own
    commands = sorted(e["hooks"][0]["command"].rsplit("/", 1)[1] for e in doc["hooks"]["PreToolUse"][1:])
    assert commands == sorted(importlib.import_module("codex_t0_activation").GUARDS)  # one entry per guard
    before = hooks_json.read_bytes()
    assert installer.install(SETTINGS, hooks_json) is False and hooks_json.read_bytes() == before
    assert installer.check(SETTINGS, hooks_json) is None


def test_check_fails_on_missing_entry_and_install_refuses_corrupt_file(tmp_path):
    hooks_json, settings = tmp_path / "hooks.json", tmp_path / "settings.json"
    claude, _ = json.loads(SETTINGS.read_text()), installer.install(SETTINGS, hooks_json)
    claude["hooks"]["PreToolUse"].append({"hooks": [{"command": "bash scripts/hooks/pretooluse_block_subagent.sh"}]})
    settings.write_text(json.dumps(claude))
    assert "differ" in installer.check(settings, hooks_json)
    hooks_json.write_text("[1]")
    with pytest.raises(ValueError):
        installer.install(SETTINGS, hooks_json)
    assert hooks_json.read_text() == "[1]"
