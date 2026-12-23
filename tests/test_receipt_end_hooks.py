"""V-5: the completion hooks of a report_ingested wait for the end line of its attempt. Every scan is the real
``_poll_new_reports_cycle`` in a new process; only the programs are stubs (a report file holds its receipt)."""
import json
import subprocess
from datetime import datetime, timezone
import pytest
from test_receipt_processor_heartbeat import ENV_PREAMBLE, RP_SCRIPT, _make_dirs

CALL = "import json,os,sys;open(os.environ['VNX_STATE_DIR']+'/calls','a').write(json.dumps(sys.argv[1:])+'\\n')"
STUBS = {
    "verify_claims.py": CALL, "gather_intelligence.py": CALL,
    "report_parser.py": "import sys;print(open(sys.argv[1]).read())",
    "append_receipt.py": "import os,sys;line=sys.stdin.read();p=os.environ['VNX_STATE_DIR']+'/t0_receipts.ndjson'\n"
                         "if line in open(p).read(): print('{\"status\":\"duplicate\"}')\nelse: open(p,'a').write(line)"}


class Processor:
    def __init__(self, tmp_path, **receipt):
        self.dirs, self.stubs, self.state = _make_dirs(tmp_path), tmp_path, tmp_path / "data" / "state"
        for name, body in STUBS.items():
            (tmp_path / name).write_text(body)
        self.ledger, self.memory = self.state / "t0_receipts.ndjson", self.state / "receipt_end_hooks.json"
        self.ledger.touch()
        self.report = self.state.parent / "unified_reports" / "20261223-100000-T1-x.md"
        self.report.parent.mkdir()
        self.report.write_text(json.dumps({"event_type": "report_ingested", "dispatch_id": "d-1",
                                           "project_id": "p", "attempt": 1, "terminal": "T1", **receipt}))

    def end(self, attempt=1, **fields):
        line = {**json.loads(self.report.read_text()), "event_type": "dispatch_finished", "attempt": attempt,
                "timestamp": datetime.now(timezone.utc).isoformat(), **fields}
        self.ledger.write_text(self.ledger.read_text() + json.dumps(line) + "\n")

    def scan(self):
        cmd = ENV_PREAMBLE.format(rp_script=RP_SCRIPT, **self.dirs) + (
            f'SCRIPTS_DIR="{self.stubs}"; APPEND_RECEIPT_SCRIPT="$SCRIPTS_DIR/append_receipt.py"; _poll_new_reports_cycle 1 100')
        run = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=120)
        assert run.returncode == 0, run.stderr
        self.warnings = [line for line in run.stderr.splitlines() if "[WARN] Completion hooks" in line]
        return [json.loads(line) for file in self.state.glob("calls") for line in file.read_text().splitlines()]

    def both(self, *attempt):
        return [["--dispatch-id", "d-1", "--store"], ["record-adoption", "d-1", "T1", str(self.report), *attempt]]


def test_success_runs_both_hooks_once_also_for_a_second_scan_of_the_report(tmp_path):
    rp = Processor(tmp_path)
    rp.end(end_state="completed")
    assert rp.scan() == rp.both("1")
    (rp.state / "processed_receipts.txt").unlink()
    assert rp.scan() == rp.both("1")
    rp.memory.write_text(rp.memory.read_text().replace('"adoption",', ""))  # crash between the hooks
    assert rp.scan() == rp.both("1") + rp.both("1")[1:]


@pytest.mark.parametrize("end", [{"end_state": "failed"}, {"end_state": "timed_out"}, {"end_state": "odd"},
                                 {"end_state": None}, {"status": "success"}, {"end_state": "completed", "timestamp": "?"}])
def test_any_other_end_runs_nothing(tmp_path, end):
    rp = Processor(tmp_path)
    rp.end(**end)
    assert rp.scan() == [] and json.loads(rp.memory.read_text()) == {}


def test_a_later_end_line_of_the_same_attempt_runs_both(tmp_path):
    rp = Processor(tmp_path, attempt=2)
    rp.end(end_state="completed")
    assert rp.scan() == [] and rp.warnings == []
    rp.end(attempt=2, end_state="completed")
    assert rp.scan() == rp.both("2")


def test_an_unreadable_ledger_keeps_the_entry_and_warns(tmp_path):
    rp = Processor(tmp_path)
    rp.scan()
    rp.end(end_state="completed")
    good = rp.ledger.read_text()
    rp.ledger.write_text(good + '{"dispatch_id": "d-1", broken\n')
    assert rp.scan() == [] and "corrupt" in rp.warnings[0]
    rp.ledger.unlink()
    assert rp.scan() == [] and "cannot read the ledger" in rp.warnings[0]
    rp.ledger.write_text(good)
    assert rp.scan() == rp.both("1")


def test_an_entry_over_the_limit_is_dropped_and_a_corrupt_file_is_not_overwritten(tmp_path):
    rp = Processor(tmp_path)
    rp.scan()
    rp.memory.write_text(rp.memory.read_text().replace('"noted_at": ', '"noted_at": 0, "was": '))
    assert rp.scan() == [] and "dispatch=d-1" in rp.warnings[0] and json.loads(rp.memory.read_text()) == {}
    rp.memory.write_text("{")
    assert rp.scan() == [] and "not checked" in rp.warnings[0] and rp.memory.read_text() == "{"


def test_task_complete_is_unchanged(tmp_path):
    assert (rp := Processor(tmp_path, event_type="task_complete", status="success")).scan() == rp.both() == rp.scan()
