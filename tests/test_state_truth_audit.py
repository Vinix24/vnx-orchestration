"""The state truth audit: per field a true store and a planted wrong value. Every id, time and project is invented."""
import ast
import inspect
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from functools import reduce
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "lib"), str(ROOT / "scripts" / "analysis")]

import build_t0_state as bts
import memory_ledger
import operator_queue as oq
import review_rounds as rr
import steering_proposal_store as steering

try:
    import state_truth_audit as sta
except ImportError:  # the code from before this script: every test fails on the assertion of ``run``
    sta = None

PID, NEAR, BUILT, EARLIER = "proj-a", "proj-ab", "2026-10-05T12:00:00+00:00", "2026-10-05T11:30:00+00:00"
SECRET, CLIENT = "zz-planted-credential-zz", "Invented Client Ltd"
DBS = (sta.RUNTIME_DB, sta.QUALITY_DB) if sta else ("", "")
INDEX = {
    "timestamp": BUILT, "queue": {"pending": 3, "blocking_open_items": 1}, "live_work": {"counts": {"live": 1, "stale": 0}},
    "pr_chains": {"available": True, "counts": {"state_ok": 1}}, "stale_staged": {"available": True, "count": 1},
    "recent_receipts": [{"timestamp": EARLIER, "dispatch_id": "d-1", "status": "failed"}],
    "open_outcomes": {"available": True, "total": 1}, "track_freshness": {"tracks": 1, "autoclose_degraded": False},
    "health": {"db_initialized": True, "uptime_seconds": 1800, "beacon_health": {"overall": "fail"}},
    "contract_invalid": {"total": 1, "last_24h": 0}, "lifecycle": {"counts": {"double_end": 0}},
    "review_silence": {"line": "reviews: 0 builds since the last verdict"}, "operator_inbox": {"status": "ok", "open_total": 1},
    "setup_steps": {"line": "setup: 1 open step(s); see: vnx setup status"}, "permission_proposals": {"available": True, "total": 1}}
TRACK = {"status": "idle", "active_dispatch_id": None, "last_receipt": {"timestamp": EARLIER}}
STATE = {"generated_at": BUILT, "open_items": {"open_count": 2}, "queues": {"conflict_count": 1, "completed_last_hour": 1},
         "tracks": {name: TRACK for name in "ABC"}, "quality_digest": {"total_items": 4}, "dream_reviews": {"pending_count": 1},
         "memory_ledger": {"notes": 1}}


def put(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    os.utime(path, (datetime.fromisoformat(EARLIER).timestamp(),) * 2)


def receipt(did, project=PID, **other):
    return {"event_type": "task_complete", "status": "failed", "dispatch_id": did, "project_id": project, "timestamp": EARLIER, **other}


def databases(state):
    tables = {DBS[0]: {"dispatches": "dispatch_id, state", "tracks": "track_id", "terminal_leases": "x"},
              DBS[1]: {table: f"created_at, {time}, status, acted_on_at, pattern_type, used, active" for _, _, table, _, time in sta.LEARNING if "." not in table}}
    for db, made in tables.items():
        with sqlite3.connect(state / db) as conn:
            for table, columns in made.items():
                names = list(dict.fromkeys(columns.split(", ")))
                conn.execute(f"CREATE TABLE {table} (project_id, {', '.join(names)}, content)")
                row = {"state": "delivering", "dispatch_id": "d-1", "status": "done", "pattern_type": "suggestion", "used": 1, "active": 1}
                for project in (PID, NEAR, NEAR):  # the near id always has another count
                    conn.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * (len(names) + 2))})",
                                 (project, *(row.get(name, EARLIER) for name in names), f"{SECRET} {CLIENT}"))
        os.utime(state / db, (datetime.fromisoformat(EARLIER).timestamp(),) * 2)


