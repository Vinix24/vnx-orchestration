"""claude_sandbox.py — the Claude Code sandbox block of every claude spawn (ADR-100 decisions 1 and 6).

One function, :func:`build_sandbox`, returns the ``sandbox`` settings block and the matching
``--disallowedTools`` deny rules for a dispatch. :func:`apply_to_argv` merges them into the
claude argv so it carries exactly one ``--settings``. A platform without a measured sandbox
refuses with ``lane_unsandboxed``: there is no fallback and no ``warn`` mode.
"""
from __future__ import annotations

import fnmatch
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS

REASON_UNSANDBOXED = "lane_unsandboxed"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_FIXED_ENV_DENY = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "ANTHROPIC_API_KEY",
                   "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ZAI_API_KEY", "GLM_API_KEY",
                   "VNX_APP_PRIVATE_KEY", "VNX_APP_PRIVATE_KEY_PATH", "GITHUB_APP_PRIVATE_KEY")


class LaneUnsandboxed(RuntimeError):
    """The sandbox cannot be guaranteed for this spawn; ``reason`` is ``lane_unsandboxed``."""

    reason = REASON_UNSANDBOXED


@dataclass(frozen=True)
class Sandbox:
    settings: Dict[str, Any]
    deny_rules: List[str]


def _probe_sandbox() -> bool:
    """True on macOS with ``sandbox-exec`` present (the only measured platform)."""
    return sys.platform == "darwin" and os.path.exists(SANDBOX_EXEC)


def preflight() -> None:
    if not _probe_sandbox():
        raise LaneUnsandboxed(
            f"{REASON_UNSANDBOXED}: needs macOS and {SANDBOX_EXEC}; platform={sys.platform}")


def deny_read_paths(home: Optional[Path] = None) -> List[str]:
    home = Path(home) if home else Path.home()
    # Every Claude config location in the home directory (accounts via the glob). ~/.claude.json
    # is named so it is denied before it exists too (a first login during the run).
    paths = [home / ".codex", home / ".config" / "gh", home / ".ssh", home / ".claude",
             home / ".claude.json", *home.glob(".claude*"), home / ".vnx-data", home / "Library" / "Keychains"]
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg:
        paths.append(Path(cfg).expanduser())
    return sorted({str(p) for p in paths})


def _env_deny_names() -> List[str]:
    names = set(_FIXED_ENV_DENY)
    names.update(k for k in os.environ
                 if any(fnmatch.fnmatchcase(k, p) for p in DEFAULT_SCRUB_KEY_PATTERNS))
    return sorted(names)


def _git_common_dir(wt: Path) -> Optional[str]:
    """The git common dir of a worktree, read from ``.git`` and ``commondir`` (what
    ``git rev-parse --git-common-dir`` reads), without a subprocess."""
    try:
        dot_git = wt / ".git"
        if dot_git.is_dir():
            return str(dot_git.resolve())
        text = dot_git.read_text(encoding="utf-8").strip()
        if not text.startswith("gitdir:"):
            return None
        gitdir = (wt / text[len("gitdir:"):].strip()).resolve()
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
        return str(common) if common.is_dir() else None
    except OSError:  # vnx-silent-except: no common dir means no extra write grant, the narrower sandbox
        return None


def _tmp_dir(dispatch_id: str, project_id: Optional[str] = None) -> Optional[str]:
    import worktree_location
    from project_scope import resolve_stamp_project_id

    if not worktree_location._read_key(worktree_location.DISPATCH_TMP_ROOT_KEY):
        return None
    if project_id is None:
        project_id = resolve_stamp_project_id()
    tmp = worktree_location.dispatch_tmp_dir(project_id, dispatch_id)
    return str(tmp.resolve()) if tmp else None


def build_sandbox(cwd: Optional[Path], dispatch_id: str, *, home: Optional[Path] = None,
                  project_id: Optional[str] = None, allow_write: Optional[Sequence[Path]] = None) -> Sandbox:
    """The sandbox block and deny rules of one dispatch; raises :class:`LaneUnsandboxed`.

    ``allow_write`` (a panel seat) is the whole write boundary: exactly those resolved paths, no cwd,
    no git common dir, no tmp dir. ``None`` keeps the builder boundary."""
    preflight()
    if allow_write is not None:
        if not allow_write:
            raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: allow_write is empty")
        writable = [str(Path(p).resolve()) for p in allow_write]
    else:
        wt = Path(cwd).resolve() if cwd else Path.cwd().resolve()
        try:
            tmp = _tmp_dir(dispatch_id, project_id)
        except Exception as exc:  # an unreadable location is a refusal, never an open write boundary
            raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: tmp location unresolved: {exc}") from exc
        writable = [str(wt)] + [p for p in (_git_common_dir(wt), tmp) if p]
    denied = deny_read_paths(home)
    settings = {"sandbox": {
        "enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
        "credentials": {"mode": "deny", "envVars": [{"name": name, "mode": "deny"} for name in _env_deny_names()]},
        "filesystem": {"denyRead": denied, "allowWrite": sorted(set(writable))},
        "network": {"allowedDomains": []},
    }}
    # Exact path and descendants: covers a file (~/.claude.json) and a path not created yet.
    # Claude Code reads one leading slash as project-relative; an absolute path needs two. Edit rules
    # cover every file-editing tool, Write(...) rules are ignored (OI-3146).
    rules = [f"{tool}(/{p}{suffix})" for p in denied for tool in ("Read", "Edit")
             for suffix in ("", "/**")]
    return Sandbox(settings=settings, deny_rules=rules)


def _parse_settings(value: str) -> Dict[str, Any]:
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: --settings is not JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: --settings is not a JSON object")
    return parsed


def apply_to_argv(extra_cli_args: Optional[Sequence[str]], sandbox: Sandbox) -> List[str]:
    """``extra_cli_args`` with every ``--settings`` (both forms) merged into one, sandbox block last."""
    rest: List[str] = []
    merged: Dict[str, Any] = {}
    args = list(extra_cli_args or [])
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--settings":
            if i + 1 >= len(args):
                raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: --settings has no value")
            merged.update(_parse_settings(args[i + 1]))
            i += 2
        elif a.startswith("--settings="):
            merged.update(_parse_settings(a[len("--settings="):]))
            i += 1
        else:
            rest.append(a)
            i += 1
    merged.update(sandbox.settings)
    return rest + ["--settings", json.dumps(merged, sort_keys=True)]


def deny_args(sandbox: Sandbox) -> List[str]:
    """The trailing ``--disallowedTools`` flag (variadic, so it must come after the prompt)."""
    return ["--disallowedTools", ",".join(sandbox.deny_rules)]
