"""The main checkout does not move while a review seat reads it (OI-1900): real processes, real repositories."""
import subprocess
import sys

import pytest
from test_oi1887_harness_gate_isolation import (  # noqa: F401
    SCRIPTS_DIR, _gate_env, _make_runner, _pass_report_text, _payload, _run_git, orchestrator_repo)
import main_checkout_lock as lock
from gate_worktree import GateWorktreeError

COMMIT = ["commit", "--allow-empty", "-m"]
READER = """import subprocess, sys
sys.path.insert(0, sys.argv[1])
import main_checkout_lock as lock
with lock.reading(sys.argv[2], 60):
    subprocess.run(["git", "-C", sys.argv[2], "rev-parse", "HEAD"])
    sys.stdin.readline()
"""


def _state(repo):
    return _run_git(["rev-parse", "HEAD"], repo).strip(), _run_git(["status", "--porcelain"], repo)


@pytest.fixture
def checkout(orchestrator_repo):  # noqa: F811
    _run_git([*COMMIT, "later"], orchestrator_repo["origin"])  # the main checkout is one commit behind
    return orchestrator_repo["checkout"]


@pytest.fixture
def start(checkout):
    running = []

    def spawn(role, *args):
        argv = {"read": ["-c", READER, SCRIPTS_DIR / "lib", checkout],
                "update": [SCRIPTS_DIR / "update_main_cli.py", "--repo", checkout, *args]}[role]
        running.append(subprocess.Popen([sys.executable, *map(str, argv)], text=True, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        return running[-1]
    yield spawn
    for proc in running:
        proc.kill()
        proc.communicate()


def _waiting_updater(start, checkout):
    """An updater that waits and, proven by a refused reader, holds new readers back."""
    proc = start("update")
    assert "waiting" in proc.stderr.readline()
    with pytest.raises(lock.LockWaitExpired):
        while proc.poll() is None:
            with lock.reading(checkout, 0):
                pass
    return proc


def test_an_update_during_a_review_waits_and_the_review_stands(checkout, start, monkeypatch, tmp_path):
    env, updaters, before = _gate_env(tmp_path), [], _state(checkout)

    def dispatch(*_args):
        updaters.append(start("update"))
        updaters[0].stderr.readline()  # it waits, or (without the lock) it is done
        return _pass_report_text()

    monkeypatch.setattr("plan_gate_panel._make_default_dispatcher", lambda *a, **k: dispatch)
    result = _make_runner(env, checkout).run(
        gate="glm_gate", pr_number=1950, request_payload=_payload("feature/pr-1950", env["reports_dir"] / "r.md"))
    assert (result["status"], result.get("reason")) == ("completed", None)
    out, after = updaters[0].communicate(timeout=60)[0], _state(checkout)
    assert out == f"main: {before[0][:12]} -> {after[0][:12]}\n" and after != before


def test_a_codex_run_holds_the_lock_and_a_refused_run_does_not(checkout, monkeypatch, tmp_path):
    def no_worktree(**_kw):
        assert lock.seat_reads(checkout)
        raise GateWorktreeError("none here")

    runner = _make_runner(_gate_env(tmp_path), checkout)
    monkeypatch.setattr("gate_runner.create_gate_worktree", no_worktree)
    for pr, binary, reason in ((1, None, "provider_not_installed"), (2, "codex", "worktree_checkout_failed")):
        monkeypatch.setattr("gate_runner.shutil.which", lambda _name, found=binary: found)
        assert runner.run(gate="codex_gate", request_payload=_payload("b", "r"), pr_number=pr)["reason"] == reason
        assert (checkout / ".git" / lock.SEATS).exists() is bool(binary)
    assert not lock.seat_reads(checkout)


def test_readers_share_and_a_later_reader_starts_after_the_waiting_updater(checkout, start):
    readers, old = [start("read"), start("read")], _state(checkout)[0]
    assert [r.stdout.readline().strip() for r in readers] == [old, old]
    updater, third = _waiting_updater(start, checkout), start("read")
    readers[0].communicate("\n", timeout=60)
    readers[1].kill()  # a killed reader frees the lock too
    assert updater.wait(timeout=60) == 0
    assert third.stdout.readline().strip() == _state(checkout)[0] != old


def test_an_updater_killed_while_it_waits_lets_readers_through(checkout, start):
    with lock.reading(checkout, 0):
        (updater := _waiting_updater(start, checkout)).kill()
        updater.wait(timeout=60)
        with lock.reading(checkout, 0):
            assert lock.seat_reads(checkout)


@pytest.mark.parametrize("args, free, taken", [(["--check"], 0, 1), (["--timeout", "0"], 0, 3), (["--timeout", "nan"], 2, 2)])
def test_the_exit_code_with_and_without_a_seat(checkout, start, args, free, taken):
    before = _state(checkout)
    with lock.reading(checkout, 0):
        out = "".join((proc := start("update", *args)).communicate(timeout=60))
    assert (proc.returncode, _state(checkout)) == (taken, before)
    assert {1: "a review seat reads", 2: "invalid", 3: "limit passed"}[taken] in out
    assert start("update", *args).wait(timeout=60) == free


@pytest.mark.parametrize("message, spoil", [
    ("not on main", lambda c: _run_git(["checkout", "-b", "work"], c)),
    ("tracked changes", lambda c: (c / "marker.txt").write_text("edited\n")),
    ("not possible", lambda c: _run_git([*COMMIT, "own"], c)),
    ("git fetch", lambda c: _run_git(["remote", "set-url", "origin", str(c / "gone")], c))])
def test_the_command_refuses_and_changes_nothing(checkout, start, message, spoil):
    spoil(checkout)
    before, proc = _state(checkout), start("update")
    assert message in proc.communicate(timeout=60)[1]
    assert (proc.returncode, _state(checkout)) == (1, before)


def test_a_checkout_that_cannot_be_locked_is_reported_and_does_not_stop_a_review(tmp_path, caplog):
    assert lock.held_by_review(lambda _self: "ran")(_make_runner(_gate_env(tmp_path), tmp_path)) == "ran"
    assert "without the main checkout lock" in caplog.text
    with pytest.raises(OSError):
        lock.seat_reads(tmp_path)
