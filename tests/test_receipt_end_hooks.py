"""V-5: the contract check of a report_ingested. Every scan is the real ``_poll_new_reports_cycle`` in a new process.
The programs are stubs that note their call, so an exact list also proves that the adoption program did not run."""
import json
import subprocess
from datetime import datetime, timezone
import pytest
import receipt_end_hooks as hooks
from test_receipt_processor_heartbeat import ENV_PREAMBLE, RP_SCRIPT, _make_dirs

CALL = "import json,os,sys;open(os.environ['VNX_STATE_DIR']+'/calls','a').write(json.dumps(sys.argv[1:])+'\\n')"
CHECK = [["--dispatch-id", "d-1", "--store"]]  # the calls of one contract check
AGAIN = "_poll_new_reports_cycle 2 100"
NOTE, BOOKED = '{"event_type": "note"}\n', {"event_type": "report_ingested"}
STUBS = {
    "verify_claims.py": CALL + ";print('{\"verdict\": \"pass\"}')", "gather_intelligence.py": CALL,
    "report_parser.py": "import sys;print(open(sys.argv[1]).read())",
    "append_receipt.py": "import os,sys;line=sys.stdin.read();p=os.environ['VNX_STATE_DIR']+'/t0_receipts.ndjson'\n"
                         "if line in open(p).read(): print('{\"status\":\"duplicate\"}')\nelse: open(p,'a').write(line)"}


class Processor:
    def __init__(self, tmp_path, **receipt):
        self.stubs, self.state = tmp_path, tmp_path / "data" / "state"
        # the folder that vnx_paths.sh also picks when it drops VNX_REPORTS_DIR for an inherited VNX_HOME
        self.dirs = {**_make_dirs(tmp_path), "unified": self.state.parent / "unified_reports"}
        for name, body in STUBS.items():
            (tmp_path / name).write_text(body)
        self.ledger, self.memory = self.state / "t0_receipts.ndjson", self.state / "receipt_end_hooks.json"
        self.ledger.touch()
        hooks.settle(self.memory, "", "0")
        self.lock = self.state / ".receipt_end_hooks.json.lock"  # a folder here makes every state write fail
        self.lock.unlink()
        self.receipt = {**BOOKED, "dispatch_id": "d-1", "project_id": "p", "attempt": 1, "terminal": "T1", **receipt}
        self.report = self.dirs["unified"] / "20261223-100000-T1-x.md"
        self.report.parent.mkdir()
        self.report.write_text(json.dumps(self.receipt))

    def end(self, **fields):
        line = {**self.receipt, "event_type": "dispatch_finished", "end_state": "completed",
                "timestamp": datetime.now(timezone.utc).isoformat(), **fields}
        self.ledger.write_text(self.ledger.read_text() + json.dumps(line) + "\n")
        return self

    def scan(self, then=":"):
        cmd = ENV_PREAMBLE.format(rp_script=RP_SCRIPT, **self.dirs) + (
            f'export VNX_DISPATCH_DIR="{self.stubs}/dispatches"; SCRIPTS_DIR="{self.stubs}"; APPEND_RECEIPT_SCRIPT="$SCRIPTS_DIR/append_receipt.py"; _poll_new_reports_cycle 1 100; {then}')
        run = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=120)
        assert run.returncode == 0, run.stderr
        self.log, self.warnings = run.stderr, [x for x in run.stderr.splitlines() if "[WARN] Contract check" in x]
        return [json.loads(line) for file in self.state.glob("calls") for line in file.read_text().splitlines()]


@pytest.mark.parametrize("bad, reason", [
    (None, "Is a directory"), ("{", "JSONDecodeError"), ('{"version": 2}', "unknown version"), ("[]", "TypeError")])
def test_a_state_that_cannot_be_used_while_the_report_is_booked_loses_no_check(tmp_path, bad, reason):
    rp = Processor(tmp_path).end()
    state = rp.memory.read_text()
    rp.memory.write_text(bad) if bad else rp.lock.mkdir()
    assert rp.scan(AGAIN) == [] and "report_ingested" in rp.ledger.read_text()
    assert len(rp.warnings) == 1 and reason in rp.warnings[0] and rp.memory.read_text() == (bad or state)
    rp.memory.write_text(state) if bad else rp.lock.rmdir()
    assert rp.scan() == CHECK == rp.scan()


def test_five_failures_stay_a_mark_also_when_the_same_report_comes_again(tmp_path):
    rp, warnings = Processor(tmp_path).end(), []
    for code, verdict in [(17, None), (17, None), (0, "odd"), (0, "fail"), (1, "pass"), (0, "pass"), (0, "pass")]:
        (tmp_path / "verify_claims.py").write_text(CALL + f";print('{json.dumps({'verdict': verdict})}');sys.exit({code})")
        rp.scan()
        warnings.append(rp.warnings)
    assert [len(lines) for lines in warnings] == [1, 0, 1, 1, 1, 1, 0] and "dropped for dispatch=d-1" in warnings[5][0]
    (rp.state / "processed_receipts.txt").unlink()
    assert rp.end(**BOOKED).scan() == rp.scan() == CHECK * 5


