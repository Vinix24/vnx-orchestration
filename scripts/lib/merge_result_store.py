"""Evidence store of the merge-result runs (ADR-109 decisions 1-3, ADR-005, ADR-007).

The table is made here (CREATE TABLE IF NOT EXISTS), not by a numbered schema file as decision 2 says.

The table decides; merge_result_runs.ndjson tells the history. A change of state appends its line
and then changes the row in one write transaction. A process that dies in between leaves a line
without its row change; ``recover`` ends that run later with its own line. A heartbeat gets no line.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator, NamedTuple, Optional

import secret_patterns
from coordination_db import db_path_from_state_dir, get_connection
from state_writer import append_locked

LEDGER = "merge_result_runs.ndjson"
_OPEN = ("pending", "running")
_OUTCOMES = ("pass", "fail", "timeout", "cancelled", "runner_error", "merge_conflict", "superseded")
_DIGEST_FIELDS = ("project_id", "run_id", "pr_number", "head_sha", "base_sha", "result_tree",
                  "attempt", "state", "reason", "command_digest", "finished_at")
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_SCHEMA = f"""CREATE TABLE IF NOT EXISTS merge_result_runs (
    project_id TEXT NOT NULL, run_id TEXT NOT NULL, pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL, base_sha TEXT NOT NULL, result_tree TEXT, attempt INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN {_OPEN + _OUTCOMES}), reason TEXT, claim_id TEXT,
    runner_pid INTEGER, runner_host TEXT, heartbeat_at TEXT, created_at TEXT NOT NULL,
    started_at TEXT, finished_at TEXT, command_digest TEXT, record_digest TEXT,
    PRIMARY KEY (project_id, run_id),
    UNIQUE (project_id, pr_number, head_sha, base_sha, attempt))"""


class StoreUnreadable(RuntimeError):
    """The store is there and cannot be read."""


class Evidence(NamedTuple):
    state: str  # "pass", another state of the table, or "unreadable"
    run_id: Optional[str] = None
    result_tree: Optional[str] = None
    reason: Optional[str] = None


def _digest(row) -> str:
    text = json.dumps({k: row[k] for k in sorted(_DIGEST_FIELDS)}, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _filled(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_sha(value) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _clean_reason(reason) -> str:
    if not _filled(reason):
        raise ValueError("a reason is required")
    try:
        return secret_patterns.mask(reason)[:500]
    except Exception:  # vnx-silent-except: the reason stays visible as withheld, never unmasked
        return "reason withheld: masking failed"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # vnx-silent-except: the pid belongs to somebody else, so it lives
        return True
    return True


def _judge(rows: list) -> Evidence:
    """Read the rows of one exact pair, newest attempt first."""
    if not rows:
        return Evidence("unreadable", reason="no run for this pair")
    if any(type(r["attempt"]) is not int or r["attempt"] < 1 for r in rows):
        return Evidence("unreadable", reason="damaged attempt")
    row = rows[0]
    state, run_id = row["state"], row["run_id"]
    if state not in _OPEN + _OUTCOMES or not _filled(run_id):
        return Evidence("unreadable", reason="unknown state or empty run_id")
    if state in _OPEN:
        return Evidence(state, run_id, reason="run not finished")
    required = ("finished_at", "record_digest")
    required += ("result_tree", "command_digest") if state == "pass" else ("reason",)
    missing = [k for k in required if not _filled(row[k])]
    if missing or row["record_digest"] != _digest(row):
        return Evidence("unreadable", run_id, reason=f"damaged row: {missing or 'record_digest'}")
    return Evidence(state, run_id, row["result_tree"], row["reason"])


class MergeResultStore:
    def __init__(self, state_dir: Path, project_id: str, clock: Callable[[], datetime],
                 stale_after: timedelta, pid: int, host: str,
                 pid_alive: Callable[[int], bool] = _pid_alive) -> None:
        self.state_dir, self.project_id, self.clock = Path(state_dir), project_id, clock
        self.stale_after, self.pid, self.host, self.pid_alive = stale_after, pid, host, pid_alive

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with get_connection(self.state_dir) as conn:
            conn.isolation_level = None
            conn.execute(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()  # not reached on an error: closing the connection rolls back

    def _now(self) -> str:
        return self.clock().isoformat()

    def create(self, pr_number: int, head_sha: str, base_sha: str) -> str:
        if not (_filled(self.project_id) and type(pr_number) is int and pr_number > 0
                and _is_sha(head_sha) and _is_sha(base_sha)):
            raise ValueError("invalid project_id, pr_number, head_sha or base_sha")
        with self._write() as conn:
            highest = conn.execute(
                "SELECT MAX(attempt) FROM merge_result_runs WHERE project_id=? AND pr_number=?"
                " AND head_sha=? AND base_sha=?",
                (self.project_id, pr_number, head_sha, base_sha)).fetchone()[0]
            now = self._now()
            row = dict(project_id=self.project_id, run_id=uuid.uuid4().hex, pr_number=pr_number,
                       head_sha=head_sha, base_sha=base_sha, attempt=(highest or 0) + 1,
                       state="pending", runner_pid=self.pid, runner_host=self.host,
                       heartbeat_at=now, created_at=now)
            append_locked(self.state_dir / LEDGER, row)
            conn.execute(f"INSERT INTO merge_result_runs ({','.join(row)})"
                         f" VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        return row["run_id"]

    def _change(self, run_id: str, decide: Callable[[dict], Optional[dict]]) -> bool:
        """Ledger line first, then the row; ``decide`` returns None for a change not allowed."""
        with self._write() as conn:
            found = conn.execute("SELECT * FROM merge_result_runs WHERE project_id=? AND run_id=?",
                                 (self.project_id, run_id)).fetchone()
            changes = decide(dict(found)) if found else None
            if changes is None:
                return False
            row = {**dict(found), **changes}
            if row["state"] in _OUTCOMES:
                row["finished_at"] = changes["finished_at"] = self._now()
                changes["record_digest"] = row["record_digest"] = _digest(row)
            append_locked(self.state_dir / LEDGER,
                          {k: v for k, v in row.items() if k != "claim_id"})
            # state and claim_id are those just read: for finish, the one statement of decision 2.
            sql = (f"UPDATE merge_result_runs SET {','.join(f'{k}=?' for k in changes)}"
                   " WHERE project_id=? AND run_id=? AND state=? AND claim_id IS ?")
            args = (*changes.values(), self.project_id, run_id, found["state"], found["claim_id"])
            return conn.execute(sql, args).rowcount == 1

    def claim(self, run_id: str) -> Optional[str]:
        claim_id, now = uuid.uuid4().hex, self._now()
        won = self._change(run_id, lambda row: dict(
            state="running", claim_id=claim_id, started_at=now, heartbeat_at=now,
            runner_pid=self.pid, runner_host=self.host) if row["state"] == "pending" else None)
        return claim_id if won else None

    def heartbeat(self, run_id: str, claim_id: str) -> bool:
        with self._write() as conn:
            return conn.execute(
                "UPDATE merge_result_runs SET heartbeat_at=? WHERE project_id=? AND run_id=?"
                " AND state='running' AND claim_id=?",
                (self._now(), self.project_id, run_id, claim_id)).rowcount == 1

    def finish(self, run_id: str, claim_id: str, state: str, *, reason: Optional[str] = None,
               result_tree: Optional[str] = None, command_digest: Optional[str] = None,
               live_head: Optional[str] = None) -> bool:
        """True when an outcome was written; a ``pass`` on a moved head writes ``superseded``."""
        if state not in _OUTCOMES:
            raise ValueError(f"not an outcome: {state!r}")
        if state != "pass":
            reason = _clean_reason(reason)
        elif not (_is_sha(result_tree) and _filled(command_digest) and _is_sha(live_head)):
            raise ValueError("pass needs result_tree, command_digest and live_head")
        else:
            reason = None

        def decide(row: dict) -> Optional[dict]:
            if row["state"] != "running" or not claim_id or row["claim_id"] != claim_id:
                return None
            changes = dict(state=state, reason=reason, result_tree=result_tree,
                           command_digest=command_digest)
            if state == "pass" and live_head != row["head_sha"]:
                changes.update(state="superseded", reason="pr head moved")
            return changes

        return self._change(run_id, decide)

    def cancel(self, run_id: str, reason: str) -> bool:
        reason = _clean_reason(reason)
        return self._change(run_id, lambda row: dict(state="cancelled", reason=reason)
                            if row["state"] in _OPEN else None)

    def _interrupted(self, row: dict) -> bool:
        if row["state"] not in _OPEN:
            return False
        try:
            age = self.clock() - datetime.fromisoformat(row["heartbeat_at"])
        except (TypeError, ValueError):  # vnx-silent-except: unreadable counts as too old
            return True
        if abs(age) > self.stale_after:
            return True
        pid = row["runner_pid"]
        return (row["runner_host"] == self.host and type(pid) is int and pid > 0
                and not self.pid_alive(pid))

    def recover(self) -> list:
        """End the interrupted runs of this project; returns their run ids."""
        with self._write() as conn:
            ids = [r[0] for r in conn.execute(
                "SELECT run_id FROM merge_result_runs WHERE project_id=? AND state IN (?,?)",
                (self.project_id, *_OPEN))]
        return [run_id for run_id in ids if self._change(
            run_id, lambda row: dict(state="runner_error", reason="interrupted")
            if self._interrupted(row) else None)]

    def evidence(self, pr_number: int, head_sha: str, base_sha: str) -> Evidence:
        """Read-only answer for one exact pair; never raises for a damaged store."""
        return self._read("pr_number=? AND head_sha=? AND base_sha=?", pr_number, head_sha, base_sha)

    def run(self, run_id: str) -> Evidence:
        """The same read-only answer for one run."""
        return self._read("run_id=?", run_id)

    def runs(self, pr_number: int, limit: int = 10) -> list:
        """Newest runs of one PR, read-only, no claim id. No store: []. Damaged store: StoreUnreadable; damaged row: unreadable."""
        return self._rows("pr_number=?", pr_number, limit)

    def find(self, run_id: str) -> Optional[dict]:
        """One run of this project, read as ``runs`` reads; None when there is none."""
        return next(iter(self._rows("run_id=?", run_id, 1)), None)

    def _rows(self, where: str, value, limit: int) -> list:
        try:
            db = db_path_from_state_dir(self.state_dir)
            try:
                db.stat()
            except FileNotFoundError:  # vnx-silent-except: no store yet is the empty answer
                return []
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='merge_result_runs'").fetchone():
                    return []
                found = conn.execute(
                    f"SELECT * FROM merge_result_runs WHERE project_id=? AND {where}"
                    " ORDER BY created_at DESC, attempt DESC LIMIT ?",
                    (self.project_id, value, limit)).fetchall()
            return [{**{k: row[k] for k in row.keys() if k != "claim_id"}, "state": judged.state,
                     "reason": judged.reason if judged.state == "unreadable" else row["reason"]}
                    for row in found for judged in (_judge([row]),)]
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, IndexError) as exc:
            raise StoreUnreadable(type(exc).__name__) from exc

    def _read(self, where: str, *args) -> Evidence:
        try:
            uri = db_path_from_state_dir(self.state_dir).resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                return _judge(conn.execute(
                    f"SELECT * FROM merge_result_runs WHERE project_id=? AND {where}"
                    " ORDER BY attempt DESC", (self.project_id, *args)).fetchall())
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError, IndexError) as exc:
            return Evidence("unreadable", reason=f"{type(exc).__name__}: {exc}")
