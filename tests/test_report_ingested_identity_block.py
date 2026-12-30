"""ADR-119 V-8: ``report_ingested`` takes track, parent and role from the start line of its own attempt.

Provider and model stay what the report names. The environment names another parent and task class in every test.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts" / "lib"), str(ROOT / "scripts")]

import dispatch_start  # noqa: E402
import report_to_receipt_converter as rtc  # noqa: E402
from append_receipt_internals import payload  # noqa: E402
from append_receipt_internals.common import AppendReceiptError  # noqa: E402
from coordination_db import db_path_from_state_dir  # noqa: E402
from report_lifecycle_mode import report_line  # noqa: E402
from report_parser import ReportParser  # noqa: E402

PROJECT, DISPATCH = "proj-alpha", "dlv-v8"
KEY = {"project_id": PROJECT, "dispatch_id": DISPATCH}
PROSE = "research-analyst · READ-ONLY inventaris"
FROM_START = {"track_id": "audit-spoor", "parent_dispatch": "dlv-parent-a", "role": "research-analyst",
              "task_class": "01_code_generation", "tier_from": "low", "tier_to": "high"}
PLANNED = {"provider": "claude", "model": "opus-5-6", "model_raw": "claude-opus-5-6"}
REPORTED = {"provider": "kimi", "model": "sonnet-5-6", "model_raw": "claude-sonnet-5-6"}
NOT_RECORDED = {"track_id": "no-track:not-recorded", "parent_dispatch": "unknown"}
BLOCK = {*FROM_START, *REPORTED, "model_unresolved"}


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    real = payload.append_receipt_payload
    append = lambda receipt, **kw: real(receipt, **{"skip_enrichment": True, **kw})  # noqa: E731
    monkeypatch.setattr(payload, "append_receipt_payload", append)
    monkeypatch.setattr("governance_receipts.append_receipt_payload", append)
    monkeypatch.setattr(payload.facade, "_emit_dispatch_register", lambda receipt: False)
    monkeypatch.setattr(dispatch_start, "process_started_at", lambda _pid: "Mon Nov  2 10:00:00 2026")
    monkeypatch.setattr(dispatch_start, "_now", lambda: "2026-11-02T10:00:00Z")
    monkeypatch.setattr(rtc, "_check_branch_on_origin", lambda _did: True)
    for name, value in {"VNX_PROJECT_ID": PROJECT, "VNX_LEDGER_LIFECYCLE": "1", "VNX_PARENT_DISPATCH": "dlv-parent-b",
                        "VNX_TASK_CLASS": "class-b", "VNX_TIER_FROM": "from-b", "VNX_TIER_TO": "to-b",
                        "VNX_STATE_DIR": str(tmp_path / "state"), "VNX_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(name, value)
    (tmp_path / "state").mkdir()
    return tmp_path / "state"


def ledger(store):
    path = store / "t0_receipts.ndjson"
    return [json.loads(raw) for raw in path.read_text().splitlines()] if path.exists() else []


def seed_start(store, attempt=1, **fields):
    with (store / "t0_receipts.ndjson").open("a") as handle:
        handle.write(json.dumps({"event_type": "dispatch_started", **KEY, "attempt": attempt, "lifecycle_mode": "v3",
                                 "timestamp": f"2026-11-0{attempt}T10:00:00Z", **fields}) + "\n")


def receipt(**fields):
    return {"timestamp": "2026-11-05T10:00:00Z", "event_type": "task_complete", "receipt_kind": "dispatch", **KEY,
            "status": "success", "role": PROSE, "provider": "kimi", "model": "claude-sonnet-5-6", **fields}


def append(store, line):
    payload.append_receipt_payload(line, receipts_file=str(store / "t0_receipts.ndjson"))
    return ledger(store)[-1]


def book(store, **fields):
    return append(store, report_line(receipt(**fields), state_dir=store))


def block(line):
    assert line["event_type"] == "report_ingested"
    return {name: value for name, value in line.items() if name in BLOCK}


@pytest.mark.parametrize("own", [{}, {"parent_dispatch": "dlv-parent-c", "track_id": "other"}])
def test_the_start_line_gives_the_block_and_the_report_its_model(store, own):
    seed_start(store, **FROM_START, **PLANNED)
    assert block(book(store, **own)) == {**FROM_START, **REPORTED}


def test_a_start_line_from_before_the_block_gives_its_role(store):
    seed_start(store, role="research-analyst")
    assert block(book(store)) == {**NOT_RECORDED, "role": "research-analyst", **REPORTED}


def test_each_attempt_has_the_parent_of_its_own_start_line(store):
    for attempt in (1, 2):
        seed_start(store, attempt, **{**FROM_START, "parent_dispatch": f"dlv-parent-{attempt}"})
    assert [book(store, attempt=n)["parent_dispatch"] for n in (1, 2)] == ["dlv-parent-1", "dlv-parent-2"]


def test_a_dispatch_known_by_its_row_only_still_lands(store):
    with sqlite3.connect(db_path_from_state_dir(store)) as conn:
        conn.execute("CREATE TABLE dispatches (dispatch_id, project_id, metadata_json, attempt_count)")
        conn.execute("INSERT INTO dispatches VALUES (?, ?, ?, 1)", (DISPATCH, PROJECT, '{"lifecycle_mode": "v3"}'))
    conn.close()
    assert block(book(store)) == {**NOT_RECORDED, "role": "unknown", **REPORTED}


@pytest.mark.parametrize("model, code", [
    (None, "missing_model"), ("", "missing_model"), ("unknown", "missing_model"),
    ("the model that ran this", "invalid_model_shape")])
def test_a_report_without_a_model_is_refused_and_never_gets_the_planned_one(store, model, code):
    seed_start(store, **FROM_START, **PLANNED)
    before = ledger(store)
    with pytest.raises(AppendReceiptError) as refused:
        book(store, model=model)
    assert refused.value.code == code and ledger(store) == before


def test_an_unknown_but_well_formed_model_lands_with_the_flag(store):
    seed_start(store, **FROM_START, **PLANNED)
    line = book(store, model="new-model-9")
    assert (line["model"], line["model_raw"], line["model_unresolved"]) == ("new-model-9", "new-model-9", True)


def test_a_legacy_receipt_is_the_same_object_with_the_same_content(store):
    legacy = receipt()
    assert report_line(legacy, state_dir=store) is legacy and legacy == receipt()


@pytest.mark.parametrize("writer", ["converter", "parser"])
def test_both_writers_book_the_block_of_the_start_line_the_door_wrote(store, writer):
    spec, report = store.parent / "spec.json", store.parent / "reports" / f"{DISPATCH}.md"
    spec.write_text("{}")
    dispatch_start.begin(**KEY, role="research-analyst", base_sha="b1", spec_file=spec, target_slot="ephemeral",
                         state_dir=store, identity={**FROM_START, "provider": "claude", "model": "claude-opus-5-6"})
    report.parent.mkdir()
    report.write_text(
        f"---\ndispatch_id: {DISPATCH}\nproject_id: {PROJECT}\nprovider: kimi\nmodel: claude-sonnet-5-6\nrole: {PROSE}\n"
        "status: success\n---\n\n## Summary\n\nThe inventory of the ledger readers is complete and on disk.\n\n"
        "## Changes\n\n- a.py: read\n\n## Verification\n\npytest tests/: 4 passed\n\n## Open Items\n\nNone\n", encoding="utf-8")
    if writer == "converter":
        _result, outcome = rtc._convert_one_detailed(report, receipts_file=str(store / "t0_receipts.ndjson"))
        assert outcome == "appended"
    else:
        run = subprocess.run([sys.executable, str(ROOT / "scripts" / "report_parser.py"), str(report)],
                             capture_output=True, text=True, env=dict(os.environ), timeout=120)
        assert run.returncode == 0, run.stderr
        append(store, json.loads(run.stdout))
    assert block(ledger(store)[-1]) == {**FROM_START, **REPORTED}


def test_a_receipt_made_from_a_report_has_a_terminal_and_no_track(tmp_path):
    report = tmp_path / "dlv-v11.md"
    report.write_text("# Report: Lane letter\n**Dispatch-ID**: dlv-v11\n**Terminal**: T1\n**Track**: audit-spoor\n"
                      "**Model**: opus\n**Provider**: claude\n**Date**: 2026-11-05T10:00:00Z\n\n## Summary\nDone.\n")
    line = ReportParser().parse_report(str(report))
    assert (line["dispatch_id"], line["terminal"]) == ("dlv-v11", "T1")
    assert "track" not in line
