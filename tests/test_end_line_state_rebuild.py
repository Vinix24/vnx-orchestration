"""The end line of a dispatch triggers a rebuild of the T0 state (V-1).

The real publisher is ``dispatch_lifecycle.finalize`` / ``recover``. The trigger
is replaced by a recorder in every test: no real rebuild starts.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

VNX_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(VNX_ROOT / "scripts" / "lib"))
sys.path.insert(0, str(VNX_ROOT / "scripts"))

import dispatch_lifecycle as lifecycle  # noqa: E402
import state_rebuild_trigger  # noqa: E402
from append_receipt_internals import payload  # noqa: E402
from event_outcome_semantics import COMPLETION_EVENT_TYPES  # noqa: E402

PROJECT = "vnx-dev"
DISPATCH = "d-v1"
END_LINE = {
    "timestamp": "2026-10-30T10:00:00Z",
    "event_type": "dispatch_finished",
    "project_id": PROJECT,
    "dispatch_id": DISPATCH,
    "attempt": 1,
    "end_state": "completed",
    "head_sha": "c" * 8,
    "model": "sonnet",
}


@pytest.fixture()
def state_dir(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("VNX_LIFECYCLE_EVENTS", "1")
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture()
def recorded(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(state_rebuild_trigger, "maybe_trigger_state_rebuild",
                        lambda **kwargs: calls.append(kwargs["event_type"]))
    return calls


def _finalize(state_dir: Path) -> lifecycle.LifecycleResult:
    return lifecycle.finalize(
        state_dir=state_dir, project_id=PROJECT, dispatch_id=DISPATCH, attempt=1,
        end_state="completed", end_line=dict(END_LINE))


def _ledger_types(state_dir: Path) -> list:
    text = (state_dir / "t0_receipts.ndjson").read_text(encoding="utf-8")
    return [json.loads(line)["event_type"] for line in text.splitlines()]


def test_the_published_end_line_triggers_one_rebuild(state_dir, recorded):
    _finalize(state_dir)

    assert _ledger_types(state_dir) == ["dispatch_finished"]
    assert recorded == ["dispatch_finished"]


def test_an_already_published_end_triggers_no_second_rebuild(state_dir, recorded):
    _finalize(state_dir)
    _finalize(state_dir)

    assert recorded == ["dispatch_finished"]


def test_recover_of_an_unpublished_end_triggers_the_rebuild(state_dir, recorded, monkeypatch):
    real_project = lifecycle._project
    monkeypatch.setattr(lifecycle, "_project", _fail)
    with pytest.raises(RuntimeError):
        _finalize(state_dir)
    assert recorded == []
    monkeypatch.setattr(lifecycle, "_project", real_project)

    lifecycle.recover(state_dir=state_dir, project_id=PROJECT, dispatch_id=DISPATCH, attempt=1)

    assert recorded == ["dispatch_finished"]


def _fail(*args, **kwargs):
    raise RuntimeError("boom")


def test_a_raising_trigger_leaves_the_line_in_the_ledger(state_dir, monkeypatch, caplog):
    monkeypatch.setattr(state_rebuild_trigger, "maybe_trigger_state_rebuild", _fail)

    result = _finalize(state_dir)

    assert result.status == lifecycle.STATUS_FINALIZED
    assert _ledger_types(state_dir) == ["dispatch_finished"]
    assert "state rebuild trigger failed" in caplog.text


def test_an_unimportable_trigger_leaves_the_line_in_the_ledger(state_dir, monkeypatch):
    monkeypatch.setitem(sys.modules, "state_rebuild_trigger", None)

    assert _finalize(state_dir).status == lifecycle.STATUS_FINALIZED
    assert _ledger_types(state_dir) == ["dispatch_finished"]


@pytest.mark.parametrize(
    "event_type",
    sorted(COMPLETION_EVENT_TYPES) + ["dispatch_promoted", "dispatch_started"])
def test_every_triggering_type_gives_one_call(recorded, event_type):
    payload._maybe_trigger_state_rebuild({"event_type": event_type})

    assert recorded == [event_type]


@pytest.mark.parametrize("event_type", ["report_ingested", "dispatch_governed", "", None])
def test_a_line_that_ends_nothing_gives_no_call(recorded, event_type):
    payload._maybe_trigger_state_rebuild({"event_type": event_type})

    assert recorded == []
