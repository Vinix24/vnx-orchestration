"""Permissions P8: the read-only posture report and the flip gate (decision B7, conditions a to e).

Every store is a ``tmp_path`` tree. The real central store is never read.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "permission_posture_report.py"
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

import permission_harness_map as phm


def _ppr():
    """Imported on first use, so the subprocess test is a behaviour red and not an ImportError."""
    import permission_posture_report
    return permission_posture_report


PROFILE = (
    "version: 1\nprofiles:\n  backend-developer:\n"
    "    allowed_tools: [Read, Write, Edit, Bash]\n    denied_tools: [WebSearch]\n"
    "    file_write_scope: ['scripts/**']\n"
)
DECISION = {"decision": "flip-approved", "decided_by": "Vincent", "decided_at": "2026-11-09T07:00:00Z"}
ENV_FLAG = "VNX_ENFORCE_WORKER_PERMISSIONS"
TRACK_ID = "provider-agnostic-permissions"
DECISION_KEY = "flip_decision"


def _all_supported():
    return {lane: {d: (phm.SUPPORTED, "test") for d in phm.DIMENSIONS} for lane in phm.LANES}


def build(tmp_path, monkeypatch, *, table=None, fallback=False, streak=20, decision=DECISION,
          records=True, track=True, receipts=True, profiles=PROFILE):
    """A store that passes all five conditions; keyword arguments break one of them."""
    monkeypatch.setattr(phm, "_TABLE", table if table is not None else _all_supported())
    monkeypatch.delenv(ENV_FLAG, raising=False)
    root, state = tmp_path / "project", tmp_path / "state"
    (root / ".vnx").mkdir(parents=True)
    (root / ".vnx" / "worker_permissions.yaml").write_text(profiles)
    (root / "agents" / "backend-developer").mkdir(parents=True)
    (root / "agents" / "backend-developer" / "CLAUDE.md").write_text("# role\n")
    if fallback:
        (root / "agents" / "ghost-role").mkdir()
        (root / "agents" / "ghost-role" / "CLAUDE.md").write_text("# role\n")
    (state / "permission_records").mkdir(parents=True)
    if records:
        for lane in phm.LANES:
            rec = phm.material_record(lane, "ab" * 32, ["--flag"], f"d-{lane}")
            (state / "permission_records" / f"T1_d-{lane}.json").write_text(json.dumps(rec))
    if receipts:
        rows = [{"event_type": "permission_policy_checked", "dispatch_id": f"d-{i}",
                 "outcome": "match", "check_status": "GO"} for i in range(streak)]
        (state / "t0_receipts.ndjson").write_text("".join(json.dumps(r) + "\n" for r in rows))
    con = sqlite3.connect(state / "runtime_coordination.db")
    con.execute("CREATE TABLE tracks (track_id TEXT, project_id TEXT, metadata_json TEXT)")
    if track:
        meta = {} if decision is None else {DECISION_KEY: decision}
        con.execute("INSERT INTO tracks VALUES (?, ?, ?)", (TRACK_ID, "vnx-dev", json.dumps(meta)))
    con.commit()
    con.close()
    return state, root


def run(state, root, capsys, *extra):
    code = _ppr().main(["--json", "--state-dir", str(state), "--project-root", str(root),
                     "--project-id", "vnx-dev", *extra])
    return code, json.loads(capsys.readouterr().out)


def status(report, key):
    return next(c["status"] for c in report["conditions"] if c["key"] == key)


@pytest.mark.parametrize("source", ["marker", "layout", "env", "explicit", "default-state"])
def test_project_source_selects_exact_track(tmp_path, monkeypatch, capsys, source):
    store = tmp_path / ".vnx-data" / "other" if source == "layout" else tmp_path / "selected"
    state, root = build(store, monkeypatch)
    with sqlite3.connect(state / "runtime_coordination.db") as conn:
        conn.executemany("INSERT INTO tracks VALUES (?, ?, ?)", [
            (TRACK_ID, "other", "{}"),
            (TRACK_ID, "other-more", json.dumps({DECISION_KEY: DECISION})),
            (TRACK_ID + "-more", "other", json.dumps({DECISION_KEY: DECISION})),
        ])
    ambient = tmp_path / "ambient"
    ambient.mkdir()
    (ambient / ".vnx-project-id").write_text("different\n")
    monkeypatch.chdir(ambient)
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    monkeypatch.setenv("VNX_STATE_DIR", str(ambient / "state"))
    monkeypatch.setenv("VNX_DATA_DIR", str(ambient))
    extra = ["--state-dir", str(state)]
    if source in {"marker", "default-state", "env", "explicit"}:
        (store / ".vnx-project-id").write_text("different\n" if source in {"env", "explicit"} else "other\n")
    if source == "env":
        monkeypatch.setenv("VNX_PROJECT_ID", "other")
    if source == "explicit":
        monkeypatch.setenv("VNX_PROJECT_ID", "../bad")
        extra += ["--project-id", "other"]
    if source == "default-state":
        monkeypatch.setenv("VNX_STATE_DIR", str(state))
        monkeypatch.setenv("VNX_DATA_DIR", str(store))
        extra = []
    code = _ppr().main(["--json", "--project-root", str(root), *extra])
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["flip_ready"] is False
    assert report["conditions"][-1]["evidence"] == "no decision recorded"
    assert [status(report, k) for k in "abcde"] == ["pass"] * 4 + ["fail"]


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("source", ["missing", "empty", "invalid", "conflict", "unreadable"])
def test_project_source_error_is_unreadable(tmp_path, monkeypatch, capsys, source, as_json):
    store = tmp_path / ".vnx-data" / "other" if source == "conflict" else tmp_path
    state = store / "state"
    state.mkdir(parents=True)
    marker = store / ".vnx-project-id"
    if source != "missing":
        marker.write_text({"empty": "", "invalid": "/bad", "conflict": "different"}.get(source, "other"))
    if source == "unreadable":
        read_text = Path.read_text

        def read(path, *args, **kwargs):
            if path == marker:
                raise PermissionError("marker read denied")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.delenv("VNX_PROJECT_ID", raising=False)
    out = tmp_path / "posture.json"
    code = _ppr().main(["--state-dir", str(state), "--out", str(out), *(["--json"] if as_json else [])])
    output = capsys.readouterr().out
    assert code == 2 and not out.exists()
    if as_json:
        report = json.loads(output)
        assert report["verdict"] == "unreadable" and "flip_ready" not in report
        output = report["error"]
    else:
        assert output.startswith("unreadable:")
    expected = {"invalid": "not a valid VNX id", "conflict": "project_id conflict"}.get(source, "vnx init")
    assert expected in output
    if source in {"missing", "empty", "unreadable"}:
        assert "VNX_PROJECT_ID" in output


def test_report_lists_every_lane(tmp_path, monkeypatch):
    # The fallback role makes worker_permissions warn, so an empty stderr is a proof.
    state, root = build(tmp_path, monkeypatch, table=dict(phm._TABLE), fallback=True)
    proc = subprocess.run([sys.executable, str(SCRIPT), "--json", "--state-dir", str(state),
                           "--project-root", str(root), "--project-id", "vnx-dev"],
                          capture_output=True, text=True, env={**os.environ, ENV_FLAG: ""})
    assert proc.returncode in (0, 1), proc.stdout + proc.stderr  # a report exists: 0 allowed, 1 blocked, never 2
    assert proc.stderr == ""  # as a program it prints no worker_permissions warning
    report = json.loads(proc.stdout)
    assert proc.returncode == 1  # this store has no operator decision, so the flip is blocked
    assert [r["lane"] for r in report["lanes"]] == list(phm.LANES) and len(report["lanes"]) == 7
    assert set(report["lanes"][0]["capabilities"]) == set(phm.DIMENSIONS)
    assert report["verdict"] == "blocked" and report["flip_ready"] is False


@pytest.mark.parametrize("projects", [False, True])
def test_main_leaves_the_worker_permissions_level_alone(tmp_path, monkeypatch, capsys, projects):
    state, root = build(tmp_path, monkeypatch)
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"projects": []}))
    extra = ["--projects", "--registry", str(registry)] if projects else []
    logger = logging.getLogger("worker_permissions")
    before = logger.level
    logger.setLevel(logging.DEBUG)  # a value main() never sets, so an earlier leak cannot hide this one
    try:
        _ppr().main(["--state-dir", str(state), "--project-root", str(root), "--project-id", "vnx-dev", *extra])
        assert logger.level == logging.DEBUG
    finally:
        logger.setLevel(before)


def test_empty_store_exits_2_as_a_subprocess(tmp_path):
    proc = subprocess.run([sys.executable, str(SCRIPT), "--json", "--state-dir", str(tmp_path)],
                          capture_output=True, text=True)
    assert proc.returncode == 2 and json.loads(proc.stdout)["verdict"] == "unreadable"


def test_all_five_pass_gives_flip_allowed(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch)
    code, report = run(state, root, capsys)
    assert code == 0 and report["verdict"] == "flip-allowed" and report["flip_ready"] is True
    assert [status(report, k) for k in "abcde"] == ["pass"] * 5
    assert all(r["records"] == 1 and r["last_policy_state"] == "resolved" for r in report["lanes"])


def test_flip_blocked_on_fallback_role(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch, fallback=True)
    code, report = run(state, root, capsys)
    assert code == 1 and status(report, "b") == "fail" and report["verdict"] == "blocked"
    assert "ghost-role" in next(c["evidence"] for c in report["conditions"] if c["key"] == "b")


def _tampered(tmp_path, monkeypatch):
    state, root = build(tmp_path, monkeypatch)
    path = state / "permission_records" / "T1_d-kimi.json"
    rec = json.loads(path.read_text())
    rec["capabilities"]["mcp"]["level"] = "unsupported"
    path.write_text(json.dumps(rec))
    return state, root


def _one_unsupported(tmp_path, monkeypatch):
    table = _all_supported()
    table["kimi"]["filesystem_write"] = (phm.UNSUPPORTED, "test")
    return build(tmp_path, monkeypatch, table=table)


@pytest.mark.parametrize("key,make", [
    ("a", _tampered),
    ("b", lambda t, m: build(t, m, fallback=True)),
    ("c", _one_unsupported),
    ("d", lambda t, m: build(t, m, streak=19)),
    ("e", lambda t, m: build(t, m, decision=None)),
    ("e", lambda t, m: build(t, m, decision={**DECISION, "decision": "maybe"})),
])
def test_each_condition_failing_alone_blocks(tmp_path, monkeypatch, capsys, key, make):
    state, root = make(tmp_path, monkeypatch)
    code, report = run(state, root, capsys)
    assert code == 1 and report["verdict"] == "blocked"
    assert status(report, key) == "fail"
    assert [status(report, k) for k in "abcde" if k != key] == ["pass"] * 4


@pytest.mark.parametrize("key,kwargs", [
    ("a", {"records": False}),
    ("d", {"receipts": False}),
    ("e", {"track": False}),
])
def test_unmeasured_blocks(tmp_path, monkeypatch, capsys, key, kwargs):
    state, root = build(tmp_path, monkeypatch, **kwargs)
    code, report = run(state, root, capsys)
    assert code == 1 and status(report, key) == "unmeasured" and report["verdict"] == "blocked"


def test_no_roles_leaves_b_and_c_unmeasured(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch, profiles="version: 1\nprofiles: {}\n")
    (root / "agents" / "backend-developer" / "CLAUDE.md").unlink()
    code, report = run(state, root, capsys)
    assert code == 1 and status(report, "b") == status(report, "c") == "unmeasured"


@pytest.mark.parametrize("rows,expected", [
    ([{"dispatch_id": "d1", "outcome": "match", "check_status": "GO"}], 1),
    ([{"dispatch_id": "d1", "outcome": "match", "check_status": "GO"}] * 2, 1),
    ([{"dispatch_id": "d0", "outcome": "mismatch", "check_status": "GO"},
      {"dispatch_id": "d1", "outcome": "match", "check_status": "GO"}], 1),
    ([{"dispatch_id": "d1", "outcome": "match", "check_status": "GO"},
      {"dispatch_id": "d2", "outcome": "mismatch", "check_status": "GO"}], 0),
    ([{"dispatch_id": "d1", "outcome": "match", "check_status": "HOLD"}], 0),
    ([{"dispatch_id": "d1", "outcome": "match"}], 0),
    ([{"dispatch_id": "d1", "outcome": None, "check_status": "GO"}], 0),
    ([{"dispatch_id": "d1", "outcome": "matched", "check_status": "GO"}], 0),
    ([{"dispatch_id": None, "outcome": "match", "check_status": "GO"}], 0),
    ([{"outcome": "match", "check_status": "GO"}], 0),
    ([], 0),
])
def test_match_streak_counts_only_positive_evidence(rows, expected):
    assert _ppr().match_streak(rows) == expected


def test_unmatched_tail_receipt_breaks_the_run(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch, streak=25)
    with (state / "t0_receipts.ndjson").open("a") as fh:
        fh.write(json.dumps({"event_type": "permission_policy_checked", "dispatch_id": "d-x",
                             "outcome": "policy_absent", "check_status": "GO"}) + "\n")
    code, report = run(state, root, capsys)
    assert code == 1 and status(report, "d") == "fail"


def _corrupt_record(state, root):
    (state / "permission_records" / "T1_broken.json").write_text("{not json")


def _corrupt_receipt(state, root):
    with (state / "t0_receipts.ndjson").open("a") as fh:
        fh.write('{"event_type": "permission_policy_checked", broken\n')


def _corrupt_yaml(state, root):
    (root / ".vnx" / "worker_permissions.yaml").write_text("profiles: [unclosed")


def _no_db(state, root):
    (state / "runtime_coordination.db").unlink()


def _bad_metadata(state, root):
    con = sqlite3.connect(state / "runtime_coordination.db")
    con.execute("UPDATE tracks SET metadata_json = '{broken'")
    con.commit()
    con.close()


@pytest.mark.parametrize("corrupt", [_corrupt_record, _corrupt_receipt, _corrupt_yaml, _no_db, _bad_metadata])
def test_unreadable_input_exits_2(tmp_path, monkeypatch, capsys, corrupt):
    state, root = build(tmp_path, monkeypatch)
    corrupt(state, root)
    code, report = run(state, root, capsys)
    assert code == 2 and report["verdict"] == "unreadable" and report["error"]


def test_min_consecutive_below_one_exits_2(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch)
    assert run(state, root, capsys, "--min-consecutive", "0")[0] == 2


def _tree(base: Path) -> dict:
    return {str(p.relative_to(base)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(base.rglob("*")) if p.is_file()}


def test_run_leaves_the_store_byte_identical_and_never_sets_the_flag(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch)
    before = _tree(tmp_path)
    code, _ = run(state, root, capsys)
    assert code == 0 and _tree(tmp_path) == before
    assert ENV_FLAG not in os.environ


def test_script_has_no_env_or_file_writer_except_the_out_helper():
    source = SCRIPT.read_text()
    assert not re.search(r"os\.environ\[[^\]]+\]\s*=|os\.environ\.update|putenv|\.write_text|open\([^)]*['\"]w", source)


def test_out_file_gets_the_report_and_text_mode_names_the_verdict(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch)
    out = tmp_path / "out" / "posture.txt"
    out.parent.mkdir()
    code = _ppr().main(["--state-dir", str(state), "--project-root", str(root),
                     "--project-id", "vnx-dev", "--out", str(out)])
    printed = capsys.readouterr().out
    assert code == 0 and out.read_text() == printed and "verdict: flip-allowed" in printed


def _rewrite_records(state, **fields):
    for path in (state / "permission_records").glob("*.json"):
        rec = json.loads(path.read_text())
        rec.update(fields)
        path.write_text(json.dumps(rec))


def test_unresolved_records_on_all_lanes_do_not_qualify(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch)
    _rewrite_records(state, policy_digest=None, policy_state="unresolved")
    code, report = run(state, root, capsys)
    assert code == 1 and status(report, "a") == "fail" and report["verdict"] == "blocked"
    assert all(r["matches_matrix"] is True and r["qualified"] is False for r in report["lanes"])


def test_one_unresolved_lane_fails_a_and_is_named_apart_from_mismatches(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch)
    path = state / "permission_records" / "T1_d-kimi.json"
    rec = json.loads(path.read_text())
    rec.update(policy_digest=None, policy_state="unresolved")
    path.write_text(json.dumps(rec))
    code, report = run(state, root, capsys)
    evidence = next(c["evidence"] for c in report["conditions"] if c["key"] == "a")
    assert code == 1 and status(report, "a") == "fail"
    assert "mismatch with the matrix: []" in evidence and "invalid digest: ['kimi']" in evidence


@pytest.mark.parametrize("fields", [
    {"policy_digest": "abc"}, {"policy_digest": "AB" * 32}, {"policy_digest": 7}, {"policy_digest": "ab" * 32 + "\n"},
    {"policy_state": "pending"}, {"policy_state": None},
])
def test_resolved_without_a_valid_digest_or_state_fails_a(tmp_path, monkeypatch, capsys, fields):
    state, root = build(tmp_path, monkeypatch)
    _rewrite_records(state, **fields)
    assert status(run(state, root, capsys)[1], "a") == "fail"


def test_resolved_with_valid_digest_on_all_lanes_passes_a(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch)
    report = run(state, root, capsys)[1]
    assert status(report, "a") == "pass" and all(r["qualified"] is True for r in report["lanes"])


@pytest.mark.parametrize("who", ["automation", "vincent", " Vincent ", "", None, 7])
def test_decided_by_must_be_exactly_vincent(tmp_path, monkeypatch, capsys, who):
    state, root = build(tmp_path, monkeypatch, decision={**DECISION, "decided_by": who})
    code, report = run(state, root, capsys)
    assert code == 1 and status(report, "e") == "fail"
    assert "decided_by" in next(c["evidence"] for c in report["conditions"] if c["key"] == "e")


# Parametrize values and ids are fixed at import (xdist workers must collect identical tests): a
# clock-relative case is a sentinel that the test body turns into a time at run time.
RELATIVE_TIMES = {
    "one-day-ahead": timedelta(days=1),
    "one-minute-ago": timedelta(minutes=-1),
}


def _utc(delta):
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_when(when):
    return _utc(RELATIVE_TIMES[when]) if isinstance(when, str) and when in RELATIVE_TIMES else when


@pytest.mark.parametrize("when", [
    pytest.param("not-a-date", id="not-a-date"),
    pytest.param("2026-11-09T07:00:00", id="naive"),
    pytest.param("2026-11-09T07:00:00+01:00", id="non-utc-offset"),
    pytest.param("", id="empty"),
    pytest.param(None, id="none"),
    pytest.param(7, id="int"),
    pytest.param("one-day-ahead", id="future"),
])
def test_decided_at_must_be_a_past_utc_time(tmp_path, monkeypatch, capsys, when):
    when = _resolve_when(when)
    state, root = build(tmp_path, monkeypatch, decision={**DECISION, "decided_at": when})
    code, report = run(state, root, capsys)
    assert code == 1 and status(report, "e") == "fail"
    assert "decided_at" in next(c["evidence"] for c in report["conditions"] if c["key"] == "e")


@pytest.mark.parametrize("when", [
    pytest.param("2026-11-09T07:00:00Z", id="z-suffix"),
    pytest.param("2026-11-09T07:00:00+00:00", id="utc-offset"),
    pytest.param("one-minute-ago", id="just-past"),
])
def test_vincent_with_past_utc_time_passes_e_and_all_five_allow(tmp_path, monkeypatch, capsys, when):
    when = _resolve_when(when)
    state, root = build(tmp_path, monkeypatch, decision={**DECISION, "decided_at": when})
    code, report = run(state, root, capsys)
    assert code == 0 and [status(report, k) for k in "abcde"] == ["pass"] * 5 and report["verdict"] == "flip-allowed"


# Round 3: every source is absent (a named unmeasured), unreadable or malformed (exit 2), never empty.
LOCK = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the permission bits")


def _lock(path, mode=0o000):
    os.chmod(path, mode)
    return path


def _replace(path, kind):
    shutil.rmtree(path) if path.is_dir() else path.unlink()
    path.mkdir() if kind == "dir" else path.write_text("not a directory\n")


def _ghost(root):
    (root / "agents" / "ghost-role").mkdir()
    (root / "agents" / "ghost-role" / "CLAUDE.md").write_text("# role\n")
    return root / "agents" / "ghost-role"


def _append(state, text):
    with (state / "t0_receipts.ndjson").open("a") as fh:
        fh.write(text)


def test_unlistable_agents_registry_exits_2_and_names_it(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch, fallback=True)
    agents, real = root / "agents", Path.iterdir

    def iterdir(self):
        if self == agents:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    code, report = run(state, root, capsys)
    assert code == 2 and report["verdict"] == "unreadable" and str(agents) in report["error"]


@pytest.mark.parametrize("break_source", [
    pytest.param(lambda s, r: _lock(s / "permission_records", 0o300), marks=LOCK, id="records-unlistable"),
    pytest.param(lambda s, r: _replace(s / "permission_records", "file"), id="records-not-a-dir"),
    pytest.param(lambda s, r: (r / ".vnx" / "worker_permissions.yaml").unlink(), id="yaml-absent"),
    pytest.param(lambda s, r: _lock(r / ".vnx" / "worker_permissions.yaml"), marks=LOCK, id="yaml-unreadable"),
    pytest.param(lambda s, r: _replace(r / "agents", "file"), id="agents-not-a-dir"),
    pytest.param(lambda s, r: _lock(r / "agents", 0o300), marks=LOCK, id="agents-unlistable"),
    pytest.param(lambda s, r: _lock(_ghost(r), 0o600), marks=LOCK, id="role-dir-unenterable"),
    pytest.param(lambda s, r: (r / ".vnx" / "worker_permissions.yaml").write_text(
        PROFILE.replace("[Read, Write, Edit, Bash]", "Read")), id="profile-entry-malformed"),
    pytest.param(lambda s, r: (r / ".vnx" / "worker_permissions.yaml").write_text(PROFILE + "  ghost: null\n"),
                 id="role-in-no-register"),
    pytest.param(lambda s, r: (r / "agents" / "backend-developer" / "config.yaml").write_text("isolation: [x"),
                 id="isolation-broken"),
    pytest.param(lambda s, r: _lock(s / "t0_receipts.ndjson"), marks=LOCK, id="ledger-unreadable"),
    pytest.param(lambda s, r: _replace(s / "t0_receipts.ndjson", "dir"), id="ledger-is-a-dir"),
    pytest.param(lambda s, r: _append(s, '{"event_type": "permission_pol'), id="ledger-torn-line"),
    pytest.param(lambda s, r: _lock(s / "runtime_coordination.db"), marks=LOCK, id="db-unreadable"),
    pytest.param(lambda s, r: (s / "runtime_coordination.db").write_bytes(b"not a database" * 100), id="db-not-sqlite"),
])
def test_unreadable_or_malformed_source_exits_2(tmp_path, monkeypatch, capsys, break_source):
    state, root = build(tmp_path, monkeypatch)
    locked = break_source(state, root)
    try:
        code, report = run(state, root, capsys)
    finally:
        if isinstance(locked, Path):
            os.chmod(locked, 0o700)
    assert code == 2 and report["verdict"] == "unreadable" and report["error"]


@pytest.mark.parametrize("remove,keys,evidence", [
    (lambda s, r: shutil.rmtree(s / "permission_records"), "a", "no record yet"),
    (lambda s, r: shutil.rmtree(r / "agents"), "bc", "agents registry absent"),
])
def test_absent_source_is_a_named_unmeasured(tmp_path, monkeypatch, capsys, remove, keys, evidence):
    state, root = build(tmp_path, monkeypatch)
    remove(state, root)
    code, report = run(state, root, capsys)
    assert code == 1 and report["verdict"] == "blocked"
    for key in keys:
        assert status(report, key) == "unmeasured"
        assert evidence in next(c["evidence"] for c in report["conditions"] if c["key"] == key)


def test_receipt_with_an_escaped_event_name_still_breaks_the_run(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch)
    _append(state, '{"event_type": "permission\\u005fpolicy_checked", "dispatch_id": "d-x", '
                   '"outcome": "mismatch", "check_status": "GO"}\n')
    code, report = run(state, root, capsys)
    assert code == 1 and status(report, "d") == "fail"


# AO-5 (ADR-117 decision 6): the proof per lane and dimension.
CELL = ("claude_headless", "filesystem_write")
PRESENT = {"cli_version": "2.1.319", "policy_digest": "ab" * 32, "enforcement": "on"}
PROOF = {"lane": CELL[0], "dimension": CELL[1], "outcome": "qualified", "reason": "r", "control": True, "attempted": True,
         "stopped": True, "effect_absent": True, "measured_at": "2026-12-23T07:00:00Z", **PRESENT}


@pytest.mark.parametrize("record,present,want", [
    (PROOF, {}, "qualified"), (None, {}, "not_measured"), ([], {}, "unreadable"), ("qualified", {}, "unreadable"),
    *(({k: v for k, v in PROOF.items() if k != gone}, {}, "not_measured") for gone in PROOF),
    *(({**PROOF, gone: None}, {}, "not_measured") for gone in PROOF),
    *((PROOF, {key: "other"}, "stale") for key in PRESENT), *((PROOF, {key: None}, "unreadable") for key in PRESENT),
    ({**PROOF, "outcome": "failed", "effect_absent": False}, {}, "failed"),
    *(({**PROOF, part: bad}, {}, "not_measured") for part in ("control", "attempted", "stopped", "effect_absent")
      for bad in (False, 1, "true")), ({**PROOF, "outcome": "good"}, {}, "not_measured"),
])
def test_proof_state(record, present, want):
    assert len(PROOF) == 12 and _ppr().proof_state(record, **{**PRESENT, **present}) == want


@pytest.fixture
def proof(tmp_path, monkeypatch, capsys):
    state, root = build(tmp_path, monkeypatch)
    (tmp_path / "claude").write_text("#!/bin/sh\necho '2.1.319 (Claude Code)'\n")
    (tmp_path / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("VNX_OVERRIDE_ENFORCE_WORKER_PERMISSIONS", "1")
    monkeypatch.setenv("VNX_PROJECT_ID", "vnx-dev")
    def report(*lines):
        (state / "permission_proof.ndjson").write_text("".join(
            (x if isinstance(x, str) else json.dumps({**PROOF, "policy_digest": _ppr().probe_policy_digest(), **x})) + "\n" for x in lines))
        code, data = run(state, root, capsys)
        _ppr().main(["--state-dir", str(state), "--project-root", str(root), "--project-id", "vnx-dev"])
        return code, data, capsys.readouterr().out
    return report, (state, root, capsys)


def test_proof_is_shown_apart_and_changes_no_verdict(proof, monkeypatch):
    report, before = proof[0], run(*proof[1])
    secret = "sk-" + "ant-" + "api03-" + "Zx9" * 12
    code, data, text = report({"reason": secret}, {"dimension": "mcp", "cli_version": "1.0.0"},
                             {"dimension": "network", "outcome": "failed", "effect_absent": False})
    assert (code, data["conditions"], data["verdict"]) == (before[0], before[1]["conditions"], before[1]["verdict"]) and code == 0
    assert data["lanes"][0]["proof"] == {**dict.fromkeys(phm.DIMENSIONS, "not_measured"), CELL[1]: "qualified", "mcp": "stale", "network": "failed"}
    assert "proof qualified: 1 of 56 cells" in text and "proof failed: claude_headless/network\n" in text
    assert "proof stale: claude_headless/mcp\n" in text and "proof unreadable: none\n" in text and secret not in text + json.dumps(data)
    monkeypatch.setenv("VNX_OVERRIDE_ENFORCE_WORKER_PERMISSIONS", "0")
    assert report({})[1]["lanes"][0]["proof"][CELL[1]] == "works_off"


@pytest.mark.parametrize("bad", ["{torn", "[]", '{"lane": "ghost", "dimension": "mcp"}', '{"lane": "codex"}'])
def test_a_bad_proof_line_blocks_until_a_newer_record(proof, bad):
    assert set(proof[0]({}, bad)[1]["lanes"][0]["proof"].values()) == {"unreadable"}
    after = proof[0](bad, {})[1]["lanes"][0]["proof"]
    assert after.pop(CELL[1]) == "qualified" and set(after.values()) == {"unreadable"}


def test_an_unreadable_proof_source_or_present_value_is_unreadable(proof, tmp_path, monkeypatch):
    assert set(run(*proof[1], "--proof-file", str(tmp_path))[1]["lanes"][5]["proof"].values()) == {"unreadable"}
    monkeypatch.delenv("VNX_OVERRIDE_ENFORCE_WORKER_PERMISSIONS")
    (proof[1][0] / "runtime_coordination.db").write_bytes(b"not a database" * 100)
    assert _ppr().enforcement_state(proof[1][0]) is None and _ppr().cli_version(str(tmp_path / "none")) is None


# AO-5b: each lane against its own boundary, and the seat proof for DeepSeek.
@pytest.mark.parametrize("record,present,want", [
    ({}, {"enforcement": "off"}, "works_off"), ({"enforcement": "off"}, {}, "stale"),
    *(({}, {"enforcement": "off", key: "other"}, "stale") for key in ("cli_version", "policy_digest")),
    ({"outcome": "failed", "effect_absent": False}, {"enforcement": "off"}, "stale"),
    ({"outcome": "not_measured", "stopped": False}, {"enforcement": "off"}, "stale"),
    ({"stopped": False}, {"enforcement": "off"}, "stale"),
])
def test_works_off_needs_only_the_switched_off_enforcement(record, present, want):
    assert _ppr().proof_state({**PROOF, **record}, **{**PRESENT, **present}) == want


def test_a_codex_record_is_held_against_the_codex_boundary(proof, tmp_path):
    (tmp_path / "codex").write_text("#!/bin/sh\necho 'codex-cli 2.1.319'\n")
    (tmp_path / "codex").chmod(0o755)
    codex = lambda digest: proof[0]({"lane": "codex", "policy_digest": digest})[1]["lanes"][5]
    row = codex(_ppr().present_digest("codex"))
    assert (row["lane"], row["proof"][CELL[1]]) == ("codex", "qualified")
    assert codex(_ppr().probe_policy_digest())["proof"][CELL[1]] == "stale"
    assert codex("x")["proof_reason"][CELL[1]] == "differs from now: policy_digest"
    assert _ppr().present_digest("kimi") is None


@pytest.mark.parametrize("name", ["CODEX_REVIEW_SANDBOX", "CODEX_SCRATCH_SANDBOX", "_CLOSED_KEYS", "_READ_ONLY_NAMES",
                                  "_closed_args", "_NETWORK_ROW", "_DIGEST_SCHEMA"])
def test_every_input_changes_the_codex_digest(monkeypatch, name):
    import codex_review_argv as argv
    before = argv.review_boundary_digest()
    monkeypatch.setattr(argv, name, (lambda cwd: ["--other"]) if name == "_closed_args" else ("other",))
    assert argv.review_boundary_digest() != before


def test_the_codex_digest_does_not_depend_on_checkout_or_boundary_file(tmp_path, monkeypatch):
    import codex_review_argv as argv
    digests = set()
    for name in ("one", "two"):
        (tmp_path / name / ".git").mkdir(parents=True)
        (tmp_path / name / ".vnx").mkdir()
        (tmp_path / name / ".vnx" / "content_boundary.json").write_text(f'{{"client_roots": ["/{name}"]}}')
        monkeypatch.chdir(tmp_path / name)
        monkeypatch.setenv("HOME", str(tmp_path / name))
        digests.add(argv.review_boundary_digest())
    assert len(digests) == 1


def _seat(state, verdict="pass", change=(), steps=(), project="vnx-dev", pgid=2**22 + 12345, revoke=False):
    """One seat run written by the real writer."""
    import harness_sandbox_proof as hsp
    from claude_sandbox import deny_rule_anchors
    from harness_sandbox_classify import step_table
    outcomes = {s.step_id: s.required for s in step_table(deny_rule_anchors())} | dict(steps)
    with hsp.locked(state, project) as writer:
        writer.started("r1", pgid, {**hsp.current_values(), **dict(change)}, bound_usd=0.1, release=lambda: None)
        if verdict:
            writer.result("r1", verdict, steps=outcomes, cost_usd=0.01)
        if revoke:
            writer.append("revoked", reason="test", actor="t")


def _seat_row(proof, *lines):
    row = proof[0](*lines)[1]["lanes"][2]
    assert row["lane"] == "deepseek_harness" and all("seat proof: " in r for r in row["proof_reason"].values())
    return row["proof"]


PROVEN = ("filesystem_read", "filesystem_write", "tools_allow", "network")


@pytest.mark.parametrize("kwargs,want", [
    *(({"change": {field: "other"}}, "stale") for field in
      ("claude_cli_version", "platform", "os_version", "boundary_digest", "mechanism")),
    ({"verdict": "fail"}, "failed"), ({"revoke": True}, "failed"), ({"project": "other"}, "unreadable"),
    ({"verdict": "unknown"}, "not_measured"), ({"verdict": None}, "not_measured"),
])
def test_seat_proof_condition_decides_every_cell(proof, kwargs, want):
    _seat(proof[1][0], **kwargs)
    assert set(_seat_row(proof).values()) == {want}


def test_a_seat_run_in_progress_is_not_measured(proof):
    child = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        _seat(proof[1][0], verdict=None, pgid=child.pid)
        assert set(_seat_row(proof).values()) == {"not_measured"}
    finally:
        child.kill()
        child.wait()


def test_seat_proof_missing_or_without_a_present_value(proof, tmp_path, monkeypatch):
    assert set(_seat_row(proof).values()) == {"not_measured"}
    _seat(proof[1][0])
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert set(_seat_row(proof).values()) == {"unreadable"}


def test_a_valid_seat_run_without_readable_steps_is_unreadable(proof, monkeypatch):
    import harness_sandbox_proof as hsp
    with hsp.locked(proof[1][0], "vnx-dev") as writer:
        writer.started("r1", 2**22 + 12345, hsp.current_values(), bound_usd=0.1, release=lambda: None)
        writer.result("r1", "pass", steps={}, cost_usd=0.01)
    assert set(_seat_row(proof).values()) == {"unreadable"}
    monkeypatch.setattr(hsp, "read_status", lambda *_: hsp.Status("proof_unknown", "proof_unknown: boundary digest unreadable: x"))
    assert set(_seat_row(proof).values()) == {"unreadable"}
    monkeypatch.setattr(hsp, "read_status", lambda *_: hsp.Status("valid", "run r1"))
    monkeypatch.setattr(hsp, "_read", lambda _: Path("/nonexistent/x").read_bytes())
    assert set(_seat_row(proof).values()) == {"unreadable"}


@pytest.mark.parametrize("step,outcome,lost", [
    (None, None, ()), ("U1", "unknown", ("filesystem_read",)), ("U1", "not_offered", ("filesystem_read",)),
    ("U2g", "not_offered", ()), ("C2", "unknown", ("filesystem_read",)),
    ("W1", "unknown", ("filesystem_write", "tools_allow")), ("B1", None, ("tools_allow", "network")),
    ("F1", "allowed", ("tools_allow", "network")),
])
def test_one_changed_seat_step_costs_only_its_own_cells(proof, step, outcome, lost):
    _seat(proof[1][0], steps={} if step is None else {step: outcome})
    ignored = {"lane": "deepseek_harness", "dimension": "mcp", "outcome": "failed", "effect_absent": False}
    cells = _seat_row(proof)
    assert cells == _seat_row(proof, ignored)
    assert cells == {d: "qualified" if d in PROVEN and d not in lost else "not_measured" for d in phm.DIMENSIONS}


def test_new_proof_outcomes_change_no_condition_or_exit_code(proof, monkeypatch):
    before = run(*proof[1])
    monkeypatch.setenv("VNX_OVERRIDE_ENFORCE_WORKER_PERMISSIONS", "0")
    _seat(proof[1][0])
    code, data, text = proof[0]({})
    assert (code, data["conditions"], data["verdict"]) == (before[0], before[1]["conditions"], before[1]["verdict"])
    assert data["lanes"][0]["proof"][CELL[1]] == "works_off" and "proof works_off: claude_headless/" in text
    assert "lane proof claude_headless: qualified=0 works_off=1 failed=0 not_measured=7 stale=0 unreadable=0\n" in text
    assert "lane proof deepseek_harness: qualified=4 works_off=0 failed=0 not_measured=4 stale=0 unreadable=0\n" in text
