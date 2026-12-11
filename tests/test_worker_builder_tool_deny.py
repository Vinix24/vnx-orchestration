"""CD-11 (t0-context-diet): claude build workers start without six unused tools.

The deny lives in the worker argv only. The harness seat boundary, whose digest
the sandbox proof record binds to, keeps its own list.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))

import subprocess_adapter  # noqa: E402
from provider_spawns import harness_config_dir  # noqa: E402
from worker_permissions import (  # noqa: E402
    build_claude_scope_args,
    default_code_worker_profile,
    resolve_worker_profile,
)

UNUSED = (
    "Agent", "Workflow", "ScheduleWakeup", "ReportFindings",
    "ListAgents", "ShareOnboardingGuide",
)
STASH_DENY = "Bash(git stash:*)"
ALL_ROLES = sorted(
    __import__("yaml").safe_load(
        (REPO_ROOT / ".vnx" / "worker_permissions.yaml").read_text(encoding="utf-8")
    )["profiles"]
)

PROFILES = {
    "code_worker": default_code_worker_profile,
    "backend_developer": lambda: resolve_worker_profile("backend-developer"),
    "read_only_role": lambda: resolve_worker_profile("security-engineer"),
}


def _flag_value(argv: list, flag: str) -> list:
    assert argv.count(flag) == 1
    return argv[argv.index(flag) + 1].split(",")


@pytest.mark.parametrize("requires_mcp", [False, True])
@pytest.mark.parametrize("name", sorted(PROFILES))
def test_every_worker_denies_the_unused_tools(name, requires_mcp):
    argv = build_claude_scope_args(PROFILES[name](), requires_mcp=requires_mcp)
    denied = _flag_value(argv, "--disallowedTools")
    assert set(UNUSED) | {STASH_DENY} <= set(denied)
    assert len(denied) == len(set(denied))


def test_constant_holds_exactly_the_six():
    import worker_permissions

    assert worker_permissions.BUILDER_UNUSED_TOOLS == UNUSED


@pytest.mark.parametrize("requires_mcp", [False, True])
def test_fallback_argv_equals_scoped_argv(requires_mcp):
    fallback = subprocess_adapter._fallback_scope_args(requires_mcp)
    assert fallback == build_claude_scope_args(
        default_code_worker_profile(), requires_mcp=requires_mcp
    )
    assert set(UNUSED) <= set(_flag_value(fallback, "--disallowedTools"))


@pytest.mark.parametrize("role", ALL_ROLES)
def test_no_allow_list_names_an_unused_tool(role):
    argv = build_claude_scope_args(resolve_worker_profile(role))
    allowed = _flag_value(argv, "--allowedTools") if "--allowedTools" in argv else []
    assert not set(UNUSED) & set(allowed)


def _origin_main_seat_denies() -> tuple:
    """WORKER_CLI_DENIED_TOOLS as origin/main has it; an unreadable ref fails the test."""
    proc = subprocess.run(
        ["git", "show", "origin/main:scripts/lib/worker_permissions.py"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"cannot read origin/main: {proc.stderr}"
    for node in ast.parse(proc.stdout).body:
        if isinstance(node, ast.Assign) and any(
            getattr(target, "id", None) == "WORKER_CLI_DENIED_TOOLS" for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("origin/main has no WORKER_CLI_DENIED_TOOLS assignment")


def test_seat_boundary_and_digest_match_origin_main(monkeypatch):
    template = harness_config_dir.seat_boundary_template()
    digest = harness_config_dir.boundary_digest()

    monkeypatch.setattr(harness_config_dir, "WORKER_CLI_DENIED_TOOLS", _origin_main_seat_denies())
    before = harness_config_dir.seat_boundary_template()

    assert json.dumps(template) == json.dumps(before)
    assert digest == harness_config_dir.boundary_digest(before)
    assert not set(UNUSED) & set(template["tool_denies"])
