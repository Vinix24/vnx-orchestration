"""A build of the T0 state does not take the ledger in one piece (OI-3658).

Six places read ``t0_receipts.ndjson``; each reads it line by line or from the end,
and ``build_open_outcomes`` leaves its heaviest fields out. All ids are invented.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

_REPO = Path(__file__).resolve().parents[1]
for _p in (_REPO / "scripts", _REPO / "scripts" / "lib"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import build_t0_state as bts
import contract_invalid_ledger as cil
import open_outcomes as oo
import track_reconciler as tr

PROJECT = "proj-a"
OTHER = "proj-b"
NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
HEAVY = ("quality_advisory", "terminal_snapshot", "request", "verdict", "preflight_gates")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VNX_PROJECT_ID", PROJECT)
    monkeypatch.delenv("VNX_USE_CENTRAL_DB", raising=False)
    monkeypatch.setattr(tr, "_load_merged_prs_from_gh", lambda *a, **k: set())
    monkeypatch.setattr(bts, "_now_utc", lambda: NOW)


def _records(heavy: bool) -> List[Dict[str, Any]]:
    def line(did: str, status: str = "success", event: str = "task_complete",
             project: str = PROJECT, **kw: Any) -> Dict[str, Any]:
        record = {"event_type": event, "receipt_kind": "dispatch", "dispatch_id": did,
                  "status": status, "timestamp": "2026-10-01T11:30:00Z",
                  "project_id": project, **kw}
        if heavy:
            record.update({name: {"note": f"{name} of {did}"} for name in HEAVY})
        return record

    return [
        line("d-accept", report_file="d-accept.md",
             verification={"method": "pytest", "tests_run": 2, "tests_failed": 0}),
        line("d-reject", "failure"),
        line("d-reject", "failure", project=OTHER),
        line("d-invalid", "contract_invalid", provider="kimi"),
        line("d-merged", event="pr_merged", pr_number=41),
        line("d-gate", event="review_gate_request"),
        line("d-test", "failure", source="pytest"),
        line("", "failure"),
    ]


def _store(root: Path, heavy: bool = True) -> Path:
    state = root / "state"
    state.mkdir(parents=True)
    body = "".join(json.dumps(r) + "\n" for r in _records(heavy))
    (state / "t0_receipts.ndjson").write_text("\nnot json\n" + body + '{"torn":', encoding="utf-8")
    return state


def _answers(state: Path) -> Dict[str, Any]:
    """The answer of each of the six places; an ``OSError`` is its class name."""
    ledger = state / "t0_receipts.ndjson"
    places = {
        "merged": lambda: tr._load_merged_pr_numbers(state, state),
        "queues": lambda: bts._build_queues(state / "dispatches", state)["completed_last_hour"],
        "ids": lambda: bts._receipt_dispatch_ids(ledger),
        "contract": lambda: cil.build_contract_invalid_summary(ledger, now=NOW, project_id=PROJECT),
        "recent": lambda: bts._build_recent_receipts(state, project_id=PROJECT),
        "open": lambda: oo.build_open_outcomes(state, project_id=PROJECT, now=NOW),
    }
    answers: Dict[str, Any] = {}
    for name, place in places.items():
        try:
            answers[name] = place()
        except OSError as exc:
            answers[name] = type(exc).__name__
    return answers


@pytest.mark.parametrize("place", ["merged", "queues", "ids", "contract", "recent"])
def test_a_reader_does_not_take_the_ledger_in_one_piece(place, tmp_path, monkeypatch):
    state = _store(tmp_path)
    ledger = state / "t0_receipts.ndjson"
    real = Path.read_text

    def refuse(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.name == "t0_receipts.ndjson":
            raise AssertionError("the ledger was read in one piece")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse)
    call = {
        "merged": lambda: tr._load_merged_pr_numbers(state, state),
        "queues": lambda: bts._build_queues(state / "dispatches", state),
        "ids": lambda: bts._receipt_dispatch_ids(ledger),
        "contract": lambda: cil.build_contract_invalid_summary(ledger, now=NOW),
        "recent": lambda: bts._build_recent_receipts(state, project_id=PROJECT),
    }[place]
    assert call()


def test_open_outcomes_get_no_heavy_field(tmp_path, monkeypatch):
    state = _store(tmp_path)
    given: List[Dict[str, Any]] = []
    real = oo.open_outcome_items

    def record_input(receipts, decisions, **kwargs):
        given.extend(receipts)
        return real(receipts, decisions, **kwargs)

    monkeypatch.setattr(oo, "open_outcome_items", record_input)
    assert oo.build_open_outcomes(state, project_id=PROJECT, now=NOW)["available"]
    assert len(given) == len(_records(True))
    assert not [name for record in given for name in HEAVY if name in record]


def test_the_answers_are_the_same_with_and_without_the_heavy_fields(tmp_path):
    with_fields = _answers(_store(tmp_path / "with"))
    without = _answers(_store(tmp_path / "without", heavy=False))
    assert with_fields == without
    assert with_fields["merged"] == frozenset({41})
    assert with_fields["queues"] > 0
    assert "d-gate" in with_fields["ids"]
    assert with_fields["contract"]["total"] == 1
    assert {r["dispatch_id"] for r in with_fields["recent"]} >= {"d-accept", "d-reject"}
    assert "d-reject" in {i["dispatch_id"] for i in with_fields["open"]["items"]}


@pytest.mark.parametrize("name", HEAVY)
def test_a_magicmock_in_a_dropped_field_still_marks_test_noise(name, tmp_path):
    record = {"event_type": "task_complete", "receipt_kind": "dispatch", "dispatch_id": "d-noise",
              "status": "failure", "timestamp": "2026-10-01T11:30:00Z", "project_id": PROJECT,
              name: {"value": "<MagicMock id=1>"}}
    (tmp_path / "t0_receipts.ndjson").write_text(json.dumps(record) + "\n", encoding="utf-8")
    assert oo.build_open_outcomes(tmp_path, project_id=PROJECT, now=NOW)["total"] == 0


def test_an_absent_ledger_answers_as_before(tmp_path):
    answers = _answers(tmp_path)
    assert answers["merged"] == frozenset()
    assert answers["queues"] == 0
    assert answers["ids"] == set()
    assert answers["contract"]["total"] == 0
    assert answers["recent"] == []
    assert (answers["open"]["available"], answers["open"]["total"]) == (True, 0)


def test_an_unreadable_ledger_answers_as_before(tmp_path):
    (tmp_path / "t0_receipts.ndjson").mkdir()  # exists, and every read of it is an OSError
    answers = _answers(tmp_path)
    assert answers["merged"] == frozenset()
    assert answers["queues"] == 0
    assert answers["ids"] == "IsADirectoryError"
    assert answers["contract"]["total"] == 0
    assert answers["recent"] == []
    assert answers["open"]["available"] is False


def test_a_read_that_fails_part_way_gives_no_partial_contract_count(tmp_path, monkeypatch):
    state = _store(tmp_path)

    def one_line_then_fail(path):
        yield json.dumps({"status": "contract_invalid", "dispatch_id": "d-one"})
        raise OSError("read failed")

    monkeypatch.setattr(cil, "iter_text_lines", one_line_then_fail)
    summary = cil.build_contract_invalid_summary(state / "t0_receipts.ndjson", now=NOW)
    assert summary["total"] == 0 and summary["by_provider"] == {}
