"""OI-3447: no second SessionStart reconcile right after a good one. Runs the real hook."""
from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_STAND_IN = """import pathlib, sys
root = pathlib.Path(__file__).resolve().parents[1]
name = "streak" if "reconcile-streak" in sys.argv else "reconcile"
with (root / "calls").open("a") as fh:
    fh.write(name + "\\n")
if name == "streak":
    print('{"flip_criterion_met": false}')
    sys.exit(0)
sys.exit(int((root / "exit_code").read_text()))
"""


class Tree:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.log = root / ".vnx-data" / "logs" / "objective_reconcile.log"
        self.lock = root / ".vnx-data" / "locks" / "session_reconcile_autoclose.lock"
        self.stamp = Path(f"{self.lock}.last_ok")
        shutil.copytree(_REPO / "scripts" / "lib", root / "scripts" / "lib",
                        ignore=shutil.ignore_patterns("__pycache__"))
        hooks = root / "scripts" / "hooks"
        hooks.mkdir()
        shutil.copy(_REPO / "scripts" / "hooks" / "session_reconcile_autoclose.sh", hooks)
        (root / "scripts" / "planning_cli.py").write_text(_STAND_IN)
        (root / "bin").mkdir()
        nice = root / "bin" / "nice"
        nice.write_text(f'#!/bin/sh\necho "$1 $2" >>"{root}/nice_args"\nshift 2\nexec "$@"\n')
        nice.chmod(0o755)
        subprocess.run(["git", "init", "-q", str(root)], check=True)

    def start(self, exit_code: int = 0, **settings: str) -> None:
        """One SessionStart; returns when its worker has released the lock."""
        (self.root / "exit_code").write_text(str(exit_code))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("VNX_", "GIT_", "PYTHONPATH", "CLAUDE_ROLE"))}
        env.update(PATH=f"{self.root / 'bin'}{os.pathsep}{env['PATH']}",
                   VNX_STATE_DIR=str(self.root / ".vnx-data" / "state"), **settings)
        before = self.ends()
        subprocess.run(["bash", str(self.root / "scripts" / "hooks" / "session_reconcile_autoclose.sh")],
                       cwd=self.root, env=env, input="", text=True, check=True, timeout=60)
        deadline = time.monotonic() + 60
        while not (self.ends() > before and self._lock_free()):
            assert time.monotonic() < deadline, f"worker did not end: {self.text()}"
            time.sleep(0.05)

    def ends(self) -> int:
        # The tick line stands before the reconcile; the free lock then marks its end.
        return self.text().count("session-reconcile tick:") + self.text().count("session-reconcile: skipped")

    def text(self) -> str:
        return self.log.read_text() if self.log.exists() else ""

    def _lock_free(self) -> bool:
        with self.lock.open("a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True

    def runs(self) -> int:
        calls = self.root / "calls"
        return calls.read_text().split().count("reconcile") if calls.exists() else 0


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path)


def test_second_start_within_the_interval_is_skipped(tree: Tree) -> None:
    tree.start()
    tree.start()
    assert tree.runs() == 1
    assert tree.text().count("session-reconcile: skipped, last good run ") == 1
    assert tree.stamp.read_text().strip().isdigit()


def test_failed_run_writes_no_stamp_and_keeps_the_old_one(tree: Tree) -> None:
    tree.start(exit_code=3)
    assert not tree.stamp.exists()
    tree.stamp.write_text("1000\n")
    tree.start(exit_code=3)
    assert tree.stamp.read_text() == "1000\n"
    tree.start()
    assert tree.runs() == 3


@pytest.mark.parametrize("content", ["1000\n", "999999999999\n", "", "soon\n", "12.5\n", None],
                         ids=["old", "future", "empty", "text", "fraction", "unreadable"])
def test_stamp_that_does_not_count_runs(tree: Tree, content: str | None) -> None:
    tree.lock.parent.mkdir(parents=True)
    if content is None:
        tree.stamp.mkdir()
    else:
        tree.stamp.write_text(content)
    tree.start()
    assert tree.runs() == 1
    assert "skipped" not in tree.text()


def test_interval_zero_always_runs(tree: Tree) -> None:
    tree.start(VNX_SESSION_RECONCILE_INTERVAL_S="0")
    tree.start(VNX_SESSION_RECONCILE_INTERVAL_S="0")
    assert tree.runs() == 2


def test_unreadable_interval_gives_the_default(tree: Tree) -> None:
    tree.start(VNX_SESSION_RECONCILE_INTERVAL_S="often")
    tree.start(VNX_SESSION_RECONCILE_INTERVAL_S="often")
    assert tree.runs() == 1


def test_partial_engine_runs_at_normal_priority(tree: Tree) -> None:
    (tree.root / "scripts" / "lib" / "config_registry.py").unlink()
    tree.start()
    tree.start()
    assert tree.runs() == 2
    assert (tree.root / "nice_args").read_text().splitlines() == ["-n 0"] * 4


def test_check_mode_always_runs_and_leaves_no_stamp(tree: Tree) -> None:
    tree.start(VNX_AUTO_CLOSE="0")
    assert not tree.stamp.exists()
    tree.start()
    tree.start(VNX_AUTO_CLOSE="0")
    assert tree.runs() == 3


def test_both_reconcile_calls_get_the_niceness(tree: Tree) -> None:
    tree.start(VNX_STATE_REBUILD_NICE="7")
    assert (tree.root / "nice_args").read_text().splitlines() == ["-n 7", "-n 7"]


def test_worker_session_starts_nothing_and_leaves_nothing(tree: Tree) -> None:
    (tree.root / "exit_code").write_text("0")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("VNX_", "GIT_", "PYTHONPATH", "CLAUDE_ROLE"))}
    env["VNX_CURRENT_DISPATCH_ID"] = "d-invented"
    done = subprocess.run(["bash", str(tree.root / "scripts" / "hooks" / "session_reconcile_autoclose.sh")],
                          cwd=tree.root, env=env, input="", text=True, capture_output=True, timeout=60)
    assert (done.returncode, done.stderr) == (
        0, "[vnx] session_reconcile_autoclose: skipped: worker session d-invented\n")
    assert not (tree.root / ".vnx-data").exists()
    assert tree.runs() == 0


def test_orchestrator_with_a_marker_still_runs(tree: Tree) -> None:
    tree.start(VNX_CURRENT_DISPATCH_ID="d-invented", CLAUDE_ROLE="orchestrator")
    assert tree.runs() == 1


@pytest.mark.parametrize("damage", [None, "raise RuntimeError\n"], ids=["missing", "broken"])
def test_unreadable_actor_class_runs_as_before(tree: Tree, damage: str | None) -> None:
    module = tree.root / "scripts" / "lib" / "actor_class.py"
    module.unlink() if damage is None else module.write_text(damage)
    tree.start(VNX_CURRENT_DISPATCH_ID="d-invented")
    assert tree.runs() == 1
