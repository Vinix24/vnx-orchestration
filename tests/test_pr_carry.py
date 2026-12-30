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
args = " ".join(sys.argv[1:]).removeprefix("--repo acme/widget ")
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
    print(json.dumps({"headRefOid": ctl["head"], "headRefName": ctl["branch"], "state": ctl["state"],
                      "baseRefName": "main"}))
elif args.startswith("pr list"):
    print(json.dumps([{"number": 5, "state": ctl["state"], "headRefName": ctl["branch"], "headRefOid": ctl["head"]}]))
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

WRITE_VERDICT = r'''
import json, os, sys; from pathlib import Path
lib, gate, head, branch, changes = sys.argv[1:]
sys.path[:0] = [str(Path(lib).parent), lib]; import atomic_io, gate_artifacts, review_rounds
state = Path(os.environ["VNX_STATE_DIR"])
gates, report = state / "review_gates", state.parent / f"pr-5-{gate}.md"
(gates / "results").mkdir(parents=True, exist_ok=True)
record = {"gate": gate, "seat": gate, "pr_id": "5", "pr_number": 5, "status": "pass", "commit_sha": head,
          "branch": branch, "contract_hash": "sha256:" + gate, "report_path": str(report), "blocking_findings": [],
          "advisory_findings": [], "recorded_at": "2026-12-29T10:00:00Z", **json.loads(changes)}
found = gate_artifacts._format_findings_section(record["blocking_findings"], record["advisory_findings"] or [])
report.write_text(f"# review\n\nThe reviewer read the whole diff.\n\n{found}\n")  # the ledger counts the warnings here
review_rounds.open_pr(review_rounds.ledger_path(gates), review_rounds.store_project_id(gates), 5,
                      basis=review_rounds.BASIS_NEW, evidence=0)
path = gates / "results" / f"pr-5-{gate}.json"
review_rounds.book_result_verdict(path, record, gate=gate, on_disk=None)
atomic_io.atomic_write_json(path, record)
'''

