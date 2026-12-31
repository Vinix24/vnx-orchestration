"""The seat proof record (ADR-100 A8.5): validity, lock, recovery, revoke and reset."""
import hashlib
import importlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

NOW = {"claude_cli_version": "2.1.341", "platform": "darwin", "os_version": "27.0",
       "boundary_digest": "d" * 64, "mechanism": "restricted_settings"}
DEAD = 2**22 + 12345


@pytest.fixture
def proof():
    return importlib.import_module("harness_sandbox_proof")


@pytest.fixture
def alive():
    child = subprocess.Popen(["sleep", "60"], start_new_session=True)
    yield child.pid
    child.kill()
    child.wait()


def run(proof, d, run_id="r1", verdict="pass", pgid=DEAD, steps=None):
    with proof.locked(d, "vnx-dev") as w:
        w.started(run_id, pgid, NOW, bound_usd=0.1, release=lambda: None)
        if verdict:
            w.result(run_id, verdict, steps=steps or {"C2": "ok"}, cost_usd=0.01)


def cond(proof, d, current=NOW):
    return proof.read_status(d, "vnx-dev", current).condition


def lines(d):
    return [json.loads(x) for x in (d / "sandbox_proof.ndjson").read_text().splitlines()]


def cli(proof, d, action):
    return proof.main([action, "--reason", "test", "--state-dir", str(d), "--project-id", "vnx-dev"])


def test_pass_is_valid_and_missing_is_not(proof, tmp_path):
    assert cond(proof, tmp_path) == "proof_missing"
    run(proof, tmp_path)
    assert cond(proof, tmp_path) == "valid"
    assert all(x["project_id"] == "vnx-dev" for x in lines(tmp_path))
    assert proof.read_status(tmp_path, "other", NOW).condition == "record_unreadable"


@pytest.mark.parametrize("bad", ["missing", None, 7, "other"])
@pytest.mark.parametrize("index,field", [
    *[(i, f) for i in (0, 1) for f in [*NOW, "run_id", "event", "project_id"]],
    (0, "child_pgid"), (1, "verdict")])
def test_bad_field_is_never_valid(proof, tmp_path, field, index, bad):
    run(proof, tmp_path)
    rows = lines(tmp_path)
    if field == "child_pgid" and bad == 7:
        bad = True
    rows[index].pop(field) if bad == "missing" else rows[index].update({field: bad})
    (tmp_path / "sandbox_proof.ndjson").write_text("".join(json.dumps(r) + "\n" for r in rows))
    status = proof.read_status(tmp_path, "vnx-dev", NOW)
    assert status.condition != "valid" and status.detail


@pytest.mark.parametrize("older", ["pass", "unknown"])
def test_steps_belong_to_the_deciding_run(proof, tmp_path, monkeypatch, older):
    run(proof, tmp_path, "r1", older, steps={"C2": "older"})
    run(proof, tmp_path, "r2", steps={"C2": "newer"})
    monkeypatch.setattr(proof, "current_values", lambda: NOW)
    status, steps = proof.valid_run(tmp_path, "vnx-dev")
    assert (status.detail, steps) == ("run r2", {"C2": "newer"})


def test_result_without_started_and_unreadable_current_are_invalid(proof, tmp_path, monkeypatch):
    run(proof, tmp_path)
    record = tmp_path / "sandbox_proof.ndjson"
    record.write_text(record.read_text().splitlines()[1] + "\n")
    assert cond(proof, tmp_path) == "proof_unknown"
    run(proof, tmp_path, "r2")
    monkeypatch.setattr(proof.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("gone")))
    assert proof.read_status(tmp_path, "vnx-dev").condition == "cli_version_unreadable"


def test_failed_started_write_releases_nothing(proof, tmp_path, monkeypatch):
    released = []
    monkeypatch.setattr(proof.os, "write", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError), proof.locked(tmp_path, "vnx-dev") as w:
        w.started("r1", DEAD, NOW, bound_usd=0.1, release=lambda: released.append(1))
    assert released == []


def test_short_write_is_completed_and_nan_is_refused(proof, tmp_path, monkeypatch):
    real = os.write
    monkeypatch.setattr(proof.os, "write", lambda fd, data: real(fd, data[:7]))
    run(proof, tmp_path)
    assert cond(proof, tmp_path) == "valid"
    with pytest.raises(ValueError), proof.locked(tmp_path, "vnx-dev") as w:
        w.started("r2", DEAD, NOW, bound_usd=float("nan"), release=lambda: None)
    assert len(lines(tmp_path)) == 2


def test_orphaned_run_stays_in_progress(proof, tmp_path, alive):
    run(proof, tmp_path, verdict=None, pgid=alive)
    assert cond(proof, tmp_path) == "run_in_progress"
    with pytest.raises(proof.ProofRefused, match="run_in_progress"):
        run(proof, tmp_path, "r2")
    with (tmp_path / "sandbox_proof.ndjson").open("a") as fh:
        fh.write('{"event":"started"')
    assert cli(proof, tmp_path, "--reset") == 0
    assert cond(proof, tmp_path) == "run_in_progress"


