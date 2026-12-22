"""RP-1 (OI-3424): the real receipt processor stops on a signal, keeps its lock
file, writes its heartbeat before the startup scan and scans without a process
per old report. Every run uses a temporary store and its own HOME.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
RP_SCRIPT = SCRIPTS / "receipt_processor.sh"
PLIST = SCRIPTS / "launchd" / "com.vnx.receipt-processor.plist"


def _wait(condition, what: str, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.data = root / "data"
        self.state = self.data / "state"
        self.reports = self.data / "unified_reports"
        self.pids = root / "pids"
        self.locks = root / "locks"
        self.bin = root / "bin"
        for d in (self.state, self.reports, self.pids, self.locks, self.bin, root / "home"):
            d.mkdir(parents=True, exist_ok=True)
        self.log = self.state / "receipt_processing.log"
        self.lock = self.locks / "receipt_processor.sh.lock"
        self.heartbeat = self.state / "receipt_processor_heartbeat.json"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VNX_")}
        self.env.update(
            HOME=str(root / "home"), PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            VNX_DATA_DIR=str(self.data), VNX_DATA_DIR_EXPLICIT="1", VNX_STATE_DIR=str(self.state),
            VNX_REPORTS_DIR=str(self.reports), VNX_PIDS_DIR=str(self.pids),
            VNX_LOCKS_DIR=str(self.locks), VNX_LOGS_DIR=str(root / "logs"),
            VNX_DISPATCH_DIR=str(self.data / "dispatches"), VNX_DB_DIR=str(self.data / "database"),
            VNX_POLL_INTERVAL="1",
        )
        self.procs: list[subprocess.Popen] = []

    def start(self) -> subprocess.Popen:
        out = self.root / f"out{len(self.procs)}"
        with out.open("w") as fh:
            proc = subprocess.Popen(["bash", str(RP_SCRIPT)], env=self.env, stdout=fh,
                                    stderr=subprocess.STDOUT, start_new_session=True,
                                    # A runner started with "&" ignores SIGINT; bash cannot trap an ignored signal.
                                    preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        proc.out = out
        self.procs.append(proc)
        return proc

    def shell(self, body: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", "-c", body], env=self.env, capture_output=True, text=True, timeout=60)

    def log_text(self) -> str:
        return self.log.read_text(errors="replace") if self.log.exists() else ""

    def polling(self, proc: subprocess.Popen) -> None:
        def beating():
            try:
                doc = json.loads(self.heartbeat.read_text())
            except (FileNotFoundError, ValueError):
                return False
            return doc["pid"] == proc.pid and doc["cycle"] >= 1
        _wait(beating, "the polling loop", 60)

    def wrap(self, tool: str, hook: str) -> None:
        """Put a wrapper for ``tool`` first on PATH: run ``hook``, then the real tool."""
        real = shutil.which(tool)
        path = self.bin / tool
        path.write_text(f'#!/bin/bash\n{hook}\nexec "{real}" "$@"\n')
        path.chmod(0o755)

    def report(self, name: str, age_seconds: int) -> Path:
        path = self.reports / name
        path.write_text(f"# report {name}\n")
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))
        return path


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path)
    yield s
    for proc in s.procs:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # the group is already gone
        proc.wait(timeout=10)


def _stop(store: Store, proc: subprocess.Popen, sig: int, code: int) -> None:
    proc.send_signal(sig)
    assert proc.wait(timeout=15) == code
    assert store.log_text().count("Shutting down") == 1


@pytest.mark.parametrize("sig,code", [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_signal_during_polling_ends_the_processor(store: Store, sig: int, code: int) -> None:
    proc = store.start()
    store.polling(proc)
    _stop(store, proc, sig, code)


def test_sigterm_during_startup_scan_ends_the_processor(store: Store) -> None:
    for i in range(60):
        store.report(f"recent-{i:02d}.md", 60)
    marker = store.root / "scanning"
    store.wrap("stat", f'case "$*" in *recent-*) : > "{marker}"; sleep 1 ;; esac')
    proc = store.start()
    _wait(marker.exists, "the startup scan", 60)
    _stop(store, proc, signal.SIGTERM, 143)


def test_lock_file_survives_a_sigterm_and_can_be_taken_again(store: Store) -> None:
    first = store.start()
    store.polling(first)
    inode = store.lock.stat().st_ino
    _stop(store, first, signal.SIGTERM, 143)
    assert store.lock.stat().st_ino == inode
    assert not (store.pids / "receipt_processor.pid").exists()
    assert not (store.pids / "receipt_processor.sh.pid").exists()
    second = store.start()
    store.polling(second)
    assert store.lock.stat().st_ino == inode


@pytest.mark.parametrize("sig,code", [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
@pytest.mark.parametrize("damage", ["missing", "empty"])
@pytest.mark.parametrize("name", ["receipt_processor.pid", "receipt_processor.sh.pid"])
def test_cleanup_runs_to_its_end_without_a_pid_file(
    store: Store, name: str, damage: str, sig: int, code: int
) -> None:
    proc = store.start()
    store.polling(proc)
    flood_lock = store.state / "receipt_flood.lock"
    flood_lock.write_text("x")
    damaged = store.pids / name
    if damage == "missing":
        damaged.unlink()
    else:
        damaged.write_text("")
    _stop(store, proc, sig, code)
    assert not flood_lock.exists()
    assert damaged.exists() == (damage == "empty")
    assert f"{name} is missing, empty or unreadable" in store.log_text()
    # receipt_processor.sh.pid is the last step: it is removed, or reported as damaged above.
    if name != "receipt_processor.sh.pid":
        assert not (store.pids / "receipt_processor.sh.pid").exists()


@pytest.mark.parametrize("sig,code", [("TERM", 143), ("INT", 130)])
@pytest.mark.parametrize("damage", ['rm -f "$f"', ': > "$f"'], ids=["missing", "empty"])
@pytest.mark.parametrize("name", ["receipt_processor.pid", "receipt_processor.sh.pid"])
def test_cleanup_under_errexit_keeps_the_signal_exit_code(
    store: Store, name: str, damage: str, sig: str, code: int
) -> None:
    body = f"""export _RP_LIB_MODE=1; source "{RP_SCRIPT}" || exit 9
