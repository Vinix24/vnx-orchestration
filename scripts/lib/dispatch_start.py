"""ADR-045 (audit-spoor-kern K-4a): the start line at the door's hand-over.

The hand-over is the one place a ``dispatch_started`` line can honestly be written —
before the occupancy slot and the spawn (§1/§5): ledger first, then the
``lifecycle_mode`` projection, then slot and spawn. Nothing calls this module yet (K-4b
wires the door, K-4c the spawn file); ``begin`` takes the base as an already resolved
sha (OI-2510 p. 5), and a failed attempt read is never "attempt 1" (p. 6/7).
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import namedtuple
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from append_receipt_internals.common import AppendReceiptError
from append_receipt_internals.lifecycle import end_intent_path, lifecycle_enabled
from atomic_io import atomic_write_json
from coordination_db import STORE_ABSENT, STORE_UNREADABLE, db_path_from_state_dir, get_connection, store_state
from identity_block import UNKNOWN, current_account_slot, door_block, routing_fields
from ndjson_io import NdjsonCorruptionError, read_ndjson_strict
from receipt_schema import DISPATCH_FINISHED_EVENT_TYPE, DISPATCH_STARTED_EVENT_TYPE

LEDGER_FILENAME = "t0_receipts.ndjson"
MODE_V3 = "v3"
MODE_LEGACY = "legacy"
REFUSAL_CODE = "start-line-refused"
MODE_WRITE_OK = "ok"
MODE_WRITE_FAILED = "write_failed"
# A hand-over waits at most this long for the per-dispatch lock before refusing.
HANDOVER_LOCK_TIMEOUT_SECONDS = 5.0
_HANDOVER_LOCK_POLL_SECONDS = 0.05
# The three results of reading ``dispatches.attempt_count`` (OI-2510 point 6).
ATTEMPT_STORED = "stored"
ATTEMPT_NO_ROW = "no_row"
ATTEMPT_UNREADABLE = "unreadable"
# OI-3829: every StartRefused code is in exactly one set. Only the first lets the same id
# fire again without --refire; a code in neither set blocks too.
REFUSALS_BEFORE_START_LINE = frozenset({
    "consumer_root_unresolved", "base_ref_unresolved", "door_identity_unresolved",
    "handover_lock_unavailable", "handover_lock_timeout", "start_attempt_unreadable",
    "ledger_corrupt", "ledger_unreadable", "spec_unreadable", "event_stream_attempt_unwritable",
})
REFUSALS_BLOCKING_REFIRE = frozenset({
    "start_line_unconfirmed", "start_line_duplicate", "refire_attempt_live", "refire_liveness_unknown",
})
# After these a start line of this attempt may be on disk, or another hand-over owns it.
REFUSALS_KEEPING_THE_STREAM = frozenset({
    "start_line_unconfirmed", "start_line_duplicate",
    "receipt_write_failed", "lock_failed", "internal_null_result",  # the append layer, during or after its write
})

logger = logging.getLogger(__name__)

AttemptState = namedtuple("AttemptState", ("status", "count", "detail"), defaults=(0, ""))


class StartRefused(Exception):
    """A hand-over the door must refuse; ``code`` is the named reason."""

    def __init__(self, code: str, detail: str):
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class Handover:
    """What the door fixed; ``attempt`` 0 means "count unreadable", never written (OI-2510 p. 7)."""

    project_id: str
    dispatch_id: str
    attempt: int
    lifecycle_mode: str
    door_pid: int
    door_started_at: str
    started_at: str
    role: str
    mode_write: str = MODE_WRITE_OK
    # The start line as it was written: the end line copies its identity from here (ADR-119 decision 2).
    start_line: Optional[Dict[str, Any]] = field(default=None, compare=False, repr=False)

    @property
    def is_v3(self) -> bool:
        return self.lifecycle_mode == MODE_V3


def _now() -> str: return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def process_started_at(pid: object) -> Optional[str]:
    """The kernel start time for *pid*, else None. Uncached: a reused pid is no evidence."""
    return probe_process_started_at(pid)[1]


PROBE_ALIVE, PROBE_DEAD, PROBE_UNKNOWN = "alive", "dead", "unknown"


def probe_process_started_at(pid: object) -> Tuple[str, Optional[str]]:
    """Alive with its kernel start time, dead, or unknown; unknown is never dead (K-9d r2)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0: return PROBE_DEAD, None
    try:
        probe = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
                               text=True, timeout=10, env=dict(os.environ, LC_ALL="C"), check=False)
    except OSError:  # ps cannot be executed: setuid, so refused in the builder sandbox (ADR-100 A1)
        return _probe_through_libproc(pid) if sys.platform == "darwin" else (PROBE_UNKNOWN, None)
    except subprocess.SubprocessError: return PROBE_UNKNOWN, None
    started = probe.stdout.strip()
    if probe.returncode == 0 and started: return PROBE_ALIVE, started
    # Measured on this Mac 2026-11-04: a missing pid exits 1 with BOTH streams empty,
    # while every real ``ps`` failure writes to stderr — so only that is "dead".
    if probe.returncode == 1 and not started and not probe.stderr.strip(): return PROBE_DEAD, None
    return PROBE_UNKNOWN, None


