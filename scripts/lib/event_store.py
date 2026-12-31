#!/usr/bin/env python3
"""EventStore — NDJSON persistence for agent stream events.

Stores one NDJSON file per dispatch at .vnx-data/events/{terminal}/{dispatch_id}.ndjson
(ADR-119 decision 8); an event without a usable dispatch id goes to
.vnx-data/events/{terminal}.ndjson. Supports atomic
append, tail-with-since, and clear (per-dispatch retention).

File locking via fcntl.flock ensures concurrent write safety.

BILLING SAFETY: No Anthropic SDK imports. Local filesystem only.
"""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import io
import json
import logging
import os
import re
import stat
import tempfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Set, Tuple, Union

if TYPE_CHECKING:
    from canonical_event import CanonicalEvent

logger = logging.getLogger(__name__)

# Size-rotation threshold (10 MB). Once the live stream exceeds this it is
# archived to the per-dispatch archive dir and truncated to 0 — a size-based
# rotation, not a log-only warning. Configurable per instance via the
# ``rotation_threshold_bytes`` ctor arg; this module constant is the default and
# stays patchable for tests.
_SIZE_ROTATION_BYTES = 10 * 1024 * 1024
# Hard upper bound (50 MB): auto-truncate with emergency archive to prevent
# lane blockage when the size rotation keeps failing. Deliberately higher than
# the rotation threshold so rotation handles the normal case first.
_SIZE_HARD_LIMIT_BYTES = 50 * 1024 * 1024
# Flag file written alongside the oversize NDJSON when a size rotation FAILS,
# keeping the still-oversize condition visible to the dispatcher and the
# operator dashboard (ADR-005 observability).
_OVERSIZE_FLAG_SUFFIX = ".oversize"


# ---------------------------------------------------------------------------
# Archive file helpers (OI-1944 C1)
#
# An archive entry is ``<id>.ndjson`` or, once compressed, ``<id>.ndjson.gz``.
# Every reader goes through these helpers so a compressed archive is as
# readable as a plain one. Plain wins when both exist: the plain file is the
# original, the ``.gz`` is a copy that may still be in flight.
# ---------------------------------------------------------------------------

ARCHIVE_SUFFIX = ".ndjson"
ARCHIVE_GZ_SUFFIX = ".ndjson.gz"


def archive_id(path: Union[str, Path]) -> str:
    """Dispatch id of an archive file name: both suffixes stripped."""
    name = Path(path).name
    for suffix in (ARCHIVE_GZ_SUFFIX, ARCHIVE_SUFFIX):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return Path(name).stem


_ATTEMPT_SUFFIX = ".attempt"
_ATTEMPT_NUMBER = re.compile(r"[2-9]|[1-9][0-9]{1,8}")  # attempt 1 has the plain name and no number


def split_attempt(name: str) -> Tuple[str, int]:
    """Dispatch id and attempt of a stream name: ``<id>`` is attempt 1, ``<id>.attempt-<k>`` attempt k."""
    dispatch_id, _, number = name.rpartition(f"{_ATTEMPT_SUFFIX}-")
    return (dispatch_id, int(number)) if dispatch_id and _ATTEMPT_NUMBER.fullmatch(number) else (name, 1)


def is_archive_file(path: Union[str, Path]) -> bool:
    """True for ``*.ndjson`` and ``*.ndjson.gz``."""
    name = Path(path).name
    return name.endswith(ARCHIVE_SUFFIX) or name.endswith(ARCHIVE_GZ_SUFFIX)


def resolve_archive_file(directory: Union[str, Path], dispatch_id: str) -> Optional[Path]:
    """``<dir>/<id>.ndjson`` if it exists, else ``<dir>/<id>.ndjson.gz``, else None."""
    directory = Path(directory)
    for suffix in (ARCHIVE_SUFFIX, ARCHIVE_GZ_SUFFIX):
        candidate = directory / f"{dispatch_id}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def open_archive_bytes(path: Union[str, Path]) -> IO[bytes]:
    """Open a plain or gzip archive file for its decompressed bytes, chosen by suffix.

    A plain archive the compressor replaced by its ``.gz`` between resolving
    and opening (ADR-081 decision 3) is opened once as ``<id>.ndjson.gz`` of
    the same id; only when that is missing too the ``FileNotFoundError`` of the
    plain path is raised.
    """
    path = Path(path)
    if path.name.endswith(".gz"):
        return gzip.open(path, "rb")
    try:
        return open(path, "rb")
    except FileNotFoundError:
        if not path.name.endswith(ARCHIVE_SUFFIX):
            raise
        gz_path = path.with_name(path.name + ".gz")
        try:
            return gzip.open(gz_path, "rb")
        except FileNotFoundError:
            pass
        raise


