"""ADR-119 decisions 10 and 11: a chained ledger rotates per epoch, and every reader sees archive and live."""
from __future__ import annotations

import gzip
import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts" / "lib"), str(ROOT / "scripts")]

import audit_chain
import chain_epoch_seal
import compact_state as cs
import dispatch_exit
import dispatch_lifecycle as lifecycle
import fabric_audit
import ledger_health
import lifecycle_count
import ndjson_hash_chain as nhc
from append_receipt_internals import lifecycle as contract
from append_receipt_internals.common import AppendReceiptError
from append_receipt_internals.payload import append_receipt_payload
from coordination_db import db_path_from_state_dir
from identity_block import LOOKUP_FAILED
from start_line_lookup import latest_start_line
from test_k9_lifecycle_count import (  # noqa: F401  (the count's own fixtures and real writers)
    PROJECT, START, _begin, _count, _finish, _handover, _hermetic_append, _insert_row, data_dir, git_repo, lifecycle_on,
    state_dir, writer_sha)

CAP = 5
NO_ANCHOR = lambda live_file: None  # git is asked in tests/test_chain_origin_anchor.py


@pytest.fixture()
def ledger(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(cs, "_refuse_a_git_anchor", NO_ANCHOR)
    monkeypatch.setattr(cs, "RECEIPTS_MAX_RECORDS", CAP)
    path = tmp_path / "home" / "proj" / "state" / "t0_receipts.ndjson"
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture()
def store(state_dir, writer_sha, lifecycle_on, monkeypatch) -> Path:
    """The ledger of a full store, with epoch 1 open."""
    monkeypatch.setattr(cs, "_refuse_a_git_anchor", NO_ANCHOR)
    monkeypatch.setattr(cs, "RECEIPTS_MAX_RECORDS", CAP)
    nhc.append_epoch_marker(state_dir / "t0_receipts.ndjson", 1)
    return state_dir / "t0_receipts.ndjson"


def _fill(ledger: Path, count: int = CAP, tag: str = "x") -> None:
    for seq in range(count):
        nhc.append_chained_entry(ledger, {"seq": seq, "tag": tag, "event_type": "task_complete"})


def _due(ledger: Path) -> None:
    """The next step will archive epoch 1."""
    if not ledger.exists():
        nhc.append_epoch_marker(ledger, 1)
    _fill(ledger)
    assert cs.compact_receipts(ledger.parent) == 0
    _fill(ledger)


def _archive(ledger: Path, epoch: int = 1) -> Path:
    return ledger.parent / "archive" / f"t0_receipts_epoch-{epoch:06d}.ndjson.gz"


def _step(ledger: Path, capsys, dry_run: bool = False) -> tuple:
    capsys.readouterr()
    code = cs.compact_receipts(ledger.parent, dry_run=dry_run)
    return code, [json.loads(raw) for raw in capsys.readouterr().err.splitlines() if raw.startswith("{")]


def _damage(archive: Path, how: str) -> None:
    raw = gzip.decompress(archive.read_bytes())
    archive.unlink()
    if how != "missing":
        archive.write_bytes({"unreadable": gzip.compress(raw)[:-12], "line": gzip.compress(raw[:raw[:-1].rindex(b"\n") + 1]),
                             "byte": gzip.compress(raw.replace(b'"seq": 0', b'"seq": 7', 1)), "torn": gzip.compress(raw[:-5]), "empty": b""}[how])


def _freeze(ledger: Path, dispatch_id: str) -> dict:
    """An end intent as ``finalize`` freezes it, before its line is appended."""
    handover = _begin(ledger.parent, dispatch_id)
    line = contract.prepare_end_line(dispatch_exit.build_end_line(
        handover, role=handover.role, end_state="completed", head_sha="c" * 7), ledger_path=ledger)
    path = contract.end_intent_path(ledger.parent, PROJECT, dispatch_id, 1)
    assert contract.write_end_intent(path, contract.build_end_intent(project_id=PROJECT, dispatch_id=dispatch_id,
        attempt=1, end_state="completed", end_line=line, ledger_path=ledger, ledger_offset=ledger.stat().st_size))
    return contract.load_end_intent(path)


class TestEpochRotation:
    def test_10001_chained_lines_rotate_at_the_shipped_limit(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cs, "_refuse_a_git_anchor", NO_ANCHOR)
        ledger = tmp_path / "t0_receipts.ndjson"
        nhc.append_epoch_marker(ledger, 1)
        _fill(ledger, 10_000)
        first = ledger.read_bytes()
        assert first.count(b"\n") == 10_001 and nhc.verify_ledger(ledger) == (True, [], "verified-segmented")
        assert cs.compact_receipts(tmp_path) == 0  # epoch 2 opens; without epoch 1 the live file would be too short
        assert ledger.read_bytes().startswith(first) and not _archive(ledger).exists()
        _fill(ledger, 9_999)
        assert cs.compact_receipts(tmp_path) == 0
        assert gzip.decompress(_archive(ledger).read_bytes()) == first and ledger.read_bytes().count(b"\n") == 10_001
        assert nhc.verify_ledger(ledger) == (True, [], "verified-segmented")

    def test_every_line_stays_once_and_in_order_across_the_seal(self, ledger):
        for seq in range(CAP + 2):
            append_receipt_payload({"timestamp": START, "event_type": "task_complete", "dispatch_id": f"d-{seq}",
                                    "terminal": "T1", "status": "success", "source": "test", "model": "opus",
                                    "provider": "claude"}, receipts_file=str(ledger), skip_enrichment=True)
        written = ledger.read_bytes()
        assert cs.compact_receipts(ledger.parent) == 0  # not sealed: by lines, as it was
        dated, lines = next((ledger.parent / "archive").glob("t0_receipts_2*.gz")), written.splitlines(keepends=True)
        assert (gzip.decompress(dated.read_bytes()), ledger.read_bytes()) == (b"".join(lines[:2]), b"".join(lines[2:]))
        chain_epoch_seal.seal_ledger(ledger)
        assert json.loads(ledger.read_bytes().splitlines()[-1])["prev_epoch_lines"] == CAP
        for turn in range(3):
            _fill(ledger, CAP, str(turn))
            assert cs.compact_receipts(ledger.parent) == 0 and ledger.read_bytes().count(b"\n") >= CAP
        segments = nhc.ledger_segments(ledger)
        assert [(s.kind, s.epoch) for s in segments] == [("dated", None), ("epoch", 0), ("epoch", 1), ("epoch", 2), ("live", 3)]
        assert nhc.verify_ledger(ledger)[0] is True
        everything = b"".join(segment.read() for segment in segments)
        assert everything.startswith(written)
        seen = [(r["tag"], r["seq"]) for r in map(json.loads, everything.splitlines()) if "tag" in r]
        assert seen == [(str(turn), seq) for turn in range(3) for seq in range(CAP)]
        _archive(ledger, 0).unlink()
        assert [v["reason"] for v in nhc.verify_ledger(ledger)[1]] == ["archive_missing"]

    def test_a_crash_between_archive_and_live_file_finishes_on_the_next_run(self, ledger, monkeypatch):
        _due(ledger)
        put = cs._put_bytes

        def _crash_at_the_live_file(path, raw):
            if path == ledger:
                raise KeyboardInterrupt
            put(path, raw)
        with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
            patched.setattr(cs, "_put_bytes", _crash_at_the_live_file)
            cs.compact_receipts(ledger.parent)
        both, archived = ledger.read_bytes(), gzip.decompress(_archive(ledger).read_bytes())
        assert both.startswith(archived) and nhc.verify_ledger(ledger)[0] is True
        assert b"".join(segment.read() for segment in nhc.ledger_segments(ledger)) == both  # no line twice
        assert cs.compact_receipts(ledger.parent) == 0
        assert archived + ledger.read_bytes() == both and nhc.verify_ledger(ledger)[0] is True

    @pytest.mark.parametrize("dry_run", [False, True])
    @pytest.mark.parametrize("content", [gzip.compress(b"other\n"), b"no gzip", b""], ids=["other", "damaged", "empty"])
    def test_another_archive_under_the_name_stops_the_step(self, ledger, capsys, content, dry_run):
        _due(ledger)
        nhc.append_epoch_marker(ledger, 3)
        _archive(ledger).parent.mkdir()
        _archive(ledger).write_bytes(content)
        before = ledger.read_bytes()
        code, events = _step(ledger, capsys, dry_run)
        assert (code, events[-1]["code"]) == (1, "receipts_archive_differs")
        assert (ledger.read_bytes(), _archive(ledger).read_bytes()) == (before, content)

    def test_an_unfinished_v3_start_holds_its_epoch(self, store, capsys):
        handover = _begin(store.parent, "d-held")
        _due(store)
        code, events = _step(store, capsys)
        assert (code, events[-1]["code"]) == (1, "receipts_epoch_held")
        assert events[-1]["unfinished_v3_starts"] == [[PROJECT, "d-held", 1]] and not _archive(store).exists()
        _finish(store.parent, handover)  # its end stands in a later epoch
        assert _step(store, capsys)[0] == 0 and _archive(store).exists()

    def test_a_writer_that_waits_on_the_lock_lands_in_the_live_file(self, ledger, monkeypatch):
        _due(ledger)
        with ledger.open("ab") as handle:
            handle.write(b'{"torn": ')  # closed by the marker, inside epoch 2
        writer, archive_epoch = threading.Thread(target=_fill, args=(ledger, 1, "waited")), cs._archive_epoch

        def _with_a_writer(*args, **kwargs):
            writer.start()
            writer.join(0.2)
            assert writer.is_alive()
            archive_epoch(*args, **kwargs)
        monkeypatch.setattr(cs, "_archive_epoch", _with_a_writer)
        assert cs.compact_receipts(ledger.parent) == 0
        writer.join(30)
        assert json.loads(ledger.read_bytes().splitlines()[-1])["tag"] == "waited"
        assert [list(v)[1] for v in nhc.verify_ledger(ledger)[1]] == ["line_number"] and _archive(ledger).exists()

    @pytest.mark.parametrize("case", ["old_marker", "changed_line"])
    def test_a_ledger_that_may_not_rotate_keeps_its_bytes(self, ledger, capsys, case):
        _due(ledger)
        nhc.append_epoch_marker(ledger, 3)
        lines = [json.loads(raw) for raw in ledger.read_bytes().splitlines()]
        if case == "old_marker":  # the four fields of before ADR-119
            lines = [{k: v for k, v in line.items() if not k.startswith("prev_epoch")} for line in lines]
        else:
            lines[1]["seq"] = 9
        ledger.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        before = ledger.read_bytes()
        code, events = _step(ledger, capsys)
        assert (code, events[-1]["code"]) == (1, "receipts_epoch_not_bound")
        assert ledger.read_bytes() == before and not _archive(ledger).parent.exists()

    def test_a_dry_run_names_every_step_and_writes_nothing(self, ledger, capsys):
        _due(ledger)
        before = ledger.read_bytes()
        dry = _step(ledger, capsys, dry_run=True)
        assert ledger.read_bytes() == before and not _archive(ledger).parent.exists()
        real = _step(ledger, capsys)
        assert [[(e["code"], e.get("live_lines")) for e in events] for _code, events in (dry, real)] == 2 * [
            [("receipts_epoch_opening", None), ("receipts_epoch_archiving", None), ("receipts_epochs_done", CAP + 2)]]

    def test_the_store_argument_names_the_store(self, ledger):
        _fill(ledger, 1)
        for state, code, last in ((ledger.parent, 0, "compact_state_done"), (ledger / "no", 1, "compact_state_no_such_store")):
            proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "compact_state.py"), "--mode", "receipts",
                                   "--state-dir", str(state)], capture_output=True, text=True)
            assert (proc.returncode, json.loads(proc.stderr.splitlines()[-1])["code"]) == (code, last)

    @pytest.mark.parametrize("how,reason", [
        ("missing", "archive_missing"), ("unreadable", "archive_unreadable"), ("byte", "epoch_sha256_mismatch"),
        ("line", "epoch_lines_mismatch"), ("torn", "archive_unreadable"), ("empty", "archive_unreadable"), ("live_gone", "live_missing"), ("live_replaced", "live_without_marker")])
    def test_each_kind_of_damage_is_broken_with_its_own_reason_for_every_caller(self, ledger, monkeypatch, how, reason):
        monkeypatch.setenv("VNX_HASH_CHAIN_REQUIRED", "0")

        def _callers() -> tuple:
            with pytest.raises(SystemExit) as done:
                audit_chain.main(["verify", str(ledger)])
            return (done.value.code, fabric_audit.check_hash_chains(ledger.parents[2], [("proj", "")]).status,
                    ledger_health.check_chain_status(ledger.parent)["status"])
        _due(ledger)
        assert cs.compact_receipts(ledger.parent) == 0 and _callers() == (0, "GREEN", "ok")
        if how.startswith("live"):
            ledger.write_bytes(b"" if how == "live_gone" else b'{"seq": 1}\n')
        else:
            _damage(_archive(ledger), how)
            assert nhc.verify_chain(ledger)[0] is True  # speaks for one file, as before
        ok, violations, status = nhc.verify_ledger(ledger)
        assert (ok, status, next(v["reason"] for v in violations if "reason" in v)) == (False, "broken", reason)
        assert _callers() == (1, "RED", "finding")

    @pytest.mark.parametrize("how", ["unreadable", "missing", "torn", "empty"])
    def test_no_reader_changes_its_answer_after_a_rotation(self, store, git_repo, monkeypatch, how):
        state = store.parent
        monkeypatch.setenv("VNX_PROJECT_ID", PROJECT)
        (state / ledger_health.REGISTER_NAME).write_text(
            "".join(json.dumps({"event": "dispatch_started", "dispatch_id": d}) + "\n" for d in ("d-pair", "d-none")))
        for dispatch_id in ("d-pair", "d-twice", "d-split", "dlv-conflict", "dlv-merged"):
            _insert_row(state, dispatch_id, state="expired" if dispatch_id == "dlv-conflict" else "completed")
            _finish(state, _begin(state, dispatch_id))
        _finish(state, _handover("d-end-only"))
        ends = {line["dispatch_id"]: line for line in map(json.loads, store.read_bytes().splitlines())
                if line.get("event_type") == "dispatch_finished"}
        nhc.append_chained_entry(store, ends["d-twice"])
        with sqlite3.connect(db_path_from_state_dir(state)) as conn:
            conn.execute("UPDATE dispatches SET pr_ref = '#7' WHERE dispatch_id = 'dlv-merged'")
        append_receipt_payload({"timestamp": START, "event_type": "pr_merged", "dispatch_id": "dlv-merged",
                                "project_id": PROJECT, "conclusion": "merged", "source": "test"},
                               receipts_file=str(store), skip_enrichment=True)
        nhc.append_epoch_marker(store, 2)
        nhc.append_chained_entry(store, ends["d-split"])
        _begin(state, "d-live")
        nhc.append_epoch_marker(store, 3)
        _fill(store, CAP - 2)

        def _answers() -> tuple:
            return (_count(state, git_repo), ledger_health.check_receipt_coverage(state),
                    [latest_start_line(PROJECT, d, state) for d in ("d-pair", "d-live", "d-pai")])
        before, merges = _answers(), lifecycle_count.source_rows(state)["merge"]
        assert before[0]["counts"] == {"start_without_end": 1, "end_without_start": 1, "double_end": 2,
                                       "projection_conflict": 1, "provenance_unknown": 0, "total": 5,
                                       "incomplete_identity": before[0]["counts"]["incomplete_identity"]}
        assert before[0]["membership_summary"]["unknown"] == 0 and len(merges) == 1
        assert before[1]["missing_receipt_dispatch_ids"] == ["d-none"] and before[2][0]["dispatch_id"] == "d-pair"
        assert cs.compact_receipts(state) == 0 and b"d-pair" not in store.read_bytes()
        assert _answers() == before and lifecycle_count.source_rows(state)["merge"] == merges

        _damage(_archive(store), how)
        count, receipts, starts = _answers()
        assert (count["status"], receipts["status"]) == ("unmeasured", "SKIPPED_UNVERIFIED")
        assert "epoch-000001" in count["reason"] and "epoch-000001" in receipts["reason"]
        assert starts == [LOOKUP_FAILED, before[2][1], LOOKUP_FAILED]  # a line in the live file opens no archive

    def test_an_intent_frozen_before_a_rotation_publishes_after_it(self, store, monkeypatch):
        document = _freeze(store, "d-late")
        lifecycle._append_end_line(document)  # a stop before the publication
        _due(store)
        assert cs.compact_receipts(store.parent) == 0 and b"d-late" not in store.read_bytes()
        result = lifecycle.recover(state_dir=store.parent, project_id=PROJECT, dispatch_id="d-late", attempt=1)
        assert result.published_at and result.line_status == lifecycle.LINE_ALREADY_IN_LEDGER
        nhc.append_chained_entry(store, json.loads(document["line"]))  # a second one, in the live file
        with pytest.raises(AppendReceiptError, match="carries 2 parseable"):
            lifecycle._verify_the_end_line(store, document)
        opened, read = [], nhc.LedgerSegment.read
        monkeypatch.setattr(nhc.LedgerSegment, "read", lambda self: opened.append(self.kind) or read(self))
        assert lifecycle._find_end_line(store, document) and opened == ["live"]
        _damage(_archive(store), "unreadable")
        with pytest.raises(AppendReceiptError, match="cannot read the ledger"):
            lifecycle._find_end_line(store, dict(document, dispatch_id="d-lat"))  # not known is never "not landed"

    @pytest.mark.parametrize("how", ["torn", "empty"])
    def test_an_archive_that_ends_inside_its_end_line_refuses_a_second_one(self, store, how):
        document = _freeze(store, "d-torn")
        lifecycle._append_end_line(document)
        store.write_bytes(store.read_bytes() + b'{"dispatch_id": "d-torn"')  # a torn tail in the live file is no failure
        assert lifecycle._find_end_line(store, document)["dispatch_id"] == "d-torn"
        store.write_bytes(store.read_bytes().rsplit(b"\n", 1)[0] + b"\n")
        nhc.append_epoch_marker(store, 2)
        _fill(store)
        assert cs.compact_receipts(store.parent) == 0 and b"d-torn" not in store.read_bytes()
        _damage(_archive(store), how)
        before = store.read_bytes()
        with pytest.raises(AppendReceiptError, match="ends inside a line"):
            lifecycle._find_end_line(store, document)
        with pytest.raises(AppendReceiptError, match="ends inside a line"):
            lifecycle.recover(state_dir=store.parent, project_id=PROJECT, dispatch_id="d-torn", attempt=1)
        assert store.read_bytes() == before
