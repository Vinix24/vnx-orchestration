"""harness_config_dir.py — fabric-owned Claude config dir for the harness lanes.

glm-harness and deepseek-harness start a ``claude`` child against a redirected
endpoint (Z.ai via OpenRouter, DeepSeek). Without a ``CLAUDE_CONFIG_DIR`` of its
own the child inherits the operator's (``~/.claude`` or ``~/.claude-account-b``)
and loads the user CLAUDE.md with its imports, the user memory and the personal
skills, all of which then go to the provider.

``ensure_harness_config_dir(lane)`` returns ``<VNX_DATA_DIR>/harness-config/<lane>/``
(mode 0700). The only file the fabric writes there is ``settings.json``, which
carries the destructive Bash ``ask`` rules plus ``cleanupPeriodDays: 365``. The
retention is pinned to a year because the session transcripts under
``<lane>/projects/`` are the only source for the cost backfill (K6); the Claude
Code default of 30 days would start deleting the oldest of them. It FAILS CLOSED
(raises ``HarnessConfigDirError``) rather than falling back to inheritance.

These lanes authenticate with ``ANTHROPIC_AUTH_TOKEN`` / ``ANTHROPIC_API_KEY``,
never the keychain item bound to a config-dir path, so a fresh dir does not
break their login. The ``claude_headless`` subscription lane must NOT use this
helper: its keychain login is bound to its config-dir path.

``plugins`` is a forbidden top-level entry, with one exception: a plain directory whose
entries are all plain files from ``PLUGIN_CACHE_ALLOWLIST``. On 2026-10-18 at 07:58Z,
during a long deepseek_gate run, claude 2.1.302 wrote ``plugins/plugin-catalog-cache.json``
and ``plugins/plugin-directory-cache-v2.json`` into the lane dir although nothing was
installed and ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`` was set; the next spawn then
refused and closed every deepseek and glm seat (OI-2163). Both files are the CLI's own
listing of the official marketplace (install counts, token costs), read only by the
``/plugin`` browser and the org-blocked-plugin lookup. They enable nothing and reach no
session context; a plugin needs ``installed_plugins.json`` or an enabled entry in
settings. No env variable stops the fetch (measured in the 2.1.302 binary), and a CLI
update can start writing more files, so the list stays closed: any other entry under
``plugins/`` keeps the refusal and is named in the message. On 2026-10-27 claude 2.1.311
started writing ``plugins/store/cc-plugin-agents-md_builtin-<hash>.json`` at every session
start (OI-2373); that one subdirectory is allowed when it holds only plain files of that name.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_LIB_DIR = str(Path(__file__).resolve().parents[1])
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

from atomic_io import atomic_write_text
from claude_sandbox import (
    REASON_UNSANDBOXED, SEAT_READ_TOOLS, LaneUnsandboxed, deny_rule_anchors, seat_deny_rules,
)
from worker_permissions import WORKER_CLI_DENIED_TOOLS

logger = logging.getLogger(__name__)

HARNESS_CONFIG_SUBDIR = "harness-config"

# ``claude --bare`` skips CLAUDE.md auto-discovery. Without it the child walks from its
# cwd up to ``/`` and sends every ancestor CLAUDE.md / .claude/rules/*.md (the operator's
# ``$HOME/.claude``) to the provider, whatever CLAUDE_CONFIG_DIR says (measured 2026-10-02,
# claude 2.1.287). Every harness child that talks to a redirected endpoint carries it.
BARE_FLAG = "--bare"
APPEND_SYSTEM_PROMPT_FILE_FLAG = "--append-system-prompt-file"
DISALLOWED_TOOLS_FLAG = "--disallowedTools"
PROJECT_INSTRUCTIONS_FILE = "CLAUDE.md"

# Fabric constant, never copied from ~/.claude/settings.json at runtime.
DESTRUCTIVE_BASH_ASK_RULES: List[str] = [
    "Bash(sudo:*)",
    "Bash(rm -rf:*)",
    "Bash(chown:*)",
    "Bash(dd:*)",
    "Bash(mkfs:*)",
]

# The Claude Code default transcript retention is 30 days; the operator's own
# config dirs carry ``cleanupPeriodDays: 365``. The harness transcripts under
# ``<lane>/projects/`` are the only source for the cost backfill (K6), so the
# lanes must keep them for a year too. Fabric constant, never read from the
# operator's settings at runtime.
HARNESS_TRANSCRIPT_RETENTION_DAYS: int = 365

# Top-level entries that would feed user-level context back into the child.
FORBIDDEN_ENTRIES = (
    "CLAUDE.md",
    "CLAUDE.local.md",
    "skills",
    "agents",
    "commands",
    "hooks",
    "plugins",
)

# The CLI's own plugin listing caches, the only files allowed under ``plugins/``.
PLUGIN_CACHE_ALLOWLIST = (
    "plugin-catalog-cache.json",
    "plugin-directory-cache-v2.json",
)

# The one subdirectory allowed under ``plugins/``, and the file names allowed in it. Since
# claude 2.1.311 every session start writes a usage-row marker there for its built-in
# AGENTS.md plugin (``cc-plugin-agents-md_builtin-<hash>.json``, 92 bytes, nothing enabled).
PLUGIN_STORE_DIR = "store"
PLUGIN_STORE_PATTERN = "cc-plugin-*_builtin-*.json"

# Env pair that every harness spawn overlays last.
AUTO_MEMORY_OFF_ENV = "CLAUDE_CODE_DISABLE_AUTO_MEMORY"

# ADR-100 A8: the seat boundary. ``--restricted`` confines the file tools to the working
# directories and ignores user settings files, so the retention travels in ``--settings``.
RESTRICTED_FLAG = "--restricted"
SEAT_MECHANISM = "restricted_settings"
BOUNDARY_DIGEST_SCHEMA = 2
MANAGED_SETTINGS_DIR = Path("/Library/Application Support/ClaudeCode")
# The config and permission env the harness sets itself, besides CLAUDE_CONFIG_DIR.
SEAT_OWNED_ENV = {AUTO_MEMORY_OFF_ENV: "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}


class HarnessConfigDirError(RuntimeError):
    """The harness config dir is missing, unsafe or contaminated: do not spawn."""


def _settings_payload() -> str:
    return json.dumps(
        {
            "permissions": {"ask": list(DESTRUCTIVE_BASH_ASK_RULES)},
            "cleanupPeriodDays": HARNESS_TRANSCRIPT_RETENTION_DAYS,
        },
        indent=2,
    ) + "\n"


def _resolve_data_dir() -> Path:
    try:
        from vnx_paths import resolve_paths
        raw = (resolve_paths().get("VNX_DATA_DIR") or "").strip()
    except Exception as exc:  # vnx-silent-except: re-raised as the fail-closed error
        raise HarnessConfigDirError(f"VNX_DATA_DIR cannot be resolved: {exc}") from exc
    if not raw:
        raise HarnessConfigDirError("VNX_DATA_DIR resolved to an empty value")
    return Path(raw).expanduser()


def _personal_config_roots() -> List[Path]:
    home = Path.home()
    roots = [home / ".claude"]
    try:
        roots.extend(p for p in home.glob(".claude-*"))
    except OSError:
        pass
    return [Path(os.path.realpath(r)) for r in roots]


def _is_inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _safe_lane_name(lane: str) -> str:
    name = (lane or "").strip()
    if not name or "/" in name or name in (".", "..") or os.sep in name:
        raise HarnessConfigDirError(f"invalid harness lane name: {lane!r}")
    return name


def _has_symlink_component(path: Path, stop: Path) -> bool:
    """True when ``path`` or any component between it and ``stop`` is a symlink."""
    current = path
    while True:
        if current.is_symlink():
            return True
        if current == stop or current.parent == current:
            return False
        current = current.parent


def _check_plugins_entry(plugins_dir: Path, lane_dir: Path) -> None:
    """Allow ``plugins/`` only as a plain dir holding nothing but the CLI's cache files."""
    refusal = "harness config dir holds user-level context (plugins)"
    if plugins_dir.is_symlink() or not plugins_dir.is_dir():
        raise HarnessConfigDirError(f"{refusal}: {plugins_dir} is not a plain directory")
    try:
        children = list(plugins_dir.iterdir())
    except OSError as exc:
        raise HarnessConfigDirError(f"cannot read {plugins_dir}: {exc}") from exc
    for child in children:
        if child.name == PLUGIN_STORE_DIR:
            _check_plugin_store(child, lane_dir)
            continue
        plain_file = child.is_file() and not child.is_symlink()
        if child.name not in PLUGIN_CACHE_ALLOWLIST or not plain_file:
            raise HarnessConfigDirError(
                f"{refusal}: plugins/{child.name} is not an allowed CLI cache file: {lane_dir}"
            )