def open_archive_text(path: Union[str, Path]) -> IO[str]:
    """``open_archive_bytes`` as UTF-8 text."""
    return io.TextIOWrapper(open_archive_bytes(path), encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# The stream proof of an end line (ADR-119 decision 9)
# ---------------------------------------------------------------------------

_PROOF_BLOCK_BYTES = 1024 * 1024
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")

STREAM_MATCH = "match"
STREAM_MISMATCH = "mismatch"
STREAM_SHORTER = "shorter"
STREAM_UNREADABLE = "unreadable"


class StreamProof(NamedTuple):
    """The archive of one attempt as it was read; ``count`` 0 means that it holds no whole line."""

    count: int
    sha256: str
    path: Optional[Path]


def _hash_lines(f: IO[bytes], limit: Optional[int] = None) -> Tuple[int, str]:
    """``(N, SHA-256 of the bytes up to and including the N-th newline)`` of *f*, read in blocks.

    N is the number of newline bytes, or *limit* when there are more. An unterminated tail is not covered.
    """
    count, running, proven = 0, hashlib.sha256(), hashlib.sha256()
    while block := f.read(_PROOF_BLOCK_BYTES):
        found = block.count(b"\n")
        if limit is not None and count + found >= limit:
            end = 0
            for _ in range(limit - count):
                end = block.index(b"\n", end) + 1
            running.update(block[:end])
            return limit, running.hexdigest()
        end = block.rfind(b"\n") + 1
        running.update(block[:end])
        if found:
            count, proven = count + found, running.copy()
        running.update(block[end:])
    return count, proven.hexdigest()


def check_stream_proof(end_line: Mapping[str, Any], events_dir: Union[str, Path]) -> str:
    """Whether the archive still holds the lines *end_line* proves.

    ``match``, ``mismatch``, ``shorter`` (fewer than N lines) or ``unreadable``: no file, a damaged one, a path
    outside *events_dir*, or a line without a complete proof. Lines after N do not count.
    """
    count, digest, name = (end_line.get(key) for key in ("events_count", "events_sha256", "events_path"))
    if type(count) is not int or count < 1 or not isinstance(digest, str) or not _SHA256_HEX.fullmatch(digest):
        return STREAM_UNREADABLE
    if "events_unavailable" in end_line or not isinstance(name, str) or not is_archive_file(name):
        return STREAM_UNREADABLE
    if Path(name).is_absolute() or ".." in Path(name).parts:
        return STREAM_UNREADABLE
    try:
        root = Path(events_dir).resolve()
        with open_archive_bytes((root / name).with_name(archive_id(name) + ARCHIVE_SUFFIX)) as f:
            if not Path(f.name).resolve().is_relative_to(root):
                return STREAM_UNREADABLE
            held, found = _hash_lines(f, count)
    except (OSError, EOFError, zlib.error, ValueError, RuntimeError) as exc:
        logger.warning("event_store: the stream proof of %s cannot be checked: %s", name, exc)
        return STREAM_UNREADABLE
    if held < count:
        return STREAM_SHORTER
    return STREAM_MATCH if found == digest else STREAM_MISMATCH


def list_archive_files(directory: Union[str, Path], recursive: bool = False) -> List[Path]:
    """Archive files under ``directory``, one per id, plain preferred over ``.gz``.

    Sorted by file name. ``recursive`` walks sub-directories (terminal dirs);
    an id is deduplicated per containing directory.
    """
    directory = Path(directory)
    if not directory.exists():
        return []
    walker = directory.rglob if recursive else directory.glob
    chosen: Dict[tuple, Path] = {}
    for path in walker("*"):
        if not is_archive_file(path) or not path.is_file():
            continue
        key = (path.parent, archive_id(path))
        current = chosen.get(key)
        if current is None or (current.name.endswith(".gz") and not path.name.endswith(".gz")):
            chosen[key] = path
    return sorted(chosen.values(), key=lambda p: (str(p.parent), p.name))


def archives_by_dispatch(directory: Union[str, Path]) -> Dict[str, List[Path]]:
    """Every archive file under *directory* per dispatch id, its attempts in order."""
    groups: Dict[str, List[Path]] = {}
    for path in list_archive_files(directory, recursive=True):
        groups.setdefault(split_attempt(archive_id(path))[0], []).append(path)
    for paths in groups.values():
        paths.sort(key=lambda path: split_attempt(archive_id(path))[1])
    return groups


def find_archive_file(directory: Union[str, Path], dispatch_id: str) -> Optional[Path]:
    """Locate the archive of ``dispatch_id`` anywhere under ``directory``.

    An id with an attempt number gives that attempt, one without the highest
    attempt. Both win over a substring match; plain wins over ``.gz``.
    """
    files = list_archive_files(directory, recursive=True)
    own = [path for path in files if dispatch_id in (archive_id(path), split_attempt(archive_id(path))[0])]
    if own:
        return max(own, key=lambda path: split_attempt(archive_id(path))[1])
    for path in files:
        if dispatch_id in archive_id(path):
            return path
    return None


# ---------------------------------------------------------------------------
# One live stream per dispatch, on every terminal (ADR-119 decision 8; OI-2115)
#
# Every harness seat run, a review-gate seat as well as a plan-gate or
# deliberation panel seat, is dispatched on the one terminal ``plan-gate``.
# With one live file per terminal, seats that ran at the same time shared
# ``events/plan-gate.ndjson``: the second run's boundary archived and cleared
# the first run's stream, and its end-of-run teardown truncated what the first
# had written since. Measured 2026-10-16 on deepseek_gate for #2075 and #2076,
# five seconds apart: the archive of #2076 held only its
# ``provider_teardown_worktree`` event, so its final answer was gone.
#
# Every terminal keeps one live file per dispatch id,
# ``events/<terminal>/<dispatch_id>.ndjson``, so a run's boundary touches its
# own stream and nothing else. The archive layout does not change
# (``events/archive/<terminal>/<dispatch_id>.ndjson``), so an archive written
# before this change reads exactly as before.
#
# The headless lane had the same defect (OI-1869, OI-1895, OI-1930): every
# claude dispatch the door sends to it runs under the one target id
# ``ephemeral``, so parallel builders shared ``events/ephemeral.ndjson``.
# Measured 2026-10-16 in the fire logs of three parallel opus builders: the
# boundary guard archived and cleared a running builder's stream three times
# (``20261016-cr-b1-r2 -> 20261016-xd-d1-shadow`` and two more).
# ---------------------------------------------------------------------------

# The terminal every harness seat is dispatched under: provider_dispatch gets
# ``--terminal-id plan-gate`` from plan_gate_panel._make_default_dispatcher, and
# the claude seat runs with plan_gate_panel._PANEL_TERMINAL_ID.
HARNESS_SEAT_TERMINAL = "plan-gate"

# The terminal every dispatch on the headless claude lane runs under: the
# door's plan gives the leaseless claude lane this target id
# (dispatch_plan.compile_plan, D12) and the envelope writes the worker's events
# under it.
HEADLESS_LANE_TERMINAL = "ephemeral"

# How often an append opens its stream again when it finds the file it holds
# removed (a per-run stream moved into its archive while the append waited on
# the lock). One reopen is the normal case; more means the stream is moved
# again and again under the writer, which is a fault worth raising.
_APPEND_REOPEN_ATTEMPTS = 8


def is_single_name(dispatch_id: str) -> bool:
    """A dispatch id that names one file in a directory and nothing else.

    The one rule for turning a dispatch id into a file name: the per-run live
    stream and the final-answer reader (``final_answer_verdict``) both use it.
    """
    value = (dispatch_id or "").strip()
    return bool(value) and value == dispatch_id and value not in (".", "..") \
        and "/" not in value and "\\" not in value and "\x00" not in value


def _stream_belongs_to(content: bytes, dispatch_id: str) -> bool:
    """True when *content* holds an event of *dispatch_id* and none of another dispatch.

    An event names its dispatch in ``dispatch_id``; one that names another,
    the empty id included, makes the stream shared. A line that is not a JSON
    object (a torn write) names no dispatch and decides nothing.
    """
    own = False
    for line in content.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or "dispatch_id" not in event:
            continue
        if event["dispatch_id"] != dispatch_id:
            return False
        own = True
    return own


def _replace_from_scratch(dest: Path, mode: int, *chunks: bytes) -> None:
    """Write *chunks* to a scratch file beside *dest* and move it onto *dest*.

    The scratch name comes from ``mkstemp``, unique to this writer: a name
    derived from *dest* alone is shared by every concurrent writer of it
    (OI-1486). The scratch takes *mode*, so the archive carries the permission
    bits ``archive()``'s ``copy2`` gives it. On any failure the scratch is
    removed and the error re-raised; *dest* is never half-written.
    """
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as tmp_f:
            os.fchmod(tmp_f.fileno(), mode)
            for chunk in chunks:
                tmp_f.write(chunk)
            tmp_f.flush()
            os.fsync(tmp_f.fileno())
        os.replace(tmp_name, dest)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _extend_archive(dest: Path, mode: int, content: bytes) -> bool:
    """Write ``head + the lines of *content* the plain archive *dest* lacks`` (OI-2096).

    Lines compare raw, newline stripped: a retry after an interrupted move adds
    nothing twice, a line repeated inside *content* stays as often as it
    occurs, and a head without a final newline is not glued to the tail. When
    nothing is new *dest* is untouched. Returns whether *dest* was written.
    """
    head = dest.read_bytes() if dest.is_file() else b""
    held = {line.rstrip(b"\r\n") for line in head.splitlines(keepends=True)}
    tail = b"".join(
        line for line in content.splitlines(keepends=True) if line.rstrip(b"\r\n") not in held
    )
    if not tail:
        return False
    if head and not head.endswith(b"\n"):
        head += b"\n"
    _replace_from_scratch(dest, mode, head, tail)
    return True


def _locked_lines(path: Path) -> List[str]:
    """The lines of a live file, read under LOCK_SH; none when it does not exist."""
    try:
        f = open(path, "r", encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    with f:  # closing it releases the lock
        fcntl.flock(f.fileno(), fcntl.LOCK_SH)
        return f.read().split("\n")


def _event_time(line: str) -> Optional[datetime]:
    """The moment in a line's ``timestamp``, or None when it has no readable one."""
    try:
        moment = datetime.fromisoformat(json.loads(line)["timestamp"].replace("Z", "+00:00"))
    except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _in_time_order(lines: List[str]) -> List[str]:
    """*lines* by timestamp, stable; a line without one stays behind the line before it."""
    keyed, moment = [], datetime.min.replace(tzinfo=timezone.utc)
    for line in lines:
        moment = _event_time(line) or moment
        keyed.append((moment, line))
    return [line for _, line in sorted(keyed, key=lambda pair: pair[0])]


ARCHIVE_LOCK_NAME = ".archive.lock"


def _extend_gz_archive(dest: Path, mode: int, content: bytes) -> bool:
    """Add the lines of *content* *dest* (a ``.gz`` archive) lacks as a new gzip member.

    Deduplicated like ``_extend_archive``. The new member starts on its own
    line even when the last member lacks a final newline. Returns whether
    *dest* was written.
    """
    head = gzip.decompress(dest.read_bytes())
    held = {line.rstrip(b"\r\n") for line in head.splitlines(keepends=True)}
    tail = b"".join(
        line for line in content.splitlines(keepends=True) if line.rstrip(b"\r\n") not in held
    )
    if not tail:
        return False
    if head and not head.endswith(b"\n"):
        tail = b"\n" + tail
    if not tail.endswith(b"\n"):
        tail += b"\n"
    _replace_from_scratch(dest, mode, dest.read_bytes(), gzip.compress(tail))
    return True


def _write_archive(directory: Path, name: str, mode: int, content: bytes) -> Path:
    """The one write boundary of the archive (ADR-081 decision 2): add *content* to the archive of *name*.

    Every archive writer goes through here, after it took its lock on the live
    stream (fixed order: live, then archive). Under ``<directory>/.archive.lock``
    (LOCK_EX, blocking) it resolves the archive the id already has: a plain is
    extended, a ``.gz`` gains a new gzip member, and only an id without an
    archive gets a new plain, so a plain never appears beside a ``.gz``. Lines
    the archive holds are not added twice. Returns the archive path written to
    (the path the id has, or would get, when nothing was new).
    """
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / ARCHIVE_LOCK_NAME, "ab") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            existing = resolve_archive_file(directory, name)
            if existing is not None and existing.name.endswith(".gz"):
                _extend_gz_archive(existing, mode, content)
                return existing
            dest = existing or directory / f"{name}{ARCHIVE_SUFFIX}"
            _extend_archive(dest, mode, content)
            return dest
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def _events_dir() -> Path:
    """Resolve the events directory, failing loud on a read-only version store.

    OI-1179: the previous two-flag guard honored ``VNX_DATA_DIR`` ONLY when
    ``VNX_DATA_DIR_EXPLICIT=1`` was also set, so an operator who set a
    legitimate ``VNX_DATA_DIR`` (worktree/CI override) was silently ignored and
    the fallback landed on the read-only pinned version store
    ``~/.vnx-system/versions/<v>/.vnx-data`` — where the append then failed
    with a permission error.

    OI-1276: resolution is shared with receipts and with
    ``headless_dispatch_daemon._default_data_dir`` via
    ``data_dir_resolution.resolve_data_dir_fail_loud``, which returns
    ``vnx_paths.resolve_paths()["VNX_DATA_DIR"]``: ``VNX_DATA_DIR`` counts only
    with ``VNX_DATA_DIR_EXPLICIT=1`` (issue #225); a bare one is named on
    stderr and ignored, so events never split from receipts.

    Every result is refused with a ``DataDirResolutionError`` naming the chain if
    it would land under ``~/.vnx-system/versions/`` — a read-only version store
    is never a valid data dir.
    """
    from data_dir_resolution import resolve_data_dir_fail_loud
    return resolve_data_dir_fail_loud() / "events"


class EventStore:
    """NDJSON event store with one file per dispatch and file locking."""

    def __init__(
        self,
        events_dir: Optional[Path] = None,
        rotation_threshold_bytes: Optional[int] = None,
    ) -> None:
        self._events_dir = events_dir or _events_dir()
        # None means "resolve at write time" so the module default stays
        # patchable in tests even after the store is constructed.
        self._rotation_threshold_bytes = rotation_threshold_bytes
        self._sequences: Dict[str, int] = {}

    def _terminal_path(self, terminal: str) -> Path:
        return self._events_dir / f"{terminal}.ndjson"

    @staticmethod
    def _run_id(dispatch_id: Optional[str]) -> Optional[str]:
        """The run with a stream of its own: every dispatch id that names one file, else None (the shared stream)."""
        return dispatch_id if isinstance(dispatch_id, str) and is_single_name(dispatch_id) else None

    def _stream_name(self, run_id: str) -> str:
        """The one place a dispatch id becomes a stream name: that of its current attempt.

        Read at each call: a store can live longer than an attempt. Raises ``OSError``
        on a number file that cannot be read or holds no whole number above 1.
        """
        path = self._events_dir / f"{run_id}{_ATTEMPT_SUFFIX}"
        try:
            number = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return run_id
        if not _ATTEMPT_NUMBER.fullmatch(number):
            raise OSError(f"event_store: {path} holds no attempt number above 1: {number[:40]!r}")
        return f"{run_id}{_ATTEMPT_SUFFIX}-{number}"

    def attempt_marker(self, dispatch_id: str) -> Optional[str]:
        """The number file as it stands, None without one; raises when it cannot be read."""
        try:
            return (self._events_dir / f"{dispatch_id}{_ATTEMPT_SUFFIX}").read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def restore_attempt_marker(self, dispatch_id: str, marker: Optional[str]) -> None:
        """Put back what :meth:`attempt_marker` returned; the caller holds the hand-over lock."""
        from atomic_io import atomic_write_text  # noqa: PLC0415

        path = self._events_dir / f"{dispatch_id}{_ATTEMPT_SUFFIX}"
        if marker is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write_text(path, marker)

    def start_attempt(self, dispatch_id: str, attempt: int) -> None:
        """Make *attempt* (above 1) the current one; the caller holds the hand-over lock.

        What the previous attempt left live moves into its own archive first; when
        that fails it is one warning, and the file keeps its name.
        Raises ``OSError`` when the number is not on disk afterwards.
        """
        from atomic_io import atomic_write_text  # noqa: PLC0415

        if self._run_id(dispatch_id) is None:
            raise OSError(f"event_store: {dispatch_id!r} names no stream")
        failed = []
        for terminal in sorted(self._terminals()):
            try:
                self.archive(terminal, dispatch_id)
            except (OSError, EOFError, zlib.error) as exc:
                failed.append(f"{terminal}: {exc}")
        if failed:
            logger.warning("event_store: live events of %s before attempt %d are not archived: %s",
                           dispatch_id, attempt, "; ".join(failed))
        atomic_write_text(self._events_dir / f"{dispatch_id}{_ATTEMPT_SUFFIX}", str(attempt))
        if split_attempt(self._stream_name(dispatch_id)) != (dispatch_id, attempt):
            raise OSError(f"event_store: attempt {attempt} of {dispatch_id} does not read back")

    def _stream_path(self, terminal: str, run_id: Optional[str] = None) -> Path:
        if run_id:
            return self._events_dir / terminal / f"{self._stream_name(run_id)}{ARCHIVE_SUFFIX}"
        return self._terminal_path(terminal)

    @staticmethod
    def _stream_key(terminal: str, run_id: Optional[str] = None) -> str:
        """The key of a stream's sequence counter: the terminal, or ``<terminal>/<run>``."""
        return f"{terminal}/{run_id}" if run_id else terminal

    def live_path(self, terminal: str, dispatch_id: Optional[str] = None) -> Path:
        """The live file *terminal*'s events of *dispatch_id* are appended to.

        ``events/<terminal>/<stream name>.ndjson``, or ``events/<terminal>.ndjson``
        without an id that names one file.
        """
        return self._stream_path(terminal, self._run_id(dispatch_id))

    def _next_sequence(self, terminal: str) -> int:
        seq = self._sequences.get(terminal, 0) + 1
        self._sequences[terminal] = seq
        return seq

    def _rotation_threshold(self) -> int:
        """Resolve the size-rotation threshold.

        Precedence: explicit ctor arg > module default (_SIZE_ROTATION_BYTES).
        The module default stays patchable so tests can construct a store
        without an explicit value and still lower the threshold.
        """
        if self._rotation_threshold_bytes is not None:
            return int(self._rotation_threshold_bytes)
        return _SIZE_ROTATION_BYTES

    def _oversize_flag_path(self, terminal: str, run_id: Optional[str] = None) -> Path:
        return self._stream_path(terminal, run_id).with_suffix(_OVERSIZE_FLAG_SUFFIX)

    def _write_oversize_flag(self, terminal: str, run_id: Optional[str] = None) -> None:
        """Persist the still-oversize marker after a failed rotation."""
        try:
            self._oversize_flag_path(terminal, run_id).write_text(
                f"oversize:{self._stream_key(terminal, run_id)}:rotation-failed:"
                f"{datetime.now(timezone.utc).isoformat()}\n"
            )
        except OSError:
            pass

    def _remove_oversize_flag(self, terminal: str, run_id: Optional[str] = None) -> None:
        try:
            self._oversize_flag_path(terminal, run_id).unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _size_rotation_archive_id() -> str:
        """Unique archive id for a rotation of the shared stream, which belongs to no dispatch."""
        return "size-rotation-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")

    def _rotate_on_size(self, terminal: str, run_id: Optional[str] = None, hard_limit: Optional[int] = None) -> None:
        """Rotate the live stream once it exceeds the size threshold.

        Adds a run's lines to the end of that run's archive, those of the
        shared stream to ``size-rotation-{ts}.ndjson``, and truncates the live
        file to 0 bytes. The copy and the truncate happen under a single
        LOCK_EX on the live file, so a concurrent appender that is blocked on
        the lock writes into the fresh file afterwards — it can never lose an
        event to a truncate that lands between the archive read and the clear.
        With *hard_limit* that is the threshold, and the stream is emptied even
        when the archive write fails: its new first line is then a
        ``stream_truncated`` event with the number of bytes lost.

        Raises only on an unreadable attempt number: a failed rotation logs ERROR (visible) and leaves the
        live file in place, so a broken log rotation never blocks the dispatch.
        The hard-limit backstop still bounds worst-case growth.
        """
        path = self._stream_path(terminal, run_id)
        if not path.exists():
            return
        threshold = self._rotation_threshold() if hard_limit is None else hard_limit
        rotated_size: Optional[int] = None
        try:
            with open(path, "ab+") as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                try:
                    # Double-checked under the lock: another process may have
                    # rotated while we waited, dropping the size back below the
                    # threshold.
                    size = os.fstat(f.fileno()).st_size
                    if size <= threshold:
                        return
                    f.seek(0)
                    first_line = b""
                    try:
                        _write_archive(
                            self.archive_dir(terminal), archive_id(path) if run_id else self._size_rotation_archive_id(),
                            stat.S_IMODE(os.fstat(f.fileno()).st_mode), f.read(),
                        )
                    except Exception as exc:
                        if hard_limit is None:
                            raise
                        logger.error("event_store: %d bytes of %s are lost: %s", size, path, exc)
                        first_line = self._truncated_line(terminal, run_id, size)
                    f.seek(0)
                    f.truncate(0)
                    f.write(first_line)
                    f.flush()
                    rotated_size = size
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except Exception as exc:  # vnx-silent-except: a broken rotation must never block the dispatch — fail visibly and continue
            logger.error(
                "event_store: size rotation failed for %s (threshold %d bytes): %s",
                path,
                threshold,
                exc,
                exc_info=True,
            )
            self._write_oversize_flag(terminal, run_id)
            return

        self._remove_oversize_flag(terminal, run_id)
        logger.info(
            "event_store: rotated %s (%d bytes) over %d-byte threshold",
            path,
            rotated_size,
            threshold,
        )

    def _truncated_line(self, terminal: str, run_id: Optional[str], lost: int) -> bytes:
        envelope = self._envelope({"type": "stream_truncated", "data": {"bytes_lost": lost}}, terminal,
                                  run_id or "", self._next_sequence(self._stream_key(terminal, run_id)))
        return json.dumps(envelope, separators=(",", ":")).encode("utf-8") + b"\n"

    def _shared_line_owner(self, line: str, terminal: str) -> Optional[str]:
        """The dispatch a line of *terminal*'s shared file belongs to, else None.

        Only an event this store wrote for this terminal has one: a system
        ledger in the same directory names dispatches too and never counts.
        """
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(event, dict) or not self._is_agent_event(event) or event.get("terminal") != terminal:
            return None
        return self._run_id(event["dispatch_id"])

    def append(
        self,
        terminal: str,
        event: "Union[Dict[str, Any], CanonicalEvent]",
        dispatch_id: Optional[str] = None,
    ) -> None:
        """Append a single event as an atomic NDJSON line.

        Accepts both legacy dict events and CanonicalEvent instances.
        Uses LOCK_EX for write safety. The line is written in a single write()
        call including the trailing newline to prevent partial reads.

        dispatch_id precedence: explicit kwarg (when not None) wins over the
        event's own dispatch_id field. Omitting the kwarg (None) falls back to
        the event's field. Fixes OI-1349.

        The line goes to the stream of
        the effective dispatch id (``live_path``); the envelope still names the
        terminal itself, so a reader binds an event to its terminal as before.
        """
        from canonical_event import CanonicalEvent as _CE, EventShapeError  # noqa: F401 (used below)

        if isinstance(event, _CE):
            event.validate_shape()  # raises EventShapeError on schema violations
            effective_dispatch_id = dispatch_id if dispatch_id is not None else event.dispatch_id
        else:
            effective_dispatch_id = dispatch_id if dispatch_id is not None else event.get("dispatch_id", "")

        run_id = self._run_id(effective_dispatch_id)
        path = self._stream_path(terminal, run_id)
        path.parent.mkdir(parents=True, exist_ok=True)

        envelope = self._envelope(
            event, terminal, effective_dispatch_id,
            self._next_sequence(self._stream_key(terminal, run_id)),
        )
        self._append_line(path, json.dumps(envelope, separators=(",", ":")) + "\n")

        # Size-based rotation: once the live stream exceeds the rotation
        # threshold, archive it to the per-dispatch archive dir and truncate to
        # 0 so the file can never grow unbounded. This replaces the old log-only
        # "operator intervention recommended" warning (OI-858) that fired every
        # dispatch and changed nothing.
        self._rotate_on_size(terminal, run_id)
        self._enforce_hard_limit(terminal, run_id)

    @staticmethod
    def _envelope(
        event: "Union[Dict[str, Any], CanonicalEvent]", terminal: str, dispatch_id: str, sequence: int,
    ) -> Dict[str, Any]:
        """The NDJSON envelope ``append`` writes for *event*."""
        from canonical_event import CanonicalEvent as _CE  # noqa: PLC0415

        if isinstance(event, _CE):
            return {
                "type": event.event_type,
                "timestamp": event.timestamp,
                "dispatch_id": dispatch_id,
                "terminal": terminal,
                "sequence": sequence,
                "data": event.data,
                "observability_tier": event.observability_tier,
                "event_id": event.event_id,
                "provider": event.provider,
                "terminal_id": event.terminal_id,
                "provider_meta": event.provider_meta,
            }
        # Legacy dict path — default tier 2 (buffered) for backwards compat
        return {
            "type": event.get("type", "unknown"),
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "dispatch_id": dispatch_id,
            "terminal": terminal,
            "sequence": sequence,
            "data": event.get("data", event),
            "observability_tier": int(event.get("observability_tier", 2)),
        }

    @staticmethod
    def _append_line(path: Path, line: str) -> None:
        """Append *line* under LOCK_EX to the file that is at *path* once the lock is held.

        The line is written in a single write() call including the trailing
        newline. A per-run stream is removed when it moves into its archive
        (``_move_to_archive``). An append that opened the file before and then
        waited on the lock would write into the removed file and the event
        would be lost; it finds no link left and opens the path again, which
        starts a fresh stream.
        """
        for _ in range(_APPEND_REOPEN_ATTEMPTS):
            with open(path, "a", encoding="utf-8") as f:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                try:
                    if os.fstat(f.fileno()).st_nlink == 0:
                        continue
                    f.write(line)
                    f.flush()
                    return
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        raise OSError(
            f"event_store: {path} was removed {_APPEND_REOPEN_ATTEMPTS} times under one append"
        )

    def _enforce_hard_limit(self, terminal: str, run_id: Optional[str]) -> None:
        """Hard upper bound: emergency archive + truncate past ``_SIZE_HARD_LIMIT_BYTES``.

        Reached only while the size rotation keeps failing. This must work
        without any teardown: the write itself is the gate, so the lane never blocks.
        """
        path = self._stream_path(terminal, run_id)
        try:
            if path.stat().st_size <= _SIZE_HARD_LIMIT_BYTES:
                return
        except OSError:
            return
        logger.error(
            "event_store: HARD LIMIT (%d bytes) exceeded for %s — "
            "emergency archive+truncate to prevent lane blockage (OI-858)",
            _SIZE_HARD_LIMIT_BYTES,
            path,
        )
        self._rotate_on_size(terminal, run_id, _SIZE_HARD_LIMIT_BYTES)

    def tail(
        self, terminal: str, since: Optional[str] = None, *, dispatch_id: Optional[str] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Yield events since a timestamp (ISO 8601 string).

        Uses LOCK_SH for read safety. Events are yielded in file order.
        If since is None, all events are returned. *dispatch_id* selects the
        run's own stream (``live_path``).
        """
        path = self.live_path(terminal, dispatch_id)
        try:
            f = open(path, "r", encoding="utf-8")
        except FileNotFoundError:
            return

        with f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                for raw_line in f:
                    raw_line = raw_line.rstrip("\n")
                    if not raw_line:
                        continue
                    try:
                        event = json.loads(raw_line)
                    except json.JSONDecodeError:
                        logger.warning("event_store: malformed line in %s (skipped)", path)
                        continue

                    if since and event.get("timestamp", "") <= since:
                        continue

                    # Backfill tier for events written before observability_tier was added
                    if "observability_tier" not in event:
                        event["observability_tier"] = 2

                    yield event
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def run_ids(self, terminal: str) -> List[str]:
        """Dispatch ids of the runs of *terminal* with a live stream, sorted.

        A run's stream is in this list from its first event until its teardown
        moves it into its archive. An unreadable attempt number is logged and left out.
        """
        directory = self._events_dir / terminal
        if not directory.is_dir():
            return []
        ids = []
        for name in (archive_id(path) for path in directory.glob(f"*{ARCHIVE_SUFFIX}") if path.is_file()):
            run_id = split_attempt(name)[0]
            try:
                if self._run_id(run_id) == run_id and self._stream_name(run_id) == name:
                    ids.append(run_id)
            except OSError as exc:
                logger.warning("event_store: run %s of %s is not listed: %s", name, terminal, exc)
        return sorted(ids)

    def tail_lane(self, lane: str, since: Optional[str] = None) -> Iterator[Dict[str, Any]]:
        """Yield the live events of lane *lane* since a timestamp, as the dashboard shows a lane.

        A lane is its shared stream and every run's own live stream,
        in timestamp order: the view the one shared file gave before each run
        got a stream of its own (OI-2115, OI-1869).
        """
        events = list(self.tail(lane, since))
        for run_id in self.run_ids(lane):
            events.extend(self.tail(lane, since, dispatch_id=run_id))
        events.sort(key=lambda event: str(event.get("timestamp") or ""))
        yield from events

    def archive_dir(self, terminal: str) -> Path:
        """Return the archive directory for a terminal."""
        return self._events_dir / "archive" / terminal

    def resolve_archive(self, terminal: str, dispatch_id: str) -> Optional[Path]:
        """Archive file of a dispatch in a terminal dir: plain, else ``.gz``."""
        return resolve_archive_file(self.archive_dir(terminal), archive_id(self.live_path(terminal, dispatch_id)))

    def list_archive_ids(self, terminal: str) -> List[Path]:
        """Archive files of a terminal, one per dispatch id, plain preferred."""
        return list_archive_files(self.archive_dir(terminal))

    def archive(self, terminal: str, dispatch_id: str) -> Optional[Path]:
        """Move a run's live stream into its archive.

        Returns the archive path on success, None if nothing to archive.

        The archive the run already has is extended, never replaced, and the live
        file is removed in the same locked step (``_move_to_archive``), so a
        second call archives nothing twice and a late event of the run is
        added instead of replacing what was archived before it. An id that
        names no file has no stream of its own: None.
        """
        run_id = self._run_id(dispatch_id)
        return None if run_id is None else self._archive_run_stream(terminal, run_id, owned_only=False)

    def prove_stream(self, terminal: str, dispatch_id: str, attempt: int) -> StreamProof:
        """Move the last live lines of *attempt* into its archive, then count and hash that archive once.

        Raises when the stream cannot be moved or read, and when *attempt* is not the current one: the live
        file then belongs to another attempt. An attempt without an archive has count 0 and no path.
        """
        if not is_single_name(terminal) or self._run_id(dispatch_id) is None:
            raise ValueError(f"{terminal!r} and {dispatch_id!r} name no stream")
        name = archive_id(self.live_path(terminal, dispatch_id))
        if split_attempt(name) != (dispatch_id, attempt):
            raise OSError(f"the stream of {dispatch_id} is {name}, not that of attempt {attempt}")
        self.archive(terminal, dispatch_id)
        try:
            with open_archive_bytes(self.archive_dir(terminal) / f"{name}{ARCHIVE_SUFFIX}") as f:
                return StreamProof(*_hash_lines(f), Path(f.name).relative_to(self._events_dir))
        except FileNotFoundError:
            return StreamProof(0, hashlib.sha256().hexdigest(), None)

    def run_lines(self, terminal: str, dispatch_id: str) -> List[str]:
        """Every stored line of a run's current attempt, in order: its archive, then its live stream.

        The live stream is read first, so a move into the archive in between
        shows no gap. An older version left lines of the run in the terminal's
        shared file; those count for attempt 1, and then every line stands in
        the order of its timestamp. A line in two places counts once. Raises when a
        file that exists cannot be read. Without a usable id: the shared stream.
        """
        path = self.live_path(terminal, dispatch_id)
        live = _locked_lines(path)
        run_id = self._run_id(dispatch_id)
        if run_id is None:
            return live
        name = archive_id(path)
        old = [line for line in (_locked_lines(self._terminal_path(terminal)) if name == run_id else [])
               if self._shared_line_owner(line, terminal) == run_id]
        lines: List[str] = []
        archive = resolve_archive_file(self.archive_dir(terminal), name)
        if archive is not None:
            with open_archive_text(archive) as f:
                lines = f.read().split("\n")
        for more in (old, live):
            held = set(lines)
            lines = lines + [line for line in more if line not in held]
        return _in_time_order(lines) if old else lines

    def _terminals(self) -> Set[str]:
        """Every name with a live stream: a shared file or a directory of runs."""
        return {path.stem for path in self._events_dir.glob("*.ndjson")} | {
            path.name for path in self._events_dir.glob("*") if path.is_dir() and path.name != "archive"}

    def clear(
        self,
        terminal: str,
        archive_dispatch_id: Optional[str] = None,
        *,
        dispatch_id: Optional[str] = None,
    ) -> None:
        """Truncate the event file for a terminal (new dispatch clears old events).

        *dispatch_id*, or else *archive_dispatch_id*, names the run. Its events
        belong to that run and nowhere else, so they move into that run's archive
        (``archive``) rather than being dropped, and another run's stream is
        never touched. Without either id it is the terminal's shared stream,
        with its sequence counter and oversize flag. An id that names no file
        clears nothing: its lines share that stream with others.
        """
        run_id = self._run_id(dispatch_id or archive_dispatch_id)
        if run_id is not None:
            self._archive_run_stream(terminal, run_id, owned_only=False)
            return
        if dispatch_id or archive_dispatch_id:
            return
        path = self._terminal_path(terminal)
        self._sequences.pop(terminal, None)

        # Remove any oversize flag file on clean teardown
        self._remove_oversize_flag(terminal)

        if not path.exists():
            return

        with open(path, "rb+") as f:  # "w" would empty it before the lock
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.truncate(0)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def archive_late_events(self, terminal: str, dispatch_id: str) -> Optional[Path]:
        """Append the events written AFTER the end-of-run archive to this dispatch's archive.

        ADR-045 K-5: the lane tears the worktree down after ``_govern`` archived
        the stream, because that teardown releases the occupancy flock and must
        carry the GOVERNED outcome. The ``provider_teardown_worktree`` event it
        emits (and ``provider_teardown_preserved`` when the worktree is kept) is
        therefore written after the archive step and would otherwise never
        reach the archive and leave a fresh live file behind for every dispatch.

        Returns the archive path, or None when there was nothing to append.
        Raises on a failed write; the live stream then stays as it was.
        """
        run_id = self._run_id(dispatch_id)
        if not terminal or run_id is None:
            return None
        return self._archive_run_stream(terminal, run_id, owned_only=True)

    def archive_completed_stream(self, terminal: str, dispatch_id: str) -> Optional[Path]:
        """Archive and clear the live stream at the end of *dispatch_id*'s run, when it is its alone.

        For a lane whose run ends without a teardown that archives: the
        plan-gate's claude seat writes here through SubprocessAdapter, and
        neither the adapter nor dispatch_govern archives. A reader at the end of
        the run (R6, OI-2039) needs that archive.

        Only a stream that holds this dispatch's events and no other
        dispatch's is archived; another's gets in only through a write that
        bypassed this store. Never raises: a failure is logged, leaves no
        scratch file, and leaves the live file. Returns the archive path, or
        None when nothing was archived.
        """
        run_id = self._run_id(dispatch_id)
        if run_id is None:
            return None
        try:
            return self._archive_run_stream(terminal, run_id, owned_only=True)
        except Exception as exc:  # vnx-silent-except: an end-of-run archive must never break the run; logged, live file left in place
            logger.error(
                "event_store: end-of-run archive failed for %s (dispatch %s): %s",
                terminal, dispatch_id, exc, exc_info=True,
            )
            return None

    def _archive_run_stream(self, terminal: str, run_id: str, *, owned_only: bool) -> Optional[Path]:
        """Move stream *run_id* into its archive and reset its counters.

        Raises what ``_move_to_archive`` raises; the live file then stays.
        """
        path = self._stream_path(terminal, run_id)
        dest = self._move_to_archive(path, self.archive_dir(terminal) / path.name, run_id, owned_only=owned_only)
        if dest is not None:
            self._sequences.pop(self._stream_key(terminal, run_id), None)
            self._remove_oversize_flag(terminal, run_id)
            logger.info("event_store: archived run stream %s/%s -> %s", terminal, run_id, dest)
        return dest

    @staticmethod
    def _move_to_archive(
        path: Path, dest: Path, dispatch_id: str, *, owned_only: bool,
    ) -> Optional[Path]:
        """Add the live stream at *path* to the archive *dest* and empty it, under one lock.

        The archive *dest* already holds is extended, never replaced; a head
        without a final newline is not glued to the tail. The read, the
        archive write (a per-writer scratch file moved into place) and the
        truncate run under one LOCK_EX on the live file, the lock every
        appender takes, so no event lands between the copy and the truncate.
        *owned_only* leaves a stream that holds no event of *dispatch_id*, or
        an event of another dispatch, untouched. The emptied
        live file is removed; an append that waited on the
        lock then opens a fresh one (``_append_line``), and a second mover that
        waited finds no link left and archives nothing twice.

        Returns *dest*, or None when nothing was archived. Raises on a failed
        write, leaving the live file as it was and no scratch file behind.
        """
        try:
            f = open(path, "rb+")
        except FileNotFoundError:
            return None
        with f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                if os.fstat(f.fileno()).st_nlink == 0:
                    return None
                content = f.read()
                if owned_only and not _stream_belongs_to(content, dispatch_id):
                    return None
                if content:
                    live_mode = stat.S_IMODE(os.fstat(f.fileno()).st_mode)
                    dest = _write_archive(dest.parent, archive_id(dest), live_mode, content)
                    f.seek(0)
                    f.truncate(0)
                    f.flush()
                path.unlink(missing_ok=True)
                return dest if content else None
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def oversize_flags(self) -> list[Path]:
        """Return paths to all oversize flag files currently present.

        Each flag file marks a terminal whose event file exceeded the size-
        rotation threshold but whose rotation FAILED — i.e. the live file is
        still oversize and needs manual attention. A successful rotation removes
        the flag. The dispatcher can call this to surface the condition in
        ``vnx pool status`` without tailing the log stream (OI-858 consumer).
        A run's flag sits beside it, under ``events/<terminal>/``.
        """
        if not self._events_dir.exists():
            return []
        flags = list(self._events_dir.glob(f"*{_OVERSIZE_FLAG_SUFFIX}"))
        for terminal in sorted(self._terminals()):
            flags.extend((self._events_dir / terminal).glob(f"*{_OVERSIZE_FLAG_SUFFIX}"))
        return sorted(flags)

    def event_count(self, terminal: str, dispatch_id: Optional[str] = None) -> int:
        """Count events in the NDJSON file for a terminal.

        *dispatch_id* selects the run's own stream.
        """
        path = self.live_path(terminal, dispatch_id)
        try:
            f = open(path, "r", encoding="utf-8")
        except FileNotFoundError:
            return 0
        count = 0
        with f:
            for line in f:
                if line.strip():
                    count += 1
        return count

    def last_event(self, terminal: str, dispatch_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Return the last event for a terminal, or None.

        *dispatch_id* selects the run's own stream (``live_path``).
        """
        path = self.live_path(terminal, dispatch_id)
        try:
            f = open(path, "r", encoding="utf-8")
        except FileNotFoundError:
            return None
        last = None
        with f:
            for raw_line in f:
                raw_line = raw_line.rstrip("\n")
                if not raw_line:
                    continue
                try:
                    last = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
        return last

    @staticmethod
    def _is_agent_event(event: Dict[str, Any]) -> bool:
        """True if a record is an agent-conversation event (CanonicalEvent
        envelope), not a domain/system stream record.

        Agent events carry ``type`` + ``dispatch_id`` + ``sequence``; system
        streams (decisions, provider_costs, schema_migrations, ...) live in the
        same directory but use domain-specific shapes without those fields.
        """
        return (
            "type" in event
            and "dispatch_id" in event
            and "sequence" in event
        )

    def list_lanes(self) -> list[Dict[str, Any]]:
        """Discover agent-conversation lanes from the events directory.

        A "lane" is any ``{id}.ndjson`` or directory ``{id}/`` whose last record is an agent event.
        Returns one dict per lane with id, event_count, last_timestamp, and the
        provider/dispatch_id of the most recent event — so the dashboard can
        render whatever lanes actually produced events (terminals T0-T3,
        provider lanes, tmux-spawn dispatch ids) instead of a fixed set.

        Domain/system streams (decisions.ndjson, provider_costs.ndjson, ...) are
        skipped via the agent-envelope check.

        A terminal is one lane over its shared stream and every run's
        own live stream (``tail_lane``): the counts add up, the most recent
        event names the provider and dispatch, and ``runs`` lists each live
        run's stream the same way, most recent first, so a reader can follow
        one run (``tail(terminal, dispatch_id=...)``).
        """
        if not self._events_dir.exists():
            return []
        lanes = [lane for lane in map(self._lane_summary, sorted(self._terminals())) if lane is not None]
        lanes.sort(key=lambda x: x.get("last_timestamp") or "", reverse=True)
        return lanes

    def _stream_summary(self, terminal: str, run_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Count and most recent event of one live stream, or None when it holds no agent event."""
        last = self.last_event(terminal, dispatch_id=run_id)
        if last is None or not self._is_agent_event(last):
            return None
        return {
            "event_count": self.event_count(terminal, dispatch_id=run_id),
            "last_timestamp": last.get("timestamp"),
            "provider": last.get("provider"),
            "dispatch_id": last.get("dispatch_id"),
        }

    def _lane_summary(self, lane: str) -> Optional[Dict[str, Any]]:
        """The ``list_lanes`` entry of *lane*, or None when it has no agent event."""
        runs = [summary for summary in (self._stream_summary(lane, run_id) for run_id in self.run_ids(lane))
                if summary is not None]
        shared = self._stream_summary(lane)
        streams = runs + ([shared] if shared is not None else [])
        if not streams:
            return None
        latest = max(streams, key=lambda summary: str(summary.get("last_timestamp") or ""))
        entry: Dict[str, Any] = {"id": lane, "runs": [], **latest, "event_count": sum(s["event_count"] for s in streams)}
        if runs:
            entry["runs"] = sorted(runs, key=lambda summary: str(summary.get("last_timestamp") or ""), reverse=True)
        return entry