_LIBPROC_PATH = "/usr/lib/libproc.dylib"
_PROC_PIDTBSDINFO = 3
_LSTART_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_LSTART_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class _ProcBsdInfo(ctypes.Structure):
    """``struct proc_bsdinfo`` of ``<sys/proc_info.h>``; only pid and start seconds are read."""

    _fields_ = [("pbi_head", ctypes.c_uint32 * 3), ("pbi_pid", ctypes.c_uint32),
                ("pbi_ids", ctypes.c_uint32 * 8), ("pbi_names", ctypes.c_char * 48),
                ("pbi_tail", ctypes.c_uint32 * 6), ("pbi_start_tvsec", ctypes.c_uint64),
                ("pbi_start_tvusec", ctypes.c_uint64)]


def _libproc_start_seconds(pid: int) -> Tuple[Optional[int], Optional[int]]:
    """``(0, start seconds)``, ``(errno, None)`` from the kernel, or ``(None, None)`` when
    libproc does not load or answers with anything but this pid's whole struct."""
    if pid > 0x7FFFFFFF: return None, None  # c_int would truncate it to another process
    try:
        call = ctypes.CDLL(_LIBPROC_PATH, use_errno=True).proc_pidinfo
    except (OSError, AttributeError): return None, None
    call.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    call.restype = ctypes.c_int
    info = _ProcBsdInfo()
    size = ctypes.sizeof(info)
    ctypes.set_errno(0)
    # arg=1 includes an exited, unreaped child, which ``ps`` still lists.
    written = call(pid, _PROC_PIDTBSDINFO, 1, ctypes.byref(info), size)
    if written <= 0: return ctypes.get_errno() or None, None
    if written != size or info.pbi_pid != pid or info.pbi_start_tvsec <= 0: return None, None
    return 0, info.pbi_start_tvsec


def _format_lstart(seconds: int) -> str:
    """``ps -o lstart=`` under ``LC_ALL=C``, independent of this process's locale."""
    t = time.localtime(seconds)
    return (f"{_LSTART_DAYS[t.tm_wday]} {_LSTART_MONTHS[t.tm_mon - 1]} {t.tm_mday:2d} "
            f"{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d} {t.tm_year}")


def _probe_through_libproc(pid: int) -> Tuple[str, Optional[str]]:
    """The probe without ``ps``: only ESRCH is dead; EPERM and every other failure is unknown."""
    code, seconds = _libproc_start_seconds(pid)
    if code == errno.ESRCH: return PROBE_DEAD, None
    if code != 0 or seconds is None: return PROBE_UNKNOWN, None
    try:
        return PROBE_ALIVE, _format_lstart(seconds)
    except (OverflowError, ValueError, OSError): return PROBE_UNKNOWN, None


