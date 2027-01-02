"""The record and the decision of a repair round after a red CI (ADR-133). Every id, time and name is invented."""
import json
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

LIB = Path(__file__).resolve().parents[1] / "scripts" / "lib"
sys.path[:0] = [str(LIB.parent), str(LIB)]
if (LIB / "ci_repairs.py").exists():  # without it, the code from before this piece, every test fails on the assertion of ``world``
    import ci_repair_cli
    import ci_repairs as cr

NOW, PID = datetime(2027, 1, 2, 12, tzinfo=timezone.utc), "proj-a"
A, B, C, D = "a" * 40, "b" * 40, "c" * 40, "d" * 40
SECRET, NAME, TEST = "gh" + "p_" + "Z9" * 18, "Inventedname", "tests/test_a.py::test_x"
RED_LINE = f"FAILED {TEST} - assert 1 == 2\n"
GH = """#!/bin/sh
cd "$FAKE"
case "$*" in
  "config get user"*) echo tester;;   "pr view"*) cat pr;;        "run list"*) cat runs;;
  "run view 9 "*) cat log;;           "run view 5 "*) cat mainlog;;
  *commits/d*) cat newest_files;;     *commits*) cat files;;
  *) exit 1;;
esac"""
RACE = """
import pathlib, sys, time
sys.path[:0] = [sys.argv[1]]
import ci_repairs as cr
state, own = pathlib.Path(sys.argv[2]), cr.ledger_io._append
def slow(*args):  # both are inside unless the lock keeps one out
    time.sleep(0.5)
    own(*args)
cr.ledger_io._append = slow
(state / sys.argv[3]).touch()
while len(list(state.glob("dlv-*"))) < 2:
    time.sleep(0.01)
try:
    now = cr.datetime.now(cr.timezone.utc)
    print(cr.claim(state, "proj-a", pr=7, head="a" * 40, round_id=sys.argv[3], tests=["t.py"], now=now).state)
except cr.Stop as stop:
    print(stop.code)
"""


class World:
    """One project with a red pull request 7 on head A that the lane published, and a green main."""

    def __init__(self, tmp_path, monkeypatch):
        self.monkeypatch = monkeypatch
        self.fake, self.state = tmp_path / "fake", tmp_path / PID / "state"
        self.root, self.names = tmp_path / "root", tmp_path / "names"
        self.file = tmp_path / ".vnx-data/_ci_snapshot/tester/own-repo.json"
        self.room = cr.machine_limits.Limits(1, 9.0, 0.0, 0.0, None)
        self.measured, self.paths = None, ("src/a.py",)

    def put(self, name, content):
        folder = self.state if "." in name else self.fake
        (folder / name).write_text(content if isinstance(content, str) else json.dumps(content) + "\n")

    def snapshot(self, age=60, conclusion="failure", ended="2027-01-02T11:00:00Z", head=A, **change):
        run = {"id": 9, "attempt": 1, "status": "completed", "conclusion": conclusion, "ended_at": ended}
        if ended == "no such key":
            del run["ended_at"]
        data = {"schema": cr.cs.SCHEMA, "repo": "own/repo", "workflow": cr.cs.WORKFLOW, "read_at": NOW.timestamp() - age,
                "tried_at": 0, "error": "ok", "blocked_until": 0, "strikes": 0, "complete": True, "etags": ["", ""],
                "runs": {}, "prs": {"7": {"head": head, "state": "ok", "asked_at": 0, "run": run}}}
        self.file.write_text(json.dumps({**data, **change}))
        self.file.chmod(0o600)

    def pr(self, **change):
        self.put("pr", {"headRefName": "dispatch/dlv-ab", "headRefOid": A, "baseRefName": "main", "state": "OPEN", **change})

    def end(self, **change):
        self.put("t0_receipts.ndjson", {"event_type": "dispatch_finished", "project_id": PID, "dispatch_id": "dlv-ab", "head_sha": A, "pushed": True, **change})

    def main(self, conclusion, log=RED_LINE, newest=None, newest_files="src/b.py\n"):
        runs = [{"databaseId": 5, "headSha": C, "status": "completed", "conclusion": conclusion}]
        if newest is not None:
            runs.insert(0, {"databaseId": 6, "headSha": D, "status": "completed", "conclusion": "success", **newest})
        self.put("mainlog", log)
        self.put("newest_files", newest_files)
        self.put("runs", runs)

    def accept(self, own):
        self.put("t0_decision_log.jsonl", {"decision_type": cr.open_outcomes.OUTCOME_DECISION_TYPE, "project_id": PID, "dispatch_id": own, "decision": "accept"})

    def claim(self, head, own, tests=(TEST,)):
        return cr.claim(self.state, PID, pr=7, head=head, round_id=own, tests=tests, now=NOW).slot

    def step(self, own, *events, code="red", new_head=None):
        for event in events:
            more = {"code": code, "new_head": new_head} if event == "ended" else {}
            cr.record(self.state, PID, own, event, now=NOW, **more)

    def ended(self, own, tests=(TEST,), **more):
        self.claim(B, own, tests)
        self.step(own, "staged", "started", "ended", **more)

    def on(self):
        self.monkeypatch.setitem(cr.config_registry.CONFIG_REGISTRY, cr.SWITCH, None)
        self.monkeypatch.setattr(cr.config_store_db, "read_approved", lambda *_: "1")

    def view(self):
        found = cr.view(self.root, self.state, PID, NOW)
        return found["status"], found["count"], [one["state"] for one in found["items"]]