def test_dead_orphan_is_started_last(proof, tmp_path):
    run(proof, tmp_path, verdict=None)
    assert cond(proof, tmp_path) == "proof_started_last"


@pytest.mark.parametrize("action,condition", [("--revoke", "proof_revoked"), ("fail", "proof_failed")])
def test_terminal_refusal_holds_until_reset(proof, tmp_path, action, condition):
    run(proof, tmp_path)
    saved = (tmp_path / "sandbox_proof.ndjson").read_text()
    run(proof, tmp_path, "r0", "fail") if action == "fail" else cli(proof, tmp_path, action)
    with pytest.raises(proof.ProofRefused, match=condition):
        run(proof, tmp_path, "r2")
    with (tmp_path / "sandbox_proof.ndjson").open("a") as fh:
        fh.write(saved.replace('"r1"', '"r3"'))
    assert cond(proof, tmp_path) == condition
    with (tmp_path / "sandbox_proof.ndjson").open("a") as fh:
        fh.write("torn")
    with pytest.raises(proof.ProofRefused):
        run(proof, tmp_path, "r4")
    assert cond(proof, tmp_path) == condition
    assert cli(proof, tmp_path, "--reset") == 0
    assert cond(proof, tmp_path) == "proof_missing"
    run(proof, tmp_path, "r5")
    assert cond(proof, tmp_path) == "valid"


@pytest.mark.parametrize("torn,latched", [('{"event":"started","run_id":"r2"', False),
                                          ('{"event":"result","verdict":"fa', True), ('{"ev', True)])
def test_torn_line_is_quarantined(proof, tmp_path, torn, latched):
    run(proof, tmp_path)
    record = tmp_path / "sandbox_proof.ndjson"
    record.write_text(record.read_text() + torn)
    old = record.read_bytes()
    assert cond(proof, tmp_path) == "record_unreadable"
    with proof.locked(tmp_path, "vnx-dev"):
        pass
    (kept,) = tmp_path.glob("sandbox_proof.*.quarantine.ndjson")
    (head,) = lines(tmp_path)
    assert kept.read_bytes() == old
    assert (head["event"], head["quarantine_file"], head["sha256"], head["line_count"]) == (
        "recovered", kept.name, hashlib.sha256(old).hexdigest(), 3)
    assert cond(proof, tmp_path) == ("record_unreadable" if latched else "proof_missing")
    if not latched:
        run(proof, tmp_path, "r3")
        assert cond(proof, tmp_path) == "valid"


PASS = '{"event":"result","verdict":"pass","run_id":"r9","steps":{}}'
STARTED = '{"event":"started","run_id":"r9"'


@pytest.mark.parametrize("torn", [
    PASS + '{"event":"revoked","project_id":"vnx-dev"}\n', PASS + '{"event":"revoked"', PASS + '{"ev',
    PASS + 'x', STARTED + '{"event":"result","verdict":"fail"}', STARTED + '{"event":"recovered"',
    STARTED + 'vent":"revoked"', STARTED + '{"event":"started"', STARTED + "{", STARTED + "}\n"])
def test_ambiguous_torn_line_needs_a_reset(proof, tmp_path, torn):
    (tmp_path / "sandbox_proof.ndjson").write_text(torn)
    with pytest.raises(proof.ProofRefused, match="record_unreadable"):
        run(proof, tmp_path)
    assert cond(proof, tmp_path) == "record_unreadable"
    assert cli(proof, tmp_path, "--reset") == 0
    run(proof, tmp_path, "r2")
    assert cond(proof, tmp_path) == "valid"


@pytest.mark.parametrize("torn", [PASS, PASS[:-9], STARTED + ',"child_p', '{"event":"reset","reason":"o'])
def test_single_cut_harmless_event_needs_no_reset(proof, tmp_path, torn):
    (tmp_path / "sandbox_proof.ndjson").write_text(torn)
    run(proof, tmp_path)
    assert cond(proof, tmp_path) == "valid"


def test_revoke_waits_for_the_running_result(proof, tmp_path):
    codes = []
    revoke = threading.Thread(target=lambda: codes.append(cli(proof, tmp_path, "--revoke")))
    with proof.locked(tmp_path, "vnx-dev") as w:
        w.started("r1", DEAD, NOW, bound_usd=0.1, release=revoke.start)
        revoke.join(0.3)
        assert revoke.is_alive()
        w.result("r1", "pass", steps={}, cost_usd=None)
    revoke.join(10)
    assert codes == [0] and [x["event"] for x in lines(tmp_path)] == ["started", "result", "revoked"]
    assert cond(proof, tmp_path) == "proof_revoked"


def test_revoke_timeout_writes_nothing(proof, tmp_path, monkeypatch, capsys):
    run(proof, tmp_path)
    before = (tmp_path / "sandbox_proof.ndjson").read_bytes()
    monkeypatch.setattr(proof, "REVOKE_LOCK_WAIT_S", 0.2)
    with proof.locked(tmp_path, "vnx-dev"):
        assert cli(proof, tmp_path, "--revoke") == 2
    assert "revoke_lock_timeout" in capsys.readouterr().err
    assert (tmp_path / "sandbox_proof.ndjson").read_bytes() == before
