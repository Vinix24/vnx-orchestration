"""Capability matrix per worker lane (track provider-agnostic-permissions, P3).

For each lane and each policy dimension: what the harness can
enforce, with the mechanism named. The values follow ADR-057 section 5:
``supported``, ``degraded`` (the lane can do it by another mechanism with other
evidence) and ``unsupported`` (the lane cannot express it).

A lane that is not in the table is ``unsupported`` for every dimension, never a
default of another lane. A dimension outside :data:`DIMENSIONS` raises.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

SUPPORTED = "supported"
DEGRADED = "degraded"
UNSUPPORTED = "unsupported"
LEVELS = frozenset({SUPPORTED, DEGRADED, UNSUPPORTED})

DIMENSIONS = (
    "filesystem_read", "filesystem_write", "filesystem_deny",
    "tools_allow", "tools_deny", "mcp", "network", "hooks",
)
LANES = (
    "claude_headless", "claude_subprocess", "deepseek_harness",
    "glm_harness", "kimi", "codex", "codex_builder",
)

_CLAUDE_FLAGS = {
    "filesystem_read": (SUPPORTED, "sandbox.filesystem.denyRead for Bash plus Read(//<path>/**) in --disallowedTools (ADR-100 decision 1)"),
    "filesystem_write": (SUPPORTED, "--permission-mode acceptEdits plus file_write_scope in the hook"),
    "filesystem_deny": (SUPPORTED, "sandbox denyRead plus Read/Edit(//<path>/**) in --disallowedTools (claude_sandbox.py)"),
    "tools_allow": (SUPPORTED, "--allowedTools"),
    "tools_deny": (SUPPORTED, "--disallowedTools"),
    "mcp": (SUPPORTED, "--mcp-config empty plus --strict-mcp-config plus the mcp__* deny"),
    "network": (SUPPORTED, "WebFetch and WebSearch in --disallowedTools"),
    "hooks": (SUPPORTED, "PreToolUse hook registered in .claude/settings.json"),
}
# The harness lanes run the same claude seam but their settings.json refuses
# hooks (harness_config_dir.py), so the hook-carried parts fall away.
_HARNESS_FLAGS = {
    **_CLAUDE_FLAGS,
    "filesystem_deny": (UNSUPPORTED, "denied_paths need the hook and the harness config refuses hooks"),
    "hooks": (UNSUPPORTED, "harness settings.json refuses a hooks block"),
    "filesystem_read": (DEGRADED, "no read flag: the cwd worktree only"),
    "filesystem_write": (DEGRADED, "--permission-mode acceptEdits, file_write_scope needs the absent hook"),
}
_KIMI = {
    "filesystem_read": (UNSUPPORTED, "kimi --yolo has no path scope"),
    "filesystem_write": (UNSUPPORTED, "kimi --yolo has no path scope"),
    "filesystem_deny": (UNSUPPORTED, "kimi --yolo has no path scope"),
    "tools_allow": (UNSUPPORTED, "no per-tool allow list; --yolo must stay"),
    "tools_deny": (UNSUPPORTED, "no per-tool deny; only a PreToolUse ^Shell$ hook (not measured as a tools-deny)"),
    "mcp": (UNSUPPORTED, "no MCP scope flag"),
    "network": (UNSUPPORTED, "no network switch"),
    "hooks": (DEGRADED, "one PreToolUse ^Shell$ hook in a 0600 config file"),
}
_CODEX = {  # a review
    "filesystem_read": (DEGRADED, "a review runs read-only, by --sandbox or by the read-deny profile"),
    "filesystem_write": (DEGRADED, "a review runs read-only, by --sandbox or by the read-deny profile"),
    "filesystem_deny": (UNSUPPORTED, "an OS sandbox mode has no per-path deny"),
    "tools_allow": (UNSUPPORTED, "no per-tool allow list"),
    "tools_deny": (UNSUPPORTED, "no per-tool deny"),
    "mcp": (UNSUPPORTED, "no MCP scope flag"),
    "network": (DEGRADED, "the sandbox mode decides network, not the policy"),
    "hooks": (UNSUPPORTED, "no hook mechanism"),
}
# Fixed by the profile of the builder (ADR-100) and not taken from the policy, so mostly degraded; the check runs before each start.
_CODEX_BUILDER = {
    "filesystem_read": (DEGRADED, "the sandbox profile lists what may be read; the check proves a file beside the checkout shut"),
    "filesystem_write": (DEGRADED, "the sandbox profile opens the checkout and one scratch folder; the check proves .git and beside it shut"),
    "filesystem_deny": (DEGRADED, "a deny row per closed root in the profile; the check proves the shared temp folder shut"),
    "tools_allow": (UNSUPPORTED, "no per-tool allow list"),
    "tools_deny": (UNSUPPORTED, "no per-tool deny"),
    "mcp": (DEGRADED, "every MCP server off, read from the server listing before the start; no choice per server"),
    "network": (SUPPORTED, "network off in the sandbox profile; the check proves a local port shut"),
    "hooks": (UNSUPPORTED, "no hook mechanism; the lane checks the write scope when it commits"),
}
_TABLE: Dict[str, Mapping[str, tuple]] = {
    "claude_headless": _CLAUDE_FLAGS,
    "claude_subprocess": _CLAUDE_FLAGS,
    "deepseek_harness": _HARNESS_FLAGS,
    "glm_harness": _HARNESS_FLAGS,
    "kimi": _KIMI,
    "codex": _CODEX,
    "codex_builder": _CODEX_BUILDER,
}


def capability_for(lane: Optional[str], dimension: str) -> Dict[str, str]:
    """``{"level", "mechanism"}`` for one (lane, dimension).

    An unknown or missing lane is ``unsupported``. An unknown dimension raises
    ``KeyError``: the enum is closed.
    """
    if dimension not in DIMENSIONS:
        raise KeyError(f"unknown permission dimension: {dimension!r}")
    row = _TABLE.get(lane) if isinstance(lane, str) else None
    if row is None:
        return {"level": UNSUPPORTED, "mechanism": "lane is not in the capability matrix"}
    level, mechanism = row[dimension]
    return {"level": level, "mechanism": mechanism}


def capability_row(lane: Optional[str]) -> Dict[str, Dict[str, str]]:
    """The full row of a lane: every dimension, never a partial map."""
    return {dim: capability_for(lane, dim) for dim in DIMENSIONS}


def unsupported_dimensions(lane: Optional[str]) -> list:
    """The dimensions the lane cannot express, for the record and the later refusal."""
    return [d for d in DIMENSIONS if capability_for(lane, d)["level"] == UNSUPPORTED]


def material_record(
    lane: Optional[str], policy_digest: Optional[str], flags: Any, dispatch_id: str,
) -> Dict[str, Any]:
    """One material record: digest, lane, the capability row and the flags passed.

    ``policy_digest`` None is recorded as ``policy_state: "unresolved"``: the
    caller states its own scope or the legacy path never resolved a policy.
    """
    return {
        "dispatch_id": dispatch_id,
        "lane": lane if isinstance(lane, str) else "unspecified",
        "lane_known": isinstance(lane, str) and lane in _TABLE,
        "policy_digest": policy_digest,
        "policy_state": "resolved" if policy_digest else "unresolved",
        "capabilities": capability_row(lane),
        "unsupported": unsupported_dimensions(lane),
        "flags": list(flags),
    }
