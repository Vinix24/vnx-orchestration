"""The evidence line of a canary run (ADR-111 decision 4), through the real stub and the real launcher."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from test_launchd_stub import LAUNCHER, PROJECT, REPO, SCRIPT, SEVEN, STUB, _canary, _project, _store

END = "cleanup_reviewed_worktrees: 3 worktree(s) vrijgegeven"
RUNS = ".vnx-system/state/launcher-canary-runs.ndjson"
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
WHO = f"import os\nprint(os.getpid(), sorted(set(os.environ) & {set(SEVEN)!r}))\n"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """Launcher v1 is active, v2 is staged for the canary pair, and the project is pinned on engine v2."""
    home = _store(tmp_path, canary=_canary(), real=True)
    _project(tmp_path, home, pin="2")
    return home


def _job(home: Path, body: str, script: str = SCRIPT, release: str = "v2") -> None:
    (home / ".vnx-system" / "versions" / release / script).write_text(body, encoding="utf-8")


def _start(home: Path, *args: str, entry: Path = STUB, script: str = SCRIPT, ignored=(), stdout=None,
           pass_fds=(), **env: str) -> subprocess.Popen:
    """Start one job with standard output in the log, as launchd does. The log already holds an end line."""
    log = home / "job.log"
    if not log.exists():
        log.write_text(f"{END}\n" * 2, encoding="utf-8")

    def as_launchd() -> None:  # the signals of the test runner do not count
        for number in SIGNALS:
            signal.signal(number, signal.SIG_IGN if number in ignored else signal.SIG_DFL)

    with log.open("ab") as handle:
        return subprocess.Popen(
            ["/bin/bash", str(entry), PROJECT, script, *args], stdout=stdout or handle, stderr=subprocess.PIPE,
            text=True, preexec_fn=as_launchd, pass_fds=pass_fds,
            env={"HOME": str(home), "PATH": os.environ.get("PATH", ""), **env})


def _finish(process: subprocess.Popen) -> tuple:
    _, stderr = process.communicate(timeout=60)
    return process.returncode, stderr


def _added(home: Path) -> str:
    return (home / "job.log").read_text(encoding="utf-8").removeprefix(f"{END}\n" * 2)


def _evidence(home: Path) -> dict:
    (line,) = (home / RUNS).read_text(encoding="utf-8").splitlines()
    return json.loads(line)


def test_a_canary_run_leaves_one_whole_line(home: Path) -> None:
    _job(home, f"print('work')\nprint({END!r})\n")
    assert _finish(_start(home)) == (0, "")
    assert (home / RUNS).read_bytes().endswith(b"\n")
    line = _evidence(home)
    times = [datetime.strptime(line.pop(name), "%Y-%m-%dT%H:%M:%SZ") for name in ("started_at", "ended_at")]
    assert times == sorted(times)
    assert line == {"staging_id": "s-1", "tree": "v2", "project_id": PROJECT, "script": SCRIPT,
                    "exit_code": 0, "end_line": True}


LOG = "import os, sys\nlog = sys.argv[1]\n"


@pytest.mark.parametrize("body, code", [
    ("print('work')\nsys.exit(3)", 3),
    ("print('work')", 0),
    ("", 0),  # the end line stands there only from the runs before this one
    (f"print({END!r})\nprint('after')", 0),
    (f"print({END!r})\nprint()", 0),
    (f"print('x', {END!r})", 0),
    (f"print({END!r}, 'x')", 0),
    (f"print({END!r}, end='')", 0),  # a last line that is not whole
    (f"os.write(1, b'\\xff\\n')\nprint({END!r})", 0),
    (f"os.truncate(log, 0)\nprint({END!r})", 0),
    (f"os.rename(log, log + '.1')\nopen(log, 'w').write({END + chr(10)!r} * 4)\nprint({END!r})", 0),
    (f"os.remove(log)\nprint({END!r})", 0),
    (f"os.remove(log)\nos.mkfifo(log)\nprint({END!r})", 0),
])
def test_anything_but_the_end_line_as_last_line_is_false(body, code, home: Path) -> None:
    _job(home, LOG + body + "\n")
    assert _finish(_start(home, str(home / "job.log")))[0] == code
    line = _evidence(home)
    assert (line["exit_code"], line["end_line"]) == (code, False)


def test_a_pipe_as_standard_output_is_false(home: Path) -> None:
    _job(home, f"print({END!r})\n")
    process = _start(home, stdout=subprocess.PIPE)
    assert process.communicate(timeout=60) == (END + "\n", "")
    assert (process.returncode, _evidence(home)["end_line"]) == (0, False)


def test_the_end_line_is_what_the_canary_job_really_prints(home: Path, tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path / "checkout")], check=True)
    _job(home, f"import sys\nsys.path[:0] = [{str(REPO / 'scripts')!r}, {str(REPO / 'scripts/lib')!r}]\n"
               "from cleanup_reviewed_worktrees import main\nsys.exit(main(sys.argv[1:]))\n")
    code, stderr = _finish(_start(home, "--repo-root", str(tmp_path / "checkout"), "--apply"))
    assert code == 0, stderr
    assert _evidence(home)["end_line"] is True, _added(home)


@pytest.mark.parametrize("number", SIGNALS)
def test_a_signal_ends_the_child_and_still_leaves_the_line(number, home: Path) -> None:
    _job(home, "import os, signal\nsignal.signal(signal.SIGINT, signal.SIG_DFL)\n"
               "print(os.getpid(), flush=True)\nsignal.pause()\n")
    process = _start(home)
    limit = time.monotonic() + 60
    while not _added(home).endswith("\n") and time.monotonic() < limit:
        time.sleep(0.02)
    child = int(_added(home))
    assert child != process.pid
    process.send_signal(number)
    assert _finish(process)[0] == 128 + number
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    assert _evidence(home)["exit_code"] == 128 + number


def test_a_signal_while_the_child_is_being_started_reaches_it() -> None:
    code = ("import os, sys, subprocess\nimport launcher_canary_run as run\nstart = subprocess.Popen\n"
            "def early(*args, **more):\n    os.kill(os.getpid(), 15)\n    return start(*args, **more)\n"
            "subprocess.Popen = early\nsys.exit(run._run(['sleep', '50'], dict(os.environ)))\n")
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO / "scripts" / "lib", timeout=40)
    assert result.returncode == 143


@pytest.mark.parametrize("staged, script", [(True, "scripts/other.py"), (False, SCRIPT)])
def test_every_other_start_is_an_exec_without_evidence(staged, script, home: Path) -> None:
    if not staged:
        (home / ".vnx-system" / "bin" / "launcher-canary").unlink()
    _job(home, WHO, script)
    process = _start(home, script=script)
    assert _finish(process) == (0, "")
    assert _added(home) == f"{process.pid} []\n"
    assert not (home / RUNS).exists()


@pytest.mark.parametrize("staging_id, tree", [("s-1", "v1"), ("s-1", None), (None, "v2"), ("s-1", "v2")])
def test_a_run_that_is_no_evidence_starts_as_any_other_job(staging_id, tree, home: Path) -> None:
    release = home / ".vnx-system" / "versions" / "v2"
    if (staging_id, tree) == ("s-1", "v2"):  # both fit, but this release lacks the file that writes the evidence
        (release / "scripts" / "lib").unlink()
        (release / "scripts" / "lib").mkdir()
        for path in (REPO / "scripts" / "lib").glob("[!_]*"):
            if path.name != "launcher_canary_run.py":
                (release / "scripts" / "lib" / path.name).symlink_to(path)
    _job(home, WHO)
    given = {"VNX_CANARY_STAGING_ID": staging_id, "VNX_CANARY_TREE": tree, "VNX_VIA_STUB": "1",
             "VNX_STORE": str(home / ".vnx-system")}
    process = _start(home, entry=release / LAUNCHER, **{k: v for k, v in given.items() if v is not None})
    code, stderr = _finish(process)
    assert (code, _added(home)) == (0, f"{process.pid} []\n"), stderr
    assert len(stderr.splitlines()) == 1 and "no evidence" in stderr
    assert not (home / RUNS).exists()


def test_a_start_that_did_not_come_through_the_stub_is_no_evidence(home: Path) -> None:
    _job(home, WHO + "raise SystemExit(3)\n")
    store = home / ".vnx-system"  # VNX_HOME_ROOT: a line of evidence would land in this store
    process = _start(home, entry=store / "versions" / "v2" / LAUNCHER, VNX_CANARY_STAGING_ID="s-1",
                     VNX_CANARY_TREE="v2", VNX_HOME_ROOT=str(store))
    assert _finish(process) == (3, "")
    assert _added(home) == f"{process.pid} []\n"
    assert not (home / RUNS).exists()


def test_a_line_that_cannot_be_written_keeps_the_exit_code(home: Path) -> None:
    (home / ".vnx-system" / "state").write_text("a file, no folder", encoding="utf-8")
    _job(home, "raise SystemExit(3)\n")
    code, stderr = _finish(_start(home))
    assert code == 3
    assert len(stderr.splitlines()) == 1 and "no evidence" in stderr


def test_a_torn_last_line_does_not_take_the_new_one_with_it(home: Path) -> None:
    (home / RUNS).parent.mkdir()
    (home / RUNS).write_bytes(b'{"staging_id":')
    _job(home, "")
    assert _finish(_start(home)) == (0, "")
    torn, line = (home / RUNS).read_text(encoding="utf-8").splitlines()
    assert torn.startswith('{"staging_id":') and json.loads(line)["exit_code"] == 0


def test_a_child_that_cannot_be_started_is_78_and_says_so(home: Path, tmp_path: Path) -> None:
    (tmp_path / "checkout" / ".vnx-version").write_text("1\n", encoding="utf-8")
    python = home / ".vnx-system" / "versions" / "v1" / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nrm "$0"\necho Python 3.12.0\n', encoding="utf-8")  # gone after the version check
    python.chmod(0o755)
    code, stderr = _finish(_start(home))
    assert code == 78 and len(stderr.splitlines()) == 1 and "cannot start" in stderr
    line = _evidence(home)
    assert (line["exit_code"], line["end_line"]) == (78, False)


@pytest.mark.parametrize("locale", [{}, {"LC_CTYPE": "C", "__CF_USER_TEXT_ENCODING": "0x1F5:0x8:0x5"}])
def test_the_child_gets_the_same_start_as_without_the_canary(locale, home: Path) -> None:
    script, pointer = "scripts/start.sh", home / ".vnx-system" / "bin" / "launcher-canary"
    _job(home, 'pwd\nprintf "<%s>" "$@"\necho open >&"$1"\ntrap\nkill -HUP $$\necho "still here"\nenv | sort\n', script)
    seen = []
    with (home / "extra").open("wb") as extra:
        number = str(extra.fileno())
        for canary in (_canary(script=script), None):
            pointer.write_text(canary, encoding="utf-8") if canary else pointer.unlink()
            (home / "job.log").unlink(missing_ok=True)
            assert _finish(_start(home, number, "a b", script=script, ignored=[signal.SIGHUP],
                                  pass_fds=[extra.fileno()], **locale)) == (0, "")
            seen.append(_added(home))
    assert "still here\n" in seen[0]  # bash 3.2 does not list a signal that was ignored when it started
    assert seen[0] == seen[1] and f"<{number}><a b>" in seen[0]
    assert (home / "extra").read_text(encoding="utf-8") == "open\n" * 2
    assert not [name for name in SEVEN if f"{name}=" in seen[0]]
    assert _evidence(home)["script"] == script  # the first of the two was the canary
