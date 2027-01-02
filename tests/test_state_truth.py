"""ADR-134: the comparison of the start fields as a command, in the doctor and in the index. Every id is invented."""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from functools import reduce

import pytest
from test_state_truth_audit import BUILT, CLIENT, DBS, INDEX, NEAR, PID, ROOT, SECRET, STATE, bts, put, receipt, rows, sta, state  # noqa: F401

import config_store_db
import health_beacon
import vnx_doctor
from vnx_cli.commands import doctor as pip_doctor

try:
    import state_truth as st
except ImportError:  # the code from before ADR-134: every test fails on the assertion of ``ready``
    st = None

LINE = r"state truth: 24 fields, {} untrue, {} moved, \d+ not measured \(checked \d\d:\d\d:\d\dZ\)"
PENDING = "t0_index.queue.pending"
LATER = datetime.fromisoformat(BUILT).timestamp() + 60


@pytest.fixture
def ready(state, monkeypatch, tmp_path):  # noqa: F811
    assert st, "scripts/lib/state_truth.py is not there"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)  # the expected beacons come from the checkout
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "one.py").write_text('HealthBeacon(data, "never_written", expected_interval_seconds=60)\n')
    monkeypatch.setenv("VNX_PROJECT_ID", PID)
    monkeypatch.setenv("VNX_STATE_TRUTH_LIMIT_S", "60")  # only a test about the limit may reach it
    return state


def index_of(folder):
    text = (folder / "t0_index.json").read_text()
    assert SECRET not in text and CLIENT not in text and str(folder) not in text
    return json.loads(text)


def kept_after_build(folder, built=BUILT):
    bts._add_state_truth(folder, built)
    index = index_of(folder)
    assert {key: index[key] for key in INDEX} == INDEX  # every other field stays as the build wrote it
    return index.get("state_truth")


def plant(folder, **queue):
    put(folder / "t0_index.json", {**INDEX, "queue": {**INDEX["queue"], **queue}})


def test_the_index_carries_the_result_of_its_own_build(ready, capfd):
    found = kept_after_build(ready)
    assert found["status"] == "measured" and found["index_built_at"] == BUILT and found["checked_at"]
    assert sum(found["counts"].values()) == 24 and found["counts"]["untrue"] == 0 and found["names"]["untrue"] == {}
    assert found["names"]["not_measured"] == {"t0_index.pr_chains.counts": "source_corrupt"}  # the fixture's file is no chain
    assert re.fullmatch(LINE.format(0, 0), found["line"]) and st.kept(index_of(ready)) == found
    said = capfd.readouterr()
    assert SECRET not in said.out + said.err


def test_the_build_itself_writes_the_index_and_then_the_result(ready, monkeypatch):
    for name, value in {"_STATE_DIR": ready, "_DATA_DIR": ready.parent, "_PROJECT_ROOT": ready.parent}.items():
        monkeypatch.setattr(bts, name, value)
    monkeypatch.setattr(bts, "build_t0_state", lambda *_: {**STATE, "stale_staged": {"available": True, "count": 7}})
    monkeypatch.setattr(bts, "_emit_build_signal", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["build_t0_state.py"])
    seen, add = [], bts._add_state_truth
    monkeypatch.setattr(bts, "_add_state_truth", lambda *args: (seen.append(index_of(ready)), add(*args)))
    assert bts.main() == 0
    assert seen[0]["state_truth"]["code"] == "not_compared_yet"  # the index was complete before the comparison
    after = index_of(ready)
    assert after["state_truth"]["names"]["untrue"]["t0_index.stale_staged.count"] == "mismatch"
    assert {**after, "state_truth": 0} == {**seen[0], "state_truth": 0}


