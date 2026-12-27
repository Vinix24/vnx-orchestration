"""A builder that reports blocked or failed is no phantom (OI-3625). Drives ``_govern``."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import append_receipt  # noqa: E402
import gate_findings_bridge  # noqa: E402
from envelope_govern import _govern  # noqa: E402
from envelope_types import EnvelopeSpec, _AdapterResult  # noqa: E402

_BODY = (
    "## Summary\n\nThe work was larger than the line limit of the dispatch, so the "
    "builder stopped as it was told to.\n\n## Changes\n\n- none\n\n"
    "## Verification\n\n- git diff is empty\n\n## Open Items\n\nNone\n"
)


def _govern_report(tmp_path, monkeypatch, report, diff=""):
    """Run ``_govern`` on a success exit; return (result, guard receipts, track blocks)."""
    monkeypatch.delenv("VNX_OVERRIDE_PHANTOM_GUARD", raising=False)
    data_dir, state_dir = tmp_path / "data", tmp_path / "state"
    (data_dir / "unified_reports").mkdir(parents=True)
    state_dir.mkdir()
    spec = EnvelopeSpec(
        dispatch_id="test-declared-001", terminal_id="T1", provider="claude", model="sonnet",
        instruction="do the thing", role="backend-developer", pr_id=None,
        state_dir=state_dir, data_dir=data_dir,
    )
    if report is not None:
        (data_dir / "unified_reports" / f"{spec.dispatch_id}.md").write_text(report, encoding="utf-8")
    result = _AdapterResult(returncode=0, completion_text="stopped", status="success")
    receipts, blocks = [], []
    monkeypatch.setattr(append_receipt, "append_receipt_payload",
                        lambda payload, **kw: receipts.append(payload))
    monkeypatch.setattr(gate_findings_bridge, "record_gate_finding",
                        lambda state, **kw: blocks.append(kw))
    with patch("envelope_govern._archive_dispatch_events", return_value=("", True)), \
            patch("envelope_govern._clear_dispatch_events"), \
            patch("envelope_govern._receipt_exists_for_dispatch", return_value=False), \
            patch("dispatch_worktree_isolation.resolve_consumer_project_root", return_value=tmp_path), \
            patch("governance_emit.emit_dispatch_receipt", MagicMock(return_value=state_dir / "r")):
        # A start before any file time: the report on disk belongs to this attempt.
        _govern(spec, result, datetime(2000, 1, 1), datetime(2000, 1, 1, 0, 1), phantom_diff=diff)
    return result, receipts, blocks


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_declared_failure_is_no_phantom(tmp_path, monkeypatch, status):
    result, receipts, blocks = _govern_report(tmp_path, monkeypatch, f"**Status**: {status}\n\n{_BODY}")
    assert receipts == []
    assert blocks == []
    assert result.governed_status == status


@pytest.mark.parametrize("report", [
    f"**Status**: done\n\n{_BODY}",
    _BODY,
    "**Status**: done\n\nno contract headings",
    "no contract headings and no status",
    None,
], ids=["done", "no-status", "broken-done", "broken", "no-report"])
def test_still_a_phantom(tmp_path, monkeypatch, report):
    result, receipts, blocks = _govern_report(tmp_path, monkeypatch, report)
    assert [r["phantom_rejected"] for r in receipts] == [True]
    assert [b["gate_name"] for b in blocks] == ["phantom_guard"]
    assert result.governed_status == "phantom_rejected"


def test_unreadable_report_declares_nothing(tmp_path):
    from envelope_govern import _guard_status
    result = _AdapterResult(returncode=0, completion_text="", status="success")
    assert _guard_status(result, tmp_path / "absent.md") == "success"


def test_declared_blocked_with_a_diff_changes_nothing(tmp_path, monkeypatch):
    result, receipts, blocks = _govern_report(
        tmp_path, monkeypatch, f"**Status**: blocked\n\n{_BODY}", diff="diff --git a/x b/x\n+y\n")
    assert receipts == [] and blocks == []
    assert result.governed_status == "blocked"