@pytest.fixture
def state(tmp_path, monkeypatch):
    assert sta, "scripts/analysis/state_truth_audit.py is not there"
    state, data = tmp_path / "data" / "state", tmp_path / "data"
    monkeypatch.setattr("pr_carry.waiting_chains", lambda folder, project, prs: {
        "counts": {json.loads(one.read_text())["code"]: 1 for one in (folder / "pr_carry").iterdir()}, "items": []})
    put(state / "t0_index.json", INDEX), put(state / "t0_state.json", STATE), databases(state)
    put(data / "dispatches/pending/d-1/dispatch-spec.json", {}), put(data / "dispatches/pending/d-9/dispatch-spec.json", {})
    put(data / "dispatches/conflicts/one.md", {}), put(data / "dispatches/pending/d-8.md", {}), put(state / "pr_carry/7.json", {"code": "state_ok"}), put(state / "panes.json", {"a": 1})
    put(state / "open_items.json", {"items": [{"status": "open", "severity": "blocker", "title": f"{SECRET} {CLIENT}"},
                                              {"status": "open", "severity": "warn"}, {"status": "done", "severity": "blocker"}]})
    put(state / "t0_receipts.ndjson", receipt("d-1"), receipt("d-2", NEAR), receipt("d-3", NEAR, status="contract_invalid"), receipt("d-0", status="contract_invalid", timestamp="2026-10-02T11:00:00Z"))
    put(state / "t0_decision_log.jsonl", {"note": CLIENT}), put(state / "progress_state.yaml", {"tracks": {}})
    put(state / "reconcile_summary.json", {"finished_at": EARLIER, "evidence_source_health": {"gh": "ok"},
                                           "counts": {"nominated": 1, "closed": 0, "unverified": 0}})
    put(data / "health/lifecycle_count.json", {"component": "lifecycle_count", "status": "ok", "timestamp": EARLIER,
                                            "last_run_ts": 1, "expected_interval_seconds": 60, "details": {"counts": {"double_end": 0}}})
    line = rr.RoundLine(project_id=PID, pr_number=7, head_sha="head", seat="codex_gate", reviewer="codex_gate", takeover_from="", verdict="pass",
                        blocking_count=0, report_path="r.md", dispatch_id="r", recorded_at="2026-10-05T11:00:00Z")
    rr.append_verdict(rr.ledger_path(state / "review_gates"), line)
    oq.open_point(PID, bron=3, ref="a", vraag=CLIENT, sluit_bij="x", opened_by="t", now="2026-10-05T11:00:00Z", state_dir=state)
    put(state / "setup_steps.ndjson", {
        "schema": "setup_step/1", "seq": 1, "ts": EARLIER, "project_id": PID, "run_id": "r1", "step": "gate", "state": "failed", "attempt": 1,
        "face": "skill", "reason": None, "result_ref": None, "input_sha256": "0" * 64})
    [steering.add_revision(state, one, {"oorzaak": "o", "artefact_soort": "permissie", "doelpad": "d", "voorstel": f"{SECRET} {CLIENT}",
                                       "evidence_prompt_ids": [], "handelingsklasse": "K1"}, now=EARLIER) for one in (PID, NEAR)]
    put(state / "t0_quality_digest.json", {"summary": {"total_recommendations": 4}})
    put(state / "dream/c-pending-review.json", {"project_id": PID, "requires_operator_review": True, "cycle_id": "c"})
    put(state / "memory_ledger.ndjson", *({name: "x" for name in memory_ledger.FIELDS["added"]} | {
        "schema": memory_ledger.LEDGER_SCHEMA, "event": "added", "project_id": one, "note": one} for one in (PID, NEAR)))
    put(state / "pending_rules.json", {"pending_rules": [{"project_id": one, "created_at": EARLIER, "text": SECRET} for one in (PID, NEAR, NEAR)]})
    put(state / "prevention_rule_decisions.ndjson", *({"project_id": one, "decided_at": EARLIER} for one in (PID, NEAR, NEAR)))
    return state


def run(state, capsys, *more):
    code = sta.main(["--project-id", PID, "--state-dir", str(state), *more])
    said = capsys.readouterr()
    assert not [one for one in (SECRET, CLIENT, str(state)) if one in said.out + said.err]
    return code, said.out