echo $$ > "$PID_FILE"; echo $$ > "$VNX_PIDS_DIR/receipt_processor.sh.pid"; : > "$FLOOD_LOCKFILE"
f="$VNX_PIDS_DIR/{name}"; {damage}
sleep() {{ return 1; }}
trap cleanup EXIT; trap 'exit 143' TERM; trap 'exit 130' INT
set -e
kill -{sig} $$"""
    result = subprocess.run(["bash", "-c", body], env=store.env, capture_output=True, text=True, timeout=60,
                            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    assert result.returncode == code, result.stderr
    assert not (store.state / "receipt_flood.lock").exists()
    assert f"{name} is missing, empty or unreadable" in store.log_text()
    if name != "receipt_processor.sh.pid":
        assert not (store.pids / "receipt_processor.sh.pid").exists()


def test_failing_remove_is_logged_and_the_cleanup_goes_on(store: Store) -> None:
    store.wrap("rm", 'case "$*" in *receipt_flood.lock*|*receipt_processor.pid*) exit 1 ;; esac')
    proc = store.start()
    store.polling(proc)
    _stop(store, proc, signal.SIGTERM, 143)
    log = store.log_text()
    assert "Could not remove" in log and "receipt_flood.lock" in log
    assert "Could not remove pid file" in log
    assert not (store.pids / "receipt_processor.sh.pid").exists()


def test_cleanup_in_another_shell_leaves_the_holder_alone(store: Store) -> None:
    holder = store.start()
    store.polling(holder)
    files = [store.pids / n for n in
             ("receipt_processor.pid", "receipt_processor.sh.pid", "receipt_processor.sh.pid.fingerprint")]
    before = [f.read_text() for f in files]
    inode = store.lock.stat().st_ino

    third = store.shell(f'export _RP_LIB_MODE=1; source "{RP_SCRIPT}" && cleanup')
    assert third.returncode == 0, third.stderr

    assert [f.read_text() for f in files] == before
    assert store.lock.stat().st_ino == inode
    refused = store.start()
    assert refused.wait(timeout=30) == 0
    assert "already running" in refused.out.read_text()
    assert holder.poll() is None


def test_release_receipt_lock_leaves_an_inherited_lock(store: Store) -> None:
    lock = store.state / "receipt_write.lock"
    child = f'export _RP_LIB_MODE=1; source "{RP_SCRIPT}" && release_receipt_lock'
    result = store.shell(f"""exec 9>"{lock}"; flock -n 9 || exit 3
bash -c '{child}' || exit 4
if flock -n "{lock}" true; then echo RELEASED; else echo HELD; fi""")
    assert result.stdout.strip().endswith("HELD"), result.stdout + result.stderr


def test_heartbeat_names_the_new_pid_before_the_first_report_is_read(store: Store) -> None:
    store.report("recent.md", 60)
    snapshot = store.root / "heartbeat-at-first-read"
    store.wrap("stat", f'case "$*" in *recent.md*) [ -e "{snapshot}" ] || '
                       f'cat "{store.heartbeat}" > "{snapshot}" 2>/dev/null ;; esac')
    proc = store.start()
    store.polling(proc)
    assert json.loads(snapshot.read_text())["pid"] == proc.pid


def test_startup_scan_selects_recent_reports_without_a_stat_per_old_one(store: Store) -> None:
    for i in range(2000):
        store.report(f"old-{i:04d}.md", 3600)
    store.report("five-minutes.md", 300)
    store.report("twenty-minutes.md", 1200)
    calls = store.root / "stat-calls"
    store.wrap("stat", f'echo "$*" >> "{calls}"')
    result = store.shell(f'export _RP_LIB_MODE=1; source "{RP_SCRIPT}" || exit 1\n'
                         'process_single_report() { echo "PICKED=$(basename "$1")"; }\n'
                         '_mnr_startup_catchup')
    picked = [line for line in result.stdout.splitlines() if line.startswith("PICKED=")]
    assert picked == ["PICKED=five-minutes.md"], result.stdout + result.stderr
    stats = calls.read_text()
    assert "five-minutes.md" in stats
    assert "old-" not in stats


def test_failing_find_is_an_error_not_an_empty_directory(store: Store) -> None:
    (store.bin / "find").write_text("#!/bin/bash\nexit 1\n")
    (store.bin / "find").chmod(0o755)
    result = store.shell(f'export _RP_LIB_MODE=1; source "{RP_SCRIPT}" || exit 1\n_mnr_startup_catchup')
    assert "find failed for" in store.log_text() + result.stdout + result.stderr


def test_plist_gives_the_supervisor_30_seconds() -> None:
    assert plistlib.loads(PLIST.read_bytes())["ExitTimeOut"] == 30
