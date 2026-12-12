"""What `vnx stop` kills: the scripts `vnx start` and `vnx resume` start, nothing else.

Runs the real ``vnx_kill_all_orchestration`` with the real process libraries against
processes started here under ``tmp_path``. ``vnx_paths.sh`` is empty in the copied
library folder, so no real store, lock or pid directory can be resolved from here.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent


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


def _kill_all(scripts_dir: Path, tmp_path: Path) -> None:
    (scripts_dir / "lib").mkdir()
    for name in ("ops_process_control.sh", "process_lifecycle.sh"):
        shutil.copy(_ROOT / "scripts" / "lib" / name, scripts_dir / "lib" / name)
    (scripts_dir / "lib" / "vnx_paths.sh").write_text("", encoding="utf-8")
    data = tmp_path / "data"
    (data / "logs").mkdir(parents=True)
    env = {"PATH": os.environ["PATH"], "VNX_DATA_DIR": str(data), "VNX_LOCKS_DIR": str(data / "locks"),
           "VNX_PIDS_DIR": str(data / "pids"), "SCOPE": str(scripts_dir)}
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


def test_stops_only_what_start_and_resume_start_in_this_scope(launch, tmp_path) -> None:
    scope = tmp_path / "project" / "scripts"
    procs = {
        "processor": launch(scope / "receipt_processor.sh"),
        "wrapper": launch(scope / "receipt_processor_supervisor.sh"),
        "one_shot": launch(scope / "learning_loop.py"),
        "other_project": launch(tmp_path / "other" / "scripts" / "receipt_processor.sh"),
    }
    time.sleep(0.3)

    _kill_all(scope, tmp_path)
    time.sleep(1)

    stopped = {name for name, proc in procs.items() if proc.poll() is not None}
    assert stopped == {"processor", "wrapper"}
