#!/usr/bin/env python3
"""Tests for residual semantics and classification cleanup (Contract 190).

Validates:
  - RES-A2: duplicate delivery defers
  - RES-B2: pre_mode_configuration failure code in registry
  - RES-D1: empty attempt_id scenario documentable
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPT_DIR / "lib"))

from failure_classifier import (
    FAILURE_CODE_REGISTRY,
    classify_failure_code,
    classify_failure_with_code,
    get_retry_decision,
)


class TestResA2DuplicateDeliveryClassification:
    """RES-A2: duplicate_delivery_prevented event type classification."""

    def test_duplicate_delivery_retry_decision_is_defer(self):
        """pre_duplicate_delivery should have defer retry decision."""
        assert get_retry_decision("pre_duplicate_delivery") == "defer"


class TestResB2PreModeConfigurationCode:
    """RES-B2: pre_mode_configuration failure code exists in registry."""

    def test_code_in_registry(self):
        assert "pre_mode_configuration" in FAILURE_CODE_REGISTRY

    def test_code_classification(self):
        result = classify_failure_code("pre_mode_configuration")
        assert result is not None
        assert result.failure_class == "hook_feedback_interruption"
        assert result.retryable is True

    def test_retry_decision(self):
        assert get_retry_decision("pre_mode_configuration") == "auto_retry"


class TestResD1EmptyAttemptId:
    """RES-D1: Verify the failure code for empty attempt_id is classifiable."""

    def test_delivery_start_no_attempt_classifiable(self):
        """The delivery_start_no_attempt reason should classify via keywords."""
        result = classify_failure_with_code("delivery_start_no_attempt")
        assert result is not None
        assert result.retryable is True
