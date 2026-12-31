"""Run a track's ``check: `<command>` [expect: <text>]`` lines on current main (CG-2). Not a sandbox."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import signal
import subprocess
import tempfile
import time
from functools import partial
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import config_registry
import gate_worktree
import gh_start
import secret_patterns
from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS, scrub_env

TIMEOUT_KEY = "VNX_CLOSEOUT_COMMAND_TIMEOUT"
_MAX_TIMEOUT = 7200
_LINE = re.compile(r"^check:\s*`(.*?)`(?:\s+expect:\s*(\S.*?))?\s*$")
_PROGRAMS = ("python3", "pytest", "git", "gh", "./bin/vnx", "bash")
_ENV_KEPT = ("PATH", "HOME", "LANG", "TMPDIR", "VNX_DATA_HOME", "VNX_DATA_DIR", "VNX_DATA_DIR_EXPLICIT")


def parse_checks(goal_state: Optional[str]) -> List[Tuple[str, Optional[str], bool]]:
    """``(command, expect, well_formed)`` per line that starts with ``check:``."""
    lines = [line for line in (goal_state or "").splitlines() if line.startswith("check:")]
    return [(m[1], m[2], True) if (m := _LINE.match(line)) else (line, None, False) for line in lines]


def refusal(command: str, worktree: Path) -> Optional[str]:
    """Why ``command`` may not run; None when it may."""
    if "`" in command or "$(" in command:
        return "command substitution is not allowed"
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.commenters = ""
        if any(token and set(token) <= set("();<>|&") and set(token) & set(";<>|&") for token in lexer):
            return "a pipe, redirect, ';' or '&&' is not allowed"
        argv = shlex.split(command)
    except ValueError as exc:
        return f"cannot be parsed: {exc}"
    if not argv or argv[0] not in _PROGRAMS:
        return f"program is not on the allowlist {', '.join(_PROGRAMS)}"
    if argv[0] == "bash":
        script = (worktree / argv[1]).resolve() if len(argv) > 1 and argv[1][:1] != "-" else None
        if script is None or worktree.resolve() not in script.parents or not script.is_file():
            return "bash needs a script file inside the worktree as its first argument"
    return None


def run_command(command: str, expect: Optional[str], worktree: Path, project_id: str, timeout: float) -> Dict[str, Any]:
    """One finding: status, command, exit code, duration and the masked tail of the output."""
    result: Dict[str, Any] = {"status": "fail", "command": secret_patterns.mask(command),
                              "exit_code": None, "duration_s": 0.0, "output": []}
    if reason := refusal(command, worktree):
        return {**result, "detail": f"refused: {reason}: {result['command']}"}
    env = {k: v for k, v in os.environ.items() if k in _ENV_KEPT}
    env = scrub_env({**env, "VNX_HOME": str(worktree), "VNX_PROJECT_ID": project_id}, DEFAULT_SCRUB_KEY_PATTERNS)
    started = time.monotonic()
    # Files, not pipes: a child that outlives the command cannot keep the read open.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            argv = shlex.split(command)
            start = partial(gh_start.run, runner=subprocess.Popen) if argv[0] == "gh" else subprocess.Popen
            proc = start(argv, cwd=str(worktree), env=env,
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        except OSError as exc:
            return {**result, "detail": f"could not start: {exc}: {result['command']}"}
        try:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=timeout)
            timed_out = proc.returncode is None
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):  # the group is already gone
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        stdout, stderr = ((f.seek(0), f.read().decode("utf-8", errors="replace"))[1] for f in (out, err))
    result.update(duration_s=round(time.monotonic() - started, 2), exit_code=proc.returncode,
                  output=secret_patterns.mask(f"{stdout}\n{stderr}".strip()).splitlines()[-20:])
    if timed_out:
        why = f"timeout after {timeout:g} s, process group stopped"
    elif proc.returncode != 0:
        why = f"exit code {proc.returncode}"
    elif expect is not None and expect not in stdout:
        why = f"expected text not in stdout: {secret_patterns.mask(expect)}"
    else:
        result["status"], why = "pass", "exit code 0"
    return {**result, "detail": f"{why}: {result['command']}"}


def _finding(status: str, ref: str, detail: str) -> Dict[str, str]:
    return {"status": status, "id": ref, "detail": detail}


def _run_in_worktree(checks: list, project_id: str, track_id: str, timeout: int, repo_root: Path) -> List[Dict[str, Any]]:
    worktree = gate_worktree.create_gate_worktree(branch="main", gate="closeout", identifier=track_id, project_root=repo_root)
    findings: List[Dict[str, Any]] = []
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(worktree), check=True,
                             capture_output=True, text=True, timeout=30).stdout.strip()
        for number, (command, expect, well_formed) in enumerate(checks, 1):
            finding = (run_command(command, expect, worktree, project_id, timeout) if well_formed
                       else _finding("fail", "", f"malformed line: {secret_patterns.mask(command)}"))
            finding.update(id=f"check-{number}", sha=sha)
            finding["detail"] += f" (main {sha[:10]})"
            findings.append(finding)
    finally:
        gate_worktree.remove_gate_worktree(worktree, project_root=repo_root)
    if worktree.exists():
        findings.append(_finding("unmeasured", "worktree", f"could not be removed: {worktree}"))
    return findings


def done_when_findings(goal_state: Optional[str], *, run: bool, project_id: str, track_id: str,
                       state_dir: Path, repo_root: Path) -> List[Dict[str, Any]]:
    """The findings of the ``done_when`` check. Nothing starts unless ``run`` is True."""
    checks = parse_checks(goal_state)
    if not checks:
        return [_finding("unmeasured", "-", "the track declares no check: command")]
    if run is not True:
        return [_finding("unmeasured", f"check-{n}", f"not run (needs --run-commands): {secret_patterns.mask(command)}")
                for n, (command, _, _) in enumerate(checks, 1)]
    try:
        timeout = int(str(config_registry.get_for_project(TIMEOUT_KEY, project_id, state_dir)))
        if timeout > _MAX_TIMEOUT:
            raise ValueError(f"{TIMEOUT_KEY} must be at most {_MAX_TIMEOUT}; got {timeout}")
        return _run_in_worktree(checks, project_id, track_id, timeout, repo_root)
    except (subprocess.SubprocessError, OSError, ValueError, RuntimeError) as exc:  # includes GateWorktreeError
        return [_finding("unmeasured", "-", secret_patterns.mask(f"commands could not be run: {exc}"))]