def _check_plugin_store(store_dir: Path, lane_dir: Path) -> None:
    """Allow ``plugins/store`` only as a plain dir of plain built-in marker files."""
    refusal = "harness config dir holds user-level context (plugins)"
    if store_dir.is_symlink() or not store_dir.is_dir():
        raise HarnessConfigDirError(
            f"{refusal}: plugins/{PLUGIN_STORE_DIR} is not a plain directory: {lane_dir}"
        )
    try:
        children = list(store_dir.iterdir())
    except OSError as exc:
        raise HarnessConfigDirError(f"cannot read {store_dir}: {exc}") from exc
    for child in children:
        plain_file = child.is_file() and not child.is_symlink()
        if not fnmatch.fnmatchcase(child.name, PLUGIN_STORE_PATTERN) or not plain_file:
            raise HarnessConfigDirError(
                f"{refusal}: plugins/{PLUGIN_STORE_DIR}/{child.name} is not an allowed "
                f"CLI store file: {lane_dir}"
            )


def ensure_harness_config_dir(lane: str) -> Path:
    """Create (if needed) and validate the config dir for ``lane``; return its path."""
    name = _safe_lane_name(lane)
    data_dir = _resolve_data_dir()
    lane_dir = data_dir / HARNESS_CONFIG_SUBDIR / name

    resolved = Path(os.path.realpath(lane_dir))
    for root in _personal_config_roots():
        if _is_inside(resolved, root) or _is_inside(Path(os.path.abspath(lane_dir)), root):
            raise HarnessConfigDirError(
                f"harness config dir {lane_dir} lies inside a personal config dir ({root})"
            )

    if _has_symlink_component(lane_dir, data_dir):
        raise HarnessConfigDirError(f"harness config dir {lane_dir} is or sits behind a symlink")

    try:
        lane_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(lane_dir, 0o700)
    except OSError as exc:
        raise HarnessConfigDirError(f"cannot create harness config dir {lane_dir}: {exc}") from exc

    if lane_dir.is_symlink() or not lane_dir.is_dir():
        raise HarnessConfigDirError(f"harness config dir {lane_dir} is not a plain directory")

    try:
        entries = list(lane_dir.iterdir())
    except OSError as exc:
        raise HarnessConfigDirError(f"cannot read harness config dir {lane_dir}: {exc}") from exc
    for entry in entries:
        if entry.is_symlink():
            raise HarnessConfigDirError(f"harness config dir holds a symlink: {entry}")
        if entry.name == "plugins":
            _check_plugins_entry(entry, lane_dir)
        elif entry.name in FORBIDDEN_ENTRIES:
            raise HarnessConfigDirError(
                f"harness config dir holds user-level context ({entry.name}): {lane_dir}"
            )

    settings_path = lane_dir / "settings.json"
    if settings_path.exists():
        try:
            existing = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HarnessConfigDirError(f"unreadable {settings_path}: {exc}") from exc
        if not isinstance(existing, dict) or "hooks" in existing:
            raise HarnessConfigDirError(f"{settings_path} carries hooks or is not an object")
    try:
        atomic_write_text(settings_path, _settings_payload())
    except OSError as exc:
        raise HarnessConfigDirError(f"cannot write {settings_path}: {exc}") from exc
    return lane_dir