@pytest.mark.parametrize("limit, code", [(1, "time_limit"), (0, "limit_is_zero")])
def test_past_the_limit_the_index_is_there_and_says_so(ready, monkeypatch, limit, code):
    (ready / "open_items.json").unlink()
    os.mkfifo(ready / "open_items.json")  # a read of it waits for a writer that never comes
    monkeypatch.setenv("VNX_STATE_TRUTH_LIMIT_S", str(limit))
    found = kept_after_build(ready)
    assert (found["status"], found["code"]) == ("not_measured", code)
    assert found["line"] == ("state truth: switched off (VNX_STATE_TRUTH_LIMIT_S=0)" if limit == 0
                             else f"state truth: not measured ({code})")


def setting(folder, project, value):
    with sqlite3.connect(folder / DBS[0]) as conn:
        config_store_db.ensure_config_tables(conn)
        conn.execute("INSERT INTO project_config (project_id, config_key, config_value, config_type, updated_by) "
                     "VALUES (?, 'VNX_STATE_TRUTH_LIMIT_S', ?, 'integer', 't')", (project, value))
    conn.close()


def limits_of_a_build(folder, monkeypatch):
    seen = []
    monkeypatch.setattr(st, "measure", lambda _dir, _project, limit: seen.append(limit) or st.not_measured("time_limit"))
    kept_after_build(folder)
    return seen


@pytest.mark.parametrize("rows_, limit", [([], 30), ([(NEAR, "7")], 30), ([(NEAR, "7"), (PID, "600")], 600)])
def test_the_limit_is_the_setting_of_the_project_of_the_state_dir(ready, monkeypatch, rows_, limit):
    monkeypatch.delenv("VNX_STATE_TRUTH_LIMIT_S")
    for project, value in rows_:
        setting(ready, project, value)
    assert limits_of_a_build(ready, monkeypatch) == [limit]  # 30 is the registry default, 600 the highest allowed


@pytest.mark.parametrize("value, code", [("0", "limit_is_zero"), ("-1", "limit_unreadable"), ("abc", "limit_unreadable"),
                                         ("601", "limit_unreadable"), (None, "limit_unreadable")])
def test_a_setting_without_a_usable_number_says_so(ready, value, code):
    if value is None:
        (ready / DBS[0]).write_bytes(b"not a database " * 100)
    else:
        setting(ready, PID, value)
    assert kept_after_build(ready)["code"] == code


@pytest.mark.parametrize("body", [f"raise ValueError('{SECRET}')", f"print('{SECRET}')", "print('{}')", "print('[1]')"])
def test_a_comparison_that_breaks_costs_nothing_else(ready, monkeypatch, tmp_path, capfd, body):
    broken = tmp_path / "broken.py"
    broken.write_text(body)
    monkeypatch.setattr(st, "CHECK", broken)
    assert kept_after_build(ready)["code"] == "comparison_failed"
    said = capfd.readouterr()
    assert SECRET not in said.out + said.err


def test_a_result_never_lands_on_the_index_of_another_build(ready):
    before = (ready / "t0_index.json").read_bytes()
    bts._add_state_truth(ready, "2026-10-05T11:00:00+00:00")
    assert (ready / "t0_index.json").read_bytes() == before


def test_a_kept_result_counts_only_for_its_own_index(ready):
    index = {**INDEX, "state_truth": kept_after_build(ready)}
    assert st.kept(index)["status"] == "measured"
    broken = {**index["state_truth"], "counts": {"true": SECRET}}
    for other, code in (({**index, "timestamp": "2026-10-05T12:00:01+00:00"}, "other_index"), (INDEX, "result_absent"),
                        ({**index, "timestamp": None}, "other_index"), (None, "result_absent"),
                        ({**index, "state_truth": broken}, "result_corrupt"),
                        ({**index, "state_truth": {"status": "fine", "code": SECRET}}, "result_corrupt")):
        found = st.kept(other)
        assert (found["status"], found["code"]) == ("not_measured", code) and SECRET not in json.dumps(found)


def test_at_most_ten_names_per_result_and_the_counts_are_of_all(ready):
    rows_ = [{"field": f"f{number}", "result": "moved", "code": "c"} for number in range(12)]
    found = st.summary(rows_, BUILT)
    assert len(found["names"]["moved"]) == 10 and found["counts"] == {"true": 0, "untrue": 0, "moved": 12, "not_measured": 0}


