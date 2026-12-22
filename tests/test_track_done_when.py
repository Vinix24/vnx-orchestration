"""CG-2: declared done-when commands, run for real in a worktree of a local origin/main."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "lib"))

import track_done_when as tdw  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("VNX_WORKTREE_ROOT", raising=False)
    monkeypatch.delenv(tdw.TIMEOUT_KEY, raising=False)
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "ok.py").write_text("print('all good')\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "one")
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    return clone


def _findings(repo: Path, goal: str, run: bool = True):
    return tdw.done_when_findings(goal, run=run, project_id="proj-a", track_id="trk",
                                  state_dir=repo, repo_root=repo)


def test_pass_fail_expect_and_malformed_on_origin_main_and_worktree_removed(repo):
    goal = ("1. prose\ncheck: `python3 ok.py` expect: all good\ncheck: `python3 missing.py`\n"
            "check: `python3 ok.py` expect: absent\ncheck: python3 ok.py\n  check: `python3 ok.py`")
    found = _findings(repo, goal)
    assert [f["status"] for f in found] == ["pass", "fail", "fail", "fail"]
    assert found[0]["sha"] == _git(repo, "rev-parse", "origin/main")
    assert found[0]["exit_code"] == 0 and found[0]["output"] == ["all good"]
    assert _git(repo, "worktree", "list").count("\n") == 0


@pytest.mark.parametrize("command", [
    "git log | git log", "git log > x", "git status; git log", "git status && git log",
    "git log 2>&1", "git log `id`", "git log $(id)", "rm -rf x", "bash -c 'id'",
    "bash /etc/profile", "python3 'open", "",
])
def test_refused_forms(tmp_path, command):
    found = tdw.run_command(command, None, tmp_path, "proj-a", 10)
    assert found["status"] == "fail" and found["detail"].startswith("refused")
    assert found["exit_code"] is None


def test_timeout_stops_the_child_process_too(tmp_path):
    (tmp_path / "slow.py").write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', \"import time; time.sleep(3); open('late','w')\"])\n"
        "time.sleep(30)\n")
    found = tdw.run_command("python3 slow.py", None, tmp_path, "proj-a", 1)
    time.sleep(3)
    assert found["status"] == "fail" and "timeout" in found["detail"]
    assert not (tmp_path / "late").exists()


def test_environment_has_no_keys_and_output_is_masked(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "leak")
    monkeypatch.setenv("UNRELATED", "leak")
    secret = "sk-" + "a" * 24
    command = (f"python3 -c \"import os\nprint(os.getenv('SOME_API_KEY'), os.getenv('UNRELATED'), "
               f"os.getenv('VNX_HOME'))\nprint('{secret}')\"")
    found = tdw.run_command(command, None, tmp_path, "proj-a", 10)
    assert found["output"] == [f"None None {tmp_path}", "<secret>"]
    assert secret not in str(found)


def test_no_declared_command_is_unmeasured(repo):
    for goal in (None, "", "prose only"):
        assert [f["status"] for f in _findings(repo, goal)] == ["unmeasured"]


def test_without_the_flag_nothing_starts(repo, tmp_path):
    marker = tmp_path / "marker"
    found = _findings(repo, f"check: `python3 -c \"open('{marker}','w')\"`", run=False)
    assert found[0]["status"] == "unmeasured" and "python3" in found[0]["detail"]
    assert not marker.exists() and not (repo / ".vnx-data").exists()


@pytest.mark.parametrize("value", ["9", "7201", "soon"])
def test_bad_timeout_runs_nothing(repo, monkeypatch, value):
    monkeypatch.setenv(tdw.TIMEOUT_KEY, value)
    found = _findings(repo, "check: `python3 ok.py`")
    assert found[0]["status"] == "unmeasured" and tdw.TIMEOUT_KEY in found[0]["detail"]


def test_worktree_removed_after_a_raise_and_a_failed_fetch_is_unmeasured(repo, monkeypatch):
    def boom(*_args):
        raise OSError("boom")
    monkeypatch.setattr(tdw, "run_command", boom)
    assert _findings(repo, "check: `python3 ok.py`")[0]["status"] == "unmeasured"
    assert _git(repo, "worktree", "list").count("\n") == 0
    _git(repo, "remote", "set-url", "origin", str(repo / "gone"))
    assert _findings(repo, "check: `python3 ok.py`")[0]["status"] == "unmeasured"