def harness_config_env(lane: str) -> Dict[str, str]:
    """Env overlay (applied last) that pins the child to the lane's config dir."""
    return {
        "CLAUDE_CONFIG_DIR": str(ensure_harness_config_dir(lane)),
        **SEAT_OWNED_ENV,
    }


def harness_projects_dirs() -> List[Path]:
    """``<VNX_DATA_DIR>/harness-config/*/projects`` dirs that exist (read-only, never raises)."""
    base: Optional[Path] = None
    try:
        base = _resolve_data_dir() / HARNESS_CONFIG_SUBDIR
        return sorted(p for p in base.glob("*/projects") if p.is_dir())
    except (HarnessConfigDirError, OSError) as exc:
        logger.warning(
            "harness_projects_dirs: cannot list harness transcript dirs under %s: %s",
            base if base is not None else "<unresolved VNX_DATA_DIR>", exc,
        )
        return []


def project_instructions_args(cwd: Optional[Any]) -> List[str]:
    """``--append-system-prompt-file`` for exactly ``<cwd>/CLAUDE.md``, when it exists.

    ``--bare`` drops auto-discovery, so the worker's project instructions (the report
    contract) are passed explicitly. Only the file at the worktree root counts, and a
    symlink that resolves outside that root is refused: nothing from outside the
    worktree may reach the provider. ``@import`` lines inside the file stay literal text.
    """
    if cwd is None:
        return []
    root = Path(os.path.realpath(cwd))
    candidate = root / PROJECT_INSTRUCTIONS_FILE
    if not candidate.is_file():
        return []
    resolved = Path(os.path.realpath(candidate))
    if resolved.parent != root:
        logger.warning(
            "project_instructions_args: %s resolves outside the worktree (%s); not passed",
            candidate, resolved,
        )
        return []
    return [APPEND_SYSTEM_PROMPT_FILE_FLAG, str(resolved)]