@pytest.mark.parametrize("entrance", [["bash", str(ROOT / "bin" / "vnx")], [sys.executable, "-m", "vnx_cli.main"]])
def test_the_command_through_both_entrances(ready, tmp_path, entrance):
    def call(*more, project=PID):
        env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "VNX_PROJECT_ID": PID, "PYTHONPATH": str(ROOT)}
        done = subprocess.run([*entrance, "state", "check", *more, "--state-dir", str(ready), "--project-id", project],
                              capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)
        assert SECRET not in done.stdout + done.stderr and CLIENT not in done.stdout + done.stderr
        return done.returncode, done.stdout, done.stderr
    plant(ready, pending=9)
    code, out, _ = call()
    assert code == 1 and out.splitlines()[0] == f"untrue       {PENDING} mismatch recorded=9 source=3"
    assert re.fullmatch(LINE.format(1, 0) + r", \d+ true", out.splitlines()[-1]) and len(out.splitlines()) == 3
    code, out, _ = call("--json", "--field", PENDING)
    found = json.loads(out)
    assert code == found["exit"] == 1 and found["counts"]["untrue"] == len(found["fields"]) == 1
    assert found["kept"] == "state truth: not measured (result_absent)"
    assert call("--field", "t0_state.open_items.open_count")[0] == 0
    (ready.parent / ".vnx-project-id").write_text(NEAR)
    for more, project, why in (((), PID, "state_dir_of_another_project"), ((), "../x", "project_id_invalid"),
                               (("--field", SECRET), PID, "field_without_comparison"), ((f"--{SECRET}",), PID, "arguments_invalid")):
        code, out, err = call(*more, project=project)
        assert (code, out) == (2, "") and f"refused: {why}" in err


def doctors(folder):
    paths = {"VNX_STATE_DIR": str(folder), "PROJECT_ROOT": str(folder.parent)}
    return [(one.status.lower(), one.message) for one in vnx_doctor.check_state_truth(paths)] + [
        (one.status.lower(), one.detail) for one in pip_doctor._check_state_truth(folder.parent, folder.parent)]


def test_both_doctors_fail_on_untrue_and_warn_on_not_measured(ready, monkeypatch, tmp_path_factory):
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))  # no checkout: the doctor looks from the project, not from here
    assert [(status, "t0_index.pr_chains.counts (source_corrupt)" in text) for status, text in doctors(ready)] == [("warn", True)] * 2
    plant(ready, pending=9)
    for status, text in doctors(ready):
        assert status == "fail" and "1 untrue, 0 moved, 1 not measured" in text and f": {PENDING} (mismatch), " in text
    put(ready / "t0_index.json", {})
    for status, text in doctors(ready):  # 18 fields without an index, five of them named
        assert status == "warn" and text.count("(record_empty)") == 5
    monkeypatch.setattr(st, "DOCTOR_LIMIT_S", 0)
    assert doctors(ready) == [("warn", "state truth: switched off (VNX_STATE_TRUTH_LIMIT_S=0)")] * 2
    (ready / "t0_index.json").unlink(), (ready / "t0_state.json").unlink()
    assert doctors(ready) == []  # no state was ever built here


def test_both_doctors_pass_when_only_sources_are_absent(ready, monkeypatch, tmp_path_factory):
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    shutil.rmtree(ready / "pr_carry")  # the only field the fixture cannot measure: now its source is not there
    for status, text in doctors(ready):
        assert status == "pass" and "0 untrue, 0 moved, 1 not measured" in text


@pytest.mark.parametrize("code, status", [("source_absent", "pass"), ("source_table_absent", "pass"),
                                          ("record_without_field", "pass"), ("source_corrupt", "warn"),
                                          ("worktrees_not_visible", "pass"), ("source_unreadable", "warn"), ("source_empty", "warn"), ("a_new_code", "warn")])