def _surroundings(w, tmp_path, monkeypatch):
    for folder in (w.fake, w.state, w.root, w.file.parent):
        folder.mkdir(parents=True)
    for folder in (w.file.parent, w.file.parent.parent):
        folder.chmod(0o700)
    subprocess.run(["git", "init", "-q", w.root], check=True)
    subprocess.run(["git", "-C", w.root, "remote", "add", "origin", "git@github.com:own/repo.git"], check=True)
    w.names.write_text(NAME)
    w.put("gh", GH)
    (w.fake / "gh").chmod(0o755)
    values = {"HOME": tmp_path, "FAKE": w.fake, "PATH": f"{w.fake}:/usr/bin:/bin", "GH_TOKEN": "", "GITHUB_TOKEN": "", "VNX_PRIVATE_NAMES_FILE": w.names}
    for key, value in values.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setattr(cr.cs, "time", SimpleNamespace(time=NOW.timestamp, monotonic=lambda: 0.0))
    monkeypatch.setattr(cr.machine_limits, "read", lambda *_: w.room)
    monkeypatch.setattr(cr.machine_limits, "measure", lambda _: w.measured)
    monkeypatch.setattr(cr.pr_size_policy, "measure", lambda *_: SimpleNamespace(paths=w.paths))


@pytest.fixture
def world(tmp_path, monkeypatch):
    assert "cr" in globals(), "scripts/lib/ci_repairs.py is not there"
    w = World(tmp_path, monkeypatch)
    _surroundings(w, tmp_path, monkeypatch)
    w.snapshot()
    w.pr()
    w.end()
    w.main("success")
    w.put("t0_decision_log.jsonl", {"decision_type": "other"})
    w.put("files", "src/a.py\n")
    w.put("log", f"shard\tstep\t2027-01-02T11:00:00Z {RED_LINE}")
    return w


def stopped(code, call, *args, **more):
    with pytest.raises(cr.Stop, match=code):
        call(*args, **more)


def test_two_processes_on_one_head_give_one_claim(world):
    made = []
    for own in ("dlv-ab-r1", "dlv-cd-r1"):
        command = [sys.executable, "-c", RACE, str(LIB), str(world.state), own]
        made.append(subprocess.Popen(command, stdout=subprocess.PIPE, text=True))
    assert sorted(one.communicate(timeout=60)[0].strip() for one in made) == ["claimed", "claimed_elsewhere"]


def test_two_slots_per_root_delivery_and_only_give_back_frees_one(world):
    assert [world.claim(A, "dlv-ab-r1"), world.claim(B, "dlv-ab-b-r1")] == [1, 2]  # two is the budget of ADR-133; a split shares it
    for event in ("staged", "unknown", "refused"):
        world.step("dlv-ab-r1", event)
        stopped("rounds_used", world.claim, C, "dlv-ab-r2")
    world.step("dlv-ab-r1", "given_back")
    stopped("claimed_elsewhere", world.claim, A, "dlv-ab-r2")  # the head stays taken
    assert world.claim(C, "dlv-ab-r2") == 1


DAMAGE = {
    "a broken line": lambda t: "{half\n" + t,
    "another project": lambda t: t.replace(PID, "proj-ab"),
    "a step that is not allowed": lambda t: t.replace('"staged"', '"ended"'),
    "a gap": lambda t: "".join(line for line in t.splitlines(True) if "dlv-cd" not in line)}  # only ``seq`` shows it


