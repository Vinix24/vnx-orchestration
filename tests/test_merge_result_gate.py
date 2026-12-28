"""The runner of the merge-result runs, with real git and a real check (ADR-109 MR-2b)."""
import contextlib
import hashlib
import json
import multiprocessing
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import merge_result_gate as mrg  # noqa: E402
from merge_result_store import LEDGER, MergeResultStore  # noqa: E402

STAND_IN = """import json, subprocess, sys
repo, path = (sys.argv[sys.argv.index(name) + 1] for name in ("--repo", "--record"))
head, tree = subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD", "HEAD^{tree}"], text=True).split()
record = dict(schema="vnx-pre-push-record/1", head_sha=head, tree=tree, verdict="green", lines=[], pre_existing=[])
change, code = json.loads(CHANGE)
if isinstance(change, dict):
    record.update(change)
    change = json.dumps({k: v for k, v in record.items() if v != "DROP"})
change is None or open(path, "w").write(change)
sys.exit(code)
"""


class World:
    def __init__(self, tmp):
        self.tmp, self.root, self.state, self.origin = tmp, tmp / "project", tmp / "state", tmp / "origin"
        # A command with a grandchild that sleeps; the file holds its pid once it runs.
        self.sleep = f"sleep 300 & echo $! > {tmp}/new; mv {tmp}/new {tmp}/pid; wait"
        self.git(tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(tmp, "clone", "-q", str(self.origin), str(self.root))
        self.first = self.commit({"a.txt": "1\n", ".gitignore": ".vnx-data/\n"})
        self.head = self.commit({"a.txt": "head\n"}, pr=True)
        self.base = self.commit({"b.txt": "main\n"})

    def git(self, cwd, *args):
        who = {f"GIT_{role}_{what}": "t@t" for role in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
        return subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **who}, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files, pr=False):
        """A commit on main, or one on the first commit as the head of the PR."""
        if pr:
            self.git(self.root, "checkout", "-q", "--detach", self.first)
        for name, text in files.items():
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text(text)
        self.git(self.root, "add", "-A")
        self.git(self.root, "commit", "-qm", "x")
        self.git(self.root, "push", "-qf", "origin", f"HEAD:{'refs/pull/7/head' if pr else 'main'}")
        sha = self.git(self.root, "rev-parse", "HEAD")
        self.git(self.root, "checkout", "-q", "main")
        self.before = self.snapshot()
        return sha

    def snapshot(self):
        asked = ("for-each-ref", "status --porcelain", "rev-parse HEAD", "worktree list")
        left = [(self.root / ".git/FETCH_HEAD").exists(), *(self.root / ".vnx-data/worktrees").glob("*")]
        return [self.git(self.root, *args.split()) for args in asked] + left

    def run(self, command="true", **changes):
        return mrg.run_merge_result(**{**dict(
            project_root=self.root, state_dir=self.state, project_id="p1", pr_number=7, command=command,
            timeout_s=60, heartbeat_s=0.1, stale_after_s=60,
            read_pr=lambda: mrg.PullRequest(self.head, "main", True)), **changes})

    def rows(self, what="state, reason"):
        conn = sqlite3.connect(self.state / "runtime_coordination.db")
        return conn.execute(f"SELECT {what} FROM merge_result_runs ORDER BY attempt").fetchall()

    def process(self, command):
        runner = multiprocessing.get_context("fork").Process(target=self.run, args=(command,))
        runner.start()
        return runner

    def sleeping(self):
        return (self.tmp / "pid").exists()

    def sleeper_gone(self):
        wait = f"for n in $(seq 100); do kill -0 $(cat {self.tmp}/pid) || exit 0; sleep 0.02; done; exit 1"
        return subprocess.run(["sh", "-c", wait], capture_output=True).returncode == 0


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "gitconfig").write_text("[user]\n\tuseConfigOnly = true\n")  # no guessed identity
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("VNX_WORKTREE_ROOT", "EMAIL", *mrg._IDENTITY):
        monkeypatch.delenv(name, raising=False)
    made = World(tmp_path)
    yield made
    assert made.snapshot() == made.before  # no worktree, ref or FETCH_HEAD, and the checkout is as it was


