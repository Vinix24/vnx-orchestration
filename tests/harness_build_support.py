"""Lift the door's harness-builder refusal (ADR-100 A3) for tests of the lane behind it.

These tests use a harness provider to drive door, envelope and receipt plumbing. The refusal
itself is pinned in ``test_dispatch_plan.py``; kimi and codex stay refused here.
"""
from __future__ import annotations

import pytest

import dispatch_plan
from dispatch_spec import Provider


@pytest.fixture
def harness_builder_admitted(monkeypatch):
    refuse = dispatch_plan._provider_reject
    harness = (Provider.DEEPSEEK_HARNESS, Provider.GLM_HARNESS)
    monkeypatch.setattr(
        dispatch_plan, "_provider_reject", lambda p, *on: None if p in harness else refuse(p, *on),
    )
