"""Steps 2 and 3 of pr-carry (ADR-127) through the real command: the seats are asked and the warnings read.

The fake ``review_gate_manager.py`` writes records through the repository's own writers, so
``evaluate_review_seats`` judges them. No reviewer is started."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys

import pytest

from test_pr_carry import DISPATCH, HEAD, INVENTED, OTHER_HEAD, REPO, ended, until, world  # noqa: F401

STACK = "VNX_OVERRIDE_DEFAULT_REVIEW_STACK"
TWO = "codex_gate,deepseek_gate"


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def ran(world):
    log = world.tmp / "bin" / "ran"
    return log.read_text().split() if log.is_file() else []


@pytest.mark.parametrize("stack", ["codex_gate", TWO])
def test_every_required_seat_is_asked_in_one_call(world, stack):
    world.env[STACK] = stack
    code, end = ended(world)
    assert (code, end["result"]) == (0, "ready")
    assert end["merge"] == f"python3 scripts/pr_merge.py --pr 5 --dispatch-id {DISPATCH}"
    assert [line for line in world.asked() if line.startswith("ask")] == [f"ask {stack}"]
    assert [(e["step"], e["code"]) for e in world.events()] == [
        ("ci", "passed"), ("seats", "asking"), ("seats", "passed"), ("warnings", "passed")]


def test_a_pr_of_codex_gets_two_different_readers(world):
    world.env[STACK] = TWO
    world.review(readers={"codex_gate": "deepseek_gate", "deepseek_gate": "glm_gate"})
    assert ended(world)[1]["result"] == "ready"
    assert ran(world) == ["deepseek_gate", "glm_gate"]


def test_a_second_seat_is_asked_after_the_verdict_and_the_real_handler_runs_the_first_once(world):
    """Real request handler: the filled seat is in the second request and its reviewer does not run again (R1)."""
    def git(*args):
        return subprocess.run(["git", "-C", str(world.root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    git("commit", "-q", "--allow-empty", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (world.root / "docs").mkdir()
    (world.root / "docs" / "note.md").write_text("note\n")
    git("add", "docs")
    git("commit", "-q", "-m", "docs")
    git("branch", f"dispatch/{DISPATCH}")
    head = git("rev-parse", "HEAD")
    # ``git fetch`` answers from the objects that are here; every other git call is the real one
    shim = f'#!/bin/sh\nfor a in "$@"; do [ "$a" = fetch ] && exit 0; done\nexec {shutil.which("git")} "$@"\n'
    for name, text in (("git", shim), ("codex", "#!/bin/sh\nexit 1\n"), ("claude", "#!/bin/sh\nexit 1\n")):
        (world.tmp / "bin" / name).write_text(text)
        (world.tmp / "bin" / name).chmod(0o755)
    world.set(head=head, list_head=head, run_head=head)
    world.env[STACK] = TWO
    world.review(real=True)
    code, end = ended(world)
    assert (code, end["result"]) == (0, "ready"), world.file("log").read_text()
    assert [line for line in world.asked() if line.startswith("ask")] == ["ask codex_gate", f"ask {TWO}"]
    assert (world.tmp / "bin" / "executed").read_text().split() == ["codex_gate", "deepseek_gate"]


@pytest.mark.parametrize("control,word,code", [
    ({"record": {"status": "fail", "blocking_findings": [{"severity": "blocking", "message": "no"}]}}, "rejected", 3),
    ({"record": {"status": "unavailable", "reason": "lane_exhausted"}}, "seat_unavailable", 3),
    ({"record": {"commit_sha": OTHER_HEAD}}, "seat_unavailable", 3),
    ({"record": {"advisory_findings": [{"severity": "warning", "message": "w"}]}}, "needs_reading", 3),
    ({"record": {"advisory_findings": [{"message": "no severity"}]}}, "needs_reading", 3),
    ({"record": {"advisory_findings": ["a string"]}}, "needs_reading", 3),
    ({"record": {"advisory_findings": None}}, "needs_reading", 3),
    ({"record": {"required_reruns": ["codex_gate"]}}, "needs_reading", 3),
    ({"record": {"advisory_findings": [{"severity": "info", "message": "i"}]}}, "ready", 0),
], ids=["fail", "no-verdict", "other-head", "warning", "no-severity", "string", "no-list", "rerun", "info"])
def test_what_the_reviewer_says_decides_the_end_and_one_seat_is_asked_once(world, control, word, code):
    world.review(**control)
    exit_code, end = ended(world)
    assert (exit_code, end["result"]) == (code, word)
    assert world.asked().count("ask codex_gate") == 1
    if word in ("rejected", "needs_reading"):
        assert end["findings"][0]["gate"] == "codex_gate" and end["findings"][0]["report"]
        assert "findings" not in world.file().read_text()
    if word == "seat_unavailable" and control["record"].get("reason"):
        assert end["reason"] == "lane_exhausted"


def test_a_stack_nobody_can_read_is_seats_unknown(world):
    world.env[STACK] = "no_such_gate"
    code, end = ended(world)
    assert (code, end["result"], world.asked()) == (7, "seats_unknown", [])


@pytest.mark.parametrize("changes,word,code", [
    ({"head": OTHER_HEAD}, "head_moved", 3), ({"state": "MERGED"}, "pr_closed", 3), ({"state": "?"}, "head_unknown", 7),
])
def test_the_head_is_read_again_between_the_ask_and_ready(world, changes, word, code):
    release = world.tmp / "go"
    world.review(hold=str(release))
    assert world.start().returncode == 0
    until(lambda: "start 5 codex_gate" in world.asked())
    world.set(**changes)
    release.write_text("")
    done = world.wait()
    assert (done.returncode, json.loads(done.stdout)["result"]) == (code, word)


def test_start_refuses_a_head_that_t0_did_not_read(world):
    refused = world.run("start", "5", "--dispatch-id", DISPATCH, "--head", OTHER_HEAD[:12])
    assert (refused.returncode, refused.stdout.strip()) == (3, "head_moved pr=5")
    assert not world.file().exists()


@pytest.mark.parametrize("child_lives,word,code", [(True, "ready", 0), (False, "review_outcome_unknown", 7)])
def test_an_ask_that_lost_its_chain_is_not_asked_again(world, child_lives, word, code):
    release = world.tmp / "go"
    world.review(hold=str(release))
    assert world.start().returncode == 0
    until(lambda: "start 5 codex_gate" in world.asked())
    chain = json.loads(world.file().read_text())["pid"]
    child = int((world.tmp / "bin" / "pids").read_text().split()[0])
    os.kill(chain, signal.SIGKILL)
    if not child_lives:
        os.kill(child, signal.SIGKILL)
        until(lambda: not alive(child))
    assert world.wait().returncode == 8
    assert world.start().returncode == 0
    if child_lives:
        release.write_text("")
    done = world.wait()
    assert (done.returncode, json.loads(done.stdout)["result"]) == (code, word)
    assert world.asked().count("ask codex_gate") == 1


@pytest.fixture
def ps_at_hand(world):
    """A sandbox that refuses ``ps`` (setuid) gets one that asks libproc; elsewhere the real one runs."""
    try:
        subprocess.run(["ps", "-p", str(os.getpid())], capture_output=True, check=True)
    except OSError:
        (world.tmp / "bin" / "ps").write_text(f"#!{sys.executable}\n" + LIBPROC_PS)
        (world.tmp / "bin" / "ps").chmod(0o755)


LIBPROC_PS = """import ctypes, sys
lib = ctypes.CDLL("/usr/lib/libproc.dylib")
def info(pid):
    raw = (ctypes.c_uint32 * 34)()
    return raw if lib.proc_pidinfo(pid, 3, ctypes.c_uint64(0), raw, 136) == 136 else None
