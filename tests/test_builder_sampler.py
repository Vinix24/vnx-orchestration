"""builder_sampler: the process table and the worktree below a silent builder (ADR-112)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))

import builder_liveness as bl  # noqa: E402
import builder_sampler as bs  # noqa: E402

T0 = "Sun Dec 27 10:00:00 2026"
T1 = "Sun Dec 27 10:04:00 2026"
BUILDER = 100


def proc(ppid, pgid, command="tool", state="S", start=T0):
    return bs.Process(ppid, pgid, state, start, command)


def table(**rows):  # the builder (pid 100, group 100) plus rows named p<pid>
    return {1: proc(0, 1), BUILDER: proc(1, BUILDER), **{int(n[1:]): r for n, r in rows.items()}}


MCP = proc(BUILDER, BUILDER, "mcp-server")
SHELL = proc(BUILDER, 200, "bash -c 'sleep 900'")


class World:  # what the two readers give; a test changes it between samples
    def __init__(self):
        self.processes, self.mark, self.reads = table(), "a", 0

    def read_processes(self):
        self.reads += 1
        return self.processes

    def sampler(self, record=True):
        made = bs.Sampler(BUILDER, "unused", read_processes=self.read_processes,
                          read_worktree=lambda path: self.mark)
        if record:
            made.record_helpers()
        return made


def pids(sampler, now=0):
    found = sampler.sample(now)
    return None if found is None else [c.pid for c in found]


def fake_ps(monkeypatch, stdout="", code=0, raises=None):
    def run(arguments, **options):
        assert options["env"]["LC_ALL"] == "C" and options["timeout"] == 10
        if raises:
            raise raises
        return subprocess.CompletedProcess(arguments, code, stdout, "")

    monkeypatch.setattr(bs.subprocess, "run", run)


GOOD = (f"  100     1   100 Ss   {T0} claude -p do the work\n"
        f"  201   100   201 Z    Sun Dec  6 09:00:00 2026 (bash)\n")


def test_table_is_parsed_with_spaces_in_the_command_and_a_zombie(monkeypatch):
    fake_ps(monkeypatch, GOOD)
    assert bs.read_processes() == {
        100: bs.Process(1, 100, "Ss", T0, "claude -p do the work"),
        201: bs.Process(100, 201, "Z", "Sun Dec  6 09:00:00 2026", "(bash)"),
    }


@pytest.mark.parametrize("answer", [
    dict(stdout=GOOD + "rubbish\n"), dict(stdout=GOOD + "\n"), dict(stdout=GOOD + GOOD),
    dict(stdout=GOOD, code=1), dict(stdout=""),
    dict(raises=subprocess.TimeoutExpired("ps", 10)), dict(raises=PermissionError("ps")),
])
def test_half_or_unreadable_table_is_none(monkeypatch, answer):
    fake_ps(monkeypatch, **answer)
    assert bs.read_processes() is None


def test_helpers_and_commands():
    hook = proc(BUILDER, 300, "hook")
    world = World()
    world.processes = table(p300=hook)
    sampler = world.sampler()
    world.processes = table(
        p300=hook,
        p101=proc(BUILDER, BUILDER, "mcp-server", start=T1),  # late, in the builder's group
        p102=proc(BUILDER, BUILDER, "caffeinate -i", start=T1),
        p200=SHELL,
        p202=proc(200, 200, "/usr/bin/pytest tests"),  # two levels deep
        p203=proc(200, 200, "(sandbox-exec)", state="Z"),
        p301=proc(BUILDER, 301, "hook", start=T1),  # the same hook later: a command
        p900=proc(1, 900, "someone else"),
    )
    assert pids(sampler) == [200, 202, 301]
    assert sampler.live_commands[1][1:] == (T0, "pytest", "/usr/bin/pytest tests")
    value = "hunter2hunter2hunter2"
    world.processes = table(p200=proc(BUILDER, 200, " ".join(["deploy", "--password", value])))
    assert value not in repr(sampler.sample(60))  # the raw command line is masked


@pytest.mark.parametrize("processes", [
    None, {1: proc(0, 1), 200: SHELL}, {BUILDER: proc(1, BUILDER, start=T1), 200: SHELL},
])
def test_unreadable_table_or_gone_builder_is_none(processes):
    world = World()
    assert pids(world.sampler(record=False)) is None
    sampler = world.sampler()
    world.processes = processes
    assert pids(sampler) is None
    failed = world.sampler()  # the record itself fails: unknown for the whole attempt
    world.processes = table(p200=SHELL)
    failed.record_helpers()  # a second record repairs nothing
    assert pids(failed) is None


def test_orphaned_command_stays_until_its_pid_is_another_process():
    world = World()
    sampler = world.sampler()
    world.processes = table(p200=SHELL)
    assert pids(sampler, 0) == [200]
    world.processes = table(p200=proc(1, 200), p202=proc(200, 200))
    assert pids(sampler, 60) == [200, 202]
    world.processes = None
    assert pids(sampler, 120) is None
    world.processes = table(p200=proc(1, 200))
    assert pids(sampler, 180) == [200]
    world.processes = table(p200=proc(1, 200, start=T1))
    assert pids(sampler, 240) == []


def watch(sampler, first, last):
    for now in range(first, last + 1, 60):
        sampler.sample(now)


def test_window_needs_samples_over_all_of_it():
    world = World()
    sampler = world.sampler()
    assert sampler.worktree_changed(0, 300) is None
    assert [pids(sampler, second * 6) for second in range(10)] == [[]] * 10
    assert world.reads == 2  # the record and one sample: ten calls within the interval
    assert sampler.worktree_changed(0, 300) is None
    watch(sampler, 60, 240)
    assert sampler.worktree_changed(300, 300) is None  # not yet looked at 300
    sampler.sample(300)
    assert sampler.worktree_changed(300, 300) is False
    assert sampler.worktree_changed(481, 300) is None  # nobody looked in between
    for now, window in [(None, 300), (300, None), (300, 0), (300, float("inf"))]:
        assert sampler.worktree_changed(now, window) is None


def test_difference_is_true_until_the_window_has_passed():
    world = World()
    sampler = world.sampler()
    sampler.sample(0)
    world.mark = "b"
    watch(sampler, 60, 300)
    assert sampler.worktree_changed(359, 300) is True
    sampler.sample(360)
    assert sampler.worktree_changed(360, 300) is False


@pytest.mark.parametrize("interrupt", ["failed_read", "gap", "spoke", "bad_time"])
def test_interruption_starts_the_observation_again(interrupt):
    world = World()
    sampler = world.sampler()
    watch(sampler, 0, 300)
    if interrupt == "failed_read":
        world.mark = None
        sampler.sample(360)
        world.mark = "a"
    elif interrupt == "spoke":
        sampler.spoke(330)
    elif interrupt == "bad_time":
        sampler.sample(float("nan"))
    first = 600 if interrupt == "gap" else 420
    watch(sampler, first, first + 240)
    assert sampler.worktree_changed(first + 240, 300) is None
    sampler.sample(first + 300)
    assert sampler.worktree_changed(first + 300, 300) is False


def git(folder, *arguments):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "-C", str(folder), *who, *arguments], check=True, capture_output=True, env=env)


@pytest.fixture
def repo(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    git(folder, "init", "-q")
    (folder / "a.txt").write_text("one\n")
    (folder / "b c.txt").write_text("one\n")
    git(folder, "add", ".")
    git(folder, "commit", "-qm", "first")
    return folder


def write(path, text, second):
    """Write and pin the time of change, so the test does not depend on the clock."""
    path.write_text(text)
    os.utime(path, ns=(second * 10**9, second * 10**9))


def test_worktree_fingerprint_follows_every_kind_of_change(repo):
    marks = [bs.read_worktree(repo)]
    assert marks[0] == bs.read_worktree(repo)
    steps = [
        lambda: write(repo / "b c.txt", "two\n", 1000),
        lambda: write(repo / "b c.txt", "six\n", 2000),  # same size, already modified
        lambda: write(repo / "new file.txt", "x", 1000),
        lambda: (git(repo, "add", "."), git(repo, "commit", "-qm", "second")),
        lambda: git(repo, "mv", "a.txt", "moved.txt"),
        (repo / "moved.txt").unlink,
    ]
    for step in steps:
        step()
        marks.append(bs.read_worktree(repo))
        assert marks[-1] is not None and marks[-1] != marks[-2]


def test_worktree_read_ignores_git_redirects_and_leaves_the_index(repo, tmp_path, monkeypatch):
    expected = bs.read_worktree(repo)
    index = repo / ".git" / "index"
    os.utime(index, ns=(10**12, 10**12))
    os.utime(repo / "a.txt", ns=(10**12, 10**12))  # a plain status would refresh the index
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.setenv(name, str(tmp_path / "elsewhere"))
    assert bs.read_worktree(repo) == expected
    assert index.stat().st_mtime_ns == 10**12


def test_unreadable_worktree_is_none(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    (tmp_path / "plain").mkdir()
    for folder in (tmp_path / "plain", tmp_path / "missing", None):
        assert bs.read_worktree(folder) is None
    monkeypatch.setattr(bs, "_file_mark", lambda path: (_ for _ in ()).throw(PermissionError()))
    (repo / "a.txt").write_text("changed\n")
    assert bs.read_worktree(repo) is None  # a path that cannot be looked at
    for status in (b"x y\0", b"1 .M short\0"):
        monkeypatch.setattr(bs, "_git", lambda path, *a: b"/top\nh\n" if a[0] == "rev-parse" else status)
        assert bs.read_worktree(repo) is None


def test_real_ps_shows_a_child_in_its_own_group_until_it_ends():
    try:
        subprocess.run(bs._PS, check=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        pytest.skip(f"ps cannot run in this sandbox: {type(error).__name__}")
    sampler = bs.Sampler(os.getpid(), "unused", read_worktree=lambda path: None)
    sampler.record_helpers()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    try:
        assert child.pid in pids(sampler, 0)
    finally:
        child.kill()
        child.wait()
    assert child.pid not in pids(sampler, 60)


@pytest.mark.parametrize("processes, expected",
                         [(table(p200=SHELL), bl.WAITING), (table(), bl.STALLED), (None, bl.UNMEASURED)])
def test_judgement_of_a_silent_builder(processes, expected):
    world = World()
    sampler = world.sampler()
    world.processes = processes
    watch(sampler, 0, 1800)
    verdict = bl.state(1801, 1800, bl.Waits().snapshot(), sampler.live_commands,
                       sampler.worktree_changed(1800, 1800), 1800)
    assert verdict.state == expected