def read_attempt_state(state_dir: str | Path, project_id: str, dispatch_id: str) -> AttemptState:
    """Stored count, no row yet, or a read failure; a malformed count is not stored.

    Only a missing path is "no row"; an existing non-file path is unreadable (K-9c rule 3).
    """
    db_path = Path(db_path_from_state_dir(state_dir))
    store = store_state(db_path)
    if store == STORE_ABSENT: return AttemptState(ATTEMPT_NO_ROW)
    if store == STORE_UNREADABLE: return AttemptState(ATTEMPT_UNREADABLE, detail=f"{db_path} exists but is not a regular file")
    try:
        with get_connection(state_dir) as conn:
            row = conn.execute(
                "SELECT attempt_count FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
                (dispatch_id, project_id)).fetchone()
    except Exception as exc:  # vnx-silent-except: the caller decides; v3 refuses, legacy never guesses
        return AttemptState(ATTEMPT_UNREADABLE, detail=str(exc))
    if row is None: return AttemptState(ATTEMPT_NO_ROW)
    count = row["attempt_count"]
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return AttemptState(ATTEMPT_UNREADABLE, detail=f"attempt_count={count!r} is not positive")
    return AttemptState(ATTEMPT_STORED, count=count)


def _lifecycle_lines(state_dir, project_id: str, dispatch_id: str) -> Tuple[List[Dict[str, Any]], Dict[int, Dict[str, Any]]]:
    """This exact key's start lines (file order) and its end lines, by attempt.

    The ledger is read strictly with the refusal scoped to lines carrying this dispatch
    id (OI-2528): another dispatch's break is skipped, this dispatch's own refuses
    ``ledger_corrupt``; a torn final fragment stays tolerated.
    """
    ledger = Path(state_dir) / LEDGER_FILENAME
    try:
        records = read_ndjson_strict(ledger, lambda raw: dispatch_id in raw)
    except NdjsonCorruptionError as exc:
        raise StartRefused("ledger_corrupt", f"{exc}") from exc
    except OSError as exc:
        raise StartRefused("ledger_unreadable", f"cannot read {ledger}: {exc}") from exc
    starts, ends = [], {}
    for line in records:
        # The prefilter admits ids that merely CONTAIN this one (``job-extra`` for
        # ``job``); only the exact key counts (ADR-045 §3).
        attempt = line.get("attempt") if isinstance(line, dict) else None
        if (not isinstance(line, dict) or line.get("project_id") != project_id
                or line.get("dispatch_id") != dispatch_id
                or isinstance(attempt, bool) or not isinstance(attempt, int)): continue
        kind = str(line.get("event_type") or "").strip()
        if kind == DISPATCH_STARTED_EVENT_TYPE: starts.append(line)
        elif kind == DISPATCH_FINISHED_EVENT_TYPE: ends.setdefault(attempt, line)
    return starts, ends


def spawn_file_path(state_dir, project_id: str, dispatch_id: str, attempt: int) -> Path:
    """The §5 spawn file, derived from the intent path's component rules."""
    try:
        return end_intent_path(state_dir, project_id, dispatch_id, attempt).with_suffix(".spawn.json")
    except AppendReceiptError as exc:
        raise StartRefused(exc.code, str(exc)) from exc


def handover_lock_path(state_dir: str | Path, project_id: str, dispatch_id: str) -> Path:
    """``<state>/dispatch_end/<project_id>/<dispatch_id>.handover.lock``, beside the intents."""
    try:
        return end_intent_path(state_dir, project_id, dispatch_id, 1).parent / f"{dispatch_id}.handover.lock"
    except AppendReceiptError as exc:
        raise StartRefused(exc.code, str(exc)) from exc