def test_green_sees_both_changes_and_scrubs_the_environment(world, monkeypatch):
    real, fails = MergeResultStore.heartbeat, [1, 2]  # two times a KeyError: a failed heartbeat is tried again
    monkeypatch.setattr(MergeResultStore, "heartbeat", lambda *args: {}[fails.pop()] if fails else real(*args))
    monkeypatch.setenv("INVENTED_SERVICE_KEY", "x")
    monkeypatch.setenv("VNX_DISPATCH_ID", "d")
    out = world.tmp / "out"
    command = f"env > {out}; basename $PWD >> {out}; grep -q head a.txt && grep -q main b.txt && test ! -e AGENTS.md"
    done = world.run(command)
    store = MergeResultStore(world.state, "p1", None, None, 1, "h")
    assert done == store.evidence(7, world.head, world.base) and done.state == "pass"
    assert done.result_tree == world.git(world.root, "merge-tree", "--write-tree", world.base, world.head)
    assert world.rows("command_digest") == [(hashlib.sha256(command.encode()).hexdigest(),)]
    seen = "\n" + out.read_text()
    assert "\nPATH=" in seen and "\ngate-merge-result-7-" in seen
    assert "INVENTED_" not in seen and "VNX_DISPATCH_ID" not in seen


@pytest.mark.parametrize("config, state, reason, text", [
    ("pre_push_command: true", "pass", None, "true"),
    ("pre_push_command: touch left", "runner_error", "dirty", "touch left"),
    ("x: 1", "runner_error", "not_configured", "default steps")])
def test_without_an_argument_the_command_of_the_tree_runs(world, config, state, reason, text):
    world.head = world.commit({".vnx/config.yml": config + "\n"}, pr=True)
    assert world.run(None)[::3] == (state, reason)
    assert world.rows("command_digest") == [(hashlib.sha256(text.encode()).hexdigest(),)]


def test_red_is_fail_and_its_text_is_masked_everywhere(world):
    canary = "ghp_" + "a1B2c3D4e5F6" * 3
    done = world.run(f"echo {canary}; echo boom; exit 3")
    assert (done.state, done.reason[:9]) == ("fail", "unknown: ")
    log = world.state / mrg.LOG_DIR / f"{done.run_id}.log"
    assert "boom" in log.read_text() and "<secret>" in log.read_text()
    assert [p.stat().st_mode & 0o777 for p in (log.parent, log)] == [0o700, 0o600]
    assert all(canary.encode() not in p.read_bytes() for p in world.state.rglob("*") if p.is_file())


@pytest.mark.parametrize("change, code, state, reason", [
    ({}, 0, "pass", None), ({"tree": "c" * 40}, 0, "runner_error", "tree_mismatch"),
    ({"head_sha": "c" * 40}, 0, "runner_error", "tree_mismatch"),
    ({"verdict": "red", "cause": "test_failure", "lines": ["a", "last", " "]}, 1, "fail", "test_failure: last"),
    ({"verdict": "red", "cause": "unknown"}, 0, "runner_error", "verdict red with check exit 0"),
    ({}, 1, "runner_error", "verdict green with check exit 1"),
    ({}, 2, "runner_error", "with check exit 2"), ({"verdict": "red"}, 1, "runner_error", "['cause']"),
    (None, 2, "runner_error", "check exit 2"), (None, 0, "runner_error", "no readable record"),
    ("{", 0, "runner_error", "JSONDecodeError"), ("[]", 0, "runner_error", "field missing"),
    ({"schema": "other/1"}, 0, "runner_error", "schema other/1"),
    ({"lines": [1]}, 0, "runner_error", "lines"), ({"verdict": "GREEN"}, 0, "runner_error", "verdict GREEN"),
    *[({name: bad}, 0, "runner_error", name) for name in ("verdict", "head_sha", "tree", "lines")
      for bad in ("DROP", None, 1)]])
def test_only_a_record_that_fits_is_a_pass(world, monkeypatch, change, code, state, reason):
    stand_in = world.tmp / "check.py"
    stand_in.write_text(STAND_IN.replace("CHANGE", repr(json.dumps([change, code]))))
    monkeypatch.setattr(mrg, "_CHECK", stand_in)
    done = world.run()
    assert done.state == state and (reason or "") in (done.reason or "")
    assert (state == "pass") == ('"state":"pass"' in (world.state / LEDGER).read_text())


@pytest.mark.parametrize("second, state, reason", [
    (["d" * 40], "superseded", "pr head moved"), ([None], "runner_error", "head_unreadable"),
    ([], "runner_error", "head_unreadable")])
def test_the_head_is_read_again_before_a_pass(world, second, state, reason):
    heads = [world.head, *second]  # an empty list raises in the second read
    assert world.run(read_pr=lambda: mrg.PullRequest(heads.pop(0), "main", True))[::3] == (state, reason)


@pytest.mark.parametrize("pr", [("{head}", "main", False), ("{head}", "main", "yes"), ("short", "main", True),
                                (None, "main", True), ("{head}", "gone", True), None])
