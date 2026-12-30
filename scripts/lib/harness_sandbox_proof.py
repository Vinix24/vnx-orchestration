#!/usr/bin/env python3
"""The review seat's proof record, ``<state_dir>/sandbox_proof.ndjson`` (ADR-100 A8.5).

Every writer goes through :func:`locked`. :func:`read_status` is the one validity reader.
A revoke or a ``fail`` result stays in force until an operator runs ``--reset``.
"""
from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from atomic_io import atomic_write_text

RECORD, LOCK = "sandbox_proof.ndjson", "sandbox_proof.lock"
PROBE_TIMEOUT_S = 600  # the probe's wall-clock limit: it holds the lock at most this long
START_TIMEOUT_S = 30  # the free start before it, also under the lock
REVOKE_LOCK_WAIT_S = START_TIMEOUT_S + PROBE_TIMEOUT_S + 60
VERDICTS = ("pass", "fail", "unknown")
CHANGED = {"claude_cli_version": "cli_version_changed", "platform": "platform_changed",
           "os_version": "os_version_changed", "boundary_digest": "boundary_digest_changed",
           "mechanism": "mechanism_changed"}
BLOCKS = ("proof_revoked", "proof_failed", "record_unreadable")
# How a cut line of a non-blocking event starts; the start alone proves nothing (_harmless_cut).
HARMLESS = ('{"event":"started"', '{"event":"result","verdict":"pass"',
            '{"event":"result","verdict":"unknown"', '{"event":"reset"')


class ProofRefused(RuntimeError):
    """A writer or the current-value read refused; the message starts with the condition."""


class Status(NamedTuple):
    condition: str  # "valid" is the only admitting value
    detail: str


def _pgid_ok(pgid: object) -> bool:
    return type(pgid) is int and pgid > 1


def _alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # vnx-silent-except: not provably dead counts as alive
        return True
    return True


def _read(state_dir: Path) -> tuple[bytes, list[dict], list[str]]:
    """``(raw bytes, good rows, bad lines)``; only an absent file is empty."""
    try:
        raw = (state_dir / RECORD).read_bytes()
    except FileNotFoundError:
        return b"", [], []
    rows, bad = [], []
    for line in raw.decode("utf-8", errors="replace").splitlines(keepends=True):
        try:
            row = json.loads(line) if line.endswith("\n") else None
        except ValueError:  # vnx-silent-except: kept in ``bad``, which refuses the record
            row = None
        ok = (isinstance(row, dict)
              and row.get("event") in ("started", "result", "revoked", "recovered", "reset")
              and isinstance(row.get("project_id"), str) and "\ufffd" not in line
              and (row["event"] not in ("started", "result")
                   or (isinstance(row.get("run_id"), str) and bool(row["run_id"])))
              and (row["event"] != "started" or _pgid_ok(row.get("child_pgid")))
              and (row["event"] != "result" or row.get("verdict") in VERDICTS)
              and (row["event"] != "recovered" or (isinstance(row.get("open_pgids"), list)
                                                   and all(map(_pgid_ok, row["open_pgids"])))))
        rows.append(row) if ok else bad.append(line)
    return raw, rows, bad


def _harmless_cut(line: str) -> bool:
    """True only for one non-blocking event, cut off. Any other torn line needs a reset."""
    if not (line.startswith(HARMLESS) and line.isascii() and line.isprintable()):
        return False  # a newline-terminated line was not cut off
    if line.count('"event"') != 1 or re.search("revoked|recovered|fail", line):
        return False
    # A glued record, even one cut after its first byte, starts as every written line does.
    if any('{"event"'.startswith(line[i:i + 8]) for i in range(1, len(line))):
        return False
    try:
        return json.JSONDecoder().raw_decode(line)[1] == len(line)  # nothing after the object
    except ValueError:  # vnx-silent-except: an unfinished object is the cut-off case
        return True


def _block(rows: list[dict]) -> Optional[str]:
    block = None
    for row in rows:
        if row["event"] == "revoked":
            block = "proof_revoked"
        elif row["event"] == "result" and row.get("verdict") == "fail":
            block = block or "proof_failed"
        elif row["event"] == "reset":
            block = None
        elif row["event"] == "recovered":
            carried = row.get("carried_block", "record_unreadable")
            block = carried if carried is None or carried in BLOCKS else "record_unreadable"
    return block