def test_the_first_run_checks_what_this_process_books_and_nothing_older(tmp_path):
    rp = Processor(tmp_path).end()
    end, _ = rp.ledger.read_text(), rp.ledger.write_text("")
    size = rp.end(dispatch_id="old").end(dispatch_id="old", **BOOKED).ledger.stat().st_size
    rp.lock.mkdir()  # not even the start can be stored during the first scan
    rp.memory.unlink()
    assert rp.scan(f"rmdir '{rp.lock}'; echo '{end.strip()}' >> \"$RECEIPT_FILE\"; {AGAIN}; {AGAIN}") == CHECK and rp.log.count(f"start at byte {size} of") == 1


def test_a_crash_between_the_read_and_the_write_reads_the_same_lines_again(tmp_path, monkeypatch):
    rp = Processor(tmp_path).end().end(**BOOKED)
    before = rp.memory.read_bytes()
    monkeypatch.setattr(hooks, "atomic_write_text", lambda *_: 1 / 0)
    pytest.raises(ZeroDivisionError, hooks.settle, rp.memory, "never run", "")
    assert rp.memory.read_bytes() == before and rp.scan() == CHECK


@pytest.mark.parametrize("more", [0, 99])  # the compacted ledger is shorter, or longer with other bytes
def test_a_compacted_ledger_is_read_again_and_repeats_no_check(tmp_path, more):
    rp, old = Processor(tmp_path), {"dispatch_id": "old", "timestamp": "2026-01-01T00:00:00Z"}
    rp.ledger.write_text(NOTE * 9)
    assert rp.end().scan() == CHECK
    rp.ledger.write_text(rp.ledger.read_text().replace(NOTE, "") + NOTE * more)
    rp.end(**old).end(**{**old, **BOOKED}).end(dispatch_id="d-2").end(dispatch_id="d-2", **BOOKED)
    assert rp.scan(AGAIN) == [*CHECK, ["--dispatch-id", "d-2", "--store"]] and rp.log.count("read again") == 1


@pytest.mark.parametrize("more, reason", [("{broken\n", "is corrupt"), ("7\n", "no object"), (None, "No such file"), ("torn", "")])
def test_a_bad_or_a_torn_ledger_moves_and_runs_nothing_until_it_is_whole(tmp_path, more, reason):
    rp = Processor(tmp_path)
    assert rp.scan() == []
    good, state = rp.end().ledger.read_text(), rp.memory.read_text()
    rp.ledger.unlink() if more is None else rp.ledger.write_text(good[:-9] if more == "torn" else good + more)
    assert rp.scan(AGAIN) == [] and rp.memory.read_text() == state and len(rp.warnings) == bool(reason) and reason in rp.log
    rp.ledger.write_text(good)
    assert rp.scan() == CHECK


@pytest.mark.parametrize("dispatch, error", [
    (b"## Contract\n- file_exists: /\n", None), (b"## Contract\n- file_exists: /no/such\n", None), (b"no claims\n", None),
    (None, "exit code 10, verdict 'error'"), (b"\xff", "exit code 20, verdict 'error'")])
def test_the_exit_codes_of_the_real_verify_claims(tmp_path, dispatch, error):
    rp, active = Processor(tmp_path).end(), tmp_path / "dispatches" / "active"  # where the real program looks
    (tmp_path / "verify_claims.py").write_text(CALL + f";import runpy;runpy.run_path({str(RP_SCRIPT.parent / 'verify_claims.py')!r}, run_name='__main__')")
    active.mkdir(parents=True)
    (active / ("d-1.md" if dispatch else "other.md")).write_bytes(dispatch or b"")
    assert rp.scan() == CHECK and (error is None or error in rp.warnings[0])
    (active / "d-1.md").write_bytes(b"no claims\n")
    assert rp.scan() == CHECK * (2 if error else 1) == rp.scan()


@pytest.mark.parametrize("end, dropped", [
    ({"end_state": "failed"}, 1), ({"end_state": "timed_out"}, 1), ({"end_state": "odd"}, 1), ({"timestamp": "?"}, 1),
    ({"end_state": None, "status": "success"}, 1), ({"attempt": 2}, 0), ({"dispatch_id": "d-10"}, 0), ({"project_id": "q"}, 0)])
def test_any_other_end_runs_nothing_and_the_wait_has_a_limit(tmp_path, monkeypatch, capsys, end, dropped):
    rp = Processor(tmp_path).end(**end)
    assert rp.scan() == [] and rp.log.count("check dropped for dispatch=d-1") == dropped
    monkeypatch.setattr(hooks, "WAIT_LIMIT_SECONDS", -1)
    hooks.settle(rp.memory, "never run", "")
    assert capsys.readouterr().out.count("dispatch=d-1 attempt=1: no end line") == 1 - dropped and rp.end().scan() == []


def test_task_complete_is_unchanged(tmp_path):
    rp = Processor(tmp_path, event_type="task_complete", status="success")
    assert rp.scan() == [*CHECK, ["record-adoption", "d-1", "T1", str(rp.report)]] == rp.scan()
