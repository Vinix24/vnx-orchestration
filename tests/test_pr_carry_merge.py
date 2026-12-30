"""Step 4 of pr-carry (ADR-127): real command, fake ``gh`` and door. ``PATCH`` gives class and size: no remote here."""
import fcntl
import json

import pytest

from test_pr_carry import DISPATCH, HEAD, INVENTED, OTHER_HEAD, REPO, ended, world  # noqa: F401

MERGED, HALF = {"state": "MERGED"}, "{\n half"
PATCH = r'''
import json, os, sys; from pathlib import Path
import runpy  # Homebrew finds its packages through its own sitecustomize, which this file hides
next((runpy.run_path(str(f)) for f in (Path(p, "sitecustomize.py") for p in sys.path) if f.is_file() and f != Path(__file__)), None)
if any("pr_carry_cli" in word for word in sys.orig_argv):
    sys.path[:0] = [LIB, str(Path(LIB).parent)]
    import pr_carry_merge as m, pr_size_policy as size, review_risk_class as r
    ctl = json.loads(Path(__file__).with_name("chain.json").read_text())
    m.DOOR, m.DOOR_LIMIT_S = Path(__file__).with_name("door.py"), ctl.get("limit", 60)
    r.merge_head_risk_class = lambda *a, **k: r.RiskClass(
        risk_class=ctl.get("risk", "low"), derived="low", reason="fixture", deciding=(), irreversible=False,
        head_sha="a" * 40, merge_base="b" * 40, base_ref="main", rule_version="fixture", files=1)
    size.measure = lambda *a: 1 / ctl.get("lines", 2) and size.Measurement(  # 0 lines: the measurement fails
        ctl.get("lines", 2), (ctl.get("path", "docs/a.md"),), "origin/main", "b" * 40)
    if "grant" in ctl:
        size.verdict.__kwdefaults__["grant_reader"] = lambda *a: ("granted", dict(grant_point_id="p", grant_ceiling=9999), "")
    if "store" in ctl: m.config_store_db = type("Store", (), {"make_db_resolver": lambda *a, **k: lambda *about: 1 / 0})
    if "moves" in ctl:
        gh, registered = Path(os.environ["FAKE_GH_CTL"]), m._registered
        m._registered = lambda ctx: registered(ctx) and gh.write_text(gh.read_text().replace("a" * 40, ctl["moves"]))
'''
DOOR = r'''
import json, os, sys, time; from pathlib import Path
ctl, gh = json.loads(Path(__file__).with_name("chain.json").read_text()), Path(os.environ["FAKE_GH_CTL"])
Path(__file__).with_name("doors").open("a").write(json.dumps([sys.argv[1:], os.environ.get("VNX_OVERRIDE_B3")]) + "\n")
gh.write_text(json.dumps({**json.loads(gh.read_text()), **ctl.get("gh", {})}))
if ctl.get("outlives"):
    os.kill(os.getppid(), 9)
    for _ in range(600):  # at most 60 seconds, so that a failed test leaves nothing behind
        if Path(__file__).with_name("go").exists(): break
        time.sleep(0.1)
    sys.exit()
print("CI gate: ok"); print(ctl.get("error"), file=sys.stderr); time.sleep(ctl.get("sleep", 0))
print(ctl.get("raw") or json.dumps({"pr_number": 5, "success": True, "receipt_ok": True, **ctl.get("answer", {})}, indent=2))
'''


@pytest.fixture
def carry(world):
    def run(env=(), **control):
        folder = world.tmp / "bin"
        (folder / "sitecustomize.py").write_text(f"LIB = {str(REPO / 'scripts' / 'lib')!r}\n{PATCH}")
        (folder / "door.py").write_text(DOOR)
        (folder / "chain.json").write_text(json.dumps(control))
        world.env.update({"PYTHONPATH": str(folder), "VNX_PR_CARRY_MERGE": "1", "VNX_OVERRIDE_B3": "1", **dict(env)})
        (folder / "doors").touch()
        code, end = ended(world)
        return (code, end["result"], end.get("reason") or end.get("gates"),
                [json.loads(line) for line in (folder / "doors").read_text().splitlines()])
    world.verdict()
    return run


