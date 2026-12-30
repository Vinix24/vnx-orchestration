"""ADR-116 SG-2: the commands of ``vnx grant``, with invented content in tmp_path and the real ledger and inbox."""
import json
import os
import subprocess
import sys
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts" / "lib"), str(ROOT / "scripts"), str(ROOT / "tests")]

import grant_cli as gc  # noqa: E402
import inbox_cli  # noqa: E402
import operator_queue as oq  # noqa: E402
import standing_grants as sg  # noqa: E402
from cli_invocations import build_vorm  # noqa: E402
from test_msg_cli import machine  # noqa: E402, F401
from test_standing_grants_propose import DAY, DEFAULT, FAKE, ITEM, NOW, PID, SWITCH, box, propose, row  # noqa: E402, F401
END = "2027-01-06T12:00:00Z"

@pytest.fixture
def cli(box, monkeypatch, capsys):  # noqa: F811
    subprocess.run(["git", "init", "-q", str(box.root)], check=True)
    monkeypatch.chdir(box.root)
    for name, value in (("VNX_PROJECT_ID", PID), ("CLAUDE_ROLE", "orchestrator"), ("VNX_CANONICAL_ROOT", str(box.root))):
        monkeypatch.setenv(name, value)
    box.clock, box.inbox = NOW, box.state / oq.LEDGER_FILENAME
    monkeypatch.setattr(gc, "datetime", type(box)(now=lambda zone: box.clock))
    monkeypatch.setattr(oq, "_now", lambda: box.clock.strftime("%Y-%m-%dT%H:%M:%SZ"))
    monkeypatch.setattr(oq, "state_dir_for", lambda project: {PID: box.state}[project])
    def run(*argv, main=gc.main):
        try:
            return (main(list(argv)), *capsys.readouterr())
        except SystemExit as exc:
            return (exc.code, *capsys.readouterr())
    def ask(items=(ITEM,), **over):
        (box.base / "items.json").write_text(json.dumps(items))
        monkeypatch.setattr(sys, "stdin", (box.base / "items.json").open())
        flags = {"holder": "operating/t0", "action": "read_only_measurement", "scope-ref": "docs/plan.md", "max-uses": "3",
                 "expires-at": END, "items-file": str(box.base / "items.json"), **over}
        return ["propose", *(part for name, value in flags.items() if value for part in (f"--{name}", value))]
    def know():
        box.old, box.sha = box.ledger.read_bytes(), propose(box, now=box.clock, expires_at=NOW + 14 * DAY).proposal_sha256
        box.point, box.block = oq.point_id(PID, 2, f"grant:{box.sha}", 1), sg.copy_block(box.sha)
        box.gid = sg.grant_id_for(PID, box.point)
    def answer(quote):
        run("--project-id", PID, "--logdir", str(box.base / "log"), "answer", box.point, "--quote", quote, main=inbox_cli.main)
    def line(kind, **fields):  # past the checks of the inbox
        oq.append_line(PID, kind, {"point_id": box.point, **fields})
    steps = {"p": know, "a": lambda: run(*ask()), "s": lambda: line("presented", kanaal="kickoff", sessie="s"),
             "w": lambda: answer(box.block), "n": lambda: answer("no"), "h": lambda: line("answer", citaat=box.block, vastgelegd_door="T0"),
             "g": lambda: run("accept", box.point), "r": lambda: run("revoke", box.gid, "--reason", "done"),
             "u": lambda: (row(box, **{SWITCH: "1"}), [sg.claim(box.state, PID, box.gid, "m-1", seq, root=box.root, cwd=box.root,
                                                               now=box.clock) for seq in (1, 2, 3)]),
             "l": lambda: box.ledger.write_bytes(box.old),  # the ledger loses the proposal; "x": a point with other texts
             "x": lambda: oq.open_point(PID, bron=2, ref=f"grant:{box.sha}", vraag="x?", sluit_bij="x", opened_by="T0")}
    def go(names):
        for name in names:
            box.clock += DAY / 1440
            box.out = steps[name]()
        return box
    run.box, run.ask, run.go, run.bytes = box, ask, go, lambda: [one.read_bytes() if one.exists() else b"" for one in (box.ledger, box.inbox)]
    run.one = lambda: next(r for r in json.loads(run("list", "--json")[1])["proposals"] if r["proposal_sha256"] == box.sha)
    return run