def bare_harness_cli_args(cwd: Optional[Any] = None) -> List[str]:
    """Flags every harness child starts with: ``--bare``, the worker deny, the worktree instructions.

    ``--disallowedTools`` is VARIADIC (``<tools...>``). It is placed directly
    after ``--bare`` and is terminated by the next option flag
    (``--append-system-prompt-file`` or the caller's next flag), so no
    positional (the prompt) or another flag's value is ever swallowed.
    """
    deny = [
        DISALLOWED_TOOLS_FLAG, ",".join(WORKER_CLI_DENIED_TOOLS),
    ]
    return [BARE_FLAG, *deny, *project_instructions_args(cwd)]


def _with_seat_deny_rules(cli_args: List[str], rules: List[str]) -> List[str]:
    """``cli_args`` with ``rules`` added to the value of its ``--disallowedTools`` flag."""
    merged = list(cli_args)
    for index, arg in enumerate(merged[:-1]):
        if arg == DISALLOWED_TOOLS_FLAG:
            merged[index + 1] = ",".join([merged[index + 1], *rules])
            break
    return merged


def require_seat_deny_rules(cli_args: List[str], rules: List[str]) -> None:
    """Raise ``LaneUnsandboxed`` unless every rule sits in a ``--disallowedTools`` value."""
    present = {
        entry
        for flag, value in zip(cli_args, cli_args[1:]) if flag == DISALLOWED_TOOLS_FLAG
        for entry in value.split(",")
    }
    missing = [rule for rule in rules if rule not in present]
    if missing or not rules:
        raise LaneUnsandboxed(
            f"{REASON_UNSANDBOXED}: harness seat argv lacks {len(missing)} of "
            f"{len(rules)} credential deny rules"
        )


def _managed_file_hash(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: cannot read managed settings {path}: {exc}") from exc


def _managed_settings_state() -> Any:
    """Content hashes of the managed settings file and ``.d`` entries, or ``"absent"``.

    Only a name that does not exist is absent; anything present but unreadable refuses.
    """
    found: Dict[str, str] = {}
    for name in ("managed-settings.json", "managed-settings.d"):
        path = MANAGED_SETTINGS_DIR / name
        try:
            os.lstat(path)
            entries = sorted(path.iterdir()) if name.endswith(".d") else [path]
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}: cannot read managed settings {path}: {exc}") from exc
        if name.endswith(".d"):
            found[name] = "directory"
        for entry in entries:
            found[entry.relative_to(MANAGED_SETTINGS_DIR).as_posix()] = _managed_file_hash(entry)
    return found or "absent"


