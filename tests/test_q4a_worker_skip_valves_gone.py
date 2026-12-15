"""The two removed per-dispatch skip valves have no effect (config-een-oppervlak PR-Q4).

This is the one test file that still names them: it sets each old name and
proves the scoped default stays scoped and the hook still enforces. Tests that
need the opt-out posture monkeypatch the deciding function instead.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

import worker_permissions
from subprocess_adapter import _build_worker_scope_args

BLANKET = "VNX_WORKER_BLANKET_SKIP"
ENFORCEMENT = "VNX_WORKER_ENFORCEMENT_SKIP"
TRUTHY = ["1", "true", "yes", "on"]


def _load_hook():
    path = REPO / "scripts" / "hooks" / "pretooluse_worker_scope_enforce.py"
    spec = importlib.util.spec_from_file_location("worker_scope_hook_q4a", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("value", TRUTHY)
def test_blanket_skip_name_keeps_the_scoped_default(monkeypatch, value):
    for key in ("VNX_WORKER_SCOPED", "VNX_ENFORCE_WORKER_PERMISSIONS", ENFORCEMENT):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(BLANKET, value)
    assert worker_permissions.worker_scoped_enabled() is True
    argv = _build_worker_scope_args("backend-developer")
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"


@pytest.mark.parametrize("value", TRUTHY)
def test_enforcement_skip_name_keeps_the_hook_enforcing(monkeypatch, tmp_path, value):
    monkeypatch.setenv("VNX_ENFORCE_WORKER_PERMISSIONS", "1")
    monkeypatch.setenv(ENFORCEMENT, value)
    monkeypatch.setenv("VNX_WORKER_ROLE", "quality-engineer")
    monkeypatch.setenv("VNX_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("VNX_DATA_DIR_EXPLICIT", "1")
    monkeypatch.setenv("VNX_STATE_DIR", str(tmp_path / "state"))
    assert worker_permissions.worker_permission_enforcement_enabled() is True
    decision, reason = _load_hook().evaluate(
        {"tool_name": "Bash", "tool_input": {"command": "rm -rf /"}}
    )
    assert decision == "block", reason


def test_no_source_reads_either_name():
    for path in (p for p in (REPO / "scripts").rglob("*.py") if p.is_file()):
        text = path.read_text(encoding="utf-8")
        assert BLANKET not in text and ENFORCEMENT not in text, path