def test_an_unreadable_pair_makes_no_row(world, pr):
    answer = pr and mrg.PullRequest(world.head if pr[0] == "{head}" else pr[0], *pr[1:])
    with pytest.raises(mrg.MergeResultError):
        world.run(read_pr=lambda: answer)
    assert world.rows() == [] and not (world.state / LEDGER).exists()


def test_conflict_names_the_paths_and_a_missing_object_is_no_conflict(world):
    names = [f"f{n}" for n in range(7)]
    world.head = world.commit({n: "head\n" for n in names}, pr=True)
    world.commit({n: "main\n" for n in names})
    assert world.run(f"touch {world.tmp}/ran")[::3] == ("merge_conflict", "conflict in f0, f1, f2, f3, f4 and 2 more")
    assert not (world.tmp / "ran").exists()
    with pytest.raises(mrg._Stop) as stop:
        mrg._merged_tree(world.root, world.base, "e" * 40)
    assert stop.value.args[0] == "runner_error"
    world.head = "e" * 40
    assert world.run()[::3] == ("runner_error", "git fetch exit 128")


@pytest.mark.parametrize("event, state, reason", [
    ("limit", "timeout", "the test ran past its limit of 1s"), (OSError, "runner_error", "heartbeat_lost"),
    ("cancel", "cancelled", "operator"), (KeyboardInterrupt, "cancelled", "runner stopped by KeyboardInterrupt"),
    (SystemExit, "cancelled", "runner stopped by SystemExit"), ("late", "runner_error", "heartbeat_lost")])
def test_what_ends_a_run_early_kills_the_whole_group(world, monkeypatch, event, state, reason):
    real, after, beats = MergeResultStore.heartbeat, [], []
    late = event == "late"  # OSError, after a beat of the running command that returns once the sleeper runs

    def beat(store, run_id, claim_id):
        if world.sleeping():
            after.append(1)
            if event == "cancel":
                assert store.cancel(run_id, "operator")
            elif event != "limit":
                raise OSError if late else event
        alive = real(store, run_id, claim_id)
        beats.append(1)
        if late and len(beats) == 3:  # the first two come before the command; last_beat is set after this wait
            end = time.monotonic() + 10
            while not world.sleeping() and time.monotonic() < end:
                time.sleep(0.02)
        return alive

    monkeypatch.setattr(MergeResultStore, "heartbeat", beat)
    # Each failed heartbeat moves the clock on, so the age passes the limit from any last_beat.
    monkeypatch.setattr(mrg, "monotonic", lambda: 100.0 * (1 + len(after)) if world.sleeping() else 0.0)
    command = f"sleep 0.5; {world.sleep}" if late else world.sleep
    with pytest.raises(event) if event in (KeyboardInterrupt, SystemExit) else contextlib.nullcontext():
        assert world.run(command, timeout_s=1 if event == "limit" else 1000)[::3] == (state, reason)
    assert world.rows() == [(state, reason)] and world.sleeper_gone()
    assert event == "limit" or after == [1]  # the first heartbeat after the event ends the run
    assert '"state":"pass"' not in (world.state / LEDGER).read_text()


def test_an_error_gives_its_name_and_a_store_error_reaches_the_caller(world, monkeypatch):
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("/private/path")

    with monkeypatch.context() as patch:
        patch.setattr(mrg, "create_merge_result_worktree", fail)
        assert world.run()[::3] == ("runner_error", "OperationalError")
    monkeypatch.setattr(MergeResultStore, "finish", fail)
    with pytest.raises(sqlite3.OperationalError):
        world.run()


def test_two_runs_of_one_pair_at_the_same_time(world):
    command = "mkdir -p {0}; touch {0}/$$; until test $(ls {0} | wc -l) -eq 2; do sleep 0.05; done"
    runners = [world.process(command.format(world.tmp / "meet")) for _ in range(2)]
    assert [(runner.join(), runner.exitcode)[1] for runner in runners] == [0, 0]
    assert world.rows("attempt, state") == [(1, "pass"), (2, "pass")]
    assert len(set(world.rows("claim_id"))) == len(set(world.rows("runner_pid"))) == 2
    lines = [json.loads(line) for line in (world.state / LEDGER).read_text().splitlines()]
    for run_id, pid in world.rows("run_id, runner_pid"):
        assert [(r["state"], r["runner_pid"]) for r in lines if r["run_id"] == run_id] == [
            (state, pid) for state in ("pending", "running", "pass")]


def test_a_killed_runner_leaves_nothing_for_the_next_one(world):
    runner = world.process(world.sleep)
    while not world.sleeping():
        assert runner.is_alive()
        time.sleep(0.02)
    runner.kill()
    runner.join()
    assert world.sleeper_gone()
    assert world.run().state == "pass"
    assert world.rows() == [("runner_error", "interrupted"), ("pass", None)]
