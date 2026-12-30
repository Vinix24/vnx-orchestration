"""V-10: a merge line names the track, the parent and the role of its dispatch (ADR-119 decision 2)."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path[:0] = [str(SCRIPTS / "lib"), str(SCRIPTS)]

import gate_identity
import pr_merge
from append_receipt_internals import payload as append_payload

# scripts/ has a module of the same name, so this one is loaded by its file under a name of its own.
_SPEC = importlib.util.spec_from_file_location("v10_lib_intelligence_backfill", SCRIPTS / "lib" / "intelligence_backfill.py")
lib_backfill = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(lib_backfill)

DID = "dlv-merged"
MERGED = {"track_id": "track-x", "parent_dispatch": "dlv-parent", "role": "backend-developer"}
START = {"event_type": "dispatch_started", "project_id": "proj-a", "dispatch_id": DID, "attempt": 1,
         "provider": "claude", "model": "opus", "model_raw": "claude-opus", **MERGED}


def _nothing(reason):
    return {"track_id": f"no-track:{reason}", "parent_dispatch": "unknown", "role": "unknown"}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    state = tmp_path / ".vnx-data" / "proj-a" / "state"
    state.mkdir(parents=True)
    monkeypatch.setenv("VNX_PROJECT_ID", "proj-a")
    monkeypatch.setenv("VNX_STATE_DIR", str(state))
    monkeypatch.setenv("VNX_DATA_DIR", str(state.parent))
    monkeypatch.setenv("VNX_PARENT_DISPATCH", "dlv-of-this-process")  # never on a merge line
    monkeypatch.setattr(append_payload, "resolve_central_data_dir", lambda _project: state.parent)
    return state / "t0_receipts.ndjson"


def _start(ledger, *without, **changes):
    line = {name: value for name, value in {**START, **changes}.items() if name not in without}
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line) + "\n")


def _merge(ledger, dispatch_id=DID):
    """Book one merge as the door does and return its line; the merge itself is always reported as booked."""
    result = {}
    pr_merge._write_merged_receipt(
        result, pr_number=42, dispatch_id=dispatch_id, merge_method="squash", pr_title="feat: x",
        branch=f"dispatch/{DID}", receipts_file=str(ledger), merge_tree={"merge_sha": "c" * 40})
    assert result == {"receipt_status": "appended", "receipt_ok": True}
    line = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
    assert (line["event_type"], line["merge_sha"]) == ("pr_merged", "c" * 40)
    assert not {"provider", "model", "model_raw", "model_unresolved"} & set(line)
    assert line.get("dispatch_id", "") == dispatch_id
    return line


def _block(line):
    return {name: line.get(name) for name in MERGED}


def test_every_field_comes_from_the_start_line_in_one_read(ledger, monkeypatch):
    calls, real = [], gate_identity.latest_start_line
    monkeypatch.setattr(gate_identity, "latest_start_line", lambda *a: calls.append(a) or real(*a))
    _start(ledger)
    line = _merge(ledger)
    assert _block(line) == MERGED
    assert line["project_id"] == "proj-a"
    assert calls == [("proj-a", DID, ledger.parent)]


def test_a_start_line_from_before_the_block_is_not_recorded(ledger):
    _start(ledger, *MERGED)
    assert _block(_merge(ledger)) == _nothing("not-recorded")


def test_the_start_line_of_a_near_identical_dispatch_or_another_project_is_not_used(ledger):
    _start(ledger, dispatch_id=DID + "-r2")
    _start(ledger, project_id="proj-b")
    assert _block(_merge(ledger)) == _nothing("not-recorded")


def test_without_a_dispatch_id_the_ledger_is_not_read(ledger, monkeypatch):
    calls = []
    monkeypatch.setattr(gate_identity, "latest_start_line", lambda *a: calls.append(a))
    _start(ledger)
    line = _merge(ledger, "")
    assert _block(line) == _nothing("no-dispatch")
    assert "dispatch_id" not in line
    assert calls == []


def test_a_ledger_that_cannot_be_read_still_gets_its_merge_line(ledger):
    ledger.write_text(f'{{"dispatch_id": "{DID}", broken\n', encoding="utf-8")
    assert _block(_merge(ledger)) == _nothing("lookup-failed")


def test_a_lookup_that_raises_still_gets_its_merge_line(ledger, monkeypatch):
    def broken(*_args):
        raise RuntimeError("no state dir")

    monkeypatch.setattr(gate_identity, "latest_start_line", broken)
    assert _block(_merge(ledger)) == _nothing("lookup-failed")


def test_the_highest_attempt_wins_whatever_the_order(ledger):
    _start(ledger, attempt=2)
    _start(ledger, attempt=1, track_id="track-old", parent_dispatch="none", role="planner")
    assert _block(_merge(ledger)) == MERGED


def test_an_unknown_role_on_a_merge_line_does_not_replace_the_real_one(tmp_path):
    ledger = tmp_path / "t0_receipts.ndjson"
    lines = [START, {"event_type": "pr_merged", "dispatch_id": DID, "role": "unknown"}]
    ledger.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    assert lib_backfill._load_receipt_roles(ledger) == {DID: "backend-developer"}
