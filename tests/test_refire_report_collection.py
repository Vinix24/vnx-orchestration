"""A second attempt of a dispatch brings its own report into the store (OI-3336, OI-3323)."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path[:0] = [str(SCRIPTS / "lib"), str(SCRIPTS)]

import dispatch_envelope as de  # noqa: E402
import lane_publication as lp  # noqa: E402
from envelope_types import EnvelopeSpec, _AdapterResult  # noqa: E402
from governance_emit import emit_unified_report  # noqa: E402

DID = "dlv-refire01"
START = datetime.fromtimestamp(2_000_000_000, tz=timezone.utc)
OLD, NEW = START.timestamp() - 600, START.timestamp() + 5
BODY = ("## Summary\n\n{} delivered the whole change with full coverage and every check green.\n\n"
        "## Changes\n\n- a.py\n\n## Verification\n\n- pytest ok\n\n## Open Items\n\n- [ ] one item\n")
FIRST, SECOND = BODY.format("Attempt one"), BODY.format("Attempt two")


@pytest.fixture
def d(tmp_path):
    wt, out = tmp_path / "wt", tmp_path / "data" / "unified_reports"
    (wt / ".vnx" / "report").mkdir(parents=True)
    out.mkdir(parents=True)
    return SimpleNamespace(wt=wt, rep=wt / ".vnx" / "report", data=tmp_path / "data", out=out, tmp=tmp_path)


def seed(folder, text, mtime, suffix=".md", name=DID):
    path = folder / f"{name}{suffix}"
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def collect(d, **kw):
    return lp.collect_report(dispatch_id=DID, wt_path=d.wt, data_dir=d.data, **kw)


@pytest.mark.parametrize("suffix", [".md", ".junit.xml"])
def test_second_attempt_takes_the_place_and_keeps_the_first_bytes(d, suffix):
    seed(d.out, "first", OLD, suffix)
    seed(d.rep, "second", NEW, suffix)
    collect(d, attempt_started_at=START)
    assert (d.out / f"{DID}{suffix}").read_bytes() == b"second"
    assert (d.out / f"{DID}.attempt-1{suffix}").read_bytes() == b"first"
    seed(d.out, "again", OLD, suffix)
    collect(d, attempt_started_at=START)
    assert (d.out / f"{DID}.attempt-1{suffix}").read_bytes() == b"first"
    assert (d.out / f"{DID}.attempt-2{suffix}").read_bytes() == b"again"


@pytest.mark.parametrize("mtime,kw", [(NEW, {"attempt_started_at": START}), (OLD, {})])
def test_report_of_this_attempt_or_without_a_start_stays(d, mtime, kw):
    seed(d.out, "kept", mtime)
    seed(d.rep, "copy", NEW)
    assert collect(d, **kw) == []
    assert [(p.name, p.read_text()) for p in d.out.iterdir()] == [(f"{DID}.md", "kept")]


@pytest.mark.parametrize("store", ["earlier", None])
def test_source_of_an_earlier_attempt_is_not_collected(d, store, caplog):
    paths = [seed(d.rep, "stale", OLD)] + ([seed(d.out, "first", OLD)] if store else [])
    before = [(p.read_bytes(), p.stat().st_mtime) for p in paths]
    with caplog.at_level(logging.WARNING):
        assert collect(d, attempt_started_at=START) == []
    assert [(p.read_bytes(), p.stat().st_mtime) for p in paths] == before
    assert list(d.out.iterdir()) == paths[1:]
    assert [r.getMessage() for r in caplog.records] == [
        f"lane report collection refused {DID}.md dispatch={DID}: before_attempt"]


def test_each_suffix_is_judged_on_its_own(d):
    seed(d.rep, "stale", OLD)
    seed(d.rep, "new", NEW, ".junit.xml")
    assert collect(d, attempt_started_at=START) == [f"{DID}.junit.xml"]
    assert [p.name for p in d.out.iterdir()] == [f"{DID}.junit.xml"]


def test_without_a_start_an_old_source_is_collected(d):
    seed(d.rep, "stale", OLD)
    assert collect(d) == [f"{DID}.md"]


def test_first_attempt_is_a_plain_copy(d):
    seed(d.rep, "second", NEW)
    assert collect(d, attempt_started_at=START) == [f"{DID}.md"]
    assert [(p.name, p.read_text()) for p in d.out.iterdir()] == [(f"{DID}.md", "second")]


@pytest.mark.parametrize("broken", ["move", "mtime"])
def test_failed_move_or_unreadable_time_loses_nothing_and_warns(d, broken, caplog):
    old, new = seed(d.out, "first", OLD), seed(d.rep, "second", NEW)
    real_link, real_stat = os.link, Path.stat

    def link(src, dst, *a, **kw):
        if broken == "move" and ".attempt-" in str(dst):
            raise PermissionError("no")
        return real_link(src, dst, *a, **kw)

    def stat(self, *a, **kw):
        if broken == "mtime" and self == old:
            raise PermissionError("no")
        return real_stat(self, *a, **kw)

    with patch("os.link", link), patch.object(Path, "stat", stat), caplog.at_level(logging.WARNING):
        assert collect(d, attempt_started_at=START) == []
    assert (old.read_text(), new.read_text()) == ("first", "second")
    assert [r for r in caplog.records if r.name == "governance_emit" and r.levelno == logging.WARNING]


def test_attempt_without_a_report_gets_the_wrapper_and_keeps_the_old_one(d):
    seed(d.out, FIRST, OLD)
    path = emit_unified_report(DID, "T1", "claude", "x", "wrapper text", None, 1.0, d.data, attempt_started_at=START)
    assert "wrapper text" in path.read_text()
    assert (d.out / f"{DID}.attempt-1.md").read_text() == FIRST


def test_pre_push_note_never_freshens_an_earlier_report(d):
    old = seed(d.out, FIRST, OLD)
    published = SimpleNamespace(pre_push="dirty", pre_push_lines=["red"])
    de._append_pre_push_report(d.data, DID, published, START)
    assert (old.read_text(), old.stat().st_mtime) == (FIRST, OLD)


def test_whole_lane_books_the_second_attempt_as_success(d):
    state = d.tmp / "state"
    state.mkdir()
    seed(d.out, "## Response\n\nNot started\n", 1_000_000_000)
    spec = EnvelopeSpec(dispatch_id=DID, terminal_id="T1", provider="claude", model="sonnet", instruction="x",
                        role="backend-developer", pr_id=None, state_dir=state, data_dir=d.data)

    def worker():
        seed(d.rep, SECOND, 4_000_000_000)  # during the attempt, whatever the clock says
        return _AdapterResult(returncode=0, completion_text="done", status="success")

    lane_exit = SimpleNamespace(govern=lambda *a, **kw: de._govern(*a, **kw), close=lambda result: None)
    with patch.object(de, "_capture_remote_url", return_value=None), \
            patch.object(de, "_resolve_phantom_diff", return_value=None), \
            patch.object(de, "_enforce_push_pr", side_effect=lambda **kw: kw["result"]), \
            patch("envelope_govern._archive_dispatch_events", return_value=("", True)), \
            patch("envelope_govern._clear_dispatch_events"), \
            patch("dispatch_worktree_isolation.resolve_consumer_project_root", return_value=d.tmp):
        de._work_then_govern(lane_exit, SimpleNamespace(dispatch_id=DID, work_ref=None, provider="claude"), spec, worker,
                             lane_word="headless", state_dir=state, wt_path=d.wt, project_root=d.tmp,
                             base_ref="origin/main", target_branch="b", target_remote_head=None,
                             skip_pr=True, integrity=None)
    receipts = [json.loads(x) for x in (state / "t0_receipts.ndjson").read_text().splitlines()]
    assert [r["status"] for r in receipts] == ["success"]
    assert (d.out / f"{DID}.md").read_text() == SECOND


def test_converter_and_receipt_processor_skip_a_sidecar(d):
    from report_to_receipt_converter import convert_report_to_receipt
    side = seed(d.out, f"**Dispatch-ID**: {DID}\n**Model**: sonnet\n\n{FIRST}", OLD, ".attempt-1.md")
    ledger = d.tmp / "t0_receipts.ndjson"
    assert convert_report_to_receipt(side, receipts_file=str(ledger)) is None
    assert side.exists() and not ledger.exists()
    script = ('log() { :; }; _sha256() { echo h; }; PROCESSED_HASHES=/dev/null; _SPR_TOO_OLD_LOGGED=" "; '
              'source "$1"; should_process_report "$2" 0')
    rp = SCRIPTS / "lib" / "receipt_processor" / "rp_dedup.sh"
    plain = seed(d.out, FIRST, OLD)
    codes = [subprocess.run(["bash", "-c", script, "_", str(rp), str(p)]).returncode for p in (side, plain)]
    assert codes == [1, 0]


def test_open_item_extraction_and_trigger_skip_a_sidecar(d, monkeypatch, capsys):
    import extract_open_items as ex
    import headless_trigger as ht
    seed(d.out, FIRST, OLD, ".attempt-1.md")
    seed(d.out, SECOND, NEW)
    monkeypatch.setattr(ex, "REPORTS_DIR", d.out)
    monkeypatch.setattr(ex, "PROCESSED_FILE", d.tmp / "processed.json")
    monkeypatch.setattr(sys, "argv", ["extract_open_items.py", "--dry-run"])
    ex.main()
    assert "Total items found: 1\n" in capsys.readouterr().out
    seen = []
    monkeypatch.setattr(ht, "trigger_headless_t0", lambda *a: seen.extend(a[1]))
    ht.ReportWatcher(d.out, d.tmp, ht.TriggerState(), True)._handle_new_report()
    assert seen == [str(d.out / f"{DID}.md")]


HEADER = f"**Dispatch-ID**: {DID}\n\n"


def _attempt_one(d):
    """A first attempt with a report and 7 passed tests, collected and then dated before START."""
    xml = f'<testsuite name="{DID}" tests="7" failures="0" errors="0" skipped="0"/>'
    seed(d.rep, HEADER + FIRST, NEW)
    seed(d.rep, xml, NEW, ".junit.xml")
    collect(d, attempt_started_at=START)
    for path in d.out.iterdir():
        os.utime(path, (OLD, OLD))
    for path in d.rep.iterdir():
        path.unlink()
    return xml


@pytest.mark.parametrize("report_in", ["worktree", "store"])
def test_second_report_is_not_verified_with_the_first_junit(d, report_in, monkeypatch):
    from envelope_govern_support import _verification_from_report
    monkeypatch.setenv("VNX_JUNIT_COUNTS", "1")
    xml = _attempt_one(d)
    assert _verification_from_report(d.out / f"{DID}.md")["tests_passed"] == 7
    seed(d.rep if report_in == "worktree" else d.out, HEADER + SECOND, NEW)
    collect(d, attempt_started_at=START)
    record = _verification_from_report(d.out / f"{DID}.md")
    assert (record["count_source"], record["tests_passed"]) == ("report_text", None)
    assert not (d.out / f"{DID}.junit.xml").exists()
    assert (d.out / f"{DID}.attempt-1.junit.xml").read_text() == xml


@pytest.mark.parametrize("brought", [".junit.xml", None])
def test_second_attempt_without_a_report(d, brought):
    xml = _attempt_one(d)
    if brought:
        seed(d.rep, "second", NEW, brought)
    collect(d, attempt_started_at=START)
    assert (d.out / f"{DID}.md").read_text() == HEADER + FIRST
    assert (d.out / f"{DID}.junit.xml").read_text() == ("second" if brought else xml)
    assert (d.out / f"{DID}.attempt-1.junit.xml").exists() is bool(brought)


def _dead_attempt(d):
    return emit_unified_report(DID, "T1", "claude", "x", "wrapper text", None, 1.0, d.data, attempt_started_at=START)


@pytest.mark.parametrize("first_report", [True, False])
def test_dead_second_attempt_does_not_count_the_first_junit(d, first_report, monkeypatch):
    from envelope_govern_support import _verification_from_report
    monkeypatch.setenv("VNX_JUNIT_COUNTS", "1")
    xml = _attempt_one(d)
    if not first_report:
        (d.out / f"{DID}.md").unlink()
    record = _verification_from_report(_dead_attempt(d))
    assert (record["count_source"], record["tests_passed"]) == ("report_text", None)
    assert not (d.out / f"{DID}.junit.xml").exists()
    assert (d.out / f"{DID}.attempt-1.junit.xml").read_text() == xml


def test_dead_attempt_keeps_and_counts_the_junit_it_brought(d, monkeypatch):
    from envelope_govern_support import _verification_from_report
    monkeypatch.setenv("VNX_JUNIT_COUNTS", "1")
    xml = _attempt_one(d)
    seed(d.rep, xml.replace('tests="7"', 'tests="3"'), NEW, ".junit.xml")
    collect(d, attempt_started_at=START)
    os.utime(d.out / f"{DID}.junit.xml", (NEW, NEW))  # START is in the future: date the copy inside the attempt
    record = _verification_from_report(_dead_attempt(d))
    assert (record["count_source"], record["tests_passed"]) == ("junit_worker", 3)
    assert (d.out / f"{DID}.attempt-1.junit.xml").read_text() == xml


@pytest.mark.parametrize("first_report", [True, False])
def test_unmovable_junit_gets_no_wrapper_beside_it(d, first_report, caplog):
    xml = _attempt_one(d)
    if not first_report:
        (d.out / f"{DID}.md").unlink()
    before = {p.name: p.read_text() for p in d.out.iterdir()}
    real_link = os.link

    def link(src, dst, *a, **kw):
        if str(dst).endswith(".junit.xml"):
            raise PermissionError("no")
        return real_link(src, dst, *a, **kw)

    with patch("os.link", link), caplog.at_level(logging.WARNING):
        assert _dead_attempt(d) == d.out / f"{DID}.md"
    assert {p.name: p.read_text() for p in d.out.iterdir()} == before
    assert before[f"{DID}.junit.xml"] == xml
    assert [r for r in caplog.records if r.name == "governance_emit" and r.levelno == logging.WARNING]