def rows(state, capsys):
    code, out = run(state, capsys, "--json")
    found = json.loads(out)
    assert code == found["exit"]
    return code, {one["field"]: one for one in found["fields"]}, {f"{one['route']}.{one['step']}": one for one in found["learning"]}


def files(folder):
    return {str(one): one.read_bytes() for one in folder.rglob("*") if one.is_file()}


def test_a_true_store_counts_only_its_own_project_and_stays_the_same(state, capsys):
    with sqlite3.connect(state / DBS[0]) as conn:
        conn.execute("PRAGMA journal_mode=WAL")  # the mode of the real stores: a plain read-only open leaves two files behind
    conn.close()
    before = files(state.parent)
    code, fields, learning = rows(state, capsys)
    assert {name: one["code"] for name, one in fields.items() if one["result"] != "true"} == {} and set(fields) == set(sta.COMPARISONS)
    assert {one["count"] for one in learning.values()} == {1} and code == 0  # the near project has two rows in every table
    assert run(state, capsys)[0] == 0 and files(state.parent) == before


@pytest.mark.parametrize("field", list(sta.COMPARISONS) if sta else ["none"])
def test_a_planted_wrong_value_names_its_field(state, capsys, field):
    name, *path = field.split(".")
    record = json.loads((state / f"{name}.json").read_text())
    spot, last = reduce(dict.__getitem__, path[:-1], record), path[-1]
    old = spot[last]
    spot[last] = ({**old, "last_receipt": {"timestamp": "2026-09-05T00:00:00Z"}} if field.startswith("t0_state.tracks") else
                  "ok" if old == "fail" else not old if isinstance(old, bool) else old + 1000 if isinstance(old, int) else
                  {key: 9 for key in old} if isinstance(old, dict) else [] if isinstance(old, list) else
                  "2026-10-05T12:00:01+00:00" if last == "timestamp" else re.sub(r"\d+", "9", old, count=1))
    put(state / f"{name}.json", record)
    code, fields, _ = rows(state, capsys)
    assert code == 1 and field in [one for one, row in fields.items() if row["result"] == "untrue"]


def test_what_is_wrong_for_another_reason_than_a_number(state, capsys):
    put(state / "t0_receipts.ndjson", *map(receipt, ("plan-gate-x-opus-1", "panel-x-synth-1", "plan-tiebreak-1", "review-cap-tiebreak-1", "d-1")))
    put(state / "t0_state.json", {**STATE, "tracks": {**STATE["tracks"], "A": {**TRACK, "active_dispatch_id": "d-gone"}}})
    put(state / "t0_index.json", {**INDEX, "open_outcomes": {"total": 5}, "queue": {"pending": 2, "blocking_open_items": 5}, "stale_staged": {"count": 0}, "recent_receipts": [{"dispatch_id": CLIENT}]})
    os.utime(state / "open_items.json", (datetime.fromisoformat(BUILT).timestamp() + 60,) * 2)
    with sqlite3.connect(state / DBS[1]) as conn:
        conn.executescript("ALTER TABLE improvement_suggestions DROP COLUMN project_id; DELETE FROM pattern_activation")  # as in three of the real stores
    writer = sqlite3.connect(state / DBS[0])  # stays open: its row is only in the write-ahead log
    writer.execute("PRAGMA journal_mode=WAL").fetchone(), writer.execute("INSERT INTO dispatches (project_id, state) VALUES (?, 'claimed')", (PID,)), writer.commit()
    _, fields, learning = rows(state, capsys)
    writer.close()
    assert [(one["count"], one["code"]) for one in map(learning.get, ("suggestions.captured", "rules.captured", "rules.used"))] == [(3, "counted_without_project"), (1, "counted"), (None, "source_empty")]
    assert fields["t0_index.live_work.counts"]["source"] == 2 and fields["t0_index.stale_staged.count"]["code"] == "worktrees_not_visible"
    assert [*fields["t0_index.open_outcomes.total"].values()][1:] == ["untrue", "counts_plan_readings", 5, 1]
    assert [fields[one]["code"] for one in ("t0_state.tracks.A", "t0_index.queue.blocking_open_items")] == ["names_work_that_does_not_run", "source_changed_after_build"]
    put(state / "t0_index.json", INDEX)  # a total that already leaves the readings out is right
    assert rows(state, capsys)[1]["t0_index.open_outcomes.total"]["result"] == "true"


