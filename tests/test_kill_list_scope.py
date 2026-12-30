"""What `vnx stop` kills: the scripts `vnx start` and `vnx resume` start, nothing else.

Runs the real ``vnx_kill_all_orchestration`` with the real process libraries against
processes started here under ``tmp_path``. ``vnx_paths.sh`` is empty in the copied
library folder, so no real store, lock or pid directory can be resolved from here.
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_GUARD = "launchd_receipt_processor_guard.sh"


@pytest.fixture()
def launch():
    started = []

    def _launch(script: Path) -> subprocess.Popen:
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("while :; do sleep 0.2; done\n", encoding="utf-8")
        proc = subprocess.Popen(["bash", str(script)])
        # Reap on exit: a zombie still answers `kill -0` and would look alive.
        threading.Thread(target=proc.wait, daemon=True).start()
        started.append(proc)
        return proc

    yield _launch
    for proc in started:
        if proc.poll() is None:
            proc.kill()


def _kill_all(scripts_dir: Path, tmp_path: Path, *, loaded_for: str, guard: bool = True) -> None:
    """Run the kill function for project ``demo``; launchd holds the job of ``loaded_for``."""
    (scripts_dir / "lib").mkdir()
    for name in ("ops_process_control.sh", "process_lifecycle.sh", *([_GUARD] if guard else [])):
        shutil.copy(_ROOT / "scripts" / "lib" / name, scripts_dir / "lib" / name)
    (scripts_dir / "lib" / "vnx_paths.sh").write_text("", encoding="utf-8")
    data = tmp_path / "data"
    (data / "logs").mkdir(parents=True)
    # A fixed snapshot: the launchd state of this machine is never read.
    snapshot = tmp_path / "launchctl_list.txt"
    snapshot.write_text(f"PID\tStatus\tLabel\n123\t0\tcom.vnx.receipt-processor.{loaded_for}\n", encoding="utf-8")
    env = {"PATH": os.environ["PATH"], "VNX_DATA_DIR": str(data), "VNX_LOCKS_DIR": str(data / "locks"),
           "VNX_PIDS_DIR": str(data / "pids"), "SCOPE": str(scripts_dir),
           "VNX_PROJECT_ID": "demo", "VNX_LAUNCHD_GUARD_PLATFORM": "Darwin",
           "VNX_LAUNCHCTL_LIST_CMD": f"cat {snapshot}"}
    ps = subprocess.run(["ps", "-p", str(os.getpid()), "-o", "command="], capture_output=True, text=True)
    assert ps.stdout.strip(), "this test needs a working ps"
    source = (_ROOT / "bin" / "vnx").read_text(encoding="utf-8")
    function = re.search(r"^vnx_kill_all_orchestration\(\) \{\n.*?^\}\n", source, re.M | re.S)
    assert function, "vnx_kill_all_orchestration not found in bin/vnx"
    # A file, not `bash -c`: a command line holding the scope and a fingerprint stops itself.
    program = tmp_path / "run_kill.sh"
    program.write_text("set -euo pipefail\nlog() { :; }\n" + function.group(0)
                       + 'vnx_kill_all_orchestration "$SCOPE" "$VNX_DATA_DIR/logs" test_stop\n', encoding="utf-8")
    subprocess.run(["bash", str(program)], env=env, check=True, timeout=60)


@pytest.mark.parametrize(("loaded_for", "guard", "expected"), [
    pytest.param("demo", True, {"processor"}, id="launchd-holds-it"),
    pytest.param("demo-2", True, {"processor", "wrapper"}, id="launchd-holds-another-project"),
    pytest.param("demo-2", False, {"processor"}, id="no-guard-file"),
])
def test_stops_only_what_start_and_resume_start_in_this_scope(launch, tmp_path, loaded_for, guard, expected) -> None:
    scope = tmp_path / "project" / "scripts"
    procs = {
        "processor": launch(scope / "receipt_processor.sh"),
        "wrapper": launch(scope / "receipt_processor_supervisor.sh"),
        "one_shot": launch(scope / "learning_loop.py"),
        "other_project": launch(tmp_path / "other" / "scripts" / "receipt_processor.sh"),
    }
    time.sleep(0.3)

    _kill_all(scope, tmp_path, loaded_for=loaded_for, guard=guard)
    time.sleep(1)

    stopped = {name for name, proc in procs.items() if proc.poll() is not None}
    assert stopped == expected


def test_launchd_starts_a_stopped_wrapper_again() -> None:
    """Why `vnx stop` leaves the wrapper to launchd. When this fails, look at that condition again."""
    wrapper = (_ROOT / "scripts" / "receipt_processor_supervisor.sh").read_text(encoding="utf-8")
    trap = re.search(r"^trap '(\w+) [1-9]\d*'[^\n#]*\bTERM\b", wrapper, re.M)
    assert trap, "the TERM trap of the wrapper no longer hands a code other than 0 to its handler"
    handler = re.search(rf"^{trap.group(1)}\(\) \{{\n(.*?)^\}}\n", wrapper, re.M | re.S)
    assert handler, f"{trap.group(1)} not found in the wrapper"
    assert handler.group(1).rstrip().splitlines()[-1].strip() == 'exit "$1"'

    plist = plistlib.loads((_ROOT / "scripts" / "launchd" / "com.vnx.receipt-processor.plist").read_bytes())
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
