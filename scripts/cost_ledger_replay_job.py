#!/usr/bin/env python3
"""cost_ledger_replay_job.py — the launchd host of the cost ledger's spool replay (ADR-043 §6, amendment C1).

Track ``tmux-laag-opruimen``, C1. ``com.vnx.cost-ledger-replay.<project_id>``
starts this script through ``scripts/launchd/vnx_pinned_launcher.sh``, one job
per project. It replaced the dispatcher prelude's tick
(``_maybe_cost_ledger_replay``) as the host: that tick ran only inside the
dispatcher loop, and the loop has not run since 2026-06-27.

One start is one bounded replay: ``scripts/cost_ledger_replay.py`` as a child
process, SIGKILLed after a hard timeout of 20 seconds
(``VNX_COST_LEDGER_TICK_TIMEOUT_SEC`` may only lower it, to 1). The replay
bounds itself to 10 seconds, so the kill is the backstop for a replay that
hangs. launchd's ``StartInterval`` is the throttle, so this script keeps no
threshold file. The child's output is passed on to this script's own stdout
and stderr, which the plist sends to ``/tmp/vnx-cost-ledger-replay-<id>.{log,err}``.

A replay that fails is never silent (OI-3135). The child writes the
``cost-ledger`` beacon itself after a replay that ran to its end. A replay
that was killed, crashed, could not be started or exited non-zero leaves the
beacon as it was, so this script then writes it: ``fail`` for a kill, a crash,
a start failure and exit 1, ``stale`` (the probe framework's degraded) for
exit 3 (``lock_busy``: a held lock, the next start tries again). The details
carry ``state``, ``exit_code`` and ``reason``. The next replay that ends with
exit 0 writes the beacon again from the spool (a beacon that is not ``ok`` is
always rewritten, ``cost_ledger.report_spool_health``), so the failure clears
only on a replay that succeeded. A beacon that cannot be written is printed on
stderr and the exit code stays the child's, so ``launchctl list`` still shows
the failure.

Exit codes: the child's exit code (0, 1 or 3, see ``cost_ledger_replay.py``);
137 when it was killed after the timeout; 1 when the store cannot be resolved
(no beacon can be written then: the message is on stderr and the exit code is
what ``launchctl list`` shows) or the child could not be started.

Usage:
  python3 scripts/cost_ledger_replay_job.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
for _p in (str(SCRIPT_DIR / "lib"), str(SCRIPT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

REPLAY_SCRIPT = SCRIPT_DIR / "cost_ledger_replay.py"
TIMEOUT_ENV = "VNX_COST_LEDGER_TICK_TIMEOUT_SEC"
HARD_TIMEOUT_SECONDS = 20
EXIT_FAILED = 1
EXIT_LOCK_BUSY = 3
EXIT_KILLED = 137
# How long the beacon write may wait on the beacon's own lock.
BEACON_LOCK_WAIT_SECONDS = 5.0
# The last lines of the child's output carried in the beacon's reason.
OUTPUT_TAIL_LINES = 3


def hard_timeout(environ: Optional[Dict[str, str]] = None) -> int:
    """20 seconds, or a lower ``VNX_COST_LEDGER_TICK_TIMEOUT_SEC`` (1-20); a higher or malformed value gives 20."""
    raw = (os.environ if environ is None else environ).get(TIMEOUT_ENV, "")
    if raw.isdigit() and 1 <= int(raw) <= HARD_TIMEOUT_SECONDS:
        return int(raw)
    return HARD_TIMEOUT_SECONDS


def _tail(*outputs: str) -> str:
    """The last few non-empty lines of the child's output, joined with `` | ``."""
    lines: List[str] = []
    for text in outputs:
        lines.extend(line.strip() for line in (text or "").splitlines() if line.strip())
    return " | ".join(lines[-OUTPUT_TAIL_LINES:])


def run_replay(limit: int) -> Tuple[int, str]:
    """Run the replay as a child, killed after ``limit`` seconds; ``(exit code, why it failed or "")``.

    The child's stdout and stderr are passed on to this process's own.
    """
    try:
        child = subprocess.Popen(
            [sys.executable, str(REPLAY_SCRIPT)], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
    except OSError as exc:
        return EXIT_FAILED, f"the replay could not be started: {exc}"
    killed = False
    try:
        out, err = child.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        child.kill()
        out, err = child.communicate()
        killed = True
    sys.stdout.write(out or "")
    sys.stderr.write(err or "")
    tail = _tail(err, out)  # the replay's own summary line (stdout) last: it names why it stopped
    if killed:
        return EXIT_KILLED, f"the replay was killed after its hard timeout of {limit}s" + (f": {tail}" if tail else "")
    code = child.returncode
    if code == 0:
        return 0, ""
    if code < 0:
        return EXIT_FAILED, f"the replay died on signal {-code}" + (f": {tail}" if tail else "")
    meaning = {EXIT_FAILED: "unreadable spool, write failure or mismatch", EXIT_LOCK_BUSY: "lock busy"}.get(
        code, "unexpected exit")
    return code, f"the replay exited {code} ({meaning})" + (f": {tail}" if tail else "")


def write_failure_beacon(ledger: Path, exit_code: int, reason: str) -> None:
    """The ``cost-ledger`` beacon for a replay that did not end with exit 0; raises ``OSError`` when not written."""
    import cost_ledger
    from health_beacon import HealthBeacon

    status = "stale" if exit_code == EXIT_LOCK_BUSY else "fail"
    details = {"state": "degraded" if status == "stale" else "failed", "exit_code": exit_code, "reason": reason}
    beacon = HealthBeacon(ledger.parent.parent, cost_ledger.BEACON_COMPONENT, expected_interval_seconds=None)
    beacon.heartbeat_strict(status=status, details=details,
                            lock_deadline=time.monotonic() + BEACON_LOCK_WAIT_SECONDS)


def main(argv: Optional[List[str]] = None) -> int:
    if argv:
        print(f"cost_ledger_replay_job: takes no arguments, got {' '.join(argv)}", file=sys.stderr)
        return 2
    from cost_ledger_replay import _ledger_path

    try:
        ledger = _ledger_path()
    except (OSError, ValueError) as exc:
        print(f"cost_ledger_replay_job: the store cannot be resolved, no replay and no beacon: {exc}",
              file=sys.stderr)
        return EXIT_FAILED
    code, reason = run_replay(hard_timeout())
    if code == 0:
        return 0
    print(f"cost_ledger_replay_job: {reason}", file=sys.stderr)
    try:
        write_failure_beacon(ledger, code, reason)
    except OSError as exc:
        print(f"cost_ledger_replay_job: the cost-ledger beacon could not be written: {exc}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
