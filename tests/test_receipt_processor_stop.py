"""RP-1 (OI-3424): the real receipt processor stops on a signal, keeps its lock
file, writes its heartbeat before the startup scan and scans without a process
per old report. Every run uses a temporary store and its own HOME.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
import warnings
from contextlib import nullcontext
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
RP_SCRIPT = SCRIPTS / "receipt_processor.sh"
PLIST = SCRIPTS / "launchd" / "com.vnx.receipt-processor.plist"
PROC = Path("/proc")
SIGNAL_MASKS = ("SigPnd", "ShdPnd", "SigBlk", "SigIgn", "SigCgt")
# OI-3608: a signal that arrives while bash 5 parses a "$(...)" is lost; this line is the proof.
TRAP_PARSE_ERROR = re.compile(
    r"^[^\n]*: (?:interrupt )?trap: line \d+: unexpected EOF while looking for matching `\)'$", re.MULTILINE)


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


def _tail(path: Path) -> str:
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError as exc:
        return f"cannot be read: {exc}"
    return "\n".join(lines[-40:]) or "(empty)"


def _group(pgid: int) -> tuple[str, list[int]]:
    """The processes of group ``pgid`` as ``ps`` shows them, and their pids."""
    try:
        ps = subprocess.run(["ps", "-A", "-ww", "-o", "pgid=,pid=,ppid=,state=,etime=,command="],
                            capture_output=True, text=True, errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"cannot be read: {exc}", []
    if ps.returncode != 0:
        return f"cannot be read: ps ended with {ps.returncode}: {ps.stderr.strip()}", []
    rows = [line.split(None, 1)[1] for line in ps.stdout.splitlines() if line.split()[:1] == [str(pgid)]]
    if not rows:
        return "ps lists no process in this group", []
    return "\n".join(["pid ppid state elapsed command", *rows]), [int(row.split()[0]) for row in rows]


def _signal_masks(pid: int) -> str:
    try:
        status = (PROC / str(pid) / "status").read_text(errors="replace")
    except OSError as exc:
        return f"cannot be read: {exc}"
    found = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    return "\n".join(f"{key}: {found.get(key, 'not in status').strip()}" for key in SIGNAL_MASKS)


def _stop_evidence(store: Store, proc: subprocess.Popen, sig: int, code: int, got: int | None) -> str:
    group, pids = _group(proc.pid)  # start_new_session: the group id is the pid
    parts = [
        f"signal: {signal.Signals(sig).name}",
        f"expected code: {code}",
        f"got: {'still running' if got is None else got}",
        f"--- process group {proc.pid} ---\n{group}",
    ]
    if sys.platform.startswith("linux"):
        parts += [f"--- signal masks of pid {pid} ---\n{_signal_masks(pid)}" for pid in pids]
    parts += [f"--- last 40 lines of {name}: {path} ---\n{_tail(path)}"
              for name, path in (("processor log", store.log), ("output file", proc.out))]
    return "\n".join(["the receipt processor did not stop as expected", *parts])


def _lost_signal(output: Path) -> bool:
    try:
        text = output.read_text(errors="replace")
    except OSError:  # vnx-silent-except: no evidence means no second signal, so the stop stays red
        return False
    return TRAP_PARSE_ERROR.search(text) is not None


def _exit_code(proc: subprocess.Popen, limit: float, give_up=lambda: False) -> int | None:
    """The exit code, or None when the process still runs at the limit or ``give_up`` says so."""
    deadline = time.monotonic() + limit
    while True:
        try:
            return proc.wait(timeout=0.05)
        except subprocess.TimeoutExpired:
            if give_up() or time.monotonic() >= deadline:
                return None


def _stop(store: Store, proc: subprocess.Popen, sig: int, code: int, limit: float = 15) -> None:
    proc.send_signal(sig)
    got = _exit_code(proc, limit, give_up=lambda: _lost_signal(proc.out))
    if got is None and _lost_signal(proc.out):
        print(f"bash lost {signal.Signals(sig).name} in a trap parse error (OI-3608); sending it once more")
        proc.send_signal(sig)
        got = _exit_code(proc, limit)
    elif got is None and sig == signal.SIGINT and store.log.exists() and "Shutting down" not in store.log_text():
        warnings.warn("bash dropped SIGINT without a trace (OI-3461); sending it once more")
        proc.send_signal(sig)
        got = _exit_code(proc, limit)
    assert got == code, _stop_evidence(store, proc, sig, code, got)
    assert store.log_text().count("Shutting down") == 1


LOST_LINE = "scripts/receipt_processor.sh: {}: line 2: unexpected EOF while looking for matching `)'"
# Ignores the first signal argv[5] and writes argv[3]; argv[4] says whether the second one stops it.
DEAF_ONCE = r"""
import signal, sys, time
log, ready, line, second, sig = sys.argv[1:]
seen = []
def handle(*_):
    seen.append(1)
    if len(seen) == 1:
        print(line, flush=True)
    elif second == "stops":
        with open(log, "a") as fh:
            fh.write("Shutting down\n")
        sys.exit(128 + int(sig))
