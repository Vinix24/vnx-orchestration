"""claude_sandbox.py — the Claude Code sandbox block of every claude spawn (ADR-100 decisions 1 and 6).

One function, :func:`build_sandbox`, returns the ``sandbox`` settings block and the matching
``--disallowedTools`` deny rules for a dispatch. :func:`apply_to_argv` merges them into the
claude argv so it carries exactly one ``--settings``. A platform without a measured sandbox
refuses with ``lane_unsandboxed``: there is no fallback and no ``warn`` mode. The settings also hold
the spawn guard, from this fabric and not from the worktree; a guard that does not work refuses with
``builder_guard_missing``.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

from env_scrub_patterns import DEFAULT_SCRUB_KEY_PATTERNS
from load_deepseek_key import provider_env_file_path
from review_read_deny import private_deny, read_deny

REASON_UNSANDBOXED = "lane_unsandboxed"
REASON_GUARD_MISSING = "builder_guard_missing"
GUARD_SCRIPT, GUARD_DETECTOR = "pretooluse_block_raw_claude_spawn.sh", "pretooluse_spawn_detector.py"
GUARD_HOOK_TIMEOUT = 5  # seconds, as in .claude/settings.json
GUARD_CHECK_LIMIT = 10  # seconds for each command of the check before a start
_GUARD_CHECKS = (("codex exec vnx-guard-check", "deny"), ("git status", None))  # a Bash command and the answer it needs
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SEAT_READ_TOOLS = ("Read", "Grep", "Glob")
DATA_VOLUME = "/System/Volumes/Data"  # macOS: ``/<path>`` and this prefix plus ``/<path>`` are one folder
_RULE_SYNTAX = re.compile(r"[][(),*?\\\x00-\x1f]")  # a pattern or separator in a rule, a plain character in a file name
# The HOME-relative deny rules; the seat's boundary digest (ADR-100 A8) hashes these, not the paths.
HOME_DENY_RELS = (".codex", ".config/gh", ".ssh", ".claude", ".claude.json", ".vnx-data", "Library/Keychains",
                  "Library/Messages", "Library/Mail")
_FIXED_ENV_DENY = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "ANTHROPIC_API_KEY",
                   "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ZAI_API_KEY", "GLM_API_KEY",
                   "VNX_APP_PRIVATE_KEY", "VNX_APP_PRIVATE_KEY_PATH", "GITHUB_APP_PRIVATE_KEY",
                   "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


class LaneUnsandboxed(RuntimeError):
    """The sandbox cannot be guaranteed for this spawn; ``reason`` is ``lane_unsandboxed``."""

    reason = REASON_UNSANDBOXED


class BuilderGuardMissing(LaneUnsandboxed):
    """The spawn guard of the lane is not there or does not work; ``reason`` is ``builder_guard_missing``."""

    reason = REASON_GUARD_MISSING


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


def _guard_path(name: str) -> Path:
    """A guard file of the fabric this process runs from, never of the worktree: a builder can change that one."""
    return Path(__file__).resolve().parents[1] / "hooks" / name


def _guard_command() -> str:
    """The hook command. Claude Code reads only exit 2 as a refusal, so every other failure becomes 2."""
    return f"VNX_GUARD_FAIL_CLOSED=1 bash {shlex.quote(str(_guard_path(GUARD_SCRIPT)))} || exit 2"


def _guard_answer(bash_command: str) -> Optional[str]:
    """What the hook command decides on ``bash_command``: ``None`` for no objection, else its ``permissionDecision``.

    The detector logs a refusal in the data dir; a scratch one keeps the check out of the real log."""
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": bash_command}}
    with tempfile.TemporaryDirectory(prefix="vnx-guard-check-") as scratch:
        done = subprocess.run(["/bin/sh", "-c", _guard_command()], input=json.dumps(payload), text=True,
                              capture_output=True, timeout=GUARD_CHECK_LIMIT,
                              env={**os.environ, "VNX_DATA_DIR": scratch, "VNX_DATA_DIR_EXPLICIT": "1"})
    if done.returncode != 0:
        raise ValueError(f"exit {done.returncode}: {done.stderr.strip()[-200:]}")
    return json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] if done.stdout.strip() else None


def _check_guard() -> None:
    """Raise :class:`BuilderGuardMissing` unless the guard is readable, refuses a spawn and allows a harmless command."""
    for path in (_guard_path(GUARD_SCRIPT), _guard_path(GUARD_DETECTOR)):
        try:
            with open(path, "rb"):
                pass
        except OSError as exc:
            raise BuilderGuardMissing(f"{REASON_GUARD_MISSING}: cannot read {path}: {exc}") from exc
    for bash_command, needed in _GUARD_CHECKS:
        try:
            answer = _guard_answer(bash_command)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            raise BuilderGuardMissing(f"{REASON_GUARD_MISSING}: no answer on {bash_command!r}: {exc}") from exc
        if answer != needed:
            raise BuilderGuardMissing(
                f"{REASON_GUARD_MISSING}: the guard answers {answer!r} on {bash_command!r}, needed {needed!r}")


def _entries_except(directory: Path, keep: Set[Path], unlisted_ok: bool = False) -> List[Path]:
    """Every entry of ``directory`` except ``keep``; a directory holding a kept file is walked. ``unlisted_ok``: an unlistable one is denied whole."""
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:  # an unlisted secret directory is a refusal, never an empty deny list
        if unlisted_ok:
            return [directory]
        raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: cannot list {directory}: {exc}") from exc
    found: List[Path] = []
    for entry in entries:
        if any(entry in k.parents for k in keep):
            found += _entries_except(entry, keep, unlisted_ok)
        elif entry not in keep:
            found.append(entry)
    return found


def _names_list_paths(home: Path) -> Set[Path]:
    """The private-names list, also when absent: its default place and the override, each as written and by its real path."""
    override = os.environ.get("VNX_PRIVATE_NAMES_FILE")
    named = {home / ".config" / "vnx" / "private-names.txt"}
    if override:
        named.add(Path(os.path.abspath(os.path.expanduser(override))))
    return named | {Path(os.path.realpath(path)) for path in named}


def _vnx_secret_paths(home: Path, unlisted_ok: bool = False) -> Set[str]:
    """The secret files of ``~/.config/vnx`` and the provider env file, each also symlink-resolved.

    The directory itself stays open: the commit check of a builder (``scripts/ci/private_names.py``) reads its list there."""
    config = home / ".config" / "vnx"
    keep = _names_list_paths(home)
    listed = {str(p) for entry in _entries_except(config, keep, unlisted_ok)
              for p in (entry, Path(os.path.realpath(entry))) if p not in keep}
    # Named too, so they are denied before they exist; these win over the names-list exception.
    for p in (config / "provider-usage.env", provider_env_file_path()):
        listed.update((os.path.abspath(p), os.path.realpath(p)))
    return listed


def _refuse_default_list_in_folder(home: Path, folder: Path) -> None:
    """The commit check of a builder reads the default list; a link into the denied folder would fail there."""
    default = home / ".config" / "vnx" / "private-names.txt"
    if Path(os.path.realpath(default)).is_relative_to(os.path.realpath(folder)):
        raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: private-names.txt links into private-names.d, which a builder may not "
                              "read; make it a plain file or link it to a place outside that folder")


def _name_folder_paths(home: Path) -> Set[str]:
    """The folder with more lists of private names, also when absent, and each entry, as written and by its real path.

    An entry that leads to the default list (or the override) is left out whole, the link too: Claude Code follows a denied
    link and denies its target, and the commit check of a builder reads that list. A link to nothing and a file refuse, as in
    ``publication_names._folder_lists``; with ``VNX_PRIVATE_NAMES_FILE`` set neither reads the folder."""
    folder = home / ".config" / "vnx" / "private-names.d"
    entries: List[Path] = []
    override = os.environ.get("VNX_PRIVATE_NAMES_FILE")
    if not override:
        _refuse_default_list_in_folder(home, folder)
    try:
        entries = list(folder.iterdir())
    except OSError as exc:  # where its links lead is unknown
        absent = isinstance(exc, FileNotFoundError) and not folder.is_symlink()
        if not (absent or (override and isinstance(exc, (FileNotFoundError, NotADirectoryError)))):
            raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: the folder of private-name lists cannot be listed") from exc
    names = _names_list_paths(home)
    denied = {folder, *({Path(os.path.realpath(folder))} - names)}
    for entry in entries:
        real = Path(os.path.realpath(entry))
        if real not in names:
            denied |= {entry, real}
    return {str(p) for p in denied}


def deny_read_paths(home: Optional[Path] = None, *, unlisted_ok: bool = False) -> List[str]:
    """The private paths of a builder and of every review seat of an outside provider: the one list.

    A seat is denied one thing more, see :func:`seat_deny_read_paths`."""
    home = Path(home) if home else Path.home()
    # Every Claude config location in the home directory (accounts via the glob). ~/.claude.json
    # is named so it is denied before it exists too (a first login during the run).
    paths = [*(home / rel for rel in HOME_DENY_RELS), *home.glob(".claude*")]
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg:
        paths.append(Path(cfg).expanduser())
    return sorted({str(p) for p in paths} | _vnx_secret_paths(home, unlisted_ok) | _name_folder_paths(home))


def seat_deny_read_paths(home: Optional[Path] = None, *, unlisted_ok: bool = False) -> List[str]:
    """:func:`deny_read_paths` plus the one thing a builder needs and a seat does not: the private-names list.

    A seat commits nothing, and what it reads goes to its provider."""
    names = _names_list_paths(Path(home) if home else Path.home())
    return sorted({*deny_read_paths(home, unlisted_ok=unlisted_ok), *map(str, names)})


def deny_rule_anchors() -> List[Dict[str, str]]:
    """The paths of :func:`seat_deny_rules` as ``{anchor, rel}`` rules, equal on every HOME and boundary file.

    ``second_spelling`` (macOS only, as the rules) stands for all of them again, spelled the other way."""
    rels = (*HOME_DENY_RELS, ".claude*", ".config/vnx/*", ".config/vnx/private-names.txt",
            ".config/vnx/provider-usage.env")
    return [*({"anchor": "home", "rel": rel} for rel in rels),
            {"anchor": "restricted_roots", "rel": ""}, {"anchor": "project_files", "rel": ""},
            {"anchor": "claude_config_dir", "rel": ""}, {"anchor": "provider_env_file", "rel": ""},
            {"anchor": "private_names_file", "rel": ""},
            {"anchor": "shared_temp", "rel": ""},
            *([{"anchor": "second_spelling", "rel": ""}] if sys.platform == "darwin" else [])]


def shared_temp_dir() -> Path:
    """The real path of ``/tmp/claude-<uid>``: one folder for all Claude sessions of the user.

    Claude Code adds it to the write list of every sandbox, whatever ``allowWrite`` says."""
    return Path(os.path.realpath(f"/tmp/claude-{os.getuid()}"))


def other_session_paths() -> List[str]:
    """What no spawn may write below the shared temp folder: ``s``, the parent of all scratch folders, and every
    ``-`` entry, the task output of one working directory, the own one included.

    A pattern, not a list: it covers a folder made after the start, and a list would travel in the command line of
    every command. The top level stays writable: the shell and Claude Code make their own files there."""
    shared = shared_temp_dir()
    return [str(shared / name) for name in ("-*", "-*/**", "s")]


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
    """The sandbox block, spawn guard and deny rules of one dispatch; raises :class:`LaneUnsandboxed`.

    ``allow_write`` (a panel seat) is the whole write boundary: exactly those resolved paths, no cwd,
    no git common dir, no tmp dir. ``None`` keeps the builder boundary. Claude Code adds the shared temp
    folder to both; ``denyWrite`` takes the folders of other sessions out again (a deny wins)."""
    preflight()
    _check_guard()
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
        "filesystem": {"denyRead": denied, "allowWrite": sorted(set(writable)), "denyWrite": other_session_paths()},
        "network": {"allowedDomains": []},
    }, "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": _guard_command(), "timeout": GUARD_HOOK_TIMEOUT}]}]},
        "disableAllHooks": False}  # the project's own settings file could set it, and that would drop the guard
    # Edit rules cover every file-editing tool, Write(...) rules are ignored (OI-3146).
    # The folders of other sessions get no Read rule. ``_path_rules`` adds ``/**``; the ``*`` stays a ``*``.
    edit_only = _path_rules(("Edit",), [str(shared_temp_dir() / name) for name in ("-*", "s")])
    return Sandbox(settings=settings, deny_rules=_path_rules(("Read", "Edit"), denied) + edit_only)


def path_spellings(path: str) -> List[str]:
    """``path`` first, then the other spelling macOS has for the same place; elsewhere only ``path``.

    ``realpath`` keeps the two apart and a rule is path text, so a rule on one says nothing about the other."""
    if sys.platform != "darwin" or not path.startswith("/"):
        return [path]
    size = len(DATA_VOLUME)
    long = path[:size].lower() == DATA_VOLUME.lower() and path[size:size + 1] in ("", "/")
    short = (path[size:] or "/") if long else path
    return list(dict.fromkeys([path, short, f"{DATA_VOLUME}{short}".rstrip("/")]))


def _path_rules(tools: Sequence[str], paths: Sequence[str]) -> List[str]:
    """Deny rules for ``tools`` on each path in every spelling: the exact path and its descendants.

    That covers a file (~/.claude.json) and a path not created yet. Claude Code reads one leading
    slash as project-relative; an absolute path needs two."""
    spelled = dict.fromkeys(spelling for path in paths for spelling in path_spellings(path))
    return [f"{tool}(/{p}{suffix})" for p in spelled for tool in tools for suffix in ("", "/**")]


def seat_deny_rules(cwd: Path, project_id: Optional[str], home: Optional[Path] = None) -> List[str]:
    """The deny rules of a seat without the sandbox (ADR-100 A3, A8) on its three read tools: the builder's path list, the names list,
    the shared temp folder, the restricted roots and the project files. ``?`` replaces rule syntax: that denies more, never less."""
    listed = seat_deny_read_paths(home)
    private = private_deny(cwd, listed).seat_paths()  # a folder that holds the checkout: the entries beside the way to it
    paths = [*(path for path in listed if path in private), *private, *read_deny(cwd, project_id).seat_paths()]
    return _path_rules(SEAT_READ_TOOLS, list(dict.fromkeys(_RULE_SYNTAX.sub("?", path) for path in paths)))


def _parse_settings(value: str) -> Dict[str, Any]:
    try:
        parsed = json.loads(value)
    except ValueError as exc:
        raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: --settings is not JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: --settings is not a JSON object")
    return parsed


def _merge_settings(merged: Dict[str, Any], new: Dict[str, Any]) -> None:
    """``new`` over ``merged``; only ``hooks`` adds up: the groups of both stay, per event."""
    hooks = dict(merged.get("hooks", {}))
    added = new.get("hooks", {})
    if not isinstance(added, dict) or not all(isinstance(groups, list) for groups in added.values()):
        raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: --settings hooks is not an object of lists")
    for event, groups in added.items():
        hooks[event] = hooks.get(event, []) + groups
    merged.update(new)
    if hooks:
        merged["hooks"] = hooks


def apply_to_argv(extra_cli_args: Optional[Sequence[str]], sandbox: Sandbox) -> List[str]:
    """``extra_cli_args`` with every ``--settings`` (both forms) merged into one: hooks add up, else the lane's block is last."""
    rest: List[str] = []
    merged: Dict[str, Any] = {}
    args = list(extra_cli_args or [])
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--settings":
            if i + 1 >= len(args):
                raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: --settings has no value")
            _merge_settings(merged, _parse_settings(args[i + 1]))
            i += 2
        elif a.startswith("--settings="):
            _merge_settings(merged, _parse_settings(a[len("--settings="):]))
            i += 1
        else:
            rest.append(a)
            i += 1
    _merge_settings(merged, sandbox.settings)
    return rest + ["--settings", json.dumps(merged, sort_keys=True)]


def deny_args(sandbox: Sandbox) -> List[str]:
    """The trailing ``--disallowedTools`` flag (variadic, so it must come after the prompt)."""
    return ["--disallowedTools", ",".join(sandbox.deny_rules)]