if "-p" in sys.argv:
    raw = info(int(sys.argv[sys.argv.index("-p") + 1]))
    sys.exit(1) if raw is None else print(raw[30], raw[32])
else:
    pids = (ctypes.c_int * 8192)()
    for pid in pids[:lib.proc_listallpids(pids, ctypes.sizeof(pids))]:
        raw = info(pid)
        if raw is not None:
            print(pid, raw[4], pid, 0.0, 0, "x")
"""


def test_a_child_over_its_limit_is_ended_with_everything_below_it(world, ps_at_hand):
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        world.review(hang=True)
        code, end = ended(world, "--seat-limit-minutes", "0.05")
        assert (code, end["result"], end["step"]) == (7, "timed_out", 2)
        child, below = map(int, (world.tmp / "bin" / "pids").read_text().split())
        until(lambda: not alive(child) and not alive(below))
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_two_prs_are_reviewed_one_after_the_other(world):
    release = world.tmp / "go"
    world.review(hold=str(release))
    assert world.start().returncode == 0
    until(lambda: "start 5 codex_gate" in world.asked())
    assert world.start(pr="6").returncode == 0
    second = world.state / "pr_carry" / "6.json"
    until(lambda: json.loads(second.read_text())["step"] == 2)
    seen = json.loads(second.read_text())["progress_at"]
    until(lambda: json.loads(second.read_text())["progress_at"] > seen)  # it waits, and that is progress
    assert json.loads(second.read_text())["ask"] is None and "ask codex_gate" == world.asked()[0]
    assert len([line for line in world.asked() if line.startswith("ask")]) == 1
    release.write_text("")
    assert world.wait().returncode == 0 and world.wait(pr="6").returncode == 0


def test_reading_a_run_lock_refuses_no_launch(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "scripts" / "lib"))
    import gate_run_guard as guard

    key = {"pr_ref": 5, "gate": "codex_gate", "head_sha": HEAD}
    read = getattr(guard, "holder_alive", None)
    assert read is not None, "gate_run_guard has no read-only look at a run lock"
    assert read(tmp_path, **key) is False
    code = (f"import sys; sys.path.insert(0, {str(REPO / 'scripts' / 'lib')!r}); import gate_run_guard as g\n"
            f"for _ in range(300):\n lock = g.acquire({str(tmp_path)!r}, **{key!r}); assert lock.acquired; lock.release()")
    launcher = subprocess.Popen([sys.executable, "-c", code])
    while launcher.poll() is None:
        read(tmp_path, **key)
    assert launcher.returncode == 0
    path = guard.run_lock_path(tmp_path, **key)
    path.parent.mkdir(parents=True, exist_ok=True)
    for body, answer in ((json.dumps({"pid": launcher.pid}), False), (json.dumps({"pid": os.getpid()}), True),
                         ("", None), ("{half", None)):
        path.write_text(body)
        assert read(tmp_path, **key) is answer


def test_an_invented_key_in_a_finding_and_in_the_child_reaches_nothing(world):
    world.review(say=f"error {INVENTED}",
                 record={"advisory_findings": [{"severity": "warning", "message": f"leaks {INVENTED}"}]})
    started = world.start()
    done = world.wait()
    said = started.stdout + started.stderr + done.stdout + done.stderr
    kept = "".join(p.read_text() for p in (world.state / "pr_carry").iterdir())
    kept += (world.state / "t0_receipts.ndjson").read_text()
    assert json.loads(done.stdout)["result"] == "needs_reading"
    assert INVENTED not in said + kept and "<secret>" in said and "<secret>" in kept


def test_an_unexpected_fault_leaves_a_ledger_line(world):
    (world.state / "pr_carry" / "review.lock").mkdir(parents=True)  # the seat step cannot open its lock
    code, end = ended(world)
    assert (code, end["result"]) == (3, "internal_error")
    assert [(e["step"], e["code"]) for e in world.events()][-1] == ("seats", "internal_error")


def test_a_fault_stays_the_end_when_its_ledger_line_cannot_be_written(world, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(REPO / "scripts" / "lib"))
    import pr_carry

    def step_boom(ctx):
        raise RuntimeError("boom")

    monkeypatch.setattr(pr_carry, "STEPS", (step_boom,))
    monkeypatch.setattr(pr_carry, "record_step", lambda *args, **kwargs: False)
    pr_carry.chain_main(world.root, world.state, "carry-proj", 5, DISPATCH, HEAD, 1.0, lambda: None, 1.0, world.manager)
    assert json.loads(world.file().read_text())["end"]["code"] == "internal_error"
    said = capsys.readouterr().err
    assert "internal_error: RuntimeError: boom" in said and "ledger_unwritable" in said


def test_the_sources_hold_no_override_and_no_merge_import():
    for name in ("lib/pr_carry.py", "lib/pr_carry_seats.py", "pr_carry_cli.py"):
        source = REPO / "scripts" / name
        assert source.is_file(), name
        assert "--override" not in source.read_text() and "import pr_merge" not in source.read_text()