def _open_pgids(rows: list[dict]) -> list[int]:
    """Process groups of runs without a result, across resets and recoveries."""
    runs: dict[str, int] = {}
    carried: list[int] = []
    for row in rows:
        if row["event"] == "started":
            runs[row["run_id"]] = row["child_pgid"]
        elif row["event"] == "result":
            runs.pop(row["run_id"], None)
        elif row["event"] == "recovered":
            carried = row["open_pgids"]
    return [*carried, *runs.values()]


def current_values() -> dict:
    """What a proof must equal to be valid now; an unreadable value raises."""
    try:
        done = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=30)
        match = re.match(r"\d+\.\d+\.\d+\S*", done.stdout.strip())
        if done.returncode != 0 or not match:
            raise ValueError(f"exit {done.returncode}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ProofRefused(f"cli_version_unreadable: {exc}") from exc
    try:
        from provider_spawns.harness_config_dir import boundary_digest, seat_boundary_template
        template = seat_boundary_template()
        digest = boundary_digest(template)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProofRefused(f"proof_unknown: boundary digest unreadable: {exc}") from exc
    return {"claude_cli_version": match.group(0), "platform": sys.platform,
            "os_version": platform.mac_ver()[0] or platform.release(),
            "boundary_digest": digest, "mechanism": template["mechanism"]}


def read_status(state_dir: Path, project_id: str, current: Optional[dict] = None) -> Status:
    try:
        _, rows, bad = _read(Path(state_dir))
    except OSError as exc:
        return Status("record_unreadable", str(exc))
    if bad or any(row["project_id"] != project_id for row in rows):
        return Status("record_unreadable", "torn, malformed or foreign-project line")
    if block := _block(rows):
        return Status(block, "in force until an operator --reset")
    if any(_alive(pgid) for pgid in _open_pgids(rows)):
        return Status("run_in_progress", "a run without a result has a live process group")
    for index in range(len(rows) - 1, -1, -1):
        if rows[index]["event"] in ("reset", "recovered"):
            rows = rows[index + 1:]
            break
    if not rows:
        return Status("proof_missing", "no run on record")
    last = rows[-1]
    if last["event"] != "result":
        return Status("proof_started_last", "the last run has no result")
    started = next((r for r in rows[:-1]
                    if r["event"] == "started" and r["run_id"] == last["run_id"]), None)
    if started is None or last.get("verdict") != "pass":
        return Status("proof_unknown", f"verdict={last.get('verdict')!r}, started={started is not None}")
    try:
        current = current_values() if current is None else current
    except ProofRefused as exc:
        return Status(str(exc).split(":")[0], str(exc))
    for field, changed in CHANGED.items():
        for row in (started, last):
            value = row.get(field)
            if not isinstance(value, str) or not value:
                return Status("proof_unknown", f"{field} is missing or malformed")
            if value != current.get(field):
                return Status(changed, f"{field}: recorded {value!r}, now {current.get(field)!r}")
    return Status("valid", f"run {last['run_id']}")


def valid_run(state_dir: Path, project_id: str) -> tuple[Status, Optional[dict]]:
    """:func:`read_status` and the steps of the run it admits; None without a valid run or readable steps."""
    status = read_status(state_dir, project_id)
    if status.condition != "valid":
        return status, None
    try:
        _, rows, _ = _read(Path(state_dir))
    except OSError:  # vnx-silent-except: None is the visible failure, the caller reads it as unreadable
        return status, None
    steps = next((r.get("steps") for r in rows
                  if r["event"] == "result" and f"run {r['run_id']}" == status.detail), None)
    return status, steps if isinstance(steps, dict) and steps else None


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _line(event: str, project_id: str, **fields: object) -> str:
    row = {"event": event, **fields, "project_id": project_id,
           "ts": datetime.now(timezone.utc).isoformat()}
    return json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n"


class _Writer:
    """The record's writer; exists only while :func:`locked` holds the lock."""

    def __init__(self, state_dir: Path, project_id: str) -> None:
        self.dir, self.project_id = state_dir, project_id
        self._open: dict[str, dict] = {}

    def append(self, event: str, **fields: object) -> None:
        data = memoryview(_line(event, self.project_id, **fields).encode("utf-8"))
        fd = os.open(self.dir / RECORD, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            while data:
                data = data[os.write(fd, data):]
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_dir(self.dir)

    def recover(self) -> None:
        """Quarantine a torn file. A hard link plus a replace: the record is never absent."""
        raw, rows, bad = _read(self.dir)
        if any(row["project_id"] != self.project_id for row in rows):
            raise ProofRefused(f"project_mismatch: {self.dir / RECORD} is not {self.project_id}'s")
        if not bad:
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        kept = self.dir / f"sandbox_proof.{stamp}.quarantine.ndjson"
        os.link(self.dir / RECORD, kept)
        _fsync_dir(self.dir)
        lost = not all(map(_harmless_cut, bad))
        atomic_write_text(self.dir / RECORD, _line(
            "recovered", self.project_id, quarantine_file=kept.name,
            sha256=hashlib.sha256(raw).hexdigest(), line_count=len(raw.splitlines()),
            carried_block=_block(rows) or ("record_unreadable" if lost else None),
            open_pgids=_open_pgids(rows)))
        _fsync_dir(self.dir)

    def started(self, run_id: str, child_pgid: int, values: dict, *, bound_usd: float,
                release: Callable[[], object]) -> None:
        """Record the run, then ``release`` the child, which the caller spawned held (unspending)."""
        _, rows, _ = _read(self.dir)
        if block := _block(rows):
            raise ProofRefused(f"{block}: run --reset before a new probe run")
        if any(_alive(pgid) for pgid in _open_pgids(rows)):
            raise ProofRefused("run_in_progress: an earlier run's process group is alive")
        if not run_id or any(row.get("run_id") == run_id for row in rows):
            raise ProofRefused(f"invalid_run: run_id {run_id!r} is empty or already used")
        if not _pgid_ok(child_pgid) or not all(isinstance(values.get(f), str) and values[f] for f in CHANGED):
            raise ProofRefused("invalid_run: child_pgid or a current value is missing or malformed")
        recorded = {field: values[field] for field in CHANGED}
        self.append("started", run_id=run_id, child_pgid=child_pgid, bound_usd=bound_usd, **recorded)
        self._open[run_id] = recorded
        release()

    def result(self, run_id: str, verdict: str, *, steps: dict, cost_usd: Optional[float],
               child_end: Optional[str] = None) -> None:
        if run_id not in self._open or verdict not in VERDICTS:
            raise ProofRefused(f"invalid_result: run_id={run_id!r} verdict={verdict!r}")
        self.append("result", verdict=verdict, run_id=run_id, steps=steps, cost_usd=cost_usd,
                    **({} if child_end is None else {"child_end": child_end}), **self._open.pop(run_id))


@contextmanager
def locked(state_dir: Path, project_id: str, wait_s: float = 0.0):
    """Hold ``sandbox_proof.lock`` (the probe: for its whole run); ``TimeoutError`` after ``wait_s``."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / LOCK).open("a") as handle:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{LOCK} is held") from None
                time.sleep(0.1)
        writer = _Writer(state_dir, project_id)
        writer.recover()
        yield writer


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Revoke or reset the review seat's proof (operator).")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--revoke", action="store_const", dest="event", const="revoked")
    action.add_argument("--reset", action="store_const", dest="event", const="reset")
    parser.add_argument("--reason", required=True)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--project-id")
    args = parser.parse_args(argv)
    verb = "revoke" if args.event == "revoked" else "reset"
    try:
        from project_root import resolve_project_id
        from vnx_paths import resolve_state_dir
        state_dir = args.state_dir or resolve_state_dir()
        with locked(state_dir, args.project_id or resolve_project_id(), REVOKE_LOCK_WAIT_S) as writer:
            writer.append(args.event, reason=args.reason, actor=getpass.getuser())
    except TimeoutError:
        print(f"{verb}_lock_timeout: nothing written", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"{verb}_failed: {exc}", file=sys.stderr)
        return 2
    print(f"{args.event}: {state_dir / RECORD}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