def test_the_doctor_warns_on_every_code_that_is_not_quiet_also_past_ten_names(ready, monkeypatch, code, status):
    quiet = [{"field": f"f{number}", "result": "not_measured", "code": "source_absent"} for number in range(12)]
    found = st.summary([*quiet, {"field": "last", "result": "not_measured", "code": code}], BUILT)
    monkeypatch.setattr(st, "measure", lambda *_: found)
    assert st.doctor_row(ready, ready.parent)[0] == status


def test_a_source_that_changed_after_the_build_is_moved_and_no_failure(ready, capsys):
    put(ready / "t0_receipts.ndjson", receipt("d-1"), receipt("plan-gate-x-1"), receipt("d-5"))
    os.utime(ready / "t0_receipts.ndjson", (LATER, LATER))
    plant(ready, blocking_open_items=7)
    os.utime(ready / "open_items.json", (LATER, LATER))
    code, fields, _ = rows(ready, capsys)
    moved = {name for name, one in fields.items() if one["result"] == "moved"}
    assert {"t0_index.queue.blocking_open_items", "t0_index.open_outcomes.total", "t0_index.recent_receipts"} <= moved
    assert code == 0 and {one["result"] for one in fields.values()} == {"true", "moved"}


def test_a_change_during_the_build_or_in_the_log_of_the_database_is_moved(ready, capsys):
    put(ready / "t0_index.json", {**INDEX, "queue": {"pending": 3, "blocking_open_items": 7}})
    assert rows(ready, capsys)[1]["t0_index.queue.blocking_open_items"]["result"] == "untrue"
    put(ready / "t0_index.json", {**INDEX, "queue": {"pending": 3, "blocking_open_items": 7}, "last_rebuild_seconds": 3000})
    assert rows(ready, capsys)[1]["t0_index.queue.blocking_open_items"]["result"] == "moved"  # its source is 1800 s older
    writer = sqlite3.connect(ready / DBS[0])  # stays open: its row is only in the write-ahead log, the file keeps its time
    writer.execute("PRAGMA journal_mode=WAL").fetchone()
    writer.execute("INSERT INTO dispatches (project_id, state) VALUES (?, 'claimed')", (PID,)), writer.commit()
    os.utime(ready / DBS[0], (LATER - 600,) * 2)
    assert rows(ready, capsys)[1]["t0_index.live_work.counts"]["result"] == "moved"
    writer.close()


def test_a_beacon_that_only_got_old_after_the_build_is_no_untruth(ready, monkeypatch, capsys):
    for name in ("expected_component_names", "parked_component_names"):
        monkeypatch.setattr(f"beacon_register.{name}", lambda: ())
    put(ready.parent / "health" / "lifecycle_count.json", {
        "component": "lifecycle_count", "status": "ok", "last_run_ts": LATER - 120, "expected_interval_seconds": 600,
        "details": {"counts": {"double_end": 0}}})
    assert health_beacon.beacon_summary(ready.parent)["overall"] != "ok"  # today it is old
    for said, result in (("ok", "true"), ("fail", "untrue")):
        put(ready / "t0_index.json", {**INDEX, "health": {"db_initialized": True, "beacon_health": {"overall": said}}})
        assert rows(ready, capsys)[1]["t0_index.health.beacon_health.overall"]["result"] == result


def test_an_empty_list_that_is_a_real_zero_stays_true(ready, capsys):
    put(ready / "open_items.json", {"items": [{"status": "done", "severity": "blocker"}]})
    plant(ready, blocking_open_items=0)
    assert rows(ready, capsys)[1]["t0_index.queue.blocking_open_items"]["result"] == "true"


def touched(folder, path, when=LATER):
    """``path`` changed at ``when``; every folder keeps a time from before the build."""
    for one in filter(os.path.isdir, (folder.parent, *folder.parent.rglob("*"))):
        os.utime(one, (LATER - 600,) * 2)
    os.utime(path, (when,) * 2)