SOURCES = sorted({one[0] for one in sta.COMPARISONS.values()} - {"t0_state.json"} | {
    one[2] if "." in one[2] else DBS[1] for one in sta.LEARNING} | {"t0_decision_log.jsonl", "review_gates/rounds.ndjson"}) if sta else ["none"]


@pytest.mark.parametrize("how", ["absent", "empty", "corrupt", "halfway"])
@pytest.mark.parametrize("source", SOURCES)
def test_a_source_that_gives_no_answer_is_never_true(state, capsys, source, how):
    path = (state / source).resolve()
    folder = path.is_dir()
    good = b"" if folder else path.read_bytes()
    shutil.rmtree(path) if folder else path.unlink()
    if how != "absent" and folder:
        path.mkdir() if how == "empty" else path.write_text(SECRET)
    elif how != "absent":
        broken = f'{{"{SECRET}": {CLIENT}\n'.encode()
        path.write_bytes({"empty": b"", "corrupt": broken}.get(how, good[:4096] + b"\xff" * 4096 + good[8192:] if path.suffix == ".db" else good + broken))
    code, fields, learning = rows(state, capsys)
    hit = [fields[name] for name, one in sta.COMPARISONS.items() if one[0] == source]
    hit += [learning[f"{one[0]}.{one[1]}"] for one in sta.LEARNING if source in (one[2], DBS[1] if "." not in one[2] else "")]
    hit += {"t0_decision_log.jsonl": [fields["t0_index.open_outcomes.total"]],
            "review_gates/rounds.ndjson": [fields["t0_index.review_silence.line"]]}.get(source, [])
    want = {"absent": "source_absent", "empty": "source_empty"}.get(how, "source_unreadable" if folder else "source_corrupt")
    assert {one["code"] for one in hit} == {want} and code == 3
    assert all(one.get("result", "not_measured") == "not_measured" and one.get("count") is None for one in hit)


def test_the_arguments_that_are_refused_and_an_absent_record(state, capsys):
    (state / "t0_index.json").unlink()
    assert {one["code"] for name, one in rows(state, capsys)[1].items() if name.startswith("t0_index")} == {"record_absent"}
    assert sta.main(["--project-id", "../x", "--state-dir", str(state)]) == 2
    (state.parent / ".vnx-project-id").write_text(NEAR)
    assert sta.main(["--project-id", PID, "--state-dir", str(state)]) == 2


def test_every_key_and_every_comparison_has_a_row():
    page = ROOT / "docs" / "operations" / "STATE_FIELDS.md"
    assert page.is_file(), "the table is not there"
    cells = [[cell.strip() for cell in line.split(" | ")] for line in page.read_text().splitlines() if line.startswith("| `t0_")]
    table = {field: row[4] for row in cells for field in re.findall(r"`([^`]+)`", row[0])}
    assert {len(row) for row in cells} == {6} and not [row for row in cells if row[4] == "not measured" and row[5].startswith("remove")]
    index = bts._build_t0_index({"pr_queue": {"available": False}})
    keys = [f"t0_index.{key}" for key in index]
    keys += [f"t0_index.{key}.{sub}" for key in ("queue", "track_freshness", "contract_invalid", "review_silence", "logins") for sub in index[key]]
    returned = [one for one in ast.walk(ast.parse(inspect.getsource(bts.build_t0_state))) if isinstance(one, ast.Return)][-1].value
    keys += [f"t0_state.{key.value}" for key in returned.keys if key.value != "_strategic_state_heavy"]
    assert [key for key in keys if not any(field == key or field.startswith(key + ".") for field in table)] == []
    assert {field for field, how in table.items() if how != "not measured"} == set(sta.COMPARISONS)