signal.signal(int(sig), handle)
open(ready, "w").close()
while True:
    time.sleep(0.05)
"""


def _deaf_once(
    store: Store, line: str, second: str, sig: int = signal.SIGTERM
) -> tuple[subprocess.Popen, list[int]]:
    ready, out = store.root / "ready", store.root / "deaf.out"
    with out.open("w") as fh:
        proc = subprocess.Popen([sys.executable, "-c", DEAF_ONCE, str(store.log), str(ready), line, second, str(int(sig))],
                                stdout=fh, start_new_session=True)
    proc.out = out
    store.procs.append(proc)
    _wait(ready.exists, "the stand-in")
    sent, send = [], proc.send_signal
    proc.send_signal = lambda sig: (sent.append(sig), send(sig))
    return proc, sent


@pytest.mark.parametrize("trap", ["trap", "interrupt trap"])
def test_a_signal_lost_in_a_parse_error_is_sent_once_more(store: Store, trap: str, capsys) -> None:
    proc, sent = _deaf_once(store, LOST_LINE.format(trap), "stops")
    _stop(store, proc, signal.SIGTERM, 143)
    assert sent == [signal.SIGTERM] * 2
    assert "sending it once more" in capsys.readouterr().out


@pytest.mark.parametrize("line,second,signals", [
    ("", "stops", 1),
    ("unexpected EOF while looking for matching `)'", "stops", 1),
    (LOST_LINE.format("exit trap"), "stops", 1),
    (LOST_LINE.format("trap") + " and more", "stops", 1),
    (LOST_LINE.format("trap").replace("`)'", "`\"'"), "stops", 1),
    (LOST_LINE.format("trap"), "ignores", 2),
], ids=["no-line", "no-trap", "other-trap", "longer-line", "other-character", "deaf-twice"])
def test_a_stop_without_that_proof_or_after_two_signals_is_red(
    store: Store, line: str, second: str, signals: int
) -> None:
    proc, sent = _deaf_once(store, line, second)
    with pytest.raises(AssertionError, match="got: still running"):
        _stop(store, proc, signal.SIGTERM, 143, limit=5)
    assert sent == [signal.SIGTERM] * signals


def test_a_sigint_dropped_without_a_trace_is_sent_once_more(store: Store) -> None:
    store.log.write_text("polling\n")
    proc, sent = _deaf_once(store, "", "stops", signal.SIGINT)
    with pytest.warns(UserWarning, match="OI-3461"):
        _stop(store, proc, signal.SIGINT, 130, limit=2)
    assert sent == [signal.SIGINT] * 2


def test_a_second_dropped_sigint_is_red(store: Store) -> None:
    store.log.write_text("polling\n")
    proc, sent = _deaf_once(store, "", "ignores", signal.SIGINT)
    with pytest.warns(UserWarning, match="OI-3461"), pytest.raises(AssertionError, match="got: still running"):
        _stop(store, proc, signal.SIGINT, 130, limit=2)
    assert sent == [signal.SIGINT] * 2


@pytest.mark.parametrize("log", ["Shutting down\n", None], ids=["cleanup-started", "no-log"])
def test_a_sigint_without_proof_of_a_drop_is_not_sent_again(store: Store, log: str | None) -> None:
    if log is not None:
        store.log.write_text(log)
    proc, sent = _deaf_once(store, "", "ignores", signal.SIGINT)
    with pytest.raises(AssertionError, match="got: still running"):
        _stop(store, proc, signal.SIGINT, 130, limit=2)
    assert sent == [signal.SIGINT]


def test_an_output_file_that_cannot_be_read_is_no_proof(tmp_path: Path) -> None:
    assert not _lost_signal(tmp_path / "absent")
    assert not _lost_signal(tmp_path)


def _stand_in(store: Store, trap: str) -> subprocess.Popen:
    """A shell in its own group that handles a signal as ``trap`` says."""
    ready = store.root / "ready"
    store.log.write_text("".join(f"log line {i:02d}\n" for i in range(50)))
    out = store.root / "stand-in.out"
    with out.open("w") as fh:
        proc = subprocess.Popen(["bash", "-c", f'{trap}; echo stand-in output; : > "{ready}"\n'
                                 'while :; do sleep 0.2; done'], stdout=fh, start_new_session=True,
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    proc.out = out
    store.procs.append(proc)
    _wait(ready.exists, "the stand-in")
    return proc


@pytest.mark.parametrize("trap,sig,code,got", [
    ("trap '' INT", signal.SIGINT, 130, "still running"),
    ("trap 'exit 7' TERM", signal.SIGTERM, 143, "7"),
], ids=["ignored", "wrong-code"])
def test_a_failed_stop_shows_its_evidence(store: Store, trap: str, sig: int, code: int, got: str) -> None:
    proc = _stand_in(store, trap)
    dropped = pytest.warns(UserWarning, match="OI-3461") if sig == signal.SIGINT else nullcontext()
    with dropped, pytest.raises(AssertionError) as failure:
        _stop(store, proc, sig, code, limit=2)
    message = str(failure.value).replace("\n  ", "\n")  # pytest indents an assert message
    assert f"signal: {signal.Signals(sig).name}\nexpected code: {code}\ngot: {got}\n" in message
    assert f"--- process group {proc.pid} ---" in message
    assert "log line 10\n" in message and "log line 49" in message and "log line 09" not in message
    assert f"output file: {proc.out} ---\nstand-in output" in message
    if got != "still running":
        assert "ps lists no process in this group" in message or "cannot be read: " in message
        return
    try:
        subprocess.run(["ps"], capture_output=True, timeout=10)
    except PermissionError:  # a macOS sandbox refuses ps; CI on Linux runs the branch below
        assert "cannot be read: [Errno 1]" in message
    else:
        assert "pid ppid state elapsed command" in message and "while :; do sleep 0.2" in message
        if sys.platform.startswith("linux"):
            assert all(f"{key}: " in message for key in SIGNAL_MASKS)


def test_the_group_listing_holds_only_the_exact_group(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    (store.bin / "ps").write_text("#!/bin/bash\necho ' 12 12 1 S 00:01 bash mine'\necho '123 123 1 S 00:01 bash other'\n")
    (store.bin / "ps").chmod(0o755)
    monkeypatch.setenv("PATH", store.env["PATH"])
    assert _group(12) == ("pid ppid state elapsed command\n12 1 S 00:01 bash mine", [12])
    assert _group(1) == ("ps lists no process in this group", [])


def test_evidence_that_cannot_be_read_says_so(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _stand_in(store, "trap '' INT")
    store.log.unlink()
    (store.bin / "ps").write_text("#!/bin/bash\necho no-ps >&2\nexit 3\n")
    (store.bin / "ps").chmod(0o755)
    monkeypatch.setenv("PATH", store.env["PATH"])
    message = _stop_evidence(store, proc, signal.SIGINT, 130, None)
    assert "cannot be read: ps ended with 3: no-ps" in message
    assert "processor log" in message and "No such file or directory" in message
    monkeypatch.setattr(sys.modules[__name__], "PROC", store.root / "proc")
    assert _signal_masks(1).startswith("cannot be read: ")
    (store.root / "proc" / "1").mkdir(parents=True)
    (store.root / "proc" / "1" / "status").write_text("SigIgn:\t0000000000000002\ngarbage\n")
    assert "SigIgn: 0000000000000002\n" in _signal_masks(1)
    assert "SigCgt: not in status" in _signal_masks(1)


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


# OI-3550: a heredoc opened inside "$( ... )" or "<( ... )" on one command line.
HEREDOC_IN_SUBSTITUTION = re.compile(r"(?:\$\((?!\()|[<>]\().*(?<!<)<<-?(?!<)\s*\\?['\"]?[A-Za-z_]")


def _heredocs_in_substitutions(path: Path) -> list[str]:
    joined = path.read_text().replace("\\\n", " ")
    return [line.strip() for line in joined.splitlines()
            if not line.lstrip().startswith("#") and HEREDOC_IN_SUBSTITUTION.search(line)]


def test_the_poll_scan_has_no_heredoc_inside_a_substitution() -> None:
    """A TERM trap that ran while such a poll was parsed ended with 1, not 143.

    The shape is pinned, not the race: bash 3.2 does not show it. rp_logging.sh is
    left out, its log_structured_failure is not part of the scan and was not seen to fail.
    """
    files = [RP_SCRIPT, *sorted((SCRIPTS / "lib" / "receipt_processor").glob("*.sh"))]
    found = {f.name: _heredocs_in_substitutions(f) for f in files if f.name != "rp_logging.sh"}
    assert len(found) > 5
    assert {name: lines for name, lines in found.items() if lines} == {}


# The program that stood in rp_dedup.sh before OI-3550, kept as the reference.
OLD_SCAN_PROGRAM = r'''
import os, stat, sys

cutoff = int(sys.argv[1])
skipped = 0
for directory in sys.argv[2:]:
    try:
        try:
            entries = os.scandir(directory)
        except FileNotFoundError:
            continue  # An absent directory contributes no files, like the old glob.
        with entries:
            by_name = {e.name: e for e in entries}
            entries = [by_name[name] for name in sorted(by_name)]
    except OSError as exc:
        print(f"D{type(exc).__name__}:{os.fsencode(directory).hex()} {directory!r}: {type(exc).__name__}", end="\0", flush=True)
        continue
    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".md"):
            continue
        try:
            info = entry.stat()
        except OSError as exc:
            print(f"E{type(exc).__name__}:{os.fsencode(entry.path).hex()} {entry.path!r}: {type(exc).__name__}", end="\0", flush=True)
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_mtime_ns < cutoff * 1_000_000_000:
            skipped += 1
        else:
            sys.stdout.buffer.write(b"F" + os.fsencode(entry.path) + b"\0")
sys.stdout.buffer.write(b"C" + str(skipped).encode("ascii") + b"\0")
'''


def test_the_scan_file_prints_the_records_of_the_old_program(store: Store) -> None:
    normal = store.report("normal.md", 60)
    newline = store.report("two\nlines.md", 60)
    store.report("too-old.md", 7200)
    store.report(".hidden.md", 60)
    (store.reports / "loop.md").symlink_to("loop.md")  # an entry that cannot be read
    unreadable = store.root / "not-a-folder"  # a listing that fails, also for root
    unreadable.write_text("x")
    args = [str(int(time.time()) - 3600), str(unreadable), str(store.root / "absent"), str(store.reports)]

    def records(*program: str, stdin: str | None = None) -> bytes:
        return subprocess.run([sys.executable, *program, *args], input=stdin and stdin.encode(),
                              capture_output=True, check=True, timeout=60).stdout

    new = records(str(SCRIPTS / "lib" / "rp_scan_reports.py"))
    assert new == records("-", stdin=OLD_SCAN_PROGRAM)
    got = new.split(b"\0")
    assert [r[:1] for r in got] == [b"D", b"E", b"F", b"F", b"C", b""]
    assert got[2:5] == [b"F" + os.fsencode(normal), b"F" + os.fsencode(newline), b"C1"]


def test_a_scan_file_that_cannot_run_is_an_error_not_an_empty_scan(store: Store) -> None:
    result = store.shell(f'export _RP_LIB_MODE=1; source "{RP_SCRIPT}" || exit 9\n'
                         f'_SPR_SCAN_SCRIPT="{store.root / "absent.py"}"\n_spr_collect_poll_candidates')
    assert result.returncode == 1, result.stderr
    assert "incomplete directory scan" in store.log_text()
