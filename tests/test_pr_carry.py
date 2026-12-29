"""pr-carry (ADR-127) through the real command, against a fake ``gh`` and an invented home.

No top-level import of the new module: on the base code every test fails on its own assertion."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "scripts" / "pr_carry_cli.py"
HEAD, OTHER_HEAD = "a" * 40, "b" * 40
PROJECT, DISPATCH = "carry-proj", "dlv-carry-1"
INVENTED = "gh" + "p_" + "Z9" * 18

FAKE_GH = r'''
import base64, json, os, sys, time
from pathlib import Path
ctl = json.loads(Path(os.environ["FAKE_GH_CTL"]).read_text())
args = " ".join(sys.argv[1:])
Path(os.environ["FAKE_GH_CTL"]).with_name("calls").open("a").write(json.dumps(sys.argv[1:]) + "\n")
def fail(text):
    sys.stderr.write(text)
    sys.exit(1)
def answer(body):
    print("HTTP/2.0 200 OK\n\n" + json.dumps(body))
    sys.exit(0)
if ctl.get("fail_on") and ctl["fail_on"] in args:
    fail("HTTP 500 " + ctl["error"])
if "config get user" in args or "api --hostname github.com user" in args:
    print("tester")
elif args.startswith("pr view"):
    head, ledger = ctl["head"], Path(os.environ["VNX_STATE_DIR"]) / "t0_receipts.ndjson"
    if ctl.get("moves_to") and ledger.is_file() and any(
            (row.get("step"), row.get("code")) == ("seats", "passed")
            for row in map(json.loads, ledger.read_text().splitlines())):
        reads = Path(os.environ["FAKE_GH_CTL"]).with_name("reads_after_seats")
        reads.open("a").write("x")
        head = ctl["moves_to"] if len(reads.read_text()) > 1 else head
    print(json.dumps({"headRefOid": head, "headRefName": ctl["branch"], "state": ctl["state"],
                      "baseRefName": "main"}))
elif "/contents/" in args:
    if ctl.get("protection") is None:
        fail("HTTP 404: Not Found")
    print(json.dumps({"content": base64.b64encode(ctl["protection"].encode()).decode()}))
elif "commits/main" in args:
    print("c" * 40)
elif "actions/workflows?" in args:
    end = time.monotonic() + 15
    while ctl.get("hold") and not Path(ctl["hold"]).exists() and time.monotonic() < end:
        time.sleep(0.05)
    ctl = json.loads(Path(os.environ["FAKE_GH_CTL"]).read_text())
    rows = [{"name": n, "path": ".github/workflows/" + f} for n, f in ctl["workflows"]]
    answer({"total_count": len(rows), "workflows": rows})
elif "/runs?" in args:
    rows = [{"id": 77, "run_attempt": 1, "status": ctl["status"], "conclusion": ctl["conclusion"],
             "event": "pull_request", "head_sha": ctl["run_head"]}]
    answer({"workflow_runs": rows if "workflows/" + ctl["workflows"][0][1] + "/" in args else []})
elif "pulls?state=open" in args:
    answer([{"number": n, "head": {"sha": ctl["list_head"]}} for n in (5, 6)] if ctl["list_head"] else [])
elif "/pulls/5" in args:
    answer({"state": "closed", "merged": False})
else:
    fail("unexpected call: " + args)
'''


FAKE_MANAGER = r'''
import json, os, subprocess, sys, time
from pathlib import Path
REPO = Path({repo!r})
sys.path[:0] = [str(REPO / "scripts"), str(REPO / "scripts" / "lib")]
import atomic_io, gate_run_guard, review_rounds
here = Path(__file__).parent
ctl = json.loads((here / "review.json").read_text())
argv = sys.argv[1:]
opt = lambda name: argv[argv.index(name) + 1]
pr, stack = int(opt("--pr")), opt("--review-stack").split(",")
state = Path(os.environ["VNX_STATE_DIR"])
gates = state / "review_gates"
head = json.loads(Path(os.environ["FAKE_GH_CTL"]).read_text())["head"]
def note(name, line):
    (here / name).open("a").write(line + "\n")
def until(path):
    end = time.monotonic() + 30
    while not Path(path).exists() and time.monotonic() < end:
        time.sleep(0.05)
def verdict(seat, gate, request):
    old = gates / "results" / f"pr-{{pr}}-{{gate}}.json"
    if old.exists() and json.loads(old.read_text())["commit_sha"] == head:
        return
    lock = gate_run_guard.acquire(state, pr_ref=pr, gate=gate, head_sha=head)
    note("asks", f"start {{pr}} {{gate}}")
    if ctl.get("hold"):
        until(ctl["hold"])
    report = state.parent / f"pr-{{pr}}-{{gate}}.md"
    report.write_text("# review\n\nThe reviewer read the whole diff.\n")
    record = {{"gate": gate, "pr_id": str(pr), "pr_number": pr, "status": "pass", "commit_sha": head,
              "branch": opt("--branch"), "contract_hash": "sha256:" + gate, "report_path": str(report),
              "blocking_findings": [], "advisory_findings": [], "recorded_at": "2026-12-28T10:00:00Z",
              **request, **ctl.get("record", {{}})}}
    path = gates / "results" / f"pr-{{pr}}-{{gate}}.json"
    review_rounds.open_pr(review_rounds.ledger_path(gates), review_rounds.store_project_id(gates), pr,
                          basis=review_rounds.BASIS_NEW, evidence=0)
    review_rounds.book_result_verdict(path, record, gate=gate, on_disk=None)
    atomic_io.atomic_write_json(path, record)
    note("ran", gate)
    lock.release()
note("asks", "ask " + ",".join(stack))
if ctl.get("real"):  # the real request handler; only the reviewer run itself is replaced
    import gate_recorder, review_gate_manager
    def run(self, *, gate, pr_number=None, pr_id=""):
        note("executed", gate)  # every run the handler starts, also one this fake would not write twice
        verdict(gate, gate, {{"seat": gate}})
        request = gates / "requests" / f"pr-{{pr}}-{{gate}}.json"
        stamped = json.loads(request.read_text())
        stamped["review_risk"]["caller"] = "high"  # the second seat is required only from here on
        atomic_io.atomic_write_json(request, stamped)
        return json.loads((gates / "results" / f"pr-{{pr}}-{{gate}}.json").read_text())
    gate_recorder.get_pr_head_sha = lambda number: head
    review_gate_manager.ReviewGateManager.execute_gate = run
    sys.exit(review_gate_manager.main(argv))
if ctl.get("say"):
    print(ctl["say"], file=sys.stderr)
if ctl.get("hang"):
    below = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    note("pids", f"{{os.getpid()}} {{below.pid}}")
    time.sleep(60)
(gates / "results").mkdir(parents=True, exist_ok=True)
(gates / "requests").mkdir(parents=True, exist_ok=True)
note("pids", str(os.getpid()))
for seat in stack:
    gate = ctl.get("readers", {{}}).get(seat, seat)
    request = {{"gate": gate, "seat": seat, "pr_id": str(pr), "pr_number": pr, "commit_sha": head}}
    if gate != seat:
        request.update(takeover=True, takeover_from=seat, takeover_path=[{{"gate": seat, "reason": "builder_vendor"}}])
    atomic_io.atomic_write_json(gates / "requests" / f"pr-{{pr}}-{{gate}}.json", request)
    verdict(seat, gate, {{k: v for k, v in request.items() if k.startswith("takeover") or k == "seat"}})
'''


class World:
    def __init__(self, tmp: Path):
        self.tmp, self.root, self.state = tmp, tmp / "proj", tmp / "data" / "state"
        self.home, self.ctl_path = tmp / "home", tmp / "ctl.json"
        for folder in (self.root, self.state, self.home, tmp / "bin"):
            folder.mkdir(parents=True)
        (tmp / ".vnx-project-id").write_text(PROJECT + "\n")
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "remote", "add", "origin",
                        "https://github.com/acme/widget.git"], check=True)
        fake = tmp / "bin" / "gh"
        fake.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        fake.chmod(0o755)
        self.ctl = {"head": HEAD, "branch": f"dispatch/{DISPATCH}", "state": "OPEN", "list_head": HEAD,
                    "run_head": HEAD, "status": "completed", "conclusion": "success",
                    "workflows": [["VNX CI", "vnx-ci.yml"]]}
        self.set()
        self.manager = tmp / "bin" / "manager.py"
        self.manager.write_text(FAKE_MANAGER.format(repo=str(REPO)))
        self.review()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("VNX_") and k not in ("GH_TOKEN", "GITHUB_TOKEN", "PROJECT_ROOT")}
        self.env.update(HOME=str(self.home), PATH=f"{tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
                        FAKE_GH_CTL=str(self.ctl_path), PROJECT_ROOT=str(self.root), VNX_PROJECT_ID=PROJECT,
                        VNX_DATA_DIR=str(tmp / "data"), VNX_DATA_DIR_EXPLICIT="1", VNX_STATE_DIR=str(self.state),
                        VNX_OVERRIDE_DEFAULT_REVIEW_STACK="codex_gate", GIT_ALLOW_PROTOCOL="file")

    def set(self, **changes):
        self.ctl.update(changes)
        part = self.ctl_path.with_suffix(".part")
        part.write_text(json.dumps(self.ctl))
        os.replace(part, self.ctl_path)

    def review(self, **control):
        (self.tmp / "bin" / "review.json").write_text(json.dumps(control))

    def asked(self):
        log = self.tmp / "bin" / "asks"
        return log.read_text().splitlines() if log.is_file() else []

    def decide(self, *decisions, project=PROJECT, tail=""):
        lines = [json.dumps({"decision_type": "outcome_decision", "decision": d, "project_id": project,
                             "dispatch_id": DISPATCH}) + "\n" for d in decisions]
        (self.state / "t0_decision_log.jsonl").write_text("".join(lines) + tail)

    def command(self, *args):
        extra = ["--review-manager", str(self.manager)] if args[0] == "start" else []
        return [sys.executable, str(CLI), "--project-root", str(self.root), *args, *extra]

    def run(self, *args):
        return subprocess.run(self.command(*args), env=self.env, capture_output=True, text=True, timeout=90)

    def start(self, *extra, pr="5"):
        head = self.ctl["head"] if len(self.ctl["head"]) >= 12 else HEAD
        return self.run("start", pr, "--dispatch-id", DISPATCH, "--head", head, *extra)

    def wait(self, minutes="1", pr="5"):
        return self.run("wait", pr, "--timeout", minutes, "--json")

    def file(self, suffix="json") -> Path:
        return self.state / "pr_carry" / f"5.{suffix}"

    def events(self):
        ledger = self.state / "t0_receipts.ndjson"
        rows = [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.is_file() else []
        return [r for r in rows if r.get("event_type") == "pr_carry_step"]


def until(condition, seconds=30.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "condition not reached"
        time.sleep(0.05)


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    made.decide("accept")
    yield made
    try:  # a chain that a failed test left behind must not outlive it
        pid = json.loads(made.file().read_text())["pid"]
        if pid != os.getpid():  # one test writes the pid of the test run itself
            os.kill(pid, 9)
    except (OSError, ValueError, KeyError):
        pass


def ended(world, *start_args):
    started = world.start(*start_args)
    assert started.returncode == 0, started.stdout + started.stderr
    done = world.wait()
    assert done.stdout, done.stderr
    return done.returncode, json.loads(done.stdout.splitlines()[-1])


CASES = [
    ({}, 0, "ready", "passed"),
    ({"conclusion": "failure"}, 3, "ci_red", "ci_red"),
    ({"conclusion": "neutral"}, 7, "ci_unknown", "ci_unknown"),
    ({"list_head": OTHER_HEAD}, 3, "head_moved", "head_moved"),
    ({"list_head": None}, 3, "pr_closed", "pr_closed"),
    ({"workflows": [["VNX CI", "checks.yml"]]}, 0, "ready", "passed"),
    ({"workflows": [["VNX CI", "a.yml"], ["VNX CI", "b.yml"]]}, 7, "ci_unknown", "ci_unknown"),
    ({"workflows": [["Build", "vnx-ci.yml"]]}, 7, "ci_unknown", "ci_unknown"),
]


@pytest.mark.parametrize("changes,code,word,event", CASES)
def test_each_outcome_of_the_ci_step(world, changes, code, word, event):
    world.set(**changes)
    exit_code, end = ended(world)
    assert (exit_code, end["result"], end["head"]) == (code, word, HEAD)
    assert [(e["step"], e["code"], e["project_id"], e["pr_number"], e["commit_sha"]) for e in world.events()][:1] == [
        ("ci", event, PROJECT, 5, HEAD)]
    if word == "ci_red":
        assert end["run_id"] == 77


def test_a_run_still_going_at_the_limit_is_timed_out(world):
    world.set(status="in_progress", conclusion=None)
    exit_code, end = ended(world, "--ci-limit-minutes", "0.1")
    assert (exit_code, end["result"], end["step"]) == (7, "timed_out", 1)


@pytest.mark.parametrize("setting,code,word", [("0", 3, "no_ci"), ("maybe", 7, "ci_unknown")])
def test_the_ci_requirement_switched_off_or_unreadable_never_goes_on(world, setting, code, word):
    (world.tmp / "vnxhome").mkdir()  # no fabric dial that keeps CI required whatever the project says
    world.env.update(VNX_CI_GATE_REQUIRED=setting, VNX_HOME=str(world.tmp / "vnxhome"))
    exit_code, end = ended(world)
    assert (exit_code, end["result"]) == (code, word)


def test_an_event_that_cannot_be_written_stops_the_chain(world):
    (world.state / "t0_receipts.ndjson").mkdir()
    exit_code, end = ended(world)
    assert (exit_code, end["result"]) == (3, "ledger_unwritable")
    assert json.loads(world.file().read_text())["done"] == 0


@pytest.mark.parametrize("arrange", [
    lambda w: (w.state / "t0_decision_log.jsonl").write_text(""),
    lambda w: w.decide("reject"),
    lambda w: w.decide("accept", "reject"),
    lambda w: w.decide("accept", project="other-proj"),
    lambda w: w.decide("accept", tail="{half\n"),
    lambda w: (w.state / "t0_decision_log.jsonl").unlink(),
], ids=["none", "reject", "replaced", "other-project", "broken-line", "no-log"])
def test_without_an_accept_nothing_starts(world, arrange):
    arrange(world)
    refused = world.start()
    assert (refused.returncode, refused.stdout.strip()) == (3, "no_accept pr=5")
    assert not world.file().exists() and world.events() == []


@pytest.mark.parametrize("changes,word", [({"branch": "dispatch/dlv-carry-10"}, "other_dispatch"),
                                          ({"state": "MERGED"}, "pr_closed"), ({"head": "abc"}, "pr_unreadable")])
def test_a_pr_that_is_not_the_one_of_the_dispatch_is_refused(world, changes, word):
    world.set(**changes)
    refused = world.start()
    assert (refused.returncode, refused.stdout.strip()) == (3, f"{word} pr=5")
    assert not world.file().exists()


@pytest.mark.parametrize("content", ['{"schema": "pr_carry/1", "pr"', '{"schema": "pr_carry/1", "pr": 5}'],
                         ids=["half-line", "other-shape"])
def test_an_unreadable_state_file_is_a_stop_and_is_not_overwritten(world, content):
    world.file().parent.mkdir()
    world.file().write_text(content)
    refused, waited, listed = world.start(), world.wait(), world.run("status", "5")
    assert (refused.returncode, waited.returncode, listed.returncode) == (3, 3, 7)
    assert refused.stdout.startswith("state_unreadable") and "state_unreadable pr=5" in listed.stdout
    assert world.file().read_text() == content


@pytest.mark.parametrize("fail_on", ["pr view", "actions/workflows?"])
def test_an_invented_key_in_an_error_of_gh_reaches_nothing(world, fail_on):
    world.set(fail_on=fail_on, error=INVENTED)
    started = world.start()
    said = started.stdout + started.stderr
    if started.returncode == 0:
        done = world.wait()
        said += done.stdout + done.stderr
    kept = [p.read_text() for p in world.state.rglob("*") if p.is_file()]
    assert started.returncode == (3 if fail_on == "pr view" else 0), said
    assert INVENTED not in said + "".join(kept)
    assert "<secret>" in said + "".join(kept)


def test_each_workflow_has_its_own_snapshot_file_and_the_default_keeps_its_name(world, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts" / "lib"))
    import ci_snapshot as cs

    for name, value in world.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert cs.CiSnapshot(world.root).path.name == "acme-widget.json"
    assert cs.CiSnapshot(world.root, workflow="other.yml").path.name == "acme-widget--other.yml.json"


def test_a_second_chain_on_the_same_head_writes_its_own_line(world):
    world.set(conclusion="failure")
    assert ended(world)[1]["result"] == "ci_red"
    world.set(conclusion="success")  # the red run was run again
    for cached in (world.home / ".vnx-data").rglob("*.json"):
        cached.unlink()
    code, end = ended(world)
    assert (code, end["result"]) == (0, "ready")
    assert [e["code"] for e in world.events() if e["step"] == "ci"] == ["ci_red", "passed"]


def chain_with_a_fault(world, monkeypatch):
    """The real chain body in this process, with a CI step that raises."""
    monkeypatch.syspath_prepend(str(REPO / "scripts" / "lib"))
    import pr_carry

    def step_ci(ctx):
        raise RuntimeError("boom")

    for name, value in world.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(pr_carry, "STEPS", (step_ci,))
    return pr_carry, lambda: pr_carry.chain_main(world.root, world.state, PROJECT, 5, DISPATCH, HEAD, 1.0, lambda: None,
                                                1.0, world.manager)


def test_an_unexpected_fault_leaves_a_ledger_line(world, monkeypatch):
    chain_with_a_fault(world, monkeypatch)[1]()
    assert json.loads(world.file().read_text())["end"]["code"] == "internal_error"
    assert [(e["step"], e["code"]) for e in world.events()][-1:] == [("ci", "internal_error")]


def test_a_fault_stays_the_end_when_its_ledger_line_cannot_be_written(world, monkeypatch, capsys):
    pr_carry, run = chain_with_a_fault(world, monkeypatch)
    monkeypatch.setattr(pr_carry, "record_step", lambda *args, **kwargs: False)
    run()
    assert json.loads(world.file().read_text())["end"]["code"] == "internal_error"
    said = capsys.readouterr().err
    assert "internal_error: RuntimeError: boom" in said and "ledger_unwritable" in said


def test_start_refuses_a_head_that_t0_did_not_read(world):
    refused = world.run("start", "5", "--dispatch-id", DISPATCH, "--head", OTHER_HEAD[:12])
    assert (refused.returncode, refused.stdout.strip()) == (3, "head_moved pr=5")
    assert not world.file().exists()


def test_start_refuses_a_commit_named_with_too_few_characters(world):
    refused = world.run("start", "5", "--dispatch-id", DISPATCH, "--head", HEAD[:11])
    assert refused.returncode == 2 and "12 to 40" in refused.stderr
    assert not world.file().exists()
