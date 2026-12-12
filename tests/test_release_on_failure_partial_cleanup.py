"""Regression tests for Finding 1: release_on_delivery_failure reports cleanup_complete.

When failure_recorded=False but lease_released=True, runtime_core.py must return
cleanup_complete=False, so a partial failure is never read as a clean release.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LIB_DIR = PROJECT_ROOT / "scripts" / "lib"
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from runtime_core import RuntimeCore
from dispatch_broker import DispatchBroker
from lease_manager import LeaseManager
from runtime_coordination import init_schema


# ---------------------------------------------------------------------------
# Python-layer contract: cleanup_complete is False when failure_recorded=False
# ---------------------------------------------------------------------------

def _make_core(tmp_path: Path):
    state_dir = tmp_path / "state"
    dispatch_dir = tmp_path / "dispatches"
    state_dir.mkdir(parents=True)
    dispatch_dir.mkdir(parents=True)
    (Path(state_dir) / ".vnx-project-id").write_text("vnx-dev\n")
    init_schema(state_dir)
    broker = DispatchBroker(str(state_dir), str(dispatch_dir), shadow_mode=False)
    lease_mgr = LeaseManager(state_dir, auto_init=False)
    return RuntimeCore(broker=broker, lease_mgr=lease_mgr), broker, lease_mgr


class TestCleanupCompleteContract:
    """Verify runtime_core.py sets cleanup_complete correctly."""

    def test_cleanup_complete_false_when_failure_recorded_false(self, tmp_path):
        """When broker.deliver_failure raises, failure_recorded=False → cleanup_complete=False."""
        core, broker, lease_mgr = _make_core(tmp_path)
        broker.register("partial-001", "Work", terminal_id="T1")
        lease_result = lease_mgr.acquire("T1", dispatch_id="partial-001")
        generation = lease_result.generation
        delivery = core.delivery_start("partial-001", "T1")
        attempt_id = delivery.attempt_id or ""

        original = broker.deliver_failure

        def _raise(*a, **kw):
            raise RuntimeError("simulated broker error")

        broker.deliver_failure = _raise
        try:
            result = core.release_on_delivery_failure(
                "partial-001", attempt_id, "T1", generation, "tmux failed"
            )
        finally:
            broker.deliver_failure = original

        assert result["failure_recorded"] is False
        assert result["lease_released"] is True
        assert result["cleanup_complete"] is False, (
            "cleanup_complete must be False when failure_recorded is False"
        )
        assert result["failure_error"] is not None

    def test_cleanup_complete_true_when_both_succeed(self, tmp_path):
        """Normal path: both steps succeed → cleanup_complete=True."""
        core, broker, lease_mgr = _make_core(tmp_path)
        broker.register("full-001", "Work", terminal_id="T2")
        lease_result = lease_mgr.acquire("T2", dispatch_id="full-001")
        generation = lease_result.generation
        delivery = core.delivery_start("full-001", "T2")

        result = core.release_on_delivery_failure(
            "full-001", delivery.attempt_id or "", "T2", generation, "tmux failed"
        )

        assert result["failure_recorded"] is True
        assert result["lease_released"] is True
        assert result["cleanup_complete"] is True

    def test_cleanup_complete_false_when_lease_release_fails(self, tmp_path):
        """When lease release fails, cleanup_complete=False regardless of failure_recorded."""
        core, broker, lease_mgr = _make_core(tmp_path)
        broker.register("lease-fail-001", "Work", terminal_id="T1")
        lease_result = lease_mgr.acquire("T1", dispatch_id="lease-fail-001")
        generation = lease_result.generation
        delivery = core.delivery_start("lease-fail-001", "T1")

        stale_generation = generation - 1
        result = core.release_on_delivery_failure(
            "lease-fail-001", delivery.attempt_id or "", "T1",
            stale_generation, "tmux failed"
        )

        assert result["lease_released"] is False
        assert result["cleanup_complete"] is False
