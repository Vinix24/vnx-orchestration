"""V-5: the contract hook of a report_ingested. Every scan is the real ``_poll_new_reports_cycle`` in a new process.
The programs are stubs that note their call, so an exact list also proves that the adoption program did not run."""
import json
import subprocess
from datetime import datetime, timezone
import pytest
from test_receipt_processor_heartbeat import ENV_PREAMBLE, RP_SCRIPT, _make_dirs

CALL = "import json,os,sys;open(os.environ['VNX_STATE_DIR']+'/calls','a').write(json.dumps(sys.argv[1:])+'\\n')"
CHECK = [["--dispatch-id", "d-1", "--store"]]  # the calls of one contract check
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
        self.report = self.dirs["unified"] / "20261223-100000-T1-x.md"
        self.report.parent.mkdir()
        self.report.write_text(json.dumps({"event_type": "report_ingested", "dispatch_id": "d-1",
                                           "project_id": "p", "attempt": 1, "terminal": "T1", **receipt}))

    def end(self, attempt=1, **fields):
        line = {**json.loads(self.report.read_text()), "event_type": "dispatch_finished", "attempt": attempt,
                "timestamp": datetime.now(timezone.utc).isoformat(), **fields}
        self.ledger.write_text(self.ledger.read_text() + json.dumps(line) + "\n")
        return self

    def answer(self, code, verdict=None):
        (self.stubs / "verify_claims.py").write_text(CALL + f";print('{json.dumps({'verdict': verdict})}');sys.exit({code})")

    entry = property(lambda self: next(iter(json.loads(self.memory.read_text()).values()), None))

    def scan(self):
        cmd = ENV_PREAMBLE.format(rp_script=RP_SCRIPT, **self.dirs) + (
            f'export VNX_DISPATCH_DIR="{self.stubs}/dispatches"; SCRIPTS_DIR="{self.stubs}"; APPEND_RECEIPT_SCRIPT="$SCRIPTS_DIR/append_receipt.py"; _poll_new_reports_cycle 1 100')
        run = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=120)
        assert run.returncode == 0, run.stderr
        self.warnings = [line for line in run.stderr.splitlines() if "[WARN] Completion hook" in line]
        return [json.loads(line) for file in self.state.glob("calls") for line in file.read_text().splitlines()]


def test_success_runs_the_contract_hook_once_also_for_a_second_scan_of_the_report(tmp_path):
    rp = Processor(tmp_path).end(end_state="completed")
    assert rp.scan() == CHECK
    (rp.state / "processed_receipts.txt").unlink()
    assert rp.scan() == CHECK
    rp.memory.write_text(rp.memory.read_text().replace('"contract"\n', ""))  # crash before the mark
    assert rp.scan() == CHECK * 2 and rp.entry["done"] == ["contract"]


@pytest.mark.parametrize("code, verdict", [(17, None), (0, None), (0, "odd"), (0, "fail"), (1, None), (1, "pass"), (40, "pass")])
def test_a_hook_without_an_answer_is_not_marked_and_is_done_when_a_next_scan_succeeds(tmp_path, code, verdict):
    rp = Processor(tmp_path).end(end_state="completed")
    rp.answer(code, verdict)
    assert rp.scan() == CHECK and rp.entry["done"] == [] and f"exit code {code}," in rp.warnings[0]
    rp.answer(0, "pass")
    assert rp.scan() == CHECK * 2 == rp.scan() and rp.entry["done"] == ["contract"] and rp.warnings == []


def test_five_failures_drop_the_entry_with_one_warn_and_each_error_warns_once(tmp_path):
    rp, warned = Processor(tmp_path).end(end_state="completed"), []
    for code in (17, 17, 20, 17, 20, 0, 0):
        rp.answer(code, None if code else "pass")
        calls = rp.scan()
        warned.append(rp.warnings)
    assert calls == CHECK * 5 and rp.entry is None and [len(lines) for lines in warned] == [1, 0, 1, 0, 0, 1, 0]
    assert all(part in warned[5][0] for part in ("dropped", "dispatch=d-1", "contract", "exit code 20"))


@pytest.mark.parametrize("dispatch, error", [
    (b"## Contract\n- file_exists: /\n", None), (b"## Contract\n- file_exists: /no/such\n", None), (b"no claims\n", None),
    (None, "exit code 10, verdict error"), (b"\xff", "exit code 1, verdict none")])
def test_the_exit_codes_of_the_real_verify_claims(tmp_path, dispatch, error):
    rp = Processor(tmp_path).end(end_state="completed")
    (rp.stubs / "verify_claims.py").write_text(
        CALL + f";import runpy;runpy.run_path({str(RP_SCRIPT.parent / 'verify_claims.py')!r}, run_name='__main__')")
    (tmp_path / "dispatches" / "active").mkdir(parents=True)
    (tmp_path / "dispatches" / "active" / ("d-1.md" if dispatch else "other.md")).write_bytes(dispatch or b"")
    assert rp.scan() == CHECK and rp.entry["done"] == ([] if error else ["contract"])
    assert (error in rp.warnings[0]) if error else rp.warnings == []


@pytest.mark.parametrize("end", [{"end_state": "failed"}, {"end_state": "timed_out"}, {"end_state": "odd"},
                                 {"end_state": None}, {"status": "success"}, {"end_state": "completed", "timestamp": "?"}])
def test_any_other_end_runs_nothing(tmp_path, end):
    rp = Processor(tmp_path).end(**end)
    assert rp.scan() == [] and json.loads(rp.memory.read_text()) == {}


def test_an_unreadable_ledger_keeps_the_entry_and_a_later_end_line_of_the_same_attempt_runs_the_hook(tmp_path):
    rp = Processor(tmp_path, attempt=2).end(end_state="completed")
    assert rp.scan() == [] and rp.warnings == []
    good = rp.end(attempt=2, end_state="completed").ledger.read_text()
    rp.ledger.write_text(good + '{"dispatch_id": "d-1", broken\n')
    assert rp.scan() == [] and "corrupt" in rp.warnings[0]
    rp.ledger.unlink()
    assert rp.scan() == [] and "cannot read the ledger" in rp.warnings[0]
    rp.ledger.write_text(good)
    assert rp.scan() == CHECK


def test_an_entry_over_the_limit_is_dropped_and_a_corrupt_file_is_not_overwritten(tmp_path):
    rp = Processor(tmp_path)
    rp.scan()
    rp.memory.write_text(rp.memory.read_text().replace('"noted_at": ', '"noted_at": 0, "was": '))
    assert rp.scan() == [] and "dispatch=d-1" in rp.warnings[0] and json.loads(rp.memory.read_text()) == {}
    rp.memory.write_text("{")
    assert rp.scan() == [] and "not checked" in rp.warnings[0] and rp.memory.read_text() == "{"


def test_task_complete_is_unchanged(tmp_path):
    rp = Processor(tmp_path, event_type="task_complete", status="success")
    rp.answer(17)  # no retry for a legacy line
    assert rp.scan() == [*CHECK, ["record-adoption", "d-1", "T1", str(rp.report)]] == rp.scan() and not rp.memory.exists()