@contextmanager
def _handover_lock(state_dir: Path, project_id: str, dispatch_id: str) -> Iterator[None]:
    """Hold the per-dispatch lock across attempt choice, liveness and append: two hand-overs
    must not both pick an attempt; a lock still taken at the bound is ``handover_lock_timeout``."""
    path = handover_lock_path(state_dir, project_id, dispatch_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+", encoding="utf-8")
    except OSError as exc:
        raise StartRefused("handover_lock_unavailable", f"cannot open {path}: {exc}") from exc
    try:
        deadline = time.monotonic() + HANDOVER_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StartRefused("handover_lock_timeout", f"{path} stayed taken for "
                        f"{HANDOVER_LOCK_TIMEOUT_SECONDS:g}s; refusing rather than sharing an attempt")
                time.sleep(_HANDOVER_LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def pid_verdict(pid: object, started_at: object) -> Optional[bool]:
    """True alive, False dead, None unmeasurable — unknown is never dead (K-9d rule 3).

    The readers patch ``process_started_at`` as the probe seam, so it answers first;
    ``probe_process_started_at`` then tells a gone pid from a probe that could not answer.
    """
    try:
        measured = process_started_at(pid)
    except (OSError, subprocess.SubprocessError): return None
    if measured is not None:
        if not isinstance(started_at, str) or not started_at.strip(): return None
        return measured == started_at
    state, actual = probe_process_started_at(pid)
    if state != PROBE_ALIVE or not isinstance(started_at, str) or not started_at.strip():
        return False if state == PROBE_DEAD else None
    return actual == started_at


def _liveness(start_line: Dict[str, Any], *, state_dir: Path, dispatch_id: str) -> Optional[str]:
    """The first of §5's signals that holds, else ``PROBE_UNKNOWN`` if one could not be
    measured, else None (K-9d rule 3). Only a missing spawn file means no child was
    recorded; an unreadable or untrusted one is unknown (K-act rule 5)."""
    signals = {"door_pid": pid_verdict(start_line.get("door_pid"), start_line.get("door_started_at"))}
    try:
        text = spawn_file_path(state_dir, start_line["project_id"], dispatch_id,
                               int(start_line["attempt"])).read_text(encoding="utf-8")
    except FileNotFoundError:
        text = None  # no spawn file: this attempt recorded no child, so no extra signal
    except (KeyError, TypeError, ValueError, OSError, StartRefused):
        text = None  # exists but is unreadable or undecodable: unknown, never absent
        signals["child_pid"] = None
    if text is not None:
        try:
            spawn = json.loads(text)
        except ValueError:  # JSONDecodeError is a ValueError
            spawn = None
        child = spawn.get("child_pid") if isinstance(spawn, dict) else None
        # A non-object value or a child_pid that is not a positive int (a bool is no int) is no evidence.
        signals["child_pid"] = (pid_verdict(child, spawn.get("child_started_at"))
                                if isinstance(child, int) and not isinstance(child, bool) and child > 0
                                else None)
    from dispatch_worktree_isolation import claims_dir_for_state_dir, probe_occupancy  # noqa: PLC0415
    try:
        held = probe_occupancy(claims_dir_for_state_dir(state_dir), dispatch_id)
        signals["occupancy_flock"] = {"held": True, "released": False, "absent": False}.get(held)
    except OSError: signals["occupancy_flock"] = True  # unmeasurable counts as held (fail closed)
    return next((name for name, verdict in signals.items() if verdict),
                PROBE_UNKNOWN if None in signals.values() else None)


def _plan_attempt(*, state_dir: Path, project_id: str, dispatch_id: str) -> int:
    """The row's count unless the ledger already carries that attempt's start, and refused
    while the previous attempt is unfinished and live, or the count is unreadable (§3)."""
    state = read_attempt_state(state_dir, project_id, dispatch_id)
    if state.status == ATTEMPT_UNREADABLE:
        raise StartRefused("start_attempt_unreadable", f"dispatches.attempt_count is unreadable "
            f"for (project_id={project_id!r}, dispatch_id={dispatch_id!r}): {state.detail}")
    row_attempt = state.count if state.status == ATTEMPT_STORED else 1
    starts, ends = _lifecycle_lines(state_dir, project_id, dispatch_id)
    if not starts: return row_attempt
    last = max(starts, key=lambda line: line["attempt"])
    if last["attempt"] not in ends:
        alive = _liveness(last, state_dir=state_dir, dispatch_id=dispatch_id)
        if alive == PROBE_UNKNOWN:
            raise StartRefused("refire_liveness_unknown", f"attempt {last['attempt']} has an "
                "unfinished dispatch_started with unmeasurable liveness; refusing the refire")
        if alive is not None:
            raise StartRefused("refire_attempt_live", f"attempt {last['attempt']} has a "
                f"dispatch_started without a dispatch_finished and is live ({alive}); refusing the refire")
    return max(row_attempt, int(last["attempt"]) + 1)


@contextmanager
def _attempt_stream(state_dir: Path, dispatch_id: str, attempt: int) -> Iterator[None]:
    """The stream of *attempt* for the body; a refusal that leaves no start line puts the marker back."""
    if attempt <= 1:
        yield
        return
    from event_store import EventStore  # noqa: PLC0415
    store = EventStore(events_dir=state_dir.parent / "events")
    try:
        marker, unread = store.attempt_marker(dispatch_id), None
    except (OSError, UnicodeDecodeError) as exc:  # vnx-silent-except: logged below if it has to go back
        marker, unread = None, exc
    try:
        _start_event_stream(state_dir, dispatch_id, attempt)
        yield
    except StartRefused as refusal:
        if refusal.code not in REFUSALS_KEEPING_THE_STREAM:
            try:
                if unread is not None:
                    raise OSError(f"it could not be read before the move: {unread}")
                store.restore_attempt_marker(dispatch_id, marker)
            except OSError as exc:  # vnx-silent-except: the refusal on its way stays the one raised
                logger.warning("[dispatch_start] the attempt marker of %s could not be put back after "
                               "the refused attempt %d: %s", dispatch_id, attempt, exc)
        raise


def _start_event_stream(state_dir: Path, dispatch_id: str, attempt: int) -> None:
    """ADR-119 decision 8: attempt k above 1 has a stream of its own name, or it does not start."""
    from event_store import EventStore  # noqa: PLC0415
    try:
        EventStore(events_dir=state_dir.parent / "events").start_attempt(dispatch_id, attempt)
    except OSError as exc:
        raise StartRefused("event_stream_attempt_unwritable", f"attempt {attempt} has no event stream: {exc}") from exc


def _record_lifecycle_mode(handover: Handover, *, state_dir: Path, write_attempt: bool) -> str:
    """Step 2: mode (and the attempt, when known) into ``dispatches`` after the line is on
    disk. A failure is logged with key, attempt and exception and is loud (OI-2510 p. 2/7)."""
    db_path = Path(db_path_from_state_dir(state_dir))
    store = store_state(db_path)
    if store == STORE_ABSENT: return MODE_WRITE_OK
    try:
        if store == STORE_UNREADABLE:  # K-9c rule 2: the loud failure path below, never "write ok"
            raise OSError(f"{db_path} exists but is not a regular file")
        with get_connection(state_dir) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT metadata_json FROM dispatches WHERE dispatch_id = ? AND project_id = ?",
                (handover.dispatch_id, handover.project_id)).fetchone()
            if row is None:
                conn.rollback()
                return MODE_WRITE_OK
            metadata = json.loads(row["metadata_json"] or "{}")
            if not isinstance(metadata, dict):
                raise ValueError(f"metadata_json is {type(metadata).__name__}, not an object")
            if metadata.get("lifecycle_mode") != MODE_V3: metadata["lifecycle_mode"] = handover.lifecycle_mode
            conn.execute(
                "UPDATE dispatches SET metadata_json = ?, updated_at = ?, "
                "attempt_count = COALESCE(?, attempt_count) "
                "WHERE dispatch_id = ? AND project_id = ?",
                (json.dumps(metadata, sort_keys=True), _now(),
                 handover.attempt if write_attempt else None,
                 handover.dispatch_id, handover.project_id))
            conn.commit()
            return MODE_WRITE_OK
    except Exception as exc:  # vnx-silent-except: the ledger is the source; this projection is loud below
        logger.warning("[dispatch_start] lifecycle_mode write failed dispatch_id=%s attempt=%s: %s",
                       handover.dispatch_id, handover.attempt, exc)
        return MODE_WRITE_FAILED


def _spec_deadline_seconds(blob: bytes) -> Optional[int]:
    """The spec's own legal integer ``deadline_seconds``, else None (K-6b/OI-2522)."""
    from dispatch_lifecycle import _valid_deadline  # noqa: PLC0415
    try:
        value = json.loads(blob).get("deadline_seconds")
        return value if _valid_deadline(value) else None
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        return None


_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")  # no path and no address fits in it


def _requester() -> Dict[str, str]:
    """Who asked (ADR-119 decision 4): the session and its ADR-090 slot. Without a session both are ``unknown``."""
    session = (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
    if not _SESSION_ID_RE.fullmatch(session):
        return {"requested_by": UNKNOWN, "requested_by_account": UNKNOWN}
    return {"requested_by": session, "requested_by_account": current_account_slot()}


def _start_identity(handover: Handover, identity: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The block of the start line; empty when the door passed nothing, so no field claims what nobody said.

    The key of the line stays the hand-over's own: an absent project is refused, never written as ``unknown``.
    """
    if not isinstance(identity, Mapping):
        if identity is not None:
            logger.warning("[dispatch_start] identity of %s ignored: %s is no mapping",
                           handover.dispatch_id, type(identity).__name__)
        return {}
    block = door_block(project_id=handover.project_id, dispatch_id=handover.dispatch_id, role=handover.role,
                       **{name: identity.get(name) for name in ("track_id", "parent_dispatch", "provider", "model")})
    return {**{name: value for name, value in block.items() if name not in ("project_id", "dispatch_id")},
            **routing_fields(identity)}


def _read_spec(spec_file: str | Path) -> bytes:
    """The staged spec, read once: these bytes go into the start line's hash."""
    try:
        return Path(spec_file).read_bytes()
    except OSError as exc:
        raise StartRefused("spec_unreadable", f"cannot read the staged spec {spec_file}: {exc}") from exc


def _append_start_line(handover: Handover, *, role: str, base_sha: str, spec_bytes: bytes,
                       target_slot: Optional[str], state_dir: Path,
                       identity: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Write the v3 start line and return it; a ``duplicate`` verdict means another hand-over owns the key."""
    # Through the registered facade (governance_receipts loads and registers
    # scripts/append_receipt.py): the internals module alone leaves the
    # ``common.facade`` proxy empty, so ``_prepare_receipt`` would refuse this
    # line in a real process (K-act regression).
    from governance_receipts import append_receipt_payload  # noqa: PLC0415
    slot = (target_slot or "").strip()
    receipt = {
        "timestamp": handover.started_at, "event_type": DISPATCH_STARTED_EVENT_TYPE,
        "project_id": handover.project_id, "dispatch_id": handover.dispatch_id,
        "attempt": handover.attempt, "role": role, "base_sha": str(base_sha or "").strip(),
        "spec_sha256": hashlib.sha256(spec_bytes).hexdigest(), "lifecycle_mode": handover.lifecycle_mode,
        "door_pid": handover.door_pid, "door_started_at": handover.door_started_at,
        "requested_target": f"terminal:{slot}" if slot else f"door:{handover.door_pid}",
        **_requester(), **_start_identity(handover, identity),
    }
    if (deadline_seconds := _spec_deadline_seconds(spec_bytes)) is not None:
        receipt["deadline_seconds"] = deadline_seconds
    try:
        result = append_receipt_payload(receipt, receipts_file=str(state_dir / LEDGER_FILENAME))
    except AppendReceiptError as exc:
        raise StartRefused(exc.code, str(exc)) from exc
    status = getattr(result, "status", None)
    if status == "appended": return receipt  # with the stamps of the append layer
    if status == "duplicate":
        raise StartRefused("start_line_duplicate", f"the append layer already holds a start "
            f"line for (project_id={handover.project_id!r}, dispatch_id={handover.dispatch_id!r}, "
            f"attempt={handover.attempt}); this hand-over does not own that attempt")
    raise StartRefused("start_line_unconfirmed",
        f"the append layer reported status {status!r}; the start line is not confirmed on disk")


def begin(
    *, project_id: str, dispatch_id: str, role: str, base_sha: str, spec_file: str | Path,
    target_slot: Optional[str], state_dir: str | Path,
    identity: Optional[Mapping[str, Any]] = None,
) -> Handover:
    """The hand-over: fix the key, write the start line, then the mode. With ``ledger_lifecycle``
    off nothing reaches the ledger; with it on, a refusal means no DB mode, slot or spawn.

    *identity* is what the door knows from the spec: ``track_id``, ``parent_dispatch``, ``provider``,
    ``model``, ``task_class``, ``tier_from``, ``tier_to``. ``None`` writes no field of the block."""
    state_path = Path(state_dir)
    door_pid = os.getpid()
    # Only a v3 line needs the door's kernel start time; a legacy fire is never refused
    # (or delayed) by an unreadable or slow ``ps`` (OI-2510 point 3), so it never probes.
    mode = MODE_V3 if lifecycle_enabled() else MODE_LEGACY
    if mode == MODE_V3:
        door_started = process_started_at(door_pid)
        if door_started is None:
            raise StartRefused("door_identity_unresolved", f"the door process {door_pid} has "
                "no readable start time; a start line cannot record liveness (ADR-045 §5)")
        with _handover_lock(state_path, project_id, dispatch_id):
            attempt = _plan_attempt(state_dir=state_path, project_id=project_id,
                                    dispatch_id=dispatch_id)
            spec_bytes = _read_spec(spec_file)  # refused before the marker moves
            with _attempt_stream(state_path, dispatch_id, attempt):
                handover = Handover(project_id=project_id, dispatch_id=dispatch_id, attempt=attempt,
                                    lifecycle_mode=mode, door_pid=door_pid,
                                    door_started_at=door_started, started_at=_now(), role=role)
                handover = replace(handover, start_line=_append_start_line(
                    handover, role=role, base_sha=base_sha, spec_bytes=spec_bytes,
                    target_slot=target_slot, state_dir=state_path, identity=identity))
    else:
        state = read_attempt_state(state_path, project_id, dispatch_id)
        if state.status == ATTEMPT_UNREADABLE:
            logger.warning("[dispatch_start] attempt_count unreadable dispatch_id=%s "
                           "project_id=%s: %s; no attempt will be projected",
                           dispatch_id, project_id, state.detail)
        attempt = state.count if state.status == ATTEMPT_STORED else (1 if state.status == ATTEMPT_NO_ROW else 0)
        # A legacy hand-over records what it can; it needs no door identity, and probing
        # ``ps`` here would only delay the fire on a slow host.
        handover = Handover(project_id=project_id, dispatch_id=dispatch_id, attempt=attempt,
                            lifecycle_mode=mode, door_pid=door_pid,
                            door_started_at="", started_at=_now(), role=role)
    projection = _record_lifecycle_mode(handover, state_dir=state_path,
                                        write_attempt=handover.attempt >= 1)
    if projection == MODE_WRITE_FAILED or handover.attempt < 1:
        return replace(handover, mode_write=MODE_WRITE_FAILED)
    return handover


def record_child(handover: Handover, *, state_dir: str | Path, child_pid: int) -> Optional[Path]:
    """The ``on_spawn`` hook: record the child right after the spawn; v3 only. An
    unreadable start time still records the child with an unknown start, because
    unknown never reads as dead (K-9d rule 3)."""
    if not handover.is_v3 or handover.attempt < 1: return None
    path = spawn_file_path(state_dir, handover.project_id, handover.dispatch_id, handover.attempt)
    atomic_write_json(path, {"version": 1, "project_id": handover.project_id,
                             "dispatch_id": handover.dispatch_id, "attempt": handover.attempt,
                             "child_pid": child_pid, "child_started_at": process_started_at(child_pid)})
    return path
