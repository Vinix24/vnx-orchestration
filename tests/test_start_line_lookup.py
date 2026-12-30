"""V-9: ``start_line_lookup.latest_start_line``, one answer per dispatch from the live ledger (ADR-119)."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import start_line_lookup
from identity_block import LOOKUP_FAILED
from ndjson_io import TORN_TAIL_CLOSED
from start_line_lookup import latest_start_line

def _start(dispatch_id="dlv-1", attempt=1, project_id="proj-a", **extra):
    return json.dumps({"event_type": "dispatch_started", "project_id": project_id, "dispatch_id": dispatch_id,
                       "attempt": attempt, **extra}).encode()

def _find(tmp_path, *lines, tail=b""):
    (tmp_path / "t0_receipts.ndjson").write_bytes(b"".join(line + b"\n" for line in lines) + tail)
    return latest_start_line("proj-a", "dlv-1", tmp_path)

def test_the_highest_attempt_of_exactly_this_key(tmp_path):
    lines = (_start(attempt=2, role="second"), _start(attempt=1), _start(attempt=True), _start(attempt="9"),
             _start("dlv-10", 7), _start("x-dlv-1", 7), _start(project_id="proj-b", attempt=7),
             _start("dlv-2", 7, request={"text": 'names "dlv-1"'}), _start(attempt=9, event_type="dispatch_finished"))
    assert _find(tmp_path, *lines)["role"] == "second"
    assert _find(tmp_path, *lines[4:]) is None

@pytest.mark.parametrize("block", [1, 7, 64, 4096])
def test_a_line_cut_by_a_block_border_is_read_whole(tmp_path, monkeypatch, block):
    monkeypatch.setattr(start_line_lookup, "_BLOCK_BYTES", block)
    assert _find(tmp_path, _start("dlv-0"), _start(attempt=1), _start(attempt=2), _start("dlv-3"))["attempt"] == 2

@pytest.mark.parametrize("broken", [b'{"dispatch_id": "dlv-1", "x', b'{"dispatch_id": "dlv-1'])
def test_a_broken_line_with_this_id_is_a_failed_lookup(tmp_path, broken):
    assert _find(tmp_path, _start(), broken) == LOOKUP_FAILED

@pytest.mark.parametrize("other", [b'{"dispatch_id": "dlv-10", "x', b"no json", b'"dlv-1"', b"[]",
                                   b'{"dispatch_id": "dlv-1", "x' + TORN_TAIL_CLOSED])
def test_a_broken_line_of_another_id_or_closed_debris_is_no_failure(tmp_path, other):
    assert _find(tmp_path, _start(), other)["attempt"] == 1

def test_a_torn_tail_is_no_failure_and_a_whole_last_line_counts(tmp_path):
    assert _find(tmp_path, _start(), tail=_start(attempt=2)[:-4])["attempt"] == 1
    assert _find(tmp_path, _start(), tail=_start(attempt=2))["attempt"] == 2

def test_no_ledger_is_none_and_an_unreadable_one_is_a_failure(tmp_path):
    assert latest_start_line("proj-a", "dlv-1", tmp_path) is None
    assert _find(tmp_path) is None
    (tmp_path / "dir" / "t0_receipts.ndjson").mkdir(parents=True)
    assert latest_start_line("proj-a", "dlv-1", tmp_path / "dir") == LOOKUP_FAILED
    assert latest_start_line("proj-a", "dlv-1", None) == LOOKUP_FAILED
    assert latest_start_line("proj-a", None, tmp_path) is None