@pytest.mark.parametrize("damage", DAMAGE)
def test_a_record_that_is_not_whole_gives_no_claim_and_no_count(world, damage):
    record = world.state / cr.RECORD
    world.claim(A, "dlv-ab-r1")
    world.claim(B, "dlv-cd-r1")
    stopped("transition_refused", world.step, "dlv-ab-r1", "ended")
    record.write_text(record.read_text() + '{"torn')  # a crash; the next write seals it
    world.step("dlv-ab-r1", "staged")
    assert world.view() == ("switch_off", 2, ["staged", "claimed"])
    record.write_text(DAMAGE[damage](record.read_text()))
    stopped("unmeasured record_unreadable", world.claim, C, "dlv-ef-r1")
    assert world.view() == ("unmeasured", None, [])


def test_ended_without_a_code_is_refused_and_not_written(world):
    world.claim(A, "dlv-ab-r1")
    world.step("dlv-ab-r1", "staged", "started")
    before = (world.state / cr.RECORD).read_bytes()
    stopped("transition_refused", world.step, "dlv-ab-r1", "ended", code=None)
    assert (world.state / cr.RECORD).read_bytes() == before


def test_a_write_that_does_not_read_back_is_no_claim(world, monkeypatch):
    own = cr.ledger_io._append
    monkeypatch.setattr(cr.ledger_io, "_append", lambda path, payload: own(path, payload[:-9]))
    stopped("unmeasured record_not_written", world.claim, A, "dlv-ab-r1")


def _rounds_used(w):
    w.claim(B, "dlv-ab-r1")
    w.claim(C, "dlv-ab-r2")


def _one_of_two_comes_back(w):
    w.ended("dlv-ab-r1", ["tests/test_b.py::test_y", TEST])
    w.put("log", f"{RED_LINE}FAILED tests/test_c.py::test_z - assert 3 == 4\n")


#: the first word is the answer; the rest only tells cases with one answer apart
CASES = {
    "would_repair": lambda w: None, "would_repair other reason": lambda w: w.main("failure", f"FAILED {TEST} - OSError\n"), "would_repair ended round of another delivery": lambda w: w.ended("dlv-cd-r1"),
    "would_repair accept of another delivery": lambda w: w.accept("dlv-abc"), "green": lambda w: w.snapshot(conclusion="success"), "security_path": lambda w: setattr(w, "paths", ("schemas/a.sql",)),
    "head_moved": lambda w: w.snapshot(head=B), "head_moved live": lambda w: w.pr(headRefOid=B), "head_moved closed": lambda w: w.pr(state="CLOSED"), "no_root_id": lambda w: w.pr(headRefName="feature/dlv-ab"),
    "claimed_elsewhere": lambda w: w.claim(A, "dlv-ab-r1"), "rounds_used": _rounds_used, "same_red": lambda w: w.ended("dlv-ab-r1"), "same_red one of two": _one_of_two_comes_back,
    "no_named_test": lambda w: w.put("log", "ERROR no test ran\n"), "red_on_main": lambda w: w.main("failure"), "red_on_main no error text": lambda w: w.main("failure", f"FAILED {TEST}\n"),
    "red_on_main behind a cancelled run": lambda w: w.main("failure", newest={"conclusion": "cancelled"}), "red_on_main behind a live run": lambda w: w.main("failure", newest={"status": "in_progress", "conclusion": None}),
    "red_on_main behind documents": lambda w: w.main("failure", newest={}, newest_files="docs/a.md\n"), "policy_unreadable": lambda w: w.put("runtime_coordination.db", "no database " * 99),
    "not_published": lambda w: w.end(pushed="unknown"), "not_published other project": lambda w: w.end(project_id="proj-ab"), "machine_limits": lambda w: setattr(w, "room", cr.machine_limits.Refusal("limits_missing", "")),
    "machine_limits quiet": lambda w: setattr(w, "room", replace(w.room, quiet_until=NOW)), "machine_limits no builder": lambda w: setattr(w, "room", replace(w.room, max_builders=0)),
    "machine_limits measured": lambda w: setattr(w, "measured", cr.machine_limits.Refusal("load_too_high", "")), "accepted": lambda w: w.accept("dlv-ab"), "unmeasured log": lambda w: w.put("log", ""),
    "unmeasured main": lambda w: w.put("runs", []), "unmeasured files of main": lambda w: w.put("files", ""), "unmeasured end of main": lambda w: w.main(None), "unmeasured end": lambda w: w.snapshot(conclusion="timed_out"),
    "unmeasured decisions": lambda w: (w.state / "t0_decision_log.jsonl").unlink(), "unmeasured names": lambda w: w.names.write_bytes(b"\xff"), "unmeasured old": lambda w: w.snapshot(age=7200),
    "unmeasured empty": lambda w: w.file.write_text(""), "unmeasured no head": lambda w: w.snapshot(prs={}, complete=False)}