def test_a_removed_spec_of_a_bundle_is_moved_and_the_doctor_does_not_fail(ready, monkeypatch, tmp_path_factory, capsys):
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    pending = ready.parent / "dispatches" / "pending"
    put(pending / "two" / "dispatch-spec.json", {})
    plant(ready, pending=4), touched(ready, pending, LATER - 600)
    assert rows(ready, capsys)[1][PENDING]["result"] == "true"
    (pending / "two" / "dispatch-spec.json").unlink()
    os.utime(pending, (LATER - 600,) * 2)
    assert rows(ready, capsys)[1][PENDING]["result"] == "moved"
    assert "fail" not in [status for status, _ in doctors(ready)]


OPENED = [("queue.pending", "dispatches/pending/d-9/dispatch-spec.json"),
          ("stale_staged.count", "dispatches/pending/d-9/dispatch-spec.json"),
          *(("open_outcomes.total", one) for one in (
              "dispatches/active/a/manifest.json", "dispatches/rejected/failure/a/manifest.json",
              "dispatches/abandoned/a", "receipts/processed/1.json", "state/review_gates/obligations/a.json")),
          ("pr_chains.counts", "state/pr_carry/7.json"), ("health.beacon_health.overall", "health/lifecycle_count.json"),
          ("health.beacon_health.overall", "state/health/daily_metrics.json"),
          ("dream_reviews.pending_count", "state/dream/c-pending-review.json")]


@pytest.mark.parametrize("name, opened", OPENED)
def test_a_change_in_a_file_the_comparison_opens_is_moved(ready, capsys, name, opened):
    path, dream = ready.parent / opened, name.startswith("dream")
    if not path.exists():
        beacon = {"status": "ok", "last_run_ts": 1}  # of daily_metrics: {} would be a corrupt beacon
        put(path, beacon if path.stem == "daily_metrics" else {}) if path.suffix else path.mkdir(parents=True)
    field = ("t0_state." if dream else "t0_index.") + name
    record = json.loads((ready / f"{field.split('.')[0]}.json").read_text())
    *keys, last = field.split(".")[1:]
    spot = reduce(dict.__getitem__, keys, record)
    spot[last] = {"state_ok": 9} if last == "counts" else "ok" if last == "overall" else 9
    put(ready / f"{field.split('.')[0]}.json", record)
    for when, result in ((LATER - 600, "untrue"), (LATER, "moved")):
        touched(ready, path, when)
        assert rows(ready, capsys)[1][field]["result"] == result


def test_another_file_of_a_bundle_does_not_hide_a_wrong_count(ready, capsys):
    other = ready.parent / "dispatches" / "pending" / "d-1" / "note.txt"
    put(other, {})
    plant(ready, pending=9)
    touched(ready, other)
    assert rows(ready, capsys)[1][PENDING]["result"] == "untrue"


def test_an_active_dispatch_that_passed_its_limit_after_the_build_stays_true(ready, capsys):
    manifest = ready.parent / "dispatches" / "active" / "a" / "manifest.json"
    put(manifest, {"dispatch_id": "a", "timestamp": "2026-10-05T11:30:00+0000"})  # half an hour old at the build
    touched(ready, manifest, LATER - 600)
    assert rows(ready, capsys)[1]["t0_index.open_outcomes.total"]["result"] == "true"


@pytest.mark.parametrize("now, closed, result", [
    ({"died": 1}, {}, "moved"), ({"unknown": 1}, {}, "moved"), ({}, {"died": 1}, "moved"),
    ({}, {}, "untrue"), ({"died": 2}, {}, "untrue"), ({"died": 1, "state_ok": 1}, {}, "untrue")])
def test_a_chain_that_died_after_the_build_is_moved(ready, monkeypatch, capsys, now, closed, result):
    monkeypatch.setattr("pr_carry.waiting_chains", lambda _folder, _project, prs: {
        "counts": {**now, **(closed if prs is None else {})}, "items": []})
    put(ready / "t0_index.json", {**INDEX, "pr_chains": {"available": True, "counts": {"running": 1}}})
    put(ready / "t0_state.json", {**STATE, "pr_chains": {"prs_measured": True}, "pr_queue": {"open_prs": []}})
    assert rows(ready, capsys)[1]["t0_index.pr_chains.counts"]["result"] == result
