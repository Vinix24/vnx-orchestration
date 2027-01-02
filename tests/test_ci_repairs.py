"""The record and the decision of a repair round after a red CI (ADR-133). Every id, time and name is invented."""
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as Space

import pytest

LIB = Path(__file__).resolve().parents[1] / "scripts" / "lib"
sys.path[:0] = [str(LIB.parent), str(LIB)]
if (LIB / "ci_repairs.py").exists():  # without it, the code from before this piece, every test fails on the assertion of ``world``
    import ci_repair_cli
    import ci_repairs as cr

NOW, PID, A, B, C = datetime(2027, 1, 2, 12, tzinfo=timezone.utc), "proj-a", "a" * 40, "b" * 40, "c" * 40
SECRET, NAME, TEST = "gh" + "p_" + "Z9" * 18, "Inventedname", "tests/test_a.py::test_x"
GH = """#!/bin/sh
cd "$FAKE"; case "$*" in "config get user"*) echo tester;; "pr view"*) cat pr;; "run view 9 "*) cat log;; "run view 5 "*) cat mainlog;;
"run list"*) cat runs;; *commits*) cat files;; *) exit 1;; esac"""
RACE = """import sys, time, pathlib; sys.path[:0] = [sys.argv[1]]; import ci_repairs as cr, datetime as d
state, own = pathlib.Path(sys.argv[2]), cr.ledger_io._append; (state / sys.argv[3]).touch()
cr.ledger_io._append = lambda *a: (time.sleep(0.5), own(*a))  # both are inside unless the lock keeps one out
while len(list(state.glob("dlv-*"))) < 2: time.sleep(0.01)
try: print(cr.claim(state, "proj-a", pr=7, head="a" * 40, round_id=sys.argv[3], tests=["t.py"], now=d.datetime.now(d.timezone.utc)).state)
except cr.Stop as stop: print(stop.code)"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    assert "cr" in globals(), "scripts/lib/ci_repairs.py is not there"
    fake, state, root, shared = tmp_path / "fake", tmp_path / PID / "state", tmp_path / "root", tmp_path / ".vnx-data/_ci_snapshot/tester"
    [folder.mkdir(parents=True) for folder in (fake, state, shared)], [folder.chmod(0o700) for folder in (shared, shared.parent)]
    subprocess.run(f"git init -q {root} && git -C {root} remote add origin git@github.com:own/repo.git", shell=True, check=True)
    (tmp_path / "names").write_text(NAME), (fake / "gh").write_text(GH), (fake / "gh").chmod(0o755)
    [monkeypatch.setenv(key, str(value)) for key, value in {"HOME": tmp_path, "FAKE": fake, "PATH": f"{fake}:/usr/bin:/bin", "GH_TOKEN": "", "GITHUB_TOKEN": "", "VNX_PRIVATE_NAMES_FILE": tmp_path / "names"}.items()]
    w = Space(state=state, root=root, file=shared / "own-repo.json", room=cr.machine_limits.Limits(1, 9.0, 0.0, 0.0, None), paths=("src/a.py",))
    for where, name, value in ((cr.cs, "time", Space(time=NOW.timestamp, monotonic=lambda: 0.0)), (cr.machine_limits, "read", lambda *_: w.room),
                               (cr.machine_limits, "measure", lambda _: None), (cr.pr_size_policy, "measure", lambda *_: Space(paths=w.paths))):
        monkeypatch.setattr(where, name, value)

    def snapshot(age=60, conclusion="failure", ended="2027-01-02T11:00:00Z", head=A, **change):
        row = {"head": head, "state": "ok", "asked_at": 0, "run": {"id": 9, "attempt": 1, "status": "completed", "conclusion": conclusion, "ended_at": ended}}
        w.file.write_text(json.dumps({"schema": cr.cs.SCHEMA, "repo": "own/repo", "workflow": cr.cs.WORKFLOW, "read_at": NOW.timestamp() - age, "tried_at": 0, "error": "ok",
                                      "blocked_until": 0, "strikes": 0, "complete": True, "etags": ["", ""], "runs": {}, "prs": {"7": row}, **change}))
        w.file.chmod(0o600)
    w.snapshot, w.put = snapshot, lambda name, content: ((state if "." in name else fake) / name).write_text(content if isinstance(content, str) else json.dumps(content) + "\n")
    w.pr = lambda **change: w.put("pr", {"headRefName": "dispatch/dlv-ab", "headRefOid": A, "baseRefName": "main", "state": "OPEN", **change})
    w.end = lambda **change: w.put("t0_receipts.ndjson", {"event_type": "dispatch_finished", "project_id": PID, "dispatch_id": "dlv-ab", "head_sha": A, "pushed": True, **change})
    w.main = lambda conclusion, log=f"FAILED {TEST} - assert 1 == 2\n": (w.put("mainlog", log), w.put("runs", [{"databaseId": 5, "headSha": C, "status": "completed", "conclusion": conclusion}]))
    w.claim = lambda head, own, tests=(TEST,): cr.claim(state, PID, pr=7, head=head, round_id=own, tests=tests, now=NOW).slot
    w.step = lambda own, *events: [cr.record(state, PID, own, event, now=NOW, code="red" if event == "ended" else None) for event in events]
    w.on = lambda: (monkeypatch.setitem(cr.config_registry.CONFIG_REGISTRY, cr.SWITCH, None), monkeypatch.setattr(cr.config_store_db, "read_approved", lambda *_: "1"))
    w.view = lambda: (lambda found: (found["status"], found["count"], [one["state"] for one in found["items"]]))(cr.view(root, state, PID, NOW))
    snapshot(), w.pr(), w.end(), w.main("success"), w.put("t0_decision_log.jsonl", {"decision_type": "other"}), w.put("files", "src/a.py\n"), w.put("log", f"shard\tstep\t2027-01-02T11:00:00Z FAILED {TEST} - assert 1 == 2\n")
    return w


def stopped(code, call, *args):
    with pytest.raises(cr.Stop, match=code):
        call(*args)


def test_two_processes_on_one_head_give_one_claim(world):
    made = [subprocess.Popen([sys.executable, "-c", RACE, str(LIB), str(world.state), own], stdout=subprocess.PIPE, text=True) for own in ("dlv-ab-r1", "dlv-cd-r1")]
    assert sorted(one.communicate(timeout=60)[0].strip() for one in made) == ["claimed", "claimed_elsewhere"]


def test_two_slots_per_root_delivery_and_only_give_back_frees_one(world):
    assert [world.claim(A, "dlv-ab-r1"), world.claim(B, "dlv-ab-b-r1")] == [1, 2]  # two is the budget of ADR-133; a split shares it
    for event in ("staged", "unknown", "refused"):
        world.step("dlv-ab-r1", event), stopped("rounds_used", world.claim, C, "dlv-ab-r2")
    world.step("dlv-ab-r1", "given_back"), stopped("claimed_elsewhere", world.claim, A, "dlv-ab-r2")  # the head stays taken
    assert world.claim(C, "dlv-ab-r2") == 1


@pytest.mark.parametrize("damage", [lambda t: "{half\n" + t, lambda t: t.replace(PID, "proj-ab"), lambda t: t.replace('"staged"', '"ended"')])
def test_a_record_that_is_not_whole_gives_no_claim_and_no_count(world, damage):
    world.claim(A, "dlv-ab-r1"), stopped("transition_refused", world.step, "dlv-ab-r1", "ended")
    (world.state / cr.RECORD).write_text((world.state / cr.RECORD).read_text() + '{"torn')  # a crash; the next write seals it
    world.step("dlv-ab-r1", "staged")
    assert world.view() == ("switch_off", 1, ["staged"])
    world.put(cr.RECORD, damage((world.state / cr.RECORD).read_text())), stopped("record_unreadable", world.claim, B, "dlv-cd-r1")
    assert world.view() == ("unmeasured", None, [])


CASES = {
    "would_repair": lambda w: None, "green": lambda w: w.snapshot(conclusion="success"), "security_path": lambda w: setattr(w, "paths", ("schemas/a.sql",)), "head_moved": lambda w: w.snapshot(head=B),
    "head_moved live": lambda w: w.pr(headRefOid=B), "no_root_id": lambda w: w.pr(headRefName="feature/dlv-ab"), "claimed_elsewhere": lambda w: w.claim(A, "dlv-ab-r1"),
    "rounds_used": lambda w: (w.claim(B, "dlv-ab-r1"), w.claim(C, "dlv-ab-r2")), "same_red": lambda w: (w.claim(B, "dlv-ab-r1"), w.step("dlv-ab-r1", "staged", "started", "ended")),
    "no_named_test": lambda w: w.put("log", "ERROR no test ran\n"), "red_on_main": lambda w: w.main("failure"), "would_repair other reason": lambda w: w.main("failure", f"FAILED {TEST} - OSError\n"),
    "policy_unreadable": lambda w: w.put("runtime_coordination.db", "no database " * 99), "not_published": lambda w: w.end(pushed="unknown"),
    "not_published other project": lambda w: w.end(project_id="proj-ab"), "machine_limits": lambda w: setattr(w, "room", cr.machine_limits.Refusal("limits_missing", "")),
    "accepted": lambda w: w.put("t0_decision_log.jsonl", {"decision_type": cr.open_outcomes.OUTCOME_DECISION_TYPE, "project_id": PID, "dispatch_id": "dlv-ab", "decision": "accept"}),
    "unmeasured log": lambda w: w.put("log", ""), "unmeasured main": lambda w: w.put("runs", []), "unmeasured files of main": lambda w: w.put("files", ""),
    "unmeasured end of main": lambda w: w.main(None), "unmeasured end": lambda w: w.snapshot(conclusion="timed_out"), "unmeasured decisions": lambda w: (w.state / "t0_decision_log.jsonl").unlink(),
    "unmeasured old": lambda w: w.snapshot(age=7200), "unmeasured empty": lambda w: w.file.write_text(""), "unmeasured no head": lambda w: w.snapshot(prs={}, complete=False)}


@pytest.mark.parametrize("case", CASES)
def test_decide_gives_one_answer_and_writes_nothing(world, case):
    CASES[case](world)
    before = {one.name: one.read_bytes() for one in world.state.iterdir()}
    found = cr.decide(world.root, world.state, PID, 7, A, NOW)
    assert found["result"] == case.split()[0] and ((found["tests"], found["slot"]) == ([TEST], 1) if case.startswith("would") else found["next"]), found
    assert {one.name: one.read_bytes() for one in world.state.iterdir()} == before


def test_no_secret_and_no_name_leaves_the_log(world, monkeypatch, capsys):
    bad = f"tests/test_a.py::test_{NAME}[{SECRET}]"
    world.put("log", f"{NAME} {SECRET}\nFAILED {bad} - {NAME} {SECRET}\n")
    monkeypatch.setattr(ci_repair_cli, "ensure_env", lambda: {"VNX_STATE_DIR": str(world.state)}), monkeypatch.setattr(ci_repair_cli, "project_id_from_state_dir", lambda _: PID)
    decide = ["--project-root", str(world.root), "decide", "7", "--head", A]
    codes = [ci_repair_cli.main(decide), world.claim(A, "dlv-ab-r1", [bad]), ci_repair_cli.main([*decide, "--json"]), ci_repair_cli.main([*decide[:2], "list"])]
    said = "".join(capsys.readouterr()) + (world.state / cr.RECORD).read_text()
    assert codes == [0, 1, 3, 0] and said.count("test_<name>[...]") == 3 and NAME not in said and SECRET not in said


def test_the_list_shows_a_head_nobody_claimed_only_with_the_switch_on(world):
    assert (world.view(), world.on() and world.view()) == (("switch_off", 0, []), ("measured", 1, ["never_started"]))
    world.snapshot(ended="2027-01-02T11:31:00Z")  # 29 minutes: ADR-133 gives a start half an hour
    assert world.view() == ("measured", 0, [])
    for case in ("old", "empty", "no head"):
        CASES[f"unmeasured {case}"](world)
        assert world.view() == ("unmeasured", None, []), case
