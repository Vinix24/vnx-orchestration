#!/usr/bin/env python3
"""Codex PreToolUse hook -> one Claude guard script -> codex decision (HB-5b, HB-5e).

Registered in ``~/.codex/hooks.json`` (HB-5d). Translates the codex hook input (stdin) to the Claude guard
input, runs the guard, answers in codex ``hookSpecificOutput`` form. codex-cli 0.177.0 rejects
``permissionDecision: allow`` ("unsupported"), so allow is empty stdout. A guard that errors, times
out, prints unparseable output or no longer matches its registered digest is a deny with the reason.
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Optional

SHELL_TOOLS = {"Bash", "shell", "local_shell", "exec_command", "unified_exec"}
AGENT_TOOLS = {"Agent", "Task"}
# Set for every guard run: a wrapper that masks a failed core as exit 0 for Claude exits non-zero under it.
FAIL_CLOSED_FLAG = "VNX_GUARD_FAIL_CLOSED"
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
SHELL_C_FLAG = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.M)


def _shell_script(argv: list[str]) -> Optional[str]:
    """The script of a ``<shell> ... -c <script>`` argv list, ``None`` for any other list (OI-3388).

    ``ValueError`` when the shell has a ``c`` flag group but no script after it: untranslatable.
    """
    if os.path.basename(argv[0]) not in SHELLS:
        return None
    flag = next((i for i, part in enumerate(argv[1:], 1) if SHELL_C_FLAG.match(part)), None)
    if flag is None:
        return None
    if flag + 1 >= len(argv):
        raise ValueError(f"{argv[0]} {argv[flag]} has no script after it")
    return argv[flag + 1]


def _is_agent_spawn(name: str) -> bool:
    """Whether a codex tool name starts a sub-agent, which Claude's guards know as ``Agent`` (OI-3399).

    codex-cli 0.177.0 records ``spawn_agent`` under namespace ``collaboration`` or ``multi_agent_v1``
    (``features.multi_agent_v2.tool_namespace`` makes it configurable) and tells the model to call
    ``functions.collaboration.spawn_agent``; whether a hook sees that dotted, concatenated or bare is
    unmeasured, so every name ending in ``spawn_agent`` counts. ``send_message``, ``followup_task``,
    ``wait_agent``, ``interrupt_agent`` and ``list_agents`` address an agent that already exists and stay untranslated.
    """
    return name in AGENT_TOOLS or name.endswith("spawn_agent")


def _texts(tool_input: object) -> list[str]:
    """The command texts; codex ``exec_command`` sends ``cmd``, ``shell`` sends ``command``, ``apply_patch`` ``input``.

    A shell ``-c`` argv list yields the script it runs, then the joined argv, so a guard sees both forms.
    """
    value = tool_input
    if isinstance(tool_input, dict):
        value = next((tool_input[key] for key in ("command", "cmd", "input") if key in tool_input), None)
    if isinstance(value, list) and value and all(isinstance(part, str) for part in value):
        script = _shell_script(value)
        return ([] if script is None else [script]) + [shlex.join(value)]
    return [value] if isinstance(value, str) and value else []


def claude_payloads(event: object) -> list[dict]:
    """The Claude guard inputs for one codex event; ``ValueError`` when it cannot be translated."""
    if not isinstance(event, dict) or not isinstance(event.get("tool_name"), str) or not event["tool_name"]:
        raise ValueError("no tool_name")
    name, tool_input = event["tool_name"], event.get("tool_input")
    base = {key: event[key] for key in ("session_id", "cwd", "transcript_path") if key in event}
    texts = _texts(tool_input)
    writes = [{**base, "tool_name": "Write", "tool_input": {"file_path": (a or b).strip()}}
              for a, b in PATCH_FILE.findall(texts[-1] if texts else "")]
    if name == "apply_patch":
        if not writes:
            raise ValueError("apply_patch input names no file")
        return writes
    if name in SHELL_TOOLS:
        if not texts:
            raise ValueError(f"{name} input has no command")
        return [{**base, "tool_name": "Bash", "tool_input": {"command": text}} for text in texts] + writes
    translated = "Agent" if _is_agent_spawn(name) else name
    return [{**base, "tool_name": translated, "tool_input": tool_input if isinstance(tool_input, dict) else {}}]


def run_guard(guard: Path, payload: dict, timeout: float) -> Optional[str]:
    """``None`` when the guard allows, else the deny reason; every guard failure is a reason."""
    try:
        done = subprocess.run(["bash", str(guard)], input=json.dumps(payload), capture_output=True,
                              text=True, timeout=timeout, env={**os.environ, FAIL_CLOSED_FLAG: "1"})
    except (OSError, subprocess.SubprocessError) as exc:
        return f"guard did not run (timed out or failed to start): {exc}"
    if done.returncode != 0:
        return f"guard exited {done.returncode}: {done.stderr.strip()[-200:]}"
    out = done.stdout.strip()
    if not out:
        return None
    try:
        specific = json.loads(out)["hookSpecificOutput"]
        decision = specific["permissionDecision"]
    except (ValueError, KeyError, TypeError):
        return f"guard printed unparseable output: {out[:200]!r}"
    if decision in ("allow", "deny"):
        return None if decision == "allow" else str(specific.get("permissionDecisionReason") or "denied")
    return f"guard returned unsupported decision {decision!r}"


def decide(guard: Path, digest: str, timeout: float, stdin_text: str) -> Optional[str]:
    try:
        if hashlib.sha256(guard.read_bytes()).hexdigest() != digest:
            return "guard differs from the registered digest; rerun codex_hooks_install.py install"
        payloads = claude_payloads(json.loads(stdin_text))
    except OSError as exc:
        return f"guard unreadable: {exc}"
    except ValueError as exc:
        return f"codex hook input not translatable: {exc}"
    return next((reason for p in payloads if (reason := run_guard(guard, p, timeout)) is not None), None)


class _ArgumentError(Exception):
    """An adapter argument error; argparse would exit 2 with empty stdout, which codex reads as allow."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise _ArgumentError(message)


def _deny(guard_name: str, reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": f"[vnx-guard {guard_name}] {reason}"}}))


def main(argv: Optional[list[str]] = None) -> int:
    parser = _Parser(description="Run a Claude PreToolUse guard for codex (HB-5b).")
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("guard", type=Path)
    try:
        args = parser.parse_args(argv)
    except _ArgumentError as exc:
        _deny("adapter", f"adapter argument error: {exc}")
        return 0
    try:
        reason = decide(args.guard, args.sha256, args.timeout, sys.stdin.read())
    except Exception as exc:  # vnx-silent-except: not silent, any crash becomes the deny below
        reason = f"adapter error: {type(exc).__name__}: {exc}"
    if reason is not None:
        _deny(args.guard.name, reason)
    return 0

if __name__ == "__main__":
    sys.exit(main())