def test_the_whole_way(cli):
    first = cli(*cli.ask())
    box, before = cli.go("p"), cli.bytes()  # the same proposal, only to know its ids
    question = f"Standing grant: may operating/t0 do read_only_measurement on docs/plan.md, 1 items, until {END}, at most 3 uses?"
    text = f"proposal_sha256: {box.sha}\npoint_id: {box.point}\nquestion: {question}\ncopy_block: {box.block}\nexpires_at: {END}\n"
    assert first == cli(*cli.ask(**{"items-file": "-"})) == (0, text, "") and cli.bytes() == before  # one line and one point
    assert [json.loads(before[1])[name] for name in ("bron", "opened_by", "vraag", "kopieerblok")] == [2, "operating/t0", question, box.block]
    for steps, state in (("swg", "granted"), ("r", "revoked")):
        line = f"{cli.go(steps).sha[:12]} operating/t0 read_only_measurement 1 items, 0/3 claims, until {END}: {state}"
        assert box.out[::2] == (0, "") and cli("list")[1].splitlines()[1:] == [line]
    assert "revoked: 2026-12-23T12:0" in cli.go("g").out[1] and len(cli.bytes()[0].splitlines()) == 4

@pytest.mark.parametrize("error, code, status", [(OSError(FAKE), "ledger_unwritable", 4), (KeyError(FAKE), "unexpected", 1),
                                                 (oq.QueueUnreadable(FAKE), "ledger_unreadable", 5)])
def test_a_proposal_without_its_point_is_named_and_repaired(cli, monkeypatch, error, code, status):
    with monkeypatch.context() as patch:
        patch.setattr(gc.qa, "ask", lambda *a, **k: (_ for _ in ()).throw(error))
        got, out, err = cli(*cli.ask(**{"expires-at": None}))
    assert (got, out, err.split()[0], FAKE in err) == (status, "", code, False) and "without a point" in err and END in err
    assert [cli.go(step) and cli.one()["state"] for step in "pa"] == ["proposed_not_asked", "asked"] and cli.bytes()[0].count(b"\n") == 2

@pytest.mark.parametrize("status, code, setup", [
    *((2, "input_invalid", lambda cli, over=over: cli.ask(**over)) for over in (
        {"max-uses": "4"}, {"max-uses": FAKE}, {"expires-at": FAKE}, {"items-file": FAKE}, {"items-file": None}, {"item": "dlv-1"},
        {"action": FAKE}, {"holder": None, "hold": "x/t0"}, {"items": {}}, {"items-file": None, "item": "dlv-1"},
        *({"items-file": None, "item": word, "action": "next_plan_task", "max-uses": "1", "holder": "vnx-dev/t0"} for word in ("stage", "cancel")))),
    *((2, code, lambda cli, argv=argv: cli.ask([{**ITEM, "argv": argv}])) for code, argv in (
        ("program_not_allowed", ["git"]), ("secret_detected", ["wc", FAKE]), ("restricted_path", ["wc", "../Klanten/zeta"]))),
    (2, "input_invalid", lambda cli: os.environ.update(VNX_PROJECT_ID="../x") or ["list"]),  # monkeypatch puts it back
    (2, "config_invalid", lambda cli: row(cli.box, **{DEFAULT: "31"}) or cli.ask()),
    (2, "boundary_unreadable", lambda cli: cli.box.boundary.unlink() or cli.ask()),
    (3, "role_unknown", lambda cli: cli.box.be("s-9") or cli.ask()), (2, "point_exists", lambda cli: cli.go("pal") and cli.ask()),
    (2, "point_unknown", lambda cli: ["accept", "0" * 16]), *((2, code, lambda cli, steps=steps: cli.go(steps)) for code, steps in (
        ("question_differs", "px"), ("not_answered", "pas"), ("not_presented", "pah"), ("answer_differs", "pasn"))),
    (3, "expired", lambda cli: setattr(cli.go("pasw"), "clock", NOW + 14 * DAY)), (2, "input_invalid", lambda cli: os.chdir(cli.box.base) or cli.ask()),
    *((5, "ledger_unreadable", lambda cli, name=name, bad=bad, argv=argv: getattr(cli.go("pasw"), name).write_bytes(bad) and argv)
      for name in ("inbox", "ledger") for bad in (b"{\n", b'{"kind":[]}\n', b"[" * 100000) for argv in (["list"], ["show"], None))])
def test_a_refusal_has_its_code_first_and_writes_nothing(cli, status, code, setup):
    argv, before = setup(cli), cli.bytes()
    argv = [*argv, cli.box.sha] if argv == ["show"] else argv
    got, out, err = cli(*(argv if isinstance(argv, list) else ["accept", cli.box.point]))
    assert (got, out, err.split()[0], cli.bytes()) == (status, "", code, before), err
    assert not any(hidden in err for hidden in (str(cli.box.base), FAKE, "plan.md", "operating", "zeta", "dlv-1"))

@pytest.mark.parametrize("steps, state", [("p", "proposed_not_asked"), ("pa", "asked"), ("pasw", "answered_not_accepted"), (
    "paswg", "granted"), ("paswgu", "used_up"), ("paswgr", "revoked"), ("paswgur", "revoked")])