@pytest.mark.parametrize("control,reason", [
    ({"env": {"VNX_PR_CARRY_MERGE": "0"}}, "merge_off"), ({"env": {"VNX_PR_CARRY_MERGE": "true"}}, "merge_off"),
    ({"store": "unreadable"}, "merge_off"), ({"risk": "high"}, "class_high"), ({"risk": "?"}, "merge_unmeasured"),
    ({"lines": 9000}, "above_limit"), ({"lines": 9000, "grant": 1}, "above_limit"), ({"lines": 0}, "merge_unmeasured"),
    ({"env": {"VNX_PR_SIZE_ENFORCE": "off"}}, "above_limit"), ({"env": {"VNX_PR_SIZE_HOLD": "x"}}, "merge_unmeasured"),
    ({"path": "docs/launchd/a.md"}, "launchd_path"), ({"path": "docs/a.plist"}, "launchd_path"),
    ({"moves": OTHER_HEAD}, None)])
def test_what_the_chain_may_not_merge_ends_in_ready_with_its_reason(carry, control, reason):
    assert carry(**control) == ((0, "ready", reason, []) if reason else (3, "head_moved", None, []))


@pytest.mark.parametrize("control,code,word", [
    ({}, 0, "merged"), ({"answer": {"receipt_ok": "true"}}, 3, "merge_unrecorded"),
    ({"answer": {"success": False, "refused_by": "main", "error": INVENTED}, "error": INVENTED}, 3, "door_refused"),
    ({"raw": HALF, "gh": MERGED}, 3, "merge_unrecorded"), ({"raw": HALF}, 7, "merge_unknown"),
    ({"raw": HALF, "gh": {**MERGED, "head": OTHER_HEAD}}, 7, "merge_unknown"),
    ({"answer": {"pr_number": 55}}, 7, "merge_unknown"), ({"answer": {"success": False}}, 7, "merge_unknown"),
    ({"sleep": 30, "limit": 1, "gh": MERGED}, 3, "merge_unrecorded")])
def test_each_answer_of_the_door_costs_one_call(carry, world, control, code, word):
    call = [["--pr", "5", "--dispatch-id", DISPATCH, "--head", HEAD, "--json"], None]
    assert carry(**control) == (code, word, ["main"] if word == "door_refused" else None, [call])
    assert [e["code"] for e in world.events() if e["step"] == "merge"] == ["calling", word]
    kept = "".join(p.read_text() for p in world.state.rglob("*") if p.is_file()) + world.run("status", "5").stdout
    assert INVENTED not in kept and ("error" not in control or "<secret>" in kept)


@pytest.mark.parametrize("fields,word", [
    ({}, "ready"), ({"gate": "kimi_gate", "pr_id": "5"}, "ready"), ({"gate": "kimi_gate"}, "obligation_unregistered")])
def test_the_obligation_is_booked_from_the_verdict_and_never_by_a_review(carry, world, fields, word):
    """OI-3790: the first names no PR yet; the other two would need a review that nobody asked."""
    world.obligation(status="pending", **fields)
    assert carry({"VNX_PR_CARRY_MERGE": "0"})[1] == word
    assert not list((world.state / "review_gates").glob("*/*kimi_gate*"))


def test_a_door_that_outlives_its_killed_chain_stays_the_only_one(carry, world):
    code, word, _, doors = carry(outlives=1)
    assert (code, word, len(doors)) == (8, "died", 1)
    code, word, _, doors = carry()
    assert (code, word, len(doors)) == (7, "merge_unknown", 1)
    (world.tmp / "bin" / "go").touch()
    with open(next((world.state / "pr_carry").glob("*.door"))) as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # returns when the first door has ended
    assert carry()[:2] == (0, "merged")


def test_no_module_of_the_chain_names_a_way_past_a_gate():
    chain = [REPO / "scripts" / "pr_carry_cli.py", *(REPO / "scripts" / "lib").glob("pr_carry*.py")]
    assert len(chain) == 4 and not [p for p in chain if any(w in p.read_text() for w in ("--override", "--allow-weaken"))]