FAKE_MANAGER = r'''
import json, os, subprocess, sys, time; from pathlib import Path
sys.path.insert(0, LIB); import gate_run_guard
here, opt = Path(__file__).parent, lambda name: sys.argv[sys.argv.index(name) + 1]
ctl = json.loads((here / "review.json").read_text())
head = json.loads(Path(os.environ["FAKE_GH_CTL"]).read_text())["head"]
note = lambda *words: (here / "asks").open("a").write(" ".join(map(str, words)) + "\n")
def held(name):
    end = time.monotonic() + 60
    while ctl.get(name) and not Path(ctl[name]).exists() and time.monotonic() < end:
        time.sleep(0.05)
note("ask", os.getpid(), opt("--pr"), opt("--review-stack"), opt("--branch"), sys.argv[1])
print(ctl.get("out", ""), flush=True); print(ctl.get("say", ""), file=sys.stderr)
if ctl.get("hang"):
    note("below", subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True).pid,
         os.getppid())
    time.sleep(60)
held("before")
for gate in [] if "out" in ctl else opt("--review-stack").split(","):
    lock = gate_run_guard.acquire(os.environ["VNX_STATE_DIR"], pr_ref=int(opt("--pr")), gate=gate, head_sha=head)
    note("run", gate)
    held("hold")
    said = json.dumps(ctl.get("record", {}))
    subprocess.run([sys.executable, "-c", VERDICT, LIB, gate, head, opt("--branch"), said], check=True)
    lock.release()
sys.exit(ctl.get("exit", 0))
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
        self.manager = tmp / "bin" / "manager.py"  # every start names it: no test may reach the real one
        self.manager.write_text(f"LIB, VERDICT = {str(REPO / 'scripts' / 'lib')!r}, {WRITE_VERDICT!r}\n{FAKE_MANAGER}")
        self.obligation(pr_number=5, status="fulfilled")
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

    def asked(self, word="ask"):
        log = self.tmp / "bin" / "asks"
        rows = [line.split() for line in log.read_text().splitlines()] if log.is_file() else []
        return [row[1:] for row in rows if row[0] == word]

    def verdict(self, gate="codex_gate", **changes):
        """The record of a review that somebody else asked for, through the repository's own writers."""
        subprocess.run([sys.executable, "-c", WRITE_VERDICT, str(REPO / "scripts" / "lib"), gate, self.ctl["head"],
                        self.ctl["branch"], json.dumps(changes)], env=self.env, check=True, timeout=60)

    def decide(self, *decisions, project=PROJECT, tail=""):
        lines = [json.dumps({"decision_type": "outcome_decision", "decision": d, "project_id": project,
                             "dispatch_id": DISPATCH}) + "\n" for d in decisions]
        (self.state / "t0_decision_log.jsonl").write_text("".join(lines) + tail)

    def command(self, *args):
        return [sys.executable, str(CLI), "--project-root", str(self.root), *args,
                *(["--review-manager", str(self.manager)] if args[0] == "start" else [])]

    def obligation(self, **fields):
        folder = self.state / "review_gates" / "obligations"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{DISPATCH}.json").write_text(json.dumps({"dispatch_id": DISPATCH, "gate": "codex_gate", **fields}))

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
    world.verdict()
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


def test_a_second_round_is_carried_on_the_branch_of_its_base_with_its_own_accept(world):
    second = f"{DISPATCH}-r2"
    refused = world.start("--dispatch-id", second)  # only the first round has an accept
    assert (refused.returncode, refused.stdout.strip()) == (3, "no_accept pr=5")
    world.decide(tail=json.dumps({"decision_type": "outcome_decision", "decision": "accept", "project_id": PROJECT,
                                  "dispatch_id": second}) + "\n")
    code, facts = ended(world, "--dispatch-id", second)
    assert code == 0 and facts["merge"].endswith(f"--dispatch-id {second}")
    assert {event["dispatch_id"] for event in world.events()} == {second}
    assert [row[3] for row in world.asked()] == [f"dispatch/{DISPATCH}"]  # asked on the branch of the PR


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
    world.verdict()
    code, end = ended(world)
    assert (code, end["result"]) == (0, "ready")
    assert [e["code"] for e in world.events() if e["step"] == "ci"] == ["ci_red", "passed"]


def in_process(world, monkeypatch):
    """``pr_carry`` in this process, with exactly the environment of the command."""
    monkeypatch.syspath_prepend(str(REPO / "scripts" / "lib"))
    for name in set(os.environ) - set(world.env):
        monkeypatch.delenv(name)
    for name, value in world.env.items():
        monkeypatch.setenv(name, value)
    import pr_carry

    return pr_carry


def chain_with_a_fault(world, monkeypatch):
    """The real chain body in this process, with a CI step that raises."""
    pr_carry = in_process(world, monkeypatch)

    def step_ci(ctx):
        raise RuntimeError("boom")

    monkeypatch.setattr(pr_carry, "STEPS", (step_ci,))
    return pr_carry, lambda: pr_carry.chain_main(world.root, world.state, PROJECT, 5, DISPATCH, HEAD, 1.0, lambda: None,
                                                1.0)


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


def chains(world, *open_rows, available=True):
    """The section of the T0 state over the files of this world."""
    code = ("import json, sys; from pathlib import Path; sys.path[:0] = sys.argv[1:3]\n"
            "import build_t0_state as b\n"
            "print(json.dumps(b._build_pr_chains(Path(sys.argv[3]), sys.argv[4], json.loads(sys.argv[5]))))")
    queue = {"available": available, "open_prs": [{"number": n} for n in open_rows]}
    done = subprocess.run([sys.executable, "-c", code, str(REPO / "scripts" / "lib"), str(REPO / "scripts"),
                           str(world.state), PROJECT, json.dumps(queue)],
                          env=world.env, capture_output=True, text=True, timeout=90, check=True)
    return json.loads(done.stdout.splitlines()[-1])


def codes(section):
    return [(item["pr"], item["code"]) for item in section["items"]]


def test_a_stopped_chain_is_listed_until_a_new_start_or_a_closed_pr(world):
    world.set(conclusion="failure")
    ended(world)
    section = chains(world, 5)
    assert section["counts"] == {"ci_red": 1} and section["prs_measured"] is True
    item = section["items"][0]
    assert (item["pr"], item["code"], item["step"], item["dispatch_id"], item["head"]) == (5, "ci_red", 1, DISPATCH, HEAD)
    assert chains(world, 6)["items"] == [] and chains(world)["items"] == []
    world.set(hold=str(world.tmp / "go"))
    assert world.start().returncode == 0
    running = chains(world, 5)
    assert (running["items"], running["counts"]) == ([], {"running": 1})
    (world.tmp / "go").write_text("")
    world.wait()


def test_a_killed_chain_is_listed_as_died(world):
    world.set(hold=str(world.tmp / "go"))
    assert world.start().returncode == 0
    os.kill(json.loads(world.file().read_text())["pid"], 9)
    until(lambda: codes(chains(world, 5)) == [(5, "died")])


def test_half_a_file_is_listed_and_hides_no_other_chain(world):
    world.verdict()
    ended(world)
    world.file().with_name("6.json").write_text('{"schema": "pr_carry/1", "pr"')
    world.file().with_name("notes.json").write_text("{}")
    assert codes(chains(world, 5, 6)) == [(6, "state_unreadable"), ("notes.json", "state_unreadable"), (5, "ready")]
    assert codes(chains(world, 5)) == [("notes.json", "state_unreadable"), (5, "ready")]


def test_a_ready_chain_is_listed(world):
    world.verdict()
    ended(world)
    assert codes(chains(world, 5)) == [(5, "ready")]


@pytest.mark.parametrize("rows,available", [((), False), (tuple(range(100, 150)), True)], ids=["unread", "fifty"])
def test_an_unmeasured_pr_list_leaves_nothing_out(world, rows, available):
    world.verdict()
    ended(world)
    section = chains(world, *rows, available=available)
    assert section["prs_measured"] is False and codes(section) == [(5, "ready")]


def test_reading_the_chains_changes_nothing(world):
    world.verdict()
    ended(world)
    world.file().with_name("6.json").write_text("{half")

    def snapshot():
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in world.file().parent.iterdir()}

    before = snapshot()
    assert chains(world, 5, 6)["available"] is True
    assert snapshot() == before


def test_no_directory_is_no_chain_and_a_listing_that_fails_is_not(world):
    assert chains(world) == {"available": True, "prs_measured": True, "counts": {}, "items": []}
    world.file().parent.write_text("not a directory")
    failed = chains(world)
    assert failed["available"] is False and "NotADirectoryError" in failed["reason"] and "items" not in failed
