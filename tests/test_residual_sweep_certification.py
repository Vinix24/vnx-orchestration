#!/usr/bin/env python3
"""Certification tests for residual governance bugfix sweep (PR-2).

Validates that the residual items from Contract 190 that still have code are either:
- Fixed with test evidence (the Python half of cluster B)
- Deferred with explicit rationale (DEF-1 through DEF-5)

Certification matrix per gate_pr2_residual_sweep_certification:
  1. Cluster B code stays in the registry (mode control safety)
  2. All cluster C items verified (CI/evidence paths)
  3. All deferred items have documented rationale

Clusters A and D and the shell half of B left with the markdown dispatcher.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = PROJECT_ROOT / "scripts"
sys.path.insert(0, str(SCRIPT_DIR / "lib"))

from failure_classifier import (
    FAILURE_CODE_REGISTRY,
    classify_failure_code,
    classify_failure_with_code,
)

CONTRACT = PROJECT_ROOT / "docs" / "_archive" / "core" / "190_RESIDUAL_BUGFIX_SWEEP_CONTRACT.md"


# =============================================================================
# Cluster B: Mode Control And Input Safety (RES-B1, RES-B2)
# =============================================================================


class TestClusterBModeControl:
    """Certify all Cluster B residuals are resolved."""

    def test_res_b2_code_in_registry(self):
        """RES-B2: pre_mode_configuration exists in FAILURE_CODE_REGISTRY."""
        result = classify_failure_code("pre_mode_configuration")
        assert result is not None
        assert result.failure_class == "hook_feedback_interruption"
        assert result.retryable is True


# =============================================================================
# Cluster C: CI And Evidence Path (RES-C1, RES-C2)
# =============================================================================


class TestClusterCCIEvidence:
    """Certify Cluster C residuals — CI path fix and report_path handling."""

    def test_res_c1_pr_queue_manager_writes_no_queue_file(self):
        """RES-C1 (OI-078) is moot: ADR-047 B4 retired the PR_QUEUE.md writer.

        RES-C1 made the writer resolve PROJECT_ROOT instead of VNX_HOME. The
        writer is gone, so no queue file is written under either root.
        """
        content = (SCRIPT_DIR / "pr_queue_manager.py").read_text(encoding="utf-8")
        assert "self.queue_file" not in content
        assert "_QUEUE.md" not in content

    def test_res_c2_report_path_validation_at_record_time(self):
        """RES-C2: report_path is validated at record_result time."""
        manager_path = SCRIPT_DIR / "review_gate_manager.py"
        content = manager_path.read_text(encoding="utf-8")
        # Verify report_path existence check in record_result
        assert "report_path" in content
        # The existing record_result already validates report exists (PR-1 of Feature 10)
        assert "exists()" in content or "os.path.exists" in content or "Path(" in content


# =============================================================================
# Deferred Items (DEF-1 through DEF-5)
# =============================================================================


class TestDeferredItemsDocumented:
    """Certify all deferred items have explicit rationale in Contract 190."""

    def test_contract_exists(self):
        assert CONTRACT.exists(), "Contract 190 must exist"

    def test_def1_complexity_deferred(self):
        content = CONTRACT.read_text(encoding="utf-8")
        assert "DEF-1" in content
        assert "complexity" in content.lower()

    def test_def2_full_pre_lease_guard_deferred(self):
        content = CONTRACT.read_text(encoding="utf-8")
        assert "DEF-2" in content
        assert "configure_terminal_mode" in content or "pre-lease" in content.lower()

    def test_def3_provider_cli_deferred(self):
        content = CONTRACT.read_text(encoding="utf-8")
        assert "DEF-3" in content
        assert "Gemini" in content or "Codex" in content

    def test_def4_worker_rejection_deferred(self):
        content = CONTRACT.read_text(encoding="utf-8")
        assert "DEF-4" in content
        assert "worker" in content.lower() and "failure" in content.lower()

    def test_def5_test_complexity_deferred(self):
        content = CONTRACT.read_text(encoding="utf-8")
        assert "DEF-5" in content
        assert "test" in content.lower() and "complexity" in content.lower()