def seat_boundary_template() -> Dict[str, Any]:
    """The seat's boundary, without HOME: production and the probe render the seat from this."""
    from claude_gate_lane import SEAT_TOOLS, seat_scope_args

    return {
        "digest_schema": BOUNDARY_DIGEST_SCHEMA,
        "mechanism": SEAT_MECHANISM,
        "tools": sorted(SEAT_TOOLS),
        "flags": [BARE_FLAG, DISALLOWED_TOOLS_FLAG, "--mcp-config", "--strict-mcp-config", RESTRICTED_FLAG],
        "scope_args": seat_scope_args(),
        "tool_denies": list(WORKER_CLI_DENIED_TOOLS),
        "deny_rules": {"tools": list(SEAT_READ_TOOLS), "paths": deny_rule_anchors()},
        "settings": {"cleanupPeriodDays": HARNESS_TRANSCRIPT_RETENTION_DAYS},
        "env": {"CLAUDE_CONFIG_DIR": "${HARNESS_CONFIG_DIR}", **SEAT_OWNED_ENV},
        "managed_settings": _managed_settings_state(),
    }


def boundary_digest(template: Optional[Dict[str, Any]] = None) -> str:
    """sha256 over the canonical JSON of the template (schema 2); another mechanism is invalid."""
    template = seat_boundary_template() if template is None else template
    if template.get("mechanism") != SEAT_MECHANISM or template.get("digest_schema") != BOUNDARY_DIGEST_SCHEMA:
        raise LaneUnsandboxed(
            f"{REASON_UNSANDBOXED}:mechanism_changed: mechanism={template.get('mechanism')!r} "
            f"digest_schema={template.get('digest_schema')!r}"
        )
    canonical = json.dumps(template, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _with_restricted(cli_args: List[str], template: Dict[str, Any]) -> List[str]:
    # Right after ``--bare``: the argv keeps ending in the MCP-off tail that closes the variadic flags.
    settings = json.dumps(template["settings"], sort_keys=True)
    return [*cli_args[:1], RESTRICTED_FLAG, "--settings", settings, *cli_args[1:]]


def require_restricted(cli_args: List[str]) -> None:
    if RESTRICTED_FLAG not in cli_args:
        raise LaneUnsandboxed(f"{REASON_UNSANDBOXED}:restricted_missing: harness seat argv lacks {RESTRICTED_FLAG}")


def harness_seat_args(cli_args: List[str], cwd: Optional[Any], project_id: Optional[str]) -> Tuple[List[str], Optional[Any]]:
    """``(argv with the deny rules and ``--restricted``, None)``, or ``([], refused spawn result)``.

    ``--bare`` seats run without the Claude Code sandbox (ADR-100 A3), so every harness
    spawn takes its argv from here, whatever its role: a missing role cannot skip the rules.
    A path list or managed settings that cannot be read, or an argv without the rules or
    ``--restricted``, is a refusal the caller returns in place of ``spawn_claude``.
    """
    try:
        rules = seat_deny_rules(Path(cwd if cwd is not None else os.getcwd()), project_id)
        merged = _with_restricted(_with_seat_deny_rules(cli_args, rules), seat_boundary_template())
        require_seat_deny_rules(merged, rules)
        require_restricted(merged)
    except (LaneUnsandboxed, OSError, RuntimeError) as exc:
        from provider_spawns.claude_spawn import ClaudeSpawnResult
        error = str(exc) if isinstance(exc, LaneUnsandboxed) else f"{REASON_UNSANDBOXED}: {exc}"
        logger.error("harness_seat_args: %s; refusing to spawn.", error)
        return [], ClaudeSpawnResult(
            returncode=1, completion={}, events_written=0, session_id=None,
            timed_out=False, error=error, spawn_refused=REASON_UNSANDBOXED,
        )
    return merged, None


def review_scope_kwargs(kwargs: dict, env: dict) -> dict:
    """Reuse the Claude seat's scope for review gates; preserve worker kwargs."""
    if (kwargs.get("role") or env.get("VNX_WORKER_ROLE")) == "review-gate":
        from claude_gate_lane import seat_scope_args
        return {**kwargs, "scope_args": seat_scope_args()}
    return kwargs


def require_harness_credential(env: Dict[str, str]) -> None:
    """Refuse a spawn whose child env carries no credential ``--bare`` can use.

    Under ``--bare`` the keychain and OAuth are never read, so an env without
    ``ANTHROPIC_AUTH_TOKEN`` or ``ANTHROPIC_API_KEY`` would only fail later and opaquely.
    Both forms were measured to arrive as a header under ``--bare`` (claude 2.1.287).
    """
    if not any((env.get(key) or "").strip() for key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")):
        raise HarnessConfigDirError("harness child env has no ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY")