WHY = {"machine_limits": "limits_missing", "machine_limits quiet": "quiet_hours", "machine_limits no builder": "no_builders",
       "machine_limits measured": "load_too_high", "unmeasured names": "private_names_unusable"}


@pytest.mark.parametrize("case", CASES)
def test_decide_gives_one_answer_and_writes_nothing(world, case):
    CASES[case](world)
    before = {one.name: one.read_bytes() for one in world.state.iterdir()}
    found = cr.decide(world.root, world.state, PID, 7, A, NOW)
    assert found["result"] == case.split()[0], found
    if case.startswith("would"):
        assert (found["tests"], found["slot"]) == ([TEST], 1)
    else:
        assert found["next"] and "test_" not in json.dumps(found), found  # a stop names no test
        assert found["why"] == WHY.get(case, found["why"])
    assert {one.name: one.read_bytes() for one in world.state.iterdir()} == before


def test_no_secret_and_no_name_leaves_the_log(world, monkeypatch, capsys):
    bad = f"tests/test_a.py::test_{NAME}[{SECRET}]"
    world.put("log", f"{NAME} {SECRET}\nFAILED {bad} - {NAME} {SECRET}\n")
    monkeypatch.setattr(ci_repair_cli, "ensure_env", lambda: {"VNX_STATE_DIR": str(world.state)})
    monkeypatch.setattr(ci_repair_cli, "project_id_from_state_dir", lambda _: PID)
    decide = ["--project-root", str(world.root), "decide", "7", "--head", A]
    codes = [ci_repair_cli.main(decide), world.claim(A, "dlv-ab-r1", [bad]), ci_repair_cli.main([*decide, "--json"]), ci_repair_cli.main([*decide[:2], "list"])]
    said = "".join(capsys.readouterr()) + (world.state / cr.RECORD).read_text()
    assert codes == [0, 1, 3, 0] and said.count("test_<name>[...]") == 3 and NAME not in said and SECRET not in said


def test_a_secret_in_one_parameter_leaves_both_names(world):
    world.put("log", f"FAILED {TEST}[a - b] - assert 1\nFAILED {TEST}[{SECRET}] - got {SECRET}\n")
    assert cr._red_tests(world.root, 9) == {f"{TEST}[a - b]": {"assert 1"}, f"{TEST}[<secret>]": {"got <secret>"}}
    assert cr.decide(world.root, world.state, PID, 7, A, NOW)["tests"] == [f"{TEST}[...]"]


def test_the_list_shows_a_head_nobody_claimed_only_with_the_switch_on(world):
    assert world.view() == ("switch_off", 0, [])
    world.on()
    assert world.view() == ("measured", 1, ["never_started"])
    world.snapshot(ended="2027-01-02T11:31:00Z")  # 29 minutes: ADR-133 gives a start half an hour
    assert world.view() == ("measured", 0, [])
    world.snapshot()
    world.end(head_sha=B)  # the lane of this project did not publish head A
    assert world.view() == ("measured", 0, [])
    world.snapshot(prs={})
    assert world.view() == ("measured", 0, [])
    world.end(timestamp="2027-01-02T09:00:00Z")  # published today, so no pull request at all cannot be right
    assert world.view() == ("unmeasured", None, [])
    world.end()
    for ended in ("no such key", None, "yesterday"):
        world.snapshot(ended=ended)
        found = cr.view(world.root, world.state, PID, NOW)
        assert (found["status"], found["why"], found["count"]) == ("unmeasured", "run_without_end", None), ended
    for case in ("old", "empty", "no head"):
        CASES[f"unmeasured {case}"](world)
        assert world.view() == ("unmeasured", None, []), case


@pytest.mark.parametrize("code, new_head, snapshot, shown", [
    ("red", A, {}, ["ended"]), ("green", A, {}, []), ("red", A, {"prs": {}}, []),  # the last one: its pull request is closed
    ("red", C, {}, []), ("red", None, {}, []),  # somebody pushed after the round; the round left head B
    ("red", None, {"head": B}, ["ended"])])
def test_the_list_shows_an_ended_round_while_it_asks_for_a_t0(world, code, new_head, snapshot, shown):
    world.on()
    world.ended("dlv-ab-r1", code=code, new_head=new_head)
    world.snapshot(conclusion="success", **snapshot)
    assert world.view() == ("measured", len(shown), shown)
