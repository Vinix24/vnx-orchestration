"""R1 (OI-3204): a report that declares ``**Status**: blocked`` lands non-success.

Every test runs the real converter / govern step on a report body written to
disk. The body is the shape of dlv-efed04a44a4a: all four sections present,
every one saying nothing was done.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

SCRIPTS_LIB = Path(__file__).resolve().parent.parent / "scripts" / "lib"
sys.path.insert(0, str(SCRIPTS_LIB))

from dispatch_exit import end_state_for
from envelope_govern import _govern
from envelope_types import EnvelopeSpec, _AdapterResult
from report_body_contract import build_directive
from report_to_receipt_converter import _build_receipt_from_report_core

DID = "dlv-efed04a44a4a"
_SECTIONS = (
    "## Summary\n\nBLOCKED, no measurement made: the inputs could not be read, "
    "so nothing was measured at all.\n\n"
    "## Changes\n\nNone: nothing was changed.\n\n"
    "## Verification\n\nNothing was run: no input could be read.\n\n"
    "## Open Items\n\nThe whole measurement is still open.\n"
)


def _body(status_line: str = "", *, frontmatter: str = "") -> str:
    head = f"---\n{frontmatter}---\n" if frontmatter else ""
    return (
        f"{head}# BLOCKED, no measurement made\n\n"
        f"**Dispatch-ID**: {DID}\n**Model**: sonnet\n**Provider**: claude\n"
        f"{status_line}\n{_SECTIONS}"
    )


def _v1_body(*, status: "str | None", exit_code: int = 0) -> str:
    """A v1-valid frontmatter report (passes the OI-1035 success gate) with the efed body."""
    fm = {
        "schema_version": 1, "dispatch_id": DID, "provider": "claude",
        "sub_provider": "anthropic", "model": "claude-sonnet-4-6",
        "terminal_id": "T1", "pool_id": "headless", "role": "identity_unresolved",
        "task_class": "implementation", "pr_id": "none", "duration_seconds": 12.5,
        "exit_code": exit_code,
        "token_usage": {"input": 1, "output": 1, "cache_read": 0}, "cost_usd": 0.01,
        "route_decision": {"strategy": "default", "selected_provider": "claude",
                           "selected_model": "claude-sonnet-4-6", "reason": "r"},
        "terminal": "T1", "timestamp": "2026-06-01T21:34:16Z",
    }
    if status is not None:
        fm["status"] = status
    return f"---\n{yaml.safe_dump(fm, sort_keys=False)}---\n\n{_SECTIONS}"


@pytest.fixture()
def _branch_pushed(monkeypatch):
    import report_to_receipt_converter as rtc
    monkeypatch.setattr(rtc, "_check_branch_on_origin", lambda _did: True)


def _convert(tmp_path: Path, text: str) -> dict:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    report = tmp_path / f"{DID}.md"
    report.write_text(text, encoding="utf-8")
    receipt = _build_receipt_from_report_core(report, text, state_dir=state)
    assert receipt is not None
    return receipt


@pytest.mark.parametrize("declared", ["blocked", "failed"])
def test_converter_declared_failure_is_non_success_despite_exit_code_zero(
    tmp_path, declared, _branch_pushed,
):
    r = _convert(tmp_path, _v1_body(status=declared, exit_code=0))
    assert r["event_type"] == "task_failed" and r["status"] == "failed"


def test_converter_bold_blocked_is_non_success(tmp_path, _branch_pushed):
    r = _convert(tmp_path, _body("**Status**: blocked\n", frontmatter="exit_code: 0\n"))
    assert r["event_type"] == "task_failed" and r["status"] == "failed"


def test_converter_declared_done_stays_success(tmp_path, _branch_pushed):
    r = _convert(tmp_path, _v1_body(status="done"))
    assert r["status"] == "done" and r["event_type"] == "task_complete"


def test_converter_undeclared_body_valid_still_derives_done(tmp_path):
    r = _convert(tmp_path, _body())
    assert r["status"] == "done" and r.get("status_source") == "report_contract"


def test_converter_declared_done_with_nonzero_exit_stays_non_success(tmp_path, _branch_pushed):
    r = _convert(tmp_path, _v1_body(status="done", exit_code=2))
    assert r["status"] == "failed" and r["event_type"] == "task_failed"


def test_converter_declared_done_with_contract_invalid_stays_non_success(tmp_path, _branch_pushed):
    text = f"**Dispatch-ID**: {DID}\n**Model**: sonnet\n**Status**: done\n\nno sections here\n"
    r = _convert(tmp_path, text)
    assert r["status"] != "done" and r["event_type"] != "task_complete"


def test_directive_asks_for_status_with_its_three_values():
    text = build_directive(DID)
    assert "**Status**: done" in text
    assert "**Status**: blocked" in text
    assert "**Status**: failed" in text
    assert "outside you" in text


# -- the headless govern step (writes dispatch_governed / the receipt) --------


def _spec(tmp_path: Path) -> EnvelopeSpec:
    data, state = tmp_path / "data", tmp_path / "state"
    data.mkdir(), state.mkdir()
    return EnvelopeSpec(
        dispatch_id=DID, terminal_id="T1", provider="claude", model="sonnet",
        instruction="measure", role="research-analyst", pr_id=None,
        state_dir=state, data_dir=data,
    )


def _govern_report(tmp_path: Path, text: str, *, status="success", returncode=0):
    spec = _spec(tmp_path)
    reports = spec.data_dir / "unified_reports"
    reports.mkdir()
    (reports / f"{DID}.md").write_text(text, encoding="utf-8")
    result = _AdapterResult(returncode=returncode, completion_text="x", status=status)
    with patch("envelope_govern._archive_dispatch_events", return_value=("", True)):
        _govern(spec, result, datetime(2026, 12, 9, 12, 0, 0), datetime(2026, 12, 9, 12, 1, 0))
    ledger = spec.state_dir / "t0_receipts.ndjson"
    lines = [json.loads(x) for x in ledger.read_text().splitlines() if x.strip()]
    return spec, result, lines[-1]


@pytest.mark.parametrize("declared", ["blocked", "failed"])
def test_govern_declared_failure_receipt_and_end_state_are_non_success(tmp_path, declared):
    _, result, receipt = _govern_report(tmp_path, _body(f"**Status**: {declared}\n"))
    assert receipt["status"] == declared
    assert result.governed_status == declared
    assert end_state_for(result.governed_status)[0] == "failed"


def test_govern_declared_done_stays_success(tmp_path):
    _, result, receipt = _govern_report(tmp_path, _body("**Status**: done\n"))
    assert receipt["status"] == "success" and result.governed_status is None


def test_govern_undeclared_stays_success(tmp_path):
    _, result, receipt = _govern_report(tmp_path, _body())
    assert receipt["status"] == "success" and result.governed_status is None


def test_govern_declared_done_with_failed_lane_stays_failure(tmp_path):
    _, result, receipt = _govern_report(
        tmp_path, _body("**Status**: done\n"), status="failure", returncode=1)
    assert receipt["status"] == "failure" and result.governed_status is None


def test_govern_declared_done_with_invalid_body_is_contract_invalid(tmp_path):
    text = f"**Dispatch-ID**: {DID}\n**Status**: done\n\nno sections\n"
    _, result, receipt = _govern_report(tmp_path, text)
    assert receipt["status"] == "contract_invalid"
    assert result.governed_status == "contract_invalid"
