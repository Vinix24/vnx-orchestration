#!/usr/bin/env python3
"""worker_permissions.py — Per-terminal permission profiles for headless workers.

Loads role-based permission profiles from .vnx/worker_permissions.yaml and
generates CLAUDE.md permission instructions that are injected into dispatch
instructions before subprocess launch.

Path resolution priority (prevents template leak during rc-cutover):
  1. $VNX_PROJECT_ROOT/.vnx/worker_permissions.yaml  — project override file
  2. $PROJECT_ROOT/.vnx/worker_permissions.yaml       — same, alternate env var
  3. Sibling resolution: Path(__file__).parents[2]/.vnx/worker_permissions.yaml
     Works in both dev-mode (repo root/.vnx/) and central install (VNX_HOME/.vnx/).
  4. $VNX_HOME/.vnx/worker_permissions.yaml           — fallback to shipped template

In central-install mode the shipped template (VNX_HOME) is immutable and may
not contain project-specific file_write_scope paths.  Priority 1/2 ensures the
project copy wins; priority 3/4 are fallback-only.

Each role profile may also declare ``mcp_servers`` — a per-role allowlist of
named MCP servers. Materialized by :func:`build_claude_scope_args` /
:func:`resolve_role_mcp_config` into a scoped ``--mcp-config`` limited to just
those names (definitions read from the ambient global config, see
``mcp_server_config.global_mcp_config_path``), with
``env`` and ``headers`` reduced to ``${VAR}`` references so no literal credential
reaches the ``--mcp-config`` argv. An empty allowlist (the default) keeps the existing
zero-MCP posture.

BILLING SAFETY: No Anthropic SDK. No api.anthropic.com calls.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import stat as _stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from dispatch_identity import _IDENTITY_UNRESOLVED
from dispatch_spec import PathAccess, WRITE_GRANTING_PATH_ACCESS
from permission_policy import (
    PermissionPolicy,
    PermissionPolicyRefused,
    check_profile_entry,
    compose_policy,
    find_widenings,
    load_isolation,
    load_permission_exceptions,
    load_role_profiles,
    without_widenings,
)
from mcp_server_config import (
    global_mcp_config_path,
    load_global_mcp_servers,
    reference_only_definition,
)

logger = logging.getLogger(__name__)

# Essential tools a headless code worker needs to read, write, and commit code.
# Used as the fallback allow-list when no role-specific profile is available so
# capability scoping never strips a worker of its ability to do backend work.
#
# The explicit Bash(<cmd>:*) entries (OI-104) self-document and redundantly
# cover the build toolchain (git/python3/pytest/pip/rm/chmod) on top of the
# bare "Bash" wildcard already above them. Neither form bypasses Claude Code's
# own unconditional dangerous-rm safety gate — see docs/operations/WORKER_PERMISSIONS.md.
DEFAULT_CODE_WORKER_TOOLS = [
    "Read", "Write", "Edit", "MultiEdit", "Bash", "Grep", "Glob",
    "Bash(git:*)", "Bash(python3:*)", "Bash(pytest:*)",
    "Bash(pip:*)", "Bash(rm:*)", "Bash(chmod:*)", "Bash(mkdir:*)",
]

# Restrictive file_write_scope for the code-worker fallback profile.
# These are NOT used as fnmatch globs — fnmatch ``*`` matches ``/`` on Unix,
# so ``*`` through ``*/*/*/*/*/*`` would match every file path at any depth,
# including absolute paths.  Instead, :func:`match_file_write_scope` detects
# this fallback list and delegates to :func:`_check_fallback_write_scope`,
# which counts actual path segments (split on ``/``) and rejects absolute
# paths with ``os.path.isabs()``.  Maximum depth of 6 segments covers the
# vast majority of source paths; the report obligation is exempted separately
# in the hook so a worker can always write its completion report to
# $VNX_DATA_DIR/unified_reports/.
FALLBACK_FILE_WRITE_SCOPE = [
    "*",           # root-level files
    "*/*",         # 1 level deep
    "*/*/*",       # 2 levels deep
    "*/*/*/*",     # 3 levels deep
    "*/*/*/*/*",   # 4 levels deep
    "*/*/*/*/*/*",  # 5 levels deep
]

# OI-1196: which PathAccess values grant write capability, when parsing raw
# --dispatch-paths CLI entries below. Re-exported from dispatch_spec (the
# single source of truth for what PathAccess values mean) rather than
# redeclared, so the CLI-string surface (this module) and the typed
# DispatchSpec surface (dispatch_spec.write_paths) can never disagree about
# which access values grant write.
WRITE_GRANTING_ACCESS = WRITE_GRANTING_PATH_ACCESS

# Empty ambient-MCP config string handed to `claude --mcp-config`. Paired with
# `--strict-mcp-config` this makes a worker reach ZERO MCP servers (no Supabase,
# n8n, Gmail, etc.) — the core security win of the interim capability scoping.
EMPTY_MCP_CONFIG = json.dumps({"mcpServers": {}}, separators=(",", ":"))

# Deny pattern for the entire MCP tool namespace, added to `--disallowedTools`
# in scoped mode. The empty `--mcp-config` above only reaches the ``mcpServers``
# group: an extension bridge (claude-in-chrome) surfaces ``mcp__…`` tools WITHOUT
# appearing in ``claude mcp list``, so it falls outside `--mcp-config`'s reach
# (measured 2026-08-15, dispatch 20260815-mcp-surface-probe). Every MCP tool is
# namespaced ``mcp__<server>__<tool>`` regardless of source, so the ``mcp__*``
# glob closes the gap for both groups. Verified against claude 2.1.233: a live
# ``--disallowedTools mcp__*`` removes the whole namespace (see
# scripts/analysis/mcp_namespace_probe.py).
MCP_NAMESPACE_DENY = "mcp__*"

# OI-1447: tools every claude-CLI worker lane is ALWAYS denied, whatever the
# role profile says. ``refs/stash`` belongs to the repository, not to a
# worktree, so every dispatch worktree shares ONE stash: ``git stash drop`` /
# ``clear`` or a ``pop`` of the wrong entry is irreversible on state outside
# the worker's isolation boundary (2026-08-23 a build worker's batched
# ``git stash drop`` removed an entry of another branch's dispatch). A worker
# has its own worktree and branch and never needs the stash — work in progress
# is committed. ``:*`` covers every subcommand (push, pop, drop, clear, apply,
# store) and every argument of each.
WORKER_CLI_DENIED_TOOLS = ("Bash(git stash:*)",)

# CD-11 (t0-context-diet): tools a claude build worker never uses, denied so their
# definitions are not sent at every start (operator decision, inbox d8dbaf08).
# Measured in claudedocs/2026-12-06-memory-en-t0-context-meting.md §7 and §10:
# Workflow, SendFeedback, ScheduleWakeup, ReportFindings, Agent and its agent
# list cost about 13.6k tokens per T0 start; the builder estimate is ~8k per
# start over ~470 starts a week. Kept apart from WORKER_CLI_DENIED_TOOLS, which
# is part of the harness seat boundary and its digest.
BUILDER_UNUSED_TOOLS = (
    "Agent", "Workflow", "ScheduleWakeup", "ReportFindings",
    "ListAgents", "ShareOnboardingGuide",
)

# OI-2587: the same deny in shell form, for lanes that have no --disallowedTools
# (kimi). The first token is the executable, the second the git subcommand it
# must not run; scripts/kimi_deny_git_stash.py reads this tuple, never a copy.
WORKER_SHELL_DENIED_PATTERNS = ("git stash",)

BASELINE_YAML = Path(__file__).resolve().parents[2] / ".vnx" / "worker_permissions.yaml"  # without a project file


def _resolve_permissions_yaml() -> Path:
    """Resolve worker_permissions.yaml with project-override-first priority.

    Returns the first existing path from the priority list above.
    Falls back to the sibling path even if it does not yet exist — callers
    handle missing files gracefully via _load_yaml's empty-dict return.
    """
    # Priority 1: explicit project root override (set by central-install shim)
    for env_var in ("VNX_PROJECT_ROOT", "PROJECT_ROOT"):
        proj = os.environ.get(env_var)
        if proj:
            candidate = Path(proj) / ".vnx" / "worker_permissions.yaml"
            if candidate.exists():
                return candidate

    # Priority 2: sibling resolution (works in dev-mode and embedded installs)
    sibling = BASELINE_YAML
    if sibling.exists():
        return sibling

    # Priority 3: VNX_HOME env var (central install fallback)
    vnx_home = os.environ.get("VNX_HOME")
    if vnx_home:
        candidate = Path(vnx_home) / "worker_permissions.yaml"
        if candidate.exists():
            return candidate

    # Return the sibling path as default (may not exist; callers handle gracefully)
    return sibling


_PERMISSIONS_YAML_PATH = _resolve_permissions_yaml()


def _resolve_agents_dir() -> Optional[Path]:
    """Resolve the agents/ registry directory, mirroring _resolve_permissions_yaml's
    project-override-first priority (same env vars, same sibling-parents[2] shape).

    Returns None when no agents/ directory is discoverable at all — e.g. a
    pip-installed consumer repo that ships no local agents/ (CLAUDE.md's
    "pip-installed consumer repo (no bin/)" case). Distinct from an existing-
    but-empty directory: callers treat None as "cannot verify against this
    register", not "verified empty".
    """
    for env_var in ("VNX_PROJECT_ROOT", "PROJECT_ROOT"):
        proj = os.environ.get(env_var)
        if proj:
            candidate = Path(proj) / "agents"
            if candidate.is_dir():
                return candidate

    sibling = Path(__file__).resolve().parents[2] / "agents"
    if sibling.is_dir():
        return sibling

    vnx_home = os.environ.get("VNX_HOME")
    if vnx_home:
        candidate = Path(vnx_home) / "agents"
        if candidate.is_dir():
            return candidate

    return None


def _registry_role_names(agents_dir: Path) -> frozenset:
    """List role names under *agents_dir* using explicit stats.

    An entry is a role when ``stat`` says it is a directory and ``stat`` of
    ``<entry>/CLAUDE.md`` says it is a regular file. ``FileNotFoundError`` and
    ``NotADirectoryError`` mean "not a role"; every other ``OSError`` (e.g.
    ``PermissionError``) propagates so callers can treat the registry as
    unverifiable. ``Path.is_dir``/``is_file`` are deliberately not used: from
    Python 3.14 on they read a permission error as ``False``.
    """
    roles = []
    for entry in agents_dir.iterdir():
        try:
            if not _stat.S_ISDIR(os.stat(entry).st_mode):
                continue
            if not _stat.S_ISREG(os.stat(entry / "CLAUDE.md").st_mode):
                continue
        except (FileNotFoundError, NotADirectoryError):
            continue
        roles.append(entry.name)
    return frozenset(roles)


def _agents_registry_roles(agents_dir: Optional[Path] = None) -> Optional[frozenset]:
    """Role names present in the agents/ registry (OI-921's role SSOT).

    A role is valid when ``<agents_dir>/<role>/CLAUDE.md`` exists — deliberately
    mirrors ``dispatch_cli._discover_valid_roles`` exactly rather than importing
    it: dispatch_cli.py sits at the CLI/door layer and pulls in the router and
    provider-registry import graph, while worker_permissions.py is a
    foundational module every spawn lane (tmux, subprocess) imports and must
    stay light and acyclic.

    Returns None when the registry itself is undiscoverable (see
    :func:`_resolve_agents_dir`) — ``resolve_worker_profile`` treats that as
    "cannot verify against this register" and falls back rather than refusing,
    since the defect this guards against is a role name provably absent from a
    register that DOES exist, not a register this install never shipped.

    Unreadable is decided by an explicit stat (:func:`_registry_role_names`),
    never by ``is_dir``/``is_file``, because those hide the error from Python
    3.14 on.
    """
    if agents_dir is None:
        agents_dir = _resolve_agents_dir()
    if agents_dir is None:
        return None
    try:
        return _registry_role_names(agents_dir)
    except OSError:
        return None


class UnknownRoleError(PermissionPolicyRefused):
    """Raised by :func:`resolve_worker_profile` when *role* appears in NO register.

    OI-1069 pt.5: a role name that is neither a key in worker_permissions.yaml's
    ``profiles`` map NOR an ``agents/<role>/`` entry is not the same failure as
    a role that exists with an empty/absent ``allowed_tools`` — the latter is a
    real, dispatched role whose permission profile has not been written yet,
    and it still resolves to the restrictive code-worker fallback
    (``is_fallback=True``, unchanged). A role absent from every register is
    never a deliberate choice; it is a typo, a stale/legacy name, or a role
    that was never wired up (e.g. ``technical-writer``, referenced only in old
    task-classification tables — see docs/_archive/core/30_FPC_EXECUTION_CONTRACTS.md
    — and never added to agents/ or worker_permissions.yaml). Refuse loudly
    instead of silently handing out a tool scope nobody chose.

    Deliberately NOT the ``_IDENTITY_UNRESOLVED`` sentinel from
    dispatch_identity.py: that sentinel means "no role was set at all" (role is
    None/empty), a structurally different situation from "a role string WAS
    given, but it does not exist anywhere". Reusing it here would collapse two
    distinct failure modes into one, which is exactly the ambiguity OI-981
    built that sentinel to avoid.

    A :class:`PermissionPolicyRefused` with ``reason == "unknown-role"``: a role in
    no register is one of the evidence refusals of the permission policy.
    """

    reason = "unknown-role"


@dataclass
class PermissionProfile:
    role: str
    allowed_tools: list[str] = field(default_factory=list)
    denied_tools: list[str] = field(default_factory=list)
    bash_allow_patterns: list[str] = field(default_factory=list)
    bash_deny_patterns: list[str] = field(default_factory=list)
    file_write_scope: list[str] = field(default_factory=list)
    mcp_servers: list[str] = field(default_factory=list)
    # True when this profile is the restrictive code-worker fallback rather than a
    # real YAML profile for *role* (OI-1100). Carried so receipts / posture
    # classification can surface that an unknown role was dispatched instead of
    # silently inheriting the permissive-looking default. The fallback IS
    # restrictive vs blanket-skip (no MCP, WebSearch/WebFetch denied, acceptEdits);
    # the point is visibility, not looser tools.
    is_fallback: bool = False
    # Set by resolve_worker_profile only (permissions P2): the policy this profile
    # resolved to and its digest. None on a profile built any other way. Excluded
    # from equality so existing profile comparisons keep their meaning.
    policy_digest: Optional[str] = field(default=None, compare=False)
    policy: Optional[PermissionPolicy] = field(default=None, compare=False, repr=False)


def _load_yaml(path: Path) -> dict:
    """Load YAML file, returning empty dict on failure."""
    try:
        import yaml
        return yaml.safe_load(path.read_text()) or {}
    except Exception as exc:
        logger.warning("worker_permissions: failed to load %s: %s", path, exc)
        return {}


def load_permissions(role: str, yaml_path: Path | None = None) -> PermissionProfile:
    """Load PermissionProfile for role from worker_permissions.yaml.

    yaml_path defaults to None which triggers project-override-first resolution
    on every call (important in central-install mode where PROJECT_ROOT may be
    set after module import).  Pass an explicit path in tests.

    Returns a profile with empty lists (no restrictions) when the role is not
    found or the YAML cannot be loaded.  Callers (resolve_worker_profile) then
    fall back to the restrictive code-worker default — this function only
    reports the miss, it does not choose the fallback itself.
    """
    if yaml_path is None:
        yaml_path = _resolve_permissions_yaml()
    data = _load_yaml(yaml_path)
    profiles = data.get("profiles", {})
    raw = profiles.get(role)
    if raw is None:
        logger.warning(
            "worker_permissions: no profile found for role '%s' — caller will fall back "
            "to the restrictive code-worker default (limited file_write_scope, no MCP)",
            role,
        )
        return PermissionProfile(role=role)

    return PermissionProfile(
        role=role,
        allowed_tools=raw.get("allowed_tools", []),
        denied_tools=raw.get("denied_tools", []),
        bash_allow_patterns=raw.get("bash_allow_patterns", []),
        bash_deny_patterns=raw.get("bash_deny_patterns", []),
        file_write_scope=raw.get("file_write_scope", []),
        mcp_servers=raw.get("mcp_servers", []),
    )


def generate_claude_settings(profile: PermissionProfile) -> dict:
    """Generate Claude Code compatible settings.json content.

    Produces an allowedTools list from the profile. Denied tools are excluded.
    Returns a minimal settings dict suitable for writing as settings.json.
    """
    allowed = [t for t in profile.allowed_tools if t not in profile.denied_tools]
    return {
        "allowedTools": allowed,
    }


def resolve_role_mcp_config(
    profile: PermissionProfile,
    global_config_path: Path | None = None,
) -> dict:
    """Build a ``{"mcpServers": {...}}`` config scoped to *profile*'s allowlist.

    The allowlist can only narrow the ambient MCP servers already defined in
    the global config — it never fabricates a server definition. A name in
    ``profile.mcp_servers`` that has no matching entry in the ambient config is
    skipped and logged, never silently invented.

    A server keeps its ``env`` and ``headers`` only as ``${VAR}`` references the
    runtime resolves. The result is serialised into ``--mcp-config <json>``, an argv
    element, so a literal value would sit in the process list; a literal is dropped and
    logged by key. Measurements and rationale: ``mcp_server_config`` module docstring.

    Returns ``{"mcpServers": {}}`` when the profile declares no allowlist.
    """
    if not profile.mcp_servers:
        return {"mcpServers": {}}
    if global_config_path is None:
        global_config_path = global_mcp_config_path()
    available = load_global_mcp_servers(global_config_path)
    scoped: dict = {}
    for name in profile.mcp_servers:
        if name in available:
            scoped[name] = reference_only_definition(name, available[name])
        else:
            logger.warning(
                "worker_permissions: role '%s' allowlists mcp_servers entry '%s' "
                "but it is not defined in %s — skipping",
                profile.role, name, global_config_path,
            )
    return {"mcpServers": scoped}


def worker_scoped_enabled() -> bool:
    """Whether headless workers spawn with scoped capabilities (default ON since 14-08).

    The default flipped 2026-08-14 (operator directive, mcp-scoped-default): the
    old blanket ``--dangerously-skip-permissions`` default rested on the worktree
    argument, which weighed one axis and missed the MCP axis — worktree isolation
    bounds the FILESYSTEM, not the NETWORK, and an MCP server talks to a service
    outside the checkout. Measured 2026-08-14 from a real dispatch worktree
    without opt-in: six ambient MCP servers were still connected (incl. Gmail and
    Google Drive).

    Opt-out (scoped is the default): ``VNX_WORKER_SCOPED`` set to a falsy value
    (``0`` / ``false`` / ``no`` / ``off``). There is no other per-dispatch env
    opt-out; tests that need the blanket posture monkeypatch this function.
    """
    return os.environ.get("VNX_WORKER_SCOPED", "1").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def worker_permission_enforcement_enabled(*, state_dir: Optional[Path] = None) -> bool:
    """Whether ADR-012 worker-permission ENFORCEMENT is active (default OFF).

    The 15-08 flip to ON was reverted to OFF: the measured blast radius under
    the flipped default was not yet trustworthy. The first measurement counted
    42 of 56 measurable dispatches writing outside their declared
    ``dispatch_paths`` — but 17 of those were matcher artifacts, not real
    violations: the dispatches declared a bare DIRECTORY (``tests``, ``scripts``)
    and wrote files inside it, which the then-literal fnmatch matcher failed to
    match (``fnmatch('tests/test_x.py', 'tests')`` is False). Until that
    directory-matching gap is repaired (``resolve_dispatch_write_scope`` now
    expands a declared directory to ``<dir>/**``) and the outside-rate is
    REMEASURED — split into real violations vs matcher artifacts, for both the
    dispatch scope and the role scope — the flip is a bet, not a decision. The
    flip itself is a one-character change with evidence underneath it once that
    remeasurement exists.

    Opt-out: ``VNX_ENFORCE_WORKER_PERMISSIONS`` falsy (``0`` / ``false`` /
    ``no`` / ``off``). There is no other per-dispatch env opt-out; tests that
    need enforcement off monkeypatch this function.

    Truthy values (opt IN while the default is OFF): ``1``, ``true``, ``yes``,
    ``on``.
    """
    import config_runtime
    import config_registry
    from enforcement_profile import enforced_storeless
    key = "VNX_ENFORCE_WORKER_PERMISSIONS"
    strict = config_runtime.strict_resolver() if config_runtime.autowire(state_dir=state_dir) else None
    value, source = (config_registry.resolve_with_source(key, strict[1], strict[0], strict_resolver=True)
                     if strict else enforced_storeless(key))
    if source in config_registry.ERROR_SOURCES:
        logging.getLogger(__name__).error("%s: %s; retaining enforcement", key, source)
        return True
    return value.strip().lower() in ("1", "true", "yes", "on")


def default_code_worker_profile() -> PermissionProfile:
    """Functional least-privilege profile for a headless code worker.

    Used when no role-specific profile is available (unknown role, or a role whose
    YAML profile declares no allowed_tools) so the scoped spawn still permits the
    essential code-worker tools — never MCP, never skip-permissions.

    The returned profile is marked ``is_fallback=True`` (OI-1100) so callers and
    receipt classification can surface that an unknown/empty role was resolved,
    rather than silently inheriting a profile that looks permissive.
    Carries a depth-limited file_write_scope (FALLBACK_FILE_WRITE_SCOPE) so the
    fallback is genuinely restrictive on the file-write dimension: only worktree-
    relative paths up to 6 levels deep are in scope. Absolute paths (outside the
    worktree) are excluded. The report obligation is exempted in the hook so a
    worker can always write its completion report to $VNX_DATA_DIR/unified_reports/.
    """
    return PermissionProfile(
        role="code-worker",
        allowed_tools=list(DEFAULT_CODE_WORKER_TOOLS),
        denied_tools=["WebSearch", "WebFetch"],
        is_fallback=True,
        file_write_scope=list(FALLBACK_FILE_WRITE_SCOPE),
    )


def _strict_role_entry(role: str, yaml_path: Path | None) -> None:
    """Read the profile source as evidence: refuse when it cannot be proven."""
    path = yaml_path if yaml_path is not None else _resolve_permissions_yaml()
    check_profile_entry(role, load_role_profiles(path).get(role))


def _source(yaml_path: Path | None, project: Optional[str], project_root: Path | None) -> tuple:
    """``(path, root, project)``; root None: the caller named its own file, nothing is compared (ADR-117)."""
    path = yaml_path if yaml_path is not None else _resolve_permissions_yaml()
    named = project_root is None and yaml_path is not None and project is None
    return path, None if named else project_root or path.parent.parent, project


def project_checkout(root: Path) -> "tuple[Path, str]":
    """The main checkout of *root* (ADR-117: never a dispatch worktree) and its project id, ``""`` without one."""
    import hook_coverage
    from worktree_discovery import main_checkout_of_worktree
    checkout = main_checkout_of_worktree(root) or Path(root)
    return checkout, hook_coverage.project_id(checkout) or ""


def _baseline_fields(role: str) -> dict:
    """What *role* gets from the shipped file; a baseline that proves nothing refuses."""
    try:
        profiles = load_role_profiles(BASELINE_YAML)
        if not profiles:
            raise PermissionPolicyRefused("it has no role", "source-empty")
        raw = profiles.get(role)
        check_profile_entry(role, raw)
    except PermissionPolicyRefused as exc:
        raise PermissionPolicyRefused(f"shipped permission baseline: {exc}", exc.reason) from exc
    return vars(PermissionProfile(role, **raw) if raw and raw.get("allowed_tools") else default_code_worker_profile())


def _warn_ignored(widening: tuple) -> None:
    from secret_patterns import mask
    try:
        shown = [mask(v.encode("utf-8", "backslashreplace").decode("utf-8")) for v in widening]
    except Exception:  # vnx-silent-except: a failed mask shows a fixed text, never the input
        shown = ["<unmaskable>"] * 4
    logger.warning("worker_permissions: project widening ignored, no operator exception: "
                   "project %r role %r key %r value %r", *shown)


def _drop_widenings(profile: PermissionProfile, role: str, source: tuple) -> None:
    """Undo in *profile* what a project's file gives beyond the baseline without an operator row (ADR-117)."""
    import hook_coverage
    path, root, project = source
    if (root is None or os.path.realpath(path) == os.path.realpath(BASELINE_YAML)
            or hook_coverage.is_fabric_root(root, os.environ)):
        return
    root, own_id = project_checkout(root)
    fields, baseline = vars(profile), _baseline_fields(role)
    try:
        found = find_widenings(fields, baseline, project=project or own_id, role=role, project_root=root)
    except (OSError, ValueError) as exc:  # a path the system cannot resolve, such as one with a NUL
        raise PermissionPolicyRefused(
            f"file_write_scope of role {role!r} cannot be compared: {type(exc).__name__}", "source-malformed") from exc
    if found:
        ignored = sorted(set(found) - load_permission_exceptions())
        for widening in ignored:
            _warn_ignored(widening)
        for key, values in without_widenings(fields, baseline, ignored).items():
            setattr(profile, key, values)


def _with_policy(
    profile: PermissionProfile, role: Optional[str], agents_dir: Path | None, source: tuple | None
) -> PermissionProfile:
    """Drop project widenings, then attach the PermissionPolicy and its digest; refuses rather than defaulting."""
    isolation = None
    if role and role != _IDENTITY_UNRESOLVED:
        _drop_widenings(profile, role, source)
        isolation = load_isolation(
            role, agents_dir if agents_dir is not None else _resolve_agents_dir()
        )
    profile.policy = compose_policy(
        {
            "allowed_tools": profile.allowed_tools,
            "denied_tools": profile.denied_tools,
            "bash_allow_patterns": profile.bash_allow_patterns,
            "bash_deny_patterns": profile.bash_deny_patterns,
            "file_write_scope": profile.file_write_scope,
            "mcp_servers": profile.mcp_servers,
        },
        isolation,
        is_fallback=profile.is_fallback,
        implicit_tool_deny=WORKER_CLI_DENIED_TOOLS,
        mcp_namespace_deny=MCP_NAMESPACE_DENY,
    )
    profile.policy_digest = profile.policy.policy_digest
    return profile


def resolve_worker_profile(
    role: Optional[str],
    yaml_path: Path | None = None,
    agents_dir: Path | None = None,
    *, project: Optional[str] = None, project_root: Path | None = None,
) -> PermissionProfile:
    """Resolve a PermissionProfile for *role*, falling back to the code-worker default.

    A missing role, or a role whose profile declares no allowed_tools BUT which
    exists somewhere in the agents/ registry, yields
    :func:`default_code_worker_profile` so capability scoping never strips a
    headless worker of the tools it needs to write code and commit.

    OI-1100: that fallback is EXPLICIT and logged, not silent. A WARNING names
    the role and the fallback it received, and the returned profile carries
    ``is_fallback=True``. The fallback is restrictive vs blanket-skip (no MCP,
    WebSearch/WebFetch denied, acceptEdits); the change is visibility, so a role
    with no usable profile can no longer hide inside a permissive-looking
    default. The fallback profile
    carries a depth-limited file_write_scope (FALLBACK_FILE_WRITE_SCOPE) —
    genuine restriction on the write dimension, not an empty allow-all. The
    report obligation is exempted at the hook layer so a worker can always
    write its completion report.

    OI-1069 pt.5: that fallback is no longer what a role gets when it appears
    in NO register at all. ``role`` present but with an empty/absent profile is
    "a real role, permission profile not written yet" — falls back as above.
    ``role`` absent from BOTH worker_permissions.yaml's ``profiles`` AND the
    agents/ registry is a different failure (typo, stale/legacy name, a role
    that was never wired up) and raises :class:`UnknownRoleError` instead of
    silently handing out a tool scope nobody chose. When the agents/ registry
    itself is undiscoverable (see :func:`_agents_registry_roles`), this check
    is skipped and the role falls back as before — an install that never
    shipped agents/ cannot tell a real role from an unknown one, so it must not
    start refusing every non-canonical role.

    ``_IDENTITY_UNRESOLVED`` (dispatch_identity.py's ``"identity_unresolved"``
    sentinel) is a THIRD case, distinct from both of the above: it means "no
    role was resolved for this dispatch", semantically the same as ``role``
    being ``None`` — never a role string someone actually typed. Refusing it
    like an unknown role would treat "nothing resolved" as if it were a typo,
    which is wrong on its face and would turn a currently-inert value (today it
    only flows through the receipt plane, see ``dispatch_govern.py``'s
    ``_resolve_govern_role``) into a live footgun the day a caller starts
    passing it into scope-arg resolution. It is handled first, ahead of the
    truthy-``role`` branch, and falls back exactly like ``None``.
    """
    source = _source(yaml_path, project, project_root) if role else None
    if role == _IDENTITY_UNRESOLVED:
        logger.warning(
            "resolve_worker_profile: role is the %r sentinel (no role was "
            "resolved for this dispatch — structurally the same as role=None, "
            "never a typo) — resolving to the restrictive code-worker "
            "fallback (is_fallback=True).",
            _IDENTITY_UNRESOLVED,
        )
    elif role:
        _strict_role_entry(role, source[0])
        profile = load_permissions(role, source[0])
        if profile.allowed_tools:
            return _with_policy(profile, role, agents_dir, source)
        agents_roles = _agents_registry_roles(agents_dir)
        if agents_roles is not None and role not in agents_roles:
            message = (
                f"resolve_worker_profile: role {role!r} does not exist in any "
                "register — not a key in worker_permissions.yaml's profiles, "
                f"and no agents/{role}/CLAUDE.md. This is NOT the same as a "
                "role with an empty profile (that still falls back to the "
                "restrictive code-worker default); a role absent from every "
                "register refuses instead. If this is meant to be a real "
                f"dispatch role, add agents/{role}/CLAUDE.md and a profile in "
                "worker_permissions.yaml."
            )
            logger.error(message)
            raise UnknownRoleError(message)
        logger.warning(
            "resolve_worker_profile: role '%s' has no usable profile "
            "(absent or empty allowed_tools) — resolving to the restrictive "
            "code-worker fallback (is_fallback=True). A role dispatched with the "
            "standard footer must be able to deliver; if '%s' is meant to be a "
            "dispatch role, add a profile for it in worker_permissions.yaml.",
            role, role,
        )
    else:
        logger.warning(
            "resolve_worker_profile: role is None — resolving to the restrictive "
            "code-worker fallback (is_fallback=True)."
        )
    return _with_policy(default_code_worker_profile(), role, agents_dir, source)


def role_grants_write(role: Optional[str], yaml_path: Path | None = None) -> bool:
    """True when *role* may mutate files, False for read-only roles.

    The discriminator is the Edit tool: build roles (backend-developer,
    frontend-developer, quality-engineer, …) allow Edit; read roles
    (code-reviewer, research-analyst, plan-reviewer) deny it. The restrictive
    code-worker fallback allows Edit, so it reads as writing.

    An unresolvable role resolves to True (writing) — fail-closed for gate
    enforcement: a review-gate requirement must never be skipped because the
    role could not be resolved. Unknown-role rejection is a later validation
    concern (compile_plan); this predicate only answers "may this role write".
    """
    try:
        profile = resolve_worker_profile(role, yaml_path)
    except PermissionPolicyRefused:
        logger.warning(
            "role_grants_write: role %r unresolvable — assuming writing "
            "(fail-closed for gate enforcement)", role,
        )
        return True
    return "Edit" in profile.allowed_tools


def _bash_allow_pattern_to_tool(pattern: str) -> Optional[str]:
    """Translate one ``bash_allow_pattern`` into a ``Bash(<prefix>:*)`` allowedTool.

    The yaml patterns are shell-globs whose intent is "allow ``<prefix> …``"
    (``git add*`` means allow ``git add <anything>``). Claude Code's
    ``--allowedTools`` expresses exactly that as ``Bash(<prefix>:*)`` — the ``:*``
    globs the argument tail, the same form the working-tree-only deny already
    uses (``Bash(git commit:*)``). A pattern that is a literal prefix followed by
    a single trailing ``*`` maps losslessly for any token count: ``git*`` →
    ``Bash(git:*)``, ``git add*`` → ``Bash(git add:*)``, ``git push origin*`` →
    ``Bash(git push origin:*)``.

    Returns ``None`` when the pattern cannot be expressed as a prefix glob: a
    mid-pattern ``*`` (``git*log``), a ``?``/``[`` metacharacter, or a bare ``*``
    (which would mean "allow every command" — refuse to widen). The caller logs
    the drop loudly rather than silently losing the pattern.
    """
    pat = (pattern or "").strip()
    if not pat.endswith("*"):
        return None
    prefix = pat[:-1].rstrip()
    if not prefix:
        return None
    if any(c in prefix for c in ("*", "?", "[")):
        return None
    return f"Bash({prefix}:*)"


def _bash_allow_tool_entries(profile: PermissionProfile) -> list[str]:
    """Translate ``profile.bash_allow_patterns`` into ``Bash(<prefix>:*)`` tools.

    Every translatable pattern becomes one entry. A pattern that cannot be
    expressed as a prefix glob is logged (role + pattern) and skipped — a
    permission profile silently losing half its rules is worse than one that
    refuses loudly (20260816-p4-bash-pattern-loss).
    """
    tools: list[str] = []
    for pattern in profile.bash_allow_patterns:
        tool = _bash_allow_pattern_to_tool(pattern)
        if tool is None:
            logger.warning(
                "worker_permissions: role '%s' bash_allow_pattern %r cannot be "
                "translated to a Bash(<prefix>:*) allowedTool — dropping it from "
                "--allowedTools (pattern will not be enforced)",
                profile.role,
                pattern,
            )
            continue
        tools.append(tool)
    return tools


def build_claude_scope_args(
    profile: PermissionProfile,
    *,
    permission_mode: str = "acceptEdits",
    requires_mcp: bool = False,
    working_tree_only: bool = False,
    global_mcp_config_path: Path | None = None,
) -> list[str]:
    """Materialize a PermissionProfile into scoping CLI args for a headless ``claude``.

    Replaces the blanket ``--dangerously-skip-permissions`` with a scoped-but-
    functional posture:

      - ``--permission-mode <mode>`` — ``acceptEdits`` auto-approves edits so a
        no-TTY worker proceeds without prompts, while Bash/MCP stay gated.
      - ``--mcp-config <config> --strict-mcp-config`` — ignore ambient MCP
        sources beyond the role's ``mcp_servers`` allowlist:
          * ``profile.mcp_servers`` empty (default) — ``{"mcpServers":{}}``,
            the worker reaches ZERO MCP servers.
          * ``profile.mcp_servers`` non-empty — scoped to just those named
            servers via :func:`resolve_role_mcp_config` (their definitions are
            read from the ambient global config; a name with no matching
            definition is skipped, never fabricated).
        Skipped entirely when ``requires_mcp=True`` so the dispatch can use the
        project's full normal MCP config (e.g. Supabase, n8n) instead — the
        allowlist does not apply in that case (Open Item: reconcile the two).
      - ``--allowedTools`` / ``--disallowedTools`` — the profile's tool allow/deny
        lists (the previously-dead :func:`generate_claude_settings`, now live).
        ``profile.bash_allow_patterns`` are translated into ``Bash(<prefix>:*)``
        entries here as well (``git add*`` → ``Bash(git add:*)``), so a
        multi-token pattern keeps its intent in the argv instead of being
        silently dropped (20260816-p4-bash-pattern-loss). A pattern that cannot
        be expressed as a prefix glob is logged (role + pattern) and skipped.
        The whole MCP tool namespace (``mcp__*``) is denied here as well when
        ``requires_mcp=False`` — the empty ``--mcp-config`` above only reaches
        the ``mcpServers`` group, not extension bridges (see
        :data:`MCP_NAMESPACE_DENY`).

    ``requires_mcp``: when True, the ``--mcp-config ... --strict-mcp-config`` pair
    AND the ``mcp__*`` namespace deny are both omitted, so the worker's normal
    ambient MCP config (and its MCP tools) are used instead.
    """
    settings = generate_claude_settings(profile)
    allowed = list(settings.get("allowedTools", []))
    for tool in _bash_allow_tool_entries(profile):
        if tool not in allowed:
            allowed.append(tool)
    args: list[str] = ["--permission-mode", permission_mode]
    if not requires_mcp:
        if profile.mcp_servers:
            mcp_config = json.dumps(
                resolve_role_mcp_config(profile, global_mcp_config_path),
                separators=(",", ":"),
            )
        else:
            mcp_config = EMPTY_MCP_CONFIG
        # --mcp-config is VARIADIC (<configs...>) in the claude CLI: it greedily
        # consumes following non-flag tokens until the next option flag, so the
        # JSON value must come FIRST and the boolean --strict-mcp-config LAST to
        # deterministically terminate the variadic (same order as
        # provider_spawns/deepseek_harness_spawn.build_harness_cli_args).
        args += ["--mcp-config", mcp_config, "--strict-mcp-config"]
    if allowed:
        args += ["--allowedTools", ",".join(allowed)]
    disallowed = list(profile.denied_tools)
    # OI-1447: the shared stash is outside every worker's isolation boundary;
    # the deny is unconditional (also under requires_mcp) and merged into this
    # one --disallowedTools value, never a second flag.
    for tool in WORKER_CLI_DENIED_TOOLS + BUILDER_UNUSED_TOOLS:
        if tool not in disallowed:
            disallowed.append(tool)
    if not requires_mcp:
        # The empty --mcp-config above only kills the mcpServers group; it does
        # not reach extension bridges (claude-in-chrome) that surface mcp__ tools
        # without appearing in `claude mcp list`. Deny the whole namespace
        # explicitly via --disallowedTools so both groups are blocked.
        if MCP_NAMESPACE_DENY not in disallowed:
            disallowed.append(MCP_NAMESPACE_DENY)
    if working_tree_only:
        # Working-tree-only dispatches (plan-review / plan-write) must not mutate
        # git history. Deny commit/push at the tool-permission layer — the SLOT —
        # not just the instruction preamble (the gids). The bare and `:*` forms
        # cover both `git commit` and `git commit -m ...`.
        disallowed += [
            "Bash(git commit)", "Bash(git commit:*)",
            "Bash(git push)", "Bash(git push:*)",
        ]
    if disallowed:
        args += ["--disallowedTools", ",".join(disallowed)]
    return args


def generate_permission_preamble(profile: PermissionProfile) -> str:
    """Generate a CLAUDE.md-style permission block for injection into instructions.

    The preamble is prepended to dispatch instructions so the headless agent
    is explicitly aware of its tool and bash constraints for this execution.
    """
    lines = [
        f"## Permission Profile: {profile.role}",
        "",
        "You are operating under scoped permissions for this dispatch.",
        "",
    ]

    if profile.allowed_tools:
        lines.append(f"**Allowed tools:** {', '.join(profile.allowed_tools)}")
    if profile.denied_tools:
        lines.append(f"**Denied tools (do NOT use):** {', '.join(profile.denied_tools)}")

    if profile.bash_allow_patterns:
        lines.append("")
        lines.append("**Bash commands you may run (pattern match):**")
        for pat in profile.bash_allow_patterns:
            lines.append(f"  - `{pat}`")

    if profile.bash_deny_patterns:
        lines.append("")
        lines.append("**Bash commands you must NOT run:**")
        for pat in profile.bash_deny_patterns:
            lines.append(f"  - `{pat}`")

    if profile.file_write_scope:
        lines.append("")
        lines.append("**File write scope (only write within these paths):**")
        for scope in profile.file_write_scope:
            lines.append(f"  - `{scope}`")

    lines.append("")
    return "\n".join(lines)


def validate_dispatch_permissions(
    dispatch_metadata: dict,
    yaml_path: Path | None = None,
) -> list[str]:
    """Check if dispatch role matches terminal assignment.

    Returns a list of warning strings. Empty list means no issues.

    dispatch_metadata keys used:
      - "terminal" or "terminal_id": e.g. "T1"
      - "role": e.g. "backend-developer"
    """
    warnings: list[str] = []
    terminal = dispatch_metadata.get("terminal") or dispatch_metadata.get("terminal_id", "")
    role = dispatch_metadata.get("role", "")

    if not terminal or not role:
        return warnings

    if yaml_path is None:
        yaml_path = _resolve_permissions_yaml()
    data = _load_yaml(yaml_path)
    assignments = data.get("terminal_assignments", {})
    expected_role = assignments.get(terminal)

    if expected_role is None:
        warnings.append(
            f"worker_permissions: terminal '{terminal}' has no assignment in worker_permissions.yaml"
        )
    elif expected_role != role:
        warnings.append(
            f"worker_permissions: terminal '{terminal}' is assigned role '{expected_role}' "
            f"but dispatch specifies role '{role}'"
        )

    profiles = data.get("profiles", {})
    if role and role not in profiles:
        warnings.append(
            f"worker_permissions: role '{role}' has no profile in worker_permissions.yaml"
        )

    return warnings


def classify_permission_posture(argv: "list[str]", role: Optional[str] = None) -> dict:
    """Classify the permission posture from ACTUAL assembled ``claude`` CLI argv.

    OI-864: the spawn-time posture must be derived from what really reaches the
    command line, never by re-reading ``VNX_ENFORCE_WORKER_PERMISSIONS`` /
    ``VNX_WORKER_SCOPED`` a second (or third) time — two independent reads of the
    same OR-condition can diverge from the flags a given spawn actually used
    (e.g. ``VNX_WORKER_SCOPED=1`` with the newer flag unset). Callers pass the
    literal tokens/argv they are about to launch (or already launched); this
    function never touches the environment itself.

    Returns a dict with a ``permission_posture`` key, one of:
      - ``"blanket-skip"`` — ``--dangerously-skip-permissions`` present.
      - ``"scoped-allowlist"`` — ``--permission-mode`` / ``--allowedTools``
        present. Also includes ``permission_profile`` (the profile name that
        was applied) and ``permission_allow_pattern_count`` (the number of
        comma-separated entries in ``--allowedTools``, 0 if absent).
      - ``"attached-interactive"`` — neither flag present: a human-attended
        session that answers real permission prompts (no skip, no scoping).
    """
    if "--dangerously-skip-permissions" in argv:
        return {"permission_posture": "blanket-skip"}
    if "--permission-mode" in argv or "--allowedTools" in argv:
        allow_count = 0
        if "--allowedTools" in argv:
            idx = argv.index("--allowedTools")
            if idx + 1 < len(argv):
                allow_count = len([p for p in argv[idx + 1].split(",") if p.strip()])
        # This classifies argv that ALREADY exists (a real spawn already
        # happened, or a benchmark is describing what it WOULD build) — there
        # is nothing left to refuse here, so a role absent from every register
        # (UnknownRoleError, OI-1069 pt.5) still classifies via the code-worker
        # fallback rather than crashing receipt/observability callers that
        # describe historical or synthetic argv.
        try:
            profile = resolve_worker_profile(role)
        except PermissionPolicyRefused:
            profile = default_code_worker_profile()
        return {
            "permission_posture": "scoped-allowlist",
            "permission_profile": profile.role,
            "permission_allow_pattern_count": allow_count,
        }
    return {"permission_posture": "attached-interactive"}


def match_bash_deny(command: str, profile: PermissionProfile) -> Optional[str]:
    """Return the first deny pattern that matches command, or None.

    Uses fnmatch glob matching (shell-style wildcards).
    """
    for pattern in profile.bash_deny_patterns:
        if fnmatch.fnmatch(command, pattern):
            return pattern
    return None


def _check_fallback_write_scope(file_path: str, max_depth: int = 6) -> bool:
    """Check whether *file_path* is within the fallback depth limit.

    Counts path segments (split on ``/``) and allows up to *max_depth* segments.
    Absolute paths (e.g. ``/etc/passwd``) are always outside scope — they cannot
    be a relative worktree path.  This function exists because fnmatch ``*``
    matches ``/`` on Unix and therefore cannot enforce a depth ceiling:
    ``fnmatch.fnmatch("a/b/c/d/e/f/out.md", "*") == True`` — every entry in
    FALLBACK_FILE_WRITE_SCOPE matches every file path regardless of depth.
    """
    if not file_path:
        return False
    if os.path.isabs(file_path):
        return False  # absolute paths are never within a worktree-relative scope
    parts = Path(file_path).parts
    return len(parts) <= max_depth


def _match_role_scope(file_path: str, profile: PermissionProfile) -> bool:
    """Return True if file_path is within any of the profile's file_write_scope globs.

    An empty scope means no restriction (returns True).  The fallback
    profile's FALLBACK_FILE_WRITE_SCOPE entries are NOT globbed with fnmatch
    (fnmatch ``*`` matches ``/``, so every entry matches every path) — they are
    routed through :func:`_check_fallback_write_scope` which counts actual path
    segments and rejects absolute paths.
    """
    if not profile.file_write_scope:
        return True
    if profile.file_write_scope == FALLBACK_FILE_WRITE_SCOPE:
        return _check_fallback_write_scope(file_path)
    for scope in profile.file_write_scope:
        if fnmatch.fnmatch(file_path, scope):
            return True
    return False


def _parse_dispatch_path_entry(raw: str) -> "tuple[str, PathAccess]":
    """Split one raw ``--dispatch-paths`` entry into ``(path, access)``.

    Accepts a bare path (e.g. ``"scripts/lib/foo.py"``), which defaults to
    ``PathAccess.READ_WRITE`` so a dispatch declared before this change (or
    written by a caller that never learns the suffix syntax) behaves exactly
    as before. Optionally accepts a ``"path:access"`` suffix where ``access``
    is a legal :class:`PathAccess` value (``read``/``write``/``read_write``/
    ``create``). A trailing segment that is not a legal PathAccess value is
    treated as part of the path rather than a delimiter — repo-relative
    paths do not contain ``:`` in practice, so this is conservative rather
    than silently misparsing a real path that happens to contain one.
    """
    if ":" in raw:
        path, _, suffix = raw.rpartition(":")
        try:
            return path, PathAccess(suffix)
        except ValueError:
            pass
    return raw, PathAccess.READ_WRITE


_GLOB_METACHARS = ("*", "?", "[")


def _dispatch_path_to_write_globs(path: str) -> "list[str]":
    """Translate one declared dispatch path into write-granting fnmatch globs.

    ``match_file_write_scope`` treats every dispatch-path entry as an fnmatch
    glob, so a literal directory path never matches a file inside it
    (``fnmatch('tests/test_x.py', 'tests')`` is False) — a dispatch declaring
    ``tests`` could not write any file there. This helper repairs that by
    rewriting a path that names a DIRECTORY so it covers its contents (the same
    ``<dir>/**`` form the role scopes already use, e.g. ``scripts/**``). A path
    that names a FILE stays an exact glob, so a file path never opens up its
    neighbours: ``scripts/lib/foo.py`` must not grant ``scripts/lib/foo.py.bak``
    or the whole directory.

    The directory-vs-file decision is made on PATH FORM, never on disk: a
    dispatch that creates a NEW file or directory is normal, so the target may
    not exist yet and ``os.path.isdir`` cannot be trusted (a not-yet-created
    directory would be misread as a file and the fix would silently not apply).
    The deterministic rule, in order:

      1. A path carrying a glob metacharacter (``*``, ``?``, ``[``) is already
         a glob — returned verbatim.
      2. Otherwise a path whose final component has a file extension
         (``Path(path).suffix`` non-empty — a non-leading dot, so ``foo.py``
         counts as a file but the dotfile directory ``.github`` does not)
         names a file — returned verbatim (trailing slashes stripped).
      3. Anything else (``tests``, ``tests/``, ``scripts/commands``) has no
         extension, and the path form alone cannot distinguish a directory
         (``tests``) from an extension-less file (``VERSION``). Both readings
         are granted: the exact path AND its subtree (``<path>`` plus
         ``<path>/**``). That never widens beyond "the path and its subtree" —
         it only avoids falsely blocking an extension-less file that shares the
         name of a declared directory-like path.
    """
    if any(c in path for c in _GLOB_METACHARS):
        return [path]
    stripped = path.rstrip("/")
    if not stripped:
        # Degenerate empty/root path: leave verbatim. Rewriting to ``/**``
        # would match absolute paths and widen scope — fail closed instead.
        return [path]
    if Path(stripped).suffix:
        return [stripped]
    return [stripped, f"{stripped}/**"]


def resolve_dispatch_write_scope(dispatch_paths: "list[str] | None") -> "list[str] | None":
    """Resolve raw ``dispatch_paths`` entries into write-granting scope globs.

    Returns ``None`` when *dispatch_paths* is empty/falsy — "this dispatch
    declared no per-path scope", which callers must treat as "apply no
    dispatch-level narrowing" (pre-OI-1196 behavior, unchanged).

    Returns a list (possibly empty) otherwise. An empty list is NOT the same
    as ``None``: it means the dispatch DID declare dispatch_paths but every
    entry carried ``access=read`` (or another non-write access), so nothing
    in this dispatch is in write scope. This mirrors the fabric's existing
    "absent field is not the same as zero" convention — see
    :func:`match_file_write_scope` for how the two are distinguished.

    Each write-granting entry is translated through
    :func:`_dispatch_path_to_write_globs`, so a declared directory covers its
    contents rather than matching only its own literal name.
    """
    if not dispatch_paths:
        return None
    out: list[str] = []
    for raw in dispatch_paths:
        path, access = _parse_dispatch_path_entry(raw)
        if access in WRITE_GRANTING_ACCESS:
            out.extend(_dispatch_path_to_write_globs(path))
    return out


def dispatch_paths_env_value(dispatch_paths: "list[str] | tuple[str, ...] | None") -> "str | None":
    """Serialize declared dispatch paths into the ``VNX_DISPATCH_PATHS`` env value (OI-1886).

    Single source of truth for the wire format: every setter (the headless
    lane's ``ClaudeSubprocessAdapter``, the terminal-pinned subprocess lane's
    ``deliver_via_subprocess``, and the provider lanes' ``_worker_role_env``)
    calls this instead of hand-rolling its own ``json.dumps`` — one format,
    parsed back in exactly one place (:func:`_resolve_dispatch_write_scope_from_env`
    in ``pretooluse_worker_scope_enforce.py`` via ``json.loads`` +
    :func:`resolve_dispatch_write_scope`).

    Returns ``None`` when *dispatch_paths* is empty/falsy — callers MUST NOT
    set the env var in that case. An absent/empty ``VNX_DISPATCH_PATHS`` means
    "this dispatch declared no per-path scope" (no additional narrowing),
    which is the existing default the hook already falls back to.

    Returns a JSON-encoded list of the raw path strings otherwise. Each entry
    is a bare path or a ``"path:access"`` pair — see
    :func:`_parse_dispatch_path_entry`. No access filtering happens here: that
    decision belongs solely to :func:`resolve_dispatch_write_scope` (the one
    place ``WRITE_GRANTING_ACCESS`` is consulted), so a READ entry still
    travels through this function unchanged.
    """
    if not dispatch_paths:
        return None
    return json.dumps(list(dispatch_paths))


def match_file_write_scope(
    file_path: str,
    profile: PermissionProfile,
    dispatch_write_scope: "list[str] | None" = None,
) -> bool:
    """Return True if file_path may be written under *profile*, narrowed by *dispatch_write_scope*.

    Two independent checks, both of which must pass — this is intersection,
    never union, so a dispatch-declared scope can only narrow a role's
    file_write_scope, never widen it (OI-1196: "never wider than the role"):

      1. The role check (:func:`_match_role_scope`) — unchanged from before
         this change, always applies.
      2. The dispatch check — only when *dispatch_write_scope* is not
         ``None``. ``None`` means no dispatch-level scope was declared, so
         behavior is identical to before this change. A list (including an
         empty one — see :func:`resolve_dispatch_write_scope`) means the
         dispatch DID declare per-path scope, and *file_path* must match one
         of its write-granting globs; an empty list therefore blocks every
         write, which is correct when every declared path was read-only.
    """
    if not _match_role_scope(file_path, profile):
        return False
    if dispatch_write_scope is None:
        return True
    return any(fnmatch.fnmatch(file_path, scope) for scope in dispatch_write_scope)