def test_the_seven_states_and_which_one_wins(cli, steps, state):
    box, one, claims = cli.go(steps), cli.one(), 3 * ("u" in steps)
    assert (one["state"], one["claims"], len(one["open"]), one["grant_id"]) == (state, claims, claims, sg.grant_id_for(PID, box.point) if "g" in steps else None)
    shown = json.loads(cli("show", box.sha, "--json")[1])
    assert (shown["state"], shown["grant_id"]) == (one["state"], one["grant_id"])
    assert {f"state: {state}", f"grant_id: {one['grant_id'] or 'none'}", *one["open"]} <= set(cli("show", box.sha)[1].splitlines())
    box.clock = NOW + 14 * DAY
    assert cli.one()["state"] == ("revoked" if state == "revoked" else "expired")

def test_show_prints_the_exact_argv_and_an_unknown_hash_is_an_error(cli):
    item = {**ITEM, "argv": ["grep", "--", "a 'b' \"c\"; $(d) *\n\x1b[2J\x7f\u202e", "docs/plan.md"]}
    sha = json.loads(cli(*cli.ask([item]), "--json")[1])["proposal_sha256"]
    lines = cli("show", sha)[1].splitlines()
    (line,) = [one for one in lines if one.startswith("item ")]
    assert json.loads(line[5:]) == item and line.isascii() and all(one.isprintable() for one in lines)
    # json.dumps escapes all of these itself, so _out finds nothing left to rewrite.
    assert all(escape in line for escape in (r"\n", r"\u001b", r"\u007f", r"\u202e"))
    fields = json.loads(cli("show", sha, "--json")[1])
    assert fields["items"] == [item] and all(f"{name}: {fields[name]}" in lines for name in (
        "project_id", "holder_role", "action", "scope_ref", "scope_sha256", "max_uses"))
    for unknown in ("0" * 64, sha[:12]):
        code, out, err = cli("show", unknown)
        assert (code, out, err.split()[0]) == (2, "", "input_invalid")

def test_revoke_without_a_role_and_with_the_switch_off(cli, monkeypatch):
    box, argv = cli.go("paswgu"), ["revoke", cli.box.gid, "--reason", FAKE]
    (box.state / "runtime_coordination.db").unlink()  # the row of the switch
    box.be("s-9")
    assert sg.enabled(PID, box.state) is False and cli("revoke", "G-" + "0" * 16, "--reason", "x")[0] == 3
    with monkeypatch.context() as patch:
        patch.setattr(sg, "_append", lambda *a: (_ for _ in ()).throw(OSError(FAKE)))
        assert cli(*argv) == (4, "", "ledger_unwritable standing_grants.ndjson: OSError\n")
    for before in (False, True):
        code, out, _ = cli(*argv)
        assert (code, out.count(" in_progress"), "before" in out, FAKE in out) == (0, 3, before, False)
    assert b'"revoked_by":null' in cli.bytes()[0].splitlines()[6] and FAKE.encode() not in cli.bytes()[0]

def test_the_invocation_ledger_holds_the_form_and_no_value():
    for argv, form in (("propose --scope-ref docs/x.md --item dlv-1 --item=dlv-2", "propose --item --scope-ref"), ("list", "list"),
                       ("accept eb6ae5e0b911d9b2", "accept <sha>"), (f"revoke G-{'0' * 16} --reason text", "revoke <arg> --reason")):
        assert build_vorm(["grant", *argv.split()]) == f"vnx grant {form}"

REVOKE = ("revoke", "G-" + "0" * 16, "--reason", "x")

@pytest.mark.parametrize("mode, argv, code", [
    ("operator", ("list",), 0), ("starter", REVOKE, 3),
    *(("starter", argv, 1) for argv in (("list",), ("show", "0" * 64), ("propose",), ("accept", "0" * 16), ()))])
def test_through_bin_vnx(machine, mode, argv, code):  # noqa: F811
    (store := machine.home / ".vnx-data/alpha").mkdir(parents=True)
    (store / "mode.json").write_text(json.dumps({"mode": mode}))
    done = subprocess.run([str(machine.root / "system/bin/vnx"), "grant", *argv], cwd=machine.root / "alpha", capture_output=True,
                          text=True, timeout=60, env={"PATH": os.environ["PATH"], "HOME": str(machine.home)})
    assert done.returncode == code, done.stdout + done.stderr
    if code == 3:
        assert (done.stdout, done.stderr.split()[0]) == ("", "unknown_grant"), done.stderr
    elif code == 1:  # the gate writes its refusal to stdout
        assert "'grant' requires a different mode (current: starter)" in done.stdout, done.stdout + done.stderr
    else:
        assert done.stdout == "no proposals\n"
